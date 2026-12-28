"""Auto-reloading import finder for ~/.repld/gists/ and ./gists/.

A gist is `<dir>/<name>.py` or a package `<dir>/<name>/__init__.py`; in one
dir the package wins, as it does for the import system. `gist_name`,
`gist_in_dir` and `gist_sources` state that rule for every other module.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import inspect
import json
import os
import re
import sys
import threading
import traceback
import types
import typing
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path

# Deps + links live in sibling modules. Intentional two-way cycle: they do
# `from . import gists` back; all cross-module access is module.attr at call
# time (never `from x import y`), which is cycle-safe and keeps test
# monkeypatching (e.g. gists.registry) effective.
from . import gist_deps, gist_links, paths
from .channel import push_kind

# Source introspection: AST in, API text out. `gist_api` imports nothing from
# repld, so unlike the siblings above it is not part of that cycle and a plain
# `from` is safe. `gist_links`, `gist_deps`, `gist_lint` and `gist_cmd` reach
# `_parse` / `_dunder_value` / `signature_for_path` as `gists.<name>`, the
# cycle contract described above, true whichever module defines them.
from .gist_api import (
    _dunder_value,  # noqa: F401  (re-exported: gist_deps/gist_lint call gists._dunder_value)
    _extract_doc,
    _parse,  # noqa: F401  (re-exported: gist_deps/gist_links/gist_lint call gists._parse)
    _parse_summary,
    _usage_value,
    import_hint_for_path,
    signature_for_path,
    surface_tree,
)
from .state import atomic_write_json

__all__ = [
    "add_search_dir",
    "dir_gists",
    "failed_imports",
    "gist_in_dir",
    "gist_name",
    "gist_sources",
    "gists_dir_of",
    "hint_for_name",
    "install",
    "load",
    "registry",
    "registry_summary",
    "remove_stale_registry_entries",
    "resolve",
    "resolve_tool",
    "scan",
    "scan_tools",
    "search_dirs",
    "signature",
    "signature_for_path",
    "usage_for",
]

# -- module state ----

# Module names managed by the gist finder (populated by _GistFinder)
_managed: dict[str, Path] = {}                 # fullname to source .py path
_mtimes: dict[str, tuple[int, int, int]] = {}  # fullname to last `_file_key`
_importers: dict[str, set[str]] = {}           # gist to the managed gists that imported it
_installed_dirs: list[Path] = []               # set by install()
_loaded: dict[str, Path] = {}                  # `load`'s private module name to its entry file
_reload_lock = threading.Lock()

# Subset of _managed sourced from a 'path:' dep directory rather than a real
# gist dir or link. Still gets _check_reload's mtime-eviction, but is excluded
# from _register(), which assumes gist authoring conventions
# (docstring-as-description, registry entries) that don't apply to vendored
# third-party code.
_path_dep_modules: set[str] = set()

# Dedup warnings (malformed __repld_deps__, un-inspectable tool signatures,
# failed imports) so boot warns once but subsequent tools/list scans stay quiet.
_malformed_warned: set[str] = set()

# Python type to JSON Schema type, for inferring tool input schemas from
# _tool_* function signatures.
_TYPE_MAP: dict[object, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}

_REGISTRY_PATH = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    / "repld"
    / "gist-registry.json"
)

# (name, path) pairs already written to the registry this process, avoiding a
# full read-parse-write of the registry JSON on every re-import.
_registered: set[tuple[str, str]] = set()

# Venvs this kernel has already declined to adopt, so the check isn't redone
# on every failed import. Sound to cache: the only reason to decline is a
# Python version mismatch, and this process's version cannot change.
_unusable_venvs: set[Path] = set()

# A top-level import that failed even after recovery, with the sys.path state
# it failed against.
_missing: dict[str, tuple[tuple, ModuleNotFoundError]] = {}

# A gist whose import raised during the last `scan_owned_tools`, by name: its file and the reason.
_failed: dict[str, tuple[Path, str]] = {}

# -- registry ----


def _warn_once(key: str, msg: str) -> None:
    """Print *msg* to stderr the first time *key* is seen; silent on repeats."""
    if key in _malformed_warned:
        return
    _malformed_warned.add(key)
    print(msg, file=sys.stderr)


def _read_registry() -> dict:
    """Return the gist registry as a dict, or {} on missing or corrupt file.

    `UnicodeDecodeError` is caught because `read_text("utf-8")` raises it
    as a ValueError (not an OSError or JSONDecodeError), and a non-UTF-8
    registry is exactly as corrupt as an unparseable one.
    """
    if not _REGISTRY_PATH.is_file():
        return {}
    try:
        data = json.loads(_REGISTRY_PATH.read_text("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        _warn_once(
            "registry:corrupt",
            f"repld: gist registry {_REGISTRY_PATH} is corrupt ({exc}), "
            "treating as empty",
        )
        return {}
    return data


def _register(name: str) -> None:
    """Record a gist import in the central registry. Best-effort, never raises."""
    try:
        src = _managed.get(name)
        if src is None:
            return
        if (name, str(src)) in _registered:
            return
        _REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
        reg = _read_registry()
        doc = _extract_doc(src)
        reg[name] = {
            "path": str(src),
            "description": doc,
            "project": str(Path.cwd()),
            "last_used": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        atomic_write_json(_REGISTRY_PATH, reg, indent=2)
        _registered.add((name, str(src)))
    except Exception:
        pass


def registry() -> dict:
    """Return {name: {path, description, project, last_used}} from the gist registry."""
    return _read_registry()


def remove_stale_registry_entries() -> list[str]:
    """Drop every registry entry whose path is gone. Return the removed names.

    Separate from `gist_links.remove_stale_links`: that prunes a project's own
    `./gists/.links` manifest, this prunes the cross-project registry (a
    rename or move elsewhere leaves an entry here that `gist add` then refuses
    on, since `link_targets` treats an unresolvable name as a hard error).
    """
    reg = _read_registry()
    stale = [n for n, e in reg.items() if not Path(e.get("path", "")).is_file()]
    if stale:
        for n in stale:
            del reg[n]
        _REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(_REGISTRY_PATH, reg, indent=2)
    return stale


def registry_summary() -> str:
    """Render the cross-project registry as text, grouped by project (recent first).

    A name already resolvable in this project (local, global, or already
    linked) is marked ``(already here)`` rather than left to read as another
    candidate for ``repld gist add``. `_iter_gist_files` is the same
    local-or-linked check `gist_cmd`'s ``linkable`` section filters by
    (`gist_cmd._gist_list`'s local, global and linked names); this resource uses
    it so the collision is surfaced before `add`'s own refusal, not after.
    """
    reg = registry()
    if not reg:
        return "(gist registry empty, import a gist in any project to populate it)"
    here = {gist_name(p) for p in _iter_gist_files(include_private=True)}
    by_project: dict[str, list[tuple[str, dict]]] = {}
    for name, entry in reg.items():
        by_project.setdefault(entry.get("project", "?"), []).append((name, entry))
    lines = [
        "Gist registry, every gist seen across projects.",
        "Link one into the current project: repld gist add <name>",
        "(already here) means the name resolves in this project already, don't add it.",
        "",
    ]
    for project, entries in sorted(
        by_project.items(),
        key=lambda kv: max((e.get("last_used", "") for _, e in kv[1]), default=""),
        reverse=True,
    ):
        lines.append(project)
        for name, entry in sorted(entries, key=lambda x: x[0]):
            stale = "" if Path(entry.get("path", "")).is_file() else "  (stale)"
            already = "  (already here)" if name in here else ""
            date = (entry.get("last_used", "") or "")[:10]
            desc = entry.get("description", "") or ""
            lines.append(f"  {name:<22} {date}  {desc}{already}{stale}")
        lines.append("")
    return "\n".join(lines).rstrip()


def gist_name(p: Path) -> str:
    """The import name of the gist that source file *p* belongs to."""
    top = p.relative_to(gists_dir_of(p)).parts[0]
    return top.removesuffix(".py")


def gists_dir_of(p: Path) -> Path:
    """The gist directory holding source file *p*: a known gist dir, else the first ancestor that is no package."""
    roots = {*_installed_dirs, *map(_linked_root, gist_links._linked.values())}
    d = p.parent
    while d not in roots and (d / "__init__.py").is_file():
        d = d.parent
    return d


def _linked_root(entry: Path) -> Path:
    """The gist dir a linked entry file sits in."""
    return entry.parent.parent if entry.name == "__init__.py" else entry.parent


def gist_in_dir(d: Path, name: str) -> Path | None:
    """Entry file of gist *name* directly in *d*, the package first, or None."""
    for p in (d / name / "__init__.py", d / f"{name}.py"):
        if p.is_file():
            return p
    return None


def shadowed_copies(name: str, winner: Path, dirs: Iterable[Path]) -> list[Path]:
    """Entry files of gist *name* in *dirs* that lose to *winner*, in *dirs* order."""
    return [
        p
        for d in dirs
        if (p := gist_in_dir(d, name)) is not None and not p.samefile(winner)
    ]


def gist_sources(p: Path) -> list[Path]:
    """Every source file of the gist whose entry file is *p*, *p* first.

    A package's files are those of it and its subpackages; a directory with no
    `__init__.py` (tests, a venv) is not imported as part of it.
    """
    if p.name != "__init__.py":
        return [p]
    files: list[Path] = []
    todo = [p.parent]
    while todo:
        d = todo.pop()
        files.extend(f for f in d.glob("*.py") if f != p)
        todo.extend(sub.parent for sub in d.glob("*/__init__.py"))
    return [p, *sorted(files)]


def is_public_gist_file(p: Path) -> bool:
    """True unless the gist's name starts with an underscore."""
    return not gist_name(p).startswith("_")


def dir_gists(d: Path) -> list[Path]:
    """Entry files of every gist directly in *d*, name-sorted, a package shadowing a module."""
    entries = {p.stem: p for p in d.glob("*.py") if p.name != "__init__.py"}
    entries.update({p.parent.name: p for p in d.glob("*/__init__.py")})
    return [entries[n] for n in sorted(entries)]


def user_scope_gists(dirs: list[Path]) -> set[str]:
    """Names of the public gists in *dirs* that resolve to `~/.repld/gists`: found there, and shadowed by no earlier dir."""
    user = paths.global_gists_dir()
    seen: set[str] = set()
    found: set[str] = set()
    for d in dirs:
        names = {gist_name(p) for p in dir_gists(d)} - seen
        if d == user:
            found |= {n for n in names if not n.startswith("_")}
        seen |= names
    return found


def _iter_gist_files(*, include_private: bool = False):
    """Yield gist entry files: installed dirs first, then linked.

    Deduped by name so a local gist shadows a linked one of the same name, and
    stale linked paths are skipped.

    Private (underscore-prefixed) files are excluded by default: they are
    importable (the directory is on sys.path) but deliberately not gists,
    so they must stay out of the MCP instructions, tool discovery, and name
    hints. ``include_private=True`` is for the consumers that care about every
    file a kernel here can import, regardless of whether it is exposed as a
    gist: dependency scanning and ``repld gist lint``.
    """
    seen: set[str] = set()
    for d in _installed_dirs:
        if not d.is_dir():
            continue
        for p in dir_gists(d):
            name = gist_name(p)
            if (not include_private and not is_public_gist_file(p)) or name in seen:
                continue
            seen.add(name)
            yield p
    for name, p in gist_links.linked_items():
        # link_targets() co-links siblings without a public/private check, so a
        # private can land in the manifest; it gets the same treatment here as
        # a local one. Imports are unaffected either way: _GistFinder resolves
        # through the gist_links._linked overlay, not through this iterator.
        if name in seen or (not include_private and not is_public_gist_file(p)):
            continue
        seen.add(name)
        yield p


# -- import machinery ----


def _file_key(p: Path) -> tuple[int, int, int]:
    """Identity of a file's current content: `(mtime_ns, inode, size)`."""
    st = p.stat()
    return st.st_mtime_ns, st.st_ino, st.st_size


def _forget(fullname: str) -> None:
    """Drop everything tracked for *fullname*, so the next import resolves it afresh."""
    sys.modules.pop(fullname, None)
    _managed.pop(fullname, None)
    _mtimes.pop(fullname, None)
    _path_dep_modules.discard(fullname)
    _evict(fullname)


def _evict(fullname: str) -> None:
    """Drop *fullname*'s whole package from `sys.modules`, then, transitively, every gist that imported it.

    A package reloads as one: `from . import sub` in a re-run `__init__` passes
    the hook as the package, so a cached `top.sub` would survive it stale.
    The importers' own files are unchanged, so `_claim_change` never sees them,
    but a `from changed import f` bound the old `f`; only a re-import rebinds
    it. The edges are rebuilt by the hook as the importers load again.
    """
    top = fullname.partition(".")[0]
    for name in list(sys.modules):
        if name == top or name.startswith(top + "."):
            sys.modules.pop(name, None)
    for name in tuple(_importers.pop(top, ())):
        if name in _managed:
            _evict(name)


def _is_shadowed(fullname: str, src: Path) -> bool:
    """Whether a higher-precedence gist file now resolves *fullname* instead of *src*."""
    if "." in fullname or fullname in _path_dep_modules:
        return False
    resolved = _find_gist(fullname)
    return resolved is not None and resolved != src


def _claim_change(fullname: str, src: Path) -> bool:
    """Evict *fullname* if *src* changed; True only for the one caller that did.

    The new key is recorded here rather than by `find_spec`, or a second thread
    (an IPC reader serving `tools/list`, a cell) would evict the module the
    first is still reloading and run its top-level code twice. A reload that
    fails stays retried: the module is already out of `sys.modules`.
    """
    with _reload_lock:
        prev = _mtimes.get(fullname)
        key = _file_key(src)
        if prev is None or key == prev:
            return False
        _mtimes[fullname] = key
        # A `.pyc` is trusted on the source's whole-second mtime and size, so a
        # same-size edit within that second would load the old bytecode.
        with contextlib.suppress(OSError):
            Path(importlib.util.cache_from_source(str(src))).unlink(missing_ok=True)
        _evict(fullname)
        return True


def _check_reload(fullname: str) -> None:
    """Check *fullname* and every gist it imported, so an edit below it reaches it.

    Importing `a` after only `b.py` changed must still reload `a` when `a`
    did `from b import f`; `_check_one` evicts the importers of what changed.
    A package's loaded submodules are checked with it.
    """
    seen: set[str] = set()
    todo = [fullname]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo.extend(d for d, users in list(_importers.items()) if name in users)
        todo.extend(m for m in list(_managed) if m.startswith(name + "."))
        _check_one(name)


def _check_one(fullname: str) -> None:
    """Evict a changed, deleted or shadowed gist so the next import resolves it afresh.

    Any difference in `_file_key` counts as a change, not only a newer mtime:
    a restored backup or a `mv`-replaced file keeps or lowers the mtime.
    Also re-checks `__repld_deps__` for just this file and prompts for anything
    newly declared. `scan_deps()` runs once at boot, so without this a
    dependency added mid-session would sit unchecked until the whole process
    restarted.
    """
    src = _managed.get(fullname)
    if src is None:
        return
    if not src.is_file() or _is_shadowed(fullname, src):
        _forget(fullname)
        return
    if not _claim_change(fullname, src):
        return
    # A fixed gist that breaks again must warn again.
    stale = {k for k in _malformed_warned if k.startswith((f"{src}:", f"{fullname}:"))}
    _malformed_warned.difference_update(stale)
    missing = gist_deps.scan_deps(paths=[src])
    if missing:
        gist_deps.install_deps(missing)


def _scan_new_deps(src: Path) -> None:
    """First-sight `__repld_deps__` scan for a module find_spec hasn't tracked yet.

    Boot-time `scan_deps()` covers everything that exists when the kernel starts;
    `_check_reload`'s edit-triggered rescan covers every later change. Neither
    covers a gist written and imported for the first time in the same session.
    This closes that gap at the one point a never-before-seen module is
    guaranteed to pass through.
    """
    missing = gist_deps.scan_deps(paths=[src])
    if missing:
        gist_deps.install_deps(missing)


class _GistFinder(importlib.abc.MetaPathFinder):
    """Finder that checks gist directories and tracks mtimes for auto-reload.

    Also checks 'path:' dep directories (see `gist_deps._path_dep_dirs`), so
    vendored code gets the same reload tracking as gists. Modules found
    there are flagged in `_path_dep_modules` to skip gist-specific side
    effects on import.

    Must be placed first in `sys.meta_path` so it is consulted before the
    standard PathFinder can return the cached module.
    """

    def __init__(self, dirs: list[Path]) -> None:
        """Bind the gist directories to search."""
        self._dirs = dirs

    @staticmethod
    def _track(
        fullname: str, p: Path, search_root: Path | None
    ) -> importlib.machinery.ModuleSpec | None:
        """Record a hit for auto-reload and build its spec.

        The mtime bookkeeping is the whole point of this finder, so it lives in
        one place rather than once per search root. The three scans below
        differ only in where they look and what they do afterwards.
        """
        if fullname not in _managed:
            _scan_new_deps(p)
        _managed[fullname] = p
        _mtimes[fullname] = _file_key(p)
        return importlib.util.spec_from_file_location(
            fullname,
            p,
            submodule_search_locations=(
                [str(search_root)] if search_root and p.name == "__init__.py" else None
            ),
        )

    @staticmethod
    def _find_in(
        dirs: Iterable[str | Path], parts: list[str]
    ) -> tuple[Path, Path] | None:
        """First (file, package-root) match for a dotted name under *dirs*."""
        for d in dirs:
            candidate = Path(d).joinpath(*parts)
            # Check package (dir/__init__.py) or module (.py)
            for p in [candidate / "__init__.py", candidate.with_suffix(".py")]:
                if p.is_file():
                    return p, candidate
        return None

    def find_spec(
        self,
        fullname: str,
        path: object,
        target: object = None,
    ) -> importlib.machinery.ModuleSpec | None:
        """Resolve *fullname* through gist dirs, linked gists, then path-dep dirs."""
        parts = fullname.split(".")
        hit = self._find_in(self._dirs, parts)
        if hit is not None:
            return self._track(fullname, hit[0], hit[1])
        # A gist loaded by path, else a cross-project linked one (exact name
        # only; local dirs win above, same precedence rule as _find_gist and
        # _iter_gist_files). A loaded package's module name is not its dir's.
        linked = _loaded.get(parts[0]) or gist_links.linked_path(parts[0])
        if linked is not None and linked.name == "__init__.py":
            hit = self._find_in(
                [linked.parent.parent], [linked.parent.name, *parts[1:]]
            )
            if hit is not None:
                return self._track(fullname, hit[0], hit[1])
        elif linked is not None and len(parts) == 1:
            return self._track(fullname, linked, None)
        # 'path:' dep directories (vendored code prepended to sys.path).
        # Same mtime tracking as above, flagged in _path_dep_modules so the
        # import hook skips the gist-authoring side effects for it.
        hit = self._find_in(gist_deps._path_dep_dirs, parts)
        if hit is not None:
            _path_dep_modules.add(fullname)
            return self._track(fullname, hit[0], hit[1])
        return None


def _path_state() -> tuple:
    """Snapshot sys.path directory mtimes and the project venv path.

    Installing a top-level package changes its directory's mtime, and a `.venv`
    that appears after boot is adopted by `_recover_missing_import`.
    """
    from . import bind

    state = []
    for entry in sys.path:
        try:
            state.append((entry, os.stat(entry or ".").st_mtime_ns))
        except OSError:
            state.append((entry, None))
    return tuple(state), str(bind.project_venv())


def _recover_missing_import(original: Callable, args: tuple) -> types.ModuleType:
    """Last chance for a failed import: adopt a late project venv, then retry.

    Retries the import, never the caller's cell. Re-running a cell would
    break the rule that ``exec`` runs arbitrary code exactly once (a cell that
    POSTs and then hits a bad import would POST twice). An import is idempotent.

    Two things get fixed here, both of which look identical to user code:
    a package installed into the bound venv since this kernel started (Python
    caches the failed lookup, so it stays missing until the caches are
    invalidated), and a ``.venv`` that only appeared after boot.

    A plain "module X is missing" memo would be wrong: a `uv add` mid-session
    has to be picked up. So a failed top-level name is remembered together
    with `_path_state()`, and the retry is skipped only while no sys.path
    directory has changed; installing a package changes its directory's mtime.
    Guarded imports (``try: import x / except ImportError``) on a hot path are
    why this matters: DuckDB tries ``import pandas`` on every query, and an
    unconditional `invalidate_caches` + retry rescanned every sys.path entry each
    time. The venv check stays per call and is memoized (see `_unusable_venvs`).
    """
    import importlib

    from . import bind

    venv = bind.project_venv()
    adopted = False
    if venv is not None and venv not in _unusable_venvs and not bind.is_bound(venv):
        added = bind.adopt(venv)
        if added is None:
            _unusable_venvs.add(venv)
        else:
            adopted = True
            push_kind(f"[repld] bound {venv}, its packages are now importable", "venv")
    name, level = args[0], args[4]
    # Only a top-level absolute name can be memoized: a submodule appearing
    # inside an existing package changes that package's directory, which
    # `_path_state` does not look at.
    key = name if level == 0 and name and "." not in name else None
    state = _path_state() if key else None
    seen = _missing.get(key) if key else None
    if seen is not None and not adopted and seen[0] == state:
        # Same failure against the same directories: invalidate_caches + retry
        # would rescan every sys.path entry for nothing (a library's guarded
        # `import pandas` on every call costs ~4 ms each).
        prev = seen[1]
        raise ModuleNotFoundError(str(prev), name=prev.name, path=prev.path) from None
    importlib.invalidate_caches()
    try:
        result = original(*args)
    except ModuleNotFoundError as retried:
        explained = _explain_missing(retried, venv)
        if key and state is not None:
            _missing[key] = (state, explained)
        raise explained from None
    if key:
        _missing.pop(key, None)
    return result


def _explain_missing(
    exc: ModuleNotFoundError, venv: Path | None
) -> ModuleNotFoundError:
    """Enrich a `ModuleNotFoundError` when the package sits in a version-mismatched venv.

    A bare "No module named 'partbridge'" is true but unhelpful when the
    package is sitting right there in a venv this interpreter can't use.
    """
    from . import bind

    missing = (exc.name or "").split(".")[0]
    if not missing or venv is None or bind.version_matches(venv):
        return exc
    sp = bind.site_packages(venv)
    if sp is None:
        return exc
    present = (
        (sp / missing).is_dir()
        or (sp / f"{missing}.py").is_file()
        or any(sp.glob(f"{missing}-*.dist-info"))
        or any(sp.glob(f"{missing.replace('_', '-')}-*.dist-info"))
    )
    if not present:
        return exc
    want = bind.venv_python_version(venv)
    running = f"{sys.version_info[0]}.{sys.version_info[1]}"
    target = f"{want[0]}.{want[1]}" if want else "?"
    return ModuleNotFoundError(
        f"{exc}, but '{missing}' is installed in {venv} (Python {target}), "
        f"and this kernel is Python {running}. Its compiled packages can't be "
        f"loaded across versions; call the repld_restart tool (or `repld "
        f"restart`) to rebind the kernel to the project.",
        name=exc.name,
        path=exc.path,
    )


class _GistImportHook:
    """Wraps `builtins.__import__` to check for stale gist modules before import."""

    def __init__(self, original: Callable) -> None:
        """Wrap *original* (normally `builtins.__import__`)."""
        self._original = original

    def __call__(
        self,
        name: str,
        globals: dict | None = None,
        locals: dict | None = None,
        fromlist: tuple = (),
        level: int = 0,
    ) -> types.ModuleType:
        """Check for stale gists, delegate to the real import, and register on success."""
        # Resolve the fully-qualified module name for relative imports
        if level > 0 and globals is not None:
            package = globals.get("__package__") or ""
            if level > 1:
                parts = package.rsplit(".", level - 1)
                package = parts[0] if parts else ""
            base = package + ("." + name if name else "")
        else:
            base = name

        top = base.split(".")[0]
        caller = globals.get("__name__") if globals else None
        # An import from inside the package runs while its `__init__` may still
        # be executing: a reload check there could evict the package under it.
        internal = caller is not None and caller.partition(".")[0] == top
        if not internal:
            for candidate in {base, top}:
                _check_reload(candidate)

        if level == 0 and name in _missing:
            # Checked before the import machinery runs: a remembered failure
            # would otherwise still walk every finder (~140 us) before
            # `_recover_missing_import` could replay it.
            state, prev = _missing[name]
            if state == _path_state():
                raise ModuleNotFoundError(str(prev), name=prev.name, path=prev.path)
        try:
            result = self._original(name, globals, locals, fromlist, level)
        except ModuleNotFoundError:
            # The original exception is deliberately dropped: the recovery
            # re-raises off its own retry, so the message reflects the state
            # *after* a late venv was adopted rather than before.
            result = _recover_missing_import(
                self._original, (name, globals, locals, fromlist, level)
            )

        # Skipped for path: dep modules. They are vendored third-party code,
        # not gists, so registry entries don't apply.
        if top in _managed and top not in _path_dep_modules and not internal:
            if caller in _managed:
                _importers.setdefault(top, set()).add(caller.partition(".")[0])
            _register(top)
            if note := _shadow_note(top):
                print(note)

        return result


def _shadow_note(name: str) -> str:
    """One line naming the copies the loaded gist *name* shadows, or `""`."""
    winner = _managed[name]
    lost = shadowed_copies(name, winner, _installed_dirs)
    linked = gist_links.linked_path(name)
    if linked is not None and not linked.samefile(winner):
        lost.append(linked)
    if not lost:
        return ""
    return f"note: {name} from {winner} shadows {', '.join(map(str, lost))}"


# -- gist querying ----


def hint_for_name(name: str) -> str | None:
    """If *name* matches a gist variable or class name, return a usage hint."""
    for p in _iter_gist_files():
        tree = surface_tree(p)
        if tree is None:
            continue
        usage = _usage_value(tree)
        classes = [
            node.name
            for node in ast.iter_child_nodes(tree)
            if isinstance(node, ast.ClassDef) and not node.name.startswith("_")
        ]
        # Check usage variable (e.g. "ig" from "ig = await IG.connect()")
        if usage:
            lhs = usage.split("=")[0].strip()
            if lhs == name:
                return f"from gist {gist_name(p)}: {usage}"
        # Check class names (e.g. "IG" from instagram.py)
        if name in classes:
            hint = f"from {gist_name(p)} import {name}"
            if usage:
                hint += f"; then: {usage}"
            return hint
    return None


def scan() -> list[tuple[str, str]]:
    """Scan gists (local + linked). Return [(name, doc), ...]."""
    results: list[tuple[str, str]] = []
    for p in _iter_gist_files():
        name = gist_name(p)
        # Check loaded module for __repld_help__ override
        mod = sys.modules.get(name)
        if mod and hasattr(mod, "__repld_help__"):
            results.append((name, str(mod.__repld_help__)))
            continue
        # Else parse first docstring line from file
        doc = _extract_doc(p)
        if doc:
            results.append((name, doc))
    return results


def _find_gist(name: str) -> Path | None:
    """Resolve gist name to its entry file for AST introspection.

    Precedence rule (shared with `_GistFinder.find_spec` and `_iter_gist_files`):
    installed dirs in order, then `_linked`. Local always shadows linked.
    """
    for d in _installed_dirs:
        p = gist_in_dir(d, name)
        if p is not None:
            return p
    return gist_links.linked_path(name)


def signature(name: str) -> str:
    """Return 'ClassName(args)' for a gist's first public class, or ''.

    Always AST-derived. ``__repld_usage__`` is handled separately via
    ``usage_for()`` as a display concern.
    Appends ``[async]`` when the class has async methods.
    """
    path = _find_gist(name)
    return signature_for_path(path) if path else ""


def usage_for(name: str) -> str | None:
    """Return the AST-derived ``__repld_usage__`` override for a gist, or None.

    Works before the gist is imported (unlike a ``sys.modules`` lookup),
    so first-boot MCP instructions can show it.
    """
    path = _find_gist(name)
    if path is None:
        return None
    tree = surface_tree(path)
    if tree is None:
        return None
    return _usage_value(tree)


def import_hint(name: str, defaults: bool = True) -> str:
    """Build the shortest correct import line for gist *name*.

    Examples: 'from gigahost import Gigahost; gh = Gigahost.from_env()' or
    'import gigahost' when there is no public class/usage to show.

    The always-loaded instructions pass `defaults=False`; the `api.md` of the
    gist's skill renders the same line through `import_hint_for_path`.
    """
    path = _find_gist(name)
    return import_hint_for_path(path, name, defaults) if path else f"import {name}"


# -- tool schema inference ----


def _declared_tools(p: Path) -> list[str] | None:
    """Return tool names declared by gist *p* via AST (no import), or None on parse failure.

    Names come from ``_tool_*`` function definitions with the prefix stripped.
    Kept AST-only so ``tools/list`` can be answered without importing every
    gist in the project. A package's re-exported `_tool_*` functions count.
    """
    tree = surface_tree(p)
    if tree is None:
        return None
    return [
        node.name[len("_tool_") :]
        for node in ast.iter_child_nodes(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("_tool_")
    ]


_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_PARAM_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def tool_name_problem(name: str, params: Iterable[str]) -> str | None:
    """Return why a gist tool `name` with parameters `params` cannot be advertised, or None.

    A built-in's name would duplicate it in `tools/list` (or, for `browser_*`,
    route the call to the browser handler); the character sets are the MCP
    tool-name rule (SEP-986) and Claude Code's property-name rule, past which
    it drops the whole tool.
    """
    from . import bridge_tools
    from .core_schemas import CORE_TOOLS

    reserved = {t["name"] for t in CORE_TOOLS} | set(bridge_tools.BRIDGE_TOOLS)
    if name in reserved or name.startswith("browser_"):
        return f"tool name '{name}' is reserved for a built-in tool"
    if not _TOOL_NAME_RE.fullmatch(name):
        return f"tool name '{name}' must be 1-128 characters of A-Z a-z 0-9 _ . -"
    bad = [p for p in params if not _PARAM_NAME_RE.fullmatch(p)]
    if bad:
        return (
            f"parameter {', '.join(bad)} must be 1-64 characters of A-Z a-z 0-9 _ . -"
        )
    return None


def _annotation_parts(annotation: object) -> tuple[object, str | None]:
    """Split ``Annotated[T, "description"]`` into ``(T, description)``.

    Bare-string metadata rather than a ``Field``-style object: repld is stdlib
    only, so a plain ``str`` is the analogue of what FastMCP and pydantic spell
    ``Annotated[str, Field(description=...)]``. Metadata that isn't a string is
    ignored rather than rejected, so an annotation carrying something else for
    another consumer still resolves its type here.

    This is the only way a gist can describe a parameter: the docstring's
    summary becomes the tool description and there is nowhere else to say
    what a date format or an id refers to.
    """
    if typing.get_origin(annotation) is not typing.Annotated:
        return annotation, None
    base, *meta = typing.get_args(annotation)
    return base, next((m for m in meta if isinstance(m, str)), None)


def _unwrap(annotation: object) -> object:
    """Strip ``Annotated[X, ...]`` and ``X | None`` / ``Optional[X]`` down to X.

    Peels in any nesting order; a union with two non-None arms is returned as is.
    """
    while True:
        origin = typing.get_origin(annotation)
        if origin is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
            continue
        if origin is not typing.Union and origin is not types.UnionType:
            return annotation
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(args) != 1:
            return annotation
        annotation = args[0]


def _type_schema(annotation: object) -> dict | None:
    """Map a parameter annotation to its JSON Schema fragment.

    Returns ``{"type": ...}`` plus ``"enum"`` for a ``Literal`` and ``"items"``
    for a ``list[T]`` whose T maps. None if unmapped, including a ``Literal``
    mixing JSON types.
    """
    annotation = _unwrap(annotation)
    mapped = _TYPE_MAP.get(annotation)
    if mapped is not None:
        return {"type": mapped}
    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        values = list(typing.get_args(annotation))
        kinds = {_TYPE_MAP.get(type(v)) for v in values}
        if len(kinds) != 1 or None in kinds:
            return None
        return {"type": kinds.pop(), "enum": values}
    mapped = _TYPE_MAP.get(origin) if origin is not None else None
    if mapped is None:
        return None
    schema: dict = {"type": mapped}
    args = typing.get_args(annotation)
    if origin is list and len(args) == 1:
        items = _type_schema(args[0])
        if items is not None:
            schema["items"] = items
    return schema


def _schema_from_signature(func: Callable, tool_name: str) -> dict:
    """Build an MCP tool schema dict from a function's signature + docstring."""
    sig = inspect.signature(func)
    doc = inspect.getdoc(func)
    description = _parse_summary(doc) or tool_name

    # Resolved hints, not the raw signature: under `from __future__ import
    # annotations` (PEP 563) every annotation is a *string*, so `int` stops
    # mapping to "integer" and an `Annotated[...]` wrapper is invisible. A gist
    # with that import silently got every param typed "string" with an
    # unmapped-type warning, and no parameter descriptions at all.
    # `include_extras=True` keeps Annotated intact rather than stripping it to
    # the bare type.
    try:
        hints = typing.get_type_hints(func, include_extras=True)
    except Exception:
        # Unresolvable forward reference, or a name the module no longer has.
        # Degrade to the raw annotations rather than dropping the whole tool.
        hints = {}

    properties: dict[str, dict] = {}
    required: list[str] = []
    for pname, param in sig.parameters.items():
        annotation, param_doc = _annotation_parts(hints.get(pname, param.annotation))
        prop = _type_schema(annotation)
        if prop is None:
            if annotation is not inspect.Parameter.empty:
                _warn_once(
                    f"{tool_name}:{pname}:type",
                    f"repld: tool '{tool_name}' param '{pname}' has unmapped "
                    f"type {annotation!r}, treating as string",
                )
            prop = {"type": "string"}
        if param_doc:
            prop["description"] = param_doc
        if param.default is not inspect.Parameter.empty:
            prop["default"] = param.default
        else:
            required.append(pname)
        properties[pname] = prop

    schema: dict = {
        "name": tool_name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
        },
    }
    if required:
        schema["inputSchema"]["required"] = required
    hints = dict(getattr(func, "__repld_tool__", None) or {})
    if "title" in hints:
        # Claude Code names a tool by `annotations.title`, not the top-level
        # `title` from the MCP spec, so send it in both places.
        schema["title"] = hints["title"]
    if hints:
        schema["annotations"] = hints
    return schema


def _import_gist(p: Path) -> types.ModuleType:
    """Import (or reload) the gist module at *p*, returning the module object.

    Registers the gist even though this bypasses `builtins.__import__` (and
    thus `_GistImportHook`). Tool-only gists are never ``import``ed by user
    code, so this is the only chokepoint where they would otherwise be missed.
    """
    mod_name = gist_name(p)
    _check_reload(mod_name)
    mod = importlib.import_module(mod_name)
    _register(mod_name)
    return mod


def _try_import_gist(p: Path) -> types.ModuleType | None:
    """`_import_gist`, or None when the import raised, the reason kept for `failed_imports`."""
    try:
        return _import_gist(p)
    # SystemExit too: a shadowing project module that exits would otherwise end
    # the kernel's boot in `_write_cache`. Never BaseException: a CancelledError
    # or KeyboardInterrupt must still stop what it stops.
    except (Exception, SystemExit) as exc:
        name, reason = gist_name(p), _format_import_failure(exc)
        _failed[name] = (p, reason)
        _warn_once(
            f"{p}:import", f"repld: gist {name} ({p}) failed to import: {reason}"
        )
        return None


def _format_import_failure(exc: BaseException) -> str:
    """The exception's type and message, then the file and line outside this module it was raised at."""
    reason = f"{type(exc).__name__}: {exc}"
    # `_GistImportHook.__call__` is the innermost frame of an import that found nothing.
    frames = [
        f for f in traceback.extract_tb(exc.__traceback__) if f.filename != __file__
    ]
    if not frames:
        return reason
    return f"{reason}, at {frames[-1].filename}:{frames[-1].lineno}"


def failed_imports() -> list[tuple[str, Path, str]]:
    """Each gist whose tools were left out because its last import raised: name, file, reason."""
    return [(name, p, reason) for name, (p, reason) in _failed.items()]


def scan_tools() -> list[dict]:
    """The inferred schema of every gist `_tool_*` function, as `scan_owned_tools` finds them."""
    return [schema for _, schema in scan_owned_tools()]


def scan_owned_tools() -> list[tuple[str, dict]]:
    """Discover ``_tool_*`` functions in gist files; each inferred tool schema with the gist that serves it.

    Schemas come from ``inspect.signature`` plus the docstring's summary, so
    the owning gist has to be imported. A gist that fails to import or whose
    signature can't be inspected is skipped with a warning rather than crashing
    the scan (and with it, ``tools/list`` / ``discover``).
    """
    results: list[tuple[str, dict]] = []
    seen: set[str] = set()
    _failed.clear()
    for p in _iter_gist_files():
        declared = _declared_tools(p)
        if not declared:
            continue
        mod = _try_import_gist(p)
        if mod is None:
            continue
        for tname in declared:
            if tname in seen:
                continue
            func = getattr(mod, f"_tool_{tname}", None)
            if func is None:
                continue
            try:
                schema = _schema_from_signature(func, tname)
            except Exception as exc:
                _warn_once(
                    f"{p}:_tool_{tname}", f"repld: {p.name}: _tool_{tname}: {exc}"
                )
                continue
            problem = tool_name_problem(tname, schema["inputSchema"]["properties"])
            if problem:
                _warn_once(f"{p}:_tool_{tname}:name", f"repld: {p.name}: {problem}")
                continue
            seen.add(tname)
            results.append((gist_name(p), schema))
    return results


def resolve_tool(name: str) -> Callable | None:
    """Import the gist that declares *name* and return its ``_tool_*`` handler.

    Called with keyword arguments matching the inferred schema. Returns
    ``None`` if no gist claims the tool. Raises ``AttributeError`` if a gist
    declares the tool but has no matching handler function.
    """
    for p in _iter_gist_files():
        declared = _declared_tools(p)
        if declared is None or name not in declared:
            continue
        mod = _try_import_gist(p)
        if mod is None:
            continue
        handler = getattr(mod, f"_tool_{name}", None)
        if handler is None:
            raise AttributeError(
                f"gist '{gist_name(p)}' declares tool '{name}' "
                f"but has no _tool_{name}() handler"
            )
        return handler
    return None


# -- installation ----


def install(dirs: list[Path], *, create: bool = True) -> None:
    """Add gist directories to sys.path and install the auto-reload finder.

    `create=False` for callers that only want name resolution. A booting
    kernel wants the directories to exist (that is where ``repld gist new``
    writes and what the agent is told to look at), but ``repld gist lint`` in a
    project with no gists would otherwise bring ``./gists`` and ``~/.repld/gists``
    into being and then report "no gists found", which is the side effect
    commit 6221f26a already took off the rejected-scaffold path.
    """
    import builtins

    global _installed_dirs
    _installed_dirs = dirs

    # Tool-mode deps dir: gist deps installed via --target land here.
    gist_deps.ensure_deps_on_path()

    # Reversed: each insert(0) lands in front, so `dirs[0]` ends up first.
    for d in reversed(dirs):
        if create:
            d.mkdir(parents=True, exist_ok=True)
        s = str(d)
        if s not in sys.path:
            sys.path.insert(0, s)

    # Install the finder at the front of sys.meta_path. On repeat calls
    # (different dirs), update the existing finder in place instead of
    # skipping; otherwise real imports would keep resolving against the
    # first call's dirs while _installed_dirs (and everything derived from
    # it, e.g. _find_gist/_iter_gist_files) reflects the latest call.
    existing_finder = next(
        (f for f in sys.meta_path if isinstance(f, _GistFinder)), None
    )
    if existing_finder is not None:
        existing_finder._dirs = dirs
    else:
        sys.meta_path.insert(0, _GistFinder(dirs))

    # Wrap builtins.__import__ to intercept stale-module eviction.
    # Guard against double-wrapping.
    if not isinstance(builtins.__import__, _GistImportHook):
        builtins.__import__ = _GistImportHook(builtins.__import__)

    # Load cross-project links from the project gist dir's manifest.
    gist_links._load_links(paths.local_gists_dir())


def add_search_dir(d: Path) -> None:
    """Register one more directory of gist files, e.g. from `repld_init.py`.

    Appended after `install()`'s dirs (local, global), so a project gist still
    shadows a same-named one here. `_installed_dirs` is the same list object
    `_GistFinder` holds (`install()` never rebinds it after boot), so appending
    here is visible to the finder without touching it directly.

    Idempotent. `repld_init.py` runs on every boot, so a repeat call with the
    same path must not duplicate the `sys.path` entry or reorder precedence.
    A path that doesn't exist (plugin uninstalled or moved) warns to stderr
    and is skipped rather than raised: a bad gist search path from a project's
    own bootstrap must not be why the kernel won't come up.
    """
    if d in _installed_dirs:
        return
    if not d.is_dir():
        print(f"repld: gist search dir {d} does not exist, skipping", file=sys.stderr)
        return
    _installed_dirs.append(d)
    s = str(d)
    if s not in sys.path:
        sys.path.append(s)


def load(path: Path | str) -> types.ModuleType:
    """The gist at *path* (`NAME.py`, or a package dir) as a module, re-run when any of its files changed.

    For a gist outside the search dirs, such as a worktree's copy under edit.
    It is imported as `NAME@<hash of the path>`, so `import NAME`, and every
    module that already imported the search-dir gist, keep that one; each run
    of such a clash prints which is which. Absolute imports inside it
    resolve on the search dirs as usual. A path the search dirs already resolve
    `NAME` to is imported by name.
    """
    p = Path(path).expanduser().resolve()
    entry = p / "__init__.py" if p.is_dir() else p
    if entry.suffix != ".py" or not entry.is_file():
        raise FileNotFoundError(f"no gist at {p}: expected NAME.py or NAME/__init__.py")
    name = entry.parent.name if entry.name == "__init__.py" else entry.stem
    winner = _find_gist(name)
    if winner is not None and winner.resolve() == entry:
        return _import_gist(winner)
    fullname = f"{name}@{hashlib.sha256(str(entry).encode()).hexdigest()[:8]}"
    _loaded[fullname] = entry
    _check_reload(fullname)
    fresh = fullname not in sys.modules
    mod = importlib.import_module(fullname)
    if fresh and winner is not None:
        print(f"note: {fullname} is {entry}; `import {name}` still gives {winner}")
    return mod


def search_dirs() -> list[Path]:
    """Active gist directories in resolution order, for debugging shadowing."""
    return list(_installed_dirs)


def resolve(name: str) -> Path | None:
    """Which file ``import <name>`` would load, or None. Public sibling of `_find_gist`."""
    return _find_gist(name)
