"""repld exec: human-facing CLI for the running kernel.

One-shot:     repld exec 'await browser.watch("*gmail*")'
Interactive:  repld exec

Connects to the kernel via its unix socket (kernel.lock), sends JSON-RPC
tools/call requests, and renders results.  State persists in the kernel
across invocations.
"""

from __future__ import annotations

import ast
import code
import json
import signal
import socket
import sys
import time
from pathlib import Path
from typing import IO, Any

from .cli_args import wants_help
from .core_schemas import PROTOCOL_VERSION
from .ipc import connect_to_kernel
from .paths import resolve_lock_path
from .tasks import spill_marker

HISTORY_DIR = Path.home() / ".repld"
HISTORY_PATH = HISTORY_DIR / "history"

_next_id = 0


def _call(
    rfile: IO[str],
    wfile: IO[str],
    method: str,
    params: dict[str, Any] | None = None,
    json_mode: bool = False,
) -> dict[str, Any] | None:
    """Send a request and wait for the matching response.

    Channel notifications arriving while blocked are rendered to stderr.
    Returns the response dict, or None on disconnect.
    """
    rid = _send(wfile, method, params)
    while True:
        data = _recv(rfile)
        if data is None:
            return None
        if "id" in data and data["id"] == rid:
            return data
        if "method" in data:
            _handle_notification(data, json_mode)


def _send(
    wfile: IO[str],
    method: str,
    params: dict[str, Any] | None = None,
    *,
    notif: bool = False,
) -> int | None:
    """Write a JSON-RPC message and return the request id, None for a notification."""
    global _next_id
    msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if not notif:
        _next_id += 1
        msg["id"] = _next_id
    wfile.write(json.dumps(msg) + "\n")
    wfile.flush()
    return msg.get("id")


def _recv(rfile: IO[str]) -> dict[str, Any] | None:
    """Read one JSON-RPC line, returning the parsed dict or None on EOF."""
    line = rfile.readline()
    if not line:
        return None
    line = line.strip()
    if not line:
        return None
    return json.loads(line)


def _handle_notification(data: dict[str, Any], json_mode: bool) -> None:
    """Render a channel notification to stderr."""
    params = data.get("params", {})
    if json_mode:
        json.dump(params, sys.stderr)
        sys.stderr.write("\n")
    else:
        content = params.get("content", "")
        if content:
            sys.stderr.write(content + "\n")
    sys.stderr.flush()


def _connect(
    lock_path: Path, *, label: str = "repld exec"
) -> tuple[socket.socket, IO[str], IO[str], dict[str, Any]] | None:
    """Open a handshaken MCP session to the running kernel.

    Returns (sock, rfile, wfile, lock_info) or None on failure.  `label`
    names the calling command in error messages; `repld gate` shares this
    function rather than keeping a second handshake copy.
    """
    result = connect_to_kernel(lock_path)
    if isinstance(result, str):
        print(
            f"{label}: {result}\n  start one with `repld`, or open `claude`; "
            "the MCP bridge starts a headless kernel on connect",
            file=sys.stderr,
            flush=True,
        )
        return None
    sock, lock = result

    rfile = sock.makefile("r", encoding="utf-8")
    wfile = sock.makefile("w", encoding="utf-8")

    from . import __version__

    resp = _call(
        rfile,
        wfile,
        "initialize",
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "repld-exec", "version": __version__},
        },
    )
    if resp is None:
        print(f"{label}: kernel disconnected during handshake", file=sys.stderr)
        sock.close()
        return None
    _send(wfile, "notifications/initialized", notif=True)

    return sock, rfile, wfile, lock


def run_exec(argv: list[str]) -> int:
    """Entrypoint for `repld exec`."""
    args = list(argv)

    if wants_help(args):
        print("usage: repld exec [--json] [--socket PATH] [CODE]")
        print()
        print("  CODE given:  one-shot (run, print, exit)")
        print("  no CODE:     interactive REPL")
        print()
        print("  --json         emit JSON to stdout (for scripting)")
        print("  --socket PATH  connect to a kernel at a non-default socket path")
        return 0

    lock_path, args = resolve_lock_path(args)

    json_mode = False
    if "--json" in args:
        json_mode = True
        args.remove("--json")

    # `--` consumed as a code separator
    if args and args[0] == "--":
        args = args[1:]

    code_arg = " ".join(args) if args else None

    conn = _connect(lock_path)
    if conn is None:
        return 1
    sock, rfile, wfile, lock = conn

    try:
        if code_arg is not None:
            return _exec_and_print(rfile, wfile, code_arg, json_mode, lock_path)
        _setup_readline()
        pid = lock.get("pid", "?")
        console = RemoteConsole(rfile, wfile, json_mode, lock_path)
        console.interact(
            banner=f"repld (kernel pid={pid})\nbuiltins: browser, notify, defer, every, ask, confirm, choose, no_display",
            exitmsg="",
        )
        return 0
    except (BrokenPipeError, OSError) as e:
        _err(f"connection lost: {e}")
        return 1
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _exec_and_print(
    rfile: IO[str], wfile: IO[str], src: str, json_mode: bool, lock_path: Path
) -> int:
    """Execute code on the kernel and print the result, returning the exit code.

    A cell past its 30 s wait, or one that asks a human, is waited out to its
    end; a gate is named on stderr with the command that answers it.
    """
    resp = _call(
        rfile,
        wfile,
        "tools/call",
        {
            "name": "exec",
            "arguments": {"code": src, "timeout": 30},
        },
        json_mode=json_mode,
    )
    if resp is None:
        _err("kernel disconnected")
        return 1

    if "error" in resp:
        _err(resp["error"].get("message", "unknown error"))
        return 1

    result = resp.get("result", {})
    meta = result.get("_meta", {})
    is_error = result.get("isError", False)
    text = result["content"][0]["text"] if result.get("content") else ""

    if meta.get("done"):
        if json_mode:
            json.dump(result, sys.stdout)
            sys.stdout.write("\n")
            sys.stdout.flush()
        else:
            if text:
                print(text, file=sys.stderr if is_error else sys.stdout)
        return 1 if is_error else 0

    return _wait_task(rfile, wfile, meta.get("task_id", ""), json_mode, lock_path)


def _err(msg: str) -> None:
    """Print a prefixed diagnostic to stderr."""
    print(f"repld exec: {msg}", file=sys.stderr, flush=True)


def _wait_task(
    rfile: IO[str], wfile: IO[str], task_id: str, json_mode: bool, lock_path: Path
) -> int:
    """Block on `tasks/wait` until the task ends, then print its output.

    Each gate the cell opens on the way is named on stderr with the command
    that answers it: no push reaches a CLI connection, so nothing else would
    say why the cell stands still. Ctrl-C cancels the task over a connection
    of its own, since this one is parked in the wait; a second Ctrl-C exits.
    """
    original_handler = signal.getsignal(signal.SIGINT)
    cancelled = False

    def _cancel_handler(sig: int, frame: Any) -> None:
        nonlocal cancelled
        if cancelled:
            sys.exit(130)
        cancelled = True
        _err("cancelling...")
        _cancel_task(lock_path, task_id)

    signal.signal(signal.SIGINT, _cancel_handler)
    wait = {"task_id": task_id, "until_gate": True}
    named: set[str] = set()
    try:
        while True:
            resp = _call(rfile, wfile, "tasks/wait", wait, json_mode)
            gate_id = ((resp or {}).get("result") or {}).get("gate_id")
            if resp is None or "error" in resp or resp["result"]["done"]:
                break
            if gate_id and gate_id not in named:
                named.add(gate_id)
                _err(
                    "waiting on a human; answer with: "
                    f"repld gate answer {gate_id} <value>"
                )
            # The wait returns at once while a gate stays open.
            time.sleep(0.5)
    finally:
        signal.signal(signal.SIGINT, original_handler)
    if resp is None:
        _err("kernel disconnected while waiting for task")
        return 1
    if "error" in resp:
        # An evicted task_id answers -32602: say the output was never retrieved.
        _err(resp["error"].get("message", "unknown error"))
        return 1
    snap = resp["result"]
    if json_mode:
        json.dump(snap, sys.stdout)
        sys.stdout.write("\n")
        sys.stdout.flush()
        return 1 if snap.get("exception") else 0
    text = snap.get("text", "").rstrip()
    if text:
        print(text)
    if snap.get("truncated"):
        _err(spill_marker(snap.get("spill_path")))
    return 1 if snap.get("exception") else 0


def _cancel_task(lock_path: Path, task_id: str) -> None:
    """Send `tasks/cancel` for `task_id` on a short-lived connection."""
    conn = connect_to_kernel(lock_path)
    if isinstance(conn, str):
        return
    with conn[0] as sock:
        req = {"jsonrpc": "2.0", "id": 1, "method": "tasks/cancel"}
        req["params"] = {"task_id": task_id}
        sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
        sock.makefile("r", encoding="utf-8").readline()


def _setup_readline() -> None:
    """Configure readline with persistent history."""
    try:
        import readline
    except ImportError:
        return
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    try:
        readline.read_history_file(str(HISTORY_PATH))
    except FileNotFoundError:
        pass
    import atexit

    atexit.register(readline.write_history_file, str(HISTORY_PATH))


class RemoteConsole(code.InteractiveConsole):
    """Interactive console that dispatches to the kernel over IPC."""

    def __init__(
        self, rfile: IO[str], wfile: IO[str], json_mode: bool, lock_path: Path
    ) -> None:
        """Wire the console to the kernel's IPC streams with top-level await enabled."""
        super().__init__()
        # The kernel compiles with `PyCF_ALLOW_TOP_LEVEL_AWAIT`;
        # the local compiler must match so completeness checks agree.
        self.compile.compiler.flags |= ast.PyCF_ALLOW_TOP_LEVEL_AWAIT  # type: ignore[attr-defined]
        self.rfile = rfile
        self.wfile = wfile
        self.json_mode = json_mode
        self.lock_path = lock_path

    def runsource(
        self, source: str, filename: str = "<input>", symbol: str = "single"
    ) -> bool:
        """Compile locally and dispatch complete source to the kernel."""
        try:
            compiled = self.compile(source, filename, symbol)
        except OverflowError, SyntaxError, ValueError:
            self.showsyntaxerror(filename)
            return False
        if compiled is None:
            return True  # incomplete: prompt for more

        source = source.rstrip()
        if not source:
            return False

        try:
            _exec_and_print(
                self.rfile, self.wfile, source, self.json_mode, self.lock_path
            )
        except KeyboardInterrupt:
            self.write("\nKeyboardInterrupt\n")
        return False
