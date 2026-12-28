"""Minimal best-practices linter for gist files, AST-based, no dependencies.

Checks:
  shape      Public functions/methods returning dict/list/Any should say
             what comes back in the docstring's summary (`gist_api._parse_summary`:
             the first line, continued to a sentence end), marked with an
             `->` (the convention in `skill://gists/conventions.md` is
             `-> {key, ...}` or `-> [{key, ...}]`, but the check only
             requires the arrow; prose like `-> the new record's id` is
             fine).
  deps       Every import of a non-stdlib, non-sibling-gist package should
             be declared in `__repld_deps__` so `gist_deps.install_deps()`
             can offer to install it for a linked project that doesn't
             already have it. Imports inside a try/except that catches
             `ImportError` are skipped: that is how a soft dependency is
             written, and requiring a declaration would defeat the point.
  legacy     A `__repld_tools__` declaration list, which nothing reads.
             Nothing warns about it either: it is simply ignored, so a
             file still carrying one silently loses its tools (or exposes
             them with a bogus single `args` parameter inferred from a
             stale handler signature). This is the only thing that says so.
  tool-name  A `_tool_*` function whose tool name is a built-in's, or whose
             name or parameter names fall outside what MCP and Claude Code
             accept. `scan_tools` skips it with a warning at boot; this
             says so before then.

  skill-fields  A `__repld_skill__` that is not a dict literal of string and
             bool values of each field's own type, that sits beside a `SKILL.md` (which is served in its
             place), or that sets a key with no effect: `name` (always the
             gist's), a field Claude Code ignores on an MCP skill
             (`allowed-tools`, `paths`, `model`, ...), or an unknown one.
             Its description is held to `skill-description` below and its
             `"body"` to `skill-tools` and `skill-body`. A `~/.repld/gists`
             gist served model-invocable with no description of its own is
             held to `skill-description` on its docstring summary, which is
             then what the model is shown.
  docstring  A public gist `skills.build_skills` serves no skill for, having
             no description (`__repld_skill__`) and no module docstring
             summary, so its API (`skill://<name>/api.md`) is served nowhere.
             A package with a `SKILL.md` is reported there instead, by
             `skill-description`.
  skill-name A public gist whose name breaks the skill naming rule, or is one
             of repld's own skills (`help.BUILTIN_SKILLS`, which take the name
             first), so the gist serves no skill and no API.
A gist that serves no skill gets only the finding that says why: its
`skill-description` findings judge a description nobody is shown, and are
held back even when that finding is suppressed.

A package gist is linted file by file; its `__init__.py`'s `__repld_deps__`
covers every submodule.

A handwritten `SKILL.md` (a package gist's, or a skill directory with no
code) is checked too, mostly for what an agent writes when the generated
skill is too thin:
  skill-name         A frontmatter `name` other than the directory's (the
                     served name is always the directory's), or a directory
                     whose name (invalid, or one of repld's own skills for a
                     skill with no code) keeps the skill from being served at
                     all. For a skill with no code, also whatever
                     `skills.build_skills` serves its name from first (a gist
                     or directory spelt with `_` or `-`, in its own dir or a
                     project's over `~/.repld/gists`), named. A directory
                     never served gets no other description or name finding.
  skill-description  No `description`, one that never says when to use the
                     skill ("Use when ...", here or in `when_to_use`), or one
                     past the served limit.
  skill-tools        A body that lists the gist's tools with their signatures
                     one per line, which the model already has from their
                     schemas, or that calls a tool the gist does not define.
  skill-body         A body past 500 lines: the whole of it is loaded with
                     the skill, so reference depth belongs in files beside it.
These are not suppressible: `SKILL.md` has no comment a reader would not see.

Suppress a finding with a `# gistlint: ignore=<rule>[,<rule>]` comment on
the flagged line or the line above it.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

from . import gist_api, gist_deps, gist_links, gists, paths, skills
from . import help as _help

_IGNORE_RE = re.compile(r"#\s*gistlint:\s*ignore=([\w,-]+)")
# `__main__` is not in `stdlib_module_names` but every process has one;
# importing it (the shared kernel namespace, per repld's own gist convention)
# is never a pip dependency to declare.
_STDLIB = set(sys.stdlib_module_names) | {"__future__", "__main__"}
_SHAPE_HINTS = frozenset({"dict", "list", "any"})
_USE_WHEN_RE = re.compile(r"\buse\s+(?:\w+\s+)?when(?:ever)?\b", re.IGNORECASE)
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_IDENT_RE = re.compile(r"[A-Za-z_]\w*")
_LIST_ITEM_RE = re.compile(r"\s*(?:[-*+]|\d+[.)]|\|)\s")
_RESTATED_MIN = 3
_SKILL_BODY_MAX_LINES = 500


# -- public API ---------------------------------------------------------------


@dataclass
class Finding:
    """One lint diagnostic: file, line, rule name and a human message."""

    path: Path
    line: int
    rule: str
    message: str

    def __str__(self) -> str:
        """Format as a single `path:line: [rule] message` string."""
        return f"{self.path}:{self.line}: [{self.rule}] {self.message}"


def lint_paths(paths: list[Path]) -> list[Finding]:
    """Run every rule against each gist entry file's every source file and its `SKILL.md`, and return the merged findings.

    A path that is itself a `SKILL.md` is a skill with no code and gets the
    skill rules alone.
    """
    findings: list[Finding] = []
    for p in paths:
        if p.name == skills.SKILL_FILE:
            findings.extend(lint_skill(p, None))
            continue
        for src in gists.gist_sources(p):
            findings.extend(lint_file(src))
        skill_md = p.parent / skills.SKILL_FILE
        if p.name == "__init__.py" and skill_md.is_file():
            findings.extend(lint_skill(skill_md, p))
    return findings


def lint_file(path: Path) -> list[Finding]:
    """Lint one gist file and return its findings.

    A file that cannot be read or parsed yields a single `syntax` finding
    rather than raising, so one bad file in a batch never takes down the run.
    """
    try:
        source = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        # Same shape as the SyntaxError below: one file we cannot check must
        # not take down a run that spans global + local + linked gists, where
        # the offending file may belong to a project you never opened.
        return [Finding(path, 1, "syntax", f"cannot read: {e}")]
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return [Finding(path, e.lineno or 1, "syntax", f"does not parse: {e.msg}")]

    ignores = _parse_ignores(source)
    findings: list[Finding] = []
    findings.extend(_check_shape(path, tree, ignores))
    findings.extend(_check_deps(path, tree, ignores))
    findings.extend(_check_legacy_tools(path, tree, ignores))
    findings.extend(_check_tool_names(path, tree, ignores))
    # A gist that serves no skill is reported for why, and a description nobody
    # is shown is not judged, even when that why is suppressed.
    unserved = _check_served_skill(path, tree)
    findings.extend(
        f
        for f in _check_skill_fields(path, tree, ignores)
        if unserved is None or f.rule != "skill-description"
    )
    if unserved is None:
        findings.extend(_check_served_summary(path, tree, ignores))
    elif not _is_ignored(unserved.line, unserved.rule, ignores):
        findings.append(unserved)
    return findings


def lint_skill(skill_md: Path, entry: Path | None) -> list[Finding]:
    """Lint a handwritten `SKILL.md`, *entry* the package gist it belongs to or None for a skill with no code."""
    try:
        text = skill_md.read_text("utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError) as e:
        return [Finding(skill_md, 1, "syntax", f"cannot read: {e}")]
    fields, body = skills.parse_frontmatter(text)
    unserved = _check_skill_served(skill_md, entry)
    if unserved is not None:
        findings = [unserved]
    else:
        findings = _check_skill_name_field(skill_md, text, fields)
        findings.extend(_check_skill_description(skill_md, text, fields, entry))
    body_start = text[: len(text) - len(body)].count("\n") + 1
    if entry is not None:
        gist = skill_md.parent.name
        findings.extend(_check_skill_tools(skill_md, body, body_start, entry, gist))
    findings.extend(
        Finding(skill_md, body_start, rule, msg)
        for rule, msg in _check_body_length(body)
    )
    return findings


# -- suppression parsing ------------------------------------------------------


def _parse_ignores(source: str) -> dict[int, set[str]]:
    """Map each line number to the set of rule names suppressed by a `# gistlint: ignore=` comment."""
    ignores: dict[int, set[str]] = {}
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type != tokenize.COMMENT:
                continue
            m = _IGNORE_RE.search(tok.string)
            if m:
                ignores.setdefault(tok.start[0], set()).update(m.group(1).split(","))
    except tokenize.TokenError:
        pass
    return ignores


def _is_ignored(line: int, rule: str, ignores: dict[int, set[str]]) -> bool:
    """Return whether `rule` is suppressed at `line` (or the line above it)."""
    for candidate in (line, line - 1):
        rules = ignores.get(candidate)
        if rules and (rule in rules or "all" in rules):
            return True
    return False


# -- shape rule ---------------------------------------------------------------


def _needs_shape_doc(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return whether `node` returns a type that needs a `->` shape hint."""
    if node.returns is None:
        return False
    if isinstance(node.returns, ast.Constant) and node.returns.value is None:
        return False
    try:
        ret = ast.unparse(node.returns).lower()
    except Exception:
        return False
    # Whole identifiers: as substrings, `Company` and `Playlist` contain a hint.
    return not _SHAPE_HINTS.isdisjoint(re.findall(r"[a-z_]\w*", ret))


def _check_shape(
    path: Path, tree: ast.Module, ignores: dict[int, set[str]]
) -> list[Finding]:
    """Flag public functions whose return type needs a `->` shape hint they lack."""
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name.startswith("_"):
            continue
        if not _needs_shape_doc(node):
            continue
        if _is_ignored(node.lineno, "shape", ignores):
            continue
        if "->" not in gist_api._parse_summary(ast.get_docstring(node)):
            ret = ast.unparse(node.returns) if node.returns else "?"
            findings.append(
                Finding(
                    path,
                    node.lineno,
                    "shape",
                    f"{node.name}() returns {ret} but its docstring's summary "
                    "has no '->' saying what comes back, e.g. "
                    "'-> {id, name, price}' (an arrow after a blank line or a "
                    "finished sentence is in the description, not the summary)",
                )
            )
    return findings


# -- deps rule ----------------------------------------------------------------

# Distribution name -> import root, for packages whose two names are unrelated.
# Deliberately short and deliberately *here* rather than in gist_deps: that
# module answers "is this installed?" from real metadata and must stay
# authoritative, while this is a hardcoded guess that only exists because lint
# is a static check and routinely runs where the dep isn't installed at all.
# The tail of aliased packages is what `# gistlint: ignore=deps` is for.
_IMPORT_ALIASES = {
    "pillow": ("PIL",),
    "beautifulsoup4": ("bs4",),
    "pyyaml": ("yaml",),
    "python-dateutil": ("dateutil",),
    "opencv-python": ("cv2",),
}

# Anything in here catches an ImportError, so an import wrapped in it is a
# soft dependency by construction. Exception/BaseException are included
# because they genuinely do catch it: the rule is "would this import raise
# out of the module", not "did the author name the tidiest exception".
_IMPORT_GUARDS = frozenset(
    {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
)


def _check_deps(
    path: Path, tree: ast.Module, ignores: dict[int, set[str]]
) -> list[Finding]:
    """Flag imports not covered by `__repld_deps__` or the sibling gist set."""
    declared = _declared_deps(tree, path) | _resolve_package_deps(path)
    siblings = _sibling_gist_names(path)
    guarded = _guarded_imports(tree)
    seen: set[str] = set()
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if node in guarded:
            continue
        if isinstance(node, ast.Import):
            names = [(alias.name, node.lineno) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0 or node.module is None:
                continue
            names = [(node.module, node.lineno)]
        else:
            continue
        for dotted, lineno in names:
            root = _root_module(dotted)
            if root in _STDLIB or root == "repld" or root in siblings:
                continue
            if root in declared or root in seen:
                continue
            if _is_ignored(lineno, "deps", ignores):
                continue
            seen.add(root)
            findings.append(
                Finding(
                    path,
                    lineno,
                    "deps",
                    f"imports '{root}' but __repld_deps__ doesn't declare it "
                    "-- won't auto-install for a project that links this gist",
                )
            )
    return findings


def _resolve_package_deps(path: Path) -> set[str]:
    """Import roots the package `__init__.py` around submodule *path* declares, else none."""
    entry = gists.gist_in_dir(gists.gists_dir_of(path), gists.gist_name(path))
    if entry is None or entry == path:
        return set()
    tree = gists._parse(entry)
    return _declared_deps(tree, entry) if tree is not None else set()


def _declared_deps(tree: ast.Module, gist_path: Path) -> set[str]:
    """Resolve `__repld_deps__` to the set of import roots it covers."""
    # Forms come from `gist_deps.classify_deps` so the linter can't recognise a
    # different set of them than the installer does. No `on_malformed`: a
    # `__repld_deps__` that won't parse declares nothing, and the `legacy`
    # rule is what reports the file itself.
    declared: set[str] = set()
    for form, value in gist_deps.classify_deps(tree, gist_path):
        if form == gist_deps.DEP_DOT:
            declared.update(_resolve_dot_dep_imports(gist_path))
        elif form == gist_deps.DEP_PATH:
            target = gist_deps.resolve_path_target(value, gist_path)
            if target.is_dir():
                declared.update(_importable_stems(target))
        else:
            declared.update(_import_names(gist_deps._parse_pkg_name(value)))
    return declared


def _resolve_dot_dep_imports(gist_path: Path) -> set[str]:
    """Resolve import roots the `'.'` self-dep provides (the gist's own project).

    Mirrors `gist_deps._resolve_dot_dep`: project root is the gist directory's
    parent, name from `[project]` in its `pyproject.toml`, directory name as
    the fallback. Unlike that function this stays quiet when there is no
    pyproject: a linter should not manufacture a finding out of a missing file.
    Shares its blind spot too: a project whose package name differs from its
    distribution name will not match either way.
    """
    project_root = gists.gists_dir_of(gist_path).parent
    pyproject = project_root / "pyproject.toml"
    name = gist_deps._read_project_name(pyproject) if pyproject.is_file() else None
    return _import_names(name or project_root.name)


def _import_names(dist: str) -> set[str]:
    """Resolve a distribution name to the set of import roots it can satisfy.

    A declaration is a *distribution* name and an import is a *module* name;
    the two are unrelated for many packages, so comparing them directly flags
    correctly-declared gists. Three tiers, cheapest first: the name normalized
    (resvg-py -> resvg_py), the installed distribution's real top-level modules
    (the same map `gist_deps._is_importable` trusts), and the static alias
    table for what is declared but not installed here.
    """
    names = {dist, dist.replace("-", "_")}
    names.update(gist_deps._distribution_import_names(dist))
    names.update(_IMPORT_ALIASES.get(_normalize_dist(dist), ()))
    return names


def _normalize_dist(name: str) -> str:
    """PEP 503 name normalization, so `Pillow` and `pillow` hit the same key."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _root_module(dotted: str) -> str:
    """Extract the top-level module name from a dotted import path."""
    return dotted.split(".")[0]


def _importable_stems(directory: Path) -> set[str]:
    """Return top-level module/package names importable from a path (dep directory)."""
    stems: set[str] = set()
    for child in directory.iterdir():
        if child.is_file() and child.suffix == ".py" and child.stem != "__init__":
            stems.add(child.stem)
        elif child.is_dir() and (child / "__init__.py").is_file():
            stems.add(child.name)
    return stems


def _sibling_gist_names(path: Path) -> set[str]:
    """Return module names importable from the gist's own project.

    Includes the gist dir's modules and packages plus anything in its `./gists/.links` manifest.
    Same-dir names are deliberately *not* filtered through
    `gists.is_public_gist_file()`: that predicate decides what gets listed and
    exposed as a gist, not what resolves at import time (the directory is on
    `sys.path` either way, so `from _helpers import x` works and is never a
    pip dep to declare). Linked names come from the manifest directly
    (`gist_links.read_links`), not the live `_linked` overlay a kernel
    populates at boot: lint is a standalone CLI invocation with no kernel
    behind it, so nothing has necessarily loaded this project's links yet.
    Without this, `triage.py`'s `from mcpclient import MCP` (mcpclient.py
    linked from a different project) read as an undeclared PyPI dependency:
    `_check_deps`'s `siblings` set never had a name only reachable through
    `.links`, and `mcpclient` is not in `_STDLIB` either. A corrupt manifest
    degrades to "no known linked names" rather than raising: that failure
    already has its own loud diagnostic elsewhere (`add`, kernel boot), and
    under-reporting one file's siblings is a smaller cost than an unrelated
    lint run crashing on it.
    """
    gists_dir = gists.gists_dir_of(path)
    names = {gists.gist_name(p) for p in gists.dir_gists(gists_dir)}
    try:
        names.update(gist_links.read_links(gists_dir))
    except ValueError:
        pass
    return names


def _guarded_imports(tree: ast.Module) -> set[ast.stmt]:
    """Collect imports the author deliberately made optional.

    `try: import x / except ImportError: x = None` is the standard way to
    write a soft dependency, and the deps rule flagging it told people to
    declare something they had gone out of their way not to require.

    Only the `try` body counts. An import in a handler is the *fallback* and
    is unguarded; one in `else`/`finally` is not covered by the handlers
    either.
    """
    guarded: set[ast.stmt] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        if not any(_catches_import_error(h) for h in node.handlers):
            continue
        for stmt in node.body:
            for child in ast.walk(stmt):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    guarded.add(child)
    return guarded


def _catches_import_error(handler: ast.ExceptHandler) -> bool:
    """Return whether `handler` would catch an `ImportError`."""
    if handler.type is None:
        return True  # bare `except:` (sloppy, but it does guard)
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(t, ast.Name) and t.id in _IMPORT_GUARDS for t in types)


# -- legacy rule --------------------------------------------------------------


def _check_legacy_tools(
    path: Path, tree: ast.Module, ignores: dict[int, set[str]]
) -> list[Finding]:
    """Flag a `__repld_tools__` declaration, which nothing reads.

    Nothing warns at tool-call time either; it is simply ignored, so a file
    still carrying one either loses its tools from `tools/list`, or, if the
    matching `_tool_x(args: dict)` handler is still there, exposes them with
    a bogus single `args` object parameter inferred from that signature. Both
    are quiet wrong answers, and this is the only thing that names them.

    The handler signature itself is deliberately not flagged:
    `_tool_x(payload: dict)` is an ordinary tool taking one object argument,
    so a check on it would fire on correct code.
    """
    node = gists._dunder_value(tree, "__repld_tools__")
    if node is None or _is_ignored(node.lineno, "legacy", ignores):
        return []
    return [
        Finding(
            path,
            node.lineno,
            "legacy",
            "__repld_tools__ is ignored -- declare tools as _tool_ functions "
            "with type hints and let the schema be inferred "
            '(Annotated[T, "..."] for a param description)',
        )
    ]


# -- skill-fields rule --------------------------------------------------------


def _check_skill_fields(
    path: Path, tree: ast.Module, ignores: dict[int, set[str]]
) -> list[Finding]:
    """Flag a `__repld_skill__` that is not served as written: its shape, a `SKILL.md` beside it, a key with no effect, a description that never says when."""
    node = gists._dunder_value(tree, "__repld_skill__")
    if node is None:
        return []
    unserved = None
    if not isinstance(node, ast.Dict):
        unserved = "__repld_skill__ must be a dict literal; it is read without importing the gist"
    elif path.name == "__init__.py" and (path.parent / skills.SKILL_FILE).is_file():
        unserved = (
            "__repld_skill__ is ignored: this package's SKILL.md is served in its place"
        )
    if unserved is not None or not isinstance(node, ast.Dict):
        if _is_ignored(node.lineno, "skill-fields", ignores):
            return []
        return [Finding(path, node.lineno, "skill-fields", unserved or "")]
    found = _check_skill_description_entry(node, gist_api.skill_fields(tree))
    found.extend(_check_skill_body(path, node))
    findings = [
        Finding(path, line, rule, msg)
        for line, rule, msg in found
        if not _is_ignored(line, rule, ignores)
    ]
    # An entry's finding is suppressed on its own line only: the entries sit on
    # consecutive lines, so the line above is another entry's comment.
    findings.extend(
        Finding(path, line, rule, msg)
        for line, rule, msg in _check_skill_entries(node)
        if not {rule, "all"} & ignores.get(line, set())
    )
    return findings


def _check_skill_description_entry(
    node: ast.Dict, fields: dict[str, str | bool | int]
) -> list[tuple[int, str, str]]:
    """A `skill-description` finding, as (line, rule, message), when a `__repld_skill__` description never says when to use the skill."""
    listed = f"{fields.get('description', '')} {fields.get('when_to_use', '')}"
    if "description" not in fields or _USE_WHEN_RE.search(listed):
        return []
    msg = (
        "the description never says when to use the skill: end it with "
        '"Use when ..." naming the requests it fits, or put that in `when_to_use`'
    )
    return [(node.lineno, "skill-description", msg)]


def _check_skill_body(path: Path, node: ast.Dict) -> list[tuple[int, str, str]]:
    """The `skill-tools` and `skill-body` findings, as (line, rule, message), for a `__repld_skill__`'s `"body"` string."""
    for key, value in zip(node.keys, node.values, strict=True):
        if (
            isinstance(key, ast.Constant)
            and key.value == "body"
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            found = _check_skill_tools(
                path, value.value, value.lineno, path, gists.gist_name(path)
            )
            return [(f.line, f.rule, f.message) for f in found] + [
                (value.lineno, rule, msg)
                for rule, msg in _check_body_length(value.value)
            ]
    return []


def _check_served_summary(
    path: Path, tree: ast.Module, ignores: dict[int, set[str]]
) -> list[Finding]:
    """A `skill-description` finding when a `~/.repld/gists` gist's skill is model-invocable and its served description, the docstring summary, never says when."""
    gists_dir = gists.gists_dir_of(path)
    name = gists.gist_name(path)
    if (
        gists_dir != paths.global_gists_dir()
        or gists.gist_in_dir(gists_dir, name) != path
        or name.startswith("_")
        or skills.skill_name(name) is None
        or (path.name == "__init__.py" and (path.parent / skills.SKILL_FILE).is_file())
    ):
        return []
    fields = gist_api.skill_fields(tree)
    stated = fields.get("description")
    if (isinstance(stated, str) and stated) or fields.get(
        "disable-model-invocation"
    ) is True:
        return []
    summary = gist_api._parse_summary(
        ast.get_docstring(tree), limit=skills.DESCRIPTION_MAX
    )
    listed = f"{summary} {fields.get('when_to_use', '')}"
    if not summary or _USE_WHEN_RE.search(listed):
        return []
    line = tree.body[0].lineno
    if _is_ignored(line, "skill-description", ignores):
        return []
    msg = (
        "this gist's skill is model-invocable and its description is the docstring "
        'summary, which never says when to load it: add "Use when ..." to the summary, '
        "or set a `__repld_skill__` description"
    )
    return [Finding(path, line, "skill-description", msg)]


def _check_served_skill(path: Path, tree: ast.Module) -> Finding | None:
    """Why a public gist serves no skill, and so no `api.md`, unsuppressed: its name is invalid or one of repld's own skills (`skill-name`), or nothing describes it (`docstring`); None when it serves one."""
    gists_dir = gists.gists_dir_of(path)
    name = gists.gist_name(path)
    if gists.gist_in_dir(gists_dir, name) != path or name.startswith("_"):
        return None
    line = tree.body[0].lineno if tree.body else 1
    served = skills.skill_name(name)
    if served is None or served in {b.name for b in _help.BUILTIN_SKILLS}:
        why, fix = (
            ("is not a valid skill name", "to lowercase letters, digits and single _")
            if served is None
            else ("is one of repld's own skills", "")
        )
        msg = (
            f"'{served or name}' {why}, so this gist serves no skill and its API is "
            f"served nowhere: rename the gist {fix}"
        ).rstrip()
        return Finding(path, line, "skill-name", msg)
    root = path.parent if path.name == "__init__.py" else None
    # A package's `SKILL.md` is served first, so its missing description is
    # reported there, by `_check_skill_description`, and not twice.
    if root is not None and (root / skills.SKILL_FILE).is_file():
        return None
    try:
        skill = skills._build_skill(name, path, root, menu_only=True)
    except OSError, UnicodeDecodeError:
        return None
    if skill is not None:
        return None
    msg = (
        "no module docstring summary, so this gist serves no skill and its API is "
        f"served nowhere (no skill://{served}/api.md): open the file with a "
        "docstring whose first sentence says what the gist is"
    )
    return Finding(path, line, "docstring", msg)


def _check_body_length(body: str) -> list[tuple[str, str]]:
    """A `skill-body` finding, as (rule, message), for a skill body past `_SKILL_BODY_MAX_LINES` lines."""
    lines = len(body.strip().splitlines())
    if lines <= _SKILL_BODY_MAX_LINES:
        return []
    msg = (
        f"the body is {lines} lines and is loaded whole with the skill: keep the "
        f"judgment under {_SKILL_BODY_MAX_LINES} lines and move reference depth into "
        "files the body names, beside SKILL.md in the gist's directory"
    )
    return [("skill-body", msg)]


def _check_skill_entries(node: ast.Dict) -> list[tuple[int, str, str]]:
    """A `skill-fields` finding, as (line, rule, message), for each `__repld_skill__` entry that is dropped or does nothing."""
    found: list[tuple[int, str, str]] = []
    for key, value in zip(node.keys, node.values, strict=True):
        line = value.lineno
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            found.append(
                (line, "skill-fields", "a key that is not a string literal is dropped")
            )
            continue
        name = key.value
        if not (
            isinstance(value, ast.Constant)
            and isinstance(value.value, str | bool | int)
        ):
            msg = f"`{name}` is dropped: only a string, bool or int literal is served"
        elif name == "name":
            msg = "`name` has no effect: the skill is always named after the gist"
        elif name in skills.IGNORED_FIELDS:
            msg = f"`{name}` has no effect: Claude Code ignores it on a skill an MCP server serves"
        elif name not in skills.HONOURED_FIELDS | skills.SPEC_FIELDS | {"body"}:
            known = ", ".join(sorted(skills.HONOURED_FIELDS))
            msg = f"`{name}` is not a skill frontmatter field (those with an effect: {known})"
        elif not skills.is_skill_field_value(name, value.value):
            wanted = "True or False" if name in skills.BOOL_FIELDS else "a string"
            msg = f"`{name}` is dropped: it must be {wanted}"
        else:
            continue
        found.append((line, "skill-fields", msg))
    return found


# -- tool-name rule -----------------------------------------------------------


def _check_tool_names(
    path: Path, tree: ast.Module, ignores: dict[int, set[str]]
) -> list[Finding]:
    """Flag a `_tool_*` function that `gists.scan_tools` would refuse to advertise."""
    findings: list[Finding] = []
    for node in ast.iter_child_nodes(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("_tool_"):
            continue
        args = node.args
        params = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
        problem = gists.tool_name_problem(node.name.removeprefix("_tool_"), params)
        if problem and not _is_ignored(node.lineno, "tool-name", ignores):
            findings.append(Finding(path, node.lineno, "tool-name", problem))
    return findings


# -- skill rules --------------------------------------------------------------


def _check_skill_served(skill_md: Path, entry: Path | None) -> Finding | None:
    """A `skill-name` finding saying why a skill directory is never served by its name, or None when nothing but its description could stop it."""
    gist = skill_md.parent.name
    served = skills.skill_name(gist)
    if gist.startswith("_"):
        msg = f"'{gist}' is private (leading _), so this skill is never served"
        return Finding(skill_md, 1, "skill-name", msg)
    if entry is None and served in {b.name for b in _help.BUILTIN_SKILLS}:
        msg = (
            f"'{served}' is one of repld's own skills, so this skill is never served: "
            "rename the directory"
        )
        return Finding(skill_md, 1, "skill-name", msg)
    if served is None:
        # A package gist's directory must stay an importable name.
        allowed = "single _" if entry is not None else "single _ or -"
        msg = (
            f"'{gist}' is not a valid skill name, so this skill is never served: "
            f"rename the directory to lowercase letters, digits and {allowed}"
        )
        return Finding(skill_md, 1, "skill-name", msg)
    if entry is not None:
        return None
    taker = _find_name_taker(skill_md.parent, served)
    if taker is None:
        return None
    msg = (
        f"{taker} takes the skill name '{served}' first, so this skill is never "
        "served: rename the directory"
    )
    return Finding(skill_md, 1, "skill-name", msg)


def _find_name_taker(root: Path, name: str) -> Path | None:
    """The gist entry or `SKILL.md` that `skills.build_skills` serves (or reserves) skill *name* from in place of code-free skill dir *root*, or None when *root* serves it or would serve nothing anyway.

    `build_skills` says whether the name is served at all; which source holds
    it is decided by identity, walking its order, since two copies of one
    skill build equal values.
    """
    dirs, linked = _resolve_skill_scope(root.parent)
    served = skills.build_skills(dirs, linked).get(name)
    claimed: set[str] = set()
    for gist, entry, source_root, user in _list_name_sources(dirs, linked, name):
        # `build_skills` keeps the first source per raw name, then the first
        # of those that builds per served name.
        if gist in claimed:
            continue
        claimed.add(gist)
        if served is None and gist != root.name:
            continue
        if served is not None:
            try:
                built = skills._build_skill(
                    gist, entry, source_root, menu_only=not user
                )
            except OSError, UnicodeDecodeError:
                continue
            if built is None:
                continue
        if entry is None and source_root == root:
            return None
        return entry or (source_root / skills.SKILL_FILE if source_root else None)
    return None


def _resolve_skill_scope(gists_dir: Path) -> tuple[list[Path], dict[str, Path]]:
    """The gist dirs and links a bridge in the project owning *gists_dir* builds its skills from, as `bridge._load_skills` passes them."""
    global_dir = paths.global_gists_dir()
    local = paths.local_gists_dir() if gists_dir == global_dir else gists_dir
    try:
        links = gist_links.read_links(local)
    except ValueError:
        links = {}
    return [local, global_dir], {n: Path(p) for n, p in links.items()}


def _list_name_sources(
    dirs: list[Path], linked: dict[str, Path], name: str
) -> list[tuple[str, Path | None, Path | None, bool]]:
    """Every gist and code-free skill dir in *dirs* and *linked* whose skill would be called *name*, as (gist, entry, root, user scope), in `skills.build_skills` order."""
    found: list[tuple[str, Path | None, Path | None, bool]] = []
    for d in dirs:
        if not d.is_dir():
            continue
        user = d == paths.global_gists_dir()
        for entry in gists.dir_gists(d):
            gist = gists.gist_name(entry)
            root = entry.parent if entry.name == "__init__.py" else None
            found.append((gist, entry, root, user))
        found.extend(
            (r.name, None, r, user) for r in skills.find_code_free_skill_dirs(d)
        )
    found.extend(
        (g, e, e.parent if e.name == "__init__.py" else None, False)
        for g, e in sorted(linked.items())
    )
    return [s for s in found if skills.skill_name(s[0]) == name]


def _check_skill_name_field(
    skill_md: Path, text: str, fields: dict[str, skills.Scalar]
) -> list[Finding]:
    """Flag a frontmatter `name` the served skill does not carry: it is always the directory's."""
    served = skills.skill_name(skill_md.parent.name)
    name = fields.get("name")
    if name is None or name == served:
        return []
    msg = (
        f"frontmatter name {name!r} is replaced by {served!r}, the directory's: "
        "delete the line, or rename the directory"
    )
    return [Finding(skill_md, _find_field_line(text, "name"), "skill-name", msg)]


def _check_skill_description(
    skill_md: Path, text: str, fields: dict[str, skills.Scalar], entry: Path | None
) -> list[Finding]:
    """Flag a missing description, one that never says when to use the skill, or one past the served limit.

    Claude Code appends `when_to_use` to the description in its listing, so a
    "Use when" there counts.
    """
    description = fields.get("description")
    if not isinstance(description, str) or not description:
        if entry is None:
            msg = (
                "no description, so this skill is never served: add `description:` "
                'saying what it does, then "Use when ..." naming the requests it fits'
            )
        elif not skills._build_description(entry):
            msg = (
                "no description and no module docstring summary, so this skill is "
                "never served: add `description:` saying what it does, then "
                '"Use when ..." naming the requests it fits'
            )
        else:
            msg = (
                "no description, so the module docstring's summary is served, which "
                "says what the gist is but not when to load it: add `description:` "
                'ending in "Use when ..." naming the requests it fits'
            )
        return [Finding(skill_md, 1, "skill-description", msg)]
    line = _find_field_line(text, "description")
    findings: list[Finding] = []
    when_to_use = fields.get("when_to_use")
    listed = (
        f"{description} {when_to_use}" if isinstance(when_to_use, str) else description
    )
    if not _USE_WHEN_RE.search(listed):
        msg = (
            "the description never says when to use the skill: end it with "
            '"Use when ..." naming the requests it fits, or put that in `when_to_use`'
        )
        findings.append(Finding(skill_md, line, "skill-description", msg))
    if len(description) > skills.DESCRIPTION_MAX:
        msg = (
            f"the description is {len(description)} characters and is cut "
            f"to {skills.DESCRIPTION_MAX} when served"
        )
        findings.append(Finding(skill_md, line, "skill-description", msg))
    return findings


def _check_skill_tools(
    skill_md: Path, body: str, body_start: int, entry: Path, gist: str
) -> list[Finding]:
    """Flag a skill body (in *skill_md*, from line *body_start*) that restates *gist*'s tool list, or names a tool it does not define."""
    tree = gist_api.surface_tree(entry)
    if tree is None:
        return []
    defined = {
        node.name
        for node in ast.iter_child_nodes(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    tools = {n.removeprefix("_tool_") for n in defined if n.startswith("_tool_")}
    prefix = f"{gist}_"
    findings: list[Finding] = []
    listed: dict[str, int] = {}
    fence = ""
    for lineno, line in enumerate(body.splitlines(), body_start):
        marker = line.lstrip()[:3]
        if marker in ("```", "~~~") and (not fence or marker == fence):
            fence = "" if fence else marker
            continue
        if fence:
            continue
        spans = _CODE_SPAN_RE.findall(line)
        for span in spans:
            name = _parse_tool_ref(span, prefix)
            if name is None or name in tools or name in defined:
                continue
            msg = f"names tool '{name}', which {gist} does not define"
            findings.append(Finding(skill_md, lineno, "skill-tools", msg))
        signature = spans[0] if spans else ""
        name = signature.split("(", 1)[0].strip()
        if "(" in signature and name in tools and _LIST_ITEM_RE.match(line):
            listed.setdefault(name, lineno)
    if len(listed) >= min(_RESTATED_MIN, len(tools)) and len(listed) >= 2:
        msg = (
            f"lists {len(listed)} tools with their signatures one per line, which "
            "the model already has from each tool's schema: keep only what a schema cannot "
            "say (which tool for which job, what to check first, what to avoid)"
        )
        findings.append(Finding(skill_md, min(listed.values()), "skill-tools", msg))
    return findings


def _parse_tool_ref(span: str, prefix: str) -> str | None:
    """The gist tool a code span calls, or None when it calls none.

    `_tool_x` names tool `x`. Otherwise only a call (`x(...)`, or
    `mcp__repld__x`) whose name carries the gist's own *prefix* counts: a bare
    prefixed word may be a parameter or a key, and an unprefixed tool may be
    the kernel's own or another gist's.
    """
    name = span.split("(", 1)[0].strip()
    if not _IDENT_RE.fullmatch(name):
        return None
    if name.startswith("_tool_"):
        return name.removeprefix("_tool_")
    called = "(" in span or name.startswith("mcp__repld__")
    name = name.removeprefix("mcp__repld__")
    return name if called and name.startswith(prefix) else None


def _find_field_line(text: str, key: str) -> int:
    """The line a frontmatter field starts on, 1 if it has none."""
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.startswith(f"{key}:"):
            return lineno
    return 1
