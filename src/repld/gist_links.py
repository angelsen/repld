"""Cross-project gist links: `./gists/.links` manifest and registry resolution.

`repld gist add <name>` resolves a registered gist (plus its same-dir sibling
imports) to absolute paths and records them in a committed `./gists/.links`
manifest, no copying. A package gist is recorded by its `__init__.py`. At kernel boot, `_load_links` populates the live
`_linked` overlay consulted by `gists.py`'s finder and iterators *after* local
dirs, so local gists always shadow linked ones.

Shares the parse cache and registry with `gists.py`; the two modules import
each other and access attributes at call time (never `from x import y`),
which keeps the cycle safe and preserves test monkeypatching of
`gists.registry`.
"""

from __future__ import annotations

import ast
import difflib
import json
import sys
from pathlib import Path

from . import gists, paths
from .state import atomic_write_json

# Cross-project linked gists: name to absolute source path. Populated from
# ./gists/.links at install() time; consulted by the finder + iterators after
# local dirs (so local gists always shadow a linked one of the same name).
# Never rebound; gists.py holds references via this module's namespace.
_linked: dict[str, Path] = {}
_LINKS_FILENAME = ".links"
# Manifest identity at the last `_load_links`; `reload_if_changed` compares to it.
_loaded_stamp: tuple[int, int] | None = None


def linked_names() -> frozenset[str]:
    """Return the names currently in the live `_linked` overlay."""
    return frozenset(_linked)


def linked_path(name: str) -> Path | None:
    """Return the cross-project linked path for `name`, if the file still exists."""
    p = _linked.get(name)
    return p if p is not None and p.is_file() else None


def linked_items() -> list[tuple[str, Path]]:
    """Return `(name, path)` pairs for linked gists whose file still exists, name-sorted."""
    return [(n, p) for n, p in sorted(_linked.items()) if p.is_file()]


def read_links(gists_dir: Path) -> dict[str, str]:
    """Return the link manifest as `{name: abspath}`; `{}` if absent.

    Raises `ValueError` if the manifest exists but will not parse. Callers must
    not guess: treating a corrupt manifest as empty would make `gist add`
    rewrite it and silently drop every other committed link.
    """
    path = gists_dir / _LINKS_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"corrupt link manifest {path}: {e}") from e
    if not isinstance(data, dict):
        # ValueError, not TypeError: corrupt file content is a value problem,
        # and both corruption branches must raise the same class.
        raise ValueError(f"corrupt link manifest {path}: expected a JSON object")  # noqa: TRY004
    return {str(k): str(v) for k, v in data.items()}


def write_links(gists_dir: Path, links: dict[str, str]) -> None:
    """Write the link manifest (pretty JSON, name-sorted)."""
    gists_dir.mkdir(parents=True, exist_ok=True)
    path = gists_dir / _LINKS_FILENAME
    ordered = {k: links[k] for k in sorted(links)}
    atomic_write_json(path, ordered, indent=2)


def _manifest_stamp(gists_dir: Path) -> tuple[int, int] | None:
    """`(mtime_ns, inode)` of the manifest, or None when there is none."""
    try:
        st = (gists_dir / _LINKS_FILENAME).stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_ino


def reload_if_changed(gists_dir: Path) -> bool:
    """Reload the `_linked` overlay if the manifest changed since the last load.

    True when it reloaded. A kernel calls this on a timer so `repld gist add`
    and `rm` take effect without a restart.
    """
    if _manifest_stamp(gists_dir) == _loaded_stamp:
        return False
    _load_links(gists_dir)
    return True


def _load_links(gists_dir: Path) -> None:
    """Populate the live `_linked` overlay from the manifest.

    Skips (with a stderr warning) any entry whose path no longer exists; never
    rewrites the manifest. It is committed, and silently editing it would dirty
    the working tree. Use `repld gist rm --stale` to drop dead links.
    """
    global _loaded_stamp, _linked
    # Taken before the read: a write landing mid-read then reloads once more.
    _loaded_stamp = _manifest_stamp(gists_dir)
    # Built aside and swapped whole: the watcher thread runs this while imports read `_linked`.
    fresh: dict[str, Path] = {}
    try:
        links = read_links(gists_dir)
    except ValueError as e:
        print(
            f"repld: {e}; linked gists unavailable (fix or delete the file)",
            file=sys.stderr,
        )
        _linked = fresh
        return
    for name, raw in links.items():
        p = Path(raw)
        if p.is_file():
            fresh[name] = p
        else:
            print(
                f"repld: linked gist '{name}' path gone: {raw} (repld gist rm {name})",
                file=sys.stderr,
            )
    _linked = fresh


def _sibling_imports(path: Path) -> set[str]:
    """Return top-level names the gist at `path` imports that are gists beside it.

    Same-directory match means sibling gist; everything else is stdlib or
    third-party. A package gist's every source file is read.
    """
    own = gists.gist_name(path)
    src_dir = gists.gists_dir_of(path)
    siblings: set[str] = set()
    for tree in filter(None, map(gists._parse, gists.gist_sources(path))):
        for n in _find_import_roots(tree):
            if n != own and gists.gist_in_dir(src_dir, n) is not None:
                siblings.add(n)
    return siblings


def _find_import_roots(tree: ast.Module) -> set[str]:
    """Top-level module names of every absolute import anywhere in `tree`."""
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def link_targets(name: str) -> list[tuple[str, Path]]:
    """Resolve `name` via the registry plus transitive same-dir sibling imports.

    Returns `[(name, path), ...]`, the full set that must be linked for `name`
    to import. Raises `LookupError` (naming the closest registered names) if
    `name` is not registered.
    """
    reg = gists.registry()
    if name not in reg:
        close = difflib.get_close_matches(name, reg, cutoff=0.75)
        raise LookupError(
            f"no project has registered a gist '{name}'"
            + (f" (did you mean {', '.join(close)}?)" if close else "")
            + ". `repld gist list --linkable` describes what can be linked; a git source is"
            " owner/repo or a URL."
        )
    resolved: dict[str, Path] = {}
    queue = [name]
    while queue:
        cur = queue.pop()
        if cur in resolved:
            continue
        entry = reg.get(cur)
        # Siblings may not be registered themselves; fall back to a path beside
        # an already-resolved gist.
        if entry is not None:
            p = Path(entry["path"])
        else:
            candidates = (
                gists.gist_in_dir(gists.gists_dir_of(rp), cur)
                for rp in resolved.values()
            )
            p = next((c for c in candidates if c is not None), Path())
        if not p.is_file():
            if cur == name:
                raise LookupError(
                    f"gist '{name}' is registered at {p} but the file is gone"
                    "; import it from its home project to re-register, or run"
                    " `repld gist rm --stale` to drop the dead registry entry"
                )
            print(
                f"repld: sibling gist '{cur}' could not be resolved; "
                f"'{name}' may not import without it",
                file=sys.stderr,
            )
            continue
        resolved[cur] = p
        queue.extend(_sibling_imports(p) - resolved.keys())
    return list(resolved.items())


def _has_module_level_repld_import(path: Path) -> bool:
    """Whether any source file of the gist at `path` imports `repld` at module top level.

    `import repld` in wiring is expected and harmless as long as it stays
    inside the function that needs it; a module-level one makes the whole
    file fail to import outside a kernel, since `repld` is not a plain
    installable package there. The file just written into someone else's
    project via `add_link` is exactly the moment that cost lands on a reader
    who did not put it there. Only `tree.body` (not `ast.walk`), so a guarded
    or function-local import is correctly ignored.
    """
    for tree in filter(None, map(gists._parse, gists.gist_sources(path))):
        for node in tree.body:
            if isinstance(node, ast.Import) and any(
                a.name == "repld" for a in node.names
            ):
                return True
            if isinstance(node, ast.ImportFrom) and node.module == "repld":
                return True
    return False


def add_link(name: str, gists_dir: Path) -> list[tuple[str, Path]]:
    """Link `name` (and its siblings) into the manifest under `gists_dir`.

    Refuses on collision: a target already present in `./gists` or
    `~/.repld/gists`, already linked to a different file, or resolving to a
    path inside this project. Returns the newly linked `(name, path)` pairs.
    """
    targets = link_targets(name)
    project_root = gists_dir.parent.resolve()
    links = read_links(gists_dir)

    _check_collisions(targets, gists_dir, project_root, links)

    for tname, tpath in targets:
        links[tname] = str(tpath.resolve())
    write_links(gists_dir, links)

    for tname, tpath in targets:
        if _has_module_level_repld_import(tpath):
            print(
                f"repld: '{tname}' imports repld at module level ({tpath}); "
                "it only works inside a kernel; if this gist should also run "
                "standalone, move the import into the function that needs it",
                file=sys.stderr,
            )
    return targets


def _check_collisions(
    targets: list[tuple[str, Path]],
    gists_dir: Path,
    project_root: Path,
    links: dict[str, str],
) -> None:
    """Refuse to link any target that collides with a local, global or existing entry."""
    for tname, tpath in targets:
        local_gist = gists.gist_in_dir(gists_dir, tname)
        if local_gist is not None:
            raise FileExistsError(f"'{tname}' already exists locally: {local_gist}")
        global_gist = gists.gist_in_dir(paths.global_gists_dir(), tname)
        if global_gist is not None:
            raise FileExistsError(f"'{tname}' already exists globally: {global_gist}")
        if project_root in tpath.resolve().parents:
            raise FileExistsError(f"'{tname}' already lives in this project: {tpath}")
        # The manifest is a flat name->path map, so a co-linked sibling could
        # silently repoint a name another linked gist already depends on:
        # `add foo` stealing `helpers` out from under `bar`, reported as
        # nothing more than "+ siblings: helpers". `new` and `fetch` both
        # refuse this scope; the one that writes the manifest did not.
        existing = links.get(tname)
        if existing is not None and Path(existing) != tpath.resolve():
            raise FileExistsError(
                f"'{tname}' is already linked to a different file: {existing}"
            )


def remove_link(name: str, gists_dir: Path) -> bool:
    """Drop `name` from the manifest (works on stale names). Return True if removed.

    Leaves siblings in place; they may be shared with other linked gists.
    """
    links = read_links(gists_dir)
    if name not in links:
        return False
    del links[name]
    write_links(gists_dir, links)
    return True


def remove_stale_links(gists_dir: Path) -> list[str]:
    """Drop every manifest entry whose path is gone. Return the removed names."""
    links = read_links(gists_dir)
    stale = [n for n, p in links.items() if not Path(p).is_file()]
    if stale:
        for n in stale:
            del links[n]
        write_links(gists_dir, links)
    return stale
