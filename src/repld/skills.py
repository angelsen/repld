"""Gists served as Agent Skills over the MCP Skills extension (`io.modelcontextprotocol/skills`).

Every public gist is a skill named after it (`_` becomes `-`); a package gist
may carry a handwritten `SKILL.md` and supporting files, and a directory with
a `SKILL.md` and no `__init__.py` is a skill with no code. A project's gist
skill is served menu-only (`disable-model-invocation: true`), since every
listed skill spends the model's context; one in `~/.repld/gists` is served
model-invocable, being what its owner wants picked up in any project. A
handwritten frontmatter decides either way, and so does a gist with no
`SKILL.md` through a `__repld_skill__ = {...}` of the same fields, with the
body under `"body"`. The served
`SKILL.md` is the frontmatter, the handwritten body and one line naming
`api.md`, the gist's API as `repld://gists/{name}` shows it, served beside it
unless the package has an `api.md` of its own. Skills are files, so the
bridge answers `skills/list`, `skills/get` and `skill://` reads from disk
with no kernel.

repld's own subject skills (`help.BUILTIN_SKILLS`: exec, browser, peers,
gists) take their names first, so a gist of one of those names serves no
skill, and they are model-invocable: the instructions name each by subject.

`build_skills` composes the set; `list_entries`, `get_entry` and `read` shape
it for the three requests.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import mimetypes
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import gist_api, gists, paths
from . import help as _help

SKILL_FILE = "SKILL.md"
API_FILE = "api.md"
SCHEME = "skill://"
# The Agent Skills naming rule: lowercase alphanumerics and single hyphens, 1-64 chars.
_NAME_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_NAME_MAX = 64
DESCRIPTION_MAX = 1024
# Claude Code's own per-file limit for an MCP skill; a larger file is not served.
_FILE_MAX = 100_000
_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.DOTALL)
_KEY_RE = re.compile(r"([A-Za-z_][\w-]*):(.*)")

# The frontmatter Claude Code acts on in a skill an MCP server serves, and what
# it documents as ignored there (code.claude.com/docs/en/skills, "Features
# Claude Code ignores in MCP skills").
HONOURED_FIELDS = frozenset(
    {
        "description",
        "when_to_use",
        "disable-model-invocation",
        "user-invocable",
        "argument-hint",
        "arguments",
    }
)
BOOL_FIELDS = frozenset({"disable-model-invocation", "user-invocable"})
# Agent Skills fields the protocol carries and Claude Code does not act on.
SPEC_FIELDS = frozenset({"license", "compatibility"})
IGNORED_FIELDS = frozenset(
    {
        "allowed-tools",
        "disallowed-tools",
        "hooks",
        "model",
        "effort",
        "context",
        "agent",
        "background",
        "shell",
        "paths",
        "metadata",
    }
)

type Scalar = str | bool | int


@dataclass
class Skill:
    """One served skill: its name, frontmatter and every file's bytes by relative path."""

    name: str
    frontmatter: dict[str, Scalar]
    files: dict[str, bytes] = field(default_factory=dict)

    @property
    def uri(self) -> str:
        """The URI of the skill's `SKILL.md`."""
        return f"{SCHEME}{self.name}/{SKILL_FILE}"


def build_skills(
    dirs: list[Path],
    linked: dict[str, Path],
    user_gists: frozenset[str] | None = None,
) -> dict[str, Skill]:
    """Every skill the gist dirs and links serve, keyed by name, the first source of a name winning.

    Of the skills `~/.repld/gists` serves, only those named in *user_gists*
    are kept (None keeps them all), and those are model-invocable by default.

    *dirs* in import precedence, then *linked* (name to entry file), the same
    order a gist resolves in, so a project shadows a skill as it shadows code.
    A gist or directory whose skill would be invalid (no description, a name
    outside the naming rule) or whose `SKILL.md` cannot be read is left out.
    """
    # Reserved, not shadowable: the instructions point at these names, and a
    # menu-only gist skill in one's place would silently take it.
    skills = {b.name: _build_builtin_skill(b) for b in _help.BUILTIN_SKILLS}
    sources: dict[str, tuple[Path | None, Path | None, bool]] = {}
    for d in dirs:
        if not d.is_dir():
            continue
        user = d == paths.global_gists_dir()
        for entry in gists.dir_gists(d):
            sources.setdefault(
                gists.gist_name(entry), (entry, _resolve_package_root(entry), user)
            )
        for root in find_code_free_skill_dirs(d):
            sources.setdefault(root.name, (None, root, user))
    for name, entry in sorted(linked.items()):
        if entry.is_file():
            sources.setdefault(name, (entry, _resolve_package_root(entry), False))

    for gist, (entry, root, user) in sources.items():
        if gist.startswith("_"):
            continue
        if user and user_gists is not None and gist not in user_gists:
            continue
        try:
            skill = _build_skill(gist, entry, root, menu_only=not user)
        except OSError, UnicodeDecodeError:
            continue
        if skill is not None:
            skills.setdefault(skill.name, skill)
    return skills


def list_entries(skills: dict[str, Skill]) -> list[dict]:
    """The `skills/list` entries, name-sorted."""
    return [build_entry(skills[name]) for name in sorted(skills)]


def get_entry(skills: dict[str, Skill], uri: str) -> dict | None:
    """The `skills/get` entry for the skill whose `SKILL.md` is *uri*, or None."""
    skill = skills.get(_resolve_skill_name(uri))
    return build_entry(skill) if skill is not None and skill.uri == uri else None


def read(skills: dict[str, Skill], uri: str) -> dict | None:
    """The `resources/read` content block for one skill file, or None if no skill serves *uri*."""
    name = _resolve_skill_name(uri)
    skill = skills.get(name)
    if skill is None:
        return None
    data = skill.files.get(uri.removeprefix(f"{SCHEME}{name}/"))
    if data is None:
        return None
    mime = _resolve_mime_type(uri)
    try:
        return {"uri": uri, "mimeType": mime, "text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"uri": uri, "mimeType": mime, "blob": base64.b64encode(data).decode()}


def build_entry(skill: Skill) -> dict:
    """A skill's entry: its URI, frontmatter and the digest and size of every file."""
    resources = [
        {
            "uri": f"{SCHEME}{skill.name}/{rel}",
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
        for rel, data in sorted(skill.files.items())
    ]
    return {"uri": skill.uri, "frontmatter": skill.frontmatter, "resources": resources}


def find_code_free_skill_dirs(d: Path) -> list[Path]:
    """Every directory directly in *d* that is a skill with no code (a `SKILL.md`, no `__init__.py`), name-sorted."""
    return [
        p.parent
        for p in sorted(d.glob(f"*/{SKILL_FILE}"))
        if not (p.parent / "__init__.py").is_file()
    ]


def skill_name(gist: str) -> str | None:
    """The skill name for gist or directory *gist*, or None when it breaks the naming rule."""
    name = gist.replace("_", "-")
    return name if len(name) <= _NAME_MAX and _NAME_RE.fullmatch(name) else None


def parse_frontmatter(text: str) -> tuple[dict[str, Scalar], str]:
    """Split a `SKILL.md` into its scalar frontmatter fields and its body.

    Reads `key: value` with plain, quoted, continued and `>`/`|` block
    values. A field holding a list or a mapping is dropped: the served
    frontmatter is re-rendered from these strings, so the host's field-by-field
    check against the listing sees exactly what was parsed.
    """
    text = text.replace("\r\n", "\n")
    m = _FRONTMATTER_RE.match(text)
    if m is None:
        return {}, text
    fields: dict[str, Scalar] = {}
    key: str | None = None
    style = ""
    lines: list[str] = []
    for line in m.group(1).splitlines():
        in_block = style and line[:1].isspace()
        if not in_block and line.lstrip().startswith("#"):
            continue
        km = _KEY_RE.fullmatch(line)
        if km is None or line[:1].isspace():
            lines.append(line)
            continue
        _store_field(fields, key, style, lines)
        key, value = km.group(1), km.group(2).strip()
        style = value if value[:1] in (">", "|") else ""
        lines = [] if style else [value]
    _store_field(fields, key, style, lines)
    return fields, text[m.end() :]


def render_skill_md(frontmatter: dict[str, Scalar], body: str) -> str:
    """A `SKILL.md` with *frontmatter* as JSON-quoted scalars, which YAML reads back unchanged."""
    head = "".join(f"{k}: {json.dumps(v)}\n" for k, v in frontmatter.items())
    return f"---\n{head}---\n\n{body.strip()}\n"


def _store_field(
    fields: dict[str, Scalar], key: str | None, style: str, lines: list[str]
) -> None:
    """Record the field gathered so far, unless it is a list or mapping."""
    if key is None:
        return
    if style:
        stripped = [ln.strip() for ln in lines]
        joined = "\n".join(stripped) if style.startswith("|") else " ".join(stripped)
        fields[key] = joined.strip()
        return
    first, rest = lines[0], [ln.strip() for ln in lines[1:]]
    if not first and rest and (rest[0].startswith("-") or _KEY_RE.fullmatch(rest[0])):
        return
    value = _parse_scalar(" ".join([first, *rest]).strip())
    if value is not None:
        fields[key] = value


def _parse_scalar(value: str) -> Scalar | None:
    """A YAML scalar's value, None for a null or a flow collection, which are not kept."""
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    value = re.sub(r"\s+#.*$", "", value)
    if value[:1] in ("[", "{") or value in ("null", "~"):
        return None
    if value in ("true", "false"):
        return value == "true"
    return int(value) if re.fullmatch(r"-?\d+", value) else value


def _resolve_package_root(entry: Path) -> Path | None:
    """The package directory a gist entry file heads, or None for a module."""
    return entry.parent if entry.name == "__init__.py" else None


def _build_skill(
    gist: str, entry: Path | None, root: Path | None, *, menu_only: bool
) -> Skill | None:
    """The skill for one gist (*entry*) or skill directory (*root*), or None if it would be invalid.

    Its frontmatter and body are a handwritten `SKILL.md`'s, else the gist's
    own `__repld_skill__` (the body its `"body"` entry). *menu_only* is the `disable-model-invocation` it is
    served with when neither says. A gist's API is the file `api.md`, generated
    unless the package holds its own, and the body ends naming it.
    """
    name = skill_name(gist)
    if name is None:
        return None
    handwritten = root / SKILL_FILE if root is not None else None
    fields, body = ({}, "")
    if handwritten is not None and handwritten.is_file():
        fields, body = parse_frontmatter(handwritten.read_text("utf-8"))
    elif entry is not None:
        fields, body = _read_skill_dunder(entry)
    description = fields.get("description")
    if not isinstance(description, str) or not description:
        description = _build_description(entry)
    if len(description) > DESCRIPTION_MAX:
        description = description[: DESCRIPTION_MAX - 3].rsplit(" ", 1)[0] + "..."
    if not description:
        return None
    rest = {k: v for k, v in fields.items() if k not in ("name", "description")}
    frontmatter = {
        "name": name,
        "description": description,
        "disable-model-invocation": menu_only,
        **rest,
    }
    files: dict[str, bytes] = {}
    if entry is not None:
        api = _format_api_file(entry, gist)
        if api is not None:
            files[API_FILE] = api.encode()
    if root is not None:
        files |= _collect_supporting_files(root)
    if entry is not None and API_FILE in files:
        line = f"The API of `{gist}` is {SCHEME}{name}/{API_FILE}."
        body = f"{body.strip()}\n\n{line}" if body.strip() else line
    files[SKILL_FILE] = render_skill_md(frontmatter, body).encode()
    return Skill(name, frontmatter, files)


def is_skill_field_value(name: str, value: object) -> bool:
    """Whether a `__repld_skill__` entry is served: a known field (or `"body"`) holding its own type, a bool or a string."""
    if name in BOOL_FIELDS:
        return isinstance(value, bool)
    return name in HONOURED_FIELDS | SPEC_FIELDS | {"body"} and isinstance(value, str)


def _read_skill_dunder(entry: Path) -> tuple[dict[str, Scalar], str]:
    """The frontmatter fields and body a gist's `__repld_skill__` states, less every entry `is_skill_field_value` refuses."""
    tree = gist_api._parse(entry)
    stated = gist_api.skill_fields(tree) if tree is not None else {}
    fields = {k: v for k, v in stated.items() if is_skill_field_value(k, v)}
    return fields, str(fields.pop("body", ""))


def _build_builtin_skill(builtin: _help.BuiltinSkill) -> Skill:
    """One of repld's subject skills, model-invocable, its files the docs `help.BUILTIN_SKILLS` names."""
    frontmatter: dict[str, Scalar] = {
        "name": builtin.name,
        "description": builtin.description,
        "disable-model-invocation": False,
    }
    files = {rel: text.encode() for rel, text in builtin.files.items()}
    files[SKILL_FILE] = render_skill_md(frontmatter, builtin.body).encode()
    return Skill(builtin.name, frontmatter, files)


def _build_description(entry: Path | None) -> str:
    """The gist's docstring summary, the description a skill falls back to."""
    if entry is None:
        return ""
    tree = gist_api._parse(entry)
    doc = ast.get_docstring(tree) if tree is not None else None
    return gist_api._parse_summary(doc, limit=DESCRIPTION_MAX)


def _format_api_file(entry: Path, gist: str) -> str | None:
    """The gist's generated `api.md`, or None for a gist that won't parse."""
    try:
        api = gist_api.format_api(entry, gist)
    except ValueError, OSError:
        return None
    return f"# API (generated from `{gist}`)\n\n```\n{api}\n```\n"


def _collect_supporting_files(root: Path) -> dict[str, bytes]:
    """Every file under *root* a skill serves beside `SKILL.md`: no code, caches, dotfiles, or file past `_FILE_MAX` or unreadable."""
    files: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if not p.is_file() or rel.as_posix() == SKILL_FILE:
            continue
        if p.suffix in (".py", ".pyc") or any(
            part.startswith(".") or part == "__pycache__" for part in rel.parts
        ):
            continue
        try:
            if p.stat().st_size <= _FILE_MAX:
                files[rel.as_posix()] = p.read_bytes()
        except OSError:
            continue
    return files


def _resolve_skill_name(uri: str) -> str:
    """The skill name a `skill://` URI addresses, or "" for any other URI."""
    if not uri.startswith(SCHEME):
        return ""
    return uri.removeprefix(SCHEME).partition("/")[0]


def _resolve_mime_type(uri: str) -> str:
    """The MIME type a skill file is served as."""
    if uri.endswith(".md"):
        return "text/markdown"
    return mimetypes.guess_type(uri)[0] or "text/plain"
