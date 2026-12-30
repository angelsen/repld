"""Observation bundle: accessibility tree, settle loop, network/console deltas.

Pipeline:
  pre_observe(tab, session) -> PreObservation
  <perform mutation>
  post_observe(tab, session, pre, timeout, quiet) -> str
"""

from __future__ import annotations

import asyncio
import base64
import time
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from . import captcha as captcha_mod
from .cdp import TabCrashedError
from .row import size_str
from .session import BrowserSession
from .tab import Tab
from .target import make_target

# ---------------------------------------------------------------------------
# Role filtering sets
# ---------------------------------------------------------------------------

SKIP_ROLES: frozenset[str] = frozenset(
    {
        "StaticText",
        "InlineTextBox",
        "generic",
        "none",
        "presentational",
        "LineBreak",
        "ignored",
        "unknown",
    }
)

LEAF_ROLES: frozenset[str] = frozenset(
    {
        "button",
        "link",
        "textbox",
        "searchbox",
        "checkbox",
        "radio",
        "switch",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "option",
        "cell",
        "gridcell",
        "columnheader",
        "rowheader",
        "slider",
        "spinbutton",
        "meter",
        "progressbar",
        "image",
        "img",
    }
)


# ---------------------------------------------------------------------------
# Tree builder
# ---------------------------------------------------------------------------


def _node_name(node: dict) -> str:
    """Extract the best human-readable name from an AX node."""
    val = node.get("name", {}).get("value", "")
    return val[:55].strip()


def _node_role(node: dict) -> str:
    """AX role string, empty when absent."""
    return node.get("role", {}).get("value", "")


def _node_props(node: dict) -> str:
    """Extract interesting boolean properties as a compact string."""
    props: list[str] = []
    for prop in node.get("properties") or []:
        pname = prop.get("name", "")
        pval = prop.get("value", {}).get("value")
        if pname in (
            "checked",
            "disabled",
            "expanded",
            "selected",
            "pressed",
            "invalid",
        ) and pval not in (None, False, "false", "mixed"):
            props.append(f"{pname}={pval!r}" if pval not in (True, "true") else pname)
    return (" [" + ", ".join(props) + "]") if props else ""


# A tree signature: (role, name, props) multiset over the same nodes the
# renderer emits, used by the observation diff.
TreeSig = Counter


def _node_label(role: str, name: str, props: str) -> str:
    """Compact one-line label: role, quoted name if any, property string."""
    label = role
    if name:
        label += f" {name!r}"
    return label + props


def _build_lines(
    nodes_by_id: dict[str, dict],
    children_map: dict[str, list[str]],
    node_id: str,
    depth: int,
    max_depth: int,
    lines: list[str],
    sig: TreeSig,
) -> None:
    """Recurse the AX node graph, appending indented lines and counting the signature."""
    if depth > max_depth:
        return
    node = nodes_by_id.get(node_id)
    if node is None:
        return
    role = _node_role(node)
    if role in SKIP_ROLES:
        # Still recurse through skipped roles
        for child_id in children_map.get(node_id, []):
            _build_lines(
                nodes_by_id, children_map, child_id, depth, max_depth, lines, sig
            )
        return

    name = _node_name(node)
    props = _node_props(node)
    lines.append("  " * depth + _node_label(role, name, props))
    sig[(role, name, props)] += 1

    if role in LEAF_ROLES:
        return

    for child_id in children_map.get(node_id, []):
        _build_lines(
            nodes_by_id, children_map, child_id, depth + 1, max_depth, lines, sig
        )


# Chrome's AX role for an <iframe> element. "Presentational" for one with no
# accessible name/title, hidden, or tabindex=-1. Either way, Chrome hands it
# back with no children of its own: the AX domain has no pierce flag (unlike
# DOM.getDocument), so crossing into the iframe's own document (same-process
# or not) is this module's job, via `_content_frame_id` + a recursive fetch.
_IFRAME_ROLES = frozenset({"Iframe", "IframePresentational"})

# Guards a pathological/cyclic frame graph, not a depth seen in practice.
# Real nesting (an embedded widget inside an embedded widget) runs 2-3 deep.
_MAX_FRAME_DEPTH = 6

# How long a receipt waits with no answer from any frame its tab attached by
# itself. Measured on headless Chrome 159: 2-10 ms for a small frame, 100-142 ms
# for 1,200 nodes.
_RECEIPT_FRAME_WAIT_S = 0.25

# The same for `browser_tree`, whose caller asked for the tree: the first
# snapshot of 30 frames injects 30 engines and took 0.58 s to its first answer.
_TREE_FRAME_WAIT_S = 2.0


async def _content_frame_id(tab: Tab, backend_node_id: int) -> str | None:
    """Return the frameId of the document an <iframe> element hosts, or None.

    None when the element is detached, or `DOM.describeNode` carries no
    frameId for it. `DOM.Node.frameId` names the frame *owned by* a
    frame-owner element, present without needing `pierce` (unlike
    `contentDocument`).
    """
    try:
        described = await tab._exec(
            "DOM.describeNode", {"backendNodeId": backend_node_id}
        )
    except Exception:
        return None
    return described.get("node", {}).get("frameId")


async def _fetch_frame_nodes(
    tab: Tab,
    frame_id: str | None,
    depth: int,
    nodes_by_id: dict[str, dict],
    children_map: dict[str, list[str]],
) -> list[dict]:
    """Fetch one frame's raw AX nodes and splice them into the shared maps.

    Node ids are namespaced by `depth` (Chrome's AX nodeIds are scoped per
    frame, so two frames' otherwise-identical ids would collide once merged).
    Recurses into every Iframe-role node Chrome left childless: that emptiness
    is the signal of a boundary this call hasn't crossed yet, same-process or
    not (an OOPIF's own frameId here just comes back with no nodes, harmless,
    left for `_discover_iframe_children`'s separate-session path instead).

    Returns this frame's own un-namespaced nodes, so the caller can compute
    root ids exactly as a single-frame call always has.
    """
    params = {"frameId": frame_id} if frame_id else {}
    try:
        result = await tab._exec("Accessibility.getFullAXTree", params)
    except Exception:
        return []
    nodes = result.get("nodes", [])

    def ns(node_id: str) -> str:
        return f"{depth}:{node_id}"

    for n in nodes:
        nid = ns(n["nodeId"])
        nodes_by_id[nid] = n
        children_map[nid] = [ns(c) for c in (n.get("childIds") or [])]

    if depth < _MAX_FRAME_DEPTH:
        for n in nodes:
            if _node_role(n) not in _IFRAME_ROLES or n.get("childIds"):
                continue
            backend_id = n.get("backendDOMNodeId")
            if backend_id is None:
                continue
            child_frame_id = await _content_frame_id(tab, backend_id)
            if child_frame_id is None:
                continue
            child_nodes = await _fetch_frame_nodes(
                tab, child_frame_id, depth + 1, nodes_by_id, children_map
            )
            if not child_nodes:
                continue
            child_all_children: set[str] = set()
            for cn in child_nodes:
                child_all_children.update(cn.get("childIds") or [])
            # depth + 1, not `ns`: that closes over *this* frame's depth,
            # and namespacing the child's own ids with it re-collided them
            # with this frame's, walking the same two nodes in a cycle.
            children_map[ns(n["nodeId"])] = [
                f"{depth + 1}:{cn['nodeId']}"
                for cn in child_nodes
                if cn["nodeId"] not in child_all_children
            ]

    return nodes


async def build_tree_sig(tab: Tab, max_depth: int = 6) -> tuple[list[str], TreeSig]:
    """Compact accessibility tree from `Accessibility.getFullAXTree`.

    Recurses across same-process iframe boundaries `_fetch_frame_nodes` finds
    Chrome left unexpanded (an OOPIF's separate target is composed in later,
    by `_discover_iframe_children`).

    Returns (indented text lines, signature multiset). The signature counts
    exactly the nodes the lines render (same roles, same depth cap), so a
    diff of two signatures describes what a reader of the two trees would see
    change.
    """
    if tab._session.crashed:
        # `_fetch_frame_nodes` swallows read errors, so a dead renderer would render as "(empty tree)".
        raise tab._session._crashed_error()
    nodes_by_id: dict[str, dict] = {}
    children_map: dict[str, list[str]] = {}
    nodes = await _fetch_frame_nodes(tab, None, 0, nodes_by_id, children_map)

    sig: TreeSig = Counter()
    if not nodes:
        return ["(empty tree)"], sig

    # Find roots: nodes that are not a child of any other node
    all_children: set[str] = set()
    for n in nodes:
        all_children.update(n.get("childIds") or [])
    root_ids = [f"0:{n['nodeId']}" for n in nodes if n["nodeId"] not in all_children]

    lines: list[str] = []
    for root_id in root_ids:
        _build_lines(nodes_by_id, children_map, root_id, 0, max_depth, lines, sig)

    return lines or ["(empty tree)"], sig


async def build_tree(tab: Tab, max_depth: int = 6) -> list[str]:
    """Indented accessibility tree lines, discarding the signature."""
    lines, _ = await build_tree_sig(tab, max_depth)
    return lines


async def build_aria_tree(tab: Tab) -> list[str]:
    """Playwright ariaSnapshot ('ai' mode): YAML lines with `[ref=...]` handles.

    Refs are usable as `aria-ref=<ref>` selectors in click/type until navigation,
    reattach or the element's removal; a later snapshot gives a renamed element a
    new ref. Falls back to the AX tree when the engine can't inject on this page
    (the AX tree needs no in-page JS).
    """
    from . import inject

    if tab._session.crashed:
        raise tab._session._crashed_error()
    try:
        text = await inject.aria_snapshot(tab)
    except inject.EngineUnavailable:
        return [
            "(selector engine unavailable on this page, AX tree instead)"
        ] + await build_tree(tab)
    return text.splitlines() or ["(empty tree)"]


async def compose_aria_tree(
    tab: Tab, session: BrowserSession
) -> tuple[list[str], list[Tab]]:
    """Aria tree with OOPIF iframe children inlined, compose_tree-style.

    Every engine instance carries its own frameSeq, so child refs render as
    f<seq>eN, never collide with the parent's, and an action on the parent
    lands in the child (`inject.find_ref_frame`). The `-> <target_id>`
    annotation names the target for the child's own console, js or network.
    """
    lines = await build_aria_tree(tab)
    iframe_children = await _discover_iframe_children(tab, session)
    if not iframe_children:
        return lines, []

    async def read(child: Tab) -> list[str]:
        try:
            return await build_aria_tree(child)
        except TabCrashedError as exc:
            return [f"({exc})"]

    read_trees = await _read_children(iframe_children, read, _TREE_FRAME_WAIT_S)
    child_trees = {
        tid: [_unread_line(tid, _TREE_FRAME_WAIT_S)] if t is None else t
        for tid, t in read_trees.items()
    }
    return (
        _inline_iframe_lines(lines, iframe_children, child_trees),
        iframe_children,
    )


async def _read_children[T](
    children: list[Tab], read: Callable[[Tab], Coroutine[Any, Any, T]], wait_s: float
) -> dict[str, T | None]:
    """`read` of each child by target_id, None for a frame given up on.

    Only a frame its tab attached by itself (`CDPSession.is_inherited_frame`)
    is given up on, once no such frame has answered for `wait_s`: nobody asked
    for it, so its busy renderer must not hold up its tab. One somebody watched
    or took is waited for.
    """
    result: dict[str, T | None] = dict.fromkeys(c.target_id for c in children)
    tasks = {
        asyncio.create_task(read(c), name="repld-frame-read"): c.target_id
        for c in children
        if c._session.is_inherited_frame
    }
    pending = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                break
            for task in done:
                result[tasks[task]] = task.result()
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for child in children:
        if child.target_id not in tasks.values():
            result[child.target_id] = await read(child)
    return result


def _unread_line(target_id: str, wait_s: float) -> str:
    """The line that stands for the tree of a frame `_read_children` gave up on."""
    return (
        f"(frame {target_id} did not answer in {wait_s:g} s, its tree was not read; "
        f"browser_tree {target_id} waits for it)"
    )


async def _child_tree_sig(child: Tab, max_depth: int) -> tuple[list[str], TreeSig]:
    """build_tree_sig for an OOPIF child; a crashed frame is a line in place,
    not the healthy parent's failure."""
    try:
        return await build_tree_sig(child, max_depth=max_depth)
    except TabCrashedError as exc:
        return [f"({exc})"], Counter()


def _inline_iframe_lines(
    lines: list[str],
    iframe_children: list[Tab],
    child_trees: dict[str, list[str]],
) -> list[str]:
    """Insert child tree lines under iframe lines with a `-> target_id` marker.

    `_discover_iframe_children`'s `find_frame_owner` resolution already
    guarantees these are this tab's children; pairing a specific iframe
    line with a specific child is best-effort document order.
    """
    result_lines: list[str] = []
    used: set[str] = set()
    for line in lines:
        stripped = line.lstrip()
        indent = line[: len(line) - len(stripped)]
        if not stripped.lower().lstrip("- ").startswith("iframe"):
            result_lines.append(line)
            continue
        matched_child: Tab | None = None
        for child in iframe_children:
            if child.target_id not in used:
                matched_child = child
                break
        if matched_child is None:
            result_lines.append(line)
            continue
        ctid = matched_child.target_id
        used.add(ctid)
        result_lines.append(f"{line} -> {ctid}")
        child_indent = indent + "  "
        for child_line in child_trees.get(ctid, []):
            result_lines.append(child_indent + child_line)
    return result_lines


# ---------------------------------------------------------------------------
# Iframe discovery + composed tree
# ---------------------------------------------------------------------------


async def _discover_iframe_children(tab: Tab, session: BrowserSession) -> list[Tab]:
    """Find attached tabs whose owning page is `tab`.

    Resolved via `BrowserSession.find_frame_owner` (a `DOM.getFrameOwner`
    call per attached iframe), not by matching an iframe's `parentFrameId`
    against `tab`'s own `chrome_target_id`. Confirmed live: those two
    identifiers are *not* reliably equal for an ordinary page target
    (`Page.getFrameTree` showed a real target's own main frame id differs
    from its Chrome target id), so that comparison silently found no
    children on a page whose ids happened to disagree. In the common
    single-page case this is one CDP round trip per iframe, same order as
    the dict comparison it replaces, just correct.
    """
    own_target_id = tab._session.chrome_target_id
    children: list[Tab] = []
    for cdp_session in session._sessions.values():
        info = cdp_session.target_info
        if info.get("type") != "iframe":
            continue
        target_id = info.get("targetId", "")
        found = await session.find_frame_owner(target_id)
        if found is not None and found[0].target_info.get("targetId") == own_target_id:
            children.append(Tab(cdp_session, target_id, tab._port))
    return children


# ---------------------------------------------------------------------------
# Parent dialog detection (iframe observations only)
# ---------------------------------------------------------------------------

_DIALOG_DETECT_JS = """\
Array.from(document.querySelectorAll(
    '[role="dialog"][aria-modal="true"], dialog[open]'
))
.filter(el => el.offsetWidth > 0)
.map(el => ({
    title: (el.querySelector('h1,h2,h3,[class*="Title"]') || {}).textContent?.trim() || '',
    buttons: Array.from(el.querySelectorAll('button'))
        .map(b => b.textContent.trim()).filter(Boolean)
}))
"""


async def _detect_parent_dialogs(tab: Tab, session: BrowserSession) -> list[str]:
    """Report a visible modal on the page that *owns* this iframe.

    Only that page. Scanning every attached page-type target instead was
    wrong twice over: a modal in some unrelated tab got reported as this
    iframe's parent dialog, and the sweep cost one `Runtime.evaluate` round
    trip per attached page on every iframe observation. Resolved via
    `BrowserSession.find_frame_owner` (`DOM.getFrameOwner`), the same
    resolution `_discover_iframe_children` needs in the other direction.
    Unlike matching `parentFrameId` against a candidate's own `targetId`
    (confirmed live: not reliably equal), `getFrameOwner` can't
    misattribute the same way: it either confirms real ownership or
    errors, and in the common single-page case is one CDP round trip, not
    a sweep.
    """
    if tab.type != "iframe":
        return []
    found = await session.find_frame_owner(tab._session.chrome_target_id)
    if found is None:
        return []
    parent_cdp, _ = found
    parent_target_id = parent_cdp.target_info.get("targetId", "")

    parent_tab = Tab(parent_cdp, parent_target_id, tab._port)
    try:
        result = await parent_tab.js(_DIALOG_DETECT_JS)
    except Exception:
        return []
    if not isinstance(result, list):
        return []

    parent_tid = make_target(tab._port, parent_target_id)
    warnings: list[str] = []
    for dialog in result:
        if not isinstance(dialog, dict):
            continue
        title = dialog.get("title") or "untitled"
        buttons = dialog.get("buttons", [])
        btn_str = " / ".join(f"[{b}]" for b in buttons) if buttons else ""
        line = f"warning: parent dialog ({parent_tid}): {title}"
        if btn_str:
            line += f" -- {btn_str}"
        warnings.append(line)
    return warnings


async def compose_tree(
    tab: Tab,
    session: BrowserSession,
    max_depth: int = 8,
    frame_wait_s: float = _TREE_FRAME_WAIT_S,
) -> tuple[list[str], list[Tab], dict[str, TreeSig | None]]:
    """Build accessibility tree with iframe children inlined.

    Returns (lines, iframe_child_tabs, signatures keyed by target_id), a
    signature None for a frame `_read_children` gave up on after `frame_wait_s`.
    """

    # Get base tree
    lines, sig = await build_tree_sig(tab, max_depth=max_depth)
    sigs: dict[str, TreeSig | None] = {tab.target_id: sig}
    iframe_children = await _discover_iframe_children(tab, session)

    if not iframe_children:
        return lines, [], sigs

    child_trees: dict[str, list[str]] = {}
    read_trees = await _read_children(
        iframe_children, lambda c: _child_tree_sig(c, max_depth - 2), frame_wait_s
    )
    for tid, read in read_trees.items():
        unread = [_unread_line(tid, frame_wait_s)], None
        child_trees[tid], sigs[tid] = read or unread
    return (
        _inline_iframe_lines(lines, iframe_children, child_trees),
        iframe_children,
        sigs,
    )


# ---------------------------------------------------------------------------
# Coordinate-seeded tree
# ---------------------------------------------------------------------------


async def _resolve_iframe_redirect(
    tab: Tab, x: float, y: float, backend_node_id: int, node: dict
) -> dict | None:
    """If the hit landed on an IFRAME element, return the redirect dict;
    otherwise return None so the caller continues with the AX-tree path."""
    if node.get("nodeName", "").upper() != "IFRAME":
        return None
    box = await tab._exec("DOM.getBoxModel", {"backendNodeId": backend_node_id})
    # content quad's first point is the box's top-left corner (tab.py's
    # _quad_center reads the same list for the center instead).
    origin_x, origin_y = (box.get("model", {}).get("content") or [0, 0])[:2]
    return {
        "iframe": True,
        "frame_id": node.get("frameId"),
        "local_x": x - origin_x,
        "local_y": y - origin_y,
    }


async def _resolve_hit_ax_id(
    tab: Tab, backend_node_id: int, backend_to_ax_id: dict[int, str]
) -> str | None:
    """Map a DOM backend id to its AX node id, walking the DOM parent chain
    when the hit element itself has no AX representation (e.g. an aria-hidden
    icon)."""
    hit_ax_id = backend_to_ax_id.get(backend_node_id)
    if hit_ax_id is not None:
        return hit_ax_id
    try:
        parent_of = await _dom_parent_map(tab)
        dom_id: int | None = backend_node_id
        while dom_id is not None and dom_id not in backend_to_ax_id:
            dom_id = parent_of.get(dom_id)
        if dom_id is not None:
            return backend_to_ax_id[dom_id]
    except Exception:
        # Best-effort: a failed DOM walk leaves hit_ax_id None, same
        # as before this fallback existed.
        pass
    return None


def _find_anchor(
    nodes_by_id: dict[str, dict],
    children_map: dict[str, list[str]],
    hit_ax_id: str,
    max_depth: int,
) -> tuple[list[str], str]:
    """Walk from the hit node to the root, collecting the elided ancestor
    spine and picking the best anchor to render the tree from.

    Returns (path, anchor_id).
    """
    # Walk to the root, collecting the elided ancestor spine and the
    # candidate anchors along it (every role surviving SKIP_ROLES).
    # RootWebArea is never a SKIP_ROLES role, so there's always at least
    # one candidate, however far up.
    path: list[str] = []
    candidates: list[str] = []
    node_id: str | None = hit_ax_id
    while node_id is not None:
        n = nodes_by_id.get(node_id)
        if n is None:
            break
        role = _node_role(n)
        if role not in SKIP_ROLES:
            path.append(_node_label(role, _node_name(n), _node_props(n)))
            candidates.append(node_id)
        node_id = n.get("parentId")
    path.reverse()

    # Anchor at the deepest candidate that actually has something to show:
    # an interactive leaf, or a subtree wider than the single anchor line
    # itself. A candidate whose trial render is exactly its own line has
    # nothing under it worth being the root of.
    anchor_id = candidates[-1]  # falls back to the root-most candidate
    for cand_id in candidates:
        role = _node_role(nodes_by_id[cand_id])
        if role in LEAF_ROLES:
            anchor_id = cand_id
            break
        trial: list[str] = []
        _build_lines(nodes_by_id, children_map, cand_id, 0, max_depth, trial, Counter())
        if len(trial) > 1:
            anchor_id = cand_id
            break

    return path, anchor_id


async def _render_anchor_tree(
    tab: Tab,
    nodes_by_id: dict[str, dict],
    children_map: dict[str, list[str]],
    anchor_id: str,
    max_depth: int,
) -> tuple[list[str], int | None]:
    """Render the tree rooted at anchor_id, preferring the engine's scoped
    ariaSnapshot (which provides [ref=eN] handles) and falling back to
    the raw AX-tree render.

    Returns (tree_lines, anchor_backend_id).
    """
    anchor_backend_id = nodes_by_id[anchor_id].get("backendDOMNodeId")
    tree_lines: list[str] | None = None
    if anchor_backend_id is not None:
        from . import inject

        try:
            text = await inject.scoped_aria_snapshot(tab, anchor_backend_id)
            tree_lines = text.splitlines() or [""]
        except Exception:
            # Broad on purpose: the raw-AX render below is pure local dict
            # traversal with no failure modes of its own, so falling back to
            # it is always safe and never worse than skipping the refs.
            pass
    if tree_lines is None:
        tree_lines = []
        _build_lines(
            nodes_by_id, children_map, anchor_id, 0, max_depth, tree_lines, Counter()
        )
    return tree_lines, anchor_backend_id


async def seeded_tree(tab: Tab, x: float, y: float, max_depth: int = 4) -> dict:
    """Hit-test (x, y) and return the local structure at that point.

    Picks the anchor to render from `build_tree_sig`'s node map (one
    `Accessibility.getFullAXTree` call, same as mode="ax"): the nearest
    ancestor of the hit node that has something to show, a role outside
    `SKIP_ROLES` *and* either an interactive `LEAF_ROLE` or real descendants
    of its own. The raw hit is frequently a paragraph/StaticText wrapper with
    nothing useful beneath it (a real, not just SKIP_ROLES, wrapper role
    still renders as a childless one-line subtree), so anchoring there
    instead of on the nearest ancestor with content would show the seed and
    nothing else.

    Renders the anchor through the engine's own scoped ariaSnapshot when
    available, so the tree's nodes carry real `[ref=...]` handles, usable in
    click/type exactly like a full-page browser_tree(mode="aria") snapshot
    (same live engine instance, just scoped to one element instead of the
    document). Falls back to the raw AX-tree render (`_build_lines`, no refs)
    on any engine failure: a detached node, a page the engine can't inject
    into. Same fallback shape as `build_aria_tree`.

    A hit with no AX representation at all (an `aria-hidden` icon nested
    inside an otherwise-accessible control; confirmed live: Shopify's
    notification bell hit-tests to its own SVG glyph) walks the DOM's own
    parent chain, a separate structure from the AX tree's `parentId` (which
    only covers nodes already in it), up to the nearest backend id the AX
    tree does know about, then proceeds as an ordinary hit from there.

    Always also captures a screenshot, cropped to the anchor's box when
    one exists (padded, clamped), or a fixed radius around the raw point
    when it doesn't (no anchor even after the DOM walk, or its box-model
    query fails). The tree's text is sometimes not enough to disambiguate
    (visual-only state, near-identical rows), and the crop shares the
    seed's coordinate space so a point picked in it translates straight
    back to a page coordinate. Best-effort like the tree render:
    `screenshot` is None rather than failing the whole seed if the capture
    doesn't work out.
    Returns {"iframe": False, "path": [...], "tree": [...], "screenshot":
    {...} | None}.

    An iframe hit can't be grown the same way. `DOM.getNodeForLocation` only
    hit-tests same-process frames, and an OOPIF's AX tree lives in a separate
    CDP session. Returns {"iframe": True, "frame_id": ..., "local_x": ...,
    "local_y": ...} instead, so the caller can re-issue against that target.
    """
    ix, iy = round(x), round(y)
    hit = await tab._exec(
        "DOM.getNodeForLocation",
        {"x": ix, "y": iy, "includeUserAgentShadowDOM": True},
    )
    backend_node_id = hit["backendNodeId"]

    described = await tab._exec("DOM.describeNode", {"backendNodeId": backend_node_id})
    node = described.get("node", {})
    redirect = await _resolve_iframe_redirect(tab, x, y, backend_node_id, node)
    if redirect is not None:
        return redirect

    result = await tab._exec("Accessibility.getFullAXTree", {})
    nodes = result.get("nodes", [])
    nodes_by_id: dict[str, dict] = {n["nodeId"]: n for n in nodes}
    children_map: dict[str, list[str]] = {
        n["nodeId"]: n.get("childIds") or [] for n in nodes
    }
    backend_to_ax_id: dict[int, str] = {
        n["backendDOMNodeId"]: n["nodeId"] for n in nodes if "backendDOMNodeId" in n
    }

    hit_ax_id = await _resolve_hit_ax_id(tab, backend_node_id, backend_to_ax_id)
    if hit_ax_id is None:
        screenshot = None
        try:
            screenshot = await _seed_screenshot(tab, x, y, None)
        except Exception:
            pass
        return {
            "iframe": False,
            "path": [],
            "tree": ["(no accessibility node at this point)"],
            "screenshot": screenshot,
        }

    path, anchor_id = _find_anchor(nodes_by_id, children_map, hit_ax_id, max_depth)
    tree_lines, anchor_backend_id = await _render_anchor_tree(
        tab, nodes_by_id, children_map, anchor_id, max_depth
    )

    screenshot = None
    try:
        # anchor_backend_id may itself be None (an anchor whose AX node has
        # no DOM backing). `_seed_screenshot`'s fixed-radius fallback covers
        # that the same way it covers a missing box-model query.
        screenshot = await _seed_screenshot(tab, x, y, anchor_backend_id)
    except Exception:
        # Same best-effort posture as the tree render above.
        pass

    return {"iframe": False, "path": path, "tree": tree_lines, "screenshot": screenshot}


async def _dom_parent_map(tab: Tab) -> dict[int, int]:
    """Map backendNodeId to parent backendNodeId for the whole DOM.

    Shadow roots and same-process iframes included, via `pierce=True`.
    `Accessibility.getFullAXTree`'s `parentId` chain only covers nodes
    already IN the AX tree; a hit with no AX representation (an aria-hidden
    icon) needs a DOM-side walk first to find the nearest ancestor that is.
    One `DOM.getDocument` call (confirmed live: ~40ms on a ~1800-node page,
    dwarfed by the CDP round trips already on this path). The response nests
    children rather than offering a flat parentId like the AX tree does, so
    building this map is the one-time cost of a walkable shape.
    """
    doc = await tab._exec("DOM.getDocument", {"depth": -1, "pierce": True})
    parent_of: dict[int, int] = {}

    def walk(node: dict, parent_backend: int | None) -> None:
        backend_id = node.get("backendNodeId")
        if backend_id is not None and parent_backend is not None:
            parent_of[backend_id] = parent_backend
        for child in node.get("children") or []:
            walk(child, backend_id)
        content_doc = node.get("contentDocument")
        if content_doc:
            walk(content_doc, backend_id)
        for shadow_root in node.get("shadowRoots") or []:
            walk(shadow_root, backend_id)

    walk(doc["root"], None)
    return parent_of


# Padding and clamp for seeded_tree()'s screenshot leg. Validated live
# (browser-screenshot-pipeline.md) against a tight button, a medium nav
# link, and the RootWebArea-fallback case: padding alone gives in-context
# legibility (pulled in neighboring rows on the nav-link case) without a
# separate radius knob, and the clamp is what keeps a broad anchor (a
# full-height list, the RootWebArea fallback) from becoming a full-page
# crop. Centered on the hit point, not the anchor's own center, when
# clamped. The fixed-radius fallback below reuses the clamp itself as its
# box, so a point with no anchor box gets exactly the same ceiling size.
_SEED_CROP_PAD = 20
_SEED_CROP_MAX_W = 400
_SEED_CROP_MAX_H = 400


async def _iframe_offset(tab: Tab) -> tuple[Tab, float, float] | None:
    """CSS-pixel position of `tab`'s own `<iframe>` element within its owner.

    Returns (owning page Tab, offset_x, offset_y), or None if `tab` isn't
    an iframe or no attached page owns its frame.

    `DOM.getFrameOwner` (via `find_frame_owner`) gives the iframe
    element's `backendNodeId` in the *parent's* DOM; `DOM.getBoxModel` on
    that, also via the parent's own session, gives its position there.
    The reverse of what `seeded_tree`'s iframe-hit branch already does
    (translating a hit *into* a child frame), needed to translate a
    coordinate *out* of one for a seed that originated inside it.
    """
    if tab.type != "iframe":
        return None
    browser_session = tab._session.browser_session
    if browser_session is None:
        return None
    found = await browser_session.find_frame_owner(tab._session.chrome_target_id)
    if found is None:
        return None
    parent_cdp, backend_id = found
    box = await parent_cdp.execute("DOM.getBoxModel", {"backendNodeId": backend_id})
    content = box.get("model", {}).get("content")
    if not content:
        return None
    parent_target_id = parent_cdp.target_info.get("targetId", "")
    parent_tab = Tab(parent_cdp, parent_target_id, tab._port)
    return parent_tab, content[0], content[1]


async def _seed_screenshot(
    tab: Tab, x: float, y: float, backend_node_id: int | None
) -> dict:
    """Crop a fresh capture to the anchor's box, padded and clamped.

    When there's no anchor box (`backend_node_id` is None, or its box-model
    query fails: no AX anchor was found even after the DOM-ancestor walk,
    or the node is detached), uses a fixed radius centered on the raw point
    instead, at the same clamp size. Raises on any failure; `seeded_tree`
    catches it. This stays a plain function so the failure is visible to a
    caller that wants it (e.g. a future direct test).

    When `tab` is an iframe, the actual capture happens via the page that
    owns it. `Page.captureScreenshot` is top-level-only, just like
    `Page.bringToFront` (confirmed live: both raise "Command can only be
    executed on top-level targets" against an iframe target directly),
    with the crop box translated by `tab`'s own position within that page
    (`_iframe_offset`). The *embedded* crop_origin stays in `tab`'s own
    coordinate space regardless: that's what a later `at=`/`in_crop=` call
    against this same `tab` needs to land back in, not the parent page's.
    """
    from .png import (
        _crop_png,
        _model_dims,
        _png_size,
        _resize_png,
        embed_crop_metadata,
        save_capture,
    )

    box_css: tuple[float, float, float, float] | None = None
    if backend_node_id is not None:
        try:
            box = await tab._exec("DOM.getBoxModel", {"backendNodeId": backend_node_id})
        except RuntimeError:
            # "Could not compute box model" is a genuine CDP error here,
            # not an empty result (confirmed live: a Klara grid
            # columnheader raised this outright). Falls through to the
            # fixed-radius box below same as an empty `content` does.
            box = {}
        content = box.get("model", {}).get("content")
        if content:
            xs, ys = content[0::2], content[1::2]
            left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
            box_css = (
                left - _SEED_CROP_PAD,
                top - _SEED_CROP_PAD,
                right + _SEED_CROP_PAD,
                bottom + _SEED_CROP_PAD,
            )
    if box_css is None:
        box_css = (
            x - _SEED_CROP_MAX_W / 2,
            y - _SEED_CROP_MAX_H / 2,
            x + _SEED_CROP_MAX_W / 2,
            y + _SEED_CROP_MAX_H / 2,
        )

    l, t, r, b = box_css
    if r - l > _SEED_CROP_MAX_W:
        l, r = x - _SEED_CROP_MAX_W / 2, x + _SEED_CROP_MAX_W / 2
    if b - t > _SEED_CROP_MAX_H:
        t, b = y - _SEED_CROP_MAX_H / 2, y + _SEED_CROP_MAX_H / 2

    capture_tab = tab
    offset_x = offset_y = 0.0
    if tab.type == "iframe":
        resolved = await _iframe_offset(tab)
        if resolved is not None:
            capture_tab, offset_x, offset_y = resolved

    metrics = await capture_tab._exec("Page.getLayoutMetrics", {})
    viewport = metrics["cssVisualViewport"]
    css_w, css_h = viewport["clientWidth"], viewport["clientHeight"]
    # Translate into capture_tab's own coordinate space (a no-op offset
    # when tab isn't an iframe) before clamping against *its* viewport.
    # Tab's own viewport bounds are the wrong ones once the pixels being
    # cropped come from the parent's compositor instead.
    cap_l = max(0.0, l + offset_x)
    cap_t = max(0.0, t + offset_y)
    cap_r = min(float(css_w), r + offset_x)
    cap_b = min(float(css_h), b + offset_y)

    async with capture_tab._ensure_front():
        cap = await capture_tab._exec("Page.captureScreenshot", {"format": "png"})

    # Pillow decode, crop, resize and metadata embed are pure CPU work
    # (measured 50-170 ms at 2x DPR); run off the loop.
    cropped, cw, ch = await asyncio.to_thread(
        _process_seed_capture,
        cap["data"],
        css_w,
        cap_l,
        cap_t,
        cap_r,
        cap_b,
        offset_x,
        offset_y,
        _png_size,
        _crop_png,
        _resize_png,
        _model_dims,
        embed_crop_metadata,
    )

    out = await save_capture("seed", tab.target_id, cropped)

    return {"path": str(out), "width": cw, "height": ch}


def _process_seed_capture(
    b64_data: str,
    css_w: float,
    cap_l: float,
    cap_t: float,
    cap_r: float,
    cap_b: float,
    offset_x: float,
    offset_y: float,
    png_size: Callable[[bytes], tuple[int, int]],
    crop_png: Callable[[bytes, tuple[float, float, float, float]], bytes],
    resize_png: Callable[[bytes, int, int], bytes],
    model_dims: Callable[[int, int], tuple[int, int]],
    embed_meta: Callable[..., bytes],
) -> tuple[bytes, int, int]:
    """Decode, crop, resize and embed metadata for a seed screenshot.

    Pure CPU work (Pillow): called via `asyncio.to_thread` so the loop
    stays free during the 50-170 ms this takes at 2x DPR.
    """
    img_bytes = base64.b64decode(b64_data)
    # captureScreenshot's bytes are device pixels; the box model above is
    # CSS pixels. They diverge by the device pixel ratio (confirmed live,
    # 1.25x on the prototype target), so the crop box needs scaling before
    # it can slice the actual captured image.
    dpr = png_size(img_bytes)[0] / css_w if css_w else 1.0

    cropped = crop_png(img_bytes, (cap_l * dpr, cap_t * dpr, cap_r * dpr, cap_b * dpr))
    cw, ch = png_size(cropped)
    # Belt-and-suspenders, not a routinely-hit branch. The clamp above
    # keeps a crop well under the vision token budget in practice
    # (confirmed live: both a 163x70 and a 500x275 clamped crop passed).
    tgt_w, tgt_h = model_dims(cw, ch)
    if (tgt_w, tgt_h) != (cw, ch):
        cropped = resize_png(cropped, tgt_w, tgt_h)
        cw, ch = tgt_w, tgt_h

    # Delivered-pixel-to-page-CSS-pixel factor. Folds in both the DPR
    # correction and the (rare) belt-and-suspenders resize above. Embedded
    # in the file itself (embed_crop_metadata) rather than returned for the
    # caller to do arithmetic with: a point picked in the delivered image
    # goes back in as at="local_x,local_y", in_crop=<this path>, and
    # Tab.tree() does crop_origin + local_px / scale internally. crop_origin
    # is converted back out of capture_tab's coordinate space (subtracting
    # the same offset added above) rather than reusing the pre-clamp l/t,
    # since clamping against capture_tab's viewport can shift the actual
    # captured region; this is what keeps that shift honest.
    crop_css_w = cap_r - cap_l
    scale = round(cw / crop_css_w, 4) if crop_css_w else 1.0
    cropped = embed_meta(
        cropped, origin_x=cap_l - offset_x, origin_y=cap_t - offset_y, scale=scale
    )
    return cropped, cw, ch


def format_seeded_tree(result: dict, x: float, y: float, tab: Tab) -> list[str]:
    """seeded_tree()'s result as text lines, ready to join for the tool response."""
    if result.get("iframe"):
        redirect = make_target(tab._port, result["frame_id"] or "")
        line = (
            f"point ({x:.0f},{y:.0f}) on {tab.target_id} lands inside an iframe, "
            f"re-issue at target='{redirect}' (browser_watch it first if not "
            f"already attached) with at='{result['local_x']:.0f},{result['local_y']:.0f}'"
        )
        return [line]
    lines = [f"seed: ({x:.0f},{y:.0f}) on {tab.target_id}"]
    if result["path"]:
        lines.append("path: " + " -> ".join(result["path"]))
    screenshot = result.get("screenshot")
    if screenshot:
        lines.append(
            f"screenshot: {screenshot['path']} ({screenshot['width']}x{screenshot['height']}). "
            "Read to view; to act on a point in it, pass "
            f"at='local_x,local_y' with in_crop={screenshot['path']!r}"
        )
    lines.append("")
    lines.extend(result["tree"])
    return lines


# ---------------------------------------------------------------------------
# Settle loop
# ---------------------------------------------------------------------------


async def settle(
    tabs: list[Tab],
    timeout: float = 5.0,
    quiet: float = 0.5,
) -> int:
    """Wait for network idle across all tabs, returning settle time in ms.

    Polls each session's in-memory `_inflight` map (maintained by
    `CDPSession._handle_event`), O(1) per iteration, no DuckDB round-trip
    on the kernel loop.

    Reads it through `inflight_count()` rather than `len()`, which is what
    drops streamed responses and ages out requests that never report a
    terminal event. Without it, one SSE connection pins the tab at the full
    deadline forever.
    """
    start = time.monotonic()
    deadline = start + timeout
    last_activity = time.monotonic()

    while True:
        now = time.monotonic()
        if now >= deadline:
            break

        # Count inflight requests across all tabs
        inflight = sum(tab._session.inflight_count() for tab in tabs)

        if inflight > 0:
            last_activity = now
        elif now - last_activity >= quiet:
            # Settled
            break

        await asyncio.sleep(0.05)

    elapsed_ms = int((time.monotonic() - start) * 1000)
    return elapsed_ms


# ---------------------------------------------------------------------------
# Observation data structures
# ---------------------------------------------------------------------------


@dataclass
class NetworkEntry:
    """One HTTP request/response pair from the observation delta."""

    target: str
    method: str
    status: int
    path: str
    time_ms: int | None
    size: int
    is_asset: bool
    state: str = "complete"


@dataclass
class ConsoleEntry:
    """One console message from the observation delta, its text whole."""

    target: str
    level: str
    text: str


@dataclass
class Observation:
    """Complete post-mutation snapshot: tree, network, console, and changes."""

    url: str
    settle_ms: int
    tree: list[str]
    network: list[NetworkEntry]
    console: list[ConsoleEntry]
    # None: no diff available (browser_open).
    # []: diff computed, nothing changed.
    changes: list[str] | None = None
    # Dialogs auto-dismissed during this mutation (see `CDPSession._dialog_log`).
    dialogs: list[dict] = field(default_factory=list)
    # File choosers opened during this mutation, resolved or not (see
    # `CDPSession._filechooser_log`).
    filechoosers: list[dict] = field(default_factory=list)
    # Captcha widgets in the page after the mutation (see `captcha.detect`).
    captchas: list[captcha_mod.Captcha] = field(default_factory=list)
    # One line per iframe child that crashed or did not answer, which a diffed
    # receipt prints in place of the tree lines that carry them.
    frame_notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pre/post observation
# ---------------------------------------------------------------------------


@dataclass
class PreObservation:
    """State captured before the mutation."""

    iframe_children: list[Tab] = field(default_factory=list)
    # `_page_of` the observed tab: whose dialog log an iframe's dialogs are in.
    page: list[Tab] = field(default_factory=list)
    # Chrome target id to its `_dialog_log` length before the mutation, for
    # every attached session; one missing (attached since, `browser_open`) is read from 0.
    dialog_starts: dict[str, int] = field(default_factory=dict)
    # target_id to events.rowid high-water mark. One cutoff for both the
    # network and console deltas; see `_snapshot_max_ids` for why that is
    # sufficient. These were two separate fields until the cutoff moved to
    # `events`; they only ever held the same values, in both construction sites.
    snapshots: dict[str, int] = field(default_factory=dict)
    # target_id to AX-tree signature for the observation diff, None for a frame
    # that did not answer. None for the whole (the browser_open path constructs
    # PreObservation directly) suppresses the diff rather than reporting a
    # fresh document as all-appeared.
    tree_sigs: dict[str, TreeSig | None] | None = None
    url: str = ""
    # The armed MutationObserver's token, None when the engine can't inject.
    # `post_observe` reads it back to catch presentational reveals the AX
    # diff can't see.
    dom_watch: str | None = None


def _snapshot_max_ids(tabs: list[Tab]) -> dict[str, int]:
    """Record each tab's event-log high-water mark, keyed by target_id.

    Read from `events` rather than from `har_entries` / `console_entries`,
    which is both cheaper and sufficient. Cheaper because those are views
    over a CTE chain: `MAX(id)` on them evaluates the whole thing (measured
    22 ms at 2k events, 82 ms at 40k) where `MAX(rowid)` on `events`
    reads one column of the two generation tables (~0.3 ms). This runs synchronously on the kernel
    loop, once per tab *and* once per iframe child, before every observed
    mutation, so a page with three iframes was stalling the loop for a fifth
    of a second before the click even fired.

    Sufficient because both views derive their `id` from `events.rowid`
    (`har_entries` as `rh.rowid` / `ws.first_rowid`, `console_entries` as
    `rowid`), and those ids are `CDPSession._seq`, which only counts up: a
    rotation drops the oldest generation and no id is reused. So an events-level cutoff sits
    at or above either view's own max, and `WHERE id > cutoff` selects
    exactly the rows added after the snapshot. No pre-existing row can be
    above it, and no new row can be below it. One query now covers both
    deltas.
    """
    result: dict[str, int] = {}
    for tab in tabs:
        rows = tab._session.query("SELECT COALESCE(MAX(rowid), 0) FROM events")
        result[tab.target_id] = rows[0][0]
    return result


async def _page_of(tab: Tab) -> list[Tab]:
    """The page an iframe `tab` sits in, whose session Chrome reports the
    iframe's dialogs on; empty for any other tab, or with no page attached."""
    page = await tab._front_target()
    return [] if page._session is tab._session else [page]


async def pre_observe(tab: Tab, session: BrowserSession) -> PreObservation:
    """Capture state before a mutation.

    The signature capture fetches the same AX trees `post_observe` will (same
    depths: compose_tree's 8, children at 6), so the diff compares like with
    like. Best-effort: a page the AX domain chokes on still gets its mutation
    observed, just without the changes section.
    """
    from . import inject

    if tab._session.crashed:
        # A dead renderer never answers the tree/DOM reads below, and each rides
        # out its full timeout; the mutation (navigate/reload) is the recovery.
        return PreObservation(
            snapshots=_snapshot_max_ids([tab]),
            url=tab.url,
            dialog_starts=_dialog_starts(session),
        )
    iframe_children = await _discover_iframe_children(tab, session)
    all_tabs = [tab] + iframe_children
    page = await _page_of(tab)
    for t in all_tabs:
        t._session._filechooser_log.clear()
    # A start, never a clear: another session acting in a frame of this page
    # observes the same page log while this mutation's receipt still settles.
    dialog_starts = _dialog_starts(session)
    tree_sigs: dict[str, TreeSig | None] | None = {}
    try:
        _, tree_sigs[tab.target_id] = await build_tree_sig(tab, max_depth=8)
        read_trees = await _read_children(
            iframe_children, lambda c: _child_tree_sig(c, 6), _RECEIPT_FRAME_WAIT_S
        )
        for tid, read in read_trees.items():
            tree_sigs[tid] = read[1] if read else None
    except Exception:
        tree_sigs = None
    return PreObservation(
        iframe_children=iframe_children,
        dialog_starts=dialog_starts,
        page=page,
        snapshots=_snapshot_max_ids(all_tabs),
        tree_sigs=tree_sigs,
        url=tab.url,
        dom_watch=await inject.start_dom_watch(tab),
    )


def _dialog_starts(session: BrowserSession) -> dict[str, int]:
    """Each attached session's `_dialog_log` length, keyed by Chrome target id."""
    return {
        cdp.chrome_target_id: len(cdp._dialog_log) for cdp in session._sessions.values()
    }


# ---------------------------------------------------------------------------
# Delta computation
# ---------------------------------------------------------------------------

# URL path truncation length
_PATH_TRUNCATE = 80

# Requests a receipt prints after the failed ones, oldest first.
_NETWORK_ROWS_MAX = 8


def _truncate_path(url: str) -> str:
    """Extract path + truncated query from a URL."""
    parsed = urlparse(url)
    path = parsed.path or "/"
    query = parsed.query
    if query:
        if len(query) > 40:
            query = query[:40] + "..."
        path = f"{path}?{query}"
    return path[:_PATH_TRUNCATE]


# A receipt prints a console text's first non-empty line cut here; repeats are counted on the whole text.
_CONSOLE_TEXT_MAX = 120
_CONSOLE_SHOWN_LEVELS = ("error", "assert")


def network_delta(tabs: list[Tab], pre_ids: dict[str, int]) -> list[NetworkEntry]:
    """Query each tab's DuckDB for entries with id > snapshot."""
    entries: list[NetworkEntry] = []
    for tab in tabs:
        min_id = pre_ids.get(tab.target_id, 0)
        rows = tab._session.query(
            """SELECT method, status, url, time_ms, size, is_asset, state
               FROM har_summary
               WHERE id > ?
               ORDER BY id ASC""",
            [min_id],
        )

        for row in rows:
            method = row[0] or ""
            status = row[1] or 0
            url = row[2] or ""
            time_ms = row[3]
            size = row[4] or 0
            is_asset = bool(row[5])
            state = row[6] or "complete"

            path = _truncate_path(url)

            entries.append(
                NetworkEntry(
                    target=tab.target_id,
                    method=method,
                    status=status,
                    path=path,
                    time_ms=time_ms,
                    size=size,
                    is_asset=is_asset,
                    state=state,
                )
            )

    return entries


def console_delta(tabs: list[Tab], pre_ids: dict[str, int]) -> list[ConsoleEntry]:
    """Every console entry each tab logged since the snapshot, oldest first."""
    entries: list[ConsoleEntry] = []
    for tab in tabs:
        min_id = pre_ids.get(tab.target_id, 0)
        rows = tab._session.query(
            "SELECT level, text FROM console_entries WHERE id > ? ORDER BY id ASC",
            [min_id],
        )
        entries.extend(
            ConsoleEntry(tab.target_id, row[0] or "log", row[1] or "") for row in rows
        )
    return entries


# ---------------------------------------------------------------------------
# Tree diff
# ---------------------------------------------------------------------------

_DIFF_MAX_LINES = 12
_NAVIGATED_LINE = "changes: (page navigated, tree replaced)"


def _diff_one(pre: TreeSig, post: TreeSig) -> tuple[Counter, Counter, list[tuple]]:
    """(appeared, gone, changed) between two signatures.

    An entry removed and added under the same (role, name) with different
    props is a state change, not a departure plus an arrival. That pairing
    is what turns "- button 'Save' [disabled] / + button 'Save'" into
    "~ button 'Save' [disabled] -> enabled".
    """
    added = post - pre
    removed = pre - post
    changed: list[tuple] = []
    removed_by_rn: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for (role, name, props), cnt in removed.items():
        removed_by_rn.setdefault((role, name), []).append((props, cnt))
    for key in list(added):
        role, name, new_props = key
        buckets = removed_by_rn.get((role, name))
        if not buckets:
            continue
        old_props, old_cnt = buckets[0]
        n = min(added[key], old_cnt)
        changed.append((role, name, old_props, new_props, n))
        added[key] -= n
        removed[(role, name, old_props)] -= n
        if old_cnt - n:
            buckets[0] = (old_props, old_cnt - n)
        else:
            buckets.pop(0)
            if not buckets:
                del removed_by_rn[(role, name)]
    return +added, +removed, changed


def tree_diff_lines(
    pre_sigs: dict[str, TreeSig | None],
    post_sigs: dict[str, TreeSig | None],
    main_target: str,
) -> list[str]:
    """Render the appeared/gone/changed summary, main tab first.

    An iframe present on only one side reads as its whole tree
    appearing/disappearing, which is accurate: the frame itself came or went.
    One whose signature is None on either side was not read, and is left out.
    """
    detail: list[str] = []
    totals = [0, 0, 0]
    targets = [main_target] + [t for t in post_sigs if t != main_target]
    targets += [t for t in pre_sigs if t not in post_sigs]
    for target in targets:
        pre = pre_sigs.get(target, Counter())
        post = post_sigs.get(target, Counter())
        if pre is None or post is None:
            continue
        added, removed, changed = _diff_one(pre, post)
        totals[0] += sum(added.values())
        totals[1] += sum(removed.values())
        totals[2] += sum(n for *_, n in changed)
        prefix = "" if target == main_target else f"{target}  "
        for (role, name, props), cnt in sorted(added.items(), key=lambda kv: -kv[1]):
            mult = f" ×{cnt}" if cnt > 1 else ""
            detail.append(f"+ {prefix}{_node_label(role, name, props)}{mult}")
        for role, name, old, new, n in changed:
            mult = f" ×{n}" if n > 1 else ""
            old_s = old.strip() or "[none]"
            new_s = new.strip() or "[none]"
            detail.append(
                f"~ {prefix}{_node_label(role, name, '')} {old_s} → {new_s}{mult}"
            )
        for (role, name, props), cnt in sorted(removed.items(), key=lambda kv: -kv[1]):
            mult = f" ×{cnt}" if cnt > 1 else ""
            detail.append(f"- {prefix}{_node_label(role, name, props)}{mult}")

    if not detail:
        return []
    header = f"changes: {totals[0]} appeared, {totals[1]} gone, {totals[2]} changed"
    if len(detail) > _DIFF_MAX_LINES:
        hidden = len(detail) - _DIFF_MAX_LINES
        detail = detail[:_DIFF_MAX_LINES] + [f"... +{hidden} more (browser_tree)"]
    return [header] + ["  " + d for d in detail]


def _dom_delta_line(rec: dict) -> str | None:
    """AX-silent fallback line when presentational nodes came or went."""
    added = rec.get("added") or 0
    removed = rec.get("removed") or 0
    if not added and not removed:
        return None
    counts = Counter(rec.get("samples") or [])
    sample = ", ".join(f"{s} ×{n}" if n > 1 else s for s, n in counts.most_common(4))
    line = f"changes: none in the AX tree — dom: +{added} −{removed} elements"
    if sample:
        line += f" ({sample})"
    return line


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _format_network_lines(network: list[NetworkEntry]) -> list[str]:
    """Failed requests one line each, the first `_NETWORK_ROWS_MAX` others, the rest and the assets as count lines."""
    api_entries = [e for e in network if not e.is_asset]
    asset_entries = [e for e in network if e.is_asset]
    if not network:
        return ["network (0 requests)"]

    failed = [e for e in api_entries if _is_failed_request(e)]
    others = [e for e in api_entries if not _is_failed_request(e)]
    shown = failed + others[:_NETWORK_ROWS_MAX]
    rest = others[_NETWORK_ROWS_MAX:]
    lines = [f"network ({len(network)} requests):"]
    for e in shown:
        time_str = f"{e.time_ms}ms" if e.time_ms is not None else "?"
        # state is dropped for the common 'complete' case. Printing it on
        # every row would bury the one time it matters: a request that
        # never finished (aborted by navigation, failed, still pending)
        # otherwise looks identical to a normal one that happened to
        # return status 0.
        state_str = f" ({e.state})" if e.state != "complete" else ""
        lines.append(
            f"  {e.target}  {e.method}  {e.status} {e.path}{state_str}  "
            f"{time_str} {size_str(e.size)}"
        )
    if rest:
        pointers = "; ".join(
            f"browser_network {t}" for t in dict.fromkeys(e.target for e in rest)
        )
        lines.append(f"  + {len(rest)} more requests ({pointers})")
    if asset_entries:
        total_asset_bytes = sum(e.size for e in asset_entries)
        lines.append(f"  + {len(asset_entries)} assets ({size_str(total_asset_bytes)})")
    return lines


def _is_failed_request(entry: NetworkEntry) -> bool:
    """Whether a request failed in transport or was answered 4xx/5xx."""
    return entry.state == "failed" or entry.status >= 400


def _format_console_lines(console: list[ConsoleEntry]) -> list[str]:
    """Errors and failed asserts one line each, equal first lines counted; every other level as one count line.

    The receipt summarizes: `browser_console` returns the newest 200 entries.
    """
    if not console:
        return ["console (0 messages)"]
    shown: Counter[tuple[str, str, str]] = Counter(
        (e.target, e.level, _first_console_line(e.text))
        for e in console
        if e.level in _CONSOLE_SHOWN_LEVELS
    )
    rest = [e for e in console if e.level not in _CONSOLE_SHOWN_LEVELS]
    others = Counter(e.level for e in rest)
    lines = [f"console ({len(console)} messages):"]
    for (target, level, first), n in shown.items():
        repeat = f" (x{n})" if n > 1 else ""
        lines.append(f"  {target}  {level}: {first[:_CONSOLE_TEXT_MAX]}{repeat}")
    if others:
        levels = ", ".join(f"{n} {level}" for level, n in others.most_common())
        pointers = "; ".join(
            f"browser_console {t}" for t in dict.fromkeys(e.target for e in rest)
        )
        lines.append(f"  + {others.total()} not shown: {levels} ({pointers})")
    return lines


def _first_console_line(text: str) -> str:
    """The first non-empty line of a console text: an Error's message without its stack."""
    return next((ln for ln in text.splitlines() if ln.strip()), "")


def format_observation(obs: Observation, *, tree: bool = False) -> str:
    """Format the receipt as plain text, the whole tree only where no diff stands for it and `tree` asks for it."""
    parts: list[str] = []

    # Header
    parts.append(f"url: {obs.url} (settled in {obs.settle_ms}ms)")
    parts.append("")

    # Dialogs: auto-dismissed alert/confirm/prompt/beforeunload, if any.
    for d in obs.dialogs:
        action = (
            "waiting for the human"
            if d["accepted"] is None
            else "accepted"
            if d["accepted"]
            else "rejected"
        )
        parts.append(f"dialog: {d['type']} {d['message']!r} → {action} ({d['source']})")
    if obs.dialogs:
        parts.append("")

    # File choosers opened during this mutation, invisible to the AX/dom
    # diff below, so without this line a resolved upload looks like nothing
    # happened and an unresolved one looks like a silent no-op.
    for f in obs.filechoosers:
        if f["resolved"]:
            parts.append(
                f"filechooser: mode={f['mode']} → {len(f['paths'])} file(s) set"
            )
        else:
            parts.append(
                f"filechooser: mode={f['mode']} → open, unresolved "
                "(call tab.set_files(paths))"
            )
    if obs.filechoosers:
        parts.append("")

    # Captchas. The aria tree shows the vendor iframe as a bare `iframe`, so
    # without this line a submit it disables reads as disabled for no reason.
    for c in obs.captchas:
        parts.append(captcha_mod.describe(c))
    if obs.captchas:
        parts.append("")

    # Changes: what this mutation did to the AX tree.
    if obs.changes is not None:
        if obs.changes:
            parts.extend(obs.changes)
        else:
            parts.append("changes: none (AX tree unchanged)")
        parts.append("")

    # A receipt names the tree by its size unless the caller asked for the
    # page: the tree carries no refs and on a heavy page would push the receipt
    # past the inline preview. A new document adds its root line, the title.
    diffed = obs.changes is not None and obs.changes != [_NAVIGATED_LINE]
    if tree and not diffed:
        parts.append(f"tree ({len(obs.tree)} nodes):")
        parts.extend("  " + line for line in obs.tree)
    else:
        parts.append(
            f"tree ({len(obs.tree)} nodes): browser_tree for the tree and its refs"
        )
        if not diffed:
            parts.extend("  " + line for line in obs.tree[:1])
        parts.extend("  " + note for note in obs.frame_notes)

    # Network
    parts.append("")
    parts.extend(_format_network_lines(obs.network))

    parts.append("")
    parts.extend(_format_console_lines(obs.console))

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Full pipeline
# ---------------------------------------------------------------------------


async def post_observe(
    tab: Tab,
    session: BrowserSession,
    pre: PreObservation,
    *,
    timeout: float = 5.0,
    quiet: float = 0.5,
    extra_header: str | None = None,
    tree: bool = False,
) -> str:
    """Settle, build tree, compute deltas, format. Returns observation text.

    extra_header is prepended (e.g. 'target: 9222:f52dfc' for browser_open).
    `tree=True` prints the whole tree where no diff stands for it (a new
    document); otherwise the receipt carries the node count.
    """
    all_tabs = [tab] + pre.iframe_children

    # Settle across target + iframe children
    settle_ms = await settle(
        [tab] + _settling_frames(pre.iframe_children), timeout=timeout, quiet=quiet
    )

    if tab._session.crashed:
        # A mutation that ran on a crashed tab raised before reaching here, so this crash was this action's.
        raise TabCrashedError(
            f"the page crashed during this action; {tab._session.reload_hint()}"
        )

    # Build composed tree. Re-discovers iframes, which may differ from
    # pre.iframe_children if the mutation added/removed one.
    tree_lines, fresh_iframes, post_sigs = await compose_tree(
        tab, session, frame_wait_s=_RECEIPT_FRAME_WAIT_S
    )

    # Diff needs a pre signature *and* the same document. After a navigation
    # the whole tree is new, and reporting it as a few hundred appearances
    # would bury the one section that exists to be short. The DOM watch dies
    # with its document, so one that reads back under a new URL means
    # pushState or a hash change: same document, diffed.
    from . import inject

    dom_rec = await inject.read_dom_watch(tab, pre.dom_watch) if pre.dom_watch else None
    changes: list[str] | None = None
    if pre.tree_sigs is not None and tab.url != pre.url and dom_rec is None:
        changes = [_NAVIGATED_LINE]
    elif pre.tree_sigs is not None:
        changes = tree_diff_lines(pre.tree_sigs, post_sigs, tab.target_id)
        if not changes and dom_rec:
            line = _dom_delta_line(dom_rec)
            if line:
                changes = [line]

    # A mutation can spawn a brand-new iframe (e.g. an OAuth popup frame)
    # that wasn't in pre.iframe_children and so never got a quiet-period
    # wait above. Settle it too before taking deltas, or its own
    # in-flight requests get counted as "already done" prematurely.
    # _discover_iframe_children makes a fresh Tab per call, so compare by
    # target_id rather than object identity.
    pre_ids = {t.target_id for t in all_tabs}
    new_iframes = [f for f in fresh_iframes if f.target_id not in pre_ids]
    if settling := _settling_frames(new_iframes):
        settle_ms += await settle(settling, timeout=timeout, quiet=quiet)

    # Deltas use the post-mutation iframe set so a newly-appeared iframe's
    # network/console activity isn't silently dropped (a stale/missing
    # target_id in pre.snapshots just means "everything is new"; see
    # network_delta/console_delta's pre_ids.get(..., 0) default).
    all_tabs_post = [tab] + fresh_iframes
    # Off the loop. Unlike the pre-snapshot, these genuinely need the views
    # (they return rows, not a high-water mark), so `har_summary WHERE id > ?`
    # re-evaluates the CTE chain at 39-56 ms per tab, once more per iframe,
    # after every observed mutation. `CDPSession.query` takes a fresh cursor
    # precisely so it can be called from another thread while the loop keeps
    # writing through the main connection.
    net_entries, console_entries = await asyncio.gather(
        asyncio.to_thread(network_delta, all_tabs_post, pre.snapshots),
        asyncio.to_thread(console_delta, all_tabs_post, pre.snapshots),
    )

    dialogs = [
        d
        for t in (*all_tabs_post, *pre.page)
        for d in t._session._dialog_log[
            pre.dialog_starts.get(t._session.chrome_target_id, 0) :
        ]
    ]
    filechoosers = [f for t in all_tabs_post for f in t._session._filechooser_log]
    try:
        captchas = await captcha_mod.detect(tab)
    except Exception:
        captchas = []  # a page with no evaluable document reports none

    obs = Observation(
        url=tab.url,
        settle_ms=settle_ms,
        tree=tree_lines,
        network=net_entries,
        console=console_entries,
        changes=changes,
        dialogs=dialogs,
        filechoosers=filechoosers,
        captchas=captchas,
        frame_notes=_build_frame_notes(
            fresh_iframes, pre.tree_sigs or {}, post_sigs, changes
        ),
    )

    text = format_observation(obs, tree=tree)
    captcha_mod.report(tab, captchas)

    # Detect blocking parent dialogs (iframe targets only)
    warnings = await _detect_parent_dialogs(tab, session)
    if warnings:
        text += "\n\n" + "\n".join(warnings)

    if extra_header:
        text = extra_header + "\n\n" + text

    return text


def _settling_frames(frames: list[Tab]) -> list[Tab]:
    """The frames an action on their tab waits for: not one the tab attached by
    itself, whose long poll would hold every receipt to the settle timeout."""
    return [f for f in frames if not f._session.is_inherited_frame]


def _build_frame_notes(
    frames: list[Tab],
    pre_sigs: dict[str, TreeSig | None],
    post_sigs: dict[str, TreeSig | None],
    changes: list[str] | None,
) -> list[str]:
    """A line per frame whose part of the receipt is missing: it crashed, or
    its tree was not read after the action, or not before it."""
    notes: list[str] = []
    for frame in frames:
        tid = frame.target_id
        if frame._session.crashed:
            notes.append(f"({frame._session._crashed_error()})")
        elif post_sigs[tid] is None:
            notes.append(_unread_line(tid, _RECEIPT_FRAME_WAIT_S))
        elif pre_sigs.get(tid, Counter()) is None and changes != [_NAVIGATED_LINE]:
            notes.append(
                f"(frame {tid} did not answer before the action, "
                "its changes are not listed)"
            )
    return notes
