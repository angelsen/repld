"""Phase 20: a real `claude -p` and `claude --bg` in front of the bridge.

The other phases drive the bridge with a hand-written client. This phase puts
the real Claude Code binary there for the two kinds no interactive check
covers: a one-shot `-p` run declares no tasks, so its call is held open and
its gate comes back as text, and a `--bg` worker is woken by a push on its
inbox socket. Both cost a few cents on haiku, so the phase runs only when
named (`--phases 20`) and skips cleanly with no `claude` on PATH.

The project dir sits under the repo's gitignored `.live.local/` because
`claude --bg` refuses a workspace it has not been told to trust and inherits
that trust from the parent directory.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from harness import REPO, Kernel, assert_eq, assert_true

from phases.gates import _gate_cli, _pending
from phases.tasks_cli import _tasks_cli

LIVE_ROOT = REPO / ".live.local"
GATE_WAIT_S = 90.0
WAKE_WAIT_S = 120.0
CLAUDE_FLAGS = (
    "--model",
    "haiku",
    "--allowedTools",
    "mcp__repld__exec",
    "--strict-mcp-config",
    "--setting-sources",
    "project",
    "--permission-mode",
    "dontAsk",
)


def phase_20_live_claude(kernel: Kernel) -> None:
    """Run both live cases against one throwaway project kernel of their own."""
    if shutil.which("claude") is None:
        print("  - no claude binary on PATH, phase 20 skipped")
        return
    LIVE_ROOT.mkdir(exist_ok=True)
    proj = Path(tempfile.mkdtemp(prefix="p20-", dir=LIVE_ROOT))
    live = Kernel(proj)
    try:
        _write_mcp_config(proj)
        _print_mode_holds_a_slow_cell(live)
        _print_mode_names_its_gate(live)
        _bg_worker_woken_by_inbox_push(live)
    finally:
        live.stop()
        shutil.rmtree(proj, ignore_errors=True)


def _write_mcp_config(proj: Path) -> None:
    """Point `claude` at this checkout's bridge, named `repld` so the tool is `mcp__repld__exec`."""
    server = {
        "command": "uv",
        "args": ["run", "--project", str(REPO), "repld", "bridge"],
    }
    (proj / "mcp.json").write_text(json.dumps({"mcpServers": {"repld": server}}))


def _claude(
    live: Kernel, flags: tuple[str, ...], prompt: str
) -> subprocess.CompletedProcess:
    """Run `claude` in the project dir; the prompt follows `--` because `--allowedTools` is variadic."""
    env = os.environ.copy()
    # A suite run from inside a `--bg` worker would make this bridge kind='bg'.
    env.pop("CLAUDE_JOB_DIR", None)
    return subprocess.run(
        ["claude", *flags, *CLAUDE_FLAGS, "--mcp-config", "mcp.json", "--", prompt],
        cwd=str(live.cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _tasks(live: Kernel) -> list[dict]:
    proc = _tasks_cli(live, "--json")
    assert_eq(proc.returncode, 0, f"repld tasks --json exits 0 (stderr: {proc.stderr})")
    return json.loads(proc.stdout)["tasks"]


def _wait_for_gate(live: Kernel, prompt: str) -> dict:
    """The one pending gate with `prompt`, once the agent's cell has opened it."""
    deadline = time.monotonic() + GATE_WAIT_S
    while time.monotonic() < deadline:
        found = [g for g in _pending(live) if g["prompt"] == prompt]
        if found:
            return found[0]
        time.sleep(0.5)
    raise AssertionError(f"gate {prompt!r} never opened")


def _answer_and_finish(live: Kernel, gate: dict, task_id: str) -> dict:
    """Answer `gate` yes from the CLI and return task `task_id` once it is done."""
    ok = _gate_cli(live, "answer", gate["gate_id"], "y")
    assert_eq(ok.returncode, 0, f"CLI answer lands (stderr: {ok.stderr})")
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        done = [t for t in _tasks(live) if t["task_id"] == task_id and t["done"]]
        if done:
            return done[0]
        time.sleep(0.2)
    raise AssertionError("the cell never finished after the CLI answer")


def _print_mode_holds_a_slow_cell(live: Kernel) -> None:
    """A `claude -p` call past the 2 s wait is held open and answered with the cell's output."""
    proc = _claude(
        live,
        ("-p", "--no-session-persistence"),
        "Call the repld exec tool once with code: import asyncio; "
        "await asyncio.sleep(4); print('held-' + 'ae44') and no timeout argument. "
        "Reply with exactly the text the tool returned. Call no other tool.",
    )
    assert_eq(proc.returncode, 0, f"claude -p exits 0 (stderr: {proc.stderr[-300:]})")
    assert_true(
        "held-ae44" in proc.stdout,
        f"the held call returned the cell's output (got {proc.stdout[-300:]!r})",
    )
    (task,) = _tasks(live)
    assert_eq(task["done"], True, "the cell had ended when the call returned")
    print("  ✓ claude -p: a 4 s cell is held open and answered inline")


def _print_mode_names_its_gate(live: Kernel) -> None:
    """A `claude -p` run is told its gate and the answer command, exits, and the CLI answers."""
    proc = _claude(
        live,
        ("-p", "--no-session-persistence"),
        "Call the repld exec tool once with code: print(await confirm('Live p?')) "
        "Then reply with the text the tool returned, verbatim, and stop. "
        "Call no other tool and do not answer the gate.",
    )
    assert_eq(proc.returncode, 0, f"claude -p exits 0 (stderr: {proc.stderr[-300:]})")
    gate = _wait_for_gate(live, "Live p?")
    assert_eq(
        gate["schema"]["properties"]["answer"]["type"],
        "boolean",
        "gate carries its schema",
    )
    assert_true(
        gate["gate_id"] in proc.stdout,
        f"the call's text named the gate (got {proc.stdout[-400:]!r})",
    )
    (task,) = [t for t in _tasks(live) if not t["done"]]
    print("  ✓ claude -p is told its gate by name and exits with it pending")

    task = _answer_and_finish(live, gate, task["task_id"])
    assert_eq(task["exception"], None, "the cell finished cleanly")
    assert_eq(task["origin_kind"], None, "a -p run is not a bg worker")
    print("  ✓ the CLI answers it and the cell finishes")


def _bg_worker_woken_by_inbox_push(live: Kernel) -> None:
    """A `claude --bg` worker is woken by a `defer()` completion on its inbox and acts on it."""
    for task in _tasks(live):
        assert_true(task["done"], "no cell left over from the -p cases")
    before = {t["task_id"] for t in _tasks(live)}
    proc = _claude(
        live,
        ("--bg",),
        "Call the repld exec tool once with code: import asyncio; "
        "defer(asyncio.sleep(8, 'bgval'), 'live-bg') Then end your turn. "
        'When a message ending [repld push kind="task_done" ...] arrives, call the '
        "repld exec tool once with code: woken = 'yes' and then stop.",
    )
    if "Workspace not trusted" in proc.stdout + proc.stderr:
        print("  - claude --bg refused the workspace as untrusted, case skipped")
        return
    started = re.search(r"backgrounded · (\w+)", proc.stdout)
    assert_true(
        started is not None, f"claude --bg printed a session id (got {proc.stdout!r})"
    )
    assert started is not None
    worker = started.group(1)
    try:
        deferred = _wait_for_task(live, before, label="live-bg")
        assert_eq(deferred["origin_kind"], "bg", "the task belongs to a bg worker")
        print("  ✓ claude --bg defers a task as kind='bg'")
        seen = before | {deferred["task_id"]}
        deadline = time.monotonic() + WAKE_WAIT_S
        woken: list[dict] = []
        while not woken and time.monotonic() < deadline:
            time.sleep(1.0)
            fresh = [t for t in _tasks(live) if t["task_id"] not in seen]
            (deferred,) = [t for t in _tasks(live) if t["label"] == "live-bg"]
            woken = [
                t
                for t in fresh
                if deferred["finished_at"] and t["started_at"] > deferred["finished_at"]
            ]
        assert_true(bool(woken), "the worker ran a cell after the completion push")
        assert_eq(woken[0]["origin_kind"], "bg", "and it was the worker's own cell")
        print("  ✓ the completion push on its inbox woke the worker, which ran a cell")
    finally:
        subprocess.run(
            ["claude", "stop", worker],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )


def _wait_for_task(live: Kernel, before: set[str], *, label: str) -> dict:
    """The task labelled `label` that is not in `before`, once the worker has started it."""
    deadline = time.monotonic() + GATE_WAIT_S
    while time.monotonic() < deadline:
        found = [
            t
            for t in _tasks(live)
            if t["task_id"] not in before and t["label"] == label
        ]
        if found:
            return found[0]
        time.sleep(0.5)
    raise AssertionError(f"no task labelled {label!r} was started")
