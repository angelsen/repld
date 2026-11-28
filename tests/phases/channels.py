"""Phase 4: Channel notifications — task_done push, notify() from user code,
pre-gate queuing, notify(session=)/claude_sessions() identity targeting."""

import ast
import re
from pathlib import Path

from harness import REPO, Bridge, Kernel, assert_eq, assert_true, content_text

CHANNEL = "notifications/claude/channel"


def phase_4_push_kind_args(_kernel: Kernel) -> None:
    """Every `push_kind(content, kind)` call site passes them in that order.

    Both parameters are `str`, so swapping them type-checks, lints, and runs —
    it just sends the agent a push whose content is the word "venv" and whose
    `kind` is a sentence with a filesystem path in it. That shipped in
    `gists._recover_missing_import` and nothing caught it, because the only
    path that reaches it needs a venv appearing mid-session.

    An AST sweep costs nothing and covers every call site, including ones
    written later, which a runtime test of one code path cannot.

    Per-file alias resolution, because matching the bare name `push_kind`
    covered one call site out of eight: `kernel.py` imports it as
    `from .channel import push_kind as _push` and holds seven of them,
    including the loop watchdog's, and every one was invisible to the sweep
    that exists to check them. The `checked` count is asserted against a floor
    for the same reason — a sweep that silently matches nothing passes.
    """
    bad: list[str] = []
    checked = 0
    for f in sorted((REPO / "src" / "repld").rglob("*.py")):
        tree = ast.parse(f.read_text())
        # Local names bound to channel.push_kind in this file.
        names = {"push_kind"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name == "push_kind" and a.asname:
                        names.add(a.asname)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name not in names or len(node.args) < 2:
                continue
            checked += 1
            kind = node.args[1]
            rel = f.relative_to(REPO)
            # A kind must be a plain snake_case literal. Requiring a literal is
            # the half that matters: the way this goes wrong is the *content*
            # landing in the kind slot, and content is an f-string — so a check
            # that skipped non-constants would skip exactly the bug it exists
            # for. Every kind in the codebase is a literal, so nothing legitimate
            # is caught by insisting on one.
            if not isinstance(kind, ast.Constant) or not isinstance(kind.value, str):
                bad.append(f"{rel}:{node.lineno} kind is not a literal")
            elif not re.fullmatch(r"[a-z][a-z0-9_]*", kind.value):
                bad.append(f"{rel}:{node.lineno} kind={kind.value!r}")
    assert_eq(bad, [], "push_kind(content, kind) — second arg must be a kind")
    assert_true(checked >= 10, f"the sweep found the call sites (got {checked})")
    print(f"  ✓ push_kind arg order: {checked} call site(s) pass a real kind")


def phase_4(kernel: Kernel) -> None:
    """Nudged exec → channel notification arrives with kind=task_done.
    notify() from user code → channel notification with custom meta."""
    b = Bridge(kernel.cwd)
    try:
        b.handshake()
        print("  ✓ initialize + notifications/initialized")

        _task_result_no_push(b)

        # notify() from user code
        resp = b.exec("notify('ping', kind='user', color='blue')", call_timeout=3.0)
        assert_eq(resp["result"]["_meta"]["done"], True, "notify exec done sync")

        notif = b.wait_notification(
            "notifications/claude/channel", kind="user", timeout=3.0
        )
        params = notif["params"]
        assert_eq(params["content"], "ping", "notify content")
        assert_eq(params["meta"]["kind"], "user", "notify meta.kind")
        assert_eq(params["meta"]["color"], "blue", "notify meta.color")
        print(f"  ✓ notify(): content={params['content']!r} meta={params['meta']}")

        resp = b.exec("notify('x', **{'bad-key': 1})", call_timeout=3.0)
        assert_true(
            resp["result"]["isError"] and "bad-key" in content_text(resp),
            f"notify() refuses a meta key Claude Code would drop (got {resp!r})",
        )
        print("  ✓ notify(): a meta key outside letters/digits/underscores raises")

    finally:
        b.close()


def _task_result_no_push(b: Bridge) -> None:
    """A cell past its wait is the client's task: its result is polled, and no `task_done` push follows."""
    task = b.exec("import time; time.sleep(0.5); print('slow done')", timeout=0.1)[
        "result"
    ]
    assert_eq(task["resultType"], "task", "past its wait the cell is a task")
    done = b.wait_task(task["taskId"])
    assert_eq(done["status"], "completed", "tasks/get reports it completed")
    assert_true("slow done" in done["result"]["content"][0]["text"], "with the output")
    boom = b.exec(
        "import time\ntime.sleep(0.3)\nraise RuntimeError('boom')", timeout=0.1
    )["result"]
    raised = b.wait_task(boom["taskId"])
    assert_true(
        raised["result"]["isError"]
        and "RuntimeError" in raised["result"]["content"][0]["text"],
        "a raise is the task's error result",
    )
    try:
        extra = b.wait_notification(CHANNEL, kind="task_done", timeout=1.5)
        raise AssertionError(f"a polled task was pushed as well: {extra}")
    except TimeoutError:
        pass
    print("  ✓ exec past its wait: polled to its result, and no task_done push")


def phase_4c_claude_sessions(kernel: Kernel) -> None:
    """notify(session=) targets one Claude Code session by id, no broadcast
    fallback on a miss; claude_sessions() lists connected (id, project_dir,
    kind) tuples, with (None, None, None) for a session with no Claude Code
    identity, and kind='bg' when the bridge's own CLAUDE_JOB_DIR env var is
    set (a `claude --bg` worker)."""
    a = Bridge(
        kernel.cwd,
        env={"CLAUDE_CODE_SESSION_ID": "sess-A", "CLAUDE_PROJECT_DIR": "/proj/a"},
    )
    b = Bridge(
        kernel.cwd,
        env={"CLAUDE_CODE_SESSION_ID": "sess-B", "CLAUDE_PROJECT_DIR": "/proj/b"},
    )
    try:
        a.handshake()
        b.handshake()
        print("  ✓ two bridges, distinct CLAUDE_CODE_SESSION_ID")

        # Targeted notify reaches only the named session, and reports delivery.
        resp = b.exec("print(notify('for-A', session='sess-A'))", call_timeout=3.0)
        assert_true(
            "True" in content_text(resp), "notify(session=) returns True on hit"
        )

        notif = a.wait_notification("notifications/claude/channel", timeout=3.0)
        assert_true(
            "for-A" in notif["params"]["content"], "targeted session received it"
        )
        try:
            b.wait_notification("notifications/claude/channel", timeout=1.0)
            raise AssertionError("targeted push leaked to the sender")
        except TimeoutError:
            pass
        print("  ✓ notify(session=) reaches only the named session")

        # A miss returns False — no fallback to broadcast.
        resp = a.exec("print(notify('nowhere', session='sess-NOPE'))", call_timeout=3.0)
        assert_true("False" in content_text(resp), "unknown session id returns False")
        try:
            b.wait_notification("notifications/claude/channel", timeout=1.0)
            raise AssertionError("a miss fell back to broadcast")
        except TimeoutError:
            pass
        print("  ✓ notify(session=<unknown>) returns False, no broadcast fallback")

        # claude_sessions() lists both, with their project dirs.
        resp = a.exec("print(sorted(claude_sessions()))", call_timeout=3.0)
        out = content_text(resp)
        assert_true(
            "sess-A" in out and "/proj/a" in out, f"sess-A listed (got {out!r})"
        )
        assert_true(
            "sess-B" in out and "/proj/b" in out, f"sess-B listed (got {out!r})"
        )
        print(f"  ✓ claude_sessions(): {out.strip()}")
    finally:
        a.close()
        b.close()

    # A bridge with no Claude Code env still connects and shows (None, None) —
    # explicit deletion, since the test process's own env may already carry
    # CLAUDE_CODE_SESSION_ID (e.g. this suite running inside a Claude Code
    # session).
    c = Bridge(
        kernel.cwd,
        env={"CLAUDE_CODE_SESSION_ID": None, "CLAUDE_PROJECT_DIR": None},
    )
    try:
        c.handshake()
        resp = c.exec("print(claude_sessions())", call_timeout=3.0)
        out = content_text(resp)
        assert_true(
            "(None, None, None)" in out,
            f"env-less bridge reports (None, None, None) (got {out!r})",
        )
        print(
            "  ✓ a bridge with no CLAUDE_CODE_SESSION_ID env reports (None, None, None)"
        )
    finally:
        c.close()

    # CLAUDE_JOB_DIR set (a `claude --bg` worker) reports kind='bg'.
    d = Bridge(
        kernel.cwd,
        env={
            "CLAUDE_CODE_SESSION_ID": "sess-D",
            "CLAUDE_PROJECT_DIR": "/proj/d",
            "CLAUDE_JOB_DIR": "/home/x/.claude/jobs/abc123",
        },
    )
    try:
        d.handshake()
        resp = d.exec("print(claude_sessions())", call_timeout=3.0)
        out = content_text(resp)
        assert_true(
            "('sess-D', '/proj/d', 'bg')" in out,
            f"CLAUDE_JOB_DIR reported as kind='bg' (got {out!r})",
        )
        print("  ✓ CLAUDE_JOB_DIR env reports kind='bg'")
    finally:
        d.close()


def phase_4e_exclude_and_current_session_id(kernel: Kernel) -> None:
    """notify(exclude=) skips one session from an otherwise-broadcast push;
    ignored when session= is also given (targeting and excluding the same
    session still delivers). current_session_id() reports the calling
    cell's own id, matching what claude_sessions() lists it as."""
    a = Bridge(
        kernel.cwd,
        env={"CLAUDE_CODE_SESSION_ID": "sess-A", "CLAUDE_PROJECT_DIR": "/proj/a"},
    )
    b = Bridge(
        kernel.cwd,
        env={"CLAUDE_CODE_SESSION_ID": "sess-B", "CLAUDE_PROJECT_DIR": "/proj/b"},
    )
    try:
        a.handshake()
        b.handshake()

        # current_session_id() reports the calling session's own id.
        resp = a.exec("print(current_session_id())", call_timeout=3.0)
        assert_true(
            "sess-A" in content_text(resp), "current_session_id() reports sess-A"
        )
        print("  ✓ current_session_id() reports the calling session")

        # exclude= skips the named session from the broadcast; the other
        # connected session still gets it.
        a.exec("notify('minus-A', exclude='sess-A')", call_timeout=3.0)
        notif = b.wait_notification(
            "notifications/claude/channel",
            timeout=3.0,
            where=lambda n: "minus-A" in n["params"]["content"],
        )
        assert_true(
            "minus-A" in notif["params"]["content"],
            "excluded broadcast still reaches sess-B",
        )
        try:
            a.wait_notification(
                "notifications/claude/channel",
                timeout=1.0,
                where=lambda n: "minus-A" in n["params"]["content"],
            )
            raise AssertionError("excluded session received its own broadcast")
        except TimeoutError:
            pass
        print("  ✓ notify(exclude=) skips the named session, reaches everyone else")

        # exclude= is a no-op when session= is also given -- targeting and
        # excluding the same session still delivers to it.
        resp = a.exec(
            "print(notify('for-B', session='sess-B', exclude='sess-B'))",
            call_timeout=3.0,
        )
        assert_true(
            "True" in content_text(resp),
            "exclude= ignored alongside session=, delivery unaffected",
        )
        notif = b.wait_notification(
            "notifications/claude/channel",
            timeout=3.0,
            where=lambda n: "for-B" in n["params"]["content"],
        )
        assert_true("for-B" in notif["params"]["content"], "targeted push still lands")
        print("  ✓ exclude= ignored when session= is also given")

        # An exclude= id that isn't connected is a no-op -- broadcast unaffected.
        a.exec("notify('plain', exclude='sess-NOPE')", call_timeout=3.0)
        notif = b.wait_notification(
            "notifications/claude/channel",
            timeout=3.0,
            where=lambda n: "plain" in n["params"]["content"],
        )
        assert_true(
            "plain" in notif["params"]["content"], "unknown exclude= is a no-op"
        )
        print("  ✓ exclude=<unknown> is a no-op, broadcast unaffected")
    finally:
        a.close()
        b.close()


def phase_4f_meta_augmenter(kernel: Kernel) -> None:
    """channel.set_meta_augmenter(fn) merges fn()'s dict into every push's
    meta; explicit per-call meta wins on a key collision; a raising augmenter
    drops its own contribution rather than taking the push down; clearing it
    (None) stops the merge."""
    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        b.exec(
            "from repld import channel\n"
            # Not `roster`: an inbox frame leaves that one key out of its text
            # (`ipc.Session._write_inbox`), so it would not show under 2026-07-28.
            "channel.set_meta_augmenter(lambda: {'board': 'sess-A:busy'})",
            call_timeout=3.0,
        )
        b.exec("notify('ping', kind='user')", call_timeout=3.0)
        notif = b.wait_notification(
            "notifications/claude/channel", kind="user", timeout=3.0
        )
        assert_eq(
            notif["params"]["meta"]["board"], "sess-A:busy", "augmenter's key merged"
        )
        print("  ✓ set_meta_augmenter: augmented key present on an unrelated push")

        # Explicit per-call meta wins over the augmenter on a key collision.
        b.exec(
            "from repld import channel\n"
            "channel.set_meta_augmenter(lambda: {'kind': 'from-augmenter'})",
            call_timeout=3.0,
        )
        b.exec("notify('pong', kind='real')", call_timeout=3.0)
        notif = b.wait_notification(
            "notifications/claude/channel",
            timeout=3.0,
            where=lambda n: n["params"]["content"] == "pong",
        )
        assert_eq(
            notif["params"]["meta"]["kind"], "real", "explicit meta wins collision"
        )
        print("  ✓ explicit per-call meta overrides the augmenter on collision")

        # A raising augmenter drops its own contribution, not the push.
        b.exec(
            "from repld import channel\n"
            "def _boom(): raise RuntimeError('nope')\n"
            "channel.set_meta_augmenter(_boom)",
            call_timeout=3.0,
        )
        b.exec("notify('still-here', kind='survives')", call_timeout=3.0)
        notif = b.wait_notification(
            "notifications/claude/channel", kind="survives", timeout=3.0
        )
        assert_eq(notif["params"]["content"], "still-here", "push survives a raise")
        print("  ✓ a raising augmenter drops its contribution, push still lands")

        # Clearing it (None) stops the merge.
        b.exec(
            "from repld import channel\nchannel.set_meta_augmenter(None)",
            call_timeout=3.0,
        )
        b.exec("notify('clean', kind='after-clear')", call_timeout=3.0)
        notif = b.wait_notification(
            "notifications/claude/channel", kind="after-clear", timeout=3.0
        )
        assert_true(
            "board" not in notif["params"]["meta"],
            f"cleared augmenter stops merging (got {notif['params']['meta']!r})",
        )
        print("  ✓ set_meta_augmenter(None) clears it")
    finally:
        b.close()


def phase_4d_channel_spill(kernel: Kernel) -> None:
    """push_channel spills oversized content to disk (full text recoverable at
    its `[full output: ...]` path) rather than losing it to a flat clip; a
    huge `meta` value still gets the flat clip since it's attribute-shaped."""
    b = Bridge(kernel.cwd)
    try:
        b.handshake()

        b.exec("notify('x' * 10000, kind='big')", call_timeout=3.0)
        notif = b.wait_notification(
            "notifications/claude/channel", kind="big", timeout=3.0
        )
        content = notif["params"]["content"]
        m = re.search(r"\[full output: (.+)\]", content)
        assert_true(
            m is not None, f"spilled content carries a marker (got {content!r})"
        )
        assert m is not None
        spill_path = m.group(1)
        assert_true(Path(spill_path).exists(), f"spill file exists: {spill_path}")
        with open(spill_path) as f:
            full = f.read()
        assert_eq(len(full), 10000, "spill file holds the untruncated content")
        assert_true(full == "x" * 10000, "spill file content matches exactly")
        print(f"  ✓ oversized notify() content spilled to {spill_path}")

        b.exec("notify('short', kind='big', blob='y' * 5000)", call_timeout=3.0)
        notif = b.wait_notification(
            "notifications/claude/channel", kind="big", timeout=3.0
        )
        blob = notif["params"]["meta"]["blob"]
        assert_true(
            len(blob) < 5000 and "chars total" in blob,
            f"oversized meta value is flat-clipped, not spilled (got {len(blob)} chars)",
        )
        print(f"  ✓ oversized meta value clipped in place ({len(blob)} chars)")
    finally:
        b.close()
