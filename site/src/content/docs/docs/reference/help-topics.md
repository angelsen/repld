---
title: Exec & pushes
description: exec, defer, every, notify, ask/confirm/choose, and push messages.
slug: docs/reference/exec
---

## exec

```python
exec(code, timeout=2.0)
```

Execute Python in the shared `__main__`. Returns inline when the cell ends within `timeout`. Past it, a client that takes MCP tasks (interactive Claude Code, `claude --bg`) gets a task under the kernel's own task id: the call returns, the client polls, and the result is delivered when the cell ends. A client with no tasks (`claude -p`) has its call held open until the cell ends, whatever `timeout` said. An `exec` cell sends no completion push. `timeout` only chooses how long to wait inline, so leave it out unless you want a longer inline wait. A cell that asks a human hands over at once (see Human gates).

The result is text, and a value is shown as its Python repr, so `print(json.dumps(x))` when the caller will parse it. Calls from one session run concurrently. Escape stops the cell; ending the session does not. A kernel that dies under a task fails the task, and the next call starts a fresh kernel with an empty `__main__`.

repld speaks MCP revision 2026-07-28 only (measured with Claude Code 2.1.332); a client that opens with `initialize` is refused.

### Code Mode sessions

`REPLD_CODE_MODE=1` in the bridge's environment, read once at bridge start, shapes that session's `exec` results for a script instead of a reader (Claude Code's Code Mode, where a script calls `await mcp__repld__exec({code})`):

| Result               | Unset                            | `REPLD_CODE_MODE=1`                                        |
| -------------------- | -------------------------------- | ---------------------------------------------------------- |
| A cell's value       | Python repr                      | JSON when `json.dumps` accepts it, else the repr           |
| No output, no value  | `(no output)`                    | `null`                                                     |
| Cell past `timeout`  | an MCP task, its result prose    | an MCP task, its result in the shapes of this table        |
| Output past the preview size | head+tail preview and the path | `{"truncated": true, "spill_path": "/path", "bytes": N}` |
| `cancel`             | `cancel task=<id>: accepted`     | `{"task_id": "...", "cancelled": true}`                    |

A cell that raises is the same in both: the call fails with the traceback text. `get_task`, `cancel` and gist tools answer such a session in JSON text alone, with no `structuredContent` and no `outputSchema` in `tools/list`, because a script receives `structuredContent` as a string and JSON text as an object. A gist tool's output past the preview size is the same `{"truncated": true, ...}` pointer. The `browser_*` tools stay prose meant for a model; a script that wants browser data calls `exec` on the `browser` object (`(await browser.get('x')).network()`) and gets a JSON value. `print()` output is untouched, so a cell that prints and also returns a value is still mixed text.

A script's call returns a slow cell's value only when Claude Code waits on MCP tasks: start `claude` with `CLAUDE_CODE_DISABLE_MCP_TASK_BACKGROUND=1` beside `REPLD_CODE_MODE=1`. Without it the script gets the client's "moved to the background" sentence, a string, and the result reaches the model later. A gate in the cell shows its dialog while the script waits, and Escape cancels the cell. `defer()` returns its task id to the script, and `get_task` and `cancel` take it.

The variable is a promise by whoever sets it. repld cannot see whether Code Mode is really on (Claude Code can refuse it at start-up with the variable set), and an ordinary session with it set reads JSON where it expects prose. Set it only for an interactive Code Mode launch, never for `claude -p` or `--bg`.

Output spills to `$XDG_RUNTIME_DIR/repld/{pid}-{tid}.out` from byte 1. The inline response carries a head+tail preview and the spill path.

### Result history

| Variable    | Description      |
| ----------- | ---------------- |
| `_`         | Last result      |
| `__`, `___` | Previous two     |
| `_N`        | Result of cell N |

Top-level `await` is supported, and it decides where the cell runs. A cell with a top-level `await` runs on the kernel's shared loop, so sync I/O in it (a big file read, `requests.get`) stalls every session and cell until it returns, and triggers `loop_blocked`. A cell without one runs in a worker thread, where the same sync I/O stalls nothing.

## no_display

```python
no_display(value) → value
```

Return a value from a cell without the auto-display hook re-printing it — still binds `_`/`_N`, and still unwraps on direct assignment (`x = no_display(await foo())`). For functions that already print their own output.

## defer

```python
defer(coro, label=None) → task_id
```

Fire-and-forget. The coroutine runs in the background; a `task_done` push arrives on completion, as a message ending `[repld push kind="task_done" ...]`. Visible to `get_task` and `cancel`.

## @every

```python
@every(seconds, label=None, delay=0, tab=None)
def fn(): ...
```

Periodic ticker. The first tick runs immediately unless `delay=` holds it back — use that when you're watching something you just started, or the first check races its warmup and a false negative sends the ticker after something that was about to be fine. The decorated function gets a `.cancel()` method. Errors don't stop the ticker — they push an `every` channel notification with the traceback.

`tab=<pattern>` resolves `browser.get(pattern)` fresh on every tick and passes the live `Tab` to `fn`, so a ticker acting on a browser tab across hours or days doesn't need a captured-once `Tab` that goes stale across a navigation or crash. A missing match errors that tick but the ticker survives, and self-heals once a matching tab reappears. Registering with `tab=` on a kernel with no browser builtin refuses immediately rather than erroring on every tick forever.

A ticker outlives the cell that registered it, so its output is ambient: rendered unattributed and uncapped, not charged against that cell's budget.

```python
every.list()        # active EveryHandles
every.cancel_all()  # stop all tickers
```

## notify

```python
notify(content, *, session=None, exclude=None, **meta)
```

Push a message to the agent. It arrives from `repld-<kind>`, ending in the line `[repld push kind="..." ...]` that carries the metadata.

A push that was written is not always read. Claude Code (read from 2.1.332; the limits can change) drops a push identical to the previous one inside 30 s, metadata included, and everything past 30 pushes in a burst (one more every 2 s), counted over every push kind a kernel sends that session, `task_done` included. A changing meta value (`n=3`) keeps two equal messages apart; send one summary, not a push per item; a completion that never arrived is still in `get_task(task_id)`.

`session=<claude_session_id>` targets one connected Claude Code session instead of broadcasting — returns `True` if delivered, `False` if that session isn't connected (no fallback to broadcast). `exclude=<claude_session_id>` — only meaningful with `session` left at its default — skips that one session from an otherwise-broadcast push, e.g. a self-report whose caller already has the result synchronously and doesn't need it echoed back.

```python
claude_sessions() → [(claude_session_id, project_dir, kind), ...]
current_session_id() → str | None
```

`claude_sessions()` lists every connected MCP session. `kind` is `"bg"` for a `claude --bg` worker, else `None`. `current_session_id()` returns the id of whoever triggered the code currently running — the same id `notify()`'s `session=`/`exclude=` take — or `None` with nothing to attribute to.

The id is read once from `CLAUDE_CODE_SESSION_ID` when the bridge starts. A push is written to that session's inbox socket, which outlives `/clear` and a resume, so nothing needs re-keying; `repld rebind` is gone.

## Human gates

```python
await ask(prompt, *, tab=None, default=None, timeout=None) → str
await confirm(prompt, *, tab=None, default=None, timeout=None)  → bool
await choose(prompt, options, *, tab=None, default=None, timeout=None) → str
await form(prompt, fields, *, required=None, timeout=None)      → dict
```

`form()` asks several typed fields in one prompt. A field is `str`, `int`, `float`, `bool`, a list of strings (a choice) or a dict holding a primitive JSON-schema property (`{"type": "integer", "minimum": 1}`); nested values raise `ValueError`. Without a dialog it is answered as one JSON object. No gate takes a secret: `ask(secret=True)` raises, so read a password or token from the environment (`./.env`).

`tab=` routes the gate to a pinned tab's pill (requires `tab.pin()`); `ask` accepts it for symmetry but the pill has no text input. Without a `default`, an expired `timeout` raises `TimeoutError`.

These block the cell until a human responds. The surfaces race, first to resolve wins:

1. **A Claude Code dialog** on the session that ran the cell, for a gate the cell itself opened. Accept answers; Decline is a no (`confirm` returns `False`, the others raise `GateDeclined`); Esc answers nothing and leaves the gate open for the surfaces below. `claude -p` asks nobody: its call returns text naming the gate and the answer command. A gate opened from `defer()` has no dialog.
2. **The kernel's own pane**, if you started it with `repld` and it has a terminal.
3. **A pinned browser tab's pill UI**, for `confirm` and `choose` (the pill is a row of buttons with no text input, so an `ask` never renders there).
4. **`repld gate answer <id> <value>`** from any terminal, and the dashboard's gate strip.

The CLI route always exists. A gate with no dialog (from `defer()`, or the bootstrap) sends an `awaiting_human` push that carries the literal command to run:

```bash
repld gate                              # list what's pending
repld gate answer g3f2a1 yes
repld gate answer g3f2a1 deploy now     # free text, no quoting needed
```

`y`/`n`, an option name, and a 1-based option number all mean the same thing whichever surface answers. Pass `timeout=` to stop a gate parking a cell indefinitely. Claude Code does not poll while its dialog is open (read from 2.1.332), so the dialog outlives the timeout and an answer given there afterwards is dropped: the gate already raised `TimeoutError` or returned its default. Esc closes the dialog and keeps the client polling; answer with `repld gate answer`, the pane, the pill or the dashboard before the timeout.

Gates are deliberately **not** MCP tools — an agent able to answer its own `confirm()` defeats the primitive.

## Push kinds

| Kind                                                                           | Source                                                                     |
| ------------------------------------------------------------------------------ | -------------------------------------------------------------------------- |
| `task_done`                                                                    | a `defer()` task finished (an `exec` cell sends none)                      |
| `every`                                                                        | periodic tick result or error (`label` in meta)                            |
| `awaiting_human`                                                               | a gate with no dialog is pending (carries the answer command when headless) |
| `bg_task_error`                                                                | uncaught exception in background task                                      |
| `loop_blocked`                                                                 | asyncio loop blocked > 5s                                                  |
| `loop_kill`                                                                    | watchdog cancelled the task holding the loop                               |
| `loop_unblocked`                                                               | a reported block ended                                                     |
| `init_loaded`                                                                  | `repld_init.py` ran at boot — `__main__` is pre-populated                  |
| `init_error`                                                                   | `repld_init.py` raised                                                     |
| `venv`                                                                         | a project venv was adopted onto the running kernel                         |
| `console_error`                                                                | `console.error` or uncaught exception on a tab you claim                   |
| `pin_lost`                                                                     | a pinned tab navigated cross-origin, or the human pressed Unpin            |
| `controls`                                                                     | `window.controls` action observation                                       |
| `dialog`                                                                       | native JS dialog answered, or waiting for the human                        |
| `filechooser`                                                                  | native file chooser opened: resolved (pre-armed) or left open              |
| `captcha`                                                                      | a captcha needs a human, or was solved                                     |
| `auth`                                                                         | HTTP auth challenge cancelled (no pre-arm) or left to Chrome's prompt      |
| `download_started` / `download_done` / `download_canceled`                     | a download on a tab you claim                                              |
| `tab_crashed`                                                                  | a tab's renderer crashed; navigate or reload revives it                    |
| `tab_closed`                                                                   | a tab you claim was closed from outside repld                              |
| `browser_disconnected`                                                         | a `url=` browser was retired (reason in the text); broadcast               |
| `browser_reconnected`                                                          | Chrome reconnected and a live tab failed to re-attach; broadcast          |
| `browser_warning`                                                              | a drag endpoint was occluded                                               |
| `browser_connect` / `browser_disconnect` / `browser_watch` / `browser_unwatch` | dashboard browser actions                                                  |

`loop_blocked` fires once a probe on the kernel loop misses `REPLD_LOOP_BLOCK_THRESHOLD` (default 5 s). It names the task holding the loop and the top of its stack, led by a `blocked at:` line naming the innermost frame outside the stdlib and installed packages (the call that chose to block), and a `loop_unblocked` with `blocked_s` follows when the block ends. Past `REPLD_LOOP_KILL_THRESHOLD` (default 30 s; `0` disables) the watchdog asks that task to cancel. The cancel can't interrupt synchronous code; it lands at the task's next `await`.

A bare `notify("...")` carries **no** kind at all — meta is whatever keywords you passed. Pass `kind=` yourself if you want to filter on it.

A task's completion is pushed to the session that started it; ambient output (`@every`, browser connect/disconnect, bare `notify()`) is broadcast. Every per-tab browser push (console errors, `controls`, dialogs, downloads and the rest) goes to the session that owns or is driving that tab, and is dropped when there is none; only `browser_disconnected`/`browser_reconnected` broadcast. `loop_blocked`/`loop_kill`/`loop_unblocked` go to the session whose task holds the loop, and broadcast when that session is gone.

## get_task / cancel

```python
get_task(task_id) → {done, text, spill_path, ...}
cancel(task_id)   → {cancelled: bool}
```

`cancel` only works on `await`-yielding code — tight sync loops (`while True: pass`) can't be preempted.

A session that has ended never sees a later push: a one-shot client (`claude -p`) is gone before a `defer()` task completes. If you need a deferred task's result there, poll `get_task(task_id)` yourself in a loop before ending your turn.

From a terminal instead of the agent, `repld tasks wait <task_id>` blocks on the same task and exits 0 on success or 1 on an exception or unknown id; `repld tasks cancel <task_id>` is the CLI face of `cancel`, exiting 0 if accepted. `repld tasks` alone lists every in-flight task and ticker.
