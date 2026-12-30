"""Tab facade: user-friendly API over CDPSession.

Wraps CDPSession with JS eval, DOM interaction, and CDP passthrough.
Row/Rows types and the DuckDB-backed query methods (network/console/sse/
lifecycle/body/request) live in tab_query.py; selector translation lives in
selector.py and resolution in inject.py (the vendored engine).
"""

import asyncio
import base64
import functools
import json
import pathlib
import re
import urllib.parse
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast

from .. import bg
from ..paths import front_lock_for
from ..state import acquire_lock_blocking
from . import captcha as captcha_mod
from . import inject, screencast
from . import selector as selector_mod
from .cdp import (
    CDPSession,
    DialogPendingError,
    _push_tab,
    unresolved_dialog_error,
    unresolved_filechooser_error,
)
from .pin import (
    _PIN_JS,
    BINDING_NAME,
    _handle_binding,
    _next_label_color,
    handle_unpin,
    label_script,
)
from .png import _png_size, check_budget, save_capture
from .session import is_scope_refusal
from .tab_query import TabQueryMixin
from .target import make_target

__all__ = [
    "Action",
    "ActionDeclined",
    "BrowserJSError",
    "NavigatedError",
    "Receipt",
    "Tab",
]

# Pin/pill heartbeat cadence. The JS-side pill self-removes if it hasn't
# heard from Python in _HEARTBEAT_STALE_MS, kept in lockstep with the
# Python-side give-up point (interval * max misses) via the same constants,
# substituted into _PIN_JS at injection time (see tab.py:_inject_pin).
_PROBE_TIMEOUT_S = 5  # set_files readability probe; a hidden tab never answers
_HEARTBEAT_INTERVAL_S = 5
_HEARTBEAT_MAX_MISSES = 3
_HEARTBEAT_STALE_MS = _HEARTBEAT_INTERVAL_S * _HEARTBEAT_MAX_MISSES * 1000

# Tab.key()'s named-key handling. Space is the one name whose real .key (" ")
# and .code ("Space") diverge from each other and from the friendly name
# callers actually type.
_KEY_ALIASES = {"Space": " "}
_KEY_CODE = {" ": "Space"}
# Enter/Space must carry the produced character or Chromium's native
# button/form activation never fires. The DOM keydown/keyup still dispatch.
_KEY_TEXT = {"Enter": "\r", " ": " "}
# Chromium's *editing* actions dispatch on windowsVirtualKeyCode, not the
# key/code strings: without it, Backspace fires keydown/keyup but deletes
# nothing and arrows never move the caret. Subset of Playwright's
# USKeyboardLayout; letters/digits are computed from the character.
_KEY_VK = {
    "Backspace": 8,
    "Tab": 9,
    "Enter": 13,
    "Escape": 27,
    " ": 32,
    "PageUp": 33,
    "PageDown": 34,
    "End": 35,
    "Home": 36,
    "ArrowLeft": 37,
    "ArrowUp": 38,
    "ArrowRight": 39,
    "ArrowDown": 40,
    "Insert": 45,
    "Delete": 46,
    **{f"F{i}": 111 + i for i in range(1, 13)},
}
# CDP Input.dispatchKeyEvent modifiers bitmask.
_MODIFIER_BITS = {"Alt": 1, "Control": 2, "Ctrl": 2, "Meta": 4, "Cmd": 4, "Shift": 8}

# Grace period at the end of `_reattach`, after the ready signal is satisfied.
# The re-attach re-enables this session's CDP domains through
# `CDPSession._enable_domains`, which sends every `*.enable` with `send_nowait`
# (deliberately, to keep attach fast), but it means they are in flight and
# unacknowledged when the ready signal fires. Returning at that moment hands
# back a Tab whose Network/Runtime/Log events Chrome may not be emitting yet,
# so the first thing the caller does after a reattach is the thing least likely
# to be observed. Empirical, and the cheapest place to absorb it.
_POST_REATTACH_SETTLE_S = 0.3

# Default budget for the ready-signal poll (get()/open()/reattach). Was 10s;
# raised after a live-verified Meta Ads Manager attach genuinely took 12.6s
# end-to-end on a correct selector (not a stuck/wrong condition, just a slow
# cold load). 15s gives real headroom over that without padding for slowness
# nothing has actually shown; a wrong/never-satisfied ready= should still
# fail loud in well under it, not be encouraged to just wait longer.
_DEFAULT_READY_TIMEOUT_S = 15.0

# _ensure_front's filechooser poll budget: several times the real
# click-to-log-entry latency (single-digit ms), kept small because it's paid
# on every input-dispatching call, chooser or not (see that docstring).
_FILECHOOSER_POLL_ITERS = 4
_FILECHOOSER_POLL_INTERVAL_S = 0.015


def _origin_of(url: str) -> str:
    """scheme://host[:port] of *url*, for Browser.grantPermissions' origin param."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _format_stack_trace(stack_trace: dict | None) -> str:
    """Render a CDP Runtime.StackTrace as a JS-style multi-line stack string."""
    if not stack_trace:
        return ""
    lines = []
    for frame in stack_trace.get("callFrames", []):
        name = frame.get("functionName") or "<anonymous>"
        url = frame.get("url", "")
        line = frame.get("lineNumber", 0) + 1
        col = frame.get("columnNumber", 0) + 1
        lines.append(f"    at {name} ({url}:{line}:{col})")
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class Receipt:
    """What an input action actually did, returned by click/tap/type_text/select_option.

    `line` is the rendered one-liner (also what `str()`/`repr()` show, so a
    cell or observation prints it directly); `warning` is True when the action
    landed somewhere unrelated to the resolved target.
    """

    line: str
    warning: bool = False

    def __str__(self) -> str:
        """The receipt line, so a cell prints the one-liner directly."""
        return self.line

    def __repr__(self) -> str:
        """Same as `__str__`: the receipt line is the whole representation."""
        return self.line


def _routed_by_ref[F: Callable[..., Coroutine[Any, Any, Any]]](method: F) -> F:
    """`method` run on the attached iframe whose tree its `selector` ref was
    read from (`inject.find_ref_frame`), else on the tab it was called on."""

    @functools.wraps(method)
    async def routed(self: Tab, *args: Any, **kwargs: Any) -> Any:
        selector = (
            args[0] if args else kwargs.get("selector", kwargs.get("selector_or_x"))
        )
        frame = await inject.find_ref_frame(self, selector)
        return await method(frame or self, *args, **kwargs)

    return cast(F, routed)


@dataclass(frozen=True, slots=True)
class Action:
    """An input action planned but not yet performed, from `Tab.plan_click`.

    `description` is what `run()` will do, taken from the plan (the receipt
    line for an element click, so it names the target and any occlusion).
    `point` is where it lands, in CSS viewport pixels. `run()` dispatches at
    the *planned* point and never resolves again: a page that moved in between
    is clicked where it was, and an element handle from the plan can die.
    """

    kind: str
    description: str
    point: tuple[float, float]
    warning: bool
    tab: Tab = field(repr=False, compare=False)
    dispatch: Callable[[], Awaitable[Receipt]] = field(repr=False, compare=False)

    async def run(self) -> Receipt:
        """Front the tab, then perform the action."""
        async with self.tab._ensure_front():
            return await self.dispatch()

    async def gate(
        self,
        prompt: str | None = None,
        *,
        default: bool | None = None,
        timeout: float | None = None,
        on_open: Callable[[str], None] | None = None,
    ) -> Receipt:
        """Hold the action behind a human `confirm` gate, then `run()` it.

        `on_open(gate_id)` fires once the gate is answerable, so a viewer can
        show this action against exactly this gate.

        Raises `ActionDeclined` when the human says no (or `default=False`
        applies on timeout), so a caller that ignores the result cannot
        mistake a decline for a click. Without `default=` a `timeout` raises
        `TimeoutError`, as for any gate. The gate renders on the pill of this
        tab, or of the page an iframe is in, when that is pinned. The wait is not bounded, and the page can move
        during it: see the class docstring.
        """
        from ..gates import confirm

        text = prompt or f"Allow this action? {self.description}"
        if not await confirm(
            text,
            tab=await self.tab._front_target(),
            default=default,
            timeout=timeout,
            on_open=on_open,
        ):
            raise ActionDeclined(self.description)
        return await self.run()


class ActionDeclined(Exception):
    """A human declined a gated `Action`; nothing was dispatched."""


class BrowserJSError(Exception):
    """Raised when JavaScript evaluation throws an exception in the browser."""

    def __init__(
        self, text: str, stack: str = "", url: str = "", line: int = 0
    ) -> None:
        """Store the exception text, JS stack, source URL and line number."""
        self.text = text
        self.stack = stack
        self.url = url
        self.line = line
        super().__init__(text)


class NavigatedError(RuntimeError):
    """The page navigated while a `js()` evaluation was in flight."""


@dataclass
class _FrontProbe:
    """`_ensure_front`'s visibility read in flight, and the one settle task
    every gated command in the span awaits (press and release are sent
    together; the second must not overtake the first while it waits)."""

    probe: asyncio.Task
    target: Tab
    settle: asyncio.Task | None = None


class Tab(TabQueryMixin):
    """User-facing facade over a CDPSession.

    Wraps a CDPSession and exposes a clean API for JavaScript eval,
    DOM interaction, network/console queries, and CDP passthrough.
    """

    def __init__(
        self,
        session: CDPSession,
        chrome_target_id: str,  # long Chrome-native ID; .target_id is the short form
        port: int = 9222,
        ready: str | None = None,
    ) -> None:
        """Wrap a CDPSession with its Chrome target ID and optional ready signal."""
        self._session = session
        self._chrome_target_id = chrome_target_id
        self._port = port
        self._ready = ready
        # `_ensure_front`'s visibility probe until `_settle_front` collects it.
        # The reference keeps the task.
        self._front_pending: _FrontProbe | None = None

    @property
    def _pinned(self) -> bool:
        """Pin state lives on CDPSession (persists across Tab re-wrapping)."""
        return self._session._pinned

    @property
    def mode(self) -> str:
        """`agent` (repld answers native prompts) or `shared` (left to the human)."""
        return self._session.mode

    @property
    def target_id(self) -> str:
        """Short target ID in '{port}:{6-char-hex}' format."""
        return make_target(self._port, self._chrome_target_id)

    @property
    def url(self) -> str:
        """Current page URL from Chrome's target info."""
        return self._session.target_info.get("url", "")

    @property
    def title(self) -> str:
        """Current page title from Chrome's target info."""
        return self._session.target_info.get("title", "")

    @property
    def type(self) -> str:
        """Target type: `page`, `iframe`, or another Chrome target kind."""
        return self._session.target_info.get("type", "page")

    @property
    def parent_frame_id(self) -> str:
        """Parent frame ID for an iframe target, empty for a top-level page."""
        return self._session.target_info.get("parentFrameId", "")

    @property
    def capture_bodies(self) -> bool:
        """Whether Fetch body capture is enabled on this tab's session."""
        return self._session.capture_bodies

    @capture_bodies.setter
    def capture_bodies(self, value: bool) -> None:
        """Fire-and-forget toggle; the flag flips only once `enable_fetch()`/
        `disable_fetch()` actually completes, not when this setter returns.
        Callers that need the ordering guarantee should await
        `enable_capture()`/`disable_capture()` instead."""
        loop = self._session._loop
        if loop is None:
            raise RuntimeError("tab session has no event loop (not attached)")
        if value:
            bg.spawn(
                self._session.enable_fetch(),
                name=f"repld-fetch-enable-{self._chrome_target_id[:8]}",
                loop=loop,
            )
        else:
            bg.spawn(
                self._session.disable_fetch(),
                name=f"repld-fetch-disable-{self._chrome_target_id[:8]}",
                loop=loop,
            )

    async def enable_capture(self) -> None:
        """Enable proactive Fetch body capture. Awaitable."""
        await self._session.enable_fetch()

    async def disable_capture(self) -> None:
        """Disable proactive Fetch body capture. Awaitable."""
        await self._session.disable_fetch()

    @property
    def ready_confirmed(self) -> bool:
        """True if the last ready-wait used an explicit `ready=` condition.

        False if it fell back to the bare `document.readyState === 'complete'`
        default, a best-effort heuristic rather than a confirmation the page's
        content has actually rendered. Lives on CDPSession, so it persists
        across Tab re-wrapping (re-`get()`-ing an already-attached tab
        returns the original attach's value, not a reset default).
        """
        return self._session._ready_confirmed

    # ------------------------------------------------------------------
    # Label API
    # ------------------------------------------------------------------

    @property
    def label(self) -> str | None:
        """Current label text, or None."""
        return self._session._label_text

    @label.setter
    def label(self, value: str | tuple[str, str] | None) -> None:
        """Set or clear the label bar. Async work is scheduled internally.

        Usage:
            tab.label = "Skantz Tools"              # auto-color
            tab.label = ("Skantz Tools", "#3b82f6")  # explicit color
            tab.label = None                         # remove
        """
        loop = self._session._loop
        if loop is None:
            raise RuntimeError("tab session has no event loop (not attached)")
        bg.spawn(self._set_label(value), name="repld-label-set", loop=loop)

    async def _set_label(self, value: str | tuple[str, str] | None) -> None:
        """Apply or remove the label bar."""
        session = self._session
        # Remove existing label script + DOM
        if session._label_script_id is not None:
            try:
                await session.execute(
                    "Page.removeScriptToEvaluateOnNewDocument",
                    {"identifier": session._label_script_id},
                )
            except Exception:
                pass
            try:
                await self.js(
                    "var el = document.getElementById('__repld_label_bar');"
                    "if (el) { el.remove(); document.body.style.paddingTop = ''; }"
                )
            except Exception:
                pass
            session._label_script_id = None
            session._label_text = None
            session._label_color = None

        if value is None:
            return

        if isinstance(value, tuple):
            text, color = value
        else:
            text, color = value, _next_label_color()

        result = await session.execute(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": label_script(text, color), "runImmediately": True},
        )
        session._label_script_id = result.get("identifier")
        session._label_text = text
        session._label_color = color

    # ------------------------------------------------------------------
    # Pin API
    # ------------------------------------------------------------------

    async def pin(self, reason: str = "", guard_unload: bool = True) -> None:
        """Inject pill + heartbeat, and (unless `guard_unload=False`) a
        beforeunload guard. Idempotent.

        `guard_unload` defaults True, `pin()`'s original always-on behavior,
        for every existing caller protecting a long-lived interactive session
        from accidental tab close. Set it False for a tab you're actively
        driving against a live-reloading dev server: the guard's
        `beforeunload` handler fires on ANY unload, same-origin included, so
        it blocks a framework's own HMR full-page reload (Vite, etc.) behind
        a native "Leave site?" confirm dialog that a CDP driver can't dismiss
        on its own (indistinguishable from a hung tab from the caller's side;
        found live: a pinned tab wedged mid dev-loop,
        `Page.navigate`/`Runtime.evaluate` both timing out, while the exact
        same page was instant unpinned).
        Only settable on the first `pin()` call; a reason-only re-pin
        (already pinned, no state to change) doesn't revisit it.
        """
        session = self._session
        if not session._pinned:
            session._pinned = True  # claim before the awaits below yield
            try:
                session._pin_origin = await self.js("location.origin")
                session._pin_reason = reason
                session._pin_guard_unload = guard_unload
                await self._inject_pin()
                session._heartbeat_task = asyncio.create_task(
                    self._heartbeat_loop(), name="repld-pill-heartbeat"
                )
            except Exception:
                session._pinned = False
                raise
        elif reason:
            session._pin_reason = reason
            await self.js(f"__repld_update({{reason: {json.dumps(reason)}}})")

    async def _inject_pin(self) -> None:
        """Set up the binding + inject the pill JS + re-apply the reason label."""
        session = self._session
        await self._setup_binding()
        js = (
            _PIN_JS.replace("%STALE_MS%", str(_HEARTBEAT_STALE_MS))
            .replace("%CHECK_MS%", str(_HEARTBEAT_INTERVAL_S * 1000))
            .replace("%GUARD_UNLOAD%", "true" if session._pin_guard_unload else "false")
        )
        await self.js(js)
        if session._pin_reason:
            await self.js(
                f"__repld_update({{reason: {json.dumps(session._pin_reason)}}})"
            )

    async def unpin(self) -> None:
        """Remove pill + beforeunload + heartbeat.

        The state clears in a `finally` for the same reason `pin()` rolls back
        in an `except`: the DOM half can fail on its own. Removing the pill is
        a `Runtime.evaluate` on a tab that may already be gone, in which case
        `_exec` raises "target ... no longer exists", and by then the
        heartbeat (the one other thing that would eventually have cleared
        `_pinned`) has already been cancelled. Leaving the flag set stranded
        the session pinned forever: `pin()` afterwards sees `_pinned` and takes
        the reason-only branch, so it never re-injects and never restarts the
        heartbeat, and nothing else ever writes False.
        """
        session = self._session
        if not session._pinned:
            return
        if session._heartbeat_task is not None:
            session._heartbeat_task.cancel()
            session._heartbeat_task = None
        try:
            await self.js("window.__repld_remove && window.__repld_remove()")
        finally:
            session._pinned = False
            session._pin_reason = ""
            session._pin_origin = ""
            session._pin_guard_unload = True

    async def _heartbeat_loop(self) -> None:
        """Beat every 5s. Re-inject on same-origin reload; unpin on cross-origin."""
        session = self._session
        origin = session._pin_origin
        check = (
            "window.__repld_pill"
            " ? (window.__repld_hb = Date.now(), 'ok')"
            " : window.__repld_unpinned ? 'unpinned'"
            f" : location.origin === {json.dumps(origin)} ? 'reload' : 'gone'"
        )
        misses = 0
        while True:
            await asyncio.sleep(_HEARTBEAT_INTERVAL_S)
            try:
                status = await self.js(check)
                misses = 0
            except DialogPendingError:
                continue  # the human is still at the prompt, the page is not lost
            except Exception:
                misses += 1
                if misses >= _HEARTBEAT_MAX_MISSES:
                    break
                continue
            if status == "ok":
                continue
            if status == "reload":
                if not await self._try_reinject_pin():
                    misses += 1
                    if misses >= _HEARTBEAT_MAX_MISSES:
                        break
                continue
            if status == "unpinned":
                # Its own task: `unpin()` cancels this one.
                bg.spawn(handle_unpin(session, pending=False), name="repld-unpin")
                return
            # Cross-origin: pin contract broken.
            _push_tab(
                session,
                f"pinned tab navigated away from {origin}",
                {"kind": "pin_lost", "target": self.target_id},
            )
            break
        session._pinned = False
        session._heartbeat_task = None
        session._pin_reason = ""
        session._pin_origin = ""
        session._pin_guard_unload = True

    async def _try_reinject_pin(self) -> bool:
        """Re-inject the pin pill after a same-origin reload. False on failure."""
        try:
            await self._inject_pin()
            return True
        except Exception:
            return False

    async def _setup_binding(self) -> None:
        """Register the gate-callback CDP binding on this session.

        Setting `_binding_handler` is also what tells `_reattach_core` this
        session owes a re-registration after a reconnect (see that method).
        """
        await self._exec("Runtime.addBinding", {"name": BINDING_NAME})
        self._session._binding_handler = _handle_binding

    async def _show_gate(
        self, gate_id: str, kind: str, prompt: str, options: list[str] | None
    ) -> None:
        """Present a gate in this tab's pin UI."""
        if kind == "confirm":
            buttons = [
                {"label": "No", "value": False, "style": ""},
                {"label": "Yes", "value": True, "style": "primary"},
            ]
        elif kind == "choose" and options:
            buttons = [{"label": opt, "value": opt, "style": ""} for opt in options]
        else:
            return  # ask() not supported in pill (terminal only)
        await self.js(
            f"__repld_gate({json.dumps(gate_id)}, {json.dumps(prompt)}, {json.dumps(buttons)})"
        )

    async def _hide_gate(self, gate_id: str) -> None:
        """Withdraw a gate from this tab's pill once it has ended by any route."""
        try:
            await self.js(
                "window.__repld_gate_close && "
                f"window.__repld_gate_close({json.dumps(gate_id)})"
            )
        except RuntimeError, TimeoutError:
            return  # the page is gone or its renderer is busy; nothing to retry

    # ------------------------------------------------------------------
    # Gate convenience methods
    # ------------------------------------------------------------------

    async def confirm(self, prompt: str, **kw: Any) -> bool:
        """Gate routed to this tab's pill UI."""
        from ..gates import confirm as _confirm

        return await _confirm(prompt, tab=self, **kw)

    async def choose(self, prompt: str, options: list[str], **kw: Any) -> str:
        """Gate routed to this tab's pill UI."""
        from ..gates import choose as _choose

        return await _choose(prompt, options, tab=self, **kw)

    async def ask(self, prompt: str, **kw: Any) -> str:
        """Gate routed like confirm/choose, but the pill UI has no text input.

        This one never reaches the tab. It is answered wherever an ordinary
        `ask()` is: the kernel's pane, or `repld gate answer` when there
        isn't one."""
        from ..gates import ask as _ask

        return await _ask(prompt, tab=self, **kw)

    # ------------------------------------------------------------------
    # JS interaction
    @staticmethod
    def _is_session_gone(exc: Exception) -> bool:
        """True if the error indicates the CDP session was invalidated (HMR, navigation)."""
        msg = str(exc).lower()
        return (
            "session with given id not found" in msg
            or "no session with given id" in msg
        )

    async def _reattach(self) -> None:
        """Re-attach to the same target after session invalidation (HMR, navigation).

        The target ID usually survives; only the CDP session ID changes.
        The CDPSession object is preserved (event history, capture, pin and
        label state); the pin pill re-injects via the heartbeat loop, and the
        session-scoped registrations that died with the old session (the gate
        binding and the label's `addScriptToEvaluateOnNewDocument`) are restored
        by `_reattach_core`, so both paths into a reattach get them rather than
        only this one. Waits for the ready signal (selector or JS expression)
        if set, otherwise waits for `document.readyState === "complete"`.
        """
        browser_session = self._session.browser_session
        if browser_session is None:
            raise RuntimeError("Cannot re-attach: no BrowserSession reference")

        await browser_session.reattach_session(self._session)

        await self._wait_condition()
        await asyncio.sleep(_POST_REATTACH_SETTLE_S)

    async def _await_ready_signal(
        self, ready: str, timeout: float = _DEFAULT_READY_TIMEOUT_S
    ) -> None:
        """Wait for a ready signal (selector or JS expression, by shape).

        Classification comes from `selector.looks_like_selector`, not from a
        second opinion held here. This used to test
        `startswith((".", "#", "[", "data-"))`, which disagreed with the
        selector module (the owner of the question) about every bare tag and
        custom element. `ready="main"` and `ready="my-app"` took the JS branch,
        evaluated as bare identifiers, came back as a `ReferenceError` whose
        `result.value` is simply absent, and polled silently for the full
        timeout while `ready="#app"` worked. The selector branch polls
        `inject.selector_exists`, existence only, never strictness: a ready
        signal that matched three nodes has still fired.
        """
        is_selector = selector_mod.looks_like_selector(ready)
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if is_selector:
                if await inject.selector_exists(self, ready):
                    return
            else:
                result = await self._session.execute(
                    "Runtime.evaluate",
                    {"expression": ready, "returnByValue": True},
                )
                # A raising expression is reported, not polled. Nothing
                # inspected `exceptionDetails` before, so a typo'd signal was
                # indistinguishable from one that hadn't fired yet: the same
                # full-timeout wait, then a message saying the page never
                # became ready. A ReferenceError on the first evaluation will
                # still be one on the hundredth.
                if "exceptionDetails" in result:
                    desc = result["exceptionDetails"].get("text", "evaluation failed")
                    raise RuntimeError(f"Ready signal {ready!r} raised: {desc}")
                if result.get("result", {}).get("value"):
                    return
            await asyncio.sleep(0.1)
        verb = "not found" if is_selector else "not satisfied"
        raise RuntimeError(f"Ready signal {verb} after re-attach: {ready}")

    async def _exec(
        self, method: str, params: dict | None = None, timeout: float = 30
    ) -> dict:
        """Execute a CDP command with session-gone recovery.

        On HMR reload or navigation, the Chrome session ID changes but the
        target ID stays the same. Detects "session not found", re-attaches,
        waits for the ready signal, and retries once.

        If the re-attach itself fails, the *target* was destroyed outright,
        not just its session (e.g. a cross-origin navigation Chrome handled
        with a process swap, or the tab/window was closed). `_reattach()` still
        addresses the old target ID (per its own docstring's "usually
        survives" caveat), so that failure is `Target.attachToTarget`'s raw
        CDP error, e.g. "No target with given id found", not obviously
        actionable on its own. Re-raised here as a clear, distinct error
        pointing at `browser_tabs`, since this Tab handle can't recover itself.

        Input and screenshot commands collect `_ensure_front`'s pending probe
        first: a hidden tab drops the former and hangs the latter.
        """
        if self._front_pending is not None and (
            method.startswith("Input.") or method == "Page.captureScreenshot"
        ):
            await self._settle_front()
        try:
            return await self._session.execute(method, params, timeout)
        except RuntimeError as exc:
            if not self._is_session_gone(exc):
                raise
            try:
                await self._reattach()
            except Exception as reattach_exc:
                raise RuntimeError(
                    f"target {self.target_id} no longer exists (destroyed, not "
                    "just its session) -- call browser_tabs to find its "
                    "replacement, if any"
                ) from reattach_exc
            return await self._session.execute(method, params, timeout)

    async def _front_target(self) -> Tab:
        """The Tab whose window should actually be raised, and whose session
        Chrome reports this tab's dialogs on: self, unless self is an iframe,
        then the top-level page it sits in, however deep. `Page.bringToFront`
        only accepts top-level targets (confirmed live: `browser_hover` on an
        iframe target raised "Command can only be executed on top-level
        targets" the moment the Chrome window itself lost OS focus, since
        `document.visibilityState` is "hidden" for the iframe too and
        `_ensure_front` tried to front it directly).

        Walks the attached targets' `parentId` chain first, with no round
        trip (`BrowserSession._find_frame_tab`). A chain with a gap falls back
        to `BrowserSession.find_frame_owner` (a `DOM.getFrameOwner` call per
        attached page), never to matching `parentFrameId` against a
        candidate's own `targetId`: those two identifiers are *not* reliably
        equal for an ordinary page target (`Page.getFrameTree` showed a real
        target's own main frame id differing from its Chrome target id).
        `CDPSession.browser_session` is the same back-reference `_reattach()`
        already relies on; a Tab only holds its own session, not the pool.

        Falls back to self when no parent is attached or resolvable. The
        caller then skips `Page.bringToFront` rather than attempting it on
        an iframe and raising the same error, best-effort over a target we
        have no way to locate.
        """
        if self.type != "iframe":
            return self
        browser_session = self._session.browser_session
        if browser_session is None:
            return self
        page = browser_session._find_frame_tab(self._session.target_info)
        if page is not None:
            return Tab(page, page.target_info.get("targetId", ""), self._port)
        found = await browser_session.find_frame_owner(self._chrome_target_id)
        if found is None:
            return self
        parent_cdp, _ = found
        parent_target_id = parent_cdp.target_info.get("targetId", "")
        return Tab(parent_cdp, parent_target_id, self._port)

    @asynccontextmanager
    async def _ensure_front(self):
        """Raise this tab's window if Chrome has it backgrounded, then hold
        a per-Chrome-instance lock for the caller's whole action.

        Also the choke point for every input-dispatching method's dialog and
        file-chooser guarantees: it raises if the action triggered a
        `confirm()`/`prompt()` that got auto-rejected, or opened a file chooser
        nobody resolved, so `tab.click()` called directly from a gist gets
        the same "never silently succeed on a state CDP can't see" contract
        `browser_click` gets via `browser_dispatch._raise_on_unresolved_dialog`
        (see `cdp.unresolved_dialog_error`/`cdp.unresolved_filechooser_error`).

        The filechooser half polls briefly instead of reading the log once:
        `Page.fileChooserOpened` is genuinely async relative to the
        `Input.dispatch*Event` that triggers it (unlike a JS dialog, which
        blocks the renderer, and that command's own ack, until
        `Page.handleJavaScriptDialog` answers it), so the entry can land
        after this function's own dispatch already returned. Pairs with
        `cdp._record_filechooser_opened` logging synchronously rather than
        via `bg.spawn`, so once the event arrives nothing further delays it
        reaching the log.

        `click`/`tap`/`type_text`/`key`/... all ride `Input.dispatch*Event`,
        the renderer's real input pipeline, which Chrome silently drops for
        a tab whose window is occluded or backgrounded
        (`document.visibilityState === "hidden"`): the CDP command still
        acks, no exception is raised, and no handler on the page ever
        fires. Resolving a selector doesn't hit this; `DOM.getContentQuads`
        and `Runtime.evaluate` both work fine on a hidden tab, which is why
        the failure looks like nothing happened rather than an error. Costs
        one `Runtime.evaluate` per call, sent without awaiting so the body's
        own resolve shares its round trip, and `Page.bringToFront` only on
        the degraded path. The multi-window watch workflow this kernel exists
        for means N-1 tabs are hidden at any given time, so this can't be
        opt-in.

        Checks and fronts via `_front_target()`, not `self` directly: an
        iframe target has no window of its own to raise; its enclosing page
        does. Skips `Page.bringToFront` outright when that resolution falls
        back to an unresolvable iframe (`_front_target()`'s own fallback),
        rather than attempting it and raising the same top-level-only error.

        `Page.bringToFront` raises a window at the Chrome-instance level, not
        per-call. Two concurrent front-then-act sequences against different
        tabs of the *same* Chrome instance (even across two separate repld
        kernels pointed at the same `--remote-debugging-port`, which share no
        in-process state to coordinate through) can otherwise interleave: A
        fronts tab 1, B fronts tab 2 before A's dispatch lands, A's input
        goes to the wrong window. The lock is a blocking flock (`state.
        acquire_lock_blocking`, off-thread; `LOCK_EX` with no `LOCK_NB`
        genuinely blocks, and this runs from the kernel loop), held by the
        caller for its whole body via `async with`, not just the front call:
        a race that reopens between fronting and dispatching is the same
        race back. Releases itself on process death (POSIX flock semantics),
        so a crashed holder needs no cleanup.
        """
        fd = await asyncio.to_thread(acquire_lock_blocking, front_lock_for(self._port))
        try:
            front_target = await self._front_target()
            if front_target._session.auto_front:
                # Sent, not awaited: Chrome answers a session's commands in order, so
                # the body's first reads ride the same round trip. `_settle_front`
                # collects it before anything a hidden tab drops or throttles
                # (`_exec` for Input/captureScreenshot, `inject.check_actionable`).
                self._front_pending = _FrontProbe(
                    asyncio.get_running_loop().create_task(
                        self._probe_hidden(front_target), name="repld-front-probe"
                    ),
                    front_target,
                )
            # Recorded before yield so the check below only sees dialogs/
            # choosers this call triggered, not ones already sitting in the
            # log from an earlier action nobody read. Only raised on a clean
            # yield. A body that already raised (e.g. element not found)
            # propagates through yield itself and skips straight to finally.
            # The window opens after the flock: a span waiting on the lock
            # must not attribute another caller's events to itself. The
            # chooser poll runs inside it so a late fileChooserOpened is ours.
            # An iframe's page gets a window too: Chrome reports the iframe's
            # dialogs on the page's session, and outside an action they are the
            # human's, so the click that opened one would hang. Its file
            # choosers arrive on its own session.
            page = front_target._session
            async with page.action(), self._session.action():
                dialog_start = len(page._dialog_log)
                filechooser_start = len(self._session._filechooser_log)
                yield
                exc = unresolved_dialog_error(page._dialog_log, dialog_start)
                if exc is not None:
                    raise exc
                for _ in range(_FILECHOOSER_POLL_ITERS):
                    if len(self._session._filechooser_log) > filechooser_start:
                        break
                    await asyncio.sleep(_FILECHOOSER_POLL_INTERVAL_S)
                exc = unresolved_filechooser_error(
                    self._session._filechooser_log, filechooser_start
                )
                if exc is not None:
                    raise exc
        finally:
            self._drop_front()
            import os

            os.close(fd)

    async def _probe_hidden(self, front_target: Tab) -> bool:
        """Whether `front_target`'s window must be raised before input lands."""
        try:
            result = await front_target._exec(
                "Runtime.evaluate",
                {"expression": "document.visibilityState", "returnByValue": True},
            )
        except RuntimeError as exc:
            # A `view` lease forbids Runtime and bringToFront alike, so visibility
            # cannot be probed or fixed: carry on without fronting. A hidden tab
            # then hangs its capture to the command timeout, as it would unfronted.
            if not is_scope_refusal(exc):
                raise
            return False
        return (
            result.get("result", {}).get("value") == "hidden"
            and front_target.type != "iframe"
        )

    async def _settle_front(self) -> None:
        """Collect `_ensure_front`'s probe and raise the window if hidden.

        A no-op outside a span, or once collected. Concurrent callers share
        one settle and all wait for it; shielded, so one caller's cancellation
        does not fail the others."""
        pending = self._front_pending
        if pending is None:
            return
        if pending.settle is None:
            pending.settle = asyncio.get_running_loop().create_task(
                self._front_settle(pending), name="repld-front-settle"
            )
        await asyncio.shield(pending.settle)
        if self._front_pending is pending:
            self._front_pending = None

    @staticmethod
    async def _front_settle(pending: _FrontProbe) -> None:
        """Await the probe and front the target if it read hidden."""
        if await pending.probe:
            await pending.target._exec("Page.bringToFront")

    def _drop_front(self) -> None:
        """Forget an uncollected probe (the body raised before any input):
        cancelled in flight, else its outcome retrieved so asyncio stays quiet."""
        pending, self._front_pending = self._front_pending, None
        if pending is None:
            return
        for task in (pending.probe, pending.settle):
            if task is None:
                continue
            if not task.done():
                task.cancel()
            elif not task.cancelled():
                task.exception()

    async def set_viewport(self, width: int, height: int) -> None:
        """Emulate a fixed viewport (`Emulation.setDeviceMetricsOverride`).

        `deviceScaleFactor` pinned to 1 so page pixels are screenshot pixels.
        Use a fresh tab per distinct size; re-overriding an already-overridden
        tab can leave `clientWidth` and `innerWidth` disagreeing.
        """
        await self._exec(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
        )

    async def front(self) -> None:
        """Bring this tab's window to the front (`Page.bringToFront`).

        `click()`/`tap()`/`type_text()`/`key()` already do this automatically
        when the tab is backgrounded. Call this directly to raise a tab for
        its own sake (e.g. before a screenshot a human is watching for), or to
        avoid paying the visibility check on every call in a script that knows
        it's about to do a lot of input against one tab.
        """
        await self._exec("Page.bringToFront")

    @property
    def auto_front(self) -> bool:
        """Whether input actions and `screenshot()` raise this tab's window
        when Chrome reports it hidden (default True).

        Set False for a tab whose window belongs to someone else (a lent tab,
        say): their window stays where they put it, and input to it while
        hidden may be dropped. Kept on the tab's session, so it holds for
        every later `get()`.
        """
        return self._session.auto_front

    @auto_front.setter
    def auto_front(self, value: bool) -> None:
        """Write-through to the session so the flag persists across re-wrapping."""
        self._session.auto_front = bool(value)

    # ------------------------------------------------------------------

    async def js(
        self,
        expr: str,
        *,
        await_promise: bool = True,
        user_gesture: bool = True,
        timeout: float = 30,
    ) -> Any:
        """Evaluate a JavaScript expression in the page and return its value.

        `await_promise` (default True) awaits a Promise result like the
        DevTools console; pass False to return without awaiting.
        `user_gesture` simulates a user gesture (`isTrusted=true`).
        `timeout` bounds the wait; a page whose main thread is busy or frozen
        raises `RendererBusyError` (a `TimeoutError`) once the browser has
        answered a probe. Raises `BrowserJSError` when the JS throws and
        `NavigatedError` when the page navigates mid-evaluate (the expression
        was for the old page, so there is nothing to retry).
        """
        try:
            return await self._evaluate(expr, await_promise, user_gesture, timeout)
        except RuntimeError as exc:
            if not inject._is_stale(exc):
                raise
            preview = expr if len(expr) <= 80 else expr[:80] + "..."
            raise NavigatedError(
                f"page navigated or closed during js({preview!r})"
            ) from exc

    async def _evaluate(
        self, expr: str, await_promise: bool, user_gesture: bool, timeout: float
    ) -> Any:
        """Run one `Runtime.evaluate` and serialize its result by value."""
        result = await self._exec(
            "Runtime.evaluate",
            {
                "expression": expr,
                "userGesture": user_gesture,
                # replMode is how the DevTools console supports top-level await
                # (and let/const redeclaration across calls). Without it, any
                # `await` outside an async function is a parse-time SyntaxError.
                # replMode wraps the evaluation in its own completion promise,
                # which awaitPromise unwraps here. A promise *returned by* the
                # code keeps its identity (objectId) and is awaited below.
                "replMode": True,
                "awaitPromise": True,
            },
            timeout=timeout,
        )
        rv = self._js_result(result)

        if "objectId" in rv:
            if rv.get("subtype") == "promise" and await_promise is not False:
                result = await self._exec(
                    "Runtime.awaitPromise",
                    {"promiseObjectId": rv["objectId"], "returnByValue": True},
                    timeout=timeout,
                )
            else:
                # Serialize object results by value (returnByValue on the
                # initial evaluate would flatten promises to {} instead).
                result = await self._exec(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": rv["objectId"],
                        "functionDeclaration": "function () { return this; }",
                        "returnByValue": True,
                    },
                    timeout=timeout,
                )
            rv = self._js_result(result)

        return rv.get("value")

    @staticmethod
    def _js_result(result: dict) -> dict:
        """Extract the result object from an evaluate-style response, raising
        BrowserJSError if the response carries exceptionDetails."""
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            exc_obj = details.get("exception", {})
            text = exc_obj.get("description") or details.get("text", "JavaScript error")
            stack = _format_stack_trace(details.get("stackTrace"))
            url = details.get("url", "")
            line = details.get("lineNumber", 0)
            raise BrowserJSError(text, stack, url, line)
        return result.get("result", {})

    @staticmethod
    def _quad_center(quads: list) -> tuple[float, float]:
        """Center point from DOM.getContentQuads result."""
        quad = quads[0]
        xs = [quad[i] for i in range(0, 8, 2)]
        ys = [quad[i] for i in range(1, 8, 2)]
        return sum(xs) / 4, sum(ys) / 4

    async def _element_center_of(
        self, el: inject.ResolvedElement, selector: str
    ) -> tuple[float, float]:
        """Center point of a resolved element handle, scrolled into view first.

        The scroll is load-bearing: quads are viewport coordinates and
        clipping isn't visibility, so an element below a scroll fold (the
        page's or a scrollable listbox's) passes the visible check while its
        center lies outside the clip. A click there hits whatever is actually
        at that point. Best-effort: a detached or unscrollable node falls
        through to the hit test.

        `DOM.getContentQuads` returns no quads for a zero-area element; the
        bounding-rect fallback keeps a lone hidden match (an off-screen real
        control behind a styled proxy) addressable, per the resolve policy.
        """
        # One round trip, not two: Chrome runs a session's commands in order,
        # so the quads are read after the scroll lands.
        scroll, quads = await asyncio.gather(
            self._exec("DOM.scrollIntoViewIfNeeded", {"objectId": el.object_id}),
            self._exec("DOM.getContentQuads", {"objectId": el.object_id}),
            return_exceptions=True,
        )
        if isinstance(scroll, BaseException) and not isinstance(scroll, RuntimeError):
            raise scroll
        if isinstance(quads, BaseException):
            raise quads
        qs = quads.get("quads") or []
        if qs:
            return self._quad_center(qs)
        # Same frame-relative caveat as inject.hit_receipt: for a child-frame
        # element this returns coordinates relative to that frame, not the
        # page. Accepted here too, since it's the zero-area fallback only.
        result = await inject.call_engine(
            self,
            "function(el) { const r = el.getBoundingClientRect();"
            " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; }",
            [{"objectId": el.object_id}],
            frame_id=el.frame_id,
        )
        pos = result.get("result", {}).get("value")
        if pos is None:
            raise RuntimeError(f"Element not found: {selector}")
        return pos["x"], pos["y"]

    async def _receipt_for(
        self, el: inject.ResolvedElement, x: float, y: float, *, verb: str
    ) -> Receipt:
        """Build a Receipt by hit-testing *el* at (*x*, *y*)."""
        data = await inject.hit_receipt(self, el, x, y)
        t = data.get("target") or {}
        h = data.get("hit")
        tdesc = " / ".join(p for p in (t.get("preview"), t.get("sel")) if p)
        if data.get("related", True) or h is None:
            line = f"{verb}: {tdesc} ({x:.0f},{y:.0f})"
            if el.note:
                line += f" [{el.note}]"
            return Receipt(line=line)
        hdesc = " / ".join(p for p in (h.get("preview"), h.get("sel")) if p)
        return Receipt(
            line=f"warning: {verb} at ({x:.0f},{y:.0f}) hits {hdesc}, not {tdesc}",
            warning=True,
        )

    async def _plan_click_element(
        self,
        el: inject.ResolvedElement,
        *,
        selector: str,
        button: str = "left",
        click_count: int = 1,
    ) -> Action:
        """Coordinate resolution + hit receipt for a resolved element; the
        returned `Action` holds the dispatch. Planning moves the pointer.

        The mouse arrives (`mouseMoved`) before anything else runs. Found
        live: `mousePressed`/`mouseReleased` with no preceding move on an
        SVG diagram node fired pointerdown/mousedown/pointerup/mouseup but
        never native `click`, and every JS-observable cause was ruled out
        by direct instrumentation (pressed-element identity and DOM
        membership held throughout, no position shift, no
        `preventDefault()` at either event phase, no
        `setPointerCapture`). The actual gate lives above the DOM event
        model, in Chromium's own drag-detection state machine: Playwright's
        `CRMouse.move` skips its `DragManager`'s
        `interceptDragCausedByMove` specifically for click (the comment:
        "click relies on move-down-up protocol commands being sent
        synchronously"), and `CRMouse.down` skips dispatching
        `mousePressed` outright when the drag manager thinks a drag is
        already in flight, proof that native drag detection can preempt
        click handling invisibly to any JS instrumentation. Playwright's own
        `Mouse.click()` calls `move()` unconditionally before every
        `down()`/`up()` pair for exactly this reason; a plain
        `mousePressed`+`mouseReleased` is not sufficient on a page whose
        elements are drag targets. The hit test runs after the move (real
        DOM, not the pre-arrival one) but still *before* dispatch; the
        click's own handlers may re-render further still. When the point
        lands on something unrelated, a plain left-click switches to
        `element.click()`: dispatching at the coordinates can start a drag
        on a pan layer, while a DOM click reaches the resolved element the
        way assistive tech does. It is `isTrusted=false`, so the receipt
        names the path taken; it runs under a CDP user gesture, so a
        `window.open` in the handler is not popup-blocked the way an
        untrusted click's is (seen live: a Connect button under a reopened
        dropdown opened its session as a blocked popup). Modified clicks
        (right/double) have no `element.click()` equivalent and keep the
        coordinate dispatch plus the warning.
        """
        x, y = await self._element_center_of(el, selector)
        await self._exec(
            "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}
        )
        data = await inject.hit_receipt(self, el, x, y)
        t = data.get("target") or {}
        hit = data.get("hit")
        tdesc = " / ".join(p for p in (t.get("preview"), t.get("sel")) if p)

        if hit is not None and not data.get("related", True):
            hdesc = " / ".join(p for p in (hit.get("preview"), hit.get("sel")) if p)
            if button == "left" and click_count == 1:
                receipt = Receipt(
                    line=(
                        f"clicked via element.click(): {tdesc}, point "
                        f"({x:.0f},{y:.0f}) occluded by {hdesc}"
                    )
                )

                async def dispatch() -> Receipt:
                    await inject.call_engine(
                        self,
                        "function(el) { el.click(); }",
                        [{"objectId": el.object_id}],
                        frame_id=el.frame_id,
                        user_gesture=True,
                    )
                    return receipt

                return Action("click", receipt.line, (x, y), False, self, dispatch)
            receipt = Receipt(
                line=f"warning: clicked at ({x:.0f},{y:.0f}) hits {hdesc}, not {tdesc}",
                warning=True,
            )
        else:
            line = f"clicked: {tdesc} ({x:.0f},{y:.0f})"
            if el.note:
                line += f" [{el.note}]"
            receipt = Receipt(line=line)

        async def dispatch() -> Receipt:
            # Sent back to back, as Playwright's down/up are (see above).
            await asyncio.gather(
                *(
                    self._exec(
                        "Input.dispatchMouseEvent",
                        {
                            "type": event_type,
                            "x": x,
                            "y": y,
                            "button": button,
                            "clickCount": click_count,
                        },
                    )
                    for event_type in ("mousePressed", "mouseReleased")
                )
            )
            return receipt

        return Action("click", receipt.line, (x, y), receipt.warning, self, dispatch)

    async def _click_element(
        self,
        el: inject.ResolvedElement,
        *,
        selector: str,
        button: str = "left",
        click_count: int = 1,
    ) -> Receipt:
        """Plan and dispatch in one step, for callers already holding the front lock."""
        action = await self._plan_click_element(
            el, selector=selector, button=button, click_count=click_count
        )
        return await action.dispatch()

    @_routed_by_ref
    async def click(
        self,
        selector: str | tuple[float, float],
        *,
        button: str = "left",
        click_count: int = 1,
    ) -> Receipt:
        """Click an element, or an (x, y) / 'x,y' page point. Auto-waits up to
        2s, strictly resolved.

        Selector: CSS, text=Label, role=button[name='OK'], label=Name,
        tag:has-text('...'), or aria-ref=e12 from browser_tree. A selector
        matching more than one element (with no single visible winner) raises
        with a candidate digest instead of guessing. Waits for the element to
        be visible, enabled and stable, and returns a Receipt naming what the
        click actually hit.

        A point is CSS pixels in the viewport, for targets with no DOM to
        resolve (a canvas, a remote-screen viewer): nothing is waited for or
        checked, the receipt only names the element under the point.
        """
        async with self._ensure_front():
            action = await self._plan_click(
                selector, button=button, click_count=click_count
            )
            return await action.dispatch()

    @_routed_by_ref
    async def plan_click(
        self,
        selector: str | tuple[float, float],
        *,
        button: str = "left",
        click_count: int = 1,
    ) -> Action:
        """Resolve a click like `click()` but hold the dispatch: nothing is
        pressed until `.run()`. Takes the same selector or point.

        An element selector is resolved and hit-tested now, and the pointer
        moves onto it; a point is not checked at all until it runs.
        """
        async with self._ensure_front():
            return await self._plan_click(
                selector, button=button, click_count=click_count
            )

    async def _plan_click(
        self,
        selector: str | tuple[float, float],
        *,
        button: str,
        click_count: int,
    ) -> Action:
        """Unlocked core of `click`/`plan_click`; the caller holds `_ensure_front`."""
        pt = self._parse_point(selector)
        if pt is not None:
            x, y = pt
            return Action(
                "click_point",
                f"click ({x:.0f},{y:.0f})",
                (x, y),
                False,
                self,
                lambda: self._click_point(x, y, button=button, click_count=click_count),
            )
        sel = selector if isinstance(selector, str) else str(selector)
        el = await inject.resolve_actionable(
            self, sel, ("visible", "enabled", "stable")
        )
        return await self._plan_click_element(
            el, selector=sel, button=button, click_count=click_count
        )

    async def _click_point(
        self, x: float, y: float, *, button: str, click_count: int
    ) -> Receipt:
        """Mouse arrives first, then one press/release pair per click, counted.

        Same arrival rule as `_click_element`; `clickCount` runs 1..n so a
        double click reaches the page as `dblclick` rather than one press that
        claims a count of 2.
        """
        await self._exec(
            "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}
        )
        under = await self.js(
            f"(() => {{ const e = document.elementFromPoint({x}, {y}); if (!e) return null;"
            " return e.tagName.toLowerCase() + (e.id ? '#' + e.id : ''); })()",
            user_gesture=False,
        )
        for n in range(1, click_count + 1):
            for event_type in ("mousePressed", "mouseReleased"):
                await self._exec(
                    "Input.dispatchMouseEvent",
                    {
                        "type": event_type,
                        "x": x,
                        "y": y,
                        "button": button,
                        "clickCount": n,
                    },
                )
        return Receipt(line=f"clicked: ({x:.0f},{y:.0f}) on {under or 'nothing'}")

    async def wheel(
        self, x: float, y: float, *, dy: float = 0.0, dx: float = 0.0
    ) -> Receipt:
        """Scroll wheel at an (x, y) viewport point; positive dy scrolls down.

        A real wheel event, not a scroll offset: it reaches whatever listens
        for `wheel` at that point (a canvas, a map, a remote-screen viewer),
        which `tab.scroll()`'s touch gesture and `scrollBy` do not.
        """
        async with self._ensure_front():
            await self._exec(
                "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}
            )
            await self._exec(
                "Input.dispatchMouseEvent",
                {"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy},
            )
        return Receipt(line=f"wheel: ({x:.0f},{y:.0f}) dx={dx:g} dy={dy:g}")

    @_routed_by_ref
    async def hover(self, selector: str | tuple[float, float]) -> Receipt:
        """Move the mouse over an element (or an (x, y) / 'x,y' point) and
        leave it there.

        The selector form resolves strictly like `click()`. The coordinate
        form is for visual-only targets whose accessible proxy sits elsewhere
        (SVG diagram nodes with an off-canvas aria twin); there is no
        `element.click()`-style fallback for hover, so coordinates are the
        only route to those. Either way the pointer stays parked after the
        call, so `:hover` styling and mouseenter-revealed UI (menus, toolbars,
        tooltips) remain up for a following click, and the observation's
        `changes:` section reports what the hover revealed.
        """
        async with self._ensure_front():
            pt = self._parse_point(selector)
            if pt is not None:
                x, y = pt
                receipt = Receipt(line=f"hovering: ({x:.0f},{y:.0f})")
            else:
                sel = selector if isinstance(selector, str) else str(selector)
                el = await inject.resolve_actionable(self, sel, ("visible", "stable"))
                x, y = await self._element_center_of(el, sel)
                receipt = await self._receipt_for(el, x, y, verb="hovering")
            await self._exec(
                "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}
            )
            return receipt

    @staticmethod
    def _parse_point(spec: Any) -> tuple[float, float] | None:
        """(x, y) from an 'x,y' string or a 2-tuple; None means selector."""
        if isinstance(spec, (tuple, list)) and len(spec) == 2:
            return float(spec[0]), float(spec[1])
        if isinstance(spec, str):
            m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", spec)
            if m:
                return float(m.group(1)), float(m.group(2))
        return None

    async def _resolve_drag_point(
        self, spec: Any, *, timeout: float | None = None
    ) -> tuple[float, float, inject.ResolvedElement | None, str]:
        """(x, y, element-or-None, description) for a drag endpoint."""
        pt = self._parse_point(spec)
        if pt is not None:
            return pt[0], pt[1], None, f"({pt[0]:.0f},{pt[1]:.0f})"
        el = await inject.resolve_actionable(
            self, spec, ("visible", "stable"), timeout=timeout
        )
        x, y = await self._element_center_of(el, spec)
        preview, sel = await inject.describe_element(self, el)
        desc = " / ".join(p for p in (preview, sel) if p)
        return x, y, el, desc or str(spec)

    async def drag(
        self,
        source: str | tuple[float, float],
        to: str | tuple[float, float],
        *,
        steps: int = 12,
        duration_ms: int = 400,
        dwell_ms: int = 150,
    ) -> Receipt:
        """Mouse drag from *source* to *to*: press, paced moves, release,
        atomically in one call. Endpoints are selectors or (x, y) / 'x,y'.

        Gesture state (an app's mousemove tracking) cannot survive being
        split across separate calls, so the whole sequence is one method.
        Dispatches real mouse events (`buttons=1` held through the moves),
        covering pointer/mouse-event drag (SVG editors, drag libraries,
        sliders); native HTML5 `draggable=true` DnD rides a separate browser
        pipeline these events don't start, so a `changes: none` observation
        after dragging one is the tell.

        A drop target that only appears once the drag starts (drop zones) is
        handled: if *to* doesn't resolve up front, the drag begins and the
        selector is re-resolved mid-gesture, and so is one that is there but
        not visible yet. A *to* that gets no painted frame in 0.5 s is checked
        again with the full wait before the press, and fails unpressed unless
        that check finds it missing or not visible (a hidden *to* that is also
        moving reads as not stable); so does a *to* in a clipped iframe or a
        hidden tab. On a page that paints, a *to* that never holds still is
        pressed toward and fails mid-gesture.

        *dwell_ms* holds the pointer at the drop point (repeated same-position
        `mouseMoved` events) before releasing. Many editors run their own
        debounced hit-detection on move events and only arm a drop target
        once it reports itself hovered, which a same-frame arrive-then-release
        never gives time to fire. 0 disables the hold for gestures where it's
        pure overhead (sliders, whole-node moves).

        Refs of one attached iframe drag inside it. One end in such an iframe
        and the other elsewhere is refused before the press: the iframe's own
        session keeps the pointer past its border. Two viewport points of the
        page do cross it.
        """
        src_frame = await inject.find_ref_frame(self, source)
        to_frame = await inject.find_ref_frame(self, to)
        if src_frame is not None or to_frame is not None:
            for end, frame in ((source, src_frame), (to, to_frame)):
                if frame is None and str(end).startswith("aria-ref="):
                    # A dead ref raises here, naming the snapshot to take.
                    await inject.resolve_element(self, str(end))
            where = [
                f.target_id if f else self.target_id for f in (src_frame, to_frame)
            ]
            if src_frame is None or where[0] != where[1]:
                raise RuntimeError(
                    f"cannot drag between frames by ref: {source} is in {where[0]}, "
                    f"{to} in {where[1]}. Give both ends as 'x,y' points in the "
                    f"viewport of {self.target_id}"
                )
            return await src_frame.drag(
                source, to, steps=steps, duration_ms=duration_ms, dwell_ms=dwell_ms
            )
        async with self._ensure_front():
            x1, y1, src_el, src_desc = await self._resolve_drag_point(source)
            if src_el is not None:
                await self._warn_if_source_occluded(src_el, x1, y1)

            # Resolve the drop point before pressing when it already exists;
            # a wrong-direction first nudge matters at 6 px drag scale.
            drop = await self._resolve_drop_before_press(to)
            deferred_target = drop is None
            x2, y2, tgt_el, tgt_desc = drop or (0.0, 0.0, None, str(to))

            await self._exec(
                "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x1, "y": y1}
            )
            await self._exec(
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": x1,
                    "y": y1,
                    "button": "left",
                    "buttons": 1,
                    "clickCount": 1,
                },
            )
            # From here the button is down. Never leave the page mid-drag: the
            # release in `finally` fires at the last point the pointer reached.
            cur_x, cur_y = x1, y1

            async def _move(mx: float, my: float) -> None:
                nonlocal cur_x, cur_y
                cur_x, cur_y = mx, my
                await self._exec(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": mx, "y": my, "buttons": 1},
                )

            try:
                x2, y2, tgt_el, tgt_desc = await self._drag_initial_moves(
                    _move, deferred_target, x1, y1, x2, y2, tgt_el, tgt_desc, to
                )
                delay = duration_ms / max(steps, 1) / 1000
                sx, sy = cur_x, cur_y
                for i in range(1, steps + 1):
                    frac = i / steps
                    await _move(sx + (x2 - sx) * frac, sy + (y2 - sy) * frac)
                    await asyncio.sleep(delay)

                if dwell_ms > 0:
                    # Same-position moves, not a bare sleep: a debounced drop
                    # handler is listening for mousemove, and a hold with no
                    # events during it never reaches the handler at all.
                    for _ in range(3):
                        await _move(x2, y2)
                        await asyncio.sleep(dwell_ms / 3 / 1000)

                drop_note = ""
                warning = False
                if tgt_el is not None:
                    drop_note, warning = await self._check_drop_hit(tgt_el, x2, y2)
            finally:
                await self._exec(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": cur_x,
                        "y": cur_y,
                        "button": "left",
                        "buttons": 0,
                        "clickCount": 1,
                    },
                )
            return Receipt(
                line=(
                    f"dragged: {src_desc} ({x1:.0f},{y1:.0f}) -> "
                    f"({x2:.0f},{y2:.0f}) {tgt_desc}{drop_note}"
                ),
                warning=warning,
            )

    async def _resolve_drop_before_press(
        self, to: str | tuple[float, float]
    ) -> tuple[float, float, inject.ResolvedElement | None, str] | None:
        """The drop point, or None when *to* may be one the press mounts or reveals.

        What a press cannot change raises here, before the source is pressed (a
        page may read press and release as a click): an iframe too clipped for
        Chrome to render, a hidden tab, and, after a first check cut short by
        a slowly painting page, any failure of the full check but *to* not
        found or not visible. A hidden *to* that is also moving reads as not
        stable, so it raises too.
        """
        try:
            return await self._resolve_drag_point(to, timeout=0.5)
        except inject.NotRenderedError as exc:
            if exc.cause != "slow_paint":
                raise
        except RuntimeError:
            return None
        try:
            return await self._resolve_drag_point(to)
        except inject.NotActionableError as exc:
            if exc.missing not in ("attached", "visible"):
                raise
            return None

    async def _drag_initial_moves(
        self,
        _move: Callable[[float, float], Awaitable[None]],
        deferred_target: bool,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        tgt_el: inject.ResolvedElement | None,
        tgt_desc: str,
        to: str | tuple[float, float],
    ) -> tuple[float, float, inject.ResolvedElement | None, str]:
        """Threshold and micro-step moves at the start of a drag gesture.

        For a deferred target, crosses the dragstart threshold and resolves the
        drop selector mid-gesture. Otherwise, micro-steps out of a small origin
        before the main arc. Returns the (possibly re-resolved) drop point.
        """
        if deferred_target:
            # Cross the typical dragstart threshold so drag-revealed drop
            # zones mount, then resolve the selector for real. Two 2 px
            # diagonal steps, not one 4 px jump (same small-origin rule
            # as the micro-steps below).
            for d in (2.0, 4.0):
                await _move(x1 + d, y1 + d)
                await asyncio.sleep(0.03)
            return await self._resolve_drag_point(to)
        # Micro-steps first: a first move of distance/steps px exits a
        # small origin (a 10 px SVG port) before the app's drag-slop
        # threshold arms, and the whole gesture reads as a stray
        # click. 2 px increments stay inside anything big enough to
        # press; three of them cross any typical slop threshold.
        dist = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        for d in (2.0, 4.0, 6.0):
            if d >= dist:
                break
            await _move(x1 + (x2 - x1) * d / dist, y1 + (y2 - y1) * d / dist)
            await asyncio.sleep(0.03)
        return x2, y2, tgt_el, tgt_desc

    async def _warn_if_source_occluded(
        self, src_el: inject.ResolvedElement, x: float, y: float
    ) -> None:
        """Push a browser_warning if the drag source point is occluded."""
        data = await inject.hit_receipt(self, src_el, x, y)
        if data.get("hit") is None or data.get("related", True):
            return
        h = data["hit"]
        hdesc = " / ".join(p for p in (h.get("preview"), h.get("sel")) if p)
        _push_tab(
            self._session,
            f"drag source point ({x:.0f},{y:.0f}) occluded by {hdesc}",
            {"kind": "browser_warning", "target": self.target_id},
        )

    async def _check_drop_hit(
        self, tgt_el: inject.ResolvedElement, x: float, y: float
    ) -> tuple[str, bool]:
        """Hit-test the drop point and return (note suffix, warning flag)."""
        data = await inject.hit_receipt(self, tgt_el, x, y)
        if data.get("hit") is not None and not data.get("related", True):
            h = data["hit"]
            hdesc = " / ".join(p for p in (h.get("preview"), h.get("sel")) if p)
            return f", warning: drop point hits {hdesc}", True
        return "", False

    @_routed_by_ref
    async def type_text(
        self,
        selector: str,
        text: str,
        *,
        delay_ms: int = 0,
        press_enter: bool = False,
    ) -> Receipt:
        """Clear field and type text. Auto-waits up to 2s, strictly resolved.

        Selects all existing content, types over it via key events, then
        *verifies the value landed*. If the keystrokes changed nothing (the
        signature of a framework-controlled input swallowing them), it falls
        back to setting the value through the native prototype setter plus
        bubbled input/change events, and re-verifies. The Receipt says which
        path the text took.
        """
        async with self._ensure_front():
            el = await inject.resolve_actionable(
                self,
                selector,
                ("visible", "enabled", "editable", "stable"),
                pointer=False,
            )
            await self._exec("DOM.focus", {"objectId": el.object_id})
            await inject.call_engine(
                self,
                "function(el) { if (el.select) el.select();"
                " else el.ownerDocument.execCommand('selectAll'); }",
                [{"objectId": el.object_id}],
                frame_id=el.frame_id,
            )

            before = await inject.read_value(self, el)
            await self._type_chars(text, delay_ms=delay_ms)

            after = await inject.read_value(self, el)
            if after == text:
                note = "value verified"
            elif after == before:
                # Keystrokes changed nothing: a controlled input reverted them.
                # `after != before but != text` is deliberately NOT this branch:
                # a masking/formatting field transformed the input legitimately,
                # and overwriting it with the raw text would undo the widget.
                await inject.set_value_native(self, el, text)
                final = await inject.read_value(self, el)
                note = (
                    "value verified via native-setter fallback"
                    if final == text
                    else f"value not verified (got {final!r})"
                )
            else:
                note = f"value transformed to {after!r}"

            preview, sel = await inject.describe_element(self, el)
            tdesc = " / ".join(p for p in (preview, sel) if p)
            receipt = Receipt(line=f"typed into {tdesc} ({note})")

            if press_enter:
                # Not self.key() -- that re-acquires the same per-port front
                # lock this block already holds, and flock isn't reentrant
                # even within one process (two fds on the same file still
                # serialize), so it would deadlock against itself.
                await self._dispatch_key("Enter")
            return receipt

    async def _type_chars(self, text: str, *, delay_ms: int = 0) -> None:
        """Key events into whatever holds focus (shared core of `type_text`
        and `select_option`'s type-to-filter).

        Chrome answers a session's commands in order, so keyDown and keyUp
        sent together still execute press-before-release and cost one round
        trip instead of two. Without a per-key delay the entire string is
        dispatched in a single gather (one round trip total).
        """
        if delay_ms > 0:
            for char in text:
                await asyncio.gather(
                    self._exec(
                        "Input.dispatchKeyEvent",
                        {"type": "keyDown", "text": char},
                    ),
                    self._exec(
                        "Input.dispatchKeyEvent",
                        {"type": "keyUp", "text": ""},
                    ),
                )
                await asyncio.sleep(delay_ms / 1000)
        elif text:
            coros: list[Coroutine[Any, Any, dict]] = []
            for char in text:
                coros.append(
                    self._exec(
                        "Input.dispatchKeyEvent",
                        {"type": "keyDown", "text": char},
                    ),
                )
                coros.append(
                    self._exec(
                        "Input.dispatchKeyEvent",
                        {"type": "keyUp", "text": ""},
                    ),
                )
            await asyncio.gather(*coros)

    @_routed_by_ref
    async def select_option(self, selector: str, option: str) -> Receipt:
        """Select *option* in a dropdown, native `<select>` or custom listbox.

        Native `<select>`: finds the option by label (else value) and sets it
        through the prototype setter + input/change events. Custom widgets
        (react-select-style): clicks the field, waits for a `role=option`
        matching *option* (exact, then substring), clicks it. When the click
        focuses an element declaring `aria-autocomplete`, *option* is typed
        into it first and resolution runs against the filtered listbox,
        which is what reaches an option a virtualized list hasn't rendered.
        A miss lists the visible options' accessible names.
        """
        async with self._ensure_front():
            el = await inject.resolve_actionable(
                self, selector, ("visible", "enabled", "stable"), pointer=False
            )
            tag_r = await inject.call_engine(
                self,
                "function(el) { return el.tagName; }",
                [{"objectId": el.object_id}],
                frame_id=el.frame_id,
            )
            preview, sel = await inject.describe_element(self, el)
            tdesc = " / ".join(p for p in (preview, sel) if p)

            if tag_r.get("result", {}).get("value") == "SELECT":
                v = await inject.select_native(self, el, option)
                if not v.get("ok"):
                    raise RuntimeError(
                        f"option {option!r} not found in {tdesc}"
                        f" (options: {v.get('options')})"
                    )
                return Receipt(line=f'selected "{option}" in {tdesc}')

            await inject.check_actionable(self, el, ("visible",), selector=selector)
            await self._click_element(el, selector=selector)

            # Type-to-filter. aria-autocomplete on the freshly-focused element is
            # the widget's own declaration that typing narrows the listbox; going
            # through the filter is the only route to an option a virtualized
            # list keeps below its render window, where waiting can never make it
            # appear. The keystrokes go to document.activeElement regardless, so
            # the focused element is also the right one to ask.
            filtered = False
            ac = await inject.call_engine(
                self,
                "function() { const a = this.document.activeElement;"
                " const ac = a && a.getAttribute && a.getAttribute('aria-autocomplete');"
                " return !!ac && ac !== 'none'; }",
                [],
                frame_id=el.frame_id,
            )
            if ac.get("result", {}).get("value"):
                await self._type_chars(option)
                filtered = True

            opt_label = f"option {option!r}"
            opt_selectors = [
                f"role=option[name={selector_mod._text_body(option, exact=True)}]",
                f"role=option[name*={selector_mod._text_body(option, exact=True)}]",
            ]
            try:
                opt_el = await inject.resolve_engine_selectors(
                    self, opt_selectors, opt_label
                )
            except inject.AmbiguousSelectorError:
                raise
            except RuntimeError as exc:
                names = await inject.list_option_names(self, frame_id=el.frame_id)
                via = " and typing it into the filter" if filtered else ""
                if names:
                    raise RuntimeError(
                        f"{opt_label} not found after opening {tdesc}{via}"
                        f" (visible options: {names})"
                    ) from exc
                raise RuntimeError(
                    f"{opt_label} not found, no listbox opened after clicking {tdesc}{via}"
                ) from exc
            await inject.check_actionable(
                self, opt_el, ("visible", "stable"), selector=opt_label
            )
            # A just-opened menu is still moving: Popper repositions the listbox
            # after first paint, and the engine's 1-rAF stable check passes inside
            # that window. A click at the pre-reposition point lands outside the
            # menu. Sample the option's center 120 ms apart until it stops moving.
            loop = asyncio.get_running_loop()
            prev: tuple[float, float] | None = None
            deadline = loop.time() + 1.5
            while True:
                pos = await self._element_center_of(opt_el, opt_label)
                if (
                    prev is not None
                    and abs(pos[0] - prev[0]) < 1
                    and abs(pos[1] - prev[1]) < 1
                ):
                    break
                if loop.time() >= deadline:
                    break
                prev = pos
                await asyncio.sleep(0.12)
            await self._click_element(opt_el, selector=opt_label)

            # Verify what the widget *renders*: react-select never stores the
            # choice in input.value and puts role=combobox on the input itself, so
            # a `closest` self-match walks up two levels to the value container
            # instead. try/except: the click may have replaced the field element
            # outright, detaching our handle. Not a failure.
            verified = False
            try:
                v = await inject.call_engine(
                    self,
                    "function(el, opt) {"
                    " let root = el.closest('[role=\"combobox\"]');"
                    " if (!root || root === el)"
                    "   root = el.parentElement"
                    "     ? (el.parentElement.parentElement || el.parentElement) : el;"
                    " const t = (el.value || '') + ' ' + (root.textContent || '');"
                    " return t.includes(opt); }",
                    [{"objectId": el.object_id}, {"value": option}],
                    frame_id=el.frame_id,
                )
                verified = bool(v.get("result", {}).get("value"))
            except Exception:
                pass
            suffix = " (typed to filter)" if filtered else ""
            suffix += "" if verified else " (selection not verified)"
            return Receipt(line=f'selected "{option}" in {tdesc}{suffix}')

    async def key(self, key: str) -> None:
        """Dispatch one key press: a named key, a printable character, or a
        modifier combo.

        Accepts `KeyboardEvent.key` names ("Enter", "Backspace", "ArrowLeft",
        "F5", "Space" as an alias for " "), single printable characters ("a"),
        and "+"-joined combos with Ctrl/Control, Alt, Shift, Cmd/Meta
        modifiers ("Ctrl+A", "Shift+Tab"). A trailing "+" is the plus key
        itself ("Ctrl++").
        """
        async with self._ensure_front():
            await self._dispatch_key(key)

    async def keys(self, keys: list[str], *, delay_ms: int = 0) -> None:
        """Dispatch a sequence of key()/combo presses in one call.

        One round trip for a keyboard navigation flow ("Ctrl+A", then
        "Backspace", then arrows) instead of one per keypress. delay_ms adds a
        pause between presses for apps that debounce key handling.
        """
        async with self._ensure_front():
            for k in keys:
                await self._dispatch_key(k)
                if delay_ms:
                    await asyncio.sleep(delay_ms / 1000)

    async def _dispatch_key(self, spec: str) -> None:
        """Parse a key spec into CDP params and send keyDown + keyUp."""
        if spec.endswith("+"):
            # "Ctrl++" / bare "+": the key is a literal plus.
            key = "+"
            mod_part = spec[:-1].rstrip("+")
            mods = mod_part.split("+") if mod_part else []
        else:
            *mods, key = spec.split("+")
        modifiers = 0
        for m in mods:
            bit = _MODIFIER_BITS.get(m)
            if bit is None:
                raise ValueError(
                    f"unknown modifier {m!r} in {spec!r} (use Ctrl/Alt/Shift/Cmd)"
                )
            modifiers |= bit

        key = _KEY_ALIASES.get(key, key)
        code = _KEY_CODE.get(key, key)
        vk = _KEY_VK.get(key)
        if len(key) == 1:
            ch = key.upper()
            if ch.isalpha():
                code = f"Key{ch}"
            elif ch.isdigit():
                code = f"Digit{ch}"
            if vk is None and (ch.isalpha() or ch.isdigit()):
                vk = ord(ch)
        text = _KEY_TEXT.get(key)
        # A printable key produces its character, unless Ctrl/Alt/Meta is
        # held, where the browser runs the shortcut instead of inserting text.
        if text is None and len(key) == 1 and not (modifiers & 0b111):
            text = key

        for event_type in ("keyDown", "keyUp"):
            params: dict[str, Any] = {
                "type": event_type,
                "key": key,
                "code": code,
                "modifiers": modifiers,
            }
            if vk is not None:
                params["windowsVirtualKeyCode"] = vk
                params["nativeVirtualKeyCode"] = vk
            if event_type == "keyDown" and text:
                params["text"] = text
            await self._exec("Input.dispatchKeyEvent", params)

    async def _touch(
        self, type: str, touch_points: list[dict], timeout: float = 3
    ) -> None:
        """Dispatch a touch event with a timeout. Raises TimeoutError if the page's
        touch handler blocks (e.g. preventDefault on complex apps like Messenger)."""
        await self._exec(
            "Input.dispatchTouchEvent",
            {"type": type, "touchPoints": touch_points},
            timeout=timeout,
        )

    @_routed_by_ref
    async def tap(self, selector_or_x, y: float | None = None) -> Receipt:
        """Touch tap. Accepts a selector or (x, y) coordinates.

        Uses `Input.dispatchTouchEvent`, triggering touchstart/touchend
        listeners that `dispatchMouseEvent` won't reach. Use for mobile
        Chrome via ADB. The selector form resolves strictly, waits for
        visible/stable, and returns a Receipt like `click()`; the
        raw-coordinate form has no target element to check, so its receipt
        is just the point.
        """
        async with self._ensure_front():
            if y is not None:
                x = float(selector_or_x)
                receipt = Receipt(line=f"tapped ({x:.0f},{y:.0f})")
            else:
                selector = selector_or_x
                el = await inject.resolve_actionable(
                    self, selector, ("visible", "stable")
                )
                x, y = await self._element_center_of(el, selector)
                receipt = await self._receipt_for(el, x, y, verb="tapped")

            tp = [{"x": x, "y": y}]
            await self._touch("touchStart", tp)
            await self._touch("touchEnd", [])
            return receipt

    async def swipe(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        steps: int = 10,
        duration_ms: int = 300,
    ) -> None:
        """Touch swipe from (x1,y1) to (x2,y2).

        Dispatches touchStart -> touchMove x steps -> touchEnd.
        For scrolling on mobile Chrome via ADB.
        """
        async with self._ensure_front():
            await self._touch("touchStart", [{"x": x1, "y": y1}])
            delay = duration_ms / steps / 1000
            for i in range(1, steps + 1):
                frac = i / steps
                cx = x1 + (x2 - x1) * frac
                cy = y1 + (y2 - y1) * frac
                await self._touch("touchMove", [{"x": cx, "y": cy}])
                await asyncio.sleep(delay)
            await self._touch("touchEnd", [])

    @_routed_by_ref
    async def scroll(
        self,
        selector: str,
        dy: float = 0,
        dx: float = 0,
        *,
        steps: int = 10,
        duration_ms: int = 300,
    ) -> None:
        """Touch-scroll a container by (dx, dy) pixels. Auto-waits up to 2s.

        Sugar over `swipe()`: resolves selector to its center, then swipes in
        the opposite direction (`scrollBy` semantics: positive dy scrolls down,
        positive dx scrolls right). For scrolling on mobile Chrome via ADB.
        """
        el = await inject.resolve_element(self, selector)
        cx, cy = await self._element_center_of(el, selector)
        await self.swipe(cx, cy, cx - dx, cy - dy, steps=steps, duration_ms=duration_ms)

    async def tree(
        self,
        mode: str = "aria",
        *,
        at: str | tuple[float, float] | None = None,
        in_crop: str | None = None,
    ) -> list[str]:
        """Accessibility snapshot as text lines. Standalone read, no settle.

        `mode="aria"` (default): Playwright ariaSnapshot with `[ref=...]`
        handles, usable as `aria-ref=<ref>` selectors in click/type until
        navigation, reattach or the element's removal; a later snapshot gives
        a renamed element a new ref. `mode="ax"`: the raw CDP
        accessibility tree (pierces same-process iframes, no refs).

        `at=(x, y)` / `'x,y'` hit-tests that point instead and returns a
        small elided tree rooted there, with real `[ref=...]` handles (same
        engine as `mode="aria"`, just scoped). Ignores mode, and always also
        captures a screenshot cropped to the hit, for "where is this on the
        page" when you have a coordinate (a screenshot region, a failed click)
        rather than a selector to grow a tree from. A point that lands on an
        iframe reports the redirect (target + translated local coordinate)
        instead of a tree; cross-frame hit-testing needs a second call
        against that target's own session.

        `in_crop=<path>` reinterprets `at=` as a pixel *within* an earlier
        seed's screenshot instead of a page coordinate. The crop embeds its
        own translation (`repld.browser.png.embed_crop_metadata`), so picking
        a point you see in that image needs no scale/offset math of your own:
        pass it straight through and this seeds the page at the point it
        actually corresponds to.
        """
        from .observe import (
            build_aria_tree,
            build_tree,
            format_seeded_tree,
            seeded_tree,
        )

        if at is not None:
            pt = self._parse_point(at)
            if pt is None:
                raise ValueError(f"tree(at=...) needs 'x,y' or (x, y), got {at!r}")
            if in_crop is not None:
                from .png import read_crop_metadata

                meta = read_crop_metadata(in_crop)
                if meta is None:
                    raise ValueError(
                        f"{in_crop!r} carries no repld crop metadata. Pass a "
                        "path from a previous browser_tree(at=...) screenshot, "
                        "or drop in_crop= and pass at= as a page coordinate"
                    )
                local_x, local_y = pt
                origin = meta["crop_origin"]
                pt = (
                    origin["x"] + local_x / meta["scale"],
                    origin["y"] + local_y / meta["scale"],
                )
            result = await seeded_tree(self, *pt)
            return format_seeded_tree(result, *pt, self)
        if in_crop is not None:
            raise ValueError("in_crop needs at= (a pixel within that crop)")
        if mode == "ax":
            return await build_tree(self)
        return await build_aria_tree(self)

    async def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        body: dict | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict:
        """In-page JS fetch with Python-ergonomic args.

        Returns `{status, ok, body, base64Encoded}`. Body is auto-parsed as
        JSON whenever it's valid JSON, regardless of Content-Type, since
        plenty of real APIs serve JSON as text/plain or text/html and get it
        wrong. A non-JSON text body is returned as-is. Binary responses
        (invalid UTF-8) are base64-encoded and returned with
        `base64Encoded=True`, matching the `{body, base64Encoded}` convention
        used by `tab.body()` / `Fetch.getResponseBody`. Content-Type defaults
        to application/json for a dict body, application/x-www-form-urlencoded
        for a string body; pass `headers={"Content-Type": ...}` to override
        (e.g. for a raw JSON string or plain text body).
        """
        body_js = "undefined"
        if body is not None:
            if isinstance(body, dict):
                body_js = json.dumps(json.dumps(body))  # JSON-encode the string
            else:
                body_js = json.dumps(str(body))

        h: dict[str, str] = {}
        if body is not None:
            h["Content-Type"] = (
                "application/json"
                if isinstance(body, dict)
                else "application/x-www-form-urlencoded"
            )
        if headers:
            # Caller headers win outright, including overriding the default
            # Content-Type above (matched case-insensitively per HTTP spec).
            ct_key = next((k for k in h if k.lower() == "content-type"), None)
            if ct_key and any(k.lower() == "content-type" for k in headers):
                del h[ct_key]
            h.update(headers)
        headers_js = json.dumps(h) if h else "undefined"

        code = f"""
(async function() {{
  const opts = {{
    method: {json.dumps(method)},
    body: {body_js},
    headers: {headers_js},
  }};
  const r = await fetch({json.dumps(url)}, opts);
  const buf = await r.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let body, base64Encoded = false;
  try {{
    body = new TextDecoder('utf-8', {{fatal: true}}).decode(bytes);
    // Try JSON regardless of Content-Type; plenty of real APIs mislabel
    // JSON as text/plain or text/html. A non-JSON string falls through.
    if (body) {{
      try {{ body = JSON.parse(body); }} catch(e) {{}}
    }}
  }} catch(e) {{
    // Invalid UTF-8, binary payload. toBase64() is Chrome 140+, which is
    // repld's floor; the btoa fallback it replaced had to chunk by hand,
    // because String.fromCharCode spread over a whole buffer blows the call
    // stack somewhere north of 64K arguments.
    body = bytes.toBase64();
    base64Encoded = true;
  }}
  return {{status: r.status, ok: r.ok, body: body, base64Encoded: base64Encoded}};
}})()
"""
        return await self.js(code, await_promise=True)

    @_routed_by_ref
    async def wait_for(self, selector: str, *, timeout: float = 5.0) -> None:
        """Wait for an element matching *selector* to appear in the DOM.

        Uses the same selector syntax as click/type_text (CSS, `text=`,
        `role=`, `label=`, `:has-text`). Existence only, no strictness or
        visibility, so it can watch for elements a later click would still
        have to disambiguate. Polls every 0.1s up to *timeout* seconds.
        Raises `RuntimeError` if the element never appears.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        while not await inject.selector_exists(self, selector):
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError(f"Element not found: {selector}")
            await asyncio.sleep(0.1)

    async def wait_for_idle(self, *, timeout: float = 5.0, quiet: float = 0.5) -> int:
        """Wait for network idle. Returns settle time in ms."""
        from .observe import settle

        return await settle([self], timeout=timeout, quiet=quiet)

    async def dismiss_dialog(
        self, accept: bool = True, prompt_text: str | None = None
    ) -> str:
        """Answer the dialog open on this tab, or pre-arm the next one.

        On an `agent` tab dialogs are answered the instant they open, so
        nothing hangs, but `confirm()`/`prompt()` reject by default and the
        action that triggered one raises instead of returning a receipt, since
        accepting one is never guessed. Call this first with `accept=True`,
        then repeat the action, to get the dialog to actually accept.
        One-shot: consumed by the next dialog, then reverts to the reject
        default.

        A `shared` tab's dialog is left to the human; if one is open now,
        this answers it for them instead of pre-arming.
        """
        opened = self._session._open_dialog
        params: dict = {"accept": accept}
        if prompt_text is not None:
            params["promptText"] = prompt_text
        if opened is not None:
            opened["answered_by"] = "agent"
            await self._exec("Page.handleJavaScriptDialog", params)
            return f"Answered the open dialog on {self.target_id}"
        policy: dict = {"accept": accept}
        if prompt_text is not None:
            policy["promptText"] = prompt_text
        self._session._dialog_policy = policy
        return f"Next dialog on {self.target_id} will be {'accept' if accept else 'reject'}ed"

    async def take(self) -> str:
        """Make this tab `agent` and hold it: repld answers its dialogs and file
        pickers between actions too, not only inside its own.

        A `get()`/`watch()` tab starts `shared` and an `open()` tab answers
        prompts only while an agent action is in flight, so a human's own
        dialog and picker stay native. Its out-of-process iframes are attached,
        as an `open()` tab's are.
        """
        await self._session.set_mode("agent", explicit=True)
        if self._session.browser_session is not None:
            await self._session.browser_session.attach_frames(self._chrome_target_id)
        return f"{self.target_id} is now agent: repld answers native prompts here"

    async def release(self) -> str:
        """Make this tab `shared`: dialogs and file pickers are left to the human."""
        await self._session.set_mode("shared")
        return f"{self.target_id} is now shared: native prompts are left to the human"

    async def expect_file_chooser(self, paths: list[str]) -> str:
        """Pre-arm the files to hand the next native file-chooser prompt on
        this tab (a real `<input type=file>` click).

        Mirrors dismiss_dialog: there's no safe default file selection to
        guess, so without this the chooser stays open until set_files()
        answers it. One-shot: consumed by the next Page.fileChooserOpened.
        On a `shared` tab the picker is intercepted for that one chooser only.
        """
        await self._session.intercept_file_chooser(True)
        self._session._filechooser_policy = {"paths": list(paths)}
        return (
            f"Next file chooser on {self.target_id} will receive {len(paths)} file(s)"
        )

    async def _probe_files_readable(self, backend_node_id: int) -> str:
        """Raise if the page cannot read a file just set on the input; return a
        note when the probe could not run.

        `DOM.setFileInputFiles` succeeds for a path the browser process cannot
        open (an Android `media_rw` file), and the failure only surfaces as a
        `NotReadableError` when the page reads the File.
        """
        node = await self._exec("DOM.resolveNode", {"backendNodeId": backend_node_id})
        try:
            result = await self._exec(
                "Runtime.callFunctionOn",
                {
                    "objectId": node["object"]["objectId"],
                    "functionDeclaration": """async function () {
                    const bad = [];
                    for (const f of this.files || []) {
                        try { await f.slice(0, 1).arrayBuffer(); }
                        catch (e) { bad.push(f.name + ': ' + e.name); }
                    }
                    return bad;
                }""",
                    "awaitPromise": True,
                    "returnByValue": True,
                },
                timeout=_PROBE_TIMEOUT_S,
            )
        except TimeoutError:
            # A hidden page throttles the awaited arrayBuffer(); the files are set.
            return " (readability not verified: the page did not answer, tab may be hidden)"
        bad = result.get("result", {}).get("value") or []
        if bad:
            raise RuntimeError(
                "files set but unreadable by the page (" + "; ".join(bad) + "). "
                "The browser cannot open the path; on a device it must be readable "
                "by Chrome's uid"
            )
        return ""

    async def set_files(self, paths: list[str]) -> str:
        """Resolve the most recent unanswered file chooser on this tab or an
        attached iframe of it, whose choosers Chrome reports as its own.

        Empty paths cancels it, same as declining the real picker.
        """
        from .observe import _discover_iframe_children

        browser_session = self._session.browser_session
        frames: list[Tab] = []
        # Owners are asked for only when some iframe has a chooser: the question
        # goes to every attached page, and a busy one would hold up this tab's.
        if browser_session is not None and any(
            s._filechooser_pending and s.target_info.get("type") == "iframe"
            for s in browser_session._sessions.values()
        ):
            frames = await _discover_iframe_children(self, browser_session)
        waiting = [
            (pending, t)
            for t in (self, *frames)
            if (pending := t._session._filechooser_pending) is not None
        ]
        if not waiting:
            raise RuntimeError(
                f"no open file chooser on {self.target_id}. Trigger one "
                "first (click the upload control), or call "
                "expect_file_chooser(paths) before clicking to pre-arm it"
            )
        pending, latest = max(waiting, key=lambda w: w[0]["opened_at"])
        return await latest._answer_file_chooser(pending["backend_node_id"], paths)

    async def _answer_file_chooser(self, node: int, paths: list[str]) -> str:
        """Hand `paths` to the chooser pending on this very session, whose
        input is `node`."""
        self._session._filechooser_pending = None
        await self._exec(
            "DOM.setFileInputFiles", {"files": list(paths), "backendNodeId": node}
        )
        note = await self._probe_files_readable(node) if paths else ""
        for entry in reversed(self._session._filechooser_log):
            if not entry["resolved"]:
                entry["resolved"] = True
                entry["paths"] = list(paths)
                entry["source"] = "manual"
                break
        return f"{len(paths)} file(s) set on {self.target_id}{note}"

    async def expect_auth(self, username: str, password: str) -> str:
        """Pre-arm credentials for the next HTTP Basic/Digest auth challenge
        on this tab. One-shot: consumed by the next `Fetch.authRequired`, then
        reverts to the claim rule (cancelled inside an agent action or on a
        taken tab, Chrome's own prompt otherwise). Only fires on a tab with
        Fetch enabled (`get()`/`open()`, or explicit capture); see
        `cdp._handle_auth`.
        """
        self._session._auth_policy = {"username": username, "password": password}
        return f"Next auth challenge on {self.target_id} will use the given credentials"

    async def grant_permissions(
        self, permissions: list[str], origin: str | None = None
    ) -> str:
        """Pre-authorize permissions (e.g. 'geolocation', 'notifications',
        'camera', 'microphone') for this tab's origin, so a page request
        never surfaces Chrome's native permission bubble (invisible to CDP
        the same way a file chooser is, but with no interceptable event to
        report it after the fact, so this has to be called *before* the
        page asks). Explicit and opt-in: nothing is pre-authorized by
        default, since silently granting camera/mic access is a real change
        to what the page can do, not a UI blind spot to paper over.
        """
        browser_session = self._session.browser_session
        if browser_session is None:
            raise RuntimeError(
                f"no browser session to grant permissions on for {self.target_id}"
            )
        target_origin = origin or _origin_of(self.url)
        await browser_session.execute(
            "Browser.grantPermissions",
            {"permissions": permissions, "origin": target_origin},
        )
        return f"granted {', '.join(permissions)} for {target_origin}"

    async def _wait_condition(self, timeout: float = _DEFAULT_READY_TIMEOUT_S) -> None:
        """Resolve and poll the ready signal, then record whether it was an
        explicit `ready=` (confirmed) or the `readyState` fallback (a guess).

        Recorded only once the poll actually succeeds, since a raise leaves
        the Tab unusable and must not leave a stale `confirmed=True` behind.
        """
        ready = self._ready or "document.readyState === 'complete'"
        await self._await_ready_signal(ready, timeout)
        self._session._ready_confirmed = bool(self._ready)

    async def _wait_ready(self, timeout: float = _DEFAULT_READY_TIMEOUT_S) -> None:
        """Wait for the ready signal after navigation/reload, then network idle."""
        await self._wait_condition(timeout)
        await self.wait_for_idle(timeout=2.0, quiet=0.3)

    async def _refresh_target_info(self) -> None:
        """Sync `target_info` with Chrome immediately, rather than waiting on
        the async `Target.targetInfoChanged` broadcast that normally updates
        it (`session.py`'s `_handle_browser_event`). That event can lag a
        navigate by a couple hundred ms behind what the page itself already
        reports, and `_glob_target_id`'s fast path (`browser.py`) reads this
        field directly. A `browser.get(url)` for the tab that just navigated
        there could still miss it.
        """
        result = await self._exec(
            "Target.getTargetInfo", {"targetId": self._chrome_target_id}
        )
        info = result.get("targetInfo")
        if info:
            self._session.target_info = info

    async def reload(self) -> None:
        """Reload the page, then wait for the ready signal."""
        async with self._session.action():
            await self._exec("Page.reload")
            await self._wait_ready()
            await self._refresh_target_info()

    async def navigate(self, url: str) -> None:
        """Navigate to URL, then wait for the ready signal."""
        async with self._session.action():
            dialog_start = len(self._session._dialog_log)
            filechooser_start = len(self._session._filechooser_log)
            await self._exec("Page.navigate", {"url": url})
            await self._wait_ready()
            await self._refresh_target_info()
            exc = unresolved_dialog_error(self._session._dialog_log, dialog_start)
            if exc is not None:
                raise exc
            exc = unresolved_filechooser_error(
                self._session._filechooser_log, filechooser_start
            )
            if exc is not None:
                raise exc

    async def close(self) -> None:
        """Close this tab (Target.closeTarget). Session cleanup follows from
        the resulting Target.targetDestroyed event, same as a user closing it."""
        self._session.closing = True
        try:
            await self._exec("Target.closeTarget", {"targetId": self._chrome_target_id})
        except BaseException:
            # Still open: a later outside close must announce.
            self._session.closing = False
            raise

    async def screenshot(
        self,
        *,
        full_page: bool = False,
        force: bool = False,
        path: str | None = None,
    ) -> dict:
        """Capture a native-resolution PNG screenshot.

        Raises if the capture exceeds the vision API's token budget instead
        of silently shrinking it; pass `force=True` to send it natively
        anyway, or crop to a smaller region when the goal is fitting the
        budget without losing detail (`browser_tree(at=...)` does this).
        Budget is checked against the PNG's real pixel dimensions, not
        `Page.getLayoutMetrics`' CSS-pixel viewport size; they diverge by
        the device pixel ratio, and the vision API tokenizes on real pixels.

        Fronts the tab first and holds the front lock for the whole capture.
        `Page.captureScreenshot` on a backgrounded tab otherwise hangs for
        the full CDP command timeout rather than erroring or no-opping, and
        without the lock another tab's concurrent front-then-act could steal
        focus between fronting and the actual capture, screenshotting the
        wrong window.
        """
        async with self._ensure_front():
            params: dict = {"format": "png"}
            if full_page:
                params["captureBeyondViewport"] = True
            result = await self._exec("Page.captureScreenshot", params)
            img_bytes = base64.b64decode(result.get("data", ""))

        # Image.open() is lazy (.size reads only the header, not the full
        # pixel buffer), so this is cheap enough to run on the loop.
        w, h = _png_size(img_bytes)
        check_budget(w, h, force=force)

        if path:
            out = pathlib.Path(path)
            # Caller picked the location; respect their umask.
            await asyncio.get_running_loop().run_in_executor(
                None, out.write_bytes, img_bytes
            )
        else:
            out = await save_capture("screenshot", self.target_id, img_bytes)
        return {
            "path": str(out),
            "width": w,
            "height": h,
            "bytes": len(img_bytes),
        }

    # ------------------------------------------------------------------
    # Captchas
    # ------------------------------------------------------------------

    async def captchas(self) -> list[captcha_mod.Captcha]:
        """Captcha widgets in this page: reCAPTCHA v2/v3, hCaptcha, Turnstile,
        Arkose, each with its state (`unsolved`, `challenge` open, `solved`,
        or `invisible` for a scored v3). Read from the page's own document by
        vendor fingerprint, so a captcha inside a same-process child iframe is
        not seen. Detection only: a human solves it, see `wait_captcha`.
        """
        return await captcha_mod.detect(self)

    async def wait_captcha(
        self, timeout: float = captcha_mod.WATCH_S
    ) -> list[captcha_mod.Captcha]:
        """Wait until no captcha on this page needs a human (polled each
        second), returning what was found. Raises TimeoutError naming what is
        still unsolved. The hand-off: tell the human which tab, await this.
        """
        return await captcha_mod.wait_solved(self, timeout)

    # ------------------------------------------------------------------
    # Controls protocol
    # ------------------------------------------------------------------

    async def controls(self) -> dict | None:
        """Snapshot controls from window.controls.describeAll(). Returns None if absent."""
        result = await self._exec(
            "Runtime.evaluate",
            {
                "expression": "window.controls?.describeAll()",
                "returnByValue": True,
                "awaitPromise": False,
            },
        )
        value = result.get("result", {}).get("value")
        return value if isinstance(value, dict) else None

    async def invoke(self, control: str, action: str, args: dict | None = None) -> dict:
        """Invoke a control action via window.controls.invoke(). Returns InvokeResult."""
        async with self._session.action():
            dialog_start = len(self._session._dialog_log)
            filechooser_start = len(self._session._filechooser_log)
            args_js = json.dumps(args) if args else "{}"
            code = f"window.controls.invoke({json.dumps(control)}, {json.dumps(action)}, {args_js})"
            result = await self._exec(
                "Runtime.evaluate",
                {"expression": code, "returnByValue": True, "awaitPromise": True},
            )
            exc = unresolved_dialog_error(self._session._dialog_log, dialog_start)
            if exc is not None:
                raise exc
            exc = unresolved_filechooser_error(
                self._session._filechooser_log, filechooser_start
            )
            if exc is not None:
                raise exc
        value = result.get("result", {}).get("value")
        if value is None:
            desc = result.get("result", {}).get("description", "")
            raise RuntimeError(f"invoke failed: {desc}")
        return value

    async def cookies(self) -> list[dict]:
        """Return all cookies for this tab via CDP."""
        result = await self._exec("Network.getCookies")
        return result.get("cookies", [])

    async def http_client(self, *, base_url: str | None = None, **kwargs: Any) -> Any:
        """Build an `httpx.AsyncClient` carrying this tab's current cookies.

        Requires the `http` extra. `base_url` defaults to this tab's origin,
        so relative URLs behave the same as they did through `tab.fetch()`.
        Extra kwargs pass through to `httpx.AsyncClient`. Return type is
        `Any` (not `httpx.AsyncClient`) so this module never imports httpx
        unconditionally; that would break every browser-only install that
        lacks the extra.
        """
        try:
            import httpx
        except ImportError:
            raise RuntimeError(
                "tab.http_client() requires the `http` extra. "
                "Install with: uv tool install repld-tool[browser,http] "
                "(both extras: a tool install names the whole set, and "
                "[http] alone would drop browser)"
            ) from None
        if base_url is None:
            from urllib.parse import urlsplit

            parts = urlsplit(self.url)
            base_url = f"{parts.scheme}://{parts.netloc}"
        jar = httpx.Cookies()
        for c in await self.cookies():
            jar.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
        return httpx.AsyncClient(base_url=base_url, cookies=jar, **kwargs)

    async def cdp(self, method: str, **params: Any) -> dict:
        """Raw CDP passthrough."""
        return await self._exec(method, params if params else None)

    async def screencast(
        self,
        handler: screencast.Handler,
        *,
        format: str = "jpeg",
        quality: int = 60,
        max_width: int | None = None,
        max_height: int | None = None,
        every_nth_frame: int = 1,
    ) -> screencast.Screencast:
        """Stream this tab's repaints to `handler(Frame)`, sync or async.

        One stream per tab. A frame is acked after its handler returns, so a
        slow handler lowers the frame rate. A backgrounded tab does not
        repaint: `await tab.front()` first.
        """
        sc = screencast.begin(
            self._session,
            handler,
            format=format,
            quality=quality,
            max_width=max_width,
            max_height=max_height,
            every_nth_frame=every_nth_frame,
        )
        try:
            await self._exec("Page.startScreencast", sc.params)
        except BaseException:
            screencast.discard(sc)
            raise
        return sc

    def __repr__(self) -> str:
        """Compact identifier: target ID, mode, URL, and ready status."""
        rc = " ready=confirmed" if self.ready_confirmed else ""
        return f"<Tab {self.target_id} {self.mode} {self.url!r}{rc}>"
