"""Slim loader: the stdio MCP front of a repld kernel, at protocol revision 2026-07-28.

Claude Code spawns one per session. It answers `server/discover` and the list
methods from the kernel when one is up, else from the last kernel's
`kernel.cache`, else from static data, so a session that calls no repld tool
starts no kernel. The first request that needs live state (a `tools/call`, a
gist or browser `resources/read`) starts one.

There is no `initialize` and no state carried between requests. Each client
message is served on a thread of its own, and each kernel request rides a
connection of its own, since the kernel answers one request at a time per
connection (RUNLOG, break 8). One more connection is held for the session's
registration (`sessions/register`): the kernel sends its pushes to the inbox
socket named there and its `list_changed` notifications down that connection.

`exec` is answered inline when the cell ends inside its wait, and as an MCP
task past it, for a client that declares the tasks extension. The task id is
the kernel's own, so any bridge process can answer `tasks/get` for it (RUNLOG,
Session 1, rows 2a, 2b and 2e). A client with no tasks capability has its call
held open until the cell ends.

Two rules that fall out of running arbitrary user code:

  - A request is written to a kernel once. A kernel that dies under it is
    answered `-31001`, never retried: the cell may already have run.
  - stdout carries nothing but MCP messages. All diagnostics go to stderr.
"""

import base64
import contextlib
import itertools
import json
import os
import shutil
import signal
import socket
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from . import bridge_tools, cli_args, core_schemas, ipc, paths, spawn, state
from .core_schemas import (
    META,
    TASKS_EXTENSION,
    VERSION,
    check_arguments,
)
from .core_schemas import error as _error
from .core_schemas import notification as _notification
from .core_schemas import response as _response

# 5 s spawn window, polled at 100 ms: long enough for a cold kernel with gists
# to bind its socket, short enough that a broken spawn fails a tool call
# instead of hanging the client.
WAIT_STEPS = 50
WAIT_STEP_SECONDS = 0.1
# Poll ticks between respawn attempts while a restart waits for the old kernel
# to drop its flock: on systemd each attempt costs two subprocesses.
_RESPAWN_EVERY = 5

# Outside JSON-RPC's reserved -32768..-32000 range, per the MCP spec's guidance
# for implementation-defined codes.
KERNEL_GONE = -31001
UNSUPPORTED_VERSION = -32022

POLL_INTERVAL_MS = 1000
# How often a forwarded call still unanswered tells the client it is alive.
# Claude Code aborts a call that sent no response or progress for its idle
# window, 30 s at the shortest setting (RUNLOG, break 25).
PROGRESS_EVERY_S = 10.0
# The longest a tasks-capable call waits inline. Claude Code moves a call
# still unanswered after 120 s to a background call of its own, which does not
# survive the session where an MCP task does (RUNLOG, break 26).
INLINE_MAX_S = 110.0
# How long `get_task` can still report on a finished task (`tasks._EVICT_AGE`).
TASK_TTL_MS = 3_600_000
# The freshness hint on skill answers: nothing announces an edited gist's new
# skill, so a host re-asks within a minute.
SKILLS_CACHE = {"ttlMs": 60_000, "cacheScope": "public"}

# Docs whose reader is about to use tools the static list omits: reading one
# starts the kernel, whose `list_changed` then delivers them.
_SPAWNING_DOCS = frozenset(
    {
        "repld://docs/browser",
        "repld://help/browser",
        "skill://browser/guide.md",
        "skill://browser/methods.md",
        "skill://browser/internals.md",
    }
)

_BRIDGE_USAGE = (
    "repld bridge -- stdio MCP server (spawned by Claude Code, not run by hand)\n"
    "\n"
    "  repld bridge [--socket PATH] [--user-gists none|NAME,NAME]\n"
    "  repld bridge --ephemeral [--user-gists none|NAME,NAME]\n"
    "\n"
    "  --user-gists limits which ~/.repld/gists gists this session is told about\n"
    "  (skills, instructions, MCP tools): none of them, or the ones named. The\n"
    "  kernel still imports any of them. Without it, all are shown.\n"
    "\n"
    "  --ephemeral spawns a private, single-use kernel for this bridge alone,\n"
    "  eagerly rather than on first tool call, and kills it when stdin closes\n"
    "  instead of leaving it running. Mutually exclusive with --socket: its\n"
    "  whole point is a path nothing else could already be attached to.\n"
    "\n"
    "  Register with: claude mcp add repld -- repld bridge\n"
)


def run_bridge(argv: list[str]) -> int:
    """Parse `--ephemeral` / `--socket` / `--user-gists` and serve stdin until it closes."""
    if cli_args.wants_help(argv):
        print(_BRIDGE_USAGE)
        return 0
    argv = list(argv)
    try:
        user_gists = _parse_user_gists(cli_args.take_value(argv, "--user-gists"))
    except ValueError as e:
        print(f"repld bridge: {e}\n", file=sys.stderr)
        print(_BRIDGE_USAGE, file=sys.stderr)
        return 2
    if "--ephemeral" in argv:
        rest = [a for a in argv if a != "--ephemeral"]
        # `--socket` is left in `rest` on purpose: `check_args` refuses it as an
        # unknown flag, which is the mutual exclusion.
        bad = cli_args.check_args("repld bridge", rest, _BRIDGE_USAGE, positionals=0)
        if bad is not None:
            return bad
        # Inherited by the kernel this bridge spawns; `kernel._watch_owner`
        # stops it when this process is gone.
        os.environ["REPLD_OWNER_PID"] = str(os.getpid())
        path = _ephemeral_socket_path()
        return Bridge(path, ephemeral=True, user_gists=user_gists).run()
    socket_path, rest = paths.resolve_socket_path(argv)
    bad = cli_args.check_args("repld bridge", rest, _BRIDGE_USAGE, positionals=0)
    if bad is not None:
        return bad
    return Bridge(socket_path, user_gists=user_gists).run()


def _parse_user_gists(value: str | None) -> frozenset[str] | None:
    """The `--user-gists` value as the user-scope gists a session is shown: None for all of them."""
    if value is None:
        return None
    if value == "none":
        return frozenset()
    return frozenset(name.strip() for name in value.split(",") if name.strip())


class Bridge:
    """One Claude Code session's MCP server: stdio to the client, the kernel socket behind it."""

    def __init__(
        self,
        socket_path: Path,
        *,
        ephemeral: bool = False,
        user_gists: frozenset[str] | None = None,
    ) -> None:
        """Bind to the kernel socket path; `run` does all the I/O."""
        self.socket_path = socket_path
        self._user_gists = user_gists
        self.lock_path = paths.lock_for(socket_path)
        self._ephemeral = ephemeral
        self._kernel_pid: int | None = None
        self._kernel_born: str | None = None
        # A promise by whoever launched this process that the client's scripts
        # read `exec` results; nothing a request carries says so.
        self._code_mode = os.environ.get("REPLD_CODE_MODE") == "1"
        # The identity `sessions/register` carries, read from the environment
        # Claude Code sets and from nothing else: a value in the server entry
        # would make a resumed session refuse its tasks (RUNLOG, break 4).
        self._identity = {
            "session_id": os.environ.get("CLAUDE_CODE_SESSION_ID"),
            "project_dir": os.environ.get("CLAUDE_PROJECT_DIR"),
            "kind": "bg" if os.environ.get("CLAUDE_JOB_DIR") else None,
            "inbox_socket": os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET"),
            "code_mode": self._code_mode,
        }
        self._home: socket.socket | None = None
        self._home_pid: int | None = None
        # Kernel pids that refused `sessions/register`: started by an older repld.
        self._unregistrable: set[int | None] = set()
        self._home_lock = threading.Lock()
        self._spawn_lock = threading.Lock()
        self._stdout_lock = threading.Lock()
        self._state_lock = threading.Lock()
        # Client request id -> its `tools/call` in flight, for `notifications/cancelled`.
        self._calls: dict[object, _Call] = {}
        # The open `subscriptions/listen`: its request id and the kinds granted.
        self._subscription: tuple[object, dict] | None = None
        # The kernel pid the client's lists came from; 0 once they came from
        # the cache or static data. None until a list was served.
        self._listed_pid: int | None = None
        self._request_ids = itertools.count(1)
        self._cache: dict | None = None
        self._cache_loaded = False

    # -- public surface --------------------------------------------------------

    def run(self) -> int:
        """Serve client messages from stdin until it closes; always returns 0.

        Stdin EOF ends this process and nothing else: cells keep running in
        the kernel (RUNLOG, break 1). `--ephemeral` is the exception on both
        ends, a kernel started before the first message and killed after the last.
        """
        if self._ephemeral:
            started = self._connect(spawn=True)
            if started is not None:
                _close(started)
        workers: list[threading.Thread] = []
        try:
            for line in sys.stdin:
                msg = self._parse_line(line) if line.strip() else None
                if msg is None:
                    continue
                worker = threading.Thread(
                    target=self._handle_message,
                    args=(msg,),
                    daemon=True,
                    name="repld-bridge-request",
                )
                worker.start()
                workers = [w for w in workers if w.is_alive()]
                workers.append(worker)
        except BrokenPipeError, OSError, ValueError:
            pass
        # A client that closes stdin right after its last request is still owed the reply.
        deadline = time.monotonic() + 10.0
        for worker in workers:
            worker.join(max(0.0, deadline - time.monotonic()))
        with self._home_lock:
            home, self._home = self._home, None
        if home is not None:
            _close(home)
        if self._ephemeral:
            _teardown_ephemeral(self.socket_path, self._kernel_pid, self._kernel_born)
        return 0

    def restart_kernel(self) -> tuple[int | None, int | None]:
        """Stop this project's kernel and bring a fresh one up; `(old_pid, new_pid)`.

        `new_pid` is None if the replacement never became reachable. The wait
        between SIGTERM and the spawn is a budget, not a guarantee: the dying
        kernel holds the project flock until its drain ends, so the reconnect
        refuses that one process by pid and start time instead of trusting the wait.
        """
        lock = state.read_lock(self.lock_path)
        old_pid = lock.get("pid") if isinstance(lock, dict) else None
        old_born = state.read_proc_start(old_pid) if isinstance(old_pid, int) else None
        if isinstance(old_pid, int) and state.is_same_process(old_pid, old_born):
            with contextlib.suppress(OSError):
                os.kill(old_pid, signal.SIGTERM)
            for _ in range(WAIT_STEPS):
                if not state.is_same_process(old_pid, old_born):
                    break
                time.sleep(WAIT_STEP_SECONDS)
        sock = self._connect(spawn=True, exclude_pid=old_pid, exclude_born=old_born)
        if sock is None:
            return old_pid, None
        _close(sock)
        return old_pid, self._kernel_pid

    # -- client messages -------------------------------------------------------

    def _parse_line(self, line: str) -> dict | None:
        """One client line as a message to serve; None once it was refused here.

        Runs on the stdin reader, so an `exec` call is known to
        `notifications/cancelled` before the line after it is read.
        """
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            self._refuse(None, -32700, "parse error")
            return None
        if not isinstance(msg, dict):
            self._refuse(None, -32600, "invalid request: not a JSON object")
            return None
        if "method" not in msg:
            self._refuse(msg.get("id"), -32600, "invalid request: no method")
            return None
        params = msg.get("params")
        msg["params"] = params if isinstance(params, dict) else {}
        if msg["method"] == "tools/call" and msg["params"].get("name") == "exec":
            with self._state_lock:
                self._calls[msg.get("id")] = _Call()
        return msg

    def _handle_message(self, msg: dict) -> None:
        """Answer one client message, turning a bug of our own into `-32603` instead of silence."""
        rid, params = msg.get("id"), msg["params"]
        if rid is None:
            if msg["method"] == "notifications/cancelled":
                self._handle_cancelled(params)
            return
        try:
            result = self._answer(msg["method"], rid, params)
        except _RpcError as exc:
            self._to_client(_error(rid, exc.code, exc.message, exc.data))
            return
        except _KernelGone as exc:
            self._to_client(_error(rid, KERNEL_GONE, str(exc)))
            return
        except Exception as exc:
            _err(f"internal error handling {msg['method']}: {exc!r}")
            self._to_client(_error(rid, -32603, f"repld bridge internal error: {exc}"))
            return
        if result is not None:
            self._to_client(_response(rid, result))

    def _refuse(self, rid: object, code: int, message: str) -> None:
        """Answer a client line that is not a valid request with a JSON-RPC error."""
        _err(f"refusing client line: {message}")
        self._to_client(_error(rid, code, message))

    def _answer(self, method: str, rid: object, params: dict) -> dict | None:
        """The result for one request, or None when nothing (more) is owed on its id."""
        meta = params.get("_meta")
        meta = meta if isinstance(meta, dict) else {}
        if method == "initialize" or meta.get(META + "protocolVersion") != VERSION:
            raise _RpcError(
                UNSUPPORTED_VERSION,
                "Unsupported protocol version",
                {"supported": [VERSION]},
            )
        if method == "server/discover":
            return self._discover()
        if method in ("tools/list", "resources/list", "resources/templates/list"):
            return self._list(method)
        if method in ("skills/list", "skills/get"):
            return self._skills(method, params)
        if method == "resources/read":
            return self._read_resource(params)
        if method == "subscriptions/listen":
            self._listen(rid, params)
            return None
        if method == "tools/call":
            return self._tools_call(rid, params)
        if method == "tasks/get":
            return self._tasks_get(params)
        if method == "tasks/update":
            self._answer_gates(params.get("inputResponses"))
            return self._complete({})
        if method == "tasks/cancel":
            with contextlib.suppress(_KernelGone):
                self._kernel("tasks/cancel", {"task_id": params.get("taskId")})
            # Any id is acknowledged: the client sends it twice (RUNLOG, Session 1, row 8).
            return self._complete({})
        raise _RpcError(-32601, f"method not found: {method}")

    def _handle_cancelled(self, params: dict) -> None:
        """Stop the kernel work behind a request the client abandoned (RUNLOG, Session 1, row 7b).

        A call still inside the kernel's wait is cancelled by its kernel
        request id, on a connection of its own since the request's is parked
        in that wait; one held open past it by its task id. The request's own
        socket is then closed and nothing is written on its id.
        """
        request_id = params.get("requestId")
        with self._state_lock:
            if self._subscription is not None and self._subscription[0] == request_id:
                self._subscription = None
            call = self._calls.get(request_id)
            if call is None:
                return
            call.cancelled = True
            call.quiet.set()
            task_id, kernel_rid = call.task_id, call.kernel_rid
        with contextlib.suppress(_KernelGone, _RpcError):
            if task_id is not None:
                self._kernel("tasks/cancel", {"task_id": task_id})
            elif kernel_rid is not None and not self._cancel_request(call, kernel_rid):
                # The kernel will still answer: `_exec` cancels by the task id it names.
                return
        sock = call.sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def _cancel_request(self, call: _Call, kernel_rid: str) -> bool:
        """Whether the kernel cancelled the `exec` behind `kernel_rid`, asked for up to a second.

        A cancel can arrive before the kernel has filed the request it names
        (RUNLOG, break 17), so a miss is asked again until the call ends.
        """
        for _ in range(20):
            found = self._kernel("requests/cancel", {"request_id": kernel_rid})
            if found["cancelled"]:
                return True
            if call.task_id is not None or call.done.is_set():
                return False
            time.sleep(0.05)
        return False

    # -- discovery -------------------------------------------------------------

    def _discover(self) -> dict:
        """`server/discover`: the one version, the capabilities and the instructions."""
        from . import __version__

        hidden = self._hidden()
        try:
            found = self._kernel("discover", {"hidden": hidden})
            self._note_listed(self._kernel_pid or 0)
        except _KernelGone, _RpcError:
            # An `_RpcError` is a kernel from before the upgrade, which has no
            # `discover`; `_ensure_home` has said so on stderr.
            cache = self._load_cache()
            self._note_listed(0)
            found = {"version": __version__, "instructions": _static_instructions()}
            if cache:
                found = {
                    "version": cache["version"],
                    "instructions": _render_cached_instructions(cache, hidden),
                }
        return self._complete(
            {
                "supportedVersions": [VERSION],
                "capabilities": core_schemas.SERVER_CAPABILITIES,
                "instructions": found["instructions"],
            },
            version=found["version"],
        )

    def _list(self, method: str) -> dict:
        """A list method from the kernel when one is up, else the cache, else static data."""
        hidden = self._hidden()
        try:
            listed = self._kernel(method, {"hidden": hidden})
            self._note_listed(self._kernel_pid or 0)
            return self._complete(listed)
        except _KernelGone:
            pass
        self._note_listed(0)
        cache = self._load_cache()
        if method == "tools/list":
            tools = core_schemas.CORE_TOOLS + bridge_tools.SCHEMAS
            if cache:
                tools = core_schemas.drop_hidden_tools(
                    cache["tools"], cache["tool_gists"], hidden
                )
            if self._code_mode:
                tools = core_schemas.strip_output_schemas(tools)
            return self._complete({"tools": tools})
        if method == "resources/list":
            resources = (
                cache["resources"]
                if cache
                else core_schemas.wire(core_schemas.STATIC_RESOURCES)
            )
            resources = core_schemas.drop_hidden_resources(resources, hidden)
            return self._complete({"resources": resources})
        return self._complete({"resourceTemplates": core_schemas.RESOURCE_TEMPLATES})

    def _hidden(self) -> list[str]:
        """The user-scope gists `--user-gists` keeps from this session, by name."""
        if self._user_gists is None:
            return []
        from . import gists

        shown = gists.user_scope_gists(paths.gist_dirs())
        return sorted(shown - self._user_gists)

    def _skills(self, method: str, params: dict) -> dict:
        """`skills/list` or `skills/get`, answered from the gist files on disk with no kernel."""
        from . import skills

        found = _load_skills(self._user_gists)
        if method == "skills/list":
            return self._complete(
                {"skills": skills.list_entries(found), **SKILLS_CACHE}
            )
        uri = str(params.get("uri"))
        entry = skills.get_entry(found, uri)
        if entry is None:
            raise _RpcError(-32602, f"no skill at {uri}", {"uri": uri})
        return self._complete({"skill": entry, **SKILLS_CACHE})

    def _read_resource(self, params: dict) -> dict:
        """`resources/read`: a skill file or static doc with no kernel, anything else from a kernel, started if need be."""
        uri = params.get("uri")
        if isinstance(uri, str) and uri.startswith("skill://"):
            return self._read_skill(uri)
        try:
            return self._complete(self._kernel("resources/read", {"uri": uri}))
        except _KernelGone:
            pass
        text = None if uri in _SPAWNING_DOCS else _static_docs().get(str(uri))
        if text is None:
            found = self._kernel("resources/read", {"uri": uri}, spawn=True)
            return self._complete(found)
        mime = {r["uri"]: r["mimeType"] for r in core_schemas.STATIC_RESOURCES}
        contents = [{"uri": uri, "mimeType": mime.get(uri, "text/plain"), "text": text}]
        return self._complete({"contents": contents})

    def _read_skill(self, uri: str) -> dict:
        """One skill file's content, read from disk; a browser doc's read also starts the kernel."""
        from . import skills

        content = skills.read(_load_skills(self._user_gists), uri)
        if content is None:
            raise _RpcError(-32602, f"no skill file at {uri}", {"uri": uri})
        if uri in _SPAWNING_DOCS:
            sock = self._connect(spawn=True)
            if sock is not None:
                _close(sock)
        return self._complete({"contents": [content], **SKILLS_CACHE})

    def _listen(self, rid: object, params: dict) -> None:
        """Open the session's subscription: acknowledge the kinds granted and keep it."""
        wanted = params.get("notifications")
        wanted = wanted if isinstance(wanted, dict) else {}
        kinds = ("toolsListChanged", "resourcesListChanged")
        granted = {k: True for k in kinds if wanted.get(k)}
        with self._state_lock:
            self._subscription = (rid, granted)
        self._to_client(
            _notification(
                "notifications/subscriptions/acknowledged",
                {"_meta": {META + "subscriptionId": rid}, "notifications": granted},
            )
        )

    def _note_listed(self, pid: int) -> None:
        """Record which kernel the client's lists came from, the first time one is served."""
        with self._state_lock:
            if self._listed_pid is None:
                self._listed_pid = pid

    def _push_list_changed(self, kind: str) -> None:
        """Relay one `list_changed` onto the open subscription, when it was granted."""
        with self._state_lock:
            subscription = self._subscription
        granted = {
            "toolsListChanged": "notifications/tools/list_changed",
            "resourcesListChanged": "notifications/resources/list_changed",
        }
        if subscription is None or not subscription[1].get(kind):
            return
        meta = {"_meta": {META + "subscriptionId": subscription[0]}}
        self._to_client(_notification(granted[kind], meta))

    def _load_cache(self) -> dict | None:
        """The last kernel's instructions, tools and resources, if this repld version wrote them.

        Read once: a kernel that comes up later supersedes it through `list_changed`.
        """
        from . import __version__

        if self._cache_loaded:
            return self._cache
        self._cache_loaded = True
        try:
            data = json.loads(paths.cache_for(self.socket_path).read_text())
        except OSError, json.JSONDecodeError:
            return None
        # A cache without the parts is from a kernel that predates `--user-gists`.
        if (
            isinstance(data, dict)
            and data.get("version") == __version__
            and "instruction_parts" in data
        ):
            self._cache = data
        return self._cache

    # -- tools -----------------------------------------------------------------

    def _tools_call(self, rid: object, params: dict) -> dict | None:
        """A `tools/call`: a bridge tool here, `exec` inline or as a task, the rest inline from the kernel."""
        name = params.get("name")
        if name in bridge_tools.BRIDGE_TOOLS:
            return self._bridge_tool(str(name), params.get("arguments") or {})
        if name != "exec":
            forwarded = {"name": name, "arguments": params.get("arguments") or {}}
            answered = threading.Event()
            self._start_progress(params, answered)
            try:
                return self._complete(self._kernel("tools/call", forwarded, spawn=True))
            finally:
                answered.set()
        with self._state_lock:
            call = self._calls[rid]
        self._start_progress(params, call.quiet)
        try:
            result = self._exec(params, call)
        except _KernelGone:
            if not call.cancelled:
                raise
            result = None
        finally:
            call.done.set()
            call.quiet.set()
            with self._state_lock:
                del self._calls[rid]
        # A cancelled request is owed no response, finished or not.
        return None if call.cancelled else result

    def _start_progress(self, params: dict, quiet: threading.Event) -> None:
        """Send `notifications/progress` on the request's token until `quiet` is set.

        A forwarded call is silent for as long as the kernel works on it (a
        held `exec`, a gist tool waiting on the bootstrap), and the client
        aborts a silent call past its idle window, leaving the work running
        (RUNLOG, break 25). `quiet` is checked under the stdout lock, so
        nothing is written once the call was answered or cancelled.
        """
        token = (params.get("_meta") or {}).get("progressToken")
        if token is None:
            return

        def tick() -> None:
            for count in itertools.count(1):
                if quiet.wait(PROGRESS_EVERY_S):
                    return
                progress = {"progressToken": token, "progress": count}
                with self._stdout_lock:
                    if quiet.is_set():
                        return
                    self._write(_notification("notifications/progress", progress))

        threading.Thread(target=tick, daemon=True, name="repld-bridge-progress").start()

    def _bridge_tool(self, name: str, args: dict) -> dict:
        """Run a tool this process serves itself, before any kernel is looked for."""
        entry = bridge_tools.BRIDGE_TOOLS[name]
        problem = check_arguments(entry["schema"], args)
        if problem:
            return self._complete(_build_text(problem, is_error=True))
        try:
            return self._complete(entry["handler"](self, args))
        except Exception as exc:  # a bridge tool must never take the session down
            _err(f"{name} failed: {type(exc).__name__}: {exc}")
            text = f"{type(exc).__name__}: {exc}"
            return self._complete(_build_text(text, is_error=True))

    def _exec(self, params: dict, call: _Call) -> dict:
        """Run a cell: its result inline inside the wait, else a task, else a held call.

        Decided per request from the capabilities it declares. `timeout` is
        the caller's inline wait and nothing else: a client with no tasks
        capability is held until the cell ends whatever it said, a gate ends
        the wait at once, and a tasks-capable call waits `INLINE_MAX_S` at most.
        """
        if "requestState" in params:
            return self._resume_exec(params, call)
        forwarded = {"name": "exec", "arguments": params.get("arguments") or {}}
        if _has_tasks(params):
            forwarded["arguments"] = _clamp_timeout(forwarded["arguments"])
        result = self._kernel("tools/call", forwarded, spawn=True, call=call)
        meta = result.get("_meta") or {}
        if meta.get("done") is not False:
            # Finished, or refused on its arguments before any cell ran.
            return self._complete(result)
        with self._state_lock:
            call.task_id = meta["task_id"]
            cancelled = call.cancelled
        if cancelled:
            # The cancel found no request to stop: it came before the kernel filed this one.
            self._kernel("tasks/cancel", {"task_id": call.task_id})
            raise _KernelGone("cancelled")
        if _has_tasks(params):
            return self._build_task_result(meta)
        return self._hold(params, call, meta.get("gate_id"))

    def _build_task_result(self, meta: dict) -> dict:
        """The `resultType: task` answer for a cell that outran its wait."""
        task = _build_task(meta["task_id"], "working", meta.get("started_at"))
        return {"resultType": "task", **task, "_meta": self._build_meta(meta)}

    def _hold(self, params: dict, call: _Call, gate_id: str | None) -> dict:
        """Keep a call with no tasks capability open until its cell ends or asks a human.

        `claude -p` declares no tasks (RUNLOG, Session 1, row 7). A gate comes
        back as `input_required` on the call itself when the client declares
        elicitation, else as text naming the gate and the command that answers it.
        """
        assert call.task_id is not None
        while gate_id is None:
            wait = {"task_id": call.task_id, "until_gate": True}
            snap = self._kernel("tasks/wait", wait, call=call)
            if snap["done"]:
                return self._complete(_build_cell_result(snap, self._code_mode))
            gate_id = snap.get("gate_id")
        gate = self._find_gate(gate_id)
        if gate is None:
            # Answered elsewhere between the wait ending and this look.
            return self._hold(params, call, None)
        if "elicitation" not in _client_caps(params):
            return self._complete(_build_text(_format_gate_text(call.task_id, gate)))
        state_blob = {"task_id": call.task_id, "gate": gate}
        return {
            "resultType": "input_required",
            "_meta": self._build_meta({}),
            "inputRequests": {gate_id: _build_gate_request(gate)},
            "requestState": _encode_state(state_blob),
        }

    def _resume_exec(self, params: dict, call: _Call) -> dict:
        """The retry of a call answered `input_required`: apply the reply, then hold again.

        Accept and decline go to the kernel. Cancel, which `claude -p` sends
        at once having asked nobody (RUNLOG, Session 1, row 9e), ends the call
        with the text that names the gate, leaving it open.
        """
        held = _decode_state(params["requestState"])
        task_id, gate = held["task_id"], held["gate"]
        call.task_id = task_id
        responses = params.get("inputResponses")
        reply = (responses if isinstance(responses, dict) else {}).get(gate["gate_id"])
        action = reply.get("action") if isinstance(reply, dict) else None
        if action not in ("accept", "decline"):
            return self._complete(_build_text(_format_gate_text(task_id, gate)))
        self._answer_gates({gate["gate_id"]: reply})
        return self._hold(params, call, None)

    # -- tasks -----------------------------------------------------------------

    def _tasks_get(self, params: dict) -> dict:
        """A kernel task as an MCP Task; never a JSON-RPC error and never a spawn.

        A kernel that is gone or no longer holds the id is a `failed` task
        saying which: the client polls a JSON-RPC error without end and shows
        the model nothing (RUNLOG, breaks 2 and 3).
        """
        task_id = str(params.get("taskId"))
        get = {"name": "get_task", "arguments": {"task_id": task_id}}
        try:
            # `_meta`, not `structuredContent`: a Code Mode session's answer has
            # none (RUNLOG, Session 2b, the Code Mode row's probe fault).
            snap = self._kernel("tools/call", get).get("_meta")
        except _KernelGone:
            return self._build_failed(
                task_id,
                "the repld kernel that ran this task is gone, and the task with it",
            )
        if snap is None:
            return self._build_failed(
                task_id,
                "the repld kernel no longer holds this task: it restarted since, "
                "or the result aged out",
            )
        started = snap["started_at"]
        if not snap["done"]:
            gates = [g for g in self._list_gates() if g["task_id"] == task_id]
            if not gates:
                return self._complete(_build_task(task_id, "working", started))
            task = _build_task(
                task_id, "input_required", started, "waiting on a human gate"
            )
            requests = {g["gate_id"]: _build_gate_request(g) for g in gates}
            return self._complete({**task, "inputRequests": requests})
        if snap["exception"] == "CancelledError":
            task = _build_task(task_id, "cancelled", started, "cancelled")
            return self._complete(task)
        task = _build_task(task_id, "completed", started)
        return self._complete(
            {**task, "result": _build_cell_result(snap, self._code_mode)}
        )

    def _build_failed(self, task_id: str, message: str) -> dict:
        """The `failed` Task for an id no kernel can report on."""
        task = _build_task(task_id, "failed", None, message)
        return self._complete({**task, "error": {"code": -32603, "message": message}})

    def _list_gates(self) -> list[dict]:
        """The kernel's pending gates."""
        return self._kernel("gates/list", {})["gates"]

    def _find_gate(self, gate_id: str) -> dict | None:
        """The pending gate `gate_id`, or None once it was answered."""
        return next((g for g in self._list_gates() if g["gate_id"] == gate_id), None)

    def _answer_gates(self, responses: object) -> None:
        """Hand each still-open gate's dialog reply to the kernel; cancel answers nothing.

        The kernel's schema is what refuses a bad value, and its refusal is
        raised as this request's error (RUNLOG, Session 2a, wire `form`).
        """
        if not isinstance(responses, dict):
            return
        for gate_id, reply in responses.items():
            action = reply.get("action") if isinstance(reply, dict) else None
            if action not in ("accept", "decline") or not self._find_gate(gate_id):
                # Cancel answers nothing, and a gate another surface answered
                # while the dialog was open has nothing left to answer.
                continue
            answer = {
                "gate_id": gate_id,
                "action": action,
                "content": reply.get("content"),
            }
            self._kernel("gates/resolve", answer)

    # -- kernel side -----------------------------------------------------------

    def _kernel(
        self,
        method: str,
        params: dict,
        *,
        spawn: bool = False,
        call: _Call | None = None,
    ) -> dict:
        """One request to the kernel on a connection of its own; its `result`.

        Raises `_RpcError` for the kernel's `error`, and `_KernelGone` when no
        kernel is up (one is started first when `spawn`), or when it hung up
        before answering.
        """
        sock = self._connect(spawn=spawn)
        if sock is None:
            raise _KernelGone(
                "repld kernel is not running and could not be started; see stderr"
                if spawn
                else "repld kernel is not running"
            )
        rid = f"{os.getpid()}-{next(self._request_ids)}"
        if call is not None:
            with self._state_lock:
                cancelled = call.cancelled
                call.kernel_rid, call.sock = rid, sock
            if cancelled:
                # Cancelled before anything was written: nothing to stop, nothing to send.
                _close(sock)
                raise _KernelGone("cancelled")
        req = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        try:
            sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
            with sock.makefile("r", encoding="utf-8") as rfile:
                for line in rfile:
                    msg = json.loads(line)
                    if msg.get("id") != rid:
                        continue
                    if "error" in msg:
                        err = msg["error"]
                        raise _RpcError(err["code"], err["message"], err.get("data"))
                    return msg["result"]
        except OSError, ValueError:
            pass
        finally:
            _close(sock)
        raise _KernelGone("repld kernel restarted; request was lost")

    def _connect(
        self,
        *,
        spawn: bool,
        exclude_pid: int | None = None,
        exclude_born: str | None = None,
    ) -> socket.socket | None:
        """A new connection to this project's kernel, its home registered; None when none is up.

        With `spawn`, a missing kernel is started and waited for. `exclude_pid`
        and `exclude_born` (from `restart_kernel`) refuse the kernel being
        replaced, which keeps its pid and its bound socket while it drains.
        """
        found = self._connect_once(exclude_pid, exclude_born)
        if found is None and spawn:
            with self._spawn_lock:
                found = self._connect_once(exclude_pid, exclude_born)
                if found is None:
                    found = self._spawn_and_wait(exclude_pid, exclude_born)
        if found is None:
            return None
        sock, pid = found
        if pid != self._kernel_pid or self._kernel_born is None:
            self._kernel_pid = pid
            self._kernel_born = state.read_proc_start(pid) if pid else None
        self._ensure_home(pid)
        return sock

    def _connect_once(
        self, exclude_pid: int | None, exclude_born: str | None
    ) -> tuple[socket.socket, int | None] | None:
        """One connect attempt: the socket and the kernel's pid, or None."""
        found = ipc.connect_to_kernel(self.lock_path)
        if isinstance(found, str):
            return None
        sock, lock = found
        pid = lock.get("pid")
        if (
            exclude_pid is not None
            and pid == exclude_pid
            and state.is_same_process(exclude_pid, exclude_born)
        ):
            _close(sock)
            return None
        return sock, pid if isinstance(pid, int) else None

    def _spawn_and_wait(
        self, exclude_pid: int | None, exclude_born: str | None
    ) -> tuple[socket.socket, int | None] | None:
        """Start a headless kernel and poll for it through the spawn window."""
        outcome = spawn.spawn_headless(self.socket_path)
        if outcome == spawn.STARTED:
            _err("no kernel running for this project, spawned a headless one")
        elif outcome == spawn.INCUMBENT:
            _err("another boot won the race, waiting for its kernel")
        for step in range(WAIT_STEPS):
            time.sleep(WAIT_STEP_SECONDS)
            found = self._connect_once(exclude_pid, exclude_born)
            if found is not None:
                return found
            # The first spawn of a restart loses to the flock the dying kernel still holds.
            if exclude_pid is not None and (step + 1) % _RESPAWN_EVERY == 0:
                spawn.spawn_headless(self.socket_path, quiet=True)
        _err("kernel unreachable after spawn")
        return None

    def _ensure_home(self, pid: int | None) -> None:
        """Hold one registered connection to the kernel `pid`, opening it again when it died or the kernel changed.

        Called before every request reaches a kernel, so the kernel knows the
        session (and its inbox socket) before it runs anything for it. A
        kernel other than the one the client's lists came from is announced
        with both `list_changed`: its tools and resources may differ.
        """
        with self._home_lock:
            if self._home is not None and self._home_pid == pid:
                return
            if self._home is not None:
                # Still open on a kernel that is draining after a restart.
                _close(self._home)
                self._home = None
            if pid in self._unregistrable:
                return
            found = ipc.connect_to_kernel(self.lock_path)
            if isinstance(found, str):
                return
            home = found[0]
            req = {
                "jsonrpc": "2.0",
                "id": "register",
                "method": "sessions/register",
                "params": self._identity,
            }
            try:
                home.sendall((json.dumps(req) + "\n").encode("utf-8"))
                rfile = home.makefile("r", encoding="utf-8")
                reply = json.loads(rfile.readline() or "{}")
            except OSError, ValueError:
                _close(home)
                return
            if "result" not in reply:
                _err(
                    f"kernel pid {pid} predates this repld and cannot register a "
                    "session: no pushes, tasks or gates until `repld restart`"
                )
                self._unregistrable.add(pid)
                _close(home)
                return
            self._home, self._home_pid = home, pid
            threading.Thread(
                target=self._read_home,
                args=(home, rfile),
                daemon=True,
                name="repld-bridge-home",
            ).start()
        with self._state_lock:
            stale = self._listed_pid is not None and self._listed_pid != (pid or 0)
            if stale:
                self._listed_pid = pid or 0
        if stale:
            self._push_list_changed("toolsListChanged")
            self._push_list_changed("resourcesListChanged")

    def _read_home(self, home: socket.socket, rfile) -> None:
        """Relay the kernel's `list_changed` notifications until the home connection ends."""
        relayed = {
            "notifications/tools/list_changed": "toolsListChanged",
            "notifications/resources/list_changed": "resourcesListChanged",
        }
        try:
            for line in rfile:
                kind = relayed.get(json.loads(line).get("method"))
                if kind is not None:
                    self._push_list_changed(kind)
        except OSError, ValueError:
            pass
        with self._home_lock:
            if self._home is home:
                self._home = None
        _close(home)

    # -- output ----------------------------------------------------------------

    def _complete(self, result: dict, *, version: str | None = None) -> dict:
        """`result` as a `resultType: complete` answer; the kernel's own `_meta` keys are kept."""
        return {
            **result,
            "resultType": "complete",
            "_meta": self._build_meta(result.get("_meta") or {}, version),
        }

    def _build_meta(self, meta: dict, version: str | None = None) -> dict:
        """`meta` plus the `serverInfo` every result names."""
        from . import __version__

        info = {"name": "repld", "version": version or __version__}
        return {**meta, META + "serverInfo": info}

    def _to_client(self, msg: dict) -> None:
        """Write one message to the client under the stdout lock."""
        with self._stdout_lock:
            self._write(msg)

    def _write(self, msg: dict) -> None:
        """Write one message to the client; the caller holds the stdout lock."""
        try:
            sys.stdout.write(json.dumps(msg) + "\n")
            sys.stdout.flush()
        except BrokenPipeError, OSError, ValueError:
            pass


class _Call:
    """One client `exec` call in flight, so `notifications/cancelled` can reach it."""

    def __init__(self) -> None:
        """Start with nothing sent to the kernel yet."""
        self.cancelled = False
        self.kernel_rid: str | None = None
        self.task_id: str | None = None
        self.sock: socket.socket | None = None
        self.done = threading.Event()
        # Set once the call was answered or cancelled: no progress after it.
        self.quiet = threading.Event()


class _RpcError(Exception):
    """A JSON-RPC error to send the client as it is."""

    def __init__(self, code: int, message: str, data: dict | None = None) -> None:
        """Carry the error code, message and optional data."""
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class _KernelGone(Exception):
    """No kernel answered: none is up, or it hung up before its reply."""


def _ephemeral_socket_path() -> Path:
    """A private, single-use socket path for `repld bridge --ephemeral`.

    Outside `PROJECTS_DIR`, which is addressed by cwd so that a second bridge
    joins the same kernel. Two `mkdir` calls because `mkdir(parents=True,
    mode=...)` applies the mode to the leaf only.
    """
    paths.ensure_runtime_dir()
    root = paths.RUNTIME_DIR / "ephemeral"
    root.mkdir(exist_ok=True, mode=0o700)
    d = root / f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    d.mkdir(mode=0o700)
    return d / "kernel.sock"


def _teardown_ephemeral(sock_path: Path, pid: int | None, born: str | None) -> None:
    """Kill the kernel `--ephemeral` spawned, then remove its directory.

    SIGTERM first, so the shutdown drain gets its budget; SIGKILL if it is
    still there after the spawn window. A reaped kernel's pid can be a
    stranger's, so `born` is checked before each signal.
    """
    if pid is not None and state.is_same_process(pid, born):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        for _ in range(WAIT_STEPS):
            if not state.is_same_process(pid, born):
                break
            time.sleep(WAIT_STEP_SECONDS)
        if state.is_same_process(pid, born):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    shutil.rmtree(sock_path.parent, ignore_errors=True)


def _err(msg: str) -> None:
    """Print a diagnostic to stderr, prefixed with the program name."""
    print(f"repld bridge: {msg}", file=sys.stderr, flush=True)


def _close(sock: socket.socket) -> None:
    """Shut down and close a kernel socket, whatever state it is in."""
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


def _static_instructions() -> str:
    """The instructions for a project no kernel has run in yet."""
    from .help import static_instructions

    return static_instructions()


def _render_cached_instructions(cache: dict, hidden: list[str]) -> str:
    """The cached kernel's instructions, composed again from their parts when gists are hidden."""
    if not hidden:
        return cache["instructions"]
    from .help import render_instructions

    return render_instructions(cache["instruction_parts"], hidden)


def _load_skills(user_gists: frozenset[str] | None) -> dict:
    """The skills this project's gist dirs and links serve, by name, limited to *user_gists* among the user-scope ones.

    A dir a kernel's `repld_init.py` adds (`gists.add_search_dir`) serves none:
    only the kernel knows it, and skills never wait on one.
    """
    from . import gist_links, skills

    try:
        links = gist_links.read_links(paths.local_gists_dir())
    except ValueError:
        links = {}
    linked = {name: Path(p) for name, p in links.items()}
    return skills.build_skills(paths.gist_dirs(), linked, user_gists)


_static_docs_cache: dict[str, str] | None = None


def _static_docs() -> dict[str, str]:
    """The doc resources, constants imported from `help.py` on first read."""
    global _static_docs_cache
    if _static_docs_cache is None:
        from . import help as _help

        _static_docs_cache = {
            uri: _help.resolve_doc(uri)
            for uri in (*core_schemas.DOC_HELP_ATTRS, *core_schemas.DOC_HELP_TOPICS)
        }
    return _static_docs_cache


def _client_caps(params: dict) -> dict:
    """The capabilities this one request declares."""
    caps = (params.get("_meta") or {}).get(META + "clientCapabilities")
    return caps if isinstance(caps, dict) else {}


def _has_tasks(params: dict) -> bool:
    """Whether this request declares the tasks extension."""
    return TASKS_EXTENSION in (_client_caps(params).get("extensions") or {})


def _clamp_timeout(args: object) -> object:
    """`exec` arguments with `timeout` held to `INLINE_MAX_S`; anything malformed is left for the kernel to refuse."""
    if not isinstance(args, dict) or not isinstance(args.get("timeout"), int | float):
        return args
    return {**args, "timeout": min(args["timeout"], INLINE_MAX_S)}


def _build_text(text: str, *, is_error: bool = False) -> dict:
    """A tool result holding one text block."""
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _build_cell_result(snap: dict, code_mode: bool) -> dict:
    """A finished cell's snapshot as the tool result its caller reads, spill pointer included.

    A Code Mode script parses the text, so for it no output is `null` and
    output past the preview is the JSON naming the spill file, the shapes the
    kernel gives an inline result (RUNLOG, Session 2b part 2, Code Mode row 3).
    """
    text = snap["text"].rstrip()
    if code_mode and snap["truncated"] and not snap["exception"]:
        text = core_schemas.format_spill_pointer(snap["spill_path"])
    elif snap["truncated"]:
        marker = f"[full output: {snap['spill_path']}]"
        text = f"{text}\n{marker}" if text else marker
    fallback = "null" if code_mode else "(no output)"
    result = _build_text(text or fallback, is_error=bool(snap["exception"]))
    meta = {"task_id": snap["task_id"], "done": True}
    meta |= {"spilled": snap["spilled"], "spill_path": snap["spill_path"]}
    return {**result, "_meta": meta}


def _build_task(
    task_id: str, status: str, started_at: float | None, message: str = ""
) -> dict:
    """The MCP Task fields for a kernel task id in `status`.

    `createdAt` is the kernel's own start time, so a second bridge process
    answers with the same one (RUNLOG, Session 1, row 2e).
    """
    now = datetime.now(UTC)
    created = datetime.fromtimestamp(started_at, UTC) if started_at else now
    task = {
        "taskId": task_id,
        "status": status,
        "createdAt": created.isoformat(timespec="milliseconds"),
        "lastUpdatedAt": now.isoformat(timespec="milliseconds"),
        "ttlMs": TASK_TTL_MS,
        "pollIntervalMs": POLL_INTERVAL_MS,
    }
    if message:
        task["statusMessage"] = message
    return task


def _build_gate_request(gate: dict) -> dict:
    """A kernel gate as a form-mode `elicitation/create` input request."""
    params = {
        "mode": "form",
        "message": gate["prompt"],
        "requestedSchema": gate["schema"],
    }
    return {"method": "elicitation/create", "params": params}


def _format_gate_text(task_id: str, gate: dict) -> str:
    """What a caller that asked nobody reads: the gate, the command that answers it, where the result is."""
    return (
        f"[task {task_id} waits on a human at gate {gate['gate_id']} "
        f"({gate['kind']}): {gate['prompt']}\n"
        f"Nobody was asked. Answer from the project dir with: "
        f"repld gate answer {gate['gate_id']} <value>\n"
        f'then read the result with get_task("{task_id}")]'
    )


def _encode_state(state_blob: dict) -> str:
    """`requestState` for an `input_required` answer: opaque to the client, JSON to us."""
    return base64.urlsafe_b64encode(json.dumps(state_blob).encode()).decode()


def _decode_state(blob: str) -> dict:
    """The dict `_encode_state` packed."""
    return json.loads(base64.urlsafe_b64decode(blob))
