"""The `repld gist` command group: scaffold, fetch, stub, link, lint, list.

`new` scaffolds a local gist; `fetch` copies a GitHub gist; `stub` generates
peer forwarding shims; `add`/`rm`/`list` manage cross-project links (see
`gist_links.py`); `lint` checks gists against best practices. Dispatched from
`cli.py`'s `_SUBCOMMANDS` table.
"""

import re
import shutil
import sys
import tempfile
import textwrap
import tomllib
from pathlib import Path

from . import cli_args, gist_git, paths
from .core_schemas import PEER_LIST_METHOD

_GIST_TEMPLATE = '''\
"""{name}: TODO what it is, in 70 characters. Use when TODO the requests it fits."""

from typing import Annotated

# __repld_deps__ = ["httpx>=0.27"]  # uncomment to auto-install at boot

# The skill's frontmatter and body, with no SKILL.md beside this file; a
# description here replaces the docstring summary as the skill's.
# __repld_skill__ = {{
#     "description": "TODO what it does. Use when TODO the requests it fits.",
#     "disable-model-invocation": True,  # / menu only; ~/.repld/gists defaults to False
#     "body": "TODO which tool for which job, what to check first, what to avoid.",
# }}

# --- core logic (portable; keeps on graduation) ---


async def example(id: int) -> dict:
    """TODO: what this does. -> {{id, ...}}"""
    # token = os.environ["API_TOKEN"]  # secrets via env vars, never hardcode
    return {{"id": id}}


# --- repld wiring (shed on graduation; replace with @mcp.tool or @router.get) ---


async def _tool_{name}_example(
    id: Annotated[int, "TODO: what this id refers to"],
) -> dict:
    """TODO: what this tool does."""
    return await example(id)
'''

_TEST_TEMPLATE = '''\
"""{name} outside a kernel: `repld_standin` stands in for `repld` (needs repld-tool in this venv)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gists"))


def test_example(repld_standin):
    import {name}

    assert asyncio.run({name}._tool_{name}_example(1)) == {{"id": 1}}
    assert repld_standin.notified == []
'''

_GIST_HOSTS = ("gist.github.com", "gist.githubusercontent.com")

_SKILL_TEMPLATE = """\
---
description: TODO what {name} does, then "Use when ..." naming the requests it fits.
# disable-model-invocation: false  # in ./gists a skill is / menu only unless this is set; in ~/.repld/gists the model loads it unless this is true
---

# {name}

TODO the judgment the tool schemas can't carry: which tool for which job, what
to check first, what to avoid.
"""

_FETCH_HEADER = (
    "# source: {url}\n"
    "# fetched: {date} by `repld gist fetch` (a snapshot, not a link).\n"
    "# Edits here are yours; re-fetch with --force to take the gist's version back.\n"
)


def run_gist(argv: list[str]) -> int:
    """Dispatch `repld gist <verb>` to the handler table."""
    # Checked before the verb lookup so `--help` answers with group usage
    # even for an unknown verb. A known verb's own `wants_help` never sees
    # it, since the group's usage is the right answer when the verb itself
    # has not resolved.
    if not argv:
        _print_gist_usage()
        return 2
    cmd, rest = argv[0], argv[1:]
    entry = _GIST_COMMANDS.get(cmd)
    if entry is None:
        if cli_args.wants_help(argv):
            _print_gist_usage()
            return 0
        print(f"repld gist: unknown command '{cmd}'\n")
        _print_gist_usage()
        return 2
    return entry[0](rest)


def _print_gist_usage() -> None:
    """Print the `repld gist` top-level usage listing."""
    print("repld gist: manage tool gists")
    print()
    width = max(len(spec) for _, spec, _, _ in _GIST_COMMANDS.values())
    for _, spec, desc, _ in _GIST_COMMANDS.values():
        print(f"  repld gist {spec:<{width}}    {desc}")


def _gist_new(argv: list[str]) -> int:
    """Scaffold a new gist at `./gists/<name>.py`, or `./gists/<name>/__init__.py` with `--package` (plus a `SKILL.md` with `--skill`)."""
    from . import gist_links, skills
    from . import gists as _gists

    usage = _usage("new")
    if cli_args.wants_help(argv):
        print(usage)
        return 0
    bad = cli_args.check_args(
        "repld gist new", argv, usage, flags=("--package", "--skill"), positionals=1
    )
    if bad is not None:
        return bad
    skill = "--skill" in argv
    package = skill or "--package" in argv
    argv = [a for a in argv if a not in ("--package", "--skill")]
    if not argv:
        print(usage)
        return 2
    name = argv[0]
    if not name.isidentifier():
        print(f"error: '{name}' is not a valid Python identifier")
        return 2
    if skill and (name.startswith("_") or skills.skill_name(name) is None):
        print(
            f"error: '{name}' cannot be a skill name: lowercase letters, digits "
            "and single underscores, not leading"
        )
        return 2
    cwd = Path.cwd()
    gists_dir = paths.local_gists_dir(cwd)
    path = gists_dir / name / "__init__.py" if package else gists_dir / f"{name}.py"
    existing = _gists.gist_in_dir(gists_dir, name)
    if skill and existing is None and (gists_dir / name / "SKILL.md").exists():
        existing = gists_dir / name / "SKILL.md"
    if existing is not None:
        print(f"error: {existing} already exists")
        return 1
    try:
        links = gist_links.read_links(gists_dir)
    except ValueError as e:
        print(f"error: {e}")
        return 1
    conflict = _shadow_conflict(
        name,
        to_global=False,
        local_dir=gists_dir,
        global_dir=paths.global_gists_dir(),
        links=links,
    )
    if conflict:
        print(f"error: {conflict}")
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_GIST_TEMPLATE.format(name=name))
    print(f"created: {path}")
    if skill:
        skill_md = path.parent / "SKILL.md"
        skill_md.write_text(_SKILL_TEMPLATE.format(name=name))
        print(f"created: {skill_md}")
    print(_write_test(cwd, name))
    print()
    print("Next steps:")
    print(f"  1. Edit {path}: rename the example tool, add your logic")
    print("  2. Core functions at top (portable), repld wiring at bottom (shed later)")
    print("  3. Tools appear in tools/list automatically on next MCP call")
    print("  4. Read skill://gists/production.md when ready to graduate")
    return 0


def _write_test(root: Path, name: str) -> str:
    """Write `tests/test_<name>.py` for a project that runs pytest, never over a file; the line saying which happened."""
    test = root / "tests" / f"test_{name}.py"
    if not _has_pytest(root):
        return "no test written: pyproject.toml and pytest.ini declare no pytest"
    if test.exists():
        return f"kept: {test} already exists"
    test.parent.mkdir(exist_ok=True)
    test.write_text(_TEST_TEMPLATE.format(name=name))
    return f"created: {test}"


def _has_pytest(root: Path) -> bool:
    """Whether the project at *root* declares pytest: a `pytest.ini`, a `[tool.pytest]` table, or a `pytest` requirement."""
    if (root / "pytest.ini").is_file():
        return True
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text())
    except OSError, ValueError:
        return False
    if "pytest" in data.get("tool", {}):
        return True
    project = data.get("project", {})
    reqs = [
        *project.get("dependencies", []),
        *(
            r
            for group in project.get("optional-dependencies", {}).values()
            for r in group
        ),
        *(r for group in data.get("dependency-groups", {}).values() for r in group),
    ]
    return any(
        isinstance(r, str)
        and re.split(r"[^A-Za-z0-9._-]", r, maxsplit=1)[0].lower() == "pytest"
        for r in reqs
    )


def _usage(verb: str) -> str:
    """A verb's usage text, composed from the one table that also lists it."""
    _, spec, desc, detail = _GIST_COMMANDS[verb]
    line = f"repld gist {spec}: {desc}"
    return f"{line}\n{detail}" if detail else line


def _shadow_conflict(
    stem: str,
    *,
    to_global: bool,
    local_dir: Path,
    global_dir: Path,
    links: dict[str, str],
) -> str | None:
    """Error text if *stem* would shadow a gist outside the destination dir.

    A name that resolves in two places silently shadows one of them at import
    time (`_GistFinder` consults local dirs before the linked overlay), so
    every command that writes a fresh gist into a gists dir enforces this,
    `new` and `fetch` alike, for the reason `add_link` already did. The
    destination dir's own collision is left to the caller, because the two
    disagree there: `fetch` overwrites under `--force`, `new` never does.
    """
    from . import gists as _gists

    other = _gists.gist_in_dir(local_dir if to_global else global_dir, stem)
    if other is not None:
        scope = "locally" if to_global else "globally"
        return f"'{stem}' already exists {scope}: {other}"
    if stem in links:
        return f"'{stem}' is already linked from {links[stem]}"
    return None


def _gist_fetch(argv: list[str]) -> int:
    """Download a GitHub gist into the local or global gists dir."""
    from . import gist_links

    usage = _usage("fetch")
    if cli_args.wants_help(argv):
        print(usage)
        return 0
    to_global = "--global" in argv
    force = "--force" in argv
    rest = [a for a in argv if a not in ("--global", "--force")]
    try:
        rename = cli_args.take_value(rest, "--name")
    except ValueError as e:
        print(f"error: {e}")
        return 2
    # No `flags=`: every option this verb understands has already been
    # stripped from `rest` above, so anything still starting with `-` is
    # unknown by construction. Same ordering as `--socket` in other
    # subcommands: consume value-taking flags first, then validate.
    bad = cli_args.check_args("repld gist fetch", rest, usage, positionals=1)
    if bad is not None:
        return bad
    if not rest:
        print(usage)
        return 2

    try:
        gist_id = _parse_gist_ref(rest[0])
        description, files = _fetch_gist(gist_id)
    except (ValueError, LookupError) as e:
        print(f"error: {e}")
        return 1
    if not files:
        print(f"error: gist {gist_id} contains no .py files")
        return 1
    if rename is not None:
        if len(files) > 1:
            print(
                f"error: --name needs a single-file gist; this one has "
                f"{len(files)}: {', '.join(sorted(files))}"
            )
            return 1
        if not rename.isidentifier():
            print(f"error: '{rename}' is not a valid Python identifier")
            return 2
        files = {f"{rename}.py": next(iter(files.values()))}

    local_dir = paths.local_gists_dir()
    global_dir = paths.global_gists_dir()
    dest_dir = global_dir if to_global else local_dir
    try:
        links = gist_links.read_links(local_dir)
    except ValueError as e:
        # A corrupt manifest is an error to report, not a traceback. `add`,
        # `rm` and `list` all treat it that way.
        print(f"error: {e}")
        return 1
    collision = _fetch_collision(
        files,
        dest_dir=dest_dir,
        to_global=to_global,
        force=force,
        local_dir=local_dir,
        global_dir=global_dir,
        links=links,
    )
    if collision:
        print(f"error: {collision}")
        return 1

    written = _write_fetched(files, dest_dir, gist_id)
    _print_fetched(description, written)
    return 0


def _parse_gist_ref(ref: str) -> str:
    """The gist id from a gist.github.com URL, a raw URL, or a bare id.

    Deliberately narrow: only GitHub gists, never an arbitrary URL to a `.py`.
    The file lands somewhere a kernel imports at boot, so the set of places it
    can come from should be one a reader recognises.
    """
    import re
    from urllib.parse import urlparse

    if "/" not in ref and ":" not in ref:
        candidate = ref
    else:
        u = urlparse(ref)
        if u.scheme not in ("http", "https") or u.hostname not in _GIST_HOSTS:
            raise ValueError(
                f"not a GitHub gist URL: {ref}\n"
                "       expected https://gist.github.com/<user>/<id>, or a bare gist id"
            )
        # /<user>/<id>, /<id>, and raw URLs (/<user>/<id>/raw/<rev>/<file>)
        parts = [p for p in u.path.split("/") if p]
        if not parts:
            raise ValueError(f"no gist id in {ref}")
        candidate = parts[1] if len(parts) > 1 else parts[0]
    if not re.fullmatch(r"[0-9a-f]{8,}", candidate):
        raise ValueError(f"'{candidate}' is not a gist id")
    return candidate


def _fetch_gist(gist_id: str, timeout: float = 20.0) -> tuple[str, dict[str, str]]:
    """``(description, {filename: source})`` for a gist, `.py` files only.

    A secret gist is readable by id without a token, which is the common case
    for one you made yourself; anything needing auth is reported as such rather
    than half-attempted.
    """
    import json
    import urllib.error
    import urllib.request

    api = f"https://api.github.com/gists/{gist_id}"
    req = urllib.request.Request(
        api,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "repld"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            meta = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise LookupError(
                f"gist {gist_id} not found; deleted, or private to another "
                "account (repld does not send credentials)"
            ) from e
        raise LookupError(f"GitHub returned HTTP {e.code} for {api}") from e
    except urllib.error.URLError as e:
        raise LookupError(f"could not reach GitHub: {e.reason}") from e
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise LookupError(f"unreadable response from {api}: {e}") from e

    files: dict[str, str] = {}
    for fname, entry in (meta.get("files") or {}).items():
        if not fname.endswith(".py"):
            continue
        content = entry.get("content")
        if content is None or entry.get("truncated"):
            # Files over ~1 MB come back truncated with the body at raw_url.
            try:
                with urllib.request.urlopen(entry["raw_url"], timeout=timeout) as r:
                    content = r.read().decode("utf-8")
            except (urllib.error.URLError, KeyError, UnicodeDecodeError) as e:
                raise LookupError(f"could not read {fname}: {e}") from e
        files[fname] = content
    return meta.get("description") or "", files


def _fetch_collision(
    files: dict[str, str],
    *,
    dest_dir: Path,
    to_global: bool,
    force: bool,
    local_dir: Path,
    global_dir: Path,
    links: dict[str, str],
) -> str | None:
    """Error text if any fetched file cannot land in *dest_dir*, else None."""
    for fname in sorted(files):
        stem = fname[: -len(".py")]
        if not stem.isidentifier():
            return f"'{fname}' is not importable as a module name"
        target = dest_dir / fname
        if target.exists() and not force:
            return f"{target} already exists (use --force to overwrite)"
        package = dest_dir / stem / "__init__.py"
        if package.is_file():
            return f"{package} already exists and would shadow {target}"
        conflict = _shadow_conflict(
            stem,
            to_global=to_global,
            local_dir=local_dir,
            global_dir=global_dir,
            links=links,
        )
        if conflict:
            return conflict
    return None


def _write_fetched(files: dict[str, str], dest_dir: Path, gist_id: str) -> list[Path]:
    """Write each file under *dest_dir* with the provenance header; return the paths."""
    import datetime

    url = f"https://gist.github.com/{gist_id}"
    # Local date on purpose: a human-facing provenance stamp, not a timestamp.
    header = _FETCH_HEADER.format(url=url, date=datetime.date.today().isoformat())
    dest_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for fname, content in sorted(files.items()):
        target = dest_dir / fname
        target.write_text(header + content, encoding="utf-8")
        written.append(target)
    return written


def _print_fetched(description: str, written: list[Path]) -> None:
    """Print what landed, the deps it declares but does not install, and next steps."""
    from . import gist_deps

    if description:
        print(f"{description}\n")
    for target in written:
        print(f"fetched: {target}  ({target.stat().st_size:,} bytes)")

    # Deliberately *not* installed here, unlike `gist add`. That links code you
    # wrote in another project; this is code from a URL, and its dependency
    # list should not drive an install before you have read the file. The next
    # kernel boot prompts for them anyway, wherever there is a terminal.
    declared = gist_deps.scan_deps(paths=written)
    if declared:
        names = sorted({d.requirement for d in declared})
        print(f"\ndeclares dependencies not installed here: {', '.join(names)}")

    print()
    print("Next steps:")
    print(f"  1. Read {written[0]}; it runs in your kernel on the next boot")
    print(f"  2. repld gist lint {written[0].stem}: check it over")
    deps_note = " (and to be prompted for its deps)" if declared else ""
    print(f"  3. Restart the kernel to load it{deps_note}")


def _gist_stub(argv: list[str]) -> int:
    """Generate or check typed async forwarding stubs for a peer's gist."""
    import datetime

    from . import gist_links, peer, peer_stub

    usage = _usage("stub")
    if cli_args.wants_help(argv):
        print(usage)
        return 0
    if "--check" in argv:
        rest = [a for a in argv if a != "--check"]
        bad = cli_args.check_args(
            "repld gist stub --check", rest, usage, positionals=None
        )
        return bad if bad is not None else _gist_stub_check(rest)
    to_global = "--global" in argv
    force = "--force" in argv
    start = "--start" in argv
    rest = [a for a in argv if a not in ("--global", "--force", "--start")]
    try:
        rename = cli_args.take_value(rest, "--as")
    except ValueError as e:
        print(f"error: {e}")
        return 2
    bad = cli_args.check_args("repld gist stub", rest, usage, positionals=2)
    if bad is not None:
        return bad
    if len(rest) != 2:
        print(usage)
        return 2
    peer_arg, spec = rest
    gist, _, fn_spec = spec.partition(".")
    wanted = [n for n in fn_spec.split(",") if n] if fn_spec else None
    name = rename or gist
    if not name.isidentifier():
        print(f"error: '{name}' is not a valid Python identifier")
        return 2

    try:
        cwd, surface = _live_surface(peer_arg)
        entry, functions = peer_stub.select_functions(surface, gist, wanted)
    except (peer.PeerError, LookupError) as e:
        print(f"error: {e}")
        return 1

    local_dir = paths.local_gists_dir()
    global_dir = paths.global_gists_dir()
    dest_dir = global_dir if to_global else local_dir
    target = dest_dir / f"{name}.py"
    package = dest_dir / name / "__init__.py"
    if package.is_file():
        print(f"error: {package} already exists and would shadow {target}")
        return 1
    if target.exists():
        if not force:
            print(f"error: {target} already exists (use --force to overwrite)")
            return 1
        if peer_stub.read_stub(target) is None:
            print(f"error: {target} is not a peer stub; refusing to overwrite it")
            return 1
    try:
        links = gist_links.read_links(local_dir)
    except ValueError as e:
        print(f"error: {e}")
        return 1
    conflict = _shadow_conflict(
        name,
        to_global=to_global,
        local_dir=local_dir,
        global_dir=global_dir,
        links=links,
    )
    if conflict:
        print(f"error: {conflict}")
        return 1

    source = peer_stub.render_stub(
        cwd,
        gist,
        entry.get("doc", ""),
        functions,
        date=datetime.date.today().isoformat(),
        start=start,
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    print(f"stubbed: {target}  ({len(functions)} function(s) from {cwd})")
    for fn in functions:
        print(f"  async {fn['name']}{fn['signature']}")
    print("\nClasses and private names are not stubbed; only public functions.")
    print(f"Use it: import {name}; await {name}.{functions[0]['name']}(...)")
    return 0


def _gist_stub_check(names: list[str]) -> int:
    """Report peer stubs that have drifted from their live peer."""
    from . import peer, peer_stub

    stubs: list[Path] = []
    for d in paths.gist_dirs():
        if d.is_dir():
            seen = {p.stem for p in stubs}
            stubs += [
                p
                for p in sorted(d.glob("*.py"))
                if p.stem not in seen and peer_stub.read_stub(p)
            ]
    if names:
        wanted = set(names)
        unknown = wanted - {p.stem for p in stubs}
        if unknown:
            print(f"error: not a peer stub: {', '.join(sorted(unknown))}")
            return 1
        stubs = [p for p in stubs if p.stem in wanted]
    if not stubs:
        print("no peer stubs here")
        return 0
    counts = {"ok": 0, "stale": 0, "unchecked": 0}
    for path in stubs:
        try:
            status, details = peer_stub.check(path, lambda ref: _live_surface(ref)[1])
        except peer.PeerError as e:
            status, details = "unchecked", [str(e)]
        counts[status] += 1
        suffix = f": {'; '.join(details)}" if details else ""
        print(f"  {path.stem:<20} {status}{suffix}")
    if counts["stale"]:
        print(
            f"\n{counts['stale']} stub(s) drifted; regenerate with `repld gist stub ... --force`"
        )
    if counts["unchecked"]:
        print(
            f"\n{counts['unchecked']} stub(s) unchecked; start the peer and check again"
        )
    return 0 if counts["ok"] == len(stubs) else 1


def _live_surface(peer_ref: str) -> tuple[str, dict]:
    """The peer `peer_ref` names (a project path, a live kernel's name, or
    `host:target`) in its canonical form, with its kernel's `peer/list` body.
    Raises `PeerError` when there is no kernel to ask."""
    from . import peer, sessions

    remote = peer.parse_remote(peer_ref)
    if remote is not None:
        host, target = remote
        cwd, msg = peer.request_sync_ssh(host, target, PEER_LIST_METHOD, {})
        peer.raise_for_error(msg, peer_ref)
        return f"{host}:{cwd}", msg["result"]
    live = sessions.list_sessions()
    cwd = peer.resolve_cwd(peer_ref, live)
    row = peer.pick_session(cwd, live)
    if row is None:
        raise peer.PeerUnavailable(
            f"no kernel is running for {cwd}: start one with "
            f"`repld --project {cwd} start`"
        )
    msg = peer.request_sync(str(row["socket_path"]), PEER_LIST_METHOD, {})
    peer.raise_for_error(msg, Path(cwd).name)
    return cwd, msg["result"]


def _gist_add(argv: list[str]) -> int:
    """Add a gist: link one registered in another project, or clone a git source (`owner/repo`, a URL)."""
    usage = _usage("add")
    if cli_args.wants_help(argv):
        print(usage)
        return 0
    rest = list(argv)
    try:
        rename = cli_args.take_value(rest, "--name")
    except ValueError as e:
        print(f"error: {e}")
        return 2
    local, yes = "--local" in rest, "--yes" in rest
    rest = [a for a in rest if a not in ("--local", "--yes")]
    bad = cli_args.check_args("repld gist add", rest, usage, positionals=1)
    if bad is not None:
        return bad
    if not rest:
        print(usage)
        return 2
    if "/" in rest[0] or ":" in rest[0]:
        return _gist_add_git(rest[0], local=local, yes=yes, rename=rename)
    if local or yes or rename:
        print(
            "error: --local, --yes and --name apply to a git source (owner/repo or a URL)"
        )
        return 2
    return _gist_link(rest[0])


def _gist_link(name: str) -> int:
    """Link the gist *name* registered in another project into this one."""
    from . import gist_deps, gist_links
    from . import gists as _gists

    gists_dir = paths.local_gists_dir()
    try:
        linked = gist_links.add_link(name, gists_dir)
    except (LookupError, FileExistsError, ValueError) as e:
        print(f"error: {e}")
        return 1

    others = [n for n, _ in linked if n != name]
    src = dict(linked).get(name)
    print(f"linked: {name}  ({src})")
    if others:
        print(f"  + siblings: {', '.join(others)}")

    # Resolve deps for just the newly linked files (interactive prompt).
    missing = gist_deps.scan_deps(
        paths=[src for _, p in linked for src in _gists.gist_sources(p)]
    )
    if missing:
        gist_deps.install_deps(missing)

    print()
    print("A running kernel picks up the linked gist(s) within a few seconds.")
    return 0


def _gist_add_git(ref: str, *, local: bool, yes: bool, rename: str | None) -> int:
    """Clone a git source into the global (or `--local`) gists dir after showing what it is and asking."""
    from . import gist_deps, gist_links
    from . import gists as _gists

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not interactive and not yes:
        print("error: no terminal to ask on; pass --yes to add without asking")
        return 2
    try:
        source = gist_git.parse_source(ref)
        name = gist_git.infer_name(source, rename)
    except ValueError as e:
        print(f"error: {e}")
        return 2
    local_dir = paths.local_gists_dir()
    try:
        links = gist_links.read_links(local_dir)
    except ValueError as e:
        print(f"error: {e}")
        return 1
    dest_dir = local_dir if local else paths.global_gists_dir()
    conflict = _add_conflict(name, dest_dir, local_dir, links, to_global=not local)
    if conflict:
        print(f"error: {conflict}")
        return 1

    scratch = Path(tempfile.mkdtemp(prefix="repld-gist-"))
    try:
        checkout = scratch / name
        result = gist_git.clone(source, checkout, interactive=interactive)
        if not result.ok:
            print(f"error: {result.message}")
            return 1
        entry = checkout / "__init__.py"
        if not entry.is_file() and not (checkout / "SKILL.md").is_file():
            print(
                f"error: {source.url} has no __init__.py or SKILL.md at its root; only package gists are supported"
            )
            return 1
        _print_clone_review(source.url, checkout)
        if not yes and not _ask_yes("Add it? [y/N] "):
            print("not added")
            return 1
        if (dest_dir / name).exists():
            print(f"error: '{name}' appeared in {dest_dir} while you were deciding")
            return 1
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(checkout), str(dest_dir / name))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    added = dest_dir / name / "__init__.py"
    missing = (
        gist_deps.scan_deps(paths=_gists.gist_sources(added)) if added.is_file() else []
    )
    if missing:
        gist_deps.install_deps(missing)
    print(f"added: {name}  ({dest_dir / name}, via {result.via})")
    print("A running kernel loads it on the next import.")
    return 0


def _ask_yes(prompt: str) -> bool:
    """True only for an explicit y or yes; Ctrl-C and a closed stdin read as no."""
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except KeyboardInterrupt, EOFError:
        print()
        return False


def _add_conflict(
    name: str,
    dest_dir: Path,
    local_dir: Path,
    links: dict[str, str],
    *,
    to_global: bool,
) -> str | None:
    """Error text if a gist called *name* cannot be added to *dest_dir*, else None."""
    from . import gists as _gists

    if (dest_dir / name).exists() or _gists.gist_in_dir(dest_dir, name) is not None:
        return f"'{name}' already exists in {dest_dir}"
    return _shadow_conflict(
        name,
        to_global=to_global,
        local_dir=local_dir,
        global_dir=paths.global_gists_dir(),
        links=links,
    )


def _print_clone_review(url: str, checkout: Path) -> None:
    """Print what a cloned gist is before it is kept: origin, head, files, declared deps, lint findings."""
    from . import gist_deps, gist_lint
    from . import gists as _gists

    entry = checkout / "__init__.py"
    sources = _gists.gist_sources(entry) if entry.is_file() else []
    print(f"source:  {url}")
    print(f"head:    {gist_git.describe_head(checkout)}")
    print(
        f"files:   {len(sources)} python file(s){', SKILL.md' if (checkout / 'SKILL.md').is_file() else ''}"
    )
    to_install = (
        sorted({d.requirement for d in gist_deps.scan_deps(paths=sources)})
        if sources
        else []
    )
    print(
        f"deps:    to install: {', '.join(to_install)}"
        if to_install
        else "deps:    nothing to install"
    )
    findings = gist_lint.lint_paths([entry]) if entry.is_file() else []
    print(f"lint:    {len(findings)} finding(s)" if findings else "lint:    clean")
    print("It runs in your kernel with full access once imported: read it first.\n")


def _gist_rm(argv: list[str]) -> int:
    """Unlink a named gist, or drop all stale links and registry entries."""
    from . import gist_links, gists

    usage = _usage("rm")
    if cli_args.wants_help(argv):
        print(usage)
        return 0
    bad = cli_args.check_args(
        "repld gist rm", argv, usage, flags=("--stale",), positionals=1
    )
    if bad is not None:
        return bad
    if "--stale" in argv and any(not a.startswith("-") for a in argv):
        # --stale drops every dead link; pairing it with a name reads as
        # "only this one", which it never meant.
        print("repld gist rm: --stale takes no name\n")
        print(usage)
        return 2
    gists_dir = paths.local_gists_dir()
    try:
        if argv and argv[0] == "--stale":
            dropped = gist_links.remove_stale_links(gists_dir)
            dropped_reg = gists.remove_stale_registry_entries()
            if dropped:
                print(f"dropped stale link(s): {', '.join(dropped)}")
            else:
                print("no stale links")
            if dropped_reg:
                print(f"dropped stale registry entries: {', '.join(dropped_reg)}")
            else:
                print("no stale registry entries")
            return 0
        if not argv:
            print(usage)
            return 2
        name = argv[0]
        if gist_links.remove_link(name, gists_dir):
            print(f"unlinked: {name}")
            return 0
        print(f"error: {_explain_not_linked(name)}")
        return 1
    except ValueError as e:
        print(f"error: {e}")
        return 1


def _explain_not_linked(name: str) -> str:
    """Why `rm` has nothing to unlink for *name*: a gist that lives here is named with its path, since `rm` never deletes one."""
    from . import gists

    for d in paths.gist_dirs():
        entry = gists.gist_in_dir(d, name)
        if entry is None:
            continue
        home = entry.parent if entry.name == "__init__.py" else entry
        kind = "a git checkout" if (home / ".git").exists() else "a gist"
        return (
            f"'{name}' is not a link but {kind} at {home}. `rm` only unlinks: "
            "delete it yourself to remove it"
        )
    return f"'{name}' is not linked"


def _gist_lint(argv: list[str]) -> int:
    """Lint gist files against best practices; exit 1 on findings."""
    from . import gist_lint
    from . import gists as _gists

    usage = _usage("lint")
    if cli_args.wants_help(argv):
        print(usage)
        return 0
    bad = cli_args.check_args(
        "repld gist lint", argv, usage, flags=("--local",), positionals=None
    )
    if bad is not None:
        return bad
    local_only = "--local" in argv
    argv = [a for a in argv if a != "--local"]
    gists_dir = paths.local_gists_dir()
    # `paths.gist_dirs` is the same precedence a live kernel resolves against.
    # Needed even under `--local`: `_find_gist` resolves names against them.
    # `create=False` because linting is read-only and must not conjure
    # directories it finds nothing in.
    _gists.install(paths.gist_dirs(), create=False)

    if argv:
        targets = _resolve_lint_names(argv, local_only, gists_dir)
        if targets is None:
            return 1
    else:
        targets = _build_lint_scope(local_only, gists_dir)
        if not targets:
            print("no gists found")
            return 0

    findings = gist_lint.lint_paths(targets)
    for f in findings:
        print(f)
    if findings:
        print(
            f"\n{len(findings)} finding(s) in {len({f.path for f in findings})} file(s)"
        )
        return 1
    print(f"clean: {len(targets)} gist(s) checked")
    return 0


def _resolve_lint_names(
    names: list[str], local_only: bool, gists_dir: Path
) -> list[Path] | None:
    """The entry file, or code-free skill's `SKILL.md`, each name lints; None after printing what failed to resolve."""
    from . import gists

    targets: list[Path] = []
    errors: list[str] = []
    for name in names:
        # `--local` looks in ./gists directly: `_find_gist` has no local-only
        # mode, so it could resolve a linked copy and be rejected as non-local.
        p = None
        if local_only:
            p = gists.gist_in_dir(gists_dir, name)
            p = p or _find_code_free_skill(name, [gists_dir])
        p = (
            p
            or gists._find_gist(name)
            or _find_code_free_skill(name, paths.gist_dirs())
        )
        if p is None:
            errors.append(f"error: '{name}' not found (local, global, or linked)")
        elif local_only and _find_gist_home(p).resolve() != gists_dir.resolve():
            errors.append(f"error: '{name}' is not a local gist (found at {p})")
        else:
            targets.append(p)
    for line in errors:
        print(line)
    return None if errors else targets


def _find_code_free_skill(name: str, dirs: list[Path]) -> Path | None:
    """The `SKILL.md` of the first skill directory *name* with no code in *dirs*, or None."""
    from . import skills

    for d in dirs:
        if d / name in skills.find_code_free_skill_dirs(d):
            return d / name / skills.SKILL_FILE
    return None


def _find_gist_home(p: Path) -> Path:
    """The gist directory holding entry file *p*, or a code-free skill's `SKILL.md`."""
    from . import gists, skills

    return p.parent.parent if p.name == skills.SKILL_FILE else gists.gists_dir_of(p)


def _build_lint_scope(local_only: bool, gists_dir: Path) -> list[Path]:
    """Every entry file and code-free skill's `SKILL.md` lint checks when no name is given."""
    from . import gists, skills

    # include_private: privates aren't gists, but they are imported, so
    # their deps/shape/legacy problems are real.
    targets = sorted(
        gists.dir_gists(gists_dir)
        if local_only
        else gists._iter_gist_files(include_private=True)
    )
    for d in [gists_dir] if local_only else paths.gist_dirs():
        targets += [r / skills.SKILL_FILE for r in skills.find_code_free_skill_dirs(d)]
    return targets


def _gist_list(argv: list[str]) -> int:
    """Show local, linked, and linkable gists."""
    from . import gist_links

    usage = _usage("list")
    if cli_args.wants_help(argv):
        print(usage)
        return 0
    bad = cli_args.check_args(
        "repld gist list",
        argv,
        usage,
        flags=("--check", "--linkable"),
        positionals=0,
    )
    if bad is not None:
        return bad

    check = "--check" in argv
    gists_dir = paths.local_gists_dir()
    local = _print_local_section(gists_dir, check=check)
    if paths.global_gists_dir() != gists_dir:
        shared = _print_global_section(check=check)
    else:
        shared = []

    # Linked gists, flagging stale entries. A corrupt manifest is an error,
    # not an empty section: continuing would print a listing that silently
    # omits every linked gist and still exit 0, so a script gating on this
    # reads a truncated answer as a complete one. `add`, `rm` and `fetch`
    # all return 1 here.
    try:
        links = gist_links.read_links(gists_dir)
    except ValueError as e:
        print(f"error: {e}")
        return 1
    _print_linked_section(links)

    # Linkable: registered in other projects, not already here. Makes the valid
    # `gist add <name>` targets discoverable from the terminal (the _registry
    # MCP resource is agent-only).
    linkable = _linkable_by_project(set(local) | set(shared) | set(links))
    if "--linkable" in argv:
        _print_linkable_described(linkable)
    else:
        _print_linkable_names(linkable)

    if not local and not shared and not links and not linkable:
        print("no gists in ./gists or ~/.repld/gists")
    return 0


def _gist_pull(argv: list[str]) -> int:
    """Fast-forward every git-backed gist (or the one named) from its upstream, skipping any a pull could damage."""
    usage = _usage("pull")
    if cli_args.wants_help(argv):
        print(usage)
        return 0
    bad = cli_args.check_args("repld gist pull", argv, usage, positionals=1)
    if bad is not None:
        return bad
    roots = _git_gist_roots()
    if argv:
        roots = [(n, r) for n, r in roots if n == argv[0]]
        if not roots:
            print(f"error: no git-backed gist '{argv[0]}'")
            return 1
    if not roots:
        print("no git-backed gists (repld gist add owner/repo)")
        return 0
    failed = False
    for name, root in roots:
        result = gist_git.pull_fast_forward(root)
        failed = failed or result.status == "failed"
        _print_pull(name, result)
    return 1 if failed else 0


def _git_gist_roots() -> list[tuple[str, Path]]:
    """(name, checkout dir) of every package gist that is a git checkout, global dir first."""
    from . import gists as _gists

    roots: list[tuple[str, Path]] = []
    for d in (paths.global_gists_dir(), paths.local_gists_dir()):
        for entry in _gists.dir_gists(d):
            if entry.name == "__init__.py" and (entry.parent / ".git").exists():
                roots.append((_gists.gist_name(entry), entry.parent))
    return roots


def _print_pull(name: str, result: gist_git.PullResult) -> None:
    """Print one gist's pull outcome, with the arrived commits or the reason it was skipped or failed."""
    detail = result.detail
    if result.status == "updated":
        print(f"{name:<20} updated")
        for line in detail.splitlines():
            print(f"    {line}")
        return
    print(f"{name:<20} {result.status}{': ' + detail if detail else ''}")
    if result.status == "failed" and gist_git.is_auth_failure(128, detail):
        print(
            "    run `gh auth login` (or `gh auth setup-git`) yourself, then pull again"
        )


def _print_global_section(*, check: bool) -> list[str]:
    """Print the `~/.repld/gists` portion of `repld gist list`, with git state, and return the names."""
    from . import gists as _gists

    entries = [
        p
        for p in _gists.dir_gists(paths.global_gists_dir())
        if _gists.is_public_gist_file(p)
    ]
    if not entries:
        return []
    names = [_gists.gist_name(p) for p in entries]
    width = _name_width(names)
    print("global (~/.repld/gists):")
    for name, p in zip(names, entries, strict=True):
        print(f"  {name:<{width}} {_describe(p)}{_state_suffix(p, check=check)}")
    return names


def _name_width(names: list[str]) -> int:
    """The name column's width for one section: the longest name, 20 at least."""
    return max(20, *map(len, names))


def _describe(entry: Path) -> str:
    """What a list row says of the gist at *entry*: its docstring summary, else its first class's signature."""
    from . import gists as _gists

    return _gists._extract_doc(entry) or _gists.signature_for_path(entry)


def _state_suffix(entry: Path, *, check: bool) -> str:
    """The `  [origin branch, 2 dirty, 1 ahead]` tail for a git-backed package gist, else an empty string."""
    if entry.name != "__init__.py":
        return ""
    fetched = (
        gist_git.fetch_state(entry.parent)
        if check and (entry.parent / ".git").exists()
        else True
    )
    state = gist_git.repo_state(entry.parent)
    if state is None:
        return ""
    return f"  [{gist_git.format_state(state)}{'' if fetched else '; fetch failed'}]"


def _print_local_section(gists_dir: Path, *, check: bool = False) -> list[str]:
    """Print the local-gists portion of `repld gist list` and return their names."""
    from . import gists as _gists
    from . import peer_stub

    entries = [p for p in _gists.dir_gists(gists_dir) if _gists.is_public_gist_file(p)]
    local = [_gists.gist_name(p) for p in entries]
    if not local:
        return local
    width = _name_width(local)
    print("local (./gists):")
    for name, gist_path in zip(local, entries, strict=True):
        stub = peer_stub.read_stub(gist_path)
        if stub is not None:
            peer_name = peer_stub.peer_label(stub["peer"])
            fns = ", ".join(stub["functions"])
            print(f"  {name:<{width}} stub -> {peer_name} ({stub['gist']}): {fns}")
            continue
        lost = _gists.shadowed_copies(name, gist_path, [paths.global_gists_dir()])
        mark = f"  (shadows {', '.join(map(str, lost))})" if lost else ""
        state = _state_suffix(gist_path, check=check)
        print(f"  {name:<{width}} {_describe(gist_path)}{mark}{state}")
    return local


def _print_linked_section(links: dict[str, str]) -> None:
    """Print the linked-gists portion of `repld gist list`, flagging stale entries."""
    if not links:
        return
    width = _name_width(list(links))
    print("linked:")
    stale = 0
    for name in sorted(links):
        path = Path(links[name])
        if path.is_file():
            print(f"  {name:<{width}} {path}")
        else:
            stale += 1
            print(f"  {name:<{width}} {path}  (stale)")
    if stale:
        print()
        print(f"{stale} stale link(s); run repld gist rm --stale to drop")


def _print_linkable_names(linkable: dict[str, list[tuple[str, str]]]) -> None:
    """Print the valid `gist add <name>` targets as one wrapped line of names per project, so the section stays short however many projects exist."""
    if not linkable:
        return
    count = sum(map(len, linkable.values()))
    print(f"linkable ({count}; repld gist add <name>, --linkable for detail):")
    columns = shutil.get_terminal_size().columns
    for project in sorted(linkable):
        names = ", ".join(sorted(name for name, _ in linkable[project]))
        print(
            textwrap.fill(
                f"{project}: {names}",
                columns,
                initial_indent="  ",
                subsequent_indent="      ",
                break_long_words=False,
                break_on_hyphens=False,
            )
        )


def _print_linkable_described(linkable: dict[str, list[tuple[str, str]]]) -> None:
    """Print the valid `gist add <name>` targets by project, a row with its description for each."""
    if not linkable:
        return
    width = _name_width([name for rows in linkable.values() for name, _ in rows])
    print("linkable (other projects; repld gist add <name>):")
    for project in sorted(linkable):
        print(f"  {project}")
        for name, desc in sorted(linkable[project]):
            print(f"    {name:<{width}} {desc}")


def _linkable_by_project(here: set[str]) -> dict[str, list[tuple[str, str]]]:
    """Gists registered in other projects, grouped by project name."""
    from . import gists as _gists

    cwd = Path.cwd().resolve()
    linkable: dict[str, list[tuple[str, str]]] = {}
    for name, entry in _gists.registry().items():
        if name in here or name.startswith("_"):
            continue
        path = Path(entry.get("path", ""))
        if not path.is_file() or cwd in path.resolve().parents:
            continue
        linkable.setdefault(entry.get("project", "?"), []).append(
            (name, entry.get("description", "") or "")
        )
    return linkable


# Each entry: (handler, arg spec, one-line help, extra `<verb> --help` lines).
#
# Single source for dispatch, the `repld gist --help` listing, and each
# verb's own usage line. `_usage()` reads from this table, enforcing the
# single-source property. Keep the spec short: `_print_gist_usage` pads
# every entry to the longest one, so a flag list belongs in the detail
# lines, not here.
_GIST_COMMANDS = {
    "new": (
        _gist_new,
        "new [--package|--skill] <name>",
        "scaffold ./gists/<name>.py",
        (
            "--package scaffolds ./gists/<name>/__init__.py instead; --skill adds\n"
            "a SKILL.md beside it, served as the skill repld:<name> (`_` read as `-`).\n"
            "A project that declares pytest also gets tests/test_<name>.py on\n"
            "repld.testing's `repld_standin` fixture; an existing one is kept."
        ),
    ),
    "fetch": (
        _gist_fetch,
        "fetch <gist-url>",
        "download a GitHub gist into ./gists",
        (
            "Like `new`, but seeded from someone else's working code.\n"
            "flags: --global (install to ~/.repld/gists), --name NAME, --force"
        ),
    ),
    "stub": (
        _gist_stub,
        "stub <peer> <gist>[.fn,...] | --check [name...]",
        "generate typed async shims for a peer kernel's gist",
        (
            "The shim forwards each call to the peer (see skill://peers/guide.md), so\n"
            "its dependencies stay in the peer's own venv.\n"
            "<peer> is a project path, a live kernel's name, or host:target for\n"
            "one on another machine (reached over ssh, here and by the stub).\n"
            "flags: --as NAME, --global, --start (the stub starts a stopped peer),\n"
            "--force (regenerate an existing stub; never a hand-written gist).\n"
            "--check reports stubs that have drifted from their peer; exit 1 if any."
        ),
    ),
    "add": (
        _gist_add,
        "add <name|owner/repo|url>",
        "link a gist from another project, or clone a git source",
        (
            "A bare <name> links a gist registered in another project (no copy).\n"
            "owner/repo or a git URL clones it into ~/.repld/gists after showing\n"
            "its source, deps and lint result and asking; the checkout is yours to\n"
            "edit, commit and push. Tries git, then gh if git is refused; with no\n"
            "terminal it needs --yes and never prompts.\n"
            "flags (git sources): --local (clone into ./gists), --name NAME, --yes"
        ),
    ),
    "pull": (
        _gist_pull,
        "pull [name]",
        "fast-forward git-backed gists from their upstream",
        (
            "Skips a gist with uncommitted changes, a detached HEAD, no upstream\n"
            "or a diverged branch, and says why; only a clean fast-forward moves files."
        ),
    ),
    "rm": (
        _gist_rm,
        "rm <name> | --stale",
        "unlink a gist (or all dead links/registry entries)",
        "",
    ),
    "list": (
        _gist_list,
        "list [--check] [--linkable]",
        "show local, global, linked and linkable gists",
        (
            "A git-backed gist shows its origin, branch and what is dirty, ahead or behind.\n"
            "--check fetches first, so ahead/behind reflect the remote (needs the network).\n"
            "Linkable gists are listed by name per project; --linkable describes each."
        ),
    ),
    "lint": (
        _gist_lint,
        "lint [--local] [name...]",
        "check gist(s) against best practices",
        (
            "Default scope is everything a kernel here would import: "
            "~/.repld/gists, ./gists, and linked.\n"
            "--local restricts to ./gists, so the exit code is usable as a gate "
            "for this project alone."
        ),
    ),
}
