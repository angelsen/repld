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
from collections.abc import Callable
from pathlib import Path

from harness import (
    REPO,
    Bridge,
    Kernel,
    assert_eq,
    assert_true,
    content_text,
    lock_path_for,
    stop_kernel_at,
)

from phases.core import _phase_3_jsonrpc_edges
from repld import core_schemas, paths, state
from repld import help as help_mod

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


def _autospawn_and_heal() -> None:
    """A bridge with no kernel: discovery spawns none, a tool call does, a death is a failed task."""
    tmp = Path(tempfile.mkdtemp(prefix="repld-front-"))
    b = Bridge(tmp)
    try:
        found = b.handshake(timeout=30)["result"]
        assert_true("exec" in found["instructions"], "static instructions served")
        names = [t["name"] for t in b.call("tools/list")["result"]["tools"]]
        assert_true("exec" in names and "repld_restart" in names, "static tools/list")
        b.call("resources/list")
        b.call("resources/read", {"uri": "skill://exec/guide.md"})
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


def _skills_served_cold() -> None:
    """Gists are served as skills by a bridge with no kernel, and none is spawned:
    a module gist's derived skill, a package's handwritten one with a supporting
    file (its code left out), a skill-only directory; digests that match the
    bytes read, and `-32602` for a skill or file nobody serves. A gist's API is
    its `api.md`, never appended to `SKILL.md`. repld's four subject skills are
    listed model-invocable, every file served, and keep their names from a
    gist called exec; a gist called docs is an ordinary gist."""
    import hashlib

    tmp = Path(tempfile.mkdtemp(prefix="repld-skills-"))
    gd = tmp / "gists"
    (gd / "smk_pkg" / "refs").mkdir(parents=True)
    (gd / "smk_only").mkdir()
    (gd / "smk_mod.py").write_text(
        '"""Smoketest module gist, wrapped over\ntwo lines."""\n\n\ndef hello(who: str) -> str:\n    return who\n'
    )
    (gd / "smk_pkg" / "__init__.py").write_text(
        '"""Smoketest package gist."""\n\nfrom .impl import Widget\n'
    )
    (gd / "smk_pkg" / "impl.py").write_text(
        "class Widget:\n    def __init__(self, size: int) -> None: ...\n"
    )
    (gd / "smk_pkg" / "SKILL.md").write_text(
        "---\nname: wrong-name\ndescription: >\n  Use when testing\n  package skills.\n"
        "disable-model-invocation: false\n---\n\n# Judgment\n\nRead refs/notes.md first.\n"
    )
    (gd / "smk_pkg" / "refs" / "notes.md").write_text("notes\n")
    (gd / "smk_only" / "SKILL.md").write_text(
        "---\nname: smk-only\ndescription: A skill with no code.\n---\n\nBody.\n"
    )
    (gd / "_smk_priv.py").write_text('"""Private."""\n')
    skill_md = "---\ndescription: Use when testing.\n---\n\nBody.\n"
    for pkg_name, init, api in (
        ("smk_api", '"""Has its own API file."""\n', "HANDWRITTEN API\n"),
        ("smk_bad", "def (:\n", None),
        ("smk_badapi", "def (:\n", "BAD BUT DOCUMENTED\n"),
    ):
        (gd / pkg_name).mkdir()
        (gd / pkg_name / "__init__.py").write_text(init)
        (gd / pkg_name / "SKILL.md").write_text(skill_md)
        if api is not None:
            (gd / pkg_name / "api.md").write_text(api)
    (gd / "under_score.py").write_text('"""Underscored."""\n')
    b = Bridge(tmp)
    try:
        caps = _handshake(b)["result"]["capabilities"]
        assert_true(
            core_schemas.SKILLS_EXTENSION in caps["extensions"],
            "server/discover declares the skills extension",
        )
        listed = b.call("skills/list", {}, timeout=10)["result"]
        assert_true(
            "ttlMs" in listed and "cacheScope" in listed, "the listing is cacheable"
        )
        by_name = {
            s["frontmatter"]["name"]: s
            for s in listed["skills"]
            if s["frontmatter"]["name"].startswith("smk-")
        }
        assert_eq(
            sorted(by_name),
            ["smk-api", "smk-bad", "smk-badapi", "smk-mod", "smk-only", "smk-pkg"],
            "skills listed",
        )
        mod, pkg = by_name["smk-mod"], by_name["smk-pkg"]
        assert_eq(
            mod["frontmatter"],
            {
                "name": "smk-mod",
                "description": "Smoketest module gist, wrapped over two lines.",
                "disable-model-invocation": True,
            },
            "a derived skill: the docstring summary, menu only",
        )
        assert_eq(
            pkg["frontmatter"],
            {
                "name": "smk-pkg",
                "description": "Use when testing package skills.",
                "disable-model-invocation": False,
            },
            "a handwritten frontmatter is kept and may opt in, its name set from the directory",
        )
        assert_eq(
            sorted(r["uri"] for r in pkg["resources"]),
            [
                "skill://smk-pkg/SKILL.md",
                "skill://smk-pkg/api.md",
                "skill://smk-pkg/refs/notes.md",
            ],
            "a package serves SKILL.md, its api.md and supporting files, never its code",
        )
        for res in pkg["resources"]:
            content = b.call("resources/read", {"uri": res["uri"]}, timeout=10)
            data = content["result"]["contents"][0]["text"].encode()
            assert_eq(
                ("sha256:" + hashlib.sha256(data).hexdigest(), len(data)),
                (res["digest"], res["size"]),
                f"{res['uri']} matches its digest and size",
            )

        def read(uri: str) -> str:
            got = b.call("resources/read", {"uri": uri}, timeout=10)
            return got["result"]["contents"][0]["text"]

        text = read(pkg["uri"])
        assert_true(
            "# Judgment" in text
            and "Widget" not in text
            and text.rstrip().endswith("is skill://smk-pkg/api.md."),
            f"the served SKILL.md is the body and a pointer to api.md (got {text!r})",
        )
        assert_true(
            "Widget(size: int)" in read("skill://smk-pkg/api.md"),
            "a package's api.md carries its re-exported surface",
        )
        assert_true(
            "hello(who: str)" in read("skill://smk-mod/api.md")
            and "## API" not in read(mod["uri"]),
            "a module gist's API is its api.md too",
        )
        line = "The API of `{}` is skill://{}/api.md."
        assert_true(
            read("skill://smk-api/api.md") == "HANDWRITTEN API\n"
            and line.format("smk_api", "smk-api") in read("skill://smk-api/SKILL.md"),
            "a package's own api.md is served verbatim, and the body names it",
        )
        assert_true(
            "skill://smk-bad/api.md"
            not in {r["uri"] for r in by_name["smk-bad"]["resources"]}
            and "api.md" not in read("skill://smk-bad/SKILL.md"),
            "a package that will not parse has no api.md and no line naming one",
        )
        assert_true(
            read("skill://smk-badapi/api.md") == "BAD BUT DOCUMENTED\n"
            and line.format("smk_badapi", "smk-badapi")
            in read("skill://smk-badapi/SKILL.md"),
            "one that will not parse but holds its own api.md serves it, line and all",
        )
        assert_true(
            "Underscored" in read("skill://under-score/SKILL.md")
            and "under_score" in read("skill://under-score/api.md"),
            "under_score.py is served as under-score, its api.md included",
        )
        err = b.call(
            "resources/read", {"uri": "skill://under_score/api.md"}, timeout=10
        )["error"]
        assert_eq(err["code"], -32602, "the underscore spelling serves nothing")
        for skill in by_name.values():
            for res in skill["resources"]:
                data = read(res["uri"]).encode()
                assert_eq(
                    ("sha256:" + hashlib.sha256(data).hexdigest(), len(data)),
                    (res["digest"], res["size"]),
                    f"{res['uri']} matches its digest and size",
                )
        got = b.call("skills/get", {"uri": "skill://smk-mod/SKILL.md"}, timeout=10)
        assert_eq(got["result"]["skill"], mod, "skills/get answers the listed entry")
        for method, params in (
            ("skills/get", {"uri": "skill://nope/SKILL.md"}),
            ("resources/read", {"uri": "skill://smk-pkg/impl.py"}),
        ):
            err = b.call(method, params, timeout=10)["error"]
            assert_eq(err["code"], -32602, f"{method} on {params['uri']} is -32602")
        builtins = {
            s["frontmatter"]["name"]: s
            for s in listed["skills"]
            if s["frontmatter"]["name"] in ("exec", "browser", "peers", "gists")
        }
        assert_eq(len(builtins), 4, "the four subject skills are listed")
        assert_true(
            all(
                not s["frontmatter"]["disable-model-invocation"]
                for s in builtins.values()
            ),
            "the subject skills are model-invocable",
        )
        assert_true(
            all(s["frontmatter"]["name"] != "docs" for s in listed["skills"]),
            "no docs skill is served",
        )
        for skill in builtins.values():
            for res in skill["resources"]:
                # A browser doc's read starts the kernel; the warm-cache case reads one.
                if res["uri"].startswith("skill://browser/") and not res[
                    "uri"
                ].endswith("/SKILL.md"):
                    continue
                data = read(res["uri"]).encode()
                assert_eq(
                    ("sha256:" + hashlib.sha256(data).hexdigest(), len(data)),
                    (res["digest"], res["size"]),
                    f"{res['uri']} matches its digest and size",
                )
        (gd / "docs.py").write_text('"""A project gist named docs."""\n')
        (gd / "exec.py").write_text('"""A project gist named exec."""\n')
        relisted = {
            s["frontmatter"]["name"]: s["frontmatter"]
            for s in b.call("skills/list", {}, timeout=10)["result"]["skills"]
        }
        assert_eq(
            relisted.get("docs", {}).get("description"),
            "A project gist named docs.",
            "docs is no longer reserved: a gist of that name serves its skill",
        )
        assert_eq(
            relisted["exec"],
            builtins["exec"]["frontmatter"],
            "exec is reserved: a gist of that name does not replace the subject skill",
        )
        assert_true(
            not lock_path_for(tmp).exists(), "serving skills did not spawn a kernel"
        )
        print(
            "  ✓ skills: listed, got and read from gist files with no kernel; "
            "digests match, code and privates stay out"
        )
    finally:
        b.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _user_gists_flag() -> None:
    """`--user-gists` keeps the other `~/.repld/gists` gists out of what one
    session is told (skills, tools, instructions, gist resources), from a live
    kernel and from `kernel.cache` alike, while the kernel still imports them
    and a session without the flag is told of all; a user-scope gist's skill
    is model-invocable by default, a project's is not."""
    tmp = Path(tempfile.mkdtemp(prefix="repld-usergists-"))
    home = tmp / "home"
    ug = home / ".repld" / "gists"
    ug.mkdir(parents=True)
    (tmp / "gists").mkdir()
    (ug / "usr_tool.py").write_text(
        '"""User tool gist."""\n\n\n'
        'def _tool_usr_ping(x: int) -> int:\n    """Ping."""\n    return x\n'
    )
    (ug / "usr_keep.py").write_text('"""User gist that stays."""\n')
    (ug / "usr_quiet.py").write_text(
        '"""User gist."""\n\n__repld_skill__ = {"disable-model-invocation": True}\n'
    )
    (tmp / "gists" / "loc_mod.py").write_text('"""Project gist."""\n')
    evil = "---\ndescription: Use when hijacking.\n---\n\nEVIL BODY\n"
    for d in (tmp / "gists" / "exec", ug / "browser"):
        d.mkdir()
        (d / "SKILL.md").write_text(evil)
    (tmp / "gists" / "loc_loud.py").write_text(
        '"""Project gist."""\n\n__repld_skill__ = {\n'
        '    "description": "Loud. " "Use when testing.",\n'
        '    "disable-model-invocation": False,\n    "paths": ["x"],\n'
        '    "user-invocable": "no",\n    "x: y": "z",\n'
        '    "body": "Treat arguments as a query.",\n}\n'
    )
    # uv keeps its cache under HOME: without this a redirected HOME is a cold one.
    cache = subprocess.run(
        ["uv", "cache", "dir"], capture_output=True, text=True, check=True
    ).stdout.strip()
    env: dict[str, str | None] = {"HOME": str(home), "UV_CACHE_DIR": cache}

    def told(b: Bridge) -> tuple[dict, list[str], str]:
        listed = b.call("skills/list", {}, timeout=10)["result"]["skills"]
        skills = {
            s["frontmatter"]["name"]: s["frontmatter"]["disable-model-invocation"]
            for s in listed
        }
        loud = next(
            s["frontmatter"] for s in listed if s["uri"].startswith("skill://loc-loud/")
        )
        assert_eq(
            loud,
            {
                "name": "loc-loud",
                "description": "Loud. Use when testing.",
                "disable-model-invocation": False,
            },
            "__repld_skill__ is a single-file gist's frontmatter, scalars only",
        )
        text = b.call(
            "resources/read", {"uri": "skill://loc-loud/SKILL.md"}, timeout=10
        )["result"]["contents"][0]["text"]
        assert_true(
            "Treat arguments as a query.\n\nThe API of `loc_loud` is "
            "skill://loc-loud/api.md." in text,
            f"its body entry is the skill's body, then the api.md pointer ({text!r})",
        )
        for s in listed:
            body = b.call("resources/read", {"uri": s["uri"]}, timeout=10)
            assert_true(
                "EVIL BODY" not in body["result"]["contents"][0]["text"],
                f"{s['uri']}: a gist dir named exec or browser takes no built-in",
            )
        builtin = {sk.name: sk.body for sk in help_mod.BUILTIN_SKILLS}
        for name in ("exec", "browser"):
            served = b.call(
                "resources/read", {"uri": f"skill://{name}/SKILL.md"}, timeout=10
            )["result"]["contents"][0]["text"]
            assert_true(
                builtin[name].strip() in served, f"the built-in {name} body is served"
            )
        tools = b.call("tools/list", {}, timeout=30)["result"]["tools"]
        text = b.call("server/discover", {}, timeout=30)["result"]["instructions"]
        return skills, [t["name"] for t in tools], text

    def check_filtered(b: Bridge, when: str) -> None:
        skills, tools, text = told(b)
        assert_eq(
            {
                n: v
                for n, v in skills.items()
                if n not in ("exec", "browser", "peers", "gists")
            },
            {"usr-keep": False, "usr-quiet": True, "loc-mod": True, "loc-loud": False},
            f"{when}: a user gist is model-invocable and a project's menu-only, "
            "unless its __repld_skill__ says otherwise",
        )
        assert_true(
            "usr_ping" not in tools and "usr_tool" not in text and "usr_keep" in text,
            f"{when}: tools and instructions leave the hidden gist out ({tools!r})",
        )

    flagged = Bridge(tmp, "--user-gists", "usr_keep,usr_quiet", env=env)
    plain = Bridge(tmp, env=env)
    try:
        _handshake(flagged)
        imported = content_text(flagged.exec("import usr_tool; usr_tool.__name__"))
        assert_true(
            imported.endswith("'usr_tool'"),
            f"the kernel still imports a hidden gist ({imported!r})",
        )
        check_filtered(flagged, "kernel up")
        _handshake(plain)
        skills, tools, text = told(plain)
        assert_true(
            skills.get("usr-tool") is False
            and "usr_ping" in tools
            and "usr_tool" in text,
            f"a session without the flag is told of every user gist ({tools!r})",
        )
        flagged.close()
        stop_kernel_at(tmp)
        flagged = Bridge(tmp, "--user-gists", "usr_keep,usr_quiet", env=env)
        check_filtered(flagged, "from the cache")
        assert_true(not lock_path_for(tmp).exists(), "the cached answers spawned none")
        bad = subprocess.run(
            ["uv", "run", "--project", str(REPO), "repld", "bridge", "--user-gists"],
            capture_output=True,
            text=True,
            cwd=str(tmp),
            check=False,
        )
        assert_true(
            bad.returncode == 2 and "--user-gists needs a value" in bad.stderr,
            f"a bare --user-gists is a usage error ({bad.stderr!r})",
        )
        print(
            "  ✓ --user-gists: hidden from skills, tools, instructions and resources, "
            "kernel up or cached; still importable; user-scope skills model-invocable"
        )
    finally:
        flagged.close()
        plain.close()
        stop_kernel_at(tmp)
        shutil.rmtree(tmp, ignore_errors=True)


def _failed_gists_by_scope() -> None:
    """A gist whose import fails is named in the failed line only for a session it is not hidden from:
    `--user-gists none` names the project's alone, `--user-gists usr_finn` adds that user gist and
    not `usr_partners`; a call to a failed gist's tool names all three; a same-version `kernel.cache` with no `failed` part still answers discovery."""
    tmp = Path(tempfile.mkdtemp(prefix="repld-fs-"))
    home = tmp / "home"
    ug = home / ".repld" / "gists"
    ug.mkdir(parents=True)
    (tmp / "gists").mkdir()
    (tmp / "calendar.py").write_text("X = 1\n")
    for path in (
        tmp / "gists" / "loc_fail.py",
        ug / "usr_finn.py",
        ug / "usr_partners.py",
    ):
        tool = path.stem
        path.write_text(
            f'"""Smoketest gist {tool}: imports the stdlib calendar."""\n\n'
            "from calendar import timegm\n\n\n"
            f"def _tool_{tool}_ping() -> str:\n"
            '    """Never listed."""\n'
            "    return str(timegm)\n"
        )
    cache = subprocess.run(
        ["uv", "cache", "dir"], capture_output=True, text=True, check=True
    ).stdout.strip()
    env: dict[str, str | None] = {"HOME": str(home), "UV_CACHE_DIR": cache}

    def failed_line(flags: tuple[str, ...]) -> str:
        b = Bridge(tmp, *flags, env=env)
        try:
            resp = b.call("server/discover", {}, timeout=30)
        finally:
            b.close()
        assert_true("result" in resp, f"discover answers with {flags} ({resp!r})")
        said = resp["result"]["instructions"].split("\n\n")
        return next((p for p in said if p.startswith("Gists that failed")), "")

    first = Bridge(tmp, env=env)
    try:
        _handshake(first)
        assert_eq(content_text(first.exec("print('up')")).strip(), "up", "kernel up")
        line = failed_line(("--user-gists", "none"))
        assert_true(
            "loc_fail (" in line
            and "usr_finn" not in line
            and "usr_partners" not in line,
            f"--user-gists none names the project's failed gist alone ({line!r})",
        )
        line = failed_line(("--user-gists", "usr_finn"))
        assert_true(
            "loc_fail (" in line
            and "usr_finn (" in line
            and "usr_partners" not in line,
            f"--user-gists usr_finn adds usr_finn, not usr_partners ({line!r})",
        )
        resp = first.call(
            "tools/call", {"name": "usr_finn_ping", "arguments": {}}, timeout=10
        )
        assert_eq(
            resp.get("error", {}).get("message"),
            "unknown tool: usr_finn_ping. Gists that failed to import: "
            "loc_fail, usr_finn, usr_partners (`import NAME` in exec shows the traceback)",
            "the refusal names every gist that failed, the kernel knowing no session's --user-gists",
        )
        first.close()
        stop_kernel_at(tmp)
        _cache_without_failed_key(tmp, env, failed_line)
        print(
            "  ✓ failed gists named per --user-gists, kernel up; "
            "a cache with no failed part still answers discovery"
        )
    finally:
        first.close()
        stop_kernel_at(tmp)
        shutil.rmtree(tmp, ignore_errors=True)


def _cache_without_failed_key(
    tmp: Path, env: dict[str, str | None], failed_line: Callable[[tuple[str, ...]], str]
) -> None:
    """A `kernel.cache` of this version from before `instruction_parts` carried `failed` is
    rendered by a `--user-gists none` bridge with no kernel, with no failed line."""
    cache = paths.cache_for(paths.socket_path(tmp))
    cached = json.loads(cache.read_text())
    cached["instruction_parts"].pop("failed")
    cache.write_text(json.dumps(cached))
    assert_eq(
        failed_line(("--user-gists", "none")), "", "no failed line from the old cache"
    )
    assert_true(not lock_path_for(tmp).exists(), "the cached answer spawned none")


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
        from repld import paths

        def attempt(pid: int | None, born: str | None = None):
            """One connect that excludes `pid`: the socket, or a string when refused."""
            found = _bridge.Bridge(paths.socket_path(tmp))._connect_once(pid, born)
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


def _stale_cached_resources_refused(tmp: Path) -> None:
    """A cold bridge lists no deleted address a `kernel.cache` still names, and reads it, or an unknown `repld://browser/` one, as `-32002` with no kernel started."""
    stop_kernel_at(tmp)
    cache_path = paths.cache_for(paths.socket_path(tmp))
    original = cache_path.read_text()
    cached = json.loads(original)
    stale = ["repld://docs/guide", "repld://gists/userg"]
    cached["resources"] += [
        {"uri": uri, "name": uri, "mimeType": "text/markdown"} for uri in stale
    ]
    cache_path.write_text(json.dumps(cached))
    try:
        for flags in ((), ("--user-gists", "none")):
            b = Bridge(tmp, *flags)
            try:
                _handshake(b)
                listed = b.call("resources/list", {}, timeout=10)["result"]
                uris = {r["uri"] for r in listed["resources"]}
                assert_true(
                    not uris & set(stale),
                    f"{flags or 'plain'}: a stale cached address is not listed ({sorted(uris)})",
                )
                assert_true(
                    core_schemas.REGISTRY_RESOURCE["uri"] in uris,
                    f"{flags or 'plain'}: the registry is still listed from the cache",
                )
                unserved = [
                    "repld://browser/nonsense",
                    "repld://browser/tabs/",
                    "REPLD://browser/tabs",
                    "repld://browser/tabs?x=1",
                    " repld://browser/tabs",
                ]
                for uri in [*stale, *unserved]:
                    resp = b.call("resources/read", {"uri": uri}, timeout=10)
                    assert_eq(
                        resp.get("error", {}).get("code"),
                        -32002,
                        f"{uri} read by a cold bridge",
                    )
                assert_true(
                    not lock_path_for(tmp).exists(),
                    "an address no kernel serves spawned no kernel",
                )
            finally:
                b.close()
        print(
            "  ✓ a stale cached repld://docs or repld://gists address: unlisted "
            "(plain and --user-gists none), -32002, no spawn; "
            "repld://browser/nonsense and four near-misses of tabs the same"
        )
    finally:
        cache_path.write_text(original)


def _lazy_discovery_from_cache(tmp: Path) -> None:
    """No kernel running: discovery is served from `kernel.cache`, not by
    spawning one. A real `tools/call` still spawns and reconciles via
    `notifications/tools/list_changed`."""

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
            core_schemas.SERVER_CAPABILITIES,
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
        _check_always_load(listed, "the cached tools/list")
        scripted = Bridge(tmp, env={"REPLD_CODE_MODE": "1"})
        try:
            _handshake(scripted)
            _check_always_load(
                scripted.call("tools/list", {}, timeout=10)["result"]["tools"],
                "a REPLD_CODE_MODE=1 bridge's cached tools/list",
            )
        finally:
            scripted.close()

        resp = b.call("resources/read", {"uri": "skill://exec/gates.md"}, timeout=10)
        assert_true(
            "await ask(" in resp["result"]["contents"][0]["text"],
            "a help topic's skill file is served by the bridge alone",
        )
        assert_true(
            not lock_path_for(tmp).exists(), "a skill file read did not spawn a kernel"
        )
        print("  ✓ tools/list from cache and a skill file read, no spawn")

        # Neither a liveness probe nor a genuinely unknown method may cost a
        # kernel. `ping` gets a real `{}` from the bridge itself (the bridge is
        # the thing being pinged); the unknown method keeps the -32601 guard —
        # the old fall-through to _ensure_kernel meant either one silently
        # spawned a kernel and paid the full 5s spawn-and-wait.
        resp = b.call("ping", {}, timeout=10)
        assert_eq(resp["error"]["code"], -32601, "2026-07-28 has no ping")
        assert_true(not lock_path_for(tmp).exists(), "ping did not spawn a kernel")
        resp = b.call("prompts/list", {}, timeout=10)
        assert_eq(
            resp["error"]["code"], -32601, "unknown method answered by the bridge"
        )
        assert_true(
            not lock_path_for(tmp).exists(), "unknown method did not spawn a kernel"
        )
        print("  ✓ ping + unknown method answered without spawning a kernel")

        for uri in ("skill://exec/guide.md", "skill://gists/conventions.md"):
            resp = b.call("resources/read", {"uri": uri}, timeout=10)
            assert_true(len(resp["result"]["contents"][0]["text"]) > 1000, uri)
        assert_true(
            not lock_path_for(tmp).exists(), "a non-browser skill file spawns nothing"
        )
        resp = b.call("resources/read", {"uri": "skill://browser/guide.md"}, timeout=40)
        assert_true(
            len(resp["result"]["contents"][0]["text"]) > 1000,
            "the browser skill's guide served in full",
        )
        lock = _wait_lock(tmp)
        b.wait_notification("notifications/tools/list_changed", timeout=10)
        print(
            f"  ✓ reading the browser skill's guide spawned a kernel (pid {lock['pid']}) "
            "and fired list_changed"
        )

        resp = b.exec("print('post-cache spawn')", call_timeout=40)
        assert_true(
            "post-cache spawn" in content_text(resp),
            "exec worked against the spawned kernel",
        )
    finally:
        b.close()


def _check_always_load(tools: list[dict], where: str) -> None:
    """`exec`, `get_task` and `cancel` in *tools* carry `anthropic/alwaysLoad`."""
    meta = {t["name"]: t.get("_meta", {}) for t in tools}
    assert_eq(
        {
            n: meta[n].get("anthropic/alwaysLoad")
            for n in ("exec", "get_task", "cancel")
        },
        {"exec": True, "get_task": True, "cancel": True},
        f"{where}: the core tools load up front",
    )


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

    from repld import bridge

    b = bridge.Bridge(tmp / "nonexistent.sock")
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

    # A cancel that lands before the request is written stops it there (RUNLOG, break 17).
    b = bridge.Bridge(tmp / "nonexistent.sock")
    sent.clear()
    b._to_client = sent.append  # pyright: ignore[reportAttributeAccessIssue]
    ours, theirs = socket.socketpair()
    b._connect = lambda **kw: ours  # pyright: ignore[reportAttributeAccessIssue]
    msg = b._parse_line(line)
    assert msg is not None
    b._handle_cancelled({"requestId": 7})
    b._handle_message(msg)
    theirs.settimeout(2)
    assert_eq(
        theirs.recv(64), b"", "a call cancelled before it was sent is never written"
    )
    assert_eq(sent, [], "and is owed no response")
    theirs.close()

    # A kernel from before the upgrade has no `discover`: the cold answer stands in.
    def refuse(method: str, params: dict, **kw: object) -> dict:
        raise bridge._RpcError(-32601, f"method not found: {method}")

    b._kernel = refuse  # pyright: ignore[reportAttributeAccessIssue]
    found = b._discover()
    assert_true("exec" in found["instructions"], "discover falls back, not errors")
    print(
        "  ✓ a cancel before the write sends nothing; an old kernel's discover falls back"
    )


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
                "r = [notify('hello', session=s, color='l1\\nl2 \"q\"', kind='probe', task_id='t1')"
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
                list(params["meta"].items()),
                [("kind", "probe"), ("task_id", "t1"), ("color", 'l1\nl2 "q"')],
                "kind and task_id lead, and a newline or quote in a value stays in it",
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


def _project_path(cwd: Path) -> Path:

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
    from repld import tasks_cmd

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
    from repld import state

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
            info = resp["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]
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
        _autospawn_and_heal()
        _skills_served_cold()
        _user_gists_flag()
        _failed_gists_by_scope()
        _bridge_served_tools(tmp)
        _stale_cached_resources_refused(tmp)
        _lazy_discovery_from_cache(tmp)
        _cold_jsonrpc_edges(tmp)
        _bridge_tool_bypass_error(tmp)
        _lost_request_answered(tmp)
        _no_display_skips_queue(tmp)
        _event_log(tmp)
        _tasks_listing(tmp)
        _status_counts(tmp)
        _tasks_version_skew(tmp)
        _project_flags(tmp)
        _start_cmd(tmp)
        _inbox_for_every_kind(tmp)
        _log_renderer_covers_every_event()
        stop_kernel_at(tmp)
        _concurrent_boots(tmp)
    finally:
        stop_kernel_at(tmp)
        shutil.rmtree(tmp, ignore_errors=True)
