"""BrowserSession: async WebSocket + sessionId multiplexing.

Single websockets connection to Chrome, _recv_loop task dispatching by
message shape, pending-command Futures keyed by msg_id, target discovery
via Target.setDiscoverTargets.

Auto-reconnects on WebSocket failure (network change, laptop sleep,
Chrome restart). execute() detects a dead connection, triggers reconnect,
re-attaches all previously attached targets (preserving CDPSession state
including DuckDB event stores), and retries the command once.
"""

import asyncio
import json
import logging
import os
import time
import urllib.request
from collections.abc import Callable
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from .. import bg, tasks
from ..channel import push_channel
from ..loopguard import LoopOwned
from . import inject, screencast
from .cdp import CDPSession, crash_blocks
from .pin import BINDING_NAME, reapply_label

# Target types that are infrastructure, not user-visible pages/iframes.
# Excluded from glob-based resolution in get()/watch()/_resolve_target().
WORKER_TYPES = frozenset({"service_worker", "shared_worker", "worker"})

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..ipc import Session

__all__ = ["BrowserSession"]


def _fetch_version_info(base: str, headers: dict[str, str] | None = None) -> dict:
    """Blocking /json/version fetch; call via `asyncio.to_thread`."""
    req = urllib.request.Request(f"{base}/json/version", headers=headers or {})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


# Kernel Cloud closes with 4410 "session no longer exists"; a redial can never succeed.
SESSION_GONE_CLOSE_CODE = 4410

# An upgrade answered with one of these says the provider will not take this session back: the
# lease ended or was never ours (404/410), or its credential is no longer good (401/403). Any other
# failure (5xx, refused, timeout) is the provider being away, and the session may well return.
REFUSED_FOR_GOOD_STATUSES = frozenset({401, 403, 404, 410})

# A scoped lease provider (lend) answers a call outside the granted scope with a CDP error that says so.
# It is the provider's contract, not Chrome's: repld reads it only to degrade, never to bypass.
SCOPE_REFUSAL_MARKER = "is outside this lease's"


class CDPCommandError(RuntimeError):
    """A CDP command answered with an error; `code` is its JSON-RPC code (None if it had none)."""

    def __init__(self, message: str, code: int | None = None) -> None:
        """Store the error message and its optional JSON-RPC `code`."""
        super().__init__(message)
        self.code = code


# JSON-RPC "method not found": the endpoint has no such method, so the call never ran.
METHOD_NOT_FOUND = -32601


def is_scope_refusal(exc: BaseException) -> bool:
    """True if a CDP call failed because the lease's scope does not allow the method.

    Restricted to `CDPCommandError` so that page-controlled text inside a
    `Runtime.evaluate` exception cannot trip the scope-refusal path.
    """
    return isinstance(exc, CDPCommandError) and SCOPE_REFUSAL_MARKER in str(exc)


# A `url=` browser that has failed every redial for this long is retired. Short of that it stays
# registered, with its tabs and event history, so a provider that was only away picks up where it left.
URL_UNREACHABLE_RETIRE_S = float(os.environ.get("REPLD_URL_UNREACHABLE_S", "300"))


def _redact(url: str) -> str:
    """`url` without its query or userinfo: a provider's token rides in either."""
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc.rpartition("@")[2], p.path, "", ""))


def endpoint_ws_url(base: str, advertised: str) -> str:
    """The WebSocket to dial for an http(s) `base` whose /json/version said `advertised`.

    Takes only the path and query from `advertised`: behind a proxy or a hosted
    provider its host is the browser's own (`ws://127.0.0.1/...`), unreachable
    from here, while `base` is the address we actually reached.
    """
    b, a = urlsplit(base), urlsplit(advertised)
    scheme = "wss" if b.scheme == "https" else "ws"
    return urlunsplit((scheme, b.netloc, a.path, a.query, ""))


def dialable_ws_url(ws_url: str, port: int) -> str:
    """`ws_url` with the dialled port filled in when the advertised one has none.

    A proxy in front of Chrome (Steel's) rewrites Host, so /json/version advertises
    `ws://127.0.0.1/devtools/...`; following it verbatim dials port 80.
    """
    parts = urlsplit(ws_url)
    if parts.port is not None:
        return ws_url
    host = parts.hostname or "localhost"
    if ":" in host:
        host = f"[{host}]"
    return urlunsplit(parts._replace(netloc=f"{host}:{port}"))


class BrowserSession:
    """Browser-level WebSocket connection with CDP session multiplexing.

    Owns a single websockets connection to /devtools/browser/<id>.
    Multiple CDPSessions attach through this browser connection.
    """

    def __init__(
        self,
        port: int = 9222,
        *,
        url: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Prepare an unconnected session for one Chrome endpoint.

        `port` stays the identity everywhere (target IDs, registry); `url`,
        when set, is the address actually dialled and `port` is only its
        pool key.
        """
        self.port = port
        self.url = url
        self.headers = headers
        self._ws: Any = None  # websockets.ClientConnection
        self._recv_task: asyncio.Task | None = None

        # msg_id to asyncio.Future (globally unique per WS)
        self._next_id: int = 1
        self._pending: dict[int, asyncio.Future] = {}
        # msg_id -> (sessionId, method) for commands aimed at a tab, so a crash
        # can fail the ones its renderer will never answer.
        self._pending_tabs: dict[int, tuple[str, str]] = {}

        # guid to (suggestedFilename, future of (owning tab, its route_to at WillBegin)):
        # the done push names the file and goes where the start went.
        self._downloads: dict[
            str, tuple[str, asyncio.Future[tuple[CDPSession | None, Session | None]]]
        ] = {}
        # sessionId to CDPSession
        self._sessions: LoopOwned[str, CDPSession] = LoopOwned(
            "BrowserSession._sessions"
        )

        # Watch patterns: glob pattern to set of target_ids matched
        self._watched_patterns: dict[str, set[str]] = {}
        self._pattern_owners: dict[str, list[Session]] = {}

        # target_ids currently being attached (guards against concurrent duplicates)
        self._attaching: set[str] = set()

        # Callbacks for target lifecycle (set by Browser namespace)
        self._on_target_created: Callable[[dict, str], None] | None = None
        self._on_target_destroyed: Callable[[str], None] | None = None

        # Reconnect state
        self._reconnect_lock = asyncio.Lock()
        self.on_gone: Callable[[str], None] | None = None
        # Monotonic time of the first redial failure in the current run, None while connected.
        self._unreachable_since: float | None = None
        # Tab sessions a `url=` redial could not reattach, kept for the next attempt; closed by `disconnect()`.
        self._stranded: dict[str, CDPSession] = {}
        self._reconnecting: bool = False
        self._reconnect_task: asyncio.Task | None = None
        # old sessionId to new sessionId (valid for one reconnect cycle)
        self._session_remap: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def connect(self, *, discover: bool = True) -> None:
        """Connect to Chrome DevTools WebSocket endpoint."""
        import websockets  # type: ignore[import-untyped]

        ws_url = await self._resolve_ws_url()
        # A loopback socket cannot go half-open, so a ping there only misfires when
        # Chrome is starved (a large WASM page load) and costs every tab its session.
        # A url= endpoint sits behind proxies that drop idle sockets: keep pinging.
        pings: dict[str, Any] = (
            {"ping_interval": 30, "ping_timeout": 10}
            if self.url
            else {"ping_interval": None}
        )
        self._ws = await websockets.connect(
            ws_url,
            max_size=64 * 1024 * 1024,  # 64 MB
            additional_headers=self.headers,
            **pings,
        )

        # Start receive loop
        self._recv_task = asyncio.create_task(self._recv_loop(), name="repld-cdp-recv")

        # Enable target discovery for lifecycle events
        if discover:
            await self.execute("Target.setDiscoverTargets", {"discover": True})
        await self._enable_download_events()

    async def _resolve_ws_url(self) -> str:
        """The browser-level WebSocket URL, re-resolved on every (re)connect."""
        if self.url is not None and urlsplit(self.url).scheme in ("ws", "wss"):
            return self.url
        base = self.url.rstrip("/") if self.url else f"http://localhost:{self.port}"
        where = _redact(self.url) if self.url else f"port {self.port}"
        # Off-loop: urlopen blocks up to 5s and this runs on the kernel loop.
        try:
            version_info = await asyncio.to_thread(
                _fetch_version_info, base, self.headers
            )
        except Exception as exc:
            raise RuntimeError(f"Cannot reach Chrome on {where}: {exc}") from exc

        ws_url = version_info.get("webSocketDebuggerUrl")
        if not ws_url:
            raise RuntimeError(
                f"No webSocketDebuggerUrl in /json/version response: {version_info}"
            )
        if self.url:
            return endpoint_ws_url(base, ws_url)
        return dialable_ws_url(ws_url, self.port)

    async def _enable_download_events(self) -> None:
        """Subscribe to download lifecycle events without redirecting files.

        `behavior` "default" leaves the human's Save-As and download folder
        alone; a non-default behavior is browser-context-wide, so it would
        also redirect tabs repld never attached.
        """
        try:
            await self.execute(
                "Browser.setDownloadBehavior",
                {"behavior": "default", "eventsEnabled": True},
            )
        except Exception as exc:
            logger.debug("Browser.setDownloadBehavior: %s", exc)

    async def _teardown_ws(self) -> None:
        """Stop the recv loop and close the WebSocket. Never raises.

        Both ways out of a live connection go through here (`disconnect()`
        and `_reconnect()`'s tear-down phase) and they differ only in what
        they do with `_pending` and `_sessions` afterwards. Keeping the socket
        half in one place is what stops a future step (a Chrome-side detach, a
        drain) from being added to only one of them.
        """
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
            try:
                await self._recv_task
            except asyncio.CancelledError:
                pass
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    async def disconnect(self) -> None:
        """Close the WebSocket, drop every CDPSession, fail pending calls.

        The session map has to go with the socket. Every other teardown path
        (`detach`, a failed `_reconnect`, `Target.targetDestroyed`) calls
        `cdp.cleanup()`; leaving it out here stranded each session's in-memory
        DuckDB store, and `BrowserPool.connect` replaces the whole Browser on
        reconnect, so nothing ever came back to close them. It also left this
        object able to re-`_ensure_connected()` onto a fresh WebSocket while
        still holding sessionIds that can never work again.
        """
        await self._teardown_ws()

        for cdp in [*self._sessions.values(), *self._stranded.values()]:
            cdp.cleanup()
        self._sessions.clear()
        self._stranded.clear()

        # Deliberately *not* a "recv loop ended" message: this teardown was
        # asked for, so the in-flight callers must see a plain failure rather
        # than something `_is_recoverable` would answer by reconnecting.
        self._fail_pending("BrowserSession disconnected")

    def _is_connected(self) -> bool:
        """True if the WebSocket is alive and the recv loop is running."""
        if self._ws is None:
            return False
        return self._recv_task is None or not self._recv_task.done()

    # ------------------------------------------------------------------
    # Auto-reconnect
    # ------------------------------------------------------------------

    @staticmethod
    def _is_recoverable(exc: Exception) -> bool:
        """True if `exc` indicates a dead WebSocket, not a CDP-level error.

        `CDPCommandError` is excluded outright: it is Chrome answering a
        command, not the transport failing, even when its message happens to
        contain "not connected".
        """
        if isinstance(exc, (TimeoutError, CDPCommandError)):
            return False
        import websockets.exceptions  # type: ignore[import-untyped]

        if isinstance(exc, websockets.exceptions.ConnectionClosed):
            return True
        # recv_loop died, or execute() ran before connect: futures get these.
        if isinstance(exc, RuntimeError) and (
            "recv loop ended" in str(exc) or "not connected" in str(exc)
        ):
            return True
        # Socket-level errors (broken pipe, connection reset)
        return isinstance(exc, OSError)

    async def _reconnect(self) -> None:
        """Tear down the dead WebSocket, reconnect, and re-attach all targets.

        CDPSession objects (and their DuckDB event stores) are preserved;
        only the Chrome sessionId is updated. Watch patterns survive.
        Serialized by `_reconnect_lock` so concurrent callers don't race.
        """
        async with self._reconnect_lock:
            if self._is_connected():
                return  # another caller already reconnected

            self._reconnecting = True
            self._reconnect_task = asyncio.current_task()
            try:
                await self._reconnect_inner()
            finally:
                self._reconnecting = False
                self._reconnect_task = None

    async def _reconnect_inner(self) -> None:
        """Core reconnect logic, called under `_reconnect_lock`.

        Separated from `_reconnect` to keep the lock + try/finally wrapper
        from pushing the body past nesting depth 4.
        """
        # Save CDPSessions keyed by Chrome targetId
        old_cdps: dict[str, CDPSession] = dict(self._stranded)
        self._stranded.clear()
        for cdp in self._sessions.values():
            tid = cdp.chrome_target_id
            if tid:
                old_cdps[tid] = cdp

        # Tear down old connection. Pending futures are failed with a
        # recoverable error so that non-driver callers (concurrent execute()
        # calls that are still awaiting their futures) see a transport failure,
        # wait for the reconnect lock, and retry, rather than sitting on an
        # orphaned future until their full timeout.
        await self._teardown_ws()
        self._fail_pending("WS recv loop ended: reconnecting")
        self._sessions.clear()
        self._session_remap.clear()

        # New WebSocket (no target discovery yet, re-attach first).
        # If Chrome is genuinely down this raises, and `old_cdps` is a
        # local: without the cleanup every session's in-memory DuckDB
        # would go out of scope still open, which is exactly the leak
        # `disconnect()`'s docstring was written about, on the sibling
        # path. The sessions are already out of `_sessions` above, so
        # there is nothing left that could reach them.
        try:
            await self.connect(discover=False)
            live = {t["targetId"] for t in await self.list_targets()}
        except Exception as exc:
            if self.on_gone is None:
                for cdp in old_cdps.values():
                    cdp.cleanup()
            else:
                # A provider that was only away hands the tabs back on the next redial;
                # keeping them reachable here is what keeps `disconnect()` able to close them.
                self._stranded = old_cdps
            self._note_redial_failed(exc)
            raise
        self._unreachable_since = None

        # A tab closed while the socket was dead sent no detach event: it is
        # closed, not lost, so only targets Chrome still lists are re-attached.
        for target_id in [tid for tid in old_cdps if tid not in live]:
            self._close_gone_session(old_cdps.pop(target_id))

        # Re-attach old targets, preserving CDPSession state
        restored = 0
        failed: list[CDPSession] = []
        for target_id, cdp in old_cdps.items():
            try:
                await self._reattach_core(cdp)
                restored += 1
            except Exception as exc:
                logger.debug("reconnect: re-attach %s failed: %s", target_id, exc)
                failed.append(cdp)
                # Unregister before closing. `_reattach_core` puts the
                # session in `_sessions` *before* it enables domains,
                # re-adds the binding and restores Fetch, so a raise
                # from any of those leaves it registered and attached in
                # Chrome while `cleanup()` closes its event store. Every
                # later event for that tab then raises inside
                # `_handle_event` and is swallowed at debug level.
                self._sessions.pop(cdp._session_id, None)
                cdp.cleanup()

        # Now enable target discovery (picks up new tabs)
        await self.execute("Target.setDiscoverTargets", {"discover": True})
        await self._enable_download_events()

        lost = len(failed)
        logger.info(
            "Reconnected to Chrome on port %d (%d of %d sessions restored)",
            self.port,
            restored,
            len(old_cdps),
        )
        # A full restore is silent on purpose: nothing for the agent to act on.
        if lost:
            push_channel(
                f"[browser_reconnected] Chrome on port {self.port}: "
                f"{restored} of {len(old_cdps)} tab(s) restored, {lost} failed to "
                f"re-attach: {', '.join(self._describe_tab(c) for c in failed)}",
                {
                    "kind": "browser_reconnected",
                    "port": str(self.port),
                    "restored": str(restored),
                    "lost": str(lost),
                },
            )

    # ------------------------------------------------------------------
    # Command execution
    # ------------------------------------------------------------------

    async def execute(
        self,
        method: str,
        params: dict | None = None,
        session_id: str | None = None,
        timeout: float = 30,
    ) -> dict:
        """Send a CDP command and await the response.

        On WebSocket failure, triggers reconnect and retries once.
        The task driving a reconnect gets its failures directly, to avoid
        recursive reconnect loops; every other caller waits for it and retries.
        """
        try:
            return await self._execute_once(method, params, session_id, timeout)
        except Exception as exc:
            if not self._is_recoverable(exc):
                raise
            if self._reconnecting:
                # The driver's own calls must propagate (its lock is not reentrant);
                # any other caller waits out the heal and retries instead of failing.
                if self._reconnect_task is asyncio.current_task():
                    raise
                async with self._reconnect_lock:
                    pass
            else:
                # Connection died. Reconnect and retry. In a task of its own: a caller
                # cancelled midway (`observe._read_children`) would lose every tab.
                redial = asyncio.create_task(self._reconnect(), name="repld-reconnect")
                # Retrieved here, or a failure after that cancel is pushed as `bg_task_error`.
                redial.add_done_callback(lambda t: t.cancelled() or t.exception())
                await asyncio.wait({redial})
                redial.result()
            # Remap session_id if it changed during reconnect
            if session_id and session_id in self._session_remap:
                session_id = self._session_remap[session_id]
            return await self._execute_once(method, params, session_id, timeout)

    def _build_msg(
        self, method: str, params: dict | None, session_id: str | None
    ) -> tuple[int, str]:
        """Allocate a msg id and serialize a CDP request."""
        msg_id = self._next_id
        self._next_id += 1

        msg: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            msg["params"] = params
        if session_id:
            msg["sessionId"] = session_id

        return msg_id, json.dumps(msg)

    async def _execute_once(
        self,
        method: str,
        params: dict | None = None,
        session_id: str | None = None,
        timeout: float = 30,
    ) -> dict:
        """Send a CDP command without retry."""
        if self._ws is None:
            raise RuntimeError("BrowserSession not connected")

        msg_id, payload = self._build_msg(method, params, session_id)

        fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        if session_id:
            self._pending_tabs[msg_id] = (session_id, method)

        try:
            await self._ws.send(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            self._pending.pop(msg_id, None)
            # `from None`: on 3.11+ `asyncio.TimeoutError` *is* `TimeoutError`,
            # so chaining shows the same class twice (once bare, once with the
            # message that says which command and for how long).
            raise TimeoutError(
                f"CDP command {method} timed out after {timeout}s"
            ) from None
        except asyncio.CancelledError:
            self._pending.pop(msg_id, None)
            raise
        finally:
            self._pending_tabs.pop(msg_id, None)

    def fail_tab_pending(
        self, session_id: str, make_exc: Callable[[], Exception]
    ) -> None:
        """Fail in-flight commands a crashed tab's renderer can never answer."""
        for msg_id, (sid, method) in list(self._pending_tabs.items()):
            if sid != session_id or not crash_blocks(method):
                continue
            fut = self._pending.pop(msg_id, None)
            if fut is not None and not fut.done():
                fut.set_exception(make_exc())

    async def send_nowait(
        self,
        method: str,
        params: dict | None = None,
        session_id: str | None = None,
    ) -> None:
        """Send a CDP command without awaiting the response.

        For fire-and-forget commands (Fetch.continueResponse, etc.) where
        the result is always empty and the latency of the roundtrip is waste.
        """
        if self._ws is None:
            raise RuntimeError("BrowserSession not connected")

        _msg_id, payload = self._build_msg(method, params, session_id)
        await self._ws.send(payload)

    # ------------------------------------------------------------------
    # Target management
    # ------------------------------------------------------------------

    def find_by_target_id(self, target_id: str) -> CDPSession | None:
        """Return the attached CDPSession for a Chrome targetId, or None.

        Snapshotted because this may run off-loop: `BrowserPool.resolve_tab` is
        a plain sync method on the object injected into `__main__`, so
        `browser.resolve_tab(...)` in a pure-sync exec cell reaches it through
        `asyncio.to_thread` while the loop is still adding and removing
        sessions. `resolve_tab` already snapshots `_browsers` on its way here
        and then delegated straight into this unguarded walk.
        """
        for cdp in self._sessions.values():
            if cdp.target_info.get("targetId") == target_id:
                return cdp
        return None

    async def find_frame_owner(self, frame_id: str) -> tuple[CDPSession, int] | None:
        """The (page-type CDPSession, backendNodeId) whose DOM contains
        *frame_id* as an `<iframe>` element, or None if no attached page
        owns it.

        Tries `DOM.getFrameOwner` against each attached page-type session
        rather than matching an iframe's `parentFrameId` against a
        candidate's own `targetId`. Confirmed live, those two identifiers
        are *not* reliably equal for an ordinary page target (a
        `Page.getFrameTree` call showed a real target's own main frame id
        differs from its Chrome target id), so a page whose target id
        happens not to equal its frame id was silently never found as any
        iframe's parent. `getFrameOwner` asks Chrome the question that
        actually matters instead of inferring the answer from IDs that
        aren't guaranteed to agree.
        """
        for cdp in self._sessions.values():
            if cdp.target_info.get("type") != "page":
                continue
            try:
                owner = await cdp.execute("DOM.getFrameOwner", {"frameId": frame_id})
            except RuntimeError:
                continue
            backend_id = owner.get("backendNodeId")
            if backend_id is not None:
                return cdp, backend_id
        return None

    async def _reattach_core(self, cdp: CDPSession) -> None:
        """Attach cdp to its target under a new sessionId, preserving all state.

        Unlocked core shared by `_reconnect` and `reattach_session`: the same
        CDPSession object (DuckDB history, capture/pin/label state) survives,
        only the session id changes.
        """
        old_sid = cdp._session_id
        result = await self.execute(
            "Target.attachToTarget",
            {"targetId": cdp.chrome_target_id, "flatten": True},
        )
        new_sid = result["sessionId"]
        # A reconnect during the execute above may have already reattached
        # this cdp under a different session id, making the attach we just
        # issued redundant. Detach it so Chrome stops routing events to it.
        if cdp._session_id != old_sid:
            try:
                await self.execute("Target.detachFromTarget", {"sessionId": new_sid})
            except Exception:
                pass
            return
        self._sessions.pop(old_sid, None)
        cdp._session_id = new_sid
        self._sessions[new_sid] = cdp
        self._session_remap[old_sid] = new_sid
        # Terminal events missed while the session was dead would strand ids
        # and force every future settle() to full timeout.
        cdp._inflight.clear()
        had_fetch = cdp._fetch_enabled
        cdp._fetch_enabled = False
        await cdp._enable_domains()
        if cdp._binding_handler is not None:
            # Bindings are session-scoped: Chrome removes `window.__repld_resolve`
            # from the page when the session that added it detaches, and nothing
            # else ever re-adds it. A reattach caused by *navigation* self-heals,
            # because the pill goes with the document and `_heartbeat_loop` sees
            # 'reload' and re-injects. But a WebSocket `_reconnect` (sleep,
            # network blip, Chrome restart) reattaches every session while
            # leaving the pages untouched, so the heartbeat sees 'ok' and never
            # re-injects. The pill then looks live and its buttons call an
            # undefined function, having already dropped the gate from their own
            # queue: a human gate that silently cannot be answered from the one
            # surface that was showing it. Same shape as the Fetch restore below.
            await cdp.execute("Runtime.addBinding", {"name": BINDING_NAME})
        # The label registration is session-scoped in exactly the same way, and
        # was the one piece of per-session state this didn't restore; see
        # `pin.reapply_label` for why it stayed hidden behind the binding bug.
        await reapply_label(cdp)
        await screencast.restore(cdp)
        # The injected-engine handle is session-scoped too, but as *cache*
        # rather than registration: the objectId minted under old_sid resolves
        # to nothing under new_sid, so drop it and let the next selector call
        # re-instantiate. Nothing to replay.
        inject.invalidate(cdp)
        if had_fetch:
            # The unlocked core, never `enable_fetch`: we may be running
            # *inside* an in-flight `enable_fetch` whose own `Fetch.enable`
            # tripped the reconnect that led here, and its caller holds
            # `_fetch_lock` while it waits for this task. See `_enable_fetch_core`.
            await cdp._enable_fetch_core()

    async def reattach_session(self, cdp: CDPSession) -> None:
        """Re-attach an invalidated session in place (HMR, navigation).

        Locked wrapper for `Tab._reattach`. `_reconnect` calls the unlocked core
        directly because `execute()` under a held lock can itself trigger
        `_reconnect`, and holds that lock while it waits for the redial.
        """
        old_sid = cdp._session_id
        async with cdp._reattach_lock:
            if cdp._session_id != old_sid:
                return  # concurrent caller already reattached
            await self._reattach_core(cdp)

    async def attach(
        self, target_id: str, target_info: dict | None = None
    ) -> CDPSession | None:
        """Attach to a target and return a CDPSession.

        Returns the existing CDPSession if this target_id is already attached,
        or None if another attach call is already in-flight for this target.
        Callers that already hold the target's info dict (from list_targets()
        or a Target.* event) pass it to skip a Target.getTargets round-trip.
        """
        # Guard: return existing session if already attached to this target
        existing = self.find_by_target_id(target_id)
        if existing is not None:
            return existing

        # Guard: another attach() call is already in flight for this target
        if target_id in self._attaching:
            return None
        self._attaching.add(target_id)

        try:
            result = await self.execute(
                "Target.attachToTarget", {"targetId": target_id, "flatten": True}
            )
            session_id = result["sessionId"]

            # Chrome may have already routed this session via auto-attach
            if session_id in self._sessions:
                return self._sessions[session_id]

            # Fetch target info unless the caller already had it
            if target_info is None:
                targets_result = await self.execute("Target.getTargets")
                target_infos = targets_result.get("targetInfos", [])
                target_info = next(
                    (t for t in target_infos if t.get("targetId") == target_id), {}
                )

            # `_handle_target_destroyed` found no session to retire; registering one now
            # would leave it for good.
            if target_id not in self._attaching:
                raise RuntimeError(f"target {target_id} closed while attaching")

            cdp = CDPSession(
                self.execute,
                session_id,
                target_info,
                self.port,
                loop=asyncio.get_running_loop(),
                send_nowait=self.send_nowait,
                browser_session=self,
            )
            self._sessions[session_id] = cdp
            # bg.spawn, not a bare create_task: a task collected mid-flight
            # here leaves the tab attached but recording nothing at all. See
            # bg.py.
            bg.spawn(
                cdp._enable_domains(),
                name=f"repld-domains-{target_id[:8]}",
            )
            return cdp
        finally:
            self._attaching.discard(target_id)

    async def detach(self, session_id: str) -> None:
        """Detach a session."""
        try:
            await self.execute("Target.detachFromTarget", {"sessionId": session_id})
        except Exception as exc:
            logger.debug("Detach %s: %s", session_id, exc)
        cdp = self._sessions.pop(session_id, None)
        if cdp is not None:
            cdp.cleanup()

    async def list_targets(self) -> list[dict]:
        """Return all Chrome targets."""
        result = await self.execute("Target.getTargets")
        return result.get("targetInfos", [])

    # ------------------------------------------------------------------
    # Pattern watch
    # ------------------------------------------------------------------

    def add_pattern(self, pattern: str) -> None:
        """Register a URL glob pattern and track already-matching sessions."""
        if pattern not in self._watched_patterns:
            self._watched_patterns[pattern] = set()
        if (origin := tasks.current_origin()) is not None:
            owners = self._pattern_owners.setdefault(pattern, [])
            if origin not in owners:
                owners.append(origin)
        for cdp in self._sessions.values():
            url = cdp.target_info.get("url", "")
            if fnmatch(url, pattern):
                self._watched_patterns[pattern].add(cdp.target_info.get("targetId", ""))
                self._claim_for_watcher(cdp)

    def _resolve_target(self, target_info: dict) -> str | None:
        """Dual-key resolution: target_id, URL exact, opener, pattern, parent.

        Returns the Chrome targetId string if it should be auto-attached,
        or None if it doesn't match any watch. Workers are never auto-attached.
        """
        target_id = target_info.get("targetId", "")
        url = target_info.get("url", "")

        # 0. Workers are infrastructure, never auto-attach via pattern.
        if target_info.get("type", "") in WORKER_TYPES:
            return None

        # 1. Already have a session or attach in flight for this target_id?
        if target_id in self._attaching:
            return None
        if self.find_by_target_id(target_id) is not None:
            return None  # already attached

        # 2. URL glob match
        for pattern in self._watched_patterns:
            if fnmatch(url, pattern):
                return target_id

        # 3. Opener match (OAuth popup or new tab from watched tab)
        opener_id = target_info.get("openerId", "")
        if opener_id and self.find_by_target_id(opener_id) is not None:
            return target_id

        # 4. An out-of-process iframe of an open() tab, a nested one through its parent.
        if self._is_open_tab_frame(target_info):
            return target_id

        return None

    def _is_open_tab_frame(self, target_info: dict) -> bool:
        """Whether `target_info` is an out-of-process iframe of an attached
        tab in `agent` mode (`open()`, `take()`): a `shared` tab may have a
        human on it, so its frames are attached only by a watch pattern."""
        tab = self._find_frame_tab(target_info)
        return tab is not None and tab.mode == "agent"

    def _find_frame_tab(self, target_info: dict) -> CDPSession | None:
        """The attached tab an iframe target's `parentId` chain ends at, or
        None for a target that is no iframe or has a gap in its chain."""
        if target_info.get("type") != "iframe":
            return None
        parent = self.find_by_target_id(target_info.get("parentId", ""))
        while parent is not None and parent.target_info.get("type") == "iframe":
            parent = self.find_by_target_id(parent.target_info.get("parentId", ""))
        return parent

    def pass_owner_to_frames(self, tab: CDPSession) -> None:
        """Give `tab`'s owner, or its absence, to the attached iframes that
        inherited theirs or whose watcher is gone; one a live watcher or a
        `take()` claimed keeps its own."""
        for cdp in self._sessions.values():
            orphaned = cdp.owner is not None and cdp.owner.closed and not cdp.taken
            if not (cdp.owner_from_opener or orphaned):
                continue
            if self._find_frame_tab(cdp.target_info) is tab:
                cdp.owner, cdp.owner_from_opener = tab.owner, True

    async def attach_frames(self, parent_id: str) -> None:
        """Attach the out-of-process iframes `parent_id` already has, whose
        `Target.targetCreated` arrived before the parent was attached and its
        tab `agent`; later ones attach from the event. Best effort."""
        roots = {parent_id}
        while roots:
            try:
                targets = await self.list_targets()
            except Exception as exc:
                logger.debug("attach_frames %s: %s", parent_id, exc)
                return
            family, roots = roots, set()
            # One ordered pass: getTargets has listed a frame after its parent (Chrome 159).
            for t in targets:
                if t.get("parentId") not in family:
                    continue
                family.add(t.get("targetId", ""))
                if (matched_id := self._resolve_target(t)) is not None:
                    await self._attach_matched(t, matched_id)
                    # Its children's `targetCreated` found no attached parent meanwhile.
                    roots.add(matched_id)

    # ------------------------------------------------------------------
    # Recv loop
    # ------------------------------------------------------------------

    def _fail_pending(self, reason: str) -> None:
        """Fail every in-flight command future and clear the map."""
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError(reason))
                # An awaiter that already timed out or was cancelled never
                # reads this; unretrieved, asyncio reports it as a taskless bg_task_error.
                fut.exception()
        self._pending.clear()

    async def _recv_loop(self) -> None:
        """Receive and dispatch all WebSocket messages from Chrome.

        Both ways this loop can end on its own fail `_pending`, and the tidier
        one used to be the one that didn't. A cancellation from `_teardown_ws`
        lands in neither branch below (`CancelledError` is a `BaseException`,
        so it propagates past `except Exception` and skips the `else`), which
        is deliberate: the two teardown callers handle `_pending` themselves
        (`disconnect` and `_reconnect` fail it, the latter with a recoverable
        error so a concurrent caller retries after the reconnect).
        """
        count = 0
        try:
            async for raw in self._ws:  # type: ignore[union-attr]
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                await self._dispatch(data)
                count += 1
                if count % 50 == 0:
                    await asyncio.sleep(0)
        except Exception as exc:
            logger.debug("recv_loop ended: %s", exc)
            self._fail_pending(f"WS recv loop ended: {exc}")
            rcvd = getattr(exc, "rcvd", None)
            self._note_closed(getattr(rcvd, "code", None))
        else:
            # Fell out of the `async for` with nothing raised, which means a
            # *clean* close (1000/1001, a `Browser.close`, Chrome shutting the
            # endpoint politely): websockets' `__aiter__` catches
            # ConnectionClosedOK and simply returns. Leaving `_pending` alone
            # here was strictly worse than the unclean path: every in-flight
            # execute() blocked its full 30 s `wait_for`, and `_is_recoverable`
            # excludes TimeoutError on purpose, so the reconnect-and-retry that
            # a dropped socket gets for free never ran. Same "recv loop ended"
            # wording as above so both endings read as recoverable.
            logger.debug("recv_loop ended: connection closed")
            self._fail_pending("WS recv loop ended: connection closed")
            self._note_closed(getattr(self._ws, "close_code", None))

    def _note_closed(self, code: int | None) -> None:
        """Report a close that no reconnect can undo: the provider ended the session."""
        if code == SESSION_GONE_CLOSE_CODE and self.on_gone is not None:
            self.on_gone("ended its session")

    @staticmethod
    def _refused_status(exc: Exception) -> int | None:
        """The HTTP status a WebSocket upgrade was refused with, else None."""
        import websockets.exceptions  # type: ignore[import-untyped]

        if isinstance(exc, websockets.exceptions.InvalidStatus):
            return exc.response.status_code
        return None

    def _note_redial_failed(self, exc: Exception) -> None:
        """Retire a `url=` browser the provider refused for good, or that stayed unreachable.

        A transient failure (a 503 while the provider is between owners, a refused
        connection) keeps the entry and its tab history; only a refusal that says the
        session is over, or `URL_UNREACHABLE_RETIRE_S` of silence, ends it.
        """
        if self.on_gone is None:
            return
        status = self._refused_status(exc)
        if status in REFUSED_FOR_GOOD_STATUSES:
            self.on_gone(f"refused the session (HTTP {status})")
            return
        now = time.monotonic()
        if self._unreachable_since is None:
            self._unreachable_since = now
        elif now - self._unreachable_since >= URL_UNREACHABLE_RETIRE_S:
            self.on_gone(f"unreachable for {round(now - self._unreachable_since)} s")

    async def _dispatch(self, data: dict) -> None:
        """Route a parsed CDP message to the right handler."""
        if "id" in data:
            self._dispatch_response(data)
            return

        if "method" not in data:
            return

        session_id = data.get("sessionId")
        if session_id:
            # Session-scoped event: route to CDPSession
            cdp = self._sessions.get(session_id)
            if cdp is not None:
                cdp._handle_event(data)
        else:
            # Browser-level event
            try:
                self._handle_browser_event(data)
            except Exception:
                logger.exception("_handle_browser_event error")

    def _dispatch_response(self, data: dict) -> None:
        """Settle the future for a command response, applying a CDP error if present."""
        msg_id = data["id"]
        fut = self._pending.pop(msg_id, None)
        if not fut or fut.done():
            return
        if "error" not in data:
            fut.set_result(data.get("result", {}))
            return
        err = data["error"]
        if not isinstance(err, dict):
            fut.set_exception(CDPCommandError(str(err)))
            return
        msg = err.get("message", str(err))
        if "data" in err:
            msg = f"{msg} ({err['data']})"
        fut.set_exception(CDPCommandError(msg, err.get("code")))

    def _handle_browser_event(self, data: dict) -> None:
        """Dispatch a browser-level CDP event (downloads, target lifecycle)."""
        method = data.get("method")
        params = data.get("params", {})

        if method in ("Browser.downloadWillBegin", "Browser.downloadProgress"):
            self._announce_download(method, params)
        elif method == "Target.targetCreated":
            self._handle_target_created(params)
        elif method == "Target.targetDestroyed":
            self._handle_target_destroyed(params)
        elif method == "Target.targetInfoChanged":
            self._handle_target_info_changed(params)

    def _handle_target_created(self, params: dict) -> None:
        """Auto-attach a newly-created target if it matches a watch pattern."""
        target_info = params.get("targetInfo", {})
        matched_id = self._resolve_target(target_info)
        if matched_id and self._on_target_created:
            bg.spawn(
                self._auto_attach(target_info, matched_id),
                name=f"repld-auto-attach-{matched_id[:8]}",
            )

    def _handle_target_destroyed(self, params: dict) -> None:
        """Remove the destroyed target's session and push `tab_closed`."""
        chrome_tid = params.get("targetId", "")
        self._attaching.discard(chrome_tid)  # tells an `attach` in flight
        to_remove = [
            sid
            for sid, cdp in self._sessions.items()
            if cdp.target_info.get("targetId") == chrome_tid
        ]
        for sid in to_remove:
            cdp = self._sessions.pop(sid, None)
            if cdp:
                self._close_gone_session(cdp)

    def _handle_target_info_changed(self, params: dict) -> None:
        """Update a tracked target's info, or auto-attach if it now matches a pattern."""
        target_info = params.get("targetInfo", {})
        chrome_tid = target_info.get("targetId", "")
        cdp = self.find_by_target_id(chrome_tid)
        if cdp is not None:
            cdp.target_info = target_info
            self._claim_for_watcher(cdp)
            return
        # Not attached yet; check if it now matches a pattern
        matched_id = self._resolve_target(target_info)
        if matched_id and self._on_target_created:
            bg.spawn(
                self._auto_attach(target_info, matched_id),
                name=f"repld-auto-attach-changed-{chrome_tid[:8]}",
            )

    def _close_gone_session(self, cdp: CDPSession) -> None:
        """Retire the session of a target Chrome no longer has: push `tab_closed`, free its store."""
        self._announce_tab_closed(cdp)
        cdp.cleanup()
        if self._on_target_destroyed:
            self._on_target_destroyed(cdp.chrome_target_id)

    def _describe_tab(self, cdp: CDPSession) -> str:
        """The tab's `port:6hex` handle and URL, as a push names it."""
        short_id = f"{self.port}:{cdp.chrome_target_id[:6].lower()}"
        return f"{short_id} {cdp.target_info.get('url', '')}"

    def _announce_tab_closed(self, cdp: CDPSession) -> None:
        """Push `tab_closed` to the tab's owner or live claim, if any. An
        iframe attached only because its tab is `agent` is no tab anyone asked
        for, so its end is silent; a watched or taken one's is pushed."""
        session = cdp.route_to
        if cdp.closing or session is None or cdp.is_inherited_frame:
            return
        short_id = f"{self.port}:{cdp.chrome_target_id[:6].lower()}"
        push_channel(
            f"[tab_closed] {short_id}: {cdp.target_info.get('url', '')}",
            {"kind": "tab_closed", "target": short_id},
            session=session,
        )

    def _announce_download(self, method: str, params: dict) -> None:
        """Route a download lifecycle event to its owner via `_push_download`."""
        guid = params.get("guid", "")
        owner: asyncio.Future[tuple[CDPSession | None, Session | None]] | None
        if method == "Browser.downloadWillBegin":
            if len(self._downloads) >= 256:
                self._downloads.pop(next(iter(self._downloads)))
            owner = asyncio.get_running_loop().create_future()
            name = params.get("suggestedFilename", "")
            self._downloads[guid] = (name, owner)
            bg.spawn(
                self._resolve_download_owner(owner, params.get("frameId", "")),
                name=f"repld-download-owner-{guid[:8]}",
            )
            kind = "download_started"
        else:
            state = params.get("state", "")
            if state not in ("completed", "canceled"):
                return
            kind = "download_done" if state == "completed" else "download_canceled"
            # downloadProgress carries no frameId: the owner was fixed at WillBegin.
            name, owner = self._downloads.pop(guid, ("", None))
        bg.spawn(
            self._push_download(kind, name, owner, params),
            name=f"repld-download-push-{guid[:8]}",
        )

    async def _resolve_download_owner(
        self,
        owner: asyncio.Future[tuple[CDPSession | None, Session | None]],
        frame_id: str,
    ) -> None:
        """Settle `owner` with the tab a download's frame belongs to (else None)
        and that tab's `route_to` now: downloadProgress lands after the action
        window that started it has closed, so the done push reuses this. An
        inherited frame's download is its tab's, unless an action on the frame
        itself is in flight or the tab has no claim."""
        found: CDPSession | None = None
        try:
            found = self.find_by_target_id(frame_id)
            if found is None and frame_id:
                hit = await self.find_frame_owner(frame_id)
                found = hit[0] if hit else None
            if found and found.is_inherited_frame and found._action_depth == 0:
                tab = self._find_frame_tab(found.target_info)
                if tab is not None and tab.route_to is not None:
                    found = tab
        except Exception as exc:
            logger.debug("download owner lookup failed: %s", exc)
        finally:
            owner.set_result((found, found.route_to if found else None))

    async def _push_download(
        self,
        kind: str,
        name: str,
        owner: asyncio.Future[tuple[CDPSession | None, Session | None]] | None,
        params: dict,
    ) -> None:
        """Push a download channel message to the session that started it."""
        cdp: CDPSession | None = None
        session: Session | None = None
        if owner is not None:
            try:
                cdp, session = await asyncio.wait_for(asyncio.shield(owner), 3)
            except TimeoutError:
                pass
        short_id = (
            f"{self.port}:{cdp.chrome_target_id[:6].lower()}" if cdp else str(self.port)
        )
        meta = {"kind": kind, "target": short_id, "filename": name}
        if params.get("filePath"):
            # A url= browser's filesystem is not ours; a bare "path" invites a Read that fails.
            meta["remote_path" if self.url else "path"] = params["filePath"]
        elif params.get("url"):
            meta["url"] = params["url"]
        detail = meta.get("path") or meta.get("url") or ""
        if remote := meta.get("remote_path"):
            detail = f"{remote} (on the remote browser's host, not readable here)"
        if session is None:
            return  # no claim at WillBegin: nobody's; session=None would broadcast
        push_channel(
            f"[{kind}] {short_id}: {name} {detail}".rstrip(),
            meta,
            session=session,
        )

    def _pattern_owner(self, url: str) -> Session | None:
        """The most recent live session that registered a pattern matching `url`."""
        for pattern, owners in self._pattern_owners.items():
            if fnmatch(url, pattern):
                for owner in reversed(owners):
                    if not owner.closed:
                        return owner
        return None

    def _claim_for_watcher(self, cdp: CDPSession) -> None:
        """Hand a tab whose owner is only inherited to the live watcher of its URL, if any."""
        if not cdp.owner_from_opener:
            return
        owner = self._pattern_owner(cdp.target_info.get("url", ""))
        if owner is not None:
            cdp.owner, cdp.owner_from_opener = owner, False

    def _inherited_owner(self, target_info: dict) -> Session | None:
        """Owner for an auto-attached target: the watcher of the first matching
        pattern, else its opener's (an iframe's: its parent's). A popup's URL
        is empty at attach, so the opener's pick is provisional
        (`owner_from_opener`)."""
        if (owner := self._pattern_owner(target_info.get("url", ""))) is not None:
            return owner
        opener = self.find_by_target_id(
            target_info.get("openerId") or target_info.get("parentId", "")
        )
        return opener.owner if opener is not None else None

    async def _auto_attach(self, target_info: dict, target_id: str) -> None:
        """Attach a newly-matched target, then the frames created under it meanwhile."""
        await self._attach_matched(target_info, target_id)
        if self._is_open_tab_frame(target_info):
            await self.attach_frames(target_id)

    async def _attach_matched(self, target_info: dict, target_id: str) -> None:
        """Attach a matched target and give it its owner; a failure is logged, not raised."""
        try:
            cdp = await self.attach(target_id, target_info)
            if cdp is not None and not target_info.get("url"):
                # The URL comes by `targetInfoChanged`, dropped while the attach was in flight;
                # owner and patterns below must read the answer, which is newer.
                fresh = await self.execute(
                    "Target.getTargetInfo", {"targetId": target_id}
                )
                cdp.target_info = target_info = fresh.get("targetInfo") or target_info
            url = target_info.get("url", "")
            if cdp is not None and cdp.owner is None:
                cdp.owner = self._inherited_owner(target_info)
                # An ownerless frame is marked too, so a later `take()` of its tab reaches it.
                cdp.owner_from_opener = self._pattern_owner(url) is None and (
                    cdp.owner is not None or self._is_open_tab_frame(target_info)
                )
            # Update pattern tracking
            for pattern, ids in self._watched_patterns.items():
                if fnmatch(url, pattern):
                    ids.add(target_id)
            if self._on_target_created:
                self._on_target_created(target_info, target_id)
        except Exception as exc:
            logger.debug("Auto-attach %s failed: %s", target_id, exc)
