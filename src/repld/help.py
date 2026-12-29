"""Canonical user-facing docs for repld.

`build_instructions()` composes the MCP server instructions from kernel state
(browser connected? which gists?). `OVERVIEW` and `_TOPICS` back `repld help`
and `browser.help()`. The surfaces sit at different depths and do not repeat
each other: a topic is a terse signature cheat-sheet, a doc constant is prose
(rationale, quirks, internals), and where both cover one API the topic points
at the prose rather than restating it. One sanctioned exception: GUIDE_EXEC's
`== Builtins ==` recaps the injected builtins so it reads standalone; keep it
in sync with `_EXEC_MODEL`.

  Instructions (always loaded)  the behavioural model, an index of the skills
  Tool descriptions             per-tool what and gotchas (core_schemas.py, protocol.py)
  Subject skills (on relevance) `BUILTIN_SKILLS`: /repld:exec, browser, peers,
                                gists, each a short body of rules
  Skill files (on demand)       `skill://<skill>/<file>.md`, the topics and doc
                                constants: GUIDE_EXEC, GUIDE_GISTS, BROWSER_GUIDE
                                (behaviour beyond the methods topic; need not
                                name every method), BROWSER_INTERNALS, PLAYBOOK,
                                PRODUCTION, PEERS_GUIDE
"""

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from . import cli_args
from .state import read_lock

# ---------------------------------------------------------------------------
# Composable instruction blocks (agent-facing, behavioral model only)
# ---------------------------------------------------------------------------

# Claude Code cuts server instructions at this many characters (mcp.md, "For MCP
# server authors"); everything past it never reaches the model.
INSTRUCTIONS_BUDGET = 4096
_TOOL_LINE_MAX = 320
_FAILED_LINE_MAX = 600

# Builtins recap also in GUIDE's `== Builtins ==` section; keep in sync.
_EXEC_MODEL = (
    "Execution model: "
    "exec runs code in shared __main__ (top-level await, _ / _N history). It "
    "answers inline when the cell ends within `timeout` (default 2 s); past "
    "that the call becomes a task and you are given its result when the cell "
    "ends (`claude -p` has no tasks: its call is held until then). Leave "
    "`timeout` out, and never wait with `sleep` (in Bash or a cell) or a "
    "raised `timeout`: start the cell or defer() it and end your turn; the "
    "result or push wakes you. "
    "Output is a head+tail preview; the full text is at [full output: /path], "
    "read it with Read/Grep. "
    "defer(coro, label) runs background work and pushes a message ending "
    '`[repld push kind="task_done" ...]` when it ends; every(seconds)(fn) runs '
    "fn periodically; notify(content, **meta) sends a push; "
    "ask()/confirm()/choose()/form() block the cell on a human. Every cell, "
    "ticker and task shares one loop, so sync I/O in an async cell stalls the "
    "kernel. A task that could run continuously (monitoring, polling) should "
    "become defer() + notify() or @every. "
    "Builtins, push kinds, gates and patterns: /repld:exec (or read "
    "skill://exec/SKILL.md)."
)

_BROWSER_MODEL = (
    "Browser: `browser` is in __main__ (browser.get(pattern), browser.open(url)) "
    "and the browser_* tools are listed. Selectors resolve strictly, mutations "
    "return a receipt plus a changes: diff, and a tab you attach to may have a "
    "human on it. Before driving a page: /repld:browser (or read "
    "skill://browser/SKILL.md)."
)

_GISTS_MODEL = (
    "Gists: ~/.repld/gists/ and ./gists/ are on sys.path and reload on "
    "re-import; import one by name. A gist with a skill has its API at "
    "skill://<name>/api.md (`_` in the name as `-`). Writing or changing a gist (MCP tools, "
    "dependencies, packages, skills, lint, linking another project's): "
    "/repld:gists (or read skill://gists/SKILL.md)."
)

_PEERS_MODEL = (
    "Peers: other projects' kernels are services. "
    '`await peers.get("voice-api").call("gist.fn", *args)` runs a dotted name '
    "in THAT kernel and returns JSON. "
    "PeerRefused/PeerUnavailable never ran, PeerCallError ran and raised, "
    "PeerDisconnected is unknown and is never retried. "
    "Before calling one: /repld:peers (or read skill://peers/SKILL.md)."
)

_PLAYBOOK = (
    "Playbook: prototype interactively, extract a gist from repetition, wire a "
    "trigger when the pattern stabilizes, run the same gist headless in "
    "production. /repld:gists (or read skill://gists/SKILL.md)."
)


# ---------------------------------------------------------------------------
# PLAYBOOK (skill://gists/playbook.md: workflow methodology)
# ---------------------------------------------------------------------------

PLAYBOOK = """\
The Playbook — how composable workflows get built

Discovered through practice, not designed upfront. Works for any automation —
fully automatic pipelines, human-in-the-loop processes, AI-augmented flows,
or plain data transforms.

== Principles ==

  One service, one job.
    Each function takes input, returns output. They compose through data,
    not through shared frameworks.

  UI is a view, not the system.
    Pipeline state lives in plain data: DB rows, JSON, spreadsheet cells.
    Any UI can read or write it. Swap the view without touching the pipeline.

  Prototype interactive, harden headless.
    Start with Claude Code + repld doing it manually. Each ad-hoc action
    becomes a gist. Each gist becomes a callable stage. Wire triggers when
    the pattern stabilizes. The gist is the portable unit — same code in
    repld (interactive) and FastAPI/Inngest (production).

  Human gates are just empty fields.
    A spreadsheet column waiting for input, a DB field set to null, a
    waitForEvent in a workflow engine — same concept. The pipeline pauses,
    a human fills in a value, the next stage picks it up.

  State is plain data.
    JSON in, JSON out. Spreadsheet columns, DB columns, and pipeline
    stage inputs are the same thing.

  Discover, don't design.
    Do the work manually first. The pipeline reveals itself through
    repetition. Extract stages only when you've done the same thing
    three times. Premature automation encodes the wrong workflow.

== Layers ==

  Layer          Interactive (prototype)         Production (headless)
  ─────          ──────────────────────          ────────────────────
  Capture        Web app, phone, manual entry    Same, or webhook/API trigger
  AI reasoning   Claude Code (human steers)      Claude API (prompt hardened)
  Glue           repld gist (ad-hoc, stateful)   FastAPI/Inngest (durable)
  State/UI       Spreadsheet, DB, file dump      Same — UI is just a view
  Integration    MCP tools (browser, APIs)       Same tools, called from code

== Dispatched reasoning: the middle tier ==

  The AI-reasoning row above jumps straight from Claude Code (human steers)
  to Claude API (prompt hardened) — skipping the tier that actually earns
  Phase 3. A dispatched `claude -p` keeps Claude Code's full tool loop, no
  hand-built scaffolding, but drops the human: the answer to "this stage
  needs real judgment, and you haven't proven a hardened prompt yet."

  Three capability tiers for what the dispatch's own MCP config grants it.
  Choose the narrowest that works — never default to the widest:

    1. No repld — the kernel pre-gathers everything the worker needs into
       the prompt (--tools ""). Nothing to explore, nothing to leak.
    2. Named tools, no exec — gists registered as individual MCP tools
       through a scoped bridge. The worker looks around, but only through
       tools named for it.
    3. Full bridge exec — human-driven sessions only. Never a dispatch
       reading untrusted input, never an autonomous pipeline.

  Tier 3 is walled off for a sharper reason than "more tools, more risk":
  exec is the same primitive that dispatched the worker in the first
  place. Grant it and the worker can defer() its own claude -p call — a
  worker able to re-derive its own dispatch capability, recursively, with
  no natural floor. Same shape as a ticker only a human may register: a
  worker must never inherit the primitive that created it.

  Always pass an explicit --mcp-config + --strict-mcp-config, even at
  tier 1. An ambient user-scope MCP server resolves for a dispatched
  worker regardless of its own --tools flag or working directory — a
  missing restriction fails silent, not loud.

  Spawning it without blocking the kernel's loop: skill://exec/guide.md,
  "Dispatching a subprocess".

== The portable unit: the gist ==

  A gist is a plain Python file with no framework dependency. Data in,
  data out. Where it runs doesn't matter:

    gists/                  # pure Python, no repld/fastapi dependency
      inventory.py          # ERP lookup, sheet write
      notify.py             # Slack / email dispatch

    repld                   # imports gists for interactive prototyping
    fastapi                 # imports gists for production endpoints
    inngest                 # calls gists as durable step functions

  How the file is laid out so the wiring sheds cleanly: skill://gists/production.md,
  "The two-layer pattern". A stage that lives in another project's kernel is
  called in place through peers, not copied: skill://peers/guide.md.

== Human gates ==

  Auto stages fill themselves; human stages wait. The UI can be anything:
  a spreadsheet column, a dashboard, a Slack message, or nothing at all.

    [Auto]   Finding    → system analyzes, writes result
    [Human]  Decision   → human reviews, writes action        # ← gate
    [Auto]   Execution  → system executes the action
    [Auto]   Status     → Pending → Done

== The progression ==

  Every workflow starts interactive and hardens incrementally. Not every
  workflow needs every phase. Each phase reuses the previous one's artifacts.

  1. Interactive
     You and Claude work a task in repld. Poke at the browser, hit an API,
     inspect the result. No plan — just doing.

  2. Scripted
     You repeated it three times. Extract a gist — a plain Python file the
     kernel hot-reloads. Same code, now importable.

  3. Semi-auto
     Wire a trigger: @every, a webhook, a queue. Human gates where ambiguity
     requires judgment.

  4. Production
     Event-driven, durable, monitored. Gists from phase 2 are now production
     steps. Nothing was thrown away.

== Applying the playbook ==

  When the user asks you to automate something, follow this progression:

  - Phase 1: Do it interactively first. Use exec, browser, fetch to
    understand the task. Don't write a gist yet.

  - Phase 2: If you've done the same sequence three times, suggest
    extracting a gist. The user decides; don't force it.

  - Phase 3: If the gist works reliably, suggest wiring a trigger —
    @every for polling, a webhook, a spreadsheet gate. Match the trigger
    to the cadence of the real workflow.

  - Phase 4: When the user is ready to go headless, the gist moves to
    FastAPI/Inngest unchanged. The repld session becomes the test harness.

  Never skip phases. Never design the pipeline before doing the work.
  The workflow reveals itself through repetition.

  Read skill://gists/production.md for concrete wiring patterns when
  graduating gists to FastMCP or FastAPI.
"""

# ---------------------------------------------------------------------------
# PRODUCTION (skill://gists/production.md: graduation guide)
# ---------------------------------------------------------------------------

PRODUCTION = """\
Graduating gists to production

A gist is a plain Python file that runs in repld during prototyping. The same
code runs in production — FastMCP, FastAPI, or any framework. This guide shows
how to wire it; skill://gists/playbook.md covers when a gist is ready to graduate.

== The two-layer pattern ==

Write gists with two layers: core logic (portable) and repld wiring (shed on
graduation). The core function moves to production unchanged; the wiring gets
replaced by the target framework's decorator.

  Core logic — top of file:

    import os
    import httpx

    async def lookup(company_id: str) -> dict:
        \"""Look up a company. -> {name, address, ...}\"""
        async with httpx.AsyncClient() as c:
            resp = await c.get(
                f"https://api.example.com/company/{company_id}",
                headers={"Authorization": f"Bearer {os.environ['API_TOKEN']}"},
            )
            return resp.json()

  Browser-auth variant — accept a fetch callable so the core function works
  both with browser session auth (no token) and standalone (token from env):

    async def lookup(company_id: str, *, fetch=None) -> dict:
        \"""Look up a company. -> {name, address, ...}\"""
        if fetch is not None:
            return (await fetch(f"/api/company/{company_id}"))["body"]
        async with httpx.AsyncClient() as c:
            resp = await c.get(
                f"https://api.example.com/company/{company_id}",
                headers={"Authorization": f"Bearer {os.environ['API_TOKEN']}"},
            )
            return resp.json()

  repld wiring — bottom of file (shed on graduation):

    async def _tool_lookup(company_id: str) -> dict:
        \"""Look up a company.\"""
        import repld
        try:
            tab = await repld.browser.get("*example.com*")
            return await lookup(company_id, fetch=tab.fetch)
        except RuntimeError:
            return await lookup(company_id)

  Schema is inferred from the type hints and the docstring's summary
  (its first line, continued to the end of that sentence).
  Per-parameter descriptions go in Annotated[T, "..."].

== Secrets and .env ==

Core logic reads secrets from os.environ — never hardcode tokens.

  token = os.environ["API_TOKEN"]

Where the env var comes from depends on context:
  - Interactive (repld): .env at project root, loaded at kernel boot
  - Production (FastAPI/FastMCP): .env at project root, loaded by framework
  - CI/deploy: platform secrets (Fly.io, Railway, etc.)

The kernel reads .env once, at boot, and never overrides a variable that is
already set: skill://exec/guide.md, "Secrets and .env", has the reload rules.

For browser-auth APIs — no token at all. The browser session IS the
credential. Use the fetch= callable pattern above.

== Three graduation tiers ==

  Standalone (no repld dependency):
    Gist uses public APIs with token auth. No browser needed.
    Production deps: just the gist's __repld_deps__ (httpx, etc.)

  Browser-backed (repld dependency):
    Gist relies on browser session auth. Production service runs alongside
    repld + Chrome.
    Production deps: uv add repld-tool[browser,http]
    Or leave it in its kernel and call it from the other project as a peer,
    with nothing vendored: skill://peers/guide.md.

  Hybrid (token + browser fallback):
    Token auth when available, browser fallback when not. The fetch=
    parameter pattern enables this — core logic doesn't care which path.

== FastMCP wiring ==

Shortest path — register the core function directly:

  from fastmcp import FastMCP
  from gists.acme import lookup

  mcp = FastMCP("my-service")
  mcp.add_tool(lookup)

FastMCP generates the input schema from type hints and the tool description
from the docstring. If the core function's signature already matches what
you want the tool to look like, this is all you need.

When you need a different name or want to adapt parameters:

  @mcp.tool
  async def company_lookup(company_id: str) -> dict:
      \"""Look up a company.\"""
      return await lookup(company_id)

== FastAPI wiring ==

  from fastapi import APIRouter
  from gists.acme import lookup

  router = APIRouter()

  @router.get("/company/{company_id}")
  async def company_lookup(company_id: str):
      return await lookup(company_id)

Same core function, different framework. Data in, data out.

== Scaffolding a production project ==

  # 1. Create the project
  uv init my-service && cd my-service

  # 2. Add framework
  uv add fastmcp                         # or: uv add fastapi uvicorn

  # 3. Add gist deps (from __repld_deps__)
  uv add httpx                           # each package the gist declared

  # 4. If browser-backed:
  uv add repld-tool[browser,http]

  # 5. Copy gists (vendor them)
  mkdir -p gists
  cp ~/other-project/gists/lookup.py gists/

  # 6. Write server.py — import core functions, wrap with decorators
  #    The _tool_* layer stays behind in the gist file.
  #    @mcp.tool / @router.get replaces it.

  # 7. Run
  uv run fastmcp run server.py           # FastMCP
  uv run uvicorn main:app                # FastAPI

== What stays, what goes ==

  Stays (portable):              Goes (repld-specific):
  ────────────────               ──────────────────────
  Core async functions           _tool_* handler functions
  __repld_deps__ (as reference)  import repld (in wiring)
  os.environ["TOKEN"]            tab.fetch / browser.get
  Data parsing helpers           __repld_usage__
  Type hints, docstrings
"""

# ---------------------------------------------------------------------------
# BROWSER_GUIDE (skill://browser/guide.md: comprehensive browser reference)
# ---------------------------------------------------------------------------

BROWSER_GUIDE = """\
repld browser — comprehensive guide

Every method in one line each is skill://browser/methods.md: read that for the
method list and signatures.  This guide is the non-obvious behavior and the
workflow patterns on top of it; read it instead of diving into source code.
How it works underneath: skill://browser/internals.md.

== Getting tabs ==

  tab = await browser.get("*example.com*")          # URL glob
  tab = await browser.get("9222:a1b2c3")            # target ID (any type)
  tab = await browser.get("*app*", fresh=True)       # only newly-appearing tabs
  tab = await browser.get("*app*", timeout=10)       # wait up to 10s for match
  tab = await browser.open("https://example.com")    # open new tab
  tab = await browser.open(url, new_window=True)     # ...in a window of its own
  tab = await browser.acquire("*example.com*")        # get(), or open() on a miss
  await browser.watch("*example.com*")               # auto-attach current + future

  browser.tabs                                       # list[Tab] currently attached
  await browser.pages()                              # all Chrome targets (dict list)
  browser.patterns                                   # active watch patterns
  await browser.detach("*example.com*")              # detach pattern + tabs
  await browser.detach()                             # detach everything
  browser.clear(target=)                             # clear all captured data

  await browser.connect(9223)                        # add another Chrome instance
  await browser.connect(profile="/tmp/my-chrome")    # connect by user-data-dir
  await browser.connect(url="https://host:9222")     # attach by URL (hosted / remote Chrome)
  await browser.disconnect()                         # unpin tabs, close all WebSockets
  await browser.disconnect(port=9222)                # unpin + close one Chrome instance

Quirks:
  - get(glob) skips workers (service_worker, shared_worker, worker). To reach
    a worker, use its target ID directly: get("9222:a1b2c3").
  - get() raises RuntimeError if no match found (with timeout=None, checks once).
  - fresh=True snapshots currently-matching targets at call time and excludes
    them — returns only tabs that appear *after* the call.
  - open() creates a tab via Target.createTarget, waits for its document to
    arrive, then for the same ready= signal as get() (default:
    document.readyState === 'complete').
    A lend lease refuses createTarget; when every browser does, open() asks a
    lease's owner (POST /leases/<id>/open) and returns the tab of the new lease.
    new_window=True gives the tab a window of its own: a page that must keep
    painting (a video or remote-screen canvas) stays visible behind other
    windows, where a background tab is hidden and Chrome reclaims its decoders.
  - acquire(pattern, open=, ready=, timeout=) is get() falling back to open()
    on a miss — the try-get/except-open dance every gist that returns to one
    recurring site ends up hand-rolling. open= is the URL to navigate to on
    a miss; defaults to pattern itself when pattern is already a real URL.
  - browser.connect(profile=path) reads DevToolsActivePort from a Chrome
    user-data-dir to discover the debug port.  Works with --remote-debugging-port=0
    (random port) — Chrome writes the actual port to that file on startup.
  - browser.connect(url=) attaches to a browser with no local port: an http(s)
    base (found through its /json/version) or a browser-level ws(s):// URL as
    a provider hands it out; headers= goes on both requests. Its key (the
    number before ':' in target IDs) is >= 65536, stable per URL, and never
    written to the restore hint, since the URL may carry a token. Errors name
    the URL without its query.

=== ready= parameter ===

  tab = await browser.get("*localhost*", ready="[data-testid='app-root']")

ready= stores a CSS selector or JS expression on the Tab.  It's used by:
  - get() / open() — waits after initial attach
  - navigate() / reload() — waits after page load
  - _reattach() — waits after session recovery (HMR, navigation)

Selectors use the same classification as click/type_text: '.', '#', '[',
'data-', a bare tag or custom-element name ('main', 'my-app'), and the
custom forms (text=, role=, label=, :has-text, aria-ref=) are polled as an
existence check through the selector engine every 100ms, 15s timeout —
existence only, never strictness: a ready signal that matched three nodes
has still fired.  Anything else — anything with a dot or an operator in
it — is evaluated as a JS expression via Runtime.evaluate, polled the same
way, and must return truthy.  An expression that *raises* is reported
immediately rather than polled out.

Default (no ready=): waits for document.readyState === 'complete'.

Convention: add data-testid to your root layout component.

SPA gotcha: readyState fires once the page shell has loaded, often well
before a client-rendered app has painted anything worth reading — a bare
get()/navigate() with no ready= can hand back a tab whose tree() is still
an empty shell.  Confirmed live against Shopify admin's product list (a
div-based Polaris grid, not a real <table>, so waiting on generic table/row
markup would never fire):

  tab = await browser.get(
      "*admin.shopify.com*/products*",
      ready="[href*='/products/']",   # first real row link, not just the shell
  )

get()/open() only apply ready= on the tab's *first* attach — re-calling
get() on a tab that's already attached skips the wait (the hot re-query
path stays cheap), so passing ready= there is a no-op.  Set it once, on
whichever call first attaches the tab.

Selector-vs-JS classification checks the string's *prefix*
(.,#,[,data-,...), not whether it contains selector syntax — a tag+attribute
combo like "a[href*='/products/']" doesn't start with any of those, so it's
read as JS and fails as a syntax error.  Drop the leading tag ("[href*=...]")
or lead with a recognized prefix instead.

get()/open() also fall back silently when no ready= is given — the fallback
is a best-effort guess (readyState + a network-idle settle), not a
confirmation the SPA gotcha above didn't just happen again.
tab.ready_confirmed (bool, read-only) tells you which one happened: True
only if an explicit ready= was polled and satisfied; False if the bare
default was used.  Lives on the underlying session, so a later re-`get()`
on an already-attached tab still reports the original attach's value.

== Tab API: beyond the one-liners ==

Every method and its signature is one line in skill://browser/methods.md.  An entry
here exists only where the behaviour needs more than that line; a method with
no entry does what its line says.

  tab.js(expr, *, await_promise=True, user_gesture=True, timeout=30) → Any
      Results come back by value (deep-serialized), never as handles.  A JS
      exception raises BrowserJSError with the page's stack trace preserved.

  tab.click(selector, *, button='left', click_count=1)       → Receipt
      Auto-waits up to 2s for the element, then for visible/enabled/stable
      (actionability).  Resolution searches the top frame plus every nested
      same-process iframe (any depth, cross-origin included).  Strict: a
      selector matching >1 element (in one frame, or once each in several)
      with no single visible winner raises with a candidate digest instead of
      guessing.  The Receipt names what the click actually hit
      ("clicked: <button...> - #save (412,133)").  Events are isTrusted=true.
      Occluded target: when an unrelated element intercepts the point, a plain
      left-click switches to element.click() on the resolved target
      (isTrusted=false, and the receipt says so), since the coordinate path
      can start a drag on a pan layer; modified clicks keep the coordinate
      dispatch plus a warning.
      Point form: selector may be an (x, y) / 'x,y' viewport point (CSS px).
      Nothing is resolved or waited for (a canvas or remote-screen viewer has
      no DOM); the receipt names the element under the point, and
      click_count=2 is two counted presses (dblclick).

  tab.plan_click(selector, *, button='left', click_count=1)  → Action
      Resolves and hit-tests like click() and moves the pointer onto the
      target, but presses nothing.  action.description / .point / .kind
      ('click' | 'click_point') / .warning say what it will do.
      `await action.run()` clicks at the planned point and returns the
      Receipt; it never re-resolves, so a page that moved in between is
      clicked where it was.
      `await action.gate(prompt=None, *, default=None, timeout=None, on_open=None)`
      holds it behind a confirm gate (the tab's pill when pinned), then runs
      it; a "no" raises ActionDeclined with nothing dispatched.
      on_open(gate_id) is called once the gate is answerable, for a viewer
      that shows the action against exactly that gate.

  tab.type_text(selector, text, *, delay_ms=0, press_enter=False)  → Receipt
      Selects all existing content, then types character by character.  If
      the keystrokes changed nothing (a framework-controlled input reverting
      them) it falls back to the native prototype value setter + bubbled
      input/change events and re-verifies; the Receipt says which path the
      text took.  press_enter is sent after verification.

  tab.select_option(selector, option)                        → Receipt
      Native <select>: matches the option by label, else value.  Custom
      widgets (react-select-style): clicks the field and waits for a
      role=option matching the name, exact then substring.  A field that
      declares aria-autocomplete gets the option text typed in first, and
      resolution runs against the filtered listbox.

  tab.hover(selector)                                        → Receipt
      The observation's changes: section reports what the hover revealed.
      Coordinates are the route to visual-only targets whose accessible proxy
      sits elsewhere (SVG diagram nodes): hover has no element.click()-style
      fallback, so a selector hover parks on the proxy.

  tab.drag(source, to, *, steps=12, duration_ms=400, dwell_ms=150)  → Receipt
      The first moves are 2px micro-steps, so a small origin (a 10px SVG
      port) arms its drag-slop threshold before the pointer leaves it.
      dwell_ms holds the pointer at the drop point with repeated
      same-position moves before releasing: a debounced drop handler needs
      move events to see the pointer as hovered before a release counts as a
      drop.  Pass 0 where it is pure overhead (sliders, whole-node moves).
      A drop target that only appears once the drag starts is re-resolved
      mid-gesture.  The Receipt warns if the drop point was occluded.
      Covers pointer/mouse-event drag (SVG editors, sliders, drag libraries).
      Native HTML5 draggable=true DnD rides a different browser pipeline
      these events don't start; an observation saying "changes: none" after
      dragging one is the tell.

  tab.key(key)                                               → None
      A trailing "+" is the plus key.  Enter and Space carry their
      character, so native button/form activation fires.

  tab.front()  /  tab.auto_front = False                      (default True)
      Chrome silently drops coordinate and key input on a hidden tab, and
      throttles its screenshots, with no error.  So every input method
      (click, plan_click, type_text, select_option, hover, drag, key, keys,
      tap, swipe, scroll, wheel) and screenshot() raise the tab's window
      first when it is backgrounded.  Call tab.front() to raise a tab for its
      own sake.  auto_front = False never raises the window, for one that
      belongs to someone else (a lent tab); it is kept on the tab's session,
      so later get()s of the tab keep it.

  tab.tree(mode='aria', *, at=None, in_crop=None)             → list[str]
      A standalone read: no settle, no observation pipeline.
      mode='aria' refs ([ref=eN], used as aria-ref=eN selectors) live until
      navigation, reattach or the element's removal; a later snapshot
      replaces the ref of a renamed element ("aria-ref= lifetime" in
      skill://browser/guide.md).  A link's /url is relative to the page's
      URL, or to the /baseURI line when there is one (a frame, a <base href>
      page, an about:blank popup); a link to
      another origin stays absolute.  It cannot see inside a
      same-process iframe; a tree stopping flat at a bare Iframe
      leaf is that gap, and mode='ax' (no refs) is the retry.  Both modes
      cross out-of-process iframes (one level: an OOPIF nested inside another
      OOPIF is attached but not inlined).  Why: "Tree across frames" in
      skill://browser/internals.md.
      at=(x, y) / 'x,y' hit-tests that point instead (ignores mode) and
      returns a small elided tree rooted at the nearest meaningful ancestor
      of the hit, with real [ref=eN] handles.  It always also captures a
      screenshot cropped to the hit (path in the result's `screenshot` key),
      since the tree's text isn't always enough to disambiguate (visual-only
      state, near-identical rows).  A hit on an iframe reports the redirect
      (target id + translated local coordinate) instead of a tree.
      in_crop=<path> reinterprets at= as a pixel within an earlier crop
      rather than a page coordinate.  The crop embeds its own translation:
      pass the point you see in the image straight through.

  tab.fetch(url, *, method='GET', body=None, headers=None)    → dict
      In-page JS fetch(): inherits the browser's cookies, session, and CORS
      origin.  NOT a separate HTTP call.
      body in the result is parsed as JSON whenever it is valid JSON,
      whatever the content-type (plenty of real APIs mislabel JSON as
      text/plain or text/html); other text is returned as-is.
      Sends Content-Type: application/json for a dict body,
      application/x-www-form-urlencoded for a string body; caller headers
      override (e.g. for raw JSON text).  A network error raises
      BrowserJSError (a RuntimeError).

  tab.screenshot(*, full_page=False, force=False, path=None)  → dict
      Raises if the capture exceeds the vision API's token budget instead of
      silently shrinking it.  Pass force=True to send it anyway, or crop
      (tab.tree(at=...) does).  The budget is checked against the PNG's real
      pixel dimensions, which differ from the CSS-pixel viewport by the
      device pixel ratio.

  tab.http_client(*, base_url=None, **kwargs)                 → httpx.AsyncClient
      base_url defaults to the tab's own origin.  Use it once a site's data
      lives behind cookie-authenticated JSON: the tab is only needed to
      establish the session, and every read after that is a plain
      concurrent-safe HTTP call with no shared-tab-state races and no
      per-call CDP round trip the way tab.fetch() pays.

  tab.screencast(handler, format="jpeg", quality=60, max_width=, max_height=, every_nth_frame=1)  → Screencast
      Stream the tab's repaints to handler(Frame), sync or async; Frame has .data
      (bytes) and .meta (deviceWidth/Height, scrollOffsetX/Y, timestamp). One
      stream per tab. A frame is acked after its handler returns and handler
      calls never overlap, so a slow handler lowers the frame rate instead of
      queueing. Frames are never stored (tab.network()/console() are unaffected).
      sc.stop() ends it; it survives navigation and a Chrome reconnect (sc.active,
      sc.error say if it could not resume). A backgrounded tab does not repaint:
      `await tab.front()` first.

  Native prompts (tab.dismiss_dialog, tab.take / tab.release, tab.set_files,
  tab.expect_file_chooser, tab.expect_auth, tab.grant_permissions) are covered
  under "Tab mode", "Native JS dialogs" and "Native file choosers, HTTP auth,
  and permissions" below.

=== Pin + gate bridge ===

  tab.pin(reason='', guard_unload=True)  → None
      Inject floating pill UI + beforeunload guard.  Idempotent.
      guard_unload=False skips the beforeunload guard — for a tab you're
      actively driving against a live-reloading dev server, since the
      guard fires on ANY unload (same-origin included) and blocks a
      framework's own HMR reload behind a native confirm dialog no CDP
      driver can dismiss, indistinguishable from a hung tab.
      Pill shows green dot when connected, amber when awaiting input.
      The guard is for the human's own close too: Chrome asks them
      Leave/Stay and they decide.  Inside your action, or on a taken tab,
      repld answers Stay.
      The pill's Unpin button lets the human end the pin: pin_lost is
      pushed to the tab's claim with by="human", and a gate open on the pill
      stays answerable with `repld gate answer <id>` or the dashboard.
      Don't re-pin unless asked.

  tab.unpin()                       → None
      Remove pill + guard + heartbeat.

  tab.label = "text"                → None
      Colored identification bar at the top of the page.  Auto-color;
      ("text", "#hex") picks the color, None removes.  Injected via
      Page.addScriptToEvaluateOnNewDocument, so it survives navigation.
      Read tab.label for the current text (or None).

  tab.confirm(prompt, **kw)         → bool
      Gate routed to pill UI.  Also appears in terminal — first wins.

  tab.choose(prompt, options, **kw) → str
      Gate routed to pill UI.

  tab.ask(prompt, **kw)             → str
      Terminal only (no pill UI for text input).

Gates queue — only one rendered at a time in the pill.  Pending count shown.
Terminal and browser resolve the same Future; first resolution wins.

Heartbeat: kernel beats every 5s by setting window.__repld_hb = Date.now().
The pill checks every 5s and self-destructs if stale for > 15s.
Same-origin reload: pill auto-reinjects (heartbeat detects __repld_pill missing
but origin matches).
Cross-origin navigation: pin broken, pushes pin_lost channel, heartbeat exits.
3 consecutive heartbeat exceptions also exit the loop.

== Tab queries (sync, DuckDB-backed) ==

Signatures: skill://browser/methods.md.  since= on network/console/sse/lifecycle is
epoch seconds: pass time.time().  The underlying CDP clocks differ (epoch s /
epoch ms / monotonic); the conversion is done for you.

  tab.network(...)   → Rows
      url uses LIKE matching: "*" becomes "%".  Assets are excluded unless
      include_assets=True.  Max 500 rows, newest first.

  tab.console(...)   → Rows
      Max 200 rows.

  tab.sse(...)       → Rows
      Chrome parses the stream and fires one event per message, so no manual
      parsing is needed.  Max 500 rows, newest first.
      NOTE: only EventSource API connections are captured, not fetch()-based
      SSE streams (common in modern apps for POST/custom-header SSE).

  tab.body(request_id)  → dict
      Checks DuckDB first (captured bodies), then falls back to a
      Network.getResponseBody CDP call.
      Returns {"body": str, "base64Encoded": bool}, or {"error": "..."}.

  tab.lifecycle(...)  → Rows
      Page.lifecycleEvent events (enabled on attach; Chrome replays
      already-fired events on a late attach).  Names: init, DOMContentLoaded,
      load, firstPaint, firstContentfulPaint, firstImagePaint,
      firstMeaningfulPaintCandidate, firstMeaningfulPaint, networkAlmostIdle,
      networkIdle, InteractiveTime, commit (catch-up only).

=== Row fields ===

Network rows: id, request_id, redirect_index, protocol, method, status, url,
  type, size, time_ms, state, pause_stage, paused_id, frames_sent,
  frames_received, started_datetime, last_activity, target, body_status,
  mime_family, is_asset, initiator_type, initiator_url

Console rows: id, level, source, text, stack_url, stack_line, stack_function,
  timestamp, target

SSE rows: id, request_id, event_name, event_id, data, timestamp, target

Lifecycle rows: id, frame_id, loader_id, name, timestamp, target

Rows is a list subclass with one-entry-per-line repr for grep-friendly output.

=== Full HAR entry (via tab.request()) ===

A nested dict, not a flat Row — keys are omitted entirely when empty:

  {"request":  {method, url, headers, postData, cookies},
   "response": {status, statusText, headers, mimeType},
   "state", "type", "size", "time_ms", "timing", "error_text",
   "auth_scheme", "auth_cookies", "csrf_token_header",
   "loader_id", "frame_id", "curl_command",
   "initiator": {type, url, function, line}}

Everything except the response body — use tab.body(request_id) for that.
Row-level fields (id, redirect_index, target, is_asset, ...) stay on the Row
from tab.network(); this is the per-request detail view, not a superset.

== Tab properties ==

  tab.url            str   current URL (from target_info, see staleness note)
  tab.title          str   page title (from target_info)
  tab.type           str   "page", "iframe", "service_worker", etc.
  tab.target_id      str   short ID in "{port}:{6-hex}" format, stable across nav
  tab.parent_frame_id str  parent frame for iframes
  tab.capture_bodies bool  toggle Fetch body capture (True on get/open tabs, False on watch tabs)
  tab.ready_confirmed bool True if the last ready-wait used an explicit ready=;
                              False if it fell back to document.readyState (best-effort guess)

Staleness: tab.url and tab.title are read from a cached target_info dict,
updated only on Target.targetInfoChanged events.  They can be briefly stale
after navigation — if you need the live URL, use tab.js("location.href").

== Multi-browser ==

browser.connect(port) adds a Chrome instance to the pool.  Call it multiple
  times for multi-browser setups (e.g. two test browsers on different ports).
  Target IDs include the port prefix (42829:abc123 vs 43213:def456), so all
  tab-scoped tools route to the right Chrome automatically.

  await browser.connect(42829)
  await browser.connect(43213)
  await browser.connect(profile="/tmp/my-chrome")  # port from DevToolsActivePort
  await browser.connect(url="wss://prov.example/devtools/browser/x?token=...")
  await browser.watch("*localhost:5200*")   # watches across both
  browser.tabs                              # tabs from all instances

Browser state (connected ports + watch patterns) persists in the kernel's
  dashboard hint file ($XDG_RUNTIME_DIR/repld/projects/<slug>/kernel.dashboard)
  across kernel restarts.  On boot, repld prompts on the terminal before
  reconnecting/re-watching ([Y/n], default yes); headless boot (--no-display)
  or non-tty stdin skips the restore.

== Controls protocol ==

Apps exposing window.controls (a ControlRegistry) get automatic discovery
  and invocation from repld.

  tab.controls()                            → dict | None
      Snapshot window.controls.describeAll().  Returns full schema: actions
      with param types, properties with current values, state per control.
      Returns None if the tab has no controls.  Async.

  tab.invoke(control, action, args=None)    → dict
      Call window.controls.invoke(control, action, args).  Returns
      {returned, stateBefore, stateAfter, duration}.  Async.

  tab.control_observations()               → list[dict]
      Parsed __controls__ observations from console.debug messages.
      History of actions that fired, with state transitions.

MCP tools:
  browser_controls(target)                   Discover controls on a tab
  browser_invoke(target, control, action, args)  Invoke with observation pipeline

Channel push: apps that wire setObservationSink to console.debug('__controls__',
  JSON.stringify(obs)) push action observations as channel messages automatically:
    [controls] thread.goto(id: "abc") — state: "none" → "abc" (42ms)

== Console error push ==

Console errors (console.error) and uncaught exceptions (Runtime.exceptionThrown)
  from watched tabs push as [console:error] channel messages immediately.
  No polling needed — the agent sees errors the moment they happen. Routed to
  the tab's live claim: the session holding it by take(), else the action in
  flight, else its owner (whoever opened or watched it), else the cell or
  defer() task that last acted on it (click, type, navigate, screenshot;
  reads like js/tree claim nothing) while that task runs, else the grace
  tail. The grace tail is how long a tab's pushes still go to the session
  whose action returned last: REPLD_BROWSER_ACTION_GRACE_S seconds (default
  1.5, from the kernel's environment), so an error the page logs just after
  a click reaches whoever clicked. So a second session driving a tab you
  opened gets its own action's pushes; you get the ones between actions. A
  tab nobody claims pushes nobody: a human's own browsing is silent;
  watch() or take() a tab to hear it between your actions. An iframe that an
  open()ed tab attached by itself pushes none: read them in your next action's
  receipt or tab.console(), or watch() the frame's URL to be told.

    [console:error] 9222:af5ae1: TypeError: Cannot read property 'x' of null

Cross-tab dedup (always on):
  When the same error fires from multiple tabs/iframes within 2 seconds,
  only the first pushes immediately. Duplicates are collapsed into one
  follow-up message:  [console:error] 9222:af5ae1: ... (×14 tabs)

Suppress filter (opt-in):
  browser.suppress("[vite] failed to connect")    mute matching errors
  browser.unsuppress("[vite] failed to connect")   un-mute
  browser.suppressed                                list active patterns
  Suppressed patterns persist across kernel restarts.

Fetch capture exemption (opt-in):
  browser.no_capture("*asusrouter.com*")   skip Fetch interception for matching tab URLs
  browser.capture_ok("*asusrouter.com*")   undo — re-enable capture for matching tabs
  browser.no_capture_patterns                list active exemption globs
  Two symptom classes, both fixed by the same exemption. (1) Servers with no
  CORS/CORP headers (old embedded-device admin UIs are the common case): Chrome's
  Fetch.continueResponse/fulfillRequest replay path applies CORB/ORB more
  strictly than a natively-fetched response, false-positiving as a CORS block
  on resources that are actually same-origin. (2) A page that just never
  renders, with no network-level error at all — the pause every intercepted
  request takes going through the kernel is itself enough latency to break a
  timing-sensitive page (seen live: a blank page + JS TypeError from ExtJS 6's
  eval-based class loader). If a page misbehaves only under repld and shows no
  network error, try no_capture before assuming it's something else.
  Exempting the host skips Fetch interception entirely on matching tabs —
  tab.network()/tab.body() still work via the Tier-1 on-demand path, only the
  proactive capture is lost. Exemption patterns persist across kernel restarts.
  Unlike suppress/unsuppress, which apply live to every open tab immediately,
  no_capture/capture_ok only take effect on the *next* attach — a tab that
  already has Fetch enabled keeps capturing until it's re-attached.
  tab.disable_capture() is still the retroactive per-tab knob for that case.

== Selectors ==

Same syntax across click, tap, type_text, select_option, hover, drag, wait_for:

  .css-class, #id, [attr], tag                        CSS
  [data-testid='name']                                CSS (recommended for own code)
  [aria-label="Aug 30"] button                        CSS descendant — scopes to one
                                                      ancestor among repeated components
  text=Submit                                         exact text match
  role=button[name="Save"]                            ARIA role + accessible name
  label=Username                                      input by label
  placeholder=Search or create                        input by placeholder
  testid=workflow.add-status                          data-testid shorthand
  button:has-text('OK')                               CSS + text filter
  aria-ref=e12                                        ref from tab.tree() / browser_tree
  getByRole('button', { name: 'OK' })                 Playwright locator call — what the
                                                      strict-mode error suggests, pasteable
                                                      as-is (also getByTestId/getByText/
                                                      getByLabel/getByPlaceholder/locator)

Resolution runs through a vendored build of Playwright's InjectedScript
engine, evaluated once per document in an isolated world (main world on the
few pages that refuse one — same semantics, no tamper isolation).  Every form
pierces open shadow roots.  role= computes real implicit ARIA roles and
accessible names (W3C accname), so labels, alt text, and aria-labelledby all
resolve; hidden elements are excluded from role= matches.

Strict resolution:
  0 matches  → auto-wait (poll 100ms, 2s), then "Element not found"
  1 match    → used, visible or not (apps keep real controls off-screen
                behind styled proxies — a lone invisible match is the target)
  >1 matches  → filtered by visibility; exactly one visible wins (the receipt
                notes "N matches, 1 visible"); otherwise the call raises with
                a candidate digest (preview + generated selector for each),
                so a wrong-element click is impossible rather than diagnosable.

role= name operators:
  role=button[name="Save"]     exact accessible-name match (case-sensitive)
  role=button[name*="Save"]    contains
  role=button[name^="Save"]    starts with

text= matching: exact (whitespace-normalized) text content, with an exact
  aria-label match as fallback when the text form matches nothing.

aria-ref= lifetime: a ref from tab.tree() / browser_tree lives until navigation,
  reattach or the element's removal.  A later snapshot that shows the element
  with another role or name gives it a new ref and ends the old one; a
  whole-page one also ends the ref of an element it leaves out (a hidden one),
  an at= read does not.  A dead ref errors telling you to take a fresh
  snapshot, it never polls.  A ref read
  inside an attached iframe's inlined tree works on the tab it was read from:
  the action lands in the iframe (drag(): both ends in the same one).

getBy*() chaining (.filter(), a second getBy*() call) is refused with
  guidance rather than silently mis-resolving — for "this control, but under
  that specific ancestor" (N identical repeated components disambiguated by
  a parent's text/label), scope with a plain CSS descendant selector instead:
  '[aria-label="Aug 30"] button[data-testid=manage]' rather than
  getByLabel('Aug 30').getByTestId('manage'). The engine's own `>>` combinator
  works too and scopes any engine-native form on the right (text=, role=,
  internal:label=, plain CSS), not just CSS: '[aria-label="Aug 30"] >>
  text=Click'. It only works when the *left* side is plain CSS, though — a
  leading repld shorthand (label=, testid=, placeholder=, getBy*()) swallows
  everything after it, `>>` included, as one literal value.

== Tab mode: agent vs shared ==

Every attached tab is `agent` or `shared`, shown in browser_tabs and tab.mode.
The mode decides who owns the tab's native prompts (dialogs, file picker):

  agent   repld answers them while one of your actions is in flight; between
          actions a human on the tab gets the native ones. browser.open() /
          browser_open tabs start here.
  shared  the human may be using the tab, so the file picker stays native and
          you are notified. get(), watch() and browser_* calls on an existing
          tab start here - attaching to a page is not taking it over.

  await tab.take()      # → agent, held: every prompt is repld's (browser_take)
  await tab.release()   # → shared, and nobody's: your claim on its pushes goes
                        #   too, on a tab you opened as well (browser_release)

Only take()/release() change it; expect_file_chooser and dismiss_dialog do not.
A held tab is released when the session that took it disconnects.

== Native JS dialogs ==

alert()/confirm()/prompt()/beforeunload block Chrome's renderer until
answered, which would otherwise hang the CDP command that triggered them
for the full watchdog timeout.

For a dialog your own action opens (on any tab), and for every dialog on a
tab held by take(), repld listens for Page.javascriptDialogOpening and
answers within milliseconds, before it can wedge anything:

  alert()       → accepted (the only option)
  beforeunload  → accepted (navigate away), unless the tab is pinned with
                   guard_unload=True, which rejects it to honor the pin
                   (the human's own close of it is theirs to answer)
  confirm()      → rejected — and the click/type/key/etc. call that
                   triggered it raises an error instead of returning a
                   receipt, naming the dialog. Accepting one is never
                   guessed at.
  prompt()       → same as confirm() — rejected, and the call errors

To accept a confirm()/prompt() — get it to return true / a typed answer —
pre-arm the tab *before* the action that opens it:

  await tab.dismiss_dialog(accept=True)   # exec cell, or browser_dismiss_dialog
  await tab.click("button.delete")        # confirm() now returns true

The pre-arm is one-shot: it applies to the next dialog only, then reverts to
the defaults above. alert()/beforeunload never error — accepting either
isn't a guess (alert has no other option; beforeunload already reflects the
pin's own guard_unload). Their outcome shows up as a `dialog:` line in the
observation; on a held tab, a dialog that opens outside your action (a page
timer, a `tab.js()` call) pushes to channel instead, to the tab's live claim:
`[dialog:confirm] 9222:a1b2c3: 'Delete?' → rejected (auto)`.

A dialog outside any agent action is the human's, on an `open()` tab too.
With no pre-arm, and a native dialog UI to show it, repld does not answer:
the human does, in their browser. The agent gets `[dialog:confirm] ...:
'Delete?' → waiting for the human`, then `→ accepted by human` (or `by
agent`). A click or other renderer-bound call blocked behind it fails at
once with "waiting for the human" rather than riding out the watchdog -
answer it yourself with `tab.dismiss_dialog(accept=...)` (it answers the
open dialog), or `tab.take()` the tab, which answers every dialog on it
until `release()`. A pre-armed dialog is still answered, one-shot. A browser
with no dialog UI of its own (hasBrowserHandler false) gets the auto policy,
since nothing else could answer.

Auto-wait: selectors auto-wait up to 2s (click/type_text) or the specified
  timeout (wait_for), polling every 100ms, then actionability waits for
  visible/enabled/stable (rAF-based) before dispatching.  Under MCP tools the
  previous mutation already settled the page (network idle + tree rebuilt), so
  the 2s poll is just a safety net for DOM that lags behind network quiet
  (lazy renders, setTimeout callbacks).  For first interactions or known-slow
  elements, call wait_for(selector, timeout=10) before click/type_text.

== Native file choosers, HTTP auth, and permissions ==

Same blind spot as native JS dialogs above — an OS-level Chrome UI that
Page.captureScreenshot and the AX tree can't see — three different shapes:

File choosers (clicking a real <input type=file>-backed control):
  On `agent` tabs (browser.open(), tab.take()),
  Page.setInterceptFileChooserDialog stops the real OS picker from opening;
  Chrome reports Page.fileChooserOpened instead, so the triggering click
  returns normally. `shared` tabs are left to the human: the picker still
  opens and the agent only gets a `[filechooser] ... not intercepted` push
  (and can still set_files). The same push reaches an owner whose `agent` tab
  is idle: the intercept is on only during the agent's own action or after
  `take()`. expect_file_chooser on a shared tab intercepts that
  one chooser only. A picker-API chooser (showOpenFilePicker) has no
  input node, so it is reported human-only and set_files cannot answer it.
  There's no safe file selection to guess, so with no pre-arm the chooser
  is left open rather than auto-answered:

    await tab.expect_file_chooser(["/path/to/photo.jpg"])
    await tab.click("input[type=file] + button")   # resolves immediately

  Or resolve one already open: `await tab.set_files(["/path.jpg"])` (or
  `[]` to cancel it). set_files reads one byte of each file back and raises
  if the page cannot (e.g. an Android path Chrome's uid cannot open). An unresolved chooser shows as `filechooser: mode=...
  → open, unresolved` in the observation, pushes `[filechooser] target:
  opened (mode=...) — call tab.set_files(paths) or it stays open` to
  channel, and raises out of the triggering click/type/navigate/invoke call
  — the same contract as an auto-rejected confirm().

Captchas (reCAPTCHA v2/v3, hCaptcha, Turnstile, Arkose):
  The aria tree shows the vendor's widget as a bare `iframe`, so a submit it
  disables would read as disabled for no reason. Every observation and
  browser_tree therefore ends with a `captcha:` line per widget, read from
  the page's own document by vendor fingerprint (container, response field,
  iframe origin): `captcha: reCAPTCHA v2 → unsolved; needs a human, hand off
  and await tab.wait_captcha()`, `→ challenge open` while the image grid is
  up, `→ solved` once the response field holds a token; a scored reCAPTCHA
  v3 reads `→ scored invisibly on submit, nothing to tick`. repld never
  solves one. Hand off: tell the human which tab, then `await
  tab.wait_captcha()` (polls each second) and finish the action yourself;
  `tab.captchas()` is the one-shot read. A `[captcha] target: <vendor>
  solved` push also goes to the tab's live claim (a cell or defer() task
  that acted on it) when the token lands, so a running cell can await the
  push instead. Both give up after 600 s: wait_captcha raises TimeoutError
  naming what is still unsolved (pass timeout= for a longer wait), and the
  solved push is not sent for a captcha solved more than 600 s after it was
  first reported, until an observation reports it again. Not seen: a
  captcha inside a same-process child iframe of the page (the query does
  not cross frames).

HTTP Basic/Digest auth (a 401 with WWW-Authenticate):
  Only intercepted on a tab with Fetch enabled (get()/open(), or explicit
  capture, see "Network body capture" in skill://browser/internals.md); a watch()-attached tab always
  shows Chrome's credentials prompt. With no pre-arm the challenge follows
  the tab's claim: inside an agent action, or on a taken tab, it is
  cancelled outright — a clean failed request, never a guessed login; with
  no agent claim (a human on the tab between actions) Chrome shows its own
  prompt. Pre-arm before navigating:

    await tab.expect_auth("user", "hunter2")
    await tab.navigate("https://protected.example/")

  A cancelled challenge pushes `[auth] target: {scheme} auth required
  (realm=...) — call tab.expect_auth(username, password) before retrying`;
  one left to Chrome pushes `... → left to Chrome's own prompt` to the tab's
  claim, if it has one.

Permission prompts (camera/mic/geolocation/notifications):
  No CDP event reports these opening, so there's nothing to intercept after
  the fact — pre-authorize before the page ever asks:

    await tab.grant_permissions(["geolocation"])

  Nothing is granted by default; silently handing out camera/mic access is
  a real change to what the page can do, not a UI blind spot to paper over.

Downloads are observed, not redirected: Chrome's own Save-As and download
folder behave as the human configured. A download_started / download_done
channel push names the file; its path (when Chrome reports one) is in the
push meta, not at a fixed location. On a connect(url=) browser it is
`remote_path`: that file is on the browser's host, not readable locally.

== Internals ==

Body capture, the settle loop, session recovery, reconnect and retirement, tab
crash and the event store: read skill://browser/internals.md.

== Workflow patterns ==

=== When to use exec vs browser MCP tools ===

Use exec with the browser object when you need to:
  - Chain multiple operations (fetch → filter → fetch again)
  - Use Python logic (conditionals, loops, error handling)
  - Build up state across steps
  - Do anything with the results beyond displaying them

Use the browser MCP tools (browser_click, browser_network, etc.) for:
  - Quick single inspections ("what's on this page?")
  - One-off actions where you don't need the result in Python

=== API discovery workflow ===

When working with a new web app:

  # 1. Attach and watch traffic
  await browser.watch("*app.example.com*")
  # → user clicks around in the app to generate traffic

  # 2. See what API calls the app makes
  tab = await browser.get("*app.example.com*")
  tab.network(url="*/api/*")

  # 3. Inspect a specific request
  r = tab.network(url="*/api/users*")[0]
  r.url, r.method, r.status
  tab.request(r.request_id)     # full headers, auth scheme, timing
  r.body()                      # response body (shortcut)

  # 4. Replay the call via tab.fetch() — inherits the browser session
  users = (await tab.fetch("/api/users"))["body"]

  # 5. Clear old traffic before exploring more
  tab.clear()

=== Building clients from captured traffic ===

For APIs that use bearer tokens or API keys (auth not tied to cookies):

  r = tab.network(url="*/api/*")[0]
  token = tab.request(r.request_id)["request"]["headers"]["Authorization"]

  import urllib.request, json
  req = urllib.request.Request("https://api.example.com/data",
      headers={"Authorization": token})
  data = json.loads(urllib.request.urlopen(req).read())

For APIs that rely on cookies or session state — use tab.fetch(), or, once
the session is established, tab.http_client() to keep calling it without the
tab (plain concurrent httpx calls instead of one at a time through the page).

=== Multi-tab gists (embedded apps) ===

When the app lives in an iframe (e.g., Shopify embedded apps), hold both tabs:
  - admin tab for navigation (host page)
  - iframe tab for fetch/js (app context with auth)

After navigating the admin tab, re-acquire the iframe with
browser.get(pattern, timeout=10) — iframes reload on host navigation.
Never navigate an iframe directly — it destroys the embedded session.
"""

# ---------------------------------------------------------------------------
# BROWSER_INTERNALS (skill://browser/internals.md)
# ---------------------------------------------------------------------------

BROWSER_INTERNALS = """\
repld browser internals

How the browser layer behaves underneath the API in skill://browser/guide.md.

=== Network body capture ===

Two tiers of body access:

  Tier 1 — on-demand (all tabs):
    tab.body(request_id) calls Network.getResponseBody, a CDP call that fetches
    the body from Chrome's resource cache.  Works on any attached tab without
    Fetch enabled.  Best-effort: Chrome may evict the response from cache during
    rapid redirect chains or high-traffic flows.

  Tier 2 — proactive Fetch capture (get/open tabs):
    browser.get() and browser.open() enable Fetch domain interception
    automatically.  browser.watch() tabs are lightweight — no Fetch overhead.

    When enabled, Fetch intercepts all requests/responses:
    - Request stage: POST/PUT/PATCH bodies captured via Fetch.getRequestPostData
      (full body, not the ~64KB-truncated Network.requestWillBeSent.postData)
    - Response stage: bodies under 500KB stored in DuckDB as synthetic
      Network.responseBodyCaptured events.  Skips redirects (CDP limitation)
      and endless streams (SSE; octet-stream, multipart/x-mixed-replace or
      ndjson with no Content-Length).  Captured bodies replayed via
      fulfillRequest.
    - Non-captured responses use fire-and-forget continue commands (no roundtrip)

    tab.body() checks DuckDB first (microsecond lookup), falls back to
    Network.getResponseBody if not proactively captured.

  Opt-in/out on any tab:
    tab.capture_bodies = True            # fire-and-forget Fetch enable
    tab.capture_bodies = False           # fire-and-forget Fetch.disable
    await tab.enable_capture()           # awaitable enable
    await tab.disable_capture()          # awaitable disable

=== Settle loop ===

wait_for_idle() and the MCP observation pipeline use the same settle logic:

  Polls each tab's in-memory set of open requestIds every 50ms, across all
  tabs (including iframe children).  No DuckDB query — the count is kept by
  the CDP event handler, so the poll never touches the kernel loop's DB.

  A request enters on Network.requestWillBeSent and leaves on
  loadingFinished/loadingFailed.  WebSockets never enter (no
  requestWillBeSent).  Streamed responses (the same endless streams capture
  skips) leave as soon as their headers arrive: the body stays open by design, and waiting for it
  would mean this tab never settles again.  Anything still open after 60s is
  aged out as stuck.

  Returns when the inflight count is 0 for a continuous quiet period
  (default 0.5s).  Timeout default is 5s.

  Returns settle time in milliseconds.

=== MCP tools vs exec — settle behavior ===

MCP browser tools (browser_click, browser_type, browser_navigate, etc.) run
  the full observation pipeline: pre_observe → mutate → settle → post_observe.
  They automatically wait for network idle and return a changes: section (an
  AX-tree diff of what the mutation made appear/disappear/change state —
  "changes: none" means the page visibly ignored the action; a
  presentational reveal the AX tree can't see falls back to a
  "dom: +N −M elements" line from a MutationObserver) + the tree's
  node count (the tree itself only from browser_open and from a
  browser_navigate to a new URL, and not with tree=false; a click that loads
  a new document adds the root line, the page title; browser_tree has the
  tree, with refs) + network delta (failed and 4xx/5xx requests each, the
  first 8 others, the rest and the assets as count lines; browser_network
  has them all) + console delta (each distinct error or failed assert once,
  "(xN)" when its first line repeated; warnings, logs and the other levels
  as one count line; browser_console has the newest 200, limit= for more).  This means each MCP call returns only
  after the page is stable — the next call's auto-wait (2s) rarely fires
  because the element is already in the DOM.

exec-based mutations (calling tab.click(), tab.type_text() etc. in Python code)
  do NOT auto-settle.  The method returns as soon as the CDP command completes.
  If you need to wait for the page to settle after a mutation:
    await tab.click("button.submit")
    await tab.wait_for_idle()          # explicit settle

=== Session recovery ===

When Chrome invalidates a CDP session (HMR reload, same-origin navigation that
destroys the render process), tab methods detect the error and recover:

  Detection: error message contains "session with given id not found" or
  "no session with given id" (case-insensitive).  Any other RuntimeError
  propagates immediately.

  Recovery (_reattach):
    1. Detach old CDPSession from BrowserSession
    2. Re-attach to the same Chrome target ID (target ID is stable, only the
       session ID changes)
    3. Wait for ready signal (CSS or JS, 15s timeout)
    4. Sleep 0.3s for stability
    5. Retry the original CDP command once

  If the retry also fails, the error propagates.

=== WebSocket reconnect ===

On WebSocket connection loss (ConnectionClosed, OSError), BrowserSession
reconnects automatically on the next CDP command:
  - Opens a new WebSocket to the same Chrome debug port
  - Re-attaches all previously-tracked targets
  - Watch patterns survive reconnect
  - CDPSession objects and their DuckDB event stores are preserved —
    only Chrome session IDs change (remapped internally)
  - Serialized by an asyncio Lock to prevent concurrent reconnect races

A connect(url=) browser (a hosted provider, a lend lease) is kept through a
transient failure: a 5xx or a refused connection leaves its tabs parked, and
the next successful redial reattaches the same Tab objects with their history.
It is retired for good, with one browser_disconnected push naming the reason,
on a WebSocket close 4410, an upgrade refused 401/403/404/410, or
REPLD_URL_UNREACHABLE_S (default 300) of failed redials. browser_reconnected
is pushed only when a tab that still exists could not be re-attached, and names
it; a tab closed while the socket was down is a tab_closed to its owner instead.

=== Tab crash ===

A tab whose renderer crashed fails every page-served call at once with
TabCrashedError (and a tab_crashed push to the tab's claim) instead of riding out the
30 s timeout; browser_navigate / tab.navigate() / reload() revive it. A CDP
error raises CDPCommandError, a RuntimeError that keeps the JSON-RPC `code`.

=== DuckDB event store ===

Each attached tab has its own in-memory DuckDB connection.  All CDP events are
inserted synchronously on the asyncio loop (DuckDB inserts are microseconds).

  `events` is a view over two generation tables, with columns
  (rowid BIGINT, event JSON, method VARCHAR, request_id VARCHAR, target VARCHAR).
  rowid counts up per tab and is never reused.

  HAR views (har_entries, har_summary), console_entries, sse_entries, and
  lifecycle_entries are SQL views created on CDPSession init.

  Rotation: when the newer generation reaches 25,000 events the older one is
  dropped whole, so a tab holds its newest 25,000 to 50,000 events.

  Events survive reconnect (DuckDB is on the CDPSession object, which is
  preserved).  Events do NOT survive tab close + re-attach — new attachment
  creates a new CDPSession with a fresh DB.

=== Attachment race guard ===

BrowserSession.attach() tracks in-flight attaches via an _attaching set.  If
attach() is called concurrently for the same target_id, the second call
returns None immediately.

=== Click dispatch ===

tab.click() sends mouseMoved to the point, then Input.dispatchMouseEvent
mousePressed + mouseReleased.  The arrival matters beyond hover styling:
Chromium's native click synthesis can silently fail without it on some pages
(drag-capable elements are the confirmed case), and Playwright's own mouse
implementation always moves before pressing for the same reason.
type_text/key go through Input.dispatchKeyEvent with the virtual key code, so
editing keys act (Backspace deletes, arrows move the caret); tab.tap() is
Input.dispatchTouchEvent (touchstart/touchend).

=== Tree across frames ===

mode='aria' is Playwright's ariaSnapshot, evaluated as JS in the top frame's
execution context.  It does not enter any iframe: a same-process one renders
as a bare iframe line.  mode='ax' is the raw CDP accessibility tree: it
recurses into a same-process iframe (any depth) via DOM.describeNode's
frameId and a fresh Accessibility.getFullAXTree per frame, which is why it is
the mode that sees inside a same-process cross-origin iframe.  Both modes
cross out-of-process iframes the other way: attached iframe children are
discovered via DOM.getFrameOwner and their trees inlined (one level: an OOPIF
nested inside another OOPIF is attached but not inlined).
A ref names the document that issued it, so an action on the tab with a ref
from an inlined iframe runs in that iframe, and its receipt gives points in the
iframe's own viewport.  Chrome reports the iframe's dialogs on the tab
(browser_dismiss_dialog there) and its file choosers on the iframe, which
set_files on the tab finds.  A pre-arm (expect_file_chooser) goes on the iframe.
A browser.open() or tab.take() tab attaches its own out-of-process iframes as
it finds them; a get() or watch() tab's are attached only by a browser.watch
pattern, since a human may be on that tab.  release() keeps the attached ones.
An action on the tab does not wait for frames it attached by itself: their
requests are left running, and one too busy to give its tree is a line saying
so in place of it.  Watch a frame's URL to have actions wait for it.
"""


# skill://peers/guide.md: kernel-to-kernel calls. Keep the API lines in sync with
# peer.py and with _TOPICS["peers"]; phase 8 checks both against the real classes.
PEERS_GUIDE = """\
repld peers: call another project's kernel

A kernel is a long-lived process with its own interpreter, its own venv, its
own deps and its own warm state (an open model, a logged-in session, a
connection pool). `peers` lets one kernel call into another as an awaitable
object, so the first does not install what the second already has. The
function runs in THEIR kernel; only arguments and a JSON result cross.

  peer = peers.get("voice-api")                       # a name, or a path
  text = await peer.call("voice.transcribe", "/tmp/a.wav", lang="en")

Nothing goes through the MCP bridge: the client lives inside the calling
kernel, so cells, gists, @every tickers and defer() tasks can all use it.

== Finding a peer ==

  peers.list()      live kernels on this machine: [{name, cwd, pid, socket_path,
                    started_at, self}]. name is the project directory's basename.
  peers.get(target, *, start=False) -> Peer
                    sync and cheap; nothing connects until the first await.

target is a path (anything with a "/" or starting "." or "~") or the basename
of exactly one live kernel's directory. A path need not be running. A name that
matches nothing raises PeerNotFound listing the live names; one that matches
two raises PeerNotFound listing both paths, and you pass a path. The handle is
cached per project directory, so peers.get() twice returns the same object.

A Peer has .cwd (the resolved project directory) and .name.

"host:target" is a kernel on another machine, see "A peer on another machine".

== Calling ==

  await peer.call(target, /, *args, **kwargs)

target is any dotted name in the peer's kernel. Resolution, in order:
  1. The first segment is a name in the peer's __main__ if it has one,
     otherwise a module imported there. Gists import through the same
     auto-reloading hook a cell uses, so an edited gist is picked up.
  2. Each later segment is getattr; if the object is a module with no such
     attribute, a submodule of that name is imported.
  3. The result must be callable.
So "voice.transcribe" (a gist), "os.path.join", "math.sqrt" and a function you
defined in the peer's __main__ all work. There is no export list and no
declaration: reach is exactly what exec has there. target is positional-only,
so a remote parameter may itself be called "target".

How it runs on the peer:
  - async functions run on the peer's loop; everything else runs in a worker
    thread (the rule for sync cells), so a blocking callee does not stall the
    peer's kernel. A sync function that returns an awaitable is awaited.
  - every call is a tracked task there: it has a task id, its output spills
    like a cell's, it appears in `repld log` and `repld tasks`.
  - the call waits for the peer's repld_init.py to finish (at most 30 s), so
    the first call after a cold start does not see a bare __main__.

== Values and bulk data ==

JSON only, both ways. Arguments are checked before anything is sent: a value
that is not JSON-serializable raises TypeError locally and the peer never hears
of it. Tuples arrive as lists and dict keys as strings, as with any JSON.
A return value that cannot be serialized, or is over 8 MiB of JSON, comes back
as PeerCallError (remote_type "PayloadError"). The cap is the point: the socket
carries control and small values, not bulk.

Bulk data goes by file path. Both kernels run as the same user on the same
machine, so write the data to a file and pass the path, or have the callee write
its result and return the path. $XDG_RUNTIME_DIR is usually tmpfs (RAM-backed);
put multi-GB files on disk instead. The caller owns a file it hands over and
removes it afterwards; a peer's own spill files follow its normal eviction.

== Errors: did it run? ==

Every error says whether the target ran, which is what decides whether a retry
is safe.

  PeerNotFound(candidates)   a name that matches no/many live kernels. Never ran.
  PeerUnavailable            no kernel is running there, or it predates peers.
                             Never ran.
  PeerRefused(reason, code, data)
                             the peer declined before running anything. Never ran.
                             reason: "unresolved" (name not found, not callable,
                             import failed; data has the traceback), "bad_args"
                             (the arguments do not bind to the signature),
                             "cycle", "depth", "self".
  PeerCallError              it ran and raised, or returned something that cannot
                             travel. Carries remote_type, remote_message,
                             remote_traceback, output (a 4 KB preview of what it
                             printed), spill_path (the full output, on the peer's
                             disk, readable from here) and task_id. str() ends
                             with the remote traceback.
  PeerDisconnected(clean)    the connection ended before an answer. Whether it
                             ran is UNKNOWN, so nothing is retried. clean=True
                             means the peer said goodbye first (an orderly stop);
                             False is a crash or a kill.

All derive from PeerError, and are also attributes of peers
(peers.PeerCallError, ...). A call is never retried once its request is written;
reconnecting before that is fine. A graceful stop of the peer mid-call usually
answers as PeerCallError with remote_type "CancelledError" (it drained the task),
not PeerDisconnected.

== Async: gather, timeouts, cancellation ==

Each call opens a connection of its own, so calls are independent:

  a, b = await asyncio.gather(peer.call("svc.slow", 1), peer.call("svc.slow", 1))

runs both at once. At most 32 calls per Peer are in flight; more wait.

There is no timeout= argument (it could clash with a remote parameter). Use the
caller's own:

  async with asyncio.timeout(30):
      await peer.call("svc.long_job")

Cancelling the awaiting task, by timeout, by task.cancel(), by the MCP cancel of
a deferred cell, closes the connection; the peer notices and cancels the target.
It stops at the target's next await. A sync (threaded) target cannot be
interrupted: its task is cancelled and its result discarded, but the thread runs
to completion. If B must survive the caller going away, have the target defer()
the work inside B and return a handle.

A long peer call from an exec cell is a slow cell like any other: the call
becomes a task and its result is the value.

== Identity ==

Every call carries who asked, in the peer's terms:

  {"kernel": {"cwd", "pid", "socket"},
   "claude_session_id", "project_dir", "session_kind",   # who started it all
   "task_id",                                            # the calling task
   "chain": [{kernel, claude_session_id, task_id}, ...], # every hop, this one last
   # kernel also carries "host", the caller's hostname
   "pid_verified", "peer_pid"}                           # added by the peer

Inside a function called this way, `import repld; repld.peer_caller()` returns
it (None otherwise). Gists are modules: builtins are not globals there, so reach
them as repld.peer_caller(), repld.peers, repld.notify. (current_session_id()
is None inside a peer call: the connection is not a Claude session.)

The callee records it: the CellStart header in `repld log` reads
"# peer call from <project> (pid N verified, session S, task T)", `repld tasks`
shows from=peer:<project>/<session>, and get_task returns it as `caller`.

Only pid_verified is checked: the peer compares the claimed kernel pid with the
connecting process (SO_PEERCRED). The Claude session id and everything else is a
claim by a same-user process, for attribution, not authorization. A caller on
another machine is never pid_verified: the connecting process is the relay.

A peer call made from inside a peer call keeps the originating Claude session and
extends the chain, so a three-kernel path still names the human's session.
A defer() started inside a peer call is ambient on the peer: its completion push
goes to the peer's own sessions, and it keeps the caller.

== Cycles ==

A call whose chain already contains the target kernel is refused ("cycle"), as is
a call to your own kernel ("self") and a chain 8 kernels deep ("depth"). A -> B -> A
fails in B with PeerRefused, which A sees as PeerCallError(remote_type
"PeerRefused"). These calls would not deadlock (each side awaits, nothing blocks a
loop); refusing keeps every chain a simple path, so "who asked" is never ambiguous.
A kernel is itself only on its own host: the same socket path on another machine
is another kernel.

== A peer that is not running ==

By default a stopped peer is PeerUnavailable, and the message names the fix:
`repld --project DIR start`. Starting someone else's kernel is a decision, so a
call does not do it unasked.

  peer = peers.get("/home/me/voice-api", start=True)

start=True makes the first call start that project's kernel if none is up:
`python -m repld --project DIR start` as a subprocess (60 s), so it binds to its
own ./.venv. The environment is cleaned first: REPLD_BOUND, REPLD_SOCKET,
REPLD_PROJECT*, REPLD_OWNER_PID, VIRTUAL_ENV, PYTHONPATH and every variable this
kernel read from its own .env are dropped, so the new kernel does not run in the
wrong venv or inherit this project's secrets. start=True needs a path or a live
name, since a name is looked up in the live registry.

Use a path for services you start deliberately; a worktree path is a different
project from its main checkout.

== A peer on another machine ==

  mac = peers.get("mac:ios-app")              # a live kernel named ios-app, there
  mac = peers.get("me@10.0.0.5:/Users/me/ios-app", start=True)
  await mac.call("build.archive", scheme="App")

Everything before the first ":" is what you would hand to ssh (a config alias,
user@host); the rest is a name or path resolved on that machine. peer.host is
that first part, None for a local peer. Write "./a:b" for a local path whose
first part has a colon.

The first call runs `ssh host repld peer-pipe target`, a relay between its stdio
and that kernel's socket, so the callee cannot tell it from a local call and
call, info, inspect, gather, timeouts and cancellation all behave the same. That
call also learns where the far kernel listens, and repld forwards a local socket
to it over the same ssh connection (kept for 10 minutes idle): later calls dial
the forward and start nothing over there, a few tens of ms instead of a few
hundred. A forward that has died (the ssh connection expired, the far kernel
moved) is noticed by a ping before the request is sent, and that call goes
through peer-pipe again and rebuilds it. A host that refuses socket forwarding
just stays on peer-pipe. ssh runs with BatchMode: keys or an agent, never a
password prompt. The remote lookup adds ~/.local/bin to PATH, where
`uv tool install repld-tool` puts repld; both ends need a repld with peer-pipe.

The did-it-run answer holds: an ssh that cannot connect, a missing remote repld
and a stopped kernel are all PeerUnavailable (nothing was sent), an unknown name
is PeerNotFound, and a connection lost after the request went out is
PeerDisconnected. start=True starts the kernel on the far side, as a child of the
ssh session: on macOS that kernel is outside the login (GUI) session and cannot
use the keychain, so a kernel that signs or installs iOS builds must be started
from a terminal or LaunchAgent on the Mac itself, not with start=True.

peers.list() is local only.

== Typed shims (stubs) ==

Calling by string works, but you get no signatures or completion. Generate a local
gist whose functions forward to the peer:

  repld gist stub voice-api voice                      # all public functions
  repld gist stub voice-api voice.transcribe,detect    # just these
  repld gist stub voice-api voice --as vo --start      # name it; its calls start a stopped peer
  repld gist stub mac:voice-api voice                  # a peer on another machine, over ssh

  import voice
  text = await voice.transcribe("/tmp/a.wav", lang="en")

The stub is read from the peer's AST signatures (no import there), is ordinary
async def with the same parameters, kinds (positional-only, keyword-only, *args,
**kw), annotations and literal defaults. A default that is not a literal (a call
or a name) cannot be copied, so the stub uses a sentinel and leaves that argument
out of the forwarded call, and the peer applies its own default. It forwards what
it was given and nothing else.

Only public functions of a gist are stubbed (classes cannot cross as JSON). The
stub carries a __repld_peer_stub__ marker and a header: regenerate, do not edit.

  repld gist stub --check           every stub here: ok, stale or unchecked
  repld gist stub --check voice     one

--check re-reads each stub's peer and names the functions whose signature changed
or vanished ("transcribe: signature changed"); exit 1 if any stub is not ok. A
peer that is not running is "unchecked", never "ok"; so is a remote one whose
host ssh cannot reach. A remote stub records "host:/path/there", the directory the
far side resolved the name to, so it keeps working with that kernel stopped
(--start) or renamed. Regenerate with
`repld gist stub ... --force`; --force overwrites only an existing stub, never a
hand-written gist. `repld gist list` marks stubs ("stub -> voice-api (voice)").

== Writing the callee ==

Nothing to declare: public functions in a gist, or functions in repld_init.py, are
callable. Keep the contract in mind:
  - arguments and return are JSON; return a path for bulk data;
  - prefer async def for I/O so it runs on the loop, otherwise it takes a thread;
  - to learn who asked: repld.peer_caller();
  - print() goes to the peer's own log and the task's spill, not to the caller;
    it comes back only inside a PeerCallError (output, spill_path).
  - a function that must not be reachable from outside should not be public in a
    gist, or should check peer_caller() itself. Remember "private" here only
    means "not advertised": any dotted name can be called.

Inspecting a peer without calling it:
  info = await peer.info()          kernel identity (cwd, pid, python, venv), its
                                    public gists with function signatures, and the
                                    callables defined in its __main__
  await peer.inspect("svc.add")     what that name resolves to: kind, signature,
                                    async, doc, module, file. Runs nothing.

== Security ==

Any process of the same user can call any dotted name in a kernel. This is exactly
exec's reach, nothing more and nothing less: the kernel's unix socket was already
that door, and peers is a typed way through it. Caller identity is a claim; only
the kernel pid is verified. Do not treat a peer call as authenticated to a Claude
session. The socket stays local and uid-protected and nothing listens on TCP: a
"host:target" peer is reached through ssh, so whoever can ssh in as that user
can call that kernel, and nobody else. A remote caller's identity is all claim.

== Callbacks: a peer that tells you later ==

There is no subscribe call. A service that must tell a project when something
happens calls that project back as a peer, at the path the project registered
from:

  # the service's gist
  import repld
  SUBSCRIBERS = {}

  def subscribe(route):
      SUBSCRIBERS[route] = repld.peer_caller()["kernel"]["cwd"]

  async def publish(route, payload):
      project = repld.peers.get(SUBSCRIBERS[route], start=True)
      return await project.call("phone.on_call", payload)

  # the project
  await peers.get("voice-api").call("svc.subscribe", "2")

publish() must start from work the service kernel began itself: a webhook
handler, an @every tick, one of its own cells. Called inside the registering
call, or from a defer() that call started, it carries that call's chain and the
project refuses it as a cycle (PeerRefused).

start=True wakes a stopped project. The registered path is the caller's own
machine's: a "host:" caller cannot be called back by it.

The handler runs with no Claude session. Its notify() reaches the sessions
connected at that moment and is dropped when there are none, so a handler whose
event must survive stores it before it notifies. The service retries on
PeerRefused and PeerUnavailable (the handler never ran) and not on
PeerDisconnected (it may have).

== Not in scope ==

No cross-kernel event stream: nothing holds a connection open to be told when
something happens in another kernel. Use a callback (above), poll with @every,
or have the callee notify() its own sessions.
Live objects do not cross; return the data, or a path to it.

A callee that must answer with no kernel running is not a peer: graduate the
gist to its own service, skill://gists/production.md.

== Reference ==

  peers.list() -> list[dict]
  peers.get(target, *, start=False) -> Peer    target: name | path | "host:name" | "host:path"
  await peers.close_forwards() -> None         cancel the ssh socket forwards of "host:" peers (the kernel does this as it stops)
  await peer.call(target, /, *args, **kwargs) -> JSON value
  await peer.info() -> dict
  await peer.inspect(target) -> dict
  repld.peer_caller() -> dict | None          (inside a call made to this kernel)
  peers.PeerError / PeerNotFound / PeerUnavailable / PeerRefused / PeerCallError
  / PeerDisconnected
  repld gist stub <peer> <gist>[.fn,...] [--as NAME] [--global] [--start] [--force]
  repld gist stub --check [NAME...]
"""


def _deps_hint() -> str:
    """The dependency paragraph. Reads cwd only — no kernel needed."""
    if (Path.cwd() / "uv.lock").exists():
        return (
            "Dependencies: this is a uv project. "
            "Add packages with `uv add <pkg>`; the next import picks a new "
            "package up with no restart (an upgrade of one already imported "
            "needs `repld restart`). "
            "Gists can also declare __repld_deps__ for auto-install at boot."
        )
    return (
        'Dependencies: gists can declare __repld_deps__ = ["pkg"] '
        "for boot-time install into a shared, interpreter-versioned dir "
        "(never the project venv, which uv sync would prune). "
        "Stdlib and pre-installed packages are always available."
    )


_COLD_START = (
    "No kernel is running for this project, so the tool list is partial: gist "
    "and browser_* tools appear only once one is up. Any exec call starts it "
    "and the full list follows; do not treat the missing tools as broken."
)


def static_instructions() -> str:
    """`build_instructions` minus everything that needs a live kernel.

    The bridge answers `server/discover` from here when no kernel is up and
    there is no cache to read, so this is the instruction
    text for exactly the sessions that start cold. It was `_EXEC_MODEL` alone,
    which left the first session in a project — the one deciding how to
    structure the work — never told that ./gists is on sys.path, that _tool_*
    functions become MCP tools, or that __repld_deps__ exists. Nothing
    re-sends `instructions` after the lazy spawn, so it stayed missing for
    that whole session.

    Deliberately adjacent to `build_instructions`: the two compose the same
    constants in the same order, and what's absent here is only what genuinely
    depends on kernel state — the browser model, the gist listing, and
    registered gist tools.
    """
    # The join-a-list shape deliberately mirrors build_instructions below.
    return "\n\n".join(  # noqa: FLY002
        [
            _COLD_START,
            _EXEC_MODEL,
            _GISTS_MODEL,
            _PEERS_MODEL,
            _deps_hint(),
            _PLAYBOOK,
            _reference(),
        ]
    )


def build_instructions(hidden: Collection[str] = ()) -> str:
    """Compose INSTRUCTIONS from kernel state, within `INSTRUCTIONS_BUDGET`, naming no gist in *hidden*."""
    return render_instructions(build_instruction_parts(), hidden)


def build_instruction_parts() -> dict:
    """What the instructions are composed from, as JSON.

    `kernel.cache` keeps it, so the bridge can compose them for a session with
    gists hidden (`--user-gists`) while no kernel is up.
    """
    import __main__

    from . import gists

    failed: list[tuple[str, Path, str]] = []
    owned = gists.scan_owned_tools(failed)
    head = [_EXEC_MODEL]
    # Browser section only if the browser object exists in the namespace
    if "browser" in __main__.__dict__:
        head.append(_BROWSER_MODEL)
    head.append(_GISTS_MODEL)
    return {
        "head": head,
        "tail": [_PEERS_MODEL, _deps_hint(), _PLAYBOOK, _reference()],
        "tools": [[t["name"], gist] for gist, t in owned],
        "failed": [[name, f"{name} ({reason}; {p})"] for name, p, reason in failed],
        "gists": [
            [name, f"  {gists.import_hint(name, defaults=False)}  {doc[:70]}"]
            for name, doc in gists.scan()
        ],
    }


def render_instructions(parts: dict, hidden: Collection[str] = ()) -> str:
    """The instructions `build_instruction_parts` describes, without the tools and listing lines of the gists in *hidden*.

    Everything fixed comes first in priority order; the gist listing is the
    elastic part and takes what room is left, so no client cut ever lands
    mid-section.
    """
    head, tail = parts["head"], list(parts["tail"])
    tools = _format_tool_line(
        [gist for _, gist in parts["tools"] if gist not in hidden]
    )
    if tools:
        tail.insert(0, tools)
    # `.get`: a same-version `kernel.cache` written before the key existed passes `bridge._load_cache`.
    failed = _format_failed_line(
        [entry for name, entry in parts.get("failed", []) if name not in hidden]
    )
    if failed:
        tail.insert(0, failed)
    room = INSTRUCTIONS_BUDGET - len("\n\n".join(head + tail)) - 2
    shown = [(name, line) for name, line in parts["gists"] if name not in hidden]
    listing = _gist_listing(shown, room)
    return "\n\n".join(head + ([listing] if listing else []) + tail)


def _format_tool_line(owners: list[str]) -> str | None:
    """One line saying how many gist tools there are and which gists own them, or None with no tools.

    The client lists every tool by name already, so the line names the owning
    gists only and is held to `_TOOL_LINE_MAX`: it is fixed text, ahead of
    the doc pointers a client cut would otherwise take.
    """
    if not owners:
        return None
    gists = list(dict.fromkeys(owners))
    lead = f"Gist tools: {len(owners)}, callable directly as MCP tools (no exec), from "
    tail = "."
    names = _fit_names(gists, _TOOL_LINE_MAX - len(lead) - len(tail), " and {n} more")
    return f"{lead}{names}{tail}"


def _format_failed_line(entries: list[str]) -> str | None:
    """One line naming each gist whose import raised and why, held to `_FAILED_LINE_MAX` and counting the entries cut; None with none."""
    if not entries:
        return None
    lead = (
        "Gists that failed to import, so their tools are missing "
        "(`import NAME` in exec shows the traceback): "
    )
    room = _FAILED_LINE_MAX - len(lead) - 1
    # Each entry held to half the room, so the first is always shown, cut if longer.
    cut = [e if len(e) <= room // 2 else e[: room // 2 - 4] + " ..." for e in entries]
    return f"{lead}{_fit_names(cut, room, ' and {n} more')}."


def _gist_listing(gists: list[tuple[str, str]], room: int) -> str | None:
    """The gists as (name, line) pairs in `room` characters: every line if all fit, else the names alone; None with no gists.

    A listing that names fewer gists than there are ends by saying how many
    more and where they are, and one is always given, so a session is never
    left without the pointer to the rest.
    """
    if not gists:
        return None
    full = "\n".join(["Available gists:", *(line for _, line in gists)])
    if len(full) <= room:
        return full
    lead = "Available gists (import by name; API: skill://<name>/api.md, _ as -): "
    # Not repld://gists/_registry: it lists only gists some project has imported.
    more = " ...and {n} more, each a skill with its API at skill://<name>/api.md"
    if room < len(lead) + len(more.format(n=len(gists))):
        return (
            f"Gists: {len(gists)}, each a skill with its API at skill://<name>/api.md."
        )
    return lead + _fit_names([name for name, _ in gists], room - len(lead), more)


def _fit_names(names: list[str], room: int, more: str) -> str:
    """As many of `names` as `room` characters hold, comma-separated, then `more` (formatted with the count left out) if any are."""
    shown: list[str] = []
    used = 0
    for i, name in enumerate(names):
        left = len(names) - i - 1
        reserve = len(more.format(n=left)) if left else 0
        cost = len(name) + (2 if shown else 0)
        if used + cost + reserve > room:
            return ", ".join(shown) + more.format(n=len(names) - i)
        shown.append(name)
        used += cost
    return ", ".join(shown)


# ---------------------------------------------------------------------------
# OVERVIEW (repld help, no topic arg)
# ---------------------------------------------------------------------------

OVERVIEW = """\
repld — persistent Python kernel exposed to LLM agents over MCP.

Setup (once per project, per machine):
  uv tool install repld-tool
  claude mcp add repld -- repld bridge
  Local scope, so nothing repld-shaped lands in the project directory.

Architecture:
  Editor pane:   `claude` (or equivalent) — the bridge starts a headless
                 kernel for the cwd if one isn't running, and heals it if
                 it dies. Nothing to start by hand.
  Terminal pane: `repld`   kernel + live display, when you want to watch
                 it; `repld log -f` works either way.

A `repld_init.py` in the project root is executed into __main__ at boot —
by every kernel for that project, however it was started.

Runtime state lives in $XDG_RUNTIME_DIR/repld/projects/<slug>/, never in
the project directory.

One asyncio loop, one __main__ namespace shared with the agent. Cells run
via the MCP `exec` tool. A slow cell becomes an MCP task; pushes wake the
agent when deferred work completes, files change or webhooks fire.

Commands:
  repld                    Start a kernel in cwd (with the live display)
  repld exec CODE          One-shot: run code in kernel, print result, exit
  repld exec               Interactive REPL (state persists in kernel)
  repld log [-f]           Recent kernel activity; -f streams it live
  repld status [--json]    pid / uptime / dashboard + live kernels elsewhere
  repld start              Start a headless kernel if none is running (for hooks)
  repld stop [--all]       Stop this project's kernel (or every one)
  repld restart            Stop, then start a fresh headless kernel
  repld dashboard          Open the kernel's web control panel (supplies its API
                           token; the page is not served without one)
  repld gate               List gates waiting on a human answer
  repld gate answer ID VAL Answer one (the route for a headless kernel)
  repld tasks [--json]     In-flight defer() tasks and @every tickers
  repld tasks wait|cancel ID  Block on one task's result, or cancel it
  repld bridge             Stdio MCP bridge (Claude Code spawns this)
  repld gist new NAME      Scaffold a tool gist in ./gists/NAME.py (--package: NAME/__init__.py,
                           --skill: that plus a SKILL.md)
  repld gist fetch URL     Download a GitHub gist into ./gists (--global)
  repld gist add NAME      Link a gist registered in another project
  repld gist add owner/repo  Clone a git gist into ~/.repld/gists (--local: ./gists)
  repld gist pull [NAME]   Fast-forward git-backed gists from their upstream
  repld gist rm NAME       Unlink a gist (--stale drops dead links + registry entries)
  repld gist list          Show local, global, linked + linkable gists (--check fetches git
                           state, --linkable describes what other projects offer)
  repld gist lint [NAME]   Check gist(s) for common authoring gaps
  repld gist stub PEER GIST  Typed shims that call another project's kernel
  repld browser ARGS...    Re-exec with browser deps (duckdb/websockets/pillow)
  repld help [TOPIC]       This help (re-fetchable: agent can `!repld help`)

  repld --project DIR CMD  Run CMD for another project's kernel (before the
                           subcommand; --project-git: the main checkout of
                           this worktree)

Topics:
  exec      exec / defer / get_task / cancel + push kinds
  browser   Tab and Browser Python API
  gists     Auto-reloading module directories
  gates     ask / confirm / choose / form + notify
  peers     Call another project's kernel as an awaitable service
"""


# ---------------------------------------------------------------------------
# Topics (pure API reference for user — no behavioral explanations)
# ---------------------------------------------------------------------------

_TOPICS: dict[str, str] = {
    "exec": """\
exec(code, timeout=2.0)
  Inline when the cell ends within timeout. Past it, a client that takes MCP
  tasks (interactive Claude Code, `claude --bg`) gets a task: the call
  returns, the client polls, and the result is delivered when the cell ends.
  A client with no tasks (`claude -p`) has its call held open until the cell
  ends, whatever timeout said. An exec cell sends no completion push.
  timeout is only how long to wait inline; leave it out unless you want a
  longer inline wait. Never wait with sleep (in Bash or a cell) or a raised
  timeout: start the cell or defer() it, end the turn, and the result or the
  task_done push wakes the session. A client with tasks waits 110 s at most,
  then gets the task: Claude Code takes a call from the model after 120 s
  anyway.
  A cell that asks a human (ask/confirm/choose/form) hands over at once:
  the human gets a dialog on that task.
  The result is text; a value is its Python repr, so print(json.dumps(x))
  for a caller that parses it. The task id the client names is the kernel's:
  get_task and cancel take it, from any session, for an hour after it ends.
  Calls from one session run concurrently: each rides a kernel connection
  of its own.
  Escape (a cancelled call) stops the cell; ending the session does not.
  A kernel that dies under a task fails the task; the next call starts a
  fresh kernel with an empty __main__.

  REPLD_CODE_MODE=1 in the bridge's environment (read once, at bridge start)
  shapes that session's exec results for a script (Claude Code's Code Mode):
    value        printed as JSON when json.dumps accepts it (str, bool, None
                 inside containers, dict, list), else its repr as before
    no output    the text `null`, not `(no output)`
    past timeout an MCP task, as for any session. The script's call returns
                 the task's result, in the shapes here, only when Claude Code
                 waits on MCP tasks: start claude with
                 CLAUDE_CODE_DISABLE_MCP_TASK_BACKGROUND=1. Without it the
                 script gets the client's "moved to the background" sentence
                 (a string) and the result reaches the model later.
    big output   {"truncated": true, "spill_path": "/path", "bytes": N} in
                 place of the head+tail preview; the file holds all of it,
                 so a lone value there is still one line of JSON to parse
    a raise      unchanged: the call throws with the traceback text
  get_task, cancel and gist tools answer such a session in JSON text alone
  (no structuredContent, no outputSchema in tools/list): a script receives
  structuredContent as a string, and JSON text as an object. A gist tool's
  big output is the same {"truncated": true, ...} pointer. browser_* tools
  stay prose for a model; a script wanting browser data runs exec on the
  browser object, e.g. exec("(await browser.get('x')).network()").
  print() output is untouched, so a cell that prints and returns is still
  mixed text.
  A gate in the cell shows its dialog while the script waits, and Escape
  cancels the cell. defer() returns its task id to the script, and get_task
  and cancel take it.
  The variable is a promise by whoever sets it: repld cannot see whether
  Code Mode is really on, and an ordinary session with it set reads JSON
  where it expects prose. Leave it unset for `claude -p` and `--bg`.
  Spill: $XDG_RUNTIME_DIR/repld/{pid}-{tid}.out
  Preview: head+tail + [full output: /path]

  _ / __ / ___          last three results
  _N                    result of cell N
  Top-level await       supported
  Where a cell runs     with top-level await: on the shared loop, so sync I/O
                        there stalls every session (loop_blocked); without:
                        a worker thread, where sync I/O stalls nothing

no_display(value) → value
  Return a value from a cell without auto-display re-printing it (still
  binds _/_N). For functions that already print(...) their own output.

defer(coro, label=None) → task_id
  Fire-and-forget. A task_done push on done. Visible to get_task/cancel.
  coro can also be a zero-arg callable that builds the awaitable —
  defer(lambda: asyncio.gather(a(), b())) — so gather()/create_task()
  construct on the kernel's loop instead of a sync cell's own thread.
  A non-None return value is printed (into the push) and recoverable
  afterward as get_task(task_id)["result"] (a bounded repr — there's no
  cell number to bind _/_N to instead). no_display() suppresses the print
  but not the get_task recovery, same as it does for an exec cell.

every(seconds, label=, delay=0, tab=)(fn) → fn   periodic ticker; fn.cancel() stops
  delay= defers the first tick (default: tick now)
  tab=pattern resolves browser.get(pattern) fresh each tick, passed to fn(tab)
every.list()        → list  active EveryHandles
every.cancel_all()  → None  stop all tickers

get_task(task_id)  → {done, text, spill_path, ...}
cancel(task_id)    → {cancelled: bool}

Push kinds (each arrives as a message from repld-<kind> ending [repld push kind="..." ...]; values are JSON strings):
  task_done             a defer() task finished (an exec cell sends none)
  every                 periodic tick result or error (kind=every, label=fn_name)
  awaiting_human        a gate with no dialog is pending (from defer() or the bootstrap; carries the answer command when headless)
  bg_task_error         uncaught exception in background task
  loop_blocked          asyncio loop blocked > 5s (task + stack holding it in meta/content)
  loop_kill             watchdog requested cancellation of the task holding the loop
  loop_unblocked        a reported block ended (blocked_s in meta)
  init_loaded           repld_init.py ran at boot (__main__ pre-populated)
  init_error            repld_init.py raised
  browser_connect       dashboard connected to Chrome (port in meta)
  browser_watch         dashboard watched a pattern (pattern in meta)
  browser_unwatch       dashboard unwatched a pattern
  controls              window.controls action observation (control, action, state in meta)
  console_error         console.error or uncaught exception on a tab you claim
  dialog                native JS dialog answered, or waiting for the human (target, dialog_type, action in meta)
  filechooser           native file chooser opened — resolved (pre-armed) or left open (target, mode in meta)
  captcha               a captcha needs a human, or was solved (target, vendor, state in meta)
  auth                  HTTP Basic/Digest challenge cancelled (no pre-arm) or left to Chrome's prompt (target, scheme, realm in meta)
  download_started      a download began on a tab you claim; download_done / download_canceled
                        follow (path in meta, remote_path on a url= browser)
  tab_crashed           a tab's renderer crashed; navigate or reload revives it (target in meta)
  tab_closed            a tab you claim was closed from outside repld
  browser_disconnected  a url= browser was retired (reason in the text); broadcast
  browser_reconnected   Chrome reconnected and a live tab failed to re-attach; broadcast
  browser_warning       a drag endpoint was occluded by another element (target in meta)
  pin_lost              pinned tab navigated cross-origin, or the human pressed Unpin (target in meta; by=human)
  browser_disconnect    dashboard disconnected a Chrome connection or tab
  venv                  a project venv was adopted onto the running kernel

  A bare notify("...") carries no kind at all — meta is whatever keywords you
  passed, and {} if you passed none. Pass kind= yourself to filter on it.
""",
    "browser": """\
Tab (async unless noted):
  tab.js(expr, await_promise=, user_gesture=, timeout=) → any (RendererBusyError, a TimeoutError, when the page's main thread is stuck and the browser still answers; NavigatedError when the page navigates mid-evaluate)
  tab.tree(mode="aria", at=None, in_crop=None)  → list[str] (aria: [ref=eN] snapshot, JS-engine based, can't cross a same-process iframe; "ax": raw CDP tree, recurses into same-process iframes at any depth, no refs; at="x,y": elided [ref=eN] tree + cropped screenshot, hit-tested at a point; in_crop=path: at= is a pixel within that earlier crop, no scale math needed)
  tab.captchas()                                → list[Captcha] (vendor, state unsolved|challenge|solved|invisible, visible, iframe, sitekey; detection only)
  tab.wait_captcha(timeout=600)                 → list[Captcha] (polls until no captcha needs a human; TimeoutError naming what is still unsolved)
  tab.click(selector_or_x_y, button=, click_count=) → Receipt (strict resolve + actionability wait; names what was hit; 'x,y' clicks a viewport point with no DOM to resolve)
  tab.plan_click(selector_or_x_y, button=, click_count=) → Action (resolves and hit-tests, presses nothing; action.run() clicks at the planned point, action.gate() holds it behind a confirm gate and raises ActionDeclined on no)
  tab.wheel(x, y, dy=, dx=)                        → Receipt (a real wheel event at a viewport point, reaching canvas/map listeners tab.scroll's touch gesture does not; positive dy scrolls down)
  tab.tap(selector_or_x, y=)                       → Receipt (touch event, 3s timeout)
  tab.set_viewport(width, height)                  → None (fixed viewport at scale 1 — screenshot px == page px; browser_open's viewport= calls it)
  tab.front()                                      → None (Page.bringToFront; every input method and screenshot() auto-call this on a hidden tab)
  tab.auto_front                                   → bool (settable; False never raises this tab's window, e.g. a lent tab; default True)
  tab.swipe(x1, y1, x2, y2, steps=, duration_ms=)  → None (touch scroll)
  tab.scroll(selector, dy=, dx=, steps=, duration_ms=) → None (touch-scroll container; positive dy scrolls down, dx right)
  tab.type_text(selector, text, delay_ms=, press_enter=)  → Receipt (clears first; verifies value, native-setter fallback for controlled inputs)
  tab.select_option(selector, option)                     → Receipt (native <select> or custom listbox; types into an aria-autocomplete filter to reach virtualized options; a miss lists the options)
  tab.hover(selector)                                     → Receipt (park the pointer on an element or 'x,y' point; hover-revealed UI stays up)
  tab.drag(source, to, steps=, duration_ms=, dwell_ms=)   → Receipt (press→micro-steps→paced moves→dwell→release; endpoints are selectors or (x,y)/'x,y')
  tab.key(key)                                            → None (named keys, chars, "Ctrl+A" combos; VK-coded so Backspace/arrows actually edit)
  tab.keys(keys, delay_ms=)                               → None (sequence of presses in one call)
  tab.wait_for(selector, timeout=5)                       → None (wait for element to appear)
  tab.wait_for_idle(timeout=5, quiet=0.5)                 → int  (network idle; returns settle ms)
  tab.dismiss_dialog(accept=True, prompt_text=)           → str  (answer the open dialog, else pre-arm the next one, one-shot)
  tab.take() / tab.release()                              → str  (hold the tab: repld answers every native prompt / shared: left to the human; tab.mode reads it)
  tab.set_files(paths)                                    → str  (resolve the most recent open file chooser, an attached iframe's too; [] cancels; raises if none open)
  tab.expect_file_chooser(paths)                          → str  (pre-arm the next file chooser's files, one-shot)
  tab.expect_auth(username, password)                     → str  (pre-arm the next HTTP Basic/Digest challenge, one-shot)
  tab.grant_permissions(permissions, origin=None)         → str  (pre-authorize camera/mic/geolocation/etc; call before the page asks)
  tab.fetch(url, method=, body=, headers=)                → {status, ok, body, base64Encoded}
  tab.navigate(url)                                       → None
  tab.reload()                                            → None
  tab.close()                                             → None (Target.closeTarget)
  tab.controls()                                          → dict | None
  tab.invoke(control, action, args=)                      → dict
  tab.screenshot(full_page=, force=, path=)               → dict {path, width, height, bytes} (native res; raises over the vision token budget unless force=True)
  tab.cookies()                                           → list[dict]
  tab.http_client(base_url=None, **kwargs)                → httpx.AsyncClient (requires `http` extra; copies tab's cookies for plain concurrent HTTP calls)
  tab.cdp(method, **params)                               → dict
  tab.screencast(handler, **opts)                         → Screencast (stream repaints to handler(Frame); acked per frame, never stored; sc.stop())

Tab: pin + gate bridge (see skill://browser/guide.md for pill lifecycle + heartbeat detail):
  tab.pin(reason="", guard_unload=True)  → None  inject pill + guard (guard_unload=False for dev-loop tabs); idempotent
  tab.unpin()                            → None  remove pill + guard
  tab.confirm(prompt, **kw)              → bool  gate routed to pill UI
  tab.choose(prompt, options, **kw)      → str   gate routed to pill UI
  tab.ask(prompt, **kw)                  → str   terminal only (no pill UI for text input)

Tab (sync — DuckDB queries):
  tab.network(url=, method=, status=, type=, since=, include_assets=)  → Rows
  tab.request(request_id)                                              → dict
  tab.body(request_id)                                                 → dict
  tab.console(level=, source=, since=, limit=200)                      → Rows
  tab.sse(url=, event_name=, since=)                                   → Rows
  tab.lifecycle(name=, since=)                                         → Rows
  since= on all four is epoch seconds (time.time()).
  tab.clear()                 → None
  tab.control_observations()  → list[dict]

  row.body()                             → dict (response body for a Row)

Tab (async — Fetch capture control):
  await tab.enable_capture()   → None
  await tab.disable_capture()  → None

Tab properties:
  tab.url / tab.title / tab.type         str   target info (type: page/iframe/worker)
  tab.target_id / tab.parent_frame_id    str   short ID; parent frame for iframes
  tab.capture_bodies                      bool  Fetch body capture (True on get/open, False on watch)
  tab.ready_confirmed                     bool  True = explicit ready= polled and satisfied; False = best-effort fallback
  tab.label                               str | None  colored ID bar; set "text" / ("text", "#hex") / None to clear; survives navigation

Browser:
  browser.connect(port=, profile=, url=, headers=)  → Browser  (add Chrome instance; profile= reads DevToolsActivePort; url= attaches by http(s)/ws(s) URL)
  browser.get(target, timeout=, fresh=, ready=)     → Tab  (glob or target ID; skips workers for globs)
  browser.watch(pattern)                            → str  (watch all matching, auto-attach new)
  browser.open(url, ready=, new_window=)            → Tab  (starts `agent`; new_window= keeps it visible, so video is not reclaimed)
  browser.acquire(pattern, open=, ready=, timeout=) → Tab  (get(), falling back to open() on a miss)
  browser.tabs                  → list[Tab]
  browser.pages()               → list[dict]
  browser.detach(pattern=)      → str
  browser.patterns              → list[str]  active watch patterns
  browser.clear(target=)        → str
  browser.disconnect(port=)     → str  (unpins tabs first; port=None disconnects all)
  browser.suppress(pattern)     → str  mute console errors matching substring
  browser.unsuppress(pattern)   → str  un-mute
  browser.suppressed            → list[str]  active suppress patterns
  browser.no_capture(url_glob)  → str  skip Fetch interception for matching tabs
  browser.capture_ok(url_glob)  → str  undo — re-enable capture
  browser.no_capture_patterns   → list[str]  active exemption globs

  ready= takes a selector or a JS expression, classified exactly as
  click/type_text classify theirs: '.', '#', '[', 'data-', a bare tag or
  custom-element name, and text=/role=/label=/:has-text/aria-ref= → polled as
  an engine existence check (never strictness); anything else is evaluated as
  a JS expression and must return truthy (one that raises is reported, not
  polled out). Tab waits for the signal before returning; on session loss
  (HMR/navigation) it re-attaches and waits again. navigate() and reload()
  also wait for it. Convention: add data-testid to your root layout component.

Selectors (click/tap/type_text/select_option/hover/drag):
  .css-class, #id, [attr], tag           CSS
  [data-testid='name']                   CSS (recommended for own code)
  [aria-label="Aug 30"] button           CSS descendant — scope to one ancestor
  text=Submit                            exact text match
  role=button[name="Save"]              ARIA role + accessible name (accname)
  label=Username                        input by label
  placeholder=Search                    input by placeholder
  testid=x                              data-testid shorthand
  button:has-text('OK')                 CSS + text filter
  aria-ref=e12                          ref from tab.tree() (dies on navigation, reattach or removal)
  getByRole('button', { name: 'OK' })   Playwright locator call — ambiguity-error suggestions paste as-is

  All forms resolve through the vendored Playwright engine (isolated world,
  once per document) and pierce open shadow roots. Strict: >1 match with no
  single visible winner errors with a candidate digest; a lone match is used
  visible or not; input then waits for visible/enabled/stable.

  `>>` scopes any engine-native form to an ancestor: '[aria-label="Aug 30"]
  >> text=Click'. Left side must be plain CSS — a repld shorthand there
  (label=, testid=, getBy*()) swallows the whole `>> ...` tail as literal text.

Touch vs mouse:
  tab.click()  — Input.dispatchMouseEvent (works everywhere)
  tab.tap()    — Input.dispatchTouchEvent (fires touchstart/touchend)
  tab.swipe()  — touch sequence for scrolling
  tab.scroll() — swipe sugar: scroll a container by (dx, dy) pixels

  Touch events may hang on complex apps (React, Messenger) where JS handlers
  block. tap/swipe/scroll have a 3s timeout and raise TimeoutError cleanly.

Mobile viewport testing:
  Emulation.setDeviceMetricsOverride (via tab.cdp) can leave viewport metrics
  inconsistent if reapplied on a tab that already has a different override —
  confirmed on real hardware: document.documentElement.clientWidth and
  window.innerWidth can disagree on the same page load, which a real browser
  never does on a fresh one. Use a fresh tab per distinct size, and verify
  clientWidth === innerWidth before trusting anything measured or captured.

  For definitive results, or when emulation disagrees with itself, a real
  device over ADB sidesteps emulation entirely: `adb forward tcp:PORT
  localabstract:chrome_devtools_remote`, then Browser(port=PORT) connects to
  the device's actual Chrome — same Tab API, real rendering. Worth a gist for
  repeated use (connect, forward, `adb shell screencap` for true
  native-resolution screenshots instead of CDP's).

Target IDs: "{port}:{6-hex}" (e.g. 9222:887d3d). Stable across navigation.
Browser(port=N) creates a standalone instance for non-default ports (e.g. ADB-forwarded).
Requires: Chrome 140+ with --remote-debugging-port=9222
""",
    "gists": """\
Paths:
  ~/.repld/gists/      global (all projects)
  ./gists/             per-project

Both on sys.path at kernel startup; ./gists wins over ~/.repld/gists for a name in
both, and the import prints a `note: ... shadows ...` line naming the copy it hid.
A gist in another repo's gists/ is not seen until linked (`repld gist add NAME`, or
a symlink in ~/.repld/gists/). Auto-reload: edit file, re-import → fresh module.

A gist at a path the kernel does not search (a worktree's copy under edit):
  from repld import gists
  wt = gists.load("../wt/gists/foo.py")   # or a package dir; call again after an edit
It is the module `foo@<hash>`: `import foo` and whatever imported foo keep the
search-dir copy, and while both exist each run prints which file each name
gives. Calling it again re-runs it when any of its files changed. `gists.add_search_dir(DIR)`
(for `repld_init.py`) adds a dir for every session, searched last, so it never
replaces a gist of the same name.
Module-level state does not survive a reload; keep it in __main__:
  STATE = __main__.__dict__.setdefault("_<gist>_state", {})

Reload happens at an `import` statement or a tool call, per module: editing,
deleting or shadowing a gist (a same-named file in a higher-precedence dir)
takes effect on the next one, and reloads the gists that imported it. It does not reach:
  - names a cell bound (`from foo import bar`): run the import again.
  - modules loaded with `importlib.import_module`, which skips the hook.
A gist with `_tool_*` functions is imported on the event loop to build its tool
schema, at boot and again within a couple of seconds of an edit, so module-level
`asyncio.create_task`, `defer()` and `every()` work. `tools/list` serves the
last scan; a `tools/call` imports a changed gist on the loop too. A gist whose
import raises there (`SystemExit` included) serves no tools, and the instructions
name it with the reason and the file it was raised at.

Discovery (what each field says, and where it is shown):
  The docstring summary says what the gist is; the skill description says
  when to load it; the skill body holds judgment (which tool for which job,
  what to check first, what to avoid); files hold depth (the skill's api.md,
  files beside a package's SKILL.md).
  Module docstring summary (the first line, continued to the end of that
    sentence): the gist's line in the server instructions (cut to 70
    characters), the first line of its api.md, `repld gist list`, and the
    skill description when none is set. A public gist with neither a summary
    nor a skill description serves no skill and so no api.md (lint:
    docstring).
  __repld_help__ = "...": replaces the summary in the instructions line,
    read from the imported module only, so it
    shows once the kernel has imported the gist.
  __repld_usage__ = "app = await App.connect()": the import line in the
    instructions and at the head of the skill's api.md, and the hint a NameError on `app` prints.
  Skill description (SKILL.md frontmatter or __repld_skill__): the skill
    listing only, never the instructions. End it with "Use when ...": a
    ~/.repld/gists gist the model loads on its own is linted for one, the
    docstring summary included when that is what is served.

Workflow:
  1. Write gists/foo.py (with docstring)
  2. import foo
  3. Edit → re-import → fresh module

Tool registration:
  Name handlers _tool_{name}(param: type = default, ...) → str | dict.
  Schema is inferred from type hints + defaults; the docstring's summary
  (its first line, continued to the end of that sentence) -> tool
  description. Tools appear in tools/list automatically; no exec
  round-trip needed.
  Type map: str→string, int→integer, float→number, bool→boolean,
  list→array (list[T] adds items), dict→object, Literal[...]→its values
  as an enum. No annotation → string. No default → required.
  Describe a *parameter* with Annotated[T, "..."]: the docstring's summary
  is spent on the tool description, so this is the only place to say
  what a date format or an id refers to. Composes with `| None`.
  Scaffold: repld gist new <name> (--package, --skill: see below)
  A sync handler runs off the loop, like a sync exec cell: asyncio.get_running_loop()
  and create_task fail in its body. Schedule work with repld.defer() / repld.every(),
  or write the handler `async def`, which runs on the loop.

  Example:
    async def _tool_foo_query(
        term: Annotated[str, "Search term, matched against name + tags"],
        since: Annotated[str | None, "From date YYYY-MM-DD"] = None,
        limit: int = 10,
    ) -> dict:
        \"""Search foo for term.\"""
        return {"result": ...}

  @repld.tool(title=, read_only=, destructive=, idempotent=, open_world=)
  on the handler sends a display title and the MCP behavior hints; a
  read_only tool may run in parallel with others. Unset hints aren't sent.

  Return repld.Image(png_bytes, "image/png") (or a list mixing it with
  str/dict items) and the caller sees the image in the tool result itself:
  each item is its own content block, and an image is never spilled.

  A _tool_* function is the only way to register a tool; a __repld_tools__
  list is ignored entirely, and `repld gist lint` flags one still lying
  around.

Packages:
  A gist can be a directory, gists/NAME/__init__.py with submodules beside it;
  in one dir it wins over a NAME.py. Its surface (listing, api.md,
  tools) is what __init__.py defines plus what it re-exports with
  `from .sub import Name` (or `*`), so a _tool_* re-exported that way is a tool.
  __repld_deps__ in __init__.py covers every submodule. Editing any file in
  the package reloads the whole package, and the gists that import from it.
  Scaffold: repld gist new --package NAME

Skills:
  Every public gist is also a skill, /repld:NAME (an `_` in NAME reads as `-`),
  served by the bridge over the MCP Skills extension without starting a kernel.
  Its SKILL.md is the frontmatter, then the body of a handwritten
  gists/NAME/SKILL.md if the package has one, then one line naming api.md:
  the gist's API, generated beside it unless the package has its own. The
  description is that file's, else the docstring summary: say when to use
  the gist, not only what it is. A project's gist is served /-menu only
  (`disable-model-invocation: true`); one in ~/.repld/gists is served so the
  model loads it on its own in any project. A SKILL.md sets it either way,
  and a gist with no SKILL.md does with a dict literal in its own file:
    __repld_skill__ = {"description": "... Use when ...",
                       "disable-model-invocation": True}
  The keys are the frontmatter's (description, when_to_use,
  disable-model-invocation, user-invocable, argument-hint, arguments), plus
  "body": a string served as the skill's body;
  `user-invocable: false` hides a skill from the menu. `repld bridge
  --user-gists none` (or NAME,NAME) in a project's MCP entry keeps the other
  ~/.repld/gists gists out of that session's skills, instructions and tools;
  the kernel still imports them.
  A list or mapping frontmatter field is dropped, and `name` is always the
  directory's. Other files in the package dir are served beside it (never
  *.py); a dir with a SKILL.md and no __init__.py is a skill with no code.
  exec, browser, peers and gists are repld's own skills: a gist of one of
  those names serves none.
  Needs Claude Code 2.1.331 or later; `claude -p` and the Agent SDK list no
  MCP skills: there a gist is found through the server instructions' gist
  listing (every line when they fit, else the names) and skill://<name>/api.md.
  Live, with no restart or /mcp reconnect: a gist linked mid-session lists its
  _tool_* tools and skill at once, and a SKILL.md edit is served after one
  refused Skill call ("changed since it was listed"): invoke it again.
  Scaffold: repld gist new --skill NAME (a package plus its SKILL.md)

Dependencies:
  __repld_deps__ = ["httpx>=0.27", "beautifulsoup4"]
  Use "." to depend on the gist's own project (editable install when linked elsewhere).
  Use "path:vendor/lib" to prepend a local, non-pip-installable directory to
  sys.path (relative to the project root; absolute paths pass through as-is).
  No install step; modules imported from it auto-reload like gists do. A
  missing directory warns with a git-submodule hint instead of failing later
  with a bare ModuleNotFoundError.
  Kernel scans at boot and prompts to install missing PyPI packages into a
  shared, interpreter-versioned dir (~/.local/share/repld/deps/pyX.Y) -- never
  the project venv, which `uv sync` would prune. It goes on sys.path *after*
  the project's own packages, so a project install always shadows a gist dep.

Testing (outside a kernel):
  notify/defer/every/ask/confirm/choose/form/peers/browser are injected by a
  running kernel: `repld.notify` anywhere else raises NotInKernelError (an
  AttributeError; `from repld import notify` is a plain ImportError, and
  `repld.browser` is the module once anything imports repld.browser). Test the
  pure logic by importing it directly. Test the wiring (a declined gate runs
  nothing, a ring pushes) against the stand-in, which needs repld-tool as a dev
  dependency of the project's venv:
    from repld.testing import installed
    with installed(confirms=[False]) as standin:
        import my_gist                  # import the gist inside the block
        ...  # standin.asked, .notified, .deferred, .tickers record the calls
  Modules first imported inside the block and bound to the stand-in (`import
  repld`, `from repld import notify`) are dropped from sys.modules when it ends.
  Under pytest the `repld_standin` fixture does the same; an installed
  repld-tool registers it as a pytest plugin (with PYTEST_DISABLE_PLUGIN_AUTOLOAD
  set, name it in `pytest_plugins = ["repld.testing"]`). Queue answers by
  setting `standin.confirms`, `.asks_queue`, `.choices`, `.forms` lists. A gate with
  nothing queued declines (confirm returns False, the rest raise GateDeclined)
  unless given default=. peers, peer_caller, browser and the session helpers are not faked.
  `repld gist new NAME` writes tests/test_NAME.py on the fixture when the project
  declares pytest (pytest.ini, [tool.pytest], or a pytest requirement in
  pyproject.toml), and never over an existing file.

Linting:
  repld gist lint [name...]   Check gist(s) for common authoring gaps
  Rules: shape (dict/list-returning public methods need -> {shape} in their
  docstring's summary), deps (non-stdlib imports need __repld_deps__),
  legacy (a __repld_tools__ list, which is silently ignored -- nothing
  else reports one), tool-name (a _tool_* named like a built-in, or with a
  name outside what MCP and Claude Code accept), skill-fields (a
  __repld_skill__ key with no effect, a value that is not a scalar literal,
  or one beside a SKILL.md), docstring (no module docstring summary, so no
  skill and no api.md), skill-name (a gist named exec, browser, peers or
  gists: repld's own skills take the name, so it serves none).
  A handwritten SKILL.md: skill-name (a name: other than the directory's, a
  directory name that is never served, or the gist or directory that takes
  that name first, named), skill-description (none, or no
  "Use when ..."), skill-tools (the tools restated one per line, or a tool
  the gist lacks named).
  Suppress one: # gistlint: ignore=<rule> on the flagged line (not in SKILL.md).

Getting a gist you didn't write:
  repld gist fetch <gist-url> [--global] [--name NAME] [--force]
  Downloads a GitHub gist's .py files into ./gists (or ~/.repld/gists with
  --global) with a `# source:` header. A snapshot, not a link — nothing
  tracks the gist afterwards, and the file is yours to edit. Sibling of
  `new`, not of `add`: `rm` unlinks, so delete a fetched file directly.
  Declared deps are reported but not installed — read the code first; the
  next kernel boot prompts for them wherever there is a terminal.

Sharing a gist through git:
  A gist you share is a git repo with the package at its root (__init__.py,
  an optional SKILL.md), named gist-NAME; clone it, edit it, push it like any repo.
  repld gist add owner/repo   clone into ~/.repld/gists/NAME (also a git URL, a
                              gist.github.com URL with --name; --local: ./gists)
  repld gist pull [NAME]      fast-forward each git-backed gist from its upstream
  repld gist list [--check]   each shows origin, branch and what is dirty, ahead
                              or behind; --check fetches first
  `add` shows the source, head, the deps it would install and lint result and asks before it
  keeps the clone; with no terminal it needs --yes and never prompts. Import it
  only after reading it: it runs in your kernel with full access.
  Authentication is yours, never repld's: it runs git, and if git is refused
  and gh is logged in, gh (an owner/repo with gh logged in goes through gh,
  which picks your protocol). Logged out, it prints `gh auth login` and
  `gh auth setup-git` for you to run. `pull` skips a gist with uncommitted
  changes to tracked files, a detached HEAD, no upstream or a diverged branch, and says why.
  A user-scope gist is shared by every project; a project's own ./gists copy
  shadows it.

Cross-project links:
  repld gist list             local + linked gists in this project, and the names
                              other projects offer (--linkable describes them)
  repld gist add <name>       link a gist registered in another project
  repld gist rm <name>        unlink (--stale drops dead links + registry entries)
  Every import is recorded in a central registry; `add` resolves a name to its
  path, follows same-dir sibling imports, and records absolute paths in a
  committed ./gists/.links manifest — no copy. Read repld://gists/_registry to
  browse every gist seen across projects; a name marked (already here) is
  already resolvable in this project and doesn't need `add`.
  A linked gist's own imports carry over too — one that does `import repld`
  at module level only works inside a kernel, whatever project it's linked
  into. `add` warns when it links a file shaped that way; `repld gist lint`
  won't catch it on its own (`import repld` isn't flagged as a dependency).

Writing gists:
  Prefer async — use httpx.AsyncClient, async def methods, await tab.fetch().
  Async gists yield to the event loop between calls: browser stays responsive,
  multiple tasks can interleave, no "loop blocked" warnings.
  Sync gists work (auto-threaded) but can't interleave with async work.
  Set __repld_usage__ = "sd = await SD.connect()" for a custom listing line.
  A gist that calls another project's kernel is generated, not written:
  `repld gist stub <peer> <gist>` (see the peers topic).
""",
    "gates": """\
await ask(prompt, *, tab=None, default=None, timeout=None) → str
await confirm(prompt, *, tab=None, default=None, timeout=None)  → bool
await choose(prompt, options, *, tab=None, default=None, timeout=None) → str
await form(prompt, fields, *, required=None, timeout=None)      → dict

form() asks several typed fields in one prompt. A field is str, int, float,
bool, a list of strings (a choice) or a dict holding a primitive JSON-schema
property ({"type": "integer", "minimum": 1}); nested values raise ValueError.
minimum, maximum, minLength, maxLength and enum bind every surface; format
only shapes the Claude Code dialog.
Without a dialog it is answered as one JSON object.

Blocks the cell until a human answers. Five surfaces can answer, and
they race — first one wins:
  Claude Code      a dialog on the session that ran the cell, for a gate the
                   cell itself opened. Accept answers. Decline is a no:
                   confirm() returns False, the others raise GateDeclined.
                   Esc answers nothing and the gate stays open for the
                   surfaces below. `claude -p` asks nobody: its call returns
                   text naming the gate and the answer command. A gate
                   opened from defer() has no dialog.
  kernel pane      only if the kernel was started as `repld` in a terminal
  pin pill         pass tab= (requires tab.pin()); confirm/choose only
  repld gate       any kernel, from the project dir — the headless answer
  dashboard        the strip above the tabs (`repld dashboard`)
An auto-spawned kernel (Claude Code's bridge, `repld restart`) has no pane,
so `repld gate` is the usual route outside the dialog; for a gate with no
dialog the awaiting_human push says so and carries the gate id. `repld gate` lists what's pending, `repld gate answer
<id> <value>` resolves it, and `repld log -f` shows gates as they open.
ask() accepts tab= for symmetry, but the pill has no text input.
No gate takes a secret: ask(secret=True) raises, since the answer would pass
through the client. Read a password or token from the environment (./.env).
TimeoutError if no default and timeout expires. Pass timeout= for any gate
that must not park a cell indefinitely. Claude Code does not poll while its
dialog is open (read from 2.1.332; it can change), so the dialog outlives the
timeout and an answer given after it is dropped: the gate has already ended,
raising TimeoutError or returning its default. Tell the human: Esc closes the
dialog for good and keeps the client polling; then answer before the timeout
with `repld gate answer`, the pane, the pill or the dashboard.
A gate with no dialog pushes awaiting_human while blocked.

notify(content, *, session=None, exclude=None, **meta)
  One-shot push. With no session=, broadcasts to all MCP sessions.
  session=<claude_session_id> targets one Claude Code session by the id
  claude_sessions() lists — returns True if written to its inbox, False if
  that session isn't connected. No
  fallback to broadcast and no queue: a miss is dropped. (A task's own
  completion push is different: it is owed to the asking session id for
  an hour and delivered when a connection carrying that id returns.)
  exclude=<claude_session_id> — only meaningful alongside the broadcast
  path (session left None; ignored otherwise) — skips that one session,
  e.g. a self-report whose caller already has the result synchronously.
  True means written to the session's inbox, not read. Claude Code (read
  from 2.1.332; the limits can change) drops a push identical to the
  previous one inside 30 s, metadata included, and everything past 30
  pushes in a burst (one more every 2 s), counted over every push kind a
  kernel sends that session, task_done included. A changing meta value
  (n=3) keeps two equal messages apart; send one summary, not a push per
  item; a completion that never arrived is still in get_task(task_id).

claude_sessions()
  Returns a list of (claude_session_id, project_dir, kind) tuples, one per
  connected MCP session. All three are None for a session with no Claude
  Code identity — a hand-run `repld bridge`, or another MCP client. kind is
  "bg" for a `claude --bg` worker, else None.

current_session_id()
  Returns the claude_session_id of whoever triggered the code currently
  running — the same id claude_sessions() lists and notify()'s session=/
  exclude= take. None with nothing to attribute to: an ambient context
  (repld_init.py, an @every tick, a bare kernel REPL) or a connected
  client with no Claude Code identity.
  The id is read once from CLAUDE_CODE_SESSION_ID at bridge start, and a
  push is written to that session's inbox socket, which outlives /clear.
""",
    "peers": """\
peers.list()                                  -> [{name, cwd, pid, socket_path, started_at, self}]
peers.get(target, *, start=False)             -> Peer    sync; a path, or the basename of one live kernel
peers.get("host:target")                      -> Peer    the same on another machine, over `ssh host`
await peers.close_forwards()                  -> None    cancel the ssh socket forwards of host: peers; run at kernel stop
await peer.call(target, /, *args, **kwargs)   -> JSON value; runs the dotted name in THEIR kernel
await peer.info()                             -> {peer_protocol, kernel, gists, main}
await peer.inspect(target)                    -> {target, kind, signature, async, doc, module, file}
peer.cwd, peer.name, peer.start               the resolved directory, its basename, whether a call may start it
peer.host                                     the ssh destination of a remote peer, else None

Errors, all PeerError (also reachable as peers.PeerCallError, ...):
  PeerNotFound(candidates)  PeerUnavailable   never ran (no/many live kernels; none running)
  PeerRefused(reason)       never ran: unresolved | bad_args | cycle | depth | self
  PeerCallError             ran and raised: remote_type, remote_message,
                            remote_traceback, output, spill_path, task_id
  PeerDisconnected(clean)   unknown whether it ran; never retried

Timeouts and cancellation are the caller's own: asyncio.timeout(), task.cancel();
the target is cancelled on the other side. Bulk data goes by file path (JSON, 8 MiB).
repld.peer_caller() -> dict | None     who called this kernel, inside a peer call.

repld gist stub <peer> <gist>[.fn,...] [--as NAME] [--global] [--start] [--force]
repld gist stub --check [NAME...]      typed async shims; --check reports drift (exit 1)

Resolution, errors, identity, cold peers, remote peers, stubs and the security note:
skill://peers/guide.md.
""",
}


def _reference() -> str:
    """The always-loaded routes to the docs; its topic list derives from `_TOPICS`."""
    return (
        "Docs: where the client lists no skills (`claude -p`), read "
        "skill://<skill>/SKILL.md as a resource; its Files list names the rest. "
        f"In a shell: `repld help <topic>`, topics: {', '.join(sorted(_TOPICS))}."
    )


# The exec part of GUIDE (`skill://exec/guide.md`); its `== Builtins ==`
# recaps _EXEC_MODEL's builtins, keep the two in sync.
GUIDE_EXEC = """\
repld — working guide

repld is a persistent Python kernel exposed over MCP. One asyncio loop, one
__main__ namespace shared between the human (terminal) and the agent (MCP).
The kernel stays alive across cells — state, background tasks, and browser
sessions persist. Everything you assign to a variable stays alive for the
next cell, the next turn, the next hour.

== How to think about exec ==

exec is the primary tool. It runs Python in __main__ and returns the result.
For anything beyond a single action, use exec with Python control flow
instead of chaining individual MCP tool calls — one exec cell can do what
would otherwise take many separate tool calls, and you get variables,
conditionals, loops, and error handling for free.

  # One cell — connect, fetch, filter, report:
  tab = await browser.get("*app.example.com*")
  users = (await tab.fetch("/api/users"))["body"]
  active = [u for u in users if u["status"] == "active"]
  f"{len(active)} active users out of {len(users)}"

State persists across cells. Build up context over a conversation:

  # Cell 1: connect and explore
  tab = await browser.get("*salesforce*")
  reqs = tab.network(url="*/api/*")

  # Cell 2: use what you found (tab and reqs are still alive)
  accounts = (await tab.fetch(reqs[0].url))["body"]

  # Cell 3: process the data
  big = [a for a in accounts if a["revenue"] > 1_000_000]

The kernel is a workspace, not a calculator. Treat it like a persistent
REPL session — import libraries, build up objects, iterate.

=== Timing and deferred tasks ===

If code finishes within timeout (default 2s), result is returned inline.
Otherwise the call becomes an MCP task: it returns, the client polls it,
and you are given the result when the cell ends (`claude -p` has no tasks,
so its call is held open until then). No push is sent for it. Output
spills to a file; the response shows a head+tail preview with a path to the
full output. Use Read/Grep on that path for the full result.

For intentionally long work, use defer():

  defer(download_all_invoices(), label="invoice sync")

Fanning out with asyncio.gather()/create_task() inside defer() needs one
more step: those reach for a running loop when *built*, not just when
awaited, and a sync cell (no top-level await) runs in a worker thread with
no loop of its own. Pass defer() a zero-arg callable instead of a
pre-built awaitable, so the gather() call happens on the kernel's loop:

  defer(lambda: asyncio.gather(one("a"), one("b"), return_exceptions=True))

This returns the task_id immediately. A message ending
`[repld push kind="task_done" ...]` arrives when the coroutine completes (or fails).

=== Dispatching a subprocess ===

Shelling out to an external process — a build tool, ffmpeg, claude -p —
needs the right async primitive, or it blocks the loop the same way a
sync urllib call would. Two tools for two different problems:

  asyncio.create_subprocess_exec   another process, its own binary
  asyncio.to_thread(sync_fn, ...)  a blocking library call, not a process

create_subprocess_exec is genuinely non-blocking on its own — no thread
needed, other tickers and cells keep running while it's in flight:

  proc = await asyncio.create_subprocess_exec(
      "claude", "-p", prompt, "--mcp-config", cfg_path, "--strict-mcp-config",
      stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
  )
  out, err = await proc.communicate()

What a dispatched claude -p should be granted (and why --strict-mcp-config is
always passed): skill://gists/playbook.md, "Dispatched reasoning".

Pass start_new_session=True for a child you may later signal as a group: the
kernel refuses os.kill / os.killpg aimed at its own process group
(OwnGroupSignal), which a child started without it shares.

From a ticker or another background task (not a top-level exec cell),
wrap the dispatch in defer() explicitly — there's no cell to fall back to
exec's own inline-or-deferred timeout, so nothing surfaces completion
without it.

=== Top-level await ===

Top-level await is supported. No need to wrap in async def:

  data = await tab.fetch("/api/data")
  import asyncio
  result = await asyncio.gather(fetch_a(), fetch_b())

_ / _N history works — _ is the last expression, _1, _2, etc. for earlier.

== Project context ==

When repld runs in a project directory, exec has access to everything in
the project environment — your app modules, ORM models, config, database
sessions, API clients.

A globally-installed repld (uv tool install repld-tool, the recommended
setup) still sees them: entry points that run a kernel re-exec under
./.venv's interpreter first, so the kernel is bound to the project's Python
rather than to repld's own. Nothing needs to be added to the project's
dependencies. The one hard requirement is that ./.venv be on Python 3.14 or
newer: a venv below that floor is not bound (the kernel says so on stderr and
runs without the project's packages; recreate it with `uv venv --python 3.14
&& uv sync`). A ./.venv that appears after the kernel booted is adopted in
place only when its minor version matches the running interpreter; a
cross-version one is refused outright rather than spliced in half, and
imports from it fail with an error naming `repld restart`.

  # FastAPI project — query the DB directly
  from myapp.db import async_session_maker
  from myapp.models import User
  from sqlalchemy import select
  async with async_session_maker() as s:
      users = (await s.execute(select(User).where(User.active == True))).scalars().all()

  # Django project — set up Django first, then query
  import django; django.setup()
  from myapp.models import Invoice
  from datetime import date
  overdue = list(Invoice.objects.filter(due_date__lt=date.today(), paid=False))

  # Direct SQL — stdlib, always available
  import sqlite3
  conn = sqlite3.connect("data/app.db")
  conn.execute("SELECT count(*) FROM events").fetchone()

No API layer, no HTTP, no serialization — you're in the process. Faster
than any external tool for ad-hoc queries, data inspection, and debugging.

=== Secrets and .env ===

Read secrets from os.environ, never hardcode them. The kernel loads ./.env
(the project directory, same place as gists/) at boot, and never overrides a
variable that is already set.

Boot is the *only* time it is read, unlike gists/, which reload on mtime. A
value written to .env afterwards stays invisible until something asks:

  from repld import load_dotenv
  load_dotenv()

And because existing vars win, a name captured while it was empty stays empty.
Clear it first when correcting one:

  import os
  os.environ.pop("API_TOKEN", None)
  load_dotenv()

== Live introspection with repld_init.py ==

A repld_init.py in the project root runs at kernel startup, then the kernel
stays alive. If it starts a server, worker, or any long-running process,
that process lives inside __main__ — and exec can reach into it at any time
without restarting.

It is a file rather than a flag because the kernel that matters is usually
one nobody started by hand: the bridge spawns it when Claude Code first
calls a repld tool, and `repld restart` respawns it. Every one of those runs
repld_init.py, so the namespace is populated no matter who booted it.

It runs *after* the socket binds, so a slow bootstrap (a tunnel, a server
waiting on a port) doesn't stall the connection. Watch for the init_loaded
channel message before assuming __main__ is furnished; a bootstrap that
raises pushes init_error and leaves the kernel up so you can fix it.

This is a dev-time decision, not a production architecture. Your service
doesn't depend on repld — it just runs inside it during development so
you can inspect it live.

  # repld_init.py — boot your service inside the kernel
  from myapp.server import create_app

  app = create_app()
  runner = defer(app.start(), "server")   # create_task raises here: no loop
  print(f"server running, app and runner in __main__")

Now from exec (agent or human):

  # Inspect live server state — no restart, no debugger
  app.active_connections
  app.config["feature_flags"]
  list(app.sessions.keys())

  # Debug a specific session
  s = app.sessions["abc123"]
  s.state, s.last_activity, s.pending_messages

  # Poke at internals — test a handler directly
  result = await app.handle_request({"type": "test", "data": "hello"})

  # Patch something at runtime
  app.config["rate_limit"] = 100

This pattern works for any long-running Python process: HTTP servers
(FastAPI, aiohttp, Flask), queue workers, WebSocket servers, CLI daemons.
The service doesn't know it's inside repld — it just sees a normal asyncio
loop and a normal __main__ namespace. repld adds the ability to exec into
it mid-flight.

The human can also introspect from a terminal:

  repld exec 'list(app.sessions.keys())'    # one-shot query
  repld exec                                 # interactive REPL

Both the agent and the human see the same live objects.

== Builtins ==

Injected into __main__:

  notify(content, *, session=None, exclude=None, **meta)
                               push a message to sessions. With no session=,
                               broadcasts to every connected MCP session.
                               session=<claude_session_id> targets one by the
                               id claude_sessions() lists — returns False if
                               it's not connected (no fallback to broadcast),
                               True if written to its inbox (the client may
                               still drop a repeat or a burst: `repld help
                               gates`), None on a plain broadcast.
                               exclude=<claude_session_id> — only with session
                               left None — skips that one session from the
                               broadcast.
  claude_sessions()            list connected (session_id, project_dir, kind)
                               tuples; all None for a session with no Claude
                               Code identity (hand-run bridge, other client).
                               kind is "bg" for a `claude --bg` worker.
  current_session_id()         claude_session_id of whoever triggered the
                               code currently running, or None if there's
                               nothing to attribute to.
  peers                        find and call other projects' kernels:
                               await peers.get("voice-api").call("gist.fn", ...)
                               runs it in THEIR kernel, returns JSON. Read
                               skill://peers/guide.md before using it.
  peer_caller()                inside a call another kernel made to this one:
                               who asked (kernel, Claude session, call chain);
                               None otherwise.
  defer(coro, label=)          fire-and-forget; task_done push on completion
  every(seconds, delay=0)(fn)  periodic ticker; fn.cancel() stops it.
                               delay= defers the first tick — a watchdog
                               registered as a resource comes up would
                               otherwise check it at its most fragile
  no_display(value)            return value from a cell without auto-display
                                re-printing it (still binds _/_N)
  ask(prompt) / confirm(prompt) / choose(prompt, options) / form(prompt, fields)
                               block the cell on human input. Answered from
                               a Claude Code dialog (for a gate the cell
                               itself opened),
                               the kernel's pane, from a pinned tab's pill
                               (confirm/choose, via tab=), or with
                               `repld gate answer <id> <value>` — the last
                               is the only one a headless kernel has, and
                               headless is the usual case. Pass timeout=
                               for a gate that must not park a cell forever;
                               Claude Code's dialog outlives it, and an answer
                               given there late is dropped (`repld help gates`).
                               Declining the dialog is a no: confirm() returns
                               False, the rest raise GateDeclined; Esc answers
                               nothing.

== Background automation ==

The kernel persists. One-shot work can become continuous:

  @every(30)
  async def check():
      data = await app.poll()
      if data["changed"]:
          notify(f"Change detected: {data}")

  # Or fire-and-forget:
  defer(some_long_coroutine(), label="nightly sync")

  # List active tickers:
  every.list()

  # Stop a ticker:
  check.cancel()

A ticker's registry is in-memory only — `repld restart` starts clean. To
survive that, register it from repld_init.py, which runs at every boot
regardless of how the kernel started (see "Live introspection with
repld_init.py" above).

Combine with project context for dev workflows:

  # Monitor your app's error rate (project-local repld)
  from datetime import datetime, timedelta
  from sqlalchemy import select, func
  from myapp.db import async_session_maker
  from myapp.models import ErrorLog

  @every(60)
  async def error_monitor():
      cutoff = datetime.utcnow() - timedelta(minutes=5)
      async with async_session_maker() as s:
          count = (await s.execute(
              select(func.count()).where(ErrorLog.created > cutoff)
          )).scalar()
          if count > 10:
              notify(f"{count} errors in last 5 min", kind="alert")

  # Watch a web app for price changes. tab= resolves browser.get(pattern)
  # fresh on every tick and hands price_watch a live Tab, so a reload or
  # crash between ticks just means the next tick re-resolves it.
  price_history = {}

  @every(300, tab="*competitor.com*")
  async def price_watch(tab):
      products = (await tab.fetch("/api/products"))["body"]
      for p in products:
          prev = price_history.get(p["id"])
          if prev is not None and p["price"] != prev:
              notify(f"{p['name']}: {prev} → {p['price']}", kind="price_change")
          price_history[p["id"]] = p["price"]

== Browser ==

browser is lazy-injected into __main__. Connects to Chrome on first use
(requires --remote-debugging-port=9222).

  tab = await browser.get("*example.com*")   # find by URL glob
  await browser.watch("*example.com*")       # watch pattern, auto-attach
  tab = await browser.open("https://...")     # open new tab

  tab.fetch(url, method=, body=, headers=)   # in-page fetch (inherits session)
  tab.network(url=, method=, status=)        # query captured requests (DuckDB)
  tab.tree()                                 # accessibility tree
  tab.click(selector)                        # click (auto-waits, mouse event)
  tab.type_text(selector, text)              # clear + type (auto-waits)
  tab.js(code)                               # evaluate JavaScript

Use exec with the browser object for multi-step operations (fetch, filter,
iterate). Use browser MCP tools for quick one-off inspections.

Read skill://browser/methods.md for every method in one line each,
skill://browser/guide.md for behavior and workflow patterns (API discovery,
building clients, multi-tab gists), and skill://browser/internals.md for
the settle loop, body capture, session recovery and the DuckDB event store.

"""

# The gist part of GUIDE: `skill://gists/conventions.md`.
GUIDE_GISTS = """\
== Gists ==

See skill://gists/reference.md (`repld help gists`) for the full API reference (paths,
tool registration, packages, skills, dependencies, cross-project links).

Gists wrap anything into a callable API — web apps via the browser, databases,
graph stores, embedding indexes, internal services.

Module docstring summary -> auto-shown in MCP instructions.
__repld_usage__ = "app = await App.connect()" → custom listing line.
Type hints + one-line docstrings on public methods → auto-introspected.
Document return shapes in the docstring's SUMMARY with -> {key, key, ...}
(only the summary is surfaced: the first line, continued to the end of
that sentence, so a wrapped summary counts) so the agent knows the dict structure
without trial and error:
  async def search(self, query: str) -> list[dict]:
      \"""Search things. -> [{id, name, status, created_at, ...}]\"""

A gist that outgrows one file becomes a package, ./gists/NAME/__init__.py
with submodules, and keeps one surface: what __init__.py defines plus what
it re-exports from its submodules.
A gist outside ./gists and ~/.repld/gists is linked in with `repld gist add NAME`.
Every public gist is also a /repld:NAME skill. A handwritten SKILL.md beside
__init__.py gives it a description and a body: say when to use the gist, and
the workflow its API alone doesn't show. Layout, reload and frontmatter rules:
repld help gists.

Introspection is AST-based on the gist's source (a package's __init__.py plus
the submodules it re-exports from): inherited methods and an
inherited __init__ are INVISIBLE in its api.md. When subclassing a
library class, define an explicit __init__ and thin documented wrappers for
the methods agents should discover; list the rest in the class docstring.

=== Writing a browser-connected gist ===

Template:

  \"""AppName — what it does.\"""

  __repld_deps__ = ["httpx>=0.27"]  # PyPI packages, auto-installed at boot
  # __repld_deps__ = ["."]          # depend on the project itself (editable install)
  # __repld_deps__ = ["path:vendor/lib"]  # local dir added to sys.path, not pip-installed
  __repld_usage__ = "app = await AppName.connect()"


  class AppName:
      \"""AppName — feature X, feature Y.\"""

      def __init__(self, tab) -> None:
          self._tab = tab

      @classmethod
      async def connect(cls) -> "AppName":
          \"""Find or open the app and return a ready instance.\"""
          import repld

          tab = await repld.browser.acquire(
              "*app.example.com*", open="https://app.example.com", ready="role=main"
          )
          await tab.pin("AppName — repld integration")
          return cls(tab)

      async def list_things(self) -> list[dict]:
          \"""List all things. -> [{id, name, status, created_at}]\"""
          return (await self._tab.fetch("/api/things"))["body"]

      async def create_thing(self, name: str) -> dict:
          \"""Create a thing (gated).\"""
          ok = await self._tab.confirm(f"Create \\"{name}\\"?")
          if not ok:
              raise RuntimeError("Cancelled")
          return (await self._tab.fetch(
              "/api/things", method="POST", body={"name": name}
          ))["body"]

=== Conventions ===

Import kernel builtins via `import repld` at module top level. Access as
repld.browser, repld.notify, repld.defer, repld.every, repld.no_display,
repld.claude_sessions. Module-level import
is auto-reload safe (attribute lookup on each call, not a frozen reference).
Exception: if this gist might be linked into another project (repld gist add)
and doesn't otherwise need a kernel to run, keep `import repld` local to the
one function that needs it instead — a module-level import makes the whole
file fail outside a kernel, even for a caller who only wanted the rest of it.
`repld gist add` warns when it links a file shaped that way.

Files written for a reader outside the kernel go under
repld.socket_path().parent — the directory of the socket_path that
`repld status --json` reports, so a reader that found the kernel that way finds
the file. Not repld.paths.project_dir(): an --ephemeral or --socket kernel
lives elsewhere.

Async by default. All methods async def, use await tab.fetch(). Async gists
yield to the event loop — browser stays responsive, multiple gists can
interleave, no "loop blocked" warnings.

connect() classmethod. Finds or opens the app, returns a ready instance.
Pattern: browser.acquire(pattern, open=url, ready=selector) — ready= only
applies on the fresh open, so re-attaching an already-open tab stays cheap.
Check tab.ready_confirmed when the gist depends on real content being
loaded — False means it fell back to readyState alone; log rather than
proceed silently against a possibly-empty page.

tab.pin(reason) in connect(). Injects a floating pill UI + beforeunload
guard. Prevents accidental tab close. The pill also serves as a gate
surface for confirm/choose prompts. Pass guard_unload=False for a tab
driven against a live-reloading dev server — the guard fires on any
unload, same-origin included, so it otherwise blocks the framework's own
HMR reload behind a native confirm dialog nothing can dismiss.

Gate write operations. Anything that mutates state should call
tab.confirm(prompt) or tab.choose(prompt, options) first. The gate appears
on every surface at once (the Claude Code dialog, the pill, the pane, the
dashboard, `repld gate`) — first resolution wins.

That's repld's own gate — separate from a native confirm()/prompt() the
target app itself pops (e.g. clicking its own "Delete" button). Those are
auto-rejected by default and the triggering call raises naming the dialog;
call `await self._tab.dismiss_dialog(accept=True)` right before the action
that opens one to let it through instead.

For apps that don't need browser auth (public APIs), use httpx (declare it
in __repld_deps__) or stdlib urllib. No browser tab needed. For apps that
do — once connect() has a tab, tab.http_client() hands back a plain
httpx.AsyncClient carrying its cookies, for concurrent calls with no
further browser round trips.

Normalize responses. Parse provider payloads into flat dicts with stable
keys (_parse_* module helpers) instead of returning raw API JSON — terse
output, stable downstream code, and a shape that fits in a docstring.

Module-level state resets on reload. Globals (clients, caches) re-initialize
when the gist auto-reloads; stale connections are not closed. Keep such
state disposable — lazy-init clients, caches that can rebuild. State that
must outlive an edit (an open connection, a login) lives in __main__:
  STATE = __main__.__dict__.setdefault("_<gist>_state", {})
and anything that must outlive a kernel restart is set up in repld_init.py.

Lint before calling it done. `repld gist lint [name...]` checks: public
methods returning dict/list document the shape in the docstring's summary
(`-> {key, ...}`; the summary is the first line continued to the end of
that sentence, the part tool listings and instructions show); every non-stdlib
import is covered by `__repld_deps__`; no lingering `__repld_tools__` (an
ignored tool-registration list); a handwritten `SKILL.md` carries no
`name:` of its own, a description saying "Use when ...", and no restated
tool list or tool the gist lacks. Suppress a specific finding with
`# gistlint: ignore=<rule>` on the flagged line (or the line above).

=== Writing portable gists ===

When a gist might graduate to production (FastMCP, FastAPI), keep two layers:
core logic as pure async functions at the top of the file, with no
`import repld`, and the repld wiring (typed _tool_* functions) at the bottom.

Read skill://gists/production.md for the pattern in full (the fetch= callable for
browser-auth APIs included), wiring examples and scaffolding steps.
"""


# ---------------------------------------------------------------------------
# Built-in subject skills (/repld:<name>, served by skills.build_skills)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BuiltinSkill:
    """One of repld's own skills: its frontmatter description, its body, and its files by relative path."""

    name: str
    description: str
    body: str
    files: dict[str, str]


_EXEC_SKILL_BODY = """\
# repld: exec

The kernel is one Python process with one asyncio loop and one `__main__`,
shared by you, the human and every other session on this project. What a
cell binds is there for the next cell, the next turn, the next hour.

## Rules

- One exec cell beats a chain of tool calls: variables, loops and error
  handling come for free.
- A cell answers inline within `timeout` (default 2 s); past that it is a
  task and its result reaches you when the cell ends. Leave `timeout` out.
  Never wait with `sleep` (Bash or a cell) or a raised `timeout`: start the
  work, end your turn, and the result or a push wakes you.
- Long or repeating work goes to `defer(coro, label=)`, which pushes
  `task_done` when it ends, or `@every(seconds)` (`fn.cancel()` stops it). A
  session that has ended (`claude -p`) sees no push: poll `get_task` before
  finishing if you need the value.
- Never block the loop. Every cell, ticker and deferred task shares it, so
  sync I/O (`requests`, `time.sleep`, `subprocess.run`) in an async cell
  stalls the kernel: use `asyncio.to_thread` or
  `asyncio.create_subprocess_exec`. Past 5 s the kernel pushes
  `loop_blocked` naming the holder; past 30 s it cancels that holder.
- Output is a head+tail preview; the full text is at the
  `[full output: /path]` it names, for Read/Grep.
- `ask()`/`confirm()`/`choose()`/`form()` put a human in the cell. A gate the
  cell opens is shown to the human as a dialog on your call; one from
  `defer()` or `repld_init.py` pushes `awaiting_human` with the
  `repld gate answer` command instead. Pass `timeout=` for a gate that must
  not park a cell forever.

## Common mistakes

- `asyncio.gather(...)` built in a sync cell for `defer()`: there is no loop
  in that thread. Pass `defer(lambda: asyncio.gather(...))`.
- A child process signalled later as a group, started without
  `start_new_session=True`: the kernel refuses (`OwnGroupSignal`).
- Expecting a `.env` edit to show: it is read once, at boot
  (`from repld import load_dotenv`).
- A ticker registered in a cell is gone after `repld restart`; register it
  from `repld_init.py`.

## Files

- skill://exec/reference.md: exec, defer, every, get_task, cancel and every
  push kind, one line each. Open it to identify a push or check a signature.
- skill://exec/gates.md: ask, confirm, choose, form, notify, and the surfaces
  that answer a gate. Open it before putting a human in a cell.
- skill://exec/guide.md: the working guide: project context, `repld_init.py`,
  subprocesses, `.env`, every builtin in full, background automation.
"""

_BROWSER_SKILL_BODY = """\
# repld: browser

Needs the browser extra: a kernel started with `repld browser`, or
`uv tool install 'repld-tool[browser,http]'`. Without it `browser` is not
in `__main__` and no browser_* tool is listed. Chrome 140+ with a
remote-debugging port.

## Rules

- Attach before you open: `await browser.get("*app.example.com*")` finds the
  human's logged-in tab, `browser.open(url)` opens a new one, and
  `browser.acquire(pattern, open=url)` does whichever is needed.
- Multi-step work is one exec cell on the `browser` object; the browser_*
  tools are for one-off looks.
- Read before you act: `browser_tree` is an aria snapshot with `[ref=eN]`
  handles, usable as `aria-ref=eN` selectors until navigation, reattach or
  the element's removal; a later snapshot gives a renamed element a new ref.
- Selectors resolve strictly: several matches with no single visible winner
  is an error listing the candidates, never a guess. Narrow the selector.
- Every mutation settles, then returns a receipt (what was actually hit), a
  `changes:` diff, the tree's node count (`browser_tree` has the tree), the
  network delta and the console's errors and failed asserts (other levels
  are one count line; `browser_console` has the newest 200). Read the receipt
  before the next action.
- For data, the page's own API beats the DOM: `tab.network(url="*api*")`
  finds the calls, and `tab.fetch(path)` repeats one with the tab's session.
- A tab you attach to is `shared`: a human may be on it, and a native dialog
  or file picker outside your own action is theirs. `browser_take` makes it
  yours, `browser_release` gives it back; an `open()` tab is `agent`.
- A `confirm()`/`prompt()` your action opens is dismissed and the call
  errors. To accept one, pre-arm `browser_dismiss_dialog(target,
  accept=true)` and repeat the action.
- A captcha is reported, never solved: hand it to the human.
- `tab.pin(reason)` guards a tab you will drive for a while, and
  `tab.confirm()`/`tab.choose()` put a gate on its pill.
- An interaction you repeat becomes a gist: /repld:gists.

## Files

- skill://browser/methods.md: every Browser and Tab method, one line each.
  The cheap first read.
- skill://browser/guide.md: behavior and workflows: getting tabs, tab modes,
  dialogs, file choosers, selectors, API discovery, multi-tab gists. Read it
  before driving a page.
- skill://browser/internals.md: body capture, the settle loop, session
  recovery, reconnect, the event store. Read it when a call misbehaves.
"""

_PEERS_SKILL_BODY = """\
# repld: peers

Another project's kernel is a service: its own venv, its own deps, its warm
state. `peers` calls into it as an awaitable, so this kernel installs
nothing the other already has.

    peer = peers.get("voice-api")         # a live kernel's dir name, or a path
    text = await peer.call("voice.transcribe", "/tmp/a.wav", lang="en")

## Rules

- The target is any dotted name in THAT kernel: a `__main__` name, else an
  import (gists reload as in a cell). Reach is exactly exec's there.
- JSON both ways, 8 MiB at most. Bulk data goes by file path: both kernels
  run as the same user on the same machine.
- Read the error before retrying: `PeerNotFound`, `PeerUnavailable` and
  `PeerRefused` never ran, so a retry is safe; `PeerCallError` ran and
  raised; `PeerDisconnected` is unknown, and nothing retries it for you.
- There is no `timeout=`: wrap the await in `asyncio.timeout(...)`.
  Cancelling the await hangs up, and the callee cancels its task.
- A cold peer errors unless `peers.get(path, start=True)`, which starts its
  kernel in its own project with a clean environment.
- `"host:target"` is a kernel on another machine, over `ssh`: no port and no
  auth of repld's own.
- A gist calling another project's gist is generated, not written:
  `repld gist stub <peer> <gist>` writes typed shims, and
  `repld gist stub --check` reports drift.
- Inside a call made to this kernel, `repld.peer_caller()` says who asked;
  a call back to the caller on its own chain is refused as a cycle.

## Files

- skill://peers/reference.md: the API and its errors, one line each.
- skill://peers/guide.md: resolution, values, errors, cancellation,
  identity, cold and remote peers, stubs and the security note. Read it
  before the first call.
"""

_GISTS_SKILL_BODY = """\
# repld: gists

A gist is a Python file (`gists/NAME.py`) or package (`gists/NAME/__init__.py`)
in `./gists` or `~/.repld/gists`, imported by name and reloaded when edited.
It turns a pattern you repeated in exec into an API, an MCP tool and a skill.

## Rules

- The module docstring's summary (first line, continued to the sentence's
  end) says what the gist is, in 70 characters: it is the instructions
  line and the skill description when none is set.
- Public methods returning a dict or list name the shape in the summary:
  `-> {id, name, ...}`. The API is read from the source (AST), so an
  inherited method is invisible: wrap it.
- A typed `async def _tool_NAME(...)` becomes an MCP tool, schema from the
  hints; `Annotated[T, "..."]` describes a parameter.
- Non-stdlib imports go in `__repld_deps__ = ["httpx>=0.27"]`, installed at
  boot into a shared dir, never the project venv. In a uv project,
  `uv add` is the other route.
- Network and browser work is `async def`. Module-level state resets on
  reload: keep what must survive an edit in `__main__`, and what must
  survive a restart in `repld_init.py` (run at every boot; a failure pushes
  `init_error`, and the kernel stays up).
- `import repld` and use `repld.browser`, `repld.notify`, `repld.defer`;
  keep it inside the one function that needs it if the gist may be linked
  into a project that runs it outside a kernel.
- A public gist with a docstring summary or a skill description is also a
  skill, `/repld:NAME`: a description ending "Use when ..." (SKILL.md or
  `__repld_skill__`) and a body with the judgment the schemas cannot carry.
  Its API is that skill's file `api.md`.
- `repld gist lint NAME` before calling it done.

## Common mistakes

- A gist named exec, browser, peers or gists: those are repld's own skills,
  so it serves none.
- A cell holding `from foo import bar` keeps the old `bar` after an edit:
  import again.
- Copying another project's gist: `repld gist add NAME` links it instead.

## Files

- skill://gists/reference.md: paths, reload, tool registration, packages,
  skills, dependencies, testing, lint, fetch and links. Open it before
  writing or editing a gist.
- skill://gists/conventions.md: conventions and the browser-connected gist
  template.
- skill://gists/playbook.md: from a prototype to a gist to a trigger: when to
  extract, dispatched reasoning, autonomy.
- skill://gists/production.md: moving a gist to FastMCP or FastAPI with the
  two-layer pattern.
"""

BUILTIN_SKILLS: tuple[BuiltinSkill, ...] = (
    BuiltinSkill(
        "exec",
        "How repld's kernel runs code: exec, background tasks (defer, every),"
        " pushes, human gates, output, the shared loop. Use when a cell must"
        " outlast its call, run periodically, wait on a human, or when a push"
        " or a blocked loop needs explaining.",
        _EXEC_SKILL_BODY,
        {
            "reference.md": _TOPICS["exec"],
            "gates.md": _TOPICS["gates"],
            "guide.md": GUIDE_EXEC,
        },
    ),
    BuiltinSkill(
        "browser",
        "Driving the user's Chrome through repld: getting tabs, selectors,"
        " receipts, tab modes, dialogs, captured traffic. Use when reading or"
        " acting on a web page, or reverse-engineering a site's API.",
        _BROWSER_SKILL_BODY,
        {
            "methods.md": _TOPICS["browser"],
            "guide.md": BROWSER_GUIDE,
            "internals.md": BROWSER_INTERNALS,
        },
    ),
    BuiltinSkill(
        "peers",
        "Calling another project's repld kernel as an awaitable service, on"
        " this machine or over ssh. Use when work needs another project's"
        " venv, gists or warm state, or when generating gist stubs.",
        _PEERS_SKILL_BODY,
        {"reference.md": _TOPICS["peers"], "guide.md": PEERS_GUIDE},
    ),
    BuiltinSkill(
        "gists",
        "Writing repld gists: layout, reload, _tool_* MCP tools,"
        " dependencies, packages, skills, lint, links, and taking one to"
        " production. Use when writing or changing a gist, turning a repeated"
        " cell into one, or when repld_init.py fails.",
        _GISTS_SKILL_BODY,
        {
            "reference.md": _TOPICS["gists"],
            "conventions.md": GUIDE_GISTS,
            "playbook.md": PLAYBOOK,
            "production.md": PRODUCTION,
        },
    ),
)


# ---------------------------------------------------------------------------
# CLI helpers (repld help)
# ---------------------------------------------------------------------------


def _suggestion(cwd: Path) -> str:
    """What to do next here, from what can actually be observed.

    Registration is deliberately not probed: `claude mcp add` records at local
    scope in the client's own config, not in a project file, and reaching into
    client internals to guess would be worse than saying nothing. A live kernel
    is observable, and it implies registration anyway.
    """
    from . import paths

    lock_path = paths.lock_path(cwd)
    if lock_path.exists() and isinstance(read_lock(lock_path), dict):
        return (
            "Kernel running for this project. Open Claude Code: `claude`\n"
            "  repld log -f    # watch what it's doing\n"
            "  repld status    # pid, uptime, dashboard\n"
        )
    # A stale lockfile is no longer something to clean up by hand: the flock
    # mutex settles ownership, and the next bridge overwrites it on spawn.
    # Both commands are equivalent as far as the project bootstrap goes —
    # repld_init.py runs either way, which is the point of it being a file
    # rather than an argument.
    return (
        "No kernel running. Either is fine:\n"
        "  claude   # the bridge starts a headless kernel for you\n"
        "  repld    # start one yourself, with the live display\n"
        "\n"
        "If `claude` doesn't see repld here, it isn't registered yet:\n"
        "  claude mcp add repld -- repld bridge\n"
    )


def _usage() -> str:
    """Usage for the argv checks, listing the topics that actually exist."""
    return (
        "repld help — agent/human docs\n"
        "\n"
        "  repld help [TOPIC]\n"
        "\n"
        f"  TOPIC   one of: {', '.join(sorted(_TOPICS))}\n"
        "\n"
        "  With no TOPIC, prints the overview.\n"
    )


def run_help(argv: list[str]) -> int:
    """Print the overview or one topic for `repld help`; the exit code."""
    # Via cli_args like every other subcommand, rather than the `argv[0] in
    # (-h, --help)` this open-coded: that only ever looked at the first
    # argument, so `repld help gists --help` printed the gists topic instead of
    # usage — the exact case `wants_help`'s scan-every-argument rule exists for.
    if cli_args.wants_help(argv):
        print(OVERVIEW)
        return 0
    if not argv:
        print(OVERVIEW)
        print(_suggestion(Path.cwd()))
        return 0
    # No flags: `repld help` takes a topic and nothing else, so `--socket` (or
    # anything else borrowed from a sibling command) is refused rather than
    # silently ignored on the way to printing a topic.
    bad = cli_args.check_args("repld help", argv, _usage(), positionals=1)
    if bad is not None:
        return bad
    topic = argv[0]
    if topic not in _TOPICS:
        print(f"Unknown topic: {topic}")
        print(f"Topics: {', '.join(sorted(_TOPICS))}")
        return 2
    print(_TOPICS[topic])
    return 0
