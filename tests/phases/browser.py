"""Phase 6: Tool registration, gist auto-reload, browser integration.

`smoketest.py` spawns a throwaway headless Chrome for this phase (see
`harness.ThrowawayChrome`), isolated from whatever else is attached to the
developer's own debug Chrome. A run without one fails; `REPLD_CHROME_PORT`
is set to the spawned port and `REPLD_TEST_CHROME_PROFILE` to its profile
dir. The checks touch only tabs they created
themselves. Every one carries
`_MARKER` in its URL, which is both how the watch pattern finds it and how
`_close_marked_tabs` cleans up — including on the failure path, so a broken
run can't leave tabs behind for the next one to trip over.
"""

import ast
import asyncio
import contextlib
import http.server
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from harness import REPO, Bridge, Kernel, assert_eq, assert_true, content_text

from phases.gates import _dashboard_rpc
from repld import paths


def _cdp() -> str:
    """The throwaway Chrome's CDP HTTP origin, from the port `smoketest.py` exports."""
    return f"http://localhost:{os.environ['REPLD_CHROME_PORT']}"


# Distinctive enough that a watch pattern built from it can't match anything of
# the developer's. A bare word on purpose: Chrome may hand the URL back
# percent-encoded (`%3Ctitle%3E…`), which would defeat matching on markup.
_MARKER = "repld-smoketest"
_TEST_URL = f"data:text/html,<title>{_MARKER}</title><p>{_MARKER}</p>"

# Selector-ranking fixture. Attribute values are deliberately unquoted (valid
# HTML5 while they contain no spaces) so the markup survives being nested three
# quoting levels deep — Python source → exec cell → JS string literal.
# The hidden member of each pair comes first in document order. The first
# label's *input* is hidden along with it (a hidden duplicate form section):
# accessible names come from the label association whether or not the label is
# rendered, so a visible input under a hidden label is a genuine second match
# — strict resolution would rightly call that ambiguous rather than rank it.
_SEL_HTML = (
    "<button id=hb style=display:none>Save</button>"
    "<button id=vb>Save</button>"
    "<label id=l1 for=i1 style=display:none>Name</label>"
    "<input id=i1 style=display:none>"
    "<label id=l2 for=i2>Name</label><input id=i2>"
)
_SEL_CASES = [
    ("text=Save", "vb"),
    ('role=button[name="Save"]', "vb"),
    ("button:has-text('Save')", "vb"),
    ("label=Name", "i2"),
]


def _check_chrome(label: str) -> None:
    """Raise unless the browser stack can run here: `websockets` importable and Chrome answering."""
    try:
        import websockets  # noqa: F401
    except ImportError:
        raise AssertionError(
            f"{label}: websockets not installed (uv sync --extra browser)"
        ) from None
    try:
        with urllib.request.urlopen(f"{_cdp()}/json/version", timeout=2) as r:
            r.read()
    except Exception as e:
        raise AssertionError(f"{label}: Chrome not reachable at {_cdp()} ({e})") from e


def _close_marked_tabs() -> None:
    """Close every tab this phase opened. Best-effort; never raises.

    Matches on the URL rather than a target id: repld's short `9222:abc123`
    form keeps only 6 hex characters of Chrome's 32-char target id, so it
    cannot be expanded back into something `/json/close` accepts.
    """
    try:
        with urllib.request.urlopen(f"{_cdp()}/json/list", timeout=2) as r:
            targets = json.load(r)
    except Exception:
        return
    for t in targets:
        if _MARKER not in t.get("url", ""):
            continue
        try:
            with urllib.request.urlopen(
                f"{_cdp()}/json/close/{t['id']}", timeout=2
            ) as r:
                r.read()
        except Exception:
            pass


def phase_6_png_resize(_kernel: Kernel) -> None:
    """Pure-function checks for browser/png.py — no kernel or Chrome needed."""
    from PIL import Image

    from repld.browser.png import _MAX_PX, _MAX_TOKENS, _model_dims, _resize_png

    for mode, kind in [("RGBA", "rgba"), ("P", "palette"), ("L", "grayscale")]:
        img = Image.new(mode, (40, 30), 0)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        resized = _resize_png(buf.getvalue(), 10, 8)
        out = Image.open(io.BytesIO(resized))
        assert_eq(out.size, (10, 8), f"_resize_png resizes a {kind} PNG")
    print("  ✓ _resize_png: rgba/palette/grayscale PNGs all resize correctly")

    def _tok(px: int) -> int:
        return (px - 1) // 28 + 1

    for w, h in [(3000, 3000), (4000, 1000), (1000, 4000), (100, 100)]:
        tw, th = _model_dims(w, h)
        assert_true(tw <= _MAX_PX and th <= _MAX_PX, f"_model_dims({w},{h}) <= max px")
        assert_true(
            _tok(tw) * _tok(th) <= _MAX_TOKENS,
            f"_model_dims({w},{h}) within token budget",
        )
    assert_eq(
        _model_dims(100, 100), (100, 100), "_model_dims leaves small images alone"
    )
    print("  ✓ _model_dims: token-budget invariants hold across sizes")


def phase_6_connect_race(_kernel: Kernel) -> None:
    """Concurrent connects collapse to one, and the fetch lock can't deadlock.

    No kernel or Chrome — both are pure asyncio shapes. Two parallel `browser_*`
    tool calls on a cold pool is the ordinary way to reach the first, and the
    second is a hazard the fix for the third introduced: `enable_fetch` holding
    a lock across `Fetch.enable` can be re-entered by
    `BrowserSession._reattach_core` when that command trips a reconnect.
    """
    from repld.browser import Browser, BrowserPool
    from repld.browser.cdp import CDPSession

    class _FakeWS:
        async def close(self) -> None: ...

    async def _connect_once() -> int:
        b = Browser(port=9999)
        calls: list[int] = []

        async def fake(*, discover: bool = True) -> None:
            calls.append(1)
            await asyncio.sleep(0.01)  # the real connect awaits a WS handshake
            b._session._ws = _FakeWS()

        b._session.connect = fake
        await asyncio.gather(*[b._ensure_connected() for _ in range(4)])
        return len(calls)

    assert_eq(
        asyncio.run(_connect_once()), 1, "4 concurrent _ensure_connected → 1 socket"
    )

    async def _pool_once() -> tuple[int, int]:
        # Patched on `repld.browser.pool`, the module `BrowserPool.connect`
        # actually resolves `Browser` through — not on the package `__init__`,
        # which re-exports it. Patching the re-export left the real class in
        # play and the spy never saw a call, which showed up as a genuine
        # connect attempt to port 9999.
        import repld.browser.pool as mod

        pool = BrowserPool()
        made: list[object] = []
        real = mod.Browser

        class _Spy(real):
            def __init__(self, port=None, **kw):
                super().__init__(port, **kw)
                made.append(self)

            async def _ensure_connected(self) -> None:
                await asyncio.sleep(0.01)
                self._connected = True

        mod.Browser = _Spy
        try:
            await asyncio.gather(*[pool.connect(9999) for _ in range(4)])
        finally:
            mod.Browser = real
        return len(made), len(pool._browsers)

    built, registered = asyncio.run(_pool_once())
    assert_eq(built, 1, "4 concurrent BrowserPool.connect → 1 Browser built")
    assert_eq(registered, 1, "and exactly one registered (no orphan holding a socket)")

    class _S(CDPSession):
        """CDPSession stand-in with no socket — real enable/disable_fetch.

        `on_enable` fires once, from inside `Fetch.enable`, so a test can
        reproduce a reconnect landing in the middle of an in-flight enable.
        """

        def __init__(self, on_enable=None) -> None:
            self._fetch_lock = asyncio.Lock()
            self._fetch_enabled = False
            self.capture_bodies = False
            self._fetch_handler = None
            self.chrome_target_id = "t"
            self._on_enable = on_enable

        async def execute(
            self, method: str, params: dict | None = None, timeout: float = 30
        ) -> dict:
            await asyncio.sleep(0.005)
            if method == "Fetch.enable" and self._on_enable is not None:
                hook, self._on_enable = self._on_enable, None  # one shot
                await hook(self)
            return {}

        async def send_nowait(self, method: str, params: dict | None = None) -> None:
            return None

    async def _interleave() -> tuple[bool, bool]:
        s = _S()
        # What `tab.capture_bodies = True; tab.capture_bodies = False` schedules.
        await asyncio.gather(s.enable_fetch(), s.disable_fetch())
        return s._fetch_enabled, s.capture_bodies

    enabled, capturing = asyncio.run(_interleave())
    assert_eq(
        enabled, capturing, "interleaved enable/disable leave the two flags agreeing"
    )

    async def _reentrant() -> bool:
        async def reconnect(s: _S) -> None:
            # Precisely what _reattach_core does when this command's own socket
            # error triggers a reconnect — on this same task, lock still held.
            s._fetch_enabled = False
            await s._enable_fetch_core()

        s = _S(on_enable=reconnect)
        try:
            await asyncio.wait_for(s.enable_fetch(), timeout=2)
            return True
        except TimeoutError:
            return False

    assert_true(
        asyncio.run(_reentrant()),
        "a reconnect re-entering an in-flight enable_fetch does not deadlock",
    )
    print("  ✓ connect races collapse to one socket; fetch lock is re-entry safe")


def phase_6_dead_pool_failover(_kernel: Kernel) -> None:
    """A stale-connected dead pool entry doesn't shadow a live one.

    No Chrome — pure asyncio shapes, same as phase_6_connect_race. `_connected`
    means "was reachable last time we checked", not "is reachable now": a
    Browser whose Chrome died without going through `disconnect()` keeps
    reading as connected forever. `BrowserPool.open()`/`get()` used to trust
    that flag outright and raise or abort the whole search on the first dead
    entry instead of trying the next live one — reported live as
    `browser.open()`/the `browser_*` MCP tools failing with "Cannot reach
    Chrome on port N" while a freshly connected instance sat later in the
    same pool.
    """
    from repld.browser import Browser, BrowserPool
    from repld.browser.target import TabNotFoundError

    async def _self_correct() -> tuple[bool, bool]:
        """Browser._ensure_connected flips _connected to False on a genuine
        reconnect failure, instead of leaving the stale flag set forever."""

        class _DeadSocket:
            def __init__(self) -> None:
                self._stranded: dict = {}

            def _is_connected(self) -> bool:
                return False

            async def _reconnect(self) -> None:
                raise RuntimeError("Cannot reach Chrome on port 3333: refused")

        b = Browser(port=3333)
        b._connected = True         # stale: was connected, Chrome died since
        b._session = _DeadSocket()  # type: ignore[assignment]
        try:
            await b._ensure_connected()
            raised = False
        except RuntimeError:
            raised = True
        return raised, b._connected

    raised, still_flagged_connected = asyncio.run(_self_correct())
    assert_true(raised, "a genuinely dead reconnect still raises")
    assert_true(
        not still_flagged_connected,
        "and self-corrects _connected to False rather than leaving it stale",
    )
    print("  ✓ Browser._ensure_connected self-corrects _connected on a dead reconnect")

    class _Dead(Browser):
        async def _ensure_connected(self) -> None:
            self._connected = False
            raise RuntimeError(f"Cannot reach Chrome on port {self.port}: refused")

        async def open(  # type: ignore[override]
            self, url: str, *, ready: str | None = None, new_window: bool = False
        ) -> str:
            raise AssertionError("open() reached the dead browser")

        async def get(self, target: str, **_kw: object) -> str:  # type: ignore[override]
            raise AssertionError("get() reached the dead browser")

    class _Live(Browser):
        async def _ensure_connected(self) -> None:
            self._connected = True

        async def open(  # type: ignore[override]
            self, url: str, *, ready: str | None = None, new_window: bool = False
        ) -> str:
            return f"opened:{url}"

        async def get(  # type: ignore[override]
            self,
            target: str,
            *,
            timeout: float | None = None,
            fresh: bool = False,
            ready: str | None = None,
        ) -> str:
            if target == "*match*":
                return f"got:{target}"
            raise TabNotFoundError(target)

    async def _pool_failover() -> tuple[str, str]:
        pool = BrowserPool()
        dead = _Dead(port=1111)
        dead._connected = True  # sorts first, looks connected, isn't
        live = _Live(port=2222)
        live._connected = True
        pool._browsers[1111] = dead
        pool._browsers[2222] = live
        opened = await pool.open("http://x")
        got = await pool.get("*match*")
        return opened, got  # type: ignore[return-value]

    opened, got = asyncio.run(_pool_failover())
    assert_eq(
        opened, "opened:http://x", "pool.open() skips the dead entry for the live one"
    )
    assert_eq(got, "got:*match*", "pool.get()'s glob search does too")
    print("  ✓ BrowserPool.open()/get() skip a dead entry rather than failing on it")


def phase_6_lease_open_skip(_kernel: Kernel) -> None:
    """BrowserPool.open() skips a browser that has no Target.createTarget.

    A lend lease answers createTarget with JSON-RPC -32601 ("a lease shares one
    tab"). With a lease connected first, every browser.open() used to fail on it
    even though a port-connected Chrome later in the pool could open the tab.
    -32601 means the call never ran, so trying the next browser creates nothing
    twice; any other createTarget error still propagates.
    """
    from repld.browser import Browser, BrowserPool
    from repld.browser.session import BrowserSession, CDPCommandError
    from repld.browser.target import OpenRefused

    async def _dispatch_keeps_code() -> BaseException | None:
        s = BrowserSession(port=1)
        fut = asyncio.get_running_loop().create_future()
        s._pending[7] = fut
        await s._dispatch(
            {
                "id": 7,
                "error": {
                    "code": -32601,
                    "message": "Target.createTarget is not available: a lease shares one tab",
                },
            }
        )
        return fut.exception()

    exc = asyncio.run(_dispatch_keeps_code())
    assert_true(
        isinstance(exc, CDPCommandError) and isinstance(exc, RuntimeError),
        "a CDP error reply is a CDPCommandError, still a RuntimeError",
    )
    assert_eq(getattr(exc, "code", None), -32601, "and keeps its JSON-RPC code")

    class _Session:
        action = staticmethod(_noop_action)

        def __init__(self, code: int) -> None:
            self.code = code

        async def execute(
            self, method: str, params: dict | None = None, **_kw: object
        ) -> dict:
            raise CDPCommandError(f"{method} refused", self.code)

    class _Lease(Browser):
        async def _ensure_connected(self) -> None:
            self._connected = True

    async def _open_with(code: int) -> BaseException:
        b = _Lease(port=65536)
        b._session = _Session(code)  # type: ignore[assignment]
        try:
            await b.open("http://x")
        except BaseException as e:
            return e
        raise AssertionError("open() succeeded on a refusing session")

    assert_true(
        isinstance(asyncio.run(_open_with(-32601)), OpenRefused),
        "Browser.open(): createTarget -32601 is OpenRefused",
    )
    other = asyncio.run(_open_with(-32000))
    assert_true(
        isinstance(other, CDPCommandError) and not isinstance(other, OpenRefused),
        "any other createTarget error propagates as itself",
    )

    class _Refusing(Browser):
        async def _ensure_connected(self) -> None:
            self._connected = True

        async def open(  # type: ignore[override]
            self, url: str, *, ready: str | None = None, new_window: bool = False
        ) -> str:
            raise OpenRefused(
                "Target.createTarget is not available: a lease shares one tab"
            )

    class _Live(Browser):
        async def _ensure_connected(self) -> None:
            self._connected = True

        async def open(  # type: ignore[override]
            self, url: str, *, ready: str | None = None, new_window: bool = False
        ) -> str:
            return f"opened:{url}"

    async def _pool(with_live: bool) -> object:
        pool = BrowserPool()
        lease = _Refusing(port=65536)
        lease._connected = True
        pool._browsers[65536] = lease
        if with_live:
            live = _Live(port=9222)
            live._connected = True
            pool._browsers[9222] = live
        try:
            return await pool.open("http://x")
        except RuntimeError as e:
            return e

    assert_eq(
        asyncio.run(_pool(True)),
        "opened:http://x",
        "pool.open() skips the lease for the Chrome after it",
    )
    alone = asyncio.run(_pool(False))
    assert_true(
        isinstance(alone, RuntimeError)
        and "can open a tab" in str(alone)
        and "65536" in str(alone),
        f"a lease alone says why, naming it (got {alone!r})",
    )
    print(
        "  ✓ BrowserPool.open() skips a lease that refuses Target.createTarget (-32601)"
    )


def phase_6_dead_pool_listing(_kernel: Kernel) -> None:
    """A stale-connected dead pool entry doesn't leak into tab listings either.

    Companion to phase_6_dead_pool_failover, which covers routing
    (open()/get() skipping a dead entry). Listing was the other half:
    `BrowserPool.snapshot()` (the dashboard) and `format_tabs_nested()`
    (`browser_tabs`) trusted the stale `_connected` flag the same way `open`/
    `get` used to, surfacing a dead port's tabs as though the Chrome behind
    them were still reachable. No Chrome — pure asyncio shapes, same as
    phase_6_dead_pool_failover.
    """
    from repld.browser import Browser, BrowserPool

    class _FakeCdp:
        def __init__(self, target_id: str, url: str) -> None:
            self.mode = "shared"
            self.target_info = {
                "targetId": target_id,
                "type": "page",
                "url": url,
                "title": "t",
            }

    class _Dead(Browser):
        async def _ensure_connected(self) -> None:
            self._connected = False
            raise RuntimeError(f"Cannot reach Chrome on port {self.port}: refused")

    class _Live(Browser):
        async def _ensure_connected(self) -> None:
            self._connected = True

    def _stocked_pool() -> BrowserPool:
        pool = BrowserPool()
        dead = _Dead(port=1111)
        dead._connected = True                           # sorts first, looks connected, isn't
        dead._session._sessions["dead-sid"] = _FakeCdp(  # type: ignore[assignment]
            "dead-target", "http://dead/"
        )
        live = _Live(port=2222)
        live._connected = True
        live._session._sessions["live-sid"] = _FakeCdp(  # type: ignore[assignment]
            "live-target", "http://live/"
        )
        pool._browsers[1111] = dead
        pool._browsers[2222] = live
        return pool

    async def _listing() -> tuple[dict, str]:
        # Separate pools: `_ensure_connected()` self-corrects `dead._connected`
        # to False on its first raise, so probing the same pool twice would
        # skip the second probe outright rather than exercising it.
        snap = await _stocked_pool().snapshot()
        text = await _stocked_pool().format_tabs_nested()
        return snap, text

    snap, text = asyncio.run(_listing())
    urls = {t["url"] for t in snap["tabs"]}
    assert_true("http://live/" in urls, "snapshot() lists the live port's tabs")
    assert_true("http://dead/" not in urls, "and omits the dead port's stale ones")
    assert_true(
        "http://live/" in text, "format_tabs_nested() lists the live port's tabs"
    )
    assert_true("http://dead/" not in text, "and omits the dead port's stale ones")
    assert_true(
        "(unreachable: [1111])" in text,
        "naming the port it skipped rather than staying silent",
    )
    print(
        "  ✓ BrowserPool.snapshot()/format_tabs_nested() skip a dead entry's stale tabs"
    )


def phase_6_reattach_binding(_kernel: Kernel) -> None:
    """A reattached session re-registers the pill's gate binding.

    No Chrome — `_reattach_core`'s CDP traffic is all it needs to be judged on.

    Bindings are scoped to the session that added them: Chrome drops
    `window.__repld_resolve` from the page the moment that session detaches.
    A reattach caused by *navigation* recovers on its own, because the pill goes
    with the document and `Tab._heartbeat_loop` sees 'reload' and re-injects —
    but a WebSocket `_reconnect` reattaches every session while leaving the
    pages alone, so the heartbeat sees 'ok' and never re-injects. The pill then
    looks live and its buttons call an undefined function, having already
    cleared the gate from their own queue: a human gate that cannot be answered
    from the surface that is showing it, on a kernel where the pill may be the
    only surface there is.

    Both directions matter. The control is the second half — an unpinned tab
    must not be handed a binding it never asked for, since `_binding_handler`
    is what `_handle_event` dispatches on.
    """
    from repld.browser.session import BrowserSession

    class _Cdp:
        """CDPSession stand-in: only what _reattach_core touches."""

        def __init__(self, *, pinned: bool, label: str | None = None) -> None:
            self._session_id = "old-sid"
            self.chrome_target_id = "t1"
            self._inflight = {"req-1": 0.0}
            self._fetch_enabled = False
            self._binding_handler = (lambda *_a: None) if pinned else None
            self._label_text = label
            self._label_color = "#3b82f6"
            self._label_script_id = "dead-identifier"
            self._injected = {None: "stale-engine-handle"}
            self._screencast = None
            self.sent: list[str] = []

        async def _enable_domains(self) -> None:
            self.sent.append("_enable_domains")

        async def execute(self, method: str, params: dict | None = None) -> dict:
            self.sent.append(method)
            return {}

    async def _reattach(*, pinned: bool, label: str | None = None) -> _Cdp:
        session = BrowserSession(port=9999)
        cdp = _Cdp(pinned=pinned, label=label)
        session._sessions["old-sid"] = cdp  # type: ignore[assignment]

        async def fake_execute(method, params=None, session_id=None, timeout=30):
            return {"sessionId": "new-sid"}

        session.execute = fake_execute     # type: ignore[assignment]
        await session._reattach_core(cdp)  # type: ignore[arg-type]
        return cdp

    pinned = asyncio.run(_reattach(pinned=True))
    assert_true(
        "Runtime.addBinding" in pinned.sent,
        "a reattached pinned session re-registers its gate binding",
    )
    assert_true(
        pinned.sent.index("_enable_domains") < pinned.sent.index("Runtime.addBinding"),
        "and does it after Runtime is re-enabled, not before",
    )
    plain = asyncio.run(_reattach(pinned=False))
    assert_eq(
        [m for m in plain.sent if m == "Runtime.addBinding"],
        [],
        "an unpinned session gets no binding it never had",
    )
    print("  ✓ reattach re-registers the pill's gate binding (and only when pinned)")

    # The label's addScriptToEvaluateOnNewDocument registration is scoped to the
    # session exactly as the binding is, and was the one piece of per-session
    # state `_reattach_core` didn't restore — the restore lived only in
    # `Tab._reattach`, the navigation/HMR path. It stayed hidden because the
    # failure is *delayed*: the bar is live DOM, so it survives on the current
    # document and silently never comes back on the next navigation, which is
    # the entire reason it is an on-new-document registration.
    labelled = asyncio.run(_reattach(pinned=False, label="Skantz Tools"))
    assert_true(
        "Page.addScriptToEvaluateOnNewDocument" in labelled.sent,
        f"a reattached labelled session re-registers its label bar "
        f"(sent {labelled.sent!r})",
    )
    unlabelled = asyncio.run(_reattach(pinned=False))
    assert_eq(
        [m for m in unlabelled.sent if m == "Page.addScriptToEvaluateOnNewDocument"],
        [],
        "an unlabelled session gets no label script it never had",
    )
    print("  ✓ reattach re-registers the label bar too (and only when labelled)")

    # The injected-engine handle is session-scoped the same way, but as cache
    # rather than registration: its objectId died with the old sessionId, so
    # _reattach_core drops it and the next selector call re-instantiates.
    assert_eq(
        unlabelled._injected,
        {},
        "reattach invalidates the injected-engine handle",
    )
    print("  ✓ reattach drops the stale injected-engine handle")


def phase_6_navigate_target_info_sync(kernel: Kernel) -> None:
    """`navigate()`/`reload()` refresh `target_info` synchronously instead of
    only via the async `Target.targetInfoChanged` broadcast.

    TODO.md's stale-cache bug: `_glob_target_id` (`browser.py`) reads
    `cdp.target_info` directly, which used to update only when that event
    arrived — `browser.get(url, timeout=0)` right after `tab.navigate(url)`
    could still see the pre-navigation URL, reproduced live 2026-08-10. The
    first half needs no Chrome: `Tab._refresh_target_info()` in isolation,
    against a fake session that only answers `Target.getTargetInfo`. The
    second is the real path against a throwaway Chrome; skips gracefully if
    none is up.
    """
    from repld.browser.tab import Tab

    class _Cdp:
        """CDPSession stand-in: only what _refresh_target_info touches."""

        def __init__(self) -> None:
            self.target_info = {"targetId": "abc123", "url": "about:blank"}
            self.sent: list[str] = []
            self.reply: dict = {
                "targetInfo": {"targetId": "abc123", "url": "https://example.com/new"}
            }

        async def execute(
            self, method: str, params: dict | None = None, timeout: float = 30
        ) -> dict:
            self.sent.append(method)
            assert method == "Target.getTargetInfo"
            assert params == {"targetId": "abc123"}
            return self.reply

    cdp = _Cdp()
    asyncio.run(Tab(cdp, "abc123", 9222)._refresh_target_info())  # type: ignore[arg-type]
    assert_eq(cdp.sent, ["Target.getTargetInfo"], "one synchronous round trip")
    assert_eq(
        cdp.target_info.get("url"),
        "https://example.com/new",
        "target_info reflects the new URL without waiting on Target.targetInfoChanged",
    )

    cdp_empty = _Cdp()
    cdp_empty.reply = {}                                                # Chrome answering with no targetInfo is a no-op, not a KeyError
    asyncio.run(Tab(cdp_empty, "abc123", 9222)._refresh_target_info())  # type: ignore[arg-type]
    assert_eq(
        cdp_empty.target_info.get("url"),
        "about:blank",
        "a missing targetInfo in the reply leaves the cached one alone",
    )
    print("  ✓ Tab._refresh_target_info() syncs target_info synchronously (no Chrome)")

    _check_chrome("phase 6 navigate target_info sync")

    b = Bridge(kernel.cwd)
    try:
        b.handshake()
        out = _exec(
            b,
            f"_tn = await browser.open('data:text/html,<p>{_MARKER}-nav-a</p>')\n"
            f"await _tn.navigate('data:text/html,<p>{_MARKER}-nav-b</p>')\n"
            f"_got = await browser.get('*{_MARKER}-nav-b*', timeout=0)\n"
            "print('FOUND=' + str(_got.target_id == _tn.target_id))",
        )
        assert_true(
            "FOUND=True" in out,
            f"browser.get() finds the tab by its post-navigate URL with no "
            f"sleep (got {out!r})",
        )
        print("  ✓ browser.get() sees the new URL immediately after navigate()")
    finally:
        _close_marked_tabs()
        b.close()


@contextlib.asynccontextmanager
async def _noop_action():
    """`CDPSession.action()` for a fake: `_ensure_front` opens one per call."""
    yield


class _EngineFakeSession:
    """CDPSession stand-in that answers the injected-engine protocol.

    Canned per-method responses; Runtime.callFunctionOn is answered by matching
    a distinctive substring of the functionDeclaration, so each engine call
    gets a shaped result without a page. Enough for click/tap/type_text to run
    end to end over a fake, which is what the kernel-less tests need.
    """

    def __init__(self, visibility: str = "visible", isolated_world: bool = True):
        self.visibility = visibility
        self.isolated_world = isolated_world
        self.bootstrap_evals = 0
        self.fail_call_fn_once: str | None = None  # error text to raise once
        self.fail_bootstrap = False
        self.sent: list[str] = []
        self.sent_params: list[dict] = []
        self.target_info = {"url": "fake://page", "targetId": "abcdef0123456789"}
        self._injected = {}
        self._ref_seqs: set[int] = set()
        self._injected_lock = asyncio.Lock()
        self._dialog_log: list[dict] = []
        self._filechooser_log: list[dict] = []
        self.auto_front = True

    action = staticmethod(_noop_action)

    async def execute(
        self, method: str, params: dict | None = None, timeout: float = 30
    ) -> dict:
        self.sent.append(method)
        params = params or {}
        self.sent_params.append(params)
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "frame-1"}}}
        if method == "Page.createIsolatedWorld":
            if not self.isolated_world:
                raise RuntimeError("Cannot create isolated world on this target")
            return {"executionContextId": 7}
        if method == "Runtime.evaluate":
            if params.get("expression") == "document.visibilityState":
                return {"result": {"value": self.visibility}}
            # The engine bootstrap is the only other evaluate on these paths.
            self.bootstrap_evals += 1
            if self.fail_bootstrap:
                raise RuntimeError("evaluate refused on this target")
            return {"result": {"objectId": f"engine-{self.bootstrap_evals}"}}
        if method == "Runtime.callFunctionOn":
            if self.fail_call_fn_once:
                msg, self.fail_call_fn_once = self.fail_call_fn_once, None
                raise RuntimeError(msg)
            fn = params.get("functionDeclaration", "")
            if "strictModeViolationError" in fn:
                return {"result": {"objectId": "el-1"}}  # resolve → one match
            if "__repld_note" in fn:
                return {"result": {"value": 0}}
            if "checkElementStates" in fn:
                return {"result": {}}  # every state passes
            if "elementFromPoint" in fn:
                return {
                    "result": {
                        "value": {
                            "related": True,
                            "target": {"preview": "<button>", "sel": "#x"},
                            "hit": None,
                        }
                    }
                }
            return {"result": {"value": ""}}
        if method == "DOM.getContentQuads":
            return {"quads": [[0.0, 0.0, 2.0, 0.0, 2.0, 4.0, 0.0, 4.0]]}
        return {}


def phase_6_engine_world_tiers(_kernel: Kernel) -> None:
    """Injection tiers: isolated world, then main world, then a loud error.

    No Chrome — the fake session answers the engine's CDP protocol. The clean
    break means there is no legacy selector path left: when the utility world
    is refused the same bundle evaluates in the main world (identical
    semantics, no tamper isolation), and only when that fails too does the
    action error — never a silent downgrade to something weaker.
    """
    from repld.browser import inject
    from repld.browser.tab import Tab

    # Tier 1: isolated world.
    session = _EngineFakeSession()
    tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]
    handle = asyncio.run(inject.ensure_engine(tab))
    assert_eq(handle.world, "utility", "isolated world grants → utility tier")
    assert_true(
        "Page.createIsolatedWorld" in session.sent,
        "tier 1 goes through Page.createIsolatedWorld",
    )

    # Tier 2: isolated world refused → same engine, main world.
    session = _EngineFakeSession(isolated_world=False)
    tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]
    handle = asyncio.run(inject.ensure_engine(tab))
    assert_eq(handle.world, "main", "createIsolatedWorld refusal → main-world tier")
    assert_true(
        session.bootstrap_evals == 1,
        "the bundle still evaluates (main world, no contextId)",
    )
    print("  ✓ engine tiers: utility world first, main world when refused")

    # Both tiers dead → EngineUnavailable propagates from the action.
    session = _EngineFakeSession(isolated_world=False)
    session.fail_bootstrap = True
    tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]
    try:
        asyncio.run(tab.click("#x"))
        raise AssertionError("click on an uninjectable page must raise")
    except inject.EngineUnavailable as exc:
        assert_true(
            "tab.js()" in str(exc),
            f"the error names the escape hatches (got {exc})",
        )
    print("  ✓ both tiers failing is a loud EngineUnavailable, not a fallback")


class _FrameFakeSession:
    """CDPSession stand-in answering Accessibility.getFullAXTree/DOM.describeNode
    for build_tree_sig's same-process frame splicing — no Chrome needed.

    `frames` maps frameId (None for the top frame) to that frame's raw AX
    nodes; `iframe_frames` maps an Iframe node's backendDOMNodeId to the
    frameId its content document lives at, mirroring what DOM.describeNode
    would report for a real <iframe> element.
    """

    def __init__(
        self, frames: dict[str | None, list[dict]], iframe_frames: dict[int, str]
    ) -> None:
        self.frames = frames
        self.iframe_frames = iframe_frames
        self.crashed = False
        self.calls: list[tuple[str, dict | None]] = []

    async def execute(
        self, method: str, params: dict | None = None, timeout: float = 30
    ) -> dict:
        self.calls.append((method, params))
        params = params or {}
        if method == "Accessibility.getFullAXTree":
            return {"nodes": self.frames.get(params.get("frameId"), [])}
        if method == "DOM.describeNode":
            frame_id = self.iframe_frames.get(params["backendNodeId"])
            return {"node": {"frameId": frame_id} if frame_id else {}}
        raise AssertionError(f"unexpected CDP call {method}")


def phase_6_same_process_iframe_ax(_kernel: Kernel) -> None:
    """mode='ax' pierces a same-process iframe Chrome left childless, at
    depth — the bug a live Google Business Profile page hit: a two-level
    nested widget with no separate CDP target for either frame, so
    _discover_iframe_children's OOPIF path never sees it and the AX tree
    stopped flat at a bare Iframe leaf. Reproduced here without Chrome:
    each frame reuses the same nodeId strings ("1", "2") on purpose, since
    that's what exposed the need for depth-namespaced ids in the first
    place — two frames merged naively would collide.
    """
    from repld.browser.observe import build_tree_sig
    from repld.browser.tab import Tab

    top_nodes = [
        {
            "nodeId": "1",
            "role": {"value": "RootWebArea"},
            "name": {"value": "Top"},
            "childIds": ["2"],
        },
        {
            "nodeId": "2",
            "role": {"value": "Iframe"},
            "name": {"value": ""},
            "backendDOMNodeId": 99,
        },
    ]
    mid_nodes = [
        {
            "nodeId": "1",
            "role": {"value": "RootWebArea"},
            "name": {"value": "Widget"},
            "childIds": ["2"],
        },
        {
            "nodeId": "2",
            "role": {"value": "IframePresentational"},
            "name": {"value": ""},
            "backendDOMNodeId": 7,
        },
    ]
    inner_nodes = [
        {
            "nodeId": "1",
            "role": {"value": "RootWebArea"},
            "name": {"value": "Posts"},
            "childIds": ["2"],
        },
        {"nodeId": "2", "role": {"value": "button"}, "name": {"value": "New post"}},
    ]
    session = _FrameFakeSession(
        frames={None: top_nodes, "mid-frame": mid_nodes, "inner-frame": inner_nodes},
        iframe_frames={99: "mid-frame", 7: "inner-frame"},
    )
    tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]

    lines, sig = asyncio.run(build_tree_sig(tab))
    assert_eq(
        lines,
        [
            "RootWebArea 'Top'",
            "  Iframe",
            "    RootWebArea 'Widget'",
            "      IframePresentational",
            "        RootWebArea 'Posts'",
            "          button 'New post'",
        ],
        f"two levels of same-process iframe spliced in (got {lines!r})",
    )
    assert_eq(
        sig[("button", "New post", "")],
        1,
        "the nested button reaches the diff signature too, not just the text",
    )
    frame_calls = [
        (p or {}).get("frameId")
        for m, p in session.calls
        if m == "Accessibility.getFullAXTree"
    ]
    assert_eq(
        frame_calls,
        [None, "mid-frame", "inner-frame"],
        "one getFullAXTree call per frame, top-down",
    )
    print("  ✓ mode='ax' pierces nested same-process iframes Chrome left childless")


class _NestedFrameFakeSession:
    """CDPSession stand-in with a top frame and one child frame, each
    getting its own isolated-world engine instance — exercises click()'s
    per-frame resolve path (ensure_engine/_child_frame_ids/resolve_engine_selectors)
    without Chrome. `match_frames` says which real frameId(s) the resolve
    function reports a hit in.
    """

    action = staticmethod(_noop_action)

    def __init__(self, match_frames: frozenset[str]) -> None:
        self.match_frames = match_frames
        self.sent: list[tuple[str, dict | None]] = []
        self.target_info = {"url": "fake://page", "targetId": "abcdef0123456789"}
        self._injected: dict[str | None, object] = {}
        self._ref_seqs: set[int] = set()
        self._injected_lock = asyncio.Lock()
        self._engine_frame_by_context: dict[int, str] = {}
        self._next_context = 1

    async def execute(
        self, method: str, params: dict | None = None, timeout: float = 30
    ) -> dict:
        self.sent.append((method, params))
        params = params or {}
        if method == "Page.getFrameTree":
            return {
                "frameTree": {
                    "frame": {"id": "top"},
                    "childFrames": [{"frame": {"id": "child"}, "childFrames": []}],
                }
            }
        if method == "Page.createIsolatedWorld":
            ctx = self._next_context
            self._next_context += 1
            self._engine_frame_by_context[ctx] = params["frameId"]
            return {"executionContextId": ctx}
        if method == "Runtime.evaluate":
            frame_id = self._engine_frame_by_context[params["contextId"]]
            return {"result": {"objectId": f"engine@{frame_id}"}}
        if method == "Runtime.callFunctionOn":
            receiver_frame = params["objectId"].removeprefix("engine@")
            fn = params.get("functionDeclaration", "")
            if "strictModeViolationError" in fn:
                if receiver_frame in self.match_frames:
                    return {"result": {"objectId": f"el@{receiver_frame}"}}
                return {
                    "exceptionDetails": {
                        "exception": {"description": "Error: repld:none"}
                    }
                }
            if "__repld_note" in fn:
                return {"result": {"value": 0}}
            return {"result": {"value": ""}}
        return {}


def phase_6_nested_frame_resolve(_kernel: Kernel) -> None:
    """click()/type_text()'s resolve step now searches a nested same-process
    iframe, not just the top frame — the write-side twin of the tree(mode='ax')
    fix (phase_6_same_process_iframe_ax) for the bug it left standing: reading
    a Google Business Profile panel's nested widget worked after that fix,
    clicking into it didn't. No Chrome — the fake session answers per-frame
    engine injection and resolution.
    """
    from repld.browser import inject
    from repld.browser.tab import Tab

    # The button only exists in the child frame — resolve_element must fall
    # through the top frame's clean miss and find it there.
    session = _NestedFrameFakeSession(match_frames=frozenset({"child"}))
    tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]
    el = asyncio.run(inject.resolve_element(tab, "role=button[name='Add post']"))
    assert_eq(el.frame_id, "child", "resolved in the nested frame, not the top")
    assert_true(
        "Page.createIsolatedWorld" in [m for m, _ in session.sent],
        "the child frame got its own engine injection",
    )

    # The same selector matching in both frames is genuine cross-frame
    # ambiguity — same "no single winner" refusal as an in-frame multi-match,
    # not a silent pick of whichever frame happened to be checked first.
    session = _NestedFrameFakeSession(match_frames=frozenset({"top", "child"}))
    tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]
    try:
        asyncio.run(inject.resolve_element(tab, "role=button[name='Add post']"))
        raise AssertionError("a match in more than one frame must be ambiguous")
    except inject.AmbiguousSelectorError as exc:
        assert_true(
            "more than one frame" in str(exc), f"names the real cause (got {exc})"
        )
    print("  ✓ click()/type_text() resolve into a nested same-process iframe")


def phase_6_stale_context_retry(_kernel: Kernel) -> None:
    """A stale engine handle re-ensures and retries exactly once.

    No Chrome. Navigation kills the engine's execution context; when the
    executionContextsCleared event hasn't landed yet, the next call fails with
    a stale-context CDP error. call_engine must invalidate, re-instantiate,
    and retry once — the same retry-once shape as Tab._exec.
    """
    from repld.browser import inject
    from repld.browser.tab import Tab

    session = _EngineFakeSession()
    tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]
    asyncio.run(inject.ensure_engine(tab))
    assert_eq(session.bootstrap_evals, 1, "engine bootstrapped once")

    session.fail_call_fn_once = "Cannot find context with specified id"
    result = asyncio.run(inject.call_engine(tab, "function() { return 1; }", []))
    assert_eq(session.bootstrap_evals, 2, "stale context → engine re-instantiated")
    assert_true("result" in result, "and the retried call succeeded")

    # A non-stale error propagates without a re-ensure.
    session.fail_call_fn_once = "Some other CDP failure"
    try:
        asyncio.run(inject.call_engine(tab, "function() { return 1; }", []))
        raise AssertionError("non-stale errors must propagate")
    except RuntimeError as exc:
        assert_true("Some other CDP failure" in str(exc), "verbatim propagation")
    assert_eq(session.bootstrap_evals, 2, "and no needless re-instantiation")
    print("  ✓ stale-context calls re-ensure the engine and retry exactly once")


def phase_6_navigated_error(_kernel: Kernel) -> None:
    """`tab.js()` names a mid-navigation evaluate; other CDP errors pass through.

    No Chrome. A `RuntimeError` subclass, so `except RuntimeError` callers keep working.
    """
    from repld.browser import NavigatedError
    from repld.browser.session import CDPCommandError
    from repld.browser.tab import Tab

    class _Failing(_EngineFakeSession):
        message = ""

        async def execute(
            self, method: str, params: dict | None = None, timeout: float = 30
        ) -> dict:
            raise CDPCommandError(self.message)

    session = _Failing()
    tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]

    for text in (
        "Cannot find context with specified id",
        "Execution context was destroyed, most likely because of a navigation",
    ):
        session.message = text
        try:
            asyncio.run(tab.js("document.title"))
            raise AssertionError("a stale context must raise")
        except NavigatedError as exc:
            assert_true("document.title" in str(exc), f"names the expression ({exc})")
            assert_true(isinstance(exc, RuntimeError), "still a RuntimeError")
            assert_true(
                exc.__cause__ is not None and text in str(exc.__cause__),
                "chains the CDP error",
            )

    session.message = "Some other CDP failure"
    try:
        asyncio.run(tab.js("1"))
        raise AssertionError("other errors must propagate")
    except NavigatedError:
        raise AssertionError("a non-stale error must not read as navigation")
    except CDPCommandError as exc:
        assert_true("Some other CDP failure" in str(exc), "verbatim propagation")
    print(
        "  ✓ js(): a mid-navigation evaluate raises NavigatedError, others pass through"
    )


def phase_6_selector_translation(_kernel: Kernel) -> None:
    """translate_fallbacks(): repld grammar → engine selectors.

    Pure functions, no kernel or Chrome. The `internal:` spellings are load-
    bearing: the public text= engine parses `"Save"s` as a literal string and
    matches nothing, and there is no public label engine at all — both
    verified against a live engine before this table was written.
    """
    from repld.browser.selector import translate_fallbacks

    def translate(sel):
        return translate_fallbacks(sel)[0]

    cases = [
        ("#app .btn", "css=#app .btn"),
        ("main", "css=main"),
        ("text=Save", 'internal:text="Save"s'),
        ("role=button", "role=button"),
        ('role=button[name="Update workflow"]', 'role=button[name="Update workflow"s]'),
        ("role=option[name*=Nor]", 'role=option[name*="Nor"s]'),
        ("role=link[name^=Home]", "role=link[name=/^Home/]"),
        ("role=link[name^=A+B]", "role=link[name=/^A\\+B/]"),
        ("label=Username", 'internal:label="Username"s'),
        ("aria-ref=f2e5", "aria-ref=f2e5"),
        ('text=He said "hi"', 'internal:text="He said \\"hi\\""s'),
        # Non-ASCII must pass through verbatim: json.dumps' default \u-escapes
        # read as literal characters to the engine's selector parser, so
        # `text=Pågår` matched nothing on a real Norwegian page.
        ("text=Pågår", 'internal:text="Pågår"s'),
        ("role=button[name='Pågår status.']", 'role=button[name="Pågår status."s]'),
        ("label=Fødselsdato", 'internal:label="Fødselsdato"s'),
        (
            "placeholder=Search or create",
            'internal:attr=[placeholder="Search or create"s]',
        ),
        (
            "testid=toolbar.add-status",
            'internal:testid=[data-testid="toolbar.add-status"s]',
        ),
        # Playwright locator calls, so the strict error's own `aka getBy…`
        # suggestions are pasteable back in. Mirrors locatorUtils.ts: default
        # is case-insensitive (`i`), exact: true flips to `s`.
        ("getByTestId('x.y')", 'internal:testid=[data-testid="x.y"s]'),
        (
            "getByRole('button', { name: 'Add status' })",
            'role=button[name="Add status"i]',
        ),
        (
            "getByRole('button', { name: 'Add', exact: true })",
            'role=button[name="Add"s]',
        ),
        ("getByRole('navigation')", "role=navigation"),
        ("getByText('Pågår')", 'internal:text="Pågår"i'),
        ("getByLabel('Username')", 'internal:label="Username"i'),
        ("getByPlaceholder('Search')", 'internal:attr=[placeholder="Search"i]'),
        ('getByText("He said \\"hi\\"")', 'internal:text="He said \\"hi\\""i'),
        ("locator('#demo-select')", "css=#demo-select"),
    ]
    for repld_form, engine_form in cases:
        assert_eq(translate(repld_form), engine_form, f"translate({repld_form!r})")
    for repld_form in ("text=Pågår", "button:has-text('Pågår')", "aria-ref=e1"):
        for form in translate_fallbacks(repld_form):
            assert_true("\\u" not in form, f"no \\u escapes in any form (got {form!r})")

    # :has-text distributes over every comma alternative of the role expansion.
    ht = translate("button:has-text('OK')")
    assert_true(
        ht.startswith("css=")
        and 'button:has-text("OK")' in ht
        and '[role="button"]:has-text("OK")' in ht,
        f"role expansion distributes :has-text (got {ht!r})",
    )

    # Retry forms widen, in order: text= falls back to exact aria-label.
    fb = translate_fallbacks("text=Save")
    assert_eq(
        fb, ['internal:text="Save"s', 'css=[aria-label="Save"]'], "text= retry form"
    )
    assert_eq(translate_fallbacks("#x"), ["css=#x"], "plain CSS has no retry form")

    # A chained/complex locator call errors with guidance instead of falling
    # through to css= and failing as nonsense.
    try:
        translate("getByRole('button').filter({ hasText: 'x' })")
        raise AssertionError("chained locator must not translate silently")
    except ValueError as exc:
        assert_true("simple quoted-argument" in str(exc), "chain error explains itself")
    print(f"  ✓ selector translation: {len(cases)} forms + has-text + retries + getBy")


def phase_6_request_compaction(_kernel: Kernel) -> None:
    """browser_request's default view caps cookie and long header values.

    Noise control, not redaction — repld's contract is the agent working with
    the user's real sessions, so full=true (and tab.request() in exec) return
    everything. What the cap removes is the ~150-line cookie/JWT block that
    dominated every request dump. Pure function, no kernel or Chrome.
    """
    import json as _json

    from repld.browser_dispatch import _compact_credentials

    jwt = "e" * 900
    entry = {
        "request": {
            "headers": {
                "Cookie": f"tenant.session.token={jwt}; theme=dark",
                "Authorization": "Bearer " + "t" * 500,
                "Accept": "application/json",
            },
            "cookies": [{"name": "tenant.session.token", "value": jwt}],
        },
        "response": {"headers": {"content-type": "text/html"}},
    }
    out = _compact_credentials(entry)
    dumped = _json.dumps(out)
    assert_true(jwt not in dumped, "long cookie value capped")
    assert_true("t" * 200 not in dumped, "long bearer token capped")
    assert_true(
        "tenant.session.token=" in out["request"]["headers"]["Cookie"],
        "cookie *names* stay visible",
    )
    assert_true(
        "theme=dark" in out["request"]["headers"]["Cookie"],
        "short cookie values untouched",
    )
    assert_eq(
        out["request"]["headers"]["Accept"],
        "application/json",
        "ordinary headers untouched",
    )
    assert_true("full=true" in dumped, "the cap says how to get the rest")
    assert_true(
        jwt in entry["request"]["headers"]["Cookie"],
        "the original entry is never mutated (tab.request() stays full)",
    )
    print("  ✓ browser_request compaction: names kept, values capped, original intact")


def phase_6_injected_source_provenance(_kernel: Kernel) -> None:
    """The vendored bundle carries its license, pin, and no node leakage.

    No kernel or Chrome. injected_source.py is generated (make injected) —
    this guards the properties a regeneration must preserve: the Apache-2.0
    header the license requires, a COMMIT that matches the build script's pin
    (a drifted pin means the bundle and its recorded provenance disagree),
    and a browser-only bundle (a require() of a node builtin would throw at
    injection time on every page).
    """
    import re as _re
    from pathlib import Path

    from repld.browser import injected_source

    assert_true(
        "Apache License" in (injected_source.__doc__ or ""),
        "generated module carries the Apache-2.0 header",
    )
    script = (
        Path(__file__).resolve().parents[2] / "scripts" / "build_injected.py"
    ).read_text()
    m = _re.search(r'PLAYWRIGHT_COMMIT = "([0-9a-f]{40})"', script)
    assert_true(m is not None, "build script declares a full-hash pin")
    assert_eq(
        injected_source.COMMIT,
        m.group(1),  # type: ignore[union-attr]
        "bundle COMMIT matches the build script's pin",
    )
    src = injected_source.SOURCE
    assert_true(len(src) > 100_000, "bundle is the real engine, not a stub")
    assert_true("InjectedScript" in src, "bundle exports InjectedScript")
    for builtin in ('require("fs")', "require('fs')", 'require("path")'):
        assert_true(builtin not in src, f"no node builtin leakage: {builtin}")
    print("  ✓ injected_source: Apache header, pin agreement, browser-only bundle")


def phase_6_input_visibility_guard(_kernel: Kernel) -> None:
    """click/tap/type_text/key/swipe raise a backgrounded tab before dispatching.

    No Chrome needed — and a live-Chrome version of this couldn't be made
    deterministic anyway, since it depends on real window-manager occlusion.
    The bug this guards: Chrome silently drops Input.dispatch*Event for a
    tab whose renderer is backgrounded (document.visibilityState ===
    "hidden") — the CDP command still acks, no exception, no handler on the
    page ever fires. DOM reads (getContentQuads, querySelector) work fine on
    a hidden tab, which is why it read as "click did nothing" rather than an
    error, and why the multi-window watch workflow this kernel exists for —
    N-1 tabs hidden at any time — hit it immediately. `_ensure_front` is the
    guard; this asserts every input-dispatching entry point actually calls
    it before dispatching, and that a visible tab is never needlessly raised.
    """
    from repld.browser.tab import Tab

    def _make_tab(visibility: str) -> tuple[Tab, _EngineFakeSession]:
        session = _EngineFakeSession(visibility=visibility)
        tab = Tab(session, "abcdef0123456789", port=9222)  # type: ignore[arg-type]
        return tab, session

    async def _run(name: str, visibility: str):
        tab, session = _make_tab(visibility)
        calls = {
            "click": lambda: tab.click("#x"),
            "tap": lambda: tab.tap("#x"),
            "type_text": lambda: tab.type_text("#x", "hi"),
            "key": lambda: tab.key("Enter"),
            "swipe": lambda: tab.swipe(0, 0, 10, 10, steps=1),
        }
        await calls[name]()
        return session.sent

    for name in ("click", "tap", "type_text", "key", "swipe"):
        sent = asyncio.run(_run(name, "hidden"))
        assert_true(
            "Page.bringToFront" in sent,
            f"{name}() raises a hidden tab before dispatching input (sent {sent!r})",
        )
        raise_idx = sent.index("Page.bringToFront")
        first_dispatch = next(
            (i for i, m in enumerate(sent) if m.startswith("Input.dispatch")), None
        )
        assert_true(
            first_dispatch is None or raise_idx < first_dispatch,
            f"{name}() raises before dispatching input, not after (sent {sent!r})",
        )
    print("  ✓ click/tap/type_text/key/swipe: raise a hidden tab before input")

    visible_sent = asyncio.run(_run("click", "visible"))
    assert_true(
        "Page.bringToFront" not in visible_sent,
        f"a visible tab is never raised (sent {visible_sent!r})",
    )
    print("  ✓ a visible tab isn't raised — the guard checks, doesn't always act")

    # plan_click + run(): the run span's first gated commands are the press
    # and release, sent together. Found live (phase_6_plan_click delivered 0
    # clicks): the second overtook the first while it waited on the probe.
    async def _plan_run():
        tab, session = _make_tab("hidden")
        action = await tab.plan_click("#x")
        start = len(session.sent)
        await action.run()
        return session, start

    session, start = asyncio.run(_plan_run())
    span = session.sent[start:]
    kinds = [
        p.get("type")
        for m, p in zip(session.sent[start:], session.sent_params[start:], strict=True)
        if m == "Input.dispatchMouseEvent"
    ]
    assert_true(
        "Page.bringToFront" in span
        and span.index("Page.bringToFront")
        < next(i for i, m in enumerate(span) if m.startswith("Input.")),
        f"run() raises the hidden tab before its press (sent {span!r})",
    )
    assert_eq(kinds, ["mousePressed", "mouseReleased"], "press still precedes release")
    print("  ✓ plan_click().run(): raised before the press, press before release")

    async def _never_fronted(name: str):
        tab, session = _make_tab("hidden")
        tab.auto_front = False
        await {"click": lambda: tab.click("#x"), "key": lambda: tab.key("Enter")}[
            name
        ]()
        return session

    for name in ("click", "key"):
        session = asyncio.run(_never_fronted(name))
        assert_true(
            "Page.bringToFront" not in session.sent
            and any(m.startswith("Input.dispatch") for m in session.sent),
            f"{name}() with auto_front=False dispatches to a hidden tab without raising it (sent {session.sent!r})",
        )
        assert_true(
            session.auto_front is False,
            "auto_front is kept on the session, so a later get() of the tab keeps it",
        )
    print(
        "  ✓ auto_front=False: a hidden (lent) tab gets input without its window raised"
    )


def phase_6_offloop_writes(_kernel: Kernel) -> None:
    """Loop-owned state is reached *through* the loop by callers not on it.

    Two things sat on the same mistake, and neither needs Chrome — a loop on a
    thread and a CDPSession over a stub transport are enough.

    `bg.spawn(..., loop=)` exists precisely for the sync callers that are off
    the loop (`Tab`'s `capture_bodies` / `label` setters, which any pure-sync
    exec cell reaches through `asyncio.to_thread`) and used
    `loop.create_task`. From a foreign thread that appends the task's first
    step to the ready queue without the `_write_to_self()` that
    `call_soon_threadsafe` does, so an idle loop is never woken and the
    coroutine simply does not run. It passed unnoticed only because the
    watchdog probes the loop once a second — hence the *idle* loop here, with
    nothing else scheduled to wake it.

    `CDPSession.clear_events` emptied `_inflight` from whatever thread called
    it, under the loop that owns it. Asserted by blocking the loop: the reset
    must still be pending, which is the observable difference from writing it
    in place.
    """
    import threading

    from repld import bg
    from repld.browser.cdp import CDPSession
    from repld.loopguard import LoopOwnershipError

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    try:
        # Let the loop settle into its selector with no timers pending. Any
        # wakeup at all would mask the bug this asserts.
        time.sleep(0.2)

        ran = threading.Event()
        seen_name: list[str] = []

        async def _work() -> None:
            task = asyncio.current_task()
            seen_name.append(task.get_name() if task else "?")
            ran.set()

        handle = bg.spawn(_work(), name="repld-offloop-probe", loop=loop)
        assert_true(ran.wait(2.0), "bg.spawn(loop=) runs the coroutine on an idle loop")
        assert_eq(handle, None, "the off-loop spawn returns no handle to this thread")
        # kernel._watch_block spares only repld-named holders from cancellation,
        # so the name has to survive the hop.
        assert_eq(seen_name, ["repld-offloop-probe"], "the task keeps its repld- name")
        print("  ✓ bg.spawn(loop=) wakes an idle loop and keeps the task's name")

        session = CDPSession(
            send=None,
            session_id="s1",
            target_info={"targetId": "t" * 32, "type": "page"},
            port=9222,
            loop=loop,
        )
        try:

            async def _seed() -> None:
                for i in range(3):
                    session.store_event({"method": "X", "params": {}}, "X", str(i))
                session._inflight["r1"] = time.monotonic()

            asyncio.run_coroutine_threadsafe(_seed(), loop).result(2)

            for label, write in (
                ("store_event", lambda: session.store_event({}, "X", "off")),
                ("_inflight", lambda: session._inflight.pop("r1")),
            ):
                try:
                    write()
                except LoopOwnershipError:
                    pass
                else:
                    raise AssertionError(f"off-loop {label} write was not refused")
            assert_eq(session._seq, 3, "a refused write changes nothing")
            print("  ✓ loopguard refuses off-loop writes to loop-owned state")

            gate = threading.Event()
            loop.call_soon_threadsafe(gate.wait)  # hold the loop
            try:
                session.clear_events()
                assert_eq(
                    session.query("SELECT COUNT(*) FROM events")[0][0],
                    0,
                    "the delete does not wait on the loop (per-call cursor)",
                )
                assert_eq(
                    len(session._inflight),
                    1,
                    "the `_inflight` reset is queued on the loop, not written here",
                )
            finally:
                gate.set()

            deadline = time.monotonic() + 2.0
            while len(session._inflight) != 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert_eq(session._inflight, {}, "_inflight cleared once the loop runs")

            # On the loop, it stays synchronous — browser_dispatch's
            # _run_sync_on_loop path must not become fire-and-forget.
            async def _on_loop_clear() -> int:
                session._inflight["r9"] = time.monotonic()
                session.clear_events()
                return len(session._inflight)

            assert_eq(
                asyncio.run_coroutine_threadsafe(_on_loop_clear(), loop).result(2),
                0,
                "an on-loop caller sees the reset immediately",
            )
            print("  ✓ clear_events empties loop-owned `_inflight` on the loop")
        finally:
            session.cleanup()
    finally:
        loop.call_soon_threadsafe(loop.stop)


def phase_6_store_rotation(_kernel: Kernel) -> None:
    """The event store's memory stays flat as generations rotate. No Chrome.

    A FIFO `DELETE` held the row count while DuckDB kept every deleted row
    allocated, so a tab left on a page with steady traffic grew without bound.
    Asserted on DuckDB's own accounting across many rotations, with a reader
    on this thread querying through them.
    """
    import threading

    from repld.browser import cdp as cdp_module
    from repld.browser.cdp import CDPSession

    gen_events = 500
    saved = cdp_module.GENERATION_EVENTS
    cdp_module.GENERATION_EVENTS = gen_events
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    try:
        session = CDPSession(
            send=None,
            session_id="s1",
            target_info={"targetId": "t" * 32, "type": "page"},
            port=9222,
            loop=loop,
        )
        try:
            pad = "x" * 2000

            async def _store(generations: int) -> int:
                for i in range(generations * gen_events):
                    session.store_event(
                        {"method": "X", "params": {"pad": pad}}, "X", str(i)
                    )
                    if i % 100 == 0:
                        await asyncio.sleep(0)
                return session.db.execute(
                    "SELECT SUM(memory_usage_bytes) FROM duckdb_memory()"
                ).fetchall()[0][0]

            early = asyncio.run_coroutine_threadsafe(_store(4), loop).result(60)
            storing = asyncio.run_coroutine_threadsafe(_store(36), loop)
            reads = 0
            while not storing.done():
                session.query("SELECT COUNT(*) FROM har_entries")
                session.query("SELECT COALESCE(MAX(rowid), 0) FROM events")
                reads += 1
            storing.result()
            # Sampled with no reader running: a query in flight counts its own
            # working memory and keeps the generation it read alive.
            late = asyncio.run_coroutine_threadsafe(_store(2), loop).result(60)

            rows, low, high = session.query(
                "SELECT COUNT(*), MIN(rowid), MAX(rowid) FROM events"
            )[0]
            assert_true(
                gen_events <= rows <= 2 * gen_events,
                f"the store holds one to two generations (got {rows} rows)",
            )
            assert_eq(high, 42 * gen_events, "ids keep counting across rotations")
            assert_eq(low, high - rows + 1, "the rows kept are the newest, unbroken")
            assert_true(reads > 0, "the reader ran while generations rotated")
            assert_true(
                late < 2 * early,
                f"memory is flat across 38 more generations ({early} then {late} bytes)",
            )
            print("  ✓ event store: memory flat and ids monotonic across rotations")
        finally:
            session.cleanup()
    finally:
        cdp_module.GENERATION_EVENTS = saved
        loop.call_soon_threadsafe(loop.stop)


def phase_6_capture_filter(_kernel: Kernel) -> None:
    """`_should_capture_body` skips what the HAR view calls an asset.

    Capture registers on `*` because Fetch.enable has no resource-type filter,
    so this predicate is the only thing standing between a page load and a full
    fetch+fulfill round trip per image, font, stylesheet and script. It has to
    agree with har.py's `is_asset` derivation: capture and query disagreeing
    about what an asset is means bodies stored for rows `tab.network()` hides
    by default, which is the expensive half of the mistake.
    """
    from repld.browser.capture import _should_capture_body
    from repld.browser.cdp import _is_streaming

    def _params(
        status: int = 200, rtype: str = "XHR", ctype: str = "", length: bool = False
    ) -> dict:
        p: dict = {"responseStatusCode": status, "resourceType": rtype}
        if ctype:
            p["responseHeaders"] = [{"name": "Content-Type", "value": ctype}]
        if length:
            p.setdefault("responseHeaders", []).append(
                {"name": "Content-Length", "value": "10"}
            )
        return p

    for rtype in ("Image", "Font", "Stylesheet", "Media", "Script"):
        assert_true(
            not _should_capture_body(_params(rtype=rtype)),
            f"asset resourceType {rtype} is not captured",
        )
    # Chrome labels plenty of asset traffic XHR/Other; Content-Type is the
    # backstop, and mirrors the same mime markers har.py matches on.
    for ctype in ("image/png", "font/woff2", "text/css", "video/mp4", "audio/mpeg"):
        assert_true(
            not _should_capture_body(_params(ctype=ctype)),
            f"asset Content-Type {ctype} is not captured",
        )
    assert_true(
        not _should_capture_body(_params(status=302)),
        "redirects are not captured (getResponseBody errors on them)",
    )
    assert_true(
        not _should_capture_body(_params(ctype="text/event-stream")),
        "SSE is not captured (getResponseBody never returns)",
    )
    # An endless fetch() of frames: octet-stream with no Content-Length. With a
    # length it's a download, which has an end and stays captured.
    for ctype in ("application/octet-stream", "multipart/x-mixed-replace; boundary=f"):
        assert_true(
            not _should_capture_body(_params(ctype=ctype)),
            f"{ctype} without Content-Length is not captured",
        )
        assert_true(
            _should_capture_body(_params(ctype=ctype, length=True)),
            f"{ctype} with Content-Length is still captured",
        )
    # cdp's settle side reads Network.responseReceived (a header dict) and must agree.
    for ctype, headers, want in [
        ("text/event-stream", {}, True),
        ("application/octet-stream", {}, True),
        ("application/octet-stream", {"content-length": "10"}, False),
        ("application/json", {}, False),
    ]:
        resp = {"response": {"mimeType": ctype, "headers": headers}}
        assert_eq(_is_streaming(resp), want, f"_is_streaming({ctype}, {headers})")
    # The traffic the capture store exists for still goes through.
    for rtype, ctype in [
        ("XHR", "application/json"),
        ("Fetch", "application/json"),
        ("Document", "text/html"),
        ("Other", ""),
    ]:
        assert_true(
            _should_capture_body(_params(rtype=rtype, ctype=ctype)),
            f"{rtype}/{ctype or 'no content-type'} is still captured",
        )
    print("  ✓ _should_capture_body: assets skipped, API/document traffic kept")


def phase_6_like_escaping(_kernel: Kernel) -> None:
    """`*` is the only wildcard a URL filter offers — no kernel or Chrome.

    LIKE's own metacharacters have to be escaped out of the literal text, and
    `_` (matches any single character) is common enough in URLs that leaving it
    live made `network(url=...)` quietly over-match. Asserted against real
    DuckDB rather than on the pattern string, because the escaping is only worth
    anything paired with the ESCAPE clause on the comparison.
    """
    import duckdb

    from repld.browser.tab_query import TabQueryMixin

    urls = [
        "/api/user_profile",
        "/api/userXprofile",
        "/api/user%profile",
        "/static/app.js",
    ]
    con = duckdb.connect()
    con.execute("CREATE TABLE u(url VARCHAR)")
    con.executemany("INSERT INTO u VALUES (?)", [(u,) for u in urls])

    def matches(filt: str) -> list[str]:
        sql = "SELECT url FROM u WHERE url LIKE ?" + TabQueryMixin._LIKE_ESCAPE
        pattern = TabQueryMixin._like_pattern(filt)
        return sorted(r[0] for r in con.execute(sql, [pattern]).fetchall())

    # `_` and `%` are literal; `*` still globs.
    assert_eq(matches("/api/user_profile"), ["/api/user_profile"], "literal underscore")
    assert_eq(matches("/api/user%profile"), ["/api/user%profile"], "literal percent")
    assert_eq(matches("*.js"), ["/static/app.js"], "* still globs")
    assert_eq(
        matches("user*profile"),
        ["/api/user%profile", "/api/userXprofile", "/api/user_profile"],
        "* spans all three",
    )
    # A backslash in the filter must not eat the character after it.
    con.execute(r"INSERT INTO u VALUES ('/api/a\b')")
    assert_eq(matches(r"/api/a\b"), [r"/api/a\b"], "literal backslash")
    print("  ✓ url filter: _ and % are literal, * globs, ESCAPE clause paired")


def phase_6_har_redirects(_kernel: Kernel) -> None:
    """har_entries resolves a redirect chain hop-by-hop — no kernel or Chrome.

    Chrome fires Network.*ExtraInfo once per redirect hop under a single
    requestId. Aggregating those with MAX() GROUP BY picks lexicographically
    across hops, which reported a 302 -> 200 chain's *final* hop as 302 and
    pulled its headers from whichever hop's JSON sorted highest. Single-hop
    requests emit one event each and so never showed it — hence the chain here.
    """
    import duckdb

    from repld.browser.har import _create_views

    def _entries(hops: list[tuple[int, str]]) -> tuple[list[tuple], tuple]:
        """Build a redirect chain, returning (rows, final-hop request_headers).

        rows is one (redirect_index, status, state) per hop, oldest first.
        """
        db = duckdb.connect(":memory:")
        db.execute(
            "CREATE TABLE events "
            "(event JSON, method VARCHAR, request_id VARCHAR, target VARCHAR)"
        )
        _create_views(db.execute)

        def ins(method: str, params: dict) -> None:
            db.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?)",
                [
                    json.dumps({"method": method, "params": params}),
                    method,
                    params.get("requestId"),
                    "T",
                ],
            )

        for i, (status, cookie) in enumerate(hops):
            req: dict = {
                "requestId": "R",
                "wallTime": str(1000 + i),
                "timestamp": str(i + 1),
                "request": {"method": "GET", "url": f"https://x/{i}", "headers": {}},
                "type": "Document",
            }
            if i:
                req["redirectResponse"] = {"status": hops[i - 1][0]}
            ins("Network.requestWillBeSent", req)
            ins(
                "Network.requestWillBeSentExtraInfo",
                {"requestId": "R", "headers": {"Cookie": cookie}},
            )
            ins(
                "Network.responseReceivedExtraInfo",
                {"requestId": "R", "statusCode": status, "headers": {}},
            )
        final = hops[-1][0]
        ins(
            "Network.responseReceived",
            {
                "requestId": "R",
                "response": {
                    "status": final,
                    "statusText": "OK",
                    "headers": {},
                    "mimeType": "text/html",
                },
            },
        )
        ins(
            "Network.loadingFinished",
            {"requestId": "R", "timestamp": "9", "encodedDataLength": 10},
        )
        rows = db.execute(
            "SELECT redirect_index, status, state FROM har_summary "
            "ORDER BY redirect_index"
        ).fetchall()
        headers = db.execute(
            "SELECT request_headers FROM har_entries WHERE redirect_index = ? LIMIT 1",
            [len(hops) - 1],
        ).fetchone()
        if headers is None:
            raise AssertionError(
                f"har_entries has no row for the final hop of {hops!r}"
            )
        return rows, headers

    # 302 -> 200: the final hop must report 200, not the chain's lexicographic max.
    rows, headers = _entries([(302, "a=1"), (200, "b=2")])
    assert_eq(
        [(r[0], r[1]) for r in rows],
        [(0, 302), (1, 200)],
        "redirect chain reports each hop's own status",
    )
    assert_eq(rows[-1][2], "complete", "final hop state is complete")
    assert_true(
        "b=2" in (headers[0] or ""),
        f"final hop carries its own request headers (got {headers[0]!r})",
    )

    # Final hop's cookie sorts *below* the first hop's — the case a MAX() over
    # header JSON silently got backwards.
    _rows, headers = _entries([(302, "z=1"), (200, "a=2")])
    assert_true(
        "a=2" in (headers[0] or ""),
        f"header hop resolution is positional, not lexicographic (got {headers[0]!r})",
    )

    # 307 -> 200, and a single-hop control that must be unaffected.
    rows, _headers = _entries([(307, "a=1"), (200, "b=2")])
    assert_eq(rows[-1][1], 200, "307 chain reports 200 on the final hop")
    rows, _headers = _entries([(200, "a=1")])
    assert_eq(
        [(r[0], r[1], r[2]) for r in rows],
        [(0, 200, "complete")],
        "single-hop request is unchanged",
    )
    print("  ✓ har_entries: redirect hops resolve status + headers per hop")


def phase_6_tools_and_gists(kernel: Kernel) -> None:
    """Verify new tool registrations and gist auto-reload machinery."""
    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        # Verify new tools appear in tool list
        resp = b.call("tools/list")
        tool_names = {t["name"] for t in resp["result"]["tools"]}
        new_tools = {
            "browser_navigate",
            "browser_key",
            "browser_open",
            "browser_tree",
            "browser_fetch",
        }
        assert_true(
            new_tools.issubset(tool_names),
            f"new browser tools in tools/list (missing: {new_tools - tool_names})",
        )
        print(f"  ✓ new tools registered: {sorted(new_tools)}")

        # Gist auto-reload test
        # Write a gist module to the project-local gists/ dir
        gists_dir = kernel.cwd / "gists"
        gists_dir.mkdir(exist_ok=True)
        gist_file = gists_dir / "smoke_gist.py"
        gist_file.write_text("VALUE = 1\n")

        # Import it via exec
        resp = b.exec("import smoke_gist; print(smoke_gist.VALUE)")
        content = content_text(resp)
        assert_true(
            "1" in content,
            f"initial gist import VALUE=1 (got {content!r})",
        )
        print("  ✓ gist imported, VALUE=1")

        # Edit the file
        time.sleep(0.01)  # ensure mtime changes
        gist_file.write_text("VALUE = 42\n")

        # Re-import — auto-reload should detect mtime change
        resp = b.exec("import smoke_gist; print(smoke_gist.VALUE)")
        content = content_text(resp)
        assert_true(
            "42" in content,
            f"gist auto-reload VALUE=42 after edit (got {content!r})",
        )
        print("  ✓ gist auto-reload: VALUE=42 after edit")
    finally:
        b.close()


def _exec(b: Bridge, code: str) -> str:
    """A Chrome-driving cell's text; 20 s inline budget, since a page load is in it."""
    return content_text(b.exec(code, timeout=20, call_timeout=30.0))


def phase_6_label_and_reattach(kernel: Kernel) -> None:
    """Label state survives Tab re-wrapping; ready-selector poll survives a
    document replacement mid-wait (regression: stale DOM.getDocument root);
    ready_confirmed distinguishes an explicit ready= from the readyState
    fallback and survives Tab re-wrapping the same way label does.

    Requires a reachable Chrome (`smoketest.py` spawns a throwaway one for
    this phase); skips gracefully if none is up.
    """
    _check_chrome("phase 6 label/reattach")

    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        # Label set on one Tab wrapper must be visible on a fresh wrapper for
        # the same target (state lives on CDPSession, Tabs are ephemeral).
        out = _exec(
            b,
            "import asyncio\n"
            f"_t1 = await browser.open('data:text/html,<p>{_MARKER}-label</p>')\n"
            "_t1.label = 'phase6'\n"
            "await asyncio.sleep(0.5)\n"
            "_t2 = await browser.get(_t1.target_id)\n"
            "print('LABEL=' + repr(_t2.label))",
        )
        assert_true("LABEL='phase6'" in out, f"label survives re-get (got {out!r})")

        # Re-labelling via the fresh wrapper must replace the old bar, not
        # orphan it (the old wrapper lost _label_script_id before the fix).
        out = _exec(
            b,
            "_t2.label = 'phase6b'\n"
            "await asyncio.sleep(0.5)\n"
            "print('BARS=', await _t2.js("
            "\"document.querySelectorAll('#__repld_label_bar').length\"))",
        )
        assert_true("BARS= 1" in out, f"single label bar after re-label (got {out!r})")
        print("  ✓ label survives Tab re-wrap; re-label replaces, no orphaned bar")

        # The registration is `addScriptToEvaluateOnNewDocument`, so surviving a
        # navigation is the whole reason it isn't a one-shot evaluate — and it
        # was the one case nothing asserted. That script runs at document
        # *start*, where `document.body` is still null, so the mount threw
        # before it appended anything and the bar never came back. It looked
        # fine because `runImmediately: True` had already mounted it into the
        # document that was live when the label was set.
        out = _exec(
            b,
            "await _t2.cdp('Page.navigate',"
            f" url='data:text/html,<p>{_MARKER}-navigated</p>')\n"
            "await _t2._await_ready_signal(\"document.readyState === 'complete'\")\n"
            "await asyncio.sleep(0.5)\n"
            "print('BARS=', await _t2.js("
            "\"document.querySelectorAll('#__repld_label_bar').length\"))\n"
            "print('TEXT=', await _t2.js("
            "\"(document.getElementById('__repld_label_bar')||{}).textContent\"))",
        )
        assert_true("BARS= 1" in out, f"label bar re-mounts after navigation ({out!r})")
        assert_true("TEXT= phase6b" in out, f"re-mounted bar keeps its text ({out!r})")
        print("  ✓ label bar re-mounts after a navigation (document-start body)")

        # Ready-selector poll: navigate (replacing the document) while the
        # poll is waiting for an element only the *next* document has. The
        # old DOM.getDocument root went stale here and never matched.
        out = _exec(
            b,
            f"_t3 = await browser.open('data:text/html,<p>{_MARKER}-one</p>')\n"
            "async def _nav():\n"
            "    await asyncio.sleep(0.5)\n"
            "    await _t3.cdp('Page.navigate',"
            f" url='data:text/html,<div id=\"late-el\">{_MARKER}-two</div>')\n"
            "_nt = asyncio.create_task(_nav())\n"
            "await _t3._await_ready_signal('#late-el', timeout=8)\n"
            "await _nt\n"
            "print('READY-OK')",
        )
        assert_true(
            "READY-OK" in out,
            f"ready-selector survives document replacement (got {out!r})",
        )
        print("  ✓ ready-selector poll survives mid-wait navigation")

        # ready_confirmed: True only when an explicit ready= was polled and
        # satisfied; False for the bare readyState fallback. State lives on
        # CDPSession, so a hot re-query (no wait at all) preserves the
        # original attach's value rather than resetting on the fresh Tab.
        out = _exec(
            b,
            f"_rc1 = await browser.open('data:text/html,<p>{_MARKER}-rc1</p>')\n"
            "print('RC1=' + repr(_rc1.ready_confirmed))\n"
            "_rc2 = await browser.open("
            f"'data:text/html,<div id=\"rc-el\">{_MARKER}-rc2</div>',"
            " ready='#rc-el')\n"
            "print('RC2=' + repr(_rc2.ready_confirmed))\n"
            "_rc3 = await browser.get(_rc2.target_id)\n"
            "print('RC3=' + repr(_rc3.ready_confirmed))",
        )
        assert_true(
            "RC1=False" in out, f"no ready= -> ready_confirmed=False (got {out!r})"
        )
        assert_true(
            "RC2=True" in out, f"explicit ready= -> ready_confirmed=True (got {out!r})"
        )
        assert_true(
            "RC3=True" in out,
            f"re-query preserves ready_confirmed via CDPSession (got {out!r})",
        )
        print(
            "  ✓ ready_confirmed: False by default, True with ready=, survives re-query"
        )

        # Every custom selector form ranks visible matches over hidden ones —
        # each pair in _SEL_HTML puts the hidden match *first* in document
        # order, so a resolution that ignores visibility picks the wrong one.
        # Under the engine this is the strictness policy's ranking half:
        # multiple matches with exactly one visible resolve to it.
        out = _exec(
            b,
            f"_t4 = await browser.open('data:text/html,<p>{_MARKER}-sel</p>')\n"
            f"await _t4.js({json.dumps(f'document.body.innerHTML = {json.dumps(_SEL_HTML)}')})\n"
            "from repld.browser import inject as _inj\n"
            f"for _s, _want in {_SEL_CASES!r}:\n"
            "    _el = await _inj.resolve_element(_t4, _s)\n"
            "    _r = await _inj.call_engine(_t4, 'function(el){return el.id;}',"
            " [{'objectId': _el.object_id}])\n"
            "    print('SEL', _s, '->', _r['result']['value'], 'want', _want)\n",
        )
        for sel, want in _SEL_CASES:
            assert_true(
                f"SEL {sel} -> {want} want {want}" in out,
                f"{sel} prefers the visible match (got {out!r})",
            )
        print(f"  ✓ all {len(_SEL_CASES)} selector forms rank visible over hidden")

        b.call("tools/call", {"name": "browser_detach", "arguments": {}}, timeout=5.0)
    finally:
        # In `finally`, not after the assertions: a failure above used to leave
        # both tabs open, and repeated failing runs pile them up.
        _close_marked_tabs()
        b.close()


def phase_6_tab_close(kernel: Kernel) -> None:
    """Tab.close() actually closes the Chrome target, not just detaches it.

    detach() (covered by phase_6 below) drops repld's session but leaves the
    tab open in Chrome. close() goes further — verified against Chrome's own
    /json/list rather than repld's own bookkeeping, which a bug under test
    could satisfy by lying to itself.
    """
    _check_chrome("phase 6 tab close")

    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        out = _exec(
            b,
            f"_tc = await browser.open('data:text/html,<p>{_MARKER}-close</p>')\n"
            "print('CHROME_ID=' + _tc._chrome_target_id)\n"
            "await _tc.close()\n",
        )
        m = re.search(r"CHROME_ID=([0-9a-fA-F]+)", out)
        assert_true(
            m is not None, f"captured the closed tab's Chrome target id (got {out!r})"
        )
        assert m is not None
        chrome_id = m.group(1)

        with urllib.request.urlopen(f"{_cdp()}/json/list", timeout=2) as r:
            targets = json.load(r)
        assert_true(
            all(t.get("id") != chrome_id for t in targets),
            f"target {chrome_id} no longer in Chrome's own target list",
        )
        print(
            "  ✓ tab.close() removes the target from Chrome, "
            "not just repld's bookkeeping"
        )
    finally:
        _close_marked_tabs()
        b.close()


def phase_6_open_new_window(kernel: Kernel) -> None:
    """`browser.open(url, new_window=True)` puts the tab in a window of its own; a plain open() shares one."""
    _check_chrome("phase 6 open new window")
    b = Bridge(kernel.cwd)
    try:
        b.handshake()
        out = _exec(
            b,
            f"_w = lambda t: t.cdp('Browser.getWindowForTarget')\n"
            f"_a = await browser.open('data:text/html,<p>{_MARKER}-a</p>')\n"
            f"_b = await browser.open('data:text/html,<p>{_MARKER}-b</p>')\n"
            f"_n = await browser.open('data:text/html,<p>{_MARKER}-n</p>', new_window=True)\n"
            "_ids = [(await _w(t))['windowId'] for t in (_a, _b, _n)]\n"
            "print('WINDOWS=%s,%s,%s' % tuple(_ids))\n"
            "for t in (_a, _b, _n): await t.close()\n",
        )
        m = re.search(r"WINDOWS=(\d+),(\d+),(\d+)", out)
        assert m is not None, f"window ids not printed ({out[:300]!r})"
        a, b2, n = m.groups()
        assert_eq(a, b2, "two plain open() tabs share a window")
        assert_true(n != a, f"new_window=True opens its own window ({n} vs {a})")
        print("  ✓ browser.open(new_window=True) opens the tab in a window of its own")
    finally:
        _close_marked_tabs()
        b.close()


def phase_6_tab_affinity(kernel: Kernel) -> None:
    """A tab records the task that acted on it and honours that claim only
    while the task runs; a read claims nothing, and neither does a tool call
    (it has no task), so it cannot erase a live cell's claim.
    """
    _check_chrome("phase 6 tab affinity")

    b = Bridge(kernel.cwd)
    try:
        b.handshake()
        out = _exec(
            b,
            f"_ta = await browser.open('data:text/html,<p>{_MARKER}-affinity-cell</p>')\n"
            "from repld import tasks as _tasks\n"
            "await _ta.js('1')\n"
            "print('READ_CLAIMS=', _ta._session.last_caller_task is None)\n"
            "await _ta.reload()\n"
            "print('CELL_AFFINITY=', _ta._session.last_caller is not None and "
            "_ta._session.last_caller is _tasks.current_origin(), "
            "_ta._session.last_caller_task == _tasks.current_task_id())\n",
        )
        assert_true(
            "READ_CLAIMS= True" in out,
            f"a read (js) from a cell writes no task claim (got {out!r})",
        )
        assert_true(
            "CELL_AFFINITY= True True" in out,
            f"an action from a cell records that cell's task (got {out!r})",
        )
        # Released (no owner), the claim is the cell that last acted on it
        # (release() is no action; reload() is); once that cell is done, nobody.
        out = _exec(
            b,
            "await _ta.release()\n"
            "await _ta.reload()\n"
            "print('CLAIM_LIVE=', _ta._session.route_to is _tasks.current_origin())\n",
        )
        assert_true("CLAIM_LIVE= True" in out, f"a live cell's claim routes ({out!r})")
        # The tail is the action's own claim (phase 2); cut it to read the task's.
        out = _exec(
            b,
            "_ta._session._action_until = 0.0\n"
            "print('CLAIM_DONE=', _ta._session.route_to is None)\n",
        )
        assert_true(
            "CLAIM_DONE= True" in out, f"a finished cell's claim is gone ({out!r})"
        )

        b.call(
            "tools/call",
            {
                "name": "browser_open",
                "arguments": {"url": f"data:text/html,<p>{_MARKER}-affinity-tool</p>"},
            },
            timeout=20.0,
        )
        # A sync cell issues no CDP command, so it reads what the tool left:
        # an owner, and no task claim.
        out = _exec(
            b,
            "_hits = [c for _b in browser.peek()._browsers.values() "
            "for c in _b._session._sessions.values() "
            f"if '{_MARKER}-affinity-tool' in c.target_info.get('url', '')]\n"
            "print('TOOL_AFFINITY=', len(_hits), "
            "all(c.owner is not None and c.last_caller_task is None for c in _hits))\n",
        )
        assert_true(
            "TOOL_AFFINITY= 1 True" in out,
            f"a tab from browser_open is owned, with no task claim (got {out!r})",
        )
        print(
            "  ✓ tab affinity: a cell's action claims while the cell runs, a tool call owns"
        )
    finally:
        _close_marked_tabs()
        b.close()


def phase_6_tab_owner(kernel: Kernel) -> None:
    """A tab's pushes go to the session that claimed it, not whoever drove it last."""
    _check_chrome("phase 6 tab owner")
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)
    try:
        tid = a.open_tab("<p>owner</p>")

        def _err(h: _BridgeHarness, text: str) -> None:
            h.tool(
                "browser_js",
                {"target": tid, "code": f"console.error('{text}'); 1"},
            )

        def _got(h: _BridgeHarness, text: str, timeout: float) -> bool:
            try:
                h.b.wait_notification(
                    "notifications/claude/channel",
                    kind="console_error",
                    where=lambda m: text in m["params"]["content"],
                    timeout=timeout,
                )
            except TimeoutError:
                return False
            return True

        _err(b, f"{_MARKER}-owner-1")
        assert_true(
            _got(a, f"{_MARKER}-owner-1", 10), "the opener hears an error B triggered"
        )
        assert_true(
            not _got(b, f"{_MARKER}-owner-1", 2),
            "the session that only drove it does not",
        )
        print("  ✓ tab owner: opener gets the push, the other driver does not")

        b.tool("browser_take", {"target": tid})
        _err(a, f"{_MARKER}-owner-2")
        assert_true(_got(b, f"{_MARKER}-owner-2", 10), "browser_take claims the tab")
        assert_true(
            not _got(a, f"{_MARKER}-owner-2", 2), "the previous owner is not woken"
        )
        print("  ✓ tab owner: browser_take moves the push target to the taker")
    finally:
        a.close()
        b.b.close()


def phase_6_claim_routing(kernel: Kernel) -> None:
    """A tab's pushes go to its live claim: the owner, else the task that drove
    it while that task runs, else the action in flight plus `ACTION_GRACE_S`;
    a tab nobody claims pushes nobody, so a human's own dialog or download
    wakes no session. On an open() tab the picker intercept holds for an
    agent action's span only; browser_take holds it between actions too.
    """
    _check_chrome("phase 6 claim routing")
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)
    try:
        tid = a.open_tab(
            '<a id=d download=repld-claim.txt href="data:text/plain,x">dl</a>'
            "<button id=late onclick=\"setTimeout(()=>console.error('MARK-tail'),300)\">late</button>"
            "<button id=later onclick=\"setTimeout(()=>console.error('MARK-late'),2500)\">later</button>"
        )
        a.tool("browser_release", {"target": tid})  # no owner from here on

        def _got(h: _BridgeHarness, kind: str, text: str, timeout: float) -> bool:
            try:
                h.b.wait_notification(
                    "notifications/claude/channel",
                    kind=kind,
                    where=lambda m: text in m["params"]["content"],
                    timeout=timeout,
                )
            except TimeoutError:
                return False
            return True

        # The human's dialog: a page timer fires once b's cell is done and
        # the grace tail has passed, so nothing claims the tab.
        b.exec(
            f"_ct = await browser.get('{tid}')\n"
            "await _ct.js(\"setTimeout(()=>confirm('MARK-h'), 2500)\")\n"
        )
        assert_true(
            not _got(a, "dialog", "MARK-h", 5) and not _got(b, "dialog", "MARK-h", 1),
            "a dialog on a tab nobody claims pushes nobody",
        )
        # A Chrome with a dialog UI left it open for the human; answer it so
        # the tab is usable again (the close push has no session either).
        b.exec(
            "if _ct._session._open_dialog is not None:\n"
            "    await _ct.dismiss_dialog(accept=True)\n"
        )
        # The human's download: a tab repld never attached.
        b.exec(
            "_bs = next(iter(browser.peek()._browsers.values()))._session\n"
            "_ut = (await _bs.execute('Target.createTarget', {'url': "
            "\"data:text/html,<a id=d download=repld-unclaimed.txt href='data:text/plain,y'>y</a>"
            "<script>setTimeout(()=>document.getElementById('d').click(),300)</script>\"}))['targetId']\n"
        )
        try:
            assert_true(
                not _got(a, "download_started", "repld-unclaimed", 5)
                and not _got(b, "download_started", "repld-unclaimed", 1),
                "a download from an unattached tab pushes nobody",
            )
        finally:
            b.exec("await _bs.execute('Target.closeTarget', {'targetId': _ut})")
        print("  ✓ claim routing: the human's dialog and download wake no session")

        # A defer()'d cell's click: the download starts inside its action
        # window and finishes after it; both pushes reach b, none reach a.
        b.exec("defer(_ct.click('#d'), 'claim-dl')")
        assert_true(
            _got(b, "download_started", "repld-claim.txt", 10)
            and _got(b, "download_done", "repld-claim.txt", 10),
            "a deferred cell's download reaches its session",
        )
        assert_true(
            not _got(a, "download_started", "repld-claim.txt", 2),
            "and not the session that released the tab",
        )
        print("  ✓ claim routing: a deferred cell's download reaches its session")

        # Grace tail: an error 300 ms after the click is the action's; one
        # 2.5 s after it, past the tail, is nobody's.
        b.exec("await _ct.click('#late')")
        assert_true(_got(b, "console_error", "MARK-tail", 5), "tail error reaches b")
        assert_true(not _got(a, "console_error", "MARK-tail", 1), "and not a")
        b.exec("await _ct.click('#later')")
        assert_true(
            not _got(b, "console_error", "MARK-late", 5)
            and not _got(a, "console_error", "MARK-late", 1),
            "an error past the grace tail pushes nobody",
        )
        print("  ✓ claim routing: the grace tail ends")

        # Stage B: an open() tab intercepts the picker inside an action only.
        tid2 = a.open_tab(
            "<input type=file id=f>"
            "<button id=go onclick=\"document.getElementById('f').click()\">go</button>"
        )
        out = b.exec(
            f"_c2 = await browser.get('{tid2}')\n"
            "try:\n    await _c2.click('#go')\n"
            "except Exception as _e:\n    print('ERR', _e)\n"
        )
        assert_true(
            "tab.set_files" in out,
            f"inside an action the picker is intercepted ({out!r})",
        )
        b.exec("await _c2.set_files([])")
        # Between actions a user-gesture evaluate (not an action window) opens
        # the native picker: pending for set_files, never logged unresolved.
        out = b.exec(
            "import asyncio\n_s2 = _c2._session\n_n = len(_s2._filechooser_log)\n"
            "await _c2.js(\"document.getElementById('f').click()\")\n"
            "await asyncio.sleep(0.5)\n"
            "print('IDLE', _s2._filechooser_pending is not None, len(_s2._filechooser_log) - _n)\n"
        )
        assert_true("IDLE True 0" in out, f"idle open() tab: native picker ({out!r})")
        b.exec("await _c2.set_files([])")
        a.tool("browser_take", {"target": tid2})
        out = b.exec(
            "import asyncio\n"
            "_n = len(_s2._filechooser_log)\n"
            "await _c2.js(\"document.getElementById('f').click()\")\n"
            "await asyncio.sleep(0.5)\n"
            "print('TAKEN', len(_s2._filechooser_log) - _n)\n"
        )
        assert_true(
            "TAKEN 1" in out, f"taken tab: intercepted between actions ({out!r})"
        )
        b.exec("await _c2.set_files([])")
        print("  ✓ claim routing: an open() tab's picker intercept follows the action")

        # The taker's connection closes: the tab is released (Chrome keeps the
        # intercept until told otherwise), so the human's picker is native again.
        a.b.close()
        out = b.exec(
            "import asyncio\n"
            "for _ in range(50):\n"
            "    if not _s2.taken and _s2.mode == 'shared' and _s2.owner is None:\n"
            "        break\n"
            "    await asyncio.sleep(0.1)\n"
            "_n = len(_s2._filechooser_log)\n"
            "await _c2.js(\"document.getElementById('f').click()\")\n"
            "await asyncio.sleep(0.5)\n"
            "print('GONE', _s2.taken, _s2.mode, _s2.owner is None, "
            "_s2._filechooser_pending is not None, len(_s2._filechooser_log) - _n)\n"
        )
        assert_true(
            "GONE False shared True True 0" in out,
            f"the taker's close releases the tab ({out!r})",
        )
        b.exec("await _c2.set_files([])")
        print("  ✓ claim routing: a taken tab is released when its session closes")
    finally:
        a.close()
        b.b.close()


def phase_6_owned_tab_action_routing(kernel: Kernel) -> None:
    """On an open() tab a session acting on it outranks the opener for pushes.

    Outside an action the opener still gets them; browser_take makes the owner
    an explicit claim that outranks any action.
    """
    _check_chrome("phase 6 owned-tab action routing")
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)
    try:
        tid = a.open_tab(
            "<button id=now onclick=\"console.error('MARK-now')\">now</button>"
            "<button id=later onclick=\"setTimeout(()=>console.error('MARK-later'),2500)\">later</button>"
            "<button id=taken onclick=\"console.error('MARK-taken')\">taken</button>"
        )

        def _got(h: _BridgeHarness, text: str, timeout: float) -> bool:
            try:
                h.b.wait_notification(
                    "notifications/claude/channel",
                    kind="console_error",
                    where=lambda m: text in m["params"]["content"],
                    timeout=timeout,
                )
            except TimeoutError:
                return False
            return True

        b.exec(f"_ct = await browser.get('{tid}')\nawait _ct.click('#now')")
        assert_true(_got(b, "MARK-now", 5), "the acting session gets the push")
        assert_true(
            not _got(a, "MARK-now", 1), "and not the session that opened the tab"
        )

        b.exec("await _ct.click('#later')")
        assert_true(
            _got(a, "MARK-later", 8) and not _got(b, "MARK-later", 1),
            "past the action and its tail the opener keeps the tab",
        )

        a.tool("browser_take", {"target": tid})
        b.exec("await _ct.click('#taken')")
        assert_true(_got(a, "MARK-taken", 5), "a taken tab's owner outranks the action")
        assert_true(not _got(b, "MARK-taken", 1), "and the acting session gets nothing")
        print(
            "  ✓ owned tab: an action outranks the opener, take() outranks the action"
        )
    finally:
        a.close()
        b.b.close()


def phase_6_auto_attach_owner(kernel: Kernel) -> None:
    """An auto-attached popup is owned by the watcher of its matching pattern,
    else by its opener's owner, so its pushes reach the right session."""
    _check_chrome("phase 6 auto-attach owner")
    import http.server
    import threading

    class _Pages(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<p>popup</p>")

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pages)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)
    opener = a.open_tab("<p>opener</p>")
    try:
        b.tool("browser_watch", {"pattern": f"{base}/watched*"})

        def _popup(path: str) -> str:
            a.tool(
                "browser_js",
                {
                    "target": opener,
                    "code": f"(window.__p ||= []).push(window.open('{base}{path}')); 1",
                },
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                for line in content_text(a.tool("browser_tabs", {})).splitlines():
                    if f"{base}{path}" in line and (
                        m := re.search(r"\d+:[0-9a-f]+", line)
                    ):
                        return m.group(0)
                time.sleep(0.2)
            raise AssertionError(f"popup {path} never attached")

        def _heard(h: _BridgeHarness, tid: str, text: str, timeout: float) -> bool:
            try:
                h.b.wait_notification(
                    "notifications/claude/channel",
                    kind="console_error",
                    where=lambda m: text in m["params"]["content"],
                    timeout=timeout,
                )
            except TimeoutError:
                return False
            return True

        def _err(driver: _BridgeHarness, tid: str, text: str) -> None:
            driver.tool(
                "browser_js", {"target": tid, "code": f"console.error('{text}'); 1"}
            )

        plain = _popup("/plain")
        _err(b, plain, f"{_MARKER}-inherit")
        assert_true(
            _heard(a, plain, f"{_MARKER}-inherit", 10),
            "an unmatched popup is owned by its opener's owner",
        )
        assert_true(
            not _heard(b, plain, f"{_MARKER}-inherit", 2),
            "the session that only drove it is not woken",
        )
        print("  ✓ auto-attach owner: popup inherits its opener's owner")

        watched = _popup("/watched")
        _err(a, watched, f"{_MARKER}-pattern")
        assert_true(
            _heard(b, watched, f"{_MARKER}-pattern", 10),
            "a pattern-matched popup is owned by the pattern's watcher",
        )
        assert_true(
            not _heard(a, watched, f"{_MARKER}-pattern", 2),
            "the opener's owner loses to the pattern watcher",
        )
        print("  ✓ auto-attach owner: pattern watcher outranks the opener")
    finally:
        # Popup URLs carry no marker (earlier phases leave `*{_MARKER}*` watches that
        # would claim them), so `close()` cannot find them.
        a.tool(
            "browser_js",
            {"target": opener, "code": "(window.__p || []).forEach(w => w.close()); 1"},
        )
        srv.shutdown()
        a.close()
        b.b.close()


def phase_6_endless_stream(kernel: Kernel) -> None:
    """A page `fetch()` of an endless octet-stream body keeps flowing on a capture-on tab,
    across a re-navigation: getResponseBody on it never returns, and its 5 s timeout leaves
    the response paused, so only skipping it at header time keeps the page's fetch alive."""
    _check_chrome("phase 6 endless stream")
    import http.server
    import threading
    import time

    page = (
        b"<script>window.__n = 0; fetch('/stream?' + Math.random()).then(async (r) => {"
        b" const rd = r.body.getReader(); for (;;) { const {value, done} = await rd.read();"
        b" if (done) break; window.__n += value.length; } });</script>"
    )

    class _Stream(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def do_GET(self) -> None:
            self.send_response(200)
            if self.path.startswith("/stream"):
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                try:
                    while not stop.is_set():
                        self.wfile.write(b"x" * 1000)
                        self.wfile.flush()
                        time.sleep(0.2)
                except OSError:
                    pass
                return
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, format: str, *args: object) -> None:
            pass

    stop = threading.Event()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/?{_MARKER}"
    h = _BridgeHarness(kernel)

    def _bytes(tid: str) -> int:
        time.sleep(1.5)
        text = content_text(h.tool("browser_js", {"target": tid, "code": "window.__n"}))
        m = re.search(r"\d+", text)
        return int(m.group()) if m else -1

    try:
        resp = h.tool("browser_open", {"url": url})
        m = re.search(r"target: (\S+)", content_text(resp))
        assert m, f"browser_open carries no target ({content_text(resp)[:200]!r})"
        tid = m.group(1)
        assert_true(
            _bytes(tid) > 0, "an endless octet-stream reaches the page on first load"
        )
        h.tool("browser_navigate", {"target": tid, "url": url})
        first = _bytes(tid)
        assert_true(first > 0, f"and after a re-navigation ({first} bytes)")
        assert_true(_bytes(tid) > first, "and keeps flowing")
        print(
            "  ✓ endless stream: a capture-on tab's octet-stream fetch survives re-navigation"
        )
    finally:
        stop.set()
        srv.shutdown()
        h.close()


def phase_6_crash_mid_action(kernel: Kernel) -> None:
    """A renderer dying while a click is settling reports "the page crashed during this
    action" rather than a generic observation error."""
    _check_chrome("phase 6 crash mid action")
    import http.server
    import threading

    class _Killer(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/kill":
                for pid in _test_renderer_pids():
                    os.kill(pid, signal.SIGKILL)
                body = b"killed"
            else:
                body = b"<button id=go onclick=\"fetch('/kill')\">go</button>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Killer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    h = _BridgeHarness(kernel)
    try:
        resp = h.tool(
            "browser_open",
            {"url": f"http://127.0.0.1:{srv.server_address[1]}/?{_MARKER}"},
        )
        m = re.search(r"target: (\S+)", content_text(resp))
        assert m, f"browser_open carries no target ({content_text(resp)[:200]!r})"
        tid = m.group(1)
        assert_true(_test_renderer_pids(), "no throwaway Chrome renderer to kill")
        resp = h.tool("browser_click", {"target": tid, "selector": "#go"})
        text = _tool_error_text(resp) or content_text(resp)
        assert_true(
            "crashed during this action" in text,
            f"a crash mid-click is attributed to the action ({text[:300]!r})",
        )
        print("  ✓ crash mid action: the click reports the page crashed during it")
    finally:
        srv.shutdown()
        _kill_test_renderers()
        h.close()


def phase_6_download_tab_closed(kernel: Kernel) -> None:
    """A tab closed while its download is in flight: the done push still arrives."""
    _check_chrome("phase 6 download tab closed")
    import http.server
    import threading

    release = threading.Event()

    class _Slow(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            if self.path == "/file":
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header(
                    "Content-Disposition", "attachment; filename=repld-slow.bin"
                )
                self.send_header("Content-Length", "10")
                self.end_headers()
                self.wfile.write(b"12345")
                self.wfile.flush()
                release.wait(20)
                self.wfile.write(b"67890")
            else:
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<a id=d href=/file>dl</a>")

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)

    def _named(m: dict) -> bool:
        return m["params"]["meta"].get("filename") == "repld-slow.bin"

    try:
        resp = a.tool(
            "browser_open",
            {"url": f"http://127.0.0.1:{srv.server_address[1]}/?{_MARKER}"},
        )
        m = re.search(r"target: (\S+)", content_text(resp))
        assert m, f"browser_open carries no target ({content_text(resp)[:200]!r})"
        tid = m.group(1)
        a.tool("browser_click", {"target": tid, "selector": "#d"})
        a.b.wait_notification(
            "notifications/claude/channel",
            kind="download_started",
            where=_named,
            timeout=15,
        )
        a.exec(f"_t = await browser.get({tid!r})\nawait _t.close()")
        release.set()
        n = a.b.wait_notification(
            "notifications/claude/channel",
            kind="download_done",
            where=_named,
            timeout=10,
        )
        assert_true(
            n["params"]["meta"].get("filename") == "repld-slow.bin",
            f"the owner still gets download_done after its tab closed ({n!r})",
        )
        try:
            b.b.wait_notification(
                "notifications/claude/channel",
                kind="download_done",
                where=_named,
                timeout=2,
            )
            raise AssertionError("a session that never owned the tab was woken")
        except TimeoutError:
            pass
        print("  ✓ download tab closed: download_done still reaches the owner, only")
    finally:
        release.set()
        srv.shutdown()
        a.close()
        b.b.close()


def _proc_cmdline(d: Path) -> bytes:
    try:
        return (d / "cmdline").read_bytes()
    except OSError:
        return b""


def _test_renderer_pids(profile: str | None = None) -> set[int]:
    """The renderer pids of the Chrome on `profile`, this run's throwaway one by default.

    Matched on the exact `--user-data-dir` argument, so another run's throwaway
    Chrome (its own `repld-test-chrome-` profile) is never listed. A renderer
    rewrites its argv as one space-joined string, hence the split on both.
    """
    flag = f"--user-data-dir={profile or os.environ['REPLD_TEST_CHROME_PROFILE']}"
    want = {b"--type=renderer", flag.encode()}
    return {
        int(d.name)
        for d in Path("/proc").iterdir()
        if d.name.isdigit()
        and want <= set(_proc_cmdline(d).replace(b"\0", b" ").split(b" "))
    }


def _kill_test_renderers() -> bool:
    """SIGKILL the throwaway Chrome's renderers (Page.crash is a no-op in headless).

    Returns once Chrome has spawned a replacement: a navigation sent earlier can
    adopt a killed idle renderer whose death Chrome hasn't noticed, and hang.
    """
    victims = _test_renderer_pids()
    for pid in victims:
        os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while victims and time.monotonic() < deadline:
        if _test_renderer_pids() - victims:
            break
        time.sleep(0.1)
    return bool(victims)


def phase_6_renderer_kill_scope(kernel: Kernel) -> None:
    """`_kill_test_renderers` kills this run's Chrome's renderers and never another
    throwaway Chrome's: a second one's renderer pids stay and its tab still answers."""
    _check_chrome("phase 6 renderer kill scope")
    from harness import ThrowawayChrome
    from websockets.sync.client import connect

    other = ThrowawayChrome()
    h = _BridgeHarness(kernel)
    try:
        assert_true(other.start(), "a second throwaway Chrome starts")
        req = urllib.request.Request(
            f"http://localhost:{other.port}/json/new?{_TEST_URL}", method="PUT"
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            ws_url = json.loads(r.read())["webSocketDebuggerUrl"]
        deadline = time.monotonic() + 5
        while not (spared := _test_renderer_pids(str(other.profile_dir))):
            assert_true(time.monotonic() < deadline, "the second Chrome has a renderer")
            time.sleep(0.1)
        h.open_tab("<p>kill scope</p>")
        mine = _test_renderer_pids()
        assert_true(mine and not mine & spared, "each Chrome lists its own renderers")

        assert_true(_kill_test_renderers(), "this run's renderers are killed")
        assert_true(
            not mine & _test_renderer_pids(), "this run's old renderers are gone"
        )
        survivors = _test_renderer_pids(str(other.profile_dir))
        assert_true(
            spared <= survivors,
            f"every renderer of the other Chrome lives ({spared - survivors} gone)",
        )
        with connect(ws_url, max_size=None, open_timeout=5) as ws:
            ws.send(
                json.dumps(
                    {
                        "id": 1,
                        "method": "Runtime.evaluate",
                        "params": {"expression": "1 + 1"},
                    }
                )
            )
            reply = json.loads(ws.recv(timeout=5))
        assert_eq(
            reply.get("result", {}).get("result", {}).get("value"),
            2,
            f"the other Chrome's tab answers ({reply!r})",
        )
        print("  ✓ renderer kill scope: another throwaway Chrome's tab survives")
    finally:
        h.close()
        other.stop()


def phase_6_tab_lifecycle_pushes(kernel: Kernel) -> None:
    """tab_crashed / tab_closed reach the owner only; a cross-site swap is not a close."""
    _check_chrome("phase 6 tab lifecycle pushes")
    import http.server
    import threading

    class _Quiet(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<p>swap</p>")

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Quiet)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)
    try:

        def _got(h: _BridgeHarness, kind: str, timeout: float) -> bool:
            try:
                h.b.wait_notification(
                    "notifications/claude/channel", kind=kind, timeout=timeout
                )
            except TimeoutError:
                return False
            return True

        def _full_id(tid: str) -> str:
            info = content_text(
                b.tool("browser_cdp", {"target": tid, "method": "Target.getTargetInfo"})
            )
            m = re.search(r'"targetId":\s*"([0-9A-F]+)"', info)
            assert m, f"no targetId in {info[:200]!r}"
            return m.group(1)

        tid = a.open_tab("<p>swap</p>")
        for host in ("127.0.0.1", "localhost"):
            b.tool("browser_navigate", {"target": tid, "url": f"http://{host}:{port}/"})
        assert_true(
            not _got(a, "tab_closed", 3), "a cross-site swap is not reported as a close"
        )
        resp = b.tool("browser_js", {"target": tid, "code": "1 + 1"})
        assert_true("2" in content_text(resp), "the tab survives the swap")
        print("  ✓ tab lifecycle: cross-site navigation pushes no tab_closed")

        b.tool(
            "browser_cdp",
            {
                "target": tid,
                "method": "Target.closeTarget",
                "params": {"targetId": _full_id(tid)},
            },
        )
        assert_true(_got(a, "tab_closed", 10), "an outside close reaches the owner")
        assert_true(
            not _got(b, "tab_closed", 2), "the driver that is not owner is spared"
        )
        print("  ✓ tab lifecycle: outside close goes to the owner only")

        tid = a.open_tab("<p>crash</p>")
        if not _kill_test_renderers():
            print("  - tab lifecycle crash: no throwaway Chrome renderer, skipping")
            return
        assert_true(_got(a, "tab_crashed", 10), "a crash reaches the owner")
        print("  ✓ tab lifecycle: crash reaches the owner")

        resp = b.tool("browser_js", {"target": tid, "code": "1 + 1"}, timeout=8)
        assert_true(
            "crashed" in _tool_error_text(resp),
            "a renderer-bound call on a crashed tab fails fast, naming the crash",
        )
        for name in ("browser_screenshot", "browser_tree"):
            t0 = time.monotonic()
            resp = b.tool(name, {"target": tid}, timeout=15)
            assert_true(
                "crashed" in _tool_error_text(resp) and time.monotonic() - t0 < 8,
                f"{name} on a crashed tab fails fast, naming the crash ({str(resp)[:200]!r})",
            )
        nav = b.tool(
            "browser_navigate",
            {"target": tid, "url": f"data:text/html,<i>{_MARKER}</i>"},
            timeout=40,
        )
        resp = b.tool("browser_js", {"target": tid, "code": "1 + 1"})
        assert_true(
            "2" in content_text(resp),
            f"navigating revives a crashed tab (nav {str(nav)[:200]!r}, js {str(resp)[:200]!r})",
        )
        print("  ✓ tab lifecycle: crashed tab fails fast, navigate revives it")

        # A call already in flight when the renderer dies must fail too.
        tid = a.open_tab("<p>inflight</p>")
        rid = b.b.send(
            "tools/call",
            {"name": "browser_js", "arguments": {"target": tid, "code": "while(1){}"}},
        )
        time.sleep(1)
        _kill_test_renderers()
        deadline = time.monotonic() + 12
        reply = None
        while reply is None and time.monotonic() < deadline:
            try:
                msg = b.b.inbox.get(timeout=1)
            except Exception:
                continue
            if msg.get("id") == rid:
                reply = msg
        assert_true(
            reply is not None, "an in-flight call is failed, not left to time out"
        )
        assert_true(
            "crashed" in _tool_error_text(reply or {}),
            f"the in-flight failure names the crash (got {str(reply)[:300]!r})",
        )
        print("  ✓ tab lifecycle: an in-flight call fails when the renderer dies")
    finally:
        srv.shutdown()
        a.close()
        b.b.close()


def _proc_cpu_ticks(pid: int) -> int:
    """utime + stime of `pid` from /proc, 0 once it is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return 0
    fields = stat.rsplit(")", 1)[1].split()
    return int(fields[11]) + int(fields[12])


def _renderer_pid_of(h: _BridgeHarness, tid: str) -> int | None:
    """The throwaway Chrome renderer hosting `tid`, found by spinning its main
    thread for 400 ms and reading which renderer's CPU time moved. None when
    no single renderer stands out."""
    before = {pid: _proc_cpu_ticks(pid) for pid in _test_renderer_pids()}
    h.tool(
        "browser_js",
        {
            "target": tid,
            "code": "const t = Date.now(); while (Date.now() - t < 400) {} 1",
        },
    )
    threshold = os.sysconf("SC_CLK_TCK") // 5  # half the spin's worth of ticks
    moved = [
        pid for pid, t0 in before.items() if _proc_cpu_ticks(pid) - t0 >= threshold
    ]
    return moved[0] if len(moved) == 1 else None


def phase_6_oopif_crash(kernel: Kernel) -> None:
    """Killing only a cross-origin iframe's renderer crashes that target alone:
    one tab_crashed naming the iframe, the parent's js/screenshot/tree keep
    working, and the iframe's own calls fail fast."""
    _check_chrome("phase 6 oopif crash")
    import http.server
    import threading

    port_box: list[int] = []
    kill_box: list[int] = []

    class _TwoSites(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/frame"):
                body = (
                    b"<button id=inner>inner-button</button><script>"
                    b"addEventListener('message',()=>console.warn('child warning'))"
                    b"</script>"
                )
            elif self.path.startswith("/kill"):
                # Answered only once the frame's renderer is gone, so the
                # parent's synchronous XHR holds its click until the crash.
                pid = kill_box.pop()
                os.kill(pid, signal.SIGKILL)
                deadline = time.monotonic() + 5
                while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                time.sleep(0.5)
                body = b"killed"
            else:
                body = (
                    f"<h1>parent-heading</h1><iframe id=f "
                    f'src="http://localhost:{port_box[0]}/frame"></iframe>'
                    "<button id=warn onclick=\"console.warn('parent warning');"
                    "f.contentWindow.postMessage('x','*')\">Warn</button>"
                    "<button id=push onclick=\"history.pushState({},'','/pushed'+location.search)\">Push</button>"
                    '<button id=kill onclick="const x=new XMLHttpRequest();'
                    "x.open('GET','/kill',false);x.send()\">Kill</button>"
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TwoSites)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    port_box.append(port)
    frame_url = f"http://localhost:{port}/frame"
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)
    try:
        resp = a.tool("browser_open", {"url": f"http://127.0.0.1:{port}/?{_MARKER}"})
        m = re.search(r"target: (\S+)", content_text(resp))
        assert m, f"browser_open carries no target ({content_text(resp)[:200]!r})"
        parent = m.group(1)

        # 127.0.0.1 and localhost are different sites, so the frame is its own
        # target; watching its URL attaches it the way a real page's would be.
        a.tool("browser_watch", {"pattern": f"{frame_url}*"})
        frame = None
        tabs = ""
        deadline = time.monotonic() + 10
        while frame is None and time.monotonic() < deadline:
            tabs = content_text(a.tool("browser_tabs", {}))
            m = re.search(
                r"(\d+:[0-9a-f]+)\s+iframe\s+\S+\s+" + re.escape(frame_url), tabs
            )
            if m:
                frame = m.group(1)
            else:
                time.sleep(0.2)
        assert_true(
            frame is not None,
            f"the cross-site frame is a separate iframe target ({tabs!r})",
        )
        assert frame is not None

        text = content_text(
            a.tool("browser_click", {"target": parent, "selector": "#warn"})
        )
        assert_true(
            text.splitlines()[-1].endswith(
                f"(browser_console {parent}; browser_console {frame})"
            ),
            f"a receipt with warnings on parent and frame points at each ({text!r})",
        )
        own = {
            t: content_text(a.tool("browser_console", {"target": t}))
            for t in (parent, frame)
        }
        assert_true(
            "parent warning" in own[parent]
            and "child warning" not in own[parent]
            and "child warning" in own[frame]
            and "parent warning" not in own[frame],
            f"browser_console on each target returns its own entries ({own!r})",
        )
        print("  ✓ oopif: a parent click's console count line names parent and frame")

        parent_pid = _renderer_pid_of(a, parent)
        frame_pid = _renderer_pid_of(a, frame)
        if parent_pid is None or frame_pid is None:
            print(
                f"  - oopif crash: no throwaway Chrome renderer to pin down (parent {parent_pid}, frame {frame_pid}), skipping"
            )
            return
        assert_true(
            parent_pid != frame_pid,
            f"the frame runs out of process (parent pid {parent_pid}, frame pid {frame_pid})",
        )
        print(
            f"  ✓ oopif crash: frame {frame} is out of process ({frame_pid} vs {parent_pid})"
        )

        os.kill(frame_pid, signal.SIGKILL)

        pushes: list[dict] = []
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            try:
                pushes.append(
                    a.b.wait_notification(
                        "notifications/claude/channel",
                        kind="tab_crashed",
                        timeout=deadline - time.monotonic(),
                    )
                )
            except TimeoutError:
                break
        targets = [p["params"]["meta"].get("target") for p in pushes]
        assert_eq(targets, [frame], "exactly one tab_crashed, naming the frame target")
        try:
            b.b.wait_notification(
                "notifications/claude/channel", kind="tab_crashed", timeout=1
            )
            raise AssertionError("the bystander must not hear the frame's crash")
        except TimeoutError:
            pass
        print("  ✓ oopif crash: one tab_crashed names the frame, to its watcher only")

        resp = a.tool("browser_js", {"target": frame, "code": "1 + 1"}, timeout=8)
        err = _tool_error_text(resp)
        assert_true(
            "crashed" in err and "force=true" in err,
            f"the frame's own call fails fast, with a hint browser_navigate accepts ({err!r})",
        )

        resp = b.tool("browser_js", {"target": parent, "code": "1 + 1"}, timeout=8)
        assert_true(
            "2" in content_text(resp),
            f"the parent's js still works ({str(resp)[:200]!r})",
        )
        t0 = time.monotonic()
        resp = b.tool("browser_screenshot", {"target": parent}, timeout=15)
        assert_true(
            not _tool_error_text(resp) and time.monotonic() - t0 < 8,
            f"the parent's screenshot still works ({str(resp)[:200]!r})",
        )
        for mode in ("ax", None):
            args: dict = {"target": parent}
            if mode:
                args["mode"] = mode
            resp = b.tool("browser_tree", args, timeout=15)
            text = content_text(resp)
            assert_true(
                not _tool_error_text(resp),
                f"browser_tree(mode={mode}) on the parent survives the frame's crash ({str(resp)[:300]!r})",
            )
            assert_true(
                "parent-heading" in text and f"{frame}\n" in text + "\n",
                f"browser_tree(mode={mode}) still shows the parent and its frame marker ({text!r})",
            )
            assert_true(
                "crashed" in text,
                f"browser_tree(mode={mode}) reports the crashed frame in place ({text!r})",
            )
        resp = b.tool("browser_click", {"target": parent, "selector": "h1"}, timeout=20)
        text = content_text(resp)
        assert_true(
            not _tool_error_text(resp)
            and re.search(r"^tree \(\d+ nodes\): browser_tree", text, re.MULTILINE)
            is not None
            and re.search(r"^  \(tab \S+ has crashed; ", text, re.MULTILINE)
            is not None,
            f"an observed mutation on the parent survives, its diffed receipt naming the crashed frame ({text!r})",
        )
        print(
            "  ✓ oopif crash: parent js/screenshot/tree/click survive a crashed frame"
        )

        resp = b.tool(
            "browser_click", {"target": parent, "selector": "#push"}, timeout=20
        )
        text = content_text(resp)
        assert_true(
            "page navigated" not in text
            and "parent-heading" not in text
            and re.search(
                r"^tree \(\d+ nodes\): browser_tree.*\n  \(tab \S+ has crashed; ",
                text,
                re.MULTILINE,
            )
            is not None,
            f"a pushState receipt is diffed, the crash under the count ({text!r})",
        )
        print("  ✓ oopif crash: a pushState receipt names the crash under its count")

        nav = b.tool(
            "browser_navigate",
            {"target": frame, "url": frame_url, "force": True},
            timeout=40,
        )
        resp = b.tool("browser_js", {"target": frame, "code": "1 + 1"}, timeout=8)
        tree = content_text(b.tool("browser_tree", {"target": parent, "mode": "ax"}))
        assert_true(
            "2" in content_text(resp)
            and "inner-button" in tree
            and "crashed" not in tree,
            f"the hinted forced navigate revives the frame in place (nav {str(nav)[:200]!r}, js {str(resp)[:200]!r}, tree {tree!r})",
        )
        print("  ✓ oopif crash: browser_navigate(frame, url, force=true) revives it")

        frame_pid = _renderer_pid_of(b, frame)
        if frame_pid is None or frame_pid == parent_pid:
            print(
                f"  - oopif crash mid-click: revived frame's renderer not pinned down ({frame_pid}), skipping"
            )
            return
        kill_box.append(frame_pid)
        resp = b.tool(
            "browser_click", {"target": parent, "selector": "#kill"}, timeout=30
        )
        text = content_text(resp)
        lines = text.splitlines()
        count_at = next(
            (i for i, ln in enumerate(lines) if ln.startswith("tree (")), None
        )
        assert_true(
            f"- {frame}  button 'inner-button'" in text
            and count_at is not None
            and re.match(r"  \(tab \S+ has crashed; ", lines[count_at + 1]) is not None,
            f"a frame crashing mid-click reads as gone nodes and a crash line under the count ({text!r})",
        )
        print("  ✓ oopif crash: a frame dying mid-click shows as gone, crash named")
    finally:
        srv.shutdown()
        a.close()
        b.b.close()


def phase_6_open_attaches_frames(kernel: Kernel) -> None:
    """An `open()` tab attaches its own cross-site iframes with no watch: the
    child is in `browser.tabs`, its console error reaches `browser_console`,
    the tree inlines it, a navigate that creates one still completes quickly,
    and closing the parent leaves no child. A `get()` or `watch()` tab on the
    same page gains none. The frames' ends, nesting, owner, crash, hold on the
    tab's receipts, refs, churn, downloads, reconnect and auth are the
    `_check_frame_*` helpers' below."""
    _check_chrome("phase 6 open attaches frames")
    import http.server
    import threading
    import urllib.request

    port_box: list[int] = []

    class _TwoSites(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/dl/"):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header(
                    "Content-Disposition",
                    f"attachment; filename={self.path.removeprefix('/dl/')}",
                )
                self.end_headers()
                self.wfile.write(b"x")
                return
            if self.path == "/hang":
                time.sleep(20)
                return
            if self.path == "/slow":
                time.sleep(1.5)
            if self.path.startswith("/auth") and not self.headers.get("Authorization"):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="r"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/auth"):
                body = "<button>authed-button</button>"
            elif self.path.startswith("/frame-acts"):
                body = _ACTS_FRAME
            elif self.path.startswith("/frame"):
                body = (
                    "<button>frame-button</button><script>console.error('frame boom');"
                    "onmessage = e => { if (e.data === 1) console.error('frame poked');"
                    " else if (e.data === 2) fetch('/hang');"
                    " else if (e.data === 3)"
                    " { const t = Date.now(); while (Date.now() - t < 6000); }"
                    " else location.href = e.data }</script>"
                )
            elif self.path.startswith("/nd-top"):
                body = (
                    "<button onclick=\"r = confirm('top?'); fetch('/slow')\">"
                    "top-confirm</button>"
                    '<button onclick="n = (window.n || 0) + 1">top-plain</button>'
                    "<button onclick=\"r = fetch('/slow')\">top-slow</button>"
                    "<button onclick=\"r = confirm('top ask?')\">top-ask</button>"
                    f'<iframe src="http://localhost:{port_box[0]}/nd-mid"></iframe>'
                )
            elif self.path.startswith("/nd-mid"):
                body = (
                    "<button onclick=\"r = confirm('mid?')\">mid-confirm</button>"
                    "<button onclick='r = 2'>mid-plain</button>"
                    f'<iframe src="http://a.localhost:{port_box[0]}/nd-leaf"></iframe>'
                )
            elif self.path.startswith("/nd-leaf"):
                body = _NESTED_LEAF
            elif self.path.split("?")[0] in _NESTS:
                src = _NESTS[self.path.split("?")[0]].format(port=port_box[0])
                body = f'<iframe width="700" height="400" src="{src}"></iframe>'
            elif self.path.startswith("/n1"):
                body = f'n1<iframe src="http://a.localhost:{port_box[0]}/n2"></iframe>'
            elif self.path.startswith("/n2"):
                body = f'n2<iframe src="http://b.localhost:{port_box[0]}/n3"></iframe>'
            elif self.path.startswith("/n3"):
                body = "n3"
            elif self.path.startswith("/plain"):
                body = "<h1>plain</h1>"
            elif self.path.startswith("/load-asks"):
                body = "<script>r = confirm('load?')</script><h1>loaded</h1>"
            else:
                body = (
                    "<h1>parent-heading</h1>"
                    "<button id=poke onclick=\"f.contentWindow.postMessage(1, '*')\">poke</button>"
                    "<button id=busy onclick=\"f.contentWindow.postMessage(3, '*')\">busy</button>"
                    '<button id=dl onclick="f.contentWindow.postMessage('
                    "'/dl' + location.pathname, '*')\">dl</button>"
                    "<script>downs = 0; onmousedown = () => { downs++ }</script>"
                    f'<iframe id=f src="http://localhost:{port_box[0]}/frame'
                    + ("-acts" if self.path.startswith("/acts") else "")
                    + '"></iframe>'
                )
                if self.path.startswith("/acts"):
                    body += "<input id=own type=file aria-label=own-upload>"
                if self.path.startswith("/acts-two"):
                    body += f'<iframe src="http://a.localhost:{port_box[0]}/frame"></iframe>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    class _Server(http.server.ThreadingHTTPServer):
        request_queue_size = (
            256  # the churn case connects faster than the default 5 accepts
        )

    srv = _Server(("127.0.0.1", 0), _TwoSites)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    port_box.append(port)
    base = f"http://127.0.0.1:{port}"
    frame_url = f"http://localhost:{port}/frame"
    h = _BridgeHarness(kernel)

    def frames_of() -> list[str]:
        """The iframe targets `browser_tabs` lists under the frame URL, after
        a 2 s window for an attach in flight, since a get()/watch() case
        asserts none arrives."""
        tabs = ""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            tabs = content_text(h.tool("browser_tabs", {}))
            time.sleep(0.2)
        return re.findall(
            r"(\d+:[0-9a-f]+)\s+iframe\s+\S+\s+" + re.escape(frame_url), tabs
        )

    try:
        resp = h.tool("browser_open", {"url": f"{base}/?{_MARKER}"})
        m = re.search(r"target: (\S+)", content_text(resp))
        assert m, f"browser_open carries no target ({content_text(resp)[:200]!r})"
        parent = m.group(1)
        kids = frames_of()
        assert_eq(
            len(kids), 1, f"the open() tab's cross-site frame is attached ({kids!r})"
        )
        console = content_text(h.tool("browser_console", {"target": kids[0]}))
        assert_true(
            "frame boom" in console, f"the frame's console error is read ({console!r})"
        )
        tree = content_text(h.tool("browser_tree", {"target": parent}))
        assert_true(
            "parent-heading" in tree and "frame-button" in tree,
            f"the parent's tree inlines the attached frame ({tree[:400]!r})",
        )
        print(
            f"  ✓ open frames: {kids[0]} attached with no watch, console and tree read"
        )

        # The old frame outlives the navigate in the back-forward cache with no
        # targetDestroyed, so the frame asserted on is the one not seen before.
        h.tool("browser_navigate", {"target": parent, "url": f"{base}/plain?{_MARKER}"})
        # Chrome's Local Network Access check reads a document that Fetch interception
        # continued as public, and gives its localhost frame an error page.
        granted = h.tool(
            "browser_grant_permissions",
            {"target": parent, "permissions": ["loopbackNetwork"]},
        )
        assert_true("granted" in content_text(granted), f"the grant holds ({granted})")
        out = h.exec(
            "import time\n"
            f"p = next(t for t in browser.tabs if t.url.startswith({base + '/plain'!r}))\n"
            "t0 = time.monotonic()\n"
            f"await p.navigate({base + '/?again&' + _MARKER!r})\n"
            "print(f\"{time.monotonic() - t0:.2f}|{await p.js('document.readyState')}\")"
        )
        took, state = out.strip().splitlines()[-1].split("|")
        fresh = set(frames_of()) - set(kids)
        assert_true(
            float(took) < 5 and state == "complete" and len(fresh) == 1,
            f"a navigate creating a frame completes ({took} s, {state!r}) and attaches it ({fresh!r})",
        )
        tree = content_text(h.tool("browser_tree", {"target": parent}))
        assert_true(
            "frame-button" in tree, f"with its page, not an error page ({tree[:400]!r})"
        )
        print(
            f"  ✓ open frames: a navigate creating a frame took {took} s, its content in the tree"
        )

        h.exec(
            f"await next(t for t in browser.tabs if t.url.startswith({base + '/?again'!r})).close()"
        )
        assert_eq(frames_of(), [], "closing the parent leaves no attached frame")
        print("  ✓ open frames: closing the parent leaves no frame")

        for how in ("get", "watch"):
            # No `&`: /json/new reads the URL from its query string.
            url = f"{base}/?{how}-{_MARKER}"
            req = urllib.request.Request(f"{_cdp()}/json/new?{url}", method="PUT")
            with urllib.request.urlopen(req, timeout=5) as r:
                tid = json.loads(r.read())["id"]
            short = f"{os.environ['REPLD_CHROME_PORT']}:{tid[:6].lower()}"
            attach = (
                f"await browser.get({short!r})"
                if how == "get"
                else f"await browser.watch({url + '*'!r})"
            )
            h.exec(f"{attach}\nNone")
            tabs = content_text(h.tool("browser_tabs", {}))
            assert_true(short in tabs, f"the {how}() tab is attached ({tabs!r})")
            assert_eq(frames_of(), [], f"a {how}() tab gains no frame")
            with urllib.request.urlopen(f"{_cdp()}/json/list", timeout=5) as r:
                listed = [t for t in json.loads(r.read()) if t.get("url") == frame_url]
            assert_true(listed != [], f"Chrome lists the {how}() tab's frame target")
            urllib.request.urlopen(
                urllib.request.Request(f"{_cdp()}/json/close/{tid}"), timeout=5
            ).close()
        print("  ✓ open frames: a get() and a watch() tab on the same page gain none")

        _check_frame_ends_silent(h, base)
        _check_frame_nested_late(h, base, port)
        _check_frame_owner_follows_tab(h, base)
        _check_frame_console_log_only(h, base)
        _check_frame_crash_log_only(h, base)
        _check_frame_never_holds_tab(h, base)
        _check_frame_ref_routing(h, base)
        _check_frame_nested_dialogs(h, base)
        _check_frame_dialog_two_sessions(kernel, h, base)
        _check_frame_dialog_other_session(kernel, h, base)
        _check_dialog_overlapping_spans(kernel, h, base)
        _check_dialog_old_after_redial(h, base)
        _check_frame_dialog_same_session(h, base)
        _check_frame_dialog_pre_armed_other(kernel, h, base)
        _check_frame_dialog_ticker(h, base)
        _check_dialog_log_cap(h, base)
        _check_dialog_own_cells(h, base)
        _check_dialog_own_ext(kernel, h, base)
        _check_dialog_alternating_calls(h, base)
        _check_dialog_parallel_pairs(h, base)
        _check_frame_ref_watched(h, base)
        _check_frame_ref_gate(h, base)
        _check_frame_ref_drag_refused(h, base)
        _check_frame_ref_touch(h, base)
        _check_frame_ref_choosers(h, base)
        _check_frame_churn(h, base, port)
        _check_frame_download_routing(kernel, h, base)
        _check_frame_watcher_leaves(kernel, h, base)
        _check_frame_auth(h, base, port)
        _check_frame_give_up_spares_redial(h, base)
        _check_redial_outlives_caller(h, base)
        _check_frame_reconnect(h, base, port)
    finally:
        h.b.close()
        srv.shutdown()


_ACTS_FRAME = """<script>downs = 0; onmousedown = () => { downs++ }</script>
<button id=b onclick="hit = 1" onmouseover="over = 1">act-button</button>
<button onclick="sure = confirm('sure?')">act-confirm</button>
<input id=t aria-label=act-field>
<select id=s aria-label=act-select><option>one<option>two</select>
<input id=u type=file aria-label=act-upload>
<div id=d role=button onmouseup="dropped = 1">act-drop</div>
<button onclick="location.href = '/frame-acts?next'">act-next</button>"""


def _open_for_frames(h: _BridgeHarness, url: str) -> str:
    """The target id of `url` opened as an `open()` tab, a marker in its URL."""
    text = content_text(h.tool("browser_open", {"url": f"{url}?{_MARKER}"}))
    m = re.search(r"target: (\S+)", text)
    assert m, f"browser_open carries no target ({text[:200]!r})"
    return m.group(1)


def _iframe_rows(h: _BridgeHarness) -> list[tuple[str, bool]]:
    """(short target id, has an owner) of each attached iframe session."""
    out = h.exec(
        "import json\n"
        "print(json.dumps([[t.target_id, t._session.owner is not None] for t in"
        " browser.tabs if t._session.target_info.get('type') == 'iframe']))"
    )
    return [(tid, owned) for tid, owned in json.loads(out.strip().splitlines()[-1])]


def _wait_iframes(h: _BridgeHarness, n: int) -> list[tuple[str, bool]]:
    """The attached iframe rows once there are `n`, or whatever there is after 5 s."""
    deadline = time.monotonic() + 5
    while len(rows := _iframe_rows(h)) != n and time.monotonic() < deadline:
        time.sleep(0.1)
    return rows


def _heard_push(h: _BridgeHarness, kind: str | None, text: str, timeout: float) -> bool:
    """Whether a `kind` push (None: any) containing `text` reaches `h` within `timeout`."""
    try:
        h.b.wait_notification(
            "notifications/claude/channel",
            kind=kind,
            where=lambda m: text in m["params"]["content"],
            timeout=timeout,
        )
    except TimeoutError:
        return False
    return True


def _get_human_tab(h: _BridgeHarness, url: str) -> str:
    """The target id of a tab opened outside repld at `url` and attached by `get()`."""
    # No `&`: /json/new reads the URL from its query string.
    req = urllib.request.Request(f"{_cdp()}/json/new?{url}?{_MARKER}", method="PUT")
    with urllib.request.urlopen(req, timeout=5) as r:
        chrome_id = json.loads(r.read())["id"]
    tid = f"{os.environ['REPLD_CHROME_PORT']}:{chrome_id[:6].lower()}"
    h.exec(f"await browser.get({tid!r}, ready='#f')\nNone")
    return tid


def _hears_errors(h: _BridgeHarness, frame: str, tag: str, timeout: float) -> bool:
    """Whether a console.error or an uncaught throw in `frame`, both naming `tag`, is pushed."""
    code = f"console.error('{tag}-err'); setTimeout(() => {{ throw new Error('{tag}-throw') }}); 1"
    h.tool("browser_js", {"target": frame, "code": code})
    return _heard_push(h, "console_error", tag, timeout)


def _check_frame_ends_silent(h: _BridgeHarness, base: str) -> None:
    """An auto-attached frame's end pushes no `tab_closed`, by its tab's close
    or by its own removal; one a watch pattern matches still pushes."""
    host = base.replace("127.0.0.1", "localhost")
    remove = "document.getElementById('f').remove(); 1"

    tid = _open_for_frames(h, f"{base}/ends")
    assert_eq(len(_wait_iframes(h, 1)), 1, "the frame is attached")
    h.exec(f"await (await browser.get({tid!r})).close()")
    assert_true(
        not _heard_push(h, "tab_closed", f"{host}/frame", 1.5),
        "tab.close() pushes no tab_closed for its frame",
    )

    tid = _open_for_frames(h, f"{base}/ends")
    assert_eq(len(_wait_iframes(h, 1)), 1, "the frame is attached")
    h.tool("browser_js", {"target": tid, "code": remove})
    assert_true(
        not _heard_push(h, "tab_closed", f"{host}/frame", 2),
        "a removed iframe pushes no tab_closed",
    )
    assert_eq(_iframe_rows(h), [], "and its session is gone")
    h.exec(f"await (await browser.get({tid!r})).close()")

    # The watch comes after the frame attached by itself, so it must also take it over.
    tid = _open_for_frames(h, f"{base}/ends")
    assert_eq(len(_wait_iframes(h, 1)), 1, "the frame is attached")
    h.tool("browser_watch", {"pattern": f"{host}/frame*"})
    h.tool("browser_js", {"target": tid, "code": remove})
    assert_true(
        _heard_push(h, "tab_closed", f"{host}/frame", 5),
        "a watched iframe's end is told to its watcher",
    )
    h.tool("browser_detach", {"pattern": f"{host}/frame*"})
    h.exec(f"await (await browser.get({tid!r})).close()")
    # `detach` leaves the pattern's owner behind, which would claim the later cases' frames.
    h.exec(
        "for _b in browser.peek()._browsers.values(): _b._session._pattern_owners.clear()"
    )
    print("  ✓ open frames: a frame's end pushes nothing unless it is watched")


def _check_frame_nested_late(h: _BridgeHarness, base: str, port: int) -> None:
    """A chain of nested frames appended after `open()` attaches whole, each
    frame once, though each child is created while its parent's attach runs.
    Needs the caller's `loopbackNetwork` grant, or Chrome blocks the third."""
    tid = _open_for_frames(h, f"{base}/plain")
    h.tool(
        "browser_js",
        {
            "target": tid,
            "code": "const f = document.createElement('iframe');"
            f"f.src = 'http://localhost:{port}/n1'; document.body.append(f); 1",
        },
    )
    time.sleep(1)
    rows = _iframe_rows(h)
    assert_eq(len(rows), 3, f"all three nested frames are attached ({rows!r})")
    assert_eq(len({t for t, _ in rows}), 3, "each of them once")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ open frames: three nested frames created later all attach")


def _check_frame_owner_follows_tab(h: _BridgeHarness, base: str) -> None:
    """`release()` clears the owner of the tab's frames, and `take()` on a
    shared tab attaches the frames it already has and claims them."""

    tid = _open_for_frames(h, f"{base}/owner")
    rows = _wait_iframes(h, 1)
    assert_eq([owned for _, owned in rows], [True], "the frame has the tab's owner")
    frame = rows[0][0]
    h.tool("browser_release", {"target": tid})
    assert_true(
        not _hears_errors(h, frame, "released", 1.5),
        "release() leaves the frame silent",
    )
    assert_eq(_iframe_rows(h), [(frame, False)], "attached and ownerless")
    h.tool("browser_take", {"target": tid})
    assert_eq(_iframe_rows(h), [(frame, True)], "take() claims the frame again")
    h.exec(f"await (await browser.get({tid!r})).close()")

    tid = _get_human_tab(h, f"{base}/shared")
    assert_eq(_iframe_rows(h), [], "a get() tab's frame is not attached")
    h.tool("browser_take", {"target": tid})
    rows = _iframe_rows(h)
    assert_eq([owned for _, owned in rows], [True], "take() attaches and claims it")
    h.tool("browser_release", {"target": tid})
    assert_eq(_iframe_rows(h), [(rows[0][0], False)], "release() lets it go, attached")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ open frames: take() and release() carry the tab's frames with them")


def _check_frame_console_log_only(h: _BridgeHarness, base: str) -> None:
    """An auto-attached frame's errors push nothing and stay in its console and
    its tab's receipt; a watched frame of a `get()` tab pushes them."""
    tid = _open_for_frames(h, f"{base}/console")
    frame = _wait_iframes(h, 1)[0][0]
    assert_true(
        not _hears_errors(h, frame, "auto", 2),
        "an auto-attached frame's errors push nothing",
    )
    console = content_text(h.tool("browser_console", {"target": frame}))
    assert_true(
        "auto-err" in console and "auto-throw" in console,
        f"browser_console still lists both ({console!r})",
    )
    receipt = content_text(
        h.tool("browser_click", {"target": tid, "selector": "#poke"})
    )
    assert_true("frame poked" in receipt, f"and the tab's receipt ({receipt!r})")
    h.exec(f"await (await browser.get({tid!r})).close()")

    tid = _get_human_tab(h, f"{base}/console")
    h.tool(
        "browser_watch", {"pattern": f"{base.replace('127.0.0.1', 'localhost')}/frame*"}
    )
    frame = _wait_iframes(h, 1)[0][0]
    assert_true(
        _hears_errors(h, frame, "watched", 5), "a watched frame's errors are pushed"
    )
    h.tool(
        "browser_detach",
        {"pattern": f"{base.replace('127.0.0.1', 'localhost')}/frame*"},
    )
    h.exec(f"await (await browser.get({tid!r})).close()")
    h.exec(
        "for _b in browser.peek()._browsers.values(): _b._session._pattern_owners.clear()"
    )
    print(
        "  ✓ open frames: an auto-attached frame's errors are log-only, a watched one's push"
    )


def _check_frame_crash_log_only(h: _BridgeHarness, base: str) -> None:
    """An auto-attached frame's renderer crash pushes nothing; the tab's next
    receipt names it. A watched frame's push is `phase_6_oopif_crash`'s."""
    tid = _open_for_frames(h, f"{base}/crash")
    frame = _wait_iframes(h, 1)[0][0]
    pid = _renderer_pid_of(h, frame)
    if pid is None or pid == _renderer_pid_of(h, tid):
        print(f"  - open frames: frame renderer not pinned down ({pid}), skipping")
        return
    os.kill(pid, signal.SIGKILL)
    assert_true(
        not _heard_push(h, "tab_crashed", "", 2),
        "an auto-attached frame's crash pushes nothing",
    )
    receipt = content_text(h.tool("browser_click", {"target": tid, "selector": "h1"}))
    assert_true(
        f"(tab {frame} has crashed; " in receipt,
        f"and its tab's receipt names it ({receipt!r})",
    )
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ open frames: an auto-attached frame's crash is log-only")


def _check_frame_never_holds_tab(h: _BridgeHarness, base: str) -> None:
    """A click on a tab returns without waiting for its auto-attached frame's
    pending fetch (else the 5 s settle timeout) or busy main thread (else until
    it is free), which the receipt and the tree name; a ref into the busy frame
    still clicks. A watched frame's fetch is waited for."""

    def click(selector: str) -> tuple[float, str]:
        t0 = time.monotonic()
        resp = h.tool("browser_click", {"target": tid, "selector": selector})
        return time.monotonic() - t0, content_text(resp)

    tid = _open_for_frames(h, f"{base}/busy")
    frame = _wait_iframes(h, 1)[0][0]
    unread = f"(frame {frame} did not answer in "
    took, receipt = click("#busy")
    assert_true(
        took < 3 and unread in receipt and "changes: none" in receipt,
        f"a click that makes its frame busy for 6 s returns first ({took:.2f} s, {receipt!r})",
    )
    tree = content_text(h.tool("browser_tree", {"target": tid}))
    assert_true(
        "parent-heading" in tree and unread in tree,
        f"browser_tree names the frame it could not read ({tree!r})",
    )
    tree = content_text(h.tool("browser_tree", {"target": frame}))
    assert_true("frame-button" in tree, f"the frame's own waits for it ({tree!r})")
    tree = content_text(h.tool("browser_tree", {"target": tid}))
    assert_true(
        "frame-button" in tree and unread not in tree,
        f"and the tab's reads it once it answers ({tree!r})",
    )

    tree = content_text(h.tool("browser_tree", {"target": frame}))
    m = re.search(r'button "frame-button".*?\[ref=(\w+)\]', tree)
    assert m, f"the frame's tree gives its button a ref ({tree!r})"
    _, receipt = click("#busy")
    assert_true(unread in receipt, f"the frame is busy again ({receipt!r})")
    hit = content_text(
        h.tool("browser_click", {"target": frame, "selector": f"aria-ref={m.group(1)}"})
    )
    assert_true(
        hit.startswith("clicked"),
        f"a ref from before still clicks in the busy frame ({hit!r})",
    )

    poll = "f.contentWindow.postMessage(2, '*'); 1"
    h.tool("browser_js", {"target": tid, "code": poll})
    time.sleep(0.3)
    fast, _ = click("h1")
    host = base.replace("127.0.0.1", "localhost")
    h.tool("browser_watch", {"pattern": f"{host}/frame*"})
    slow, _ = click("h1")
    assert_true(
        fast < 3 and slow > 5,
        f"a pending fetch holds no click until its frame is watched ({fast:.2f} s, {slow:.2f} s)",
    )
    h.tool("browser_detach", {"pattern": f"{host}/frame*"})
    h.exec(f"await (await browser.get({tid!r})).close()")
    h.exec(
        "for _b in browser.peek()._browsers.values(): _b._session._pattern_owners.clear()"
    )
    print(
        f"  ✓ open frames: a click waits for no busy ({took:.2f} s) or polling ({fast:.2f} s) frame"
    )


def _act_refs(h: _BridgeHarness, tid: str) -> dict[str, str]:
    """Selector by accessible name for each ref in `tid`'s composed tree."""
    tree = content_text(h.tool("browser_tree", {"target": tid}))
    return {
        name: f"aria-ref={ref}"
        for name, ref in re.findall(r'"([^"\n]+)"[^\n]*?\[ref=(\w+)\]', tree)
    }


def _check_frame_ref_routing(h: _BridgeHarness, base: str) -> None:
    """An action on the tab with a ref out of its frame's inlined tree lands in
    the frame, dialog and file chooser included; the tab's own refs resolve as
    ever. A drag between frames is refused unpressed, and a ref whose document
    is gone says to take a fresh snapshot, never clicking what replaced it."""
    tid = _open_for_frames(h, f"{base}/acts")
    frame = _wait_iframes(h, 1)[0][0]
    refs = _act_refs(h, tid)
    assert_true(
        {"poke", "act-button", "act-next"} <= refs.keys(),
        f"the tab's tree gives refs of both documents ({refs!r})",
    )

    def act(name: str, **args: object) -> str:
        return content_text(h.tool(name, {"target": tid, **args}))

    def in_frame(code: str) -> str:
        return content_text(h.tool("browser_js", {"target": frame, "code": code}))

    act("browser_hover", selector=refs["act-button"])
    act("browser_click", selector=refs["act-button"])
    act("browser_type", selector=refs["act-field"], text="typed")
    act("browser_select", selector=refs["act-select"], option="two")
    h.exec(f"await (await browser.get({tid!r})).wait_for({refs['act-button']!r})")
    act("browser_drag", **{"from": refs["act-button"], "to": refs["act-drop"]})
    state = in_frame("[over, hit, t.value, s.value, dropped].join()")
    assert_true(
        "1,1,typed,two,1" in state,
        f"hover, click, type, select and drag landed in the frame ({state!r})",
    )
    own = act("browser_click", selector=refs["poke"])
    assert_true(own.startswith("clicked"), f"the tab's own ref clicks ({own!r})")
    print("  ✓ frame refs: hover, click, type, select, wait_for, drag reach the frame")

    t0 = time.monotonic()
    rejected = act("browser_click", selector=refs["act-confirm"])
    took = time.monotonic() - t0
    assert_true(
        "auto-rejected" in rejected and took < 5,
        f"the frame's confirm() is reported, not waited on ({took:.1f} s, {rejected!r})",
    )
    act("browser_dismiss_dialog", accept=True)
    act("browser_click", selector=refs["act-confirm"])
    assert_true("true" in in_frame("sure"), "a pre-arm on the tab accepts it")
    act("browser_dismiss_dialog", accept=True)
    own = h.tool("browser_click", {"target": frame, "selector": refs["act-confirm"]})
    assert_true(
        "sure?" in content_text(own).split("tree (")[0].partition("\n")[2],
        f"a click on the frame's own target reports its dialog ({content_text(own)!r})",
    )
    act("browser_click", selector=refs["act-upload"])
    act("browser_set_files", paths=[__file__])
    assert_true(
        "browser.py" in in_frame("u.files[0].name"),
        "set_files on the tab answers the frame's chooser",
    )
    print("  ✓ frame refs: a frame's dialog and file chooser are answered on the tab")

    downs = "browser_js", {"target": tid, "code": "downs"}
    before = content_text(h.tool(*downs)), in_frame("downs")
    for source, to in (("poke", "act-drop"), ("act-button", "poke")):
        text = act("browser_drag", **{"from": refs[source], "to": refs[to]})
        assert_true("cannot drag between frames" in text, f"refused ({text!r})")
    assert_eq(
        (content_text(h.tool(*downs)), in_frame("downs")), before, "with no press"
    )

    h.exec(
        f"_f = (await browser.get({frame!r}))._session\n"
        "await _f.browser_session.reattach_session(_f)"
    )
    refs = _act_refs(h, tid)
    again = act("browser_click", selector=refs["act-button"])
    assert_true(
        again.startswith("clicked"),
        f"a re-snapshotted ref clicks after the frame reattached ({again!r})",
    )

    act("browser_click", selector=refs["act-next"])
    deadline = time.monotonic() + 5
    while "next" not in in_frame("location.search") and time.monotonic() < deadline:
        time.sleep(0.1)
    fresh = _act_refs(h, tid)
    assert_true("act-button" in fresh, f"the new document is snapshotted ({fresh!r})")
    stale = act("browser_click", selector=refs["act-button"])
    assert_true(
        "take a fresh snapshot" in stale and "undefined" in in_frame("typeof hit"),
        f"a ref of the frame's last document clicks nothing in the new ({stale!r})",
    )
    act("browser_js", code="f.remove(); 1")
    gone = act("browser_click", selector=fresh["act-button"])
    assert_true("take a fresh snapshot" in gone, f"nor one of a gone frame ({gone!r})")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ frame refs: a drag between frames and a dead ref are refused")


# Page path to the frame it holds: `/deep0` puts the leaf three sites deep,
# `/so-top` puts it in a same-origin frame of an out-of-process one.
_NESTS = {
    "/deep0": "http://localhost:{port}/deep1",
    "/deep1": "http://a.localhost:{port}/deep2",
    "/deep2": "http://b.localhost:{port}/nd-leaf",
    "/so-top": "http://localhost:{port}/so-mid",
    "/so-mid": "/nd-leaf",
}

_NESTED_LEAF = """<button onclick="r = confirm('leaf?')">leaf-confirm</button>
<button onclick="r = prompt('leaf name?')">leaf-prompt</button>
<button onclick="alert('leaf alert'); r = 1">leaf-alert</button>
<button onclick="onbeforeunload = e => { e.preventDefault(); e.returnValue = 1 };
 location.href = '/nd-leaf?next'">leaf-unload</button>"""


def _open_nested(
    h: _BridgeHarness,
    base: str,
    top: str = "nd-top",
    wanted: tuple[str, ...] = ("nd-mid", "nd-leaf"),
) -> tuple[str, ...]:
    """Target ids of an `open()` tab on the page `top`, then of each frame in
    `wanted`: every one out of process and attached. Granted
    `loopbackNetwork` first, or Chrome blocks the localhost frames."""
    tid = _open_for_frames(h, f"{base}/plain")
    h.tool(
        "browser_grant_permissions", {"target": tid, "permissions": ["loopbackNetwork"]}
    )
    h.tool("browser_navigate", {"target": tid, "url": f"{base}/{top}?{_MARKER}"})
    code = (
        "import json\n"
        "print(json.dumps({t.url.split('?')[0].rsplit('/', 1)[-1]: t.target_id"
        " for t in browser.tabs if t._session.target_info.get('type') == 'iframe'}))"
    )
    frames: dict[str, str] = {}
    deadline = time.monotonic() + 5
    while set(wanted) - frames.keys() and time.monotonic() < deadline:
        frames = json.loads(h.exec(code).strip().splitlines()[-1])
        time.sleep(0.1)
    assert_true(set(wanted) <= frames.keys(), f"{wanted} are attached ({frames!r})")
    return tid, *(frames[name] for name in wanted)


def _check_frame_nested_dialogs(h: _BridgeHarness, base: str) -> None:
    """A click on the own target of a frame nested inside an attached
    cross-site frame has its dialogs answered inside the action, as a
    one-level frame's are: confirm() and prompt() reported at once,
    alert() and beforeunload accepted and carried by the receipt. The same
    three frames deep, and in a same-origin frame of an out-of-process one,
    where the out-of-process frame is the target."""
    for top, wanted in (
        ("nd-top", ("nd-mid", "nd-leaf")),
        ("deep0", ("deep1", "deep2", "nd-leaf")),
        ("so-top", ("so-mid",)),
    ):
        tid, *_, leaf = _open_nested(h, base, top, wanted)
        _check_leaf_dialogs(h, leaf, top)
        h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ frame dialogs: a frame two and three sites deep, and a same-origin")
    print("    one inside a cross-site one, have their four dialogs answered")


def _check_leaf_dialogs(h: _BridgeHarness, leaf: str, where: str) -> None:
    """Each dialog of `_NESTED_LEAF`, clicked on the target `leaf`, is reported
    under a second."""
    for label, expect in (
        ("leaf-confirm", "confirm() dialog 'leaf?' was auto-rejected"),
        ("leaf-prompt", "prompt() dialog 'leaf name?' was auto-rejected"),
        ("leaf-alert", "dialog: alert 'leaf alert' → accepted (auto)"),
        ("leaf-unload", "dialog: beforeunload '' → accepted (auto)"),
    ):
        t0 = time.monotonic()
        text = content_text(
            h.tool("browser_click", {"target": leaf, "selector": f"text={label}"})
        )
        took = time.monotonic() - t0
        assert_true(
            expect in text and took < 1,
            f"{where} {label} answered in the click ({took:.1f} s, {text[:300]!r})",
        )


def _check_frame_dialog_two_sessions(
    kernel: Kernel, h: _BridgeHarness, base: str
) -> None:
    """Two sessions each acting with a dialog, one on the page and one in its
    frame while the first's receipt still settles: each receipt carries its
    own rejected dialog, which a second actor's observation used to wipe."""
    other = _BridgeHarness(kernel)
    tid, mid, _ = _open_nested(h, base)
    out: dict[str, str] = {}

    def on_page() -> None:
        h.tool("browser_dismiss_dialog", {"target": tid, "accept": False})
        out["page"] = content_text(
            h.tool("browser_click", {"target": tid, "selector": "text=top-confirm"})
        )

    def in_frame() -> None:
        # Once the page's confirm is answered, while its click waits on `/slow`.
        deadline = time.monotonic() + 10
        while _js_value(other, tid, "typeof r") != "boolean":
            assert_true(time.monotonic() < deadline, "the page's confirm opened")
            time.sleep(0.05)
        other.tool("browser_dismiss_dialog", {"target": tid, "accept": False})
        out["frame"] = content_text(
            other.tool("browser_click", {"target": mid, "selector": "text=mid-confirm"})
        )

    threads = [threading.Thread(target=on_page), threading.Thread(target=in_frame)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for who, message in (("page", "top?"), ("frame", "mid?")):
        assert_true(
            f"dialog: confirm '{message}' → rejected (pre-armed)" in out.get(who, ""),
            f"the {who} actor's receipt carries its dialog ({out.get(who, '')[:400]!r})",
        )
    other.b.close()
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ frame dialogs: two sessions' receipts each carry their own dialog")


def _check_frame_dialog_other_session(
    kernel: Kernel, h: _BridgeHarness, base: str
) -> None:
    """A plain click on the page whose receipt still settles is not failed by,
    and does not report, the `confirm()` another session's click in the frame
    had rejected meanwhile, whether or not that session clicks again. The
    other session's own call names it."""
    other = _BridgeHarness(kernel)
    tid, mid, _ = _open_nested(h, base)
    out: list[dict] = []
    slow = {"target": tid, "selector": "text=top-slow"}
    for again in (False, True):
        _js_value(h, tid, "delete window.r")
        out.clear()
        page = threading.Thread(
            target=lambda: out.append(h.tool("browser_click", slow))
        )
        page.start()
        deadline = time.monotonic() + 10
        while _js_value(other, tid, "typeof r") == "undefined":
            assert_true(time.monotonic() < deadline, "the page's click landed")
            time.sleep(0.05)
        theirs = content_text(
            other.tool("browser_click", {"target": mid, "selector": "text=mid-confirm"})
        )
        if again:
            other.tool("browser_click", {"target": mid, "selector": "text=mid-plain"})
        assert_true(page.is_alive(), "the page's receipt was still settling")
        page.join()
        assert_true(
            "confirm() dialog 'mid?' was auto-rejected" in theirs,
            f"the frame actor's call names its dialog ({theirs[:300]!r})",
        )
        text = content_text(out[0])
        assert_true(
            text.startswith("clicked") and "mid?" not in text,
            f"the page actor's click is clean, {again=} ({text[:300]!r})",
        )
    other.b.close()
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ frame dialogs: another session's rejected confirm fails no plain click")


def _check_dialog_overlapping_spans(
    kernel: Kernel, h: _BridgeHarness, base: str
) -> None:
    """A `confirm()` one session's control opens while a later `invoke` of
    another session is in flight on the same tab still fails the first call:
    a dialog two sessions could have opened is read by both."""
    other = _BridgeHarness(kernel)
    tid = _open_for_frames(h, f"{base}/plain")
    controls = """held = 0; asked = 0; sleep = ms => new Promise(r => setTimeout(r, ms));
window.controls = { describeAll: () => ({}), invoke: async (c, action) => {
  if (action === 'hold') { held = 1; await sleep(500); return { ok: 1 } }
  asked = 1; while (!held) await sleep(20);
  return { ok: confirm('ask?') } } }; 1"""
    h.tool("browser_js", {"target": tid, "code": controls})
    out: list[dict] = []
    ask = {"target": tid, "control": "c", "action": "ask"}
    asker = threading.Thread(target=lambda: out.append(h.tool("browser_invoke", ask)))
    asker.start()
    deadline = time.monotonic() + 10
    while _js_value(other, tid, "asked") != 1:
        assert_true(time.monotonic() < deadline, "the first invoke is in flight")
        time.sleep(0.05)
    other.tool("browser_invoke", ask | {"action": "hold"})
    asker.join()
    text = content_text(out[0])
    assert_true(
        "confirm() dialog 'ask?' was auto-rejected" in text,
        f"the asking call raises under another session's span ({text[:300]!r})",
    )
    other.b.close()
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: one opened under two sessions' overlapping spans still raises")


def _check_dialog_old_after_redial(h: _BridgeHarness, base: str) -> None:
    """A redial that has the tab out of `_sessions` while a click takes its
    snapshot does not make the click report a dialog an earlier one had."""
    tid = _open_for_frames(h, f"{base}/nd-top")
    old = h.tool("browser_click", {"target": tid, "selector": "text=top-confirm"})
    assert_true("'top?' was auto-rejected" in content_text(old), "an old dialog")
    h.exec(f"""import asyncio
from repld.browser import observe as _o
_s = (await browser.get({tid!r}))._session; _bs = _s.browser_session
_page_of = _o._page_of
async def _redialing(tab):
    _o._page_of = _page_of
    page = await _page_of(tab)
    _bs._ws.transport.abort()
    while _bs._is_connected(): await asyncio.sleep(0)
    globals()['_redial'] = asyncio.create_task(_bs._reconnect())
    while _bs.find_by_target_id(_s.chrome_target_id): await asyncio.sleep(0)
    return page
_o._page_of = _redialing
None""")
    text = content_text(
        h.tool("browser_click", {"target": tid, "selector": "text=top-plain"})
    )
    ran = h.exec("await _redial\nprint(_o._page_of is _page_of)").strip()
    assert_eq(ran, "True", "the click ran into the redial")
    assert_true(
        text.startswith("clicked") and "'top?'" not in text,
        f"a click across a redial reports no old dialog ({text[:300]!r})",
    )
    assert_eq(_js_value(h, tid, "n"), 1, "and landed once")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: a click across a redial does not fail on an old dialog")


def _check_frame_dialog_same_session(h: _BridgeHarness, base: str) -> None:
    """A plain click whose receipt still settles is not failed by, and does
    not report, the `confirm()` a second call of the same session rejected
    meanwhile: a parallel tool call in the frame or on the page (with and
    without a plain click after it), a cell's click and a `defer()` task's.
    The second call names its own dialog."""
    tid, mid, _ = _open_nested(h, base)
    get = "_t = await browser.get({tab!r})\n"
    cell = (
        get + "try: await _t.click('text={confirm}')\n"
        "except Exception as e: print(e)\nawait _t.click('text={plain}')"
    )
    deferred = (
        get + "async def _b():\n"
        "    try: await _t.click('text={confirm}')\n"
        "    except Exception as e: globals()['_said'] = str(e)\n"
        "    await _t.click('text={plain}')\n"
        "_said = None\ndefer(_b(), 'same-session-confirm')"
    )

    def by_tool(tab: str, confirm: str, plain: str | None) -> str:
        said = content_text(
            h.tool("browser_click", {"target": tab, "selector": f"text={confirm}"})
        )
        # On the page the second call's receipt waits out the first's fetch too.
        assert_true(page.is_alive(), "the slow click still settles past the dialog")
        if plain is not None:
            h.tool("browser_click", {"target": tab, "selector": f"text={plain}"})
        return said

    def by_cell(tab: str, confirm: str, plain: str | None) -> str:
        return h.exec(cell.format(tab=tab, confirm=confirm, plain=plain))

    def by_defer(tab: str, confirm: str, plain: str | None) -> str:
        h.exec(deferred.format(tab=tab, confirm=confirm, plain=plain))
        deadline = time.monotonic() + 10
        while (said := h.exec("print(_said)").strip()) == "None":
            assert_true(time.monotonic() < deadline, "the deferred click ended")
            time.sleep(0.1)
        return said

    slow = {"target": tid, "selector": "text=top-slow"}
    for how, act, tab, confirm, plain, message in (
        ("a tool call in the frame", by_tool, mid, "mid-confirm", None, "mid?"),
        ("a tool call in the frame", by_tool, mid, "mid-confirm", "mid-plain", "mid?"),
        ("a tool call on the page", by_tool, tid, "top-ask", "top-plain", "top ask?"),
        ("a cell on the page", by_cell, tid, "top-ask", "top-plain", "top ask?"),
        (
            "a defer() task on the page",
            by_defer,
            tid,
            "top-ask",
            "top-plain",
            "top ask?",
        ),
    ):
        _js_value(h, tid, "delete window.r")
        out: list[dict] = []
        page = threading.Thread(
            target=lambda out=out: out.append(h.tool("browser_click", slow))
        )
        page.start()
        deadline = time.monotonic() + 10
        while _js_value(h, tid, "typeof r") == "undefined":
            assert_true(time.monotonic() < deadline, "the slow click landed")
            time.sleep(0.05)
        said = act(tab, confirm, plain)
        page.join()
        assert_true(
            f"confirm() dialog '{message}' was auto-rejected" in said,
            f"{how}: the second call names its dialog ({said[:300]!r})",
        )
        text = content_text(out[0])
        assert_true(
            text.startswith("clicked") and message not in text,
            f"{how}, {plain=}: the slow click is clean ({text[:300]!r})",
        )
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: a session's second call fails none of its first's clicks")


def _check_frame_dialog_pre_armed_other(
    kernel: Kernel, h: _BridgeHarness, base: str
) -> None:
    """The page's pre-arm answers another session's `confirm()` in the frame
    while the arming session's click settles: the confirm is accepted, and
    its receipt is the frame actor's alone."""
    other = _BridgeHarness(kernel)
    tid, mid, _ = _open_nested(h, base)
    out: list[dict] = []
    h.tool("browser_dismiss_dialog", {"target": tid, "accept": True})
    slow = {"target": tid, "selector": "text=top-slow"}
    page = threading.Thread(target=lambda: out.append(h.tool("browser_click", slow)))
    page.start()
    deadline = time.monotonic() + 10
    while _js_value(other, tid, "typeof r") == "undefined":
        assert_true(time.monotonic() < deadline, "the page's click landed")
        time.sleep(0.05)
    theirs = content_text(
        other.tool("browser_click", {"target": mid, "selector": "text=mid-confirm"})
    )
    assert_true(page.is_alive(), "the page's receipt was still settling")
    page.join()
    assert_eq(_js_value(other, mid, "r"), True, "the pre-armed confirm returned true")
    assert_true(
        "dialog: confirm 'mid?' → accepted (pre-armed)" in theirs,
        f"the frame actor's receipt names it ({theirs[:400]!r})",
    )
    text = content_text(out[0])
    assert_true(
        text.startswith("clicked") and "mid?" not in text,
        f"the arming session's receipt does not ({text[:400]!r})",
    )
    other.b.close()
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: a pre-arm another session's confirm used is in its receipt")


def _check_frame_dialog_ticker(h: _BridgeHarness, base: str) -> None:
    """A `confirm()` an `@every` ticker's click rejects in the frame, while a
    tool click on the page settles, fails that click: a dialog with no caller
    is every reader's."""
    tid, mid, _ = _open_nested(h, base)
    out: list[dict] = []
    slow = {"target": tid, "selector": "text=top-slow"}
    page = threading.Thread(target=lambda: out.append(h.tool("browser_click", slow)))
    page.start()
    deadline = time.monotonic() + 10
    while _js_value(h, tid, "typeof r") == "undefined":
        assert_true(time.monotonic() < deadline, "the page's click landed")
        time.sleep(0.05)
    h.exec(
        f"_ft = await browser.get({mid!r})\n"
        "@every(3600)\nasync def _confirm_tick():\n"
        "    await _ft.click('text=mid-confirm')"
    )
    page.join()
    h.exec("_confirm_tick.cancel()")
    text = content_text(out[0])
    assert_true(
        "confirm() dialog 'mid?' was auto-rejected" in text,
        f"the tool click names the ticker's dialog ({text[:300]!r})",
    )
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: a ticker's rejected confirm fails a settling click")


def _check_dialog_log_cap(h: _BridgeHarness, base: str) -> None:
    """A click whose `confirm()` is followed by 499 or by 600 alerts still
    raises on it, the log keeping a rejected entry over an accepted alert,
    and 2,400 alerts across four clicks leave the log at its bound."""
    tid = _open_for_frames(h, f"{base}/plain")
    many = (
        "b = document.createElement('button'); b.textContent = 'many';"
        " b.onclick = () => { r = confirm('first?'); for (let i = 0; i < n; i++) alert(i) };"
        " document.body.append(b); 1"
    )
    h.tool("browser_js", {"target": tid, "code": many})
    for n in (499, 600):
        _js_value(h, tid, f"n = {n}")
        text = content_text(
            h.tool(
                "browser_click", {"target": tid, "selector": "text=many"}, timeout=60
            )
        )
        assert_true(
            "confirm() dialog 'first?' was auto-rejected" in text,
            f"a confirm then {n} alerts raises ({text[:300]!r})",
        )
    _js_value(h, tid, "n = 600")
    for _ in range(2):
        h.tool("browser_click", {"target": tid, "selector": "text=many"}, timeout=60)
    kept = h.exec(f"print(len((await browser.get({tid!r}))._session._dialog_log))")
    assert_eq(kept.strip(), "500", "the log holds its bound")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print(
        "  ✓ dialogs: a confirm before 499 or 600 alerts raises; the log stays bounded"
    )


def _open_askers(h: _BridgeHarness, base: str) -> str:
    """An `open()` tab on a page of three buttons: `ask-one` and `ask-two`
    open the confirms `one?` and `two?`, `ask-none` opens nothing."""
    tid = _open_for_frames(h, f"{base}/plain")
    add = """for (const [name, act] of [['ask-one', () => confirm('one?')],
  ['ask-two', () => confirm('two?')], ['ask-none', () => 0]]) {
  const b = document.createElement('button');
  b.textContent = name; b.onclick = act; document.body.append(b) } 1"""
    h.tool("browser_js", {"target": tid, "code": add})
    return tid


def _names_only(text: str, message: str) -> bool:
    """Whether `text` reports `message`'s rejected confirm and no other's."""
    named = re.findall(r"confirm\(\) dialog '([^']*)' was auto-rejected", text)
    return set(named) == {message}


def _check_dialog_own_cells(h: _BridgeHarness, base: str) -> None:
    """A cell's own rejected `confirm()` raises in the cell naming it, however
    the click is awaited: directly, in a task, in a `gather`, from a worker
    thread, or as a navigate. A click after the one that raised is clean."""
    tid = _open_askers(h, base)
    prelude = f"""import asyncio, json
_t = await browser.get({tid!r})
_loop = asyncio.get_running_loop()
def _click(name): return _t.click('text=' + name)
def _wrapped(): return asyncio.run_coroutine_threadsafe(_click('ask-one'), _loop).result(20)
async def _said(*aws):
    got = await asyncio.gather(*aws, return_exceptions=True)
    return [str(x) if isinstance(x, Exception) else 'clean' for x in got]
"""
    forms = {
        "a direct click, then a plain one": (
            "await _said(_click('ask-one')) + await _said(_click('ask-none'))",
            ("one?", None),
        ),
        "create_task": (
            "await _said(asyncio.create_task(_click('ask-one')))",
            ("one?",),
        ),
        "gather of two confirms": (
            "await _said(_click('ask-one'), _click('ask-two'))",
            ("one?", "two?"),
        ),
        "gather of a confirm and a plain click": (
            "await _said(_click('ask-one'), _click('ask-none'))",
            ("one?", None),
        ),
        "to_thread": ("await _said(asyncio.to_thread(_wrapped))", ("one?",)),
        "run_in_executor": (
            "await _said(_loop.run_in_executor(None, _wrapped))",
            ("one?",),
        ),
        "navigate": (
            f"await _said(_t.navigate({f'{base}/load-asks?{_MARKER}'!r}))",
            ("load?",),
        ),
    }
    for form, (code, wanted) in forms.items():
        for _ in range(1 if form == "navigate" else 2):
            out = h.exec(f"{prelude}print(json.dumps({code}))")
            got = json.loads(out.strip().splitlines()[-1])
            assert_eq(len(got), len(wanted), f"{form}: every click ended")
            for text, message in zip(got, wanted, strict=True):
                assert_true(
                    text == "clean" if message is None else _names_only(text, message),
                    f"{form}: {message=} is what the click says ({text[:300]!r})",
                )
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: a cell's own confirm raises in every form it awaits a click in")


_ASK_GIST = '''"""Clicks for the smoketest's dialog cases."""
import asyncio
import repld

_LOOP = asyncio.get_running_loop()


async def _tool_smoke_ask(target: str, selector: str) -> str:
    """Click `selector` in `target`."""
    await (await repld.browser.get(target)).click(selector)
    return "clean"


def _tool_smoke_ask_sync(target: str, selector: str) -> str:
    """Click `selector` in `target` from a sync handler."""
    click = _tool_smoke_ask(target, selector)
    return asyncio.run_coroutine_threadsafe(click, _LOOP).result(20)
'''


def _check_dialog_own_ext(kernel: Kernel, h: _BridgeHarness, base: str) -> None:
    """An async and a sync gist tool whose click has a `confirm()` rejected
    each raise naming it and return clean from a plain click after it, and
    `repld exec` exits 1 naming its cell's."""
    tid = _open_askers(h, base)
    gist = kernel.cwd / "gists" / "smoke_ask.py"
    gist.parent.mkdir(exist_ok=True)
    gist.write_text(_ASK_GIST)
    # Imported on the loop, which the gist reads at import.
    h.exec("import smoke_ask")
    try:
        for tool in ("smoke_ask", "smoke_ask_sync"):
            for _ in range(2):
                asked = h.tool(tool, {"target": tid, "selector": "text=ask-one"})
                assert_true(
                    _names_only(_tool_error_text(asked), "one?"),
                    f"{tool} raises naming its dialog ({str(asked)[:300]!r})",
                )
                plain = h.tool(tool, {"target": tid, "selector": "text=ask-none"})
                assert_eq(content_text(plain), "clean", f"{tool}'s plain click")
    finally:
        gist.unlink()
    code = f"await (await browser.get({tid!r})).click('text=ask-one')"
    for _ in range(2):
        ran = subprocess.run(
            ["uv", "run", "--project", str(REPO), "repld", "exec", code],
            cwd=kernel.cwd,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        said = ran.stdout + ran.stderr
        assert_eq(ran.returncode, 1, f"`repld exec` fails ({said[-300:]!r})")
        assert_true(
            _names_only(said, "one?"), f"and names its dialog ({said[-300:]!r})"
        )
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: a gist tool's and a CLI cell's own confirm raise naming it")


def _check_dialog_alternating_calls(h: _BridgeHarness, base: str) -> None:
    """A ticker's and a cell's rejected confirms, alternating after a tool
    call's on one tab, are logged under no call and under that cell's id:
    never under an earlier call's token."""
    tid = _open_askers(h, base)
    h.exec(f"""_at = await browser.get({tid!r})
_go = False; _ticked = []
@every(0.05)
async def _ask_tick():
    global _go
    if not _go: return
    _go = False
    try: await _at.click('text=ask-two')
    except Exception as e: _ticked.append(str(e))
    else: _ticked.append('clean')
None""")
    last = "_d = _at._session._dialog_log[-1]\n"
    for i in range(6):
        asked = h.tool("browser_click", {"target": tid, "selector": "text=ask-one"})
        assert_true(
            _names_only(_tool_error_text(asked), "one?"),
            f"round {i}: the tool call names its dialog ({str(asked)[:300]!r})",
        )
        if i % 2:
            out = h.exec(
                "import asyncio\n_ticked.clear(); _go = True\n"
                "async with asyncio.timeout(10):\n"
                "    while not _ticked: await asyncio.sleep(0.02)\n"
                f"{last}print(_d['message'], _d['call'], _ticked[0])"
            )
            assert_true(
                out.startswith("two? None ") and _names_only(out, "two?"),
                f"round {i}: the ticker's entry has no call ({out[:300]!r})",
            )
        else:
            out = h.exec(
                "from repld import tasks\n"
                "try: await _at.click('text=ask-two')\n"
                "except Exception as e: _said = str(e)\n"
                "else: _said = 'clean'\n"
                f"{last}print(_d['message'], _d['call'] == tasks.current_task_id(), _said)"
            )
            assert_true(
                out.startswith("two? True ") and _names_only(out, "two?"),
                f"round {i}: the cell's entry has its id ({out[:300]!r})",
            )
    h.exec("_ask_tick.cancel()")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: alternating ticker and cell confirms keep their own calls")


def _check_dialog_parallel_pairs(h: _BridgeHarness, base: str) -> None:
    """Two parallel tool calls of one session, each opening its own confirm,
    on one page and on a page and its frame: each names its own and never
    the other's, whichever starts first by up to 0.2 s."""
    page = _open_askers(h, base)
    top, mid, _ = _open_nested(h, base)
    for where, first, second in (
        ("one page", (page, "ask-one", "one?"), (page, "ask-two", "two?")),
        ("page and frame", (top, "top-confirm", "top?"), (mid, "mid-confirm", "mid?")),
    ):
        for i in range(5):
            said: dict[str, str] = {}

            def ask(tab: str, name: str, message: str, said=said) -> None:
                click = {"target": tab, "selector": f"text={name}"}
                said[message] = _tool_error_text(h.tool("browser_click", click))

            threads = [threading.Thread(target=ask, args=a) for a in (first, second)]
            threads[0].start()
            time.sleep(i * 0.05)
            threads[1].start()
            for t in threads:
                t.join()
            for message in (first[2], second[2]):
                text = said.get(message, "")
                assert_true(
                    _names_only(text, message),
                    f"{where}, pair {i}: {message} is all its call names ({text[:300]!r})",
                )
    for tid in (page, top):
        h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ dialogs: parallel calls' confirms each named by their own call only")


def _check_frame_ref_watched(h: _BridgeHarness, base: str) -> None:
    """A watched frame's ref works on its `get()` tab too, where a dialog the
    click opens is the agent's although the tab is shared."""
    pattern = f"{base.replace('127.0.0.1', 'localhost')}/frame*"
    tid = _get_human_tab(h, f"{base}/acts")
    h.tool("browser_watch", {"pattern": pattern})
    frame = _wait_iframes(h, 1)[0][0]
    refs = _act_refs(h, tid)
    click = {"target": tid, "selector": refs["act-button"]}
    h.tool("browser_click", click)
    hit = content_text(h.tool("browser_js", {"target": frame, "code": "hit"}))
    assert_true("1" in hit, f"the click on the tab lands in the frame ({hit!r})")
    t0 = time.monotonic()
    text = content_text(
        h.tool("browser_click", click | {"selector": refs["act-confirm"]})
    )
    assert_true(
        "auto-rejected" in text and time.monotonic() - t0 < 10,
        f"and its confirm() is reported at once ({text!r})",
    )
    h.tool("browser_detach", {"pattern": pattern})
    h.exec(f"await (await browser.get({tid!r})).close()")
    h.exec(
        "for _b in browser.peek()._browsers.values(): _b._session._pattern_owners.clear()"
    )
    print("  ✓ frame refs: a watched frame's ref works on its shared tab")


def _js_value(h: _BridgeHarness, tid: str, code: str) -> object:
    """What `code` evaluates to in the target `tid`, through `browser_js`."""
    return json.loads(
        content_text(h.tool("browser_js", {"target": tid, "code": code}))
    )["result"]


def _check_frame_ref_gate(h: _BridgeHarness, base: str) -> None:
    """A click planned on a pinned tab with its frame's ref asks on the tab's
    pill, not in the frame: declined it raises with no click delivered,
    accepted it clicks once."""
    tid = _open_for_frames(h, f"{base}/acts")
    frame = _wait_iframes(h, 1)[0][0]
    ref = _act_refs(h, tid)["act-button"]
    _js_value(h, frame, "clicks = 0; b.addEventListener('click', () => clicks++); 1")
    prompt = (
        "(a => a && a.style.display === 'block' ?"
        " document.getElementById('__repld_gate_prompt').textContent : '')"
        "(document.getElementById('__repld_gate_area'))"
    )
    h.exec(f"t = await browser.get({tid!r})\nawait t.pin('frame gate')")
    for answer, outcome, clicks in (
        (False, "ActionDeclined", 0),
        (True, "clicked:", 1),
    ):
        out = h.exec(
            "import asyncio, json\n"
            "import repld.gates as _g\n"
            "_ids = []\n"
            f"_act = await t.plan_click({ref!r})\n"
            "_task = asyncio.ensure_future(_act.gate(on_open=_ids.append))\n"
            "_shown = ''\n"
            "for _ in range(100):\n"
            f"    _shown = await t.js({prompt!r})\n"
            "    if _ids and _shown: break\n"
            "    await asyncio.sleep(0.05)\n"
            f"_in_frame = await _act.tab.js(\"!!document.getElementById('__repld_gate_prompt')\")\n"
            "_before = await _act.tab.js('clicks')\n"
            f"_g.resolve_gate(_ids[0], {answer})\n"
            "try: _res = str(await _task)\n"
            "except Exception as _e: _res = type(_e).__name__\n"
            "print('GATE', json.dumps([_act.tab.target_id, _shown, _in_frame, _before, _res]))"
        )
        m = re.search(r"GATE (\[.*\])", out)
        assert m, f"the gate cell printed its result ({out!r})"
        target, shown, in_frame, before, res = json.loads(m.group(1))
        assert_eq(target, frame, "the click is planned in the frame")
        assert_true(
            "Allow this action?" in shown and "act-button" in shown and not in_frame,
            f"the prompt is on the page alone ({shown!r}, in the frame: {in_frame})",
        )
        assert_eq(before, 0, "nothing is clicked while the gate is open")
        assert_true(res.startswith(outcome), f"answered {answer}: {outcome} ({res!r})")
        assert_eq(_js_value(h, frame, "clicks"), clicks, f"clicks after {answer}")
    h.exec("await t.unpin()\nawait t.close()")
    print("  ✓ frame refs: a gated click asks on the tab's pill, clicks once accepted")


def _check_frame_ref_drag_refused(h: _BridgeHarness, base: str) -> None:
    """A drag with one end a frame's ref and the other in a second frame, at a
    point or at a plain selector is refused with no press in any document."""
    tid = _open_for_frames(h, f"{base}/acts-two")
    docs = [tid, *(frame for frame, _ in _wait_iframes(h, 2))]
    assert_eq(len(docs), 3, "both frames are attached")
    refs = _act_refs(h, tid)
    for doc in docs:
        _js_value(h, doc, "downs = 0; onmousedown = () => { downs++ }; 1")
    for source, to in (
        (refs["act-button"], refs["frame-button"]),
        (refs["act-button"], "20,20"),
        (refs["act-button"], "#poke"),
        ("#poke", refs["act-button"]),
    ):
        text = content_text(
            h.tool("browser_drag", {"target": tid, "from": source, "to": to})
        )
        assert_true(
            "cannot drag between frames" in text,
            f"a drag from {source} to {to} is refused ({text!r})",
        )
    downs = [_js_value(h, doc, "downs") for doc in docs]
    assert_eq(downs, [0, 0, 0], "with no press in any document")
    for name in ("poke", "act-button", "frame-button"):
        h.tool("browser_click", {"target": tid, "selector": refs[name]})
    downs = [_js_value(h, doc, "downs") for doc in docs]
    assert_eq(downs, [1, 1, 1], "each counter counts a click in its own document")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ frame refs: a drag to a second frame, a point or a selector is refused")


def _check_frame_ref_touch(h: _BridgeHarness, base: str) -> None:
    """`tap` and `scroll` on the tab with its frame's ref touch and scroll the
    frame, leaving the tab, itself tall enough to scroll, where it was."""
    tid = _open_for_frames(h, f"{base}/acts")
    frame = _wait_iframes(h, 1)[0][0]
    refs = _act_refs(h, tid)
    for doc in (tid, frame):
        _js_value(
            h,
            doc,
            "touched = 0; addEventListener('touchstart', () => { touched++ });"
            " document.body.style.height = '3000px'; 1",
        )
    h.exec(f"await (await browser.get({tid!r})).tap({refs['act-button']!r})")
    touched = [_js_value(h, doc, "touched") for doc in (tid, frame)]
    assert_eq(touched, [0, 1], "the tap's touchstart fires in the frame alone")
    h.exec(f"await (await browser.get({tid!r})).scroll({refs['act-drop']!r}, dy=60)")
    deadline = time.monotonic() + 3
    while not _js_value(h, frame, "scrollY > 0") and time.monotonic() < deadline:
        time.sleep(0.1)
    moved = [_js_value(h, doc, "scrollY > 0") for doc in (tid, frame)]
    assert_eq(moved, [False, True], "the scroll moves the frame, not the tab")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ frame refs: tap and scroll land in the frame")


def _check_frame_ref_choosers(h: _BridgeHarness, base: str) -> None:
    """With the tab's chooser open and then its frame's, `browser_set_files` on
    the tab answers the frame's first and the tab's own next."""
    tid = _open_for_frames(h, f"{base}/acts")
    frame = _wait_iframes(h, 1)[0][0]
    refs = _act_refs(h, tid)
    for name in ("own-upload", "act-upload"):
        h.tool("browser_click", {"target": tid, "selector": refs[name]})

    def names() -> list[object]:
        return [
            _js_value(h, tid, "[...own.files].map(f => f.name).join()"),
            _js_value(h, frame, "[...u.files].map(f => f.name).join()"),
        ]

    first, second = Path(__file__), Path(__file__).with_name("core.py")
    h.tool("browser_set_files", {"target": tid, "paths": [str(first)]})
    assert_eq(names(), ["", first.name], "the first files go to the frame's input")
    h.tool("browser_set_files", {"target": tid, "paths": [str(second)]})
    assert_eq(names(), [second.name, first.name], "the second to the tab's own")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ frame refs: two open choosers are answered frame first, then tab")


def _check_frame_churn(h: _BridgeHarness, base: str, port: int) -> None:
    """Of 120 frames added 15 ms apart, 110 removed within 60 ms, exactly the
    ten that stay are attached, each once."""
    tid = _open_for_frames(h, f"{base}/plain")
    h.tool(
        "browser_js",
        {
            "target": tid,
            "code": "for (let i = 0; i < 120; i++) setTimeout(() => {"
            "const f = document.createElement('iframe');"
            f"f.src = 'http://localhost:{port}/n3?' + i; document.body.append(f);"
            "if (i < 110) setTimeout(() => f.remove(), i % 7 * 10)}, i * 15); 1",
        },
    )
    time.sleep(3)
    rows = _wait_iframes(h, 10)
    assert_eq(len(rows), 10, f"the ten frames that stay are attached ({rows!r})")
    assert_eq(len({t for t, _ in rows}), 10, "each of them once")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ open frames: 110 of 120 frames removed at once leave ten sessions")


def _check_frame_download_routing(kernel: Kernel, a: _BridgeHarness, base: str) -> None:
    """A download an auto-attached frame starts on a click in its tab is told
    to the session that clicked, whoever opened the tab, and after a
    `release()` too, where neither the tab nor the frame has an owner."""
    b = _BridgeHarness(kernel)
    with tempfile.TemporaryDirectory(prefix="repld-test-dl-") as dl_dir:
        behavior = (
            "for _b in browser.peek()._browsers.values(): await _b._session.execute("
            "'Browser.setDownloadBehavior', %r)\nNone"
        )
        a.exec(
            behavior
            % {"behavior": "allow", "downloadPath": dl_dir, "eventsEnabled": True}
        )
        try:
            for case, clicker, released in (
                ("own", a, False),
                ("other", b, False),
                ("released", a, True),
                ("cell", a, True),
            ):
                name = f"repld-frame-{case}.bin"
                tid = _open_for_frames(a, f"{base}/{name}")
                assert_eq(len(_wait_iframes(a, 1)), 1, "the frame is attached")
                if released:
                    a.tool("browser_release", {"target": tid})
                if case == "cell":
                    a.exec(f"await (await browser.get({tid!r})).click('#dl')\nNone")
                else:
                    clicker.tool("browser_click", {"target": tid, "selector": "#dl"})
                silent = b if clicker is a else a
                for kind in ("download_started", "download_done"):
                    assert_true(
                        _heard_push(clicker, kind, name, 10),
                        f"{case}: the session that clicked hears {kind}",
                    )
                    assert_true(
                        not _heard_push(silent, kind, name, 0.5),
                        f"{case}: the other session does not hear {kind}",
                    )
                a.exec(f"await (await browser.get({tid!r})).close()")
        finally:
            a.exec(behavior % {"behavior": "default", "eventsEnabled": True})
            b.b.close()
    print("  ✓ open frames: a frame's download is told to whoever clicked its tab")


def _check_frame_give_up_spares_redial(h: _BridgeHarness, base: str) -> None:
    """Giving up on a busy frame's tree while its read redials a dropped
    WebSocket leaves the redial running: no tab is lost. `connect` is slowed
    to a remote browser's, or the redial ends before the wait does."""
    tid = _open_for_frames(h, f"{base}/redial")
    assert_eq(len(_wait_iframes(h, 1)), 1, "the frame is attached")
    out = h.exec(
        "import asyncio\n"
        "from repld.browser.observe import compose_tree\n"
        f"_t = await browser.get({tid!r})\n"
        "await _t.js(\"f.contentWindow.postMessage(3, '*'); 1\")\n"
        "_s = _t._session.browser_session\n"
        "_connect, _ws, _had = _s.connect, _s._ws, len(_s._sessions)\n"
        "async def _slow(**kw):\n"
        "    await asyncio.sleep(1)\n"
        "    return await _connect(**kw)\n"
        "_s.connect = _slow\n"
        "_tree = asyncio.create_task(compose_tree(_t, _s, frame_wait_s=0.6))\n"
        "await asyncio.sleep(0.3)\n"
        "_ws.transport.abort()\n"
        "_lines = (await _tree)[0]\n"
        "for _ in range(100):\n"
        "    if _s._is_connected() and len(_s._sessions) == _had: break\n"
        "    await asyncio.sleep(0.1)\n"
        "_s.connect = _connect\n"
        "print(any('did not answer in 0.6 s' in ln for ln in _lines), len(_s._sessions) == _had)"
    )
    assert_eq(
        out.strip().splitlines()[-1],
        "True True",
        "the frame is given up on, and every tab is attached again",
    )
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ open frames: giving up on a frame leaves the redial it started running")


def _check_redial_outlives_caller(h: _BridgeHarness, base: str) -> None:
    """Cancelling the caller that started a redial, alone or with a second
    caller waiting on it, leaves every session attached with its owner and
    Fetch capture and a pinned tab its binding, and answers the second."""
    for case, second in (
        ("alone", "asyncio.sleep(0, 7)"),
        ("with a second caller", "_t2.js('7')"),
    ):
        tid = _open_for_frames(h, f"{base}/plain/1")
        pinned = _open_for_frames(h, f"{base}/plain/2")
        # Pinned in this cell: the pill's heartbeat, 5 s after, would start the redial itself.
        out = h.exec(
            "import asyncio, gc, json\n"
            f"_t, _t2 = await browser.get({tid!r}), await browser.get({pinned!r})\n"
            "await _t2.pin('redial')\n"
            "_s = _t._session.browser_session\n"
            "_connect = _s.connect\n"
            "async def _slow(**kw):\n"
            "    await asyncio.sleep(0.8)\n"
            "    return await _connect(**kw)\n"
            "def _state():\n"
            "    return {c.chrome_target_id: [c.owner is not None, c._fetch_enabled]"
            " for c in _s._sessions.values()}\n"
            "_had = _state()\n"
            "_s.connect = _slow\n"
            "_s._ws.transport.abort()\n"
            "await asyncio.sleep(0.05)\n"
            "_first = asyncio.create_task("
            "_t._session.execute('Runtime.evaluate', {'expression': '1'}))\n"
            "await asyncio.sleep(0.1)\n"
            f"_second = asyncio.create_task({second})\n"
            "await asyncio.sleep(0.2)\n"
            "_midway = _s._reconnecting and _first.cancel()\n"
            "await asyncio.wait({_first})\n"
            "_midway = _midway and _first.cancelled()\n"
            "del _first\n"
            "for _ in range(100):\n"
            "    gc.collect()\n"
            "    if _s._is_connected() and not _s._reconnecting and _state() == _had: break\n"
            "    await asyncio.sleep(0.05)\n"
            "_s.connect = _connect\n"
            "_answer = (await asyncio.gather(_second, return_exceptions=True))[0]\n"
            "_kept = _state() == _had\n"
            "_bound = _kept and await _t2.js('typeof window.__repld_resolve')\n"
            "print(json.dumps([_midway, _had[_t._session.chrome_target_id],"
            " len(_had) - len(_state()), _kept, _bound, _answer], default=repr))"
        )
        assert_eq(
            json.loads(out.strip().splitlines()[-1]),
            [True, [True, True], 0, True, "function", 7],
            f"{case}: cancelled midway, an owned Fetch tab, none lost, all as before,"
            " the pin's binding back, the second caller's answer",
        )
        h.exec(f"await (await browser.get({pinned!r})).unpin()")
        for t in (tid, pinned):
            h.exec(f"await (await browser.get({t!r})).close()")
    print("  ✓ open frames: a redial outlives the caller that started it")


def _check_frame_reconnect(h: _BridgeHarness, base: str, port: int) -> None:
    """After a dropped WebSocket the next action finds the tab's nested frames
    as the page now has them, each once and owned, and pushes nothing: left
    alone, removed, added to and swapped while the connection was down."""
    # The third frame's `loopbackNetwork` grant ends with the connection that made it,
    # so one repld does not drop holds it, made once repld's own has ended.
    h.exec(
        "import asyncio, json, urllib.request, websockets\n"
        "for _b in browser.peek()._browsers.values(): _b._session._ws.transport.abort()\n"
        "await asyncio.sleep(0.3)\n"
        f"with urllib.request.urlopen({_cdp() + '/json/version'!r}) as _r: _v = json.loads(_r.read())\n"
        "_grant = await websockets.connect(_v['webSocketDebuggerUrl'])\n"
        "await _grant.send(json.dumps({'id': 1, 'method': 'Browser.grantPermissions',"
        " 'params': {'permissions': ['loopbackNetwork']}}))\n"
        "assert 'result' in json.loads(await _grant.recv())"
    )
    add = (
        "const f = document.createElement('iframe');"
        f"f.src = 'http://localhost:{port}/n1'; document.body.append(f);"
    )
    remove = "document.querySelector('iframe').remove();"
    for case, change, n in (
        ("untouched", "", 3),
        ("removed", remove, 0),
        ("added", add, 6),
        ("swapped", remove + add, 3),
    ):
        tid = _open_for_frames(h, f"{base}/plain")
        h.tool("browser_js", {"target": tid, "code": f"{add} 1"})
        assert_eq(len(_wait_iframes(h, 3)), 3, f"{case}: three frames before the drop")
        while _heard_push(h, None, "", 0.2):
            pass
        # The page makes the change on a timer, since nothing can reach it once the socket is down.
        out = h.exec(
            "import asyncio\n"
            f"_t = await browser.get({tid!r})\n"
            f"await _t.js({'setTimeout(() => {' + change + '}, 300); 1'!r})\n"
            "_s = _t._session.browser_session\n"
            "_ws = _s._ws\n"
            "_ws.transport.abort()\n"
            "await asyncio.sleep(0.8)\n"
            "print(_s._ws is _ws and not _s._is_connected())"
        )
        assert_eq(
            out.strip().splitlines()[-1], "True", f"{case}: down during the change"
        )
        receipt = content_text(
            h.tool("browser_click", {"target": tid, "selector": "h1"})
        )
        assert_true(
            receipt.startswith("clicked"), f"{case}: the click lands ({receipt!r})"
        )
        rows = _wait_iframes(h, n)
        assert_eq(len(rows), n, f"{case}: {n} frames after the redial ({rows!r})")
        assert_eq(len({t for t, _ in rows}), n, f"{case}: each of them once")
        assert_true(
            all(owned for _, owned in rows), f"{case}: each has the tab's owner"
        )
        assert_true(not _heard_push(h, None, "", 0.7), f"{case}: nothing is pushed")
        h.exec(f"await (await browser.get({tid!r})).close()")
    h.exec("await _grant.close()")
    print("  ✓ open frames: a redial finds the frames left, removed, added or swapped")


def _check_frame_watcher_leaves(kernel: Kernel, a: _BridgeHarness, base: str) -> None:
    """A frame whose watcher's session ended goes to the tab's next `take()`,
    and is let go by its `release()`."""
    pattern = f"{base.replace('127.0.0.1', 'localhost')}/frame*"
    tid = _open_for_frames(a, f"{base}/watcher")
    frame = _wait_iframes(a, 1)[0][0]
    b = _BridgeHarness(kernel)
    b.tool("browser_watch", {"pattern": pattern})
    assert_true(_hears_errors(b, frame, "leaving", 5), "the watcher has the frame")
    b.b.close()
    a.exec(
        "import asyncio\n"
        f"_o = (await browser.get({frame!r}))._session.owner\n"
        "while not _o.closed: await asyncio.sleep(0.05)\n"
        "None"
    )
    a.tool("browser_take", {"target": tid})
    assert_eq(_iframe_rows(a), [(frame, True)], "take() claims the orphaned frame")
    assert_true(
        not _hears_errors(a, frame, "claimed", 1), "as its own frame: errors log-only"
    )
    a.tool("browser_release", {"target": tid})
    assert_eq(_iframe_rows(a), [(frame, False)], "release() lets it go")
    a.tool("browser_detach", {"pattern": pattern})
    a.exec(
        "for _b in browser.peek()._browsers.values(): _b._session._pattern_owners.clear()"
    )
    a.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ open frames: a frame whose watcher left follows take() and release()")


def _check_frame_auth(h: _BridgeHarness, base: str, port: int) -> None:
    """`browser_expect_auth` on the tab answers its out-of-process iframe's
    401, and the tab's tree inlines the authorized page."""
    tid = _open_for_frames(h, f"{base}/plain")
    h.tool("browser_expect_auth", {"target": tid, "username": "u", "password": "p"})
    h.tool(
        "browser_js",
        {
            "target": tid,
            "code": "const f = document.createElement('iframe');"
            f"f.src = 'http://localhost:{port}/auth'; document.body.append(f); 1",
        },
    )
    assert_eq(len(_wait_iframes(h, 1)), 1, "the frame is attached")
    tree = ""
    deadline = time.monotonic() + 5
    while "authed-button" not in tree and time.monotonic() < deadline:
        tree = content_text(h.tool("browser_tree", {"target": tid}))
        time.sleep(0.1)
    assert_true("authed-button" in tree, f"the tree has the authorized page ({tree!r})")
    h.exec(f"await (await browser.get({tid!r})).close()")
    print("  ✓ open frames: expect_auth on the tab answers its frame's 401")


def phase_6_key_native_activation(kernel: Kernel) -> None:
    """tab.key("Enter") / tab.key("Space") trigger native button activation.

    Reported live (2026-08-11): Input.dispatchKeyEvent without `text` fires the
    DOM keydown/keyup but Chromium never runs the native default action for a
    focused <button> — no click, no form submit — indistinguishable from the
    key doing nothing. Confirmed the fix needs `text: "\\r"` for Enter and
    `text: " "` for Space; every other named key (Escape, Tab, ArrowDown, ...)
    is unaffected since it has no native default action to trigger.
    """
    _check_chrome("phase 6 key native activation")

    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        html = (
            f"<title>{_MARKER}</title>"
            "<button id=b onclick=window.__clicks=(window.__clicks||0)+1>Go</button>"
        )
        out = _exec(
            b,
            f"_tk = await browser.open('data:text/html,{html}')\n"
            "await _tk.js('document.getElementById(\"b\").focus()')\n"
            "await _tk.key('Enter')\n"
            "print('ENTER', await _tk.js('window.__clicks || 0'))\n"
            "await _tk.js('document.getElementById(\"b\").focus()')\n"
            "await _tk.key('Space')\n"
            "print('SPACE', await _tk.js('window.__clicks || 0'))\n"
            "await _tk.js('document.getElementById(\"b\").focus()')\n"
            "await _tk.key('Escape')\n"
            "print('ESCAPE', await _tk.js('window.__clicks || 0'))\n",
        )
        assert_true(
            "ENTER 1" in out, f"key('Enter') triggers native click (got {out!r})"
        )
        assert_true(
            "SPACE 2" in out, f"key('Space') triggers native click (got {out!r})"
        )
        assert_true(
            "ESCAPE 2" in out, f"key('Escape') doesn't spuriously click (got {out!r})"
        )
        print("  ✓ key('Enter')/key('Space') trigger native button activation")

        # Editing keys dispatch on windowsVirtualKeyCode, not the key/code
        # strings: without it Backspace fired keydown/keyup but deleted
        # nothing and arrows never moved the caret. Modifier combos ride the
        # modifiers bitmask ("Ctrl+A" select-all), and keys([...]) chains a
        # whole flow in one call.
        out = _exec(
            b,
            f"_te = await browser.open('data:text/html,<title>{_MARKER}</title>"
            "<input id=i value=abcdef>')\n"
            'await _te.js(\'const el = document.getElementById("i");'
            " el.focus(); el.setSelectionRange(6, 6)')\n"
            "await _te.key('Backspace')\n"
            "print('BKSP', await _te.js('document.getElementById(\"i\").value'))\n"
            "await _te.key('ArrowLeft')\n"
            "print('CARET', await _te.js('document.getElementById(\"i\").selectionStart'))\n"
            "await _te.keys(['Ctrl+A', 'Backspace'])\n"
            "print('CLEARED', repr(await _te.js('document.getElementById(\"i\").value')))\n"
            "await _te.keys(['x', 'y', 'z'])\n"
            "print('TYPED', await _te.js('document.getElementById(\"i\").value'))\n",
        )
        assert_true("BKSP abcde" in out, f"Backspace deletes (got {out!r})")
        assert_true("CARET 4" in out, f"ArrowLeft moves the caret (got {out!r})")
        assert_true("CLEARED ''" in out, f"Ctrl+A then Backspace clears (got {out!r})")
        assert_true("TYPED xyz" in out, f"keys() types characters (got {out!r})")
        print("  ✓ Backspace/arrows edit, Ctrl+A selects, keys() sequences")
    finally:
        _close_marked_tabs()
        b.close()


def phase_6_shadow_dom_selectors(kernel: Kernel) -> None:
    """The engine's selector forms pierce shadow DOM, ranked visible-first.

    Reproduces the chrome://extensions bug (2026-08-10): Lit/Polymer WebUI
    pages are built entirely of shadow roots. Reuses `_SEL_HTML`/`_SEL_CASES`
    from the light-DOM ranking test, nested two shadow roots deep so the
    resolution has to actually recurse rather than just peek one level down —
    the engine's css/role/text engines pierce open shadow roots natively, and
    this is the check that keeps that true across bundle bumps.
    """
    _check_chrome("phase 6 shadow DOM selectors")

    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        build_js = (
            "(function() {"
            " var outer = document.createElement('div');"
            " document.body.appendChild(outer);"
            " var outerRoot = outer.attachShadow({mode: 'open'});"
            " var inner = document.createElement('div');"
            " outerRoot.appendChild(inner);"
            " var innerRoot = inner.attachShadow({mode: 'open'});"
            f" innerRoot.innerHTML = {json.dumps(_SEL_HTML)};"
            " })()"
        )
        out = _exec(
            b,
            f"_ts = await browser.open('data:text/html,<p>{_MARKER}-shadow</p>')\n"
            f"await _ts.js({json.dumps(build_js)})\n"
            "from repld.browser import inject as _inj\n"
            f"for _s, _want in {_SEL_CASES!r}:\n"
            "    _el = await _inj.resolve_element(_ts, _s)\n"
            "    _r = await _inj.call_engine(_ts, 'function(el){return el.id;}',"
            " [{'objectId': _el.object_id}])\n"
            "    _got = _r['result']['value']\n"
            "    print('SHSEL', _s, '->', _got, 'want', _want)\n",
        )
        for sel, want in _SEL_CASES:
            assert_true(
                f"SHSEL {sel} -> {want} want {want}" in out,
                f"{sel} resolves through a nested shadow root (got {out!r})",
            )
        print(f"  ✓ all {len(_SEL_CASES)} selector forms pierce a nested shadow root")
    finally:
        _close_marked_tabs()
        b.close()


def phase_6(kernel: Kernel) -> None:
    """Browser integration — against a throwaway Chrome `smoketest.py` spawns
    for this phase.

    Every assertion runs against a tab this phase opened itself. Watching `*`
    and asserting against whichever tab sorted first made the result depend on
    the developer's browser rather than on repld: the runtime scaled with their
    tab count, and a backgrounded or busy page failed `browser_js` on a 10s
    timeout while a fresh one passed.

    Fails when Chrome is not reachable.
    """
    _check_chrome("phase 6")

    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        # Verify browser tools are in the list — exact match, not a subset
        # check, so an added or removed tool actually fails this instead of
        # silently drifting out of sync with protocol.py's TOOLS.
        resp = b.call("tools/list")
        tool_names = [t["name"] for t in resp["result"]["tools"]]
        browser_tools = {
            "browser_watch",
            "browser_detach",
            "browser_tabs",
            "browser_pages",
            "browser_js",
            "browser_network",
            "browser_request",
            "browser_body",
            "browser_click",
            "browser_type",
            "browser_select",
            "browser_hover",
            "browser_drag",
            "browser_console",
            "browser_screenshot",
            "browser_cdp",
            "browser_clear",
            "browser_controls",
            "browser_invoke",
            "browser_dismiss_dialog",
            "browser_take",
            "browser_release",
            "browser_set_files",
            "browser_expect_file_chooser",
            "browser_expect_auth",
            "browser_grant_permissions",
            "browser_navigate",
            "browser_key",
            "browser_open",
            "browser_tree",
            "browser_fetch",
        }
        got_browser_tools = {n for n in tool_names if n.startswith("browser_")}
        assert_eq(
            got_browser_tools,
            browser_tools,
            f"tools/list contains exactly the {len(browser_tools)} browser tools",
        )
        print(f"  ✓ all {len(browser_tools)} browser tools in tools/list")

        def _tabs() -> list[str]:
            resp = b.call(
                "tools/call", {"name": "browser_tabs", "arguments": {}}, timeout=5.0
            )
            text = content_text(resp)
            text = text.split("\n[full output:")[0].strip()
            if text == "(no attached tabs)":
                return []
            return [ln.strip() for ln in text.splitlines() if ln.strip()]

        # Register the pattern before the tab exists: this is the auto-attach
        # path for *future* matching tabs, which is what browser_open trips.
        resp = b.call(
            "tools/call",
            {"name": "browser_watch", "arguments": {"pattern": f"*{_MARKER}*"}},
            timeout=10.0,
        )
        result_text = content_text(resp)
        assert_true(
            "attached" in result_text.lower(),
            f"browser_watch returned attach summary (got {result_text!r})",
        )
        print(f"  ✓ browser_watch: {result_text[:80]!r}")

        # Our own tab — Target.createTarget, so its identity is ours to assert.
        resp = b.call(
            "tools/call",
            {"name": "browser_open", "arguments": {"url": _TEST_URL}},
            timeout=20.0,
        )
        open_text = content_text(resp)
        target_line = next(
            (ln for ln in open_text.splitlines() if ln.startswith("target: ")), None
        )
        assert_true(
            target_line is not None,
            f"browser_open reports the new tab's target (got {open_text[:120]!r})",
        )
        assert target_line is not None
        tab_target = target_line.split("target: ", 1)[1].strip()

        # Exactly one, and it is ours: deterministic because nothing else in
        # the browser can match the marker pattern.
        tab_lines = _tabs()
        assert_eq(len(tab_lines), 1, f"exactly our tab attached (got {tab_lines!r})")
        assert_true(
            tab_lines[0].startswith(tab_target),
            f"the attached tab is the one we opened (got {tab_lines[0]!r})",
        )
        print(f"  ✓ browser_open + auto-attach: 1 tab, target={tab_target!r}")

        # browser_js: evaluate 1+1
        resp = b.call(
            "tools/call",
            {
                "name": "browser_js",
                "arguments": {"target": tab_target, "code": "1+1"},
            },
            timeout=10.0,
        )
        js_text = content_text(resp)
        js_result = json.loads(js_text)
        assert_true(
            js_result.get("result") == 2,
            f"browser_js 1+1 == 2 (got {js_result!r})",
        )
        print(f"  ✓ browser_js: 1+1 = {js_result['result']!r}")

        # browser_js await semantics: multi-statement top-level await,
        # promise results auto-awaited (regression: replMode + awaitPromise)
        for code, expected, label in [
            ("await new Promise(r => setTimeout(r, 10)); 1 + 1", 2, "multi-stmt await"),
            ("(async () => 'iife')()", "iife", "async IIFE"),
            ("Promise.resolve(42)", 42, "bare promise"),
        ]:
            resp = b.call(
                "tools/call",
                {
                    "name": "browser_js",
                    "arguments": {"target": tab_target, "code": code},
                },
                timeout=10.0,
            )
            js_result = json.loads(content_text(resp))
            assert_true(
                js_result.get("result") == expected,
                f"browser_js {label}: expected {expected!r}, got {js_result!r}",
            )
        print("  ✓ browser_js: top-level await, async IIFE, bare promise all resolve")

        # browser_network: returns a list (may be empty)
        resp = b.call(
            "tools/call",
            {
                "name": "browser_network",
                "arguments": {"target": tab_target},
            },
            timeout=5.0,
        )
        net_text = content_text(resp)
        # May be spilled — just verify it contains list-like content
        net_text_raw = net_text.split("\n[full output:")[0].strip()
        try:
            net_rows = json.loads(net_text_raw)
            assert_true(
                isinstance(net_rows, list),
                f"browser_network returns list (got {net_text_raw[:80]!r})",
            )
            print(f"  ✓ browser_network: {len(net_rows)} row(s)")
        except json.JSONDecodeError:
            # Large response was spilled — that's fine, just verify it starts with [
            assert_true(
                net_text_raw.startswith("["),
                f"browser_network starts with [ (got {net_text_raw[:80]!r})",
            )
            print("  ✓ browser_network: (large response, spilled)")

        # browser_detach all
        resp = b.call(
            "tools/call",
            {"name": "browser_detach", "arguments": {}},
            timeout=5.0,
        )
        detach_text = content_text(resp)
        print(f"  ✓ browser_detach: {detach_text[:80]!r}")

        assert_eq(_tabs(), [], "browser_tabs after detach is empty")
        print("  ✓ browser_tabs empty after detach")

        # The other half of watch: our tab is still open, so re-registering the
        # pattern must attach it *now* rather than waiting for a new one.
        resp = b.call(
            "tools/call",
            {"name": "browser_watch", "arguments": {"pattern": f"*{_MARKER}*"}},
            timeout=10.0,
        )
        again = _tabs()
        assert_eq(len(again), 1, f"watch re-attaches the open tab (got {again!r})")
        assert_true(
            again[0].startswith(tab_target),
            f"and it is the same tab (got {again[0]!r})",
        )
        print("  ✓ browser_watch attaches an already-open matching tab")

        b.call("tools/call", {"name": "browser_detach", "arguments": {}}, timeout=5.0)
    finally:
        _close_marked_tabs()
        b.close()


def phase_6_ready_classification(_kernel: Kernel) -> None:
    """`ready=` classifies selectors the way `click`/`type_text` do.

    No kernel or Chrome — this is `selector.looks_like_selector`, which exists
    because `Tab._await_ready_signal` used to hold a second opinion:
    `startswith((".", "#", "[", "data-"))`. Under that test a bare tag or a
    custom element took the JS branch, was evaluated as an identifier, came back
    a ReferenceError whose `result.value` is simply absent, and polled silently
    for the full 10 s — while `ready="#app"` on the same page worked. The two
    halves asserted together are the point: bare names must read as selectors
    *and* real expressions must still read as JS.
    """
    from repld.browser.selector import looks_like_selector, translate_fallbacks

    def translate(sel):
        return translate_fallbacks(sel)[0]

    selectors = [
        ".app-root",
        "#app",
        "[data-testid='root']",
        "data-ready",
        "main",    # bare tag — the regression
        "my-app",  # custom element — the regression
        "div",
        "text=Loaded",
        "role=button[name='Save']",
        "label=Username",
        "button:has-text('OK')",
        "aria-ref=e12",
    ]
    expressions = [
        "window.__ready",
        "app.isLoaded",
        "!!window.store",
        "document.readyState === 'complete'",
        "window.ready && window.ready()",
    ]
    misread = [s for s in selectors if not looks_like_selector(s)]
    assert_eq(misread, [], "every selector form reads as a selector")
    wrong = [e for e in expressions if looks_like_selector(e)]
    assert_eq(wrong, [], "JS expressions still read as JS, not as selectors")

    # And a bare tag translates as CSS for the engine, so the existence poll
    # queries it rather than evaluating it as an identifier.
    assert_eq(
        translate("main"), "css=main", "a bare tag translates to a css engine query"
    )
    print(
        f"  ✓ ready= classification: {len(selectors)} selector forms, "
        f"{len(expressions)} expressions, no crossover"
    )


def phase_6_since_time_base(_kernel: Kernel) -> None:
    """`since=` is epoch seconds on all four query methods.

    No kernel or Chrome — a real DuckDB with hand-written events is the whole
    apparatus, and it has to be real, because the bug was arithmetic against
    the stored column rather than anything in Python.

    The three source clocks disagree: `har_summary.last_activity` is epoch
    seconds, `Runtime.Timestamp` (console) is epoch *milliseconds*, and
    `Network.MonotonicTime` (sse, lifecycle) counts from an arbitrary origin.
    Comparing the caller's `time.time()` against each raw column meant
    `console(since=now)` matched everything — the exact opposite of the request,
    silently — while `sse`/`lifecycle` matched nothing.
    """
    import json as _json

    from repld.browser.cdp import CDPSession
    from repld.browser.tab import Tab

    # A wall clock and a monotonic clock 1000s apart, so a base confusion can't
    # coincidentally land on the right side of the cutoff.
    t0, mono0 = 1_700_000_000.0, 1_000.0
    cutoff = t0 + 50  # events at +10s are "old", at +90s are "new"

    session = CDPSession(
        send=None, session_id="s1", target_info={"targetId": "t1"}, port=9222
    )
    try:

        def store(method: str, params: dict) -> None:
            session.store_event(
                {"method": method, "params": params},
                method,
                params.get("requestId"),
            )

        for age, rid in ((10.0, "old"), (90.0, "new")):
            # A request pins the wall/monotonic offset and feeds har_summary.
            store(
                "Network.requestWillBeSent",
                {
                    "requestId": rid,
                    "wallTime": t0 + age,
                    "timestamp": mono0 + age,
                    "request": {"url": f"https://x.test/{rid}", "method": "GET"},
                    "type": "XHR",
                },
            )
            store(
                "Network.responseReceived",
                {
                    "requestId": rid,
                    "timestamp": mono0 + age,
                    "response": {"status": 200, "mimeType": "application/json"},
                },
            )
            store(
                "Network.loadingFinished",
                {"requestId": rid, "timestamp": mono0 + age, "encodedDataLength": 1},
            )
            # Console carries epoch milliseconds.
            store(
                "Runtime.consoleAPICalled",
                {
                    "type": "log",
                    "timestamp": (t0 + age) * 1000.0,
                    "args": [{"value": rid}],
                },
            )
            # SSE and lifecycle carry monotonic seconds.
            store(
                "Network.eventSourceMessageReceived",
                {
                    "requestId": rid,
                    "timestamp": mono0 + age,
                    "eventName": "tick",
                    "data": _json.dumps({"n": rid}),
                },
            )
            store("Page.lifecycleEvent", {"name": rid, "timestamp": mono0 + age})

        tab = Tab(session, "t1", 9222)

        # Every method: the +90s row is after the cutoff, the +10s row is not.
        for label, rows_all, rows_since in (
            ("network", tab.network(), tab.network(since=cutoff)),
            ("console", tab.console(), tab.console(since=cutoff)),
            ("sse", tab.sse(), tab.sse(since=cutoff)),
            ("lifecycle", tab.lifecycle(), tab.lifecycle(since=cutoff)),
        ):
            assert_eq(len(rows_all), 2, f"{label}(): both rows stored")
            assert_eq(
                len(rows_since),
                1,
                f"{label}(since=epoch_seconds) keeps only the newer row "
                f"(got {len(rows_since)} of {len(rows_all)})",
            )

        # A cutoff before everything keeps both; after everything keeps none.
        # This is what caught the monotonic views: subtracting the offset has to
        # move the bound with the cutoff, not just happen to exclude one row.
        for label, early, late in (
            ("network", tab.network(since=t0), tab.network(since=t0 + 500)),
            ("console", tab.console(since=t0), tab.console(since=t0 + 500)),
            ("sse", tab.sse(since=t0), tab.sse(since=t0 + 500)),
            ("lifecycle", tab.lifecycle(since=t0), tab.lifecycle(since=t0 + 500)),
        ):
            assert_eq(len(early), 2, f"{label}(since=before everything) keeps both")
            assert_eq(len(late), 0, f"{label}(since=after everything) keeps none")
    finally:
        session.cleanup()
    print("  ✓ since= is epoch seconds across network/console/sse/lifecycle")


def _tool_error_text(resp: dict) -> str:
    """The text of an `isError` tools/call result, else ''."""
    res = resp.get("result", {})
    return res["content"][0]["text"] if res.get("isError") else ""


class _BridgeHarness:
    """Initialize-and-exec boilerplate shared by the engine's Chrome tests."""

    def __init__(self, kernel: Kernel) -> None:
        self.b = Bridge(kernel.cwd)
        self.b.handshake()

    def exec(self, code: str, timeout: float = 20) -> str:
        resp = self.b.exec(code, timeout=timeout, call_timeout=timeout + 10)
        if resp["result"]["_meta"].get("done") is False:
            # A gate the cell opened ends its inline wait at once under
            # 2026-07-28, even one the cell answers itself: the output is the task's.
            return self.b.wait_cell(resp, timeout=timeout + 10)
        return content_text(resp)

    def tool(self, name: str, args: dict, timeout: float = 30) -> dict:
        """Raw response — callers pick result or error by what they assert."""
        return self.b.call(
            "tools/call", {"name": name, "arguments": args}, timeout=timeout
        )

    def open_tab(self, html: str) -> str:
        """browser_open a data: URL (marker appended), return its target id."""
        url = f"data:text/html,{html}<i>{_MARKER}</i>"
        resp = self.tool("browser_open", {"url": url})
        text = content_text(resp)
        m = re.search(r"target: (\S+)", text)
        assert m, f"browser_open observation carries no target ({text[:200]!r})"
        return m.group(1)

    def close(self) -> None:
        _close_marked_tabs()
        self.b.close()


def phase_6_strict_violation(kernel: Kernel) -> None:
    """Ambiguous selectors error with a candidate digest; ranked cases still pass.

    The first half is the Jira-session failure mode: two visible "Save"
    buttons used to be resolved silently (first match wins), and the misclick
    cost a screenshot round-trip to notice. The second half is the compat
    guard on the strictness policy: a hidden+visible pair is *not* ambiguous —
    visibility ranks, and the receipt carries the "[2 matches, 1 visible]"
    note instead of an error.
    """
    _check_chrome("phase 6 strict violation")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab("<button id=s1>Save</button><button id=s2>Save</button>")
        resp = h.tool("browser_click", {"target": tid, "selector": "text=Save"})
        msg = _tool_error_text(resp)
        assert_true(
            "resolved to 2 elements" in msg and "s1" in msg and "s2" in msg,
            f"two visible matches error with both candidates (got {msg[:200]!r})",
        )
        print("  ✓ ambiguous selector fails loudly with a candidate digest")

        tid = h.open_tab(_SEL_HTML)
        resp = h.tool("browser_click", {"target": tid, "selector": "text=Save"})
        text = content_text(resp)
        first = text.splitlines()[0]
        assert_true(
            first.startswith("clicked:") and "vb" in first,
            f"hidden+visible pair resolves to the visible one (got {first!r})",
        )
        assert_true(
            "[2 matches, 1 visible]" in first,
            f"and the receipt says the ranking happened (got {first!r})",
        )
        print("  ✓ visible-over-hidden ranking survives, announced in the receipt")
    finally:
        h.close()


def phase_6_click_receipt(kernel: Kernel) -> None:
    """Every click reports what it hit; an intercepted click warns, same call.

    The receipt is taken pre-dispatch (the click's own handlers may re-render
    the DOM) and the intercepted click still dispatches — repld observes and
    reports, it does not refuse.
    """
    _check_chrome("phase 6 click receipt")
    h = _BridgeHarness(kernel)
    try:
        # The handler opens a popup: a trusted click may, and the occluded
        # fallback below must too (it runs under a CDP user gesture).
        tid = h.open_tab(
            '<button id=tgt onclick="window.hit=(window.hit||0)+1;'
            " const w = window.open('about:blank', '_blank');"
            ' window.popped = (w !== null); if (w) w.close();">Buy</button>'
        )
        resp = h.tool("browser_click", {"target": tid, "selector": "#tgt"})
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith("clicked:") and "tgt" in first,
            f"receipt names the element hit (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('HIT', await _t.js('window.hit'), 'POPPED', await _t.js('window.popped'))"
        )
        assert_true("HIT 1" in out, f"and the click actually landed (got {out!r})")
        assert_true(
            "POPPED True" in out, f"a trusted click opens a popup (got {out!r})"
        )

        h.exec(
            f"_t = await browser.get({tid!r})\n"
            "await _t.js(\"const d = document.createElement('div'); d.id = 'ov';"
            " d.style.cssText = 'position:fixed;inset:0';"
            ' document.body.appendChild(d)")'
        )
        # Occluded left-click: the coordinate path would hit the overlay (or
        # worse, start a drag on a pan layer), so it switches to
        # element.click() — the receipt names the path and the interceptor,
        # and the click actually lands. Found live: an accessible button list
        # rendered under an SVG diagram was resolvable but never
        # coordinate-clickable.
        resp = h.tool("browser_click", {"target": tid, "selector": "#tgt"})
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith("clicked via element.click():")
            and "ov" in first
            and "occluded" in first,
            f"an occluded click falls back to element.click() (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('HIT', await _t.js('window.hit'), 'POPPED', await _t.js('window.popped'))"
        )
        assert_true("HIT 2" in out, f"and the fallback click landed (got {out!r})")
        # Seen live: a Connect button under a reopened dropdown fell back to
        # element.click(), and the session tab it opens came up as a blocked
        # popup. The fallback now carries a user gesture, so it opens.
        assert_true(
            "POPPED True" in out,
            f"the element.click() fallback's window.open is not popup-blocked (got {out!r})",
        )
        # Modified clicks have no element.click() equivalent — they keep the
        # coordinate dispatch and the warning.
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "_r = await _t.click('#tgt', button='right')\n"
            "print('RECEIPT', _r, '| warning', _r.warning)"
        )
        assert_true(
            "RECEIPT warning:" in out and "| warning True" in out,
            f"a modified occluded click still warns (got {out!r})",
        )
        print(
            "  ✓ click receipts: named target; occlusion falls back to element.click()"
        )
    finally:
        h.close()


def phase_6_unrendered_frame(kernel: Kernel) -> None:
    """A click in a cross-origin iframe Chrome is not rendering ends quickly.

    Chrome fires no `requestAnimationFrame` in a cross-origin iframe with no
    part inside the viewport, and the stable check waits on one. Below the fold
    the click scrolls the frame into view and lands; clipped away, or on a
    hidden tab nobody may front, it raises naming the cause. Out of process
    (a watched `localhost` frame) and in the parent's process (another port of
    127.0.0.1, no watch) alike. Typing and selecting below the fold land the
    same way, a drop target the press itself mounts is still found, and a
    click cancelled mid-wait leaves no `repld-actionable` task behind.

    A top-level page painting too slowly is stood in for by an engine call that
    never answers: a drag whose first target check gets none checks again and
    presses, one whose target never gets one fails unpressed, and a click that
    gets none says the page may be painting slowly, in a visible iframe too.
    After such a check a drop target the press shows is pressed toward, and
    one that never holds still fails unpressed, as does one that by its second
    check matches twice, has left the DOM or is behind an open dialog. A fixed
    iframe inside a zero-height clipping box is rendered, and a click in it lands.
    """
    _check_chrome("phase 6 unrendered frame")
    import http.server
    import threading

    ports: list[int] = []

    class _Pages(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?")[0]
            host = "localhost" if path.endswith("-oopif") else "127.0.0.1"
            frame = f'<iframe src="http://{host}:{ports[1]}/frame"></iframe>'
            if path == "/frame":
                body = (
                    "<button id=b onclick=\"parent.postMessage('hit','*')\">b</button>"
                    "<input id=t oninput=\"parent.postMessage(this.value,'*')\">"
                    "<select id=s onchange=\"parent.postMessage(this.value,'*')\">"
                    "<option>one<option>two</select>"
                )
            elif path == "/drag":
                body = (
                    "<button id=src>src</button><script>drops=0;"
                    "src.onmousedown=()=>{const z=document.createElement('div');"
                    "z.id='z';z.style='width:200px;height:100px';"
                    "z.onmouseup=()=>drops++;document.body.append(z)}</script>"
                )
            elif path == "/drop":
                body = (
                    "<script>drops=0</script><button id=src>src</button>"
                    "<div id=z class=z style='width:200px;height:100px'"
                    " onmouseup='drops++'></div>"
                )
            elif path == "/reveal":
                body = (
                    "<script>drops=0</script><button id=src>src</button>"
                    "<div id=z style='display:none;width:200px;height:100px'"
                    " onmouseup='drops++'></div>"
                    "<script>src.onmousedown=()=>z.style.display='block'</script>"
                )
            elif path == "/zone":
                body = (
                    "<div id=z style='display:none;width:200px;height:100px'"
                    " onmouseup=\"parent.postMessage('drop','*')\"></div>"
                    "<script>onmessage=()=>z.style.display='block'</script>"
                )
            elif path == "/reveal-frame":
                body = (
                    "<button id=src>src</button>"
                    f"{frame.replace('/frame', '/zone')}"
                    "<script>src.onmousedown=()=>frames[0].postMessage('show','*')"
                    "</script>"
                )
            elif path == "/moving":
                body = (
                    "<button id=src>src</button><div id=z style='position:absolute;"
                    "top:100px;width:200px;height:100px'></div><script>let k=0;"
                    "(function f(){z.style.left=(100+k++%50)+'px';"
                    "requestAnimationFrame(f)})()</script>"
                )
            elif path.startswith("/fixed"):
                fixed = frame.replace(
                    "<iframe ",
                    '<iframe style="position:fixed;left:200px;top:100px" ',
                )
                body = f'<div style="height:0;overflow:hidden">{fixed}</div>'
            elif path.startswith("/below"):
                body = f'<div style="height:3000px"></div>{frame}'
            elif path.startswith("/top"):
                body = f"{frame}<button id=src>src</button>"
            else:
                body = f'<div style="height:0;overflow:hidden">{frame}</div>'
                body += "<button id=src>src</button>"
            body += (
                "<script>hits=downs=0;msgs=[];"
                "addEventListener('message',e=>{hits++;msgs.push(e.data)});"
                "addEventListener('mousedown',()=>downs++)</script>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    servers = [
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pages) for _ in range(2)
    ]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        ports.append(srv.server_address[1])
    pattern = f"http://localhost:{ports[1]}/frame*"
    h = _BridgeHarness(kernel)
    try:
        out = h.exec(
            "import asyncio, time\n"
            f"await browser.watch({pattern!r})\n"
            "async def _act(label, page, t):\n"
            "    t0 = time.monotonic()\n"
            "    try:\n"
            "        async with asyncio.timeout(8): await t.click('#b')\n"
            "        await asyncio.sleep(0.2)\n"
            "        r = f\"hits={await page.js('hits')}\"\n"
            "    except TimeoutError: r = 'HUNG'\n"
            "    except RuntimeError as e: r = str(e)\n"
            "    print(f'{label}|{time.monotonic() - t0:.1f}|{r}')\n"
            "async def _frame():\n"
            "    async with asyncio.timeout(10):\n"
            f"        while not (kids := [k for k in browser.tabs if k.url.startswith({pattern[:-1]!r})]):\n"
            "            await asyncio.sleep(0.05)\n"
            "    return kids[0]\n"
            "for kind in ('oopif', 'inproc'):\n"
            "    for place in ('below', 'clipped', 'fixed'):\n"
            f"        page = await browser.open(f'http://127.0.0.1:{ports[0]}/{{place}}-{{kind}}')\n"
            "        t = await _frame() if kind == 'oopif' else page\n"
            "        await _act(f'{place}-{kind}', page, t)\n"
            "        if (place, kind) == ('clipped', 'inproc'):\n"
            "            try: await page.drag('#src', '#b')\n"
            "            except RuntimeError as e: print(f\"drag|{await page.js('downs')}|{e}\")\n"
            "        await page.close()\n"
            "        while kind == 'oopif' and t._chrome_target_id in [k._chrome_target_id for k in browser.tabs]:\n"
            "            await asyncio.sleep(0.05)\n"
            f"page = await browser.open('http://127.0.0.1:{ports[0]}/frame')\n"
            f"other = await browser.open('http://127.0.0.1:{ports[0]}/frame')\n"
            "page.auto_front = False\n"
            "await _act('hidden', page, page)\n"
            "await page.close(); await other.close()\n"
        )
        rows = dict(re.findall(r"^([\w-]+)\|(.*)$", out, re.MULTILINE))
        for kind in ("oopif", "inproc"):
            assert_true(
                rows.get(f"below-{kind}", "").endswith("|hits=1"),
                f"a click in a {kind} frame below the fold lands once ({out!r})",
            )
            assert_true(
                "its iframe is clipped or hidden" in rows.get(f"clipped-{kind}", ""),
                f"a click in a clipped {kind} frame names the cause ({out!r})",
            )
            assert_true(
                rows.get(f"fixed-{kind}", "").endswith("|hits=1"),
                f"a click in a fixed {kind} frame inside a clipped box lands ({out!r})",
            )
        assert_true(
            rows.get("drag", "").startswith("0|")
            and "its iframe is clipped or hidden" in rows["drag"],
            f"a drag to a clipped frame fails before the press ({out!r})",
        )
        assert_true(
            "its tab is hidden" in rows.get("hidden", ""),
            f"a click on a hidden tab with auto_front off names it ({out!r})",
        )

        out = h.exec(
            "async def _form(label, act):\n"
            f"    page = await browser.open('http://127.0.0.1:{ports[0]}/below-oopif')\n"
            "    t = await _frame()\n"
            "    t0 = time.monotonic()\n"
            "    try:\n"
            "        async with asyncio.timeout(8): await act(t)\n"
            "        took = time.monotonic() - t0\n"
            "        await asyncio.sleep(0.2)\n"
            "        r = f\"{took < 2}|{await page.js('msgs')}\"\n"
            "    except TimeoutError: r = 'HUNG'\n"
            "    print(f'{label}|{r}')\n"
            "    await page.close()\n"
            "    while t._chrome_target_id in [k._chrome_target_id for k in browser.tabs]:\n"
            "        await asyncio.sleep(0.05)\n"
            "await _form('type', lambda t: t.type_text('#t', 'hello'))\n"
            "await _form('select', lambda t: t.select_option('#s', 'two'))\n"
            f"page = await browser.open('http://127.0.0.1:{ports[0]}/drag')\n"
            "await page.drag('#src', '#z')\n"
            "print(f\"mounted|{await page.js('[downs, drops]')}\")\n"
            "await page.close()\n"
            "from repld.browser import inject as _inj\n"
            "_call, _checks, _stalled, _during = _inj.call_engine, 0, {2}, {}\n"
            "async def _stalling(tab, fn, *a, **kw):\n"
            "    global _checks\n"
            "    if fn is _inj._ACTIONABLE_FN:\n"
            "        _checks += 1\n"
            "        if _checks in _during: await _during[_checks]()\n"
            "        if _checks in _stalled: await asyncio.sleep(60)\n"
            "    return await _call(tab, fn, *a, **kw)\n"
            f"page = await browser.open('http://127.0.0.1:{ports[0]}/drop')\n"
            "_inj.call_engine = _stalling\n"
            "try:\n"
            "    try: await page.drag('#src', '#z')\n"
            "    except RuntimeError as e: print(f'slow-drag-error|{e}')\n"
            "    print(f\"slow-drag|{_checks}|{await page.js('[downs, drops]')}\")\n"
            "    _checks, _stalled = 0, {1}\n"
            "    try: await page.click('#src')\n"
            "    except RuntimeError as e: print(f'slow-click|{e}')\n"
            "    _checks, _stalled = 0, {2, 3}\n"
            "    await page.js('downs = 0')\n"
            "    try: await page.drag('#src', '#z')\n"
            "    except RuntimeError as e: print(f\"slow-drag-fails|{await page.js('downs')}|{e}\")\n"
            "    await page.close()\n"
            "    for name in ('reveal', 'moving'):\n"
            f"        page = await browser.open(f'http://127.0.0.1:{ports[0]}/{{name}}')\n"
            "        _checks, _stalled = 0, {2}\n"
            "        try: r = await page.drag('#src', '#z')\n"
            "        except RuntimeError as e: r = e\n"
            "        print(f\"slow-{name}|{await page.js('[downs, window.drops]')}|{r}\")\n"
            "        await page.close()\n"
            "    for kind in ('oopif', 'inproc'):\n"
            f"        page = await browser.open(f'http://127.0.0.1:{ports[0]}/top-{{kind}}')\n"
            "        t = await _frame() if kind == 'oopif' else page\n"
            "        _checks, _stalled = 0, {1}\n"
            "        try: await t.click('#b')\n"
            "        except RuntimeError as e: print(f'slow-frame-{kind}|{e}')\n"
            "        if kind == 'inproc':\n"
            "            _checks, _stalled = 0, {2}\n"
            "            try: await page.drag('#src', '#b')\n"
            "            except RuntimeError as e: print(f'slow-frame-drag-error|{e}')\n"
            "            print(f\"slow-frame-drag|{_checks}|{await page.js('downs')}\")\n"
            "        await page.close()\n"
            "        while kind == 'oopif' and t._chrome_target_id in [k._chrome_target_id for k in browser.tabs]:\n"
            "            await asyncio.sleep(0.05)\n"
            "finally: _inj.call_engine = _call\n"
            "def _waits(): return sum(k.get_name() == 'repld-actionable' for k in asyncio.all_tasks())\n"
            f"page = await browser.open('http://127.0.0.1:{ports[0]}/clipped-oopif')\n"
            "t = await _frame()\n"
            "job = asyncio.create_task(t.click('#b'))\n"
            "await asyncio.sleep(1.2)\n"
            "before = _waits()\n"
            "job.cancel()\n"
            "await asyncio.wait({job})\n"
            "print(f'cancel|{before}|{_waits()}|{job.cancelled()}')\n"
            "await page.close()\n"
            f"await browser.detach({pattern!r})\n"
        )
        rows = dict(re.findall(r"^([\w-]+)\|(.*)$", out, re.MULTILINE))
        assert_true(
            rows.get("type", "").startswith("True|")
            and rows["type"].endswith("'hello']"),
            f"typing in a frame below the fold lands in under 2 s ({out!r})",
        )
        assert_true(
            rows.get("select") == "True|['two']",
            f"selecting in a frame below the fold lands once in under 2 s ({out!r})",
        )
        assert_true(
            rows.get("mounted") == "[1, 1]",
            f"a drag to a target its press mounts is one press, one drop ({out!r})",
        )
        # Check 1 is the source, 2 the stalled target, 3 the target after the press.
        assert_true(
            rows.get("slow-drag") == "3|[1, 1]",
            f"a drag whose target check got no frame presses and drops once ({out!r})",
        )
        assert_true(
            "may be painting very slowly" in rows.get("slow-click", ""),
            f"a click on a page that gave no frame says it may be slow ({out!r})",
        )
        assert_true(
            rows.get("slow-drag-fails", "").startswith("0|")
            and "may be painting very slowly" in rows["slow-drag-fails"],
            f"a drag whose target never gets a frame fails before the press ({out!r})",
        )
        for kind in ("oopif", "inproc"):
            assert_true(
                "may be painting very slowly" in rows.get(f"slow-frame-{kind}", ""),
                f"a click in a visible {kind} frame that gave no frame says it may"
                f" be slow, not clipped ({out!r})",
            )
        assert_true(
            rows.get("slow-reveal", "").startswith("[1, 1]|"),
            f"a drag after a stalled check to a target its press shows presses"
            f" and drops once ({out!r})",
        )
        assert_true(
            rows.get("slow-moving", "").startswith("[0, None]|")
            and "not stable" in rows["slow-moving"],
            f"a drag after a stalled check to a moving target fails unpressed ({out!r})",
        )
        # Check 1 is the source, 2 the stalled target, 3 the target again.
        assert_true(
            rows.get("slow-frame-drag") == "3|1",
            f"a drag to a visible frame whose check got no frame presses ({out!r})",
        )
        assert_true(
            rows.get("cancel") == "1|0|True",
            f"a click cancelled mid-wait takes its engine call with it ({out!r})",
        )

        # Check 2 is the stalled target. The twin comes during it, since check 3
        # follows the second lookup; the other two come as check 3 starts. The
        # dialog closes once check 3 has failed on it: left open, it would refuse
        # a wrong press too, and `downs` would prove nothing.
        out = h.exec(
            "async def _twin(): await page.js('z.after(z.cloneNode())')\n"
            "async def _gone(): await page.js('setTimeout(()=>z.remove(),300)')\n"
            "async def _dialog():\n"
            "    page._session._open_dialog = {'type': 'alert', 'message': 'hi'}\n"
            "    asyncio.get_running_loop().call_soon(setattr, page._session, '_open_dialog', None)\n"
            "_inj.call_engine = _stalling\n"
            "try:\n"
            "    for name, path, to, during in (\n"
            "        ('twin', 'drop', '.z', {2: _twin}),\n"
            "        ('gone', 'moving', '#z', {3: _gone}),\n"
            "        ('dialog', 'drop', '#z', {3: _dialog}),\n"
            "        ('frame', 'reveal-frame', '#z', {}),\n"
            "    ):\n"
            f"        page = await browser.open(f'http://127.0.0.1:{ports[0]}/{{path}}')\n"
            "        _checks, _stalled, _during = 0, {2}, during\n"
            "        try: r = await page.drag('#src', to)\n"
            "        except RuntimeError as e: r = f'{type(e).__name__}: {e}'\n"
            "        await asyncio.sleep(0.2)\n"
            "        print(f\"{name}|{await page.js('[downs, msgs]')}|{r}\")\n"
            "        await page.close()\n"
            "finally: _inj.call_engine = _call\n"
        )
        rows = dict(re.findall(r"^([\w-]+)\|(.*)$", out, re.MULTILINE))
        for name, error in (
            ("twin", "AmbiguousSelectorError"),
            ("gone", "detached from the DOM mid-action"),
            ("dialog", "DialogPendingError"),
        ):
            assert_true(
                rows.get(name, "").startswith("[0, []]|") and error in rows[name],
                f"a drag after a stalled check fails unpressed on {name} ({out!r})",
            )
        assert_true(
            rows.get("frame", "").startswith("[1, ['drop']]|"),
            f"a drag after a stalled check to a frame's target its press shows"
            f" presses and drops once ({out!r})",
        )
        print("  ✓ unrendered frame: below the fold the click lands, else it says why")
    finally:
        h.close()
        for srv in servers:
            srv.shutdown()
            srv.server_close()


def phase_6_click_round_trips(kernel: Kernel) -> None:
    """A warm `tab.click(selector)` is six awaited round trips, not eight.

    Over a WAN every awaited hop is a full RTT, so the count is the latency.
    The front probe (`document.visibilityState`) and the child-frame tree are
    sent alongside the top frame's own resolve and answered in order by
    Chrome, so the three share one hop. A batch here is a send issued while
    nothing is pending; the 20 ms hold on the socket keeps an early answer
    from splitting a pipelined pair, which would miscount on a fast local
    Chrome without saying why.
    """
    _check_chrome("phase 6 click round trips")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab(
            '<button id=tgt onclick="window.hit=(window.hit||0)+1">Go</button>'
        )
        out = h.exec(
            "import asyncio\n"
            f"_t = await browser.get({tid!r})\n"
            "_bs = _t._session.browser_session\n"
            "await _t.click('#tgt')  # cold: engine injection\n"
            "_batches = []\n"
            "_orig_once = _bs._execute_once\n"
            "async def _counting(method, params=None, session_id=None, timeout=30):\n"
            "    if not _bs._pending: _batches.append([])\n"
            "    _batches[-1].append(method)\n"
            "    return await _orig_once(method, params, session_id, timeout)\n"
            "_orig_send = _bs._ws.send\n"
            "async def _slow_send(payload):\n"
            "    await asyncio.sleep(0.02); await _orig_send(payload)\n"
            "_bs._execute_once = _counting\n"
            "_bs._ws.send = _slow_send\n"
            "try:\n"
            "    await _t.click('#tgt')\n"
            "finally:\n"
            "    _bs._execute_once = _orig_once\n"
            "    del _bs._ws.send\n"
            "print('HIT', await _t.js('window.hit'))\n"
            "print('BATCHES', len(_batches), _batches)\n"
        )
        assert_true("HIT 2" in out, f"both clicks landed (got {out!r})")
        m = re.search(r"BATCHES (\d+) (\[.*\])", out)
        assert_true(m is not None, f"the exec reported its batches (got {out!r})")
        assert m is not None
        n, batches = int(m.group(1)), ast.literal_eval(m.group(2))
        assert_true(
            n <= 6,
            f"a warm click is at most 6 awaited round trips (got {n}: {batches})",
        )
        first = batches[0]
        assert_true(
            "Runtime.evaluate" in first
            and "Page.getFrameTree" in first
            and "Runtime.callFunctionOn" in first,
            f"the front probe, frame tree and top-frame resolve share the first hop (got {first})",
        )
        print(
            f"  ✓ warm click: {n} awaited round trips; probe + frame tree + resolve pipelined"
        )
    finally:
        h.close()


def phase_6_renderer_busy(kernel: Kernel) -> None:
    """A page-served command that times out while the browser answers names
    the page as the cause, and `tab.js(timeout=)` bounds the wait.

    Seen live on web.teamviewer.com: its WebAssembly client froze the main
    thread for 12-20 s after every load, and `tab.js()` had no shorter bound
    and no way to say the page, not the connection, was stuck. Here a 3 s
    spin stands in for the freeze.
    """
    _check_chrome("phase 6 renderer busy")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab("<p>busy</p>")
        out = h.exec(
            "import asyncio\n"
            f"_t = await browser.get({tid!r})\n"
            "await _t.js('setTimeout(() => { const e = performance.now();"
            " while (performance.now() - e < 3000) {} }, 0)', await_promise=False)\n"
            "await asyncio.sleep(0.1)\n"
            "import time; _t0 = time.monotonic()\n"
            "try:\n"
            "    await _t.js('1', timeout=1)\n"
            "    print('NO ERROR')\n"
            "except TimeoutError as exc:\n"
            "    print('ERR', type(exc).__name__, f'{time.monotonic() - _t0:.1f}', exc)\n"
            "await asyncio.sleep(3)\n"
            "print('AFTER', await _t.js('1 + 1'))\n"
        )
        assert_true(
            "ERR RendererBusyError" in out,
            f"a busy page raises RendererBusyError (got {out!r})",
        )
        assert_true(
            "not responding" in out and "not the connection" in out,
            f"the error blames the page's main thread (got {out!r})",
        )
        m = re.search(r"ERR RendererBusyError (\d+\.\d)", out)
        assert_true(
            m is not None and float(m.group(1)) < 2.5,
            f"timeout=1 bounds the wait (got {out!r})",
        )
        assert_true(
            "AFTER 2" in out, f"the page answers again once its spin ends (got {out!r})"
        )
        print(
            "  ✓ busy renderer: timeout= bounds js(), RendererBusyError names the page"
        )
    finally:
        h.close()


def phase_6_captcha(kernel: Kernel) -> None:
    """A captcha is named in the observation and the tree, read as state
    changes, and its solving reaches the cell that handed it off.

    The fixture is a reCAPTCHA v2 skeleton: the anchor and bframe iframes
    point at a refused local port (only their `src` matters), the response
    textarea and the sitekey container are the real names. No vendor script
    runs; the fingerprint is the whole contract.
    """
    _check_chrome("phase 6 captcha")
    h = _BridgeHarness(kernel)
    page = (
        "<div class=g-recaptcha data-sitekey=k1></div>"
        "<iframe id=anchor src='http://127.0.0.1:9/recaptcha/api2/anchor?k=k1'"
        " style='width:300px;height:78px;border:0'></iframe>"
        "<div id=bwrap style='visibility:hidden'><iframe id=bframe"
        " src='http://127.0.0.1:9/recaptcha/api2/bframe' style='width:400px;height:580px'></iframe></div>"
        "<textarea name=g-recaptcha-response style='display:none'></textarea>"
        "<button id=go onclick='window.n=(window.n||0)+1'>Submit</button>"
    )
    try:
        tid = h.open_tab(page)
        resp = h.tool("browser_click", {"target": tid, "selector": "#go"})
        text = content_text(resp)
        assert_true(
            "captcha: reCAPTCHA v2 → unsolved; needs a human" in text,
            f"the click's observation names the unsolved captcha ({text[:300]!r})",
        )
        tree = content_text(h.tool("browser_tree", {"target": tid}))
        assert_true(
            tree.rstrip().endswith(
                "needs a human, hand off and await tab.wait_captcha()"
            ),
            f"browser_tree ends with the captcha line ({tree[-200:]!r})",
        )
        out = h.exec(
            "import asyncio\n"
            f"_t = await browser.get({tid!r})\n"
            "_c0 = await _t.captchas()\n"
            "await _t.js(\"document.getElementById('bwrap').style.visibility='visible'\")\n"
            "_c1 = await _t.captchas()\n"
            "await _t.click('#go')  # the cell acts, so the solved push is owed to it\n"
            "async def _solve():\n"
            "    await asyncio.sleep(1.5)\n"
            "    await _t.js(\"document.querySelector('[name=g-recaptcha-response]').value='tok'\")\n"
            "_s = asyncio.ensure_future(_solve())\n"
            "_c2 = await _t.wait_captcha(timeout=10)\n"
            "await _s\n"
            "await asyncio.sleep(2.5)\n"
            "print('CAP', [(c.vendor, c.state, c.visible, c.sitekey) for c in _c0],"
            " [c.state for c in _c1], [c.state for c in _c2])",
            timeout=30,
        )
        assert_true(
            "CAP [('recaptcha_v2', 'unsolved', True, 'k1')] ['challenge'] ['solved']"
            in out,
            f"captchas(): unsolved with its sitekey, challenge once the bframe shows, solved once the token lands ({out!r})",
        )
        h.b.wait_notification(
            "notifications/claude/channel",
            kind="captcha",
            where=lambda m: (
                m["params"].get("meta", {}).get("state") == "solved"
                and tid in m["params"]["content"]
            ),
            timeout=5,
        )
        print(
            "  ✓ captcha: named in observation and tree; states track the page; solved push reaches the cell"
        )
    finally:
        h.close()


def phase_6_dialog_policy(_kernel: Kernel) -> None:
    """`_handle_dialog`'s accept/reject decision, in isolation — no Chrome.

    A real confirm()/beforeunload dialog is flaky to trigger deterministically
    (beforeunload in particular needs a prior user gesture Chrome won't grant
    headlessly), so the policy itself is exercised directly against a fake
    CDPSession, and only the end-to-end hang-fix is proven live below.
    """

    class _Cdp:
        def __init__(
            self,
            *,
            pinned: bool = False,
            guard_unload: bool = True,
            mode: str = "agent",
            taken: bool = False,
            in_action: bool = False,
            depth: int = 0,
        ) -> None:
            self.port = 9222
            self.chrome_target_id = "abcdef123456"
            self.mode = mode
            self.taken = taken
            self.in_action = in_action or depth > 0
            self._action_depth = depth
            self.last_caller = None
            self.route_to: object | None = None
            self._pinned = pinned
            self._pin_guard_unload = guard_unload
            self._dialog_policy: dict | None = None
            self._dialog_log: list[dict] = []
            self.window_call = None
            self._open_dialog: dict | None = None
            self._dialog_waiters: set = set()
            self.sent: list[dict] = []

        async def execute(self, method: str, params: dict | None = None) -> dict:
            self.sent.append(params or {})
            return {}

    from repld.browser.cdp import (
        CDPSession,
        DialogPendingError,
        _handle_dialog,
        _record_dialog_closed,
    )

    async def _run() -> None:
        # alert: only one option, always accepted.
        cdp = _Cdp()
        await _handle_dialog(cdp, {"type": "alert", "message": "Done"})  # type: ignore[arg-type]
        assert_eq(cdp.sent[-1], {"accept": True}, "alert() accepts")
        assert_eq(cdp._dialog_log[-1]["source"], "auto", "alert logged as auto")

        # confirm: rejected by default.
        cdp = _Cdp()
        await _handle_dialog(cdp, {"type": "confirm", "message": "Sure?"})  # type: ignore[arg-type]
        assert_eq(cdp.sent[-1], {"accept": False}, "confirm() rejects by default")

        # prompt: rejected by default.
        cdp = _Cdp()
        await _handle_dialog(cdp, {"type": "prompt", "message": "Name?"})  # type: ignore[arg-type]
        assert_eq(cdp.sent[-1], {"accept": False}, "prompt() rejects by default")

        # beforeunload: accepted when not pinned.
        cdp = _Cdp()
        await _handle_dialog(cdp, {"type": "beforeunload", "message": ""})  # type: ignore[arg-type]
        assert_eq(cdp.sent[-1], {"accept": True}, "beforeunload accepts when unpinned")

        # beforeunload: rejected on a pin with guard_unload=True.
        cdp = _Cdp(pinned=True, guard_unload=True)
        await _handle_dialog(cdp, {"type": "beforeunload", "message": ""})  # type: ignore[arg-type]
        assert_eq(
            cdp.sent[-1], {"accept": False}, "beforeunload rejects — pin's guard wins"
        )

        # beforeunload on an idle pinned tab: the human's own close, theirs to answer.
        unload = {"type": "beforeunload", "message": "", "hasBrowserHandler": True}
        cdp = _Cdp(pinned=True)
        await _handle_dialog(cdp, unload)  # type: ignore[arg-type]
        assert_eq(cdp.sent, [], "idle pinned tab: Leave/Stay left to the human")
        for depth, taken in ((1, False), (0, True)):
            cdp = _Cdp(pinned=True, depth=depth, taken=taken)
            await _handle_dialog(cdp, unload)  # type: ignore[arg-type]
            assert_eq(
                cdp.sent[-1], {"accept": False}, f"pin rejects at {depth=} {taken=}"
            )

        # beforeunload: still accepted on a pin with guard_unload=False.
        cdp = _Cdp(pinned=True, guard_unload=False)
        await _handle_dialog(cdp, {"type": "beforeunload", "message": ""})  # type: ignore[arg-type]
        assert_eq(
            cdp.sent[-1],
            {"accept": True},
            "beforeunload accepts — guard_unload=False opts out",
        )

        # A pre-armed policy overrides the default once, then is consumed.
        cdp = _Cdp()
        cdp._dialog_policy = {"accept": True, "promptText": "Bob"}
        await _handle_dialog(cdp, {"type": "prompt", "message": "Name?"})  # type: ignore[arg-type]
        assert_eq(
            cdp.sent[-1],
            {"accept": True, "promptText": "Bob"},
            "pre-armed policy accepts with the given prompt text",
        )
        assert_eq(cdp._dialog_policy, None, "pre-arm is consumed after one dialog")
        assert_eq(cdp._dialog_log[-1]["source"], "pre-armed", "logged as pre-armed")

        # Shared tab with a native dialog UI: left to the human, not answered.
        cdp = _Cdp(mode="shared")
        waiter = asyncio.get_running_loop().create_future()
        cdp._dialog_waiters.add(waiter)
        await _handle_dialog(
            cdp,  # type: ignore[arg-type]
            {"type": "confirm", "message": "Delete?", "hasBrowserHandler": True},
        )
        assert_eq(cdp.sent, [], "shared tab: dialog with a browser handler unanswered")
        assert_true(
            cdp._open_dialog is not None and cdp._open_dialog["type"] == "confirm",
            "shared tab: dialog tracked open",
        )
        assert_eq(cdp._dialog_log[-1]["source"], "human", "logged as the human's")
        assert_true(waiter.done(), "shared tab: in-flight commands are woken")
        _record_dialog_closed(cdp, {"result": True, "userInput": ""})  # type: ignore[arg-type]
        assert_eq(cdp._open_dialog, None, "closed event clears the open dialog")
        assert_eq(
            cdp._dialog_log[-1]["accepted"], True, "closed event fills the answer"
        )

        # Shared tab, no browser handler: only CDP can answer.
        cdp = _Cdp(mode="shared")
        await _handle_dialog(cdp, {"type": "confirm", "message": "Sure?"})  # type: ignore[arg-type]
        assert_eq(cdp.sent[-1], {"accept": False}, "shared, no handler: auto policy")

        # Shared tab, pre-armed: explicit agent intent still answers.
        cdp = _Cdp(mode="shared")
        cdp._dialog_policy = {"accept": True}
        await _handle_dialog(
            cdp,  # type: ignore[arg-type]
            {"type": "confirm", "message": "Sure?", "hasBrowserHandler": True},
        )
        assert_eq(cdp.sent[-1], {"accept": True}, "shared + pre-arm: answered")
        assert_eq(cdp._open_dialog, None, "shared + pre-arm: nothing left open")

        # An open() tab with no agent action in flight is the human's too:
        # only a take()n tab, or the action window, answers for them.
        cdp = _Cdp(mode="agent")
        await _handle_dialog(
            cdp,  # type: ignore[arg-type]
            {"type": "confirm", "message": "Sure?", "hasBrowserHandler": True},
        )
        assert_eq(cdp.sent, [], "idle open() tab: dialog left to the human")
        cdp = _Cdp(mode="agent", taken=True)
        await _handle_dialog(
            cdp,  # type: ignore[arg-type]
            {"type": "confirm", "message": "Sure?", "hasBrowserHandler": True},
        )
        assert_eq(cdp.sent[-1], {"accept": False}, "taken tab: auto policy")
        # Inside the window the receipt carries the outcome, so no push is made.
        import repld.browser.cdp as _cdp_mod

        collected: list[str] = []
        real_push = _cdp_mod.push_channel
        _cdp_mod.push_channel = lambda text, *a, **k: collected.append(text)  # type: ignore[assignment]
        try:
            cdp = _Cdp(mode="shared", depth=1)
            await _handle_dialog(
                cdp,  # type: ignore[arg-type]
                {"type": "confirm", "message": "Sure?", "hasBrowserHandler": True},
            )
            assert_eq(cdp.sent[-1], {"accept": False}, "in action: auto policy")
            assert_eq(collected, [], "in action: the receipt carries it, no push")
            # The grace tail only routes: a timer-fired dialog after the
            # span is the human's, and the tail's origin hears it is waiting.
            cdp = _Cdp(mode="shared", in_action=True)
            cdp.route_to = object()
            await _handle_dialog(
                cdp,  # type: ignore[arg-type]
                {"type": "confirm", "message": "Sure?", "hasBrowserHandler": True},
            )
            assert_eq(cdp.sent, [], "grace tail: dialog left to the human")
            assert_eq(
                len(collected), 1, "grace tail: the waiting push reaches the tail"
            )
            assert_true("waiting for the human" in collected[-1], "named as waiting")
            collected.clear()
            cdp = _Cdp(mode="shared")
            await _handle_dialog(cdp, {"type": "confirm", "message": "Sure?"})  # type: ignore[arg-type]
            assert_eq(collected, [], "no claim: the reject is dropped, not broadcast")
            cdp = _Cdp(mode="shared")
            cdp.route_to = object()                                             # a live claim
            await _handle_dialog(cdp, {"type": "confirm", "message": "Sure?"})  # type: ignore[arg-type]
            assert_eq(
                len(collected), 1, "outside a window the reject pushes to the claim"
            )
        finally:
            _cdp_mod.push_channel = real_push

        # A renderer-bound command in flight when a human dialog opens is
        # abandoned (not left to the 30s timeout), and the wait leaves no trace.
        cdp = _Cdp(mode="shared")
        cdp._open_dialog = {"type": "confirm", "message": "Sure?"}
        never: asyncio.Future = asyncio.get_running_loop().create_future()

        async def _hang() -> dict:
            return await never

        racing = asyncio.ensure_future(CDPSession._race_dialog(cdp, _hang()))  # type: ignore[arg-type]
        await asyncio.sleep(0)
        for waiter in list(cdp._dialog_waiters):
            waiter.set_result(None)
        try:
            await racing
            raised = False
        except DialogPendingError:
            raised = True
        assert_true(raised, "in-flight command aborts with DialogPendingError")
        assert_eq(cdp._dialog_waiters, set(), "and the waiter is deregistered")

        async def _quick() -> dict:
            return {"ok": 1}

        assert_eq(
            await CDPSession._race_dialog(cdp, _quick()),  # type: ignore[arg-type]
            {"ok": 1},
            "a command that finishes first returns normally",
        )

    asyncio.run(_run())
    print("  ✓ dialog policy: defaults, pin guard, pre-arm, shared-tab hand-off")


def phase_6_dialog(kernel: Kernel) -> None:
    """A click that opens a native confirm() completes instantly instead of
    hanging for the watchdog's full timeout — the actual regression this
    covers — and the reject/pre-arm/accept round trip lands on the real page.
    """
    _check_chrome("phase 6 dialog")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab(
            "<button id=del onclick=\"if(confirm('Delete?'))"
            " this.textContent='Deleted'\">Delete</button>"
            "<button id=al onclick=\"alert('Done');"
            " this.textContent='Alerted'\">Alert</button>"
        )

        # confirm() rejects by default — the call errors, naming the dialog,
        # instead of returning a receipt for an action the page declined.
        started = time.monotonic()
        resp = h.tool("browser_click", {"target": tid, "selector": "#del"})
        elapsed = time.monotonic() - started
        assert_true(
            elapsed < 5, f"click returned promptly, not after a hang ({elapsed:.1f}s)"
        )
        msg = _tool_error_text(resp)
        assert_true(
            "confirm" in msg and "Delete?" in msg and "browser_dismiss_dialog" in msg,
            f"rejected confirm() errors, naming the dialog (got {msg!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('TEXT', await _t.js('document.getElementById(\"del\").textContent'))"
        )
        assert_true(
            "TEXT Delete" in out,
            f"declined confirm() left the page unchanged ({out!r})",
        )

        # Pre-arm accept, then repeat — this time confirm() returns true.
        resp = h.tool("browser_dismiss_dialog", {"target": tid, "accept": True})
        assert_true(
            "accept" in content_text(resp),
            "pre-arm call confirms the armed outcome",
        )
        resp = h.tool("browser_click", {"target": tid, "selector": "#del"})
        text = content_text(resp)
        assert_true(
            text.splitlines()[0].startswith("clicked:"),
            f"pre-armed accept returns a normal receipt (got {text[:200]!r})",
        )
        assert_true(
            "dialog: confirm 'Delete?' → accepted (pre-armed)" in text,
            f"observation names the pre-armed accept (got {text[:400]!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('TEXT', await _t.js('document.getElementById(\"del\").textContent'))"
        )
        assert_true(
            "TEXT Deleted" in out, f"accepted confirm() let the page proceed ({out!r})"
        )

        # alert() has no other option — always accepts, never errors.
        resp = h.tool("browser_click", {"target": tid, "selector": "#al"})
        text = content_text(resp)
        assert_true(
            text.splitlines()[0].startswith("clicked:"),
            f"alert() click returns a normal receipt (got {text[:200]!r})",
        )
        assert_true(
            "dialog: alert 'Done' → accepted (auto)" in text,
            f"observation names the auto-accepted alert (got {text[:400]!r})",
        )
        print("  ✓ dialog: confirm rejects + errors, pre-arm accepts, alert is silent")

        # The same guarantee applies to a raw tab.click() from exec/gists,
        # not just the browser_click MCP wrapper — the gap Tab._ensure_front's
        # own dialog check (not just browser_dispatch's) exists to close.
        out = h.exec(f"_t = await browser.get({tid!r})\nawait _t.click('#del')")
        assert_true(
            "confirm" in out and "Delete?" in out and "browser_dismiss_dialog" in out,
            f"raw tab.click() also raises on a rejected confirm() (got {out[:400]!r})",
        )
        h.tool("browser_dismiss_dialog", {"target": tid, "accept": True})
        out = h.exec(
            f"_t = await browser.get({tid!r})\nprint((await _t.click('#del')).line)"
        )
        assert_true(
            "clicked:" in out,
            f"pre-armed accept via raw tab.click() returns normally (got {out[:400]!r})",
        )
        print("  ✓ dialog: raw tab.click() (exec/gist path) carries the same guarantee")
    finally:
        h.close()


def phase_6_filechooser_policy(_kernel: Kernel) -> None:
    """`_record_filechooser_opened`/`_handle_filechooser`'s resolve/leave-open
    decision, in isolation — no Chrome. The interception itself is proven
    live in phase_6_filechooser.

    Split across two functions on purpose (see `_record_filechooser_opened`'s
    docstring): the unresolved path is synchronous, called directly from
    `_handle_event`, not through `bg.spawn` like the pre-armed path — closes
    a real race against `Tab._ensure_front`'s post-click check.
    """

    class _Cdp:
        def __init__(self) -> None:
            self.port = 9222
            self.chrome_target_id = "abcdef123456"
            self._filechooser_policy: dict | None = None
            self._filechooser_pending: dict | None = None
            self._filechooser_log: list[dict] = []
            self.mode = "agent"
            self.taken = False
            self._action_depth = 1  # inside the click's window, the usual case
            self.in_action = True
            self.last_caller = None
            self.route_to = None
            self.intercepts: list[bool] = []
            self.sent: list[dict] = []

        @property
        def intercepting(self) -> bool:
            return self.taken or (self.mode == "agent" and self._action_depth > 0)

        async def execute(self, method: str, params: dict | None = None) -> dict:
            self.sent.append(params or {})
            return {}

        async def intercept_file_chooser(self, enabled: bool) -> None:
            self.intercepts.append(enabled)

    from repld.browser.cdp import _handle_filechooser, _record_filechooser_opened

    async def _run() -> None:
        # No pre-arm: nothing is sent, the chooser is tracked as pending and
        # logged unresolved — there is no default file selection to guess.
        cdp = _Cdp()
        _record_filechooser_opened(cdp, {"backendNodeId": 42, "mode": "selectSingle"})  # type: ignore[arg-type]
        assert_eq(cdp.sent, [], "no CDP command sent when nothing is pre-armed")
        assert_eq(
            (cdp._filechooser_pending or {}).get("backend_node_id"),
            42,
            "left-open chooser tracked as pending",
        )
        assert_eq(cdp._filechooser_log[-1]["resolved"], False, "logged as unresolved")

        # Shared tab: pending so set_files still works, but never logged
        # unresolved -- the human's picker is open, the agent's click is fine.
        cdp = _Cdp()
        cdp.mode = "shared"
        _record_filechooser_opened(cdp, {"backendNodeId": 5, "mode": "selectSingle"})  # type: ignore[arg-type]
        assert_eq(cdp._filechooser_log, [], "shared tab: nothing logged unresolved")
        assert_eq(
            cdp._filechooser_pending is not None, True, "shared tab: still pending"
        )

        # An open() tab between actions is not intercepting: the human's
        # picker opened, same as a shared tab; take() holds the intercept.
        cdp = _Cdp()
        cdp._action_depth = 0
        _record_filechooser_opened(cdp, {"backendNodeId": 5, "mode": "selectSingle"})  # type: ignore[arg-type]
        assert_eq(
            cdp._filechooser_log, [], "idle open() tab: native picker, not logged"
        )
        cdp.taken = True
        _record_filechooser_opened(cdp, {"backendNodeId": 5, "mode": "selectSingle"})  # type: ignore[arg-type]
        assert_eq(cdp._filechooser_log[-1]["resolved"], False, "taken: intercepted")

        # Picker API (no backendNodeId): nothing set_files could answer.
        cdp = _Cdp()
        _record_filechooser_opened(cdp, {"mode": "selectSingle"})  # type: ignore[arg-type]
        assert_eq(cdp._filechooser_pending, None, "node-less chooser not pending")
        assert_eq(cdp._filechooser_log, [], "node-less chooser not logged")

        # Pre-armed: resolved via DOM.setFileInputFiles, consumed, logged.
        cdp = _Cdp()
        cdp._filechooser_policy = {"paths": ["/tmp/a.jpg"]}
        await _handle_filechooser(cdp, {"backendNodeId": 7, "mode": "selectMultiple"})  # type: ignore[arg-type]
        assert_eq(
            cdp.sent[-1],
            {"files": ["/tmp/a.jpg"], "backendNodeId": 7},
            "pre-armed policy resolves via DOM.setFileInputFiles",
        )
        assert_eq(
            cdp._filechooser_policy, None, "pre-arm is consumed after one chooser"
        )
        assert_eq(
            cdp._filechooser_pending, None, "resolved chooser isn't tracked as pending"
        )
        assert_eq(cdp._filechooser_log[-1]["resolved"], True, "logged as resolved")
        assert_eq(cdp.intercepts, [], "agent tab: interception stays on")

        # Shared tab: expect_file_chooser() intercepted this one picker only.
        cdp = _Cdp()
        cdp.mode = "shared"
        cdp._filechooser_policy = {"paths": ["/tmp/a.jpg"]}
        await _handle_filechooser(cdp, {"backendNodeId": 7, "mode": "selectSingle"})  # type: ignore[arg-type]
        assert_eq(cdp.intercepts, [False], "shared tab: interception dropped again")
        assert_eq(
            cdp._filechooser_log[-1]["source"], "pre-armed", "logged as pre-armed"
        )

    asyncio.run(_run())
    print(
        "  ✓ filechooser policy: no pre-arm leaves it open+pending, pre-arm resolves it"
    )


def phase_6_filechooser(kernel: Kernel) -> None:
    """Clicking a real <input type=file>-backed control fires
    Page.fileChooserOpened instead of opening a native OS picker — the
    confirmed live-repro regression this covers (see TODO.md's file-upload
    torture case) — and the resolve/pre-arm round trip lands on the real page.
    """
    _check_chrome("phase 6 filechooser")
    import pathlib

    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab(
            "<input type=file id=f style=display:none>"
            "<button id=go onclick=\"document.getElementById('f').click()\">Pick</button>"
            "<div id=out></div>"
            "<script>document.getElementById('f').addEventListener('change', e => "
            "document.getElementById('out').textContent = "
            "Array.from(e.target.files).map(x=>x.name).join(','))</script>"
        )

        # No pre-arm: the click opens the chooser and leaves it unresolved —
        # the click itself errors, naming the fix, instead of returning a
        # receipt for a state CDP couldn't otherwise see at all.
        resp = h.tool("browser_click", {"target": tid, "selector": "#go"})
        msg = _tool_error_text(resp)
        assert_true(
            "file chooser" in msg and "tab.set_files" in msg,
            f"unresolved file chooser errors, naming the fix (got {msg!r})",
        )

        # Resolve the one still open.
        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(b"hello")
            tmp_path = f.name
        try:
            resp = h.tool("browser_set_files", {"target": tid, "paths": [tmp_path]})
            text = content_text(resp)
            assert_true(
                f"1 file(s) set on {tid}" in text,
                f"set_files reports the count (got {text[:200]!r})",
            )
            out = h.exec(
                f"_t = await browser.get({tid!r})\n"
                "print('TEXT', await _t.js('document.getElementById(\"out\").textContent'))"
            )
            assert_true(
                pathlib.Path(tmp_path).name in out,
                f"the input actually received the file ({out!r})",
            )
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)
        print(
            "  ✓ filechooser: unresolved click errors, set_files resolves it after the fact"
        )

        # Pre-arm accept, then repeat — this time the click resolves inline.
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
            f.write(b"fake")
            tmp_path2 = f.name
        try:
            resp = h.tool(
                "browser_expect_file_chooser", {"target": tid, "paths": [tmp_path2]}
            )
            assert_true(
                "will receive 1 file" in content_text(resp),
                "pre-arm call confirms the armed outcome",
            )
            resp = h.tool("browser_click", {"target": tid, "selector": "#go"})
            text = content_text(resp)
            assert_true(
                text.splitlines()[0].startswith("clicked:"),
                f"pre-armed chooser returns a normal receipt (got {text[:200]!r})",
            )
            assert_true(
                "filechooser: mode=selectSingle → 1 file(s) set" in text,
                f"observation names the pre-armed resolve (got {text[:400]!r})",
            )
        finally:
            pathlib.Path(tmp_path2).unlink(missing_ok=True)
        print(
            "  ✓ filechooser: pre-arm resolves the chooser inline, observation names it"
        )

        # Same guarantee via raw exec (no MCP settle step) — the gap that
        # actually shipped: browser_click's settle incidentally gave the
        # synchronously-dispatched Page.fileChooserOpened handler time to
        # log the chooser before browser_dispatch checked; a bare
        # `await tab.click()` has no such wait, so a lagging log update
        # used to let the click return with the chooser silently left open.
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "try:\n"
            "    await _t.click('#go')\n"
            "    print('NO ERROR')\n"
            "except RuntimeError as e:\n"
            "    print('RAISED', e)"
        )
        assert_true(
            "RAISED" in out and "file chooser" in out and "tab.set_files" in out,
            f"raw tab.click() also raises on an unresolved chooser (got {out!r})",
        )
        h.exec(f"_t = await browser.get({tid!r})\nawait _t.set_files([])")
        print(
            "  ✓ filechooser: raw tab.click() (exec/gist path) carries the same guarantee"
        )
    finally:
        h.close()


def phase_6_downloads(kernel: Kernel) -> None:
    """A download is observed, not redirected: `Browser.downloadWillBegin` /
    `downloadProgress` become `download_started` / `download_done` pushes naming
    the file.
    """
    _check_chrome("phase 6 downloads")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab(
            '<a id=d download=repld-dl-test.txt href="data:text/plain,hello">dl</a>'
        )
        h.tool("browser_click", {"target": tid, "selector": "#d"})

        def _named(m: dict) -> bool:
            return m["params"]["meta"].get("filename") == "repld-dl-test.txt"

        for kind in ("download_started", "download_done"):
            n = h.b.wait_notification(
                "notifications/claude/channel", kind=kind, where=_named, timeout=15
            )
            assert_true(
                kind in n["params"]["content"], f"{kind} push names itself ({n!r})"
            )
        print("  ✓ downloads: download_started and download_done pushes name the file")
    finally:
        h.close()


def phase_6_download_routing(kernel: Kernel) -> None:
    """Downloads reach the tab's owner: started, done (which carries no frameId)
    and a download begun inside an iframe all route to A, not to B who drove it."""
    _check_chrome("phase 6 download routing")
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)
    try:
        link = '<a id=d download=NAME href="data:text/plain,hello">dl</a>'
        frame_doc = link.replace("NAME", "repld-dl-frame.txt").replace('"', "&quot;")
        tid = a.open_tab(
            link.replace("NAME", "repld-dl-main.txt")
            + f"<iframe id=f srcdoc='{frame_doc}'></iframe>"
        )

        def _heard(h: _BridgeHarness, kind: str, filename: str, timeout: float) -> bool:
            try:
                h.b.wait_notification(
                    "notifications/claude/channel",
                    kind=kind,
                    where=lambda m: m["params"]["meta"].get("filename") == filename,
                    timeout=timeout,
                )
            except TimeoutError:
                return False
            return True

        for filename, code in (
            ("repld-dl-main.txt", "document.getElementById('d').click()"),
            (
                "repld-dl-frame.txt",
                "document.getElementById('f').contentDocument.getElementById('d').click()",
            ),
        ):
            b.tool("browser_js", {"target": tid, "code": code})
            for kind in ("download_started", "download_done"):
                assert_true(
                    _heard(a, kind, filename, 15), f"{filename}: owner hears {kind}"
                )
                assert_true(
                    not _heard(b, kind, filename, 1),
                    f"{filename}: the driver that is not owner does not hear {kind}",
                )
        print(
            "  ✓ download routing: main-frame and iframe downloads reach the owner only"
        )
    finally:
        a.close()
        b.b.close()


def phase_6_reconnect_push(kernel: Kernel) -> None:
    """A dropped Chrome socket is healed by the next call; only a lost tab is announced."""
    _check_chrome("phase 6 reconnect push")
    a = _BridgeHarness(kernel)
    b = _BridgeHarness(kernel)
    drop = (
        "for _br in list(browser.peek()._browsers.values()):\n"
        "    await _br._session._ws.close()\n"
    )

    def _reconnected(h: _BridgeHarness, timeout: float) -> dict:
        return h.b.wait_notification(
            "notifications/claude/channel", kind="browser_reconnected", timeout=timeout
        )

    try:
        tid = a.open_tab("<p>reconnect</p>")
        a.exec(drop)
        resp = b.tool("browser_js", {"target": tid, "code": "1 + 1"}, timeout=45)
        assert_true("2" in content_text(resp), "the call after a dropped socket works")
        for h, who in ((a, "A"), (b, "B")):
            try:
                n = _reconnected(h, 2)
            except TimeoutError:
                continue
            raise AssertionError(f"{who} heard a full restore ({n!r})")
        print("  ✓ reconnect: a full restore pushes nothing")

        keep = a.open_tab("<p>keep</p>")
        a.open_tab("<p>reconnect-doomed</p>")
        a.exec(drop)
        with urllib.request.urlopen(f"{_cdp()}/json/list", timeout=2) as r:
            doomed = [t["id"] for t in json.load(r) if "reconnect-doomed" in t["url"]]
        assert_true(len(doomed) == 1, f"found the tab to close ({doomed!r})")
        with urllib.request.urlopen(f"{_cdp()}/json/close/{doomed[0]}", timeout=2) as r:
            r.read()
        resp = b.tool("browser_js", {"target": keep, "code": "1 + 1"}, timeout=45)
        assert_true(
            "2" in content_text(resp), "the surviving tab answers after reconnect"
        )
        closed = a.b.wait_notification(
            "notifications/claude/channel", kind="tab_closed", timeout=15
        )
        assert_true(
            "reconnect-doomed" in closed["params"]["content"],
            f"the opener hears the closed tab ({closed!r})",
        )
        for h, who in ((a, "A"), (b, "B")):
            try:
                n = _reconnected(h, 2)
            except TimeoutError:
                continue
            raise AssertionError(f"{who} heard a closed tab as lost ({n!r})")
        print(
            "  ✓ reconnect: a tab closed while down is tab_closed to its owner, not lost"
        )

        failing = a.open_tab("<p>reconnect-fails</p>")
        a.exec(
            "for _br in list(browser.peek()._browsers.values()):\n"
            "    _s = _br._session\n"
            "    _real = _s._reattach_core\n"
            "    async def _flaky(cdp, _real=_real):\n"
            "        if 'reconnect-fails' in cdp.target_info.get('url', ''):\n"
            "            raise RuntimeError('refused')\n"
            "        return await _real(cdp)\n"
            "    _s._reattach_core = _flaky\n"
        )
        try:
            a.exec(drop)
            resp = b.tool("browser_js", {"target": keep, "code": "1 + 1"}, timeout=45)
            assert_true("2" in content_text(resp), "the healthy tab answers")
            for h, who in ((a, "A"), (b, "B")):
                n = _reconnected(h, 15)
                text = n["params"]["content"]
                assert_true(
                    "1 failed to re-attach" in text and failing in text,
                    f"{who} hears which tab failed ({text!r})",
                )
        finally:
            a.exec(
                "for _br in list(browser.peek()._browsers.values()):\n"
                "    del _br._session._reattach_core\n"
            )
        print("  ✓ reconnect: a tab that exists but could not be re-attached is named")
    finally:
        a.close()
        b.b.close()


def phase_6_screencast(kernel: Kernel) -> None:
    """`tab.screencast` streams repaints, acks per frame, and survives a reconnect."""
    _check_chrome("phase 6 screencast")
    h = _BridgeHarness(kernel)
    anim = (
        "<script>setInterval(()=>{document.body.style.background="
        "'rgb('+(Date.now()%256)+',100,150)'},20)</script>"
    )
    try:
        tid = h.open_tab(anim)
        out = h.exec(
            "import asyncio\n"
            f"_t = await browser.get({tid!r})\n"
            "_n = [0]; _first = []\n"
            "def _on(f):\n"
            "    _n[0] += 1\n"
            "    if not _first: _first.append((f.data[:2], f.meta.get('deviceWidth')))\n"
            "_sc = await _t.screencast(_on)\n"
            "await asyncio.sleep(2)\n"
            '_rows = _t._session.query("SELECT COUNT(*) FROM events"'
            " \" WHERE method = 'Page.screencastFrame'\")\n"
            "try:\n"
            "    await _t.screencast(_on)\n"
            "    _twice = 'allowed'\n"
            "except RuntimeError:\n"
            "    _twice = 'refused'\n"
            "print('SC1', _n[0], _first[0][0], _first[0][1] > 0, _rows[0][0], _twice)"
        )
        m = re.search(r"SC1 (\d+) (b'[^']*') (\w+) (\d+) (\w+)", out)
        assert_true(m is not None, f"stream cell printed its summary ({out!r})")
        assert m is not None
        # Chrome stops sending after a few un-acked frames, so a count well past
        # that is the proof that every frame is being acked.
        assert_true(int(m.group(1)) >= 15, f"frames keep flowing: {m.group(1)}")
        assert_eq(m.group(2), "b'\\xff\\xd8'", "frames are JPEGs")
        assert_eq(m.group(3), "True", "frame metadata carries the device width")
        assert_eq(m.group(4), "0", "no frame reaches the event store")
        assert_eq(m.group(5), "refused", "a second stream on one tab is refused")
        print("  ✓ screencast: JPEG frames flow, are acked, never stored; one per tab")

        out = h.exec(
            "import asyncio\n"
            "_before = _n[0]\n"
            "await _t.navigate('data:text/html,'"
            f" + {anim!r} + '<p>second</p>')\n"
            "await asyncio.sleep(1.5)\n"
            "print('SC2', _n[0] - _before >= 5)"
        )
        assert_true("SC2 True" in out, f"frames continue across a navigation ({out!r})")

        out = h.exec(
            "import asyncio\n"
            "await _sc.stop()\n"
            "_n1 = _n[0]; await asyncio.sleep(0.7)\n"
            "print('SC3', _sc.active, _n[0] - _n1 <= 1)"
        )
        assert_true(
            "SC3 False True" in out, f"stop() ends the stream and the frames ({out!r})"
        )
        print("  ✓ screencast: survives navigation, stop() is final")

        out = h.exec(
            "import asyncio\n"
            "_slow = [0]\n"
            "async def _hold(f):\n"
            "    _slow[0] += 1\n"
            "    await asyncio.sleep(0.5)\n"
            "_sc = await _t.screencast(_hold)\n"
            "await asyncio.sleep(3)\n"
            "await _sc.stop()\n"
            "print('SC4', _slow[0])"
        )
        m = re.search(r"SC4 (\d+)", out)
        assert_true(m is not None, f"slow-handler cell printed ({out!r})")
        assert m is not None
        # Handlers run one at a time, so a 0.5 s handler is ~2 fps; Chrome's
        # un-acked window would otherwise let it run three at once.
        assert_true(
            2 <= int(m.group(1)) <= 7, f"slow handler throttles Chrome: {m.group(1)}"
        )

        out = h.exec(
            "import asyncio\n"
            "def _bad(f): raise ValueError('boom')\n"
            "_sc = await _t.screencast(_bad)\n"
            "await asyncio.sleep(1)\n"
            "print('SC5', _sc.errors >= 3, _sc.active)\n"
            "await _sc.stop()"
        )
        assert_true(
            "SC5 True True" in out,
            f"a raising handler is acked, stream goes on ({out!r})",
        )
        print("  ✓ screencast: a slow handler throttles, a raising one does not stall")

        out = h.exec(
            "import asyncio\n"
            "_n[0] = 0\n"
            "_sc = await _t.screencast(_on)\n"
            "await asyncio.sleep(0.5)\n"
            "for _br in list(browser.peek()._browsers.values()):\n"
            "    await _br._session._ws.close()\n"
            "await _t.js('1 + 1')\n"
            "_n1 = _n[0]; await asyncio.sleep(2)\n"
            "print('SC6', _sc.active, _sc.error, _n[0] - _n1 >= 5)",
            timeout=60,
        )
        assert_true(
            "SC6 True None True" in out,
            f"the stream resumes under the new session after a reconnect ({out!r})",
        )
        h.exec("await _sc.stop()")
        print("  ✓ screencast: replayed by _reattach_core after a dropped socket")
    finally:
        h.close()


def phase_6_click_point(kernel: Kernel) -> None:
    """click('x,y') and wheel() reach a DOM-less target at exact coordinates."""
    _check_chrome("phase 6 click point")
    h = _BridgeHarness(kernel)
    page = (
        "<body style='margin:0'><canvas id=c width=400 height=300 "
        "style='display:block;position:absolute;left:0;top:0'></canvas>"
        "<script>window.__ev=[];const c=document.getElementById('c');"
        "['pointermove','pointerdown','pointerup','click','dblclick','contextmenu','wheel']"
        ".forEach(t=>c.addEventListener(t,e=>window.__ev.push([t,e.clientX,e.clientY,"
        "e.button,e.detail||0,e.deltaY||0])))</script>"
    )
    try:
        resp = h.tool(
            "browser_open",
            {"url": f"data:text/html,{page}<i>{_MARKER}</i>", "viewport": "800x600"},
        )
        m = re.search(r"target: (\S+)", content_text(resp))
        assert_true(m is not None, "opened the event-recording canvas page")
        assert m is not None
        tid = m.group(1)
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "import json\n"
            "async def _grab():\n"
            "    return await _t.js('window.__ev.splice(0)')\n"
            "await _grab()\n"
            "_r1 = str(await _t.click('120,80'))\n"
            "_g1 = await _grab()\n"
            "await _t.click((200, 150), click_count=2)\n"
            "_g2 = await _grab()\n"
            "await _t.click('60,40', button='right')\n"
            "_g3 = await _grab()\n"
            "_r4 = str(await _t.wheel(100, 100, dy=240))\n"
            "_g4 = await _grab()\n"
            "print('CP', json.dumps([_r1, _g1, _g2, _g3, _r4, _g4]))"
        )
        mm = re.search(r"CP (\[.*\])", out)
        assert_true(mm is not None, f"point-click cell printed its events ({out!r})")
        assert mm is not None
        r1, g1, g2, g3, r4, g4 = json.loads(mm.group(1))
        names1 = [e[0] for e in g1]
        assert_true(
            names1.index("pointermove") < names1.index("pointerdown"),
            f"the pointer arrives before it presses ({names1})",
        )
        click1 = next(e for e in g1 if e[0] == "click")
        assert_eq((click1[1], click1[2]), (120, 80), "the click landed on the point")
        assert_true(
            "canvas#c" in r1, f"the receipt names the element under it ({r1!r})"
        )
        details = [e[4] for e in g2 if e[0] == "click"]
        assert_eq(details, [1, 2], "a double click is two counted presses")
        assert_true(any(e[0] == "dblclick" for e in g2), "...and fires dblclick")
        assert_true(
            any(e[0] == "contextmenu" and e[3] == 2 for e in g3),
            f"a right click reaches the page as contextmenu ({g3})",
        )
        wheel = next(e for e in g4 if e[0] == "wheel")
        assert_eq(
            (wheel[1], wheel[2], wheel[5]), (100, 100, 240), "wheel point + delta"
        )
        assert_true("dy=240" in r4, f"the wheel receipt says what it did ({r4!r})")
        print(
            "  ✓ click('x,y') / wheel(): exact coordinates, counted clicks, canvas hit"
        )

        resp = h.tool("browser_click", {"target": tid, "selector": "300,200"})
        text = content_text(resp)
        assert_true(
            "clicked: (300,200)" in text and "canvas#c" in text,
            f"browser_click takes an 'x,y' selector ({text[:160]!r})",
        )
        print("  ✓ browser_click accepts 'x,y' for targets with no DOM")
    finally:
        h.close()


def phase_6_plan_click(kernel: Kernel) -> None:
    """plan_click resolves and hit-tests without pressing; run() dispatches at the plan."""
    _check_chrome("phase 6 plan click")
    h = _BridgeHarness(kernel)
    page = (
        "<body style='margin:0'><button id=b style='position:absolute;left:100px;"
        "top:60px;width:120px;height:40px'>Go</button>"
        "<script>window.__n=0;document.getElementById('b')"
        ".addEventListener('click',()=>window.__n++)</script>"
    )
    try:
        resp = h.tool(
            "browser_open",
            {"url": f"data:text/html,{page}<i>{_MARKER}</i>", "viewport": "800x600"},
        )
        m = re.search(r"target: (\S+)", content_text(resp))
        assert_true(m is not None, "opened the button page")
        assert m is not None
        out = h.exec(
            "import asyncio\n"
            f"_t = await browser.get({m.group(1)!r})\n"
            "import json\n"
            "_a = await _t.plan_click('#b')\n"
            "_n0 = await _t.js('window.__n')\n"
            "_r = await _a.run()\n"
            "_n1 = await _t.js('window.__n')\n"
            "_p = await _t.plan_click('30,30', click_count=2)\n"
            "_pr = await _p.run()\n"
            "import repld.gates as _g\n"
            "async def _gated(answer):\n"
            "    _act = await _t.plan_click('#b')\n"
            "    _task = asyncio.ensure_future(_act.gate())\n"
            "    for _ in range(50):\n"
            "        if _g.open_gates(): break\n"
            "        await asyncio.sleep(0.05)\n"
            "    _gid = _g.open_gates()[-1]['gate_id']\n"
            "    _n = await _t.js('window.__n')\n"
            "    _g.resolve_gate(_gid, answer)\n"
            "    try:\n"
            "        _res = str(await _task)\n"
            "    except Exception as _e:\n"
            "        _res = type(_e).__name__\n"
            "    return [_n, _res, await _t.js('window.__n')]\n"
            "_no = await _gated(False)\n"
            "_yes = await _gated(True)\n"
            "print('PC', json.dumps([_a.kind, _a.description, list(_a.point), _a.warning,"
            " _n0, str(_r), _n1, _p.kind, _p.description, str(_pr), _no, _yes]))"
        )
        mm = re.search(r"PC (\[.*\])", out)
        assert_true(mm is not None, f"plan cell printed its result ({out!r})")
        assert mm is not None
        kind, desc, point, warn, n0, r, n1, pkind, pdesc, pr, no, yes = json.loads(
            mm.group(1)
        )
        assert_eq(n0, 0, "planning a click presses nothing")
        assert_eq(n1, 1, "run() delivers exactly one click")
        assert_eq(kind, "click", "an element plan is kind click")
        assert_true(
            "button" in desc.lower() and desc == r,
            f"the plan describes what run() reports ({desc!r} vs {r!r})",
        )
        assert_true(
            100 <= point[0] <= 220 and 60 <= point[1] <= 100 and not warn,
            f"the planned point is inside the button ({point})",
        )
        assert_eq((pkind, pdesc), ("click_point", "click (30,30)"), "a point plan")
        assert_true("(30,30)" in pr, f"a point plan runs at its point ({pr!r})")
        assert_eq(no[:2], [1, "ActionDeclined"], "a declined gate raises, pending")
        assert_eq(no[2], 1, "...and dispatches nothing")
        assert_eq(yes[0], 1, "an accepted gate has not clicked while it waits")
        assert_true("clicked:" in yes[1] and yes[2] == 2, f"accept runs it ({yes})")
        print("  \u2713 plan_click(): holds the dispatch, run() clicks at the plan")
        print("  \u2713 Action.gate(): decline raises with nothing sent, accept runs")
    finally:
        h.close()


def phase_6_session_gone(kernel: Kernel) -> None:
    """A provider closing 4410 retires the pool entry and pushes one browser_disconnected."""
    h = _BridgeHarness(kernel)
    try:
        out = h.exec(
            "import asyncio, json as _j, websockets as _w\n"
            "_kill = asyncio.Event()\n"
            "async def _fake(ws):\n"
            "    async def _rd():\n"
            "        async for m in ws:\n"
            "            m = _j.loads(m)\n"
            "            r = {'targetInfos': []} if m['method'] == 'Target.getTargets' else {}\n"
            "            await ws.send(_j.dumps({'id': m['id'], 'result': r}))\n"
            "    t = asyncio.ensure_future(_rd())\n"
            "    await _kill.wait()\n"
            "    await ws.close(4410, 'session no longer exists')\n"
            "    t.cancel()\n"
            "_srv = await _w.serve(_fake, '127.0.0.1', 0)\n"
            "_u = f'ws://127.0.0.1:{_srv.sockets[0].getsockname()[1]}/?token=SECRETTOKEN'\n"
            "_b = await browser.connect(url=_u)\n"
            "print('GONE up', _b._connected)"
        )
        assert_true("GONE up True" in out, f"the fake provider attaches ({out!r})")
        out = h.exec(
            "import asyncio\n"
            "from repld import tasks as _tasks\n"
            "_o = _tasks.current_origin()\n"
            "_f = asyncio.get_running_loop().create_future()\n"
            "_f.set_result((None, _o))\n"
            "await _b._session._push_download("
            "'download_done', 'a.txt', _f, {'filePath': '/remote/a.txt'})\n"
            "print('PUSHED', _o is not None, getattr(_o, 'initialized', None), "
            "getattr(_o, 'closed', None), getattr(_o, 'parked', None))"
        )
        try:
            n = h.b.wait_notification(
                "notifications/claude/channel", kind="download_done", timeout=10
            )
        except TimeoutError as exc:
            # The push cell's own output is the only trace of why nothing arrived.
            raise AssertionError(f"{exc}; the push cell printed {out!r}") from None
        meta = n["params"]["meta"]
        assert_true(
            meta.get("remote_path") == "/remote/a.txt" and "path" not in meta,
            f"a url= browser's download path is marked remote ({meta!r})",
        )
        h.exec("_kill.set()")
        n = h.b.wait_notification(
            "notifications/claude/channel", kind="browser_disconnected", timeout=15
        )
        text = n["params"]["content"]
        assert_true("SECRETTOKEN" not in text, f"the push carries no token ({text!r})")
        out = h.exec(
            "print('GONE after', _b.port in browser.peek()._browsers)\n_srv.close()"
        )
        assert_true("GONE after False" in out, f"the entry is retired ({out!r})")
        print(
            "  ✓ session gone: 4410 retires the entry and pushes browser_disconnected"
        )
    finally:
        h.close()


_REDIAL_PROVIDER = (
    "import asyncio\n"
    "import json as _j, websockets as _w\n"
    "from websockets.datastructures import Headers as _H\n"
    "from websockets.http11 import Response as _R\n"
    "_mode = {'v': 'ok', 'n': 0}\n"
    "async def _fake(ws):\n"
    "    async for m in ws:\n"
    "        m = _j.loads(m)\n"
    "        if m['method'] == 'Target.getTargets':\n"
    "            r = {'targetInfos': [{'targetId': 'AAAA1111', 'type': 'page', 'url': 'https://x.test/', 'title': 'T'}]}\n"
    "        elif m['method'] == 'Target.attachToTarget':\n"
    "            _mode['n'] += 1\n"
    "            r = {'sessionId': f'S{_mode[\"n\"]}'}\n"
    "        else:\n"
    "            r = {}\n"
    "        out = {'id': m['id'], 'result': r}\n"
    "        if 'sessionId' in m:\n"
    "            out['sessionId'] = m['sessionId']\n"
    "        await ws.send(_j.dumps(out))\n"
    "async def _gate(conn, req):\n"
    "    if _mode['v'] != 'ok':\n"
    "        return _R(_mode['v'], 'X', _H(), b'')\n"
    "async def _redial_up():\n"
    "    _mode['v'] = 'ok'\n"
    "    srv = await _w.serve(_fake, '127.0.0.1', 0, process_request=_gate)\n"
    "    url = f'ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}/?token=SECRETTOKEN'\n"
    "    b = await browser.connect(url=url)\n"
    "    cdp = await b._session.attach('AAAA1111')\n"
    "    return srv, b, cdp\n"
    "async def _redial_drop(srv, status):\n"
    "    _mode['v'] = status\n"
    "    for c in list(srv.connections):\n"
    "        await c.close(1012)\n"
    "    await asyncio.sleep(0.3)\n"
    "async def _redial_call(b):\n"
    "    try:\n"
    "        await asyncio.wait_for(b.pages(), 10)\n"
    "        return 'ok'\n"
    "    except Exception as e:\n"
    "        return type(e).__name__\n"
)


def phase_6_url_redial(kernel: Kernel) -> None:
    """A url= browser survives a provider that is only away, and retires on a refusal for good."""
    h = _BridgeHarness(kernel)
    try:
        h.exec(_REDIAL_PROVIDER)

        # -- transient: 503s keep the entry and its tab, and a later redial hands it back --
        out = h.exec(
            "_srv, _b, _cdp = await _redial_up()\n"
            "await _redial_drop(_srv, 503)\n"
            "_calls = [await _redial_call(_b) for _ in range(4)]\n"
            "_kept = _b.port in browser.peek()._browsers\n"
            "_stranded = list(_b._session._stranded)\n"
            "_mode['v'] = 'ok'\n"
            "_healed = await _redial_call(_b)\n"
            "_same = _b._session.find_by_target_id('AAAA1111') is _cdp\n"
            "print('RD', _j.dumps([_calls, _kept, _stranded, _healed, _same, "
            "list(_b._session._stranded), _b._session._unreachable_since]))"
        )
        mm = re.search(r"RD (\[.*\])", out)
        assert_true(mm is not None, f"transient cell printed ({out!r})")
        assert mm is not None
        calls, kept, stranded, healed, same, left, since = json.loads(mm.group(1))
        assert_eq(calls, ["InvalidStatus"] * 4, "every call during the 503s fails")
        assert_true(kept, "the browser stays registered through repeated 503s")
        assert_eq(stranded, ["AAAA1111"], "its tab session is held for the next redial")
        assert_eq(healed, "ok", "the redial after the provider returns heals")
        assert_true(same, "the same CDPSession (and its history) came back")
        assert_eq((left, since), ([], None), "nothing stranded once healed")
        print("  ✓ url= redial: 503s keep the entry and the tab, a return heals it")

        # -- a refusal for good: retire at the first failure, with the real reason --
        h.exec("_srv.close()\n_srv, _b, _cdp = await _redial_up()")
        h.exec("await _redial_drop(_srv, 404)\nprint(await _redial_call(_b))")
        n = h.b.wait_notification(
            "notifications/claude/channel",
            kind="browser_disconnected",
            where=lambda m: "HTTP 404" in m["params"]["content"],
            timeout=15,
        )
        text = n["params"]["content"]
        assert_true(
            "SECRETTOKEN" not in text and "ended its session" not in text,
            f"the push names the refusal and carries no token ({text!r})",
        )
        out = h.exec(
            "print('RD2', _b.port in browser.peek()._browsers, list(_b._session._stranded))\n"
            "_srv.close()"
        )
        assert_true("RD2 False []" in out, f"retired, and nothing left open ({out!r})")
        print("  ✓ url= redial: a 404 retires at once and says why")

        # -- a provider that stays away is retired after the bound --
        h.exec(
            "import asyncio\n"
            "import sys as _sy\n_sm = _sy.modules['repld.browser.session']\n"
            "_sm.URL_UNREACHABLE_RETIRE_S = 0.4\n"
            "_srv, _b, _cdp = await _redial_up()\n"
            "await _redial_drop(_srv, 503)\n"
            "await _redial_call(_b)\n"
            "await asyncio.sleep(0.6)\n"
            "await _redial_call(_b)"
        )
        n = h.b.wait_notification(
            "notifications/claude/channel",
            kind="browser_disconnected",
            where=lambda m: "unreachable for" in m["params"]["content"],
            timeout=15,
        )
        out = h.exec(
            "print('RD3', _b.port in browser.peek()._browsers, list(_b._session._stranded))\n"
            "_srv.close()"
        )
        assert_true("RD3 False []" in out, f"retired after the bound ({out!r})")
        print("  ✓ url= redial: an unreachable provider is retired after the bound")
    finally:
        # The kernel is shared with later phases: put the retire bound back.
        try:
            h.exec(
                "import sys as _sy\n_sm = _sy.modules['repld.browser.session']\n_sm.URL_UNREACHABLE_RETIRE_S = 300.0"
            )
        except Exception:
            pass
        h.close()


_PNG_1X1 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


def phase_6_scoped_lease(kernel: Kernel) -> None:
    """On a `view` lease Tab.screenshot() works, while scripts and input stay refused."""
    h = _BridgeHarness(kernel)
    try:
        out = h.exec(
            "import asyncio\n"
            "import json as _j, websockets as _w\n"
            f"_png = {_PNG_1X1!r}\n"
            "_probe = {'err': \"Runtime.evaluate is outside this lease's view scope\"}\n"
            "async def _scoped(ws):\n"
            "    async for m in ws:\n"
            "        m = _j.loads(m)\n"
            "        meth = m['method']\n"
            "        out = {'id': m['id']}\n"
            "        if meth == 'Target.getTargets':\n"
            "            out['result'] = {'targetInfos': [{'targetId': 'BBBB2222', 'type': 'page', 'url': 'https://x.test/', 'title': 'T'}]}\n"
            "        elif meth == 'Target.attachToTarget':\n"
            "            out['result'] = {'sessionId': 'S1'}\n"
            "        elif meth in ('Runtime.evaluate', 'Input.dispatchMouseEvent'):\n"
            "            out['error'] = {'code': -32000, 'message': _probe['err']}\n"
            "        elif meth == 'Page.captureScreenshot':\n"
            "            out['result'] = {'data': _png}\n"
            "        else:\n"
            "            out['result'] = {}\n"
            "        if 'sessionId' in m:\n"
            "            out['sessionId'] = m['sessionId']\n"
            "        await ws.send(_j.dumps(out))\n"
            "_ssrv = await _w.serve(_scoped, '127.0.0.1', 0)\n"
            "_sb = await browser.connect(url=f'ws://127.0.0.1:{_ssrv.sockets[0].getsockname()[1]}/?token=T')\n"
            "_scdp = await _sb._session.attach('BBBB2222')\n"
            "_stab = _sb._iter_tabs()[0]\n"
            "async def _try(coro):\n"
            "    try:\n"
            "        return 'ok ' + str(await asyncio.wait_for(coro, 10))[:60]\n"
            "    except Exception as e:\n"
            "        return type(e).__name__ + ': ' + str(e)[:90]\n"
            "_r_shot = await _try(_stab.screenshot())\n"
            "_r_js = await _try(_stab.js('1'))\n"
            "_r_click = await _try(_stab.click('10,10'))\n"
            "_probe['err'] = 'boom'\n"
            "_r_boom = await _try(_stab.screenshot())\n"
            "print('SC', _j.dumps([_r_shot, _r_js, _r_click, _r_boom]))\n"
            "_ssrv.close()"
        )
        mm = re.search(r"SC (\[.*\])", out)
        assert_true(mm is not None, f"scoped cell printed its results ({out!r})")
        assert mm is not None
        shot, js, click, boom = json.loads(mm.group(1))
        assert_true(shot.startswith("ok "), f"screenshot works at view ({shot!r})")
        assert_true(
            "outside this lease" in js and "outside this lease" in click,
            f"scripts and input stay refused ({js!r}, {click!r})",
        )
        assert_true(
            "boom" in boom,
            f"a probe error that is not a scope refusal still propagates ({boom!r})",
        )
        print(
            "  ✓ view lease: screenshot works, js/click refused, other errors propagate"
        )
    finally:
        h.close()


def phase_6_connect_url(kernel: Kernel) -> None:
    """connect(url=) attaches by http base or ws URL, heals a drop, and persists nothing."""
    _check_chrome("phase 6 connect url")
    base = _cdp().replace("localhost", "127.0.0.1")
    with urllib.request.urlopen(f"{base}/json/version", timeout=2) as r:
        ws = json.load(r)["webSocketDebuggerUrl"]
    h = _BridgeHarness(kernel)
    try:
        for label, url in (("http base", base), ("ws url", ws)):
            out = h.exec(
                f"_b = await browser.connect(url={url!r})\n"
                "_t = await _b.open('data:text/html,<p>connect-url "
                f"{_MARKER}</p>')\n"
                "_tid = _t.target_id\n"
                "_one = await _t.js('1 + 1')\n"
                "await _b._session._ws.close()\n"
                "_two = await _t.js('2 + 2')\n"
                "print('CU', _b.port >= 65536, _tid.split(':')[0] == str(_b.port),"
                " _one, _two, _b.port in browser.connected_ports)\n"
                "await browser.disconnect(_b.port)"
            )
            assert_true(
                "CU True True 2 4 False" in out,
                f"{label}: keyed above the port range, usable, healed, not persisted ({out!r})",
            )
        out = h.exec(
            "try:\n"
            "    await browser.connect(url='http://127.0.0.1:1/?token=SECRETTOKEN')\n"
            "except RuntimeError as e:\n"
            "    print('ERR', 'SECRETTOKEN' in str(e), '127.0.0.1:1' in str(e))"
        )
        assert_true(
            "ERR False True" in out, f"a dead url errors without its token ({out!r})"
        )
        print(
            "  ✓ connect(url=): http base and ws URL attach, heal, stay out of the hint"
        )
    finally:
        h.close()


def phase_6_tab_mode(kernel: Kernel) -> None:
    """A tab's mode (agent/shared) decides who owns its native prompts, is
    shown in browser_tabs, and moves only through browser_take/browser_release.
    """
    _check_chrome("phase 6 tab mode")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab(
            "<input type=file id=f style=display:none>"
            "<button id=go onclick=\"document.getElementById('f').click()\">Pick</button>"
            "<button id=ask onclick=\"confirm('Sure?')\">Ask</button>"
        )

        def _mode() -> str:
            listing = content_text(h.tool("browser_tabs", {}))
            line = next(ln for ln in listing.splitlines() if ln.strip().startswith(tid))
            return line.split()[2]

        assert_eq(_mode(), "agent", "browser_open tabs list as agent")

        h.tool("browser_release", {"target": tid})
        assert_eq(_mode(), "shared", "browser_release makes the tab shared")

        # Shared: the click returns normally (the human's picker would be
        # open) and the agent only gets a notice.
        resp = h.tool("browser_click", {"target": tid, "selector": "#go"})
        assert_eq(_tool_error_text(resp), "", "shared tab: picker click raises nothing")
        h.b.wait_notification(
            "notifications/claude/channel",
            kind="filechooser",
            where=lambda m: "not intercepted" in m["params"]["content"],
            timeout=10,
        )
        print("  ✓ tab mode: shared tab leaves the picker open, pushes a notice")

        resp = h.tool("browser_take", {"target": tid})
        assert_eq(_mode(), "agent", "browser_take makes the tab agent")
        resp = h.tool("browser_click", {"target": tid, "selector": "#go"})
        msg = _tool_error_text(resp)
        assert_true(
            "file chooser" in msg and "tab.set_files" in msg,
            f"agent tab: picker is intercepted and left unresolved (got {msg!r})",
        )
        h.tool("browser_set_files", {"target": tid, "paths": []})
        print("  ✓ tab mode: take/release switch who owns the picker")

        # A dialog the agent's own click opens is the agent's, shared tab or
        # not: rejected by policy and reported in the receipt. Only a dialog
        # outside any agent action is left to the human (phase_6_dialog_policy).
        h.tool("browser_release", {"target": tid})
        resp = h.tool("browser_click", {"target": tid, "selector": "#ask"})
        msg = _tool_error_text(resp)
        assert_true(
            "auto-rejected" in msg,
            f"shared tab: the agent's own dialog is auto-rejected (got {msg!r})",
        )
        print("  ✓ tab mode: the agent's own dialog on a shared tab is its own")
    finally:
        h.close()


def phase_6_click_arrival(kernel: Kernel) -> None:
    """click() dispatches a mouseMoved arrival before mousePressed/
    mouseReleased.

    Found live: on a Jira SVG diagram editor, mousePressed/mouseReleased
    with no preceding move dispatched pointerdown/mousedown/pointerup/
    mouseup but never native `click` — confirmed via direct instrumentation
    that no JS-observable cause explains it (pressed-element identity and
    DOM membership held throughout, no position shift, no
    preventDefault()/setPointerCapture() anywhere in the chain). Matches
    Playwright's own crInput.ts, which routes a plain move through its
    DragManager but skips that specifically for a click's move ("click
    relies on move-down-up protocol commands being sent synchronously") —
    Chromium's native drag-detection state machine, above the DOM event
    model, can preempt click invisibly to any JS instrumentation. This
    asserts the dispatch order directly (what's actually in repld's
    control) rather than trying to reproduce the Chromium-internal
    consequence, which needs page-specific drag machinery no offline
    fixture engages.
    """
    _check_chrome("phase 6 click arrival")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab(
            "<button id=btn>Press me</button>"
            "<script>window.order=[];"
            "for (const t of ['mousemove','pointermove','mousedown','pointerdown'])"
            " document.addEventListener(t, () => window.order.push(t),"
            " {capture:true});"
            "</script>"
        )
        resp = h.tool("browser_click", {"target": tid, "selector": "#btn"})
        first = content_text(resp).splitlines()[0]
        assert_true(first.startswith("clicked:"), f"click receipt (got {first!r})")
        out = h.exec(
            f"_t = await browser.get({tid!r})\nprint('ORDER', await _t.js('window.order'))"
        )
        m = re.search(r"ORDER \[(.*)\]", out)
        assert_true(m is not None, f"event order captured (got {out!r})")
        order = [s.strip(" '\"") for s in m.group(1).split(",")] if m else []
        assert_true(
            order and order[0] in ("mousemove", "pointermove"),
            f"the mouse arrives before any press event (got {order!r})",
        )
        assert_true(
            "mousedown" in order and order.index("mousedown") > 0,
            f"press comes strictly after arrival (got {order!r})",
        )
        print("  ✓ click() arrives (mouseMoved) before pressing")
    finally:
        h.close()


def phase_6_actionability(kernel: Kernel) -> None:
    """Input waits for visible/enabled/stable — and fails naming the miss.

    A disabled control errors inside the bounded wait instead of clicking a
    dead element; a control enabled 500 ms later is waited for and clicked.
    """
    _check_chrome("phase 6 actionability")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab(
            "<button id=dead disabled>Go</button>"
            '<button id=slow disabled onclick="window.went=1">Go slow</button>'
        )
        resp = h.tool("browser_click", {"target": tid, "selector": "#dead"})
        msg = _tool_error_text(resp)
        assert_true(
            "not enabled" in msg,
            f"a disabled control errors naming the missing state (got {msg!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            'await _t.js("setTimeout(() =>'
            " document.getElementById('slow').disabled = false, 500)\")\n"
            "_r = await _t.click('#slow')\n"
            "print('RECEIPT', _r)\n"
            "print('WENT', await _t.js('window.went'))"
        )
        assert_true(
            "RECEIPT clicked:" in out and "WENT 1" in out,
            f"a 500ms-delayed enable is waited out and clicked (got {out!r})",
        )
        print("  ✓ actionability: disabled fails loudly, delayed-enable is waited for")
    finally:
        h.close()


def phase_6_react_controlled_input(kernel: Kernel) -> None:
    """type_text lands text in a framework-controlled input via the fallback.

    The fixture hand-rolls react-dom's behavior: trusted input events are
    reverted (the app owns the value), synthetic ones accepted into app state.
    Raw keystrokes therefore change nothing — the signature type_text detects
    before switching to the native-setter + synthetic-events path, which works
    cross-world because instance-level descriptor patches don't cross worlds.
    """
    _check_chrome("phase 6 react controlled input")
    h = _BridgeHarness(kernel)
    try:
        fixture = (
            "<input id=ri><script>"
            "const el = document.getElementById('ri');"
            "window.appState = '';"
            "const desc = Object.getOwnPropertyDescriptor("
            "HTMLInputElement.prototype, 'value');"
            "el.addEventListener('input', (e) => {"
            " if (e.isTrusted) desc.set.call(el, window.appState);"
            " else window.appState = el.value; });"
            "</script>"
        )
        tid = h.open_tab(fixture)
        resp = h.tool(
            "browser_type",
            {"target": tid, "selector": "#ri", "text": "styrbord"},
        )
        first = content_text(resp).splitlines()[0]
        assert_true(
            "native-setter fallback" in first,
            f"receipt says the fallback path was taken (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('STATE', await _t.js('window.appState'))"
        )
        assert_true(
            "STATE styrbord" in out,
            f"the app's own state saw the text (got {out!r})",
        )
        # Clearing is the same fallback path in miniature: typing "" dispatches
        # zero keystrokes, so the value is unchanged — the exact signature the
        # verify step reads as "controlled input swallowed it" — and the
        # native-setter fallback writes the empty string. This was a bug worth
        # its own guard pre-engine: selectAll-then-type-nothing left the old
        # value selected but intact.
        resp = h.tool("browser_type", {"target": tid, "selector": "#ri", "text": ""})
        first = content_text(resp).splitlines()[0]
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('CLEARED', repr(await _t.js(\"document.getElementById('ri').value\")),"
            " repr(await _t.js('window.appState')))"
        )
        assert_true(
            "CLEARED '' ''" in out,
            f"type_text('') clears the field and the app state (got {out!r})",
        )
        assert_true(
            "fallback" in first,
            f"and the receipt says the fallback did it (got {first!r})",
        )
        print("  ✓ controlled input: fallback fires, app state follows, clear works")
    finally:
        h.close()


def phase_6_select_option(kernel: Kernel) -> None:
    """browser_select drives native <select> and custom listboxes; a miss lists options."""
    _check_chrome("phase 6 select option")
    h = _BridgeHarness(kernel)
    try:
        # The custom half is react-select-shaped on purpose: the chosen value
        # renders into a sibling inside the [role=combobox] container, never
        # into any input's .value — which is exactly what the verify step has
        # to read, or a visibly-landed selection reports "not verified".
        tid = h.open_tab(
            '<select id=sel onchange="window.picked=this.value">'
            "<option>Norway</option><option>Sweden</option></select>"
            "<div role=combobox>"
            "<button id=dd onclick=\"document.getElementById('lb')"
            ".style.display='block'\">Choose city</button>"
            "<span id=val></span>"
            "</div>"
            "<div id=lb role=listbox style=display:none>"
            '<div role=option onclick="window.city=this.textContent;'
            "document.getElementById('val').textContent=this.textContent\">Oslo</div>"
            '<div role=option onclick="window.city=this.textContent;'
            "document.getElementById('val').textContent=this.textContent\">Bergen</div>"
            "</div>"
        )
        resp = h.tool(
            "browser_select", {"target": tid, "selector": "#sel", "option": "Sweden"}
        )
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith('selected "Sweden"'),
            f"native select receipt (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('PICKED', await _t.js('window.picked'))"
        )
        assert_true(
            "PICKED Sweden" in out,
            f"native select fired change into the app (got {out!r})",
        )

        resp = h.tool(
            "browser_select", {"target": tid, "selector": "#dd", "option": "Bergen"}
        )
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith('selected "Bergen"'),
            f"custom listbox receipt (got {first!r})",
        )
        assert_true(
            "not verified" not in first,
            f"a value rendered in the combobox container verifies (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('CITY', await _t.js('window.city'))"
        )
        assert_true("CITY Bergen" in out, f"the option click landed (got {out!r})")

        resp = h.tool(
            "browser_select",
            {"target": tid, "selector": "#dd", "option": "Trondheim"},
        )
        msg = _tool_error_text(resp)
        assert_true(
            "Oslo" in msg and "Bergen" in msg,
            f"a miss lists the visible options (got {msg[:200]!r})",
        )
        print("  ✓ select_option: native, custom listbox, and an actionable miss")
    finally:
        h.close()


def phase_6_aria_ref_roundtrip(kernel: Kernel) -> None:
    """browser_tree refs act as selectors, outlive an at= read elsewhere on the
    page, die on navigation with a hint, and mode='ax' keeps the ref-less CDP tree."""
    _check_chrome("phase 6 aria-ref roundtrip")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab('<button id=cm onclick="window.hit=1">Click me</button>')
        resp = h.tool("browser_tree", {"target": tid})
        tree = content_text(resp)
        m = re.search(r'button "Click me" \[ref=(f\d+e\d+)\]', tree)
        assert_true(m is not None, f"aria snapshot carries a button ref ({tree!r})")
        ref = m.group(1)  # type: ignore[union-attr]

        resp = h.tool("browser_click", {"target": tid, "selector": f"aria-ref={ref}"})
        first = content_text(resp).splitlines()[0]
        assert_true(first.startswith("clicked:"), f"ref click resolves (got {first!r})")
        out = h.exec(
            f"_t = await browser.get({tid!r})\nprint('HIT', await _t.js('window.hit'))"
        )
        assert_true("HIT 1" in out, f"the ref click landed (got {out!r})")

        two = h.open_tab(
            "<body style='margin:0'><button style='width:90px;height:40px'>One</button>"
            "<button>Two</button>"
        )
        tree = content_text(h.tool("browser_tree", {"target": two}))
        m = re.search(r'button "Two" \[ref=(f\d+e\d+)\]', tree)
        assert_true(m is not None, f"the snapshot names the second button ({tree!r})")
        seeded = content_text(h.tool("browser_tree", {"target": two, "at": "20,20"}))
        assert_true(
            '"One"' in seeded and '"Two"' not in seeded,
            f"the at= read is rooted at the first button alone (got {seeded!r})",
        )
        resp = h.tool(
            "browser_click",
            {"target": two, "selector": f"aria-ref={m.group(1)}"},  # type: ignore[union-attr]
        )
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith("clicked:"),
            f"an at= read keeps the page snapshot's other refs (got {first!r})",
        )

        h.tool(
            "browser_navigate",
            {"target": tid, "url": f"data:text/html,<p>{_MARKER}-next</p>"},
        )
        resp = h.tool("browser_click", {"target": tid, "selector": f"aria-ref={ref}"})
        msg = _tool_error_text(resp)
        assert_true(
            "fresh snapshot" in msg,
            f"a dead ref explains itself instead of a bare miss (got {msg!r})",
        )

        resp = h.tool("browser_tree", {"target": tid, "mode": "ax"})
        ax = content_text(resp)
        assert_true(
            "[ref=" not in ax,
            f"mode='ax' keeps the ref-less CDP tree (got {ax[:200]!r})",
        )
        print("  ✓ aria-ref roundtrip: click by ref, dead-ref hint, ax mode intact")
    finally:
        h.close()


def phase_6_engine_frame_facts(kernel: Kernel) -> None:
    """What the engine cannot know about a frame, repld tells it or the reader.

    It prints links relative to the document's base, so a tree whose base the
    tab's URL does not give (`<base href>`, an `about:blank` popup, an inlined
    out-of-process frame) opens with `/baseURI`, and every printed link resolves
    against it to the anchor's own `href`.
    """
    _check_chrome("phase 6 engine frame facts")
    import http.server
    import threading

    class _Frame(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            page = f"<iframe src='{frame_url}'></iframe>"
            if self.path == "/frame":
                page = "<a href=/checkout>pay</a>"
            elif self.path == "/base":
                page = "<base href='https://cdn.example/b/c'>" + "".join(
                    f"<a href='{href}'>l{i}</a>" for i, href in enumerate(hrefs)
                )
            body = f"{page}<i>{_MARKER}</i>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Frame)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    frame_url = f"http://localhost:{srv.server_port}/frame"
    hrefs = ("?", "#", "", "./a:b", "//cdn.example")
    h = _BridgeHarness(kernel)
    try:
        link = "<a href='https://cdn.example/b/x'>x</a>"
        tid = h.open_tab(link)
        tree = content_text(h.tool("browser_tree", {"target": tid}))
        assert_true(
            "/url: https://cdn.example/b/x" in tree and "/baseURI" not in tree,
            f"a link off the page's origin stays absolute, with no base line ({tree!r})",
        )
        tid = h.open_tab(f"<base href='https://cdn.example/b/'>{link}")
        tree = content_text(h.tool("browser_tree", {"target": tid}))
        assert_true(
            "- /baseURI: https://cdn.example/b/" in tree and "/url: x" in tree,
            f"a <base href> page names the base its links are relative to ({tree!r})",
        )
        out = h.exec(
            "import json, re as _re\n"
            f"_t = await browser.open('http://127.0.0.1:{srv.server_port}/base')\n"
            "_tree = '\\n'.join(await _t.tree())\n"
            "_base = _re.search(r'- /baseURI: (.*)', _tree)[1]\n"
            "_urls = _re.findall(r'- /url: ?(.*)', _tree)\n"
            "_urls = [json.loads(u) if u.startswith('\"') else u for u in _urls]\n"
            "_want = await _t.js('[...document.links].map(a => a.href)')\n"
            "_got = await _t.js(f'{json.dumps(_urls)}.map(u => new URL(u, {json.dumps(_base)}).href)')\n"
            "print('LINKS', len(_got), _got == _want, _urls, _want)\n"
            "await _t.close()"
        )
        assert_true(
            f"LINKS {len(hrefs)} True" in out,
            f"each printed link resolves against /baseURI to its href ({out!r})",
        )

        h.exec(f"await browser.watch({frame_url + '*'!r})")
        out = h.exec(
            f"_t = await browser.open('http://127.0.0.1:{srv.server_port}/frame#h')\n"
            "print('OPENER', *await _t.tree(), sep='\\n')\n"
            "await _t.js(\"document.body.innerHTML = '<a href=/pop>pop</a>';"
            " history.replaceState(0, '', location.pathname);"
            " const w = open('about:blank'); w.document.body.innerHTML = document.body.innerHTML; 1\")\n"
            "_p = await browser.get('about:blank*')\n"
            "print('POPUP', *await _p.tree(), sep='\\n')\n"
            "await _p.close(); await _t.close()"
        )
        opener, _, popup = out.partition("POPUP")
        assert_true(
            "/url: /checkout" in opener and "/baseURI" not in opener,
            f"a fragment in the URL calls for no base line ({out!r})",
        )
        assert_true(
            f"- /baseURI: http://127.0.0.1:{srv.server_port}/frame" in popup,
            f"an about:blank popup names the base it took from its opener ({out!r})",
        )
        page_url = f"http://127.0.0.1:{srv.server_port}/?{_MARKER}"
        opened = content_text(h.tool("browser_open", {"url": page_url}))
        m = re.search(r"target: (\S+)", opened)
        assert_true(m is not None, f"browser_open names its target ({opened!r})")
        tid = m.group(1)  # type: ignore[union-attr]
        deadline = time.monotonic() + 5
        while True:
            tree = content_text(h.tool("browser_tree", {"target": tid}))
            if "/checkout" in tree or time.monotonic() > deadline:
                break
            time.sleep(0.1)
        assert_true(
            re.search(
                rf"iframe .*-> \S+\n\s+- /baseURI: {re.escape(frame_url)}\n", tree
            )
            is not None,
            f"an inlined out-of-process frame names its own base ({tree!r})",
        )
        print("  ✓ engine frame facts: /baseURI where needed, links resolve against it")
    finally:
        h.exec(f"await browser.detach({frame_url + '*'!r})")
        h.close()
        srv.shutdown()


def phase_6_hidden_frame_actions(kernel: Kernel) -> None:
    """In a same-origin iframe its page hides, typing and selecting land and a click is refused.

    The engine judges visibility inside one document, so `inject._ACTIONABLE_FN`
    walks the iframes around the element, for pointer actions only: focus and
    the prototype setter need no visible frame, and a click there reported
    `clicked:` and delivered nothing. A page that redefines `frameElement` must
    not make that walk endless in the main-world tier, nor one in an
    out-of-process iframe that redefines `parent` too, and the cap that ends it
    must leave room to find a hidden iframe 50 levels up.
    """
    _check_chrome("phase 6 hidden frame actions")
    import http.server
    import threading

    inner = (
        "<body style='margin:0'><button id=b onclick=top.hits++>b</button><input id=i>"
        "<select id=s onchange=top.changes++><option>one</option><option>two</option>"
        "</select><div id=c onclick=top.hits++>custom</div>"
    )

    redefined = (
        "<body><button id=b onclick=hits++ onmouseover=overs++ onmousedown=downs++>b</button>"
        "<button id=e onmouseup=ups++>e</button><script>hits=overs=downs=ups=0;"
        "Object.defineProperty(window,'frameElement',{value:document.body});parent=%s</script>"
    )
    pages = {
        "/in": inner,
        "/self": redefined % "window",
        "/cycle": redefined % "{frameElement:document.body,parent:window}",
        "/nest0": inner,
    }
    for n in range(1, 50):
        pages[f"/nest{n}"] = (
            f"<body style='margin:0'><iframe src=/nest{n - 1} style='border:0'></iframe>"
        )

    class _Pages(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(pages.get(self.path, "<p>outer").encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pages)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    nested_url = f"http://b.localhost:{srv.server_port}/self"
    pages["/mid"] = f"<iframe src='{nested_url}'></iframe>"
    h = _BridgeHarness(kernel)
    try:
        h.exec(
            "import json\n"
            "async def _framed(style, before='', src='/in'):\n"
            f"    t = await browser.open('http://127.0.0.1:{srv.server_port}/')\n"
            "    html = f\"{before}<iframe src={src} style='{style}'></iframe>\"\n"
            "    await t.js(f'hits = changes = 0; document.body.innerHTML = {json.dumps(html)};'\n"
            "        ' await new Promise(r => document.querySelector(\"iframe\").onload = r); 1')\n"
            "    return t\n"
            "async def _try(coro):\n"
            "    try: return str(await coro)\n"
            "    except RuntimeError as e: return f'ERR {e}'\n"
        )
        field = "document.querySelector('iframe').contentDocument.getElementById"
        for style in ("width:0;height:0;border:0", "visibility:hidden"):
            out = h.exec(
                f"_t = await _framed({style!r})\n"
                "print('type', await _try(_t.type_text('#i', 'hey')))\n"
                "print('select', await _try(_t.select_option('#s', 'two')))\n"
                f"print('VALUES', await _t.js(\"[{field}('i').value, {field}('s').value, changes]\"))\n"
                "print('click', await _try(_t.click('#b')))\n"
                "print('custom', await _try(_t.select_option('#c', 'two')))\n"
                "print('HITS', await _t.js('hits'))\n"
                "await _t.js(\"setTimeout(() => document.querySelector('iframe').style.cssText"
                " = 'width:200px;height:90px', 900); 1\")\n"
                "print('shown', await _try(_t.click('#b')))\n"
                "print('LANDED', await _t.js('hits'))\n"
                "await _t.close()"
            )
            assert_true(
                "VALUES ['hey', 'two', 1]" in out,
                f"iframe {style!r}: the text and the option land, one change ({out!r})",
            )
            assert_true(
                "click ERR element not visible" in out
                and "custom ERR element not visible" in out
                and "HITS 0" in out,
                f"iframe {style!r}: a click, and a custom listbox's, is refused ({out!r})",
            )
            assert_true(
                "shown clicked:" in out and "LANDED 1" in out,
                f"iframe {style!r}: a click waits for the frame to be shown ({out!r})",
            )
        for style, before in (
            ("opacity:0", ""),
            ("", "<div style='height:3000px'></div>"),
        ):
            out = h.exec(
                f"_t = await _framed({style!r}, {before!r})\n"
                "print('click', await _try(_t.click('#b')))\n"
                "print('HITS', await _t.js('hits'))\n"
                "await _t.close()"
            )
            assert_true(
                "click clicked:" in out and "HITS 1" in out,
                f"a click lands in an iframe {style or 'below the fold'} ({out!r})",
            )

        out = h.exec(
            "_t = await _framed('visibility:hidden', src='/nest49')\n"
            "print('click', await _try(_t.click('#b')))\n"
            "print('HITS', await _t.js('hits'))\n"
            "await _t.close()"
        )
        assert_true(
            "click ERR element not visible after 2s" in out and "HITS 0" in out,
            f"50 iframes deep, the outermost hidden: a click is refused ({out!r})",
        )

        def act_in_main_world(
            tid: str, what: str, action: str, counters: str, want: str
        ) -> None:
            out = h.exec(
                "import asyncio\n"
                "from repld.browser import inject as _inj\n"
                f"_t = await browser.get({tid!r})\n"
                "_run = _t._exec\n"
                "async def _no_world(method, *a, **kw):\n"
                "    if method == 'Page.createIsolatedWorld': raise RuntimeError('refused')\n"
                "    return await _run(method, *a, **kw)\n"
                "_t._exec = _no_world\n"
                "_inj.invalidate(_t._session)\n"
                "try:\n"
                f"    async with asyncio.timeout(6): print('did', await _try(_t.{action}))\n"
                f"    print('WORLD', _t._session._injected[None].world, await _t.js({counters!r}), '.')\n"
                "except TimeoutError: print('HUNG')\n"
            )
            assert_true(
                f"WORLD main {want} ." in out,
                f"{what}: a main-world {action} lands once ({out!r})",
            )

        def frame_target(src: str, url: str) -> str:
            return h.exec(
                f"_o = await _framed('', src='{src}')\n"
                f"print((await browser.get('{url}', timeout=5)).target_id)"
            ).split()[-1]

        click = ("click('#b')", "hits", "1")

        for value in ("{}", "document.body"):
            tid = h.open_tab(
                f"<script>hits=0;Object.defineProperty(window,'frameElement',{{value:{value}}})</script>"
                "<body><button id=b onclick=hits++>b</button>"
            )
            act_in_main_world(tid, f"frameElement = {value}", *click)
        for path in ("/self", "/cycle"):
            url = f"http://localhost:{srv.server_port}{path}"
            what = f"an out-of-process iframe's parent = {path[1:]}"
            for act in (
                click,
                ("hover('#b')", "overs", "1"),
                ("drag('#b', '#e')", "[downs, ups]", "[1, 1]"),
            ):
                act_in_main_world(frame_target(url, url), what, *act)
                h.exec("await _o.close()")
        # Without the grant Chrome's Local Network Access check gives the inner
        # frame an error page.
        h.exec(
            "_t = await _framed('')\n"
            "await _t.grant_permissions(['loopbackNetwork'])\n"
            "await _t.close()"
        )
        mid_url = f"http://a.localhost:{srv.server_port}/mid"
        tid = frame_target(mid_url, nested_url)
        act_in_main_world(tid, "an iframe two sites deep, parent = self", *click)
        h.exec("await _o.close()")
        print("  ✓ hidden iframe: type and select land, a click is refused until shown")
    finally:
        h.close()
        srv.shutdown()


def phase_6_unreachable_pointer(kernel: Kernel) -> None:
    """A pointer action the mouse cannot deliver is refused, and one it can still lands.

    Each refused layout reported `clicked:` with no event on the button. The
    landing ones are where a stricter check goes wrong: an event that reaches
    the button's label, a listener on an inert button's card or document or,
    through `element.click()`, a covered inert button.
    """
    _check_chrome("phase 6 unreachable pointer")
    import http.server
    import threading

    button = "<button id=b>b</button><button id=e>e</button>"
    send = (
        "<script>for (const [t, i] of [['click','b'],['mouseover','b'],['mousedown','b'],['mouseup','e']])"
        " document.getElementById(i).addEventListener(t, () => top.postMessage(t, '*'))</script>"
    )
    listen = (
        "<script>for (const t of ['click', 'mouseenter', 'mouseup'])"
        " %s.addEventListener(t, () => top.postMessage(t + '@x', '*'))</script>"
    )
    inert = (
        "<div id=x style='padding:20px'><div inert><button id=b>b</button></div></div>"
    )
    drop_zone = (
        "<button id=b>b</button><div id=x style='padding:30px'>"
        "<button inert id=e>e</button></div>"
    )
    contents = {
        "button": button,
        "thin": "<style>#b{display:block;height:1px;padding:0;border:0;width:60px;margin-top:.4px}</style>"
        + button,
        "label": "<style>#b{position:absolute;clip-path:inset(50%);width:1px;height:1px}</style>"
        "<label style='display:block;position:relative;padding:9px'>"
        "<input type=checkbox id=b>text</label><button id=e>e</button>",
        "boxless": "<button id=b><span style='display:contents'>b</span></button><button id=e>e</button>",
        "padded": "<style>#b{height:240px;padding-top:200px}</style>" + button,
        "combo": "<div role=combobox id=b>b</div><button id=e>e</button>",
        "contents": "<div id=b style='display:contents'><button>i</button></div><button id=e>e</button>",
        "fill": "<style>body{overflow:hidden}#b{display:block;width:100vw;height:100vh;padding:0;border:0}</style>"
        + button,
    }
    pages = {f"/{k}": f"<body style='margin:0'>{v}{send}" for k, v in contents.items()}
    pages["/slider"] = (
        "<div id=b style='position:absolute;left:100px;top:20px;width:40px;height:40px'></div>"
        "<button id=r style='position:absolute;left:10px;top:90px'>r</button><script>let s = 0;"
        " b.onmousedown = () => s = 1;"
        " onmousemove = e => { if (s) b.style.left = e.clientX - 20 + 'px' };"
        " onmouseup = () => { top.postMessage(`${s ? 'SAVED' : 'up'}:${b.style.left}`, '*'); s = 0 }</script>"
    )
    chip = (
        "<div id=bar style='width:200px;height:60px'><span id=b>chip</span></div><script>"
        "document.onmouseup = e => { const c = b, q = bar.getBoundingClientRect();"
        " if (e.clientX < q.left || e.clientX > q.right || e.clientY < q.top || e.clientY > q.bottom) c.remove();"
        " top.postMessage(c.isConnected ? 'kept' : 'removed', '*') }</script>"
    )
    captured = (
        "<button id=b>b</button><script>b.onpointerdown = e => b.setPointerCapture(e.pointerId);"
        " b.onpointerup = () => top.postMessage('pointerup', '*')</script>"
    )

    class _Pages(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(pages.get(self.path, "").encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    srvs = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pages) for _ in range(2)]
    for srv in srvs:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    port, other_port = (srv.server_port for srv in srvs)
    same = f"http://127.0.0.1:{port}"
    cross = f"http://127.0.0.1:{other_port}"
    oopif = f"http://localhost:{port}"

    h = _BridgeHarness(kernel)

    def act(body: str, action: str, *, own: str = "", then: str = "") -> str:
        """What `action` said and the events that arrived, on a page of `body` or its iframe `own`.

        `then` is a second action, which must not raise.
        """
        pages["/page"] = (
            "<!doctype html><script>ev=[];onmessage=m=>ev.push(m.data)</script>" + body
        )
        target = f"await browser.get({own!r}, timeout=5)" if own else "_t"
        return h.exec(
            f"_t = await browser.open('{same}/page')\n"
            f"_f = {target}\n"
            f"try: print('SAID', await _f.{action})\n"
            "except RuntimeError as e: print('ERR', e)\n"
            + (f"await _f.{then}\n" if then else "")
            + "await asyncio.sleep(0.1)\n"
            "print('EVENTS', await _t.js('ev.join()'), '.')\n"
            "await _t.close()"
        )

    def frame(style: str = "", src: str = f"{same}/button") -> str:
        return f"<iframe src='{src}' style='{style}'></iframe>"

    click, hover, drag = "click('#b')", "hover('#b')", "drag('#b', '#e')"
    below = "<div style='height:3000px'></div>"
    back = "<script>onscroll = () => setTimeout(() => scrollTo(0, 0), %d)</script>"
    skipped = "<div style='content-visibility:auto'><p style='height:700px'>x</p>"
    try:
        h.exec("import asyncio")
        for what, body, action, own in (
            ("a 0x0 iframe with a border", frame("width:0;height:0"), click, ""),
            ("a 0x0 iframe with a border", frame("width:0;height:0"), hover, ""),
            ("a 0x0 iframe with a border", frame("width:0;height:0"), drag, ""),
            ("a 1x1 iframe", frame("width:1px;height:1px"), click, ""),
            ("an iframe off to the left", frame("position:absolute;left:-9999px"), click, ""),
            ("a zero-height clipping parent", f"<div style='height:0;overflow:hidden'>{frame()}</div>", click, ""),
            ("a hidden cross-origin iframe", frame("visibility:hidden", f"{cross}/button"), click, ""),
            ("a combobox in a 0x0 iframe", frame("width:0;height:0", f"{same}/combo"), "select_option('#b', 'x')", ""),
            ("a hidden cross-origin iframe on a page that scrolls back", below + frame("visibility:hidden", f"{cross}/button") + back % 60, click, ""),
            ("a zero-size out-of-process iframe", frame("width:0;height:0", f"{oopif}/button"), click, f"{oopif}/button"),
            ("a skipped block off to the left", f"<div style='content-visibility:auto;position:absolute;left:-3000px'>{button}</div>{send}", click, ""),
        ):  # fmt: skip
            out = act(body, action, own=own)
            assert_true(
                "ERR element not visible after 2s" in out and "EVENTS  ." in out,
                f"{what}: {action} is refused ({out!r})",
            )

        for what, body, action, events, own in (
            ("a visible iframe", frame(), click, "click", ""),
            ("a visible iframe", frame(), drag, "mouseup", ""),
            ("a cross-origin iframe", frame(src=f"{cross}/button"), click, "click", ""),
            ("an iframe below the fold", below + frame(), click, "click", ""),
            ("a cross-origin iframe below the fold", below + frame(src=f"{cross}/button"), hover, "mouseover", ""),
            ("a transparent iframe", frame("opacity:0"), click, "click", ""),
            ("a transparent cross-origin iframe", frame("opacity:0", f"{cross}/button"), click, "click", ""),
            ("an out-of-process iframe an inert parent holds", f"<div inert>{frame(src=f'{oopif}/button')}</div>", click, "click", f"{oopif}/button"),
            ("a 1px-high button in an iframe", frame("border:0", f"{same}/thin"), click, "click", ""),
            ("a visually hidden input in a label", frame(src=f"{same}/label"), click, "click", ""),
            ("a button whose text has no box", frame(src=f"{same}/boxless"), click, "click", ""),
            ("a button taller than its iframe", frame(src=f"{same}/padded"), click, "click", ""),
            ("an iframe that grows late", frame("width:0;height:0") + "<script>setTimeout(() => document.querySelector('iframe').style = '', 1200)</script>", click, "click", ""),
            ("an iframe pushed below the fold twice", "<div id=g style='height:3000px'></div>" + frame() + "<script>onscroll = () => { onscroll = null; g.style.height = '9000px'; scrollTo(0, 0) }</script>", click, "click", ""),
            ("a skipped block below the fold", f"{below}{skipped}{button}</div>{send}", click, "click", ""),
            ("a skipped block below the fold", f"{below}{skipped}{button}</div>{send}", hover, "mouseover", ""),
            ("an inert button in a listening card", inert + listen % "x", click, "click@x", ""),
            ("an inert button in a listening card", inert + listen % "x", hover, "mouseenter@x", ""),
            ("an inert button on a listening document", inert + listen % "document", click, "click@x", ""),
            ("an inert button in a drop zone", drop_zone + listen % "x" + send, drag, "mouseup@x", ""),
            ("a display:contents target", frame(src=f"{same}/contents"), click, "click", ""),
            ("an out-of-process iframe partly off to the left", frame("position:absolute;left:-100px;width:300px", f"{oopif}/button"), click, "click", f"{oopif}/button"),
            ("a 2x2 out-of-process iframe its button fills", frame("width:2px;height:2px;border:0", f"{oopif}/fill"), click, "click", f"{oopif}/fill"),
            ("a page that scrolls back", below + frame() + back % 60, click, "click", ""),
            ("a page that scrolls back at once", below + frame() + "<script>onscroll = () => scrollTo(0, 0)</script>", hover, "mouseover", ""),
            ("an inert button under a cover", f"<div inert>{button}</div><div style='position:fixed;inset:0'></div>{send}", click, "click", ""),
            ("a modal dialog in an inert parent", f"<div inert><dialog id=d>{button}</dialog></div><script>d.showModal()</script>{send}", click, "click", ""),
        ):  # fmt: skip
            out = act(body, action, own=own)
            got = re.search(r"EVENTS (\S*) \.", out)
            assert_true(
                "SAID" in out and got is not None and events in got[1].split(","),
                f"{what}: {action} lands ({out!r})",
            )
            assert_true(
                action != drag or got is None or "click" not in got[1].split(","),
                f"{what}: a drag does not click its source ({out!r})",
            )

        # A release off the page is lost in an in-process iframe and a drop
        # outside on a top page; on the source it ends the page's own drag.
        for what, body, then, events in (
            ("a button", button + send + listen % "document", "", r"(?!.*mouseup.*mouseup).*mousedown.*,mouseup@x\b\S*"),
            ("a slider in an iframe", frame(src=f"{same}/slider"), "click('#r')", r"SAVED:(\w+),up:\1"),
            ("a chip removed by a drop outside its bar", chip, "", "kept"),
            ("a source that captures the pointer", captured, "", "pointerup"),
        ):  # fmt: skip
            out = act(body, "drag('#b', '#gone')", then=then)
            assert_true(
                "ERR" in out and re.search(rf"EVENTS {events} \.", out) is not None,
                f"{what}: a drag whose target never appears is released once, on its source ({out!r})",
            )
        print(
            "  ✓ unreachable pointer: 11 layouts refused, 27 still land, 4 failed drags released"
        )
    finally:
        h.close()
        for srv in srvs:
            srv.shutdown()


def phase_6_hidden_frame_shapes(kernel: Kernel) -> None:
    """The hidden-iframe rule holds through nesting, a contenteditable and a late reveal.

    The hidden iframe may be any ancestor of the element's document, also below
    a cross-origin one of the same process: the engine's own frame there has a
    `frameElement`, the cross-origin one above it does not.
    """
    _check_chrome("phase 6 hidden frame shapes")
    import http.server
    import threading

    pages: dict[str, str] = {}

    class _Pages(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(pages.get(self.path, "").encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    srvs = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pages) for _ in range(2)]
    for srv in srvs:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    base, other = (f"http://127.0.0.1:{srv.server_port}" for srv in srvs)

    def frame(src: str, *, hidden: bool = False) -> str:
        style = "width:300px;height:150px" + (";visibility:hidden" if hidden else "")
        return f"<iframe src='{src}' style='{style}'></iframe>"

    pages["/in"] = (
        "<button id=b onclick='this.dataset.hit=1'>b</button><input id=i>"
        "<div id=c contenteditable>old</div>"
    )
    pages["/listbox"] = (
        "<div id=c role=combobox tabindex=0>pick</div>"
        "<ul id=l role=listbox hidden><li role=option>one</li><li role=option>two</li></ul>"
        "<script>c.onclick = () => { l.hidden = false };"
        " for (const o of l.children)"
        " o.onclick = () => { c.textContent = o.textContent; l.hidden = true }</script>"
    )
    pages["/cross"] = frame(f"{other}/cross-mid")
    pages["/cross-mid"] = frame("/in", hidden=True)
    pages["/deep"] = frame("/deep-1", hidden=True)
    pages["/deep-1"] = frame("/deep-2")
    pages["/deep-2"] = frame("/in")
    pages["/editable"] = frame("/in", hidden=True)
    pages["/late"] = frame("/listbox", hidden=True)

    h = _BridgeHarness(kernel)
    try:
        h.exec(
            "from repld.browser import inject as _inj\n"
            "async def _try(coro):\n"
            "    try: return str(await coro)\n"
            "    except RuntimeError as e: return f'ERR {e}'\n"
            "async def _read(t, sel):\n"
            "    return await _inj.read_value(t, await _inj.resolve_element(t, sel))\n"
        )
        for path, what in (
            ("/cross", "a hidden iframe inside a cross-origin one"),
            ("/deep", "three iframes deep, the outermost hidden"),
        ):
            out = h.exec(
                f"_t = await browser.open('{base}{path}')\n"
                "print('click', await _try(_t.click('#b')))\n"
                "print('type', await _try(_t.type_text('#i', 'hey')))\n"
                "print('VALUE', await _read(_t, '#i'))\n"
                "print('HIT', await _inj.selector_exists(_t, '#b[data-hit]'))\n"
                "await _t.close()"
            )
            assert_true(
                "click ERR element not visible" in out and "HIT False" in out,
                f"{what}: a click is refused ({out!r})",
            )
            assert_true("VALUE hey" in out, f"{what}: the text lands ({out!r})")

        out = h.exec(
            f"_t = await browser.open('{base}/editable')\n"
            "print('type', await _try(_t.type_text('#c', 'hey')))\n"
            "print('VALUE', await _read(_t, '#c'), '.')\n"
            "await _t.close()"
        )
        assert_true(
            "value verified" in out and "VALUE hey ." in out,
            f"a contenteditable in a hidden iframe is replaced, and verified ({out!r})",
        )

        out = h.exec(
            f"_t = await browser.open('{base}/late')\n"
            "await _t.js(\"setTimeout(() => document.querySelector('iframe')"
            ".style.visibility = 'visible', 900); 1\")\n"
            "print('select', await _try(_t.select_option('#c', 'two')))\n"
            "print('FIELD', await _read(_t, '#c'))\n"
            "await _t.close()"
        )
        assert_true(
            'select selected "two"' in out and "FIELD two" in out,
            f"a custom listbox waits for its iframe to be shown ({out!r})",
        )
        print("  ✓ hidden iframe shapes: nested, cross-origin, contenteditable, late")
    finally:
        h.close()
        for srv in srvs:
            srv.shutdown()


def phase_6_engine_reinjection(kernel: Kernel) -> None:
    """The engine re-instantiates per document and per session.

    Navigation destroys the execution context (a fresh handle appears on the
    next resolve); a reattach kills the objectId with its sessionId, so
    `_reattach_core` must drop the cache — this drives the real
    `reattach_session` path against live Chrome, the same route a WebSocket
    reconnect takes.
    """
    _check_chrome("phase 6 engine reinjection")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab("<button id=x>X</button>")
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "from repld.browser import inject as _inj\n"
            "await _inj.resolve_element(_t, '#x')\n"
            "_h1 = _t._session._injected\n"
            f"await _t.navigate('data:text/html,<button id=y>Y</button><i>{_MARKER}</i>')\n"
            "await _inj.resolve_element(_t, '#y')\n"
            "_h2 = _t._session._injected\n"
            "print('NAV', bool(_h1), bool(_h2), _h1 is not _h2)\n"
            "await _t._session.browser_session.reattach_session(_t._session)\n"
            "print('REATTACH-CLEARED', _t._session._injected == {})\n"
            "await _inj.resolve_element(_t, '#y')\n"
            "print('REATTACH-RESOLVED', bool(_t._session._injected))",
            timeout=30,
        )
        assert_true(
            "NAV True True True" in out,
            f"navigation yields a fresh engine instance (got {out!r})",
        )
        assert_true(
            "REATTACH-CLEARED True" in out,
            f"reattach_session drops the stale handle (got {out!r})",
        )
        assert_true(
            "REATTACH-RESOLVED True" in out,
            f"and the next resolve re-instantiates (got {out!r})",
        )
        print(
            "  ✓ engine reinjection: per document (navigate) and per session (reattach)"
        )
    finally:
        h.close()


def phase_6_viewport_param(kernel: Kernel) -> None:
    """browser_open's viewport= pins the page to WxH at deviceScaleFactor 1.

    Without it, every measurement and screenshot needed the manual
    Emulation.setDeviceMetricsOverride dance, and forgetting it meant
    coordinate-multiplier math against a scaled capture.
    """
    _check_chrome("phase 6 viewport param")
    h = _BridgeHarness(kernel)
    try:
        url = f"data:text/html,<p>{_MARKER}-viewport</p>"
        resp = h.tool("browser_open", {"url": url, "viewport": "1234x777"})
        text = content_text(resp)
        m = re.search(r"target: (\S+)", text)
        assert_true(
            m is not None, f"open with viewport returns a target ({text[:120]!r})"
        )
        tid = m.group(1)  # type: ignore[union-attr]
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "_w = await _t.js('innerWidth'); _h = await _t.js('innerHeight')\n"
            "_dpr = await _t.js('devicePixelRatio')\n"
            # Chrome reports the emulated height off by a pixel and the ratio
            # with float wobble (1.0000000149…) — assert what matters: the
            # requested size within a pixel, at effectively scale 1.
            "print('VP-OK', _w == 1234 and abs(_h - 777) <= 1"
            " and abs(_dpr - 1) < 1e-3)"
        )
        assert_true(
            "VP-OK True" in out,
            f"viewport pinned to ~1234x777 at scale 1 (got {out!r})",
        )
        print("  ✓ browser_open viewport=: fixed size, scale 1, no multiplier math")
    finally:
        h.close()


def phase_6_observation_diff(kernel: Kernel) -> None:
    """Mutation observations carry a changes: AX-diff — appeared/gone/state —
    and suppress it across a navigation, where the whole tree is new. The tree
    itself is printed only where no diff stands for it: an open, a navigation;
    a diffed receipt carries its node count."""
    _check_chrome("phase 6 observation diff")
    h = _BridgeHarness(kernel)
    try:
        html = (
            '<button id=go onclick="this.disabled=true;'
            "document.getElementById('bye').remove();"
            "for(let i=0;i<3;i++){const b=document.createElement('button');"
            "b.textContent='port';document.body.appendChild(b)}\">Go</button>"
            "<a href='x' id=bye>Bye</a>"
            "<button id=noop>Noop</button>"
        )
        opened = content_text(
            h.tool("browser_open", {"url": f"data:text/html,{html}<i>{_MARKER}</i>"})
        )
        assert_true(
            "Noop" in opened,
            f"browser_open prints the whole tree (got {opened[:400]!r})",
        )
        m = re.search(r"target: (\S+)", opened)
        assert m is not None
        tid = m.group(1)
        resp = h.tool("browser_click", {"target": tid, "selector": "#go"})
        text = content_text(resp)
        assert_true(
            re.search(r"^tree \(\d+ nodes\): browser_tree", text, re.MULTILINE)
            is not None,
            f"a diffed receipt names the tree by its node count (got {text!r})",
        )
        tree_part = text[text.index("\ntree (") + 1 :].split("\n\n")[0]
        assert_eq(
            len(tree_part.splitlines()), 1, "a diffed receipt prints no tree line"
        )
        assert_true(
            "changes: 3 appeared, 1 gone, 1 changed" in text,
            f"diff header counts the mutation (got {text[:400]!r})",
        )
        assert_true(
            "+ button 'port' ×3" in text,
            f"identical arrivals aggregate with a multiplier (got {text[:400]!r})",
        )
        assert_true(
            "- link 'Bye'" in text,
            f"the removed link reads as gone (got {text[:400]!r})",
        )
        assert_true(
            "~ button 'Go' [none] → [disabled]" in text,
            f"same-name prop flip reads as a state change (got {text[:400]!r})",
        )

        resp = h.tool("browser_click", {"target": tid, "selector": "#noop"})
        text = content_text(resp)
        assert_true(
            "changes: none" in text,
            f"an inert click says the tree didn't move (got {text[:300]!r})",
        )

        resp = h.tool(
            "browser_navigate",
            {"target": tid, "url": f"data:text/html,<p>{_MARKER}-nav</p>"},
        )
        text = content_text(resp)
        assert_true(
            "changes: (page navigated" in text,
            f"a navigation suppresses the diff instead of dumping it (got {text[:300]!r})",
        )
        assert_true(
            f"{_MARKER}-nav" in text,
            f"a navigation prints the new page's tree (got {text[:400]!r})",
        )

        for name, call_args in (
            ("browser_navigate", {"target": tid}),
            ("browser_open", {}),
        ):
            url = f"data:text/html,<p>{_MARKER}-quiet-{name}</p>"
            text = content_text(h.tool(name, {**call_args, "url": url, "tree": False}))
            assert_true(
                re.search(r"^tree \(\d+ nodes\): browser_tree", text, re.MULTILINE)
                is not None
                and f"{_MARKER}-quiet-{name}'" not in text,
                f"{name} tree=false names the tree by its node count (got {text[:400]!r})",
            )
        print(
            "  ✓ observation diff: appeared ×N, gone, state change, none, navigation;"
            " tree only on open and navigation"
        )

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OnePage)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            slow = content_text(
                h.tool("browser_open", {"url": f"{base}/slow.html?{_MARKER}"})
            )
            assert_true(
                "RootWebArea 'one-title'" in slow and "button 'Stay'" in slow,
                f"browser_open waits for a document the server holds back 1.5 s ({slow[:400]!r})",
            )
            url = f"{base}/a.html?{_MARKER}"
            m = re.search(
                r"target: (\S+)",
                content_text(h.tool("browser_open", {"url": url})),
            )
            assert m is not None
            text = content_text(
                h.tool("browser_navigate", {"target": m.group(1), "url": url})
            )
            assert_true(
                "changes: none (AX tree unchanged)" in text
                and re.search(r"^tree \(\d+ nodes\): browser_tree", text, re.MULTILINE)
                is not None
                and "one-page" not in text,
                f"a navigate to the URL the tab shows is diffed, its tree a count ({text!r})",
            )
            tid = m.group(1)
            text = content_text(
                h.tool("browser_click", {"target": tid, "selector": "#net"})
            )
            net = text[text.index("network (") :].split("\n\n")[0].splitlines()
            assert_true(
                " 404 /missing" in net[1]
                and all(f" 200 /ok/{i} " in net[2 + i] for i in range(8))
                and net[10] == f"  + 4 more requests (browser_network {tid})"
                and len(net) == 11,
                f"a receipt's network prints the failed request first, eight others, the rest as a count ({net!r})",
            )
            text = content_text(
                h.tool("browser_click", {"target": tid, "selector": "#push"})
            )
            assert_true(
                "/pushed.html" in text.splitlines()[2]
                and "changes: none (AX tree unchanged)" in text
                and "page navigated" not in text
                and "one-page" not in text,
                f"a pushState click is diffed as the same document ({text!r})",
            )
            text = content_text(
                h.tool("browser_click", {"target": tid, "selector": "#next"})
            )
            assert_true(
                "changes: (page navigated, tree replaced)" in text
                and re.search(
                    r"^tree \(\d+ nodes\): browser_tree.*\n  RootWebArea 'one-title'\n\n",
                    text,
                    re.MULTILINE,
                )
                is not None
                and "one-page" not in text,
                f"a click that loads a new document prints the count and the root line ({text!r})",
            )
        finally:
            srv.shutdown()
        print(
            "  ✓ observation diff: a navigate to the same URL and a pushState click are"
            " diffed, a navigating click prints the count and the title, network capped,"
            " an open waits for a slow document"
        )
    finally:
        h.close()


class _OnePage(http.server.BaseHTTPRequestHandler):
    """Serves one static page, whose text a receipt's tree would carry."""

    def do_GET(self) -> None:
        """Answer every path with the same page, `/ok/*` with JSON, `/missing` with a 404, `/slow*` after 1.5 s."""
        body = (
            b"<title>one-title</title><p>one-page</p><button>Stay</button>"
            b"<button id=push onclick=\"history.pushState({},'','/pushed.html'+location.search)\">Push</button>"
            b"<button id=next onclick=\"location.assign('/b.html'+location.search)\">Next</button>"
            b"<button id=net onclick=\"for(let i=0;i<12;i++)fetch('/ok/'+i);fetch('/missing')\">Net</button>"
        )
        if self.path.startswith("/ok/"):
            body = b"{}"
        if self.path.startswith("/slow"):
            time.sleep(1.5)
        self.send_response(404 if self.path.startswith("/missing") else 200)
        self.send_header(
            "Content-Type",
            "application/json" if self.path.startswith("/ok/") else "text/html",
        )
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the suite's output free of request lines."""


def phase_6_receipt_console(kernel: Kernel) -> None:
    """A receipt prints each distinct error once with its count and every other
    level as one count line; `browser_console` still returns every entry."""
    _check_chrome("phase 6 receipt console")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab(
            '<button id=go onclick="'
            "for(let i=0;i<5;i++)console.warn('same warning');"
            "for(let i=0;i<3;i++)console.error('same error');"
            "console.error('lone error');"
            "console.log('chatty');console.log('chatty')\">Go</button>"
            "<button id=dup onclick=\"console.error(new Error('dup'));"
            "console.error(new Error('dup'))\">Dup</button>"
        )
        text = content_text(h.tool("browser_click", {"target": tid, "selector": "#go"}))
        console = text[text.index("console (") :].split("\n\n")[0].splitlines()
        expected = [
            "console (11 messages):",
            f"  {tid}  error: same error (x3)",
            f"  {tid}  error: lone error",
            f"  + 7 not shown: 5 warning, 2 log (browser_console {tid})",
        ]
        assert_eq(console, expected, "receipt console lines")
        full = content_text(h.tool("browser_console", {"target": tid}))
        counts = {
            s: full.count(s)
            for s in ("same warning", "same error", "lone error", "chatty")
        }
        assert_eq(
            counts,
            {"same warning": 5, "same error": 3, "lone error": 1, "chatty": 2},
            "browser_console returns every entry the receipt summarized",
        )
        newest = content_text(h.tool("browser_console", {"target": tid, "limit": 2}))
        assert_eq(
            (newest.count("chatty"), newest.count("same")),
            (2, 0),
            "browser_console limit= returns the newest N",
        )
        text = content_text(
            h.tool("browser_click", {"target": tid, "selector": "#dup"})
        )
        console = text[text.index("console (") :].split("\n\n")[0].splitlines()
        assert_eq(
            console,
            ["console (2 messages):", f"  {tid}  error: Error: dup (x2)"],
            "one Error message from two call sites is one counted line",
        )

        prefix = "x" * 130
        tid = h.open_tab(
            "<button id=as onclick=\"console.assert(false,'assertion failed here')\">As</button>"
            '<button id=long onclick="'
            + "".join(
                f"console.error('{prefix}/slot/{t}');"
                for t in ("A-1111", "B-2222", "C-3333")
            )
            + '">Long</button>'
            "<button id=quiet>Quiet</button>"
            "<button id=errs onclick=\"console.error(new TypeError('x'));"
            "console.error(new RangeError('y'));console.error({a:1})\">Errs</button>"
            "<button id=nl onclick=\"console.error('\\nfoo')\">Nl</button>"
            "<button id=odd onclick=\"console.error(Symbol('s'));console.error(42n);"
            "console.error('msg',new Error('y'))\">Odd</button>"
        )
        text = content_text(h.tool("browser_click", {"target": tid, "selector": "#as"}))
        console = text[text.index("console (") :].split("\n\n")[0].splitlines()
        assert_eq(
            console,
            ["console (1 messages):", f"  {tid}  assert: assertion failed here"],
            "a failed assert prints as its own line",
        )
        text = content_text(
            h.tool("browser_click", {"target": tid, "selector": "#long"})
        )
        console = text[text.index("console (") :].split("\n\n")[0].splitlines()
        assert_eq(
            console,
            ["console (3 messages):"] + [f"  {tid}  error: {prefix[:120]}"] * 3,
            "errors equal only in their cut prefix stay three lines, with no count",
        )
        text = content_text(
            h.tool("browser_click", {"target": tid, "selector": "#quiet"})
        )
        assert_true(
            "\nconsole (0 messages)" in text,
            f"a click that logs nothing says so (got {text[-300:]!r})",
        )
        text = content_text(
            h.tool("browser_click", {"target": tid, "selector": "#errs"})
        )
        console = text[text.index("console (") :].split("\n\n")[0].splitlines()
        assert_eq(
            console,
            [
                "console (3 messages):",
                f"  {tid}  error: TypeError: x",
                f"  {tid}  error: RangeError: y",
                f"  {tid}  error: Object",
            ],
            "Error objects print one line each, their first line, no stack",
        )
        full = content_text(h.tool("browser_console", {"target": tid}))
        assert_true(
            "TypeError: x" in full and "RangeError: y" in full and "Object" in full,
            f"browser_console reads the same text ({full[-600:]!r})",
        )
        text = content_text(h.tool("browser_click", {"target": tid, "selector": "#nl"}))
        console = text[text.index("console (") :].split("\n\n")[0].splitlines()
        assert_eq(
            console,
            ["console (1 messages):", f"  {tid}  error: foo"],
            "a text opening with a newline prints its first non-empty line",
        )

        odd = ("Symbol(s)", "42n", "msg")
        text = content_text(
            h.tool("browser_click", {"target": tid, "selector": "#odd"})
        )
        console = text[text.index("console (") :].split("\n\n")[0].splitlines()
        assert_eq(
            console,
            ["console (3 messages):"] + [f"  {tid}  error: {t}" for t in odd],
            "a symbol, a bigint and a string beside an Error print their text",
        )
        full = content_text(h.tool("browser_console", {"target": tid}))
        cell = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print(_t._chrome_target_id)\n"
            "print([e.text for e in _t.console()])"
        )
        chrome_id = cell.splitlines()[0].strip()
        token = json.loads(paths.hint_for(paths.socket_path(kernel.cwd)).read_text())[
            "token"
        ]
        status, body = _dashboard_rpc(
            kernel, "browser.console", {"target_id": chrome_id}, token
        )
        dash = [r["text"] for r in json.loads(body)["result"]] if status == 200 else []
        readers = {
            "browser_console": full,
            "tab.console()": cell,
            "dashboard": "\n".join(dash),
        }
        missing = {k: [t for t in odd if t not in v] for k, v in readers.items()}
        assert_eq(
            {k: v for k, v in missing.items() if v},
            {},
            f"every reader has the receipt's text (dashboard {status} {body[:300]!r})",
        )
        print(
            "  ✓ receipt console: errors and asserts collapsed by first line with a"
            " count, other levels one line, none said, first non-empty line;"
            " receipt, browser_console, tab.console() and dashboard agree"
        )
    finally:
        h.close()


def phase_6_hover_and_drag(kernel: Kernel) -> None:
    """browser_hover parks the pointer (hover-revealed UI enters the diff and
    stays clickable, and a presentational reveal falls back to the dom: line);
    browser_drag presses, moves with buttons=1, releases — micro-stepping out
    of a small origin, dwelling at the drop point for a debounced drop
    handler, and re-resolving a drop zone that mounts on dragstart."""
    _check_chrome("phase 6 hover and drag")
    h = _BridgeHarness(kernel)
    try:
        # No literal '#' anywhere in the markup: everything past one is the
        # data: URL's fragment, and the page silently truncates there —
        # attribute selectors and named colors instead.
        tid = h.open_tab(
            "<style>div[id=menu]{display:none}"
            "div[id=zone]:hover div[id=menu]{display:block}</style>"
            "<div id=zone><button id=trig>Trigger</button>"
            "<div id=menu><button onclick='window.picked=1'>Reveal</button></div>"
            "</div>"
            '<div id=src style="position:absolute;left:20px;top:120px;'
            'width:40px;height:40px;background:blue"></div>'
            '<div id=dst style="position:absolute;left:220px;top:120px;'
            'width:60px;height:60px;background:green"></div>'
            '<div id=src2 style="position:absolute;left:20px;top:220px;'
            'width:40px;height:40px;background:red"></div>'
            '<div id=port style="position:absolute;left:400px;top:120px;'
            'width:10px;height:10px;background:black"></div>'
            '<div id=pdst style="position:absolute;left:400px;top:220px;'
            'width:40px;height:40px;background:gray"></div>'
            '<div id=jsrev style="position:absolute;left:400px;top:20px;'
            'width:60px;height:30px;background:orange"></div>'
            '<div id=dsrc style="position:absolute;left:440px;top:380px;'
            'width:20px;height:20px;background:teal"></div>'
            '<div id=dtgt style="position:absolute;left:700px;top:380px;'
            'width:30px;height:30px;background:pink"></div>'
            "<script>"
            "let down=0,moves=0;"
            "document.getElementById('src').addEventListener('mousedown',()=>{down=1});"
            "document.addEventListener('mousemove',e=>{if(down&&e.buttons===1)moves++});"
            "document.addEventListener('mouseup',e=>{if(down){"
            "window.moveCount=moves;"
            "const d=document.getElementById('dst').getBoundingClientRect();"
            "window.dropped=e.clientX>=d.left&&e.clientX<=d.right"
            "&&e.clientY>=d.top&&e.clientY<=d.bottom;down=0}});"
            "document.getElementById('src2').addEventListener('mousedown',()=>{"
            "const z=document.createElement('div');z.id='dz';"
            "z.style.cssText='position:absolute;left:220px;top:220px;"
            "width:60px;height:60px;background:yellow';"
            "z.addEventListener('mouseup',()=>{window.dropped2=1});"
            "document.body.appendChild(z)});"
            # A 10px port with a dnd slop threshold: the first move after
            # mousedown must land inside the port AND >=1.5px away to arm —
            # a first move outside disarms for good. The failure browser_drag
            # shipped with: distance/steps px on step one exits the origin.
            "let pd=null,armed=false;"
            "document.getElementById('port').addEventListener('mousedown',e=>{"
            "pd={x:e.clientX,y:e.clientY};armed=false;window.slopFail=0});"
            "document.addEventListener('mousemove',e=>{if(!pd||armed)return;"
            "const r=document.getElementById('port').getBoundingClientRect();"
            "const inside=e.clientX>=r.left&&e.clientX<=r.right"
            "&&e.clientY>=r.top&&e.clientY<=r.bottom;"
            "if(inside){if(Math.hypot(e.clientX-pd.x,e.clientY-pd.y)>=1.5)armed=true}"
            "else{window.slopFail=1;pd=null}});"
            "document.addEventListener('mouseup',e=>{if(pd&&armed){"
            "const d=document.getElementById('pdst').getBoundingClientRect();"
            "window.edge=(e.clientX>=d.left&&e.clientX<=d.right"
            "&&e.clientY>=d.top&&e.clientY<=d.bottom)?1:0}pd=null});"
            # Presentational reveal: mounts three empty divs — invisible to
            # the AX tree, so only the dom: fallback line can report it.
            "document.getElementById('jsrev').addEventListener('mouseenter',()=>{"
            "for(let i=0;i<3;i++){document.body.appendChild("
            "document.createElement('div'))}});"
            # A drop handler that debounces its own hit-detection on move
            # events, the shape browser_drag's dwell_ms exists for: armed
            # only after 80ms of continuous inside-target movement, and a
            # release before that doesn't count as a drop.
            "document.getElementById('dsrc').addEventListener('mousedown',()=>{"
            "window.dwellDropped=undefined;window.__dwellIn=null;"
            "window.__dwellArmed=false});"
            "document.addEventListener('mousemove',e=>{if(e.buttons!==1)return;"
            "const r=document.getElementById('dtgt').getBoundingClientRect();"
            "const inside=e.clientX>=r.left&&e.clientX<=r.right"
            "&&e.clientY>=r.top&&e.clientY<=r.bottom;"
            "if(inside){if(window.__dwellIn===null)window.__dwellIn=performance.now();"
            "if(performance.now()-window.__dwellIn>=80)window.__dwellArmed=true;}"
            "else{window.__dwellIn=null;window.__dwellArmed=false}});"
            "document.getElementById('dtgt').addEventListener('mouseup',()=>{"
            "window.dwellDropped=window.__dwellArmed?1:0});"
            "</script>"
        )

        # Coordinate hover first, while the pointer is still parked at the
        # tab's origin: (430,35) is jsrev's center, and the reveal it
        # triggers is AX-invisible — both quirks in one call.
        resp = h.tool("browser_hover", {"target": tid, "selector": "430,35"})
        text = content_text(resp)
        first = text.splitlines()[0]
        assert_true(
            first.startswith("hovering: (430,35)"),
            f"coordinate hover receipt (got {first!r})",
        )
        assert_true(
            "changes: none in the AX tree — dom: +3" in text,
            f"AX-silent reveal falls back to the dom: line (got {text[:400]!r})",
        )

        resp = h.tool("browser_hover", {"target": tid, "selector": "#trig"})
        text = content_text(resp)
        first = text.splitlines()[0]
        assert_true(first.startswith("hovering:"), f"hover receipt (got {first!r})")
        assert_true(
            "+ button 'Reveal'" in text,
            f"the diff reports what the hover revealed (got {text[:400]!r})",
        )
        resp = h.tool("browser_click", {"target": tid, "selector": "text=Reveal"})
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('PICKED', await _t.js('window.picked'))"
        )
        assert_true(
            "PICKED 1" in out,
            f"hover-revealed UI stayed up for the click (got {out!r})",
        )

        resp = h.tool("browser_drag", {"target": tid, "from": "#src", "to": "#dst"})
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith("dragged:") and "warning" not in first,
            f"drag receipt names both endpoints cleanly (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('DROP', await _t.js('window.dropped'),"
            " await _t.js('window.moveCount'))"
        )
        assert_true(
            "DROP True" in out,
            f"the release landed inside the drop target (got {out!r})",
        )
        moves = int(out.split("DROP True", 1)[1].split()[0])
        assert_true(
            moves >= 10,
            f"the gesture was paced moves with buttons=1, not a teleport ({moves})",
        )

        resp = h.tool("browser_drag", {"target": tid, "from": "#src2", "to": "#dz"})
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith("dragged:"),
            f"deferred-target drag receipt (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('DROP2', await _t.js('window.dropped2'))"
        )
        assert_true(
            "DROP2 1" in out,
            f"a drop zone that mounts on dragstart is reachable (got {out!r})",
        )

        resp = h.tool("browser_drag", {"target": tid, "from": "#port", "to": "#pdst"})
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith("dragged:"),
            f"small-origin drag receipt (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('EDGE', await _t.js('window.edge'),"
            " 'SLOP', await _t.js('window.slopFail'))"
        )
        assert_true(
            "EDGE 1 SLOP 0" in out,
            f"micro-steps arm a 10px origin's slop threshold before leaving it"
            f" (got {out!r})",
        )

        resp = h.tool(
            "browser_drag",
            {"target": tid, "from": "#dsrc", "to": "#dtgt", "dwell_ms": 0},
        )
        first = content_text(resp).splitlines()[0]
        assert_true(first.startswith("dragged:"), f"dwell_ms=0 receipt (got {first!r})")
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('DWELL0', await _t.js('window.dwellDropped'))"
        )
        assert_true(
            "DWELL0 0" in out,
            f"arrive-then-release doesn't arm a debounced drop handler (got {out!r})",
        )

        resp = h.tool("browser_drag", {"target": tid, "from": "#dsrc", "to": "#dtgt"})
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith("dragged:"), f"default-dwell receipt (got {first!r})"
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('DWELL1', await _t.js('window.dwellDropped'))"
        )
        assert_true(
            "DWELL1 1" in out,
            f"the default dwell arms a debounced drop handler before release"
            f" (got {out!r})",
        )
        print(
            "  ✓ hover parks + reveals (dom: fallback, x,y form); drag is atomic,"
            " paced, micro-stepped, dwells for debounced drop handlers, and"
            " resolves mid-gesture"
        )
    finally:
        h.close()


def phase_6_select_type_filter(kernel: Kernel) -> None:
    """select_option types into an aria-autocomplete field so an option below
    a virtualized list's render window becomes reachable."""
    _check_chrome("phase 6 select type-filter")
    h = _BridgeHarness(kernel)
    try:
        # 30 statuses, list renders only the first 5 matching the filter —
        # the Jira Replace-status shape, where "Eskalert" sits below the
        # render window until the filter narrows it in.
        tid = h.open_tab(
            "<div role=combobox>"
            "<input id=cb aria-autocomplete=list oninput='filt(this.value)'"
            " onfocus='filt(this.value)'>"
            "<span id=vv></span></div>"
            "<div id=lb role=listbox></div>"
            "<script>"
            "const ALL=[...Array(30)].map((_,i)=>'Status'+i).concat(['Eskalert']);"
            "function filt(q){const lb=document.getElementById('lb');"
            "lb.innerHTML='';"
            "ALL.filter(o=>o.toLowerCase().includes(q.toLowerCase())).slice(0,5)"
            ".forEach(o=>{const d=document.createElement('div');"
            "d.setAttribute('role','option');d.textContent=o;"
            "d.onclick=()=>{window.chosen=o;"
            "document.getElementById('vv').textContent=o};"
            "lb.appendChild(d)})}"
            "</script>"
        )
        resp = h.tool(
            "browser_select",
            {"target": tid, "selector": "#cb", "option": "Eskalert"},
        )
        first = content_text(resp).splitlines()[0]
        assert_true(
            first.startswith('selected "Eskalert"'),
            f"the below-the-fold option was reached (got {first!r})",
        )
        assert_true(
            "(typed to filter)" in first,
            f"the receipt says the filter path did it (got {first!r})",
        )
        assert_true(
            "not verified" not in first,
            f"the rendered value verifies (got {first!r})",
        )
        out = h.exec(
            f"_t = await browser.get({tid!r})\n"
            "print('CHOSEN', await _t.js('window.chosen'))"
        )
        assert_true("CHOSEN Eskalert" in out, f"the option click landed (got {out!r})")
        print("  ✓ select_option: aria-autocomplete filter reaches virtualized options")
    finally:
        h.close()


def phase_6_pill_gate_withdrawn(kernel: Kernel) -> None:
    """A pinned tab's pill drops a gate that ended anywhere but on the pill.

    The pill's queue entry used to leave only by a click, so a gate answered
    from a modal, the CLI or a timeout left live-looking buttons on the page.
    The second half queues a gate behind the first: withdrawing the active
    one must promote the queued one, not blank the pill.
    """
    _check_chrome("phase 6 pill gate withdrawn")
    from phases.gates import _gate_cli, _pending

    h = _BridgeHarness(kernel)

    def pill() -> tuple[str, int]:
        """The prompt and button count the pill shows now; ('', 0) once its gate area is hidden."""
        out = h.exec(
            "print(await t.js(\"(a => a.style.display === 'none' ? '|0' : "
            "document.getElementById('__repld_gate_prompt').textContent + '|' + "
            "a.querySelectorAll('button').length)("
            "document.getElementById('__repld_gate_area'))\"))"
        )
        text, _, count = out.strip().rpartition("|")
        return text, int(count)

    def wait_pill(want: tuple[str, int], label: str) -> None:
        deadline = time.monotonic() + 10
        got = pill()
        while got != want and time.monotonic() < deadline:
            time.sleep(0.2)
            got = pill()
        assert_eq(got, want, label)

    def open_gate(prompt: str) -> str:
        h.b.exec(f"await t.confirm({prompt!r})", timeout=1.0, call_timeout=15.0)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            found = [g for g in _pending(kernel) if g["prompt"] == prompt]
            if found:
                return found[0]["gate_id"]
            time.sleep(0.2)
        raise AssertionError(f"gate {prompt!r} never opened")

    def answer(gate_id: str) -> None:
        proc = _gate_cli(kernel, "answer", gate_id, "y")
        assert_eq(proc.returncode, 0, f"CLI answer lands (stderr: {proc.stderr})")

    try:
        tid = h.open_tab("<h1>pill</h1>")
        h.exec(f"t = await browser.get({tid!r})\nawait t.pin('pill withdraw')")
        first = open_gate("First?")
        wait_pill(("First?", 2), "the pill shows the first gate")
        answer(first)
        wait_pill(("", 0), "a CLI answer withdraws the pill's buttons")
        print("  ✓ a gate answered off the pill leaves no buttons behind")

        first = open_gate("Active?")
        second = open_gate("Queued?")
        wait_pill(("Active?", 2), "the first gate is the active one")
        answer(first)
        wait_pill(("Queued?", 2), "withdrawing the active gate promotes the queued one")
        answer(second)
        wait_pill(("", 0), "and the promoted one is withdrawn the same way")
        print("  ✓ withdrawing the active gate promotes the queued one")
    finally:
        h.close()


def phase_6_pill_unpin(kernel: Kernel) -> None:
    """The pill's Unpin button ends the pin for good and leaves an open gate answerable.

    The wait past one heartbeat is the point: a beat that finds the pill gone
    on the same origin re-injects it unless the kernel heard of the unpin.
    """
    _check_chrome("phase 6 pill unpin")
    from phases.gates import _gate_cli, _pending

    h = _BridgeHarness(kernel)

    def page(expr: str) -> str:
        return h.exec(f"print(await t.js({expr!r}))").strip()

    try:
        tid = h.open_tab("<h1>unpin</h1>")
        h.exec(f"t = await browser.get({tid!r})\nawait t.pin('unpin me')")
        h.b.exec("await t.confirm('Still open?')", timeout=1.0, call_timeout=15.0)
        deadline = time.monotonic() + 10
        while (
            page("!!document.querySelector('#__repld_gate_buttons button')") != "True"
        ):
            assert_true(time.monotonic() < deadline, "the gate reaches the pill")
            time.sleep(0.2)

        h.exec("await t.click('#__repld_unpin')")
        push = h.b.wait_notification(
            "notifications/claude/channel",
            kind="pin_lost",
            where=lambda m: m["params"]["meta"].get("by") == "human",
        )
        assert_true(
            "unpinned by the human" in push["params"]["content"]
            and "repld gate" in push["params"]["content"],
            f"the push says who unpinned and where the gate went (got {push!r})",
        )
        gone = "!window.__repld_pill && !window.__repld_beforeunload"
        assert_eq(page(gone), "True", "the pill and its unload guard are gone")
        assert_eq(h.exec("print(t._pinned)").strip(), "False", "kernel agrees")
        time.sleep(6)
        assert_eq(page(gone), "True", "no heartbeat puts the pill back")

        gates = [g for g in _pending(kernel) if g["prompt"] == "Still open?"]
        assert_eq(len(gates), 1, "unpinning does not answer the open gate")
        proc = _gate_cli(kernel, "answer", gates[0]["gate_id"], "y")
        assert_eq(proc.returncode, 0, f"it is still answerable ({proc.stderr})")

        h.exec("await t.pin('again')")
        assert_eq(page("!!window.__repld_pill"), "True", "a later pin() works")
        h.exec(
            'await t.js("delete window.__repld_resolve; '
            "document.getElementById('__repld_unpin').click()\")"
        )
        h.b.wait_notification(
            "notifications/claude/channel",
            kind="pin_lost",
            where=lambda m: m["params"]["meta"].get("by") == "human",
            timeout=10.0,
        )
        assert_eq(page(gone), "True", "an unpin with no binding is not undone")
        print("  ✓ the pill's Unpin button ends the pin and spares the open gate")
    finally:
        h.close()


def phase_6_every_tab_fusion(kernel: Kernel) -> None:
    """every(tab=pattern) resolves browser.get(pattern) fresh every tick.

    Closing the matched tab mid-run and opening a fresh one in its place is
    the case a captured-once Tab can't recover from on its own; a fresh
    resolve each tick self-heals to the replacement with no ticker restart.
    """
    _check_chrome("phase 6 every tab fusion")
    h = _BridgeHarness(kernel)

    def next_tick(pred, desc: str, timeout: float = 8.0) -> dict:
        # Successful ticks keep pushing every 0.3s between our exec calls, so
        # the next queued kind=every notification is not necessarily the one a
        # step is about — an "A" tick in flight when the close lands, or a
        # second error tick before the replacement tab opens. Consume until
        # `pred` matches; wait_notification's stash keeps skipped ones from
        # being lost to other assertions.
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no every tick matching {desc} within {timeout}s")
            n = h.b.wait_notification(
                "notifications/claude/channel", kind="every", timeout=remaining
            )["params"]
            if n["meta"].get("label") == "tab_fuse" and pred(n):
                return n

    try:
        pattern = f"*{_MARKER}*"
        h.open_tab("<span id=v>A</span>")

        resp = h.tool(
            "exec",
            {
                "code": (
                    f"@every(0.3, tab={pattern!r}, label='tab_fuse')\n"
                    "async def _tab_fuse(tab):\n"
                    "    return await tab.js(\"document.getElementById('v').textContent\")\n"
                )
            },
        )
        assert_true(
            not resp["result"].get("isError", False),
            f"tab-fused ticker defined ok: {resp['result']}",
        )

        first = next_tick(lambda n: not n["meta"].get("error"), "a success tick")
        assert_eq(first["content"], "A", "first tick reads the live tab's DOM")
        print("  ✓ every(tab=): first tick resolves a live Tab and reads its DOM")

        # Close the matched tab out from under the ticker.
        h.exec(f"_t_kill = await browser.get({pattern!r}); await _t_kill.close()")
        next_tick(lambda n: n["meta"].get("error") == "1", "an error tick")
        print("  ✓ every(tab=): a closed tab errors the tick, doesn't kill the ticker")

        # A fresh matching tab appears; the next tick should find it on its own.
        h.open_tab("<span id=v>B</span>")
        healed = next_tick(lambda n: n.get("content") == "B", "a 'B' success tick")
        assert_eq(healed["content"], "B", "next tick resolves the replacement tab")
        print("  ✓ every(tab=): self-heals to a replacement tab, no ticker restart")

        h.exec("_tab_fuse.cancel()")
    finally:
        h.close()


def phase_6_seeded_tree(kernel: Kernel) -> None:
    """seeded_tree / browser_tree(at=...) returns an elided tree rooted at the
    hit element with real [ref=eN] handles, reports an iframe redirect for a
    hit on a cross-origin iframe, and captures a crop screenshot.

    Exercises the three main branches: a visible DOM element hit, an iframe
    hit (OOPIF -- DOM.getNodeForLocation returns the iframe element itself),
    and a coordinate whose DOM element has no AX representation.
    """
    _check_chrome("phase 6 seeded tree")
    h = _BridgeHarness(kernel)
    try:
        # --- 1. Visible element: button at known coordinates -----------------
        page_btn = (
            "<body style='margin:0'>"
            "<button id=btn style='position:absolute;left:50px;top:30px;"
            "width:120px;height:40px'>Submit</button>"
        )
        tid = h.open_tab(page_btn)
        resp = h.tool("browser_tree", {"target": tid, "at": "110,50"})
        text = content_text(resp)
        assert_true(
            "seed: (110,50)" in text,
            f"seed header names the coordinate (got {text[:200]!r})",
        )
        assert_true(
            re.search(r"\[ref=f\d+e\d+\]", text) is not None,
            f"tree carries real [ref=eN] handles (got {text[:300]!r})",
        )
        assert_true(
            "Submit" in text,
            f"the button's name appears in the tree (got {text[:300]!r})",
        )
        assert_true(
            "screenshot:" in text,
            f"a screenshot crop is captured (got {text[:400]!r})",
        )
        m = re.search(r"\[ref=(f\d+e\d+)\]", text)
        assert m is not None
        ref = m.group(1)
        resp2 = h.tool("browser_click", {"target": tid, "selector": f"aria-ref={ref}"})
        first_line = content_text(resp2).splitlines()[0]
        assert_true(
            first_line.startswith("clicked:"),
            f"the seeded ref resolves in a click (got {first_line!r})",
        )
        print("  ✓ seeded_tree: visible element yields ref handles + screenshot crop")

        # --- 2. Iframe redirect: a cross-origin iframe (OOPIF) --------------
        # DOM.getNodeForLocation returns the <iframe> element itself for an
        # out-of-process frame, triggering seeded_tree's iframe redirect path.
        # The iframe points to a different loopback port that nothing listens
        # on -- Chrome still creates the OOPIF frame boundary.
        page_iframe = (
            "<body style='margin:0'>"
            "<iframe id=frm src='http://127.0.0.1:1/x' style='position:absolute;"
            "left:20px;top:20px;width:300px;height:200px;border:0'></iframe>"
        )
        tid2 = h.open_tab(page_iframe)
        resp = h.tool("browser_tree", {"target": tid2, "at": "150,120"})
        text = content_text(resp)
        assert_true(
            "lands inside an iframe" in text,
            f"an iframe hit reports the redirect (got {text[:300]!r})",
        )
        assert_true(
            "re-issue" in text,
            f"the redirect tells the caller to re-issue (got {text[:300]!r})",
        )
        print("  ✓ seeded_tree: iframe hit returns redirect with local coordinates")

        # --- 3. No AX node: aria-hidden SVG ---------------------------------
        # An aria-hidden element has no AX representation; the DOM walk may
        # find an accessible ancestor (the body), or may not. Either path
        # must return without error.
        page_hidden = (
            "<body style='margin:0'>"
            "<svg aria-hidden=true style='position:absolute;left:50px;top:50px;"
            "width:80px;height:80px'><circle cx=40 cy=40 r=30/></svg>"
        )
        tid3 = h.open_tab(page_hidden)
        resp = h.tool("browser_tree", {"target": tid3, "at": "90,90"})
        text = content_text(resp)
        has_seed = "seed: (90,90)" in text
        has_no_node = "no accessibility node at this point" in text
        assert_true(
            has_seed or has_no_node,
            f"aria-hidden hit returns either a seeded tree or the no-node "
            f"fallback (got {text[:300]!r})",
        )
        print(
            "  ✓ seeded_tree: aria-hidden element returns gracefully "
            f"({'DOM-walked to ancestor' if has_seed else 'no AX node'})"
        )
    finally:
        h.close()


def phase_6_set_files_hidden(kernel: Kernel) -> None:
    """set_files on a real backgrounded tab verifies readability; on a frozen one the
    bounded probe reports instead of hanging or raising."""
    _check_chrome("phase 6 set_files hidden")
    import pathlib

    h = _BridgeHarness(kernel)
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
        f.write(b"hello")
    path = f.name

    def _set_files(tid: str) -> tuple[float, str]:
        h.tool(
            "browser_js",
            {"target": tid, "code": "document.getElementById('f').click(); 1"},
        )
        t0 = time.monotonic()
        text = content_text(
            h.tool("browser_set_files", {"target": tid, "paths": [path]})
        )
        return time.monotonic() - t0, text

    def _lifecycle(tid: str, state: str) -> None:
        h.tool(
            "browser_cdp",
            {
                "target": tid,
                "method": "Page.setWebLifecycleState",
                "params": {"state": state},
            },
        )

    frozen = ""
    try:
        hidden = h.open_tab("<input type=file id=f>")
        frozen = h.open_tab("<input type=file id=f>")
        h.open_tab("<p>front</p>")  # a newer tab backgrounds both
        vis = content_text(
            h.tool("browser_js", {"target": hidden, "code": "document.visibilityState"})
        )
        assert_true("hidden" in vis, f"the first tab is really backgrounded ({vis!r})")

        took, text = _set_files(hidden)
        assert_true(
            f"1 file(s) set on {hidden}" in text and "not verified" not in text,
            f"a backgrounded tab's probe still verifies ({text[:200]!r})",
        )
        assert_true(took < 4, f"and answers well inside the bound ({took:.1f}s)")
        print("  ✓ set_files probe: a real backgrounded tab verifies, no note")

        _lifecycle(frozen, "frozen")
        took, text = _set_files(frozen)
        assert_true(
            f"1 file(s) set on {frozen}" in text and "not verified" in text,
            f"a frozen tab's stalled probe reports instead of raising ({text[:200]!r})",
        )
        assert_true(took < 15, f"and returns near the 5 s bound ({took:.1f}s)")
        print("  ✓ set_files probe: a frozen tab returns the 'not verified' note")
    finally:
        if frozen:
            _lifecycle(frozen, "active")
        pathlib.Path(path).unlink(missing_ok=True)
        h.close()


def phase_6_auth_policy(_kernel: Kernel) -> None:
    """`_handle_auth`'s answer, in isolation — no Chrome.

    A pre-arm answers whoever holds the tab; otherwise the claim decides as
    for dialogs: cancelled (and pushed to the claim) inside an agent action
    or on a taken tab, returned to Chrome's own prompt (`Default`) with no
    agent claim, and that hand-off is pushed to the tab's claim or dropped.
    """

    class _Cdp:
        def __init__(
            self, *, taken: bool = False, depth: int = 0, claim: object = None
        ) -> None:
            self.port = 9222
            self.chrome_target_id = "abcdef123456"
            self.taken = taken
            self._action_depth = depth
            self.in_action = depth > 0
            self.route_to = claim
            self._auth_policy: dict | None = None
            self._auth_log: list[dict] = []
            self.sent: list[dict] = []

        async def execute(self, method: str, params: dict | None = None) -> dict:
            self.sent.append(params or {})
            return {}

    import repld.browser.cdp as _cdp_mod
    from repld.browser.cdp import _handle_auth

    challenge = {"requestId": "r1", "authChallenge": {"realm": "r", "scheme": "basic"}}

    def _answer(cdp: _Cdp) -> str:
        return cdp.sent[-1]["authChallengeResponse"]["response"]

    collected: list[str] = []
    real_push = _cdp_mod.push_channel
    _cdp_mod.push_channel = lambda text, *a, **k: collected.append(text)  # type: ignore[assignment]

    async def _run() -> None:
        # Pre-armed: answered once wherever it lands, nothing pushed.
        cdp = _Cdp()
        cdp._auth_policy = {"username": "u", "password": "p"}
        await _handle_auth(cdp, challenge)  # type: ignore[arg-type]
        assert_eq(
            cdp.sent[-1]["authChallengeResponse"],
            {"response": "ProvideCredentials", "username": "u", "password": "p"},
            "pre-armed: credentials provided",
        )
        assert_eq(cdp._auth_policy, None, "pre-arm is consumed")
        assert_eq(cdp._auth_log[-1]["source"], "pre-armed", "logged as pre-armed")
        assert_eq(collected, [], "pre-armed: no push")

        # Inside an agent action: cancelled, the claim told to pre-arm.
        cdp = _Cdp(depth=1, claim=object())
        await _handle_auth(cdp, challenge)  # type: ignore[arg-type]
        assert_eq(_answer(cdp), "CancelAuth", "in action: cancelled")
        assert_eq(cdp._auth_log[-1]["source"], "auto", "in action: logged as auto")
        assert_true(
            len(collected) == 1 and "expect_auth" in collected[-1],
            f"in action: the claim is told to pre-arm ({collected!r})",
        )
        collected.clear()

        # Taken, between actions: the same.
        cdp = _Cdp(taken=True, claim=object())
        await _handle_auth(cdp, challenge)  # type: ignore[arg-type]
        assert_eq(_answer(cdp), "CancelAuth", "taken tab: cancelled")
        assert_eq(len(collected), 1, "taken tab: pushed to the owner")
        collected.clear()

        # No agent claim: Chrome's own prompt; the tab's claim (a task that
        # acted earlier, or the tail) hears it was left there.
        cdp = _Cdp(claim=object())
        await _handle_auth(cdp, challenge)  # type: ignore[arg-type]
        assert_eq(_answer(cdp), "Default", "no agent claim: returned to Chrome")
        assert_eq(cdp._auth_log[-1]["source"], "human", "logged as the human's")
        assert_true(
            len(collected) == 1 and "Chrome's own prompt" in collected[-1],
            f"no agent claim: the claim hears the hand-off ({collected!r})",
        )
        collected.clear()

        # The grace tail only routes, it never answers.
        cdp = _Cdp(claim=object())
        cdp.in_action = True
        await _handle_auth(cdp, challenge)  # type: ignore[arg-type]
        assert_eq(_answer(cdp), "Default", "grace tail: returned to Chrome")
        collected.clear()

        # No claim at all: returned to Chrome, dropped, never broadcast.
        cdp = _Cdp()
        await _handle_auth(cdp, challenge)  # type: ignore[arg-type]
        assert_eq(_answer(cdp), "Default", "unclaimed: returned to Chrome")
        assert_eq(collected, [], "unclaimed: the hand-off is dropped, not broadcast")

    try:
        asyncio.run(_run())
    finally:
        _cdp_mod.push_channel = real_push
    print("  ✓ auth policy: pre-arm, action/taken cancel, Chrome's prompt otherwise")


def phase_6_auth_live(kernel: Kernel) -> None:
    """HTTP auth challenges follow the tab's claim, against a real Chrome and
    a local Basic-auth server: an agent's own navigation is cancelled and
    reported to it, a pre-arm answers it, a taken tab cancels between
    actions, and an unclaimed tab's challenge is returned to Chrome.

    Each scenario uses its own realm and directory: Chrome caches Basic
    credentials per realm and sends them preemptively for every path under
    an authenticated one's directory, so `/r2` would cover `/r3` (both under
    `/`) and stop the challenge after the pre-armed success.
    Whether Chrome then holds the request for a prompt (the headless
    throwaway does) or cancels is Chrome's; the live assertion is only that
    repld did not answer.
    """
    _check_chrome("phase 6 auth live")
    import base64
    import http.server
    import threading

    token = base64.b64encode(b"u:p").decode()

    class _Auth(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            realm = self.path.strip("/").split("/")[0]
            if not realm:
                body, status = b"<p>home</p>", 200
            elif self.headers.get("Authorization") == f"Basic {token}":
                body, status = b"GRANTED", 200
            else:
                body, status = b"DENIED", 401
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", f'Basic realm="{realm}"')
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Auth)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    a = _BridgeHarness(kernel)

    def _got(text: str, timeout: float) -> bool:
        try:
            a.b.wait_notification(
                "notifications/claude/channel",
                kind="auth",
                where=lambda m: text in m["params"]["content"],
                timeout=timeout,
            )
        except TimeoutError:
            return False
        return True

    race = (
        "Promise.race([fetch('{path}').then(r => 'S' + r.status), "
        "new Promise(r => setTimeout(() => r('PENDING'), 3000))])"
    )
    try:
        out = a.exec(f"_at = await browser.open('{base}/')\nprint('T', _at.target_id)")
        m = re.search(r"T (\S+)", out)
        assert m, f"open carries no target ({out!r})"
        tid = m.group(1)

        # The agent's own navigation: cancelled inside its span, reported to it.
        out = a.exec(
            f"await _at.navigate('{base}/r1/x')\n"
            "print('BODY', await _at.js('document.body.textContent'), "
            "_at._session._auth_log[-1]['source'])\n"
        )
        assert_true("BODY DENIED auto" in out, f"agent navigation: cancelled ({out!r})")
        assert_true(_got("realm='r1'", 5), "and the action's session is told")
        print("  ✓ auth live: an agent's own challenge is cancelled and reported")

        # Pre-armed: answered.
        out = a.exec(
            "await _at.expect_auth('u', 'p')\n"
            f"await _at.navigate('{base}/r2/x')\n"
            "print('BODY', await _at.js('document.body.textContent'), "
            "_at._session._auth_log[-1]['resolved'])\n"
        )
        assert_true("BODY GRANTED True" in out, f"pre-armed: granted ({out!r})")
        print("  ✓ auth live: a pre-arm answers the challenge")

        # Taken: a challenge between actions is still the agent's.
        a.tool("browser_take", {"target": tid})
        out = a.exec(
            f"print('R', await _at.js({race.format(path='/r3/x')!r}), "
            "_at._session._auth_log[-1]['source'])\n"
        )
        assert_true("R S401 auto" in out, f"taken tab: cancelled ({out!r})")
        assert_true(_got("realm='r3'", 5), "and the owner is told")
        print("  ✓ auth live: a taken tab cancels between actions")

        # Released, past the grace tail: returned to Chrome, nobody woken.
        a.tool("browser_release", {"target": tid})
        out = a.exec(
            "import asyncio\nawait asyncio.sleep(2)\n"
            f"print('R', await _at.js({race.format(path='/r4/x')!r}), "
            "_at._session._auth_log[-1]['source'])\n",
            timeout=30,
        )
        assert_true(
            "R S401 human" in out or "R PENDING human" in out,
            f"unclaimed tab: returned to Chrome ({out!r})",
        )
        assert_true(not _got("realm='r4'", 2), "and no session is woken")
        print(
            "  ✓ auth live: an unclaimed tab's challenge goes to Chrome "
            f"({'cancelled, headless' if 'S401' in out else 'prompt pending'})"
        )
    finally:
        with contextlib.suppress(Exception):
            a.exec("await _at.close()")
        srv.shutdown()
        a.close()


# ------------------------------------------------------------------
# Transport-layer fixes (session.py)
# ------------------------------------------------------------------


def phase_6_is_recoverable_cdp_error(_kernel: Kernel) -> None:
    """CDPCommandError is never treated as a transport failure, and
    is_scope_refusal accepts only CDPCommandError.

    Pure function: no kernel, no Chrome.
    """
    from repld.browser.session import (
        SCOPE_REFUSAL_MARKER,
        BrowserSession,
        CDPCommandError,
        is_scope_refusal,
    )

    # CDPCommandError with "not connected" must NOT be recoverable.
    cdp_err = CDPCommandError("Target not connected to a renderer")
    assert_eq(
        BrowserSession._is_recoverable(cdp_err),
        False,
        "CDPCommandError('not connected') is not recoverable",
    )

    # A plain RuntimeError with "not connected" is still recoverable.
    rt_err = RuntimeError("BrowserSession not connected")
    assert_eq(
        BrowserSession._is_recoverable(rt_err),
        True,
        "RuntimeError('not connected') stays recoverable",
    )

    # is_scope_refusal: CDPCommandError with the marker passes.
    assert_eq(
        is_scope_refusal(CDPCommandError(f"Runtime.evaluate {SCOPE_REFUSAL_MARKER}")),
        True,
        "CDPCommandError with the scope marker is a scope refusal",
    )

    # is_scope_refusal: RuntimeError with the marker does NOT pass.
    assert_eq(
        is_scope_refusal(RuntimeError(f"something {SCOPE_REFUSAL_MARKER} else")),
        False,
        "plain RuntimeError with the marker is not a scope refusal",
    )

    # is_scope_refusal: a plain BaseException does NOT pass.
    assert_eq(
        is_scope_refusal(Exception(SCOPE_REFUSAL_MARKER)),
        False,
        "Exception with the marker is not a scope refusal",
    )
    print(
        "  ✓ _is_recoverable excludes CDPCommandError; "
        "is_scope_refusal restricted to CDPCommandError"
    )


def phase_6_pending_clear_reconnect(_kernel: Kernel) -> None:
    """Non-driver callers' futures are failed (not orphaned) during reconnect.

    Uses a real websockets server: the BrowserSession reconnect path runs
    against a live socket. Orphan futures injected into `_pending` before the
    reconnect represent the concurrent callers whose send already completed
    and whose futures the recv_loop's cancel left unresolved.
    """
    from repld.browser.session import BrowserSession

    async def _run() -> tuple[bool, bool, bool]:
        import websockets  # type: ignore[import-untyped]

        async def handler(ws: Any) -> None:
            """Answer every CDP message with an empty result."""
            async for raw in ws:
                msg = json.loads(raw)
                await ws.send(json.dumps({"id": msg["id"], "result": {}}))

        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}"

            session = BrowserSession(url=url)
            await session.connect(discover=False)

            # Simulate the state _teardown_ws leaves when it cancels the
            # recv_task before the recv_loop's own _fail_pending runs:
            # pending futures from concurrent callers remain in _pending.
            assert session._recv_task is not None
            session._recv_task.cancel()
            try:
                await session._recv_task
            except asyncio.CancelledError:
                pass

            loop = asyncio.get_running_loop()
            orphan_a = loop.create_future()
            orphan_b = loop.create_future()
            session._pending[9998] = orphan_a
            session._pending[9999] = orphan_b

            # _is_connected() is False (recv_task done), so _reconnect proceeds.
            await session._reconnect()

            # Both orphans must be done with recoverable errors.
            done_a = orphan_a.done()
            done_b = orphan_b.done()
            recoverable = True
            for f in (orphan_a, orphan_b):
                if f.done():
                    try:
                        f.result()
                        recoverable = False
                    except Exception as exc:
                        if not session._is_recoverable(exc):
                            recoverable = False

            await session.disconnect()
            return done_a, done_b, recoverable

    done_a, done_b, recoverable = asyncio.run(_run())
    assert_true(done_a, "orphan A is done (not silently dropped)")
    assert_true(done_b, "orphan B is done (not silently dropped)")
    assert_true(recoverable, "orphan errors are recoverable (triggers retry)")
    print("  ✓ reconnect fails pending futures with a recoverable error")


def phase_6_reattach_no_duplicate_session(_kernel: Kernel) -> None:
    """A reconnect during _reattach_core does not leak a duplicate Chrome session.

    Pure asyncio: no Chrome. _reattach_core's execute() may trigger a
    reconnect that reattaches the same cdp. The retry then creates a second
    Chrome session for the same target. After the fix, the redundant session
    is detached and _sessions holds exactly one entry.
    """
    from repld.browser.session import BrowserSession

    class _Cdp:
        """Minimal CDPSession stand-in for _reattach_core."""

        def __init__(self) -> None:
            self._session_id = "A"
            self.chrome_target_id = "target-1"
            self._inflight: dict = {}
            self._fetch_enabled = False
            self._binding_handler = None
            self._label_text = None
            self._label_color = None
            self._label_script_id = None
            self._injected: dict = {}
            self._screencast = None
            self.sent: list[str] = []

        async def _enable_domains(self) -> None:
            self.sent.append("_enable_domains")

        async def execute(
            self, method: str, params: dict | None = None, timeout: float = 30
        ) -> dict:
            self.sent.append(method)
            return {}

    async def _run() -> tuple[int, list[str]]:
        session = BrowserSession(port=9999)
        cdp = _Cdp()
        session._sessions["A"] = cdp  # type: ignore[assignment]

        attach_count = [0]
        detached: list[str] = []

        async def fake_execute(
            method: str,
            params: dict | None = None,
            session_id: str | None = None,
            timeout: float = 30,
        ) -> dict:
            if method == "Target.attachToTarget":
                attach_count[0] += 1
                new_sid = f"S{attach_count[0]}"
                if attach_count[0] == 1:
                    # Simulate what _reconnect_inner does: clear _sessions,
                    # then reattach this cdp under a new session id.
                    session._sessions.clear()
                    cdp._session_id = "B-reconnected"
                    session._sessions["B-reconnected"] = cdp  # type: ignore[assignment]
                return {"sessionId": new_sid}
            if method == "Target.detachFromTarget":
                detached.append(params["sessionId"] if params else "?")
                return {}
            return {}

        session.execute = fake_execute     # type: ignore[assignment]
        await session._reattach_core(cdp)  # type: ignore[arg-type]

        # Count _sessions entries pointing at this cdp.
        entries = [sid for sid, c in session._sessions.items() if c is cdp]
        return len(entries), detached

    entry_count, detached = asyncio.run(_run())
    assert_eq(entry_count, 1, "exactly one _sessions entry per cdp after reattach")
    assert_true(
        len(detached) == 1 and detached[0] == "S1",
        f"the redundant session (S1) was detached ({detached!r})",
    )
    print("  ✓ reattach during reconnect: redundant session detached, no duplicate")


def phase_6_pattern_owner_liveness(_kernel: Kernel) -> None:
    """The most recent live session is returned when earlier registrants close.

    Pure: no kernel, no Chrome. Two sessions register the same pattern; the
    second closes; `_pattern_owner` returns the first, still alive.
    """
    from repld.browser.session import BrowserSession

    class _FakeSession:
        """Minimal Session stand-in with a `closed` flag."""

        def __init__(self, name: str) -> None:
            self.name = name
            self._closed = False

        @property
        def closed(self) -> bool:
            return self._closed

    session = BrowserSession(port=9999)
    s1 = _FakeSession("first")
    s2 = _FakeSession("second")

    # Register both owners for the same pattern (bypass tasks.current_origin).
    session._watched_patterns["https://x.test/*"] = set()
    session._pattern_owners["https://x.test/*"] = [s1, s2]  # type: ignore[list-item]

    # Both alive: most recent (s2) wins.
    owner = session._pattern_owner("https://x.test/page")
    assert_true(
        owner is s2,
        f"both alive: most recent wins (got {getattr(owner, 'name', owner)!r})",
    )

    # Second closes: first takes over.
    s2._closed = True
    owner = session._pattern_owner("https://x.test/page")
    assert_true(
        owner is s1,
        f"second closed: first takes over (got {getattr(owner, 'name', owner)!r})",
    )

    # Both closed: nobody.
    s1._closed = True
    owner = session._pattern_owner("https://x.test/page")
    assert_eq(owner, None, "both closed: no owner")

    print("  ✓ pattern_owner returns the most recent live registrant")


def phase_6_type_round_trips(kernel: Kernel) -> None:
    """_type_chars batches keyDown+keyUp per character, reducing round trips.

    Without a per-key delay the entire string goes in one gather (one round
    trip), not 2N sequential ones. Measured with the same socket-hold
    technique as phase_6_click_round_trips so a fast local Chrome cannot
    split a pipelined pair.
    """
    _check_chrome("phase 6 type round trips")
    h = _BridgeHarness(kernel)
    try:
        tid = h.open_tab("<input id=inp autofocus>")
        text = "hello"
        n_chars = len(text)
        out = h.exec(
            "import asyncio\n"
            f"_t = await browser.get({tid!r})\n"
            "_bs = _t._session.browser_session\n"
            "await _t.click('#inp')  # warm engine\n"
            "_batches = []\n"
            "_orig_once = _bs._execute_once\n"
            "async def _counting(method, params=None, session_id=None, timeout=30):\n"
            "    if not _bs._pending: _batches.append([])\n"
            "    _batches[-1].append(method)\n"
            "    return await _orig_once(method, params, session_id, timeout)\n"
            "_orig_send = _bs._ws.send\n"
            "async def _slow_send(payload):\n"
            "    await asyncio.sleep(0.02); await _orig_send(payload)\n"
            "_bs._execute_once = _counting\n"
            "_bs._ws.send = _slow_send\n"
            "try:\n"
            f"    await _t._type_chars({text!r})\n"
            "finally:\n"
            "    _bs._execute_once = _orig_once\n"
            "    del _bs._ws.send\n"
            f"_val = await _t.js(\"document.getElementById('inp').value\")\n"
            "print('VALUE', _val)\n"
            "print('BATCHES', len(_batches), _batches)\n"
        )
        assert_true(
            f"VALUE {text}" in out,
            f"typed text landed in the input (got {out!r})",
        )
        m = re.search(r"BATCHES (\d+) (\[.*\])", out)
        assert_true(m is not None, f"the exec reported its batches (got {out!r})")
        assert m is not None
        n = int(m.group(1))
        # Without the fix: 2*n_chars batches (one per keyDown, one per keyUp).
        # With the fix (all in one gather): ideally 1 batch, at most a few
        # if the front settle or a send yield splits them.
        assert_true(
            n <= n_chars,
            f"typing {n_chars} chars takes at most {n_chars} round trips, "
            f"not 2*{n_chars} (got {n})",
        )
        print(f"  ✓ _type_chars: {n_chars} chars in {n} round trip(s), text verified")
    finally:
        h.close()


def phase_6_seed_screenshot_offloop(kernel: Kernel) -> None:
    """The PIL work in _seed_screenshot runs off the loop via to_thread.

    Wraps `_process_seed_capture` to record which thread it executes on,
    then verifies that thread is not the event-loop thread. A synchronous
    call would run on the loop thread; `asyncio.to_thread` dispatches it
    to a thread-pool worker.
    """
    _check_chrome("phase 6 seed screenshot offloop")
    h = _BridgeHarness(kernel)
    try:
        page = (
            "<body style='margin:0'>"
            "<button id=btn style='position:absolute;left:50px;top:30px;"
            "width:120px;height:40px'>Submit</button>"
        )
        tid = h.open_tab(page)
        out = h.exec(
            "import threading\n"
            "from repld.browser import observe as _obs\n"
            f"_t = await browser.get({tid!r})\n"
            "_loop_thread = threading.current_thread().name\n"
            "_capture_thread = None\n"
            "_orig = _obs._process_seed_capture\n"
            "def _instrumented(*a, **kw):\n"
            "    global _capture_thread\n"
            "    _capture_thread = threading.current_thread().name\n"
            "    return _orig(*a, **kw)\n"
            "_obs._process_seed_capture = _instrumented\n"
            "try:\n"
            "    result = await _t.tree(at='110,50')\n"
            "finally:\n"
            "    _obs._process_seed_capture = _orig\n"
            "print('LOOP', _loop_thread)\n"
            "print('CAPTURE', _capture_thread)\n"
            "print('OK' if 'screenshot:' in str(result) else 'MISSING')\n",
            timeout=30,
        )
        assert_true(
            "OK" in out, f"seeded_tree still produces a screenshot (got {out!r})"
        )
        m_loop = re.search(r"LOOP (\S+)", out)
        m_cap = re.search(r"CAPTURE (\S+)", out)
        assert_true(
            m_loop is not None and m_cap is not None,
            f"both thread names reported (got {out!r})",
        )
        assert m_loop is not None and m_cap is not None
        loop_thread = m_loop.group(1)
        capture_thread = m_cap.group(1)
        assert_true(
            capture_thread != loop_thread,
            f"PIL work runs on a pool thread ({capture_thread!r}), "
            f"not the loop thread ({loop_thread!r}) (got {out!r})",
        )
        print(
            f"  ✓ seed_screenshot: PIL on {capture_thread!r}, loop on {loop_thread!r}"
        )
    finally:
        h.close()


def phase_6_teardown_clears_pending(kernel: Kernel) -> None:
    """Closing a connection drops its tab's pending chooser; `cleanup()` cancels both watchers."""
    import asyncio
    from types import SimpleNamespace

    from repld.browser.cdp import CDPSession
    from repld.browser.pool import BrowserPool

    owner = object()
    modes: list[str] = []

    async def set_mode(mode: str) -> None:
        modes.append(mode)

    cdp = SimpleNamespace(
        taken=True,
        owner=owner,
        _filechooser_pending={"backend_node_id": 1, "mode": "single"},
        set_mode=set_mode,
    )
    pool = BrowserPool()
    pool._browsers[9222] = SimpleNamespace(  # type: ignore[assignment]
        _session=SimpleNamespace(_sessions={"s1": cdp})
    )
    released = asyncio.run(pool.release_owned_by(owner))
    assert_eq(released, 1, "the owner's taken tab is released")
    assert_eq(cdp._filechooser_pending, None, "the pending chooser is cleared")
    assert_eq(modes, ["shared"], "the tab returns to shared")

    async def cleanup_cancels() -> tuple[bool, bool]:
        session = CDPSession(
            send=None, session_id="s2", target_info={"targetId": "t2"}, port=9222
        )
        heartbeat = asyncio.create_task(asyncio.sleep(60))
        watch = asyncio.create_task(asyncio.sleep(60))
        session._heartbeat_task = heartbeat
        session._captcha_watch = watch
        session.cleanup()
        await asyncio.sleep(0)
        return heartbeat.cancelled(), watch.cancelled()

    hb, cw = asyncio.run(cleanup_cancels())
    assert_true(hb, "cleanup() cancels the heartbeat task")
    assert_true(cw, "cleanup() cancels the captcha watcher")
    print(
        "  ✓ teardown: pending chooser cleared, heartbeat and captcha watcher cancelled"
    )


def phase_6_auth_log_bounded(kernel: Kernel) -> None:
    """A page that re-challenges in a loop cannot grow `CDPSession._auth_log` without limit."""
    from repld.browser.cdp import CDPSession

    session = CDPSession(
        send=None, session_id="s1", target_info={"targetId": "t1"}, port=9222
    )
    try:
        for i in range(250):
            session._auth_log.append({"i": i})
        assert_eq(len(session._auth_log), 100, "_auth_log is capped at 100 entries")
        assert_eq(session._auth_log[0]["i"], 150, "the oldest entries are evicted")
    finally:
        session.cleanup()
    print("  ✓ _auth_log: bounded at 100, oldest evicted")
