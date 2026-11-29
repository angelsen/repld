"""Unix-socket IPC server (kernel side).

NDJSON wire protocol: one JSON-RPC object per line, \\n-terminated. A
`bridge.py` process holds one connection it registered (`register_home`),
which is its session, and opens another per request. A CLI or a calling peer
kernel connects and registers nothing.

Each connection gets a reader thread (parses NDJSON, dispatches via handler)
and on-demand writes (held under a per-session lock). `broadcast_channel()`
delivers channel pushes to every registered connection, `post_to()` to one,
and `deliver()` to a session id, kept in the outbox while no connection
carries it.

Scope: this module is the socket layer only. Where state files live is
`paths.py`; how they are written and validated is `state.py`.
"""

import enum
import json
import os
import re
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from .core_schemas import CHANNEL_METHOD, GOODBYE_METHOD
from .core_schemas import error as _error
from .core_schemas import notification as _notification
from .state import read_lock

Handler = Callable[[dict, "Session"], dict | None]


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

_INBOX_TAG = "cross-session-message"
_INBOX_NAME_OK = re.compile(r"[A-Za-z0-9_.-]+")
_INBOX_CLOSE = re.compile(rf"</{_INBOX_TAG}", re.IGNORECASE)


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

    WRITTEN = "written"  # on the wire to the bridge, or to the inbox socket
    FAILED = "failed"    # connection closed, or the inbox write failed
    QUEUED = "queued"    # owed to its claude_session_id; no connection carries it yet


class _Owed(NamedTuple):
    """A channel push waiting in the server outbox for its session id to register."""

    msg: dict
    until: float  # monotonic deadline


# ---------------------------------------------------------------------------
# Session (one connection)
# ---------------------------------------------------------------------------


class Session:
    """One accepted unix-socket connection, with write serialization."""

    def __init__(self, sock: socket.socket) -> None:
        """Wrap an accepted socket with NDJSON read/write handles."""
        self.sock = sock
        self.peer_pid = _resolve_peer_pid(sock)
        self.rfile = sock.makefile("r", encoding="utf-8")
        self.wfile = sock.makefile("w", encoding="utf-8")
        self.write_lock = threading.Lock()
        self._closed = False
        # Set by `Server.register_home`. None for a connection that never
        # registered, or a bridge run outside Claude Code.
        self.claude_session_id: str | None = None
        self.claude_project_dir: str | None = None
        self.claude_session_kind: str | None = None
        self.inbox_socket: str | None = None
        # The order in which connections registered (`Server._register_seq`),
        # so a close hands a taken id back to the newest survivor.
        self.register_seq = 0
        # Set by `Server.register_home`: the one connection a 2026-07-28 bridge
        # holds, which its per-request connections stand behind.
        self.registered = False
        # Whether the bridge registered with `code_mode`: this session's
        # `exec` results are shaped for a script, not a reader.
        self.code_mode = False
        # Set on the first `peer/*` request: a kernel-to-kernel call connection,
        # one per call. It is not a session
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

    def post_channel(self, msg: dict) -> Post:
        """Send a server-initiated notification; `FAILED` for a closed or peer connection, or a failed write.

        Responses to client requests use `write()` directly.
        """
        with self.write_lock:
            if self._closed or self.peer:
                return Post.FAILED
            return Post.WRITTEN if self._emit(msg) else Post.FAILED

    def close(self) -> None:
        """Shut down the socket and release resources under the write lock."""
        with self.write_lock:
            self._close_locked()

    def say_goodbye(self) -> None:
        """Mark the coming EOF as a clean shutdown.

        A calling peer reads it; a bridge ignores it.
        """
        with self.write_lock:
            if not self._closed:
                self._write_msg(_notification(GOODBYE_METHOD, {}))

    # -- private helpers (called under write_lock) --------------------------

    def _write_msg(self, msg: dict) -> bool:
        """Write one NDJSON line + flush; close the session on I/O failure.

        Caller must hold write_lock. Returns whether the write succeeded.
        """
        try:
            self.wfile.write(json.dumps(msg) + "\n")
            self.wfile.flush()
            return True
        except BrokenPipeError, OSError, ValueError:
            self._close_locked()
            return False

    def _emit(self, msg: dict) -> bool:
        """Route a push: a channel message to the session's inbox socket, anything else to the wire.

        A channel message cannot ride an MCP 2026-07-28 connection, so it goes
        to the inbox a registered connection named, for every session kind
        (RUNLOG, Session 1, rows 4, 4b and 5), and is dropped where there is
        none: an unregistered connection, or one with no inbox. Caller holds
        write_lock.
        """
        if msg.get("method") == CHANNEL_METHOD:
            return (
                self.registered
                and self.inbox_socket is not None
                and self._write_inbox(msg)
            )
        return self._write_msg(msg)

    def _write_inbox(self, msg: dict) -> bool:
        """One `type:user` line to the session's inbox socket.

        A failure never closes the session (the bridge connection is fine) but
        reads as `Post.FAILED`. Short timeout: this runs on the kernel loop.
        """
        text = build_inbox_text(msg.get("params") or {})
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

    def _close_locked(self) -> None:
        """Shut down the socket and close its file handles.

        Caller must hold write_lock. Idempotent.
        """
        if self._closed:
            return
        self._closed = True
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


def build_inbox_text(params: dict) -> str:
    """A push as the text of an inbox line: content first, the meta as its last line.

    The frame has no meta of its own, so `kind`/`task_id` and the rest ride in
    a closing `[repld push ...]` line, and the kind names the sender.
    """
    meta = params.get("meta") or {}
    keys = [k for k in ("kind", "task_id") if k in meta]
    keys += [k for k in meta if k not in keys]
    # A value is a JSON string, so a newline or a quote in it cannot break
    # the line or the next key (RUNLOG, break 30).
    pairs = (f"{k}={json.dumps(str(meta[k]), ensure_ascii=False)}" for k in keys)
    tail = " ".join(("[repld push", *pairs)) + "]"
    kind = str(meta.get("kind", ""))
    name = f"repld-{kind}" if _INBOX_NAME_OK.fullmatch(kind) else "repld"
    # The human is shown the first body line alone, so it is never left blank.
    content = str(params.get("content") or "").lstrip("\n")
    body = "\n".join(filter(None, (content, tail)))
    # Claude Code hides its peer warning from the human only for a message in
    # this envelope, and shows the sender and the first body line (RUNLOG,
    # break 29). A closing tag in the body would end the envelope early.
    body = _INBOX_CLOSE.sub(lambda m: "<\\" + m.group()[1:], body)
    return f'<{_INBOX_TAG} from-name="{name}">\n{body}\n</{_INBOX_TAG}>'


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
        self._register_seq = 0
        # claude_session_id -> pushes owed to whichever connection next
        # carries that id, oldest first. Same lock as `_claude_sessions`, so
        # a register and an enqueue cannot miss each other.
        self._outbox: dict[str, list[_Owed]] = {}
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
        """Post a server-initiated notification to every registered connection.

        `exclude`: skip this one session, for a self-reported update whose
        caller already has the result synchronously (its own return value)
        and does not need the broadcast echoed back to itself, without
        downgrading everyone else's copy to a targeted per-session loop.
        """
        with self.sessions_lock:
            targets = [s for s in self.sessions if s.registered]
        for s in targets:
            if s is not exclude:
                s.post_channel(msg)

    def post_to(self, session: Session, msg: dict) -> bool:
        """Post to one session; False if it is gone or the write failed (an inbox that is gone)."""
        return session.post_channel(msg) is Post.WRITTEN

    def deliver(self, session: Session, msg: dict, owed_until: float) -> Post:
        """Post a push owed to `session`'s claude_session_id until `owed_until`, not to the connection.

        Once `session` is gone it goes to the live connection carrying that
        id, else the outbox (`Post.QUEUED`) until one registers (RUNLOG,
        break 16). `owed_until` is a `time.monotonic()` deadline.
        """
        with self.sessions_lock:
            live = session in self.sessions
        if live and not session.closed:
            outcome = session.post_channel(msg)
            if outcome is not Post.FAILED or not session.closed:
                return outcome
        if session.claude_session_id is None:
            return Post.FAILED
        return self._owe(session.claude_session_id, _Owed(msg, owed_until))

    def register_home(
        self,
        session: Session,
        session_id: str | None,
        project_dir: str | None,
        session_kind: str | None,
        inbox_socket: object,
        code_mode: bool = False,
    ) -> None:
        """Make `session` the home of its bridge process, under `session_id` when it has one.

        The latest registration of an id or of a bridge pid wins, and the
        id goes back to the newest earlier holder when that one closes.
        Whatever is owed to `session_id` (a `defer()` completion whose bridge
        had gone) is delivered here.
        """
        with self.sessions_lock:
            session.registered = True
            session.claude_session_id = session_id
            session.claude_project_dir = project_dir
            session.claude_session_kind = session_kind
            session.inbox_socket = _check_inbox_socket(inbox_socket)
            session.code_mode = code_mode
            self._register_seq += 1
            session.register_seq = self._register_seq
            if session_id is not None:
                self._claude_sessions[session_id] = session
            if session.peer_pid is not None:
                self._homes[session.peer_pid] = session
        if session_id is not None:
            self._drain_outbox(session_id, session)

    def resolve_home(self, session: Session) -> Session:
        """The registered connection of `session`'s bridge process, else `session` itself."""
        with self.sessions_lock:
            home = self._homes.get(session.peer_pid) if session.peer_pid else None
        return session if home is None or home.closed else home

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

    def list_claude_sessions(self) -> list[tuple[str | None, str | None, str | None]]:
        """Every registered connection as a (session_id, project_dir, kind) tuple.

        A request's own connection, a CLI and a peer call are not sessions.
        """
        with self.sessions_lock:
            targets = [s for s in self.sessions if s.registered]
        return [
            (s.claude_session_id, s.claude_project_dir, s.claude_session_kind)
            for s in targets
        ]

    def expire_outbox(self) -> int:
        """Drop owed pushes past their deadline; returns how many."""
        now = time.monotonic()
        dropped = 0
        with self.sessions_lock:
            for sid in list(self._outbox):
                keep = [item for item in self._outbox[sid] if item.until > now]
                dropped += len(self._outbox[sid]) - len(keep)
                if keep:
                    self._outbox[sid] = keep
                else:
                    del self._outbox[sid]
        return dropped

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
        """Clean up after a reader thread exits: unregister, hand its id back, close, run the close hooks."""
        with self.sessions_lock:
            self.sessions.discard(session)
            if session.peer_pid and self._homes.get(session.peer_pid) is session:
                del self._homes[session.peer_pid]
            # Only if it is still this session: a later registration of the id wins.
            sid = session.claude_session_id
            heir = None
            if sid is not None and self._claude_sessions.get(sid) is session:
                del self._claude_sessions[sid]
                # A take-over leaves the earlier holder live but unmapped (a
                # resume of the same conversation in another pane); without
                # this its pushes are refused and what is owed to the id waits
                # in the outbox until it expires.
                heir = max(
                    (
                        s
                        for s in self.sessions
                        if s.registered and s.claude_session_id == sid and not s.closed
                    ),
                    key=lambda s: s.register_seq,
                    default=None,
                )
                if heir is not None:
                    self._claude_sessions[sid] = heir
        session.close()
        if heir is not None and sid is not None:
            self._drain_outbox(sid, heir)
        for hook in _close_hooks:
            try:
                hook(session)
            except Exception:
                pass

    def _owe(self, session_id: str, item: _Owed) -> Post:
        """Deliver a push owed to `session_id` to its live connection, else queue it for the next one."""
        if item.until <= time.monotonic():
            return Post.FAILED
        with self.sessions_lock:
            target = self._claude_sessions.get(session_id)
            if target is None or target.closed or target not in self.sessions:
                self._outbox.setdefault(session_id, []).append(item)
                return Post.QUEUED
        outcome = target.post_channel(item.msg)
        if outcome is Post.FAILED and target.closed:
            return self._owe(session_id, item)
        return outcome

    def _drain_outbox(self, session_id: str, session: Session) -> None:
        """Post what is owed to `session_id` to `session`, in order.

        Call after registering it, so a push owed meanwhile goes to it directly
        instead of into an outbox nothing drains.
        """
        with self.sessions_lock:
            owed = self._outbox.pop(session_id, [])
        now = time.monotonic()
        for item in owed:
            if item.until <= now:
                continue
            if session.post_channel(item.msg) is Post.FAILED and session.closed:
                self._owe(session_id, item)


# ---------------------------------------------------------------------------
# Module-level API (delegates to the singleton Server)
# ---------------------------------------------------------------------------

_server: Server | None = None
# Called on the reader thread once a connection is closed; a hook that must
# touch the loop hops there itself.
_close_hooks: list[Callable[[Session], None]] = []


def on_session_closed(hook: Callable[[Session], None]) -> None:
    """Register a callback fired after a connection closes."""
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


def post_to(session: Session, msg: dict) -> bool:
    """Deliver a server-initiated notification to one session only.

    False means the session disconnected or the write failed. Callers drop
    the message, never falling back to a broadcast, which would leak one
    session's output into every other one.
    """
    if _server is None:
        return False
    return _server.post_to(session, msg)


def deliver(session: Session, msg: dict, owed_until: float) -> Post:
    """See `Server.deliver`: a push owed to a session id, not a connection."""
    if _server is None:
        return Post.FAILED
    return _server.deliver(session, msg, owed_until)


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
    code_mode: bool = False,
) -> None:
    """Register `session` as its bridge's home connection (see `Server.register_home`)."""
    if _server is not None:
        _server.register_home(
            session, session_id, project_dir, session_kind, inbox_socket, code_mode
        )


def resolve_home(session: Session) -> Session:
    """The registered connection of `session`'s bridge process, else `session` itself."""
    return session if _server is None else _server.resolve_home(session)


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
