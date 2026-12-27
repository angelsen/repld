"""Protocol-surface data shared by the kernel and the bridge.

Pure data and a few pure helpers, no imports beyond stdlib. `protocol.py` (kernel-side) composes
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

import json
import os
from collections.abc import Collection

# -- Protocol version --------------------------------------------------------

# The one MCP revision `bridge.py` speaks: no `initialize`, nothing negotiated.
# A request naming any other is refused.
VERSION = "2026-07-28"
# Prefix of the spec's own `_meta` keys (`protocolVersion`, `clientCapabilities`,
# `serverInfo`, `subscriptionId`).
META = "io.modelcontextprotocol/"
TASKS_EXTENSION = META + "tasks"
SKILLS_EXTENSION = META + "skills"


CHANNEL_METHOD = "notifications/claude/channel"
# The last frame a kernel writes on every connection at a clean shutdown. A
# calling peer reads it to tell an orderly stop from a crash
# (`PeerDisconnected.clean`); the bridge ignores it (RUNLOG, break 23).
GOODBYE_METHOD = "notifications/repld/goodbye"


# -- Peer protocol -----------------------------------------------------------

# Kernel-to-kernel calls (`peer.py` client, `peer_host.py` + protocol.py
# callee). Bare JSON-RPC methods on the kernel socket, never MCP tools: no
# client is told they exist.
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

# What `server/discover` declares at 2026-07-28: no channel (it cannot ride
# that revision), the tasks extension `exec` answers with, and the skills
# extension the bridge serves gists through.
SERVER_CAPABILITIES: dict = {
    "tools": {"listChanged": True},
    "resources": {"listChanged": True},
    "extensions": {TASKS_EXTENSION: {}, SKILLS_EXTENSION: {}},
}


# -- Core tools --------------------------------------------------------------


def drop_hidden_tools(
    tools: list[dict], owners: dict[str, str], hidden: Collection[str]
) -> list[dict]:
    """*tools* without the gist tools whose gist (*owners*, tool name to gist) is in *hidden*."""
    return [t for t in tools if owners.get(t["name"]) not in hidden]


def drop_hidden_resources(resources: list[dict], hidden: Collection[str]) -> list[dict]:
    """*resources* without the `repld://gists/{name}` entry of each gist in *hidden*."""
    return [
        r for r in resources if r["uri"].removeprefix("repld://gists/") not in hidden
    ]


def strip_output_schemas(tools: list[dict]) -> list[dict]:
    """Return `tools` with no `outputSchema`, for a session answered in JSON text alone.

    A declared `outputSchema` obliges every result to carry `structuredContent`,
    which a Code Mode session never gets.
    """
    return [{k: v for k, v in t.items() if k != "outputSchema"} for t in tools]


def format_spill_pointer(spill_path: str) -> str:
    """Format the JSON a Code Mode script gets for output past the preview size.

    A head+tail preview is neither the data nor parseable; this names the file
    holding all of it, which the script reads itself.
    """
    pointer = {
        "truncated": True,
        "spill_path": spill_path,
        "bytes": os.path.getsize(spill_path),
    }
    return json.dumps(pointer)


# Claude Code loads a tool carrying this upfront rather than behind tool search
# (code.claude.com/docs/en/mcp, "Mark a tool to load upfront or stay deferred").
ALWAYS_LOAD = {"anthropic/alwaysLoad": True}

CORE_TOOLS: list[dict] = [
    {
        "name": "exec",
        "title": "Run Python",
        "description": (
            "Run Python in shared __main__. Returns the cell's output as text "
            "when it ends within `timeout` seconds (default 2). Past that, a "
            "client that takes MCP tasks gets a task, and its result when the "
            "cell ends; any other client's call is held until then. Leave "
            "`timeout` out unless you want to wait longer inline (110 s at most "
            "before it becomes a task). A cell that "
            "asks a human (ask, confirm, choose, form) hands over at once. A "
            "value displays as its Python repr, so print(json.dumps(x)) when "
            "the caller will parse the result. A bridge started with "
            "REPLD_CODE_MODE=1 returns JSON values (`repld help exec`). "
            "Use defer() for background work that should outlive the response. "
            "Builtins, pushes and gates: /repld:exec (or read skill://exec/SKILL.md)."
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
        "_meta": ALWAYS_LOAD,
    },
    {
        "name": "get_task",
        "title": "Get task",
        "description": (
            "Fetch current status and a head+tail preview of a task's output. "
            "Use Read on the returned `spill_path` for full content. For a "
            "defer() task, poll this before ending your turn if you need the "
            "result: a session that has ended (`claude -p`) never sees the "
            "completion push. A slow exec's result is delivered by the client; "
            "this reads it from another session, or after a relaunch."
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
                "caller",
            ],
        },
        "annotations": {"title": "Get task", "readOnlyHint": True},
        "_meta": ALWAYS_LOAD,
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
        "_meta": ALWAYS_LOAD,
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
        "description": "Cheat-sheet (`repld help gists`): paths, reload rules, _tool_* registration, packages, skills, __repld_deps__, lint, fetch and cross-project links. Read before writing or editing a gist.",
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
