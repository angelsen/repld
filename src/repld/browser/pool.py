"""`BrowserPool`, N Chrome instances behind one object, and the lazy descriptor.

`BrowserPool` is what `browser` actually is in a cell: a facade that routes a
target ID to the port named in it, and fans a glob out across every connected
`Browser`. `LazyBrowser` sits in front of that, so importing repld (or merely
touching `browser`) opens no WebSocket.

Not a forwarding layer, which is why it is a class rather than a set of module
functions: each method here has real fan-out semantics of its own (one shared
deadline across browsers in `get`, first-connected-wins in `open`, join-and-drop
-empties in `format_tabs_nested`) that a single `Browser` has no notion of.

**The snapshot rule applies here too, and the reason is different from the one
in `browser.py`.** The methods below are mostly `async`, so the off-loop
argument does not reach them, but an `await` inside `for b in
self._browsers.values()` hands control back to the loop, another task runs
`connect()` or `disconnect()`, and resuming raises the same "dictionary changed
size during iteration". Reading the rule as "sync methods snapshot" is exactly
what left this class unguarded for five releases. See the full argument in
`browser.py`; the short form is: snapshot when the body can yield, or when the
method may run off-loop.
"""

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from fnmatch import fnmatch
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .. import bg
from ..channel import push_channel
from ..loopguard import LoopOwned
from .browser import Browser
from .row import Rows
from .session import _redact
from .tab import Tab
from .target import (
    _NO_TABS,
    OpenRefused,
    TabNotFoundError,
    _is_target_id,
    _print_browser_help,
    _split_target,
    make_target,
)

__all__ = ["BrowserPool", "LazyBrowser"]

logger = logging.getLogger(__name__)

# Registry keys for browsers attached by URL start above the TCP port range, so
# they can never shadow a local Chrome and still parse as a `key:hex` target ID.
REMOTE_KEY_BASE = 65536


_LEASE_PATH = re.compile(r"^(?P<root>.*)/cdp/(?P<lease>[\w-]+)$")


def _lease_routes(url: str) -> tuple[str, Callable[[str], str]] | None:
    """Parse a lend consumer URL into its POST open route and a factory for sibling lease URLs.

    Expects `ws(s)://host[/prefix]/cdp/<lease>[?query]`; the query (a dev-shell
    token) is kept on both the open route and the factory output. Returns `None`
    for any URL that is not a lease.
    """
    parts = urlsplit(url)
    m = _LEASE_PATH.match(parts.path)
    if parts.scheme not in ("ws", "wss") or m is None:
        return None
    http = "https" if parts.scheme == "wss" else "http"
    open_url = urlunsplit(
        (http, parts.netloc, f"{m['root']}/leases/{m['lease']}/open", parts.query, "")
    )

    def cdp_url_for(lease: str) -> str:
        """Build a consumer WebSocket URL for `lease` on the same broker."""
        return urlunsplit(
            (parts.scheme, parts.netloc, f"{m['root']}/cdp/{lease}", parts.query, "")
        )

    return open_url, cdp_url_for


class BrowserPool:
    """Multi-port facade over one `Browser` per Chrome instance.

    Routes a target ID (e.g. `42829:abc123`) to its `Browser` by the port
    prefix and fans globs and watches across every connected instance.
    """

    def __init__(self) -> None:
        """Set up the empty pool with its registry, connect lock and key map."""
        self._browsers: LoopOwned[int, Browser] = LoopOwned("BrowserPool._browsers")
        # Guards the registry mutation in `connect`, which is the same
        # check-then-act-across-an-await as Browser._ensure_connected one level
        # up: two callers both missing the port both built a Browser, both
        # connected it, and the loser was left in `self._browsers`' place with a
        # live WebSocket nothing would ever close.
        self._connect_lock = asyncio.Lock()
        # url -> registry key; kept after a disconnect so a reconnect to the same
        # URL gets its old key (and target IDs) back.
        self._remote_keys: dict[str, int] = {}

    def _remote_key(self, url: str) -> int:
        """Return the stable registry key for `url`, allocating one if new."""
        key = self._remote_keys.get(url)
        if key is None:
            key = REMOTE_KEY_BASE + len(self._remote_keys)
            self._remote_keys[url] = key
        return key

    async def _ensure_any(self) -> None:
        """Auto-connect to the default port if no browsers are connected.

        Deliberately unlocked: `connect` does its own check-then-act under the
        lock, so a second caller arriving here concurrently finds the port
        already connected and gets the incumbent back. Taking the lock here too
        would just deadlock on the re-entrant call.
        """
        if not any(b._connected for b in self._browsers.values()):
            await self.connect()

    @staticmethod
    def _save_hint() -> None:
        """Persist the dashboard hint file with current browser state."""
        try:
            from ..dashboard import save_hint

            save_hint()
        except Exception:
            pass

    async def connect(
        self,
        port: int | None = None,
        *,
        profile: str | None = None,
        url: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Browser:
        """Connect to a Chrome instance, returning the `Browser` (new or existing).

        Pass `profile=<user-data-dir>` to resolve the port from that profile's
        DevToolsActivePort file. Chrome writes it when launched with
        `--remote-debugging-port` (including port 0 for an ephemeral port).

        Pass `url=` to attach to a browser that is not on a local port: an
        http(s) base (`https://host:9222`, discovered through its /json/version)
        or a browser-level `ws(s)://` URL as a provider hands it out. `headers=`
        goes on both requests. The Browser's key (the "port" in its target IDs)
        is >= 65536, stable per url, and never persisted (the url may carry a
        token).
        """
        if url is not None:
            if port is not None or profile is not None:
                raise ValueError("connect(): url= excludes port= and profile=")
            if urlsplit(url).scheme not in ("http", "https", "ws", "wss"):
                raise ValueError(
                    f"connect(url=): expected http(s) or ws(s), got {url!r}"
                )
            port = self._remote_key(url)
        if profile is not None:
            port_file = Path(profile).expanduser() / "DevToolsActivePort"
            try:
                port = int(port_file.read_text().splitlines()[0].strip())
            except (OSError, ValueError, IndexError) as exc:
                raise RuntimeError(
                    f"No DevToolsActivePort in {profile}; is Chrome running "
                    "with --remote-debugging-port?"
                ) from exc
        if port is None:
            port = int(os.environ.get("REPLD_CHROME_PORT", "9222"))
        async with self._connect_lock:
            existing = self._browsers.get(port)
            if existing is not None and existing._connected:
                return existing
            # Reuse a disconnected Browser rather than replacing it: callers may
            # be holding the object, and `_ensure_connected` on it either
            # reconnects in place (preserving its CDPSessions and their event
            # stores) or connects fresh, both of which beat orphaning it.
            b = (
                existing
                if existing is not None
                else Browser(port=port, url=url, headers=headers)
            )
            if url is not None:
                b._session.on_gone = partial(self._on_gone, port, b)
            await b._ensure_connected()
            self._browsers[port] = b
        self._save_hint()
        return b

    def _on_gone(self, port: int, b: Browser, why: str = "ended its session") -> None:
        """Handle a provider session ending by scheduling the browser's retirement."""
        bg.spawn(self._retire(port, b, why), name=f"repld-retire-{port}")

    async def _retire(
        self, port: int, b: Browser, why: str = "ended its session"
    ) -> None:
        """Drop a `url=` browser whose provider session ended (a redial can never succeed)."""
        # Identity check: a later connect(url=) may already hold this key.
        if self._browsers.get(port) is not b:
            return
        self._browsers.pop(port, None)
        await b.disconnect()
        self._save_hint()
        where = _redact(b._session.url or "")
        push_channel(
            f"[browser_disconnected] {port}: {where} {why}",
            {"kind": "browser_disconnected", "port": str(port), "url": where},
        )

    async def release_owned_by(self, session: Any) -> int:
        """Release every `taken` tab whose owner is `session`.

        Called when a connection closes: Chrome keeps the picker intercept until
        someone sends False, and `route_to` already falls through a closed owner.
        A pending file chooser Chrome already intercepted is cleared so the
        page's file input is not stuck waiting for a `set_files` that will
        never come.
        """
        released = 0
        for b in self._browsers.values():  # LoopOwned: a snapshot per walk
            for cdp in b._session._sessions.values():
                if not (cdp.taken and cdp.owner is session):
                    continue
                cdp._filechooser_pending = None
                await cdp.set_mode("shared")
                released += 1
        return released

    async def disconnect(self, port: int | None = None) -> str:
        """Disconnect one or all browsers. Returns a summary string."""
        if port is not None:
            b = self._browsers.pop(port, None)
            if b:
                await b.disconnect()
                self._save_hint()
                return f"Disconnected from Chrome on port {port}."
            return f"No browser on port {port}."
        # Snapshot, then remove by key rather than `clear()`. A `connect()`
        # landing on the loop mid-sweep is invisible to the snapshot, and a
        # blanket clear would drop that brand-new Browser from the registry
        # with a live WebSocket and recv task nothing would ever close:
        # exactly the leak `connect`'s own lock exists to prevent. `count`
        # comes from the snapshot for the same reason: it has to report what
        # was actually disconnected.
        targets = list(self._browsers.items())
        count = len(targets)
        for port_, b in targets:
            try:
                await b.disconnect()
            except Exception:
                pass
            self._browsers.pop(port_, None)
        self._save_hint()
        return f"Disconnected {count} browser(s)."

    def browser_for(self, target: str) -> Browser:
        """Resolve a target ID like `42829:abc123` to its `Browser` instance."""
        port_str, _ = _split_target(target)
        try:
            port = int(port_str)
        except ValueError:
            # `from None`: the int() failure says "invalid literal for int()"
            # about a substring the caller never wrote, under a "during
            # handling of the above exception" banner. This message already
            # names the whole target; the cause is noise in a traceback that
            # lands in an agent's exec output.
            raise RuntimeError(f"Invalid target ID: {target}") from None
        b = self._browsers.get(port)
        if b is None:
            raise RuntimeError(
                f"No browser on port {port}. Connected: {list(self._browsers.keys())}"
            )
        return b

    def resolve_tab(self, target_id: str) -> Tab:
        """Find an attached `Tab` by its raw Chrome targetId, across all ports."""
        for port, b in self._browsers.items():
            if not b._connected:
                continue
            cdp = b._session.find_by_target_id(target_id)
            if cdp is not None:
                return Tab(cdp, target_id, port)
        raise RuntimeError(f"tab not attached: {target_id}")

    async def snapshot(self) -> dict:
        """Serializable state for the dashboard: connection status and tab list.

        Probes each candidate with `_ensure_connected()` rather than trusting
        `_connected` outright, same reasoning as `open()`: a Browser whose
        Chrome died without an explicit `disconnect()` keeps reading as
        connected forever, and would otherwise list stale tabs pointing a
        caller at a dead port. The probe's own self-correction of `_connected`
        (see `Browser._ensure_connected`) is what then makes `ports` reflect
        reality too, since it reads the same flag.
        """
        tab_list = []
        for port, b in self._browsers.items():
            if not b._connected:
                continue
            try:
                await b._ensure_connected()
            except RuntimeError:
                continue
            for cdp in b._session._sessions.values():
                info = cdp.target_info
                tab_list.append(
                    {
                        "id": make_target(port, info.get("targetId", "")),
                        "target_id": info.get("targetId", ""),
                        "port": port,
                        "type": info.get("type", ""),
                        "url": info.get("url", ""),
                        "title": info.get("title", ""),
                        "mode": cdp.mode,
                    }
                )
        # No _connected guard: `patterns` already skips disconnected browsers,
        # so when nothing is connected it is empty and this is [] either way.
        patterns = [
            {"pattern": p, "count": sum(1 for t in tab_list if fnmatch(t["url"], p))}
            for p in self.patterns
        ]
        return {
            "connected": self._connected,
            "ports": self.ports,
            "patterns": patterns,
            "tabs": tab_list,
        }

    @property
    def ports(self) -> list[int]:
        """All registered port keys, connected or not."""
        return list(self._browsers.keys())

    @property
    def connected_ports(self) -> list[int]:
        """Ports whose Browser is currently connected (for hint persistence)."""
        return [
            p for p, b in self._browsers.items() if b._connected and p < REMOTE_KEY_BASE
        ]

    @property
    def tabs(self) -> Rows:
        """Tabs from all connected browsers."""
        all_tabs = []
        for b in self._browsers.values():
            if b._connected:
                all_tabs.extend(b.tabs)
        return Rows(all_tabs)

    @property
    def patterns(self) -> list[str]:
        """Watch patterns from all connected browsers."""
        result = []
        for b in self._browsers.values():
            if b._connected:
                result.extend(b.patterns)
        return result

    async def pages(self) -> list[dict]:
        """All Chrome targets across all connected browsers."""
        await self._ensure_any()
        result = []
        for b in self._browsers.values():
            if b._connected:
                result.extend(await b.pages())
        return result

    async def watch(self, pattern: str) -> str:
        """Watch a pattern across all connected browsers."""
        await self._ensure_any()
        results = []
        for b in self._browsers.values():
            results.append(await b.watch(pattern))
        self._save_hint()
        return "\n".join(results)

    async def detach(self, pattern: str | None = None) -> str:
        """Detach tabs across all connected browsers."""
        results = []
        for b in self._browsers.values():
            results.append(await b.detach(pattern))
        self._save_hint()
        return "\n".join(results)

    def suppress(self, pattern: str) -> str:
        """Mute console errors containing this substring."""
        from .cdp import _suppress_patterns

        _suppress_patterns.add(pattern)
        self._save_hint()
        return f"suppressed {pattern!r} ({len(_suppress_patterns)} active)"

    def unsuppress(self, pattern: str) -> str:
        """Un-mute a previously suppressed pattern."""
        from .cdp import _suppress_patterns

        _suppress_patterns.discard(pattern)
        self._save_hint()
        return f"unsuppressed {pattern!r} ({len(_suppress_patterns)} active)"

    @property
    def suppressed(self) -> list[str]:
        """Currently suppressed error patterns."""
        from .cdp import _suppress_patterns

        return sorted(_suppress_patterns)

    def no_capture(self, pattern: str) -> str:
        """Skip Fetch interception entirely on tabs whose URL matches this glob.

        Covers two symptom classes: Chrome's Fetch-domain response replay
        tripping CORB/ORB on same-origin resources, and a blank page plus JS
        error with no network-level signal at all (the interception pause
        itself is enough latency to break a timing-sensitive page). See
        `cdp.py`'s `_no_capture_patterns` comment.
        """
        from .cdp import _no_capture_patterns

        _no_capture_patterns.add(pattern)
        self._save_hint()
        return f"no_capture {pattern!r} ({len(_no_capture_patterns)} active)"

    def capture_ok(self, pattern: str) -> str:
        """Undo `no_capture` for this pattern."""
        from .cdp import _no_capture_patterns

        _no_capture_patterns.discard(pattern)
        self._save_hint()
        return f"capture_ok {pattern!r} ({len(_no_capture_patterns)} active)"

    @property
    def no_capture_patterns(self) -> list[str]:
        """URL globs currently exempted from Fetch body capture."""
        from .cdp import _no_capture_patterns

        return sorted(_no_capture_patterns)

    async def get(
        self,
        target: str,
        *,
        timeout: float | None = None,
        fresh: bool = False,
        ready: str | None = None,
    ) -> Tab:
        """Find a tab by target ID or URL glob across all browsers."""
        if _is_target_id(target):
            # Auto-connect here too, not only on the glob path below. A target
            # ID names the port it belongs to, so `browser.get("9222:abc123")`
            # on a cold pool used to fail with "No browser on port 9222.
            # Connected: []", a lazy pool refusing to do the one thing it is
            # lazy in order to do, on the more specific of the two arguments.
            await self._ensure_any()
            b = self.browser_for(target)
            return await b.get(target, timeout=timeout, ready=ready)
        await self._ensure_any()
        # One deadline shared across all browsers, otherwise each browser
        # gets the full `timeout`, so N browsers can take up to N*timeout.
        deadline = (
            asyncio.get_running_loop().time() + timeout if timeout is not None else None
        )
        for b in self._browsers.values():
            if not b._connected:
                continue
            # Same probe-before-trust as open(): b._connected can be stale,
            # and _get_by_glob's own _ensure_connected() would otherwise
            # raise RuntimeError here uncaught, aborting the search instead
            # of falling through to a live browser later in the pool.
            try:
                await b._ensure_connected()
            except RuntimeError:
                continue
            remaining = (
                max(0.0, deadline - asyncio.get_running_loop().time())
                if deadline is not None
                else None
            )
            try:
                return await b.get(target, timeout=remaining, fresh=fresh, ready=ready)
            except TabNotFoundError:
                continue
        raise TabNotFoundError(
            f"No tab matching '{target}' across {len(self._browsers)} browser(s)"
        )

    async def open(
        self, url: str, *, ready: str | None = None, new_window: bool = False
    ) -> Tab:
        """Open a URL in the first live connected browser that can open tabs, else ask a lend lease's owner to.

        `new_window` puts the tab in a window of its own (a lease's owner
        decides that itself).

        A lease shares one tab and refuses `Target.createTarget`; only when
        every browser refused does this try `_open_through_lease`, so a Chrome
        that can open a tab itself always wins.

        `_connected` means "was reachable last time we checked", not "is
        reachable now": a Browser whose Chrome died without going through
        `disconnect()` keeps reading as connected forever. Probing with
        `_ensure_connected()` before committing to a candidate, instead of
        trusting the flag, is what stops a dead pool entry from shadowing a
        live one that sorts after it.
        """
        await self._ensure_any()
        unreachable: list[int] = []
        refused: list[int] = []
        for port, b in self._browsers.items():
            if not b._connected:
                continue
            try:
                await b._ensure_connected()
            except RuntimeError:
                unreachable.append(port)  # b._connected is now False too
                continue
            try:
                return await b.open(url, ready=ready, new_window=new_window)
            except OpenRefused:
                # A lend lease has no Target.createTarget; the next browser may.
                refused.append(port)
        notes: list[str] = []
        for port in refused:
            b = self._browsers.get(port)
            if b is None:
                continue
            try:
                tab = await self._open_through_lease(b, url, ready)
            except RuntimeError as exc:
                notes.append(f"{port}: {exc}")
                continue
            if tab is not None:
                return tab
        if refused:
            raise RuntimeError(
                f"No connected browser can open a tab: {refused} refuse Target.createTarget "
                "(a lease shares one tab); connect one that can, e.g. browser.connect(9222)"
                + (f" ({'; '.join(notes)})" if notes else "")
                + (f" (unreachable: {unreachable})" if unreachable else "")
            )
        hint = f" (unreachable: {unreachable})" if unreachable else ""
        raise RuntimeError(f"No browsers connected{hint}")

    async def _open_through_lease(
        self, b: Browser, url: str, ready: str | None
    ) -> Tab | None:
        """Ask a lend lease's owner to open `url` as a new lease, connect it, and return its tab.

        Returns `None` when `b` is not a lend lease or its owner cannot open
        tabs (404/405/501). Raises `RuntimeError` on any other refusal.
        """
        routes = _lease_routes(b._session.url or "")
        if routes is None:
            return None
        open_url, cdp_url_for = routes
        headers = dict(b._session.headers or {})

        def post() -> dict:
            """POST the lease's open route, returning the new lease descriptor."""
            req = urllib.request.Request(
                open_url,
                data=json.dumps({"url": url}).encode(),
                headers={**headers, "content-type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.load(resp)

        try:
            lease = await asyncio.to_thread(post)
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 405, 501):
                return None
            try:
                why = json.loads(exc.read() or b"{}").get("error") or exc.reason
            except ValueError:
                why = exc.reason
            raise RuntimeError(
                f"the lease's owner refused to open it: {exc.code} {why}"
            ) from exc
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"the lease's open route failed: {exc}") from exc
        nb = await self.connect(url=cdp_url_for(lease["id"]), headers=headers or None)
        pages = [t for t in await nb._session.list_targets() if t.get("type") == "page"]
        if not pages:
            raise RuntimeError(f"lease {lease['id']} lists no page")
        tab = await nb._attach_racing(pages[0]["targetId"], ready=ready, mode="agent")
        if tab is None:
            raise RuntimeError(f"could not attach to lease {lease['id']}'s tab")
        await nb._wait_first_document(tab)
        return tab

    async def acquire(
        self,
        pattern: str,
        *,
        open: str | None = None,
        ready: str | None = None,
        timeout: float | None = None,
    ) -> Tab:
        """Find a tab matching `pattern`, or open one if none is open yet.

        `open` is the URL to navigate to on a miss (defaults to `pattern`
        itself, so `browser.acquire(url)` works when pattern and open-URL are
        the same). Replaces the try-`get`/except-`open` dance every gist that
        talks to one recurring site ends up hand-rolling.
        """
        try:
            return await self.get(pattern, timeout=timeout, ready=ready)
        except TabNotFoundError:
            return await self.open(open if open is not None else pattern, ready=ready)

    async def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        body: dict | str | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict:
        """In-page fetch using any attached tab (inherits cookies/session)."""
        await self._ensure_any()
        for b in self._browsers.values():
            if not b._connected:
                continue
            if b._iter_tabs():
                return await b.fetch(url, method=method, body=body, headers=headers)
        raise RuntimeError("No attached tabs; open or get a tab first")

    def clear(self, target: str | None = None) -> str:
        """Clear event stores, for one target or all connected browsers."""
        if target is not None:
            b = self.browser_for(target)
            return b.clear(target)
        results = []
        for b in self._browsers.values():
            results.append(b.clear())
        return "\n".join(results)

    async def format_tabs_nested(self) -> str:
        """Build a multi-browser tab listing, probing liveness like `snapshot()`."""
        parts = []
        unreachable: list[int] = []
        for port, b in self._browsers.items():
            if not b._connected:
                continue
            try:
                await b._ensure_connected()
            except RuntimeError:
                unreachable.append(port)
                continue
            text = b.format_tabs_nested()
            if text != _NO_TABS:
                parts.append(text)
        body = "\n".join(parts) if parts else _NO_TABS
        if unreachable:
            body += f"\n(unreachable: {unreachable})"
        return body

    @property
    def _connected(self) -> bool:
        """True when at least one browser in the pool is connected."""
        return any(b._connected for b in self._browsers.values())

    def help(self) -> None:
        """Print the Python API reference (no Chrome connection needed)."""
        _print_browser_help()

    def __repr__(self) -> str:
        """Port counts and watch patterns at a glance."""
        if not self._browsers:
            return "<BrowserPool (no connections)>"
        parts = []
        for port, b in self._browsers.items():
            n = len(b._session._sessions) if b._connected else 0
            parts.append(f"{port}({n})")
        return f"<BrowserPool [{', '.join(parts)}] patterns={self.patterns}>"


class LazyBrowser:
    """Descriptor injected into `__main__` that defers pool construction.

    First attribute access constructs an empty `BrowserPool`; nothing reaches
    Chrome until an operation needs a browser, at which point `_ensure_any`
    connects to the default port. That split is the point: importing repld,
    or merely touching `browser`, must not open a WebSocket.
    """

    def __init__(self) -> None:
        """Start with no pool; `_ensure_pool` creates one on first use."""
        self._real: BrowserPool | None = None

    def _ensure_pool(self) -> BrowserPool:
        """Return the underlying pool, constructing it on first call."""
        if self._real is None:
            self._real = BrowserPool()
        return self._real

    def peek(self) -> BrowserPool | None:
        """Return the underlying pool without triggering bootstrap/connect."""
        return self._real

    def help(self) -> None:
        """Print the Python API reference (no Chrome connection needed)."""
        _print_browser_help()

    def __getattr__(self, name: str) -> Any:
        """Delegate to the pool, constructing it on first access."""
        return getattr(self._ensure_pool(), name)

    def __repr__(self) -> str:
        """Show the pool's repr if bootstrapped, else a lazy placeholder."""
        if self._real is not None:
            return repr(self._real)
        return "<Browser (lazy; call browser.connect() to connect)>"

    def __reduce__(self) -> None:  # type: ignore[override]
        """Refuse pickling; a pool holds live connections and loop state."""
        raise TypeError("LazyBrowser is not serializable")
