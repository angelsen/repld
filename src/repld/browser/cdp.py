"""Per-target DuckDB event store and CDP session multiplexer.

`CDPSession` owns an in-memory DuckDB written synchronously on the asyncio
loop (microsecond inserts, FIFO-pruned at 50k events), the in-flight request
map that `observe.settle` reads, the action window that routes pushes to
their owner, and the native-prompt policy (dialog, file chooser, HTTP auth).

Module order: streaming predicates, console-error dedup, controls observation,
push helpers, native-prompt handlers (dialog, file chooser, auth), error
builders, then `CDPSession` itself (init, schema, routing, action window,
mode, command execution, event handling, query interface, cleanup).
"""

import asyncio
import collections
import contextlib
import contextvars
import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, NamedTuple

from .. import bg, tasks
from ..channel import push_channel
from ..loopguard import LoopOwned, loop_only, on_loop
from . import screencast
from .har import _create_views

if TYPE_CHECKING:
    from ..ipc import Session

__all__ = ["CDPSession"]

logger = logging.getLogger(__name__)

# The store holds between `GENERATION_EVENTS` and `MAX_EVENTS` rows: two
# generation tables, the older dropped whole when the newer fills.
MAX_EVENTS = 50_000
GENERATION_EVENTS = MAX_EVENTS // 2

# Entries a tab's `_dialog_log` keeps (`_log_dialog`).
_DIALOG_LOG_MAX = 500

# Backstop for requests that never report a terminal event. The bound that
# matters is the longest deadline any *caller* gives settle, not the 5s default
# on `observe.settle` itself (nothing passes that). The real ceiling is
# `browser_dispatch._SETTLE_NAVIGATION_S` (8s, for navigate/open); this sits
# well clear of it, so an entry is only ever evicted long after any settle that
# could legitimately have been waiting on it. Raise it if that ceiling rises.
_INFLIGHT_MAX_AGE = 60.0

# How long the browser process gets to answer once a page-served command has timed out.
_BUSY_PROBE_S = 5.0

# CDP methods that need the renderer, which an open JS dialog blocks.
_RENDERER_BOUND = (
    "Input.",
    "Runtime.evaluate",
    "Runtime.callFunctionOn",
    "Page.navigate",
    "Page.reload",
)

# The only commands that can revive a crashed tab.
_CRASH_RECOVERY = ("Page.navigate", "Page.reload")

# Domains served by the browser process, so they still answer on a crashed tab.
# An allowlist: a new renderer-bound domain must fail fast, not ride out 30s.
_CRASH_SAFE = ("Target.", "Browser.", "Fetch.", "Inspector.")


def crash_blocks(method: str) -> bool:
    """True for a command a crashed renderer can never answer."""
    return not method.startswith(_CRASH_SAFE) and method not in _CRASH_RECOVERY


# Response mime types whose body stays open by design: the response has
# arrived, and waiting for `loadingFinished` means waiting for the stream to
# end. `_UNBOUNDED_MIME_TYPES` count only without a Content-Length: an endless
# `fetch()` of octet-stream frames looks like that, a download does not.
_STREAMING_MIME_TYPES = ("text/event-stream",)
_UNBOUNDED_MIME_TYPES = (
    "application/octet-stream",
    "multipart/x-mixed-replace",
    "application/x-ndjson",
    "application/jsonl",
)


def is_endless(content_type: str, has_length: bool) -> bool:
    """True for a response body that may never end. One rule for both
    consumers: `_handle_event` stops counting it as inflight, and
    `capture._should_capture_body` never calls `Fetch.getResponseBody` on it,
    which blocks until the body closes and leaves the page's response paused."""
    mime = content_type.split(";")[0].strip().lower()
    if mime in _STREAMING_MIME_TYPES:
        return True
    return not has_length and mime in _UNBOUNDED_MIME_TYPES


def _is_streaming(params: dict) -> bool:
    """True when a `Network.responseReceived` event describes an endless body."""
    response = params.get("response") or {}
    headers = response.get("headers") or {}
    has_length = any(k.lower() == "content-length" for k in headers)
    return is_endless(response.get("mimeType") or "", has_length)


# ---------------------------------------------------------------------------
# Console error suppress + cross-tab dedup
# ---------------------------------------------------------------------------

_suppress_patterns: set[str] = set()

# URL globs exempted from Fetch interception entirely on matching tabs
# (browser.no_capture), not just body capture: the round trip every paused
# request takes through the kernel's event loop is enough latency on its own
# to break a timing-sensitive page, with no network-level symptom at all (a
# blank page + JS error killed ExtJS 6's eval-based class loader on one real
# target). Also covers Chrome's Fetch.continueResponse/fulfillRequest replay
# path applying CORB/ORB more strictly than a natively-fetched response,
# which false-positives as a CORS block on same-origin resources from
# servers with no CORS/CORP headers (old embedded-device admin UIs are the
# common case).
_no_capture_patterns: set[str] = set()

_DEDUP_WINDOW = 2.0  # seconds; collapse rapid bursts
# How long after a Tab input method returns its tab still counts as acted on:
# Page.fileChooserOpened and Browser.downloadWillBegin land after the click's
# CDP ack, and a click handler's first console.error later still.
ACTION_GRACE_S = float(os.environ.get("REPLD_BROWSER_ACTION_GRACE_S", "1.5"))
_HINT_WINDOW = 30.0  # seconds; track recurring errors for suppress hint
_HINT_THRESHOLD = 3  # show hint after this many pushes in the hint window


class _DedupEntry:
    """One pending console-error dedup window, keyed by error text."""

    __slots__ = ("count", "meta", "session", "text")

    def __init__(self, text: str, meta: dict, session: Session | None = None) -> None:
        """Hold the first push's text and meta; `count` tracks duplicates."""
        self.count = 0
        self.text = text
        self.meta = meta
        self.session = session


_dedup_pending: dict[str, _DedupEntry] = {}


# key to how many times this error has been seen inside `_HINT_WINDOW`. A
# `__slots__` class wrapping the one int bought nothing: the counter is only
# ever incremented and compared, and `_flush_dedup` had to build a throwaway
# instance just to serve as a `dict.get` default.
_hint_counts: dict[str, int] = {}


def _expire_hint(key: str) -> None:
    """Remove a hint counter after its window elapses."""
    _hint_counts.pop(key, None)


def _track_hint(key: str, loop: asyncio.AbstractEventLoop) -> bool:
    """Increment hint counter, return True if hint should be shown."""
    if key not in _hint_counts:
        loop.call_later(_HINT_WINDOW, _expire_hint, key)
        _hint_counts[key] = 0
    _hint_counts[key] += 1
    return _hint_counts[key] >= _HINT_THRESHOLD


_SUPPRESS_HINT = ' (browser.suppress("...") to mute)'


def _is_suppressed(text: str) -> bool:
    """True when `text` matches any active suppress pattern."""
    return any(pat in text for pat in _suppress_patterns)


def _flush_dedup(key: str) -> None:
    """Emit the collapsed count for one dedup window, then drop it."""
    entry = _dedup_pending.pop(key, None)
    if entry is None or entry.count == 0:
        return
    try:
        total = entry.count + 1
        msg = f"{entry.text} (x{total} tabs)"
        if _hint_counts.get(key, 0) >= _HINT_THRESHOLD:
            msg += _SUPPRESS_HINT
        push_channel(msg, entry.meta, session=entry.session)
    except Exception:
        pass


def _dedup_push(
    text: str,
    meta: dict,
    dedup_key: str,
    loop: asyncio.AbstractEventLoop | None,
    session: Session | None = None,
) -> None:
    """Push a console error, collapsing duplicates within `_DEDUP_WINDOW`.

    With no loop the dedup window cannot be scheduled, so the push goes out
    immediately. Unreachable today (`BrowserSession.attach` always passes the
    running loop), spelled out so the no-loop path degrades to noise rather
    than silence.
    """
    if loop is None:
        # Both windows below are opened by registering a dict entry and closed
        # only by a `call_later` callback. With no loop to schedule one, the
        # entry would never be flushed or expired, and since the first branch
        # collapses into an existing entry and returns, this would be the last
        # time this error text was ever reported (silence, from an error
        # reporter, for the rest of the session). Degrade to no dedup instead:
        # noisier is the right direction to fail in here.
        try:
            push_channel(text, meta, session=session)
        except Exception:
            pass
        return

    if dedup_key in _dedup_pending:
        _dedup_pending[dedup_key].count += 1
        _track_hint(dedup_key, loop)
        return

    try:
        show_hint = _track_hint(dedup_key, loop)
        msg = text + _SUPPRESS_HINT if show_hint else text
        push_channel(msg, meta, session=session)
    except Exception:
        return

    loop.call_later(_DEDUP_WINDOW, _flush_dedup, dedup_key)
    _dedup_pending[dedup_key] = _DedupEntry(text, meta, session)


# Regex to strip lone surrogates from JSON strings (DuckDB rejects \uD800-\uDFFF)
# Keeps valid surrogate pairs intact (high \uD800-\uDBFF followed by low \uDC00-\uDFFF)
_LONE_HIGH_SURROGATE = re.compile(
    r"(?<!\\)\\u[dD][89aAbB][0-9a-fA-F]{2}(?!\\u[dD][cCdDeEfF][0-9a-fA-F]{2})"
)
_LONE_LOW_SURROGATE = re.compile(
    r"(?<!\\u[dD][89aAbB][0-9a-fA-F]{2})(?<!\\)\\u[dD][cCdDeEfF][0-9a-fA-F]{2}"
)


def _json_dumps_safe(data: Any) -> str:
    """json.dumps with lone surrogate sanitization for DuckDB compatibility."""
    s = json.dumps(data)
    if "\\ud" in s or "\\uD" in s:
        s = _LONE_HIGH_SURROGATE.sub("", s)
        s = _LONE_LOW_SURROGATE.sub("", s)
    return s


_CONTROLS_PREFIX = "__controls__"
_CONTROLS_STATE_LIMIT = 300  # a before/after preview, not the full state


def _clip_state(text: str) -> str:
    """Truncate a controls state string to a preview length."""
    if len(text) <= _CONTROLS_STATE_LIMIT:
        return text
    return text[:_CONTROLS_STATE_LIMIT] + f"... ({len(text)} chars total)"


def _check_controls_observation(
    params: dict, target_id: str, session: Session | None = None
) -> None:
    """Detect __controls__ console.debug messages and push as channel notifications.

    `session` is `CDPSession.route_to`: the tab's live claim, or None, in
    which case the observation is dropped (nobody asked).
    """
    args = params.get("args", [])
    if session is None or not args or params.get("type") != "debug":
        return
    first = args[0].get("value", "")
    if first != _CONTROLS_PREFIX or len(args) < 2:
        return
    raw = args[1].get("value", "")
    try:
        obs = json.loads(raw)
    except json.JSONDecodeError, TypeError:
        return
    control = obs.get("control", "?")
    action = obs.get("action", "?")
    summary = obs.get("summary", f"{control}.{action}()")
    raw_before = obs.get("stateBefore", "")
    raw_after = obs.get("stateAfter", "")
    # A lesson-shaped (or otherwise large) state can be megabytes; clipped here, matching
    # _push_error_text's text[:300] below, so the line stays a summary, not a dump. Compared
    # before clipping so a diff past char 300 still shows.
    before = _clip_state(raw_before)
    after = _clip_state(raw_after)
    duration = obs.get("duration", 0)
    error = obs.get("error")
    line = f"[controls] {summary}"
    if raw_before != raw_after:
        line += f", state: {before!r} -> {after!r}"
    if duration:
        line += f" ({duration}ms)"
    if error:
        line += f" ERROR: {error}"
    try:
        meta: dict[str, str] = {
            "kind": "controls",
            "control": control,
            "action": action,
            "target": target_id,
        }
        if before:
            meta["stateBefore"] = before
        if after:
            meta["stateAfter"] = after
        push_channel(line, meta, session=session)
    except Exception:
        pass


def _push_error_text(
    text: str,
    target_id: str,
    port: int,
    loop: asyncio.AbstractEventLoop | None,
    session: Session | None = None,
) -> None:
    """Suppression-check, truncate, and dedup-push a console error line."""
    text = text[:300]
    # A tab with no live claim (`route_to` None) tells nobody; session=None
    # would broadcast.
    if not text or session is None or _is_suppressed(text):
        return
    short_id = f"{port}:{target_id[:6].lower()}"
    _dedup_push(
        f"[console:error] {short_id}: {text}",
        {"kind": "console_error", "target": short_id},
        f"{getattr(session, 'claude_session_id', None)}:{text[:100]}",
        loop,
        session,
    )


class DialogPendingError(RuntimeError):
    """A renderer-bound command hit a tab whose human-owned dialog is still open."""


class TabCrashedError(RuntimeError):
    """A renderer-bound command hit a tab whose renderer has crashed."""


class RendererBusyError(TimeoutError):
    """A page-served command timed out while the browser process still answered."""


def _dialog_pending_error(cdp: CDPSession) -> DialogPendingError:
    """Build a `DialogPendingError` describing the open human-owned dialog."""
    d = cdp._open_dialog or {}
    short_id = f"{cdp.port}:{cdp.chrome_target_id[:6].lower()}"
    return DialogPendingError(
        f"{d.get('type', 'dialog')}() {d.get('message', '')!r} is open on shared "
        f"tab {short_id}, waiting for the human; a push reports their answer, "
        "or call browser_dismiss_dialog(target, accept=...) / browser_take(target)"
    )


def _push_tab(
    cdp: CDPSession, text: str, meta: dict, *, in_receipt: bool = False
) -> None:
    """Push a tab event to its live claim (`route_to`); no claim, no push.

    `in_receipt` marks a push the acting call's receipt already carries
    (`_dialog_log`/`_filechooser_log` feeding the observation, or the raised
    unresolved error): inside its action window it is log-only.
    """
    if in_receipt and cdp.in_action:
        logger.debug("folded into receipt: %s", text)
        return
    # push_channel(session=None) is a broadcast; no claim is a drop.
    if (session := cdp.route_to) is not None:
        push_channel(text, meta, session=session)


async def _handle_dialog(cdp: CDPSession, params: dict) -> None:
    """Answer a native JS dialog (alert/confirm/prompt/beforeunload), or leave it.

    An unanswered dialog blocks Chrome's renderer, and the CDP command that
    triggered it (Input.dispatchMouseEvent) hangs up to the 30s watchdog. On
    an `agent` tab repld answers within milliseconds: alert (only option) and
    beforeunload accept; confirm/prompt reject (safe - nothing destructive
    happens). A pinned tab with guard_unload=True rejects the agent's own
    beforeunload too, honoring the pin's "don't navigate away" intent. A pre-armed
    `_dialog_policy` overrides all of this once, then is consumed.

    A dialog outside any agent claim (`taken`, or an action in flight)
    belongs to the human: with no pre-arm and a native dialog UI to show it
    (`hasBrowserHandler`), it is left open and reported by
    `_record_dialog_closed`. Without a browser handler nothing
    could answer it but CDP, so the auto policy applies.
    """
    dialog_type = params.get("type", "")
    message = params.get("message", "")
    call = cdp.window_call

    policy = cdp._dialog_policy
    if policy is not None:
        accept = policy.get("accept", False)
        prompt_text = policy.get("promptText")
        source = "pre-armed"
        cdp._dialog_policy = None
    # Depth, not `in_action`: a dialog the agent's own click opens blocks the
    # click's CDP ack, so it always lands inside the span. Only a timer-fired
    # one reaches the grace tail, and that one is the human's: left open, the
    # push to the tail's origin (`route_to`) says so.
    elif params.get("hasBrowserHandler") and not (cdp.taken or cdp._action_depth > 0):
        _leave_dialog_to_human(cdp, dialog_type, message)
        return
    # Below the human's branch: above it, a human closing a pinned tab is
    # answered "Stay" before they can choose, and the tab cannot be closed.
    elif dialog_type == "beforeunload" and cdp._pinned and cdp._pin_guard_unload:
        accept, prompt_text, source = False, None, "auto"
    else:
        accept = dialog_type in ("alert", "beforeunload")
        prompt_text = None
        source = "auto"

    dismiss_params: dict = {"accept": accept}
    if prompt_text is not None:
        dismiss_params["promptText"] = prompt_text
    try:
        await cdp.execute("Page.handleJavaScriptDialog", dismiss_params)
    except Exception as exc:
        logger.debug("handleJavaScriptDialog failed: %s", exc)
        return

    _log_dialog(
        cdp,
        {
            "type": dialog_type,
            "message": message,
            "accepted": accept,
            "source": source,
            "call": call,
            "at": time.monotonic(),
        },
    )
    if source == "auto" and accept and dialog_type in ("alert", "beforeunload"):
        return  # routine: the observation's `dialog:` line carries it
    short_id = f"{cdp.port}:{cdp.chrome_target_id[:6].lower()}"
    action = "accepted" if accept else "rejected"
    _push_tab(
        cdp,
        f"[dialog:{dialog_type}] {short_id}: {message!r} -> {action} ({source})",
        {
            "kind": "dialog",
            "target": short_id,
            "dialog_type": dialog_type,
            "action": action,
        },
        in_receipt=True,
    )


def _leave_dialog_to_human(cdp: CDPSession, dialog_type: str, message: str) -> None:
    """Record a dialog left for the human and wake in-flight renderer commands."""
    entry = {
        "type": dialog_type,
        "message": message,
        "accepted": None,
        "source": "human",
        "call": None,
        "at": time.monotonic(),
    }
    _log_dialog(cdp, entry)
    cdp._open_dialog = {
        "type": dialog_type,
        "message": message,
        "entry": entry,
        # The Closed push goes to whoever heard about the opening, not to
        # whoever drove the tab in between.
        "session": cdp.route_to,
    }
    # In-flight renderer-bound commands (the click that opened this) can't
    # return until the human answers; wake them instead of riding out 30s.
    for waiter in list(cdp._dialog_waiters):
        if not waiter.done():
            waiter.set_result(None)
    short_id = f"{cdp.port}:{cdp.chrome_target_id[:6].lower()}"
    _push_tab(
        cdp,
        f"[dialog:{dialog_type}] {short_id}: {message!r} -> waiting for the human",
        {
            "kind": "dialog",
            "target": short_id,
            "dialog_type": dialog_type,
            "action": "waiting",
        },
        # Never receipt-carried: inside a span every tab answers its own
        # dialog, so this only runs at depth 0, where there is no receipt.
    )


def _push_tab_crashed(cdp: CDPSession) -> None:
    """Push a `tab_crashed` notification to the tab's live claim."""
    short_id = f"{cdp.port}:{cdp.chrome_target_id[:6].lower()}"
    _push_tab(
        cdp,
        f"[tab_crashed] {short_id}: {cdp.target_info.get('url', '')}",
        {"kind": "tab_crashed", "target": short_id},
    )


def _record_dialog_closed(cdp: CDPSession, params: dict) -> None:
    """Report how a dialog `_leave_dialog_to_human` left open was answered."""
    opened = cdp._open_dialog
    if opened is None:
        return  # repld answered this one itself
    cdp._open_dialog = None
    accepted = bool(params.get("result"))
    by = opened.get("answered_by", "human")
    entry = opened["entry"]
    entry["accepted"] = accepted
    entry["source"] = by
    action = "accepted" if accepted else "rejected"
    short_id = f"{cdp.port}:{cdp.chrome_target_id[:6].lower()}"
    if opened.get("session") is None:
        return  # nobody heard it open; session=None would broadcast
    push_channel(
        f"[dialog:{opened['type']}] {short_id}: {opened['message']!r} "
        f"-> {action} by {by}",
        {
            "kind": "dialog",
            "target": short_id,
            "dialog_type": opened["type"],
            "action": action,
            "answered_by": by,
        },
        session=opened.get("session"),
    )


def _record_filechooser_opened(cdp: CDPSession, params: dict) -> None:
    """Log and announce an unresolved file chooser, called directly from
    `_handle_event` (not through `bg.spawn`).

    Unlike the pre-armed path below, there is no I/O to await here, so this
    stays synchronous on purpose: a JS dialog blocks the renderer (and the
    `Input.dispatch*` that triggered it) until `Page.handleJavaScriptDialog`
    answers it, which serializes dismissal before the triggering call can
    even return. A file chooser is explicitly non-blocking (the click returns
    immediately), so nothing forces a `bg.spawn`ed handler to run before
    `Tab._ensure_front`'s post-click check reads `_filechooser_log`. Found
    live: a raw `tab.click()` through `exec` (no settle step) saw the click
    return with no error, and only after that did the channel push for the
    opened chooser land. The settle step every MCP tool call makes happened
    to buy the spawned task enough time to run first, coincidentally masking
    the race there.
    """
    backend_node_id = params.get("backendNodeId")
    mode = params.get("mode", "selectSingle")
    short_id = f"{cdp.port}:{cdp.chrome_target_id[:6].lower()}"
    if backend_node_id is None:
        # showOpenFilePicker and friends carry no node: nothing set_files can answer.
        _push_tab(
            cdp,
            f"[filechooser] {short_id}: picker API opened (mode={mode}), "
            "no input node, human-only"
            + (
                " (blocked: this tab suppresses native pickers)"
                if cdp.intercepting
                else ""
            ),
            {
                "kind": "filechooser",
                "target": short_id,
                "mode": mode,
                "human_only": True,
            },
        )
        return
    cdp._filechooser_pending = {
        "backend_node_id": backend_node_id,
        "mode": mode,
        "opened_at": time.monotonic(),
    }
    if not cdp.intercepting:
        # The human's picker is open; an agent click here isn't left unresolved.
        _push_tab(
            cdp,
            f"[filechooser] {short_id}: opened (mode={mode}), not intercepted: "
            "the native picker is showing; tab.set_files(paths) still works",
            {
                "kind": "filechooser",
                "target": short_id,
                "mode": mode,
                "intercepted": False,
            },
        )
        return
    cdp._filechooser_log.append(
        {"mode": mode, "resolved": False, "paths": None, "source": "auto"}
    )
    _push_tab(
        cdp,
        f"[filechooser] {short_id}: opened (mode={mode}); "
        "call tab.set_files(paths) or it stays open",
        {"kind": "filechooser", "target": short_id, "mode": mode},
        in_receipt=True,
    )


async def _handle_filechooser(cdp: CDPSession, params: dict) -> None:
    """Resolve a pre-armed file-chooser prompt via `DOM.setFileInputFiles`.

    Only reached when `tab.expect_file_chooser()` armed `_filechooser_policy`.
    An unresolved chooser is recorded synchronously by
    `_record_filechooser_opened` instead, from `_handle_event` directly, so
    it cannot race `Tab._ensure_front`'s check (see that function's docstring).
    """
    backend_node_id = params.get("backendNodeId")
    mode = params.get("mode", "selectSingle")
    short_id = f"{cdp.port}:{cdp.chrome_target_id[:6].lower()}"

    policy = cdp._filechooser_policy
    if policy is None:
        return  # only reached from _handle_event when a policy is armed
    paths = policy.get("paths", [])
    cdp._filechooser_policy = None
    if not cdp.intercepting:
        # expect_file_chooser() intercepted this one picker only.
        await cdp.intercept_file_chooser(False)
    try:
        await cdp.execute(
            "DOM.setFileInputFiles",
            {"files": paths, "backendNodeId": backend_node_id},
        )
    except Exception as exc:
        logger.debug("setFileInputFiles failed: %s", exc)
        return
    cdp._filechooser_log.append(
        {"mode": mode, "resolved": True, "paths": paths, "source": "pre-armed"}
    )
    _push_tab(
        cdp,
        f"[filechooser] {short_id}: opened (mode={mode}) -> "
        f"{len(paths)} file(s) set (pre-armed)",
        {"kind": "filechooser", "target": short_id, "action": "set"},
        in_receipt=True,
    )


def unresolved_filechooser_error(
    filechooser_log: list[dict], start: int = 0
) -> RuntimeError | None:
    """Build the error for an action that opened a file chooser nobody
    resolved, or None if `filechooser_log[start:]` holds no such entry.

    Every unresolved entry raises (unlike `unresolved_dialog_error`, which
    only raises for confirm/prompt). A file chooser has no safe default to
    accept, so "opened, still open" is always worth surfacing rather than
    only when a real decision got guessed.
    """
    for entry in filechooser_log[start:]:
        if not entry["resolved"]:
            return RuntimeError(
                f"file chooser opened (mode={entry['mode']}) and was left "
                "unresolved: call tab.set_files(paths) to select files, "
                "or tab.set_files([]) to cancel it."
            )
    return None


async def _handle_auth(cdp: CDPSession, params: dict) -> None:
    """Resolve, hand back, or report an HTTP Basic/Digest auth challenge.

    Requires `Fetch.enable` with `handleAuthRequests: True` (capture.enable),
    so this only fires on a tab that already has Fetch on (get()/open(), or
    explicit capture); a watch()-attached tab never comes through here. A
    pre-arm answers regardless of who holds the tab. Otherwise the claim
    decides, as in `_handle_dialog`: inside an agent action or on a taken tab
    the challenge is cancelled outright (guessing credentials is worse than a
    clean 401, and CancelAuth is a definite, non-hanging outcome); with no
    agent claim it is the human's, and `Default` returns it to Chrome, which
    holds the request for its own credentials prompt (the headless
    throwaway Chrome included; a Chrome with no login UI cancels).
    """
    request_id = params.get("requestId", "")
    challenge = params.get("authChallenge", {})
    realm = challenge.get("realm", "")
    scheme = challenge.get("scheme", "")
    short_id = f"{cdp.port}:{cdp.chrome_target_id[:6].lower()}"

    policy = cdp._auth_policy
    if policy is not None:
        cdp._auth_policy = None
        response = {
            "response": "ProvideCredentials",
            "username": policy.get("username", ""),
            "password": policy.get("password", ""),
        }
        source = "pre-armed"
    # Depth, not `in_action`, as in `_handle_dialog`: the agent's own
    # navigation is challenged inside its span; a challenge in the tail or
    # later is the human's.
    elif not (cdp.taken or cdp._action_depth > 0):
        response = {"response": "Default"}
        source = "human"
    else:
        response = {"response": "CancelAuth"}
        source = "auto"

    try:
        await cdp.execute(
            "Fetch.continueWithAuth",
            {"requestId": request_id, "authChallengeResponse": response},
        )
    except Exception as exc:
        logger.debug("continueWithAuth failed: %s", exc)
        return

    cdp._auth_log.append(
        {
            "realm": realm,
            "scheme": scheme,
            "resolved": source == "pre-armed",
            "source": source,
        }
    )
    if source == "auto":
        _push_tab(
            cdp,
            f"[auth] {short_id}: {scheme} auth required (realm={realm!r}); "
            "call tab.expect_auth(username, password) before retrying, or it "
            "stays a failed request",
            {"kind": "auth", "target": short_id, "scheme": scheme, "realm": realm},
        )
    elif source == "human":
        _push_tab(
            cdp,
            f"[auth] {short_id}: {scheme} auth required (realm={realm!r}) -> "
            "left to Chrome's own prompt; tab.expect_auth(username, password) "
            "answers the next one",
            {
                "kind": "auth",
                "target": short_id,
                "scheme": scheme,
                "realm": realm,
                "action": "waiting",
            },
        )


# The MCP tool call a coroutine serves, bound by `browser_dispatch._run_async`
# on each of the call's hops to the loop, so that they read as one caller.
tool_call: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "repld_browser_tool_call", default=None
)


def current_call() -> object | None:
    """Whom an action is for: the running cell or `defer()` task's id, else
    the MCP tool call's token, else None (a ticker, other ambient code)."""
    task_id = tasks.current_task_id()
    return task_id if task_id is not None else tool_call.get()


class DialogMark(NamedTuple):
    """Which `_dialog_log` entries an action reads: those since `at` that are
    `call`'s or no one call's. A time and not a log length, so it holds for a
    session that is out of `_sessions` in a redial, and for a log that has
    dropped entries."""

    at: float
    call: object | None


def mark_dialogs() -> DialogMark:
    """The mark of an action the current caller starts now."""
    return DialogMark(time.monotonic(), current_call())


def dialogs_since(dialog_log: Iterable[dict], mark: DialogMark) -> list[dict]:
    """The entries logged since `mark` that are its call's or no one call's."""
    # A copy: `browser_dispatch` reads on the IPC thread while the loop appends.
    return [
        d
        for d in list(dialog_log)
        if d["at"] >= mark.at and (d["call"] is None or d["call"] == mark.call)
    ]


def _log_dialog(cdp: CDPSession, entry: dict) -> None:
    """Append `entry` to the log, held to `_DIALOG_LOG_MAX` entries by dropping
    the oldest earlier one no reader fails on, else the oldest."""
    log = cdp._dialog_log
    log.append(entry)
    if len(log) > _DIALOG_LOG_MAX:
        # Never `entry` itself: `_open_dialog` may hold it, and a reader is owed it.
        older = log[:-1]
        del log[next((i for i, d in enumerate(older) if not _is_rejected_dialog(d)), 0)]


def _is_rejected_dialog(entry: dict) -> bool:
    """Whether the action that opened `entry` failed on it: an auto-rejected
    confirm or prompt. Accepting an alert is never a guess, and beforeunload
    reflects the pin's own `guard_unload`."""
    return entry["source"] == "auto" and entry["type"] in ("confirm", "prompt")


def unresolved_dialog_error(
    dialog_log: Iterable[dict], mark: DialogMark
) -> RuntimeError | None:
    """Build the error for an action whose confirm()/prompt() was
    auto-rejected, or None if `dialogs_since(dialog_log, mark)` holds no such
    entry.

    Shared by Tab's own action methods and browser_dispatch.py's cross-tab
    mutation sweep, each passing the mark it took before its action, so only
    *this* call's dialogs count. Only `_is_rejected_dialog` entries raise.
    """
    for d in dialogs_since(dialog_log, mark):
        if _is_rejected_dialog(d):
            return RuntimeError(
                f"{d['type']}() dialog {d['message']!r} was auto-rejected "
                "(no explicit decision): call browser_dismiss_dialog"
                "(target, accept=true) then repeat the action to accept it."
            )
    return None


def _push_console_error(
    params: dict,
    target_id: str,
    port: int,
    loop: asyncio.AbstractEventLoop | None = None,
    session: Session | None = None,
) -> None:
    """Push console.error messages as channel notifications."""
    parts = []
    for a in params.get("args", []):
        val = (
            a.get("value")
            or a.get("description")
            or a.get("preview", {}).get("description", "")
        )
        if val:
            parts.append(str(val))
    _push_error_text(" ".join(parts), target_id, port, loop, session)


def _push_exception(
    params: dict,
    target_id: str,
    port: int,
    loop: asyncio.AbstractEventLoop | None = None,
    session: Session | None = None,
) -> None:
    """Push uncaught exceptions as channel notifications."""
    details = params.get("exceptionDetails", {})
    exc = details.get("exception", {})
    _push_error_text(
        exc.get("description") or details.get("text", ""),
        target_id,
        port,
        loop,
        session,
    )


class CDPSession:
    """Session-multiplexed CDP client with in-memory DuckDB event storage.

    Routes commands through BrowserSession WebSocket. Stores CDP events
    as-is in DuckDB for minimal overhead and maximum flexibility.
    """

    def __init__(
        self,
        send: Any,  # BrowserSession.execute bound method
        session_id: str,
        target_info: dict,
        port: int,
        loop: asyncio.AbstractEventLoop | None = None,
        send_nowait: Any = None,      # BrowserSession.send_nowait bound method
        browser_session: Any = None,  # owning BrowserSession, for re-attach
    ) -> None:
        """Bind to one Chrome target with its own DuckDB store and CDP channel.

        State is grouped by concern: identity, routing (action window, owner,
        task claim), the event store (DuckDB, counters, in-flight map), Fetch
        capture, native-prompt handlers (dialog, file chooser, auth), pin/label,
        the injected engine cache, and the screencast.
        """
        self._send = send
        self._send_nowait = send_nowait or send
        self._loop = loop
        self.browser_session = browser_session
        self._session_id = session_id
        self.target_info = target_info
        self.port = port
        self.chrome_target_id = target_info.get("targetId", "")

        # The cell or defer() task that last acted on this tab and its
        # session: written by `action()` only inside a task, honoured by
        # `route_to` until that task's done_event. A read (`js`, `tree`) never
        # claims; a tool call has no task and claims only through the window.
        self.last_caller: Session | None = None
        self.last_caller_task: str | None = None
        # Action window: depth of Tab input methods in flight (`action()`),
        # the session that opened it, and the monotonic end of its grace tail.
        # `_action_stack` holds one `(sentinel, origin, call)` per live span so that
        # an out-of-order exit (navigate/reload/invoke take no front flock)
        # removes only its own entry, and the current origin is always the
        # topmost live span. `_action_toggled` tracks whether any span in the
        # nesting turned the file-chooser intercept on, so the last span to
        # reach depth 0 re-evaluates it regardless of which span toggled.
        self._action_depth, self._action_origin = 0, None  # type: ignore[assignment]
        self._action_stack: list[tuple[object, Session | None, object | None]] = []
        self._action_toggled, self._action_until = False, 0.0
        # Session that claimed the tab: `open()`, `take()`, a `watch()` pattern
        # (inherited by tabs it auto-attaches), cleared by `release()`.
        self.owner: Session | None = None
        # Set by auto-attach; a later pattern match may replace it.
        self.owner_from_opener = False
        # Set by `Tab.close` so the resulting targetDestroyed is not echoed
        # back as `tab_closed`.
        self.closing: bool = False

        # In-memory DuckDB. The main connection is written only from the
        # asyncio loop thread (`store_event`); `query`/
        # `fetch_body`/`clear_events` may run on IPC reader threads, so they
        # open a per-call cursor, a duplicated connection sharing this
        # in-memory DB (DuckDB's sanctioned cross-thread pattern; MVCC
        # isolates readers from the loop-thread writer).
        import duckdb

        # One database per target, and by default each starts a worker pool
        # sized to the machine (15 OS threads on 16 cores). Four threads keep
        # the HAR views at that pool's speed; one triples their time.
        self.db = duckdb.connect(":memory:", config={"threads": 4})
        self._setup_schema()

        # Guards the per-call cursors against `cleanup()` closing the
        # connection under them. `cleanup()` runs on the loop (disconnect,
        # `_reconnect`, `Target.targetDestroyed`) while `query`/`query_dicts`/
        # `clear_events`/`fetch_body` are off-loop by design, so a tab closing
        # mid-query used to raise a bare DuckDB "connection already closed"
        # that reached the agent as `browser_network: Connection Error`.
        # See `_cursor`.
        self._db_lock = threading.Lock()
        self._db_closed = False

        # In-flight requestIds to the monotonic time they were opened.
        # Maintained by `_handle_event`, read by `observe.settle()` via
        # `inflight_count()`. Keyed by id (not a counter) so it stays
        # self-correcting: redirect re-emits are idempotent, terminal events
        # for pre-attach requests are no-op discards. WebSocket never enters
        # (no `Network.requestWillBeSent`). The timestamp lets
        # `inflight_count()` age out a response whose body never ends
        # (see `_INFLIGHT_MAX_AGE`).
        self._inflight: LoopOwned[str, float] = LoopOwned("CDPSession._inflight")

        # Serializes state-preserving reattach (BrowserSession.reattach_session)
        self._reattach_lock = asyncio.Lock()

        # False by default, enabled by `get()`/`open()` or explicitly via
        # `tab.capture_bodies = True` / `tab.enable_capture()`.
        self.capture_bodies: bool = False
        self._fetch_enabled: bool = False
        # Serializes `enable_fetch`/`disable_fetch`. `Tab.capture_bodies`'s
        # setter is fire-and-forget (it schedules a task and returns), so a
        # True-then-False pair races: both claim their flag before awaiting,
        # then interleave, and the pair could settle as `capture_bodies=True`
        # with Fetch actually disabled. Under the lock the last call issued
        # is the one that decides.
        self._fetch_lock = asyncio.Lock()

        # Fetch handler (set by capture.enable, cleared by capture.disable);
        # binding handler (set by Tab._setup_binding).
        self._fetch_handler: Any | None = None
        self._binding_handler: Any | None = None

        # Dialog handler. Always-on (unlike fetch/binding, which are opt-in),
        # since `Page.enable` is already part of `_enable_domains()`. A
        # function reference, so it survives `_reattach_core` without replay.
        self._dialog_handler: Any | None = _handle_dialog
        # One-shot pre-arm set by `tab.dismiss_dialog()`/`browser_dismiss_dialog`;
        # consumed (reset to None) by the next `Page.javascriptDialogOpening`.
        self._dialog_policy: dict | None = None
        # Never cleared, since another actor's receipt may still read it: a
        # reader takes the entries past its own `DialogMark`. Bounded by
        # `_log_dialog` so a page alerting in a loop cannot grow it without limit.
        self._dialog_log: list[dict] = []

        # File-chooser handler. Always-on, same reasoning as the dialog
        # handler: `Page.setInterceptFileChooserDialog` is part of
        # `_enable_domains()`, not opt-in.
        self._filechooser_handler: Any | None = _handle_filechooser
        # One-shot pre-arm set by `tab.expect_file_chooser()`; consumed by
        # the next `Page.fileChooserOpened`.
        self._filechooser_policy: dict | None = None
        # `backendNodeId`/mode of the most recent file chooser still waiting
        # on `Tab.set_files()`. Unlike a dialog there is no default to guess,
        # so this is never auto-resolved, only tracked until answered.
        self._filechooser_pending: dict | None = None
        # "agent": repld answers native prompts here, but only inside an
        # action window unless `taken`. "shared": the human may be using the
        # tab, so their dialogs and file picker stay native. Set at attach
        # (`open()` -> agent), changed only by `Tab.take()`/`release()`;
        # `taken` is the explicit `take()`, the one claim that holds the
        # picker intercept between actions.
        self.mode: str = "shared"
        self.taken: bool = False
        # `Tab.auto_front`: False keeps `_ensure_front` from raising this
        # tab's window, for a tab whose window belongs to someone else (a
        # lent tab); input to it while hidden may then be dropped.
        self.auto_front: bool = True
        # Dialog left open for the human (`_leave_dialog_to_human`), cleared
        # by `_record_dialog_closed`; `_dialog_waiters` are the in-flight
        # renderer-bound commands to wake when one opens.
        self._open_dialog: dict | None = None
        # Set by `Inspector.targetCrashed`; cleared when the renderer is
        # replaced.
        self.crashed: bool = False
        self._dialog_waiters: set[asyncio.Future] = set()
        # File choosers seen during the current observed mutation. Cleared by
        # `pre_observe`, read by `post_observe`/`unresolved_filechooser_error`.
        self._filechooser_log: list[dict] = []
        # The solved watcher `captcha.report` started; ends itself when the
        # page goes.
        self._captcha_watch: asyncio.Task | None = None

        # HTTP auth handler. Opt-in with Fetch (`capture.enable` passes
        # `handleAuthRequests=True`), unlike dialog/filechooser above.
        self._auth_handler: Any | None = _handle_auth
        # One-shot pre-arm set by `tab.expect_auth()`; consumed by the next
        # `Fetch.authRequired`.
        self._auth_policy: dict | None = None
        # Every challenge `_handle_auth` answered; no observation reads it.
        # Bounded so a page that re-challenges in a loop cannot grow the log
        # without limit (unlike `_filechooser_log`, which is cleared each
        # observation by `pre_observe`).
        self._auth_log: collections.deque[dict] = collections.deque(maxlen=100)

        # Pin + label state lives here (not on Tab) because Tab wrappers are
        # ephemeral (a fresh Tab is constructed on every `_iter_tabs()`/
        # `get()` call) while CDPSession persists for the life of the
        # attachment.
        self._pinned: bool = False
        self._pin_reason, self._pin_origin = "", ""
        self._pin_guard_unload: bool = True
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._label_text: str | None = None
        self._label_color: str | None = None
        self._label_script_id: str | None = None

        # Whether the last ready-wait had an explicit caller-supplied `ready=`
        # condition that was polled and satisfied, rather than the bare
        # `document.readyState` fallback (a guess, not a confirmation). Same
        # ephemeral-Tab-vs-persistent-CDPSession reasoning as pin/label above.
        self._ready_confirmed: bool = False

        # Injected-engine handles (`inject.EngineHandle`), keyed by frameId
        # (None for the top frame, a real frameId for a child). Lives here
        # for the same reason as pin/label state, and is *cache*, not
        # registration: per-document (`executionContextsCleared` drops the
        # whole dict) and per-session (`_reattach_core` drops it, since every
        # objectId dies with its sessionId).
        self._injected: dict[str | None, Any] = {}
        self._injected_lock = asyncio.Lock()
        # Every `f<seq>` this session's top-frame engines issued refs under. Kept
        # when an engine is rebuilt: the world caches a ref on its element, so a
        # new snapshot can still print one under an earlier engine's number.
        self._ref_seqs: set[int] = set()

        # At most one stream per tab. Session-scoped in Chrome, so
        # `_reattach_core` replays it; see screencast.py.
        self._screencast: screencast.Screencast | None = None

    def _setup_schema(self) -> None:
        """Create the two event generations, the `events` view over them, and the HAR views."""
        for gen in (0, 1):
            self._create_generation(gen)
        # `events.rowid`. Assigned by `store_event` because `events` is a view
        # and its ids must stay monotonic across a rotation.
        self._seq = 0
        # The generation `store_event` writes to, and the rows it holds.
        self._gen = 0
        self._gen_rows = 0
        # `rowid` is a column of the view, so `ORDER BY rowid` and the HAR
        # views' ids read it as they would a table's.
        self.db.execute(
            "CREATE VIEW events AS "
            "SELECT seq AS rowid, event, method, request_id, target FROM events_0 "
            "UNION ALL "
            "SELECT seq AS rowid, event, method, request_id, target FROM events_1"
        )
        _create_views(self.db.execute)

    def _create_generation(self, gen: int) -> None:
        """Create the empty table `events_<gen>` with its two indexes."""
        self.db.execute(
            f"""CREATE TABLE events_{gen} (
                seq BIGINT,
                event JSON,
                method VARCHAR,
                request_id VARCHAR,
                target VARCHAR
            )"""
        )
        self.db.execute(f"CREATE INDEX idx_events_method_{gen} ON events_{gen}(method)")
        self.db.execute(
            f"CREATE INDEX idx_events_request_id_{gen} ON events_{gen}(request_id)"
        )

    @property
    def route_to(self) -> Session | None:
        """Where this tab's pushes go: a `taken` tab's live owner, else the
        action in flight, else the owner, else the task that last acted on it
        while that task runs, else the last action's grace tail, else nobody."""
        o = self.owner
        owner_alive = o is not None and not o.closed
        # Only take() is an explicit claim. An open()/watch() owner is whoever
        # got there first, so a session acting on the tab outranks it.
        if owner_alive and (self.taken or self._action_depth == 0):
            return o
        # An action in flight outranks a running task that acted earlier: the
        # events are the current caller's. Its tail does not, so a cell still
        # running after a tool call's click keeps the tab.
        a = self._action_origin
        live_action = a is not None and not a.closed
        if self._action_depth > 0 and live_action:
            return a
        if owner_alive:
            return o
        if (s := self._task_claim()) is not None:
            return s
        if live_action and self.in_action:
            return a
        return None

    @property
    def window_call(self) -> object | None:
        """The one caller (`current_call`) acting on this tab now, None when
        nobody is or two are. The topmost span may not be the one whose dialog
        this is: navigate/reload/invoke take no front flock and can overlap."""
        calls = [call for _, _, call in self._action_stack]
        if not calls or any(c != calls[0] for c in calls):
            return None
        return calls[0]

    @property
    def is_inherited_frame(self) -> bool:
        """Whether this is an iframe attached only because its tab is `agent`,
        by no watch and no `take()` of its own. Nobody asked for it, so its
        console, its crash and its end are log-only, and an action on its tab
        does not wait for it (`observe._read_children`, `_settling_frames`)."""
        return self.owner_from_opener and self.target_info.get("type") == "iframe"

    def _task_claim(self) -> Session | None:
        """The session of the task that last acted on this tab, while it runs."""
        tid = self.last_caller_task
        if tid is None:
            return None
        task = tasks.get(tid)  # evicted reads as done
        if task is None or task["done_event"].is_set():
            return None
        s = self.last_caller
        return s if s is not None and not s.closed else None

    @property
    def in_action(self) -> bool:
        """True while an action span is open or the grace tail has not elapsed."""
        return self._action_depth > 0 or time.monotonic() < self._action_until

    @property
    def intercepting(self) -> bool:
        """Whether Page.setInterceptFileChooserDialog is on: a chooser opening
        now is answered by `set_files`, not the native picker."""
        return self.taken or (self.mode == "agent" and self._action_depth > 0)

    @contextlib.asynccontextmanager
    async def action(self):
        """An agent action on this tab: routes its events to the caller and,
        on an `open()` tab, holds the picker intercept for its span only, so
        the human gets native prompts between actions.

        Spans can overlap (navigate/reload/invoke take no front flock), and
        exit order is not guaranteed. A stack of `(sentinel, origin)` entries
        tracks each live span so that any exit removes only its own entry and
        the topmost live entry determines `_action_origin`. The intercept
        toggle is tracked once for the whole nesting and re-evaluated when all
        spans have exited.
        """
        should_toggle = (
            self.mode == "agent" and not self.taken and self._action_depth == 0
        )
        origin = tasks.current_origin()
        sentinel = object()
        self._action_stack.append((sentinel, origin, current_call()))
        self._action_depth += 1
        self._action_origin = origin
        if should_toggle:
            self._action_toggled = True
        # Only a task claims past its span: a tool call has no task, and
        # ambient code (tickers, peers) has no origin.
        if origin is not None and (tid := tasks.current_task_id()) is not None:
            self.last_caller, self.last_caller_task = origin, tid
        try:
            if should_toggle:
                await self.intercept_file_chooser(True)
            yield
        finally:
            self._action_depth -= 1
            self._action_until = time.monotonic() + ACTION_GRACE_S
            self._action_stack = [e for e in self._action_stack if e[0] is not sentinel]
            if self._action_stack:
                self._action_origin = self._action_stack[-1][1]
            # else: keep _action_origin for the grace tail
            if self._action_depth == 0 and self._action_toggled:
                self._action_toggled = False
                # `intercepting`, not False: a take() during the span holds it.
                await self.intercept_file_chooser(self.intercepting)

    async def set_mode(self, mode: str, *, explicit: bool = False) -> None:
        """Switch this tab between `agent` and `shared`.

        `agent` answers native prompts inside an action window; `explicit`
        (`Tab.take()`) holds that between actions too. `shared` leaves them
        to the human, who may be using the tab. Owner is always rewritten:
        a caller with no origin (a ticker, a peer) clears it rather than
        leaving a stale session that `route_to` would fall through and
        `release_owned_by` could never match. The tab's own iframes follow it.
        """
        self.mode = mode
        self.taken = explicit and mode == "agent"
        self.owner_from_opener = False
        if mode == "agent":
            self.owner = tasks.current_origin()
        else:
            self.owner = None
        if self.browser_session is not None:
            self.browser_session.pass_owner_to_frames(self)
        await self.intercept_file_chooser(self.intercepting)

    async def intercept_file_chooser(self, enabled: bool) -> None:
        """Toggle `Page.setInterceptFileChooserDialog`; errors are swallowed."""
        try:
            await self.send_nowait(
                "Page.setInterceptFileChooserDialog", {"enabled": enabled}
            )
        except Exception as exc:
            logger.debug("intercept_file_chooser: %s", exc)

    async def _enable_domains(self) -> None:
        """Enable required CDP domains on attach.

        Fire-and-forget: all enables are sent over the single multiplexed
        WebSocket without awaiting Chrome's ack. This keeps attach near-instant
        even with many concurrent tabs. Fetch interception is separate
        (`enable_fetch`) and triggered by `get()`/`open()` or
        `tab.capture_bodies = True`.

        `Page.setInterceptFileChooserDialog` is replayed here iff
        `intercepting`: it stops a native OS-level file picker from ever
        opening, and that window is invisible to `Page.captureScreenshot` and
        the AX tree alike (there is no "observe it, then decide" for something
        CDP cannot see). Downloads are observed, never redirected: see
        `BrowserSession`.
        """
        # A reattach may have missed the Closed event; a stale flag would fail
        # every renderer-bound command on this tab from here on.
        self._open_dialog = None
        self.crashed = False
        if self.intercepting:
            # Session-scoped: replayed here so a reattach mid-action or on a taken tab stays armed.
            await self.intercept_file_chooser(True)
        for method, params in (
            ("Inspector.enable", None),
            ("DOM.enable", None),
            # Shared tabs: announce the chooser without suppressing the human's picker.
            ("Page.enable", {"enableFileChooserOpenedEvent": True}),
            ("Network.enable", None),
            ("Runtime.enable", None),
            ("Log.enable", None),
            ("Accessibility.enable", None),
            ("Page.setLifecycleEventsEnabled", {"enabled": True}),
        ):
            try:
                await self.send_nowait(method, params)
            except Exception as exc:
                logger.debug("Domain enable %s: %s", method, exc)

    async def _enable_fetch_core(self) -> None:
        """Unlocked core of `enable_fetch`, for the reconnect path only.

        `_reattach_core` re-enables Fetch on a session that had it, and it can
        be reached *from inside* an in-flight `enable_fetch`: that call's
        `Fetch.enable` goes through `BrowserSession.execute`, which on a dead
        socket triggers `_reconnect` then `_reattach_core` then back here.
        Taking `_fetch_lock` again would deadlock outright, since that call
        holds it while it waits for the redial (the identical reason
        `reattach_session` is a locked wrapper over `_reattach_core` rather
        than locking the core itself).
        """
        if self._fetch_enabled:
            return
        self._fetch_enabled = True  # claim before the await below yields
        from .capture import enable as fetch_enable

        try:
            await fetch_enable(self)
            self.capture_bodies = True
        except Exception:
            self._fetch_enabled = False
            raise

    async def enable_fetch(self) -> None:
        """Enable Fetch body capture on this session. Idempotent."""
        async with self._fetch_lock:
            await self._enable_fetch_core()

    async def disable_fetch(self) -> None:
        """Disable Fetch body capture on this session. Idempotent."""
        from .capture import disable as fetch_disable

        async with self._fetch_lock:
            if not self._fetch_enabled:
                return
            self._fetch_enabled = False  # claim before the await below yields
            self.capture_bodies = False
            try:
                await fetch_disable(self)
            except Exception:
                # Live, not decorative: `capture.disable` swallowed its own
                # exception until it was made to propagate, so this branch was
                # dead and a failed disable read as a success. It restores both
                # flags because `capture.disable` leaves `_fetch_handler` in
                # place when Chrome refuses: the session is still capturing,
                # and saying otherwise would strand paused requests.
                self._fetch_enabled = True
                self.capture_bodies = True
                raise

    # ------------------------------------------------------------------
    # Command execution
    # ------------------------------------------------------------------

    async def execute(
        self,
        method: str,
        params: dict | None = None,
        timeout: float = 30,
    ) -> dict:
        """Execute a CDP command on this session."""
        if self.crashed:
            if method in _CRASH_RECOVERY:
                result = await self._send(method, params, self._session_id, timeout)
                self.crashed = False  # Chrome has replaced the renderer
                return result
            if crash_blocks(method):
                raise self._crashed_error()
        if not method.startswith(_RENDERER_BOUND):
            return await self._send_classified(method, params, timeout)
        if self._open_dialog is not None:
            raise _dialog_pending_error(self)
        call = self._send_classified(method, params, timeout)
        if self.mode != "shared":
            return await call
        return await self._race_dialog(call)

    async def _send_classified(
        self, method: str, params: dict | None, timeout: float
    ) -> dict:
        """`_send`, with a timeout on a page-served command told apart from a
        dead connection: the browser process is asked once, and its answer
        means the page's main thread is what is not responding."""
        try:
            return await self._send(method, params, self._session_id, timeout)
        except TimeoutError as exc:
            if method.startswith(_CRASH_SAFE) or not await self._browser_answers():
                raise
            short_id = f"{self.port}:{self.chrome_target_id[:6].lower()}"
            raise RendererBusyError(
                f"{exc}, but the browser still answers: tab {short_id}'s page is not "
                "responding (a busy or frozen main thread, not the connection); wait "
                "and retry with a shorter timeout=, or navigate/reload it"
            ) from None

    async def _browser_answers(self) -> bool:
        """Whether the browser process answers for this target (no sessionId)."""
        try:
            await self._send(
                "Target.getTargetInfo",
                {"targetId": self.chrome_target_id},
                None,
                _BUSY_PROBE_S,
            )
        except Exception:
            return False
        return True

    def _crashed_error(self) -> TabCrashedError:
        """Build a `TabCrashedError` with the reload hint for this target."""
        short_id = f"{self.port}:{self.chrome_target_id[:6].lower()}"
        return TabCrashedError(f"tab {short_id} has crashed; {self.reload_hint()}")

    def reload_hint(self) -> str:
        """The command that revives this target after a crash."""
        short_id = f"{self.port}:{self.chrome_target_id[:6].lower()}"
        if self.target_info.get("type") == "iframe":
            # browser_navigate refuses an iframe target without force=true.
            return (
                f"browser_navigate({short_id}, url, force=true) reloads the frame, "
                "or navigate its parent page"
            )
        return f"browser_navigate({short_id}, url) reloads it"

    async def _race_dialog(self, call: Any) -> dict:
        """Await `call`, abandoning it if a human-owned dialog opens meanwhile.

        The renderer is blocked until the human answers, so the command would
        otherwise ride out its 30s timeout. Cancelling the task pops its
        `_pending` entry; Chrome's late reply is ignored by `_dispatch`.
        """
        loop = asyncio.get_running_loop()
        abort: asyncio.Future = loop.create_future()
        self._dialog_waiters.add(abort)
        task = loop.create_task(call, name="repld-cdp-shared-call")
        try:
            await asyncio.wait({task, abort}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            raise _dialog_pending_error(self)
        finally:
            self._dialog_waiters.discard(abort)
            if not task.done():
                task.cancel()

    async def send_nowait(
        self,
        method: str,
        params: dict | None = None,
    ) -> None:
        """Send a CDP command without awaiting the response."""
        return await self._send_nowait(method, params, self._session_id)

    # ------------------------------------------------------------------
    # Event handling (sync, called from recv loop on asyncio thread)
    # ------------------------------------------------------------------

    @loop_only
    def store_event(self, event: dict, method: str, request_id: str | None) -> None:
        """Insert an event row into this session's DuckDB event store.

        Rotates the generations when this row fills the current one.
        `capture.py` stores its synthetic body rows through here, and those
        have to age out with everything else.
        """
        self._seq += 1
        self.db.execute(
            f"INSERT INTO events_{self._gen} (seq, event, method, request_id, target)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                self._seq,
                _json_dumps_safe(event),
                method,
                request_id,
                self.target_info.get("targetId", ""),
            ],
        )
        self._gen_rows += 1
        if self._gen_rows >= GENERATION_EVENTS:
            self._rotate()

    def _rotate(self) -> None:
        """Drop the older generation whole and start an empty one in its place.

        A `DELETE` only marks rows, and an in-memory DuckDB frees them at a
        `CHECKPOINT`, which rewrites every live row and blocks the loop's
        inserts meanwhile (140 ms at `MAX_EVENTS`, from a worker thread too).
        `DROP TABLE` frees at once and takes about a millisecond.
        """
        older = self._gen ^ 1
        # One transaction: a reader binds `events` to both tables, so it must
        # never see the moment between the drop and the create.
        self.db.execute("BEGIN")
        self.db.execute(f"DROP TABLE events_{older}")
        self._create_generation(older)
        self.db.execute("COMMIT")
        self._gen = older
        self._gen_rows = 0

    def _track_inflight(
        self, method: str, params: dict, request_id: str | None
    ) -> None:
        """Update the in-flight request map for Network lifecycle events."""
        if not request_id:
            return
        if method == "Network.requestWillBeSent":
            self._inflight[request_id] = time.monotonic()
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            self._inflight.pop(request_id, None)
        elif method == "Network.responseReceived" and _is_streaming(params):
            # The response arrived; only the body is open-ended. An SSE
            # stream never emits loadingFinished until it closes, so
            # counting it as pending work means this tab can never
            # settle again -- every later mutation would burn its full
            # deadline. Settle asks "has the network gone quiet", and
            # for a stream the answer is yes the moment the headers land.
            self._inflight.pop(request_id, None)

    def _dispatch_async_handler(self, method: str, params: dict) -> None:
        """Dispatch bg.spawn handlers for events that resume paused requests,
        answer gates, dismiss dialogs, or resolve auth challenges."""
        if method == "Fetch.requestPaused" and self._fetch_handler is not None:
            # Dispatch async handler without blocking the recv loop.
            # `bg.spawn`, not a bare create_task: this coroutine is the only
            # thing that ever resumes the paused request, so a task
            # collected mid-flight leaves it hanging in Chrome until the
            # request times out -- with `settle` waiting on it the whole
            # time. See bg.py.
            bg.spawn(
                self._fetch_handler(self, params),
                name=f"repld-fetch-{params.get('requestId', '?')[:8]}",
            )

        if method == "Runtime.bindingCalled" and self._binding_handler is not None:
            bg.spawn(
                self._binding_handler(self, params),
                name=f"repld-binding-{params.get('name', '?')}",
            )

        if (
            method == "Page.javascriptDialogOpening"
            and self._dialog_handler is not None
        ):
            # bg.spawn: this is the only thing that ever dismisses the
            # dialog, and Chrome's renderer -- and any CDP command already
            # in flight against it -- stays blocked until it runs.
            bg.spawn(
                self._dialog_handler(self, params),
                name=f"repld-dialog-{params.get('type', '?')}",
            )

        if method == "Page.fileChooserOpened" and self._filechooser_handler is not None:
            if self._filechooser_policy is not None:
                bg.spawn(
                    self._filechooser_handler(self, params),
                    name=f"repld-filechooser-{params.get('backendNodeId', '?')}",
                )
            else:
                # Synchronous, not bg.spawn: see _record_filechooser_opened.
                _record_filechooser_opened(self, params)

        if method == "Fetch.authRequired" and self._auth_handler is not None:
            # bg.spawn: this is the only thing that ever answers the
            # challenge, and the paused request hangs in Chrome until it
            # does -- same reasoning as the Fetch.requestPaused dispatch
            # above, a distinct branch because authRequired never carries
            # a networkId/requestId this session's _inflight tracking
            # would recognise the same way.
            bg.spawn(
                self._auth_handler(self, params),
                name=f"repld-auth-{params.get('requestId', '?')[:8]}",
            )

    def _handle_event(self, data: dict) -> None:
        """Store event in DuckDB and dispatch Fetch handler if needed."""
        try:
            method = data.get("method", "")
            params = data.get("params", {})
            request_id = params.get("requestId") or params.get("networkId")

            target_id = self.target_info.get("targetId", "")

            if method == "Page.screencastFrame":
                screencast.on_frame(self, params)
                return

            # Synchronous insert -- microseconds, no contention.
            #
            # Guarded separately from the dispatches below, which is the whole
            # point: everything after this is *control flow*, not recording.
            # The `Fetch.requestPaused` branch is the only thing that ever
            # resumes a paused request, and the `Runtime.bindingCalled` branch
            # is how a pill answers a human gate -- under the single outer
            # `except` a raise from here (a closed DuckDB after a torn-down
            # session, a value the store rejects) skipped both, hanging the
            # request in Chrome with `settle` waiting on it and swallowing the
            # gate answer, at debug level. Losing an event from the store is a
            # gap in history; losing the resume wedges the tab.
            try:
                self.store_event(data, method, request_id)
            except Exception as exc:
                logger.debug("store_event(%s) failed: %s", method, exc)

            self._track_inflight(method, params, request_id)
            self._dispatch_async_handler(method, params)

            if method == "Page.javascriptDialogClosed":
                _record_dialog_closed(self, params)

            if method == "Runtime.executionContextsCleared":
                # Navigation replaced the document; every injected engine
                # (and every aria-ref inside it) died with the old context.
                # The event carries no frameId, so this clears every frame's
                # handle, not just the one that navigated -- inject.ensure_engine
                # re-instantiates each lazily.
                self._injected = {}

            if method == "Inspector.targetCrashed":
                self.crashed = True
                if self.browser_session is not None:
                    self.browser_session.fail_tab_pending(
                        self._session_id, self._crashed_error
                    )
                if not self.is_inherited_frame:
                    _push_tab_crashed(self)

            if method == "Inspector.targetReloadedAfterCrash":
                self.crashed = False

            told = None if self.is_inherited_frame else self.route_to
            if method == "Runtime.consoleAPICalled":
                _check_controls_observation(params, target_id, self.route_to)
                if params.get("type") == "error":
                    _push_console_error(params, target_id, self.port, self._loop, told)

            if method == "Runtime.exceptionThrown":
                _push_exception(params, target_id, self.port, self._loop, told)

        except Exception as exc:
            logger.debug("_handle_event error: %s", exc)

    # ------------------------------------------------------------------
    # Query interface
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _cursor(self):
        """A per-call cursor, held against `cleanup()` for its whole lifetime.

        The lock spans execute-and-fetch rather than just `self.db.cursor()`,
        because a close landing anywhere in between is the same crash. That
        means `cleanup()` waits out an in-flight query, bounded by the slowest
        CTE the views build (tens of milliseconds, the figure `observe.py`
        measured), and only when a read is genuinely running. Deliberate: the
        alternative is closing the connection out from under a live cursor.

        It does *not* serialize against the loop's own writes. `store_event`
        goes through `self.db` directly, and so does `cleanup()`. Both run on
        the loop, so they are already ordered
        with respect to each other, and DuckDB's MVCC isolates this cursor
        from that writer. Only the off-loop readers need the guard.
        """
        with self._db_lock:
            if self._db_closed:
                raise RuntimeError(
                    f"event store for target {self.chrome_target_id[:8]} is closed "
                    "(the tab was detached or the browser reconnected)"
                )
            cur = self.db.cursor()
            try:
                yield cur
            finally:
                cur.close()

    def query(self, sql: str, params: list | None = None) -> list:
        """Execute arbitrary SQL against the events DB.

        Runs on a per-call cursor: callers may be on IPC reader threads
        while the loop thread writes via the main connection.
        """
        with self._cursor() as cur:
            if params:
                return cur.execute(sql, params).fetchall()
            return cur.execute(sql).fetchall()

    def query_dicts(self, sql: str, params: list | None = None) -> list[dict]:
        """Like `query`, but rows are dicts keyed by the query's live column
        names. A `SELECT *` reorder or rename cannot silently misassign
        fields the way a positionally-zipped tuple would."""
        with self._cursor() as cur:
            result = cur.execute(sql, params) if params else cur.execute(sql)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=True)) for row in result.fetchall()]

    def fetch_body(self, request_id: str) -> dict:
        """Return captured body; fall back to Network.getResponseBody CDP call."""
        # Check DuckDB for captured body first
        try:
            rows = self.query(
                """
                SELECT
                    json_extract_string(event, '$.params.body') as body,
                    json_extract(event, '$.params.base64Encoded') as b64,
                    json_extract(event, '$.params.capture') as capture
                FROM events
                WHERE method = 'Network.responseBodyCaptured'
                  AND request_id = ?
                LIMIT 1
                """,
                [request_id],
            )
            if rows:
                body, b64, capture_json = rows[0]
                capture = json.loads(capture_json) if capture_json else None
                if capture and not capture.get("ok"):
                    return {
                        "error": capture.get("error", "capture failed"),
                        "capture": capture,
                    }
                result: dict = {"body": body, "base64Encoded": b64 in ("true", True)}
                if capture:
                    result["capture"] = capture
                return result
        except Exception as exc:
            logger.debug("fetch_body DB check %s: %s", request_id, exc)

        # Synchronous CDP fallback. Must be called from a thread, not the event
        # loop. self._loop is set at construction time by BrowserSession.attach().
        if self._loop is None:
            raise RuntimeError(
                "CDPSession has no event loop; cannot fetch body via CDP"
            )
        if on_loop(self._loop):
            # Blocking on fut.result() here would stall the loop the
            # coroutine needs, timing out after 10s. Fail fast instead.
            return {
                "error": "body not in capture store; a blocking CDP fetch would "
                "stall the kernel loop; use await tab.cdp("
                "'Network.getResponseBody', requestId=...) instead"
            }
        fut = asyncio.run_coroutine_threadsafe(
            self.execute("Network.getResponseBody", {"requestId": request_id}),
            self._loop,
        )
        try:
            return fut.result(timeout=10)
        except Exception as exc:
            return {"error": str(exc)}

    def inflight_count(self) -> int:
        """Requests still pending, for observe.settle(). Ages out the stuck ones.

        `_is_streaming` handles the case we can name, but it can only act on a
        response we actually saw: a request whose `Network.responseReceived`
        never arrives (a hung connection, a body Chrome stops reporting on, a
        stream with a mime type we did not recognise) would otherwise sit here
        forever and pin this tab's settle at its full deadline for the rest of
        the session. `_INFLIGHT_MAX_AGE` is deliberately far longer than any
        request settle would legitimately wait on, so this evicts wedged
        entries without ever cutting a slow-but-live one short.

        Snapshots before scanning: `clear_events` empties this map and is
        reachable off-loop (`tab.clear()` in a pure-sync exec cell runs in
        `asyncio.to_thread`), so iterating it live could raise "dictionary
        changed size during iteration" on the loop, out of `settle`, and fail
        the whole observed mutation.
        """
        if not self._inflight:
            return 0
        cutoff = time.monotonic() - _INFLIGHT_MAX_AGE
        stale = [rid for rid, started in self._inflight.items() if started < cutoff]
        for rid in stale:
            self._inflight.pop(rid, None)
        return len(self._inflight)

    def clear_events(self) -> None:
        """Delete all stored events. Cursor per call; may run on IPC threads.

        The delete is off-loop-safe; emptying `_inflight` is not, since
        `settle` reads it on the loop, so that half hops there unless the
        caller is already on it. `browser_dispatch._run_sync_on_loop` puts the
        MCP `browser_clear` path on the loop, but a `browser.clear()` typed
        into a pure-sync exec cell runs in `asyncio.to_thread`, and the
        dashboard reaches `tab.clear()` the same way.

        `_seq` and the generation counters are left alone: ids stay monotonic
        for cutoffs taken before the clear, and the deleted rows are freed as
        their generations rotate out.
        """
        with self._cursor() as cur:
            cur.execute("DELETE FROM events_0")
            cur.execute("DELETE FROM events_1")
        if self._loop is None or on_loop(self._loop):
            self._inflight.clear()
        else:
            self._loop.call_soon_threadsafe(self._inflight.clear)

    def cleanup(self) -> None:
        """Close the DuckDB connection and cancel lingering async tasks.

        Under `_db_lock`, so it waits out any off-loop reader holding a cursor
        rather than closing the connection beneath it, and marks the store
        closed so a reader arriving afterwards gets an attributable error
        instead of a raw DuckDB one. Idempotent: every teardown path
        (`disconnect`, a failed `_reconnect`, `Target.targetDestroyed`) can
        reach it, and two of them can reach it for the same session.

        The heartbeat and captcha watcher are cancelled here rather than
        relying on their own exit conditions, which poll `tab.js()` against
        a session Chrome has already torn down.
        """
        with self._db_lock:
            if self._db_closed:
                return
            self._db_closed = True
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                self._heartbeat_task = None
            if self._captcha_watch is not None:
                self._captcha_watch.cancel()
                self._captcha_watch = None
            self._screencast = None
            try:
                self.db.close()
            except Exception:
                pass
