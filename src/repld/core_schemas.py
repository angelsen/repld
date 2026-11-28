"""Protocol-surface data shared by the kernel and the bridge.

Pure data, no imports beyond stdlib. `protocol.py` (kernel-side) composes
these into its full `tools/list` / `resources/list` responses; `bridge.py`
uses the same dicts as its fallback when no kernel has ever run in this
project and no `kernel.cache` exists yet to answer from. Keeping one copy
here is what lets both sides agree on the schema without the bridge
importing `protocol.py` and pulling in the kernel's dependency chain.

`DOC_RESOURCES` entries carry a `_help_attr` (a `help.py` constant) or a
`_help_topic` (a `help._TOPICS` key) alongside the wire fields: both sides
serve the same docs out of `help.py`, so riding the source on the entry keeps
adding a doc to one edit instead of three across three modules. It is stripped
before the dict goes on the wire (`wire()`).
"""

# -- Protocol version --------------------------------------------------------

# The MCP revisions repld speaks. Here rather than in `protocol.py` because
# three parties answer `initialize` and only one can import it: the kernel
# (`protocol._initialize`), the bridge when no kernel has ever run in this
# project (`bridge._try_bridge_intercept`), and `repld exec`, which handshakes
# over the socket itself. Importing `protocol.py` from the other two would drag
# in browser_dispatch/help/kernel_context/tasks for one string, so the
# alternative is a hand-synced copy in each, a drift no test can see since
# every side would still be internally consistent.
#
# 2025-06-18 is the ceiling on purpose: 2025-11-25 adds nothing repld negotiates
# (icons, experimental tasks), and 2026-07-28 removes the
# `initialize` handshake outright. Adopting it is a bridge rearchitecture,
# not a version bump. Everything repld uses from 2025-06-18 (tool annotations,
# structuredContent/outputSchema, resource templates) is additive, which is
# what makes serving the older revisions from the same code correct.
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")


def negotiate_version(requested: object) -> str:
    """Echo `requested` when we support it, else answer our latest.

    The spec's negotiation rule (lifecycle.mdx): never echo an unknown string
    back, that would promise a revision nobody implements.
    """
    return requested if requested in SUPPORTED_VERSIONS else PROTOCOL_VERSION


# The one revision `front.py` speaks: no `initialize`, nothing negotiated. A
# request naming any other is refused, with no fallback to the handshake above.
VERSION = "2026-07-28"
# Prefix of the spec's own `_meta` keys (`protocolVersion`, `clientCapabilities`,
# `serverInfo`, `subscriptionId`).
META = "io.modelcontextprotocol/"
TASKS_EXTENSION = META + "tasks"


# -- Bridge identity keys ----------------------------------------------------

# Bridge-identity fields the bridge rides on its `initialize` forward (see
# bridge._stamp_identity) so the kernel can register the session for
# notify(session=)/claude_sessions(). Internal wire only, never advertised
# to the MCP client; `_`-prefixed to signal that alongside the spec's own
# params.
BRIDGE_SESSION_ID_KEY = "_claude_session_id"
BRIDGE_PROJECT_DIR_KEY = "_claude_project_dir"
# "bg" when the bridge's own CLAUDE_JOB_DIR env var is set (a `claude --bg`
# worker), else absent. CLAUDE_CODE_SESSION_KIND/CLAUDE_BG_* never reach a
# spawned MCP server's environment (confirmed live), so CLAUDE_JOB_DIR is the
# only usable signal for this.
BRIDGE_SESSION_KIND_KEY = "_claude_session_kind"
# The bridge's CLAUDE_CODE_MESSAGING_SOCKET: the session's own inbox socket. A
# `--bg` worker drops channel pushes but accepts a line there, so the kernel
# delivers `bg` sessions' pushes through it (`ipc.Session._write_inbox`).
BRIDGE_INBOX_SOCKET_KEY = "_claude_inbox_socket"
# The bridge's SUPERVISE_SEAT_PID, sent only when that pid is the bridge's
# parent (or its parent before `bind.rebind_exec`): the `claude` a supervise
# host forked. For a kernel that reads no `claude` in the process tree, the
# claude above this connection, claimed.
BRIDGE_SEAT_PID_KEY = "_claude_seat_pid"
# True when the bridge's own REPLD_CODE_MODE is "1": whoever launched it
# promises a client whose scripts consume `exec` results (Claude Code's Code
# Mode). Nothing the client sends at `initialize` tells the two apart.
BRIDGE_CODE_MODE_KEY = "_repld_code_mode"
CHANNEL_METHOD = "notifications/claude/channel"
# Kernel to bridge only, consumed by the bridge and never relayed to the
# client: `ipc.rebind_claude_session` telling it the id to stamp from now on.
BRIDGE_REBIND_METHOD = "notifications/repld/session_rebound"
# Kernel to bridge only: the last frame of a clean shutdown. A socket EOF with
# no goodbye before it is a crash, and the bridge says so to its own client.
BRIDGE_GOODBYE_METHOD = "notifications/repld/goodbye"


# -- Peer protocol -----------------------------------------------------------

# Kernel-to-kernel calls (`peer.py` client, `peer_host.py` + protocol.py
# callee). Bare JSON-RPC methods on the kernel socket, never MCP tools: no
# client is told they exist, and a peer connection sends no `initialize`.
PEER_LIST_METHOD = "peer/list"
PEER_INSPECT_METHOD = "peer/inspect"
PEER_CALL_METHOD = "peer/call"
PEER_PROTOCOL = 1
PEER_MAX_DEPTH = 8
PEER_MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
# A JSON-RPC error from `peer/call` means the callee never ran the target;
# `result.error` means it ran and raised. Callers retry only on the former.
PEER_ERR_UNRESOLVED = -32010
PEER_ERR_REFUSED = -32011


# -- Capabilities ------------------------------------------------------------

# What `initialize` negotiates, from either side of the socket. Shared for the
# same reason the tool schemas are: the bridge answers `initialize` itself when
# no kernel has ever run here, so a capability declared only in `protocol.py`
# would be silently missing from exactly the sessions that start cold, and
# `build_discovery_cache()` does not carry capabilities, so not even a warm
# `kernel.cache` could correct for it. Both parties may only use what was
# negotiated, so a drifted copy disables the feature rather than degrading it:
# `listChanged` is what lets the bridge invalidate the client's tool list after
# respawning a kernel.
CAPABILITIES: dict = {
    "tools": {"listChanged": True},
    "resources": {"listChanged": True},
    "experimental": {
        "claude/channel": {},
    },
}


# What `server/discover` declares at 2026-07-28: no channel (it cannot ride
# that revision), and the tasks extension `exec` answers with.
SERVER_CAPABILITIES: dict = {
    "tools": {"listChanged": True},
    "resources": {"listChanged": True},
    "extensions": {TASKS_EXTENSION: {}},
}


# -- Core tools --------------------------------------------------------------


def strip_output_schemas(tools: list[dict]) -> list[dict]:
    """Return `tools` with no `outputSchema`, for a session answered in JSON text alone.

    A declared `outputSchema` obliges every result to carry `structuredContent`,
    which a `BRIDGE_CODE_MODE_KEY` session never gets.
    """
    return [{k: v for k, v in t.items() if k != "outputSchema"} for t in tools]


CORE_TOOLS: list[dict] = [
    {
        "name": "exec",
        "title": "Run Python",
        "description": (
            "Run Python in shared __main__. Returns the cell's output as text "
            "within timeout; otherwise the line `[task <id> still running "
            "after <timeout>s; completion will arrive via channel]` (the id is "
            "in that text, not a field), any output so far, and a channel push "
            "on completion. A value displays as its Python repr, so "
            "print(json.dumps(x)) when the caller will parse the result. One "
            "session's repld calls run one at a time: a long timeout holds its "
            "other calls behind it. A bridge started with REPLD_CODE_MODE=1 "
            "returns JSON values and {task_id, done:false} instead (`repld "
            "help exec`). "
            "Use defer() for background work that should outlive the response."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string"},
                "timeout": {"type": "number", "default": 2.0},
            },
            "required": ["code"],
        },
        "annotations": {"title": "Run Python", "openWorldHint": True},
    },
    {
        "name": "get_task",
        "title": "Get task",
        "description": (
            "Fetch current status and a head+tail preview of a task's output. "
            "Use Read on the returned `spill_path` for full content. Poll this "
            "yourself, in a loop, before ending your turn if you need the "
            "result: a one-shot client (`claude -p`) never sees a later channel "
            "push, and an idle `claude --bg` worker is woken only without "
            "bypassPermissions and before the host retires the idle job."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
        # Declaring outputSchema commits `_get_task` to sending
        # structuredContent conforming to it on every success; the shape is
        # tasks.snapshot(), so a field added there must be added here.
        "outputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "text": {
                    "type": "string",
                    "description": "head+tail preview of the task's output",
                },
                "truncated": {"type": "boolean"},
                "spilled": {"type": "boolean"},
                "spill_path": {"type": ["string", "null"]},
                "exception": {"type": ["string", "null"]},
                "result": {
                    "type": ["string", "null"],
                    "description": "bounded repr of the awaited value, when one exists",
                },
                "done": {"type": "boolean"},
                "started_at": {
                    "type": "number",
                    "description": "epoch seconds the task started",
                },
                "finished_at": {
                    "type": ["number", "null"],
                    "description": "epoch seconds the task finished, null while running",
                },
                "label": {"type": ["string", "null"]},
                "push_delivered": {
                    "type": ["boolean", "null"],
                    "description": (
                        "whether the completion push reached the session that "
                        "asked; false means nobody saw it, null means no push was "
                        "owed, or it is still held (parked) or queued (see "
                        "push_state)"
                    ),
                },
                "push_state": {
                    "type": "string",
                    "enum": [
                        "none",
                        "broadcast",
                        "held",
                        "queued",
                        "written",
                        "failed",
                    ],
                    "description": (
                        "what push_delivered's null hides: none = no push owed "
                        "(answered inline, still running, ambient), broadcast = "
                        "sent to every session, held = parked and not yet on the "
                        "wire, queued = the asking session id has no connection, "
                        "delivered once one registers with it (for the result's "
                        "lifetime); written/failed once the outcome is known"
                    ),
                },
                "caller": {
                    "type": ["object", "null"],
                    "description": (
                        "for a task started by a peer kernel's peer/call: who asked "
                        "(kernel cwd/pid/socket, claude_session_id, task_id, call "
                        "chain, pid_verified); null for every other task"
                    ),
                },
            },
            "required": [
                "task_id",
                "text",
                "truncated",
                "spilled",
                "spill_path",
                "exception",
                "result",
                "done",
                "started_at",
                "finished_at",
                "label",
                "push_delivered",
                "push_state",
                "caller",
            ],
        },
        "annotations": {"title": "Get task", "readOnlyHint": True},
    },
    {
        "name": "cancel",
        "title": "Cancel task",
        "description": (
            "Attempt to cancel a running task. Returns whether cancellation "
            "was accepted. Cannot preempt tight sync loops (`while True: pass`), "
            "only await-yielding code is cancellable."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
        "annotations": {"title": "Cancel task", "idempotentHint": True},
    },
]


# -- Doc resources -----------------------------------------------------------

DOC_RESOURCES: list[dict] = [
    {
        "uri": "repld://docs/guide",
        "name": "repld-guide",
        "description": "Working guide: execution model, gist patterns, conventions. Read before writing gists.",
        "mimeType": "text/plain",
        "_help_attr": "GUIDE",
    },
    {
        "uri": "repld://docs/browser",
        "name": "repld-browser",
        "description": "Browser guide: getting tabs, the Tab API with its behavior, tab modes, dialogs, file choosers, selectors, workflow patterns. Read before driving a browser.",
        "mimeType": "text/plain",
        "_help_attr": "BROWSER_GUIDE",
    },
    {
        "uri": "repld://docs/playbook",
        "name": "repld-playbook",
        "description": (
            "Workflow methodology: prototype interactive, extract gists,"
            " wire triggers, production. Read before designing automation."
        ),
        "mimeType": "text/plain",
        "_help_attr": "PLAYBOOK",
    },
    {
        "uri": "repld://docs/production",
        "name": "repld-production",
        "description": "Graduation guide: move gists to FastMCP or FastAPI with the two-layer pattern, .env secrets, and concrete wiring examples.",
        "mimeType": "text/plain",
        "_help_attr": "PRODUCTION",
    },
    {
        "uri": "repld://docs/peers",
        "name": "repld-peers",
        "description": "Kernel-to-kernel calls: await another project's kernel as a service (peers.get, call, errors, identity, stubs). Read before calling another kernel.",
        "mimeType": "text/plain",
        "_help_attr": "PEERS_GUIDE",
    },
    {
        "uri": "repld://docs/browser-internals",
        "name": "repld-browser-internals",
        "description": "How the browser layer works: body capture, the settle loop, session recovery, reconnect and retirement, tab crash, the DuckDB event store. Read when a browser call behaves unexpectedly.",
        "mimeType": "text/plain",
        "_help_attr": "BROWSER_INTERNALS",
    },
    {
        "uri": "repld://help/exec",
        "name": "repld-help-exec",
        "description": "Cheat-sheet (`repld help exec`): exec, defer, every, get_task, cancel and every channel push kind. Read to identify a push or check a signature.",
        "mimeType": "text/plain",
        "_help_topic": "exec",
    },
    {
        "uri": "repld://help/browser",
        "name": "repld-help-browser",
        "description": "Cheat-sheet (`repld help browser`): every Tab and Browser method, one line each. The cheap first read; repld://docs/browser has the behavior.",
        "mimeType": "text/plain",
        "_help_topic": "browser",
    },
    {
        "uri": "repld://help/gists",
        "name": "repld-help-gists",
        "description": "Cheat-sheet (`repld help gists`): paths, reload rules, _tool_* registration, __repld_deps__, lint, fetch and cross-project links. Read before writing or editing a gist.",
        "mimeType": "text/plain",
        "_help_topic": "gists",
    },
    {
        "uri": "repld://help/gates",
        "name": "repld-help-gates",
        "description": "Cheat-sheet (`repld help gates`): ask, confirm, choose, form, the surfaces that answer them, notify and session ids. Read before putting a human in the loop.",
        "mimeType": "text/plain",
        "_help_topic": "gates",
    },
    {
        "uri": "repld://help/peers",
        "name": "repld-help-peers",
        "description": "Cheat-sheet (`repld help peers`): the peers API and its errors, one line each. repld://docs/peers has the rules.",
        "mimeType": "text/plain",
        "_help_topic": "peers",
    },
]

# URI to where `help.py` holds that doc's text: a module attribute, or a key
# of `help._TOPICS`. The kernel (`protocol._read_resource`) and the bridge
# (`bridge._static_docs`) test membership here and read through
# `help.resolve_doc`; neither imports help.py eagerly, since a bridge that
# never serves a doc should not pay to parse it.
DOC_HELP_ATTRS: dict[str, str] = {
    r["uri"]: r["_help_attr"] for r in DOC_RESOURCES if "_help_attr" in r
}
DOC_HELP_TOPICS: dict[str, str] = {
    r["uri"]: r["_help_topic"] for r in DOC_RESOURCES if "_help_topic" in r
}

# The cross-project gist registry. Advertised unconditionally by both sides,
# but *not* a doc: there is no help.py attribute behind it (the kernel renders
# it from the registry file), so it sits beside DOC_RESOURCES rather than in
# it, which would put a bogus entry in DOC_HELP_ATTRS. It belongs in this
# module for the reason everything else here does: `resources/list` has two
# authors, and this was declared only in `protocol.py`, so a session starting
# with no kernel and no cache was never told the resource existed.
REGISTRY_RESOURCE: dict = {
    "uri": "repld://gists/_registry",
    "name": "gist-registry",
    "description": "Every gist seen across projects; link one in with `repld gist add`.",
    "mimeType": "text/plain",
}

# Every resource both sides advertise unconditionally. What the bridge serves
# as its cold fallback, and what the kernel builds its live list on top of.
STATIC_RESOURCES: list[dict] = [*DOC_RESOURCES, REGISTRY_RESOURCE]

# `resources/templates/list` has the same two authors as everything else here.
# Loaded gists are still enumerated concretely in `resources/list` (a client
# that never expands templates keeps working); the template is what tells a
# cold session the URI *shape* exists before any kernel has listed a gist.
RESOURCE_TEMPLATES: list[dict] = [
    {
        "uriTemplate": "repld://gists/{name}",
        "name": "gist-api",
        "description": (
            "Introspected API of a loaded gist: constructor signatures, "
            "methods, docstrings. `name` is the gist's module name."
        ),
        "mimeType": "text/plain",
    }
]


# -- Argument validation -----------------------------------------------------


def check_arguments(schema: dict, args: dict) -> str | None:
    """Return the tool error for `tools/call` arguments that break `schema`, or None.

    Refuses undeclared keys, missing `required` keys, a value whose JSON type
    or `enum` the property forbids. A handler that reads `args.get(...)` would
    otherwise drop a misspelled argument silently, or run on a wrong type, and
    the call would look like it ran as asked. Callers answer with `tool_error`,
    not `error`: a model that never sees the refusal cannot correct the call
    (SEP-1303). Constructs beyond `type` and `enum` (`anyOf`, `$ref`) are left
    to the handler.
    """
    input_schema = schema.get("inputSchema", {})
    declared = input_schema.get("properties", {})
    name = schema["name"]
    extra = sorted(set(args) - set(declared))
    if extra:
        takes = ", ".join(sorted(declared)) or "no arguments"
        return f"{name}: unknown argument {', '.join(extra)} (it takes {takes})"
    missing = [k for k in input_schema.get("required", []) if k not in args]
    if missing:
        return f"{name}: missing required argument {', '.join(missing)}"
    for key, value in args.items():
        problem = _value_problem(declared[key], value)
        if problem:
            return f"{name}: argument {key} {problem}"
    return None


def _value_problem(prop: dict, value: object) -> str | None:
    """Return why `value` breaks the property schema `prop`, or None."""
    kind = prop.get("type")
    kinds = [kind] if isinstance(kind, str) else kind
    if isinstance(kinds, list) and not any(_is_json_type(value, k) for k in kinds):
        return f"must be {' or '.join(map(str, kinds))}, got {type(value).__name__}"
    options = prop.get("enum")
    if isinstance(options, list) and value not in options:
        return f"must be one of {', '.join(map(repr, options))}"
    return None


def _is_json_type(value: object, kind: str) -> bool:
    """Whether `value` is a JSON `kind`; a bool is never a number."""
    if kind == "integer":
        return not isinstance(value, bool) and (
            isinstance(value, int) or (isinstance(value, float) and value.is_integer())
        )
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    expected = _JSON_TYPES.get(kind)
    return expected is None or isinstance(value, expected)


_JSON_TYPES: dict[str, type] = {
    "string": str,
    "boolean": bool,
    "object": dict,
    "array": list,
    "null": type(None),
}


def wire(resources: list[dict]) -> list[dict]:
    """Strip internal `_`-prefixed keys so a resource dict is MCP-clean."""
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in resources]


# -- JSON-RPC envelopes ------------------------------------------------------

# The JSON-RPC envelope, for the same reason everything else here is shared:
# more than one module writes these. `protocol.py` re-exports both (the kernel
# and `dashboard._handle_api` import them from there), and `bridge.py`, which
# deliberately cannot import `protocol` since that drags in
# browser_dispatch/help/kernel_context/tasks for a two-line dict, hand-built
# them at ten sites (four of those full error bodies). This module is the one
# both sides may read.


def response(rid: object, result: dict) -> dict:
    """Build a JSON-RPC success envelope for `rid`."""
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def error(rid: object, code: int, message: str, data: dict | None = None) -> dict:
    """Build a JSON-RPC error envelope for `rid`."""
    err: dict = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": err}


def tool_error(rid: object, text: str) -> dict:
    """Build an `isError` result the model can read and retry on.

    Protocol errors (`error`) are for malformed requests and unknown
    tools; clients may never show those to the model.
    """
    return response(rid, {"content": [{"type": "text", "text": text}], "isError": True})


def notification(method: str, params: dict | None = None) -> dict:
    """Build an id-less JSON-RPC notification.

    `params` omitted when None, because MCP clients distinguish an absent
    `params` from an empty one.
    """
    msg: dict = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    return msg
