# repld

A live Python kernel for your agent. Shared namespace, push notifications, a scriptable browser, and one-off code that hardens into tools.

```bash
uv tool install repld-tool
```

## What it does

- **Persistent kernel** — one long-running Python process in your project directory. State survives across turns.
- **Shared namespace** — you and the agent operate on the same `__main__`. Inspect its variables, patch its functions, take over mid-task.
- **Push** — a slow cell becomes a background task whose result comes back by itself; deferred jobs, timers, file watchers, and webhooks push a message to the session. The agent reacts; it never polls.
- **Browser** — attach to your logged-in Chrome via CDP. Every mutation settles, then returns what changed in the accessibility tree, the network delta, and the console delta.
- **Gists** — plain Python files the kernel hot-reloads. Reverse-engineer an API once, import it forever, link it across projects, register it as an MCP tool.

## Install

```bash
uv tool install repld-tool        # global install (recommended)

cd your-project
claude mcp add repld -- repld bridge   # register it with the client
claude
```

repld speaks MCP revision 2026-07-28 only (measured with Claude Code 2.1.332).

You don't have to start the kernel yourself: `repld bridge` spawns a headless
one for the project if none is running, and restarts it if it dies. Run `repld`
in a terminal when you want the live display instead — either way, `repld log -f`
tails it, `repld status` shows what's running, `repld tasks` lists in-flight
`defer()` tasks and `@every` tickers (`repld tasks wait <id>` / `cancel <id>`
block on or stop one), and `repld stop` shuts it down. `repld start` spawns the
headless kernel eagerly (a no-op if one is up), for hooks like SessionStart that
run before any bridge would. Git worktrees get their own kernel by default;
register `repld --project-git bridge` to have them share the main checkout's
([details](https://angelsen.github.io/repld/docs/guides/getting-started/#git-worktrees)).
Runtime state lives under `$XDG_RUNTIME_DIR/repld/`, so nothing lands in your
project directory and there's nothing to `.gitignore`.

Coming from 0.1.x, that last part is new, and the files the old version wrote
into your projects are still there — see
[Upgrading to 0.2](https://angelsen.github.io/repld/docs/guides/upgrading/).

For browser integration, start the kernel with `repld browser` instead of `repld` — it re-execs under `uv run` with the `browser` and `http` extras (`duckdb`, `websockets`, `pillow`, `httpx`) for that invocation, so no project changes are needed. Or install both extras permanently with `uv tool install repld-tool[browser,http]` — `http` is what `tab.http_client()` needs, and a `uv tool install` names the *whole* set of extras, so installing `[http]` alone later would drop `browser`.

## Quick example

```python
# runs inline — result returned immediately
import httpx
httpx.get("https://api.example.com/status").json()

# long-running — becomes a background task; its result is delivered when it ends
import asyncio
await asyncio.sleep(30)
notify("done", kind="migration")
```

Autonomous worker:

```python
@every(300)
async def check_overdue():
    for inv in await erp.get_overdue():
        notify(f"Overdue: {inv.customer} — {inv.amount}",
               kind="overdue", invoice_id=inv.id)
```

The kernel runs the watcher; the agent reacts to each pushed message.

## With an existing app

`repld` inherits your project's environment. A `repld_init.py` at the project root is executed into `__main__` when a kernel boots — by every kernel for that project, including the headless one the bridge starts for you:

```python
from myapp.main import app
from myapp.db import async_session_maker
import asyncio, uvicorn

asyncio.create_task(uvicorn.Server(
    uvicorn.Config(app, host="127.0.0.1", port=8000, log_level="warning")
).serve())

session = async_session_maker()
print("FastAPI on :8000, db session ready")
```

Nothing to pass — open `claude` (or run `repld` for the live display) and the agent has a live handle on your running app: inspect routes, query the ORM, call handlers directly.

## Tools

**Core:**

| Tool | What it does |
|------|-------------|
| `exec` | Execute Python. Returns inline within timeout (default 2s); otherwise the call becomes an MCP task and its result is delivered when the cell ends. |
| `get_task` | Status + head/tail preview of a running task's output. |
| `cancel` | Cancel a running task by id. |
| `repld_restart` | Restart the kernel, discarding in-memory state. The MCP session survives — the bridge respawns and replays the handshake. Not needed for gist edits; those auto-reload. |

`repld_restart` is served by the bridge rather than the kernel, since a kernel can't answer "restart yourself" without the reply dying in flight.

**Browser** (run `repld browser` instead of `repld`, or `uv tool install repld-tool[browser,http]`):

| Tool | What it does |
|------|-------------|
| `browser_watch` | Watch URL pattern, auto-attach matching tabs. |
| `browser_tabs` | List attached tabs. |
| `browser_pages` | List all Chrome targets. |
| `browser_js` | Evaluate JavaScript (REPL semantics, top-level await). |
| `browser_network` | Query captured traffic (HAR-style, DuckDB). |
| `browser_request` | Full HAR entry — headers, postData, timing. |
| `browser_body` | Response body for a captured request. |
| `browser_fetch` | In-page fetch (inherits auth/cookies). |
| `browser_click` | Click element (auto-waits, returns observation). |
| `browser_type` | Type into element. |
| `browser_select` | Select an option in a dropdown or custom listbox widget. |
| `browser_hover` | Move the mouse over an element and leave it parked there. |
| `browser_drag` | Press, drag, and release across two selectors or points. |
| `browser_key` | Send key press (Enter, Escape, etc). |
| `browser_navigate` | Navigate tab to URL. |
| `browser_open` | Open new tab and navigate. |
| `browser_tree` | Accessibility tree snapshot. |
| `browser_console` | Query console logs and exceptions. |
| `browser_screenshot` | Capture page screenshot. |
| `browser_cdp` | Raw CDP passthrough. |
| `browser_clear` | Reset captured network/console. |
| `browser_detach` | Remove watch pattern, detach tabs. |
| `browser_take` | Make a tab agent-owned: repld answers its dialogs and suppresses its file picker. |
| `browser_release` | Make a tab shared again: dialogs and the file picker go back to the human. |
| `browser_controls` | Discover a page's `window.controls` schema. |
| `browser_invoke` | Invoke a control action, with the full observation pipeline. |
| `browser_set_files` | Resolve an open native file-chooser prompt with local paths. |
| `browser_expect_file_chooser` | Pre-arm paths for a file chooser a following action will open. |
| `browser_expect_auth` | Pre-arm credentials for an HTTP Basic/Digest auth prompt. |
| `browser_grant_permissions` | Pre-authorize camera/mic/geolocation/etc for an origin. |
| `browser_dismiss_dialog` | Dismiss or accept a native `alert`/`confirm`/`prompt` dialog. |

Output from every cell spills to `$XDG_RUNTIME_DIR/repld/` — the inline response carries a head/tail preview plus the spill path. Use standard `Read`/`Grep` tools for full output.

## Kernel builtins

```python
notify(content, **meta)        # push a message to the agent (session=/exclude= to target)
await ask(prompt)              # block on free-form human input
await confirm(prompt)          # block on yes/no
await choose(prompt, options)  # block on pick-one
defer(coro, label=None)        # fire-and-forget, a push on completion
@every(seconds, delay=0)       # periodic ticker, fn.cancel() to stop
no_display(value)              # return a value without re-printing it
claude_sessions()              # connected Claude Code sessions
current_session_id()           # the session that triggered the running code
peers.get("voice-api")         # await .call("gist.fn", ...) runs it in another project's kernel
peer_caller()                  # inside such a call: who asked (kernel, session, chain)
```

A kernel you started with `repld` takes gate answers in its own pane, and a
pinned browser tab takes them through its pill. The headless kernel the bridge
spawns has neither, so it says so in the notification — `repld gate` lists
what's pending and `repld gate answer <id> <value>` resolves it.

## Browser

`repld[browser]` attaches to Chrome via CDP (`--remote-debugging-port=9222`, **Chrome 140+**). You log in normally; the agent sees your traffic, discovers the API surface, and works with your authenticated sessions.

```python
tab = await browser.get("*example.com*")  # find tab by URL glob
tab = await browser.open("https://...")   # open new tab
await browser.watch("*pattern*")          # auto-attach matching tabs

await tab.js("document.title")           # eval JS (top-level await works)
await tab.fetch("/api/data")             # in-page fetch (inherits session)
await tab.click("#submit")               # click; returns a Receipt naming what was hit
await tab.type_text("#search", "query")  # type into element
tab.network(url="*api*")                 # query captured traffic
```

Body capture via Fetch interception means login flows, redirects, and CSRF exchanges are never lost. See [docs/browser.md](docs/browser.md) for the full design.

## Gists

Gists are Python modules in `./gists/` (project) or `~/.repld/gists/` (global) that wrap anything into a callable API. The browser supplies auth; the gist captures the pattern.

```python
# gists/myapp.py
"""MyApp — accounts and transactions."""

class MyApp:
    def __init__(self, tab): self._tab = tab

    @classmethod
    async def connect(cls):
        from __main__ import browser
        tab = await browser.get("*myapp.com*")
        return cls(tab)

    async def accounts(self):
        return (await self._tab.fetch("/api/accounts"))["body"]
```

```python
from myapp import MyApp
app = await MyApp.connect()
await app.accounts()
```

Re-importing after edits auto-reloads. Gists can declare dependencies (`__repld_deps__`), register MCP tools (typed `_tool_*` functions, with `Annotated[T, "..."]` for per-parameter descriptions), and link across projects (`repld gist add <name>`) or clone from git (`repld gist add owner/repo`, with `repld gist pull` to update and `repld gist list` showing what is dirty or behind). A gist that outgrows one file becomes a package (`gists/<name>/__init__.py`), and every public gist is also a `/repld:<name>` skill, with an optional handwritten `SKILL.md` ([Gists guide](https://angelsen.github.io/repld/docs/guides/gists/)). `repld gist fetch <gist-url>` copies someone else's gist in, and `repld gist lint` checks all of it. `repld gist stub <peer> <gist>` generates typed async shims for a gist in another project's running kernel, so its dependencies stay in that project's venv (`repld help peers`). See `repld help gists` for details.

## Scope

`repld` executes arbitrary Python in your project environment. It is a **dev-time tool** — never a runtime dependency. The IPC socket is localhost-only with user-only permissions.

## License

[MIT](LICENSE). The browser extra vendors Playwright's injected-script engine (Apache-2.0) — see [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
