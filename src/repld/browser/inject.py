"""Injected-engine lifecycle: Playwright's InjectedScript, one instance per document.

The engine (`injected_source.SOURCE`) is evaluated lazily on first selector
use: an isolated utility world when the page grants one, the main world when
it refuses (`EngineHandle.world` records which).  The cached handle is
per-document *and* per-session: `Runtime.executionContextsCleared`
(navigation) and `_reattach_core` (reconnect/reattach, since objectIds die
with their sessionId) both call `invalidate`, and any call that hits a
stale-context error re-ensures and retries once, the same shape as
`Tab._exec`.

aria-refs (`aria-ref=eN` from a `browser_tree` snapshot) live inside the LIVE
engine instance, so every invalidation kills them.  The resolve error tells
the caller to take a fresh snapshot rather than reporting a bare miss.  A ref
names the instance that issued it (`f<seq>eN`), which is how `find_ref_frame`
routes one read out of an attached iframe's inlined tree.
"""

import asyncio
import itertools
import json
import os
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from . import selector as selector_mod
from .injected_source import SOURCE

if TYPE_CHECKING:
    from .tab import Tab

# Unique per kernel so two repld kernels (or repld + Playwright) driving the
# same Chrome never share a world.  Mirrors Playwright's per-guid world name.
UTILITY_WORLD = f"__repld_utility_{os.getpid()}"

# frameSeq of each engine instance, never reused: numbered per session, a ref from
# before a navigation would name another element once the new document is snapshotted.
_engine_seq = itertools.count(1)

_RESOLVE_TIMEOUT_S = 2.0
_ACTIONABLE_TIMEOUT_S = 2.0
_POLL_S = 0.1
_FRAME_REF = re.compile(r"aria-ref=f(\d+)e")
# How long the first animation frame may take before the element is scrolled
# into view.  Too short costs one early scroll, which every caller does anyway.
_FRAME_GRACE_S = 0.25

# CDP error texts that mean the cached handle's context or object is gone:
# navigation raced the call, or `executionContextsCleared` hasn't landed yet.
_STALE_MARKERS = (
    "cannot find context with specified id",
    "execution context was destroyed",
    "could not find object with given id",
    "inspected target navigated or closed",
)


class AmbiguousSelectorError(RuntimeError):
    """Selector matched multiple elements; the message carries the candidate digest."""


class NotRenderedError(RuntimeError):
    """The element exists but Chrome painted too few frames to check it; `cause` says why.

    `clipped_iframe` is measured: the element's iframe has no part inside its
    parent document's viewport and its ancestors' `overflow` clips, or is hidden
    there, or its owner could not be found. Only that is measured: an iframe
    hidden by `clip-path`, `clip` or `contain: paint`, or inside a clipped
    parent frame that is itself in view, reads as `slow_paint`.
    """

    def __init__(
        self, message: str, cause: Literal["hidden_tab", "clipped_iframe", "slow_paint"]
    ) -> None:
        super().__init__(message)
        self.cause = cause


class NotActionableError(RuntimeError):
    """The element stayed short of the state `missing` names: `attached` when none matched, None if unnamed."""

    def __init__(self, message: str, missing: str | None) -> None:
        super().__init__(message)
        self.missing = missing


class EngineUnavailable(RuntimeError):
    """Neither injection tier works on this page, so no selector-based actions are possible."""


@dataclass(frozen=True, slots=True)
class EngineHandle:
    """A live reference to the InjectedScript instance in one frame's JS world."""

    object_id: str
    world: str  # "utility" | "main"
    # The world's Runtime execution context.  None for "main" (the page's
    # default context, which `DOM.resolveNode` targets when omitted too).
    # Needed to resolve a `DOM.getNodeForLocation` hit into an objectId this
    # handle can accept: `Runtime.callFunctionOn` refuses an argument whose
    # objectId belongs to a different JS world than the target object's.
    context_id: int | None


@dataclass(frozen=True, slots=True)
class ResolvedElement:
    """An element handle plus the frame it lives in and a disambiguation note."""

    object_id: str
    note: str  # "" or "N matches, 1 visible"
    # None for the top frame, else the child frameId it resolved in.  Every
    # `call_engine()` acting on this element must pass it back:
    # `Runtime.callFunctionOn` refuses a receiver/argument pair from different
    # JS worlds.
    frame_id: str | None = None


async def ensure_engine(tab: Tab, frame_id: str | None = None) -> EngineHandle:
    """Ensure an engine instance is injected into `frame_id` (None: top frame).

    A child frame only gets the isolated-world tier: main-world fallback
    needs that frame's own default Runtime execution context, which requires
    tracking `Runtime.executionContextCreated`/`auxData.frameId` (not done
    here, v1).  An isolated world is granted in a cross-origin same-process
    child too, the case that motivated child frames, so nothing needs that
    bookkeeping.  `grantUniveralAccess` does not lift the same-origin policy
    there: `parent.document` is still a SecurityError.
    """
    cdp = tab._session
    if frame_id in cdp._injected:
        return cdp._injected[frame_id]
    async with cdp._injected_lock:
        if frame_id in cdp._injected:
            return cdp._injected[frame_id]
        context_id: int | None = None
        target_frame_id = frame_id
        try:
            if target_frame_id is None:
                ft = await tab._exec("Page.getFrameTree")
                target_frame_id = ft["frameTree"]["frame"]["id"]
            world = await tab._exec(
                "Page.createIsolatedWorld",
                {
                    "frameId": target_frame_id,
                    "worldName": UTILITY_WORLD,
                    "grantUniveralAccess": True,
                },
            )
            context_id = world["executionContextId"]
        except Exception as exc:
            if frame_id is not None:
                raise EngineUnavailable(
                    f"cannot inject selector engine into child frame {frame_id}"
                ) from exc
            # Tier 2, top frame only: same engine, main world.  Semantics
            # identical; only tamper-isolation is lost.
            context_id = None
        seq = next(_engine_seq)
        params: dict[str, Any] = {
            "expression": _bootstrap(seq),
            "returnByValue": False,
        }
        if context_id is not None:
            params["contextId"] = context_id
        try:
            result = await tab._exec("Runtime.evaluate", params)
        except Exception as exc:
            raise EngineUnavailable(
                f"cannot inject selector engine into {tab.url or tab.target_id}: "
                f"{exc}; use tab.js() or coordinate click(x, y) on this page"
            ) from exc
        if "exceptionDetails" in result or "objectId" not in result.get("result", {}):
            detail = result.get("exceptionDetails", {}).get("text", "no objectId")
            raise EngineUnavailable(
                f"selector engine failed to evaluate on {tab.url or tab.target_id}: "
                f"{detail}; use tab.js() or coordinate click(x, y) on this page"
            )
        handle = EngineHandle(
            object_id=result["result"]["objectId"],
            world="utility" if context_id is not None else "main",
            context_id=context_id,
        )
        cdp._injected[frame_id] = handle
        if frame_id is None:
            cdp._ref_seqs.add(seq)
        return handle


def _bootstrap(frame_seq: int) -> str:
    """Build the JS expression that instantiates a fresh InjectedScript."""
    options = json.dumps(
        {
            "isUnderTest": False,
            "sdkLanguage": "javascript",
            "frameSeq": frame_seq,
            "testIdAttributeName": "data-testid",
            "stableRafCount": 1,
            "browserName": "chromium",
            "isUtilityWorld": True,
            "customEngines": [],
        }
    )
    # dom.ts:injectedScript() shape.  With the builtin-free __export prefix,
    # `module.exports.InjectedScript` is a lazy getter, hence the double call.
    return (
        "(() => { const module = {};\n"
        + SOURCE
        + f"\nreturn new (module.exports.InjectedScript())(globalThis, {options}); }})()"
    )


def invalidate(cdp: Any) -> None:
    """Drop every cached engine handle; the next selector call re-instantiates."""
    cdp._injected = {}


async def call_engine(
    tab: Tab,
    fn_decl: str,
    args: list[dict],
    *,
    frame_id: str | None = None,
    await_promise: bool = False,
    return_by_value: bool = True,
    timeout: float = 30,
    user_gesture: bool = False,
) -> dict:
    """`Runtime.callFunctionOn` against a frame's engine handle, re-ensuring once on staleness.

    `user_gesture` runs the call with transient user activation, as a trusted
    click would grant: what Chrome's popup blocker and autoplay policy check.

    `frame_id` must match the frame any `{"objectId": ...}` argument (e.g. a
    `ResolvedElement`) was resolved in.  The receiver and every objectId
    argument must share one JS world.

    `args` entries are CDP CallArguments (`{"value": ...}` or `{"objectId": ...}`).
    Returns the raw CDP response (caller inspects result/exceptionDetails).
    """
    handle = await ensure_engine(tab, frame_id)
    params = {
        "objectId": handle.object_id,
        "functionDeclaration": fn_decl,
        "arguments": args,
        "returnByValue": return_by_value,
        "awaitPromise": await_promise,
    }
    if user_gesture:
        params["userGesture"] = True
    try:
        return await tab._exec("Runtime.callFunctionOn", params, timeout=timeout)
    except RuntimeError as exc:
        if not _is_stale(exc):
            raise
        invalidate(tab._session)
        handle = await ensure_engine(tab, frame_id)
        params["objectId"] = handle.object_id
        return await tab._exec("Runtime.callFunctionOn", params, timeout=timeout)


def _is_stale(exc: Exception) -> bool:
    """True when `exc` indicates a dead execution context or object handle."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _STALE_MARKERS)


# The selection rule, applied to whichever selector in the fallback list
# matches first.  Visibility *ranks* candidates, it does not filter them: a
# match that is present but invisible is still a match (apps routinely keep
# the real control off-screen behind a styled proxy), so a single match is
# used whether or not it is visible, and only genuine ambiguity (multiple
# matches with no single visible winner) errors.  `__repld_note` is an expando
# on this world's element wrapper, so page JS can't see it from the utility
# world; in the main-world tier it is visible but harmless.
_RESOLVE_FN = """
function(selectors) {
  const injected = this;
  let all = [], used = null;
  for (const sel of selectors) {
    const parsed = injected.parseSelector(sel);
    const found = injected.querySelectorAll(parsed, injected.document);
    if (found.length) { all = found; used = parsed; break; }
  }
  if (!all.length) throw new Error("repld:none");
  let el = all[0];
  if (all.length > 1) {
    // Ranked as if this frame were visible (the `true`): a hidden iframe is
    // `_ACTIONABLE_FN`'s refusal to name, not an ambiguity.
    const visible = all.filter(e => injected.elementState(e, "visible", true).matches);
    if (visible.length !== 1)
      throw injected.strictModeViolationError(used, visible.length ? visible : all);
    el = visible[0];
    el.__repld_note = all.length;
  }
  return el;
}
"""


async def find_ref_frame(tab: Tab, selector: object) -> Tab | None:
    """The attached iframe of `tab` that issued the aria-ref in `selector`,
    else None and `tab` resolves the selector itself.

    Either way a dead ref ends in "take a fresh snapshot": a frame's engine
    holds only its last snapshot, and a frame `tab`'s page no longer has
    (removed, or left in the back-forward cache) has no owner there.
    """
    from .tab import Tab

    m = _FRAME_REF.match(selector) if isinstance(selector, str) else None
    if m is None or (browser_session := tab._session.browser_session) is None:
        return None
    for cdp in browser_session._sessions.values():
        if int(m[1]) not in cdp._ref_seqs or cdp.target_info.get("type") != "iframe":
            continue
        owner = await browser_session.find_frame_owner(cdp.chrome_target_id)
        if owner is not None and owner[0] is tab._session:
            return Tab(cdp, cdp.chrome_target_id, tab._port)
        return None
    return None


async def resolve_element(
    tab: Tab,
    selector: str,
    *,
    timeout: float = _RESOLVE_TIMEOUT_S,
    defer_note: bool = False,
) -> ResolvedElement:
    """Strict-resolve a repld selector to an element handle, auto-waiting.

    Raises `AmbiguousSelectorError` immediately on a strict-mode violation (the
    hundredth poll would still be ambiguous), `NotActionableError` (`attached`)
    on not-found after the deadline.
    """
    return await resolve_engine_selectors(
        tab,
        selector_mod.translate_fallbacks(selector),
        selector,
        timeout=timeout,
        defer_note=defer_note,
    )


async def resolve_engine_selectors(
    tab: Tab,
    selectors: list[str],
    describe: str,
    *,
    timeout: float = _RESOLVE_TIMEOUT_S,
    defer_note: bool = False,
) -> ResolvedElement:
    """`resolve_element` over already-translated engine selectors.

    `describe` is the caller-facing name used in errors (the repld form, not
    the engine spelling).

    Searches the top frame plus every child frame (nested same-process
    iframes included, at any depth).  The selector-fallback list is walked in
    priority order, and for each entry every frame is checked before falling
    back to the next entry, so a frame doesn't get to win on a lower-priority
    spelling just because the top frame hasn't been asked yet.
    """
    selector = describe
    deadline = asyncio.get_running_loop().time() + timeout
    is_ref = selector.startswith("aria-ref=")
    while True:
        # A ref only ever lives in a target's top-frame engine instance:
        # `aria_snapshot()` doesn't cross frames (see its docstring), and an
        # attached iframe's ref was routed to its own tab by `find_ref_frame`.
        if is_ref:
            child_ids: list[str] = []
            first_top = await _match_in_frame(
                tab, selectors[0], None, selector, defer_note=defer_note
            )
        else:
            # One round trip for both: the frame tree is only needed once the
            # top frame has been asked, and Chrome answers a session in order.
            child_ids, first_top = await asyncio.gather(
                _child_frame_ids(tab),
                _match_in_frame(
                    tab, selectors[0], None, selector, defer_note=defer_note
                ),
            )
        frame_ids: list[str | None] = [None, *child_ids]
        for i, sel in enumerate(selectors):
            matches: list[ResolvedElement] = []
            for frame_id in frame_ids:
                if i == 0 and frame_id is None:
                    outcome = first_top
                else:
                    outcome = await _match_in_frame(
                        tab, sel, frame_id, selector, defer_note=defer_note
                    )
                if outcome is not None:
                    matches.append(outcome)
            if len(matches) > 1:
                frames_desc = ", ".join(
                    "top" if m.frame_id is None else m.frame_id for m in matches
                )
                raise AmbiguousSelectorError(
                    f"{selector!r} is ambiguous: matched in more than one frame "
                    f"({frames_desc})"
                )
            if matches:
                return matches[0]
        if is_ref:
            # No point polling: a ref only ever resolves against the engine's
            # last-generated snapshot, and waiting can't bring one back.
            raise RuntimeError(
                f"{selector} not found: refs are from the last browser_tree "
                "snapshot and die on navigation/reattach; take a fresh snapshot"
            )
        if asyncio.get_running_loop().time() >= deadline:
            raise NotActionableError(f"Element not found: {selector}", "attached")
        await asyncio.sleep(_POLL_S)


async def _child_frame_ids(tab: Tab) -> list[str]:
    """Every non-top frameId in this target's own frame tree, top-down.

    Includes an OOPIF's frameId too.  `Page.getFrameTree` lists it, but
    `Page.createIsolatedWorld` on it simply fails (wrong process) and
    `ensure_engine` turns that into a skip, same as observe.py's own
    handling of OOPIFs met this way.
    """
    try:
        ft = await tab._exec("Page.getFrameTree")
    except Exception:
        return []
    ids: list[str] = []

    def walk(node: dict) -> None:
        """Collect child frameIds recursively."""
        for child in node.get("childFrames") or []:
            ids.append(child["frame"]["id"])
            walk(child)

    walk(ft.get("frameTree", {}))
    return ids


async def _match_in_frame(
    tab: Tab,
    sel: str,
    frame_id: str | None,
    describe: str,
    *,
    defer_note: bool = False,
) -> ResolvedElement | None:
    """One selector against one frame. Returns a match or None (no match,
    or the frame is not injectable, which has the same disposition).

    A within-frame strict-mode violation raises immediately with the JS
    engine's own candidate digest, same as single-frame resolution always
    has.  Cross-frame ambiguity (one clean match in each of two frames) is a
    separate case the caller detects itself, since neither frame's call
    alone can see the other.

    A child frame failing to inject (an OOPIF's frameId, a frame that
    navigated away mid-search) is expected and skipped like a bare miss; the
    top frame failing to inject is the page-wide `EngineUnavailable` case and
    must propagate, or a genuinely uninjectable page reads as a 2s-late
    "not found" instead of the real error.
    """
    try:
        result = await call_engine(
            tab,
            _RESOLVE_FN,
            [{"value": [sel]}],
            return_by_value=False,
            frame_id=frame_id,
        )
    except EngineUnavailable:
        if frame_id is None:
            raise
        return None
    exc_details = result.get("exceptionDetails")
    if exc_details is None:
        obj = result.get("result", {})
        if defer_note:
            # `__repld_note` stays on the element for `check_actionable` to read.
            return ResolvedElement(
                object_id=obj["objectId"], note="", frame_id=frame_id
            )
        note_r = await call_engine(
            tab,
            "function(el) { const n = el.__repld_note; delete el.__repld_note;"
            " return n || 0; }",
            [{"objectId": obj["objectId"]}],
            frame_id=frame_id,
        )
        n = note_r.get("result", {}).get("value") or 0
        note = f"{n} matches, 1 visible" if n else ""
        return ResolvedElement(object_id=obj["objectId"], note=note, frame_id=frame_id)
    desc = exc_details.get("exception", {}).get("description", "") or exc_details.get(
        "text", ""
    )
    if "strict mode violation" in desc:
        raise AmbiguousSelectorError(f"{describe!r} is ambiguous: {_strip_stack(desc)}")
    if "repld:none" not in desc:
        raise RuntimeError(f"selector {sel!r} failed: {_strip_stack(desc)}")
    return None


def _strip_stack(desc: str) -> str:
    """First lines of a JS error description, without the `    at ...` stack tail."""
    lines = [ln for ln in desc.splitlines() if not ln.lstrip().startswith("at ")]
    return "\n".join(lines).strip()


_EXISTS_FN = """
function(sels) { const injected = this;
  for (const s of sels) {
    if (injected.querySelectorAll(injected.parseSelector(s), injected.document).length)
      return true;
  }
  return false;
}
"""


async def selector_exists(tab: Tab, selector: str) -> bool:
    """One-shot existence check, no strictness, no visibility, no waiting.

    What `ready=` and `wait_for` poll on: "has it appeared", never "is it
    unambiguous".  A ready signal that matched three nodes has still fired.
    Checks every frame like `resolve_element`, so a `wait_for` immediately
    followed by a `click` on the same target agree on "found".
    """
    selectors = selector_mod.translate_fallbacks(selector)
    for frame_id in [None, *await _child_frame_ids(tab)]:
        try:
            result = await call_engine(
                tab, _EXISTS_FN, [{"value": selectors}], frame_id=frame_id
            )
        except EngineUnavailable:
            # Top frame: a genuinely uninjectable page, must propagate (as it
            # did before frame search existed).  Child frame: expected (an
            # OOPIF's frameId, or one that navigated away mid-poll); skip it.
            if frame_id is None:
                raise
            continue
        if result.get("result", {}).get("value"):
            return True
    return False


# `hitAt` is the element under a point of this document, through open shadow
# roots, and `isRelated` whether an event there reaches `target`.
_HIT_JS = """
  const hitAt = (doc, x, y) => {
    let hit = doc.elementFromPoint(x, y);
    while (hit && hit.shadowRoot) {
      const inner = hit.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === hit) break;
      hit = inner;
    }
    return hit;
  };
  const isRelated = (target, hit) => target === hit || target.contains(hit) || hit.contains(target);
"""


# Also collects the `__repld_note` expando a `defer_note` resolve left behind:
# one call instead of a separate read.  The engine judges visibility inside its
# own document only, so the iframes around it are walked here; `frameElement` is
# null in a cross-origin frame, where `crossOrigin` has `_find_frame_block` ask
# the documents above.  In the main-world tier a page can redefine
# `frameElement` and `parent`, so in an out-of-process iframe's own tab the walk
# may never reach `top`: it is cut at 1000 steps, the most frames Chrome gives a
# page.
#
# `blocked` is a point the mouse cannot reach, which the engine does not check.
# It is an answer to act on only once the element was scrolled to, and not when
# the point is covered in a document `hit_receipt` tests: `element.click()`
# lands there.  Only a measured block counts, so an element with no box
# (`display: contents`), anything that throws and an observer with no
# answer read as reachable.
_ACTIONABLE_FN = (
    """
async function(node, states, pointer, inChildFrame, inOwnTab, scrolled) {"""
    + _HIT_JS
    + """
  const note = node.__repld_note || 0;
  delete node.__repld_note;
  const view = this.window, doc = this.document;
  let frameVisible = true, w = view;
  if (pointer)
    for (let n = 0; frameVisible && n < 1000 && w !== w.top && w.frameElement; w = w.parent, n++)
      frameVisible = this.utils.isElementVisible(w.frameElement);

  // Where `Tab._element_center_of` will put the pointer: `DOM.getContentQuads`
  // gives border boxes, one per line of a wrapped element.
  const center = () => {
    const r = node.getClientRects()[0];
    return [(r.left + r.right) / 2, (r.top + r.bottom) / 2];
  };
  // The observer's root is the tab's viewport, across origins.  The element an
  // event there reaches counts too: the label around a visually hidden input is
  // not clipped, the input is.  An entry with no box is not a measurement.
  const isClipped = ([x, y], entries) =>
    entries.some(({ boundingClientRect: r }) => r.width && r.height)
    && !entries.some(({ intersectionRect: v }) => v.width && v.height
      && x > v.left - 1 && x < v.right + 1 && y > v.top - 1 && y < v.bottom + 1);
  // Chrome gives an out-of-process iframe's own tab every point of the iframe's
  // viewport, also one its parent page clips or keeps off screen.
  const isOutside = ([x, y]) => x < 0 || y < 0 || x > view.innerWidth || y > view.innerHeight;
  const isBlocked = entries => {
    const at = center();
    if (node.checkVisibility({ contentVisibilityAuto: true })
      && !(inOwnTab ? isOutside(at) : inChildFrame && isClipped(at, entries))) return false;
    const hit = scrolled && !inChildFrame && hitAt(doc, ...at);
    return !hit || isRelated(node, hit);
  };
  // One reading in reach is enough: a page that scrolls back has done so by the
  // time the state check has waited out its frames.  So after a scroll that
  // reading ends the wait too, the element having been stable before it.
  let blocked = pointer, io, reach, answer, hasRead = false;
  const reached = new Promise(resolve => { reach = resolve; });
  const answered = new Promise(resolve => { answer = resolve; });
  const read = entries => {
    hasRead = true;
    answer();
    try { blocked = blocked && isBlocked(entries); } catch (e) { blocked = false; }
    if (!blocked) reach();
  };
  if (pointer) try {
    io = new IntersectionObserver(read);
    io.observe(node);
    io.observe(hitAt(doc, ...center()) || node);
  } catch (e) { blocked = false; }
  const waits = [this.checkElementStates(node, states, frameVisible)];
  if (scrolled) waits.push(reached.then(() =>
    this.checkElementStates(node, states.filter(s => s !== "stable"), frameVisible)));
  const state = await Promise.race(waits);
  // Without `stable` among the states nothing has waited for a frame yet.
  if (io && inChildFrame && !state && !hasRead)
    await Promise.race([answered, new Promise(resolve => setTimeout(resolve, 250))]);
  if (io) try {
    const last = io.takeRecords();
    if (last.length || !hasRead) read(last);
    io.disconnect();
  } catch (e) { blocked = false; }
  return { state, note, blocked, crossOrigin: pointer && w !== w.top };
}
"""
)


async def check_actionable(
    tab: Tab,
    el: ResolvedElement,
    states: tuple[str, ...],
    *,
    selector: str = "",
    timeout: float = _ACTIONABLE_TIMEOUT_S,
    pointer: bool = True,
) -> ResolvedElement:
    """Wait until the element passes every state check, or raise naming the miss.

    `checkElementStates` answers a moving element at once (`stable` resolves
    after `stableRafCount` same-position frames or false on movement), so the
    poll and its bound live here; `_check_states` bounds the one open-ended
    case, a frame Chrome does not render.  Runs inside `_ensure_front()` and
    collects its pending front probe first: a hidden tab gets no animation
    frames.

    A pointer also needs a point the mouse can reach, which the engine does not
    ask: one an iframe or its ancestors clip, or one in a skipped
    `content-visibility: auto` block, is scrolled to, and at the deadline
    reported as not visible. A page that keeps scrolling back is not refused:
    the action scrolls once more and its event can land before the page does.

    `pointer=False` is for an action that reaches the element without the mouse
    (focus and keys, a property setter): it lands in an iframe its page hides,
    so `visible` then asks about the element in its own document alone.

    Returns `el` with its `note` filled from a `defer_note` resolve.
    """
    await tab._settle_front()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    n = 0
    scrolls = 0
    moved = False
    while True:
        result = await _check_states(
            tab,
            el,
            states,
            selector=selector,
            timeout=timeout,
            pointer=pointer,
            scrolled=scrolls > 0,
        )
        payload = result.get("result", {}).get("value")
        value = payload.get("state") if isinstance(payload, dict) else None
        # The first call consumes the expando; later polls see 0.
        n = (payload.get("note") if isinstance(payload, dict) else 0) or n
        blocked = hidden = False
        if value is None and "exceptionDetails" not in result:
            blocked = payload.get("blocked")
            hidden = (
                not blocked
                and el.frame_id is not None
                and payload.get("crossOrigin")
                and await _is_frame_hidden(tab, el.frame_id)
            )
            # Any element below the fold is moved by the first scroll; only a
            # page that scrolls back has it moved by a later one.
            scrolls_back = blocked and moved and scrolls > 1
            if not (blocked or hidden) or (scrolls_back and loop.time() >= deadline):
                return replace(el, note=f"{n} matches, 1 visible") if n else el
        if value == "error:notconnected":
            raise RuntimeError(
                f"element for {selector!r} detached from the DOM mid-action"
            )
        missing = value.get("missingState") if isinstance(value, dict) else None
        if blocked or hidden:
            missing = "visible"
        # A blocked element is refused only once a scroll has had its chance.
        if loop.time() >= deadline and not (
            blocked and (scrolls == 0 or (moved and scrolls == 1))
        ):
            raise NotActionableError(
                f"element not {missing or 'actionable'} after {timeout:.0f}s: {selector}",
                missing,
            )
        if scrolls or not blocked:
            await asyncio.sleep(_POLL_S)
        if blocked:
            # Every time: a page still loading can push the element away again.
            moved = await _scroll_into_view(tab, el)
            scrolls += 1


async def _check_states(
    tab: Tab,
    el: ResolvedElement,
    states: tuple[str, ...],
    *,
    selector: str,
    timeout: float,
    pointer: bool,
    scrolled: bool,
) -> dict:
    """One `_ACTIONABLE_FN` answer, or `NotRenderedError` saying why none came.

    The stable check waits on `requestAnimationFrame`, and Chrome fires none in
    a hidden tab or in a cross-origin iframe with no part inside the viewport.
    So a call with no answer yet scrolls the element into view, which starts an
    iframe below the fold rendering, and keeps waiting on that same call: it
    has already consumed the `__repld_note` expando.
    """
    call = asyncio.get_running_loop().create_task(
        call_engine(
            tab,
            _ACTIONABLE_FN,
            [
                {"objectId": el.object_id},
                {"value": list(states)},
                {"value": pointer},
                {"value": el.frame_id is not None},
                {"value": tab.type == "iframe"},
                {"value": scrolled},
            ],
            frame_id=el.frame_id,
            await_promise=True,
        ),
        name="repld-actionable",
    )
    try:
        done, _ = await asyncio.wait({call}, timeout=_FRAME_GRACE_S)
        if done:
            return call.result()
        await _scroll_into_view(tab, el)
        done, _ = await asyncio.wait({call}, timeout=timeout)
        if done:
            return call.result()
        # Answered only once the main thread is free, so a busy page is waited
        # out here (or raises `RendererBusyError`), not reported as unrendered.
        probe = await call_engine(
            tab,
            "function() { return this.document.visibilityState; }",
            [],
            frame_id=el.frame_id,
        )
        done, _ = await asyncio.wait({call}, timeout=_FRAME_GRACE_S)
        if done:
            return call.result()
    finally:
        if not call.done():
            call.cancel()
        elif not call.cancelled():
            call.exception()  # retrieved, or asyncio reports it as unhandled
    if probe.get("result", {}).get("value") == "hidden":
        cause = "hidden_tab"
        why = (
            "is not being rendered by Chrome: its tab is hidden; bring the tab "
            "to the front"
        )
    elif (el.frame_id is not None or tab.type == "iframe") and await _is_frame_clipped(
        tab, el
    ):
        cause = "clipped_iframe"
        why = (
            "is not being rendered by Chrome: its iframe is clipped or hidden in "
            "the parent page and scrolling did not reveal it; reveal it there, or "
            "act through tab.js()"
        )
    else:
        cause = "slow_paint"
        why = (
            "did not get the two painted frames the check needs in that time; "
            "the page may be painting very slowly"
        )
    raise NotRenderedError(
        f"element not stable after {timeout:g}s: {selector} {why}", cause
    )


async def _scroll_into_view(tab: Tab, el: ResolvedElement) -> bool:
    """Scroll the element into view and say whether that moved it.

    One with no layout object stays put, for the caller to report.
    """
    target = {"objectId": el.object_id}
    # Sent together: a page that scrolls back has no round trip to do it in.
    before, scroll, after = await asyncio.gather(
        tab._exec("DOM.getContentQuads", target),
        tab._exec("DOM.scrollIntoViewIfNeeded", target),
        tab._exec("DOM.getContentQuads", target),
        return_exceptions=True,
    )
    for answer in (before, scroll, after):
        if isinstance(answer, BaseException) and not isinstance(answer, RuntimeError):
            raise answer
    return isinstance(before, dict) and isinstance(after, dict) and before != after


_FRAME_HIDDEN_FN = "function(frame) { return !this.utils.isElementVisible(frame); }"


async def _is_frame_hidden(tab: Tab, frame_id: str) -> bool:
    """True when this iframe or one around it is hidden by its page.

    Asked in each parent's own engine, since a cross-origin document cannot see
    its iframe element. An iframe that cannot be asked about counts as visible:
    only a measured block refuses an action. Four round trips at any depth.
    """
    try:
        tree = (await tab._exec("Page.getFrameTree"))["frameTree"]
    except RuntimeError, KeyError:
        return False
    top = tree["frame"]["id"]
    parents: dict[str, str] = {}
    pending = [tree]
    while pending:
        node = pending.pop()
        for child in node.get("childFrames") or []:
            parents[child["frame"]["id"]] = node["frame"]["id"]
            pending.append(child)

    async def ask(child: str, parent: str) -> bool:
        parent_id = None if parent == top else parent
        try:
            owner = await tab._exec("DOM.getFrameOwner", {"frameId": child})
            handle = await ensure_engine(tab, parent_id)
            params = {"backendNodeId": owner["backendNodeId"]}
            if handle.context_id is not None:
                params["executionContextId"] = handle.context_id
            node = await tab._exec("DOM.resolveNode", params)
            result = await call_engine(
                tab,
                _FRAME_HIDDEN_FN,
                [{"objectId": node["object"]["objectId"]}],
                frame_id=parent_id,
            )
        except RuntimeError, KeyError:
            return False
        return result["result"].get("value") is True

    asks = []
    while frame_id in parents:
        asks.append(ask(frame_id, parents[frame_id]))
        frame_id = parents[frame_id]
    return any(await asyncio.gather(*asks))


# Runs on the iframe element in its parent document. Geometry only, so it
# answers on a page that paints no frames; `checkVisibility` covers
# `display: none`, `visibility: hidden` and `content-visibility`.
_FRAME_IN_VIEW_FN = """
function() {
  if (!this.checkVisibility({visibilityProperty: true})) return false;
  const win = this.ownerDocument.defaultView;
  const r = this.getBoundingClientRect();
  let l = Math.max(r.left, 0), t = Math.max(r.top, 0);
  let rt = Math.min(r.right, win.innerWidth), b = Math.min(r.bottom, win.innerHeight);
  for (let p = this.parentElement; p; p = p.parentElement) {
    const s = win.getComputedStyle(p);
    if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
    const q = p.getBoundingClientRect();
    l = Math.max(l, q.left); t = Math.max(t, q.top);
    rt = Math.min(rt, q.right); b = Math.min(b, q.bottom);
  }
  return rt > l && b > t;
}
"""


async def _is_frame_clipped(tab: Tab, el: ResolvedElement) -> bool:
    """True when the iframe holding `el` shows no part of itself in its parent.

    An in-process frame's owner is in `tab`'s own session; an out-of-process
    frame's is in its parent target's, which `find_frame_owner` locates. An
    owner that cannot be found or measured reads as clipped.
    """
    try:
        if el.frame_id is not None:
            cdp = tab._session
            owner = await cdp.execute("DOM.getFrameOwner", {"frameId": el.frame_id})
            backend_id = owner["backendNodeId"]
        else:
            browser_session = tab._session.browser_session
            found = (
                await browser_session.find_frame_owner(tab._chrome_target_id)
                if browser_session is not None
                else None
            )
            if found is None:
                return True
            cdp, backend_id = found
        node = await cdp.execute("DOM.resolveNode", {"backendNodeId": backend_id})
        result = await cdp.execute(
            "Runtime.callFunctionOn",
            {
                "objectId": node["object"]["objectId"],
                "functionDeclaration": _FRAME_IN_VIEW_FN,
                "returnByValue": True,
            },
        )
    except RuntimeError, KeyError:
        return True
    return result.get("result", {}).get("value") is not True


async def resolve_actionable(
    tab: Tab,
    selector: str,
    states: tuple[str, ...],
    *,
    timeout: float | None = None,
    pointer: bool = True,
) -> ResolvedElement:
    """Strict-resolve `selector`, then `check_actionable`, with the note read folded in."""
    kw = {} if timeout is None else {"timeout": timeout}
    el = await resolve_element(tab, selector, defer_note=True, **kw)
    return await check_actionable(
        tab, el, states, selector=selector, pointer=pointer, **kw
    )


# Pre-dispatch hit test: "what will this click land on" is the honest receipt;
# the post-dispatch DOM may already be re-rendered by the click's own handlers.
_RECEIPT_FN = (
    "function(target, x, y) {"
    + _HIT_JS
    + """
  const injected = this;
  const hit = hitAt(injected.document, x, y);
  const related = !!hit && isRelated(target, hit);
  const desc = el => {
    let sel = "";
    try { sel = injected.generateSelectorSimple(el); } catch (e) {}
    let preview = "";
    try { preview = injected.previewNode(el); } catch (e) { preview = String(el); }
    return { preview, sel };
  };
  return { related, target: desc(target), hit: hit ? desc(hit) : null };
}
"""
)


async def hit_receipt(tab: Tab, el: ResolvedElement, x: float, y: float) -> dict:
    """`{related, target: {preview, sel}, hit: {preview, sel}|None}` for (x, y).

    (x, y) come from `DOM.getContentQuads` and are top-frame-viewport-relative;
    `elementFromPoint` inside a child frame's own document wants coordinates
    relative to *that* frame instead, which would need each ancestor
    iframe's own offset composed in.  Not done here, so a child-frame
    element skips the hit test and is trusted outright, same as the existing
    default below for a hit test that errors.
    """
    if el.frame_id is not None:
        return {"related": True, "target": {"preview": "", "sel": ""}, "hit": None}
    result = await call_engine(
        tab,
        _RECEIPT_FN,
        [{"objectId": el.object_id}, {"value": x}, {"value": y}],
    )
    if "exceptionDetails" in result:
        return {"related": True, "target": {"preview": "", "sel": ""}, "hit": None}
    value = result.get("result", {}).get("value") or {
        "related": True,
        "target": {"preview": "", "sel": ""},
        "hit": None,
    }
    for entry in (value.get("target"), value.get("hit")):
        if entry and entry.get("sel"):
            entry["sel"] = _to_repld_selector(entry["sel"])
    return value


_INTERNAL_SEGMENT = re.compile(
    r'^internal:(role)=(\w+)\[name="(.*)"[si]?\]$'
    r'|^internal:(text)="(.*)"[si]?$'
    r'|^internal:(label)="(.*)"[si]?$'
    r"|^internal:(?:testid|attr)=(\[.+\])$"
)


def _to_repld_selector(sel: str) -> str:
    """Best-effort rewrite of a generated engine selector into repld grammar,
    so a receipt's selector can be pasted straight back into `click`/`type_text`.
    Chain segments that don't map (`nth=`, `xpath=`) are left in engine spelling;
    honest beats reusable.
    """
    parts = []
    for seg in sel.split(" >> "):
        m = _INTERNAL_SEGMENT.match(seg)
        if not m:
            parts.append(seg)
            continue
        if m.group(1):
            seg = f'role={m.group(2)}[name="{m.group(3)}"]'
        elif m.group(4):
            seg = f"text={m.group(5)}"
        elif m.group(6):
            seg = f"label={m.group(7)}"
        else:
            seg = m.group(8)
        parts.append(seg)
    return " >> ".join(parts)


# The 'ai' mode prints a link relative to the document's base.  The reader knows
# that base from the tab's URL, except in a frame, under a `<base href>` and in
# an `about:blank` popup (its opener's base), where a `/baseURI` line
# (Playwright's own spelling) opens the snapshot.
_SNAPSHOT_FN = """
function(el) {
  const doc = this.document;
  const text = this.ariaSnapshot(el || doc.documentElement, { mode: "ai" });
  const bare = url => url.split("#")[0];
  const inferable = this.window === this.window.top && bare(doc.baseURI) === bare(doc.URL);
  if (inferable || !text.includes("- /url: ") || !/^https?:/.test(doc.baseURI)) return text;
  return "- /baseURI: " + doc.baseURI + "\\n" + text;
}
"""


async def aria_snapshot(tab: Tab) -> str:
    """Playwright `ariaSnapshot` in 'ai' mode: YAML with `[ref=...]` handles."""
    result = await call_engine(tab, _SNAPSHOT_FN, [])
    if "exceptionDetails" in result:
        detail = result["exceptionDetails"].get("exception", {}).get("description", "")
        raise RuntimeError(f"ariaSnapshot failed: {_strip_stack(detail)}")
    return result.get("result", {}).get("value") or ""


async def scoped_aria_snapshot(tab: Tab, backend_node_id: int) -> str:
    """ariaSnapshot rooted at one DOM node instead of the whole document.

    For turning a `DOM.getNodeForLocation` hit into a real, click-able
    `[ref=...]` handle: resolves the backend node into the engine's own world
    first (`DOM.resolveNode`'s default target is the main-world context, which
    `Runtime.callFunctionOn` rejects as an argument when the engine itself is
    in the isolated utility world, confirmed live: "Argument should belong
    to the same JavaScript world as target object").  The same `ariaSnapshot`
    call `aria_snapshot()` makes, just scoped, so refs land in the same live
    map and resolve via `aria-ref=eN` exactly like a full-page snapshot's.
    """
    handle = await ensure_engine(tab)
    params: dict[str, Any] = {"backendNodeId": backend_node_id}
    if handle.context_id is not None:
        params["executionContextId"] = handle.context_id
    resolved = await tab._exec("DOM.resolveNode", params)
    object_id = resolved.get("object", {}).get("objectId")
    if object_id is None:
        raise RuntimeError(f"could not resolve backendNodeId {backend_node_id}")
    result = await call_engine(tab, _SNAPSHOT_FN, [{"objectId": object_id}])
    if "exceptionDetails" in result:
        detail = result["exceptionDetails"].get("exception", {}).get("description", "")
        raise RuntimeError(f"ariaSnapshot failed: {_strip_stack(detail)}")
    return result.get("result", {}).get("value") or ""


async def read_value(tab: Tab, el: ResolvedElement) -> str:
    """Read the current `value` (inputs) or `textContent` (everything else)."""
    result = await call_engine(
        tab,
        "function(el) { if ('value' in el) return String(el.value);"
        " return el.textContent || ''; }",
        [{"objectId": el.object_id}],
        frame_id=el.frame_id,
    )
    return result.get("result", {}).get("value") or ""


# The native-setter fallback for framework-controlled inputs.  Works from the
# utility world *because* worlds don't share instance-level property
# descriptors: React's _valueTracker patch lives on the main world's wrapper
# and is invisible here, so this reaches the pristine prototype accessor; the
# DOM value itself is world-independent, and the dispatched events cross
# worlds, so React's main-world listeners see an input whose value changed.
_SET_VALUE_FN = """
function(el, text) {
  const win = el.ownerDocument.defaultView;
  const proto = el instanceof win.HTMLTextAreaElement
    ? win.HTMLTextAreaElement.prototype
    : el instanceof win.HTMLInputElement
      ? win.HTMLInputElement.prototype
      : null;
  if (proto) {
    const desc = win.Object.getOwnPropertyDescriptor(proto, "value");
    if (desc && desc.set) desc.set.call(el, text); else el.value = text;
  } else if (el.isContentEditable) {
    el.textContent = text;
  }
  el.dispatchEvent(new win.Event("input", { bubbles: true }));
  el.dispatchEvent(new win.Event("change", { bubbles: true }));
}
"""


async def set_value_native(tab: Tab, el: ResolvedElement, text: str) -> None:
    """Set the element's value through the pristine prototype setter, bypassing frameworks."""
    await call_engine(
        tab,
        _SET_VALUE_FN,
        [{"objectId": el.object_id}, {"value": text}],
        frame_id=el.frame_id,
    )


# Same prototype-setter rationale as `_SET_VALUE_FN`, for `<select>`.
_SELECT_NATIVE_FN = """
function(el, option) {
  const win = el.ownerDocument.defaultView;
  const opts = Array.from(el.options);
  let target = opts.find(o => (o.label || o.textContent || "").trim() === option);
  if (!target) target = opts.find(o => o.value === option);
  if (!target)
    return { ok: false,
             options: opts.slice(0, 20).map(o => (o.label || o.textContent || "").trim()) };
  const desc = win.Object.getOwnPropertyDescriptor(win.HTMLSelectElement.prototype, "value");
  if (desc && desc.set) desc.set.call(el, target.value); else el.value = target.value;
  el.dispatchEvent(new win.Event("input", { bubbles: true }));
  el.dispatchEvent(new win.Event("change", { bubbles: true }));
  return { ok: true };
}
"""


async def select_native(tab: Tab, el: ResolvedElement, option: str) -> dict:
    """Set a native `<select>` by option label (else value). `{ok}` or `{ok: False, options}`."""
    result = await call_engine(
        tab,
        _SELECT_NATIVE_FN,
        [{"objectId": el.object_id}, {"value": option}],
        frame_id=el.frame_id,
    )
    return result.get("result", {}).get("value") or {"ok": False, "options": []}


async def list_option_names(
    tab: Tab, limit: int = 20, *, frame_id: str | None = None
) -> list[str]:
    """Accessible names of the visible `role=option` elements.

    The digest that makes a `select_option` miss actionable.  `frame_id`:
    the frame the dropdown's trigger element resolved in, since that's where
    its listbox renders too.
    """
    result = await call_engine(
        tab,
        "function(limit) { const injected = this;"
        " const els = injected.querySelectorAll("
        "   injected.parseSelector('role=option'), injected.document);"
        " return els.slice(0, limit).map(e => {"
        "   try { return injected.utils.getElementAccessibleNameText(e, false); }"
        "   catch (err) { return (e.textContent || '').trim(); } }); }",
        [{"value": limit}],
        frame_id=frame_id,
    )
    return result.get("result", {}).get("value") or []


# Observation DOM watch.  The AX diff misses purely presentational reveals
# (SVG ports mounting on hover render no AX nodes), so `pre_observe` arms a
# `MutationObserver` and `post_observe` reads it back when the AX diff came up
# empty.  Lives on this world's `globalThis`: in the utility-world tier the
# page can't see or tamper with it, and it dies with the document.  A
# navigation between arm and read simply reads back null.  The arm's token
# guards the read: a page restored from the back/forward cache still holds a
# watch armed before it was left, which must not read as this arm's.
_DOM_WATCH_START = """
function(token) {
  const w = globalThis;
  if (w.__repld_domwatch) { try { w.__repld_domwatch.mo.disconnect(); } catch (e) {} }
  const rec = { added: 0, removed: 0, samples: [] };
  const desc = n => {
    const t = n.getAttribute && n.getAttribute('data-testid');
    if (t) return '[data-testid=' + t + ']';
    if (n.id) return '#' + n.id;
    return '<' + (n.tagName || '?').toLowerCase() + '>';
  };
  const mo = new MutationObserver(muts => {
    for (const m of muts) {
      for (const n of m.addedNodes) if (n.nodeType === 1) {
        rec.added += 1 + (n.querySelectorAll ? n.querySelectorAll('*').length : 0);
        if (rec.samples.length < 8) rec.samples.push(desc(n));
      }
      for (const n of m.removedNodes) if (n.nodeType === 1)
        rec.removed += 1 + (n.querySelectorAll ? n.querySelectorAll('*').length : 0);
    }
  });
  mo.observe(this.document.documentElement, { childList: true, subtree: true });
  w.__repld_domwatch = { mo, rec, token };
}
"""

_DOM_WATCH_READ = """
function(token) {
  const w = globalThis;
  const dw = w.__repld_domwatch;
  if (!dw) return null;
  try { dw.mo.disconnect(); } catch (e) {}
  w.__repld_domwatch = null;
  return dw.token === token ? dw.rec : null;
}
"""


async def start_dom_watch(tab: Tab) -> str | None:
    """Arm the observation DOM watch, returning the token `read_dom_watch`
    takes.  None when the engine can't inject."""
    token = os.urandom(8).hex()
    try:
        result = await call_engine(tab, _DOM_WATCH_START, [{"value": token}])
    except Exception:
        return None
    return None if "exceptionDetails" in result else token


async def read_dom_watch(tab: Tab, token: str) -> dict | None:
    """`{added, removed, samples}` recorded since the `start_dom_watch` that
    returned `token`, or None when that watch is not in this document."""
    try:
        result = await call_engine(tab, _DOM_WATCH_READ, [{"value": token}])
    except Exception:
        return None
    value = result.get("result", {}).get("value")
    return value if isinstance(value, dict) else None


async def describe_element(tab: Tab, el: ResolvedElement) -> tuple[str, str]:
    """(preview, generated selector) for receipts and error digests."""
    result = await call_engine(
        tab,
        "function(el) { let sel = '';"
        " try { sel = this.generateSelectorSimple(el); } catch (e) {}"
        " let preview = ''; try { preview = this.previewNode(el); }"
        " catch (e) { preview = String(el); }"
        " return { preview, sel }; }",
        [{"objectId": el.object_id}],
        frame_id=el.frame_id,
    )
    value = result.get("result", {}).get("value") or {}
    return value.get("preview", ""), _to_repld_selector(value.get("sel", ""))
