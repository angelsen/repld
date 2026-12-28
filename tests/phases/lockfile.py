"""Phase 5: single-kernel flock mutex, repld_init.py bootstrap, state file modes."""

import json
import os
import shutil
import socket
import stat
import subprocess
import time
from pathlib import Path

from harness import REPO, Bridge, Kernel, assert_eq, assert_true, content_text


def _mode(p: Path) -> str:
    return oct(stat.S_IMODE(p.stat().st_mode))


def phase_5_permissions(kernel: Kernel) -> None:
    """Runtime state is unreadable to other users, on every platform.

    Under $XDG_RUNTIME_DIR this is belt-and-braces (/run/user/N is already
    0700), but the fallback is /tmp/repld-{uid}, where these modes are the only
    thing protecting spill files and the session registry. Enforced at
    RUNTIME_DIR so the assertion holds either way.
    """
    from repld import paths

    pid = json.loads(kernel.lock_path.read_text())["pid"]

    assert_eq(_mode(paths.RUNTIME_DIR), "0o700", f"{paths.RUNTIME_DIR} is 0700")

    session_file = paths.RUNTIME_DIR / "sessions" / f"{pid}.json"
    assert_true(session_file.exists(), f"session file exists ({session_file})")
    assert_eq(_mode(session_file), "0o600", "session file is 0600")

    spills = _live_spills(kernel)
    assert_true(spills, f"kernel {pid} wrote at least one spill file")
    for s in spills:
        assert_eq(_mode(s), "0o600", f"spill file {s.name} is 0600")

    print(f"  ✓ runtime state private: dir 0700, session + {len(spills)} spill(s) 0600")

    # The socket is the one node created by bind() rather than by open_private
    # / atomic_write_json, so it takes a umask to get the same mode with no
    # window — chmod-ing after the bind leaves it connectable in between.
    sock = paths.socket_path(kernel.cwd)
    assert_true(sock.is_socket(), f"kernel socket exists ({sock})")
    assert_eq(_mode(sock), "0o600", "IPC socket is 0600")
    assert_eq(_mode(kernel.lock_path), "0o600", "kernel.lock is 0600")
    assert_eq(_mode(paths.cache_for(sock)), "0o600", "kernel.cache is 0600")
    print("  ✓ socket + lock + cache all 0600, no post-create chmod window")


def _live_spills(kernel: Kernel) -> list[Path]:
    """Spill files of `kernel`, after a printing cell guarantees it has at least one."""
    from repld import paths

    b = Bridge(kernel.cwd)
    try:
        b.handshake()
        b.exec("print('phase 5 spill')")
    finally:
        b.close()
    pid = json.loads(kernel.lock_path.read_text())["pid"]
    return list(paths.RUNTIME_DIR.glob(f"{pid}-*.out"))


def _a_dead_pid() -> int:
    """A pid that is definitely not running, for the sweep sentinel."""
    from repld import state

    for candidate in range(4_000_000, 3_900_000, -1):
        if not state.pid_alive(candidate):
            return candidate
    raise RuntimeError("could not find a dead pid to test with")


def phase_5_zombie(_kernel: Kernel) -> None:
    """A zombie is not alive, however cheerfully os.kill(pid, 0) answers.

    Any parent that has not waited on a dead kernel leaves one. Counting it as
    alive has `repld stop` report a false timeout and keeps the boot sweep off
    its spill files.
    """
    import sys
    import time

    from repld import state

    if sys.platform not in ("linux", "darwin"):
        print("  ~ zombie check skipped (no zombie reading on this platform)")
        return
    proc = subprocess.Popen(["true"])  # exits immediately; deliberately not reaped
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not state._is_zombie(proc.pid):
            time.sleep(0.02)
        assert_true(state._is_zombie(proc.pid), "the unreaped child reads as a zombie")
        assert_true(
            os.kill(proc.pid, 0) is None,
            "os.kill(pid, 0) still succeeds for the zombie (the trap)",
        )
        assert_eq(state.pid_alive(proc.pid), False, "pid_alive() sees through it")
    finally:
        proc.wait()
    assert_eq(state.pid_alive(proc.pid), False, "still dead once reaped")
    print("  ✓ pid_alive: a zombie reads as dead, not alive")


def phase_5_proc_start(_kernel: Kernel) -> None:
    """A pid plus its start time names one process: a later holder of the pid is not it."""
    import sys

    from repld import state

    if sys.platform not in ("linux", "darwin"):
        print("  ~ start-time check skipped (no start-time reading on this platform)")
        return
    first = subprocess.Popen(["sleep", "30"])
    time.sleep(0.05)  # Linux's start time counts 10 ms ticks
    second = subprocess.Popen(["sleep", "30"])
    try:
        born = state.read_proc_start(first.pid)
        assert_true(born is not None, "a live process has a start time")
        assert_eq(state.read_proc_start(first.pid), born, "two reads of it agree")
        assert_true(
            state.read_proc_start(second.pid) != born,
            "a process started later reads differently",
        )
        assert_true(state.is_same_process(first.pid, born), "alive and the same")
        assert_true(
            not state.is_same_process(second.pid, born),
            "another process is not it, though alive",
        )
        assert_true(state.is_same_process(first.pid, None), "no start time: pid alone")
    finally:
        for proc in (first, second):
            proc.kill()
            proc.wait()
    assert_eq(state.read_proc_start(first.pid), None, "a reaped pid has none")
    assert_true(not state.is_same_process(first.pid, born), "and is nobody")
    print("  ✓ is_same_process: a pid is trusted only with its start time")


def phase_5_pid_strangers(_kernel: Kernel) -> None:
    """A stranger on the kernel's pid is never signalled, and a zombie owner never holds the owner watch."""
    import sys
    import tempfile
    import threading

    from repld import bridge, kernel, state

    if sys.platform not in ("linux", "darwin"):
        print("  ~ pid-stranger check skipped (no zombie reading on this platform)")
        return
    stranger = subprocess.Popen(["sleep", "30"])
    scratch = Path(tempfile.mkdtemp(prefix="repld-teardown-"))
    try:
        bridge._teardown_ephemeral(
            scratch / "kernel.sock", stranger.pid, "another-start"
        )
        assert_eq(stranger.poll(), None, "the teardown signalled no stranger")
        assert_true(not scratch.exists(), "and still reclaimed the directory")
    finally:
        stranger.kill()
        stranger.wait()
        shutil.rmtree(scratch, ignore_errors=True)

    owner = subprocess.Popen(["true"])  # exits immediately; deliberately not reaped
    stop = threading.Event()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not state._is_zombie(owner.pid):
            time.sleep(0.02)
        assert_true(state._is_zombie(owner.pid), "the unreaped owner is a zombie")
        kernel._watch_owner(owner.pid, stop)
        assert_true(
            stop.wait(5.0), "the owner watch stops for an owner that is a zombie"
        )
    finally:
        owner.wait()
    print(
        "  ✓ pid strangers: the teardown spares one, the owner watch is not held by a zombie"
    )


def phase_5_spawn_reaps(_kernel: Kernel) -> None:
    """A directly spawned kernel that exits is reaped while its spawner lives on."""
    import tempfile

    from repld import spawn

    with tempfile.TemporaryDirectory() as tmp:
        pidfile = Path(tmp) / "pid"
        assert_true(
            spawn._spawn_directly(["sh", "-c", f'echo $$ > "{pidfile}"'], Path(tmp)),
            "the stand-in kernel spawned",
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not (
            pidfile.exists() and pidfile.read_text().strip()
        ):
            time.sleep(0.02)
        pid = int(pidfile.read_text())
    # A bare `os.kill`, not `pid_alive`: only a reaped child stops answering it.
    reaped = False
    while time.monotonic() < deadline and not reaped:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            reaped = True
        else:
            time.sleep(0.02)
    assert_true(reaped, "the exited child left no zombie under its spawner")
    print("  ✓ spawn: a directly spawned kernel is reaped when it exits")


def phase_5_evict(_kernel: Kernel) -> None:
    """A live kernel reclaims its own spills; the boot sweep can't do it for it.

    `sweep_dead_pid_files` only touches files a *dead* pid owns, so a kernel
    meant to run for weeks has to unlink its own — one file per output-producing
    cell, in tmpfs. Evicting the task entry without the unlink would make them
    unreclaimable until the process exits.
    """
    import time

    from repld import tasks

    task_id, task = tasks.new_task()
    tasks._open_spill(task, task_id).write("evict me")
    spill = Path(task["spill_path"])
    assert_true(spill.is_file(), f"spill written ({spill.name})")

    tasks.finalize(task_id)
    tasks._prune_spill_files()
    assert_true(spill.is_file(), "a just-finished task keeps its spill")
    assert_true(tasks.get(task_id) is not None, "and keeps its registry entry")

    # Backdate past the retention window rather than sleeping an hour.
    task["done_at"] = time.monotonic() - tasks._EVICT_AGE - 1
    tasks._prune_spill_files()
    assert_eq(tasks.get(task_id), None, "evicted task entry dropped")
    assert_true(not spill.exists(), "evicted task's spill file unlinked")

    print(f"  ✓ spill eviction: entry + file reclaimed after {tasks._EVICT_AGE:.0f}s")


def phase_5_orphans(_kernel: Kernel) -> None:
    """The same bound applies to runtime files that never get a task entry.

    `spill_text` (oversized resource reads, big browser tool responses) and
    `Tab.screenshot` both write `{pid}-…` into RUNTIME_DIR without going through
    the task registry, so `_prune_spill_files`'s loop cannot see them and the
    boot sweep only collects *dead* pids. They used to live as long as the
    kernel did.
    """
    import os
    import time

    from repld import paths, tasks

    paths.ensure_runtime_dir()
    mine = os.getpid()
    stale = paths.RUNTIME_DIR / f"{mine}-network-deadbeef.out"
    fresh = paths.RUNTIME_DIR / f"{mine}-screenshot-9222-abc-1700000000.png"
    stale.write_text("an old resource spill")
    fresh.write_bytes(b"a screenshot taken just now")
    old = time.time() - tasks._EVICT_AGE - 60
    os.utime(stale, (old, old))

    # A live task whose spill file is old on disk but whose entry is young: the
    # registry owns its lifetime, and the sweep must not race it.
    task_id, task = tasks.new_task()
    tasks._open_spill(task, task_id).write("still owned")
    owned = Path(task["spill_path"])
    os.utime(owned, (old, old))

    try:
        tasks._prune_spill_files()
        assert_true(not stale.exists(), "orphaned resource spill reclaimed")
        assert_true(fresh.exists(), "a young orphan is left alone")
        assert_true(owned.is_file(), "a live task's spill survives on age alone")
    finally:
        for p in (stale, fresh, owned):
            p.unlink(missing_ok=True)
        tasks._tasks.pop(task_id, None)

    print(f"  ✓ orphan sweep: untracked {mine}-* files reclaimed at _EVICT_AGE")


def phase_5_sweep(kernel: Kernel) -> None:
    """A booting kernel reclaims what dead kernels left in RUNTIME_DIR.

    Nothing runs on the way out of a SIGKILL, so per-process scratch (task
    spills, resource spills, screenshots) can only be collected by whoever
    boots next. It is all named `{pid}-…` so one liveness check covers it.
    """
    import tempfile as _tmp

    from repld import paths

    dead = _a_dead_pid()
    sentinels = [
        paths.RUNTIME_DIR / f"{dead}-sweeptest.out",
        paths.RUNTIME_DIR / f"{dead}-screenshot-9222-abc123-1700000000.png",
    ]
    for s in sentinels:
        s.write_text("stale")
    forward = paths.RUNTIME_DIR / f"{dead}-fwd-sweeptest.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(forward))
    sentinels.append(forward)

    live_pid = json.loads(kernel.lock_path.read_text())["pid"]
    live_spills = set(_live_spills(kernel))
    assert_true(live_spills, f"live kernel {live_pid} has spills to protect")

    tmp = Path(_tmp.mkdtemp(prefix="repld-sweep-"))
    try:
        fresh = Kernel(tmp)
        try:
            for s in sentinels:
                assert_true(not s.exists(), f"swept dead pid's {s.name}")
            survivors = set(paths.RUNTIME_DIR.glob(f"{live_pid}-*.out"))
            assert_true(
                live_spills <= survivors,
                f"live kernel {live_pid}'s own spills untouched by the sweep",
            )
        finally:
            fresh.stop()
    finally:
        for s in sentinels:
            s.unlink(missing_ok=True)
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"  ✓ boot sweep: dropped dead pid {dead}'s files, kept the live kernel's")


def phase_5_project_sweep(kernel: Kernel) -> None:
    """A booting kernel reclaims a dead kernel's whole PROJECTS_DIR/<slug>/, too.

    `phase_5_sweep` covers the flat `{pid}-*` files in RUNTIME_DIR;
    `sweep_dead_pid_files` never reached the per-project directory sitting
    one level up, so a SIGKILLed kernel's whole socket/lock/flock/dashboard/
    events/cache set piled up under PROJECTS_DIR forever. Same shape as that
    test: a synthetic dead-pid project dir, plus a lock-less one standing in
    for a kernel mid-boot (flock taken, `kernel.lock` not written yet) —
    which must be left alone, not swept as if it were abandoned.

    The booting kernel's own directory carries a dead pid's `kernel.lock` as
    well, as after a SIGKILL: the sweep must not unlink the flock that kernel
    holds, or the next boot takes a fresh one and runs beside it.
    """
    import tempfile as _tmp

    from repld import paths, state

    dead = _a_dead_pid()
    dead_dir = paths.PROJECTS_DIR / "sweeptest-deadbeef"
    dead_dir.mkdir(parents=True, exist_ok=True)
    (dead_dir / "kernel.lock").write_text(json.dumps({"pid": dead}))

    no_lock_dir = paths.PROJECTS_DIR / "sweeptest-nolock"
    no_lock_dir.mkdir(parents=True, exist_ok=True)

    live_dir = paths.project_dir(kernel.cwd)
    live_pid = json.loads(kernel.lock_path.read_text())["pid"]

    tmp = Path(_tmp.mkdtemp(prefix="repld-projsweep-"))
    own_flock = paths.flock_for(paths.socket_path(tmp))
    own_flock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    paths.lock_for(paths.socket_path(tmp)).write_text(json.dumps({"pid": dead}))
    try:
        fresh = Kernel(tmp)
        try:
            contender = state.acquire_lock(own_flock)
            if contender is not None:
                os.close(contender)
            assert_true(
                contender is None,
                "a kernel booted over a dead predecessor's lock still holds the flock",
            )
            assert_true(
                not dead_dir.exists(), "dead kernel's whole project dir reclaimed"
            )
            assert_true(
                no_lock_dir.exists(), "a lock-less dir (mid-boot lookalike) left alone"
            )
            assert_true(
                live_dir.exists(), "the live kernel's own project dir untouched"
            )
            assert_eq(
                json.loads(kernel.lock_path.read_text())["pid"],
                live_pid,
                "live kernel's lockfile intact",
            )
        finally:
            fresh.stop()
    finally:
        shutil.rmtree(dead_dir, ignore_errors=True)
        shutil.rmtree(no_lock_dir, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)

    print(
        "  ✓ boot sweep: dead kernel's whole project dir reclaimed, "
        "lock-less + live dirs kept"
    )


def phase_5(kernel: Kernel) -> None:
    """A second kernel in the same cwd loses the flock and stands down."""
    before = json.loads(kernel.lock_path.read_text())
    env = os.environ.copy()
    proc = subprocess.run(
        ["uv", "run", "--project", str(REPO), "repld", "--no-display"],
        cwd=str(kernel.cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
        check=False,
    )
    # Exit 0, not an error: a racing bridge should just use the incumbent.
    assert_eq(proc.returncode, 0, "second kernel exits 0")
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert_true(
        "already running" in combined,
        f"second-kernel notice mentions 'already running' (got: {combined!r})",
    )
    after = json.loads(kernel.lock_path.read_text())
    assert_eq(after["pid"], before["pid"], "winner's lockfile left intact")
    print("  ✓ flock mutex: second kernel stood down, incumbent untouched")


def phase_5_boot_failure(_kernel: Kernel) -> None:
    """A kernel that dies during boot says so on the real stderr.

    `install_tee()` runs partway through boot and `_Tee.write` never touches
    the underlying stream, so everything after it goes to the event log only —
    and there is no display thread yet to render it. A boot failure therefore
    used to be a completely silent exit 1. An over-long `--socket` is the
    cheapest deterministic way to fail past that point: AF_UNIX paths cap at
    ~108 bytes, and the bind happens in `_start_services`, well after the tee.
    """
    import sys as _sys
    import tempfile as _tmp

    tmp = Path(_tmp.mkdtemp(prefix="repld-bootfail-"))
    try:
        too_long = tmp / ("d" * 120) / "kernel.sock"
        too_long.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["REPLD_BOUND"] = "1"  # don't re-exec; this is about the boot path
        r = subprocess.run(
            [_sys.executable, "-m", "repld", "--socket", str(too_long), "--no-display"],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=tmp,
            env=env,
            check=False,
        )
        assert_true(r.returncode != 0, "a failed boot exits non-zero")
        assert_true(
            "kernel failed to start" in r.stderr,
            f"stderr names the failure (got {r.stderr[-400:]!r})",
        )
        assert_true(
            "AF_UNIX path too long" in r.stderr,
            f"...and carries the traceback (got {r.stderr[-400:]!r})",
        )
        print("  ✓ boot failure reaches the terminal instead of exiting silently")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _repld(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", "--project", str(REPO), "repld", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _exec(tmp: Path, code: str) -> str:
    return _repld(tmp, "exec", code).stdout.strip()


def phase_5_init(_kernel: Kernel) -> None:
    """repld_init.py is auto-detected — by *every* kernel for the project.

    The flag it replaced only ever fired for a hand-started kernel that won
    the flock, which since lazy spawn is the rare case: the kernel Claude Code
    talks to is spawned by the bridge, and `repld restart` respawns it. Neither
    could carry an argument, so a project's bootstrap silently vanished.
    """
    import tempfile as _tmp

    tmp = Path(_tmp.mkdtemp(prefix="repld-init-"))
    try:
        (tmp / "repld_init.py").write_text(
            "import asyncio\n"
            "X = 42\n"
            "async def _bg():\n"
            "    await asyncio.sleep(0.05)\n"
            "await asyncio.sleep(0)\n"
            "bg = asyncio.create_task(_bg())\n"
            "print('bootstrap loaded, X=', X)\n"
        )

        # 1. Hand-started kernel, no flags — the file is found by convention.
        k = Kernel(tmp)
        try:
            b = Bridge(tmp)
            try:
                b.handshake()
                resp = b.exec("print(X)")
                content = content_text(resp)
                assert_true(
                    "42" in content,
                    f"repld_init.py's X=42 visible in __main__ (got {content!r})",
                )
            finally:
                b.close()
            log = _repld(tmp, "log", "-n", "200").stdout
            assert_true(
                "repld_init.py loaded" in log and "repld_init.py raised" not in log,
                "a clean bootstrap pushes init_loaded",
            )
            print("  ✓ repld_init.py auto-detected on a hand-started kernel")

            # 2. The regression guard: `repld restart` goes through
            #    spawn.spawn_headless, which is the path that used to lose the
            #    bootstrap entirely (its argv carries --no-display and nothing
            #    else). Same path the bridge's lazy spawn takes.
            rc = _repld(tmp, "restart")
            assert_eq(rc.returncode, 0, f"repld restart exits 0 (stderr: {rc.stderr})")
            assert_true(
                "42" in _exec(tmp, "print(X)"),
                "bootstrap re-ran on the respawned kernel",
            )
            print("  ✓ repld_init.py re-ran on a kernel spawned by `repld restart`")
        finally:
            _repld(tmp, "stop")
            k.stop()

        # 3. A bootstrap that raises must leave a *live* kernel — that is the
        #    state you fix it from. Killing boot would remove the thing that
        #    can run the fix.
        (tmp / "repld_init.py").write_text(
            "X = 1\nraise RuntimeError('intentional bootstrap boom')\n"
        )
        k = Kernel(tmp)
        try:
            assert_true(
                "alive" in _exec(tmp, "print('alive')"),
                "kernel still answers after a raising bootstrap",
            )
            log = _repld(tmp, "log", "-n", "200").stdout
            assert_true(
                "intentional bootstrap boom" in log,
                "the bootstrap traceback reached the event log",
            )
            assert_true(
                "repld_init.py raised:" in log and "repld_init.py loaded" not in log,
                "a raise pushes init_error, not init_loaded",
            )
            # Bindings made before the raise survive — it's a normal cell.
            assert_true("1" in _exec(tmp, "print(X)"), "pre-raise bindings kept")
            print("  ✓ a raising repld_init.py leaves the kernel up, error on channel")
        finally:
            k.stop()

        # 4. No file at all — nothing to detect, boot unaffected.
        (tmp / "repld_init.py").unlink()
        k = Kernel(tmp)
        try:
            assert_true("ok" in _exec(tmp, "print('ok')"), "kernel boots with no file")
            print("  ✓ no repld_init.py → clean boot")
        finally:
            k.stop()

        # 5. A tool gist the bootstrap writes is in the boot-time kernel.cache.
        _init_tool_cached(tmp)

        _init_guide_example(tmp)
        _stdlib_named_files(tmp)
        _stdlib_copy_wins(tmp)
        _shadowed_gist_named(tmp)
        _peer_start_shadowed(tmp)

        # 6. The flag is gone, not silently ignored.
        rc = _repld(tmp, "--init", "repld_init.py")
        assert_true(rc.returncode != 0, "--init is rejected, not accepted as a no-op")
        assert_true(
            "--init" in rc.stderr,
            f"argparse names the removed flag (got {rc.stderr!r})",
        )
        print("  ✓ --init removed: rejected by argparse rather than ignored")

        # 6. The first exec must not race the bootstrap. The socket binds
        #    before repld_init.py runs, so a caller that connects the instant
        #    the lockfile appears used to reach a bare __main__ and get a
        #    NameError for anything the bootstrap defines.
        (tmp / "repld_init.py").write_text(
            "import time\ntime.sleep(2)\nSLOW = 'bootstrap finished'\n"
        )
        k = Kernel(tmp)
        try:
            out = _exec(tmp, "print(SLOW)")
            assert_true(
                "bootstrap finished" in out,
                f"first exec waits for a slow bootstrap (got {out!r})",
            )
            print("  ✓ exec waits for the bootstrap instead of racing it")
        finally:
            k.stop()

        # 6b. …and so must a gist tool, which is the *other* thing that lazily
        #     spawns a kernel. It has no deferral to degrade into — it answers
        #     inline or not at all — so the wait can't live where exec's does.
        #     No Kernel(tmp) here: the bridge does the spawning, which is the shape
        #     that actually arrives before a bootstrap has run.
        (tmp / "gists").mkdir(exist_ok=True)
        (tmp / "gists" / "bootstate.py").write_text(
            '"""Reads what the project bootstrap put in __main__."""\n'
            "\n"
            "def _tool_boot_state() -> str:\n"
            '    """Report the bootstrap-set value."""\n'
            "    import __main__\n"
            '    return getattr(__main__, "SLOW", "MISSING")\n'
        )
        b = Bridge(tmp)
        try:
            b.handshake()
            # Generous: this call pays for the lazy spawn *and* the 2s
            # bootstrap it now has to wait through.
            resp = b.call(
                "tools/call",
                {"name": "boot_state", "arguments": {}},
                timeout=60.0,
            )
            content = content_text(resp)
            assert_true(
                "bootstrap finished" in content,
                f"gist tool waits for a slow bootstrap (got {content!r})",
            )
            print("  ✓ a gist tool waits for the bootstrap too, not just exec")
        finally:
            b.close()
            _repld(tmp, "stop")
        shutil.rmtree(tmp / "gists", ignore_errors=True)

        # 7. A bootstrap that raises must still release exec — a kernel nobody
        #    can run code in is a kernel nobody can repair.
        (tmp / "repld_init.py").write_text("raise RuntimeError('boom')\n")
        k = Kernel(tmp)
        try:
            assert_true(
                "alive" in _exec(tmp, "print('alive')"),
                "exec is released even when the bootstrap raised",
            )
            print("  ✓ a failed bootstrap still releases exec")
        finally:
            k.stop()

        # 8. `.env` is read once at boot; load_dotenv() is how a value written
        #    afterwards gets picked up.
        (tmp / "repld_init.py").unlink()
        (tmp / ".env").write_text("PHASE5_LATE=\n")
        k = Kernel(tmp)
        try:
            assert_eq(
                _exec(tmp, "import os; print(repr(os.environ['PHASE5_LATE']))"),
                "''",
                "empty value captured at boot",
            )
            (tmp / ".env").write_text("PHASE5_LATE=real\n")
            # No-override means the empty capture wins until it is cleared —
            # the trap the docstring calls out.
            out = _exec(
                tmp,
                "from repld import load_dotenv\n"
                "import os\n"
                "load_dotenv()\n"
                "print('still:', repr(os.environ['PHASE5_LATE']))\n"
                "os.environ.pop('PHASE5_LATE', None)\n"
                "load_dotenv()\n"
                "print('now:', repr(os.environ['PHASE5_LATE']))",
            )
            assert_true(
                "still: ''" in out, f"load_dotenv does not override (got {out!r})"
            )
            assert_true("now: 'real'" in out, f"cleared then reloaded (got {out!r})")
            print("  ✓ load_dotenv() re-reads .env; no-override rule holds")
        finally:
            k.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _init_guide_example(tmp: Path) -> None:
    """The `repld_init.py` example `GUIDE_EXEC` teaches boots a hand-started and a `repld start` kernel alike:
    `init_loaded`, one task labelled `server` in `repld tasks`, and `runner` its id, a str."""
    from repld import help as help_mod

    lines = help_mod.GUIDE_EXEC.splitlines()
    start = next(
        i
        for i, line in enumerate(lines)
        if "boot your service inside the kernel" in line
    )
    end = next(i for i in range(start, len(lines)) if lines[i] and lines[i][:2] != "  ")
    (tmp / "repld_init.py").write_text(
        "\n".join(line.removeprefix("  ") for line in lines[start:end]) + "\n"
    )
    (tmp / "myapp").mkdir()
    (tmp / "myapp" / "__init__.py").write_text("")
    (tmp / "myapp" / "server.py").write_text(
        "import asyncio\n\n\n"
        "class App:\n"
        "    async def start(self) -> None:\n"
        "        while True:\n"
        "            await asyncio.sleep(0.1)\n\n\n"
        "def create_app() -> App:\n"
        "    return App()\n"
    )
    try:
        k = Kernel(tmp)
        try:
            _check_guide_example(tmp, "hand-started")
        finally:
            k.stop()
        started = _repld(tmp, "start")
        assert_eq(started.returncode, 0, f"repld start ({started.stderr!r})")
        try:
            _check_guide_example(tmp, "repld start")
        finally:
            _repld(tmp, "stop")
        print(
            "  ✓ GUIDE_EXEC's repld_init.py example boots its server as a task, "
            "hand-started and under repld start"
        )
    finally:
        shutil.rmtree(tmp / "myapp", ignore_errors=True)
        (tmp / "repld_init.py").unlink()


def _check_guide_example(tmp: Path, how: str) -> None:
    """The guide's bootstrap ran clean in the kernel up at *tmp*, started *how*."""
    ran = _repld(tmp, "exec", "print(type(runner).__name__)")
    assert_eq(ran.stdout.strip(), "str", f"{how}: runner is a str ({ran.stderr!r})")
    log = _repld(tmp, "log", "-n", "200").stdout
    assert_true(
        "repld_init.py loaded" in log and "repld_init.py raised" not in log,
        f"{how}: the guide's example pushes init_loaded ({log[-500:]!r})",
    )
    listed = json.loads(_repld(tmp, "tasks", "--json").stdout)["tasks"]
    assert_eq(
        [t["label"] for t in listed if t["label"]],
        ["server"],
        f"{how}: one task, labelled server",
    )


def _stdlib_named_files(tmp: Path) -> None:
    """A project holding `pydoc.py`, `traceback.py` and `shutil.py` boots hand-started and under `repld start`,
    while user code still imports the project's `calendar.py` and `mymod`."""
    shadows = ("pydoc", "traceback", "shutil")
    for name in shadows:
        (tmp / f"{name}.py").write_text(f"raise SystemExit('SHADOWED {name}')\n")
    (tmp / "calendar.py").write_text("WHOSE = 'project'\n")
    (tmp / "mymod.py").write_text("Y = 1\n")
    probe = "import calendar, mymod; print(calendar.WHOSE, mymod.Y)"
    try:
        k = Kernel(tmp)
        try:
            ran = _repld(tmp, "exec", probe)
            assert_eq(ran.stdout.strip(), "project 1", f"hand-started ({ran.stderr!r})")
        finally:
            k.stop()
        started = _repld(tmp, "start")
        assert_eq(started.returncode, 0, f"repld start ({started.stderr!r})")
        try:
            ran = _repld(tmp, "exec", probe)
            assert_eq(ran.stdout.strip(), "project 1", f"repld start ({ran.stderr!r})")
        finally:
            _repld(tmp, "stop")
        print(
            "  ✓ a project pydoc.py/traceback.py/shutil.py boots hand-started and "
            "under repld start; calendar.py and mymod still import from the project"
        )
    finally:
        for name in (*shadows, "calendar", "mymod"):
            (tmp / f"{name}.py").unlink()


def _stdlib_copy_wins(tmp: Path) -> None:
    """A project `pydoc.py` that imports cleanly boots the kernel, and a cell's `import pydoc` gets the stdlib's copy."""
    (tmp / "pydoc.py").write_text("WHOSE = 'project'\n")
    try:
        k = Kernel(tmp)
        try:
            ran = _repld(tmp, "exec", "import pydoc; print(hasattr(pydoc, 'WHOSE'))")
            assert_eq(
                ran.stdout.strip(), "False", f"stdlib pydoc wins ({ran.stderr!r})"
            )
        finally:
            k.stop()
        print(
            "  ✓ a harmless project pydoc.py boots; a cell's import pydoc is the stdlib's"
        )
    finally:
        (tmp / "pydoc.py").unlink()


def _shadowed_gist_named(tmp: Path) -> None:
    """A tool gist whose import hits a project `calendar.py` is left out of the tools and named in the
    instructions with the reason and that file: one raising `SystemExit` no longer ends the boot, and a
    harmless one lacking `timegm` no longer drops the gist without a word."""
    from repld import paths

    shadow = tmp / "calendar.py"
    (tmp / "gists").mkdir(exist_ok=True)
    (tmp / "gists" / "calshadow.py").write_text(
        '"""Smoketest gist: imports the stdlib calendar."""\n\n'
        "from calendar import timegm\n\n\n"
        "def _tool_calshadow() -> str:\n"
        '    """Never listed."""\n'
        "    return str(timegm)\n"
    )
    cache = paths.cache_for(paths.socket_path(tmp))
    cases = {
        "raise SystemExit('SHADOWED calendar')\n": "SystemExit: SHADOWED calendar",
        "WHOSE = 'project'\n": "ImportError: cannot import name 'timegm'",
    }
    try:
        for source, reason in cases.items():
            shadow.write_text(source)
            cache.unlink(missing_ok=True)
            k = Kernel(tmp)
            try:
                assert_eq(_exec(tmp, "print('up')"), "up", f"kernel up ({reason})")
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and not cache.exists():
                    time.sleep(0.2)
                cached = json.loads(cache.read_text())
                said = cached["instructions"]
                assert_true(
                    f"calshadow ({reason}" in said
                    and f"; {tmp / 'gists' / 'calshadow.py'})" in said
                    and str(shadow) in said,
                    f"the instructions name calshadow, {reason!r} first, then its file, and {shadow} ({said[:600]!r})",
                )
                assert_true(
                    "calshadow" not in {t["name"] for t in cached["tools"]},
                    "calshadow serves no tool",
                )
            finally:
                k.stop()
        print(
            "  ✓ a gist a project calendar.py breaks (SystemExit or a missing name) is named "
            "in the instructions with the reason and the file; the kernel boots"
        )
    finally:
        shadow.unlink()
        shutil.rmtree(tmp / "gists", ignore_errors=True)


def _peer_start_shadowed(tmp: Path) -> None:
    """`peers.get(B, start=True)` from a kernel in A starts B's kernel when both hold a raising `pydoc.py`,
    `traceback.py` and `shutil.py`, and B's `mymod` imports the stdlib's `pydoc`."""
    import pydoc

    a, b = tmp / "peerA", tmp / "peerB"
    for d in (a, b):
        d.mkdir()
        for name in ("pydoc", "traceback", "shutil"):
            (d / f"{name}.py").write_text(f"raise SystemExit('SHADOWED {name}')\n")
    (b / "mymod.py").write_text(
        "def who():\n    import pydoc\n    return [__file__, pydoc.__file__]\n"
    )
    cell = (
        "import json\n"
        f"print(json.dumps(await peers.get({str(b)!r}, start=True).call('mymod.who')))"
    )
    try:
        k = Kernel(a)
        try:
            ran = _repld(a, "exec", cell)
            lines = ran.stdout.strip().splitlines()
            assert_true(lines, f"the peer call printed ({ran.stdout!r} {ran.stderr!r})")
            mod, doc = json.loads(lines[-1])
            assert_eq(
                os.path.realpath(mod),
                os.path.realpath(b / "mymod.py"),
                "B's own mymod ran",
            )
            assert_eq(
                os.path.realpath(doc),
                os.path.realpath(pydoc.__file__),
                "B's mymod got the stdlib pydoc",
            )
        finally:
            _repld(b, "stop")
            k.stop()
        print(
            "  ✓ peers start=True brings up a kernel in a project shadowing "
            "pydoc/traceback/shutil, from a caller shadowing them too"
        )
    finally:
        shutil.rmtree(a, ignore_errors=True)
        shutil.rmtree(b, ignore_errors=True)


def _init_tool_cached(tmp: Path) -> None:
    """`kernel.cache` is written after the bootstrap, so a `_tool_*` gist that
    `repld_init.py` creates is listed for the next bridge's discovery. The
    poller's baseline postdates the bootstrap, so only the boot write can put
    it there."""
    from repld import paths

    (tmp / "repld_init.py").write_text(
        "from pathlib import Path\n"
        "Path('gists').mkdir(exist_ok=True)\n"
        "Path('gists/init_made.py').write_text(\n"
        '    \'"""Made by the bootstrap."""\\n\\n\'\n'
        "    'def _tool_init_made() -> str:\\n'\n"
        '    \'    """Created at boot."""\\n\'\n'
        "    '    return \"x\"\\n'\n"
        ")\n"
    )
    cache = paths.cache_for(paths.socket_path(tmp))
    cache.unlink(missing_ok=True)
    k = Kernel(tmp)
    try:
        deadline = time.monotonic() + 15
        names: set[str] = set()
        while time.monotonic() < deadline and "init_made" not in names:
            if cache.exists():
                names = {t["name"] for t in json.loads(cache.read_text())["tools"]}
            time.sleep(0.2)
        assert_true(
            "init_made" in names,
            f"kernel.cache lists the bootstrap-created tool (got {sorted(names)!r})",
        )
        print("  ✓ kernel.cache lists a tool gist created by repld_init.py")
    finally:
        k.stop()
        shutil.rmtree(tmp / "gists", ignore_errors=True)


def phase_5_search_dir(_kernel: Kernel) -> None:
    """gists.add_search_dir() — a third gist-search tier wired in from
    repld_init.py, e.g. for a Claude Code plugin's bundled gists.
    """
    import tempfile as _tmp
    import time

    tmp = Path(_tmp.mkdtemp(prefix="repld-searchdir-")).resolve()
    extra = Path(_tmp.mkdtemp(prefix="repld-searchdir-extra-"))
    try:
        (extra / "plugin_math.py").write_text("def add(a, b):\n    return a + b\n")
        (extra / "plugin_a.py").write_text(
            "from plugin_b import VALUE\nRESULT = VALUE * 2\n"
        )
        (extra / "plugin_b.py").write_text("VALUE = 21\n")
        (tmp / "repld_init.py").write_text(
            "from pathlib import Path\n"
            "from repld import gists\n"
            f"gists.add_search_dir(Path({str(extra)!r}))\n"
        )

        k = Kernel(tmp)
        try:
            out = _exec(tmp, "import plugin_math; print(plugin_math.add(2, 3))")
            assert_true(
                "5" in out, f"a gist in the extra dir is importable (got {out!r})"
            )
            print("  ✓ add_search_dir() makes a gist in the extra dir importable")

            out = _exec(tmp, "import plugin_a; print(plugin_a.RESULT)")
            assert_true(
                "42" in out,
                f"cross-import between extra-dir gists resolved (got {out!r})",
            )
            print("  ✓ cross-imports between extra-dir gists resolve")

            time.sleep(0.05)
            (extra / "plugin_b.py").write_text("VALUE = 100\n")
            out = _exec(tmp, "import plugin_a; print(plugin_a.RESULT)")
            assert_true(
                "200" in out,
                f"editing plugin_b reloads plugin_a's `from plugin_b import` (got {out!r})",
            )
            print("  ✓ an edit to a gist reloads the gists that did `from` it")

            out = _exec(
                tmp,
                "from repld import gists\n"
                f"print({str(extra)!r} in [str(d) for d in gists.search_dirs()])",
            )
            assert_true(
                "True" in out, f"search_dirs() lists the extra dir (got {out!r})"
            )
            out = _exec(
                tmp, "from repld import gists\nprint(gists.resolve('plugin_math'))"
            )
            assert_true(
                str(extra / "plugin_math.py") in out,
                f"resolve() names the extra dir's file (got {out!r})",
            )
            print("  ✓ search_dirs()/resolve() expose the extra tier for debugging")

            # mtime-reload: _GistFinder/_check_reload apply to _installed_dirs
            # uniformly, so the extra dir gets the same auto-reload as
            # ./gists — an edit under the running kernel must not go stale.
            time.sleep(0.05)  # ensure the mtime actually advances
            (extra / "plugin_math.py").write_text("def add(a, b):\n    return 999\n")
            out = _exec(tmp, "import plugin_math; print(plugin_math.add(2, 3))")
            assert_true("999" in out, f"edit picked up without restart (got {out!r})")
            print("  ✓ mtime-reload applies to the extra dir, same as local/global")

            # A new shadow in a higher-precedence dir wins on the next import:
            # `_check_reload` drops the module it was shadowing.
            (tmp / "gists").mkdir(exist_ok=True)
            (tmp / "gists" / "plugin_math.py").write_text(
                "def add(a, b):\n    return 'local'\n"
            )
            out = _exec(
                tmp,
                "import plugin_math\n"
                "from repld import gists\n"
                "print('resolve:', gists.resolve('plugin_math'))\n"
                "print('cached:', plugin_math.__file__)\n"
                "print('value:', plugin_math.add(2, 3))",
            )
            local = tmp / "gists" / "plugin_math.py"
            assert_true(
                f"resolve: {local}" in out,
                f"resolve() names the new shadow (got {out!r})",
            )
            assert_true(
                f"cached: {local}" in out,
                f"the next import loads the shadow, not the old file (got {out!r})",
            )
            assert_true(
                "value: local" in out,
                f"and serves the shadow's value without a restart (got {out!r})",
            )
            print("  ✓ a new shadow in a higher-precedence dir wins on the next import")

            _check_load(tmp, extra, local)
        finally:
            k.stop()
            (tmp / "gists" / "plugin_math.py").unlink(missing_ok=True)

        # Shadowing: install() puts local before global; add_search_dir()
        # appends after both, so a project's own gist of the same name wins
        # over one shipped by a plugin. Needs a *fresh* kernel — _check_reload
        # only re-checks a cached module's own recorded path for a newer
        # mtime, it never re-walks _installed_dirs for a higher-precedence
        # file appearing after the name was already imported once.
        (tmp / "gists").mkdir(exist_ok=True)
        (tmp / "gists" / "plugin_math.py").write_text(
            "def add(a, b):\n    return 'local'\n"
        )
        k = Kernel(tmp)
        try:
            out = _exec(tmp, "import plugin_math; print(plugin_math.add(2, 3))")
            assert_true("local" in out, f"./gists shadows the extra dir (got {out!r})")
            assert_true(
                f"shadows {extra / 'plugin_math.py'}" in out,
                f"the import names the hidden copy (got {out!r})",
            )
            print("  ✓ a local gist of the same name shadows the extra dir")
        finally:
            k.stop()
            shutil.rmtree(tmp / "gists", ignore_errors=True)

        # A missing search dir (plugin uninstalled or moved) warns and boots
        # anyway — a bad path from the project's own bootstrap must not be
        # why the kernel won't come up.
        gone = extra / "does-not-exist"
        (tmp / "repld_init.py").write_text(
            "from pathlib import Path\n"
            "from repld import gists\n"
            f"gists.add_search_dir(Path({str(gone)!r}))\n"
        )
        k = Kernel(tmp)
        try:
            assert_true(
                "alive" in _exec(tmp, "print('alive')"),
                "kernel still boots when the search dir is missing",
            )
            log = _repld(tmp, "log", "-n", "200").stdout
            assert_true(
                "does not exist" in log and str(gone) in log,
                f"missing search dir warns rather than failing silently (got {log!r})",
            )
            print("  ✓ a missing search dir warns instead of failing boot")
        finally:
            k.stop()

        # Idempotent: repld_init.py runs on every boot, so a repeat call with
        # the same path must not duplicate the sys.path entry or reorder it.
        (tmp / "repld_init.py").write_text(
            "from pathlib import Path\n"
            "from repld import gists\n"
            f"gists.add_search_dir(Path({str(extra)!r}))\n"
            f"gists.add_search_dir(Path({str(extra)!r}))\n"
        )
        k = Kernel(tmp)
        try:
            out = _exec(
                tmp,
                "from repld import gists\n"
                f"print([str(d) for d in gists.search_dirs()].count({str(extra)!r}))",
            )
            assert_true("1" in out, f"repeat add_search_dir is a no-op (got {out!r})")
            print("  ✓ add_search_dir() is idempotent")
        finally:
            k.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(extra, ignore_errors=True)


def _check_load(tmp: Path, extra: Path, local: Path) -> None:
    """`gists.load(path)` runs a copy the search dirs shadow under its own name, reloads it, and leaves `import NAME` alone."""
    import time

    copy = extra / "plugin_math.py"
    load = f"from repld import gists\nm = gists.load({str(copy)!r})\n"
    out = _exec(
        tmp,
        load
        + "import plugin_math\nprint(m.add(2, 3), plugin_math.add(2, 3), m.__name__)",
    )
    assert_true(
        "999 local plugin_math@" in out,
        f"the loaded copy runs beside the search-dir gist (got {out!r})",
    )
    assert_true(
        f"`import plugin_math` still gives {local}" in out,
        f"the clash is stated (got {out!r})",
    )
    time.sleep(0.05)
    copy.write_text("def add(a, b):\n    return 'edited'\n")
    out = _exec(tmp, load + "print(m.add(2, 3))")
    assert_true("edited" in out, f"an edit re-runs the loaded copy (got {out!r})")
    out = _exec(
        tmp,
        f"import plugin_math\nprint(gists.load({str(local)!r}) is plugin_math)",
    )
    assert_true(
        "True" in out, f"the search-dir path loads that gist by name (got {out!r})"
    )
    print(
        "  ✓ gists.load() runs a shadowed copy as NAME@hash, says so, reloads it on edit"
    )

    pkg = tmp / "wt" / "plugin_a"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .sub import VALUE\n")
    (pkg / "sub.py").write_text("VALUE = 1\n")
    code = f"from repld import gists\nm = gists.load({str(pkg)!r})\nprint('V=', m.VALUE, m.__name__)"
    out = _exec(tmp, code)
    assert_true(
        "V= 1 plugin_a@" in out,
        f"a package dir outside the search dirs loads with its submodule (got {out!r})",
    )
    time.sleep(0.05)
    (pkg / "sub.py").write_text("VALUE = 2\n")
    out = _exec(tmp, code)
    assert_true("V= 2" in out, f"a submodule edit re-runs the package (got {out!r})")
    print("  ✓ gists.load() of a package dir reloads it on a submodule edit")
