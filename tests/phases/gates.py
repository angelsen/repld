"""Phase 17: human gates on a headless kernel — `repld gate` list / answer.

The harness kernel runs `--no-display`, which is precisely the case that used to
have no answering surface at all: no pane reading stdin, no pinned tab. So these
assertions run against the configuration that matters.
"""

import http.client
import json
import subprocess
import time

from harness import (
    REPO,
    Bridge,
    Kernel,
    KernelSocket,
    assert_eq,
    assert_true,
)

from repld import paths

CHANNEL = "notifications/claude/channel"


def _gate_cli(kernel: Kernel, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", "--project", str(REPO), "repld", "gate", *args],
        cwd=str(kernel.cwd),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _open_gate(b: Bridge, code: str) -> str:
    """Start a cell that blocks on a gate. Returns its task_id."""
    resp = b.exec(code, timeout=1.0, call_timeout=15.0)
    meta = resp["result"]["_meta"]
    assert_eq(meta["done"], False, "gate cell is still running")
    return meta["task_id"]


def _await_task(b: Bridge, task_id: str, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = b.call(
            "tools/call", {"name": "get_task", "arguments": {"task_id": task_id}}
        )
        snap = resp["result"]["_meta"]
        if snap["done"]:
            return snap["text"]
        time.sleep(0.1)
    raise AssertionError(f"task {task_id} never completed")


def _pending(kernel: Kernel) -> list[dict]:
    proc = _gate_cli(kernel, "--json")
    assert_eq(proc.returncode, 0, f"repld gate --json exits 0 (stderr: {proc.stderr})")
    return json.loads(proc.stdout)


def _tty_prompt_declines_once_display_owns_stdin() -> None:
    """`tty_prompt` is boot-only, and refuses rather than fighting the pane.

    Once `display.run_display` starts its reader thread, that thread is parked
    in readline() on sys.__stdin__ and eats every line whether a gate is open
    or not. A second reader doesn't race it for the line so much as block
    behind its buffer lock — and the caller that gets here late is
    `gist_deps.install_deps`, reached from a gist import inside a user cell. On
    an `await` cell that runs on the shared loop, so the kernel wedges with no
    await point for the watchdog's cancel to land on. Declining puts it on the
    same path as a headless kernel, which every caller already handles.
    """
    from repld import gates, gist_deps

    real = gates.stdin_owned()
    try:
        gates.set_stdin_owned(True)
        assert_true(
            gates.tty_prompt("should never be asked: ") is None,
            "tty_prompt declines while the display thread owns stdin",
        )
        assert_true(
            not gist_deps._can_prompt(),
            "install_deps reports instead of falling into the prompt",
        )
        # Not a blanket disable: boot, which is when the two legitimate callers
        # run, is exactly the window before run_display sets the flag.
        gates.set_stdin_owned(False)
        assert_true(
            gist_deps._can_prompt() == bool(_stdin_is_tty()),
            "with stdin free, the decision is back to whether there is a tty",
        )
    finally:
        gates.set_stdin_owned(real)
    print("  ✓ tty_prompt declines once display owns stdin (no second reader)")


def _stdin_is_tty() -> bool:
    import sys

    stdin = sys.__stdin__
    try:
        return stdin is not None and stdin.isatty()
    except OSError, ValueError:
        return False


def _announced_gate(b: Bridge, task_id: str) -> str:
    """The id of the gate `task_id`'s cell opened, read where its client is told of it."""
    task = b.wait_task(task_id)
    assert_eq(task["status"], "input_required", "the task waits on its gate")
    ((gate_id, request),) = task["inputRequests"].items()
    assert_eq(request["method"], "elicitation/create", "as an elicitation request")
    assert_eq(request["params"]["mode"], "form", "in form mode")
    print(f"  ✓ tasks/get reads input_required, carrying gate {gate_id}")
    return gate_id


def phase_17_gates(kernel: Kernel) -> None:
    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        assert_eq(_pending(kernel), [], "no gates pending before any are opened")

        # -- confirm, answered from the CLI -----------------------------------
        task_id = _open_gate(b, 'await confirm("Deploy the release?")')

        gate_id = _announced_gate(b, task_id)

        listed = _pending(kernel)
        assert_eq(len(listed), 1, "exactly one gate pending")
        assert_eq(listed[0]["gate_id"], gate_id, "listed gate id matches the push")
        assert_eq(listed[0]["prompt"], "Deploy the release?", "listed prompt")
        assert_true(
            listed[0]["waiting_s"] >= 0, "listed gate reports how long it waited"
        )
        assert_eq(
            listed[0]["schema"]["properties"]["answer"]["type"],
            "boolean",
            "a confirm lists its one-field schema",
        )
        print("  ✓ repld gate --json lists the pending confirm")

        bad = _gate_cli(kernel, "answer", gate_id, "maybe")
        assert_true(bad.returncode != 0, "a confirm rejects a non-y/n answer")
        assert_eq(len(_pending(kernel)), 1, "rejected answer leaves the gate open")
        print("  ✓ invalid answer rejected, gate stays open")

        ok = _gate_cli(kernel, "answer", gate_id, "y")
        assert_eq(
            ok.returncode, 0, f"answering the confirm exits 0 (stderr: {ok.stderr})"
        )
        assert_eq(_await_task(b, task_id).strip(), "True", "confirm() returned True")
        assert_eq(_pending(kernel), [], "answered gate is no longer pending")
        print("  ✓ repld gate answer unblocked the cell")

        # -- choose, answered by 1-based index --------------------------------
        # The prompt advertises `1=alpha, 2=beta`, so an index has to resolve to
        # the option; it used to come back as the literal string "2".
        task_id = _open_gate(b, 'await choose("Pick one", ["alpha", "beta"])')
        gate = _pending(kernel)[0]
        assert_eq(gate["kind"], "choose", "choose gate listed with its kind")
        assert_eq(gate["options"], ["alpha", "beta"], "choose gate lists its options")

        rejected = _gate_cli(kernel, "answer", gate["gate_id"], "3")
        assert_true(rejected.returncode != 0, "out-of-range choose index rejected")

        ok = _gate_cli(kernel, "answer", gate["gate_id"], "2")
        assert_eq(
            ok.returncode, 0, f"answering the choose exits 0 (stderr: {ok.stderr})"
        )
        # The cell auto-prints its value, so a str arrives repr'd.
        assert_eq(
            _await_task(b, task_id).strip(), "'beta'", "index 2 resolved to 'beta'"
        )
        print("  ✓ choose answered by index resolves to the option name")

        # -- ask, multi-word answer -------------------------------------------
        task_id = _open_gate(b, 'await ask("Release name?")')
        gate = _pending(kernel)[0]
        ok = _gate_cli(kernel, "answer", gate["gate_id"], "the", "big", "one")
        assert_eq(ok.returncode, 0, f"answering the ask exits 0 (stderr: {ok.stderr})")
        assert_eq(
            _await_task(b, task_id).strip(),
            "'the big one'",
            "unquoted multi-word ask answer is joined",
        )
        print("  ✓ ask takes an unquoted multi-word answer")

        # -- ask, an answer that looks like this command's own flags ----------
        # Every flag parser here used to reach past the gate id: `--socket PATH`
        # is consumed from anywhere in argv by `paths.resolve_socket_path`,
        # `--json` was filtered the same way, and `cli_args.wants_help` scans
        # every argument by design. So this answer came back as "deploy now"
        # with the connection silently repointed at a kernel called `now`.
        task_id = _open_gate(b, 'await ask("Release name?")')
        gate = _pending(kernel)[0]
        ok = _gate_cli(
            kernel, "answer", gate["gate_id"], "deploy", "--socket", "now", "--help"
        )
        assert_eq(ok.returncode, 0, f"answering the ask exits 0 (stderr: {ok.stderr})")
        assert_eq(
            _await_task(b, task_id).strip(),
            "'deploy --socket now --help'",
            "flags after the gate id stay part of the answer",
        )
        # The listing form still parses them, and so does `answer` when they
        # come before the verb — the placement rule the usage text now states.
        listed = _gate_cli(kernel, "--json")
        assert_eq(listed.returncode, 0, "listing still accepts --json")
        assert_eq(json.loads(listed.stdout), [], "…and reports no pending gates")
        print("  ✓ an ask answer that looks like a flag is passed through verbatim")

        # -- unknown id --------------------------------------------------------
        missing = _gate_cli(kernel, "answer", "deadbeef", "y")
        assert_true(missing.returncode != 0, "answering an unknown gate id fails")
        assert_true(
            "deadbeef" in (missing.stderr + missing.stdout),
            "the unknown-gate error names the id",
        )
        print("  ✓ unknown gate id reported, not silently swallowed")

        # -- ask() on a pinned tab ---------------------------------------------
        # The pill has buttons and no text input, so it can never answer an
        # ask. Routing to it anyway suppressed the "repld gate answer" hint
        # *and* drew nothing — on this kernel, a gate with no surface at all.
        b.exec(
            "class _FakePinned:\n"
            "    _pinned = True\n"
            "    async def _show_gate(self, *a): pass\n"
            "defer(ask('token?', tab=_FakePinned()), 'pinned-ask')\n",
            timeout=5.0,
            call_timeout=15.0,
        )
        # Every gate above pushed awaiting_human too, and those are still in
        # the stash — an unfiltered wait returns the choose gate's push, which
        # names the command regardless of what this ask did.
        push = b.wait_notification(
            "notifications/claude/channel",
            kind="awaiting_human",
            where=lambda m: "token?" in m["params"]["content"],
            timeout=10,
        )
        text = push["params"]["content"]
        assert_true(
            "repld gate answer" in text,
            f"a pinned-tab ask still names its answer command (got {text!r})",
        )
        gate_id = _pending(kernel)[0]["gate_id"]
        answered = _gate_cli(kernel, "answer", gate_id, "sk-123")
        assert_eq(answered.returncode, 0, "and the CLI can actually answer it")
        print("  ✓ ask on a pinned tab keeps its headless answer route")

        _input_required(kernel)
        _exec_cli_waits_out_a_gate(kernel)
        _typed_answers(kernel)
        _timeout_closes_the_gate(b, kernel)
        _dashboard_answers_a_gate(b, kernel)
        _secret_gate_refused(b, kernel)
        _pane_reshows_the_question()
        _pane_drops_a_timed_out_gate()
        _tty_prompt_declines_once_display_owns_stdin()
    finally:
        b.close()


def _input_required(kernel: Kernel) -> None:
    """A cell's gate rides its task as `input_required`, or the call itself for a client with no tasks.

    Accept answers, decline is "no" (`confirm` False, the rest `GateDeclined`),
    cancel answers nothing and leaves the gate to the other surfaces.
    """
    b = Bridge(kernel.cwd)

    def gate_of(task_id: str) -> tuple[str, dict]:
        task = b.wait_task(task_id)
        assert_eq(task["status"], "input_required", f"task {task_id} waits on a gate")
        ((gate_id, request),) = task["inputRequests"].items()
        return gate_id, request["params"]

    def reply(task_id: str, gate_id: str, action: str, content: dict | None = None):
        answer = {"action": action, **({"content": content} if content else {})}
        update = {"taskId": task_id, "inputResponses": {gate_id: answer}}
        return b.call("tasks/update", update)

    def result_text(task_id: str) -> str:
        task = b.wait_task(task_id)
        assert_eq(task["status"], "completed", f"task {task_id} ran to its end")
        return task["result"]["content"][0]["text"]

    try:
        b.handshake(capabilities={"elicitation": {"form": {}}})

        # -- accept and decline, on the task ----------------------------------
        task_id = _open_gate(b, 'print("shipped:", await confirm("Ship it?"))')
        gate_id, params = gate_of(task_id)
        assert_eq(params["message"], "Ship it?", "the request carries the prompt")
        schema = params["requestedSchema"]
        assert_eq(schema["properties"]["answer"]["type"], "boolean", "confirm schema")
        try:
            push = b.wait_notification(CHANNEL, kind="awaiting_human", timeout=1.5)
            raise AssertionError(f"a gate its task carries was pushed as well: {push}")
        except TimeoutError:
            pass
        reply(task_id, gate_id, "accept", {"answer": True})
        assert_true("shipped: True" in result_text(task_id), "accept is the value")

        task_id = _open_gate(b, 'print("shipped:", await confirm("Ship it?"))')
        reply(task_id, gate_of(task_id)[0], "decline")
        assert_true("shipped: False" in result_text(task_id), "declined confirm: False")

        task_id = _open_gate(b, 'await choose("Which?", ["alpha", "beta"])')
        gate_id, params = gate_of(task_id)
        assert_eq(
            params["requestedSchema"]["properties"]["answer"]["enum"],
            ["alpha", "beta"],
            "choose schema carries the options",
        )
        reply(task_id, gate_id, "decline")
        assert_true("GateDeclined" in result_text(task_id), "declined choose raises")
        print(
            "  ✓ input_required on the task: accept answers, decline is the gate's no"
        )

        # -- a form, and a value the kernel refuses ---------------------------
        task_id = _open_gate(
            b,
            'await form("Deploy?", {"replicas": {"type": "integer", "maximum": 5},'
            ' "env": ["dev", "prod"]})',
        )
        gate_id, params = gate_of(task_id)
        assert_eq(
            sorted(params["requestedSchema"]["required"]), ["env", "replicas"], ""
        )
        over = reply(task_id, gate_id, "accept", {"replicas": 9, "env": "prod"})
        assert_eq(over["error"]["code"], -32602, "a value past a bound is refused")
        assert_true("at most 5" in over["error"]["message"], "naming the bound")
        assert_eq(gate_of(task_id)[0], gate_id, "and the task still waits on it")
        reply(task_id, gate_id, "accept", {"replicas": 3, "env": "prod"})
        assert_true("'replicas': 3" in result_text(task_id), "the form's value")
        print("  ✓ a form on the task: typed content, a refused value stays open")

        # -- cancel answers nothing; the CLI still can ------------------------
        task_id = _open_gate(b, 'await ask("Later?")')
        gate_id, _ = gate_of(task_id)
        assert_eq(
            reply(task_id, gate_id, "cancel")["result"]["resultType"], "complete", ""
        )
        assert_eq(
            gate_of(task_id)[0], gate_id, "a cancelled dialog leaves the gate open"
        )
        _gate_cli(kernel, "answer", gate_id, "from the shell")
        assert_true("from the shell" in result_text(task_id), "and the CLI answers it")

        # -- a gate from defer() shows on no task and keeps its push ----------
        code = (
            'defer(ask("Deferred?"), "deferred-ask")\n'
            "import asyncio\nawait asyncio.sleep(2.5)"
        )
        task_id = b.exec(code, timeout=0.2)["result"]["taskId"]
        push = b.wait_notification(
            CHANNEL,
            kind="awaiting_human",
            where=lambda m: "Deferred?" in m["params"]["content"],
            timeout=10,
        )
        gate_id = push["params"]["meta"]["gate_id"]
        assert_true(
            f"repld gate answer {gate_id}" in push["params"]["content"],
            "a deferred gate's push names the answer command",
        )
        assert_true(
            push["params"]["content"]
            .rstrip()
            .endswith("Gates and their answer routes: skill://exec/gates.md"),
            f"and ends naming skill://exec/gates.md ({push['params']['content']!r})",
        )
        polled = b.call("tasks/get", {"taskId": task_id})["result"]
        assert_eq(polled["status"], "working", "and it is no input of the cell's task")
        _gate_cli(kernel, "answer", gate_id, "x")
        b.wait_task(task_id)
        print("  ✓ cancel leaves a gate open; a defer() gate is pushed, on no task")

        # -- no tasks capability: the gate comes back on the call itself ------
        b.caps = {"elicitation": {"form": {}}}
        call = {"name": "exec", "arguments": {"code": 'await confirm("Inline?")'}}
        asked = b.call("tools/call", call, timeout=15)["result"]
        assert_eq(asked["resultType"], "input_required", "the call asks for input")
        ((gate_id, request),) = asked["inputRequests"].items()
        assert_eq(request["params"]["message"], "Inline?", "with the gate's prompt")
        retry = {
            **call,
            "requestState": asked["requestState"],
            "inputResponses": {
                gate_id: {"action": "accept", "content": {"answer": True}}
            },
        }
        answered = b.call("tools/call", retry, timeout=15)["result"]
        assert_eq(answered["resultType"], "complete", "the retry holds to the end")
        assert_eq(answered["content"][0]["text"].strip(), "True", "with the value")

        # Another surface answers while the dialog is open: the late reply is
        # dropped and the call still ends with the cell's result (RUNLOG, break 18).
        asked = b.call("tools/call", call, timeout=15)["result"]
        (gate_id,) = asked["inputRequests"]
        _gate_cli(kernel, "answer", gate_id, "n")
        late = {
            **call,
            "requestState": asked["requestState"],
            "inputResponses": {
                gate_id: {"action": "accept", "content": {"answer": True}}
            },
        }
        answered = b.call("tools/call", late, timeout=15)["result"]
        assert_eq(
            answered["content"][0]["text"].strip(), "False", "the first answer stands"
        )

        asked = b.call("tools/call", call, timeout=15)["result"]
        (gate_id,) = asked["inputRequests"]
        retry = {
            **call,
            "requestState": asked["requestState"],
            "inputResponses": {gate_id: {"action": "cancel"}},
        }
        text = b.call("tools/call", retry, timeout=15)["result"]["content"][0]["text"]
        assert_true(
            f"repld gate answer {gate_id} <value>" in text
            and "Inline?" in text
            and "get_task(" in text,
            f"a cancelled retry names the gate, the command and get_task (got {text!r})",
        )
        _gate_cli(kernel, "answer", gate_id, "n")

        b.caps = {}
        text = b.call("tools/call", call, timeout=15)["result"]["content"][0]["text"]
        (gate,) = _pending(kernel)
        assert_true(
            f"repld gate answer {gate['gate_id']} <value>" in text,
            f"a client that declares neither gets the text at once (got {text!r})",
        )
        _gate_cli(kernel, "answer", gate["gate_id"], "n")
        print("  ✓ no tasks capability: input_required on the call, else the text")
    finally:
        b.close()


def _exec_cli_waits_out_a_gate(kernel: Kernel) -> None:
    """`repld exec` names a gate its cell opened and waits for the cell's end (RUNLOG, break 11)."""
    cli = subprocess.Popen(
        ["uv", "run", "--project", str(REPO), "repld", "exec"]
        + ['print("cli got", await confirm("From the shell?"))'],
        cwd=str(kernel.cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not (listed := _pending(kernel)) and time.monotonic() < deadline:
            time.sleep(0.1)
        (gate,) = listed
        _gate_cli(kernel, "answer", gate["gate_id"], "y")
        out, err = cli.communicate(timeout=30)
    finally:
        cli.kill()
    assert_eq(out.strip(), "cli got True", "the CLI printed the cell's output")
    assert_true(
        f"repld gate answer {gate['gate_id']} <value>" in err,
        f"and named the gate with its answer command on stderr (got {err!r})",
    )
    print("  ✓ repld exec waits out a gate cell and names the answer command")


def _typed_answers(kernel: Kernel) -> None:
    """`gates/resolve` takes a dialog's typed reply; `until_gate` ends the wait when a gate opens."""
    home, req = KernelSocket(kernel.cwd), KernelSocket(kernel.cwd)

    def ask(code: str) -> tuple[str, str]:
        """Run a gate cell with a long `timeout`; the task and gate it stopped on."""
        params = {"name": "exec", "arguments": {"code": code, "timeout": 30}}
        started = time.monotonic()
        meta = req.call("tools/call", params)["result"]["_meta"]
        assert_true(time.monotonic() - started < 10, "the gate ended the 30 s wait")
        assert_eq(meta["done"], False, "a cell at a gate is not done")
        listed = req.call("gates/list")["result"]["gates"]
        mine = [g for g in listed if g["task_id"] == meta["task_id"]]
        assert_eq(
            [g["gate_id"] for g in mine], [meta["gate_id"]], "gate names its task"
        )
        return meta["task_id"], meta["gate_id"]

    def settle(task_id: str) -> dict:
        wait = {"task_id": task_id, "until_gate": True}
        return req.call("tasks/wait", wait, timeout=15.0)["result"]

    try:
        home.call("sessions/register", {"session_id": "smoke-typed"})

        task_id, gate_id = ask('print("confirm:", await confirm("typed?"))')
        reply = req.call("gates/resolve", {"gate_id": gate_id, "action": "decline"})
        assert_eq(reply["result"]["value"], False, "declining a confirm answers False")
        assert_true(
            "confirm: False" in settle(task_id)["text"], "and the cell reads it"
        )

        task_id, gate_id = ask('await ask("typed name?")')
        req.call("gates/resolve", {"gate_id": gate_id, "action": "decline"})
        assert_eq(
            settle(task_id)["exception"],
            "GateDeclined",
            "declining an ask raises GateDeclined into the cell",
        )
        print("  ✓ gates/resolve decline: False for confirm, GateDeclined for the rest")

        task_id, gate_id = ask(
            'print("form:", await form("typed form?", '
            '{"replicas": {"type": "integer", "maximum": 5}, "env": ["dev", "prod"]}))'
        )
        over = {"replicas": 9, "env": "prod"}
        refused = req.call(
            "gates/resolve", {"gate_id": gate_id, "action": "accept", "content": over}
        )
        assert_eq(refused["error"]["code"], -32602, "content past a bound is refused")
        assert_true("at most 5" in refused["error"]["message"], "naming the bound")
        still = settle(task_id)
        assert_eq(still["gate_id"], gate_id, "and the gate is still the one waiting")
        fits = {"replicas": 3, "env": "prod"}
        req.call(
            "gates/resolve", {"gate_id": gate_id, "action": "accept", "content": fits}
        )
        assert_true(
            "form: {'replicas': 3, 'env': 'prod'}" in settle(task_id)["text"],
            "accepted content is the form's value",
        )

        task_id, gate_id = ask(
            'print("chose:", await choose("typed pick?", ["a", "b"]))'
        )
        picked = req.call(
            "gates/resolve",
            {"gate_id": gate_id, "action": "accept", "content": {"answer": "b"}},
        )
        assert_eq(
            picked["result"]["value"], "b", "a wrapper gate's one field is unwrapped"
        )
        assert_true("chose: b" in settle(task_id)["text"], "and the cell reads it")
        print(
            "  ✓ gates/resolve accept: typed content checked against the gate's schema"
        )
    finally:
        home.close()
        req.close()


def _timeout_closes_the_gate(b: Bridge, kernel: Kernel) -> None:
    """A gate that expires must *announce* that it did, not just disappear.

    `timeout=` is the documented way to keep a gate from parking a cell
    indefinitely, and it resolves nothing — so `HumanPromptResponse` never
    fires. Every surface that mirrors the open-gate set (the pane, a `repld
    log` replay) learns only from an event, and without one the pane kept a
    phantom that swallowed every subsequent line typed at it.
    """
    task_id = _open_gate(b, 'await ask("Never answered?", timeout=1.5, default="dflt")')
    gate_id = _pending(kernel)[0]["gate_id"]

    assert_eq(_await_task(b, task_id).strip(), "'dflt'", "the default was returned")
    assert_eq(_pending(kernel), [], "an expired gate is no longer pending")

    proc = subprocess.run(
        ["uv", "run", "--project", str(REPO), "repld", "log", "-n", "500", "--json"],
        cwd=str(kernel.cwd),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert_eq(proc.returncode, 0, f"repld log --json exits 0 (stderr: {proc.stderr})")
    closed = [
        json.loads(line)
        for line in proc.stdout.splitlines()
        if line.strip() and '"HumanPromptClosed"' in line
    ]
    mine = [r for r in closed if r.get("gate_id") == gate_id]
    assert_eq(len(mine), 1, f"the expired gate logged exactly one close ({closed!r})")
    assert_eq(mine[0]["reason"], "timeout", "and named the reason it ended")
    print("  ✓ an expired gate emits HumanPromptClosed rather than vanishing")


def _pane_reshows_the_question() -> None:
    """With two gates open, answering one must re-ask the *other* by name.

    The pane is headless in this suite, so drive its renderers directly. This
    is the surface `repld gate` made reachable: an out-of-band answer for an
    older gate leaves the newer one on screen, and re-showing it with a
    placeholder would leave the human looking at `? still waiting [y/n]`.
    """
    from repld import display
    from repld.events import HumanPromptOpen, HumanPromptResponse

    written: list[str] = []
    real_out, display._out = display._out, written.append
    real_gates = dict(display._open_gates)
    try:
        display._open_gates.clear()
        display._render_prompt_open(HumanPromptOpen("aaa", "confirm", "Deploy?", None))
        display._render_prompt_open(
            HumanPromptOpen("bbb", "choose", "Which region?", ["eu", "us"])
        )
        written.clear()
        # `repld gate answer aaa y` — the *older* one, answered elsewhere.
        display._render_prompt_response(HumanPromptResponse("aaa", True))
        out = "".join(written)
        assert_true(
            "Which region?" in out,
            f"the surviving gate is re-asked by name (got {out!r})",
        )
        assert_true("still waiting" not in out, f"no placeholder prompt (got {out!r})")
        assert_true("1=eu, 2=us" in out, f"and with its own options (got {out!r})")
        assert_eq(list(display._open_gates), ["bbb"], "only the answered gate dropped")
    finally:
        display._out = real_out
        display._open_gates.clear()
        display._open_gates.update(real_gates)
    print("  ✓ pane re-asks the surviving gate's own question, not a placeholder")


def _pane_drops_a_timed_out_gate() -> None:
    """A gate that expired must leave the pane's registry, same as an answered one.

    It never did: `HumanPromptResponse` is the only thing that removed an entry,
    so an expired gate stayed the newest forever — and `_stdin_reader_loop`
    routes to the newest, resolving a gate the kernel already dropped, which is
    a silent no-op. The pane's stdin went dead until some later gate opened.
    """
    from repld import display
    from repld.events import HumanPromptClosed, HumanPromptOpen

    written: list[str] = []
    real_out, display._out = display._out, written.append
    real_gates = dict(display._open_gates)
    try:
        display._open_gates.clear()
        display._render_prompt_open(HumanPromptOpen("aaa", "confirm", "Deploy?", None))
        display._render_prompt_open(
            HumanPromptOpen("bbb", "ask", "Never answered?", None)
        )
        written.clear()
        display._render_prompt_closed(HumanPromptClosed("bbb", "timeout"))
        out = "".join(written)
        assert_eq(list(display._open_gates), ["aaa"], "the expired gate is dropped")
        assert_true("no response (timeout)" in out, f"and says why (got {out!r})")
        # Same re-ask as the answered path: the older gate is still open and its
        # prompt has scrolled above the line just written.
        assert_true("Deploy?" in out, f"the surviving gate is re-asked (got {out!r})")

        # Idempotent: `repld gate` may already have removed it, and a second
        # close must not re-print or disturb what is still on screen.
        written.clear()
        display._render_prompt_closed(HumanPromptClosed("bbb", "timeout"))
        assert_eq("".join(written), "", "closing an unknown gate writes nothing")
        assert_eq(list(display._open_gates), ["aaa"], "and leaves the rest alone")
    finally:
        display._out = real_out
        display._open_gates.clear()
        display._open_gates.update(real_gates)
    print("  ✓ pane drops an expired gate instead of routing stdin at it forever")


def _dashboard_rpc(kernel: Kernel, method: str, params: dict, token: str | None):
    port = json.loads(kernel.lock_path.read_text())["dashboard_port"]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(
            "POST",
            "/api",
            json.dumps({"method": method, "params": params, "id": 1}),
            headers,
        )
        resp = conn.getresponse()
        return resp.status, resp.read().decode()
    finally:
        conn.close()


def _dashboard_answers_a_gate(b: Bridge, kernel: Kernel) -> None:
    """The dashboard is a fourth `resolve_gate` caller: Bearer-only, same coercion."""
    token = json.loads(paths.hint_for(paths.socket_path(kernel.cwd)).read_text())[
        "token"
    ]
    task_id = _open_gate(
        b,
        '_seen = []\nawait confirm("Allow the click?", on_open=_seen.append)',
    )
    gate_id = _pending(kernel)[0]["gate_id"]
    seen = b.exec("print(_seen)", timeout=5.0)["result"]["content"][0]["text"]
    assert_true(
        gate_id in seen, f"on_open handed the caller the pending gate's id ({seen!r})"
    )

    status, _ = _dashboard_rpc(kernel, "gates", {}, None)
    assert_eq(status, 401, "the gates RPC needs the token")
    status, body = _dashboard_rpc(kernel, "gates", {}, token)
    listed = json.loads(body)["result"]
    assert_eq([g["gate_id"] for g in listed], [gate_id], "gates lists the pending one")

    _, body = _dashboard_rpc(
        kernel, "gate_answer", {"gate_id": gate_id, "value": "maybe"}, token
    )
    assert_true("error" in json.loads(body), "a confirm rejects a non-y/n answer")
    assert_eq(len(_pending(kernel)), 1, "and stays open")

    _, body = _dashboard_rpc(
        kernel, "gate_answer", {"gate_id": gate_id, "value": "y"}, token
    )
    assert_eq(json.loads(body)["result"]["value"], True, "y resolves it to True")
    assert_eq(_await_task(b, task_id).strip(), "True", "the awaiting cell got True")

    _, body = _dashboard_rpc(
        kernel, "gate_answer", {"gate_id": gate_id, "value": "y"}, token
    )
    assert_true(
        "error" in json.loads(body), "an answered gate cannot be answered twice"
    )
    print("  ✓ dashboard gates / gate_answer: Bearer-only, same coercion, first wins")


def _secret_gate_refused(b: Bridge, kernel: Kernel) -> None:
    """`ask(secret=True)` raises before any gate opens; `form()` has no secret field."""
    resp = b.exec('await ask("Vault password?", secret=True)', call_timeout=15.0)
    text = resp["result"]["content"][0]["text"]
    assert_true(
        resp["result"]["isError"] and "has no route" in text and ".env" in text,
        f"a secret ask raises, naming the missing route (got {text!r})",
    )
    resp = b.exec(
        'await form("Login?", {"pw": {"type": "string", "secret": True}})',
        call_timeout=15.0,
    )
    text = resp["result"]["content"][0]["text"]
    assert_true(
        resp["result"]["isError"] and "secret not allowed" in text,
        f"a form field cannot be marked secret (got {text!r})",
    )
    assert_eq(_pending(kernel), [], "and neither opened a gate")
    print("  ✓ ask(secret=True) and a secret form field raise; no gate opens")
