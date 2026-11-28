"""Phase 15: headless kernel — slim loader, self-healing, targeted push, event log.

Everything here runs in its own tempdir with no kernel started up front: the
point is that the bridge produces one.
"""

import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from harness import (
    REPO,
    Bridge,
    Kernel,
    assert_eq,
    assert_true,
    content_text,
    fake_claude,
    lock_path_for,
    mcp2_only,
    old_only,
    stop_kernel_at,
)

from phases.core import _phase_3_jsonrpc_edges
from repld import core_schemas, paths, state
from repld.exec_cmd import _call, _connect

CHANNEL = "notifications/claude/channel"


def _handshake(b: Bridge) -> dict:
    return b.handshake(timeout=30)


def _lock(cwd: Path) -> dict:
    return json.loads(lock_path_for(cwd).read_text())


def _wait_lock(cwd: Path, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return _lock(cwd)
        except OSError, json.JSONDecodeError:
            time.sleep(0.1)
    raise AssertionError(f"no kernel lockfile appeared under {lock_path_for(cwd)}")


def _front_cold_start() -> None:
    """The 2026-07-28 front with no kernel: discovery spawns none, a tool call does, a death is a failed task."""
    tmp = Path(tempfile.mkdtemp(prefix="repld-front-"))
    b = Bridge(tmp, mcp2=True)
    try:
        found = b.handshake(timeout=30)["result"]
        assert_true("exec" in found["instructions"], "static instructions served")
        names = [t["name"] for t in b.call("tools/list")["result"]["tools"]]
        assert_true("exec" in names and "repld_restart" in names, "static tools/list")
        b.call("resources/list")
        b.call("resources/read", {"uri": "repld://docs/guide"})
        assert_true(not lock_path_for(tmp).exists(), "discovery started no kernel")
        print(
            "  ✓ front, cold: discover, lists, a doc and a subscription start no kernel"
        )

        b.exec("SENTINEL = 1", call_timeout=40)
        first_pid = _wait_lock(tmp)["pid"]
        b.wait_notification("notifications/tools/list_changed", timeout=10)
        b.exec("notify('over the inbox', kind='front_note')")
        note = b.wait_notification(CHANNEL, kind="front_note", timeout=10)
        assert_eq(note["params"]["content"], "over the inbox", "notify() on the inbox")
        print(
            "  ✓ front, cold: a tool call starts the kernel; list_changed, then a push"
        )

        code = "import asyncio\nawait asyncio.sleep(30)"
        task = b.exec(code, timeout=0.2)["result"]
        held = b.send(
            "tools/call", {"name": "exec", "arguments": {"code": code, "timeout": 25}}
        )
        time.sleep(1.0)
        os.kill(int(first_pid), signal.SIGKILL)
        lost = b.wait_notification("", where=lambda m: m.get("id") == held, timeout=15)
        assert_eq(lost["error"]["code"], -31001, "the request in flight is answered")
        failed = b.wait_task(task["taskId"])
        assert_eq(failed["status"], "failed", "a dead kernel's task reads failed")
        assert_true("gone" in failed["statusMessage"], "saying the kernel is gone")
        healed = b.exec("print('SENTINEL' in dir())", call_timeout=40)
        assert_true("False" in content_text(healed), "the next call starts a fresh one")
        again = b.wait_task(task["taskId"])
        assert_true("no longer holds" in again["statusMessage"], "the old id: failed")
        print(
            "  ✓ front: kernel death is -31001 in flight and a failed task; next call heals"
        )
    finally:
        b.close()
        stop_kernel_at(tmp)
        shutil.rmtree(tmp, ignore_errors=True)


def _autospawn_and_heal(tmp: Path) -> None:
    """Bridge with no kernel defers spawn until real use; killing it heals on the next call."""
    b = Bridge(tmp)
    try:
        _handshake(b)
        assert_true(
            not lock_path_for(tmp).exists(),
            "handshake alone did not spawn a kernel (discovery served lazily)",
        )
        print("  ✓ initialize + notifications/initialized spawned no kernel")

        b.exec("SENTINEL = 1")
        lock = _wait_lock(tmp)
        first_pid = lock["pid"]
        print(f"  ✓ first real tool call spawned a headless kernel (pid {first_pid})")

        # Kill it with a request in flight: the bridge owes the client a reply
        # the dead kernel will never send.
        rid = b.send(
            "tools/call",
            {
                "name": "exec",
                "arguments": {
                    "code": "import asyncio\nawait asyncio.sleep(30)",
                    "timeout": 25,
                },
            },
        )
        time.sleep(1.0)
        os.kill(int(first_pid), signal.SIGKILL)

        deadline = time.monotonic() + 15
        orphan: dict = {}
        while time.monotonic() < deadline:
            msg = b.inbox.get(timeout=max(0.1, deadline - time.monotonic()))
            if msg.get("id") == rid:
                orphan = msg
                break
        assert_true(orphan, "in-flight request got a reply after kernel death")
        assert_eq(orphan["error"]["code"], -31001, "orphaned request error code")
        print("  ✓ in-flight request answered with -31001, not left hanging")

        assert_true(b.proc.poll() is None, "bridge survives kernel death")

        note = b.wait_notification(
            "notifications/claude/channel", kind="kernel_crashed", timeout=10
        )
        assert_eq(
            note["params"]["meta"]["pid"], str(first_pid), "crash push names the pid"
        )
        print("  ✓ a SIGKILLed kernel pushes kernel_crashed to the idle session")

        # Next request heals: fresh kernel, replayed handshake, working tools.
        resp = b.exec("print('healed')", call_timeout=40)
        text = content_text(resp)
        assert_true("healed" in text, f"exec works after respawn (got {text!r})")
        second_pid = _wait_lock(tmp)["pid"]
        assert_true(second_pid != first_pid, "a new kernel pid took over")
        print(f"  ✓ next request healed onto a fresh kernel (pid {second_pid})")

        # State is genuinely new — proves we're talking to a different process.
        resp = b.exec("print('SENTINEL' in dir())")
        assert_true(
            "False" in content_text(resp),
            "respawned kernel has a fresh namespace",
        )

        # Channel push still lands, which only works if the handshake replay
        # marked the new kernel's session initialized.
        b.exec("notify('after respawn')")
        b.wait_notification("notifications/claude/channel", timeout=10)
        print("  ✓ channel push arrives after respawn (handshake replayed)")
    finally:
        b.close()


def _bridge_reattaches_to_successor(tmp: Path) -> None:
    """After its kernel dies, an idle bridge re-registers with the replacement
    kernel on its own, so its connection exists before its session's next call."""
    a = Bridge(
        tmp, env={"CLAUDE_CODE_SESSION_ID": "reattach-a", "CLAUDE_PROJECT_DIR": None}
    )
    c = Bridge(
        tmp, env={"CLAUDE_CODE_SESSION_ID": "reattach-c", "CLAUDE_PROJECT_DIR": None}
    )
    try:
        _handshake(a)
        _handshake(c)
        a.exec("pass", call_timeout=40)
        os.kill(int(_wait_lock(tmp)["pid"]), signal.SIGKILL)
        # `a` stays idle from here; `c`'s call spawns the successor.
        c.exec("pass", call_timeout=40)
        deadline = time.monotonic() + 15
        ids = ""
        while time.monotonic() < deadline:
            out = content_text(
                c.exec("print(sorted(s for s, _, _ in claude_sessions()))")
            )
            ids = out
            if "reattach-a" in out:
                break
            time.sleep(0.5)
        assert_true(
            "reattach-a" in ids, f"idle bridge re-attached on its own (got {ids!r})"
        )
        print("  ✓ an idle bridge re-attaches to the replacement kernel without a call")
    finally:
        a.close()
        c.close()


def _clean_stop_is_not_a_crash(tmp: Path) -> None:
    """A SIGTERMed kernel sends a goodbye, so its bridge stays quiet."""
    b = Bridge(tmp)
    try:
        _handshake(b)
        b.exec("pass", call_timeout=40)
        pid = int(_wait_lock(tmp)["pid"])
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and state.pid_alive(pid):
            time.sleep(0.1)
        try:
            b.wait_notification(
                "notifications/claude/channel", kind="kernel_crashed", timeout=3
            )
        except TimeoutError:
            print("  ✓ a SIGTERMed kernel sends a goodbye; no kernel_crashed push")
        else:
            raise AssertionError("clean shutdown was announced as a crash")
    finally:
        b.close()


def _bridge_served_tools(tmp: Path) -> None:
    """repld_restart is advertised by the kernel but answered by the bridge.

    The split matters: a kernel cannot reply to "restart yourself" — the
    response would still be in flight when the process goes away, so the client
    would get -31001 for something that actually worked.
    """
    b = Bridge(tmp)
    try:
        _handshake(b)
        b.exec("pass", call_timeout=40)
        first_pid = _wait_lock(tmp)["pid"]

        listed = b.call("tools/list", {}, timeout=30)["result"]["tools"]
        names = [t["name"] for t in listed]
        assert_true("repld_restart" in names, f"bridge tool advertised (got {names})")
        assert_true("exec" in names, "kernel tools still listed alongside it")

        b.exec("SENTINEL = 1")

        resp = b.call(
            "tools/call",
            {"name": "repld_restart", "arguments": {"force": True}},
            timeout=10,
        )
        assert_true(
            resp.get("result", {}).get("isError") is True
            and "unknown argument" in content_text(resp),
            f"bridge tool refuses an undeclared argument (got {resp!r})",
        )
        assert_eq(_wait_lock(tmp)["pid"], first_pid, "the refused restart never ran")
        print("  ✓ bridge tool refuses an undeclared argument without restarting")

        resp = b.call(
            "tools/call", {"name": "repld_restart", "arguments": {}}, timeout=60
        )
        assert_true("error" not in resp, f"answered in-band, not orphaned: {resp}")
        assert_eq(resp["result"].get("isError"), False, "restart reported success")
        meta = resp["result"].get("_meta", {})
        assert_eq(str(meta.get("old_pid")), str(first_pid), "result names the old pid")
        assert_true(
            meta.get("new_pid") and meta["new_pid"] != meta.get("old_pid"),
            f"a different kernel took over (got {meta})",
        )
        print("  ✓ bridge tool answered in-band (no -31001), kernel replaced")

        resp = b.exec("print('SENTINEL' in dir())", call_timeout=40)
        assert_true(
            "False" in content_text(resp),
            "restarted kernel has a fresh namespace",
        )
        b.exec("notify('after restart')")
        b.wait_notification("notifications/claude/channel", timeout=10)
        print("  ✓ session survived the restart: handshake replayed, push lands")

        # The guard that keeps the above honest when the drain is slow. A
        # SIGTERMed kernel holds its pid and its bound socket for as long as
        # `_shutdown` takes, so `_reconnect` used to hand the dying process
        # back and report `pid N → N`. A live kernel is indistinguishable from
        # a draining one here, which is what makes it testable.
        from repld import bridge as _bridge
        from repld import front as _front
        from repld import paths

        def attempt(pid: int | None, born: str | None = None):
            """One connect that excludes `pid`: the socket, or a string when refused."""
            if not b.mcp2:  # old framing, gone at the flip
                found = _bridge.Bridge(paths.socket_path(tmp))._connect_excluding(
                    pid, born
                )
                return found if isinstance(found, str) else found[0]
            found = _front.Bridge(paths.socket_path(tmp))._connect_once(pid, born)
            return "refused" if found is None else found[0]

        live_pid = int(_lock(tmp)["pid"])
        assert_true(
            isinstance(attempt(live_pid), str),
            "the kernel being replaced is refused, not reattached",
        )
        born = state.read_proc_start(live_pid)
        assert_true(
            isinstance(attempt(live_pid, born), str),
            "refused by pid and start time together too",
        )
        for label, accepted in (
            ("the same kernel attaches unexcluded", attempt(None)),
            (
                "a kernel on the excluded pid that started at another time attaches",
                attempt(live_pid, "another-start"),
            ),
        ):
            assert_true(not isinstance(accepted, str), label)
            if not isinstance(
                accepted, str
            ):  # narrowing: assert_true isn't a TypeGuard
                accepted.close()
        print("  ✓ restart refuses to reattach to the kernel it is replacing")
    finally:
        b.close()


def _lazy_discovery_from_cache(tmp: Path) -> None:
    """No kernel running: discovery is served from `kernel.cache`, not by
    spawning one. A real `tools/call` still spawns and reconciles via
    `notifications/tools/list_changed`."""
    from repld import paths

    stop_kernel_at(tmp)
    cache_path = paths.cache_for(paths.socket_path(tmp))
    assert_true(
        cache_path.exists(), f"kernel.cache persisted after shutdown ({cache_path})"
    )
    cached = json.loads(cache_path.read_text())
    cached_names = {t["name"] for t in cached["tools"]}
    assert_true(
        {"exec", "get_task", "cancel"} <= cached_names,
        f"cache carries the full tool list (got {sorted(cached_names)})",
    )

    b = Bridge(tmp)
    try:
        init = _handshake(b)
        assert_true(
            not lock_path_for(tmp).exists(), "handshake alone did not spawn a kernel"
        )
        # The other half of the drift guard in phase 3: this answer comes from
        # the bridge with no kernel in existence, and it is the one the client
        # holds for the whole session.
        assert_eq(
            init["result"]["capabilities"],
            core_schemas.SERVER_CAPABILITIES if b.mcp2 else core_schemas.CAPABILITIES,
            "a kernel-less session is told the same capabilities",
        )
        # Instructions are read once per session (RUNLOG, Session 2a, the `f`
        # row), so a cold one must get the gist list from the cache.
        assert_eq(
            init["result"]["instructions"],
            cached["instructions"],
            "and the last kernel's instructions",
        )

        listed = b.call("tools/list", {}, timeout=10)["result"]["tools"]
        assert_eq(
            {t["name"] for t in listed}, cached_names, "tools/list served from cache"
        )
        assert_true(
            not lock_path_for(tmp).exists(), "tools/list did not spawn a kernel"
        )

        resp = b.call("resources/read", {"uri": "repld://docs/guide"}, timeout=10)
        text = resp["result"]["contents"][0]["text"]
        assert_true(len(text) > 1000, f"static doc served in full ({len(text)} bytes)")
        assert_true(
            not lock_path_for(tmp).exists(), "doc resource read did not spawn a kernel"
        )
        resp = b.call("resources/read", {"uri": "repld://help/gates"}, timeout=10)
        assert_true(
            "await ask(" in resp["result"]["contents"][0]["text"],
            "a help topic resource is served by the bridge alone",
        )
        assert_true(
            not lock_path_for(tmp).exists(),
            "topic resource read did not spawn a kernel",
        )
        print("  ✓ tools/list + resources/read(docs) served from cache, no spawn")

        # Neither a liveness probe nor a genuinely unknown method may cost a
        # kernel. `ping` gets a real `{}` from the bridge itself (the bridge is
        # the thing being pinged); the unknown method keeps the -32601 guard —
        # the old fall-through to _ensure_kernel meant either one silently
        # spawned a kernel and paid the full 5s spawn-and-wait.
        resp = b.call("ping", {}, timeout=10)
        if b.mcp2:
            assert_eq(resp["error"]["code"], -32601, "2026-07-28 has no ping")
        else:  # old framing, gone at the flip
            assert_eq(resp["result"], {}, "ping answered {} by the bridge, no kernel")
        assert_true(not lock_path_for(tmp).exists(), "ping did not spawn a kernel")
        resp = b.call("prompts/list", {}, timeout=10)
        assert_eq(
            resp["error"]["code"], -32601, "unknown method answered by the bridge"
        )
        assert_true(
            not lock_path_for(tmp).exists(), "unknown method did not spawn a kernel"
        )
        print("  ✓ ping + unknown method answered without spawning a kernel")

        resp = b.call("resources/read", {"uri": "repld://docs/browser"}, timeout=40)
        assert_true(
            len(resp["result"]["contents"][0]["text"]) > 1000,
            "browser doc served in full by the spawned kernel",
        )
        lock = _wait_lock(tmp)
        b.wait_notification("notifications/tools/list_changed", timeout=10)
        print(
            f"  ✓ reading the browser guide spawned a kernel (pid {lock['pid']}) "
            "and fired list_changed"
        )

        resp = b.exec("print('post-cache spawn')", call_timeout=40)
        assert_true(
            "post-cache spawn" in content_text(resp),
            "exec worked against the spawned kernel",
        )
    finally:
        b.close()


def _cold_jsonrpc_edges(tmp: Path) -> None:
    """With no kernel running the bridge itself answers the JSON-RPC edges, and spawns nothing."""
    stop_kernel_at(tmp)
    b = Bridge(tmp)
    try:
        _phase_3_jsonrpc_edges(b)
        assert_true(
            not lock_path_for(tmp).exists(),
            "pings and malformed lines did not spawn a kernel",
        )
    finally:
        b.close()
    print("  ✓ the same edges hold on a bridge with no kernel, and none is spawned")


def _version_mismatch_cache_discarded(tmp: Path) -> None:
    """A cache written by a different repld version is ignored, not trusted."""
    from repld import paths

    stop_kernel_at(tmp)
    cache_path = paths.cache_for(paths.socket_path(tmp))
    cached = json.loads(cache_path.read_text())
    cached["version"] = "0.0.0-does-not-exist"
    cached["tools"] = [
        {
            "name": "bogus_tool_from_old_version",
            "description": "x",
            "inputSchema": {"type": "object", "properties": {}},
        }
    ]
    cache_path.write_text(json.dumps(cached))

    b = Bridge(tmp)
    try:
        _handshake(b)
        listed = b.call("tools/list", {}, timeout=10)["result"]["tools"]
        names = {t["name"] for t in listed}
        assert_true(
            "bogus_tool_from_old_version" not in names,
            f"version-mismatched cache was discarded (got {sorted(names)})",
        )
        assert_true(
            {"exec", "get_task", "cancel"} <= names,
            f"fell back to the static core tool set (got {sorted(names)})",
        )
        print(
            "  ✓ cache from a different repld version discarded, static fallback used"
        )

        # Leave a live, correctly-versioned kernel behind for later helpers.
        b.exec("SENTINEL2 = 1", call_timeout=40)
        _wait_lock(tmp)
    finally:
        b.close()


def _cache_survives_reboot(tmp: Path) -> None:
    """A wiped runtime dir (a reboot empties the tmpfs) still serves the full tool list.

    The bridge falls back to the durable copy under `$XDG_STATE_HOME`, and
    answering from it spawns nothing.
    """
    from repld import paths

    stop_kernel_at(tmp)
    sock = paths.socket_path(tmp)
    durable = paths.state_cache_for(sock)
    assert_true(
        durable is not None and durable.exists(), "kernel wrote a durable cache copy"
    )
    cached_names = {
        t["name"] for t in json.loads(paths.cache_for(sock).read_text())["tools"]
    }
    shutil.rmtree(paths.project_path(tmp))

    b = Bridge(tmp)
    try:
        _handshake(b)
        listed = b.call("tools/list", {}, timeout=10)["result"]["tools"]
        assert_eq(
            {t["name"] for t in listed},
            cached_names,
            "tools/list served from the durable cache after the runtime dir was wiped",
        )
        assert_true(
            not lock_path_for(tmp).exists(), "durable cache read did not spawn a kernel"
        )
        print("  ✓ wiped runtime dir: tools/list served from the durable cache")

        # Leave a live kernel behind for later helpers.
        b.exec("SENTINEL3 = 1", call_timeout=40)
        _wait_lock(tmp)
    finally:
        b.close()


def _new_project_uses_global_cache() -> None:
    """A project that never ran a kernel lists the core tools from `GLOBAL_CACHE`, minus gist tools.

    Spawns nothing.
    """
    from repld import paths

    global_names = {
        t["name"] for t in json.loads(paths.GLOBAL_CACHE.read_text())["tools"]
    }
    fresh = Path(tempfile.mkdtemp(prefix="repld-fresh-"))
    b = Bridge(fresh)
    try:
        _handshake(b)
        listed = b.call("tools/list", {}, timeout=10)["result"]["tools"]
        names = {t["name"] for t in listed}
        assert_eq(names, global_names, "new project served from the global cache")
        assert_true(
            {"exec", "get_task", "cancel"} <= names,
            f"core tools listed: {sorted(names)}",
        )
        assert_true(
            not lock_path_for(fresh).exists(),
            "global cache read did not spawn a kernel",
        )
        print("  ✓ new project: tools/list served from the global cache, no spawn")
    finally:
        b.close()
        shutil.rmtree(fresh, ignore_errors=True)


def _bridge_tool_bypass_error(tmp: Path) -> None:
    """A client on the socket directly gets a named error, not 'unknown tool'.

    The kernel advertises these tools, so falling through to the gist-tool
    lookup would report a name that is right there in tools/list as unknown.
    """
    from repld import ipc

    starter = Bridge(tmp)
    try:
        starter.exec("pass", call_timeout=40)  # whatever ran before, a kernel is up
    finally:
        starter.close()
    result = ipc.connect_to_kernel(lock_path_for(tmp))
    if isinstance(result, str):  # str is the failure channel, not a socket
        # Harness precondition, not a caller type contract — AssertionError
        # is what the test runner reports as a failure.
        raise AssertionError(f"could not connect to the kernel: {result}")  # noqa: TRY004
    sock, _ = result
    try:
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "repld_restart", "arguments": {}},
        }
        sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
        msg = json.loads(sock.makefile("r", encoding="utf-8").readline())
        assert_true("error" in msg, f"kernel refuses to serve a bridge tool: {msg}")
        assert_true(
            "bridge" in msg["error"]["message"],
            f"error says why (got {msg['error']['message']!r})",
        )
    finally:
        sock.close()
    print("  ✓ bridge tool reaching the kernel directly gets a named error")


def _lost_request_answered(tmp: Path) -> None:
    """A kernel that hangs up before its reply costs the request `-31001`, written once and never retried.

    Driven in-process: the front's kernel connection is one end of a socket
    pair whose other end is already closed.
    """
    import socket

    from repld import front

    b = front.Bridge(tmp / "nonexistent.sock")
    sent: list[dict] = []
    b._to_client = sent.append  # pyright: ignore[reportAttributeAccessIssue]
    ours, theirs = socket.socketpair()
    theirs.close()
    connects: list[dict] = []
    b._connect = lambda **kw: connects.append(kw) or ours  # pyright: ignore[reportAttributeAccessIssue]
    stamp = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    call = {"name": "exec", "arguments": {"code": "1"}, "_meta": stamp}
    line = json.dumps(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": call}
    )
    msg = b._parse_line(line)
    assert msg is not None
    b._handle_message(msg)
    assert_eq(len(sent), 1, f"the request got an answer (got {sent})")
    assert_eq(sent[0]["id"], 7, "answer carries the client's id")
    assert_eq(sent[0]["error"]["code"], -31001, "answered as a lost request")
    assert_eq(len(connects), 1, "and it was written to one kernel connection, once")
    assert_eq(b._calls, {}, "and the call is no longer tracked")
    print("  ✓ a request whose kernel hung up is answered -31001, never retried")


def _inflight_never_stranded(tmp: Path) -> None:
    """A kernel dying mid-dispatch answers the request instead of stranding it.

    `_handle_client_line` registers the id *before* writing, so a send that
    fails is answered by `_on_kernel_gone`. But the socket can also go to None
    between the liveness probe and the write — the reader thread hitting EOF
    concurrently — and that path used to `return` with the id already in
    `_inflight`: nothing would ever answer it, so the client hung and
    `_drain_inflight` burned its whole timeout at shutdown.

    Driven in-process; the race isn't reproducible against a live subprocess.
    """
    from repld.bridge import Bridge as _B

    b = _B(tmp / "nonexistent.sock")
    sent: list[dict] = []
    b._to_client = sent.append  # pyright: ignore[reportAttributeAccessIssue]
    b._try_attach_existing = lambda: False
    b._ensure_kernel = lambda: True
    b._sock = None  # ...but it vanished right after the probe

    # A real tools/call, not a discovery method: those are answered from cache
    # without ever reaching _ensure_kernel, which would sidestep the race this
    # test exists to cover.
    b._handle_client_line(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "exec", "arguments": {"code": "1"}},
            }
        )
        + "\n"
    )
    assert_eq(len(sent), 1, f"the request got an answer (got {sent})")
    assert_eq(sent[0]["id"], 7, "answer carries the client's id")
    assert_eq(sent[0]["error"]["code"], -31001, "answered as a lost request")
    assert_eq(b._inflight, set(), "and the id isn't stranded in _inflight")
    print("  ✓ request registered just as the kernel died is answered, not stranded")


def _targeted_push(tmp: Path) -> None:
    """A task's completion notifies the session that started it, and only it."""
    a = Bridge(tmp, env={"CLAUDE_CODE_SESSION_ID": "targeted-a"})
    # No session id: an id would make C's orphaned push owed, not failed (phase 4g).
    c = Bridge(tmp, env={"CLAUDE_CODE_SESSION_ID": None})
    try:
        _handshake(a)
        _handshake(c)

        # Deferred exec from A: exceeds its own timeout, completes later.
        resp = a.exec(
            "import asyncio\nawait asyncio.sleep(1.5)\nprint('from A')",
            timeout=0.3,
            call_timeout=10,
        )
        assert_eq(resp["result"]["_meta"]["done"], False, "exec deferred")

        task_id = resp["result"]["_meta"]["task_id"]

        note = a.wait_notification(
            "notifications/claude/channel", kind="task_done", timeout=15
        )
        assert_true("from A" in note["params"]["content"], "originator got its output")
        print("  ✓ deferred exec notified the session that started it")

        snap = _get_task(a, task_id)
        assert_eq(snap["push_delivered"], True, "delivered push recorded")
        assert_eq(snap["push_state"], "written", "and spelled out as written")

        # The originator leaves before its task finishes: the push is dropped,
        # and get_task says so to whoever looks next.
        resp = c.exec(
            "import asyncio\nawait asyncio.sleep(1.5)\nprint('from C')",
            timeout=0.3,
            call_timeout=10,
        )
        orphan_id = resp["result"]["_meta"]["task_id"]
        c.close()
        time.sleep(2.5)
        snap = _get_task(a, orphan_id)
        assert_eq(snap["done"], True, "orphaned task finished")
        assert_eq(snap["push_delivered"], False, "dropped push recorded")
        assert_eq(snap["push_state"], "failed", "and spelled out as failed")
        print("  ✓ get_task's push_delivered: true when seen, false when dropped")

        try:
            c.wait_notification(
                "notifications/claude/channel", kind="task_done", timeout=2
            )
            raise AssertionError("task_done leaked to the other session")
        except TimeoutError:
            pass
        print("  ✓ the other session saw nothing (no broadcast fallback)")

        # Ambient notify() is genuinely shared state — it still reaches both.
        c = Bridge(tmp)
        _handshake(c)
        c.exec("notify('ambient')")
        for name, b in (("A", a), ("C", c)):
            note = b.wait_notification("notifications/claude/channel", timeout=10)
            assert_true(
                "ambient" in note["params"]["content"],
                f"session {name} received the ambient notify()",
            )
        print("  ✓ bare notify() still broadcasts to every session")
    finally:
        a.close()
        c.close()


def _get_task(b: Bridge, task_id: str) -> dict:
    resp = b.call("tools/call", {"name": "get_task", "arguments": {"task_id": task_id}})
    return resp["result"]["structuredContent"]


def _session_rebind(tmp: Path) -> None:
    """`ipc.rebind_claude_session` re-keys a live connection after `/clear`,
    matched by process tree, and the bridge keeps the new id across a respawn."""
    a = Bridge(tmp, env={"CLAUDE_CODE_SESSION_ID": "gen-1", "CLAUDE_PROJECT_DIR": None})
    c = Bridge(tmp, env={"CLAUDE_CODE_SESSION_ID": "other", "CLAUDE_PROJECT_DIR": None})
    try:
        _handshake(a)
        _handshake(c)

        def rebind(new_id: str, pid: int, old_id: str | None = None) -> str:
            code = (
                "from repld import ipc\n"
                "try:\n"
                f"    r = ipc.rebind_claude_session({new_id!r}, {pid}, {old_id!r})\n"
                "    print('old=', r.old_id, 'flushed=', r.flushed)\n"
                "except (LookupError, ValueError) as e:\n"
                "    print(type(e).__name__, e)"
            )
            return content_text(a.exec(code, call_timeout=40))

        # This process is an ancestor of both bridges.
        out = rebind("gen-2", os.getpid())
        assert_true("ValueError" in out, f"shared ancestor is ambiguous (got {out!r})")
        out = rebind("gen-2", 1)
        assert_true(
            "LookupError" in out, f"unrelated pid matches nothing (got {out!r})"
        )
        out = rebind("gen-1", os.getpid(), old_id="nope")
        assert_true(
            "LookupError" in out, f"old_id matching nothing refuses (got {out!r})"
        )
        # Same-id rebind keeps later steps' state while proving old_id picks one of two.
        out = rebind("gen-1", os.getpid(), old_id="gen-1")
        assert_true(
            "old= gen-1" in out, f"old_id disambiguates a shared pid (got {out!r})"
        )
        print("  ✓ rebind refuses an ambiguous or unrelated pid; old_id disambiguates")

        # Started under gen-1, finishes under gen-2 — the /clear-then-continue case.
        out = content_text(
            a.exec(
                "import asyncio\n"
                "async def _pre_clear():\n"
                "    await asyncio.sleep(2)\n"
                "    print('pre-clear done')\n"
                "print('tid=' + defer(_pre_clear(), 'pre-clear'))"
            )
        )
        pre_clear_id = out.split("tid=", 1)[1].split()[0]

        out = rebind("gen-2", a.proc.pid)
        assert_true(
            "old= gen-1 flushed= 0" in out,
            f"rebind returns the replaced id, nothing parked (got {out!r})",
        )
        out = content_text(
            a.exec(
                "print(current_session_id(), sorted(s for s, _, _ in claude_sessions()),"
                " notify('x', session='gen-1'))"
            )
        )
        assert_true(
            "gen-2 ['gen-2', 'other'] False" in out,
            f"new id live, old id gone (got {out!r})",
        )
        print("  ✓ rebind re-keys the matching session; the old id no longer targets")

        note = a.wait_notification(
            "notifications/claude/channel",
            kind="task_done",
            timeout=10,
            where=lambda n: n["params"]["meta"].get("task_id") == pre_clear_id,
        )
        assert_true(
            "pre-clear done" in note["params"]["content"],
            "pre-rebind defer() pushed to the same connection",
        )
        assert_eq(
            _get_task(a, pre_clear_id)["push_delivered"],
            True,
            "pre-rebind defer() recorded as delivered",
        )
        try:
            c.wait_notification(
                "notifications/claude/channel",
                kind="task_done",
                timeout=1,
                where=lambda n: n["params"]["meta"].get("task_id") == pre_clear_id,
            )
            raise AssertionError("pre-rebind task_done leaked to another session")
        except TimeoutError:
            pass
        print("  ✓ defer() started before the rebind still pushes to its connection")

        try:
            a.wait_notification(core_schemas.BRIDGE_REBIND_METHOD, timeout=1)
            raise AssertionError("rebind notification leaked to the MCP client")
        except TimeoutError:
            pass

        # ipc.park_pushes holds a completion push off the wire until the next
        # rebind releases it — the handoff gap between a recap and /clear.
        # Park first, so there's no race with the defer's own push.
        out = content_text(
            a.exec(
                "from repld import ipc\nprint(ipc.park_pushes('gen-2', timeout_s=30))"
            )
        )
        assert_true(
            "True" in out, f"park_pushes finds the connected session (got {out!r})"
        )
        out = content_text(
            a.exec(
                "import asyncio\n"
                "async def _parked():\n"
                "    await asyncio.sleep(0.05)\n"
                "    print('parked done')\n"
                "print('tid=' + defer(_parked(), 'parked'))"
            )
        )
        parked_id = out.split("tid=", 1)[1].split()[0]
        try:
            a.wait_notification(
                "notifications/claude/channel",
                kind="task_done",
                timeout=1,
                where=lambda n: n["params"]["meta"].get("task_id") == parked_id,
            )
            raise AssertionError("parked push reached the connection before unpark")
        except TimeoutError:
            pass
        assert_eq(
            _get_task(a, parked_id)["push_delivered"],
            None,
            "push_delivered reads null while parked, not true — a caller "
            "can't otherwise tell held from delivered",
        )
        assert_eq(
            _get_task(a, parked_id)["push_state"],
            "held",
            "push_state names the held push that push_delivered leaves null",
        )
        print("  ✓ park_pushes holds a completion push off the wire")

        out = rebind("gen-3", a.proc.pid)
        assert_true(
            "old= gen-2 flushed= 1" in out,
            f"rebind returns the replaced id and the one push it flushed (got {out!r})",
        )
        note = a.wait_notification(
            "notifications/claude/channel",
            kind="task_done",
            timeout=5,
            where=lambda n: n["params"]["meta"].get("task_id") == parked_id,
        )
        assert_true(
            "parked done" in note["params"]["content"],
            "rebind flushes the parked push to the same connection",
        )
        assert_eq(
            _get_task(a, parked_id)["push_delivered"],
            True,
            "push_delivered flips true once the park's flush actually lands",
        )
        assert_eq(
            _get_task(a, parked_id)["push_state"],
            "written",
            "push_state flips to written with it",
        )
        print("  ✓ rebind releases the park and flushes in order")

        # No rebind at all this time — the park's own timeout is the
        # backstop, so a handoff that never gets its /clear loses nothing.
        content_text(
            a.exec(
                "from repld import ipc\nprint(ipc.park_pushes('gen-3', timeout_s=0.6))"
            )
        )
        out = content_text(
            a.exec(
                "import asyncio\n"
                "async def _unrebound():\n"
                "    await asyncio.sleep(0.05)\n"
                "    print('unrebound done')\n"
                "print('tid=' + defer(_unrebound(), 'unrebound'))"
            )
        )
        unrebound_id = out.split("tid=", 1)[1].split()[0]
        try:
            a.wait_notification(
                "notifications/claude/channel",
                kind="task_done",
                timeout=0.3,
                where=lambda n: n["params"]["meta"].get("task_id") == unrebound_id,
            )
            raise AssertionError(
                "unrebound push reached the connection before the timeout"
            )
        except TimeoutError:
            pass
        assert_eq(
            _get_task(a, unrebound_id)["push_delivered"],
            None,
            "still null this side of the timeout",
        )
        note = a.wait_notification(
            "notifications/claude/channel",
            kind="task_done",
            timeout=5,
            where=lambda n: n["params"]["meta"].get("task_id") == unrebound_id,
        )
        assert_true(
            "unrebound done" in note["params"]["content"],
            "an unrebound park still delivers once its own timeout elapses",
        )
        assert_eq(
            _get_task(a, unrebound_id)["push_delivered"],
            True,
            "push_delivered flips true on a timeout-forced flush too",
        )
        print("  ✓ park_pushes' own timeout force-delivers with no rebind")

        # unpark_pushes releases a park directly, for a handoff that gets
        # called off — the same conversation continues and shouldn't have
        # to wait out the park's own timeout to get its held pushes.
        out = content_text(
            a.exec("from repld import ipc\nprint(ipc.unpark_pushes('nonexistent-id'))")
        )
        assert_true(
            "False" in out, f"unpark_pushes on an unknown id is a no-op (got {out!r})"
        )
        content_text(
            a.exec(
                "from repld import ipc\nprint(ipc.park_pushes('gen-3', timeout_s=30))"
            )
        )
        out = content_text(
            a.exec(
                "import asyncio\n"
                "async def _called_off():\n"
                "    await asyncio.sleep(0.05)\n"
                "    print('called off done')\n"
                "print('tid=' + defer(_called_off(), 'called-off'))"
            )
        )
        called_off_id = out.split("tid=", 1)[1].split()[0]
        out = content_text(a.exec("print(repr(notify('held', session='gen-3')))"))
        assert_true(
            "None" in out, f"notify(session=) on a parked target is None (got {out!r})"
        )
        try:
            a.wait_notification(
                "notifications/claude/channel",
                kind="task_done",
                timeout=0.3,
                where=lambda n: n["params"]["meta"].get("task_id") == called_off_id,
            )
            raise AssertionError("called-off push reached the connection while parked")
        except TimeoutError:
            pass
        out = content_text(
            a.exec("from repld import ipc\nprint(ipc.unpark_pushes('gen-3'))")
        )
        assert_true("True" in out, f"unpark_pushes finds the session (got {out!r})")
        note = a.wait_notification(
            "notifications/claude/channel",
            kind="task_done",
            timeout=5,
            where=lambda n: n["params"]["meta"].get("task_id") == called_off_id,
        )
        assert_true(
            "called off done" in note["params"]["content"],
            "unpark_pushes flushes without needing a rebind",
        )
        print("  ✓ unpark_pushes releases a park with no rebind")

        os.kill(int(_lock(tmp)["pid"]), signal.SIGKILL)
        time.sleep(0.5)
        out = content_text(a.exec("print(current_session_id())", call_timeout=40))
        assert_true("gen-3" in out, f"respawned kernel sees the new id (got {out!r})")
        print("  ✓ bridge replays the rebound id onto a fresh kernel, not its env's")
    finally:
        a.close()
        c.close()


def _rebind_prefers_nearest_bridge(tmp: Path) -> None:
    """A pane's bridge and a nested one (a `claude -p` the pane ran) share the
    hook's ancestor; the rebind takes the pane's, the shallower of the two."""
    env = {"CLAUDE_PROJECT_DIR": None}
    pane = Bridge(tmp, env={**env, "CLAUDE_CODE_SESSION_ID": "pane-old"})
    nested = Bridge(
        tmp, env={**env, "CLAUDE_CODE_SESSION_ID": "nested-sdk"}, nested=True
    )
    try:
        _handshake(pane)
        _handshake(nested)
        out = content_text(
            pane.exec(
                "from repld import ipc\n"
                f"r = ipc.rebind_claude_session('pane-new', {os.getpid()})\n"
                "print('old=', r.old_id)\n"
                "print(sorted(s for s, _, _ in claude_sessions()))",
                call_timeout=40,
            )
        )
        assert_true("old= pane-old" in out, f"nearest bridge rebound (got {out!r})")
        assert_true(
            "nested-sdk" in out and "pane-new" in out,
            f"the nested session keeps its own id (got {out!r})",
        )
        print("  ✓ rebind picks the pane's bridge over a nested one under the same pid")
    finally:
        pane.close()
        nested.close()


def _rebind_stops_at_own_claude(tmp: Path) -> None:
    """A hook under a `claude` with no connection must not take the connection
    of another pane sharing a higher ancestor (here, this process)."""
    other = Bridge(
        tmp, env={"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": "other-pane"}
    )
    fake = fake_claude(Path(tempfile.mkdtemp(prefix="repld-fakeclaude-")))
    hook = None
    sleeper = 0
    try:
        _handshake(other)
        hook = subprocess.Popen(
            [str(fake), "-c", "sleep 30 & echo $!; wait"],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert hook.stdout is not None
        sleeper = int(hook.stdout.readline())
        out = content_text(
            other.exec(
                "from repld import ipc\n"
                "try:\n"
                f"    ipc.rebind_claude_session('stolen', {sleeper})\n"
                "    print('rebound')\n"
                "except LookupError as e:\n"
                "    print('LookupError', e)\n"
                "print(sorted(s for s, _, _ in claude_sessions()))",
                call_timeout=40,
            )
        )
        assert_true(
            "LookupError" in out, f"no connection under the pane's claude (got {out!r})"
        )
        assert_true(
            "other-pane" in out and "stolen" not in out.split("]")[0],
            f"other pane keeps its id (got {out!r})",
        )
        print(
            "  ✓ rebind stops at the hook's own claude, never a shared ancestor's bridge"
        )
    finally:
        if hook is not None:
            hook.kill()
            if sleeper:
                os.kill(sleeper, signal.SIGKILL)
        shutil.rmtree(fake.parent, ignore_errors=True)
        other.close()


def _repeat_rebind_arms_nothing(tmp: Path) -> None:
    """A repeat rebind (stale `old_id`, connection already under that claude)
    refuses without arming a pending id, and `list_claude_connections` names
    the claude above each bridge."""
    fake = fake_claude(Path(tempfile.mkdtemp(prefix="repld-fakeclaude-")))
    a = Bridge(
        tmp,
        env={"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": "seat-old"},
        under=fake,
    )
    try:
        _handshake(a)
        claude_pid = a.proc.pid
        code = (
            "from repld import ipc\n"
            "try:\n"
            "    r = ipc.rebind_claude_session({new!r}, {pid}, {old!r})\n"
            "    print('old=', r.old_id)\n"
            "except LookupError as e:\n"
            "    print('LookupError', e)\n"
            "print(ipc.list_claude_connections(), len(ipc._server._pending_rebinds))"
        )
        out = content_text(
            a.exec(
                code.format(new="seat-new", pid=claude_pid, old="seat-old"),
                call_timeout=40,
            )
        )
        assert_true("old= seat-old" in out, f"first rebind lands (got {out!r})")
        assert_true(
            f"({claude_pid}, 'seat-new', None)" in out and out.endswith(" 0"),
            f"connection listed under its claude pid (got {out!r})",
        )
        out = content_text(
            a.exec(
                code.format(new="seat-new", pid=claude_pid, old="seat-old"),
                call_timeout=40,
            )
        )
        assert_true("LookupError" in out, f"a repeat rebind refuses (got {out!r})")
        assert_true(out.endswith(" 0"), f"and arms no pending id (got {out!r})")
        assert_true(
            "carries id 'seat-old'" in out and "(it carries seat-new)" in out,
            f"the refusal names the id the connection carries (got {out!r})",
        )
        print("  ✓ a repeat rebind arms nothing; connections list their claude pid")
    finally:
        a.close()
        shutil.rmtree(fake.parent, ignore_errors=True)


def _seat_pid_claim(tmp: Path) -> None:
    """With the kernel's process-tree reads emptied (macOS: no /proc), a bridge
    whose parent is `SUPERVISE_SEAT_PID` is claimed as its connection's claude and
    a rebind naming that pid lands; a bridge inheriting a pid that is not its
    parent claims nothing, and a rebind without the pid finds nothing."""
    fake = fake_claude(Path(tempfile.mkdtemp(prefix="repld-fakeclaude-")))
    ctl = Bridge(tmp, env={"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": None})
    seat = other = None
    try:
        _handshake(ctl)
        content_text(
            ctl.exec(
                "from repld import ipc\n"
                "_real = (ipc._resolve_ancestry, ipc._is_claude_process)\n"
                "ipc._resolve_ancestry = lambda pid, table=None: [pid]\n"
                "ipc._is_claude_process = lambda pid: False",
                call_timeout=40,
            )
        )
        env = {"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": "seat-old"}
        seat = Bridge(tmp, env=env, under=fake, seat_pid=True)
        _handshake(seat)
        other = Bridge(
            tmp,
            env={
                **env,
                "CLAUDE_CODE_SESSION_ID": "sub-old",
                "SUPERVISE_SEAT_PID": str(seat.proc.pid),
            },
            under=fake,
            direct=True,
        )
        _handshake(other)
        code = (
            "from repld import ipc\n"
            "print(sorted(ipc.list_claude_connections(), key=str))\n"
            "try:\n"
            "    print('old=', ipc.rebind_claude_session('seat-new', 1, seat_pid={seat}).old_id)\n"
            "except LookupError as e:\n"
            "    print('LookupError')"
        )
        out = content_text(ctl.exec(code.format(seat=seat.proc.pid), call_timeout=40))
        assert_true(
            f"({seat.proc.pid}, 'seat-old', None)" in out,
            f"the seat's bridge is claimed (got {out!r})",
        )
        assert_true(
            "(None, 'sub-old', None)" in out,
            f"a bridge off another parent claims nothing (got {out!r})",
        )
        assert_true(
            "old= seat-old" in out, f"the rebind names the seat's pid (got {out!r})"
        )
        out = content_text(ctl.exec(code.format(seat="None"), call_timeout=40))
        assert_true(
            "LookupError" in out, f"without the pid nothing is found (got {out!r})"
        )

        def hook(claude_pid: int, new_id: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(REPO / ".venv" / "bin" / "repld"), "rebind"],
                cwd=str(tmp),
                input=json.dumps({"source": "clear", "session_id": new_id}),
                env={
                    **{k: v for k, v in os.environ.items() if k != "CLAUDE_JOB_DIR"},
                    "SUPERVISE_SEAT_PID": str(seat.proc.pid),
                    "CLAUDE_PID": str(claude_pid),
                },
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

        done = hook(seat.proc.pid, "hook-new")
        carried = content_text(ctl.exec("print([s for s, _, _ in claude_sessions()])"))
        assert_true(
            done.returncode == 0 and "hook-new" in carried,
            f"`repld rebind` as the seat's own hook rebinds ({done.stderr!r}, {carried!r})",
        )
        done = hook(seat.proc.pid + 1, "hook-bad")
        carried = content_text(ctl.exec("print([s for s, _, _ in claude_sessions()])"))
        assert_true(
            "hook-bad" not in carried and "hook-new" in carried,
            f"a hook whose CLAUDE_PID is not the seat's claims nothing ({carried!r})",
        )
        out = content_text(
            ctl.exec(
                "from repld import ipc\n"
                "try:\n"
                "    ipc.rebind_claude_session('pend-new', 1, seat_pid=424242)\n"
                "except LookupError:\n"
                "    pass\n"
                "print(ipc._server._pending_rebinds.pop(424242, None) is not None)",
                call_timeout=40,
            )
        )
        assert_true(
            "True" in out, f"a rebind under a claimed pid arms a pending id ({out!r})"
        )
        print("  ✓ a seat pid claims the claude where no process tree is readable")
    finally:
        try:
            # Not suppressed: a kernel left with emptied tree reads would fail later cases
            # with the cause hidden; a failure here chains onto the case's own.
            restored = content_text(
                ctl.exec(
                    "from repld import ipc\n"
                    "ipc._resolve_ancestry, ipc._is_claude_process = _real\n"
                    "print('restored')",
                    call_timeout=40,
                )
            )
            assert_true("restored" in restored, f"tree reads restored ({restored!r})")
        finally:
            for b in (seat, other, ctl):
                if b is not None:
                    with contextlib.suppress(Exception):
                        b.close()
            shutil.rmtree(fake.parent, ignore_errors=True)


def _rebind_carries_owed_pushes(tmp: Path, via_cmd: bool = False) -> None:
    """A push owed to the id a rebind replaced reaches the connection carrying
    the new id when the old connection is gone and the successor's bridge
    registered under the new id by itself: for a push the outbox already
    holds, and for a task that ends after the rebind. `via_cmd` makes the
    rebind the `repld rebind` hook's `sessions/rebind` call, which names no `old_id`."""
    fake = fake_claude(Path(tempfile.mkdtemp(prefix="repld-fakeclaude-")))
    opened: list[Bridge] = []

    def bridge(
        session_id: str, under: Path | None = None, restart_as: str | None = None
    ) -> Bridge:
        b = Bridge(
            tmp,
            env={"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": session_id},
            under=under,
            restart_as=restart_as,
        )
        opened.append(b)
        _handshake(b)
        return b

    def start(b: Bridge, until: str) -> str:
        out = content_text(
            b.exec(
                "import asyncio, time\n"
                "from repld import ipc\n"
                "async def _succ():\n"
                "    end = time.monotonic() + 90\n"
                f"    while not ({until}) and time.monotonic() < end:\n"
                "        await asyncio.sleep(0.05)\n"
                "    print('succ done')\n"
                "print('tid=' + defer(_succ(), 'succ'))",
                call_timeout=40,
            )
        )
        return out.split("tid=", 1)[1].split()[0]

    def push_state(b: Bridge, task_id: str) -> str:
        resp = b.call(
            "tools/call", {"name": "get_task", "arguments": {"task_id": task_id}}
        )
        return resp["result"]["structuredContent"]["push_state"]

    def got_push(b: Bridge, task_id: str, timeout: float) -> bool:
        try:
            b.wait_notification(
                "notifications/claude/channel",
                kind="task_done",
                timeout=timeout,
                where=lambda n: n["params"]["meta"].get("task_id") == task_id,
            )
        except TimeoutError:
            return False
        return True

    try:
        obs = bridge("succ-obs")
        # The hook's case is one claude whose bridge restarts: same pid, new id.
        old = bridge("succ-old", under=fake, restart_as="succ-new" if via_cmd else None)
        # Gated on state, not sleeps: `early` ending before the old bridge's
        # EOF reads `written`, `late` ending before the rebind never reaches
        # `_owe`'s chain.
        obs.exec("_succ_go = False", call_timeout=40)
        late = start(old, "_succ_go")
        early = start(
            old,
            "(_s := ipc.find_claude_session('succ-old')) is None or _s.closed",
        )
        if via_cmd:
            old.kill_bridge()
        else:
            old.close()
        deadline = time.monotonic() + 10
        while push_state(obs, early) == "none" and time.monotonic() < deadline:
            time.sleep(0.2)
        assert_eq(push_state(obs, early), "queued", "the old id's push is queued")

        if via_cmd:
            new = old
            _handshake(new)
        else:
            new = bridge("succ-new", under=fake)
        if via_cmd:
            # What `repld rebind` sends (`rebind_cmd._rebind`), with the claude's
            # pid in place of the command's own: the command is a descendant of it.
            conn = _connect(paths.lock_for(paths.socket_path(tmp)), label="rebind")
            assert conn is not None
            sock, rfile, wfile, _lock = conn
            try:
                resp = _call(
                    rfile,
                    wfile,
                    "sessions/rebind",
                    {"session_id": "succ-new", "pid": new.proc.pid},
                )
            finally:
                sock.close()
            assert_true(
                resp is not None and "result" in resp,
                f"the hook's rebind call answers (got {resp!r})",
            )
            assert resp is not None
            assert_eq(
                resp["result"].get("old_id"),
                "succ-old",
                "the kernel names the id the restart replaced",
            )
        else:
            out = content_text(
                obs.exec(
                    "from repld import ipc\n"
                    "try:\n"
                    f"    ipc.rebind_claude_session('succ-new', {new.proc.pid}, 'succ-old')\n"
                    "except LookupError as e:\n"
                    "    print('LookupError', e)",
                    call_timeout=40,
                )
            )
            assert_true(
                "LookupError" in out and "(it carries succ-new)" in out,
                f"the rebind still refuses as a repeat (got {out!r})",
            )
        assert_eq(push_state(obs, late), "none", "the late task is still running")
        assert_true(
            got_push(new, early, 3),
            "the push the outbox held for the old id reaches the successor",
        )
        assert_eq(push_state(obs, early), "written", "and reads written")
        print(
            "  ✓ a rebind hands the old id's queued push to the connection carrying the new id"
        )

        obs.exec("_succ_go = True", call_timeout=40)
        assert_true(
            got_push(new, late, 10),
            "a task of the old id ending after the rebind pushes to the successor",
        )
        assert_eq(push_state(obs, late), "written", "and reads written")
        assert_true(not got_push(obs, late, 1), "nobody else gets it")
        print(
            "  ✓ a task of the old id that ends after the rebind pushes to the successor"
        )
    finally:
        try:
            # Releases `late` early on a failed case; its own deadline is the bound.
            if opened:
                opened[0].exec("_succ_go = True", call_timeout=40)
        finally:
            for b in opened:
                b.close()
            shutil.rmtree(fake.parent, ignore_errors=True)


def _rebind_cmd(tmp: Path) -> None:
    """`repld rebind` re-keys a connection from a SessionStart payload on stdin:
    `resume` and `clear` rebind, `startup` and a malformed payload do not."""
    a = Bridge(
        tmp, env={"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": "throwaway"}
    )

    def rebind(payload: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["uv", "run", "--project", str(REPO), "repld", "rebind"],
            cwd=str(tmp),
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def carried() -> str:
        return content_text(a.exec("print([s for s, _, _ in claude_sessions()])"))

    try:
        _handshake(a)
        done = rebind('{"source": "startup", "session_id": "ignored"}')
        assert_eq(done.returncode, 0, "startup payload exits 0")
        assert_true("throwaway" in carried(), "startup leaves the connection's id")

        done = rebind("not json")
        assert_eq(done.returncode, 2, "a malformed payload exits 2")

        done = rebind('{"source": "resume", "session_id": "real-conversation"}')
        assert_eq(done.returncode, 0, f"resume payload exits 0 ({done.stderr!r})")
        assert_true(
            "real-conversation" in carried() and "throwaway" not in carried(),
            f"resume re-keys the throwaway id (got {carried()!r})",
        )

        done = rebind('{"source": "clear", "session_id": "after-clear"}')
        assert_eq(done.returncode, 0, f"clear payload exits 0 ({done.stderr!r})")
        assert_true("after-clear" in carried(), "clear re-keys again")
        print("  ✓ repld rebind re-keys on resume and clear, ignores startup")
    finally:
        a.close()


def _deferred_rebind(tmp: Path) -> None:
    """A rebind that finds no connection under the pane's `claude` is kept, and
    the bridge that registers under that `claude` takes its id, not the stale one."""
    a = Bridge(
        tmp, env={"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": "driver"}
    )
    fake = fake_claude(Path(tempfile.mkdtemp(prefix="repld-fakeclaude-")))
    hook = None
    sleeper = 0
    try:
        _handshake(a)
        hook = subprocess.Popen(
            [str(fake), "-c", "sleep 30 & echo $!; wait"],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert hook.stdout is not None
        sleeper = int(hook.stdout.readline())
        out = content_text(
            a.exec(
                "from repld import ipc\n"
                "try:\n"
                f"    ipc.rebind_claude_session('deferred-id', {sleeper})\n"
                "except LookupError:\n"
                "    print('LookupError')\n"
                "print({k: v.new_id for k, v in ipc._server._pending_rebinds.items()})",
                call_timeout=40,
            )
        )
        assert_true("LookupError" in out, f"the rebind still refuses (got {out!r})")
        assert_true(
            f"{hook.pid}: 'deferred-id'" in out,
            f"the refused id is kept, keyed on the fake claude (got {out!r})",
        )
        print("  ✓ a rebind with no connection under the pane's claude is remembered")

        # Registering stamps the stale id; the pending one under the bridge's
        # `peer_pid` must win and be pushed back so the bridge stamps it next time.
        reg = (
            "import time\n"
            "from repld import channel, ipc\n"
            "srv = ipc._server\n"
            "s = next(x for x in srv.sessions if x.claude_session_id == {have!r})\n"
            "srv._pending_rebinds[s.peer_pid] = ipc._PendingRebind({want!r}, time.monotonic() + 30)\n"
            "seen = []\n"
            "srv._outbox[{stale!r}] = [ipc._Owed(\n"
            "    channel._build_channel_msg('owed to the stale id', {{'kind': 'owed-stale'}}),\n"
            "    seen.append, time.monotonic() + 30)]\n"
            "ipc.register_claude_session(s, {stale!r}, None)\n"
            "srv._claude_sessions.pop({stale!r}, None)\n"
            "print(s.claude_session_id, s.peer_pid not in srv._pending_rebinds, current_session_id(),\n"
            "      {stale!r} in srv._outbox, seen)"
        )
        out = content_text(
            a.exec(
                reg.format(have="driver", want="applied-id", stale="stale-id"),
                call_timeout=40,
            )
        )
        assert_true(
            "applied-id True applied-id False [True]" in out,
            f"the pending id wins on register and is consumed, and the stale id's"
            f" outbox drains to it (got {out!r})",
        )
        a.wait_notification(
            "notifications/claude/channel", kind="owed-stale", timeout=5.0
        )
        # The bridge's cached id is only moved by the pushed BRIDGE_REBIND_METHOD.
        os.kill(int(_lock(tmp)["pid"]), signal.SIGKILL)
        time.sleep(0.5)
        out = content_text(a.exec("print(current_session_id())", call_timeout=40))
        assert_true(
            "applied-id" in out,
            f"the respawned kernel sees the pending id (got {out!r})",
        )
        print("  ✓ a registering bridge takes the pending id over its stale one")
    finally:
        if hook is not None:
            hook.kill()
            if sleeper:
                os.kill(sleeper, signal.SIGKILL)
        shutil.rmtree(fake.parent, ignore_errors=True)
        a.close()


def _elicitation_cancelled_on_kernel_death(tmp: Path) -> None:
    """A question the dead kernel asked is withdrawn from the client, not left open."""
    b = Bridge(tmp)
    try:
        b.handshake(capabilities={"elicitation": {}})
        resp = b.exec('await confirm("Orphaned?")', timeout=1.0, call_timeout=40)
        assert_eq(resp["result"]["_meta"]["done"], False, "gate cell is parked")
        req = b.wait_notification(
            "elicitation/create",
            where=lambda m: m["params"]["message"] == "Orphaned?",
            timeout=10,
        )
        os.kill(int(_wait_lock(tmp)["pid"]), signal.SIGKILL)
        b.wait_notification(
            "notifications/cancelled",
            where=lambda m: m["params"]["requestId"] == req["id"],
            timeout=15,
        )
        print("  ✓ a kernel dying with an elicitation open cancels it at the client")
    finally:
        b.close()


def _id_collision_warning(tmp: Path) -> None:
    """Registering under an id a live connection holds warns on stderr; the
    holder re-registering its own id does not."""
    a = Bridge(
        tmp, env={"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": "holder-id"}
    )
    b = Bridge(
        tmp, env={"CLAUDE_PROJECT_DIR": None, "CLAUDE_CODE_SESSION_ID": "taker-id"}
    )
    try:
        _handshake(a)
        _handshake(b)
        out = content_text(
            a.exec(
                "import contextlib, io\n"
                "from repld import ipc\n"
                "srv = ipc._server\n"
                "held = next(x for x in srv.sessions if x.claude_session_id == 'holder-id')\n"
                "taker = next(x for x in srv.sessions if x.claude_session_id == 'taker-id')\n"
                "buf = io.StringIO()\n"
                "with contextlib.redirect_stderr(buf):\n"
                "    ipc.register_claude_session(held, 'holder-id', None)\n"
                "    quiet = buf.getvalue()\n"
                "    ipc.register_claude_session(taker, 'holder-id', None)\n"
                "loud = buf.getvalue()\n"
                "ipc.register_claude_session(held, 'holder-id', None)\n"
                "ipc.register_claude_session(taker, 'taker-id', None)\n"
                "print(repr(quiet), 'taken by' in loud, 'holder-id' in loud)",
                call_timeout=40,
            )
        )
        assert_true(
            "'' True True" in out,
            f"only the takeover warns, naming the id (got {out!r})",
        )
        print("  ✓ taking an id a live connection holds warns; re-registering does not")
    finally:
        b.close()
        a.close()


def _inbox_for_every_kind(tmp: Path) -> None:
    """Every session's pushes go to its inbox socket; one that named no inbox gets none."""
    job = {"CLAUDE_JOB_DIR": str(tmp)}
    bg = Bridge(tmp, env={"CLAUDE_CODE_SESSION_ID": "bg-sess", **job})
    pane = Bridge(tmp, env={"CLAUDE_CODE_SESSION_ID": "pane-sess"})
    elsewhere = {"CLAUDE_CODE_MESSAGING_SOCKET": str(tmp / "elsewhere.sock")}
    rogue = Bridge(tmp, env={"CLAUDE_CODE_SESSION_ID": "rogue-sess", **elsewhere})
    try:
        for b in (bg, pane, rogue):
            _handshake(b)
            b.exec("pass", call_timeout=40)  # a kernel is up and knows this session
        out = content_text(
            pane.exec(
                "r = [notify('hello', session=s, kind='probe', task_id='t1', roster='x' * 50)"
                " for s in ('bg-sess', 'pane-sess', 'rogue-sess')]\nprint(r)",
                call_timeout=40,
            )
        )
        assert_true(
            "[True, True, False]" in out,
            f"a session with no valid inbox reports undelivered (got {out!r})",
        )
        for b in (bg, pane):
            params = b.wait_notification(CHANNEL, kind="probe", timeout=10)["params"]
            assert_eq(params["content"], "hello", "the frame carries the content")
            assert_eq(
                params["meta"],
                {"kind": "probe", "task_id": "t1"},
                "kind and task_id lead its text, roster stays out",
            )
        try:
            rogue.wait_notification(CHANNEL, kind="probe", timeout=1.5)
        except TimeoutError:
            pass
        else:
            raise AssertionError("a path that is no cc-socks inbox was written to")
        print("  ✓ every session kind takes its pushes on its inbox socket")

        bg._inbox_server.close()
        assert bg._inbox_dir is not None
        (bg._inbox_dir / "cc-socks" / "b.sock").unlink()
        out = content_text(
            pane.exec(
                "print(notify('gone', session='bg-sess', kind='probe'))\n"
                "print(sorted(s for s, _, _ in claude_sessions()))",
                call_timeout=40,
            )
        )
        assert_true(
            out.lstrip().startswith("False") and "bg-sess" in out,
            f"a dead inbox reports False and leaves the session listed (got {out!r})",
        )
        print("  ✓ a dead inbox socket reports False without closing the session")
    finally:
        for b in (bg, pane, rogue):
            b.close()


def _bg_inbox_fallback(tmp: Path) -> None:
    """A `bg` session's pushes go to its inbox socket, not the channel; a
    non-`bg` session, or a `bg` one with a non-inbox path, stays on the channel."""
    import socket as _socket
    import threading as _threading

    root = Path(tempfile.mkdtemp(prefix="repld-inbox-"))
    (root / "cc-socks").mkdir()
    got: list[dict] = []

    def listen(path: Path) -> _socket.socket:
        srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        srv.bind(str(path))
        srv.listen(4)

        def serve() -> None:
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    data = b""
                    while chunk := conn.recv(4096):
                        data += chunk
                for ln in data.decode().splitlines():
                    got.append(json.loads(ln))

        _threading.Thread(target=serve, daemon=True).start()
        return srv

    inbox = root / "cc-socks" / "4242.sock"
    srv = listen(inbox)
    base = {"CLAUDE_PROJECT_DIR": None, "CLAUDE_JOB_DIR": None}
    bg = Bridge(
        tmp,
        env={
            **base,
            "CLAUDE_CODE_SESSION_ID": "bg-sess",
            "CLAUDE_JOB_DIR": str(root),
            "CLAUDE_CODE_MESSAGING_SOCKET": str(inbox),
        },
    )
    # Same socket env but no job dir: an interactive session, so it must stay on the channel.
    pane = Bridge(
        tmp,
        env={
            **base,
            "CLAUDE_CODE_SESSION_ID": "pane-sess",
            "CLAUDE_CODE_MESSAGING_SOCKET": str(inbox),
        },
    )
    # A bg session whose path is not a cc-socks inbox is refused at registration.
    rogue = Bridge(
        tmp,
        env={
            **base,
            "CLAUDE_CODE_SESSION_ID": "rogue-sess",
            "CLAUDE_JOB_DIR": str(root),
            "CLAUDE_CODE_MESSAGING_SOCKET": str(root / "elsewhere.sock"),
        },
    )
    try:
        for b in (bg, pane, rogue):
            _handshake(b)
        out = content_text(
            pane.exec(
                "r = [notify('hello bg', session=s, kind='probe', task_id='t1', roster='x' * 50)"
                " for s in ('bg-sess', 'pane-sess', 'rogue-sess')]\nprint(r)",
                call_timeout=40,
            )
        )
        assert_true(
            "[True, True, True]" in out, f"all three report delivered (got {out!r})"
        )
        deadline = time.monotonic() + 5
        while not got and time.monotonic() < deadline:
            time.sleep(0.1)
        assert_eq(len(got), 1, "exactly the bg session's push reached the inbox")
        text = got[0]["message"]["content"]
        assert_true(
            text.startswith('[repld push kind="probe" task_id="t1"]')
            and "hello bg" in text
            and "roster" not in text,
            f"kind/task_id lead the text, roster stays out (got {text!r})",
        )
        assert_eq(got[0]["type"], "user", "the bare inbox wire form")
        pane.wait_notification("notifications/claude/channel", kind="probe", timeout=10)
        rogue.wait_notification(
            "notifications/claude/channel", kind="probe", timeout=10
        )
        try:
            bg.wait_notification(
                "notifications/claude/channel", kind="probe", timeout=2
            )
        except TimeoutError:
            pass
        else:
            raise AssertionError("a bg session also got the channel push")
        print(
            "  ✓ a bg session's push goes to its inbox socket; others stay on the channel"
        )

        srv.close()
        inbox.unlink()
        out = content_text(
            pane.exec(
                "print(notify('gone', session='bg-sess', kind='probe'))\n"
                "print(sorted(s for s, _, _ in claude_sessions()))",
                call_timeout=40,
            )
        )
        assert_true(
            out.lstrip().startswith("False") and "bg-sess" in out,
            f"a dead inbox reports False and leaves the session connected (got {out!r})",
        )
        print("  ✓ a dead inbox socket reports False without closing the session")
    finally:
        srv.close()
        for b in (bg, pane, rogue):
            b.close()
        shutil.rmtree(root, ignore_errors=True)


def _push_state_broadcast() -> None:
    """A `defer()` from `repld_init.py` has no calling cell, so no origin
    session: its completion push is a broadcast, and get_task says so."""
    tmp = Path(tempfile.mkdtemp(prefix="repld-pushstate-"))
    (tmp / "repld_init.py").write_text(
        "import asyncio\n"
        "async def _job():\n"
        "    await asyncio.sleep(0.5)\n"
        "    print('init job done')\n"
        "INIT_TID = defer(_job(), 'init-job')\n"
    )
    b = Bridge(
        tmp, env={"CLAUDE_CODE_SESSION_ID": "pushstate", "CLAUDE_PROJECT_DIR": None}
    )
    try:
        _handshake(b)
        tid = content_text(b.exec("print(INIT_TID)", call_timeout=40)).strip()
        b.wait_notification(
            "notifications/claude/channel",
            kind="task_done",
            timeout=15,
            where=lambda n: n["params"]["meta"].get("task_id") == tid,
        )
        snap = _get_task(b, tid)
        assert_eq(snap["push_state"], "broadcast", "an origin-less push is a broadcast")
        assert_eq(snap["push_delivered"], None, "and push_delivered still reads null")
        print("  ✓ push_state names an origin-less completion push as broadcast")
    finally:
        b.close()
        stop_kernel_at(tmp)
        shutil.rmtree(tmp, ignore_errors=True)


def _project_path(cwd: Path) -> Path:
    from repld import paths

    return paths.project_path(cwd)


def _project_flags(tmp: Path) -> None:
    """`--project-git` puts a worktree session on the main checkout's kernel,
    spawned from the main checkout; `--project DIR` and REPLD_PROJECT_GIT reach
    the same kernel from anywhere, and conflicting or bogus targets refuse."""
    main = (tmp / "proj-main").resolve()
    main.mkdir()
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q", str(main)], check=True)
    subprocess.run(
        [*git, "-C", str(main), "commit", "-q", "--allow-empty", "-m", "i"], check=True
    )
    wt = main / ".claude" / "worktrees" / "w1"
    subprocess.run(
        [*git, "-C", str(main), "worktree", "add", "-q", str(wt)], check=True
    )

    def repld(*args: str, cwd: Path, env: dict[str, str] | None = None):
        return subprocess.run(
            ["uv", "run", "--project", str(REPO), "repld", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, **(env or {})},
        )

    b = Bridge(wt, global_args=("--project-git",))
    try:
        _handshake(b)
        out = content_text(b.exec("import os\nprint(os.getcwd())", call_timeout=40))
        assert_true(
            str(main) in out, f"kernel spawned from the main checkout (got {out!r})"
        )
        assert_true(lock_path_for(main).exists(), "kernel keyed on the main checkout")
        assert_true(not lock_path_for(wt).exists(), "no per-worktree kernel")
        print(
            "  ✓ --project-git: a worktree bridge spawns and joins the main checkout's kernel"
        )

        pid = str(_lock(main)["pid"])
        for label, res in (
            ("--project-git", repld("--project-git", "status", "--json", cwd=wt)),
            (
                "REPLD_PROJECT_GIT=1",
                repld("status", "--json", cwd=wt, env={"REPLD_PROJECT_GIT": "1"}),
            ),
            (
                "--project DIR",
                repld("--project", str(main), "status", "--json", cwd=tmp),
            ),
        ):
            assert_eq(
                res.returncode, 0, f"{label} status exits 0 ({res.stderr.strip()})"
            )
            assert_true(pid in res.stdout, f"{label} status reports pid {pid}")
        print(
            "  ✓ --project DIR, --project-git and REPLD_PROJECT_GIT reach the same kernel"
        )

        res = repld("--project", str(main), "restart", cwd=tmp)
        assert_eq(
            res.returncode, 0, f"--project restart exits 0 ({res.stderr.strip()})"
        )
        assert_true(
            str(_lock(main)["pid"]) != pid, "--project restart replaced the kernel"
        )
        print("  ✓ --project DIR restart works from another cwd")

        empty = tmp / "proj-empty"
        empty.mkdir()
        res = repld("--project", str(empty), "status", "--json", cwd=tmp)
        assert_eq(res.returncode, 0, "status on a kernel-less project exits 0")
        assert_true(
            not _project_path(empty).exists(),
            "status on a kernel-less project leaves no runtime dir behind",
        )
        print("  ✓ a read-only status creates no project runtime dir")

        for label, res, needle in (
            (
                "not a repo",
                repld("--project-git", "status", cwd=Path("/")),
                "not in a git repository",
            ),
            (
                "missing dir",
                repld("--project", str(tmp / "nope"), "status", cwd=tmp),
                "not a directory",
            ),
            (
                "both flags",
                repld("--project", str(main), "--project-git", "status", cwd=wt),
                "mutually exclusive",
            ),
            (
                "with --socket",
                repld("--project-git", "status", "--socket", "/x", cwd=wt),
                "mutually exclusive",
            ),
        ):
            assert_true(res.returncode != 0, f"{label}: refused")
            assert_true(
                needle in res.stderr, f"{label}: says {needle!r} (got {res.stderr!r})"
            )
        print(
            "  ✓ outside a repo, a missing dir, both flags, or with --socket: refused"
        )
    finally:
        b.close()
        stop_kernel_at(main)


def _start_cmd(tmp: Path) -> None:
    """`repld start` spawns a kernel for a cold project so `exec` works with
    no bridge, and is a no-op once one is running."""
    proj = tmp / "start-proj"
    proj.mkdir()

    def repld(*args: str):
        return subprocess.run(
            ["uv", "run", "--project", str(REPO), "repld", *args],
            cwd=str(proj),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    try:
        res = repld("exec", "print(1)")
        assert_true(res.returncode != 0, "exec on a cold project still refuses")
        res = repld("start")
        assert_eq(res.returncode, 0, f"start exits 0 ({res.stderr.strip()})")
        assert_true(
            "started" in res.stdout, f"start reports a spawn (got {res.stdout!r})"
        )
        pid = str(_lock(proj)["pid"])
        res = repld("exec", "print(40 + 2)")
        assert_true("42" in res.stdout, f"exec works after start (got {res.stdout!r})")
        res = repld("start")
        assert_eq(res.returncode, 0, "second start exits 0")
        assert_true(
            "already running" in res.stdout and pid in res.stdout,
            f"second start is a no-op naming the incumbent (got {res.stdout!r})",
        )
        assert_eq(str(_lock(proj)["pid"]), pid, "second start left the kernel alone")
        print("  ✓ repld start: spawns on a cold project, no-op when one is running")
    finally:
        stop_kernel_at(proj)


def _no_display_skips_queue(tmp: Path) -> None:
    """A headless kernel never builds the display queue in the first place.

    Guards the invariant, not the optimisation: with no TUI, `eventlog`'s sink
    is the sole consumer, and an initialized-but-unread queue would pin at
    _MAXSIZE and put every later emit() on the drop-oldest path. Nothing else
    in the suite fails if someone restores an unconditional
    init_event_queue() — the events still reach the log either way.
    """
    b = Bridge(tmp)
    try:
        _handshake(b)
        resp = b.exec(
            "import repld.events as _e\n"
            "print(f'{_e._disabled}:{_e._queue is None}:{len(_e._pre_init_buf)}')",
        )
        out = content_text(resp)
        assert_true(
            "True:True:0" in out,
            f"headless kernel disabled the queue and dropped the pre-init buffer "
            f"(got {out!r})",
        )
        print("  ✓ headless kernel skips the display queue entirely")
    finally:
        b.close()


def _event_log(tmp: Path) -> None:
    """The headless kernel writes an event log and `repld log` reads it back."""
    b = Bridge(tmp)
    try:
        b.exec("notify('event log marker')", call_timeout=40)
    finally:
        b.close()
    out = subprocess.run(
        ["uv", "run", "--project", str(REPO), "repld", "log", "-n", "500"],
        cwd=str(tmp),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert_eq(out.returncode, 0, "repld log exits 0")
    assert_true(
        "event log marker" in out.stdout,
        f"repld log shows activity (got {out.stdout[-400:]!r})",
    )
    print("  ✓ repld log replayed the headless kernel's activity")

    out = subprocess.run(
        ["uv", "run", "--project", str(REPO), "repld", "status", "--json"],
        cwd=str(tmp),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert_eq(out.returncode, 0, "repld status exits 0")
    status = json.loads(out.stdout)
    assert_true(status["kernel"] is not None, "repld status found the kernel")
    print("  ✓ repld status reported a kernel this terminal never started")

    # tasks_active comes from the dashboard API, authenticated with the token in
    # the hint file. That file used to be written only by browser code, so on a
    # kernel that never touched the browser these keys were silently absent.
    kernel = status["kernel"]
    assert_true(kernel.get("dashboard_port"), "status carries the dashboard port")
    assert_true(
        kernel.get("tasks_active") is not None,
        f"status queried the dashboard for live counts (got {kernel!r})",
    )
    assert_true("tickers" in kernel, "status carries the ticker count")
    print("  ✓ repld status read live task/ticker counts without the browser")


def _tasks_listing(tmp: Path) -> None:
    """`repld tasks` lists an in-flight defer() and an active @every ticker."""
    b = Bridge(tmp)
    try:
        b.handshake()
        b.exec(
            "import asyncio\n"
            "async def _slow():\n"
            "    await asyncio.sleep(5)\n"
            "tid = defer(_slow(), label='test-tasks')\n"
        )
        b.exec("@every(60)\ndef _test_ticker():\n    return 'tick'\n")

        out = subprocess.run(
            ["uv", "run", "--project", str(REPO), "repld", "tasks", "--json"],
            cwd=str(tmp),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert_eq(out.returncode, 0, "repld tasks exits 0")
        data = json.loads(out.stdout)
        assert_true("tasks" in data, f"response carries tasks (got {data!r})")
        assert_true("tickers" in data, f"response carries tickers (got {data!r})")

        task = next((t for t in data["tasks"] if t.get("label") == "test-tasks"), None)
        assert_true(task is not None, f"deferred task listed (got {data['tasks']!r})")
        if task is not None:  # assert_true isn't a TypeGuard
            assert_true(
                task["started_at"] is not None, "listed task carries started_at"
            )
            assert_true(not task["done"], "listed task is still in flight")
            assert_true(
                task["finished_at"] is None, "in-flight task carries no finished_at yet"
            )

        ticker = next(
            (tk for tk in data["tickers"] if tk.get("label") == "_test_ticker"), None
        )
        assert_true(ticker is not None, f"ticker listed (got {data['tickers']!r})")
        if ticker is not None:
            assert_eq(ticker["seconds"], 60, "listed ticker carries its interval")
        print("  ✓ repld tasks listed the in-flight defer() and the @every ticker")

        b.exec("_test_ticker.cancel()")
        b.exec("tid2 = defer(asyncio.sleep(0), label='test-tasks-done')")

        # asyncio.sleep(0) finishes on the next loop tick, but finalize() runs
        # off that same tick — poll rather than assume it's done by the time
        # the dashboard round trip lands.
        deadline = time.monotonic() + 5
        done_task = None
        while time.monotonic() < deadline:
            out = subprocess.run(
                ["uv", "run", "--project", str(REPO), "repld", "tasks", "--json"],
                cwd=str(tmp),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            data = json.loads(out.stdout)
            done_task = next(
                (t for t in data["tasks"] if t.get("label") == "test-tasks-done"), None
            )
            if done_task is not None and done_task["done"]:
                break
            time.sleep(0.2)
        assert_true(
            done_task is not None and done_task["done"],
            f"quick deferred task finished (got {done_task!r})",
        )
        if done_task is not None:
            assert_true(
                done_task["finished_at"] is not None
                and done_task["finished_at"] >= done_task["started_at"],
                f"finished task carries a wall-clock finished_at (got {done_task!r})",
            )
        print(
            "  ✓ repld tasks carries finished_at (epoch seconds) once a task completes"
        )
    finally:
        b.close()


def _status_counts(tmp: Path) -> None:
    """`repld status --json --counts` fetches tasks_active/tickers for a
    sibling kernel too — absent (not 0) without the flag, since a reader
    needs to tell "idle" from "didn't ask"."""
    # Resolved: a kernel reports its realpath, and macOS's tempdir is a symlink (/var -> /private/var).
    sibling = Path(tempfile.mkdtemp(prefix="repld-status-counts-")).resolve()
    try:
        b = Bridge(sibling)
        try:
            b.handshake()
            b.exec(
                "import asyncio\n"
                "async def _slow():\n"
                "    await asyncio.sleep(5)\n"
                "defer(_slow(), label='sibling-task')\n"
            )
            b.exec("@every(60)\ndef _sibling_ticker():\n    return 'tick'\n")

            def _status(counts: bool) -> dict:
                argv = [
                    "uv",
                    "run",
                    "--project",
                    str(REPO),
                    "repld",
                    "status",
                    "--json",
                ]
                if counts:
                    argv.append("--counts")
                out = subprocess.run(
                    argv,
                    cwd=str(tmp),
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                assert_eq(
                    out.returncode,
                    0,
                    f"repld status {'--counts ' if counts else ''}exits 0",
                )
                body = json.loads(out.stdout)
                sib = next(
                    (s for s in body["siblings"] if s.get("cwd") == str(sibling)), None
                )
                assert_true(
                    sib is not None, f"sibling kernel listed (got {body['siblings']!r})"
                )
                return sib or {}

            bare = _status(counts=False)
            assert_true(
                "tasks_active" not in bare, "sibling counts absent without --counts"
            )

            counted = _status(counts=True)
            assert_eq(
                counted.get("tasks_active"),
                1,
                f"--counts read the sibling's task count (got {counted!r})",
            )
            assert_eq(
                counted.get("tickers"),
                1,
                f"--counts read the sibling's ticker count (got {counted!r})",
            )
            print(
                "  ✓ repld status --counts fetches a sibling's live task/ticker counts"
            )
        finally:
            b.close()
    finally:
        stop_kernel_at(sibling)
        shutil.rmtree(sibling, ignore_errors=True)


def _tasks_version_skew(tmp: Path) -> None:
    """A kernel predating `repld tasks` names itself in the error, not just
    "could not reach the dashboard" — `POST /api` answers an unknown method
    with HTTP 200 + a JSON-RPC error body (`dashboard._handle_api`), which
    a bare `None` would collapse into the same message as a genuinely
    unreachable dashboard. A real kernel's lock/hint files are needed to reach
    the round trip at all; only the RPC result is faked — `tasks_cmd._post_api`
    (the name `run_tasks` resolves) monkeypatched to whatever a 0.6.2 kernel's
    dashboard would answer for an unknown method."""
    from repld import paths, tasks_cmd

    b = Bridge(tmp)
    try:
        b.handshake()
        b.exec("1")  # force the lazy spawn so a lock/hint file exists

        real_post = tasks_cmd._post_api
        tasks_cmd._post_api = lambda lock, hint_path, method: {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32000, "message": "Unknown method: tasks"},
        }
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = tasks_cmd.run_tasks(["--socket", str(paths.socket_path(tmp))])
            assert_eq(rc, 1, "run_tasks reports failure on an old kernel")
            assert_true(
                "predates" in err.getvalue() and "repld restart" in err.getvalue(),
                "names the version skew, not a generic unreachable message "
                f"(got {err.getvalue()!r})",
            )
        finally:
            tasks_cmd._post_api = real_post
        print("  ✓ repld tasks names a pre-`tasks` kernel instead of 'could not reach'")
    finally:
        b.close()


def _concurrent_boots(tmp: Path) -> None:
    """Racing kernel boots in one project yield exactly one survivor."""
    procs = [
        subprocess.Popen(
            ["uv", "run", "--project", str(REPO), "repld", "--no-display"],
            cwd=str(tmp),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(3)
    ]
    try:
        # Wait for the losers to exit — an unresolved `uv run` on a slow box
        # would otherwise read as a surviving kernel.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and sum(p.poll() is None for p in procs) > 1:
            time.sleep(0.2)
        alive = [p for p in procs if p.poll() is None]
        assert_eq(len(alive), 1, "exactly one of three racing kernels survived")
        assert_true(
            all(p.returncode == 0 for p in procs if p.poll() is not None),
            "the losers exited 0",
        )
        # The lockfile pid is the kernel itself, not the `uv run` wrapper we hold.
        _wait_live_lock(tmp)
        print("  ✓ flock: three concurrent boots left exactly one kernel")
    finally:
        for p in procs:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


def _wait_live_lock(cwd: Path, timeout: float = 20.0) -> dict:
    """The lockfile once it names a running kernel.

    The losers exit on the flock, which the winner takes before it rewrites
    `kernel.lock`, so the file can still name the SIGKILLed predecessor.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            lock = _lock(cwd)
            os.kill(int(lock["pid"]), 0)
            return lock
        except OSError, KeyError, ValueError:
            time.sleep(0.1)
    raise AssertionError(f"no live kernel behind {lock_path_for(cwd)}")


def _log_renderer_covers_every_event() -> None:
    """`repld log` must render every event type the TUI can.

    log_cmd._render and display._render are deliberately separate — one is
    stateless plain-ANSI over capped records, the other is stateful and rich-
    aware — but that means a new events.Event member renders in the pane and
    silently degrades to a bare type name in `repld log`. This is the seam
    that catches it.
    """
    import dataclasses
    import typing

    from repld import events, log_cmd

    def _sample(annotation) -> object:
        """A value of roughly the right shape — renderers do format it."""
        s = str(annotation)
        if "float" in s:
            return 0.0
        if "int" in s:
            return 0
        if "dict" in s:
            return {}
        if "list" in s:
            return []
        return ""

    members = typing.get_args(events.Event)
    assert_true(len(members) >= 9, f"found {len(members)} Event members to check")
    for cls in members:
        rec = {"type": cls.__name__}
        rec.update({f.name: _sample(f.type) for f in dataclasses.fields(cls)})
        rendered = log_cmd._render(rec)
        assert_true(
            rendered != f"{log_cmd._DIM}{cls.__name__}{log_cmd._RESET}",
            f"log_cmd._render handles {cls.__name__} (fell through to the "
            "unknown-type fallback)",
        )
    print(f"  ✓ repld log renders all {len(members)} event types")


def phase_15_ephemeral_bridge(_kernel: Kernel) -> None:
    """`repld bridge --ephemeral` spawns eagerly and dies with the bridge.

    The default bridge is lazy (spawn on first real tool call) and leaves the
    kernel running for the next session to attach to. `--ephemeral` inverts
    both halves: the kernel is up before the first request — so even
    `initialize` itself answers from a live process, not the cache/static
    fallback `_try_bridge_intercept` would otherwise use — and its whole
    directory is gone the moment stdin closes, rather than sitting around for
    `state.sweep_dead_project_dirs` to find on some future boot.
    """
    from repld import paths, state

    tmp = Path(tempfile.mkdtemp(prefix="repld-ephemeral-"))
    ephemeral_root = paths.RUNTIME_DIR / "ephemeral"
    before = set(ephemeral_root.iterdir()) if ephemeral_root.is_dir() else set()
    # Only the socket/lock/flock/dashboard/events/cache set moves to a private
    # path — spawn.spawn_headless spawns with cwd=os.getcwd() regardless of
    # sock_path, so the kernel's *project* surface (./gists, repld_init.py,
    # .env, .venv binding) must resolve exactly as it does for the persistent
    # kernel. Proved with a real gist rather than just asserted from the spawn
    # code, since "the socket moved" is exactly the kind of change that looks
    # safe and silently isn't.
    (tmp / "gists").mkdir()
    (tmp / "gists" / "ephcheck.py").write_text(
        '"""Ephemeral-bridge cwd/gist regression check."""\n\nVALUE = 42\n'
    )
    try:
        b = Bridge(tmp, "--ephemeral")
        pid = None
        try:
            resp = _handshake(b)
            info = (
                resp["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]
                if b.mcp2
                else resp["result"]["serverInfo"]  # old framing, gone at the flip
            )
            assert_eq(
                info["name"], "repld", "ephemeral bridge answers from a live kernel"
            )

            after = set(ephemeral_root.iterdir()) if ephemeral_root.is_dir() else set()
            new_dirs = after - before
            assert_true(
                len(new_dirs) == 1,
                f"exactly one ephemeral dir created (got {new_dirs!r})",
            )
            ephemeral_dir = new_dirs.pop()
            lock_path = ephemeral_dir / "kernel.lock"
            assert_true(lock_path.exists(), "ephemeral kernel wrote its lockfile")
            pid = json.loads(lock_path.read_text())["pid"]
            assert_true(
                state.pid_alive(pid), "ephemeral kernel is a real, running process"
            )

            out = b.exec("print('alive in the one-off kernel')")
            assert_true(
                "alive in the one-off kernel" in out["result"]["content"][0]["text"],
                f"exec runs against the ephemeral kernel (got {out!r})",
            )

            out = b.exec("import repld; print(repld.socket_path())")
            assert_true(
                str(ephemeral_dir / "kernel.sock")
                in out["result"]["content"][0]["text"],
                f"socket_path() names the ephemeral socket, not the project's (got {out!r})",
            )

            out = b.exec("import ephcheck; print(ephcheck.VALUE)")
            assert_true(
                "42" in out["result"]["content"][0]["text"],
                f"./gists resolves for the ephemeral kernel too (got {out!r})",
            )
        finally:
            # Generous timeout: SIGKILLing the bridge mid-teardown would still
            # leave the kernel dying (SIGTERM is sent before the wait loop
            # that this timeout would interrupt), but there's no reason to
            # race it in a test that isn't asserting on that edge.
            b.close(timeout=10)

        assert_true(pid is not None, "reached the point of recording the kernel's pid")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and state.pid_alive(pid):
            time.sleep(0.1)
        assert_true(not state.pid_alive(pid), "ephemeral kernel died with its bridge")
        assert_true(not ephemeral_dir.exists(), "ephemeral directory reclaimed on exit")
        print(
            "  ✓ repld bridge --ephemeral: spawned eagerly, "
            "killed + reclaimed on stdin close"
        )

        # A bridge killed outright never runs `_teardown_ephemeral`; the kernel
        # must notice on its own (`kernel._watch_owner`) and reclaim its dir.
        before = set(ephemeral_root.iterdir()) if ephemeral_root.is_dir() else set()
        b = Bridge(tmp, "--ephemeral")
        try:
            _handshake(b)
            after = set(ephemeral_root.iterdir()) if ephemeral_root.is_dir() else set()
            (ephemeral_dir,) = after - before
            pid = json.loads((ephemeral_dir / "kernel.lock").read_text())["pid"]
            out = content_text(
                b.exec(
                    "from repld import tasks\n"
                    "print('bridge=', tasks.get(tasks.current_task_id())['origin'].peer_pid)"
                )
            )
            bridge_pid = int(out.split("bridge=", 1)[1].split()[0])
            os.kill(bridge_pid, signal.SIGKILL)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and (
                state.pid_alive(pid) or ephemeral_dir.exists()
            ):
                time.sleep(0.1)
            assert_true(
                not state.pid_alive(pid), "ephemeral kernel outlived a SIGKILLed bridge"
            )
            assert_true(not ephemeral_dir.exists(), "orphaned ephemeral dir reclaimed")
            print(
                "  ✓ --ephemeral kernel exits and reclaims its dir when its bridge is SIGKILLed"
            )
        finally:
            b.close(timeout=5)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def phase_15_headless(_kernel: Kernel) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="repld-headless-"))
    try:
        _front_cold_start()
        old_only(_autospawn_and_heal, tmp)  # its 2026-07-28 form is `_front_cold_start`
        _bridge_served_tools(tmp)
        _lazy_discovery_from_cache(tmp)
        _cold_jsonrpc_edges(tmp)
        old_only(_version_mismatch_cache_discarded, tmp)
        old_only(_cache_survives_reboot, tmp)
        old_only(_new_project_uses_global_cache)
        _bridge_tool_bypass_error(tmp)
        old_only(_inflight_never_stranded, tmp)  # 2026-07-28: `_lost_request_answered`
        _lost_request_answered(tmp)
        old_only(_targeted_push, tmp)
        _no_display_skips_queue(tmp)
        _event_log(tmp)
        _tasks_listing(tmp)
        _status_counts(tmp)
        _tasks_version_skew(tmp)
        _project_flags(tmp)
        _start_cmd(tmp)
        old_only(_session_rebind, tmp)  # SIGKILLs the kernel the cases above read back
        old_only(_rebind_prefers_nearest_bridge, tmp)
        old_only(_rebind_stops_at_own_claude, tmp)
        old_only(_deferred_rebind, tmp)
        old_only(_repeat_rebind_arms_nothing, tmp)
        old_only(_seat_pid_claim, tmp)
        old_only(_rebind_carries_owed_pushes, tmp)
        old_only(_rebind_carries_owed_pushes, tmp, True)
        old_only(_rebind_cmd, tmp)
        old_only(_id_collision_warning, tmp)
        old_only(_bg_inbox_fallback, tmp)
        mcp2_only(_inbox_for_every_kind, tmp)
        old_only(_push_state_broadcast)
        _log_renderer_covers_every_event()
        old_only(_bridge_reattaches_to_successor, tmp)
        old_only(_clean_stop_is_not_a_crash, tmp)
        old_only(_elicitation_cancelled_on_kernel_death, tmp)  # SIGKILLs the kernel
        stop_kernel_at(tmp)
        _concurrent_boots(tmp)
    finally:
        stop_kernel_at(tmp)
        shutil.rmtree(tmp, ignore_errors=True)
