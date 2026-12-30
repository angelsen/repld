# Changelog

All notable changes to this project will be documented in this file.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

### Changed

### Fixed

### Removed

## [0.30.0] - 2026-12-30

### Added

- `browser_open` and `browser_navigate` take `tree=false`: the receipt prints the tree's node count and the `browser_tree` pointer in place of the new page's tree, for a page that is only read. The default is unchanged.
- `browser_console` and `tab.console()` take `limit=` (default 200, the newest N).

### Changed

- A `browser_open` tab attaches its own cross-site (out-of-process) iframes, those present at open and those a later navigation creates, nested ones included, so their console reaches the receipt and `browser_console` and the tree inlines them with no `browser_watch`. `browser_take` attaches a tab's frames too, `browser_release` leaves them attached, and a frame that goes away or crashes pushes nothing unless a watch pattern matches it. An action on the tab does not wait for such a frame's requests, and a frame too busy to give its tree is named in the receipt or `browser_tree` in place of it. A download such a frame starts, nested frames included, is told to whoever acted on its tab. A `browser.get()` or `browser.watch()` tab is unchanged: its frames attach only by a watch pattern.
- A `browser_click`, `browser_select`, `browser_key` or other mutation that loads a new document no longer prints the new page's tree: its receipt carries the node count, the root line (the page title) and the `browser_tree` pointer. Only `browser_open` and `browser_navigate` print the tree.
- A pushState or hash-only URL change is diffed like any mutation on the same document; it was labelled "page navigated, tree replaced".
- A receipt's network section prints failed and 4xx/5xx requests each, the first 8 others, and the rest as one count line naming `browser_network`; it printed every request.
- A receipt counts errors by their first line, so one Error message logged from two call sites is one line with `(x2)`.
- The vendored Playwright engine is the 2026-12-28 one (was 2026-08-20). In `browser_tree`: a required field reads `[required]`; a dialog, table or other container keeps its name; text a closed `<details>` hides is left out; an `<option label>` reads as its label.
- `browser_tree` prints a link to the page's own origin relative to it (`/url: /p/1`), and a relative `href` resolved (`/url: /x` for `href="x"`). A frame's tree, a page with a `<base href>` and an `about:blank` popup open with a `/baseURI:` line naming what their links are relative to.
- Reading a point with `browser_tree(at=...)` no longer kills the refs of the last whole-page tree.
- The help, the `browser_tree` description and the browser skill say how long a ref lives: until navigation, reattach or the element's removal, with a new ref for a renamed element at a later snapshot. They said it died at the next snapshot.

### Fixed

- A ref read from an attached iframe's part of a tab's `browser_tree` works on that tab: click, hover, type, select, tap, scroll, `wait_for` and a drag inside the iframe run in it, and `browser_set_files` on the tab answers the iframe's file chooser. It failed with "aria-ref not found" unless the iframe's own target was named. A drag between frames by ref is refused before the press.
- A click in an iframe that opens a `confirm()` or `prompt()` reports it at once, in an iframe nested inside another cross-site one too; it hung for 30 s, the dialog taken for a human's.
- A receipt carries every dialog its own action opened while another session acts in a frame of the same page; that session's action wiped it from the receipt.
- An action no longer fails on, or reports, a `confirm()` or `prompt()` another call's action on the same page had rejected meanwhile: another session's, or the same session's parallel tool call, cell or `defer()` task. Two overlapping `browser_invoke`, `browser_navigate` or `tab.reload()` calls still both report a dialog either opened, and so does every call for one an `@every` ticker's action opened.
- A ref from before a navigation always fails with "take a fresh snapshot"; once the new page had been snapshotted it could name another element.
- A click, hover or drag in a same-origin iframe its page hides (`visibility:hidden`) said it was done and delivered nothing. It is now an error, `element not visible after 2s`.
- A click, hover or drag the mouse cannot deliver said it was done: in an iframe that is zero-size, 1x1, off screen or clipped away by its parent, in a cross-origin iframe its page hides, and on a zero-size out-of-process iframe's own target. It is now an error, `element not visible after 2s`; an iframe revealed within those 2 s is waited for. A click below the fold in a `content-visibility:auto` block missed its button and now lands.
- `browser.open()` and `browser_open` returned the blank tab (a 1-node `RootWebArea` receipt, `location.href` `about:blank`) when the document took longer than about half a second to arrive. The call now waits for the tab to leave its blank document (up to 15 s) before the ready signal is read.
- A click, hover, drag, type or select in a cross-origin iframe outside the viewport hung for 30 s: Chrome renders no such frame, and the wait for the element to be stable needs one. The element is now scrolled into view and the action goes on; a frame that stays clipped or hidden, or a hidden tab with `auto_front = False`, is an error saying so after about 2.5 s. A click or other action on a page that paints fewer than two frames in about 2.5 s is an error too, saying the page may be painting very slowly, in a visible iframe as on the top page; a drag whose drop target gets no such frame before the press fails without pressing.
- A click, hover or drag on an out-of-process iframe's own target hung when its page redefines both `frameElement` and `parent` and Chrome refuses repld an isolated world there.


## [0.29.0] - 2026-12-28

### Added

- `gists.load(path)` (`from repld import gists`) imports a gist from a path the kernel does not search, such as a worktree's copy under edit, as the module `NAME@<hash>`: `import NAME` and whatever already imported the search-dir gist keep that copy, and each run prints which file each name gives. Calling it again re-runs it when any of its files changed, a package's submodules included. `gists.add_search_dir()` does not serve this case: it searches its dir last, for every session.

- `repld gist new NAME` also writes `tests/test_NAME.py`, a pytest test on `repld.testing`'s `repld_standin` fixture, in a project that declares pytest (a `pytest.ini`, a `[tool.pytest]` table, or a `pytest` requirement in `pyproject.toml`). It never writes over an existing file and says when it wrote none.

- `repld bridge --user-gists none` (or `--user-gists NAME,NAME`) in a project's MCP entry keeps the other `~/.repld/gists` gists out of what that session is told: no skill, no line in the server instructions, and no `_tool_*` MCP tools. It limits context only; the kernel still imports any of them, and a session without the flag is unaffected. A kernel already running from an earlier version ignores it until `repld restart`.

- `__repld_skill__ = {...}` in a gist with no `SKILL.md` sets its skill's frontmatter from Python: `description`, `when_to_use`, `disable-model-invocation`, `user-invocable`, `argument-hint`, `arguments`, and the skill's body under `"body"`. It is how a single-file gist opts in to, or out of, being loaded by the model, and says what to do with the arguments of `/repld:NAME ...`. `repld gist lint` has a `skill-fields` rule for a key with no effect (one Claude Code ignores on an MCP skill, `name`, an unknown one), a value of the wrong type (a bool for the two switches, a string for the rest), and a `__repld_skill__` beside a `SKILL.md`; such an entry is not served.

- `repld gist lint` has a `skill-body` rule for a skill body past 500 lines (a `SKILL.md`'s or a `__repld_skill__` `"body"`), and `skill-description` now also fires on a `~/.repld/gists` gist whose skill the model loads on its own and whose description is its docstring summary, when that summary never says when to use it. `repld gist new` scaffolds a docstring ending "Use when ..." and a commented `__repld_skill__`.
- `repld help gists` says what each of the docstring summary, `__repld_help__`, `__repld_usage__` and the skill description feeds, and the `/repld:gists` skill's rules state the split: the summary says what, the description says when, the body holds judgment, files hold depth.

### Changed

- A browser receipt's console part prints each distinct error (console errors, uncaught exceptions and failed `console.assert`s) once, with `(xN)` when the same text repeated, and every other level as one line counting them, such as `+ 30 not shown: 30 warning (browser_console 9222:1fba9a)`. On an ad-heavy page one scroll's 51 entries (one third-party error 21 times, 30 warnings) now print as two lines under the header, where they took 54. `browser_console` and `tab.console()` still return the newest 200 entries, and the `[console:error]` pushes are unchanged.
- A console message whose first argument is an object, such as `console.error(new TypeError('x'))` or `console.error({a: 1})`, has its text: the object's description (`TypeError: x` and its stack, `Object`), where it had none. The receipt prints a console entry's first non-empty line only, so a stack takes none of it and `console.error('\nfoo')` prints `foo`. The description shows in the receipt, `browser_console`, `tab.console()` and the dashboard's Console panel. A receipt's count line with entries on several targets names one `browser_console T` per target.
- A browser receipt with a `changes:` diff (a click, type, key, hover, drag, select, invoke) no longer prints the accessibility tree: one line, `tree (411 nodes): browser_tree for the tree and its refs`, stands for it. The receipt's tree carried no `[ref=eN]` handles, and on a heavy page it was 70-99% of the receipt and pushed it past the inline preview, so the model saw none of it. `browser_open` and a navigation, which have no diff, still print the whole tree; a `browser_navigate` to the URL the tab already shows is diffed. A crashed iframe is still named under that line, `(tab 9222:1a2b3c has crashed; ...)`, as the tree named it. A diff past 12 lines ends `... +N more (browser_tree)`.

- repld's docs are four skills the model loads when a subject comes up: `/repld:exec` (cells, tasks, gates, background work), `/repld:browser`, `/repld:peers` and `/repld:gists` (writing and shipping gists). Each is a short body naming its files (`skill://exec/reference.md`, `skill://browser/methods.md`, ...), which hold the help topics and guides. The server instructions are an index of one paragraph per subject pointing at its skill; `exec`, `get_task` and `cancel` are marked to load up front (`anthropic/alwaysLoad`); the browser tools' descriptions, and the `loop_blocked`, `init_error` and `awaiting_human` pushes, name the skill file that explains them. Reading a `skill://browser/` doc starts the kernel, as reading the browser guide did.

- `skill://browser/guide.md` drops its "Behavior recap", which repeated the method list, the tool descriptions and the guide's own sections. It now says that `tab.wait_captcha()` gives up 600 s after the call and the `[captcha] ... solved` push 600 s after the captcha is first reported, and what `REPLD_BROWSER_ACTION_GRACE_S` (default 1.5 s) sets: how long a tab's pushes still go to the session whose action returned last.

- A gist's skill serves its generated API as the file `api.md`, and its `SKILL.md` ends with one line naming it, instead of an appended `## API` section. A package's own `api.md` is served in its place.

- The server instructions name the gist tools by count and owning gist, held to one short line, instead of listing every tool (the client lists them already). When every gist line does not fit, the gist listing names the gists instead of dropping the ones past the room, and ends with how many more and that each one's API is `skill://<name>/api.md`. A gist-heavy project no longer pushes the doc pointers past Claude Code's 4,096-character cut.

- A gist in `~/.repld/gists` is now served as a skill the model can load on its own (`disable-model-invocation: false`), in every project, where it was `/`-menu only. A project's own gists stay menu only. A `SKILL.md` or `__repld_skill__` sets it either way; `--user-gists` (above) is the way to keep them out of one project.

- `repld gist list` prints the linkable section as one line of names per project; `repld gist list --linkable` shows the described rows it printed before. With many projects registered the section ran to hundreds of lines.
- `repld gist list` describes each gist by its docstring summary, as the linkable section already did, and falls back to the first class's signature only when there is none. A package gist no longer reads as whichever class came first, and a gist of plain functions no longer has an empty row.
- Importing a gist no longer prints its API. Every `import` of a gist printed its whole listing (about 85 lines for a large one), pushing the cell's own result into the elided middle of the preview, and a peer call printed it in the callee's pane on every call. A gist's API is its skill's `api.md` (`skill://<name>/api.md`). A project gist that shadows a global or linked one still prints its one `note: ... shadows ...` line.

### Fixed

- A tool gist whose import raises at boot or on a tools/list is named in the server instructions, with the exception, the file and line it was raised at and then its own file, and its tools are left out; a call to a tool no gist serves names the gists that failed to import. A project file that shadows a stdlib module a gist needs (a `calendar.py` reached through `httpx`) dropped the gist's tools without a word, and one that raised `SystemExit` ended the kernel's boot with no message.
- The exec guide's `repld_init.py` example started its server with `asyncio.create_task`, which raises "no running event loop" in a bootstrap with no top-level `await`; it uses `defer(app.start(), "server")`.
- A `repld_init.py` that raises now pushes `init_error` with its traceback. It pushed `init_loaded`, the traceback only in `repld log`.
- A gist's `api.md` shows each parameter's default (`spring_factor: float = 1.5`), one longer than 40 characters as `<long>`; it showed a bare `=` (`spring_factor: float=`), so a model reading a gist's API could not tell what a default was. The constructor lines in the server instructions keep the bare `=`, so as many gists fit there as before.
- A gist's signatures in its `api.md` and the server instructions show the positional-only `/` where Python puts it (`f(a, b=1, /, c=2)`); it was dropped, so a model reading them could pass such a parameter by keyword.
- Reading a `repld://browser/` resource from a kernel with no `browser` builtin answers `-32002` (unknown resource), as for any address it does not list; it was `-32603` "browser builtin not available".
- A kernel puts the project directory on `sys.path` however it was started. A kernel started by hand (`repld` in a terminal), or any kernel in a project with a `./.venv` (re-exec'd through `uv run`), lacked it, so `repld_init.py` could not import the project's own packages (the exec guide's `from myapp.server import create_app`); it raised `ModuleNotFoundError`.
- A project file named like a stdlib module (`pydoc.py`, `traceback.py`, `shutil.py`) no longer stops the kernel from booting, however it is started; user code gets the stdlib's copy of any module repld imported at boot.
- `# gistlint: ignore=tool-name` never suppressed anything: the comment was read only up to the hyphen. Rule names with a hyphen (`tool-name`, the new `skill-fields`) are now matched whole.
- `repld gist lint`'s `skill-name` on a skill directory with no code names whatever takes its skill name first, as the bridge serves it: a gist spelt with `_` beside it (`my_tool.py` takes `my-tool/`), a sibling directory spelt with `-`, a same-named gist that serves nothing, or a project gist or skill directory shadowing a `~/.repld/gists` one. It caught only a `my-tool.py` beside `my-tool/`. A gist or skill that serves nothing no longer also gets `skill-description` for a description nobody is shown, even with the reason suppressed (`# gistlint: ignore=docstring`).
- `repld gist rm NAME` on a gist that is not a link (a clone from `gist add owner/repo`, or any gist in `./gists` or `~/.repld/gists`) says what it is and where, and that `rm` only unlinks; it said only "not linked".
- `repld gist add NAME` for a name no project has registered suggests the closest registered names instead of printing every known project path.
- `repld gist lint NAME` exits 1, not 2, for a name that does not resolve (unknown, or outside `./gists` under `--local`), like the other verbs' not-found; 2 stays a usage error.
- `repld gist list` offered gists already in `~/.repld/gists` as linkable, though `repld gist add` refuses them.
- `repld gist list` cut a linkable gist's description at 60 characters mid-word and let a long name push its row out of the column.
- A `@staticmethod` in a gist's `api.md` lost its first parameter (`parse(text, strict=False)` read `.parse(strict=False)`); only an instance method or a `@classmethod` drops it now.
- `repld gist stub --check` told a stub whose peer is not running to regenerate with `--force`; it now says to start the peer and check again, and keeps the regenerate advice for a stub that drifted.
- The peers guide said `repld gist stub` is local only; it reaches a peer on another machine (`repld gist stub mac:voice-api voice`), and only `peers.list()` is local.

### Removed

- **Breaking: the `repld://docs/*`, `repld://help/*` and `repld://gists/{name}` resources are gone, with no alias.** The same text is a skill file, read as a resource or loaded with the skill:
  - `repld://docs/guide` is `skill://exec/guide.md` (cells, tasks, the loop, `repld_init.py`) and `skill://gists/conventions.md` (writing gists);
  - `repld://docs/browser` is `skill://browser/guide.md`, `repld://docs/browser-internals` is `skill://browser/internals.md`;
  - `repld://docs/peers` is `skill://peers/guide.md`;
  - `repld://docs/playbook` is `skill://gists/playbook.md`, `repld://docs/production` is `skill://gists/production.md`;
  - `repld://help/exec` is `skill://exec/reference.md`, `repld://help/gates` is `skill://exec/gates.md`, `repld://help/browser` is `skill://browser/methods.md`, `repld://help/peers` is `skill://peers/reference.md`, `repld://help/gists` is `skill://gists/reference.md` (in a shell, `repld help <topic>` as before);
  - `repld://gists/NAME` is `skill://NAME/api.md` (an `_` in the name reads as `-`), and `resources/list` no longer names one entry per gist, nor `resources/templates/list` a template.

  A read of any of them is refused (`-32002`), and a bridge with no kernel refuses it without starting one. `repld://browser/*` and `repld://gists/_registry` are unchanged. `repld gist lint` names every gist whose API is now served nowhere, once, and says only why: `docstring`, a public gist with no description (no module docstring summary, and none in its `__repld_skill__`; a package's missing `SKILL.md` description is reported on the `SKILL.md` alone), so it serves no skill, and `skill-name`, a gist whose name breaks the skill naming rule (`BadName.py`) or is `exec`, `browser`, `peers` or `gists` (repld's own skills take the name; a code-free skill dir so named is named too).
- The `/repld:docs` skill, replaced by the four subject skills. `docs` is no longer a reserved name: a gist called `docs` now gets its skill, and `exec`, `browser`, `peers` and `gists` are reserved instead.

## [0.28.0] - 2026-12-22

### Added

- `repld gist add owner/repo` (or a git URL, or a gist.github.com URL with `--name`) clones a git-backed gist into `~/.repld/gists`, or `./gists` with `--local`, after showing its source, head, the dependencies it would install and its lint result, and asking (`--yes` without a terminal). It runs `git`, retries through `gh` when git is refused and `gh` is logged in, and otherwise prints `gh auth login` / `gh auth setup-git` for you to run; repld never handles a credential.
- `repld gist pull [name]` fast-forwards git-backed gists from their upstream, skipping any with uncommitted changes, a detached HEAD, no upstream or a diverged branch.
- `repld gist list` shows each git-backed gist's origin, branch and what is dirty, ahead or behind; `--check` fetches first.

### Changed

- `repld gist list` also lists the gists in `~/.repld/gists`.
- A project's `./gists/NAME` now shadows `~/.repld/gists/NAME` (code, tool and skill), matching `sys.path`; the import and `repld gist list` name the hidden copy.

### Fixed

- `browser_reconnected` no longer counts tabs closed while the socket was down as lost (a suspend read as "8 lost"): they are `tab_closed` to their owner, and the push names only a tab that still exists but failed to re-attach.


## [0.27.0] - 2026-12-11

### Added

- A built-in skill, `/repld:docs`: a map from task to the repld doc that answers it (writing a gist, its tools, packages and skills, exec and pushes, gates, the browser, peers, production), with a short checklist for finishing a gist. It is the one skill model-invocable by default, so a session reaches the right `repld://` doc without one being attached. The name is reserved: a gist named `docs` gets no skill.

- The pill on a pinned tab has an Unpin button: it removes the pill and the unload guard at once and pushes `pin_lost` with `by=human`. An open gate stays answerable elsewhere.

### Changed

- `repld help gates` says what a gate's `timeout=` does to Claude Code's dialog: the client does not poll while it is open, so the dialog outlives the timeout and a later answer is dropped. Esc keeps the client polling, and `repld gate answer` still answers in time. The guide and the site's help reference say the same.
- `repld help gists` covers package gists and gists as skills (layout, reload, frontmatter rules, scaffolding); `repld://docs/guide` keeps the why and points there. Its tool-registration lines say the docstring summary, not the first line.

### Fixed

- A pinned tab could not be closed by hand: repld answered Chrome's Leave/Stay prompt "Stay" before the human could. Outside an agent action, and on a tab nobody has taken, the prompt is now the human's, and leaving it open no longer ends the pin. A pinned page that reloads itself between agent actions (dev-server HMR) now waits at that prompt: pin it with `guard_unload=False`.

## [0.26.0] - 2026-12-04

### Added

- Every public gist is a skill, `repld:<name>`, served over the MCP Skills extension (`io.modelcontextprotocol/skills`): `skills/list`, `skills/get` and `skill://` reads, answered by the bridge from disk without starting a kernel. A package gist's handwritten `SKILL.md` gives the frontmatter and body and its other files are served beside it; the gist's API is appended. Every skill is `/`-menu only (`disable-model-invocation: true`) unless its `SKILL.md` sets that to false. A directory with a `SKILL.md` and no code is a skill too. `repld gist new --skill <name>` scaffolds one. Needs Claude Code v2.1.331 or later; `claude -p` and cloud sessions get no MCP skills.

- A gist can be a package, `gists/<name>/__init__.py` with submodules. It is listed, linked (`gist add`), linted and resolved like a single-file gist; its API, signature and `_tool_*` tools are what `__init__.py` defines or re-exports with `from .sub import Name`; its `__init__.py`'s `__repld_deps__` covers every submodule; and editing any of its files reloads the whole package and the gists importing from it. `repld gist new --package <name>` scaffolds one.

- `repld gist lint` checks a handwritten `SKILL.md`, a package gist's or a skill directory's with no code: `skill-name` (a frontmatter `name` other than the directory's, which is what is served, or a directory name that keeps the skill from being served), `skill-description` (none, one that never says "Use when ..." in it or in `when_to_use`, or one past 1,024 characters) and `skill-tools` (the gist's tools restated one per line, or a tool named that the gist does not define). A skill directory with no code is in lint's scope and can be named.

### Changed

- A gist docstring's summary is now its first line continued to the end of that sentence, not the first line alone, so a summary wrapped to fit a line length reaches tool descriptions, the MCP instructions, `repld://gists/{name}` and `peer/list` whole. `gist lint`'s `shape` rule reads the same summary, so a `->` wrapped onto the second line passes. The 80-character listing description is cut at a word and ends in `...`.

### Fixed

- A gist edit that kept the file's size within the same second of its last write now reloads. Python trusted the stale `.pyc` on that whole-second mtime and size, so the edit was ignored.

### Removed

- The `gist lint` rule `firstline`. It warned that a wrapped first line was truncated in listings, which no longer happens. A `# gistlint: ignore=firstline` comment is now inert.

## [0.25.1] - 2026-11-29

### Changed

- **A push reads as a message from repld, not as your own prompt.** Each inbox message is wrapped in Claude Code's `cross-session-message` envelope, so the terminal shows one line, `Message from @repld-<kind>:` and the push's first line, with the rest behind ctrl+o. The metadata line `[repld push kind="..." ...]` moves from the top of the message to its end. What the model reads around the message is unchanged. Measured on Claude Code 2.1.332.
- **`notify`'s help says what Claude Code does with repeats and bursts.** A push whose text equals the previous one inside 30 s is dropped by the client, and so is everything past 30 pushes in a burst; the write still succeeds, so `notify(session=...)` answers `True`. Read from Claude Code 2.1.332.

### Fixed

- **A gist dependency you decline at boot is asked about once.** A kernel started in a pane asked `Install? [Y/n]` for the missing packages, and after a no asked again for each gist that carries tools, holding the first call from another kernel until every prompt was answered. A requirement declined at a prompt is now remembered until the kernel restarts.
- **A push meta value with a newline or a double quote no longer breaks the `[repld push ...]` line.** Each value is written as a JSON string (`note="a\nb"`, a backslash doubled), and a push with no meta ends `[repld push]`.


## [0.25.0] - 2026-11-29

**Breaking: repld speaks MCP 2026-07-28 and nothing older.** Measured against Claude Code 2.1.332; no other client or version was tried. The server entry is unchanged (`repld bridge`, no arguments or `env` per launch). The evidence for each line below is in `RUNLOG.md`.

### Changed

- **The protocol.** `repld bridge` answers `server/discover` and keeps no handshake or task state. A client that opens with `initialize`, or names another protocol version, is refused with `-32022` and `supported: ["2026-07-28"]`; there is no fallback. Instructions ride `server/discover` and are read once per session.
- **`exec` past its `timeout` is an MCP task.** A client that declares the tasks extension (interactive Claude Code, `claude --bg`) gets a task under the kernel's own task id and is given the result when the cell ends; any other client (`claude -p`) has its call held open until then. `timeout` only chooses how long a call waits inline (default 2 s, 110 s at most for a client with tasks, since Claude Code takes a call from the model after 120 s); a call held open sends progress every 10 s, so the client's idle timeout does not abort it. The line `[task <id> still running ...; completion will arrive via channel]` and the `task_done` push for an `exec` cell are gone. A kernel that dies under a task reads as a `failed` task. Calls from one session now run concurrently.
- **Channels are gone; pushes go to each session's inbox socket** (`CLAUDE_CODE_MESSAGING_SOCKET`), for every session kind, as a message headed `[repld push kind="..." ...]`. `--dangerously-load-development-channels` is no longer needed. `defer()` completions, `notify()`, `@every` and browser pushes travel this way; a `defer()` completion is owed to the session id that asked, so a bridge that went away and comes back under the same id still receives it. A session whose bridge was given no inbox gets none. There is no `kernel_started` or `kernel_crashed` push: a kernel that dies idle is silent until the next call, which starts a fresh one.
- **A gate is a dialog on the asking cell's own task.** A cell that calls `ask`/`confirm`/`choose`/`form` hands over at once: its task reads `input_required` and Claude Code shows the dialog. Accept answers; Decline is `False` for `confirm` and `GateDeclined` for the rest; Esc leaves the gate open for `repld gate answer`, the pane, the pill and the dashboard. `claude -p` asks nobody: its call returns text naming the gate and `repld gate answer <id> <value>`. The `awaiting_human` push is sent only for a gate no client request carries (one from `defer()` or the bootstrap).
- **Code Mode (`REPLD_CODE_MODE=1`).** Inline results keep their JSON shapes, and a finished task's result now has them too (`null` for no output, the `{"truncated": true, "spill_path", "bytes"}` pointer for big output). A cell past its wait is an MCP task, not the JSON handle `{"task_id", "done": false}`: a script's call returns the cell's value only when Claude Code waits on MCP tasks, so start `claude` with `CLAUDE_CODE_DISABLE_MCP_TASK_BACKGROUND=1` beside it. Gates show their dialog while the script waits.
- **`repld exec` no longer prints pushes to stderr**; `repld log -f` shows them. It still waits out a long cell, and names a gate its cell opened with the command that answers it. Its connection is not a session: `claude_sessions()` lists registered bridge connections only.
- **After a reboot, a session opened before any kernel starts sees no gist tools.** The bridge answers discovery from `kernel.cache` beside the socket, on the runtime tmpfs; the copies under `$XDG_STATE_HOME/repld/` are no longer written or read (existing ones can be deleted). The first tool call starts a kernel and the lists follow by `list_changed`; the instructions stay the static ones for that session.
- **A kernel started by an older repld** keeps answering inline calls after an upgrade but registers no session: no pushes, tasks or gates until `repld restart` (the bridge says so on stderr).
- `notify(session=)` answers True or False; it no longer returns None for a parked target.

### Added

- `get_task` snapshots carry `started_at` (epoch seconds), in `structuredContent` and the tool's `outputSchema`.

### Fixed

- A session id taken over by a second connection (a resume of the same conversation in another pane) went unmapped when that connection closed, so targeted pushes to the still-live first one returned False; the id now returns to the newest live connection carrying it, and the outbox is drained to it.

### Removed

- The `gist lint` rule `firstline`. It warned that a wrapped first line was truncated in listings, which no longer happens. A `# gistlint: ignore=firstline` comment is now inert.

- **`repld rebind`, and everything that re-keyed a connection**: `ipc.rebind_claude_session`, `park_pushes`, `unpark_pushes`, `list_claude_connections`, the `SUPERVISE_SEAT_PID` claim, the `sessions/rebind` method. A session is identified by what its bridge registers, and the inbox socket outlives `/clear` and a resume. Remove any SessionStart hook that runs `repld rebind`. **supervise 1.x calls these and stays on the last 0.24 release.**
- `repld.channel.set_meta_augmenter`, the hook supervise 1.x used to merge its roster into every push's meta, and the special case that kept a `roster` key out of a push's text. A `repld_init.py` that calls it, as a supervise 1.x cairn's does, fails at boot with `init_error` and the kernel stays up; keep such a cairn on 0.24.
- **`ask(secret=True)` raises `RuntimeError` instead of asking.** The secret route is gone: the dashboard's `/secret/<gate_id>` page, the URL-mode elicitation that opened it, the `secret` key of `repld gate --json` and of the event log's gate entries. A secret must not pass through the MCP client. Read a password or token from the environment (`./.env`).
- `push_delivered` and `push_state` in `get_task` snapshots and `repld tasks --json`: an `exec` cell's result is no longer pushed.
- Version negotiation with MCP 2024-11-05, 2025-03-26 and 2025-06-18, and the kernel's own `initialize`.

## [0.24.3] - 2026-11-24

### Fixed

- **On macOS `repld stop` and `repld restart` reported "did not exit within 10s" about a kernel that had exited** when a bridge that had started it as its own child (one not bound to a project venv; a bound bridge launches through `uv run`, which reaps) was still running. The dead kernel was an unreaped child of that bridge, and `state.pid_alive` could not tell a zombie from a live process without `/proc`. The spawner now reaps the kernel it starts (`spawn._spawn_directly`, the path taken where systemd is absent or fails), and on macOS `pid_alive` reads the process state through `sysctl`, so a stale lockfile and a dead kernel's scratch files are recognised there too.
- **The bridge no longer trusts a kernel's pid alone.** A reaped kernel's pid can be reused, so the bridge records the kernel's start time when it attaches (`state.read_proc_start`, `/proc` on Linux and `sysctl` on macOS) and checks it (`state.is_same_process`) before it signals the kernel in `repld_restart` or an `--ephemeral` teardown, when it asks whether its kernel is alive, and when it refuses to reattach to the kernel it is replacing. An `--ephemeral` kernel's owner watch (`kernel._watch_owner`) reads the same start time, so it now tells a recycled bridge pid apart on macOS as well.


## [0.24.2] - 2026-11-24

### Changed

- On macOS a register and a rebind each read the process tree from one `ps` snapshot. A rebind took one per connected session plus two, three when the caller named a seat pid the tree did not show (0.31 s with eight sessions and no seat pid, measured on macOS 27.2); it now takes one, 0.05 s on the same rig. Linux keeps its `/proc` reads.


## [0.24.1] - 2026-11-24

### Changed

- On macOS a register or rebind reads the process tree through `ps -axwwo pid=,ppid=,comm=` snapshots (`ipc._read_ps_table`, one fork per walk and per `claude` check) instead of a `ps` fork per hop and per `comm` check. Linux keeps its `/proc` reads.


## [0.24.0] - 2026-11-24

### Added

- `repld.testing`: a stand-in for the kernel's `repld` module (`StandIn`, `installed()`, and a `repld_standin` pytest fixture, loaded through a `pytest11` entry point) with the kernel's signatures for the gates, `notify`, `defer`, `every` and `no_display`, so a gist's wiring is testable in a venv with no kernel. Gates answer from queued values and record their prompts; `notify`, `defer` and `every` record their calls, `defer` closes the coroutine it is handed.
- The kernel-only builtins (`notify`, `defer`, `every`, `ask`, `confirm`, `choose`, `form`, `peers`, `browser`, ...) read as an attribute of `repld` outside a kernel now raise `repld.NotInKernelError`, an `AttributeError` that says so and names `repld.testing` (`from repld import notify` still fails as an `ImportError`, and `repld.browser` is the subpackage once anything imports it).
- `repld://docs/peers` has a Callbacks section: a service calls a project back at the path it registered from (`peer_caller()["kernel"]["cwd"]`, `start=True`), and such a call must start from the service's own work, since one made inside the registering call or a `defer()` it started is refused as a cycle.

### Changed

- A hosted seat's `/clear` rebinds where the kernel can read no process tree (macOS). The bridge sends `SUPERVISE_SEAT_PID` in its handshake when that pid is its own parent (or was before the venv re-exec), the kernel takes it as the connection's `claude_pid` where the tree shows no `claude`, and `repld rebind` sends it as `seat_pid` when it equals the hook's `CLAUDE_PID` and `CLAUDE_JOB_DIR` is unset. Where the process tree shows a `claude`, it is read first and nothing changes.
- The kernel raises its soft open-file limit (`RLIMIT_NOFILE`) at boot to the lower of the hard limit and 65536, on Linux and macOS alike, and never lowers one already higher. macOS starts a process at 256, which a kernel with browsers and bridges outgrows; started through `uv run` the limit was already high, so this reaches a kernel started from a venv or tool script. Processes the kernel starts inherit the limit. macOS still enforces `kern.maxfilesperproc` (10240 on the machine measured, macOS 27.2) whatever the limit reads. A failure prints one stderr line and the kernel boots on.
- Each browser tab's DuckDB runs 4 threads instead of a pool sized to the machine (15 OS threads per tab on 16 cores).

### Fixed

- On macOS the kernel reads a process's parent and name through `ps`, where it has no `/proc`: `_resolve_ancestry` and `_is_claude_process` found nothing there, so a `/clear` rebind by process tree never matched. The `comm` of a Claude Code started through its `claude` symlink reads `claude` (measured on 2.1.270, and on the Homebrew cask's 2.1.319 started through `/opt/homebrew/bin/claude`, each a `-p` run; an interactive session's is unmeasured): `comm` there is the path as invoked, the symlink and not its target. `ipc.list_claude_connections()` then reports a real claude pid there, and pending rebinds key on it. Linux keeps its `/proc` reads.
- A browser tab's event store grew without bound. The FIFO prune deleted rows, but an in-memory DuckDB keeps deleted rows allocated, so a tab left on a page with steady traffic (a dev server with HMR) took memory until the kernel swapped: +640 MB after 500,000 events with the row count held at 50,000. The store now keeps two generation tables and drops the older whole, which frees at once; a tab holds its newest 25,000 to 50,000 events. `events` is a view with the same columns plus `rowid`, which counts up per tab.
- A task's completion push was lost when Claude Code restarted the bridge on `/clear` (it does for an MCP server it marks stale, e.g. in a session that entered a worktree). The new bridge registered the new session id by itself, so the push stayed `queued` under the old id until it expired. A rebind (the SessionStart hook's `repld rebind`, or `ipc.rebind_claude_session`) now makes the new id the heir of the id that claude's previous connection carried: pushes the outbox holds for the old id move to the new one, and a task of the old id that ends later pushes there. This holds when the rebind re-keys a connection, arms a pending id, or refuses as a repeat while a connection under that claude already carries the new id; the refusal itself is unchanged. With no `old_id` given, the kernel uses its own record of the previous id, and only while no live connection carries it. Not covered: a rebind that arrives before the restarted bridge registers while another connection sits under that claude.


## [0.23.3] - 2026-11-18

### Added

- `REPLD_CODE_MODE=1` in the bridge's environment shapes that session's `exec` results for a script (Claude Code's Code Mode): a cell's value is printed as JSON where it has a JSON form, a cell with no output answers `null`, and a cell past its timeout answers the JSON text `{"task_id": "...", "done": false}` in place of the usual line, output past the preview size (from `exec` or a gist tool) answers `{"truncated": true, "spill_path": ..., "bytes": N}`, and `get_task`, `cancel` and gist tools answer in JSON text with no `structuredContent`. Unset, nothing changes. The variable is a promise by whoever sets it: repld cannot tell whether Code Mode is really on.

### Fixed

- The `exec` tool description, the server instructions and `repld help exec` said a cell past its timeout returns `{task_id, done:false}`. It returns the text `[task <id> still running after <timeout>s; completion will arrive via channel]`, and they now say so. They also say that a value is shown as its Python repr (print JSON for a caller that parses the result) and that one session's calls run one at a time.


## [0.23.2] - 2026-11-13

### Fixed

- A kernel that stops now cancels the ssh socket forwards it set up for `host:target` peers. Before, the `{pid}-fwd-*.sock` file stayed until the next kernel booted and the shared ssh connection kept forwarding it.


## [0.23.1] - 2026-11-13

### Added

- `repld gist stub host:target <gist>` stubs a gist of a peer on another machine, read over `ssh host repld peer-pipe`. The stub records `host:/path/there`, so its calls and `repld gist stub --check` reach the same project whether or not the name still resolves; an unreachable host reads `unchecked`, and `repld gist list` shows `stub -> host:name`.


## [0.23.0] - 2026-11-13

### Added

- Peers on another machine: `peers.get("host:target")` calls a kernel reached over `ssh host`, with the same `call`/`info`/`inspect`, `gather`, timeouts, cancellation and typed errors as a local peer. `host` is anything `ssh` accepts and `target` is a name or path resolved there; `start=True` starts the kernel on the far side. It runs the new `repld peer-pipe` subcommand on the remote, so both machines need this version. Calls share one ssh connection, and after the first they go through a socket forward on it instead of starting a process on the far side. No TCP listener is added.

### Fixed

- macOS: a `--socket` path of 104 to 107 bytes is refused up front (the limit there is 103, not Linux's 107) instead of failing at bind.
- macOS: the kernel now learns a connecting process's pid (`LOCAL_PEERPID`), so `pid_verified` on peer calls and cancelling an `exec` from the client work there.


## [0.22.1] - 2026-11-12

### Fixed

- A `--socket` / `REPLD_SOCKET` path longer than the 107 bytes a unix socket allows is refused at once, naming the path and the limit. Before, the bridge spawned a kernel that died on `AF_UNIX path too long` and then waited out its 5 s spawn timeout with no reason given.


## [0.22.0] - 2026-11-12

### Added

- Each `repld help` topic (`exec`, `browser`, `gists`, `gates`, `peers`) is also an MCP resource, `repld://help/<topic>`, listed in `resources/list` and, except `repld://help/browser` (reading it starts the kernel so the browser tools appear), served with no kernel running. An agent reads the one-line-per-method browser cheat-sheet (12 KB) or the gates reference without shelling out or loading a full guide.
- `repld://docs/browser-internals` holds the browser guide's internals (body capture, settle loop, session recovery, reconnect and retirement, tab crash, event store), moved out of `repld://docs/browser`, which now points to it.

- `notifications/cancelled` from the client stops an in-flight `exec` and suppresses its reply.
- `repld gist lint` has a `tool-name` rule: a `_tool_*` named like a built-in, or with a name or parameter outside what MCP and Claude Code accept, is flagged (and skipped at boot with a warning).

### Changed

- `repld://docs/guide`, `production` and `playbook` each tell a fact once and link to the others: the `.env` reload rules (`load_dotenv()`) moved from the production guide to the working guide, the two-layer gist pattern lives in the production guide only, and the guide's subprocess section and the playbook's dispatch tiers point at each other. `repld://docs/peers`, `production` and `playbook` are cross-linked.
- `repld://docs/browser` no longer repeats every Tab method: its Tab API section covers only behaviour beyond the one-line entries in `repld://help/browser`, which is the complete method list (the guide is 44 KB, down from 53 KB). The click-dispatch and cross-frame tree mechanics moved to `repld://docs/browser-internals`.
- Tool arguments are checked against the tool's `inputSchema` for every tool, gist tools included: a missing required argument, a wrong type or a value outside the enum is an in-band error the model can correct, not a run on bad input or a `-32603`. An unknown `task_id` is in-band too.
- The server `instructions` are held to Claude Code's 4,096-character cut: the exec model is shorter, the browser model is a pointer (its detail moved into `repld://docs/browser`), and the gist listing takes the room that is left.
- `resources/read` answers `-32002` for an unknown URI or gist, `-32602` for a missing `uri` and `-32603` for a failed read.
- `notify()` raises `ValueError` for a meta key outside letters, digits and underscores (Claude Code silently dropped it).
- `form()` field dicts are limited to the MCP elicitation primitive subset: string `enum` only, `format` one of `email`/`uri`/`date`/`date-time`, no nested keys.
- A gist tool's `structuredContent` is sent only when its text block was not truncated.
- Tools carry a `title`, and the read-only browser tools that touch only repld's own store are marked closed-world.

### Fixed

- A kernel booted after its predecessor was SIGKILLed no longer deletes its own `kernel.flock` in the boot sweep. It kept a lock on a file nothing else could open, so a second kernel could start for the same project beside it. The sweep now skips any project directory whose flock is held, and a boot re-takes the flock if the file was removed under it.
- A `ping` sent as a notification or with a null id is no longer answered with `"id": null`.
- A malformed client line (unparseable JSON, a batch array, an id with no method) gets `-32700`/`-32600` instead of being dropped, and a non-JSON line from the kernel is no longer written to the client's stdout.
- A gist `_tool_*` named `exec`, `get_task`, `cancel`, `repld_restart` or `browser_*` no longer duplicates a built-in in `tools/list` or hijacks its dispatch.
- The agent-facing docs describe dialogs, the file picker and push routing as they have worked since 0.18/0.19: an `open()` tab answers native prompts only while an action is in flight, a dialog your own action opens is answered on a shared tab too, a `take()` owner outranks the action in flight and an `open()`/`watch()` owner does not, and `release()` leaves the tab shared with no owner. The instructions, `repld://docs/browser` and the `browser_dismiss_dialog`/`browser_take`/`browser_release`/`browser_set_files` tool descriptions said an agent tab always answered.
- `repld://docs/browser` corrections: `tab.sse()` returns newest-first, `tab.fetch()` also returns `base64Encoded`, the bearer-token example reads `["request"]["headers"]`, `Action.gate()` lists `on_open=`; new sections cover a `connect(url=)` browser's retirement rules and `TabCrashedError`/`CDPCommandError`.
- `repld help` lists `start`, `tasks`, `rebind` and `--project`; `repld help exec` lists the `download_*`, `tab_crashed`, `tab_closed`, `browser_disconnected`, `browser_reconnected`, `kernel_started` and `kernel_crashed` channel kinds; `repld help gates` names the dashboard as an answering surface and `notify(session=)`'s `None` for a parked target.
- The uv-project dependency hint no longer says to restart the kernel after `uv add`: a newly installed package is importable on the next import. The guide names the Python 3.14 venv floor, `start_new_session=True` for a child the cell will signal, and where gist state that must outlive a reload belongs.

### Removed

- The `gist lint` rule `firstline`. It warned that a wrapped first line was truncated in listings, which no longer happens. A `# gistlint: ignore=firstline` comment is now inert.

- The `migration` help topic (`repld help migration`), which explained the 0.1.x to 0.2 layout change. The upgrading guide on the docs site still covers it.
- The `claude/channel/permission` capability: nothing handled a permission request, so Claude Code could relay approval prompts to a channel nobody was reading.

## [0.21.0] - 2026-11-09

### Added

- The kernel refuses `os.kill`/`os.killpg` aimed at its own process group (`OwnGroupSignal`, a `PermissionError`), in every project with no `repld_init.py` guard.

### Changed

- The bare JSON-RPC methods (gates, tasks, `sessions/rebind`, peer) read an explicit null `params` as `{}`.

### Fixed

- A push owed to a session's stale id is delivered when a pending `repld rebind` re-keys that bridge on register, instead of expiring in the outbox.

## [0.20.0] - 2026-11-08

### Added

- `repld rebind`, a SessionStart hook command that re-keys a pane's repld connection to the session id in the hook payload on `resume` and `clear`. Claude Code puts no session id on the MCP wire, and a resume (`--resume` picker, `--continue`, in-session `/resume`) leaves the bridge on its start-time env id, so `current_session_id()`, `claude_sessions()` and `notify(session=)` named the wrong conversation. Add `{"matcher": "resume|clear", "hooks": [{"type": "command", "command": "repld rebind"}]}` under `hooks.SessionStart`.

### Changed

- The `LookupError` from `ipc.rebind_claude_session(..., old_id=)` when the connections under that `claude` carry other ids now names them, so a `claude --resume` pane filed under a throwaway id shows what it does carry. Claude Code puts no session id on the MCP wire, so the bridge cannot learn a resumed id itself: a SessionStart hook on `resume` must call `rebind_claude_session`.


## [0.19.0] - 2026-11-07

### Added

- Human gates reach the human as an MCP elicitation modal in Claude Code when the client declares `elicitation` (never for a `bg` worker or a peer call). Accept answers the gate; Decline is a no (`confirm()` returns `False`, `ask`/`choose`/`form` raise `GateDeclined`); cancel answers nothing and the pane, pill, `repld gate answer` and dashboard still can. A gate another surface answers, times out or whose kernel dies has its modal withdrawn with `notifications/cancelled`. The `awaiting_human` push is unchanged.
- `ask(prompt, secret=True)` collects a password or token on a localhost dashboard page, gated by a per-gate nonce, instead of through the client: a client declaring URL-mode elicitation is sent the page as a URL request (and told when it is submitted), any other gets the URL in the `awaiting_human` push. The value reaches only the cell; the event log records `***`, and `repld gate answer` and the dashboard `gate_answer` refuse a secret gate.
- `form(prompt, fields)` asks several typed fields in one prompt and returns a dict; it is answerable as one JSON object from `repld gate answer`, the pane or the dashboard when no modal is available.
- `tab.js()` raises `NavigatedError` (a `RuntimeError`) when the page navigates mid-evaluate, instead of the raw CDP text "Cannot find context with specified id". Callers that catch `RuntimeError` still work; a caller that must tell "the page moved" from "the script threw" catches the subclass. The expression was for the old page, so nothing is retried.

- `ipc.list_claude_connections()` lists each connected Claude Code session as `(claude_pid, session_id, kind)`, where `claude_pid` is the `claude` process above the connection's bridge. A supervisor maps a pane's `claude` pid to the id its connection currently carries, so a connection that has not been rebound after `/clear` is visible. `claude_sessions()` is unchanged.

### Changed

- **Python 3.14 or newer is required** (was 3.12). The kernel runs on the project venv's interpreter, so a project venv on an older Python now starts repld unbound with a stderr note naming the floor, as one below 3.12 did before; recreate it with `uv venv --python 3.14 && uv sync`. The shared gist-deps directories for older Pythons (`~/.local/share/repld/deps/py3.12`, `py3.13`) are no longer read and can be deleted by hand; a gist dep present only there is asked for again on its next boot with a terminal. The agent-facing text about a `claude --bg` worker and later pushes now matches what was measured: an idle worker is woken by the inbox push unless it runs with `bypassPermissions` or the host retires the idle job, and a one-shot `claude -p` never sees it.
- On a tab opened with `browser_open` (or `watch`), per-tab pushes while another session's action is in flight go to that session instead of the session that opened the tab; outside an action the opener still gets them. A tab held by `browser_take` is unchanged: its owner always wins. This is what stops a `[controls]` push, a dialog or a console error reaching the opener when a second session is the one driving.

### Fixed

- `ask(secret=True)` is no longer asked in the pane: the pane announces the gate and never reads its answer, so a token is not typed into scrollback. With no dashboard listening it raises `RuntimeError` instead of blocking on a dead link, and a non-ASCII nonce on the secret page is a 404, not a 500.
- `kernel.cache` is also written before `repld_init.py` runs, so a slow or failed bootstrap no longer leaves a cold bridge with no cache. The linked-gist overlay is swapped whole and the importer walks iterate a snapshot, so the listing watcher cannot fail an import mid-reload.
- `form()` enforces `minimum`, `maximum`, `minLength`, `maxLength` and `enum` on every surface (CLI, dashboard, pane), not only in the Claude Code modal; `format` still shapes the modal only. A non-string `enum` no longer raises `TypeError`. A pinned tab's pill is no longer left with its buttons, nor a stray task warning, when its renderer is busy as the gate ends; `NavigatedError` now reads "navigated or closed".
- `ipc.rebind_claude_session(new, pid, old_id=)` no longer arms a pending rebind when a connection already sits under that `claude` but carries another id. A repeat rebind (the id already moved) now refuses with a `LookupError` and leaves nothing behind, where it used to re-key a nested `claude -p` bridge connecting under the same pane within 300 s. A caller treats `LookupError` naming "own claude" as queued, and the one naming the id as already done; there is no retry.
- Editing a gist reloads the gists that did `from` it, transitively: `from b import f` in `a.py` no longer keeps the old `f` after `b.py` changes, and importing `a` alone is enough to see it.
- Gist reload follows the file, not only a newer mtime: a restored older file, a `mv`-replaced one, a deleted gist and a local gist shadowing an already-imported global one all take effect on the next import, and one change reloads once even when a cell and `tools/list` import it together. A gist that failed to import, was fixed and broke again now warns again. A peer call reaches the edited version of a gist a cell had imported.
- `kernel.cache` is rewritten when the tool or resource list changes, and written after `repld_init.py` has run, so a cold-started bridge no longer advertises the boot-time list (missing a bootstrap-created `browser` and every gist tool added since). The listing watcher retries a failed baseline instead of swallowing the first change, and `repld gist add`/`rm` reach a running kernel within seconds instead of needing a restart.
- A gist with `_tool_*` functions is imported on the kernel loop to build its tool schema, so module-level `asyncio.create_task`, `defer()` and `every()` no longer make its tools vanish from `tools/list` and `kernel.cache`. `tools/list` serves a scan refreshed when the import-free listing fingerprint changes. A `tools/call` imports a changed gist on the loop too, so a tool edited after it was listed still loads.
- A pinned tab's pill no longer keeps its Yes/No buttons after the gate is answered anywhere else (the elicitation modal, `repld gate answer`, the pane, the dashboard) or times out. The gate is withdrawn from the pill, and a gate queued behind it takes its place.
- The `[filechooser]` push for a picker repld did not intercept said "on a shared tab" even on an idle `browser_open` tab, whose mode is `agent`. It now reads "not intercepted", and its meta key `shared: true` is `intercepted: false`.


## [0.18.0] - 2026-11-05

### Added

- Captcha detection, never solving: every observation and `browser_tree` ends with a `captcha:` line per widget (reCAPTCHA v2/v3, hCaptcha, Turnstile, Arkose) with its state (`unsolved`, `challenge` open, `solved`, `invisible` for a scored v3), read from the page's own document by vendor fingerprint. `tab.captchas()` is the one-shot read, `tab.wait_captcha(timeout=)` polls until a human has solved it, and a `[captcha] <vendor> solved` push goes to the tab's live claim when the token lands.
- `tab.js(timeout=)` bounds the wait for the page. A page-served command (`Runtime.*`, `Input.*`, `Page.navigate`, a screenshot, a DOM read) that times out while the browser process still answers raises `RendererBusyError`, a `TimeoutError` that names the page's main thread as the cause rather than the connection, with the tab id.

### Changed

- `ipc.rebind_claude_session` no longer walks past the hook's own `claude` process: a `/clear` in a pane whose bridge had not reattached raised `LookupError` instead of taking another pane's connection through a shared tmux ancestor.
- A `/clear` whose pane bridge had not reattached is no longer lost: the refused rebind is kept for 5 minutes, and the bridge that registers under that `claude` takes the new id (and stamps it on later kernel restarts) instead of its predecessor's. A new connection taking an id a live connection holds writes a warning to the kernel's stderr.
- A session that starts with no kernel (after a reboot, which empties the tmpfs holding `kernel.cache`) now lists the full tool set instead of the bare core. Each kernel also writes its discovery cache under `$XDG_STATE_HOME/repld/projects/`, and a project that never ran a kernel falls back to `$XDG_STATE_HOME/repld/last.cache` (core and browser tools, no gist tools). Reading `repld://docs/browser` with no kernel now spawns one, the bridge pushes `kernel_started` once a lazy spawn lands, and the cold-start instructions say any `exec` call starts the kernel.
- The bridge no longer resolves the package version at import: `importlib.metadata` was half its import time (~24 ms of ~50 ms), on every Claude Code session's MCP startup, for a value only the discovery paths read. `repld.__version__` is resolved on first read.
- Browser event pushes (`dialog`, `filechooser`, `download_*`, `auth`, `console_error`, `controls`, `tab_crashed`, `tab_closed`) go to the tab's owner, else the agent action in flight, else the cell or `defer()` task that last acted on it (an input, navigation or screenshot; a read such as `js()` or `tree()` claims nothing) while that task runs, else the last action's grace tail (`REPLD_BROWSER_ACTION_GRACE_S`, default 1.5 s). A tab nobody claims pushes nobody; no per-tab push broadcasts any more (only `browser_disconnected`/`browser_reconnected` do). An action's own dialog or intercepted file chooser is reported in its receipt, not pushed as well; a raw `tab.click()` from a cell with a pre-armed dialog therefore leaves its record in the receipt's dialog log only.
- An `open()` tab answers dialogs and intercepts the file picker only while an agent action is in flight; between actions a human on it gets native dialogs and the native picker. `browser_take` (`tab.take()`) keeps the old always-on behaviour. A dialog an agent's own click opens is the agent's on a shared tab too (rejected by policy, reported in the receipt), rather than left to the human.

### Fixed

- A `take()` from a ticker or a peer call no longer leaves the tab owned by whichever session held it before (or by nobody, which dropped every push for it): the owner is set from the caller, and `None` when there is none.
- Overlapping browser actions from different sessions that finish out of order no longer lose the later one's routing or leave the file-picker intercept on.
- Releasing a tab whose owner disconnected also clears a file chooser Chrome had already intercepted, and a destroyed tab stops its pin heartbeat and captcha watcher at once. HTTP auth challenges are kept in a bounded log.
- A dropped connection to a `url=` browser no longer strands the other callers in flight: they get the recoverable error and retry after the reconnect, instead of waiting out a 30 s timeout. A socket that dies mid-reattach no longer leaves a duplicate Chrome session feeding the tab's event store twice.
- A CDP error whose text mentions a connection no longer triggers a reconnect, and a page-controlled error message can no longer be read as a lease scope refusal.
- Tabs matched by a shared `watch` pattern route to a live watcher when the most recent one has disconnected.
- `type()` sends a character's key events together instead of one awaited pair at a time, so a long string no longer holds the input lock for seconds over a slow link; the screenshot seed's image work runs off the shared loop.
- A project whose `.venv` runs a Python below repld's floor no longer kills the bridge at startup: the rebind used to exec into `uv run`, which refuses to resolve repld for that interpreter, with nothing left to fall back to, so Claude Code's MCP server failed to start in that project. The kernel now runs unbound there with a note naming the floor; exec, browser and gists work, and only the project's own packages are missing until the venv is recreated.
- The `element.click()` fallback an occluded click takes runs under a CDP user gesture, so a `window.open` in the handler opens instead of being popup-blocked as an untrusted click's is. The receipt still names the path.
- A warm `tab.click(selector)` is six awaited round trips instead of eight: the front probe and the child-frame tree ride the same hop as the top frame's resolve. Every input method and `screenshot()` collects the probe before the first command a hidden tab would drop or throttle.
- A human's dialog, file picker, download or tab close on a tab an agent once read, or on a tab no agent attached, no longer wakes that agent or every agent.
- `pin_lost` and the drag occlusion warning follow the same rule: targeted at the tab's claim, dropped with none, never broadcast.
- A `tab.take()` during another session's action on an `open()` tab keeps the picker intercept it asked for; the span's exit no longer switches it off.
- Two sessions' actions overlapping on one tab (`navigate` takes no front lock) no longer route the outer span's events to whichever entered last.
- A `@every` ticker registered from a gist tool call no longer claims its browser actions for that call's session.
- A long-running `defer()` loop that only reads a tab (`js()`, `tree()`, `network()`) no longer claims it: the human's dialogs, downloads and tab close on that tab stop reaching that session. Acting on the tab (an input, navigation or screenshot) claims it for the task's lifetime as before.
- A tool call acting on a tab that another session's running cell acted on earlier gets its own download and console pushes; they were routed to the cell's session.
- A dialog that opens in the 1.5 s grace tail after an agent action on a shared tab (a page timer, not the agent's click) is left to the human and reported as waiting, instead of auto-rejected in silence.
- A tab held by `browser_take` is released when the session that took it disconnects: it stopped routing pushes already, but kept answering the human's dialogs and suppressing their file picker.
- An HTTP Basic/Digest challenge on a `get()`/`open()` tab with no agent claim (no action in flight, not taken) is returned to Chrome's own credentials prompt instead of cancelled: a human's login on such a tab was a silent 401. Inside an agent action or on a taken tab it is still cancelled and reported, and `tab.expect_auth` still answers the next one wherever it lands.

## [0.17.3] - 2026-10-23

### Fixed

- A function that returns `no_display(x)` gives its caller something that prints, formats and compares as `x`: the wrapper delegates `str()`, `repr()`, `==` and `hash()` to the value. It was unwrapped only by the cell display and `defer()`, so a caller of such a function (a gist's `psql()`) got a bare `<_NoDisplay object>` back.


## [0.17.2] - 2026-10-22

### Added

- `browser.open(url, new_window=True)` opens the tab in a window of its own. A background tab is `hidden`, and Chrome reclaims an idle video decoder there ("Codec reclaimed due to inactivity"), freezing a video or remote-screen canvas; a window of its own stays visible behind other windows (on Linux, until it is minimized).
- `tab.auto_front = False` stops input actions and `screenshot()` from raising that tab's window when Chrome reports it hidden, for a tab whose window belongs to someone else (a lent tab). Kept on the tab's session.

### Fixed

- A page `fetch()` of an endless body other than SSE (`application/octet-stream`, `multipart/x-mixed-replace`, `application/x-ndjson` or `application/jsonl` with no `Content-Length`) no longer stalls on a `get()`/`open()` tab with body capture on: capture skips it at header time, as it already did `text/event-stream`, and settle stops counting it as in flight once its headers land. The capped `Fetch.getResponseBody` wait never covered this, since a timed-out read left the response paused. The skipped body is still one `tab.body()` away once the stream ends.


## [0.17.1] - 2026-10-20

### Changed

- `get_task` and `repld tasks wait` name the kernel they asked when a task id is unknown (`unknown task_id: X (kernel: /path; ...)`): an id is known only to the kernel it ran on, and `repld tasks wait` picks its kernel from the cwd, so a wait from another project's directory reads as unknown.

### Fixed

- A task's completion push is owed to the asking session's `claude_session_id` for the result's lifetime (an hour), not to the connection that asked: when that connection is gone (a `claude --bg` host that exited after its turn, a bridge that restarted), the push waits and goes, once, to the next connection registering the same id, or straight to one already connected under it. `get_task`'s `push_state` gains `queued` for the wait; `failed` now means a write error on a live connection, no session id to owe it to, or expiry. A held (parked) push whose connection closes moves to the same queue instead of vanishing with `push_state` stuck at `held`. `notify(session=...)` is unchanged: still `False` when the session isn't connected.


## [0.17.0] - 2026-10-18

### Added

- `browser.open()` (and `acquire()`, `browser_open`) with only lend leases connected asks a lease's owner to open the tab: it POSTs the broker's `/leases/<id>/open`, connects the new lease and returns its tab. A browser that can create a tab itself is still used first; an owner that cannot open tabs reads as before.


## [0.16.0] - 2026-10-18

### Added

- A gist `_tool_*` handler can return `repld.Image(data, mime_type)`, or a list mixing it with str/dict items, and the caller sees the image in the tool result itself: one MCP content block per item (`image` blocks are never spilled). A plain list still returns as one JSON text block.
- A gist tool parameter typed `Literal[...]` (also inside `Annotated` or `| None`) is advertised with its values as a JSON Schema `enum`, where it used to be a bare `string` and an unmapped-type warning.
- A gist tool parameter typed `list[T]` is advertised with `items` (T's own schema, `Literal` and nested lists included), where it used to be a bare `array`.
- `@repld.tool(title=, read_only=, destructive=, idempotent=, open_world=)` on a `_tool_*` handler sends a display title and the MCP tool annotations. Claude Code shows the title and runs a `read_only` tool in parallel with other calls.

### Fixed

- A failed import in the kernel no longer rescans every `sys.path` directory each time. The gist import hook invalidated Python's import caches and retried on every `ModuleNotFoundError`, so a library's guarded import on a hot path paid for it on every call: DuckDB tries `import pandas` on each query, which made every stored browser event cost ~4 ms of the kernel loop instead of ~0.5 ms, and a page with a busy WebSocket (TeamViewer's web client) stalled the loop for seconds. A failed top-level name is now remembered with each `sys.path` directory's mtime and the project venv, and retried only after one of them changes, so a package installed mid-session is still picked up.
- `browser.open()` (and `acquire()`, `browser_open`) skips a connected browser that has no `Target.createTarget`, such as a lend lease, and opens in the next one. With a lease connected first it used to fail every time, even with a port-connected Chrome in the pool. A CDP error now raises `CDPCommandError`, a `RuntimeError` that keeps the JSON-RPC `code`.


## [0.15.0] - 2026-10-17

### Changed

- `tools/call` refuses an argument the tool's `inputSchema` does not declare, for `exec`, `get_task`, `cancel`, the browser tools and the bridge's `repld_restart`, instead of dropping it: an invented `get_task(wait=45)` used to return at once and read as a stuck task. The refusal is an `isError` result naming the extra argument and what the tool takes, and the call does not run. Gist tools already refused an unknown keyword through their own signature.


## [0.14.0] - 2026-10-17

### Added

- `browser.connect(url=, headers=)` attaches to a browser that has no local port: an `http(s)://` base (resolved through `/json/version`, dialled at the address reached, not the one Chrome advertises) or a browser-level `ws(s)://` URL as a hosted provider hands it out. Such a browser gets a registry key from 65536 up (the `N` in `N:abc123` target IDs), stable per URL; it is never written to the restore hint, and errors name the URL without its query or userinfo.

- `tab.click()` and the `browser_click` tool take an `'x,y'` (or `(x, y)`) viewport point for targets with no DOM to resolve, such as a canvas or a remote-screen viewer; `click_count=2` is two counted presses so a double click fires `dblclick`. New `tab.wheel(x, y, dy=, dx=)` dispatches a real wheel event at a point. Together with `hover`/`drag` (already point-aware), `key`/`keys` and `screenshot`, this is the minimal computer-use surface.

- `tab.screencast(handler)` streams a tab's repaints (`Page.startScreencast`) to a sync or async handler as `Frame(data, meta)`: one stream per tab, frames acked after the handler returns so a slow handler lowers the frame rate, never written to the event store, and replayed after a Chrome reconnect. The primitive for a live-view gist; repld ships no viewer.

- `tab.plan_click(selector, button=, click_count=)` resolves and hit-tests a click like `tab.click()` but presses nothing, and returns an `Action` (`kind`, `description`, `point`, `warning`) whose `await action.run()` dispatches at the planned point without resolving again. `click()` is `plan_click` plus `run` under one front lock, so its behavior is unchanged. The seam for a viewer or a gate that holds an action until a human accepts it.

- The dashboard answers human gates: `gates` lists the pending ones and `gate_answer` resolves one (`POST /api`, Bearer-only, never an MCP tool), with a strip above the tabs that shows each gate's Accept/Decline, option buttons or text box. Answers are coerced by the same `gates.answer_gate` that `repld gate answer` now uses.

- `Action.gate()` on a `tab.plan_click(...)` plan holds the click behind a `confirm` gate and runs it on yes; a no raises `ActionDeclined` with nothing dispatched. `gate(on_open=)` (and `confirm(on_open=)`) hands the caller the gate's id once it is answerable, so a viewer shows an action against exactly that gate.

### Changed

- On a `connect(url=)` browser, the `download_started`/`download_done` push carries the file's location as `remote_path` (no `path`) and says it is on the browser's host: the file is not readable locally.

### Fixed

- A `connect(url=)` browser is no longer retired by one transient failure. A 503 while a provider is between owners used to retire it on the second failed call, drop every tab's event history on the first, and push `browser_disconnected ... ended its session`, none of which was true. It is now retired at once on a 4410 close or an upgrade refused 401/403/404/410, saying so in the push, or after `REPLD_URL_UNREACHABLE_S` (default 300) of failed redials; short of that, tabs are kept and reattached, same objects and history, when the provider returns.

- `tab.screenshot()` works on a scoped lease that forbids `Runtime`: when the lease refuses `_ensure_front`'s visibility probe as outside its scope, fronting is skipped instead of failing the call. Other probe errors still propagate.

- The dashboard page's script no longer fails to parse: a `join('\n')` in the non-raw page string became a newline inside a JS string literal, which stopped every handler on the page from running. A phase 14 `node --check` guards it.

- A local Chrome connection no longer sends WebSocket keepalive pings: a loopback socket cannot go half-open, and a ping timeout while Chrome was starved (a large WASM page loading) dropped the socket and reconnected every attached tab. A `connect(url=)` endpoint keeps its ping.
- A CDP call that fails because the socket just died, while another caller is already reconnecting, waits for that reconnect and retries once; it used to raise the raw `WS recv loop ended` error straight to its caller.

- `tab.click()` on an element sends the scroll with the quads read, and `mousePressed` with `mouseReleased`, back to back: two fewer sequential round trips per click (11 to 9 on a warm tab), which is about 200 ms at 100 ms RTT.

- Selector actions (`click`, `hover`, `drag`, `type_text`, `select`, `tap`) read the "N matches, 1 visible" note inside the actionability call instead of a call of their own: one fewer round trip.

- A hosted browser whose provider ended the session (WebSocket close 4410), or whose reconnect fails on a `url=` browser, is dropped from the pool with one `browser_disconnected` push naming its key and redacted URL; it used to stay as a dead entry forever.
- A CDP call failed by a dying socket after its caller had timed out no longer surfaces as a taskless `bg_task_error`.

- A graceful stop (`SIGTERM`) no longer drops the reply of a request the shutdown drain just unblocked: `ipc.Server.stop` waits up to a second for in-flight handlers to write before the goodbye and close, so a peer call cancelled by the drain reaches its caller as `call_error`, not a clean `disconnected`.

- `browser.connect(port)` follows `/json/version`'s `webSocketDebuggerUrl` only when it names a port; a Chrome behind a proxy that rewrites `Host` (Steel's browser server) advertises `ws://127.0.0.1/...` and was dialled on port 80. The port it connected to is used instead.


## [0.13.1] - 2026-10-15

### Changed

- `browser_reconnected` is pushed only when a tab could not be re-attached (`N of M tab(s) restored, K lost`). A full restore stays silent and is still logged.

### Fixed

- A kernel started by a project-bound bridge, `repld start` or `repld restart` no longer runs on an interpreter that uv has deleted. It was inheriting the spawner's `uv run` overlay as `sys.executable`, which vanished when the spawner exited; the kernel now gets a `uv run` of its own, so `sys.executable`, `start=True` peers and the lockfile's `executable` stay valid.

- Mid-session gist dependency installs no longer fail with `No interpreter found at path` in a project-bound kernel: `uv pip install --python` (and the printed manual command) uses the base interpreter, not the `uv run` overlay's `sys.executable`, which uv can delete.


## [0.13.0] - 2026-10-12

### Added

- **Peers: kernel-to-kernel calls.** `peers.get("voice-api")` (a directory name or a path) returns a handle whose `await peer.call("gist.fn", *args, **kwargs)` runs any dotted name in that project's own kernel, with its own venv, deps and warm state, and returns the JSON value. Each call opens a connection of its own, so `asyncio.gather` runs calls concurrently and cancelling the awaiting task cancels the target on the other side. Every error says whether the target ran: `PeerRefused` and `PeerUnavailable` never did, `PeerCallError` ran and raised, `PeerDisconnected` is unknown and is never retried. `peers.get(path, start=True)` starts a stopped peer under a cleaned environment; without it a stopped peer is a `PeerUnavailable` naming `repld --project DIR start`. `peer.info()` and `peer.inspect()` describe a peer without calling it. Read `repld://docs/peers` (or `repld help peers`). `phase_19_peers` runs two to five real kernels.
- **Caller identity on every peer call.** The callee records the calling kernel, the Claude Code session that started the chain, the calling task and the full chain of kernels (a nested call keeps the originating session). It shows in `repld log` as `# peer call from <project> (pid N verified, ...)`, in `repld tasks` as `from=peer:<project>/<session>`, in `get_task` as the new `caller` field, and inside the called function as `repld.peer_caller()`. Only the kernel pid is verified (against the connecting process); the rest is a claim for attribution, not authorization. A call that would re-enter a kernel already in its chain, or run eight kernels deep, is refused.
- `repld gist stub <peer> <gist>[.fn,...]` writes a local gist of typed `async def` shims that forward to a peer, keeping parameter kinds, annotations and literal defaults (a non-literal default is left to the peer). `repld gist stub --check` names the stubs that have drifted from their peer and exits 1 if any has; a peer that is not running reads `unchecked`, not `ok`. `--force` regenerates a stub and never overwrites a hand-written gist, and `repld gist list` marks stubs.
- The `peer/list`, `peer/inspect` and `peer/call` JSON-RPC methods on the kernel socket. Like `gates/*` and `tasks/*` they are not MCP tools, so no client is told they exist.

### Changed

- A peer-call connection is never a Claude session: `claude_sessions()` does not list it, broadcasts skip it, and work it started reads as ambient. A `defer()` started inside a peer call reports to the callee's own sessions and keeps the caller.
- The kernel's IPC listen backlog is 64 (was 8), since a `gather` of peer calls opens one connection per call.
- `repld --help` lists `stub` among the `repld gist` verbs.

### Fixed

- A popup that opens at an empty URL and then navigates to a `browser_watch` pattern is now owned by that pattern's watcher, not its opener's owner, so its console errors and other pushes reach the session that asked to watch it. `phase_6_auto_attach_owner` is the live test.
- A crashed out-of-process iframe no longer fails `browser_tree` and observed mutations on its healthy parent page with the frame's `TabCrashedError`; the frame is composed as a `(tab ... has crashed; ...)` line under its `iframe` marker instead. The crash hint for an iframe target now reads `browser_navigate(target, url, force=true)`, since `browser_navigate` refuses an iframe target without `force`.


## [0.12.0] - 2026-10-11

### Added

- Browser tabs are `agent` or `shared`, shown in `browser_tabs`, the dashboard and `tab.mode`. `browser_take` / `browser_release` (`tab.take()` / `tab.release()`) switch it. A shared tab's JS dialogs and file picker stay native for the human: repld pushes `[dialog:...] waiting for the human`, then who answered, and a renderer-bound call blocked behind the dialog fails fast instead of waiting out the watchdog. `browser_dismiss_dialog` / `tab.dismiss_dialog()` answers a dialog that is open now.
- Tab crash, a tab closed from outside repld, and a Chrome reconnect now push `tab_crashed`, `tab_closed` and `browser_reconnected`. The first two go to the tab's owning session (a crash broadcasts if none is live; a close with no owner is silent, as is one repld made itself); the reconnect broadcasts.
- A tab whose renderer crashed now fails every call except browser-process ones (`Target.`, `Browser.`, `Fetch.`, `Inspector.`) at once with `TabCrashedError` (naming `browser_navigate`), and `browser_tree` and a mutation that crashes the page name the crash instead of returning an empty tree or a generic error instead of riding out the 30 s CDP timeout; `Page.navigate` / `Page.reload` revive it. Calls already in flight when the renderer dies fail the same way, and `browser_navigate` on a crashed tab skips its pre-mutation page reads instead of waiting out their timeouts.
- `download_done` / `download_canceled` pushes now go to the tab's owning session like `download_started`, including for a download begun inside an iframe. They used to broadcast to every session, because `Browser.downloadProgress` carries no frame id.

### Changed

- **Behavior change:** only `browser.open()` tabs start `agent`. `browser.get()`, `watch()` and any browser tool aimed at an existing page attach `shared`, so a page you opened yourself no longer loses its file picker or has its dialogs answered for you. `tab.take()` restores the old behavior. `expect_file_chooser` no longer flips a tab to `agent`; on a shared tab it intercepts that one chooser.
- Dialog, file-chooser and auth pushes go to the session that last drove the tab (broadcast only if it is gone) instead of waking every session, and an auto-accepted `alert`/`beforeunload` no longer pushes at all.
- Browser pushes now prefer a tab's owner over its last caller. A session claims a tab by opening or taking it, or by `watch()`; a tab auto-attached later inherits the owner of the matching watch pattern or of the tab that opened it, and `release()` clears it. With no live owner the push falls back to the last caller.

### Fixed

- `tab.set_files()` on a `hidden` tab (screen off, Chrome backgrounded) no longer dies after 30 s on its readability probe. The probe is bounded to 5 s and `set_files` returns with a "readability not verified" note; the files are still set.

## [0.11.6] - 2026-10-02

### Changed

- Native file pickers are suppressed only on `get()`/`open()` tabs and after `expect_file_chooser()`. `watch()` tabs keep the human's picker and push a `[filechooser] ... shared tab` notice via `Page.enable {enableFileChooserOpenedEvent}`. A picker-API chooser (`showOpenFilePicker`, no input node) is reported human-only instead of left pending. `tab.set_files()` now reads a byte of each file back and raises when the page cannot read it (e.g. an Android path Chrome's uid cannot open) instead of reporting success.

- Browser downloads are no longer redirected to a per-project directory. Repld sets `Browser.setDownloadBehavior` to `default` with events enabled, so a human's Save-As and download folder keep working on attached tabs (the old `allow` setting redirected every tab in the profile). Agents get `download_started` / `download_done` / `download_canceled` channel pushes instead; the saved path is in the push meta when Chrome reports it. `paths.downloads_dir()` is removed.

- The kernel now sends `notifications/tools/list_changed` and `notifications/resources/list_changed` when a gist gains, loses or edits a `_tool_*` or its docstring, or when `browser` appears in `__main__` (polled every 2 s). Both were advertised with `listChanged` but only fired on kernel respawn.
- Gist-tool and `browser_*` tool failures (including bad arguments) now return an `isError` result with the message instead of a JSON-RPC `-32000` error, so the model sees them and can retry (MCP tools spec, SEP-1303). Unknown tool names stay `-32602`.


## [0.11.5] - 2026-10-01

### Added

- `get_task` (and the dashboard's task rows) carry `push_state`, spelling out what `push_delivered`'s `null` hides: `none` (no push owed: answered inline, still running, ambient), `broadcast`, `held` (parked, not yet on the wire), then `written` or `failed` once known. `push_delivered` is unchanged. A consumer deciding "is a push on the way for this task" reads `held`, not `null`.

- Channel pushes for a `claude --bg` session now go to its inbox socket. A `--bg` worker drops `notifications/claude/channel` (measured by `claude_code_research` on Claude Code 2.1.284: 0 of 3, while an interactive session got 3 of 3) but accepts a line on `cc-socks/<pid>.sock`. The bridge stamps `CLAUDE_CODE_MESSAGING_SOCKET` onto `initialize`; the kernel keeps it for `bg`-kind sessions only and refuses any path that is not `.../cc-socks/*.sock`. The text arrives framed as a peer's message, never the user's, with no meta attributes, so `kind` and `task_id` lead the text and `roster` is left out. A failed inbox write reads as `False` (`notify(session=)`, `push_delivered`) like a session that is gone, and does not close the connection. `ipc.Session.post_channel` now returns a `Post` enum (`WRITTEN`/`HELD`/`FAILED`) instead of a bool; `post_to`'s `True`/`None`/`False` contract is unchanged.


## [0.11.4] - 2026-09-30

### Changed

- `ipc.rebind_claude_session` no longer raises "ambiguous" when a pane and a nested Claude Code process it launched (a `claude -p` skill run, a background agent) both have a repld connection: among the connections sharing the hook's nearest ancestor it takes the one closest to that ancestor, which is the pane's own bridge. Only two connections equally close still raise. This covers a human-typed `/clear`, where the hook has no `old_id=`.
- The `kernel_crashed` push now carries a `reason` (meta and message text) read from the kernel's systemd unit journal, for example `systemd result oom-kill, main process KILL`, and omits it off systemd or when the journal has nothing.
- The systemd unit a kernel is spawned into now sets `OOMPolicy=continue`. With the default `stop`, the OOM killer taking one child process (for example a check suite's eslint) stopped the whole service and every task and connection with it; now that child is a failed subprocess and the kernel survives. `REPLD_MEMORY_HIGH` and `REPLD_OOM_SCORE_ADJUST` stay opt-in.


## [0.11.3] - 2026-09-30

### Added

- A bridge whose kernel died (clean stop or crash) now re-attaches on its own to the replacement kernel for up to 30 s, never spawning one, and replays its handshake. Before, it reattached only at its session's next tool call, so in the gap the connection was absent from the new kernel: `rebind_claude_session` raised `LookupError` after a `/clear`, `park_pushes` returned False, and targeted pushes found no session.


## [0.11.2] - 2026-09-30

### Added

- A bridge now tells its own Claude Code session when the kernel dies. On socket EOF with no preceding goodbye frame it pushes one `kind=kernel_crashed` channel message (naming the pid and what is lost), so an idle session learns at once instead of at its next tool call, with no ticker and no race against a restart. The kernel sends the goodbye (`notifications/repld/goodbye`, consumed by the bridge, never relayed) as the last frame of a clean stop, so `repld stop`/`restart` stay quiet. The bridge still respawns lazily.


## [0.11.1] - 2026-09-30

### Added

- `ipc.rebind_claude_session(new_id, pid, old_id=None)`: `old_id` names the connection being replaced, so a pid whose nearest shared ancestor also carries a background subagent's own repld connection no longer raises "ambiguous" after `/clear`. The connection must still share `pid`'s process tree.


## [0.11.0] - 2026-09-29

### Changed

- `ipc.rebind_claude_session` returns `Rebind(old_id, flushed)` instead of the bare replaced id. `flushed` is how many parked pushes the rebind delivered to the successor (0 if nothing was parked, or the park timeout already delivered them), so a handoff hook no longer reads `Session.parked_queue` and races a push landing before the rebind. Callers using the return as a string must read `.old_id`.
- `notify(session=<id>)` returns `None` for a target held by `ipc.park_pushes` instead of `False`, matching `push_channel`; `False` now means only "not connected".


## [0.10.13] - 2026-09-29

### Added

- `ipc.unpark_pushes(session_id)` releases a `park_pushes` hold directly, for a handoff that gets called off — the same conversation continues and shouldn't have to wait out the park's own timeout to get its held pushes.

### Changed

- `ipc.park_pushes`' default `timeout_s` is now 300, up from 120 — a live handoff-supervisor run measured actual `/clear` gaps of 197s and 228s under a *supervised* (non-human) clear, and 120 would have force-delivered both before the rebind arrived.
- `push_delivered` (and `push_channel`'s own return value, for a targeted push) reads null while the target connection is parked, rather than true — a caller previously had no way to tell "held" from "on the wire." It flips to true/false once the park actually releases (rebind, `unpark_pushes`, or the timeout). `notify(session=...)`'s boolean return still can't carry the distinction and reports a parked target as `False`.


## [0.10.12] - 2026-09-29

### Added

- `ipc.park_pushes(session_id, timeout_s=120)` holds channel pushes bound for a connection instead of writing them — for the gap between a session's own handoff recap and the `/clear` that rebinds it, where a push landing early would wake the conversation that already decided to leave. `ipc.rebind_claude_session` releases the park and flushes in order; an unrebound park still force-delivers once its own timeout elapses. Requested by a `claude_code_research` session's handoff-supervisor flow.


## [0.10.11] - 2026-09-29

### Fixed

- `browser.get()` could miss a tab right after `tab.navigate()`/`reload()`: the fast path matched already-attached sessions against a cached `target_info.url` that only updated on the async `Target.targetInfoChanged` broadcast, which can lag a navigate by a couple hundred ms. `navigate()`/`reload()` now refresh it with a synchronous `Target.getTargetInfo` call instead of waiting on that event. Reproduced live twice (2026-08-10).


## [0.10.10] - 2026-09-29

### Fixed

- The `loop_blocked` watchdog push no longer tells you to wrap a starved loop thread in `asyncio.to_thread()`. Two stack signatures mean the OS never scheduled the loop, not that a callback held it: the whole sampled stack is `selectors.*.select` (the loop was idling, nothing running), or a frame is `subprocess.py`'s `_execute_child` (the fork/exec inside an already-async `create_subprocess_exec`, unavoidably on the loop). A third case has no distinct frame at all — a normally-microsecond call (a DuckDB insert on the loop by design) made genuinely slow by the machine thrashing — so the classification also weighs load past core count or swap past 80% full, not just stack shape. All three now read "loop thread descheduled by the OS" with a load/RAM/swap line, not advice to rewrite code that's already async. Flagged live by another session against a wedged kernel under swap pressure.


## [0.10.9] - 2026-09-26

### Fixed

- A tab's console errors and exceptions now go to the session that drove it, not to every session on the kernel. The tab recorded who drove it only for tools that take a `target` and for `tab.invoke()`. A tab opened with `browser_open`, or opened and driven from exec cells (`browser.open`/`get`, `tab.js`, `navigate`, `click`), recorded no session, so its errors went to everyone. Now every CDP command from a cell or `defer()` task records its session, and so does `browser_open`.


## [0.10.8] - 2026-09-25

### Added

- `repld help exec` says where a cell runs: with a top-level `await` on the shared loop, where sync I/O stalls every session; without one in a worker thread, where it stalls nothing.
- `repld help gists` and the gists guide say where state that must outlive a gist reload belongs: `__main__.__dict__.setdefault(...)`. A reload runs the edited file as a fresh module, so module-level state, `globals().get(...)` included, starts empty.

### Changed

- `loop_blocked` leads its stack with a `blocked at:` line, the innermost frame outside the stdlib, installed packages and gist deps. When the loop is blocked inside a library call (`pathlib`, `subprocess`), that names the caller instead of the library.


## [0.10.7] - 2026-09-25

### Fixed

- `tab.http_client()`'s missing-`httpx` error suggested `uv tool install repld-tool[http]`, which reinstalls the tool with only that extra and drops `browser`. It now suggests `repld-tool[browser,http]`, and the README and site install lines say the same. The production guide (`repld://docs/production`) now adds `repld-tool[browser,http]` for the same reason.


## [0.10.6] - 2026-09-25

### Added

- `repld help`'s channel-kind list includes `browser_warning`, sent when a drag endpoint is occluded.
- `loop_unblocked` channel push closing every `loop_blocked`, with how long the loop was held (`blocked_s`).

### Changed

- `loop_blocked` now names the task actually holding the loop and the top of its stack, instead of listing every in-flight task. It goes to the session that started that task, and broadcasts when there is none. A block that outlasts the kill threshold is reported once, not again every few seconds.
- The watchdog's kill (`REPLD_LOOP_KILL_THRESHOLD`) now cancels only the task holding the loop. It used to cancel the oldest running task, usually one that did nothing wrong. It still never cancels a `repld-` internal task, and does nothing when the loop is held by a plain callback.

### Fixed

- `repld --socket S stop` (any subcommand after a kernel flag) now says the subcommand goes first and prints the corrected command. Previously it printed the kernel's own usage.
- `REPLD_LOOP_KILL_THRESHOLD=0` (or any non-positive or non-finite value) now disables the kill. Previously `inf` crashed the watchdog thread silently, and a value at or below `REPLD_LOOP_BLOCK_THRESHOLD` cancelled a task the moment the warning fired.


## [0.10.5] - 2026-09-25

### Fixed

- `--ephemeral` kernels no longer outlive a bridge that dies without cleaning up (SIGKILL, a timeout, the OOM killer). The bridge passes its pid as `REPLD_OWNER_PID`. The kernel watches that pid (checking the process start time, so a reused pid can't fool it), shuts down when the bridge is gone, and removes its own ephemeral directory. Previously only a clean bridge exit stopped it, and orphans piled up.


## [0.10.4] - 2026-09-24

### Added

- `repld start` starts a headless kernel for the project if none is running, and does nothing otherwise. It's for hooks that run before a bridge could start one lazily (e.g. `SessionStart`), where `repld exec` refuses on a cold project. Using it gives up lazy start for that project, since every session then boots a kernel.


## [0.10.3] - 2026-09-24

### Fixed

- `repld --project DIR restart` refused itself with "--project/--project-git and --socket are mutually exclusive": restart passed its own `--socket` to the stop step.
- Read-only commands (`status`, `exec`, `log`, …) no longer create `$XDG_RUNTIME_DIR/repld/projects/<slug>/` for a project with no kernel. The directory is now created only when a kernel claims the project.


## [0.10.2] - 2026-09-24

### Added

- `repld --project DIR <subcommand>` and `repld --project-git <subcommand>` (env: `REPLD_PROJECT`, `REPLD_PROJECT_GIT=1`) act on another directory's kernel as if run from there, and spawn it from there. `--project-git` resolves the repo's main checkout, so `claude --worktree` sessions registered with `repld --project-git bridge` share its kernel instead of each getting their own. Global options, placed before the subcommand; refused alongside `--socket`, outside a git repo, or in a bare repo.

### Changed

- Console errors and uncaught exceptions from a watched tab now push to the session that last drove that tab (a tool call or exec cell), not to every session. If that session was never set or has disconnected, they fall back to a broadcast, as controls observations already did.


## [0.10.1] - 2026-09-23

### Added

- `ipc.rebind_claude_session(new_id, pid)` re-keys a live MCP connection to a new Claude Code session id. `/clear` starts a new conversation but keeps the bridge process, and the bridge reads `CLAUDE_CODE_SESSION_ID` only once at startup, so after a `/clear` `current_session_id()`, `claude_sessions()` and `notify(session=)` all went on using the old conversation's id. Meant for a `SessionStart` hook, which passes its own pid. The kernel matches the connection whose bridge shares the nearest ancestor process with that pid, and refuses a pid that matches no connection or matches two. The bridge adopts the new id, so it survives a kernel respawn too.
- `get_task` (and `repld tasks --json`) report `push_delivered`: `true`/`false` once a completion push was sent to the session that started the task, `null` when no push was owed. `false` marks a result nobody saw because that session disconnected first. `notify(session=)` now returns `False` when delivery fails, not just when the id is unknown.


## [0.10.0] - 2026-09-21

### Added

- `repld tasks wait <task_id>` blocks until a `defer()`/deferred-`exec` task finishes and prints its result, exiting 0 on success or 1 on exception/unknown id. `repld tasks cancel <task_id>` is the CLI face of the `cancel` MCP tool, exiting 0 if accepted, 1 if no-op or unknown id. Both are new `tasks/wait`/`tasks/cancel` JSON-RPC methods on the kernel socket (`repld tasks` alone keeps its existing dashboard-HTTP listing).


## [0.9.3] - 2026-09-20

### Fixed

- A raw `tab.click()`/`type_text()`/etc. from exec (or a gist) could return normally while a file chooser it just opened was left silently unresolved, since `Page.fileChooserOpened` is genuinely async relative to the triggering `Input.dispatch*Event`'s ack and the unresolved-chooser check in `Tab._ensure_front` read the log with no wait at all; `browser_click`'s own settle step incidentally gave the event enough time to land, masking the gap there. `cdp._handle_filechooser`'s unresolved-chooser bookkeeping is now split out into `_record_filechooser_opened`, called synchronously from `_handle_event` instead of via `bg.spawn`, and `_ensure_front` polls briefly (single-digit ms observed, ~60ms budget) instead of checking once.


## [0.9.2] - 2026-09-20

### Fixed

- `tab.click()`/`type_text()`/`select_option()`/`hover()`/`drag()`/`tap()`/`wait_for()` couldn't reach anything inside a nested same-process iframe — `inject.ensure_engine()` injected the Playwright selector engine into the top frame's `Page.getFrameTree` id only, never recursing into `childFrames`, the write-side twin of the `tab.tree(mode='ax')` bug fixed in 0.9.1. Resolution now walks every child frame (any depth, cross-origin included via `grantUniveralAccess`) and searches them alongside the top frame in selector-fallback priority order; a match in more than one frame is reported as ambiguous rather than silently preferring one. A child frame gets isolated-world injection only (no main-world fallback tier, since that needs per-frame execution-context tracking not built yet), and its pre-click hit-test/occlusion check is skipped (the coordinates DOM.getContentQuads returns are top-frame-relative, not usable for `elementFromPoint` inside a child frame's own document) — the click itself still dispatches correctly, since Input/DOM-domain commands already compose iframe offsets regardless of frame.


## [0.9.1] - 2026-09-20

### Fixed

- `tab.tree(mode='ax')` stopped flat at a bare `Iframe` leaf on a same-process iframe with no CDP target of its own (`Target.getTargets()` never lists it, so `_discover_iframe_children`'s OOPIF path can't help) — found live on a Google Business Profile page nesting a cross-origin sandboxed widget two levels deep. `build_tree_sig` now recurses into any Iframe-role node Chrome leaves childless, resolving its content frameId via `DOM.describeNode` and fetching that frame's own `Accessibility.getFullAXTree`, at any depth. `mode='aria'` can't follow (it evaluates JS in the top frame's own context, blocked by same-origin policy from a cross-origin iframe regardless of process) — docs now point a flat-Iframe result there at `mode='ax'` instead.


## [0.9.0] - 2026-09-20

### Added

- Native file choosers, HTTP Basic/Digest auth, and permission prompts are now handled instead of escaping CDP entirely as invisible OS-level UI. `tab.set_files(paths)`/`tab.expect_file_chooser(paths)` (+ `browser_set_files`/`browser_expect_file_chooser`) resolve or pre-arm a real `<input type=file>` chooser — previously a click on one silently opened a native OS picker with no channel push and a cryptic AX-silent dom diff as the only symptom. `tab.expect_auth(username, password)`/`browser_expect_auth` pre-arms HTTP auth credentials (unhandled otherwise, cancelled by default). `tab.grant_permissions(permissions, origin=None)`/`browser_grant_permissions` pre-authorizes camera/mic/geolocation/etc. Downloads now land in a fixed per-project directory instead of opening a native Save-As dialog.
- Network delta lines in observations now show `state` when it isn't `complete` (e.g. `POST 0 (aborted) /path`) — previously a request aborted by navigation was indistinguishable from a normal one that happened to return status 0.


## [0.8.4] - 2026-09-19

### Fixed

- `repld status --json --counts` fetched each sibling's dashboard serially, so a few wedged or unreachable ones could push the whole command past a caller's own timeout with no output at all. Siblings are now fetched concurrently — total wall time is bounded by one dashboard timeout (2s), not the sibling count.


## [0.8.3] - 2026-09-19

### Added

- `repld tasks --json` task rows carry `finished_at` (epoch seconds, `null` while running) — requested by the `claude_code_research` inflight viewer, which had been aging failures out by start time.
- `repld status --json --counts` fetches `tasks_active`/`tickers` for every sibling kernel too, not just this project's own — one dashboard round trip per sibling with a reachable dashboard; off by default, keys stay absent for an unreachable sibling.


## [0.8.2] - 2026-09-19

### Fixed

- `repld gist lint`'s `shape` rule matched its `dict`/`list`/`any` hints as substrings of the return annotation, so a function returning `Company`, `Playlist` or `Many` was told to document a dict shape it doesn't return. It matches whole identifiers now.


## [0.8.1] - 2026-09-19

### Added

- `repld.socket_path()` — the running kernel's own IPC socket, the same path `repld status --json` reports. Its `.parent` is where a gist should write files meant for a reader outside the kernel: `repld.paths.project_dir()` is the wrong directory on an `--ephemeral` or `--socket` kernel, which left gists reaching for the private `repld.ipc._server`. Raises `RuntimeError` outside a kernel.


## [0.8.0] - 2026-09-19

### Added

- `REPLD_LOOP_GUARD` (`warn` default, `raise`, `off`): the browser stack's loop-owned state — `BrowserPool._browsers`, `BrowserSession._sessions`, `CDPSession._inflight`, and the event counters behind `store_event` — now refuses writes from any thread but the kernel loop's. `warn` logs each offending call site once; `raise` throws `loopguard.LoopOwnershipError`. Nothing in repld trips it; it exists for the next change that would.

### Changed

- Those three registries are `loopguard.LoopOwned` mappings, whose every iteration is a snapshot. The `list(...)` copy each walker had to remember is gone from 27 sites, and the walks that skipped it on the strength of never awaiting no longer depend on that staying true.


## [0.7.1] - 2026-09-19

### Fixed

- `repld tasks` against a kernel that predates it reported "could not reach the dashboard" — indistinguishable from a genuinely dead dashboard. `POST /api` always answers HTTP 200, so an old kernel's "unknown method" came back as a JSON-RPC error body, not a transport failure; `_fetch` collapsed both to the same generic message. Now names the version skew and points at `repld restart`, matching `repld gate`'s existing handling of the same situation.


## [0.7.0] - 2026-09-19

### Added

- `repld tasks` — per-item listing of in-flight `defer()` tasks and active `@every` tickers, `--json` for the full detail. `repld status`'s counts are the summary of this same data.


## [0.6.2] - 2026-09-19

### Fixed

- `browser_tabs` and the dashboard's browser panel no longer list a dead pool entry's stale tabs. `BrowserPool.snapshot()`/`format_tabs_nested()` trusted the `_connected` flag outright at list time the same way `open()`/`get()` used to at routing time (fixed in 0.6.1) — a Browser whose Chrome died without going through `disconnect()` kept showing its old tabs as though still attached, inviting a caller to target a dead port straight from the listing. Both now probe with `_ensure_connected()` before including a browser's tabs and skip (rather than raise on) a dead one; `format_tabs_nested()`'s text output additionally names the port(s) it skipped.


## [0.6.1] - 2026-09-19

### Fixed

- `browser.open()`/`browser.get()` (and the `browser_open`/`browser_*` MCP tools) no longer fail with `Cannot reach Chrome on port N` when a dead pool entry sorts before a live one. `Browser._connected` meant "was reachable last time we checked", not "is reachable now" — a Browser whose Chrome died without going through `disconnect()` kept reading as connected forever, and `BrowserPool.open()`/`get()` trusted that flag outright instead of probing before committing to a candidate. Fixed at the source (`Browser._ensure_connected` now self-corrects `_connected` to `False` on a genuinely dead reconnect) plus at the two pool-level call sites that pick a browser by iterating `_connected`-flagged entries, which now skip a dead one and try the next live one instead of raising/aborting on the first hit.


## [0.6.0] - 2026-09-19

### Added

- `notify(exclude=<claude_session_id>)` — only meaningful with `session=` left at its default `None`, skips that one session from an otherwise-broadcast push (e.g. a self-report whose caller already has the result synchronously and doesn't need it echoed back).
- `current_session_id()` builtin — the `claude_session_id` of whoever triggered the code currently running (the same id `claude_sessions()` lists and `notify()`'s `session=`/`exclude=` take), or `None` with nothing to attribute to.
- `channel.set_meta_augmenter(fn)` — registers (or clears, with `None`) a single synchronous callback whose returned dict merges into every `push_channel` call's `meta`, same single-slot shape as `events.set_sink`. Lets a project's `repld_init.py` attach lightweight ambient state (e.g. a session roster) to every push without `channel.py` importing anything project-specific. Exceptions from the callback are swallowed so a broken augmenter drops its own contribution rather than the push.


## [0.5.9] - 2026-09-18

### Added

- `notify(content, *, session=None, **meta)` — `session=<claude_session_id>` targets one connected Claude Code session by id instead of broadcasting; returns `True` if delivered, `False` if that session isn't connected (no fallback to broadcast).
- `claude_sessions()` builtin — lists connected MCP sessions as `(claude_session_id, project_dir, kind)` tuples, straight from kernel state. The bridge forwards `CLAUDE_CODE_SESSION_ID`/`CLAUDE_PROJECT_DIR`/`CLAUDE_JOB_DIR` from its own environment on the `initialize` it replays to the kernel, so a kernel restart re-identifies the session automatically; `kind` is `"bg"` when `CLAUDE_JOB_DIR` is set (a `claude --bg` worker), else `None` — `CLAUDE_CODE_SESSION_KIND`/`CLAUDE_BG_*` never reach a spawned MCP server's own environment, confirmed live, so `CLAUDE_JOB_DIR` is the only usable signal for this.

### Changed

- `push_channel` now runs `content` through `tasks.spill_text` (the same head+tail preview and spill-to-disk exec output uses) rather than a flat clip, so a huge push from unbounded external/user data (`notify()` content, `@every` results, controls-observation state) stays fully recoverable at its `[full output: ...]` path instead of losing its tail. `meta` values still get a flat 2000-char clip — they're XML-attribute-shaped, not payloads. Controls observations additionally preview `stateBefore`/`stateAfter` at 300 chars each, compared before clipping so a diff past that cutoff still shows.
- The always-loaded exec instructions and `get_task`'s tool description now tell the agent to poll `get_task` itself, in a loop, before ending its turn on deferred work rather than trust a later channel push — confirmed live that a `claude --bg` worker accepts the push at the socket (delivered) but never produces a new turn from it, so a session that's already ended its turn never sees it.

### Fixed

- Gist-registered MCP tools (`_tool_*` handlers) now run their text result through `tasks.spill_text` too, so an oversized return doesn't dump straight into the MCP response — the last tool-facing path that had no size backstop (exec, `push_channel`, browser tools, and resource reads already did). `structuredContent` for dict returns is unaffected.


## [0.5.8] - 2026-09-10

### Fixed

- Controls observations (`console.debug("__controls__", …)`) now push to the session that drove the tab — a tool call or an exec cell's `tab.invoke()` — instead of broadcasting to every session sharing the kernel; falls back to broadcast only when no session recorded the tab or it's since disconnected.


## [0.5.7] - 2026-09-07

### Added

- `every(seconds, tab=pattern)(fn)` — resolves `browser.get(pattern)` fresh on every tick and passes the live Tab to `fn`, so a ticker that acts on a browser tab across hours/days doesn't need a captured-once Tab that goes stale across a navigation or crash; a missing match errors that tick (loop survives) and self-heals once a matching tab reappears.
- The dashboard's ticker chip now carries a tooltip with each ticker's cadence and bound `tab=` pattern (also in the `state` RPC's `tickers` entries).

### Changed

- `every(tab=...)` on a kernel without the browser builtin now refuses at registration — the registering cell errors once — instead of pushing the same error on every tick forever (the builtin is injected only at boot, so that loop could never self-heal).


## [0.5.6] - 2026-09-05

### Fixed

- `repld restart` no longer reports a false "new kernel never came up": `_wait_gone` now waits for the killed kernel's systemd unit to fully settle (not active/activating/deactivating), not just for its pid and lockfile to disappear, before handing off to a fresh `systemd-run` on the same unit name — closes a window where systemd's own reap-and-collect lagged behind and the fresh spawn misread the dying unit as a healthy racing boot to adopt.


## [0.5.5] - 2026-09-05

### Changed

- `repld gist rm --stale` also drops registry entries (`~/.config/repld/gist-registry.json`) whose path no longer exists, not just dead `./gists/.links` entries — a rename/move elsewhere used to leave `gist add <name>` refusing the name until the registry was hand-edited.


## [0.5.4] - 2026-09-04

### Added

- `gists.add_search_dir(path)` — register an extra directory of gist files, appended after `./gists` so a project gist still shadows one of the same name. Meant to be called from `repld_init.py`, e.g. to wire a Claude Code plugin's bundled gists into the kernel. Idempotent across boots; warns to stderr (doesn't fail boot) if the path is gone. `gists.search_dirs()` / `gists.resolve(name)` expose the resulting precedence for debugging.
- `repld://docs/playbook`: names the dispatched-reasoning middle tier between Claude Code (human steers) and the Claude API (hardened prompt) — a dispatched `claude -p` keeping the full tool loop — plus the three MCP capability tiers for what that dispatch's own config grants it, and why tier 3 (full bridge exec) is walled off from autonomous/untrusted dispatch.
- `repld://docs/guide`: documents dispatching a subprocess from a cell — `asyncio.create_subprocess_exec` vs. `asyncio.to_thread` for shelling out, and the `defer()` requirement for a subprocess dispatch outside a top-level exec cell.

### Fixed

- Subcommand argument-validation errors (`unknown argument` / `unexpected argument` plus the usage block from `check_args`) now print to stderr like `repld`'s own unknown-command error, instead of stdout — `repld stop --typo 2>/dev/null` no longer silences the wrong stream.
- `no_capture` docs (docstrings, `repld://docs/browser`, site reference) named only the CORB/CORS symptom of Fetch interception; a second class — a page that never renders with no network-level signal at all, because the pause itself is enough latency to break a timing-sensitive page — is now documented too. Also corrected a false claim that `Fetch.enable` has no resource-type filter (it does, but it's inclusion-only).


## [0.5.3] - 2026-08-31

### Fixed

- 0.5.2's dialog guarantee (a `confirm()`/`prompt()` auto-rejected by default makes the triggering call raise, rather than returning a receipt) only held through the `browser_click`/`browser_type`/etc. MCP tools — a raw `tab.click()`/`tab.type_text()`/`tab.key()`/`tab.select_option()`/`tab.drag()`/`tab.hover()`/`tab.navigate()`/`tab.invoke()` call from a gist or exec cell returned normally while the dialog was silently rejected underneath. Moved the check down into `Tab._ensure_front()` (plus `navigate()`/`invoke()`, which don't route through it) so exec/gist callers get the same guarantee the docs already promised.
- Documented (previously undocumented) that the engine's `>>` combinator scopes any engine-native selector form to an ancestor, not just CSS descendant selectors — `[aria-label="Card B"] >> text=Click` — with the caveat that a leading repld shorthand (`label=`, `testid=`, `getBy*()`) swallows the `>> ...` tail as literal text instead.


## [0.5.2] - 2026-08-31

### Added

- Native JS dialogs (`alert`/`confirm`/`prompt`/`beforeunload`) are now auto-dismissed instead of hanging the triggering click/type for 30s — `alert` and `beforeunload` accept (unless a pin's `guard_unload=True` says otherwise), `confirm`/`prompt` reject by default and the triggering call raises rather than returning a receipt, since accepting one is never guessed. `browser_dismiss_dialog(target, accept=)`/`tab.dismiss_dialog()` pre-arm the other outcome for one dialog.


## [0.5.1] - 2026-08-31

### Fixed

- `docs/guide`'s canonical gist template and Conventions section taught the try/get/except/open pattern `browser.acquire()` replaced in 0.5.0. Now teaches `acquire()` and the `tab.ready_confirmed`/`tab.http_client()` idioms that go with it.


## [0.5.0] - 2026-08-31

### Added

- `http` extra (`httpx`) and an `all` meta-extra bundling `pretty`+`browser`+`http`.
- `tab.http_client()` — an `httpx.AsyncClient` carrying the tab's current cookies, for concurrent-safe calls against a cookie-authenticated API once the session is established.
- `browser.acquire(pattern, *, open=, ready=, timeout=)` — `get()`, falling back to `open()` on a miss.

### Changed

- `tab.fetch()` now auto-parses a JSON body regardless of Content-Type, not only when the header says `json`.
- `repld browser` now pulls in the `http` extra alongside `browser`.


## [0.4.0] - 2026-08-31

### Added

- **`browser.no_capture(url_glob)` / `capture_ok(url_glob)` / `no_capture_patterns`** — exempt matching tab URLs from Fetch-domain body capture, mirroring `suppress`/`unsuppress`/`suppressed`'s pattern-list shape and hint-file persistence. `browser.get()`/`open()` enable Fetch interception unconditionally for body capture, but Chrome's `Fetch.continueResponse`/`fulfillRequest` replay path applies CORB/ORB more strictly than a natively-fetched response — found live against an ASUS router's decade-old stock admin UI, which sends no CORS/CORP headers at all, where same-origin `<script>`/`<link>` loads failed with "blocked by CORS policy" even though CORS enforcement should never apply to a same-origin request in the first place. `tab.disable_capture()` worked as a one-tab-at-a-time fix but had to be re-applied on every fresh `open()`/`get()` for that host; `no_capture` persists the exemption so future attaches pick it up automatically. It only takes effect on the *next* attach, though — a tab that already has Fetch enabled keeps capturing until re-attached, so `tab.disable_capture()` remains the retroactive per-tab knob. `tab.network()`/`tab.body()` still work on an exempted tab via the Tier-1 on-demand path (`Network.getResponseBody`) — only the proactive capture is skipped.
- **`browser_tree(at="x,y")` / `tab.tree(at=...)`** — hit-test a coordinate instead of snapshotting the whole page, for when an agent has a point (a screenshot region, a failed click) rather than a selector to grow a tree from. `DOM.getNodeForLocation` finds the hit node; the existing mode="ax" elision (`SKIP_ROLES`/`LEAF_ROLES`) picks the nearest ancestor that actually has content to show, rather than the literal hit (often an inline text wrapper with nothing beneath it); that ancestor renders through the injected engine's own `ariaSnapshot`, scoped to it instead of the whole document, so the result carries real `[ref=eN]` handles usable in `browser_click`/`browser_type` exactly like a full-page snapshot's — not just descriptive text. A hit with no AX representation at all (an `aria-hidden` icon nested inside an otherwise-accessible control, e.g. an icon-only button's SVG glyph) walks the DOM's own parent chain up to the nearest ancestor the AX tree does know about, rather than giving up outright. A hit landing on an iframe can't be grown the same way — `DOM.getNodeForLocation` only hit-tests same-process frames — so it reports the redirect (target id + translated local coordinate, via `DOM.describeNode`/`DOM.getBoxModel`) instead of a tree. Always also captures a screenshot — cropped to the anchor when one exists (padded, clamped, centered on the seed point when clamped — a broad anchor degrades to a bounded window instead of the whole page), or a fixed radius around the raw point when it doesn't — for when the tree's text isn't enough to disambiguate. The crop embeds its own coordinate translation in its PNG text chunks, so acting on a point seen in it needs no scale/offset math: pass `at="local_x,local_y"` with `in_crop=<that screenshot's path>` and it resolves to the page coordinate internally.
- **`tab.ready_confirmed`** — read-only `bool`: `True` when the last ready-wait on this target used an explicit caller-supplied `ready=` that was polled and satisfied; `False` when it fell back to the bare `document.readyState === 'complete'` default. That fallback is a best-effort heuristic, not a correctness guarantee — confirmed live against Meta Ads Manager, where the network genuinely went quiet in the gap between two sequential fetches and the fallback returned before the UI had rendered a thing. Rather than chase a smarter network heuristic (both repld's `settle()` and Playwright's own `networkidle` — which Playwright's docs mark **DISCOURAGED**, verbatim — already hit this same wall structurally), this makes the contract honest instead: a confirmed attach and a best-effort guess are now distinguishable from the returned `Tab`, matching repld's existing house style of being loud about uncertainty rather than silently guessing (strict selector resolution's candidate digest, the injected engine's loud `EngineUnavailable`, `tab.screenshot()`'s resolution guard). State lives on `CDPSession`, not `Tab` — `Tab` is a fresh wrapper reconstructed on every `get()`/`open()` call, even for an already-attached target, so a re-`get()` on a tab whose original attach was confirmed still reports `True` rather than resetting.

### Changed

- **`Tab._ensure_front()` now holds a per-Chrome-instance lock across the caller's whole action**, not just the `Page.bringToFront` call — `click`/`hover`/`drag`/`type_text`/`select_option`/`key`/`keys`/`tap`/`swipe`/`screenshot` all serialize against each other now, on the same tab or a different one, and across separate repld kernels sharing one `--remote-debugging-port`. `Page.bringToFront` raises a window at the Chrome-instance level, not per-call, so two concurrent front-then-act sequences could otherwise interleave and misdirect input to the wrong window. New `state.acquire_lock_blocking` (blocking `flock`, releases itself on process death) and `paths.front_lock_for(port)`.
- **`tab.screenshot()` no longer silently resizes** — **breaking change, accepted deliberately**. It captures native resolution and raises if that exceeds the vision API's token budget, naming the fitting size, instead of quietly shrinking the image; pass `force=True` to send it natively anyway. Fixed a real bug found while rewriting this: the old budget check and returned `source`/`model` metadata used `Page.getLayoutMetrics`'s CSS-pixel viewport size, which diverges from the PNG's actual device-pixel dimensions by the device pixel ratio — on a page that "fit" by that measure without triggering the old resize, the delivered bytes could still be over budget with the metadata claiming otherwise. Now checked against the real decoded PNG size. Return shape simplified to `{path, width, height, bytes}` accordingly — no more `source`/`model`/`scale` describing a shrink that no longer happens.
- **Ready-signal default timeout raised 10s → 15s** (`get()`/`open()`/`navigate()`/`reload()`/`_reattach()`). Live-verified against Meta Ads Manager with a correct, confirmed-working `ready=` selector: a cold attach still took 12.6s end to end — not a stuck or wrong condition, just a slow load, close enough to the old ceiling that a slower run could plausibly have timed out anyway. New `Tab._DEFAULT_READY_TIMEOUT_S` constant, one value used by all three sites instead of a repeated literal.

### Fixed

- **`tab.screenshot()` never called `_ensure_front()`** — `Page.captureScreenshot` on a backgrounded tab hung for the full 30s CDP command timeout instead of erroring or capturing. Now fronts (and locks, per the change above) like every other input method.
- **Iframe child/parent resolution matched an iframe's `parentFrameId` against a candidate page's own `targetId`, which are not reliably equal** — confirmed live: a real page's own main-frame id (from `Page.getFrameTree`) differed from that same target's Chrome `targetId`. This silently broke `browser_tree(mode="aria"/"ax")`'s iframe-inlining (`Iframe → target_id` composition) and parent-dialog detection on any page where the two ids didn't happen to coincide, and blocked `_ensure_front()`'s iframe-to-parent front delegation (below) from resolving at all. New `BrowserSession.find_frame_owner(frame_id)` asks Chrome directly (`DOM.getFrameOwner` against each attached page) instead of inferring the answer from IDs — `_discover_iframe_children`, `_detect_parent_dialogs`, and `Tab._front_target()` all now go through it. Also fixed a second latent bug found while rewriting `_detect_parent_dialogs`: it built the parent `Tab` wrapper from the iframe's frame id rather than the parent's real target id, so a parent-dialog warning's target string didn't match what `browser_tabs` shows.
- **`_ensure_front()`/`_seed_screenshot()` didn't work from inside an iframe target at all** — both `Page.bringToFront` and `Page.captureScreenshot` are top-level-only CDP commands; called directly against an iframe target they raise "Command can only be executed on top-level targets" (confirmed live on both). `_ensure_front()` now resolves the owning page (`Tab._front_target()`, via `find_frame_owner`) and fronts that instead. `_seed_screenshot()` resolves the same way plus the iframe's own position within its parent (`_iframe_offset`, `DOM.getFrameOwner` → `DOM.getBoxModel`) to translate the crop box for a genuine cross-frame capture — the embedded coordinate metadata stays in the *iframe's own* coordinate space regardless, so `in_crop=` round-trips correctly back into the same target. Verified live with a pixel-exact round trip on a real cross-frame capture.
- **Two same-target screenshots within the same wall-clock second silently overwrote each other** — `tab.screenshot()` and the `browser_tree(at=...)` crop both named their output file with `int(time.time())`, one-second resolution. Confirmed live: two seeds against the same iframe target a moment apart got the identical filename, and the second write clobbered the first before its path was ever read. Both now use `time.time_ns()`.
- **`browser.open()` had no `ready=` parameter at all, and `get()`'s did nothing.** Both docs (`repld://docs/browser`, `docs/guide`) document `ready=` as waited-on by "get() / open() — waits after initial attach", but neither ever called the ready-signal wait on a fresh attach — the `Tab` stored the value and only `navigate()`/`reload()`/`_reattach()` consumed it, so `browser.get(pattern, ready=...)` silently returned before the condition was checked, and `open()` didn't accept `ready=` to begin with. Found live: a fresh `browser.get()`/`tab.navigate()` against Shopify admin's product list (a div-based Polaris grid, no real `<table>`) returned with `document.readyState === 'complete'` satisfied and zero rows rendered. `_attach_and_wrap` — the shared funnel for a target's *first* attach, used by both `get()` and now `open()` — waits the ready condition before returning the `Tab`; an already-attached hit (the hot re-query path, e.g. re-calling `get()` on a tab you already hold) is deliberately exempted so it stays as cheap as before.


## [0.3.6] - 2026-08-21

### Fixed

- **`browser_click` could silently fail to register as a click on some pages.** `mousePressed`/`mouseReleased` with no preceding `mouseMoved` fired `pointerdown`/`mousedown`/`pointerup`/`mouseup` correctly but Chromium's native `click` synthesis never ran — found live on a Jira SVG workflow-diagram editor, where the receipt reported "clicked:" and nothing about the click was wrong from repld's side, yet the app never registered the interaction (no sidebar, nothing selected). Every JS-observable cause was ruled out by direct instrumentation: pressed-element identity and DOM membership held throughout, no position/layout shift, no `preventDefault()` at either event phase, no `setPointerCapture()`. The actual gate lives in Chromium's own drag-detection state machine, above the DOM event model — confirmed against Playwright's own `crInput.ts`, which routes a plain move through its `DragManager` but skips that specifically for a click's move ("click relies on move-down-up protocol commands being sent synchronously"), and whose `down()` skips dispatching `mousePressed` outright when a drag is already in flight. `click()` now dispatches an arrival `mouseMoved` before doing anything else, matching Playwright's own `Mouse.click()`, which calls `move()` unconditionally before every press.


## [0.3.5] - 2026-08-21

### Added

- **`dwell_ms` on `browser_drag`** (default 150) — holds the pointer at the drop point with repeated same-position `mouseMoved` events before releasing. A debounced drop handler (the common shape in edge-draw/canvas editors) only arms a drop target once its own move-event hit-detection reports the pointer hovered there; a same-frame arrive-then-release never gave it the chance to fire, so the micro-stepped drag now reached the drop point but the drop itself silently didn't register. Found live on the same Jira workflow editor as the micro-step fix, one gesture phase later. Pass `dwell_ms=0` to skip it for gestures where it's pure overhead (sliders, whole-node moves).


## [0.3.4] - 2026-08-21

### Added

- **Hover takes `'x,y'` coordinates** — same endpoint form as `browser_drag`. The route to visual-only targets whose accessible proxy sits elsewhere (an SVG diagram node with an off-canvas aria twin): hover has no `element.click()`-style fallback, so the proxy's coordinates were previously unreachable.
- **`dom:` fallback line in observations.** The AX diff is blind to purely presentational reveals (SVG ports mounting on hover render no AX nodes), so a "changes: none" read as the action having failed when it visibly worked. `pre_observe` now arms a MutationObserver in the engine's world; when the AX diff comes up empty but elements were added/removed, the observation says `changes: none in the AX tree — dom: +17 −0 elements ([data-testid=…] ×8, …)` instead.

### Fixed

- **`browser_drag`'s first step exited small origins.** The first move was `distance/steps` px (~27 px on a typical drag), which left a 10 px SVG port before the app's drag-slop threshold armed — the gesture read as a stray click, and port edge-draws failed from dead center while whole-node drags worked. The first moves are now 2 px micro-steps (the deferred-target nudge included), accelerating only after the origin has had its chance to arm. Found live against Jira's workflow editor; standard dnd-threshold behavior Playwright also lacks on tiny handles.


## [0.3.3] - 2026-08-21

### Added

- **AX-tree diff in observations.** Every observed mutation now leads with a `changes:` section — what the action made appear, disappear, or change state (`+ button 'port' ×3`, `- link 'Bye'`, `~ button 'Save' [disabled] → [none]`), aggregated with multipliers and capped at 12 lines. `pre_observe` snapshots the same AX traversal the tree renderer walks (same roles, same depth), so the diff describes exactly what a reader of the two trees would see change; `changes: none` means the page visibly ignored the action. Suppressed across a navigation (the whole tree is new) and on `browser_open` (no pre state). This is the screenshot round-trip eliminated: "did that click do anything" is answered in the same call.
- **`browser_drag` / `Tab.drag(source, to, steps=, duration_ms=)`** — press, paced `mouseMoved` events with `buttons=1` held, release, atomically in one call; gesture state can't survive being split across MCP round trips (a 6 px SVG port-drag proved unwinnable as discrete calls). Endpoints are selectors (strictly resolved, scrolled into view) or `(x, y)` / `'x,y'`. A drop zone that only mounts on dragstart is handled: an unresolvable `to` defers past the press and re-resolves mid-gesture. The release always fires (`finally`, at the last point reached), so an error never leaves the page mid-drag. Receipt names both endpoints and warns on an occluded drop point.
- **`browser_hover` / `Tab.hover(selector)`** — park the pointer on an element and leave it there: `:hover` styling and mouseenter-revealed UI stay up for a following click, and the `changes:` diff reports what the hover revealed.
- **Type-to-filter in `select_option`.** When the click focuses an element declaring `aria-autocomplete`, the option text is typed into it and resolution runs against the filtered listbox — the only route to an option a virtualized list keeps below its render window (found live: "Eskalert" below the render window of Jira's Replace-status picker, where the option-miss digest could only list the first 20 global statuses). The receipt says `(typed to filter)`.
- **`Tab.keys([...])` + `browser_key keys=[...]`** — a whole keyboard flow (`["Ctrl+A", "Backspace", "ArrowDown", "Enter"]`) in one call instead of one round trip per keypress; `delay_ms` between presses for apps that debounce.
- **Modifier combos in `key()`** — `"Ctrl+A"`, `"Shift+Tab"`, `"Cmd+C"` (Ctrl/Control, Alt, Shift, Cmd/Meta; a trailing `+` is the plus key), and single printable characters.

### Fixed

- **Editing keys did nothing.** `key("Backspace")` fired keydown/keyup but deleted nothing; arrows never moved the caret. Chromium's editing actions dispatch on `windowsVirtualKeyCode`, which repld never sent — only Enter/Space worked, and only because 0.2.9 gave them `text`. Named keys and printable characters now carry their VK code (subset of Playwright's USKeyboardLayout).


## [0.3.2] - 2026-08-20

### Added

- **Playwright locator calls accepted as selectors** — `getByRole('button', { name: 'OK' })`, `getByTestId('x')`, `getByText`/`getByLabel`/`getByPlaceholder`/`getByAltText`/`getByTitle`/`locator('#id')` — so the strict-mode ambiguity error's own `aka getBy…` suggestions paste back in as-is. Simple single-call forms only; chains error with guidance. Semantics mirror Playwright's `locatorUtils` builders (case-insensitive by default, `exact: true` honored).
- **`placeholder=` and `testid=` selector forms** — both existed in the engine, now one translation each away.
- **`viewport=` on `browser_open`** (`"1440x900"`) and **`Tab.set_viewport(width, height)`** — fixed viewport at `deviceScaleFactor: 1`, so screenshot coordinates are page pixels; replaces the manual `Emulation.setDeviceMetricsOverride` dance.

### Changed

- **`browser_request` caps cookie and long header values by default** — the cookie jar and bearer tokens dominated every request dump (~150 lines of JWT per capture). Noise control, not redaction: cookie *names* stay visible, values over the cap show a head + `…(+N chars — full=true for the rest)`, and `full=true` (or `tab.request(id)` in exec) returns everything verbatim — repld's contract that the agent works with the user's real sessions is unchanged.

### Fixed

- **Clicks scroll the target into view first (`DOM.scrollIntoViewIfNeeded`).** Quads are viewport coordinates, so an element below a scroll fold — the page's or a scrollable listbox's — reported a center outside its container's clip, and the dispatched click landed on whatever was actually at that point. Found live on an Atlaskit Replace-status modal: selecting an option below the react-select menu's fold passed the visibility check (clipping isn't visibility), clicked the modal's blanket, and closed the dialog — reported as "the dialog closed without confirm". Fixes every below-the-fold click, not just menus.
- **`select_option` waits for a just-opened menu to stop moving** before clicking the option: Popper repositions the listbox after first paint, and rAF-scale stability passes inside that window. The option's center is sampled 120 ms apart until it settles (1.5 s bound).
- **`select_option` verification reads what the widget renders.** The verify step checked only the resolved field element's `value`/`textContent`; react-select renders the choice into a sibling inside the control — and puts `role=combobox` on the *input itself*, so a `closest()` walk self-matches. Verification now walks up to the value container, so a landed selection verifies and a closed-dialog no-op honestly reports "(selection not verified)".
- `type_text(sel, "")` clears reliably — guarded by a test: zero keystrokes leave the value unchanged, which is exactly the signature the verify-and-fallback path reads as "controlled input swallowed it", so the native setter writes the empty string. (The pre-engine bug: select-all-then-type-nothing left the old value selected but intact.)


## [0.3.1] - 2026-08-20

### Fixed

- **Non-ASCII selectors matched nothing.** Selector translation quoted user text with `json.dumps`' default `\u`-escaping, which the engine's selector parser reads as literal characters — `text=Pågår`, `label=Fødselsdato`, and any role name with a non-ASCII character silently missed while the aria snapshot listed the element. Found field-testing 0.3.0 against a Norwegian Jira workflow editor. Now `ensure_ascii=False` everywhere the translation layer quotes text (`text=`, `label=`, role names, `:has-text`, `select_option` options).
- **Occluded left-clicks now land.** When the pre-dispatch hit test finds an unrelated element at the click point, a plain left-click switches to `element.click()` on the resolved target instead of dispatching coordinates into the interceptor — the coordinate path was worse than a no-op (on a drag/pan layer it can start a drag), while the DOM click reaches the target the way assistive tech does. Found live: a workflow editor's accessible button list renders under its SVG diagram, so the resolvable buttons were never coordinate-clickable. The receipt names the path (`clicked via element.click(): … — point occluded by …`; `isTrusted=false`, so an app that requires trusted events will ignore it and the receipt makes that diagnosable). Modified clicks (right/double) keep the coordinate dispatch plus the warning.


## [0.3.0] - 2026-08-20

### Added

- **Vendored Playwright's `InjectedScript` engine** (Apache-2.0, see THIRD_PARTY_LICENSES.md) as `browser/injected_source.py`, built in-repo from a pinned microsoft/playwright commit via `make injected` (node/esbuild at dev time only). Injected lazily once per document into an isolated utility world (main world on the few targets that refuse one; a loud `EngineUnavailable` if neither injects), re-instantiated automatically across navigation and reattach.
- **Strict selector resolution.** A selector matching more than one element with no single visible winner now errors with a candidate digest (preview + generated selector for up to 10 candidates) instead of silently picking the first — wrong-element clicks become impossible rather than diagnosable. A lone match is still used visible or not, and a hidden-vs-visible pair still resolves to the visible one, now announced in the receipt (`[2 matches, 1 visible]`).
- **Click/type receipts.** `Tab.click`/`tap`/`type_text`/`select_option` return a `Receipt` naming what the action actually hit (`clicked: <button id="save">Save</button> — #save (412,133)`), with a warning when an overlay intercepts the point — surfaced as the first line of the `browser_click`/`browser_type`/`browser_select` observation.
- **Actionability waits.** Input methods wait (2 s budget) for the element to be visible, enabled and stable (rAF-based, Playwright's `checkElementStates`) before dispatching; failures name the missing state.
- **Widget-aware typing.** `type_text` verifies the value landed; when keystrokes changed nothing (a framework-controlled input reverting them), it falls back to the native prototype value setter + bubbled `input`/`change` events — React's `_valueTracker` can't see the write across worlds — and re-verifies.
- **`Tab.select_option(selector, option)` + `browser_select` tool.** Native `<select>` (option by label else value, set via the prototype setter) or custom listbox (click field → wait for `role=option` → click it); a miss lists the visible options' accessible names.
- **`aria-ref=` selectors + aria snapshots.** `browser_tree` / `tab.tree()` default to Playwright's `ariaSnapshot({mode:'ai'})` — an LLM-oriented snapshot whose `[ref=eN]` handles are directly clickable as `aria-ref=eN` until the next snapshot, navigation, or reattach (a dead ref errors with a fresh-snapshot hint). `mode="ax"` keeps the raw CDP accessibility tree.
- Real W3C accessible-name matching: `role=X[name=]` and `label=` now use the engine's accname algorithm (labels, alt text, `aria-labelledby`) instead of textContent/aria-label approximations; every selector form pierces open shadow roots through the engine's own css/role/text engines.
- **MCP 2025-06-18** with proper version negotiation: a supported requested version is echoed back (previously the server always answered its own, telling newer clients less than it supports and older clients to disconnect). Additive protocol features: **tool annotations** (`readOnlyHint` on every query tool, `openWorldHint` on everything driving the live web, `destructiveHint`/`idempotentHint` where they apply), **structured tool output** (`get_task` declares an `outputSchema` and returns `structuredContent`; gist tools returning dicts carry them as `structuredContent` alongside the text), `resources/templates/list` advertises `repld://gists/{name}` (was hardcoded empty), and a real `ping` handler — answered by the bridge itself on cold sessions, so a liveness probe costs no kernel.

### Changed

- **Selector resolution is engine-only — the legacy first-visible-pick path is removed** (`_PICK_FN`, `_DEEP_QSA_FN`, and the custom-form JS builders in `selector.py` are gone; `selector.py` is now a pure translation layer). Legacy custom selectors already required `Runtime.evaluate`, so pages the engine can't serve were already unserved; the escape hatches on such pages are `tab.js()` and coordinate `click(x, y)`.
- `Tab.click`/`tap`/`type_text` return a `Receipt` (previously `None`).
- `browser_tree`'s default output is the aria snapshot; pass `mode="ax"` for the previous tree format.
- `text=` matching is exact on normalized text (with an exact `aria-label` retry); former shortest-text tie-breaks among multiple visible matches now surface as strict-violation errors whose digest makes the fix a copy-paste.

## [0.2.9] - 2026-08-11

### Added

- **`Tab.pin(guard_unload=True)`.** `False` skips installing the `beforeunload` guard. The guard fires on ANY unload, same-origin included — found live: a pinned tab driven against a Vite dev server wedged mid-loop (`Page.navigate`/`Runtime.evaluate` both timing out at 30s) because the framework's own HMR full-page reload got stuck behind the guard's native "Leave site?" confirm dialog, which no CDP driver can dismiss. Indistinguishable from a genuinely hung tab from the caller's side. Existing callers are unaffected — defaults to the prior always-on behavior.

### Fixed

- **`Tab.key("Enter")` / `key("Space")` didn't trigger native button/form activation.** `Input.dispatchKeyEvent` without `text` fires the DOM keydown/keyup but Chromium never runs the default action for a focused `<button>` — no click, no form submit. Indistinguishable from the key doing nothing. Now sends `text: "\r"` / `text: " "` for those two, matching a real keyboard; every other named key (`"Escape"`, `"Tab"`, `"ArrowDown"`, ...) is unaffected since it has no native default action. `"Space"` is also now accepted directly (previously only its real `KeyboardEvent.key` value, `" "`, would have worked at all). Also affects `type_text(..., press_enter=True)`, which calls `key("Enter")` internally.


## [0.2.8] - 2026-08-10

### Added

- **`Tab.close()`.** Closes the tab (`Target.closeTarget`); session cleanup follows from the resulting `Target.targetDestroyed` event, same as a user closing it. Previously the only escape hatch was `tab.cdp("Target.closeTarget", targetId=...)` with the raw 32-char Chrome target ID, not `tab.target_id`'s short form and not exposed publicly.

### Fixed

- **Selector resolution had no shadow-DOM fallback.** `text=`, `role=`, `label=`, and `:has-text` all built their candidate list via `document.querySelectorAll`, which never descends into a shadow root — so any selector against a web-component-heavy app (Chrome's own `chrome://extensions`/`chrome://settings` among them, built entirely in Lit/Polymer) silently matched nothing. `selector.py`'s candidate builders now run a shadow-piercing `querySelectorAll` (recurses through `el.shadowRoot`) instead; plain CSS selectors are unaffected — they still resolve via `DOM.querySelector`'s CDP fast path. `label=`'s `for=` resolution now also reads `lbl.getRootNode().getElementById(...)` instead of `document.getElementById(...)`, so a label/control pair inside the same shadow root still resolves.


## [0.2.7] - 2026-08-10

### Added

- **`repld gist add` warns when a linked file imports `repld` at module level.** That makes the whole file kernel-only — importable only inside a repld kernel, never standalone or from a plain script — and nothing said so before: `gist lint`'s `deps` rule exempts `import repld` the same way it exempts stdlib, so there was no signal anywhere until a linked file surprised its new project. Informational only; doesn't refuse the link.

### Changed

- `GUIDE`'s Conventions section and the `gists` help topic now note the module-level-`import repld` caveat directly, instead of leaving it implicit in `repld://docs/production`'s graduation-only framing.


## [0.2.6] - 2026-08-10

### Fixed

- **`repld gist lint`'s `deps` rule flagged a linked sibling as an undeclared PyPI package.** It only checked the linting file's own directory for same-project siblings, never the `./gists/.links` manifest — so a gist importing a name that only resolves through `repld gist add` (exactly the mechanism the manifest exists for) read as a missing `__repld_deps__` declaration. `_sibling_gist_names` now also reads the manifest via `gist_links.read_links()`.


## [0.2.5] - 2026-08-09

### Fixed

- **`repld://gists/_registry` suggested `repld gist add <name>` for a name already resolvable in the current project.** The resource rendered a blanket "link one into the current project" line for every entry regardless of whether that name was already local, global, or linked — unlike `repld gist list`'s `linkable` section, which already excludes those. An entry already resolvable here is now marked `(already here)`, and the always-loaded instructions text says so.


## [0.2.4] - 2026-08-09

### Added

- **`repld bridge --ephemeral`** — a private, single-use kernel that spawns eagerly (before the first MCP message, not on first real tool call) and is killed, with its whole state directory reclaimed, the moment stdin closes. Runs in the same cwd as a normal bridge (`./gists`, `repld_init.py`, `.env`, `.venv` binding all resolve identically) but at a socket path outside `PROJECTS_DIR`, so it never attaches to — or is attached to by — anything else. Mutually exclusive with `--socket`.
- **`get_task`'s `result` field** — a deferred task's awaited return value, previously thrown away outright, is now recoverable as a bounded repr after the fact (`defer()` has no cell number to bind `_`/`_N` to instead). The value also prints into the spill/task_done push the same way an exec cell's trailing expression does; `no_display()` suppresses the print but not the `get_task` recovery.
- **The boot sweep reclaims a dead kernel's whole `PROJECTS_DIR/<slug>/` directory**, not just the flat `{pid}-*` files one level down that `sweep_dead_pid_files` already covered. A SIGKILLed kernel used to leave its socket/lock/flock/dashboard/events/cache set behind forever; `state.sweep_dead_project_dirs` reclaims it at the next boot, the same way and with the same conservatism (only a directory whose `kernel.lock` names a dead pid — never one with no lock at all, which may be another kernel mid-boot).


## [0.2.3] - 2026-08-08

### Added

- **`tab.front()`** — brings a tab's window to the front (`Page.bringToFront`), for scripts that want to raise a tab explicitly.

### Fixed

- **`click`/`tap`/`type_text`/`key`/`swipe` silently did nothing on a backgrounded tab.** All five ride `Input.dispatch*Event`, which Chrome drops for a tab whose renderer is occluded or backgrounded (`document.visibilityState === "hidden"`) — the CDP command still acks, nothing raises, and no handler on the page fires. Selector resolution isn't affected (`DOM.getContentQuads`/`querySelector` work fine hidden), which is exactly what made it read as "click did nothing" rather than an error — the multi-window watch workflow this kernel exists for means N-1 tabs are hidden at any given time, so every coordinate/key input against a background tab was a coin flip that reported success either way. All five now check visibility first and call `Page.bringToFront` when hidden — one extra round trip always, the raise only on the degraded path.


## [0.2.2] - 2026-08-08

### Changed

- **`defer()` accepts a zero-arg callable as well as a coroutine** — `defer(lambda: asyncio.gather(one(), two()))` — for constructs that need a running loop to *build*, not just to await. A sync cell (no top-level `await`) runs its body in a worker thread to keep the kernel's loop responsive, so `asyncio.gather()`/`create_task()`/`ensure_future()` called eagerly as a `defer()` argument had no loop to attach to and raised before `defer()` was ever entered. The callable form defers the call itself onto the kernel's loop, inside the scheduled task. Forgetting the parens on an async function (`defer(my_fn)`) is still the same friendly, synchronous `TypeError` naming the function — only a genuine zero-arg callable (a `lambda`, a plain function) is treated as a factory.

### Fixed

- **The "no current event loop" hint pointed at `defer()` even when the cell was already using it.** The RuntimeError comes from building `asyncio.gather()`/`create_task()`/`ensure_future()` in a background thread — a sync cell has no top-level `await` and so runs off the kernel's loop — and the old hint text said "use defer() to schedule async work" regardless of whether `defer()` was the very call that failed. It now explains that these need a loop at *construction*, not just to await, and points at wrapping the call in an `async def` or, if deferring it, passing `defer()` a zero-arg callable (see Changed).


## [0.2.1] - 2026-08-06

### Added

- **`repld help migration`** — why a project has no `.pyrepl.*`, `.mcp.json`, `CLAUDE.md` block or `repl.py` any more, where each moved to, and what a `.pyrepl.*` you *do* find means (0.1.x leftover; the lockfile may name a live pid, the dashboard hint holds a dead API token). It answers a question about absence, which is the one an agent hits and the one no API reference covers. A topic rather than a `repld://docs/*` resource deliberately: a doc resource is permanent surface advertised in every session, and this expires with 0.1.x.

### Fixed

- **Binding a kernel to the project venv no longer takes the browser extra away.** `bind.rebind_exec` re-execs under `uv run --with-editable <repld>`, and `uv run` builds a fresh environment from the spec it is handed — the interpreter being left behind contributes nothing to it. So a repld installed *with* `[browser]` re-execed into an environment that had none of `duckdb`, `websockets` or `pillow`, and the kernel came up with no `browser` builtin and no browser MCP tools. The rebind now carries the extra when the process it is replacing already had it (`bind.has_browser_extra`), which is a rule about not *losing* a capability — a repld installed without the extra still doesn't resolve duckdb by itself. The tell was that browser worked in every project *without* a `./.venv` and in none of the projects with one, since only the latter rebind at all.
- **A missing browser dependency says which one.** `kernel._inject_builtins` caught the `ImportError` and passed, so the failure surfaced much later and somewhere else — `NameError: name 'browser' is not defined` in a cell, or 21 tools simply absent from `tools/list`. Both read as "this kernel has no browser" and neither said why, which sends the reader to the browser stack instead of to the environment. It now names the module it couldn't import, which is the only thing at that point that knows.


## [0.2.0] - 2026-08-05

### Upgrading from 0.1.x

Four things to do, none of which repld can do for you. There is a prompt to paste into your agent, and the same list by hand, at <https://angelsen.github.io/repld/docs/guides/upgrading/>.

1. **Clean up `.pyrepl.*`.** A 0.1.x kernel writes `.pyrepl.lock` and `.pyrepl.sock` into the project and removes them on a clean exit; `.pyrepl.dashboard` it never removes. A surviving lockfile may mean a kernel is still running that 0.2 can't see — confirm its pid with `ps -p <pid> -o pid,command` before signalling, since a stale one can name a reused pid. Then `rm -f .pyrepl.lock .pyrepl.sock .pyrepl.dashboard` and drop the `# repld runtime state` block from `.gitignore`. Check `git ls-files | grep '^\.pyrepl\.'` first: `.pyrepl.dashboard` holds that kernel's dashboard API token and was only gitignored where `repld init` ran.
2. **Re-register the MCP server:** `claude mcp add repld -- repld bridge`. Then delete the project's `.mcp.json` (and the matching `"repld"` in `enabledMcpjsonServers` in `.claude/settings.local.json`) and the `<!-- repld:start -->` block from its `CLAUDE.md`. The generated entry ran `uv run repld bridge` wherever a `uv.lock` existed, which now costs a `uv sync` per session for an interpreter repld picks itself.
3. **Rename your bootstrap:** `mv repl.py repld_init.py`, and drop `--init` from any launch command. The file is found by name now, on every kernel — including the ones you don't start yourself.
4. **Migrate any gist still declaring `__repld_tools__`** — it is now ignored rather than warned about, so the file quietly loses its tools. Give each argument its own typed parameter on a `_tool_*` function, move the tool description to the docstring's first line, and put per-parameter descriptions in `Annotated[T, "..."]`. `repld gist lint` is the only thing that will tell you.

Three more, if they apply to you:

- **If your system has no `XDG_RUNTIME_DIR`** (macOS, most containers, any env-scrubbed spawn): the fallback root moved from `/tmp/repld` to `/tmp/repld-{uid}`, uid-suffixed so it can't be pre-created and owned by someone else. Nothing reads the old one again — `rm -rf /tmp/repld` once the last 0.1.x kernel is stopped.
- **If you only ever run headless kernels:** gist dependencies now need one deliberate install, because a kernel with nobody watching no longer answers its own consent prompt. Start `repld` in a pane once to be prompted, or run the `uv pip install --target …` command it prints.
- **If you bookmarked a dashboard URL:** it will answer 401 now. The page carries an API token, so it is no longer served without one — open it with `repld dashboard` (or `repld dashboard --print` for the URL), which supplies the token from the kernel's private state file. Ephemeral ports meant bookmarks never survived a restart anyway.

`repld[browser]` now requires Chrome 140+.

### Added

- **Lazy kernel spawn.** Opening a Claude Code session no longer spawns a kernel by itself: MCP discovery is answered from a per-project `kernel.cache` (or a static fallback in a cold project), and only a real `tools/call` or a gist/browser `resources/read` triggers a spawn. A kernel that is already running is still attached to for free.
- **Headless kernel.** `repld bridge` spawns a detached kernel on demand, so starting `repld` by hand is now optional — do that when you want the live TUI display. The kernel persists until explicitly stopped, so in-memory state survives a Claude Code restart.
- **Self-healing bridge.** If the kernel dies mid-session the bridge answers each orphaned request with `-31001`, then respawns and replays the client's cached handshake so tools and channel pushes keep working. Liveness is probed before forwarding, never by retrying — `exec` runs arbitrary code and must never run twice.
- **One kernel per project, enforced by flock.** A second `repld` in the same project prints a note and exits 0, so a racing bridge or human connects to the incumbent instead of failing.
- `repld log [-n N] [-f] [--json]` — replay or follow a headless kernel's activity from any terminal, rendered as the TUI renders it. Backed by a new NDJSON event log; `--no-display` mode previously discarded every event.
- `repld status [--json]` — this project's kernel (pid, uptime, socket, dashboard port, active tasks/tickers) plus every live kernel elsewhere, so auto-spawned kernels don't accumulate unseen.
- `repld stop [--all]` / `repld restart` — lifecycle control for kernels you never started.
- `repld dashboard [--print]` — resolve the running kernel's dashboard port and open it, printing the URL when a browser can't be opened.
- `python -m repld` entry point (`src/repld/__main__.py`), which is how the bridge spawns kernels.
- **The kernel runs as its own systemd user service where systemd is available**, so it gets its own cgroup and lifetime rather than being a child of whoever spawned it, and its output reaches the journal (`journalctl --user -u 'repld-<slug>-*'`) — the only place a bridge-spawned kernel's boot failure can be read. Any systemd failure falls back to the previous detached-child path; `REPLD_MEMORY_HIGH` and `REPLD_OOM_SCORE_ADJUST` are opt-in and change nothing by default.
- **The kernel binds itself to the project's virtualenv**, re-execing through `uv run` before boot so code in `exec` can import the project it sits in — which a uv-tool install could not do, its interpreter being fixed by the console script's shebang. This, not a gist declaring `__repld_deps__ = ["."]`, is why a globally-installed repld reaches a project's dependencies.
- **A version-matched venv appearing after boot is adopted live; a mismatched one is refused.** Splicing a mismatched venv half-works — pure-Python and `abi3` packages import, compiled ones don't — so `sys.path` is left alone and the failing import explains why, naming the venv, both Python versions, and `repld_restart`.
- **`repld_restart` MCP tool** — restart the project's kernel from inside the conversation; the MCP session survives, in-memory state deliberately does not. Served by the bridge, since a kernel cannot answer "restart yourself" without the reply dying in flight.
- **`repld_init.py` — a project bootstrap that every kernel runs**, whoever started it, replacing the `--init` flag (see Removed). It runs *after* the socket binds so lazy spawn's 5 s window isn't spent on it, pushes `init_loaded` or `init_error` when it finishes, and never takes the kernel down on failure — a broken bootstrap is exactly when you need a live kernel.
- **Per-parameter descriptions for gist tools, via `Annotated[T, "..."]`.** A typed `_tool_*` function spends its docstring's first line on the *tool* description, leaving nowhere to say a parameter is a date in `YYYY-MM-DD`; bare-string `Annotated` metadata now becomes that property's `description`. Purely additive, and `repld gist new` scaffolds with it.
- **`every(seconds, delay=...)`** holds the first tick back. The default immediate tick is right for polling something that already exists and wrong for watching something you just started, where a false negative at its most fragile moment can send a re-raise loop after something that was about to be fine.
- **`load_dotenv()` is public** — `from repld import load_dotenv`. `./.env` is read once at boot while `./gists` reload on mtime, so a value written afterwards was invisible with no way to ask for it; existing vars still win, so a name captured while empty must be cleared before re-reading.
- **`repld gate` — see and answer the human gates a kernel is blocked on.** Only the TUI's stdin reader and a pinned tab's pill could answer before, and a kernel spawned *for* you has neither, so `confirm()` blocked forever on what lazy spawn made the common case. `repld gate answer <id> <value>` resolves one over the same IPC socket; deliberately not an MCP tool, since an agent answering its own `confirm()` defeats the primitive.
- **The `awaiting_human` channel push now says when nobody can answer it**, carrying the literal `repld gate answer <id> <value>` command — the agent is what reads the push and the human is what needs the command. Gates also carry their id into `repld log -f`.
- **`repld gist fetch <gist-url>`** — download a GitHub gist's `.py` files into `./gists`, or `~/.repld/gists` with `--global`, stamped with a `# source:` header. It is `new`'s sibling rather than `add`'s: a snapshot you then own and edit, where `add` records a link and keeps tracking the file it points at. `--name` renames a single-file gist, `--force` re-fetches over your copy, and the three collision scopes `add` enforces (local, global, already linked) apply here too. Declared `__repld_deps__` are reported but not installed — `add` links code you wrote, this is code from a URL, and the next kernel boot prompts for them anyway.
- `repld gist lint --local` — restrict the check to `./gists`. The default scope spans every gist a kernel here would import, which is right for a manual sweep but makes the exit code useless as a CI gate when a linked gist from another repo fails the run.

### Changed

- **`repld/browser/__init__.py` split into `browser.py`, `pool.py` and `target.py`**, leaving the package `__init__` as re-exports. It was 990 lines holding `Browser`, `BrowserPool` and `LazyBrowser` inline — the one module that never got the treatment `tab.py` had when `tab_query` / `selector` / `row` / `pin` were carved out of it. Every public import path is unchanged, and `make_target` now sits in a leaf module, so `tab.py` and `observe.py` take it at module level instead of a call-time `from . import make_target` to dodge a cycle.
- **Duplicated derivations given owners.** The JSON-RPC envelope builders moved to `core_schemas` (the bridge hand-built them at ten sites and cannot import `protocol`), and the bridge now reads a doc resource's `mimeType` from the same declaration it advertises rather than a literal. The two gist directories are `paths.global_gists_dir()` / `local_gists_dir()` / `gist_dirs()` instead of fourteen hand-written copies, one of which carried a hand-sync comment. `gates.yes_by_default` replaces two private `("", "y", "yes")` sets that accepted less than `gates.parse_response` does, so `1` and `true` declined a boot prompt while confirming a gate.
- The kernel's boot banner advised `claude mcp add -s project`, the scope that writes a `.mcp.json`. It prints the plain local-scope form now.
- **`exec` no longer runs a full garbage collection after every cell** — 164 ms per cell against 800k live objects, in a runtime whose premise is holding large state for weeks. It is a generation-0 collection now (~0.005 ms), which is where an abandoned coroutine actually is.
- `browser.get(id, timeout=…)` now bounds the target-ID path too. It was documented as ignored there, which since the attach-race retry became a proper deadline loop meant a five-second floor on a call asking for one. An ID matching no target still fails immediately either way.
- The browser tool timings that were bare literals are named: `_SETTLE_NAVIGATION_S` / `_SETTLE_INTERACTION_S` / `_SETTLE_DEFAULT_S` in `browser_dispatch`, plus the two unexplained 0.3 s pauses (`_POST_TYPE_DEBOUNCE_S`, `_POST_REATTACH_SETTLE_S`). `cdp._INFLIGHT_MAX_AGE` justified itself against `observe.settle`'s 5 s default, which no caller passes; it now names the real ceiling, the 8 s navigation settle.
- The HAR, console, SSE and lifecycle views no longer end in an `ORDER BY` every caller already overrides — 35.4 ms → 30.4 ms at 40k events on the `har_summary` delta `post_observe` runs per tab per mutation. It was also the thing that made an order-dependent query look correct until its result set outgrew its `LIMIT`, which is exactly how `Tab.sse()` / `Tab.lifecycle()` once returned the *oldest* 500 rows.
- **The IPC socket is created 0600 rather than chmod-ed to it**, closing a window in which it was connectable by any local user. The 0700 project directory was and remains the actual barrier, so this is defence in depth rather than a live hole.
- **Runtime state moved out of the project directory** into `$XDG_RUNTIME_DIR/repld/projects/{basename}-{sha256(realpath)[:8]}/`, created 0700. Every file is the socket path with a different suffix (`.lock` / `.flock` / `.dashboard` / `.events`), so `--socket` and `REPLD_SOCKET` move the whole set together; the `./.pyrepl.*` fallbacks are gone.
- **Channel pushes caused by a specific request now go only to the session that made it**, `defer()` included. Genuinely ambient pushes stay broadcast (`@every` errors, console errors, browser connect/disconnect, bare `notify()`), and a push whose origin disconnected is dropped rather than downgraded to a broadcast that would leak one session's output into every other.
- **A headless kernel no longer builds the display event queue at all.** It was initialized anyway and a drain thread started solely to discard it, costing two lock round-trips and a cross-thread wakeup per event — several per `print()`. No behavioural change: the event log, `repld log`, and channel pushes are fed by the sink, which always ran first.
- The MCP `initialize` response declares `listChanged: true` for tools and resources, a prerequisite for the bridge's post-respawn notifications. `CAPABILITIES` and `PROTOCOL_VERSION` now live in one module, since `initialize` has three authors — kernel, bridge, and `repld exec` — and a drifted capability *disables* a feature rather than degrading it.

### Security

- **`atomic_write_json(chmod=…)` creates its temp file at that mode instead of chmod-ing it afterwards.** The temp briefly sat at 0644 holding byte-for-byte what the final file would — the dashboard's API token, the session registry, the kernel lockfile — which is the exact thing the rule exists to forbid. Every affected file lives under a 0700 directory, so this is defence in depth.
- **A headless kernel no longer installs gist dependencies without being asked.** The `[Y/n]` prompt read a bare Enter as yes, and an auto-spawned kernel has stdin on `/dev/null` where `readline()` returns `""` immediately — so the prompt degraded into unattended consent on what is now the default spawn path, for any reachable gist's `__repld_deps__`. The gate is a genuine tty check now, and a kernel that can't prompt reports what's missing and prints a copy-pasteable install command. **Headless-only users need one deliberate install; at a real terminal nothing changes.**
- **The dashboard's `POST /api` caps its request body at 1 MiB.** `Content-Length` was read unbounded and handed straight to `readexactly()`, so a single header claiming 10 GB had the kernel allocate toward it — and the 5 s read timeout is no defence against a sender on loopback. The cap sits *after* the Bearer check, so an anonymous caller still gets 401 and cannot probe for the limit. Holding the token is not licence to OOM the process the token exists to protect.
- **Runtime state is no longer world-readable when `XDG_RUNTIME_DIR` is unset** — macOS, most containers, any env-scrubbed spawn. `Path.mkdir(mode=0o700)` applies the mode only to the leaf, so `/tmp/repld` came out 0755 and task spills, screenshots, and the session registry were created 0644; the fallback root is `/tmp/repld-{uid}` now, created 0700 and refusing a root another user owns. **Delete the old `/tmp/repld` once the last 0.1.x kernel is stopped** — see Upgrading above.

### Fixed

- **The dashboard's API token gated nothing.** `GET /` served the control panel — with the token embedded, since the page needs it — to anyone who asked, so any process on the machine could take it, enumerate every project cwd via `sessions`, and reach your Chrome through the browser RPCs. It requires the token now, as `?token=` or a per-port cookie; `POST /api` stays Bearer-only. **Open it with `repld dashboard`; a bare `http://127.0.0.1:<port>/` answers 401.**
- **The dashboard read an unbounded number of request headers before any authentication** — one connection was measured feeding 200,000 in without the server answering. Capped at 100 lines with a 431.
- The dashboard page's `esc()` escaped `& < >` but never quotes, and it is used in attribute position throughout with tab URLs, page titles and project paths. Responses also declare `Connection: close` now, which is what the server always did.
- **Every observed browser mutation stalled the kernel loop with DuckDB queries, before and after** — 22–82 ms per tab plus once per iframe on the way in, another 39–56 ms on the way out. Worst-case stall drops from 104 ms to 7 ms.
- **The dashboard's Console and Network tabs ran their scans on the kernel's shared loop**, stalling every cell, ticker and observation for the length of the scan. The panel also fetched its kernel state exactly once, so uptime, tasks and tickers sat frozen at page-load values.
- **One SSE connection permanently wedged `settle` on its tab.** A request left the in-flight set only on `loadingFinished`/`loadingFailed`, which a stream emits only when it closes, so every later mutation burned its full deadline. Streamed responses clear when their headers arrive; anything still open after 60 s is aged out.
- **Fire-and-forget async work could be garbage-collected mid-flight.** `asyncio` holds only a weak reference to a running task, so ten `create_task` calls whose handles nothing kept could vanish — the worst being the `Fetch.requestPaused` handler, the only thing that resumes a paused request, whose loss hangs it in Chrome with `settle` waiting. Also reachable: a tab attaching but recording nothing, `watch()` skipping a tab, and a gate rendering no pill. `bg.spawn` holds the reference.
- **A failed event-store insert could hang a paused request.** `CDPSession._handle_event` stored the event before dispatching `Fetch.requestPaused` and `Runtime.bindingCalled` under one `except Exception: logger.debug(...)`, so a raise from the store skipped both — wedging the request and swallowing a gate answer, at debug level. The store is guarded on its own now.
- **A long-lived kernel never reclaimed its own scratch.** Spill eviction walks the task registry and the boot sweep only collects what a *dead* pid left, so a live kernel's spills, oversized tool responses and screenshots accumulated for its whole life. Both classes age out at one hour now. **A path handed to the agent, `[full output: …]` included, stays readable for roughly an hour.**
- **Per-process scratch left by dead kernels is now swept at boot** — thousands of files otherwise, permanently so under the `/tmp` fallback.
- **A hung dependency install could wedge the whole kernel** — `install_deps()` ran with no timeout, and two of its three call sites are in the gist import hook, i.e. on the shared loop. Capped at 10 minutes, printing the command to run by hand.
- **A gist declaring a new dependency mid-session could wedge the kernel.** The consent prompt is correct at boot and nowhere else: past that, the display thread is parked in `readline()` on the same stdin, so the prompt waits behind a reader that discards the answer — and on an `await` cell that is the whole loop, with no await point for the watchdog's cancel to land on. `tty_prompt` declines once the display claims stdin.
- **The pane's stdin claim was never released**, so after an EOF on a redirected stdin `tty_prompt` declined for the rest of the process's life and blamed a thread that had exited.
- **A cell that finished in the wrong millisecond was promised a completion push nobody sent.** `exec` marked a task nudged *after* snapshotting its output; a cell completing in that window had its push dropped while the reply said one was coming. The promise is taken atomically now, and `exec` answers with the result when it couldn't be.
- **An `@every` ticker's output was attributed to the cell that registered it, and then thrown away.** The ticker inherited that cell's task id and kept it for the life of the kernel, so its `print()` filled a *finished* cell's 4 KB budget and was dropped permanently by both the display and `repld log` — the only surface a headless kernel has. Tick output is ambient now, unattributed and uncapped.
- **An `@every` cancelled during its inter-tick sleep stayed in the registry forever**, so `every.list()` and the dashboard kept reporting a schedule that no longer existed.
- **The loop watchdog cancelled an arbitrary task while reporting it as the longest-running one** — its fallback sorted `Task-N` lexicographically, so `Task-10` came before `Task-2`. It also reported a kill it hadn't performed, since it cancels via a callback on the loop it just declared wedged; it reports the cancellation as *requested* now.
- **`get_task` could answer `-32603` for a task whose spill had just been evicted**, reading the file unguarded where its sibling had always caught this.
- **A request could hang forever if the kernel died at exactly the wrong moment** — the socket could go to `None` between the liveness probe and the write, leaving the id registered with nothing to answer it. It takes the same orphan path a failed send does.
- **A stale bridge reader could tear down a freshly attached kernel**, nulling the replacement's socket and answering every id against it with `-31001`. The generation check happens inside the teardown now, under its lock.
- **One unexpected exception in the bridge ended the MCP session.** Anything outside `BrokenPipeError`/`OSError`/`ValueError` — a malformed `kernel.cache` sufficed — fell out of the stdin loop and closed the bridge's own stdout, which an MCP client can never recover from. It answers `-32603` like the kernel end always has.
- **A failing kernel respawn could print its explanation fifty times**: `quiet=True` stopped at the bridge's own stderr, while every line saying *why* lives in `spawn.py`. The same poll re-ran a full `systemd-run` spawn every 100 ms; it retries every 500 ms, as the code already claimed.
- **A standard MCP `ping`, or one malformed stdin line, spawned a kernel** — anything the discovery intercept didn't recognise fell through to spawn-and-wait, defeating lazy spawn for methods no kernel implements.
- **A cold-start MCP session was told nothing about gists.** With no kernel and no cache the bridge served `initialize` with the exec model alone — no `./gists`, no `_tool_*`, no `__repld_deps__` — and nothing re-sends `instructions` after the lazy spawn. The same drift left `repld://gists/_registry` out of a cold `resources/list`.
- **The first `exec` after a lazy spawn could race the project bootstrap**, reaching a bare `__main__`; so could a gist or browser tool, which is the *other* thing that spawns one. Both wait for the bootstrap now, released unconditionally however it went, since a kernel nobody can run code in cannot be repaired.
- **A browser or gist tool that outran its 30 s deadline reported an error with no message** — `concurrent.futures.TimeoutError` *is* `TimeoutError` and carries an empty string. The deadline is named, along with the fact that the call was abandoned rather than cancelled.
- **`repld_restart` could reattach to the kernel it had just killed** and report it as the replacement, since a kernel draining `@every` and `defer()` blocks keeps its pid and socket past the wait budget.
- **A dead-but-unreaped kernel counted as running.** `os.kill(pid, 0)` succeeds for a zombie, and repld makes those routinely — so `repld stop` reported "did not exit within 10s" about a process that had exited, and stale lockfiles were blessed.
- **One unreadable session file could take down `repld status` and `repld stop --all`**, which returned an unparseable payload every consumer indexes `pid` on. `stop --all` also aborted its whole sweep on a session file lacking `socket_path`.
- **A kernel that failed to start printed nothing at all** — an over-long `--socket` path, a permissions problem and an already-bound port all presented as a bare non-zero exit. Boot writes the failure and traceback to the real stderr now.
- `state.acquire_lock` could bring `RUNTIME_DIR` into being as an implicit parent at 0755 under `--socket`/`REPLD_SOCKET`, skipping the mode and foreign-owner check.
- `kernel.flock` could hold a mangled pid, being deliberately never truncated (`99` over `123456` reads as `99456`). Nothing reads it — it exists to be looked at — so it is truncated before the write.
- `ipc.connect_to_kernel` dropped its socket unclosed on a failed connect — 50 per bridge respawn, each with a `ResourceWarning`.
- **Human gates could be left unanswerable.** A gate that timed out (or whose cell was cancelled) resolved nothing, so the pane's entry stayed, stayed newest, and the stdin reader routes to the newest — every line typed afterwards silently answered a gate the kernel had already dropped. The pane also tracked a single open gate where `gates` allows several, so answering an older one stranded the one on screen. Both now emit `HumanPromptClosed`, rendered as `↳ no response (timeout | cancelled)`.
- **`choose()` answered by number returned the number**, not the option. Coercion lives in one place now, shared by the pane and `repld gate answer`.
- **A second open gate re-prompted with placeholder text** — `? still waiting [y/n] #a1b2c3` — where the pane is the only thing telling the human what is being asked.
- **`tab.ask()` on a pinned tab was a gate nothing could answer.** The pill has buttons and no text input, so it draws nothing for an `ask` — but routing was decided on pinnedness alone, which also suppressed the `repld gate answer` command the push carries when no other surface exists.
- **`repld gate answer` mangled an answer that looked like one of its own flags.** Every parser reached past the gate id, so `repld gate answer <id> deploy --socket now` answered `"deploy now"` with the connection silently repointed at a kernel called `now`. Everything after the gate id is the answer verbatim; flags go before `answer`.
- **Adopting a late-appearing venv sent a malformed channel push** — `push_kind(content, kind)` called with its arguments swapped, which type-checked, linted and ran since both are `str`. A call-site sweep now runs in phase 4.
- **`bind.rebind_exec` could raise despite documenting that it can't** — a corrupt `direct_url.json` killed the MCP server at startup rather than degrading to an unbound kernel.
- `repld status` could warn about a virtualenv belonging to neither party, `project_venv()`'s `$VIRTUAL_ENV` fallback having ignored the cwd it was given.
- `repld restart` reported failure while a healthy kernel was coming up: `spawn_headless` returned `False` both for a failed spawn and for a racing boot that already owned the unit.
- **`repld exec` is no longer slowed by the venv bind** (~336 ms → ~82 ms) — the code it runs executes in the kernel, which is already bound.
- `repld exec` exited 0 printing nothing when `get_task` returned an error, and exited 1 with an empty stderr if the kernel died while fetching a finished task's output — the one moment where silence costs you the result. Its interactive banner also omitted `no_display`, the builtin whose whole purpose is to be discovered at the REPL.
- **`repld log` printed cell output one *chunk* per line** instead of one line per line, a single `print("a", b)` arriving as four chunks. It could also drop a truncated cell's elision notice when output filled the cap exactly on a chunk boundary, so the cell appeared complete with nothing saying otherwise.
- `repld log -n 0` printed the entire log and `-n -5` everything but the oldest five; `--json` emitted a non-JSON line into the stream, breaking `| jq` precisely when no kernel was running.
- **`repld log` and the live TUI render the same events identically again** — the human-gate response, the tab title on attach lines, and a channel push leaving colour switched on had all drifted.
- **`repld status` could crash on a malformed dashboard hint file**, and printed dashboard URLs that answer 401 now that `GET /` is authenticated. `repld dashboard` also left the API token in shell scrollback on the success path; it reports the port instead.
- **The dashboard hint file was only ever written by browser code**, so on a kernel that never touched the browser `repld status` couldn't authenticate and the dashboard drew a fresh random port on every restart. It is written as soon as the server binds, and merges rather than replaces.
- `repld help`'s state check stat'd `./.pyrepl.lock` and advised deleting a stale one by hand — a file that no longer exists, and advice the flock mutex made wrong anyway.
- **`repld bridge` accepted any argv at all** — `--help` started a proxy blocking on stdin, and a typo'd flag in an MCP registration was silently ignored, on the one command with no terminal to notice.
- **The `repld gist` verbs disagreed about unknown arguments.** Only `fetch` and `list` validated, so `gist new x --global` scaffolded locally while ignoring the flag its sibling honours, `gist add foo bar` linked only `foo`, and `gist lint --json` went looking for a gist named `--json`. `--help` was checked on the first argument alone, so `repld gist rm foo --help` unlinked `foo`, and `repld help gists --help` printed the topic. Four of six verbs also kept private copies of a usage string the command table owns. All of it goes through `cli_args` now.
- **`repld gist new` could silently shadow a gist you had linked from another project**, replacing working code with a stub; **`repld gist add` could silently repoint a name another linked gist depends on**, reported as nothing more than `+ siblings: <name>`. All three commands enforce the same three collision scopes.
- `repld gist list` reported a corrupt `./gists/.links` and still exited 0, printing a listing that silently omitted every linked gist; `repld gist fetch` tracebacked on the same file.
- **`repld gist lint` created `./gists` and `~/.repld/gists` in a project that had neither**, then reported "no gists found". It refused a `--local` name whenever a global gist shared the stem, tracebacked on a single non-UTF-8 file, and reported three things that were not wrong — the soft-dependency idiom, and import roots compared against *distribution* names, so a gist declaring `pillow` was told it hadn't declared `PIL`.
- **A wrong-shaped gist registry crashed `repld gist list`, `link_targets` and the `_registry` resource.** Non-dict roots and non-UTF-8 files read as empty now.
- **Private gists were skipped by dependency scanning and by lint, but only when local** — so a private helper's `__repld_deps__` was never scanned and the sibling importing it died on a bare `ModuleNotFoundError`.
- **`__repld_deps__ = ["."]` installed a dependency the kernel could never import** — an editable install lands in the target dir as nothing but a `.pth`, which `sys.path.append` never processes. It uses `site.addsitedir` now.
- **Gist dependencies now install somewhere durable, stay visible to a bound kernel, and work under a system Python.** They went into whichever venv was active, gated on a `sys.prefix` test that binding made false, so accumulated deps became invisible and fresh installs landed in an ephemeral overlay — returning the prompt forever. **The loose files directly under `~/.local/share/repld/deps/` are unused now** and can be deleted by hand.
- **A gist using `from __future__ import annotations` got a wrong tool schema** — under PEP 563 every annotation reaches `inspect.signature` as a string, so `int` stopped mapping to `integer` and `Annotated[T, "..."]` was invisible, silently typing every parameter `string`.
- **`tab.label` never survived a navigation, which is the only reason it exists.** The registration runs at document *start*, where `document.body` is still null, so the mount threw — and `runImmediately` masked it by also evaluating against the loaded document, so the bar appeared when you set it and never came back.
- **The label bar and the gate pill both stopped working after a browser reconnect.** Both are session-scoped registrations, and both restores lived outside `_reattach_core` — so a WebSocket reconnect (sleep, network blip, Chrome restart) dropped them while a *navigation*-triggered reattach recovered. The pill's buttons then called an undefined function, having already cleared the gate from their own queue: a gate that could not be answered from the surface showing it.
- **`tab.unpin()` could strand a tab pinned forever**, cancelling the heartbeat before removing the pill, so a raise left `_pinned` set with nothing left to clear it.
- **`since=` meant three different clocks across four methods on the same object** — epoch seconds, epoch *milliseconds*, and a monotonic counter from an arbitrary origin. So `tab.console(since=time.time())` returned everything rather than nothing, and the two monotonic ones returned nothing. It is epoch seconds everywhere now — pass `time.time()`.
- **URL filters over-matched on `_` and `%`**, LIKE's own metacharacters being left live, so `/api/user_profile` also matched `/api/userXprofile`.
- **Selectors disagreed about whether a hidden element counts** — `text=` was the only form considering visibility, so `text=Save` skipped a hidden button while `role=button[name="Save"]` returned it and the click landed on nothing. All four forms rank visible matches above hidden ones.
- **`ready="main"`, or any bare tag or custom element, silently never matched** — it took the JS branch, came back a ReferenceError, and polled for the full 10 s, while `ready="#app"` worked. Classification is shared with `click`/`type_text` now, so `text=`, `role=`, `label=` and `:has-text()` work here too.
- **A redirect chain reported the wrong status on its final hop** — a 302 → 200 login showed as `302` with `state: complete` beside it, hops having been collapsed with `MAX(...)` over a VARCHAR status. The same collapse could show hop 1's `Cookie` on hop 2. Both are numbered per hop and joined on `redirect_index` now.
- **`tab.request()` dropped five fields it was documented to return** — `curl_command`, `auth_cookies`, `request_cookies`, `loader_id` and `frame_id`, the first of them — the headline reason the column exists — leaving it reachable only by hand-written SQL. **`curl_command` also silently corrupted any body containing an apostrophe**, producing not a broken command but one that still ran, having quietly dropped the apostrophe and everything quoted around it.
- **`tab.control_observations()` always returned an empty list**, parsing a payload the `console_entries` view never exposes; **`browser_invoke` never returned the control's result**, discarding the one thing the tool exists for while its description advertised the shape. It returns `{result, observation}` now.
- **`tab.screenshot(full_page=True)` returned a squashed image and dimensions describing something else** — measured from the visual viewport while `captureBeyondViewport` captures the whole content box.
- **Captured response bodies never counted toward the event store's FIFO cap** — the rows that dominate its memory, at up to 500 KB each, were the only ones invisible to the prune trigger.
- **Every asset body on a captured tab made a needless round trip through CDP.** Interception must register on `*`, and the handler skipped only redirects and SSE — so every image, font, stylesheet and script had its body pulled over the debug socket and pushed straight back, a round trip plus ~2.7× the resource's bytes, for rows `tab.network()` hides by default. Assets are skipped up front; `tab.body()` still fetches one on demand.
- **A failed `Fetch.disable` was reported as success**, clearing the handler while Chrome was still intercepting — which hangs every subsequent request on that tab.
- **`tab.capture_bodies = True` immediately followed by `= False` could settle inconsistently**, the setter being fire-and-forget. Serialized per session, by a wrapper rather than the body, since `Fetch.enable` can trip a reconnect that re-enters on the same task.
- **Closing a tab mid-query surfaced as `browser_network: Connection Error`** — `cleanup()` closed the DuckDB from the loop while the query methods take per-call cursors precisely so they can run off it. The close waits out an in-flight read now.
- **A failed reconnect leaked every tab's event store, and a partly-failed one left a live session with a closed one.** `BrowserSession.disconnect()` leaked them too, closing the WebSocket while leaving each tab's DuckDB open — and since reconnect replaces the whole `Browser`, nothing ever came back for them.
- **A cleanly closed Chrome socket stalled every in-flight CDP command for 30 s and skipped auto-reconnect.** `websockets` swallows `ConnectionClosedOK`, so on a polite close nothing failed the pending futures, each caller waited out its `wait_for`, and `TimeoutError` is deliberately not recoverable — so the retry an *abrupt* close gets for free never ran. The tidier failure was the worse one.
- **Concurrent browser connects each opened their own WebSocket**, N callers producing N sockets and N recv loops with only the last reachable — the rest left open against Chrome for the life of the kernel. Two parallel tool calls on a cold pool is enough.
- **`BrowserPool`'s multi-browser fan-out could die on "dictionary changed size during iteration"** — five methods iterate `_browsers` with an `await` in the body, and a dashboard Connect click landing during a `watch()` sweep was enough. `disconnect` also removes snapshotted ports one by one rather than `clear()`, which would drop a browser connected mid-sweep with a live WebSocket nothing would close.
- **Two browser tools walked loop-owned state from a foreign thread.** `browser_tabs` and `browser_clear` weren't routed through `_run_async`, so one popup mid-call killed the tool; `browser_clear` also reset `_event_count` and `_inflight` off-loop, racing `store_event`'s `+=` and leaving the prune trigger describing a store it no longer matched. Routing the tool was half of it — `browser.clear()` in a pure-sync cell and the dashboard's own call reach the same code from their own threads — so the counter resets are scheduled onto the loop whoever calls. The sync browser API also snapshots those maps before walking them, since every pure-sync cell already runs off-loop.
- **Off-loop fire-and-forget work waited on the watchdog to run at all.** `bg.spawn(loop=)` used `loop.create_task`, which from a foreign thread queues the first step without waking the loop — so on an idle loop the coroutine never ran, and what made it look fine was the watchdog's once-a-second probe draining the queue.
- **`browser.get("9222:abc123")` on a cold pool failed** with "No browser on port 9222", the target-ID path having skipped the auto-connect the glob path does.
- **A glob `browser.get()` and `browser.open()` both failed on a tab they were about to attach** — when a target matches a watch pattern, repld's own auto-attach claims it first and `attach()` answers `None`, which both read as a miss. They wait the race out now, bounded by the caller's timeout.
- **An iframe observation reported unrelated tabs' modals as its parent's**, having evaluated JS in every attached page-type target at one round trip each. It resolves the real parent through `parentFrameId`.
- **`repld://docs/guide` told agents that a globally-installed repld cannot see project dependencies.** It can, and has since the kernel started binding itself to the project's interpreter — the same document's setup section recommends exactly that install.
- **The browser guide showed `browser.pages()`, `.detach()` and `.disconnect()` without `await`**, in a block that awaited the adjacent calls correctly. All three are coroutines; as written they did nothing.
- Documentation corrections: the settle loop was still documented as a DuckDB query; `repld help gists` said dependencies install into the venv (they go to a shared, interpreter-versioned dir, and deliberately never the venv); the channel-kinds table listed a `user` kind nothing emits while omitting `venv`.

### Removed

- The `gist lint` rule `firstline`. It warned that a wrapped first line was truncated in listings, which no longer happens. A `# gistlint: ignore=firstline` comment is now inert.

- **`repld init` is gone, and repld no longer writes anything into a project.** Both files it wrote were snapshots of advice frozen at the moment it ran, and the `.mcp.json` proved the point by drifting when `bind.rebind_exec` moved binding inside repld — leaving every earlier project on `uv run repld bridge`, paying a per-session `uv sync` to reach the same interpreter. The CLAUDE.md block was redundant besides: every claim in it is already in the MCP `initialize` instructions, which are always loaded and always current. See Upgrading above.
- **`repld --init FILE` is gone, replaced by an auto-detected `repld_init.py`.** The flag only ever fired for a human starting the kernel by hand *and* winning the flock, and `spawn._kernel_argv` records no init path — so a project whose kernel *hosts* something lost its entire bootstrap, silently, the moment a lazy spawn or restart replaced it. Both failure modes are gone rather than fixed, there being no per-invocation flag left to drop.
- **The `__repld_tools__` tool-registration list is gone**, a release earlier than planned: a scan of every registered gist found three users, all migrated first. A file still carrying one is ignored rather than warned about, so `repld gist lint`'s `legacy` rule is now the only thing that reports it. Two things get better as a result — a tool taking a single `dict` argument works now (it was indistinguishable from the old `handler(args)` shape and silently skipped), and a file mixing both conventions no longer has its typed functions suppressed.
- **`repld[browser]` now requires Chrome 140+.** `Tab.fetch()`'s hand-chunked `btoa` fallback for browsers without `Uint8Array.prototype.toBase64` is gone; that method has been on by default since Chrome 140 and Baseline since September 2025, and only binary response bodies ever touched the path.
- Dead compatibility branches and `.gitignore` scaffolding: `repld init` no longer writes `.pyrepl.*` ignore entries, since nothing repld writes at runtime lands in the project directory. Existing lines are harmless and can be deleted.

## [0.1.1] - 2026-07-24

### Added

- `repld gist lint [name...]` — AST-based best-practices checker for gist files. Four rules: `firstline` (module docstring's first line must stand alone — it's what gets truncated into tool listings/instructions/resource descriptions), `shape` (public methods returning dict/list/Any should document the return shape on the docstring's first line), `deps` (non-stdlib imports should be declared in `__repld_deps__`), `legacy` (flags `__repld_tools__` statically instead of only warning reactively at tool-call time). Suppress a finding with `# gistlint: ignore=<rule>` on the flagged line or the line above. Scans the same dirs + precedence a live kernel resolves against (`~/.repld/gists`, `./gists`, and `.links`), not just the local project. Documented in `repld://docs/guide`'s Conventions section, `repld help gists`, and `repld help`'s command list
- `__repld_deps__` gained a `"path:some/dir"` form — prepends a local, non-pip-installable directory to `sys.path` (e.g. a vendored git submodule), relative to the gist's project root. No install step; a missing directory warns loudly with a `git submodule update --init` hint instead of a bare `ModuleNotFoundError` the first time the gist runs. `gist lint`'s `deps` rule treats top-level modules/packages found in the resolved directory as declared, so imports from it don't false-positive. Modules imported from a path dep get the same mtime-based auto-reload as gists — `_GistFinder` tracks them too, flagged separately so editing vendored code re-imports the new version without a kernel restart, but without triggering the gist-registry/API-summary side effects that don't apply to third-party code

### Changed

- `gists.import_hint()` is now a shared helper — `build_instructions()` (always-loaded MCP instructions) and `introspect()` (the on-demand `repld://gists/{name}` resource) both call it instead of each computing their own import line, so they can't show different (or no) import advice for the same gist
- `browser_screenshot` tool description now warns that reapplying `Emulation.setDeviceMetricsOverride` on an already-emulated tab can leave viewport metrics inconsistent — recommend a fresh tab per distinct size and verifying `clientWidth === innerWidth` before trusting the capture
- `BROWSER_GUIDE` (`repld help browser`) gained a "Mobile viewport testing" section: CDP emulation pitfalls and the ADB-forwarded real-device fallback (`adb forward` + `Browser(port=)`)
- Another round of internal cleanup: `row.py`'s HAR/console/SSE/lifecycle factory functions now index SQL results by column name instead of raw tuple position (a reordered column in `har.py` used to silently corrupt fields, caught only by a hand-maintained comment); `kernel.py`/`gists.py` stopped reaching into `tasks._current_task`/`gist_links._linked` directly in favor of `tasks.set_current_task()`/`gist_links.linked_names()`/`linked_path()`/`linked_items()`; `gists.py`'s `scan_tools`/`resolve_tool` share one `_try_import_gist` helper; `kernel.py`'s `@every` ticker uses the `_push()` helper consistently; `gist_cmd.py`'s `new`/`add`/`rm` usage messages are now consistent on empty args; dashboard's unused `state["browser"]["available"]` field was dropped
- Codebase health pass: `row.py`'s query factories now take dicts keyed by the query's *live* column names (new `CDPSession.query_dicts()`, sourced straight from the DuckDB cursor description) instead of hand-maintained column-name tuples zipped positionally against `SELECT *` — closes the gap where a column reorder in `har.py`'s views could still silently misassign fields despite the previous length-only `assert`. `protocol.py`'s `Dispatcher` split further: the ~300-line `browser_*` tool dispatch moved to a new `browser_dispatch.py` (`BrowserDispatchMixin`), `tab.py`'s DuckDB-backed query methods (`network`/`console`/`sse`/`lifecycle`/`body`/`request`) moved to a new `browser/tab_query.py` (`TabQueryMixin`), and `KernelContext` moved to its own `kernel_context.py` so both dispatcher halves can depend on it without a circular import. `help.py`'s `BROWSER_GUIDE` and `repld help browser` no longer restate the same pin/gate-bridge and `__repld_deps__` prose in two places; the module docstring's "no overlap" claim now describes the actual terse-topics/prose-resources split. `gist_cmd.py`'s private-file filter and per-subcommand `-h`/`--help` checks are shared helpers instead of copy-pasted; `gists._linked_path`'s one-line forward to `gist_links.linked_path()` is inlined; `browser/observe.py`'s `TYPE_CHECKING`-guarded `Tab`/`BrowserSession` imports (no actual import cycle exists) are now real imports; the kernel lockfile's `started` field is renamed to `started_at` to match the session registry's field name

### Fixed

- Console-error and dashboard-connect channel notifications built short target IDs (e.g. `9222:5CA9D0`) from the raw CDP `targetId` without lowercasing, unlike the canonical `make_target()` helper — an ID copied straight from a notification would fail every `browser_*` tool call, since `_is_target_id()`'s classifier regex only matched lowercase hex and silently misrouted the uppercase ID as a URL glob instead of a target ID (surfacing a confusing "no tab matching" error rather than something actionable). `_push_error_text` and the dashboard's connect summary now lowercase consistently with `make_target()`; `_is_target_id()`'s regex is case-insensitive and `_split_target()` normalizes its prefix, so any uppercase ID — from any source — now resolves instead of just being masked at the two known origins
- `install_deps()`'s tool-venv path (`uv pip install --target ~/.local/share/repld/deps`) resolved each newly-missing dep in isolation, blind to everything already installed in that shared, cross-project directory — two gists whose transitive deps disagreed (e.g. one pinning `pydantic==2.13.4`, needing `pydantic-core==2.46.4`, while a later install pulled a newer `pydantic-core` in unrelated to that constraint) could silently leave mutually-incompatible versions on disk. `gist_deps.py` now maintains a `.repld-manifest.txt` of every requirement ever installed there and re-resolves the full accumulated set on each install, not just the new arrivals
- `Tab._wait_for_node` cached the root `DOM.getDocument` nodeId once before its poll loop; a document replaced mid-wait (SPA navigation, HMR reload) left it stale, so `click()`/`type_text()`/`wait_for()` silently never matched and raised a misleading "Element not found" instead of surfacing the navigation race. Root nodeId is now re-fetched every poll iteration
- `gists.resolve_tool` could dispatch to a typed `_tool_*` function in a gist file that also declared unrelated legacy `__repld_tools__` entries — a case `scan_tools`/`tools/list` never advertised, since a legacy-declaring file suppresses all typed tools in that file. Both now share one `_declared_tools` classifier, so listing and dispatch agree
- `Tab._setup_binding` called `self._session.execute()` directly instead of `self._exec()`, skipping the session-gone recovery every other CDP call gets — pin setup could raise instead of self-healing across an HMR reload or navigation race
- `Tab.sse()` and `Tab.lifecycle()` ordered results by `ORDER BY rowid`, a column their underlying views never expose (only `id`) — both raised a DuckDB `BinderException` on every call
- Dashboard's per-pattern tab-count display recomputed glob matching in JS with a hand-rolled regex that always escaped `[`/`]`, diverging from the server's `fnmatch`-based watch matching — bracket-class patterns could show a stale count. Counts are now computed server-side in `BrowserPool.snapshot()` next to the actual match logic, and the client just renders them
- `gists._resolve_json_type` didn't unwrap parameterized generics (`list[str]`, `dict[str, int]`) when inferring an MCP tool schema from a `_tool_*` signature — fell through to the "unmapped type" warning and silently schema'd the param as `"string"`
- `gists.signature_for_path` (and `signature()`) picked a gist's *first* public class by file order for the "here's how to import this" hint, with no regard for whether it was the entry point — a custom exception type declared before the main class (a common pattern, e.g. `GigahostError(RuntimeError)` before `Gigahost`) would win instead, producing a hint that imported the wrong class. Now skips classes whose name or base ends in `Error`/`Exception`
- `gist_deps.scan_deps()` only ever ran once, at kernel boot — adding `__repld_deps__` entries to a gist file already imported by a long-running kernel never got checked or prompted again; you'd have to know to restart the whole kernel process to get the install prompt. `gists._check_reload()` now re-scans just the changed file's deps on every auto-reload, so a newly-declared dependency gets caught the next time the gist is (re-)imported instead of silently waiting for a restart. Also deduped `_GistImportHook`'s `base`/`top` reload checks (equal for any flat, non-package gist) so the new prompt can't double-fire for one reload
- `gist_deps.install_deps()` never pinned `--python` when installing into `_TOOL_DEPS_DIR` (the side-install dir used when repld runs as a global `uv tool install`, unlike the project-venv branch right below it, which already did). `uv pip install --target` with no `--python` resolves against uv's own default interpreter, which can silently differ from `sys.executable` — a binary wheel (`cffi`, `pydantic-core`, `rpds-py`, ...) built for the wrong Python ABI lands in the shared deps dir and fails with a bare `ModuleNotFoundError` for its compiled extension deep inside whatever imported it, nowhere near the actual cause. Now pins `--python sys.executable` in both branches
- A gist file created *after* the kernel had already booted skipped its `__repld_deps__` scan entirely on first import — `_GistImportHook`'s pre-import `_check_reload()` call is a no-op for a module `_GistFinder` has never resolved before (nothing in `_managed` to compare mtimes against yet), so only the boot-time scan (everything present at start) or a later edit (`_check_reload`'s own rescan) ever triggered it. "Write a new gist, `import` it right away" — an entirely normal same-session workflow — silently skipped the check, surfacing missing deps as a bare `ModuleNotFoundError` instead of an install prompt. `_GistFinder.find_spec` now runs the same scan the first time it tracks a `fullname`, across all three of its resolution tiers (local gist dirs, cross-project links, `path:` dep dirs)
- `gist_deps._is_importable()` only ever tried a dep's declared name verbatim (modulo `-`→`_`), so any package whose importable module name differs from its PyPI distribution name (`pyyaml`→`yaml`, `beautifulsoup4`→`bs4`, ...) was reported "missing" on *every* scan forever, install or not — the install itself succeeded harmlessly each time, but the kernel re-prompted on every boot and every first import indefinitely. Now falls back to `importlib.metadata.packages_distributions()`'s reverse mapping (distribution name → actual top-level import names) before giving up; the cache is dropped after `install_deps()` installs something so a same-session install is picked up immediately
- Kernel shutdown blocked up to 5 real seconds in `_browser_cleanup` whenever a browser had ever been attached: its atexit hook scheduled `real.disconnect()` on the kernel's asyncio loop via `run_coroutine_threadsafe`, but `_shutdown()` always stops that loop *before* atexit runs, so the coroutine had nothing left to drive it forward and the wait just ran out its 5s timeout every time. Because `_cleanup_lockfile`'s atexit hook (LIFO-ordered) runs *before* `_browser_cleanup`'s in practice, `.pyrepl.lock` was already deleted up to 5s before the process actually exited — a real window for a fresh `repld` invocation to start while the old kernel (and its IPC sessions) were still alive. `_browser_cleanup` now skips the coroutine dispatch entirely when the loop isn't running. Related: `ipc.Session._close_locked()` closed the raw socket but left its `rfile`/`wfile` `TextIOWrapper`s for GC/interpreter-shutdown finalization to close, which surfaced as an uncatchable `BrokenPipeError` ("Exception ignored in...") when their buffered flush hit the already-dead socket — both are now closed explicitly, with the same errors caught deliberately instead
- `Tab._reattach()` only recovers from CDP *session* invalidation (same target, new session — e.g. HMR reload); when a target is destroyed outright and replaced (a genuine cross-origin/site-isolation process swap), it still re-attaches by the old target id, so `Target.attachToTarget`'s raw CDP error ("No target with given id found") propagated straight out of `_exec()` uncaught, unexplained. Now catches that failure and raises a clear error pointing at `browser_tabs` to find the replacement, instead of passing Chrome's raw text through unchanged
- `repld/__init__.py`'s `TYPE_CHECKING` block stubbed `notify`/`defer`/`every`/etc. for `import repld; repld.notify(...)` gist patterns but never added `browser`, despite `kernel.py` genuinely injecting it into the module at runtime — every gist referencing `repld.browser` type-checked as an attribute-access error


## [0.1.0] - 2026-07-14

### Security

- Dashboard `POST /api` sent `Access-Control-Allow-Origin: *`, letting any webpage open in any local browser drive `browser.connect`/`watch` or read captured network/console data (auth headers, cookies) via CSRF/DNS-rebinding. Now requires a random per-boot bearer token (embedded in the served dashboard page) and echoes CORS headers only for the dashboard's own origin
- The dashboard bearer token was still readable via DNS rebinding: a page on an attacker domain resolving to 127.0.0.1 is same-origin in the browser's eyes, so it could fetch `GET /` (which embeds the token) and then drive `POST /api`. All dashboard requests now require a loopback `Host` header (`127.0.0.1:<port>` / `localhost:<port>`) and 403 otherwise

### Added

- Type-hint gist tool registration: `_tool_*` functions with type hints are auto-discovered as MCP tools — schema inferred from parameter annotations/defaults and the first docstring line. Replaces the two-piece `__repld_tools__` + `_tool_*(args: dict)` convention with a single typed function declaration
- Session registry: every kernel writes `$XDG_RUNTIME_DIR/repld/sessions/<pid>.json` on boot and removes it on shutdown, so any repld instance (or its dashboard) can enumerate live siblings. `repld.sessions.list_sessions()` prunes dead PIDs lazily
- Graceful browser disconnect: `browser.disconnect(port=)` now unpins tabs (removes pill + beforeunload guard + heartbeat) before closing the WebSocket, and returns a summary string. `browser_detach` MCP tool gains `target` (detach one tab) and `port` (disconnect a whole Chrome instance) params alongside the existing `pattern`
- Dashboard sidebar: left rail listing all live repld sessions (project name, uptime, status dot), with the current session highlighted and siblings linking to their own dashboard. New "Connections" tab shows per-port browser connections, expandable to individual targets, with disconnect/detach buttons
- `no_display(value)` builtin: return a value from a cell without the auto-display hook re-printing it, while still binding `_`/`_N` and surviving direct assignment (`x = await foo()`) for programmatic use — for functions that already print their own output
- `repld browser` subcommand: re-execs `repld` under `uv run` with the `browser` extra (`duckdb`+`websockets`), so browser tools work in any project without adding `repld-tool` as a dependency. Detects and preserves a local editable checkout (via `direct_url.json` distribution metadata) instead of silently swapping to the published package
- `tab.scroll(selector, dy=0, dx=0)`: touch-scroll a container by pixel offset — sugar over `swipe()` that resolves the selector to its center and swipes the opposite direction (scrollBy semantics: positive `dy` scrolls down, positive `dx` scrolls right)

### Changed

- `Browser.from_profile(path)` replaced by `browser.connect(profile=path)` — the classmethod returned a bare `Browser` outside the pool, so MCP tools and the dashboard never saw its tabs; the pool form resolves the port from `DevToolsActivePort` and connects normally
- `gists.py` split: dependency management (`scan_deps`/`install_deps`) now lives in `gist_deps.py`, cross-project links (`add_link`/`remove_link`/`link_targets`/manifest handling) in `gist_links.py` — import machinery, AST introspection, tool scanning, and the registry stay in `gists.py`
- `ask()` now accepts `tab=` like `confirm()`/`choose()` — routed for symmetry, though the pill UI has no text input so the response is still typed in the terminal (previously passing `tab=` raised TypeError)
- `tab.label` (colored identification bar, survives navigation) is now documented in `repld help browser` and the browser guide
- `BrowserSession.attach()` accepts the caller's target-info dict and skips a redundant `Target.getTargets` round-trip — `watch()` on N matching tabs no longer issues N full target listings
- Gist AST parsing is memoized on file mtime — a single MCP `initialize` previously re-parsed every gist file four times (docstring scan, signature, usage, tools)
- `repld exec` consumes every `--socket` flag occurrence (first value wins) instead of only stripping the first `--socket PATH` pair
- Gist registry writes are skipped after the first import of a given gist per kernel process (previously a full read-parse-write of the registry JSON on every re-import)
- Importing `repld.display` no longer asserts on `sys.__stdout__`/`sys.__stdin__` at import time, so `--no-display` works in stdio-less environments; display mode checks at startup instead
- `browser_screenshot`'s resize step now uses Pillow instead of a hand-rolled PNG decoder (new `pillow` dependency in the `browser` extra) — handles every PNG variant Chrome can emit and runs in a thread executor instead of blocking the kernel's shared asyncio loop for the ~150-200ms a resize takes on realistic screenshot sizes
- `repld gist new` template scaffolds the new typed `_tool_*` pattern (no `__repld_tools__`)
- `__repld_tools__` still works as a legacy override for custom schemas, but prints a one-time-per-gist deprecation warning at boot
- Kernel boot no longer silently reconnects Chrome ports and re-watches tab patterns from the previous session's dashboard hint — it now prompts on the terminal (`[Y/n]`, default yes) before restoring. Headless boot (`--no-display`) or non-tty stdin skips the restore entirely rather than blocking on a prompt no one can answer
- Browser tab pin state (`_pinned`, `_pin_reason`, `_pin_origin`, `_heartbeat_task`) now lives on `CDPSession` instead of `Tab` — `Tab` wrappers are recreated on every `get()`/`_iter_tabs()` call, so pin state used to reset whenever a tab was re-fetched. `CDPSession` persists for the life of the attachment, matching the existing pattern for `capture_bodies`
- `Tab.fetch()` / `browser_fetch`: string request bodies now default to `Content-Type: application/x-www-form-urlencoded` (dict bodies unchanged, still `application/json`); caller `headers` override, matched case-insensitively
- `BrowserPool.get()`'s cross-browser retry loop caught bare `RuntimeError`, which could mask a real CDP/ready-signal/reattach failure as "try the next browser" instead of surfacing it. A dedicated `TabNotFoundError` now carries the "no such tab" case specifically, and the retry only catches that
- Several rounds of internal cleanup from codebase health passes: kernel boot split into phase helpers; duplicated ready-signal polling, `__repld_usage__` extraction, AST/warn-once parsing (`__repld_tools__`/`__repld_deps__`), target-ID parsing, tool-venv `sys.path` setup, attach+enable_fetch+wrap, `push_channel` call sites, dashboard `_bound_port`, terminal-bypass writes, heartbeat constants, `INSERT INTO` event-store statements, and doc-resource lookups each consolidated into one helper/constant; `tasks.snapshot()`/`kernel.preview_since()`/`gists._read_registry()` added as proper public seams instead of reaching into another module's private state; `_gate()` gained per-kind overloads instead of a `type: ignore`; assorted doc drift fixed (`browser.patterns()` being a property, `browser_key`'s description, selector/deps docs, GUIDE's builtins recap documented as the sanctioned doc-overlap exception)

### Fixed

- Cross-process JSON files (lockfile, dashboard hint, session registry entries, gist registry, link manifest) were written with plain `write_text`, so a crash mid-write could leave a truncated file for concurrent readers (the bridge and `repld exec` read the lockfile/hint on every connect). All five now go through one tmp-then-`os.replace` helper; the dashboard hint's `0600` mode also lands before the file becomes visible instead of just after
- Dev-checkout kernels prepended the tool-venv gist-deps dir (`~/.local/share/repld/deps`) to `sys.path`, shadowing the project venv's site-packages with extension modules built for a different interpreter — a stale Pillow there silently disabled the `browser` builtin at boot. The dir is now only added when actually running from the uv tool venv, matching `install_deps`'s gating
- `browser.connect()` with no port ignored `REPLD_CHROME_PORT` and always defaulted to 9222; it now honors the env var like the rest of the browser layer
- The per-tab DuckDB event store was read (`tab.network()`/`console()`/`body()` MCP tools) from IPC reader threads while the kernel loop wrote events through the same connection object — DuckDB connections aren't thread-safe. Reads and `clear()` now run on a per-call cursor (duplicated connection, DuckDB's sanctioned cross-thread pattern)
- `get_task` with an unknown `task_id` returned a *successful* response whose `_meta` carried only `{task_id, error}` — no `done`/`text` fields — instead of a JSON-RPC error like `cancel` does for bad input
- `repld help browser` listed `tab.controls()` and `tab.invoke()` under the sync DuckDB-query heading; both are async (calling them bare returns a coroutine). The browser guide's `controls()` entry also didn't say it's async
- `tab.capture_bodies` / `tab.label` setters fell back to the deprecated `asyncio.get_event_loop()` when the session had no loop — now raise a clear `RuntimeError` instead (the fallback was unreachable in practice; the loop is always set at attach)
- `__repld_deps__` requirements with extras (e.g. `httpx[http2]>=0.27`) were falsely flagged as missing on every boot — the parsed package name kept the `[...]` suffix, which `importlib.util.find_spec` can never resolve
- Cell execution counter (`_N`/`_` history) could race and hand out duplicate numbers when two MCP sessions called `exec` concurrently, since the increment wasn't atomic across IPC reader threads
- `repld gist add <name>` failed for gists that are only ever invoked as MCP tools (never `import`ed by user code) — they were never written to the cross-project gist registry
- `browser_screenshot` silently returned the untouched, full-size PNG (with no error) for any screenshot that wasn't 8-bit RGB/RGBA — while still reporting the *intended* downscaled dimensions in the response metadata, so callers had no way to tell the image didn't actually match what was reported
- `Tab.sse()` / `Tab.lifecycle()` queried with `LIMIT 500` but no `ORDER BY`, while their backing views (`sse_entries`, `lifecycle_entries`) are defined oldest-first. Once a session passed 500 SSE messages or lifecycle events, these methods silently returned the *oldest* entries instead of the most recent — the opposite of every sibling query method (`network()`, `console()`)
- Browser doc drift: the `repld help browser` topic documented `tab.type_text(..., enter=)` (the real parameter is `press_enter=`) and neither it nor `docs/browser` listed `tab.key()`; the `confirm()`/`choose()` type stubs were missing the `tab=` parameter that routes gates to a pinned tab's pill UI
- `BrowserSession.connect()` fetched `/json/version` with a synchronous `urllib.request.urlopen(timeout=5)` on the kernel's shared asyncio loop — every connect *and* auto-reconnect could stall the whole kernel for up to 5s when Chrome was slow or unreachable. Now runs in a thread via `asyncio.to_thread`
- `tab.body()` / `row.body()` called from `exec` code (which runs *on* the kernel loop) deadlocked for 10s and then errored whenever the body wasn't in the capture store — the sync CDP fallback blocked the very loop it needed to run its coroutine on. Now fails fast with guidance to use `await tab.cdp('Network.getResponseBody', ...)` instead; the thread-side (MCP tool) path is unchanged
- `browser_screenshot` wrote the PNG to disk synchronously on the kernel loop; the write now runs in a thread executor like the resize step
- Tab label state (`tab.label`) lived on the ephemeral `Tab` wrapper, so re-labelling a re-fetched tab orphaned the previous label's injected script and DOM bar instead of replacing it. Label state now lives on `CDPSession`, matching pin state
- Re-attach with a CSS `ready=` selector always timed out: the ready poll held a `DOM.getDocument` nodeId from before the page settled, which goes stale when the document is replaced mid-load and then silently never matches. The poll now evaluates `document.querySelector(...)` via `Runtime.evaluate`
- `_parse_pkg_name` split multi-clause requirements (`foo>=1.0,!=1.2`) at whichever version specifier set iteration found first, sometimes producing a mangled package name and a spurious install prompt. Now splits at the earliest-occurring specifier
- Channel-kinds doc in `repld help exec` was missing `pin_lost` and `browser_disconnect`
- A gist declaring a dep whose dotted parent package is missing (e.g. `__repld_deps__ = ["ruamel.yaml"]`) crashed kernel boot — `importlib.util.find_spec` raises `ModuleNotFoundError` for such names instead of returning `None`; now treated as "not importable"
- `resources/read` truncated every resource to the 4KB exec-output preview, so `repld://docs/*` never returned the actual docs to MCP clients (only a head/tail preview plus a local spill path). Resources now return full text up to 64KB — only the unbounded browser network/console dumps can still spill — and honor each resource's declared mimeType (`repld://browser/controls` was declared `application/json` but always served `text/plain`)
- The dashboard's per-tab Detach button never worked: `BrowserPool.snapshot()` built target IDs without lowercasing while the detach lookup compares lowercased, so every click returned "Target not found"
- HMR/navigation re-attach built a brand-new CDP session, silently discarding the tab's event history, body-capture state, and pin/label state, and leaking the old session's DuckDB connection. Re-attach now preserves the session in place (same mechanism as Chrome-restart reconnect) and re-registers the label script
- `tap`/`swipe` and `browser_tree` bypassed the session-gone recovery wrapper, so touch input and tree reads failed permanently after an HMR reload while clicks recovered
- Every browser mutation tool polled a heavyweight DuckDB HAR view at 20Hz *synchronously on the kernel loop* while waiting for network idle; settle now reads an in-memory in-flight counter maintained on the event path
- `repld gist new -h` / `add -h` / `rm -h` treated `-h` as a gist name (or exited non-zero); they now print usage and exit 0
- Scaffolded gists (`repld gist new`) shipped an unused `import os` that lint flags in the user's project
- Doc drift: `repld help browser` claimed CSS selectors use `DOM.getBoxModel` (the code uses `DOM.getContentQuads`) and understated `ready=` as CSS-only (it also accepts JS expressions)
- Missing `task_id` on `get_task`/`cancel` returned a generic internal error (`-32603 KeyError`) instead of the proper invalid-params error (`-32602`)
- Multi-line `str` cell results print verbatim instead of being `repr()`-escaped into an unreadable single line with literal `\n`s
- `repld://gists/{name}` signature listings no longer render `@property`/`@cached_property` methods with call parens (was misleading agents into calling e.g. `.pid()` and getting a `TypeError`)
- `browser_fetch` / `Tab.fetch()` silently sent string bodies with no `Content-Type`, so the browser defaulted to `text/plain` and form-decoding servers saw an empty form — root cause was in `Tab.fetch()`'s header defaulting, not the MCP transport
- `browser_fetch` tool schema: `body` had no declared `type`, so MCP clients could silently flatten a dict argument to a JSON string instead of sending it as an object. Now typed `["object", "string"]`, matching what the handler actually accepts
- `no_display(value)` only unwrapped on a cell's bare last expression — direct assignment (`x = await foo()`) left `x` bound to the internal wrapper object instead of the real value, contradicting its own "still returning it... for programmatic use" contract. `compile_cell()` now also collects top-level simple-assignment targets (`x = ...`, chained `x = y = ...`, annotated `x: T = ...`) and `run_cell()` unwraps `_NoDisplay` off them after they're bound. Doesn't cover tuple/list/starred/attribute/subscript targets or walrus expressions nested in larger expressions
- `browser.watch(pattern)` silently reported "Attached 0 new tab(s)" when a matching target existed but the CDP `Target.attachToTarget` call failed (e.g. another debugger already attached to it) — the exception was swallowed and logged only at `DEBUG` (no logging is configured anywhere in the package, so it was never actually emitted). The returned summary now appends `N attach attempt(s) failed: <target>: <reason>` when any attach errors, instead of looking identical to "nothing matched the pattern"
- `BrowserJSError.stack` was always a copy of `.text` (never an actual stack trace), contradicting the docs' claim of a "preserved stack trace". Now parses CDP `exceptionDetails.stackTrace.callFrames` into a real multi-frame string
- Kernel boot swallowed dashboard-start, Chrome-port-reconnect, and pattern-re-watch failures with a bare `except: pass` — a broken dashboard import or failed session restore was invisible. Now logged to stderr
- `repld exec` had no `--socket` flag despite `repld bridge` supporting one, so pointing `exec` at a kernel on a non-default socket path required setting `REPLD_SOCKET` instead
- `Tab._wait_ready()` silently no-op'd on navigate/reload whenever `ready=` wasn't explicitly passed (the common case) — `self._ready` was `None` so the method returned immediately, skipping even the default `document.readyState === 'complete'` wait. Now falls back to that expression instead of returning early
- `Browser.detach(pattern=...)` (and detach-all) never unpinned tabs before detaching, unlike `detach_target()` — a pinned tab's pill, beforeunload guard, and heartbeat task leaked whenever it was detached via a pattern or `detach()` with no argument
- `resolve_gate()` could raise (or silently do nothing, depending on timing) when the terminal and a pinned tab's pill raced to resolve the same human-gate — `Future.set_result()` on an already-resolved future raises `InvalidStateError`, which wasn't caught. First responder now always wins cleanly
- Gist registry writes (`_register()`) crashed on a corrupt `gist-registry.json` instead of resetting it, unlike the read path (`registry()`); both now handle corruption the same way
- `_every_registry` (the set of active `@every` tickers) was mutated from the asyncio loop thread, sync-cell threads, and the dashboard's HTTP thread with no lock — the same missing-lock bug class as the task registry, just not yet hit in practice
- `_tasks` (the task registry) had no lock guarding it against concurrent watchdog-thread/IPC-reader-thread access; entries were also never evicted after completion, leaking forever in a long-running kernel. Now locked and evicted 1h after `done_event`
- `BrowserPool.get(target, timeout=N)` gave each connected Chrome instance the *full* timeout before trying the next one, so with N connected browsers a "not found" could take up to N×timeout instead of timeout total. Now shares one deadline across all browsers
- `Tab.capture_bodies` setter flipped the visible flag before `enable_fetch()`/`disable_fetch()` had actually finished (or even started, since the CDP call is fire-and-forget from a sync setter) — code reading `capture_bodies` right after setting it could see the new value while Fetch interception was still in its old state
- `_pick_victim` (the loop-watchdog's kill-candidate scan) iterated `tasks._tasks.values()` directly instead of a snapshot, risking a `RuntimeError: dictionary changed size during iteration` if a task was added or finalized mid-scan
- `hint_for_name()` (the "did you mean to import this gist?" suggestion) only scanned `_installed_dirs`, so it never suggested a gist that was only present via cross-project linking (`repld gist add`)
- `observe.py`'s iframe-tree attachment matched on a substring of the accessible name, so any node whose name happened to contain "Iframe" could be misattached as a child iframe's tree root
- `gists.install()` didn't update the existing `_GistFinder`'s directory list on repeat calls (e.g. after `repld gist add`), leaving the finder stale while `_installed_dirs` (and therefore `_find_gist`/`_iter_gist_files`) had already moved on
- `Tab.cdp()` (the raw-CDP passthrough MCP tool) called the session directly instead of going through `_exec`, so it — unlike every other `Tab` method — couldn't recover from a stale session after an HMR reattach
- `resolve_tool()` let a broken gist's import error escape `tools/call` instead of failing soft with a warning, the way `scan_tools()` already does for `tools/list`
- `_Tee.write`'s lazy spill-file open had no lock, so two threads sharing a `task_id` (a sync cell's `asyncio.to_thread` worker racing the loop thread) could both open the spill file, leaking the first handle and losing its output; `Tab.pin()` checked-then-set `_pinned` across two `await`s, so a concurrent `pin()` call could pass the guard twice and leak a heartbeat task that later reset `_pinned=False` out from under the real one; `CDPSession.enable_fetch()`/`disable_fetch()` had the same check-await-set gap
- `browser.get(<target-id>)` raised `TabNotFoundError` when another `attach()` was already in flight for that exact target, instead of retrying like the glob-based lookup does — extracted the shared poll interval into `_ATTACH_POLL_INTERVAL_S`
- `Browser.detach_target()` let unpin/detach exceptions propagate while `detach()` swallowed them — same operation, inconsistent error handling; both now go through one `_unpin_and_detach()` helper
- `Tab.fetch()` / `browser_fetch` always read the response as `r.text()`, so binary payloads (ZIP, PDF, image, protobuf) came back as mangled mojibake instead of the actual bytes. Now reads `arrayBuffer()` and probes UTF-8 validity via `TextDecoder(..., {fatal: true})` — text responses are unchanged (JSON still auto-parsed), invalid UTF-8 is base64-encoded (native `Uint8Array.prototype.toBase64()` when available, chunked `btoa` fallback otherwise) and returned as `base64Encoded: true`, matching the `{body, base64Encoded}` shape `tab.body()` already uses
- `gists.py`'s tool-schema builder silently mapped any unrecognized parameter type (e.g. `bytes`, `Path`, `Optional[str]`) to JSON Schema `"string"` with no warning, unlike every other malformed-input path in the file; `gist_deps.py`'s `__repld_deps__` scanner had the same silent-fallback gap for non-list values

## [0.0.24] - 2026-06-24
