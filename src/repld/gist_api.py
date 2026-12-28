"""Gist source introspection: AST in, agent-facing API text out.

Takes a path or a parsed tree and returns a string or structured data.
Imports nothing from repld, so it sits underneath the `gists`/`gist_deps`/
`gist_links` import cycle and can be imported outright. `gists` re-exports
`_parse` and `_dunder_value`; `gist_links`, `gist_deps` and `gist_lint`
reach them as `gists._parse` / `gists._dunder_value` (the documented cycle
contract).

Consumers: a gist skill's `api.md`, the MCP `instructions`, `repld gist list`,
`peer/list` (via `functions_for_path`), `repld gist stub` (via `_parse` and
`_dunder_value`). A package gist's surface is read through `surface_tree`.
"""

from __future__ import annotations

import ast
import copy
import re
from pathlib import Path

_parse_cache: dict[str, tuple[float, ast.Module | None]] = {}
_surface_cache: dict[str, tuple[tuple[float | None, ...], ast.Module]] = {}
_SENTENCE_END = re.compile(r"[.!?:](?=\s|$)")
# A default longer than this renders as `<long>`, which no Python expression spells
# (`...` is a real default): a signature line stays one line.
_DEFAULT_MAX = 40
_LONG_DEFAULT = "<long>"


def _parse(path: Path) -> ast.Module | None:
    """Return the parsed AST of *path*, or None if unreadable or unparseable.

    Memoized on (path, mtime): a single `discover` touches each gist
    file several times (scan, signature, usage, tools), and mtime-keyed
    staleness matches the reload semantics of `_check_reload`.
    """
    try:
        key, mtime = str(path), path.stat().st_mtime
    except OSError:
        return None
    hit = _parse_cache.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    try:
        tree = ast.parse(path.read_text("utf-8"))
    except Exception:
        tree = None
    _parse_cache[key] = (mtime, tree)
    return tree


def surface_tree(path: Path) -> ast.Module | None:
    """The tree a gist's public surface is read from, or None if *path* won't parse.

    A module's own tree. For a package's `__init__.py`, a copy in which each
    top-level `from .sub import A` (or `A as B`, or `*` for the public names)
    is replaced by the class and function definitions it names in `sub`, one
    level deep, so a package that keeps its code in submodules still shows
    its API and declares its `_tool_*` functions. Never mutates `_parse`'s tree.
    """
    tree = _parse(path)
    if tree is None or path.name != "__init__.py":
        return tree
    subs: dict[ast.ImportFrom, Path] = {
        node: sub
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module
        if (sub := _resolve_submodule(path.parent, node.module)) is not None
    }
    stamp = tuple(_read_mtime(p) for p in [path, *subs.values()])
    hit = _surface_cache.get(str(path))
    if hit is not None and hit[0] == stamp:
        return hit[1]
    body: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node in subs:
            body.extend(_build_reexports(node, subs[node]))
        else:
            body.append(node)
    surface = ast.Module(body=body, type_ignores=[])
    _surface_cache[str(path)] = (stamp, surface)
    return surface


def _resolve_submodule(package_dir: Path, dotted: str) -> Path | None:
    """The source file submodule *dotted* under *package_dir* imports from, the package first."""
    base = package_dir.joinpath(*dotted.split("."))
    for candidate in (base / "__init__.py", base.with_suffix(".py")):
        if candidate.is_file():
            return candidate
    return None


def _read_mtime(path: Path) -> float | None:
    """*path*'s mtime, or None once it is gone."""
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _build_reexports(node: ast.ImportFrom, sub: Path) -> list[ast.stmt]:
    """The definitions in *sub* that the re-export *node* names, renamed on `as`."""
    tree = _parse(sub)
    if tree is None:
        return []
    defs = {
        n.name: n
        for n in tree.body
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    }
    out: list[ast.stmt] = []
    for alias in node.names:
        if alias.name == "*":
            out.extend(d for name, d in defs.items() if not name.startswith("_"))
            continue
        found = defs.get(alias.name)
        if found is None:
            continue
        if alias.asname and alias.asname != alias.name:
            found = copy.copy(found)
            found.name = alias.asname
        out.append(found)
    return out


def _dunder_value(tree: ast.Module, name: str) -> ast.expr | None:
    """Return the value node of the first top-level `name = <literal>` assignment."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return node.value
    return None


def skill_fields(tree: ast.Module) -> dict[str, str | bool | int]:
    """The entries of a top-level `__repld_skill__ = {...}` that are a string key and a scalar literal: a gist's skill frontmatter and `"body"`, stated in its own file."""
    node = _dunder_value(tree, "__repld_skill__")
    if not isinstance(node, ast.Dict):
        return {}
    fields: dict[str, str | bool | int] = {}
    for key, value in zip(node.keys, node.values, strict=True):
        if (
            isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str | bool | int)
        ):
            fields[key.value] = value.value
    return fields


def _usage_value(tree: ast.Module) -> str | None:
    """String value of a top-level `__repld_usage__ = "..."`, or None."""
    node = _dunder_value(tree, "__repld_usage__")
    return str(node.value) if isinstance(node, ast.Constant) else None


def _parse_summary(doc: str | None, limit: int | None = None) -> str:
    """The summary of *doc* on one line, cut at a word and marked `...` past *limit* chars.

    The summary is the whole first line, continued to the first sentence end
    after it, never past a blank line: a summary wrapped to fit a line length
    reads whole, and a one-line summary followed by prose is that line.
    """
    first, *rest = (doc or "").strip().split("\n")
    lines = [first.strip()]
    for line in rest:
        if not line.strip():
            break
        lines.append(line.strip())
    text = " ".join(lines)
    end = _SENTENCE_END.search(text, len(lines[0]) - 1)
    if end:
        text = text[: end.end()]
    if limit is None or len(text) <= limit:
        return text
    return text[: limit - 3].rsplit(" ", 1)[0] + "..."


def _extract_doc(path: Path) -> str:
    """Summary of the module docstring at *path*, without importing."""
    tree = _parse(path)
    doc = ast.get_docstring(tree) if tree else None
    return _parse_summary(doc, limit=80)


def _init_args(node: ast.ClassDef, defaults: bool = True) -> str:
    """Formatted `__init__` argument list of *node*, excluding `self`; `defaults=False` marks a default with a bare `=`."""
    for item in node.body:
        if isinstance(item, ast.FunctionDef) and item.name == "__init__":
            return _format_args(item.args, skip_self=True, defaults=defaults)
    return ""


def _format_class(node: ast.ClassDef, lines: list[str]) -> None:
    """Append `ClassName(init_args)` and its public methods to *lines*."""
    lines.append(f"{node.name}({_init_args(node)})")

    cls_doc = ast.get_docstring(node)
    if cls_doc:
        lines.append(f"  {_parse_summary(cls_doc)}")
        lines.append("")

    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if item.name.startswith("_"):
                continue
            if _decorator_names(item) & {"setter", "deleter"}:
                continue  # getter (below) already lists this name once
            is_property = bool(_decorator_names(item) & {"property", "cached_property"})
            _format_function(
                item, lines, indent="  ", is_method=True, is_property=is_property
            )


def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Bare decorator names on *node* (`@x` and `@x.y` yield `{'x', 'y'}`)."""
    names: set[str] = set()
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _format_function(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    lines: list[str],
    indent: str = "",
    is_method: bool = False,
    is_property: bool = False,
) -> None:
    """Append one function or method signature line to *lines*.

    Properties render as `.name -> ret` (no call parens, no args) since
    they are accessed as attributes, not called.
    """
    async_prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    prefix = "." if is_method else ""
    ret = ""
    if node.returns:
        ret = f" -> {ast.unparse(node.returns)}"

    if is_property:
        sig = f"{indent}{prefix}{node.name}{ret}"
    else:
        skip_self = is_method and "staticmethod" not in _decorator_names(node)
        args = _format_args(node.args, skip_self=skip_self)
        sig = f"{indent}{async_prefix}{prefix}{node.name}({args}){ret}"

    doc = ast.get_docstring(node)
    if doc:
        sig += f"  # {_parse_summary(doc)}"

    lines.append(sig)


def _format_args(
    args: ast.arguments, skip_self: bool = False, defaults: bool = True
) -> str:
    """Compact argument string as Python spells it, `/` included: names, annotations and each default's source text, a long one cut to `<long>`.

    `defaults=False` gives a default a bare `=` instead of its text, the form
    the server instructions use to stay short.
    """
    pos_args = args.posonlyargs + args.args
    values: list[ast.expr | None] = [None] * (len(pos_args) - len(args.defaults))
    values += args.defaults
    positional = list(zip(pos_args, values, strict=True))
    posonly = len(args.posonlyargs)
    if skip_self:
        positional = positional[1:]
        posonly = max(posonly - 1, 0)
    parts = [_format_param(a, d, defaults) for a, d in positional]
    if posonly:
        parts.insert(posonly, "/")

    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")

    parts.extend(
        _format_param(a, d, defaults)
        for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)
    )

    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")

    return ", ".join(parts)


def _format_param(arg: ast.arg, default: ast.expr | None, defaults: bool = True) -> str:
    """One parameter as `name`, `name: T`, `name=default` or `name: T = default`; with `defaults=False`, `name=` or `name: T=`."""
    text = arg.arg
    if arg.annotation:
        text += f": {ast.unparse(arg.annotation)}"
    if default is None:
        return text
    if not defaults:
        return f"{text}="
    value = ast.unparse(default)
    if len(value) > _DEFAULT_MAX:
        value = _LONG_DEFAULT
    return f"{text} = {value}" if arg.annotation else f"{text}={value}"


def _param_records(args: ast.arguments) -> list[dict]:
    """Every parameter of *args* with its kind, annotation and default as source text.

    `literal` says the default round-trips through `ast.literal_eval`, so a
    stub can copy it; anything else (a call, a name) cannot be copied safely.
    """
    positional = args.posonlyargs + args.args
    first_default = len(positional) - len(args.defaults)
    rows: list[tuple[ast.arg, str, ast.expr | None]] = []
    for i, arg in enumerate(positional):
        kind = (
            "POSITIONAL_ONLY" if i < len(args.posonlyargs) else "POSITIONAL_OR_KEYWORD"
        )
        default = args.defaults[i - first_default] if i >= first_default else None
        rows.append((arg, kind, default))
    if args.vararg:
        rows.append((args.vararg, "VAR_POSITIONAL", None))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        rows.append((arg, "KEYWORD_ONLY", default))
    if args.kwarg:
        rows.append((args.kwarg, "VAR_KEYWORD", None))

    out: list[dict] = []
    for arg, kind, default in rows:
        literal = False
        if default is not None:
            try:
                ast.literal_eval(default)
                literal = True
            except ValueError, SyntaxError:
                pass
        out.append(
            {
                "name": arg.arg,
                "kind": kind,
                "annotation": ast.unparse(arg.annotation) if arg.annotation else None,
                "has_default": default is not None,
                "default": ast.unparse(default) if default is not None else None,
                "literal": literal,
            }
        )
    return out


def functions_for_path(path: Path) -> list[dict]:
    """Public top-level functions of the gist at *path* as structured data.

    For `peer/list` and `repld gist stub`: unlike `_format_function`'s one-line
    text, this keeps parameter kinds and default source apart so a stub can
    forward them faithfully. AST only, so nothing is imported.
    """
    tree = surface_tree(path)
    if tree is None:
        return []
    out: list[dict] = []
    for node in ast.iter_child_nodes(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name.startswith("_"):
            continue
        returns = ast.unparse(node.returns) if node.returns else None
        sig = f"({ast.unparse(node.args)})" + (f" -> {returns}" if returns else "")
        out.append(
            {
                "name": node.name,
                "async": isinstance(node, ast.AsyncFunctionDef),
                "signature": sig,
                "params": _param_records(node.args),
                "returns": returns,
                "doc": _parse_summary(ast.get_docstring(node)),
            }
        )
    return out


def _is_exception_class(node: ast.ClassDef) -> bool:
    """True if *node* looks like an exception type, not an entry-point class.

    Name- and base-suffix heuristic (e.g. `GigahostError(RuntimeError)`):
    gists commonly define a custom error type before their main class, and
    that error type should never win the `signature_for_path` pick.
    """
    if node.name.endswith(("Error", "Exception")):
        return True
    for base in node.bases:
        base_name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
        if base_name.endswith(("Error", "Exception")):
            return True
    return False


def signature_for_path(path: Path, defaults: bool = True) -> str:
    """Constructor signature of the first public non-exception class at *path*.

    Returns `ClassName(init_args)` with an ` [async]` suffix when the class
    has async methods, or `""` when no qualifying class is found.
    `defaults=False` gives a default a bare `=` (see `_format_args`).
    """
    tree = surface_tree(path)
    if tree is None:
        return ""
    for node in ast.iter_child_nodes(tree):
        if (
            isinstance(node, ast.ClassDef)
            and not node.name.startswith("_")
            and not _is_exception_class(node)
        ):
            has_async = any(
                isinstance(item, ast.AsyncFunctionDef) for item in node.body
            )
            sig = f"{node.name}({_init_args(node, defaults)})"
            if has_async:
                sig += " [async]"
            return sig
    return ""


def import_hint_for_path(path: Path, name: str, defaults: bool = True) -> str:
    """The shortest correct import line for gist *name* at *path*.

    Examples: 'from gigahost import Gigahost; gh = Gigahost.from_env()' or
    'import gigahost' when there is no public class/usage to show. Shared by
    the instructions and a gist's skill and its `api.md`, so none of
    them can show different import advice for the same gist. The
    instructions pass `defaults=False`: they are held to a budget, and the
    defaults are a read of `api.md` away.
    """
    sig = signature_for_path(path, defaults)
    tree = surface_tree(path)
    usage = _usage_value(tree) if tree is not None else None
    if usage and sig:
        return f"from {name} import {sig.split('(')[0]}; {usage}"
    if usage:
        return f"import {name}; {usage}"
    if sig:
        return f"from {name} import {sig}"
    return f"import {name}"


def format_api(path: Path, name: str) -> str:
    """The API summary of gist *name* at *path*: docstring summary, import line, public signatures.

    Raises `ValueError` naming the line when the file does not parse.
    """
    tree = surface_tree(path)
    if tree is None:
        try:
            tree = ast.parse(path.read_text("utf-8"))
        except SyntaxError as e:
            raise ValueError(
                f"gist '{name}': syntax error at line {e.lineno}: {e.msg}"
            ) from e
    lines: list[str] = []
    mod_doc = ast.get_docstring(tree)
    if mod_doc:
        lines += [_parse_summary(mod_doc), ""]
    lines += [import_hint_for_path(path, name), ""]
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            _format_class(node, lines)
        elif isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and not node.name.startswith("_"):
            _format_function(node, lines, indent="")
    return "\n".join(lines)
