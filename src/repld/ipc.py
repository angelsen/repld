"""Unix-socket IPC server (kernel side).

NDJSON wire protocol: one JSON-RPC object per line, \\n-terminated. The socket
is the session, there is no session id. What sits on the other end is
`bridge.py`, a stateful proxy rather than a byte-pipe; see its module
docstring for why it cannot be one.

Each connection gets a reader thread (parses NDJSON, dispatches via handler)
and on-demand writes (held under a per-session lock). `broadcast_channel()`
delivers server-initiated notifications (channel pushes) to all connected
sessions; `post_to()` targets one.

Scope: this module is the socket layer only. Where state files live is
`paths.py`; how they are written and validated is `state.py`.
"""

import enum
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from .core_schemas import BRIDGE_GOODBYE_METHOD, BRIDGE_REBIND_METHOD, CHANNEL_METHOD
from .core_schemas import error as _error
from .core_schemas import notification as _notification
from .state import read_lock

Handler = Callable[[dict, "Session"], dict | None]
# One `ps` snapshot: pid to (ppid, comm).
type _PsTable = dict[int, tuple[int, str]]

# How long a rebind that found no connection waits for its bridge to register.
_PENDING_REBIND_TTL = 300.0
_CLAUDE_IDS_MAX = 256
_SUCCESSORS_MAX = 256


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------


def connect_to_kernel(lock_path: Path) -> tuple[socket.socket, dict] | str:
    """Read lockfile, validate kernel pid, connect unix socket.

    Returns (sock, lock_info) on success, or an error message string on failure.
    Used by both `bridge` and `exec` subcommands.
    """
    lock = read_lock(lock_path)
    if isinstance(lock, str):
        return lock
    sock_path = lock.get("socket_path")
    if not sock_path:
        return f"{lock_path.name} missing socket_path"

    sock_resolved = Path(sock_path)
    if not sock_resolved.is_absolute():
        kernel_cwd = lock.get("cwd")
        base = Path(kernel_cwd) if kernel_cwd else lock_path.parent
        sock_resolved = base / sock_resolved

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(sock_resolved))
    except OSError as e:
        # Closed rather than dropped: `bridge._reconnect` polls through here up
        # to 50 times per spawn, every one of them failing while the kernel
        # comes up, and returning the message alone left each socket to
        # refcounting with a ResourceWarning apiece. `_connect_excluding`
        # closes on its own reject path, so this was the asymmetry, not the
        # intent.
        sock.close()
        return f"cannot connect to kernel socket {sock_path}: {e}"

    return sock, lock


# macOS <sys/un.h>; the `socket` module exposes neither.
_SOL_LOCAL = 0
_LOCAL_PEERPID = 0x002


def _resolve_peer_pid(sock: socket.socket) -> int | None:
    """The connecting process's pid from the kernel; None where unavailable."""
    if sys.platform == "darwin":
        try:
            (pid,) = struct.unpack("i", sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID, 4))
        except OSError:
            return None
        return pid or None
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is None:
        return None
    try:
        pid, _uid, _gid = struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, opt, 12)
        )
    except OSError:
        return None
    return pid or None


def _resolve_ancestry(pid: int, table: _PsTable | None = None) -> list[int]:
    """`pid` and its ancestors, nearest first, via /proc (`table` on macOS); as far as they read.

    With no `table` it forks `ps` for a snapshot of its own on macOS, so never call it that way under `sessions_lock`.
    """
    if sys.platform != "darwin":
        return _walk_ancestry(pid, _read_parent_proc)
    rows = table if table is not None else _read_ps_table()
    return _walk_ancestry(pid, lambda p: rows[p][0] if p in rows else None)


def _walk_ancestry(pid: int, parent_of: Callable[[int], int | None]) -> list[int]:
    """`pid` and its ancestors, nearest first, as far as `parent_of` reads them."""
    chain: list[int] = []
    while pid > 1 and pid not in chain:
        chain.append(pid)
        parent = parent_of(pid)
        if parent is None:
            break
        pid = parent
    return chain


def _bridge_chain(session: Session, table: _PsTable | None = None) -> list[int]:
    """The bridge's ancestry, with a claimed `claude` pid appended when the tree does not show it."""
    chain = (
        _resolve_ancestry(session.peer_pid, table)
        if session.peer_pid is not None
        else []
    )
    if session.claude_pid_claimed and session.claude_pid not in chain:
        assert session.claude_pid is not None
        chain.append(session.claude_pid)
    return chain


def _caller_chain(
    pid: int, seat_pid: int | None, table: _PsTable | None = None
) -> list[int]:
    """`pid`'s ancestry, plus the caller's claimed `claude` pid when the tree shows no `claude`."""
    chain = _resolve_ancestry(pid, table)
    if (
        seat_pid is not None
        and seat_pid not in chain
        and not _find_claudes(chain, table)
    ):
        chain.append(seat_pid)
    return chain


def _is_claude_process(pid: int) -> bool:
    """True if `pid` is a Claude Code process (`comm`'s basename is `claude`); False if unreadable."""
    if sys.platform == "darwin":
        return pid in _find_claudes([pid])
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip() == "claude"
    except OSError:
        return False


def _find_claudes(chain: list[int], table: _PsTable | None = None) -> set[int]:
    """The pids of `chain` that are Claude Code processes, read from `table` on macOS (its own snapshot with none)."""
    if sys.platform != "darwin":
        return {p for p in chain if _is_claude_process(p)}
    rows = table if table is not None else _read_ps_table()
    return {p for p in chain if p in rows and os.path.basename(rows[p][1]) == "claude"}


def _read_parent_proc(pid: int) -> int | None:
    """`pid`'s parent from /proc; None if unreadable."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # comm (field 2) may itself contain spaces and parens; split after the last ')'.
    return int(stat.rsplit(")", 1)[1].split()[1])


def _read_ps_table() -> _PsTable:
    """Every process as `pid: (ppid, comm)` from one `ps`; empty when `ps` fails or times out.

    `comm` is the path as invoked on macOS and may hold spaces, so it is the line's remainder;
    `ww` keeps BSD `ps` from cutting a long path at the terminal width.
    """
    try:
        out = subprocess.run(
            ["/bin/ps", "-axwwo", "pid=,ppid=,comm="],
            capture_output=True,
            check=False,
            text=True,
            timeout=2,
        )
    except OSError, subprocess.TimeoutExpired:
        return {}
    if out.returncode != 0:
        return {}
    table: _PsTable = {}
    for line in out.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = (int(fields[1]), fields[2].strip())
    return table


def _resolve_claude_pid(pid: int | None) -> int | None:
    """The nearest `claude` process at or above `pid`, else None."""
    if pid is None:
        return None
    table = _read_tree()
    chain = _resolve_ancestry(pid, table)
    claudes = _find_claudes(chain, table)
    return next((p for p in chain if p in claudes), None)


def _read_tree() -> _PsTable | None:
    """The process tree for one whole call: a `ps` snapshot on macOS, None where /proc is read per pid.

    Forks `ps` on macOS: never call it under `sessions_lock`.
    """
    return _read_ps_table() if sys.platform == "darwin" else None


def _check_inbox_socket(path: object) -> str | None:
    """Validate a bridge-supplied inbox path.

    Only a Claude Code inbox, `.../cc-socks/<name>.sock`, is accepted;
    arbitrary socket paths are refused.
    """
    if not isinstance(path, str):
        return None
    p = Path(path)
    ok = p.is_absolute() and p.suffix == ".sock" and p.parent.name == "cc-socks"
    return path if ok else None


# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------


class Post(enum.Enum):
    """Delivery outcome for a channel push on one connection.

    `WRITTEN` is the most a push can know: Claude Code never acknowledges one.
    """

    WRITTEN = "written"  # on the wire to the bridge or inbox, or queued only pending `initialized`
    HELD = "held"        # parked: queued, not yet on the wire
    FAILED = "failed"    # connection closed, or the inbox write failed
    QUEUED = "queued"    # owed to its claude_session_id; no connection carries it yet


class Rebind(NamedTuple):
    """Result of `rebind_claude_session`: what was replaced and how many held pushes flushed."""

    old_id: str | None
    flushed: int  # parked or outbox pushes this rebind delivered to the successor


class _PendingRebind(NamedTuple):
    """An id a hook asked for before its pane's bridge had connected."""

    new_id: str
    until: float  # monotonic deadline


class _Owed(NamedTuple):
    """A channel push held in a park queue or the server outbox."""

    msg: dict
    cb: Callable[[bool], None] | None
    until: float | None  # monotonic deadline; None = owed to this connection only


def _run_callbacks(callbacks: list[tuple[Callable[[bool], None], bool]]) -> None:
    """Run delivery callbacks with no lock held.

    They are caller code (`tasks.mark_push_delivered`).
    """
    for cb, ok in callbacks:
        try:
            cb(ok)
        except Exception:
            pass  # a broken callback must not break the flush


def can_elicit(session: Session) -> bool:
    """Whether a form-mode `elicitation/create` can reach a human via `session`."""
    return session.elicit_form and _is_elicitable(session)


def can_elicit_url(session: Session) -> bool:
    """Whether a URL-mode `elicitation/create` can reach a human via `session`."""
    return session.elicit_url and _is_elicitable(session)


def _is_elicitable(session: Session) -> bool:
    """Whether `session` is a live client with a return path.

    A `bg` worker's only return path is its one-way inbox, and a peer
    connection is no client at all.
    """
    return (
        session.initialized
        and not session.closed
        and not session.peer
        and session.claude_session_kind != "bg"
    )


# ---------------------------------------------------------------------------
# Session (one connection)
# ---------------------------------------------------------------------------


class Session:
    """One accepted unix-socket connection, with write serialization and park/queue state."""

    def __init__(self, sock: socket.socket) -> None:
        """Wrap an accepted socket with NDJSON read/write handles and push queues."""
        self.sock = sock
        self.peer_pid = _resolve_peer_pid(sock)
        self.rfile = sock.makefile("r", encoding="utf-8")
        self.wfile = sock.makefile("w", encoding="utf-8")
        self.write_lock = threading.Lock()
        self.initialized = False
        # Channel notifications received before the client sends
        # notifications/initialized are queued here, then flushed when
        # set_initialized() is called. Replaces the prototype's
        # threading.Timer(1.0) retry hack.
        self.pending: list[dict] = []
        # Channel notifications are held here instead of written while
        # `parked` is set; see `park()`.
        self.parked = False
        self.parked_queue: list[_Owed] = []
        self._park_timer: threading.Timer | None = None
        self._closed = False
        # Set by Server.register_claude_session once `initialize` carries the
        # bridge-identity fields (core_schemas.BRIDGE_SESSION_ID_KEY etc.).
        # None for a non-Claude-Code client or a bridge run by hand.
        self.claude_session_id: str | None = None
        self.claude_project_dir: str | None = None
        self.claude_session_kind: str | None = None
        # Order in which connections took their id (`Server._bind_seq`), so a close restores the newest survivor.
        self.claude_bind_seq = 0
        self.inbox_socket: str | None = None
        # Set by `Server.register_home`: the one connection a 2026-07-28 bridge
        # holds, which its per-request connections stand behind.
        self.registered = False
        # The `claude` above the bridge, resolved at register (peer_pid alone is the bridge).
        self.claude_pid: int | None = None
        # `claude_pid` came from the bridge's say-so (`SUPERVISE_SEAT_PID`), not the process tree.
        self.claude_pid_claimed = False
        # Whether the client's `initialize` declared form-mode elicitation.
        self.elicit_form = False
        # Same for URL mode, which a client declares separately from form.
        self.elicit_url = False
        # Whether the bridge stamped `core_schemas.BRIDGE_CODE_MODE_KEY`: this
        # session's `exec` results are shaped for a script, not a reader.
        self.code_mode = False
        # Set on the first `peer/*` request: a kernel-to-kernel call connection,
        # one per call, that never sends `initialize`. It is not a session
        # anything can be pushed to, so `post_channel` refuses and the
        # broadcast/listing paths skip it.
        self.peer = False
        # In-flight `exec` calls on this connection, request id to task id, so a
        # client `notifications/cancelled` can stop the task; ids it cancelled
        # wait in `cancelled_requests` for `_exec` to suppress the reply.
        self.request_tasks: dict[object, str] = {}
        self.cancelled_requests: set[object] = set()

    @property
    def closed(self) -> bool:
        """Whether this connection has been shut down."""
        return self._closed

    def write(self, msg: dict) -> None:
        """Send a JSON-RPC response or notification under the write lock."""
        with self.write_lock:
            if self._closed:
                return
            self._write_msg(msg)

    def post_channel(
        self,
        msg: dict,
        *,
        on_parked_flush: Callable[[bool], None] | None = None,
        owed_until: float | None = None,
    ) -> Post:
        """Server-initiated notification (channel push).

        Queued until the session is marked initialized, then queued again
        (separately) while parked. Normal responses (to client requests)
        should use write() directly.

        `HELD` only when the message was queued because this connection is
        currently parked: reading it as delivered would say a push landed when
        it is still held. A push queued only pending notifications/initialized
        is `WRITTEN`, a startup-only gap nothing has needed to tell apart.
        `on_parked_flush`, if given, fires with whether the write succeeded
        once the park releases (`unpark()` or its own timeout), and never for
        any other path. `owed_until` marks a held push the `Server` outbox
        takes over if this connection closes before the park releases.
        """
        with self.write_lock:
            if self._closed or self.peer:
                return Post.FAILED
            if not self.initialized:
                self.pending.append(msg)
                return Post.WRITTEN
            if self.parked:
                self.parked_queue.append(_Owed(msg, on_parked_flush, owed_until))
                return Post.HELD
            return Post.WRITTEN if self._emit(msg) else Post.FAILED

    def park(self, timeout_s: float) -> None:
        """Hold channel pushes destined for this connection instead of
        writing them, until `unpark()` or `timeout_s` elapses.

        For the gap between a session's handoff recap and the `/clear` that
        rebinds it (`Server.rebind_claude_session` calls `unpark()`): a push
        landing in that gap would otherwise wake the conversation that has
        already decided to leave, in a context about to be dropped. On
        timeout with no rebind, delivers anyway to whatever conversation the
        connection currently has. A handoff that never gets its clear must
        not lose the push outright. Re-parking an already-parked connection
        is a no-op; it keeps the original deadline.
        """
        with self.write_lock:
            if self._closed or self.parked:
                return
            self.parked = True
            timer = threading.Timer(timeout_s, self._unpark_and_flush)
            timer.daemon = True
            self._park_timer = timer
        timer.start()

    def unpark(self) -> int:
        """Release a park early and flush whatever queued while it held, in
        order. Returns how many pushes this call wrote; 0 if nothing is
        parked (including a park the timeout already released)."""
        return self._unpark_and_flush()

    def take_parked(self) -> list[_Owed]:
        """Empty a closed connection's park queue for the `Server` to settle.

        Only after close: `post_channel` refuses then, so nothing lands behind it.
        """
        with self.write_lock:
            assert self._closed
            queued, self.parked_queue = self.parked_queue, []
        return queued

    def set_initialized(self) -> None:
        """Flush pre-init push queue and mark this session as ready for channel pushes."""
        with self.write_lock:
            if self._closed or self.initialized:
                return
            self.initialized = True
            pending, self.pending = self.pending, []
            for msg in pending:
                self._emit(msg)
                if self._closed:
                    return

    def close(self) -> None:
        """Shut down the socket and release resources under the write lock."""
        with self.write_lock:
            self._close_locked()

    def say_goodbye(self) -> None:
        """Mark the coming EOF as a clean shutdown.

        Skips `pending`/park on purpose: it is addressed to the bridge, never the client.
        """
        with self.write_lock:
            if not self._closed:
                self._write_msg(_notification(BRIDGE_GOODBYE_METHOD, {}))

    # -- private helpers (called under write_lock) --------------------------

    def _write_msg(self, msg: dict) -> bool:
        """Write one NDJSON line + flush; close the session on I/O failure.

        Caller must hold write_lock. Returns whether the write succeeded;
        `_unpark_and_flush` needs this to know which queued messages actually
        went out before reporting outcomes through `on_parked_flush`.
        """
        try:
            self.wfile.write(json.dumps(msg) + "\n")
            self.wfile.flush()
            return True
        except BrokenPipeError, OSError, ValueError:
            self._close_locked()
            return False

    def _emit(self, msg: dict) -> bool:
        """Route a channel push to the wire or the inbox.

        A `bg` session with a known inbox gets the push there instead: a
        `claude --bg` worker drops channel pushes. A registered connection
        gets it there for every kind, and drops it with no inbox, since a
        channel message cannot ride its client's protocol (RUNLOG, Session 1,
        rows 4, 4b and 5). Caller holds write_lock.
        """
        if msg.get("method") == CHANNEL_METHOD and self.registered:
            return self.inbox_socket is not None and self._write_inbox(msg)
        if (
            msg.get("method") == CHANNEL_METHOD
            and self.claude_session_kind == "bg"
            and self.inbox_socket is not None
        ):
            return self._write_inbox(msg)
        return self._write_msg(msg)

    def _write_inbox(self, msg: dict) -> bool:
        """One bare `type:user` line to the session's inbox socket.

        It arrives framed as a peer's message with no meta, so `kind`/`task_id`
        ride in the text (and `roster`, which can run to 600 chars, stays out).
        A failure never closes the session (the bridge connection is fine) but
        reads as `Post.FAILED`. Short timeout: this runs on the kernel loop.
        """
        params = msg.get("params") or {}
        meta = params.get("meta") or {}
        head = " ".join(
            f'{k}="{meta[k]}"' for k in ("kind", "task_id") if k in meta
        ) + "".join(
            f' {k}="{v}"'
            for k, v in meta.items()
            if k not in ("kind", "task_id", "roster")
        )
        text = f"[repld push {head.strip()}]\n{params.get('content', '')}"
        line = json.dumps(
            {"type": "user", "message": {"role": "user", "content": text}}
        )
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.25)
                s.connect(str(self.inbox_socket))
                s.sendall((line + "\n").encode("utf-8"))
            return True
        except OSError:
            return False

    def _unpark_and_flush(self) -> int:
        """Shared body of `unpark()` and the park timeout.

        Whichever runs first does the flush, the other's guard makes it a
        no-op. Both can race in from different threads (an explicit rebind
        vs. the Timer).

        Callbacks fire after `write_lock` is released: they run arbitrary
        caller code (`tasks.mark_push_delivered` today), and calling that
        while still holding a lock this module's own `write()`/`post_channel`
        need is an unnecessary way to invite a deadlock later.
        """
        callbacks: list[tuple[Callable[[bool], None], bool]] = []
        flushed = 0
        with self.write_lock:
            if self._closed or not self.parked:
                return 0
            self.parked = False
            if self._park_timer is not None:
                self._park_timer.cancel()
                self._park_timer = None
            queued, self.parked_queue = self.parked_queue, []
            for item in queued:
                ok = (not self._closed) and self._emit(item.msg)
                if not ok and self._closed and item.until is not None:
                    # `take_parked` hands it to the outbox once the reader exits.
                    self.parked_queue.append(item)
                    continue
                flushed += ok
                if item.cb is not None:
                    callbacks.append((item.cb, ok))
        _run_callbacks(callbacks)
        return flushed

    def _close_locked(self) -> None:
        """Shut down the socket, cancel any park timer, close file handles.

        Caller must hold write_lock. Idempotent.
        """
        if self._closed:
            return
        self._closed = True
        if self._park_timer is not None:
            self._park_timer.cancel()
            self._park_timer = None
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
        # Close the makefile() wrappers explicitly. Left to GC/interpreter-
        # shutdown finalization instead, their buffered close() flushing
        # against the now-dead socket surfaces as an uncatchable "Exception
        # ignored in" BrokenPipeError instead of being swallowed here.
        for f in (self.wfile, self.rfile):
            try:
                f.close()
            except BrokenPipeError, OSError, ValueError:
                pass


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

# How long `Server.stop` lets requests already being served finish writing their reply.
STOP_GRACE_S = 1.0


class Server:
    """Accept unix-socket connections, dispatch JSON-RPC requests, and deliver channel pushes."""

    def __init__(self, socket_path: Path, handler: Handler) -> None:
        """Bind socket path and handler; call `start()` to begin accepting."""
        self.socket_path = Path(socket_path)
        self.handler = handler
        self.sock: socket.socket | None = None
        self.accept_thread: threading.Thread | None = None
        self.sessions: set[Session] = set()
        self.sessions_lock = threading.Lock()
        # claude_session_id -> Session, same lock as `sessions` since both
        # mutate together on register/disconnect.
        self._claude_sessions: dict[str, Session] = {}
        # Bridge pid -> the connection that bridge registered; same lock.
        self._homes: dict[int, Session] = {}
        self._bind_seq = 0
        # claude_session_id -> pushes owed to whichever connection next
        # carries that id, oldest first. Same lock as `_claude_sessions`, so
        # a register and an enqueue cannot miss each other.
        self._outbox: dict[str, list[_Owed]] = {}
        # pane `claude` pid -> id its bridge takes when it registers; same lock.
        self._pending_rebinds: dict[int, _PendingRebind] = {}
        # replaced claude_session_id -> the id a rebind put in its place; same
        # lock. Acyclic: `_succeed` drops the new id's own entry. Bounded by
        # `_SUCCESSORS_MAX`.
        self._successors: dict[str, str] = {}
        # (`claude` pid, session kind) -> (id its newest connection carries, the
        # id before it); same lock. A `bg` agent's bridge under a pane's claude
        # keeps its own entry. Read by a rebind whose matched connection already
        # carries the new id and by the pending path (kind None); bounded by
        # `_CLAUDE_IDS_MAX`.
        self._claude_ids: dict[tuple[int, str | None], tuple[str, str | None]] = {}
        self._stop = False
        # Requests between "handler called" and "reply written", so `stop` can let a
        # reply the shutdown drain just unblocked (a cancelled peer call) reach the wire
        # before the goodbye and the close turn it into an EOF.
        self._inflight = 0
        self._inflight_cv = threading.Condition()

    def start(self) -> None:
        """Bind the unix socket and start the accept thread."""
        if self.socket_path.exists():
            self.socket_path.unlink()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # umask around the bind rather than a chmod after it: `bind()` creates
        # the node with the process umask applied, so chmod-ing afterwards
        # leaves a window in which the socket is connectable by anyone. The
        # 0700 project directory is the real barrier, the same defence in depth
        # every other runtime file gets (`state.open_private`,
        # `atomic_write_json(chmod=0o600)`).
        old_umask = os.umask(0o177)
        try:
            self.sock.bind(str(self.socket_path))
        finally:
            os.umask(old_umask)
        self.sock.listen(64)  # a peers.gather() opens one connection per call
        self.accept_thread = threading.Thread(
            target=self._accept_loop, daemon=True, name="repld-ipc-accept"
        )
        self.accept_thread.start()

    def broadcast_channel(self, msg: dict, *, exclude: Session | None = None) -> None:
        """Post a server-initiated notification to every connected session.

        Sessions that have not sent notifications/initialized yet queue the
        message and flush it when they do.

        `exclude`: skip this one session, for a self-reported update whose
        caller already has the result synchronously (its own return value)
        and does not need the broadcast echoed back to itself, without
        downgrading everyone else's copy to a targeted per-session loop.
        """
        with self.sessions_lock:
            targets = [s for s in self.sessions if not self._is_request_locked(s)]
        for s in targets:
            if s is exclude or s.peer:
                continue
            s.post_channel(msg)

    def post_to(
        self,
        session: Session,
        msg: dict,
        *,
        on_parked_flush: Callable[[bool], None] | None = None,
    ) -> bool | None:
        """Post to one session.

        False if it is gone; None if it is currently parked (queued, not yet
        on the wire, see `Session.park`; `on_parked_flush` reports the
        eventual outcome); True otherwise (written now, or queued only pending
        notifications/initialized). False also for a write that failed (a
        `bg` inbox that is gone).
        """
        outcome = self.deliver(session, msg, on_flush=on_parked_flush)
        if outcome is Post.FAILED or session.closed:
            return False
        return None if outcome is Post.HELD else True

    def deliver(
        self,
        session: Session,
        msg: dict,
        *,
        on_flush: Callable[[bool], None] | None = None,
        owed_until: float | None = None,
    ) -> Post:
        """Post with the outcome spelled out, and optional outbox ownership.

        Given `owed_until` (a `time.monotonic()` deadline), the push is owed
        to `session`'s claude_session_id rather than to the connection: once
        `session` is gone it goes to the live connection carrying that id,
        else the outbox (`Post.QUEUED`) until one registers. `on_flush`
        fires once for any outcome not known at return (`HELD`, `QUEUED`),
        `False` on expiry.
        """
        with self.sessions_lock:
            live = session in self.sessions
        if live and not session.closed:
            outcome = session.post_channel(
                msg, on_parked_flush=on_flush, owed_until=owed_until
            )
            if outcome is not Post.FAILED or not session.closed:
                return outcome
        if owed_until is None or session.claude_session_id is None:
            return Post.FAILED
        return self._owe(session.claude_session_id, _Owed(msg, on_flush, owed_until))

    def register_home(
        self,
        session: Session,
        session_id: str | None,
        project_dir: str | None,
        session_kind: str | None,
        inbox_socket: object,
    ) -> None:
        """Make `session` the home of its bridge process, under `session_id` when it has one.

        The latest registration of an id or of a bridge pid wins. The
        connection takes pushes at once: it sends no `notifications/initialized`.
        """
        with self.sessions_lock:
            session.registered = True
            session.claude_session_id = session_id
            session.claude_project_dir = project_dir
            session.claude_session_kind = session_kind
            session.inbox_socket = _check_inbox_socket(inbox_socket)
            if session_id is not None:
                self._claude_sessions[session_id] = session
            if session.peer_pid is not None:
                self._homes[session.peer_pid] = session
        session.set_initialized()

    def resolve_home(self, session: Session) -> Session:
        """The registered connection of `session`'s bridge process, else `session` itself."""
        with self.sessions_lock:
            home = self._homes.get(session.peer_pid) if session.peer_pid else None
        return session if home is None or home.closed else home

    def _is_request_locked(self, session: Session) -> bool:
        """Whether `session` is one request's connection standing behind a registered home."""
        home = self._homes.get(session.peer_pid) if session.peer_pid else None
        return home is not None and home is not session

    def register_claude_session(
        self,
        session: Session,
        session_id: str,
        project_dir: str | None,
        session_kind: str | None = None,
        inbox_socket: str | None = None,
        seat_pid: object = None,
    ) -> None:
        """Bind a Claude Code session id to this connection.

        Replaces any existing entry for the same id without unregistering
        it first. A reconnecting bridge (kernel restart) presents the same
        id on a fresh Session, and the old one is already gone or going.
        Whatever the outbox holds for the id, or for the stale id a pending
        rebind replaces, is delivered here.

        A rebind that found no connection under this bridge's `claude`
        (`rebind_claude_session`) wins over `session_id`, the stale id the
        bridge stamps from its env, and the bridge is told to stamp it from now on.

        `seat_pid` is the bridge's `SUPERVISE_SEAT_PID`: where the process tree
        shows no `claude` above the bridge, it is taken as that `claude`,
        claimed and not verified (`Session.claude_pid_claimed`).
        """
        # `_read_tree` first: on macOS it forks `ps`, and the pending id is popped, assigned and
        # installed in one hold, so a rebind cannot land between them.
        table = _read_tree()
        chain = (
            _resolve_ancestry(session.peer_pid, table)
            if session.peer_pid is not None
            else []
        )
        claudes = _find_claudes(chain, table)
        claude_pid = next((p for p in chain if p in claudes), None)
        claimed = False
        if claude_pid is None and type(seat_pid) is int and seat_pid > 1:
            claude_pid, claimed = seat_pid, True
            if seat_pid not in chain:
                chain.append(seat_pid)
        session.claude_pid, session.claude_pid_claimed = claude_pid, claimed
        session.inbox_socket = _check_inbox_socket(inbox_socket)
        stale_id = session_id
        with self.sessions_lock:
            pending_id = self._pop_pending_rebind_locked(chain)
            if pending_id is not None:
                session_id = pending_id
            session.claude_session_id = session_id
            session.claude_project_dir = project_dir
            session.claude_session_kind = session_kind
            # A connection carrying the id itself ends any succession from it.
            self._successors.pop(session_id, None)
            holder = self._claude_sessions.get(session_id)
            if (
                holder is not None
                and holder is not session
                and holder in self.sessions
                and not holder.closed
            ):
                sys.stderr.write(
                    f"[repld] session id {session_id!r} taken by pid {session.peer_pid}"
                    f" from live pid {holder.peer_pid}, which loses targeted pushes\n"
                )
            self._claude_sessions[session_id] = session
            self._bind_seq += 1
            session.claude_bind_seq = self._bind_seq
            self._note_claude_id_locked(session, session_id)
        if stale_id != session_id:
            self._drain_outbox(stale_id, session)
        self._drain_outbox(session_id, session)
        if pending_id is not None:
            session.post_channel(
                _notification(BRIDGE_REBIND_METHOD, {"session_id": pending_id})
            )

    def rebind_claude_session(
        self,
        new_id: str,
        pid: int,
        old_id: str | None = None,
        seat_pid: int | None = None,
    ) -> Rebind:
        """Re-register the Claude Code session sharing `pid`'s process tree under `new_id`.

        `old_id` names the connection being replaced; it disambiguates a pid
        whose nearest shared ancestor also carries a subagent's own connection.
        It must still share `pid`'s tree, else LookupError.

        `seat_pid` is the caller's own `SUPERVISE_SEAT_PID`: where `pid`'s tree
        shows no `claude`, the walk continues at it, so a connection that
        claimed it at register matches, and it ends the walk like a `claude`.

        Returns the id it replaced and how many parked or outbox pushes the
        rebind delivered to the successor (0 when nothing was held, or when the
        park timeout had already delivered them). Raises LookupError on no
        match and ValueError when two are equally close.

        The match is the connected session whose bridge shares the nearest
        ancestor with `pid`, the one closest to that ancestor if several do;
        the walk never passes `pid`'s own `claude` process.

        Pushes owed to the replaced id, now or later, go to `new_id`, also on
        a refusal when a connection under that claude carries `new_id` or none
        is connected yet. The replaced id is `old_id`, else the matched
        connection's own. When that connection already carries `new_id`, or
        none is connected, it is the one `_claude_ids` records (the matched
        connection's kind, else the pane's, kind None), and only while nothing
        live carries it.
        """
        with self.sessions_lock:
            registered = [
                s
                for s in self.sessions
                if s.claude_session_id is not None and s.peer_pid is not None
            ]
        # One snapshot for every chain below: a `ps` per connection would grow a rebind's cost with them.
        table = _read_tree()
        candidates = [(s, _bridge_chain(s, table)) for s in registered]
        connected = False
        caller_chain = _caller_chain(pid, seat_pid, table)
        claudes = _find_claudes(caller_chain, table)
        for ancestor in caller_chain:
            hits = [
                (s, chain.index(ancestor))
                for s, chain in candidates
                if ancestor in chain
            ]
            carried = sorted(str(s.claude_session_id) for s, _ in hits)
            under = [s for s, _ in hits]
            connected = connected or bool(hits)
            if old_id is not None:
                hits = [(s, d) for s, d in hits if s.claude_session_id == old_id]
            # A pane's bridge hangs directly off its claude; a nested one (a
            # `claude -p` the pane ran) is deeper under the same ancestor.
            if len(hits) > 1:
                nearest = min(d for _, d in hits)
                hits = [(s, d) for s, d in hits if d == nearest]
            if len(hits) > 1:
                ids = ", ".join(sorted(str(s.claude_session_id) for s, _ in hits))
                raise ValueError(
                    f"pid {pid} is ambiguous: ancestor {ancestor} is shared by {ids}"
                )
            if hits:
                break
            # Past the pane's own `claude` the only ancestors left are shared
            # (tmux, the login session): another pane's bridge would match.
            if ancestor == seat_pid or ancestor in claudes:
                # A connection already under this claude that `old_id` filtered
                # out is a repeat rebind; arming would re-key a later nested bridge.
                if connected:
                    # The bridge was restarted and registered `new_id` by itself:
                    # nothing to re-key, but the old id's pushes are still its.
                    heir = self.find_claude_session(new_id)
                    if old_id is not None and heir in under:
                        self._succeed(old_id, new_id)
                        self._drain_outbox(new_id, heir)
                    raise LookupError(
                        f"no session under pid {pid}'s claude ({ancestor}) carries id {old_id!r}"
                        f" (it carries {', '.join(carried)})"
                    )
                # One hold: a bridge that takes the pending id must find the
                # moved pushes in `_outbox[new_id]` when it drains.
                with self.sessions_lock:
                    self._succeed_locked(
                        old_id or self._find_replaced_id_locked(ancestor, None, new_id),
                        new_id,
                    )
                    self._pending_rebinds[ancestor] = _PendingRebind(
                        new_id, time.monotonic() + _PENDING_REBIND_TTL
                    )
                    heir = self._claude_sessions.get(new_id)
                # This claude's bridge registered `new_id` after the snapshot and
                # drained before the move; another claude's holder is not the heir.
                if heir is not None and not heir.closed and heir.claude_pid == ancestor:
                    self._drain_outbox(new_id, heir)
                raise LookupError(
                    f"no connected Claude Code session under pid {pid}'s own claude ({ancestor})"
                )
        else:
            raise LookupError(
                f"no connected Claude Code session shares a process tree with pid {pid}"
            )
        session = hits[0][0]
        with self.sessions_lock:
            old_id = session.claude_session_id
            if old_id is not None and self._claude_sessions.get(old_id) is session:
                del self._claude_sessions[old_id]
            session.claude_session_id = new_id
            self._claude_sessions[new_id] = session
            self._bind_seq += 1
            session.claude_bind_seq = self._bind_seq
            # Already carrying `new_id` (a restarted bridge): the id it replaced is the record's.
            replaced = (
                old_id
                if old_id != new_id
                else self._find_replaced_id_locked(
                    session.claude_pid, session.claude_session_kind, new_id
                )
            )
            self._note_claude_id_locked(session, new_id)
            self._succeed_locked(replaced, new_id)
        if replaced is not None:
            old_id = replaced
        # Release before posting anything: a park held for the handoff this
        # rebind completes must flush to the successor, and unconditionally
        # calling it costs nothing when nothing was parked (unpark() no-ops).
        flushed = session.unpark() + self._drain_outbox(new_id, session)
        # The bridge re-stamps `initialize` from this on every kernel restart,
        # or the next kernel would re-register the stale id.
        session.post_channel(
            _notification(BRIDGE_REBIND_METHOD, {"session_id": new_id})
        )
        return Rebind(old_id, flushed)

    def find_claude_session(self, session_id: str) -> Session | None:
        """Return the live Session registered under `session_id`, or None."""
        with self.sessions_lock:
            return self._claude_sessions.get(session_id)

    def find_request_task(
        self, peer_pid: int, request_id: object
    ) -> tuple[Session, str] | None:
        """Return the connection and task of `peer_pid`'s in-flight request `request_id`, or None."""
        with self.sessions_lock:
            for session in self.sessions:
                task_id = session.request_tasks.get(request_id)
                if session.peer_pid == peer_pid and task_id is not None:
                    return session, task_id
        return None

    def _note_claude_id_locked(self, session: Session, session_id: str) -> None:
        """Record `session_id` as its claude's newest id for this kind, keeping the one it displaces."""
        if session.claude_pid is None:
            return
        key = (session.claude_pid, session.claude_session_kind)
        cur = self._claude_ids.pop(key, (None, None))
        self._claude_ids[key] = (
            (session_id, cur[1]) if cur[0] == session_id else (session_id, cur[0])
        )
        while len(self._claude_ids) > _CLAUDE_IDS_MAX:
            del self._claude_ids[next(iter(self._claude_ids))]

    def _find_replaced_id_locked(
        self, claude_pid: int | None, kind: str | None, new_id: str
    ) -> str | None:
        """The id that claude's connection of this kind carried before `new_id`, when nothing live still carries it."""
        if claude_pid is None:
            return None
        cur, prev = self._claude_ids.get((claude_pid, kind), (None, None))
        old = prev if cur == new_id else cur
        if old is None or old == new_id:
            return None
        holder = self._claude_sessions.get(old)
        if holder is not None and not holder.closed:
            return None
        return old

    def _succeed(self, old_id: str | None, new_id: str) -> None:
        """Make `new_id` the heir of pushes owed to `old_id`: the outbox's now, `_owe`'s later."""
        with self.sessions_lock:
            self._succeed_locked(old_id, new_id)

    def _succeed_locked(self, old_id: str | None, new_id: str) -> None:
        """`_succeed` for a caller holding `sessions_lock`."""
        if old_id is None or old_id == new_id:
            return
        self._successors.pop(new_id, None)
        self._successors[old_id] = new_id
        # An evicted id's later pushes wait in `_outbox` until they expire.
        while len(self._successors) > _SUCCESSORS_MAX:
            del self._successors[next(iter(self._successors))]
        owed = self._outbox.pop(old_id, [])
        if owed:
            self._outbox.setdefault(new_id, []).extend(owed)

    def _pop_pending_rebind_locked(self, chain: list[int]) -> str | None:
        """Pop the unexpired pending rebind keyed on an ancestor in `chain` (a bridge's), under `sessions_lock`."""
        now = time.monotonic()
        for ancestor in chain:
            pending = self._pending_rebinds.pop(ancestor, None)
            if pending is not None and pending.until > now:
                return pending.new_id
        return None

    def list_claude_sessions(self) -> list[tuple[str | None, str | None, str | None]]:
        """All connected non-peer sessions as (session_id, project_dir, kind) tuples.

        One request's connection behind a registered home is not a session.
        """
        with self.sessions_lock:
            targets = [s for s in self.sessions if not self._is_request_locked(s)]
        return [
            (s.claude_session_id, s.claude_project_dir, s.claude_session_kind)
            for s in targets
            if not s.peer
        ]

    def list_claude_connections(
        self,
    ) -> list[tuple[int | None, str | None, str | None]]:
        """All connected non-peer sessions as (claude_pid, session_id, kind) tuples."""
        with self.sessions_lock:
            targets = list(self.sessions)
        return [
            (s.claude_pid, s.claude_session_id, s.claude_session_kind)
            for s in targets
            if not s.peer
        ]

    def expire_outbox(self) -> int:
        """Drop owed pushes and pending rebinds past their deadline; count the pushes, reporting each `False`."""
        now = time.monotonic()
        callbacks: list[tuple[Callable[[bool], None], bool]] = []
        with self.sessions_lock:
            for sid in list(self._outbox):
                keep = []
                for item in self._outbox[sid]:
                    expired = item.until is not None and item.until <= now
                    if not expired:
                        keep.append(item)
                    elif item.cb is not None:
                        callbacks.append((item.cb, False))
                if keep:
                    self._outbox[sid] = keep
                else:
                    del self._outbox[sid]
            for pid in [p for p, r in self._pending_rebinds.items() if r.until <= now]:
                del self._pending_rebinds[pid]
        _run_callbacks(callbacks)
        return len(callbacks)

    def stop(self) -> None:
        """Shut down the server: drain in-flight requests, goodbye each session, remove socket."""
        if self._stop:
            return
        self._stop = True
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        with self._inflight_cv:
            self._inflight_cv.wait_for(lambda: self._inflight == 0, STOP_GRACE_S)
        with self.sessions_lock:
            sessions = list(self.sessions)
            self.sessions.clear()
            self._claude_sessions.clear()
            self._outbox.clear()
            self._pending_rebinds.clear()
            self._successors.clear()
            self._claude_ids.clear()
        for s in sessions:
            s.say_goodbye()
            s.close()
        try:
            self.socket_path.unlink()
        except OSError:
            pass

    # -- private helpers ----------------------------------------------------

    def _accept_loop(self) -> None:
        """Accept connections until stopped, spawning a reader thread per connection."""
        assert self.sock is not None
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            session = Session(conn)
            with self.sessions_lock:
                self.sessions.add(session)
            threading.Thread(
                target=self._read_loop,
                args=(session,),
                daemon=True,
                name="repld-ipc-reader",
            ).start()

    def _read_loop(self, session: Session) -> None:
        """Read NDJSON lines, dispatch each through `handler`, write the reply."""
        try:
            for line in session.rfile:
                line = line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._handle_request(session, req)
        except BrokenPipeError, OSError, ValueError:
            pass
        finally:
            self._on_reader_done(session)

    def _handle_request(self, session: Session, req: dict) -> None:
        """Dispatch one request, tracking inflight count for graceful shutdown."""
        with self._inflight_cv:
            self._inflight += 1
        try:
            try:
                resp = self.handler(req, session)
            except Exception as e:
                rid = req.get("id")
                if rid is not None:
                    resp = _error(rid, -32603, f"internal: {e!r}")
                else:
                    resp = None
            if resp is not None:
                session.write(resp)
        finally:
            with self._inflight_cv:
                self._inflight -= 1
                self._inflight_cv.notify_all()

    def _on_reader_done(self, session: Session) -> None:
        """Clean up after a reader thread exits: unregister, close, settle, hooks."""
        with self.sessions_lock:
            self.sessions.discard(session)
            if session.peer_pid and self._homes.get(session.peer_pid) is session:
                del self._homes[session.peer_pid]
            # Only if it is still this session; a reconnect can have
            # already replaced the entry via register_claude_session.
            sid = session.claude_session_id
            heir = None
            if sid is not None and self._claude_sessions.get(sid) is session:
                del self._claude_sessions[sid]
                # A take-over leaves the loser live but unmapped; hand the id back to the newest one.
                heir = max(
                    (
                        s
                        for s in self.sessions
                        if s.claude_session_id == sid and not s.closed and not s.peer
                    ),
                    key=lambda s: s.claude_bind_seq,
                    default=None,
                )
                if heir is not None:
                    self._claude_sessions[sid] = heir
        session.close()
        if heir is not None and sid is not None:
            self._drain_outbox(sid, heir)
        self._settle_parked(session)
        for hook in _close_hooks:
            try:
                hook(session)
            except Exception:
                pass

    def _owe(self, session_id: str, item: _Owed) -> Post:
        """Enqueue a push owed to `session_id`, delivering it now if a live session exists."""
        if item.until is not None and item.until <= time.monotonic():
            return Post.FAILED
        with self.sessions_lock:
            while session_id in self._successors:
                session_id = self._successors[session_id]
            target = self._claude_sessions.get(session_id)
            if target is None or target.closed or target not in self.sessions:
                self._outbox.setdefault(session_id, []).append(item)
                return Post.QUEUED
        outcome = target.post_channel(
            item.msg, on_parked_flush=item.cb, owed_until=item.until
        )
        if outcome is Post.FAILED and target.closed:
            return self._owe(session_id, item)
        return outcome

    def _drain_outbox(self, session_id: str, session: Session) -> int:
        """Post what is owed to `session_id` to `session`, in order.

        Call after registering it, so a push owed meanwhile goes to it directly
        rather than into an outbox nothing drains. Returns how many went out
        (or were parked).
        """
        with self.sessions_lock:
            owed = self._outbox.pop(session_id, [])
        sent = 0
        callbacks: list[tuple[Callable[[bool], None], bool]] = []
        now = time.monotonic()
        for item in owed:
            if item.until is not None and item.until <= now:
                if item.cb is not None:
                    callbacks.append((item.cb, False))
                continue
            outcome = session.post_channel(
                item.msg, on_parked_flush=item.cb, owed_until=item.until
            )
            if outcome is Post.FAILED and session.closed:
                outcome = self._owe(session_id, item)
            if outcome is Post.QUEUED or outcome is Post.HELD:
                sent += outcome is Post.HELD
                continue
            sent += outcome is Post.WRITTEN
            if item.cb is not None:
                callbacks.append((item.cb, outcome is Post.WRITTEN))
        _run_callbacks(callbacks)
        return sent

    def _settle_parked(self, session: Session) -> None:
        """Move a closed connection's held owed pushes to the outbox; report the rest as failed."""
        callbacks: list[tuple[Callable[[bool], None], bool]] = []
        sid = session.claude_session_id
        for item in session.take_parked():
            if item.until is not None and sid is not None:
                outcome = self._owe(sid, item)
                if outcome is Post.QUEUED or outcome is Post.HELD:
                    continue
                ok = outcome is Post.WRITTEN
            else:
                ok = False
            if item.cb is not None:
                callbacks.append((item.cb, ok))
        _run_callbacks(callbacks)


# ---------------------------------------------------------------------------
# Module-level API (delegates to the singleton Server)
# ---------------------------------------------------------------------------

_server: Server | None = None
# Called on the reader thread once a connection is closed and its parked
# pushes settled; a hook that must touch the loop hops there itself.
_close_hooks: list[Callable[[Session], None]] = []


def on_session_closed(hook: Callable[[Session], None]) -> None:
    """Register a callback fired after a connection closes and its parked pushes settle."""
    _close_hooks.append(hook)


def start_server(socket_path: Path, handler: Handler) -> Server:
    """Create, start and register the singleton IPC server."""
    global _server
    _server = Server(socket_path, handler)
    _server.start()
    return _server


def socket_path() -> Path:
    """This kernel's IPC socket, the `socket_path` that `repld status --json` reports.

    Every per-kernel state file is this path with another suffix, so `.parent`
    is where a gist writes files an outside reader finds by that key. It is not
    `paths.project_dir()` on a `--socket` or `--ephemeral` kernel.
    """
    if _server is None:
        raise RuntimeError("repld.socket_path() is only available inside a kernel")
    return _server.socket_path


def stop_server() -> None:
    """Shut down the singleton server, if running."""
    if _server is not None:
        _server.stop()


def broadcast_channel(msg: dict, *, exclude: Session | None = None) -> None:
    """Broadcast a channel push to all connected sessions."""
    if _server is not None:
        _server.broadcast_channel(msg, exclude=exclude)


def post_to(
    session: Session,
    msg: dict,
    *,
    on_parked_flush: Callable[[bool], None] | None = None,
) -> bool | None:
    """Deliver a server-initiated notification to one session only.

    False means the session disconnected. Callers drop the message rather
    than falling back to a broadcast, which would leak one session's output
    into every other one. None means it is parked instead (see `Server.post_to`),
    also not a broadcast case, just not yet on the wire.
    """
    if _server is None:
        return False
    return _server.post_to(session, msg, on_parked_flush=on_parked_flush)


def deliver(
    session: Session,
    msg: dict,
    *,
    on_flush: Callable[[bool], None] | None = None,
    owed_until: float | None = None,
) -> Post:
    """See `Server.deliver`: a push owed to a session id, not a connection."""
    if _server is None:
        return Post.FAILED
    return _server.deliver(session, msg, on_flush=on_flush, owed_until=owed_until)


def expire_outbox() -> int:
    """Drop expired outbox pushes, returning how many were dropped."""
    if _server is None:
        return 0
    return _server.expire_outbox()


def register_home(
    session: Session,
    session_id: str | None,
    project_dir: str | None,
    session_kind: str | None,
    inbox_socket: object,
) -> None:
    """Register `session` as its bridge's home connection (see `Server.register_home`)."""
    if _server is not None:
        _server.register_home(
            session, session_id, project_dir, session_kind, inbox_socket
        )


def resolve_home(session: Session) -> Session:
    """The registered connection of `session`'s bridge process, else `session` itself."""
    return session if _server is None else _server.resolve_home(session)


def register_claude_session(
    session: Session,
    session_id: str,
    project_dir: str | None,
    session_kind: str | None = None,
    inbox_socket: str | None = None,
    seat_pid: object = None,
) -> None:
    """Bind a Claude Code session id to a connection (delegates to the server)."""
    if _server is not None:
        _server.register_claude_session(
            session, session_id, project_dir, session_kind, inbox_socket, seat_pid
        )


def rebind_claude_session(
    new_id: str, pid: int, old_id: str | None = None, seat_pid: int | None = None
) -> Rebind:
    """Re-key a live connection under `new_id`.

    For a SessionStart hook after `/clear`, which keeps the MCP connection
    (and the bridge's env-derived id) alive. See `Server.rebind_claude_session`.
    """
    if _server is None:
        raise LookupError("no IPC server in this process")
    return _server.rebind_claude_session(new_id, pid, old_id, seat_pid)


def park_pushes(session_id: str, timeout_s: float = 300) -> bool:
    """Hold channel pushes bound for the connection registered under `session_id`.

    See `Session.park`. Keyed on the connection rather than the id itself,
    since a push is addressed to the `Session` object;
    `rebind_claude_session` releases it, or call `unpark_pushes` directly
    if the handoff gets called off. False if no connected session currently
    carries that id.

    The 300s default clears the recap-to-`/clear` gaps a supervised clear
    takes (~200-230s); pass a larger `timeout_s` for a slower handoff.
    """
    session = find_claude_session(session_id)
    if session is None:
        return False
    session.park(timeout_s)
    return True


def unpark_pushes(session_id: str) -> bool:
    """Release a park early for the connection registered under `session_id`.

    Without a rebind, for a handoff that gets called off: the same conversation
    continues and should get its held pushes at once rather than wait out the
    park's timeout. False if no connected session currently carries that id;
    a no-op (still True) if nothing is parked.
    """
    session = find_claude_session(session_id)
    if session is None:
        return False
    session.unpark()
    return True


def find_claude_session(session_id: str) -> Session | None:
    """Return the live Session registered under `session_id`, or None."""
    if _server is None:
        return None
    return _server.find_claude_session(session_id)


def find_request_task(peer_pid: int, request_id: object) -> tuple[Session, str] | None:
    """Return the connection and task of `peer_pid`'s in-flight request `request_id`, or None."""
    if _server is None:
        return None
    return _server.find_request_task(peer_pid, request_id)


def list_claude_sessions() -> list[tuple[str | None, str | None, str | None]]:
    """All connected non-peer sessions as (session_id, project_dir, kind) tuples."""
    if _server is None:
        return []
    return _server.list_claude_sessions()


def list_claude_connections() -> list[tuple[int | None, str | None, str | None]]:
    """All connected non-peer sessions as (claude_pid, session_id, kind) tuples.

    `claude_pid` is the `claude` process above the connection's bridge (the
    bridge's claimed `SUPERVISE_SEAT_PID` where the tree shows none), None
    when none is found or the connection never registered an id. Lets a
    supervisor map a seat's pid to the id its connection currently carries.
    """
    if _server is None:
        return []
    return _server.list_claude_connections()
