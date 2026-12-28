---
title: Gists guide
description: Writing reusable Python modules that wrap any web app's API.
---

A gist is a plain Python file in `./gists/` (project-local) or `~/.repld/gists/` (global) that the kernel hot-reloads on import. Re-import after editing — the kernel evicts the stale module and loads the new one. When a name exists in both, `./gists` wins, and the import prints a `note: ... shadows ...` line naming the hidden copy. A gist in another project is not seen until you link it with `repld gist add`.

## Writing a gist

```bash
repld gist new myapp
```

This scaffolds `./gists/myapp.py` split the way a gist is meant to grow: a docstring, a commented-out `__repld_deps__`, a plain `async def` holding the logic, and an `Annotated`-typed `_tool_*` wrapper below it. The top half is portable and survives if you ever [graduate the gist](/repld/production/) into a real service; the bottom half is the repld wiring you shed.

A typical gist wraps a web app's internal API:

```python
# gists/myapp.py
"""MyApp — accounts, transactions, reports."""

class MyApp:
    def __init__(self, tab):
        self._tab = tab

    @classmethod
    async def connect(cls):
        import repld
        tab = await repld.browser.get("*myapp.com*")
        return cls(tab)

    async def accounts(self):
        return (await self._tab.fetch("/api/accounts"))["body"]

    async def create_order(self, items):
        return await self._tab.fetch("/api/orders", method="POST", body={"items": items})
```

```python
from myapp import MyApp
app = await MyApp.connect()
await app.accounts()
```

### A gist as a package

A gist that outgrows one file becomes a directory: `repld gist new --package myapp` scaffolds `./gists/myapp/__init__.py`, and submodules sit beside it. Its API, the class shown in the MCP instructions, and its tools are what `__init__.py` defines plus what it re-exports from a submodule:

```python
# gists/myapp/__init__.py
"""MyApp — accounts, transactions, reports."""

__repld_deps__ = ["httpx>=0.27"]  # covers every submodule

from .client import MyApp
from .tools import _tool_myapp_accounts
```

Editing any file in the package reloads the whole package, and every gist that imports from it, on the next import.

### A gist as a skill

Every public gist is also a [skill](https://code.claude.com/docs/en/skills), served over the MCP Skills extension as `repld:<name>` (an `_` in the name reads as `-`). Claude Code lists it in the `/` menu and loads it when a request matches its description. Its `SKILL.md` is composed when it is served:

- the frontmatter: a handwritten `gists/<name>/SKILL.md`'s, or else a description from the module docstring's summary;
- that file's body, the judgment the tool schemas can't carry;
- a line naming `api.md`, the gist's API, served beside it as `skill://<name>/api.md`.

```bash
repld gist new --skill myapp   # gists/myapp/__init__.py + gists/myapp/SKILL.md
```

```markdown
---
description: Look up MyApp accounts and orders. Use when the user mentions MyApp or pastes a myapp.com link.
disable-model-invocation: false
---

# MyApp

Read `references/limits.md` before placing an order.
```

The description decides when Claude loads the skill, so say when to use the gist, not only what it is. A project's gist (`./gists`, or linked) is served as a `/`-menu skill only (`disable-model-invocation: true`), since each skill Claude is shown spends its context. A gist in `~/.repld/gists` is served so that Claude can load it on its own in any project: that is what a user-scope gist is for. A `SKILL.md` decides either way with `disable-model-invocation: false` or `true`; `user-invocable: false` hides a skill from the menu. A gist with no `SKILL.md`, a single file included, says the same in Python with `__repld_skill__ = {"description": "... Use when ...", "disable-model-invocation": True}`: a dict literal with the frontmatter's own keys (`description`, `when_to_use`, `disable-model-invocation`, `user-invocable`, `argument-hint`, `arguments`), read without importing the gist. A `"body"` entry is the skill's body, the text a `SKILL.md` would hold under its frontmatter, served before the line naming `api.md`; say there what to do with arguments (`/repld:myapp open invoices` reaches the model as that body plus `ARGUMENTS: open invoices`). `repld gist lint` reports a key that has no effect on a skill an MCP server serves. A project where your user-scope gists are only noise registers its bridge with `--user-gists` ([Getting started](../getting-started/#fewer-user-scope-gists-in-one-project)). Every other file in the package directory is served beside `SKILL.md` (never `*.py`), so `references/limits.md` above reads as `skill://myapp/references/limits.md`. A directory holding a `SKILL.md` and no `__init__.py` is a skill with no code. Skills follow gist precedence, so a project's gist shadows a global one's skill too. They are read from disk by the bridge, so listing them never starts a kernel; a directory added by `repld_init.py` with `add_search_dir` serves none.

MCP skills need Claude Code v2.1.331 or later. `claude -p` and the Agent SDK list no MCP skills: there a gist is found through the server instructions' gist listing (every line when they fit, else the names) and its `skill://<name>/api.md`.

## Auto-reload

Re-importing a gist reloads it:

```python
from myapp import MyApp  # first import
# ... edit myapp.py ...
from myapp import MyApp  # picks up changes
```

The kernel tracks mtimes and evicts stale modules from `sys.modules`.

A reload executes the edited file as a fresh module, so module-level state does not survive it — not even behind `globals().get("STATE", {})`, since the new module's globals start empty. State that should outlive an edit belongs in `__main__`, which the kernel keeps for its whole life:

```python
import __main__

STATE = __main__.__dict__.setdefault("_myapp_state", {})  # same dict across reloads
```

Namespace the key after the gist; `__main__` is shared with every cell and every other gist.

## Dependencies

Declare external dependencies:

```python
__repld_deps__ = ["httpx>=0.27", "pandas>=2.3"]
```

The kernel scans these at boot and asks before installing anything missing. Two other forms are accepted: `"."` installs the gist's own project as editable, and `"path:some/dir"` just prepends a local directory to `sys.path` for vendored code with nothing to install.

```python
__repld_deps__ = [
    "httpx>=0.27",    # PEP 508 requirement — installed
    ".",              # the project containing this gist, editable
    "path:./vendor",  # no install — straight onto sys.path
]
```

Installs land in a shared, interpreter-versioned directory (`~/.local/share/repld/deps/py3.14`), never in your project's venv — `uv sync` would prune them, and a kernel bound to a project runs under an ephemeral `uv run` overlay that differs every invocation. The directory is _appended_ to `sys.path`, so your project's own packages always win.

:::caution[Headless kernels need one deliberate install]
The prompt has to be answered at the kernel's own stdin, and since kernels spawn lazily the usual one is headless with stdin on `/dev/null`. It doesn't read that as consent: it reports what's missing and prints the `uv pip install --target …` command to run. Start `repld` in a pane once to be asked instead. `repld exec` can't answer it — that's a separate process talking over the socket, while the install runs in the kernel.
:::

A gist that needs to write a file for something outside the kernel to read (not another exec cell) should place it next to the kernel's own IPC socket, not guess at the project directory — `--ephemeral` and `--socket` kernels don't use one:

```python
import repld
socket_dir = repld.socket_path().parent
```

Raises `RuntimeError` outside a running kernel.

## Extra gist directories

`repld_init.py` can add a directory of gist files beyond `./gists` and `~/.repld/gists`, for example a Claude Code plugin's bundled gists:

```python
from pathlib import Path
from repld import gists
gists.add_search_dir(Path("~/my-plugin/gists").expanduser())
```

It is searched after the other two, so a project gist of the same name still wins. The call is idempotent across boots, and a missing directory warns instead of failing the boot. `gists.search_dirs()` and `gists.resolve(name)` show the resulting precedence.

## MCP tool registration

A gist can register MCP tools that appear alongside built-in tools. Name a handler `_tool_{name}` with typed parameters and the schema is inferred automatically — no separate declaration needed:

```python
async def _tool_lookup_company(org_number: str) -> dict:
    """Look up a Norwegian company by org number."""
    from brreg import Brreg
    b = Brreg()
    return await b.company(org_number)
```

Type hints and defaults become the JSON schema (`str`→string, `int`→integer, `float`→number, `bool`→boolean, `list`→array, `list[T]`→array with T's schema as `items`, `dict`→object, `Literal[...]`→its values as an `enum`; no annotation defaults to string; no default marks the param required). The docstring's summary (its first line, continued to the end of that sentence) becomes the tool description. Tools appear in `tools/list` automatically — no exec round-trip needed. `repld gist new <name>` scaffolds this pattern.

Describe an individual parameter by wrapping its type in `Annotated`:

```python
from typing import Annotated

async def _tool_lookup_company(
    org_number: Annotated[str, "Nine-digit Norwegian organisation number"],
    include_roles: Annotated[bool, "Also fetch board members"] = False,
) -> dict: ...
```

Describe the tool itself with `@repld.tool`: a display title and the MCP behavior hints (`read_only`, `destructive`, `idempotent`, `open_world`). Claude Code shows the title, and runs a `read_only` tool in parallel with other calls. A hint you leave out is not sent.

```python
import repld

@repld.tool(title="Look up company", read_only=True, open_world=True)
async def _tool_lookup_company(org_number: str) -> dict: ...
```

:::caution[Removed in 0.2]
The pre-0.1.0 `__repld_tools__ = [...]` list plus `_tool_*(args: dict)` convention is gone. It is now **ignored**, not warned about, so a gist still declaring one quietly loses its tools. Give each argument its own typed parameter, move the tool description to the docstring's summary, and put per-parameter descriptions in `Annotated`. `repld gist lint` is the only thing that will tell you.
:::

## Cross-project linking

Gists are tracked in a central registry (`~/.config/repld/gist-registry.json`). Link a gist from another project without copying:

```bash
repld gist add weather  # resolves from registry, writes ./gists/.links
repld gist list         # shows local + linked + linkable names (--linkable describes them)
repld gist rm weather   # unlink
repld gist rm --stale   # clean up broken links and dead registry entries
```

The `.links` manifest records absolute paths and is meant to be committed — stale entries are skipped at load rather than rewritten. Local gists always shadow linked ones of the same name.

## Sharing a gist through git

A gist you want to share is a git repo with the package at its root (`__init__.py`, an optional `SKILL.md`), named `gist-NAME`. Anyone with access adds it by name:

```bash
repld gist add owner/gist-weather          # clones into ~/.repld/gists/weather
repld gist add owner/gist-weather --local  # ...or into ./gists
repld gist list [--check]                  # origin, branch, dirty / ahead / behind per gist
repld gist pull [weather]                  # fast-forward from upstream
```

The clone is a real checkout you own: edit it, commit, push, or fork it with `gh`. `add` prints the source, head commit, the dependencies it would install and the lint result, and asks before keeping it (no terminal means `--yes`, and it never prompts), because the code runs in your kernel with full access once imported. `pull` fast-forwards only: it skips a gist with uncommitted changes to tracked files, a detached HEAD, no upstream or a diverged branch, and says why.

repld never handles a credential. It runs `git`; if git is refused for lack of login and `gh` is logged in, it retries through `gh` (an `owner/repo` with `gh` logged in goes through `gh` first, which uses your configured protocol). Otherwise it prints the commands to run yourself: `gh auth login`, or `gh auth setup-git` to let git use that login over https. A gist in `~/.repld/gists` is shared by every project; a project's own `./gists/NAME` shadows it.

## Starting from someone else's gist

`fetch` is `new`'s sibling, not `add`'s: it **copies** the `.py` files out of a GitHub gist into `./gists` (or `~/.repld/gists` with `--global`), stamping a `# source:` header.

```bash
repld gist fetch https://gist.github.com/someone/abc123
repld gist fetch <url> --name weather --global
```

Nothing tracks the file afterwards, so `rm` — which only unlinks — is not how you undo it; delete the file. A bare gist id works too, as does a raw `gist.githubusercontent.com` URL, but nothing else: the file lands somewhere a kernel imports at boot, so the set of origins stays one a reader recognises. The fetched file's `__repld_deps__` is deliberately _not_ installed — this is code from a URL, and its dependency list shouldn't drive an install before you've read the file.

## Calling another project's kernel

A gist can also be a thin shim over another project's running kernel, so its dependencies stay in that project's venv:

```bash
repld gist stub voice-api voice      # writes ./gists/voice.py, one async def per public function
```

`repld gist stub --check` reports stubs that have drifted from their peer. The [peers guide](/repld/docs/guides/peers/) has the whole model.

## Linting

```bash
repld gist lint          # everything a kernel here would import
repld gist lint --local  # just ./gists — usable as a per-project CI gate
repld gist lint weather
```

Checks documented return shapes, undeclared `__repld_deps__`, the removed `__repld_tools__` API, a `_tool_*` named like a built-in or outside what MCP accepts, a `__repld_skill__` key with no effect, a gist with no module docstring summary (it serves no skill and so no `api.md`), a gist named `exec`, `browser`, `peers` or `gists` (repld's own skills take the name), and a handwritten `SKILL.md`: a `name:` other than its directory's, a description that never says "Use when ..." (in `description` or `when_to_use`), and a body that restates the tool list or names a tool the gist lacks. Suppress a Python rule inline with `# gistlint: ignore=<rule>`.

## Conventions

- **Module docstring summary** (its first line, continued to the end of that sentence) becomes the gist's description in MCP instructions
- **`__repld_skill__`** sets the gist's skill frontmatter when it has no `SKILL.md` (see Skills above)
- **`__repld_usage__`** (`"app = await App.connect()"`) sets the import line shown in the instructions and at the head of the skill's `api.md`
- **`__repld_help__`** overrides the summary description
- **Async classes** should have a `connect()` classmethod that resolves browser tabs
- **Return dicts/lists**, not custom objects — the agent works with JSON-serializable data
