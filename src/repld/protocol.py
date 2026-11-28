"""MCP JSON-RPC tool schemas + dispatch.

Kernel-side only. `bridge.py` is a stateful proxy: it tracks in-flight ids and
replays the client's handshake onto a fresh kernel, but it never interprets a
tool call, so every schema and handler below lives on this side of the socket.
"""

import asyncio
import base64
import concurrent.futures
import inspect
import json
import os
import socket
import sys
import time
from collections.abc import Callable
from typing import ClassVar

import __main__

from . import ipc
from .browser_dispatch import BrowserDispatchMixin
from .core_schemas import (
    BRIDGE_CODE_MODE_KEY,
    BRIDGE_INBOX_SOCKET_KEY,
    BRIDGE_PROJECT_DIR_KEY,
    BRIDGE_SEAT_PID_KEY,
    BRIDGE_SESSION_ID_KEY,
    BRIDGE_SESSION_KIND_KEY,
    CAPABILITIES,
    CORE_TOOLS,
    DOC_HELP_ATTRS,
    DOC_HELP_TOPICS,
    PEER_CALL_METHOD,
    PEER_INSPECT_METHOD,
    PEER_LIST_METHOD,
    PROTOCOL_VERSION,
    RESOURCE_TEMPLATES,
    STATIC_RESOURCES,
    check_arguments,
    strip_output_schemas,
)
from .core_schemas import (
    error as _error,
)
from .core_schemas import (
    negotiate_version as _negotiate_version,
)
from .core_schemas import (
    response as _response,
)
from .core_schemas import (
    tool_error as _tool_error,
)
from .core_schemas import (
    wire as _wire,
)
from .help import build_instructions as _build_instructions
from .kernel_context import KernelContext
from .paths import lock_for
from .state import read_lock
from .tasks import spill_marker
from .tasks import spill_text as _spill_text

_TARGET_DESC = "Chrome target_id from browser_tabs"

# The `target` property, one object shared by the fifteen browser tools whose
# copy of it was byte-identical. Safe to share because TOOLS is read-only data:
# `_tools_list` filters it into a new list and json-encodes it, and the only
# `inputSchema` mutation in the tree is in `gists.py`, on schemas it builds
# itself for gist tools. Anything that later wants to edit a schema in place
# has to copy first, or it edits all fifteen.
#
# `browser_detach` and `browser_clear` deliberately keep their own literal:
# both say something the shared text cannot ("detach one tab", "omit to clear
# all"), which is the distinction worth preserving over the uniformity.
_TARGET_PARAM = {"type": "string", "description": _TARGET_DESC}

_SELECTOR_PARAM = {
    "type": "string",
    "description": (
        "CSS, text=Label, role=button[name='OK'], label=Name, placeholder=Hint, "
        "testid=x, tag:has-text('...'), aria-ref=e12 from browser_tree, or a "
        "Playwright locator call as suggested by ambiguity errors "
        "(getByRole('button', {name: 'OK'}), getByTestId('x'), ...)"
    ),
}

TOOLS = [
    *CORE_TOOLS,
    {
        "name": "browser_watch",
        "description": (
            "Watch Chrome tabs matching a URL glob pattern (e.g. '*github.com*'). "
            "Currently-matching tabs attach immediately; future matching tabs auto-attach. "
            "Watched tabs are lightweight (events only, no body capture). "
            "Use browser.get() for a tab with full body capture, or opt in per tab with tab.capture_bodies = True. "
            "Gists call this in connect() to establish persistent tab access."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"pattern": {"type": "string"}},
            "required": ["pattern"],
        },
    },
    {
        "name": "browser_detach",
        "description": (
            "Detach or disconnect browser targets. Pass 'target' to detach one "
            "tab (unpins it first), 'port' to disconnect an entire Chrome "
            "instance (unpins all its tabs, closes the WebSocket), 'pattern' "
            "to detach by URL glob, or no args to detach everything."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "target": {
                    "type": "string",
                    "description": "Short target ID (e.g. '9222:a1b2c3'), detach one tab",
                },
                "port": {
                    "type": "integer",
                    "description": "Chrome debug port, disconnect the entire browser",
                },
            },
            "required": [],
        },
    },
    {
        "name": "browser_tabs",
        "description": "List currently attached browser tabs with their target_id, mode (agent or shared), url, and title.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "browser_pages",
        "description": "List all Chrome targets (attached or not), including their type and URL.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "browser_js",
        "description": (
            "Evaluate JavaScript in a browser tab. Top-level await works "
            "(REPL semantics, like the DevTools console); promise results are awaited."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "code": {
                    "type": "string",
                    "description": "JavaScript expression to evaluate",
                },
                "await_promise": {
                    "type": "boolean",
                    "description": "Set false to return without awaiting a promise result",
                },
            },
            "required": ["target", "code"],
        },
    },
    {
        "name": "browser_network",
        "description": (
            "Query captured network requests. Returns compact list. "
            "Use browser_request for headers/postData."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "url": {"type": "string", "description": "URL substring filter"},
                "method": {
                    "type": "string",
                    "description": "HTTP method filter (GET, POST, ...)",
                },
                "status": {"type": "integer", "description": "HTTP status code filter"},
                "type": {"type": "string", "description": "Resource type filter"},
                "include_assets": {"type": "boolean", "default": False},
            },
            "required": ["target"],
        },
    },
    {
        "name": "browser_request",
        "description": (
            "Inspect a captured request by request_id. Returns full HAR entry "
            "with request/response headers, postData, auth scheme, timing, "
            "everything except the response body (use browser_body for that). "
            "Cookie and long header values are truncated by default (noise, "
            "not secrecy; they dominate every dump); pass full=true, or use "
            "tab.request(id) in exec, for the verbatim values."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "request_id": {"type": "string"},
                "full": {"type": "boolean", "default": False},
            },
            "required": ["target", "request_id"],
        },
    },
    {
        "name": "browser_body",
        "description": "Fetch the response body for a request by request_id. Works on any attached tab (uses Network.getResponseBody on demand; pre-captured in DuckDB on get/open tabs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "request_id": {"type": "string"},
            },
            "required": ["target", "request_id"],
        },
    },
    {
        "name": "browser_navigate",
        "description": (
            "Navigate a tab to a URL. Returns observation (tree + network + console delta). "
            "Blocked on iframe targets (would destroy embedded app session). Use click/fetch instead. "
            "Pass force=true to override."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "url": {"type": "string"},
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "Override iframe navigation block",
                },
            },
            "required": ["target", "url"],
        },
    },
    {
        "name": "browser_open",
        "description": (
            "Open new tab and navigate. "
            "Returns observation with target: header for the new tab ID. "
            "viewport='1440x900' emulates a fixed viewport at scale 1, so "
            "screenshot coordinates are page pixels with no multiplier math."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "viewport": {
                    "type": "string",
                    "description": "Fixed viewport as 'WIDTHxHEIGHT', e.g. '1440x900'",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "browser_key",
        "description": (
            "Send key presses. Named keys (Enter, Escape, Backspace, "
            "ArrowDown), printable characters, and Ctrl/Alt/Shift/Cmd combos "
            "('Ctrl+A', 'Shift+Tab'). Pass keys=[...] for a whole sequence in "
            "one call. Returns observation (tree + network + console delta "
            "after settle)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "key": {
                    "type": "string",
                    "description": "One key or combo: Enter, Backspace, Ctrl+A, ...",
                },
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Sequence of keys/combos, pressed in order",
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "browser_tree",
        "description": (
            "Accessibility snapshot of the page. Default mode 'aria': "
            "LLM-oriented snapshot with [ref=eN] handles. Use them as "
            "aria-ref=eN selectors in browser_click/browser_type; refs stay "
            "valid until the next snapshot, navigation, or reattach. "
            "Mode 'ax': raw CDP accessibility tree (pierces same-process "
            "iframes, no refs). Crosses iframe boundaries for attached "
            "child targets either way. A captcha widget (reCAPTCHA, hCaptcha, "
            "Turnstile, Arkose) is named at the end with its state; it needs a "
            "human, repld never solves one. "
            "Pass at='x,y' instead to hit-test a coordinate (a screenshot "
            "region, a failed click) and get a small elided tree rooted "
            "there, with real [ref=eN] handles (ignores mode). Always also "
            "captures a screenshot cropped to the hit. To act on a point "
            "you see in it, pass at='local_x,local_y' with in_crop=<that "
            "screenshot's path>; no scale/offset math needed, the crop "
            "carries its own translation. A hit on an iframe reports the "
            "redirect (target + translated coordinate) rather than a tree."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "mode": {
                    "type": "string",
                    "enum": ["aria", "ax"],
                    "default": "aria",
                },
                "at": {
                    "type": "string",
                    "description": "Hit-test 'x,y' instead of a full snapshot",
                },
                "in_crop": {
                    "type": "string",
                    "description": (
                        "Path to an earlier browser_tree(at=...) screenshot. "
                        "`at=` is then a pixel within it, not a page coordinate"
                    ),
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "browser_fetch",
        "description": (
            "Execute a fetch() in the page's context (inherits cookies/session). "
            "Returns {status, ok, body, base64Encoded}. Binary responses "
            "(invalid UTF-8) are base64-encoded with base64Encoded=true. "
            "Content-Type defaults to application/json for a dict body, "
            "application/x-www-form-urlencoded for a string body. Pass "
            "headers to override (e.g. for raw JSON text or plain text)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "url": {"type": "string"},
                "method": {"type": "string", "default": "GET"},
                "body": {
                    "type": ["object", "string"],
                    "description": (
                        "Request body: dict is JSON-encoded (Content-Type: "
                        "application/json), string is sent as-is (Content-Type: "
                        "application/x-www-form-urlencoded unless overridden)"
                    ),
                },
                "headers": {
                    "type": "object",
                    "description": "Additional headers (overrides the default Content-Type)",
                },
            },
            "required": ["target", "url"],
        },
    },
    {
        "name": "browser_click",
        "description": (
            "Click element, strictly resolved: a selector matching more than "
            "one element (with no single visible winner) errors with a "
            "candidate list instead of guessing. Auto-waits 2s for presence, "
            "then for visible/enabled/stable. Returns a receipt line naming "
            "what the click actually hit, plus the observation (tree + "
            "network + console delta after settle). A selector of the form "
            "'x,y' clicks that viewport point (CSS px) with no resolution, "
            "for a canvas or remote-screen viewer that has no DOM to target."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "selector": _SELECTOR_PARAM,
            },
            "required": ["target", "selector"],
        },
    },
    {
        "name": "browser_type",
        "description": (
            "Clear field and type text, strictly resolved like browser_click. "
            "Verifies the value landed; if the keystrokes changed nothing "
            "(framework-controlled input), falls back to the native value "
            "setter + input/change events and re-verifies. Returns a receipt "
            "line saying which path the text took, plus the observation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "selector": _SELECTOR_PARAM,
                "text": {"type": "string"},
                "press_enter": {"type": "boolean", "default": False},
            },
            "required": ["target", "selector", "text"],
        },
    },
    {
        "name": "browser_select",
        "description": (
            "Select an option in a dropdown. Native <select> (set via the "
            "prototype setter + input/change events) or a custom widget "
            "(react-select-style: clicks the field, waits for a role=option "
            "matching the name, clicks it). A miss lists the visible "
            "options' accessible names. Returns receipt + observation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "selector": _SELECTOR_PARAM,
                "option": {
                    "type": "string",
                    "description": "Option label (native <select> also tries value)",
                },
            },
            "required": ["target", "selector", "option"],
        },
    },
    {
        "name": "browser_hover",
        "description": (
            "Hover an element, strictly resolved like browser_click, and "
            "leave the pointer parked on it. Hover-revealed UI (menus, "
            "toolbars, tooltips) stays up for a following browser_click, and "
            "the observation's changes: section reports what the hover "
            "revealed. Also takes 'x,y' viewport coordinates, for visual-only "
            "targets whose accessible proxy sits elsewhere (SVG diagram "
            "nodes). Returns receipt + observation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "selector": {
                    "type": "string",
                    "description": "Element selector, or 'x,y' page coordinates",
                },
            },
            "required": ["target", "selector"],
        },
    },
    {
        "name": "browser_drag",
        "description": (
            "Mouse drag in a single call: press, micro-stepped then paced "
            "moves with the button held, dwell, release. Gesture state "
            "can't survive being split across calls. Endpoints are selectors "
            "(strictly resolved) or 'x,y' coordinates. A drop target that "
            "only appears once the drag starts is re-resolved mid-gesture. "
            "Covers pointer/mouse-event drag (SVG editors, sliders, drag "
            "libraries); native HTML5 draggable DnD rides a different "
            "browser pipeline. An observation saying 'changes: none' after "
            "dragging one is the tell. Returns receipt + observation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "from": {
                    "type": "string",
                    "description": "Drag origin: selector or 'x,y'",
                },
                "to": {
                    "type": "string",
                    "description": "Drop point: selector or 'x,y'",
                },
                "steps": {
                    "type": "integer",
                    "default": 12,
                    "description": "Intermediate move events",
                },
                "duration_ms": {
                    "type": "integer",
                    "default": 400,
                    "description": "Total move time across the steps",
                },
                "dwell_ms": {
                    "type": "integer",
                    "default": 150,
                    "description": (
                        "Hold at the drop point (repeated same-position "
                        "moves) before releasing, for drop handlers that "
                        "debounce their own hit-detection on move events. "
                        "0 disables it."
                    ),
                },
            },
            "required": ["target", "from", "to"],
        },
    },
    {
        "name": "browser_console",
        "description": "Query captured console messages for a tab (console.log, errors, exceptions).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "level": {
                    "type": "string",
                    "description": "Filter by level: log, info, warning, error",
                },
                "source": {"type": "string"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "browser_screenshot",
        "description": "Capture a native-resolution PNG screenshot of a tab. Use Read to view. Raises if it exceeds the vision API's token budget instead of silently shrinking it. Pass force=true to send it natively anyway, or crop to a smaller region instead (browser_tree(at=...) does this). For crisp text, first resize the viewport: browser_cdp(target, method='Emulation.setDeviceMetricsOverride', params={width: 1440, height: 900, deviceScaleFactor: 1, mobile: false}). For mobile: {width: 390, height: 844, deviceScaleFactor: 1, mobile: true}. Reapplying the override on an already-emulated tab can leave viewport metrics inconsistent (clientWidth != innerWidth). Prefer a fresh tab per distinct size, and verify document.documentElement.clientWidth === window.innerWidth before trusting the capture.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "full_page": {"type": "boolean", "default": False},
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "Capture natively even if it exceeds the vision token budget",
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "browser_cdp",
        "description": "Raw CDP passthrough. Execute any CDP method on a tab.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "method": {
                    "type": "string",
                    "description": "CDP method, e.g. 'Page.navigate'",
                },
                "params": {"type": "object", "description": "CDP params dict"},
            },
            "required": ["target", "method"],
        },
    },
    {
        "name": "browser_clear",
        "description": "Clear captured network and console events. Specify target for one tab, or omit to clear all.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Chrome target_id from browser_tabs (omit to clear all)",
                },
            },
            "required": [],
        },
    },
    {
        "name": "browser_controls",
        "description": (
            "Discover controls exposed by window.controls on a tab. "
            "Returns schema: actions with param types, properties with values, state. "
            "Apps using the controls protocol register named controls (auth, thread, etc.) "
            "with typed actions the agent can invoke."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
            },
            "required": ["target"],
        },
    },
    {
        "name": "browser_invoke",
        "description": (
            "Invoke a control action on a tab. Returns {result, observation}. `result` is "
            "whatever window.controls.invoke() returned (by convention "
            "{returned, stateBefore, stateAfter, duration}), `observation` is the full "
            "observation pipeline (settle + tree + network + console delta) after the action."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "control": {
                    "type": "string",
                    "description": "Control name (e.g. 'auth', 'thread')",
                },
                "action": {
                    "type": "string",
                    "description": "Action name (e.g. 'login', 'goto')",
                },
                "args": {"type": "object", "description": "Action parameters"},
            },
            "required": ["target", "control", "action"],
        },
    },
    {
        "name": "browser_dismiss_dialog",
        "description": (
            "Answer the native JS dialog open on a tab, or pre-arm the next one. "
            "A dialog your own action opens (and every dialog on a tab held by "
            "browser_take) is "
            "dismissed the instant it opens so nothing hangs - but confirm()/"
            "prompt() reject by default and the click/type/etc. call that "
            "triggered one raises instead of returning a receipt, since "
            "accepting one is never guessed. Call this first with accept=true, "
            "then repeat the action, to make it actually accept (one-shot). A "
            "dialog that opens outside your action is left to the human; if "
            "one is open, this answers it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "accept": {
                    "type": "boolean",
                    "default": True,
                    "description": "Accept (true) or reject/cancel (false) the dialog",
                },
                "prompt_text": {
                    "type": "string",
                    "description": "Text to answer with for a prompt() dialog",
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "browser_take",
        "description": (
            "Hold a tab as agent-owned: repld answers every JS dialog on it and "
            "suppresses its native file picker (answer with browser_set_files), "
            "and its pushes come to you, until browser_release or your session "
            "ends. A browser_open tab does this only while one of your actions "
            "is in flight; tabs attached to an existing page start shared, so a "
            "human's own prompts stay native."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"target": _TARGET_PARAM},
            "required": ["target"],
        },
    },
    {
        "name": "browser_release",
        "description": (
            "Make a tab shared: JS dialogs and the file picker outside your own "
            "actions are left to the human; you hear about them only while you "
            "drive the tab. Ends a browser_take; on a tab you opened it also "
            "gives up the between-action pushes and the picker intercept."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"target": _TARGET_PARAM},
            "required": ["target"],
        },
    },
    {
        "name": "browser_set_files",
        "description": (
            "Resolve the most recent unanswered native file-chooser prompt "
            "on a tab (opened by clicking a real <input type=file>-backed "
            "control; inside your action on a browser_open tab, or any time "
            "on a browser_take tab, "
            "Page.setInterceptFileChooserDialog stops the real OS picker from "
            "opening, so this is the way to answer it; a shared tab's picker "
            "stays open for the human. A chooser from the "
            "showOpenFilePicker API has no input and cannot be answered). Errors "
            "if the page cannot read a file it was given. Pass absolute paths on the machine running repld. Empty "
            "paths cancels it, same as declining the real picker. Errors if "
            "no chooser is open."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Absolute file paths to hand the chooser",
                },
            },
            "required": ["target", "paths"],
        },
    },
    {
        "name": "browser_expect_file_chooser",
        "description": (
            "Pre-arm the files to hand the next native file-chooser prompt "
            "on a tab, so the click that opens it resolves immediately "
            "instead of leaving the chooser open. One-shot: consumed by the "
            "next chooser, then reverts to staying open until "
            "browser_set_files answers it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Absolute file paths to hand the next chooser",
                },
            },
            "required": ["target", "paths"],
        },
    },
    {
        "name": "browser_expect_auth",
        "description": (
            "Pre-arm credentials for the next HTTP Basic/Digest auth "
            "challenge on a tab. Without this a challenge inside an agent "
            "action, or on a taken tab, is cancelled outright (a clean "
            "failed request, never a guessed login) and reported over "
            "channel; one with no agent claim on the tab goes to Chrome's "
            "own credentials prompt. One-shot: consumed by the next "
            "challenge. Only fires on a tab with Fetch enabled (get()/"
            "open(), or explicit capture). A watch()-attached tab always "
            "shows Chrome's prompt."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "username": {"type": "string"},
                "password": {"type": "string"},
            },
            "required": ["target", "username", "password"],
        },
    },
    {
        "name": "browser_grant_permissions",
        "description": (
            "Pre-authorize permissions (e.g. 'geolocation', 'notifications', "
            "'camera', 'microphone', Chrome's Browser.grantPermissions "
            "names) for a tab's origin, so a page request never surfaces "
            "Chrome's native permission bubble. Must be called before the "
            "page asks; there is no interceptable event to answer "
            "after the fact, unlike a file chooser or dialog. Nothing is "
            "pre-authorized by default."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": _TARGET_PARAM,
                "permissions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Chrome permission names, e.g. ['geolocation']",
                },
                "origin": {
                    "type": "string",
                    "description": "Origin to grant for; defaults to the tab's own origin",
                },
            },
            "required": ["target", "permissions"],
        },
    },
]

# Core and browser tools by name, for `check_arguments`; a gist tool is checked against its scanned schema in `_gist_tool`.
_STATIC_SCHEMAS = {t["name"]: t for t in TOOLS}

# MCP tool annotations (2025-03-26), applied by name so the classification
# reads as one table. Hints only: clients use readOnlyHint for permission
# ergonomics, openWorldHint marks tools that reach the live web rather than
# repld's own state. Core tools carry theirs inline in core_schemas.CORE_TOOLS
# (those dicts are shared with the bridge and must not be mutated here);
# bridge_tools.SCHEMAS carry theirs inline for the same reason.
_TOOL_ANNOTATIONS = {
    # Store reads (repld's own DuckDB) are closed-world; tree and screenshot read the live page.
    "browser_tabs": {"readOnlyHint": True, "openWorldHint": False},
    "browser_pages": {"readOnlyHint": True, "openWorldHint": False},
    "browser_network": {"readOnlyHint": True, "openWorldHint": False},
    "browser_request": {"readOnlyHint": True, "openWorldHint": False},
    "browser_body": {"readOnlyHint": True, "openWorldHint": False},
    "browser_console": {"readOnlyHint": True, "openWorldHint": False},
    "browser_tree": {"readOnlyHint": True},
    "browser_controls": {"readOnlyHint": True, "openWorldHint": False},
    "browser_screenshot": {"readOnlyHint": True},
    # repld-side attachment state, freely repeatable, never destructive.
    "browser_watch": {"destructiveHint": False, "idempotentHint": True},
    "browser_detach": {"destructiveHint": False, "idempotentHint": True},
    # Deletes captured history.
    "browser_clear": {"idempotentHint": True},
    # Drive the live page, external, arbitrary web state.
    "browser_js": {"openWorldHint": True},
    "browser_fetch": {"openWorldHint": True},
    "browser_cdp": {"openWorldHint": True},
    "browser_navigate": {"openWorldHint": True},
    "browser_open": {"openWorldHint": True},
    "browser_key": {"openWorldHint": True},
    "browser_click": {"openWorldHint": True},
    "browser_type": {"openWorldHint": True},
    "browser_select": {"openWorldHint": True},
    "browser_hover": {"openWorldHint": True},
    "browser_drag": {"openWorldHint": True},
    "browser_invoke": {"openWorldHint": True},
    "browser_dismiss_dialog": {"openWorldHint": True},
    # repld-side mode switch, repeatable, touches no page state.
    "browser_take": {"destructiveHint": False, "idempotentHint": True},
    "browser_release": {"destructiveHint": False, "idempotentHint": True},
    "browser_set_files": {"openWorldHint": True},
    "browser_expect_file_chooser": {"openWorldHint": True},
    "browser_expect_auth": {"openWorldHint": True},
    "browser_grant_permissions": {"openWorldHint": True},
}


def _apply_annotations() -> None:
    """Stamp `_TOOL_ANNOTATIONS` onto matching entries in `TOOLS`."""
    for tool in TOOLS:
        ann = _TOOL_ANNOTATIONS.get(tool["name"])
        if ann is not None:
            tool["annotations"] = ann


_apply_annotations()

_BROWSER_RESOURCES = [
    {
        "uri": "repld://browser/tabs",
        "name": "browser-tabs",
        "description": "Currently attached browser tabs with target IDs, URLs, and titles.",
        "mimeType": "text/plain",
    },
    {
        "uri": "repld://browser/network",
        "name": "browser-network",
        "description": "Network requests captured across all attached browser tabs.",
        "mimeType": "text/plain",
    },
    {
        "uri": "repld://browser/console",
        "name": "browser-console",
        "description": "Console messages captured across all attached browser tabs.",
        "mimeType": "text/plain",
    },
    {
        "uri": "repld://browser/controls",
        "name": "browser-controls",
        "description": "Controls exposed by window.controls on attached tabs: actions with param schemas, properties, state.",
        "mimeType": "application/json",
    },
]

# resources/read returns full text: resources are on-demand pulls, unlike
# exec output. The cap only guards the unbounded producers (browser network/
# console dumps); everything above it falls back to the spill preview.
_RESOURCE_MAX_BYTES = 64 * 1024
_REFRESH_WAIT_SECONDS = 30.0
_RESOURCE_MIMETYPES = {
    r["uri"]: r["mimeType"] for r in STATIC_RESOURCES + _BROWSER_RESOURCES
}


class Dispatcher(BrowserDispatchMixin):
    """Kernel-side MCP method dispatcher, one instance per kernel."""

    def __init__(self, ctx: KernelContext) -> None:
        """Bind the dispatcher to its kernel context."""
        from . import __version__

        self.ctx = ctx
        self.server_version = __version__

    def handle(self, req: dict, session: ipc.Session) -> dict | None:
        """Dispatch one JSON-RPC request and return the response, or `None` for notifications."""
        method = req.get("method")
        rid = req.get("id")
        params = req.get("params") or {}
        if method == "initialize":
            return self._initialize(rid, params, session)
        if method == "notifications/initialized":
            session.set_initialized()
            return None
        if method == "ping":
            return None if rid is None else _response(rid, {})
        if method == "tools/list":
            return self._tools_list(rid, session)
        if method == "tools/call":
            return self._tools_call(rid, params, session)
        if method == "resources/list":
            return self._resources_list(rid)
        if method == "resources/templates/list":
            return _response(rid, {"resourceTemplates": RESOURCE_TEMPLATES})
        if method == "resources/read":
            return self._read_resource(rid, params)
        reply = self._handle_bare(method, rid, params, session)
        if reply is not None:
            return reply
        if rid is None:
            return None
        return _error(rid, -32601, f"method not found: {method}")

    def _handle_bare(
        self, method: str | None, rid, params: dict | None, session: ipc.Session
    ) -> dict | None:
        """Answer a bare JSON-RPC method no MCP client is told about, or `None` if it is not one.

        Never MCP tools: an agent answering its own `confirm()` or re-keying
        connections would defeat the primitive.
        """
        params = params or {}
        if method == "gates/list":
            from . import gates

            return _response(rid, {"gates": gates.open_gates()})
        if method in ("gates/resolve", "gates/elicit_result"):
            return self._gates_answer(method, rid, params)
        if method == "tasks/wait":
            return self._tasks_wait(rid, params, session)
        if method == "tasks/cancel":
            return self._tasks_cancel(rid, params)
        if method == "requests/cancel":
            return self._requests_cancel(rid, params, session)
        if method == "sessions/rebind":
            return self._sessions_rebind(rid, params)
        if method == "sessions/register":
            return self._sessions_register(rid, params, session)
        if method == "discover":
            return _response(
                rid,
                {"version": self.server_version, "instructions": _build_instructions()},
            )
        # `peer.py` calls these on a connection of its own that never sends `initialize`.
        if method in (PEER_LIST_METHOD, PEER_INSPECT_METHOD, PEER_CALL_METHOD):
            return self._peer(rid, method, params, session)
        return None

    # ------------------------------------------------------------------
    # initialize
    # ------------------------------------------------------------------

    def _initialize(
        self, rid, params: dict, session: ipc.Session | None = None
    ) -> dict:
        """Negotiate protocol version and register the bridge's Claude session."""
        # Bridge-identity fields ride on `initialize`'s own params (see
        # bridge._replay_handshake) rather than a separate round-trip, so a
        # kernel restart re-identifies the session for free on replay.
        claude_id = params.get(BRIDGE_SESSION_ID_KEY)
        if session is not None:
            elicitation = (params.get("capabilities") or {}).get("elicitation")
            # An empty `elicitation` object declares form mode only.
            session.elicit_form = isinstance(elicitation, dict) and (
                not elicitation or "form" in elicitation
            )
            session.elicit_url = isinstance(elicitation, dict) and "url" in elicitation
            session.code_mode = params.get(BRIDGE_CODE_MODE_KEY) is True
        if session is not None and claude_id is not None:
            ipc.register_claude_session(
                session,
                claude_id,
                params.get(BRIDGE_PROJECT_DIR_KEY),
                params.get(BRIDGE_SESSION_KIND_KEY),
                params.get(BRIDGE_INBOX_SOCKET_KEY),
                params.get(BRIDGE_SEAT_PID_KEY),
            )
        return _response(
            rid,
            {
                "protocolVersion": _negotiate_version(params.get("protocolVersion")),
                "capabilities": CAPABILITIES,
                "serverInfo": {
                    "name": "repld",
                    "version": self.server_version,
                },
                "instructions": _build_instructions(),
            },
        )

    # ------------------------------------------------------------------
    # tools/list, tools/call
    # ------------------------------------------------------------------

    def _tools_list(self, rid, session: ipc.Session | None = None) -> dict:
        """Return the full tool catalogue including bridge and gist tools."""
        if tool_listing_state() != _gist_tools_state:
            refresh_gist_tools_on_loop(self.ctx.loop)
        tools = _build_tools()
        if session is not None and session.code_mode:
            tools = strip_output_schemas(tools)
        return _response(rid, {"tools": tools})

    def _tools_call(
        self, rid, params: dict, session: ipc.Session | None = None
    ) -> dict | None:
        """Answer a `tools/call`; `None` once the client cancelled an `exec`.

        A Code Mode session's result never carries `structuredContent`: Claude
        Code hands a script that as a string, and parses the JSON text block
        every handler sends beside it.
        """
        if session is not None:
            # A bridge's request rides a connection of its own that closes with
            # the reply; the session it belongs to is the one that bridge registered.
            session = ipc.resolve_home(session)
        resp = self._route_tool_call(rid, params, session)
        if resp is not None and session is not None and session.code_mode:
            resp.get("result", {}).pop("structuredContent", None)
        return resp

    def _route_tool_call(
        self, rid, params: dict, session: ipc.Session | None
    ) -> dict | None:
        """Route a `tools/call` to the matching handler; `None` once the client cancelled an `exec`."""
        name = params.get("name")
        args = params.get("arguments") or {}
        if not name:
            return _error(rid, -32602, "missing tool name")
        if not isinstance(args, dict):
            return _error(rid, -32602, "arguments must be an object")
        problem = (
            check_arguments(_STATIC_SCHEMAS[name], args)
            if name in _STATIC_SCHEMAS
            else None
        )
        if problem:
            return _tool_error(rid, problem)
        if name == "exec":
            meta = params.get("_meta")
            until_gate = isinstance(meta, dict) and meta.get("until_gate") is True
            return self._exec(rid, args, session, until_gate=until_gate)
        if name == "get_task":
            return self._get_task(rid, args)
        if name == "cancel":
            return self._cancel(rid, args, session)
        if name in _bridge_tool_names():
            # We advertise these but never serve them: the bridge answers them
            # on the way in. Arriving here means the client is talking to the
            # socket directly, so say that rather than reporting "unknown tool"
            # for a name that is right there in tools/list.
            return _error(
                rid,
                -32601,
                f"{name} is served by `repld bridge`, not the kernel. This "
                "connection bypassed it",
            )
        # Everything past here answers inline off live state, with no deferral
        # to fall back on, so unlike `exec` above (which gets its task_id
        # immediately and waits inside `_run_cell`), these have to wait for the
        # project bootstrap here or risk running against a bare `__main__`.
        # `tools/call` is itself what lazily spawns a kernel, and the socket
        # binds before `repld_init.py` runs, so that window is the norm rather
        # than a race.
        self.ctx.wait_ready()
        if name.startswith("browser_"):
            return self._browser_tool(rid, name, args, session=session)
        return self._gist_tool(rid, name, args, session)

    def _exec(
        self,
        rid,
        args: dict,
        session: ipc.Session | None = None,
        *,
        until_gate: bool = False,
    ) -> dict | None:
        """Run a cell and return inline or defer with a task_id; `None` once the client cancelled it.

        With `until_gate` the wait also ends when the cell opens a human gate,
        and the answer names it as `_meta.gate_id` (RUNLOG, Session 1, row 9e:
        a 120 s `timeout` held a gate cell for 120 s before anyone looked).
        """
        from . import tasks

        src = args["code"]
        timeout = float(args.get("timeout", 2.0))
        # origin=session: if this cell outruns `timeout`, its completion push
        # goes back to the caller alone, not to every connected session.
        task_id, done_event = self.ctx.start_task(src, origin=session)
        if session is not None and rid is not None:
            session.request_tasks[rid] = task_id
        task = tasks.get(task_id)
        waited = task["wake_event"] if until_gate and task is not None else done_event
        try:
            waited.wait(timeout=timeout)
        finally:
            if session is not None:
                session.request_tasks.pop(rid, None)
        finished = done_event.is_set()
        if session is not None and rid in session.cancelled_requests:
            session.cancelled_requests.discard(rid)
            return None  # cancelled: the spec says to send no response
        snap = self.ctx.snapshot(task_id)
        assert snap is not None  # task_id was just created by start_task
        # `mark_nudged` is what promises the completion push, and it refuses
        # when the cell finished first, including in the window this very
        # snapshot() opens, which for a multi-megabyte spill is milliseconds
        # wide. Taking its word for it is the difference between answering
        # with the result and telling the client to wait for a channel
        # notification nobody is going to send.
        registered = session is not None and session.registered
        if not finished and registered:
            # No completion push is promised: a registered connection's client
            # polls the task itself, and a push as well would wake it twice.
            finished = snap["done"]
        elif not finished:
            finished = not self.ctx.mark_nudged(task_id)
            if finished:
                snap = self.ctx.snapshot(task_id)
                assert snap is not None
        code_mode = session is not None and session.code_mode
        if finished:
            # A Code Mode script parses the text: no output and no value is `null`.
            text = _format_spill(snap, "null" if code_mode else "(no output)")
            if code_mode and snap["truncated"] and not snap["exception"]:
                text = _format_spill_pointer(snap["spill_path"])
            return _response(
                rid,
                {
                    "content": [{"type": "text", "text": text}],
                    "isError": bool(snap["exception"]),
                    "_meta": {
                        "task_id": task_id,
                        "done": True,
                        "spilled": snap["spilled"],
                        "spill_path": snap["spill_path"],
                    },
                },
            )
        meta = {"task_id": task_id, "done": False}
        if until_gate:
            meta |= {
                "gate_id": _open_gate_of(task_id),
                "started_at": snap["started_at"],
            }
        if code_mode:
            # As JSON in the text block, never structuredContent: Claude Code
            # hands a Code Mode script that as a string, and parses JSON text.
            msg = json.dumps(meta)
        elif registered:
            msg = snap["text"].rstrip()
        else:
            preview = snap["text"].rstrip()
            msg = f"[task {task_id} still running after {timeout}s; completion will arrive via channel]"
            if preview:
                msg += "\n" + preview
        return _response(
            rid, {"content": [{"type": "text", "text": msg}], "_meta": meta}
        )

    def _get_task(self, rid, args: dict) -> dict:
        """Return a task snapshot as `structuredContent`."""
        tid = args["task_id"]
        snap = self.ctx.snapshot(tid)
        if snap is None:
            return _tool_error(rid, _unknown_task_text(tid))
        # get_task declares an outputSchema (core_schemas.CORE_TOOLS), which
        # commits every success result to a conforming structuredContent; the
        # text block mirrors it, as the spec asks for pre-2025-06-18 clients.
        return _response(
            rid,
            {
                "content": [{"type": "text", "text": json.dumps(snap, indent=2)}],
                "structuredContent": snap,
                "_meta": snap,
            },
        )

    def _cancel(self, rid, args: dict, session: ipc.Session | None = None) -> dict:
        """Cancel a running task by id; a Code Mode session reads the outcome as JSON."""
        tid = args["task_id"]
        accepted = self.ctx.cancel_task(tid)
        meta = {"task_id": tid, "cancelled": accepted}
        status = "accepted" if accepted else "no-op"
        text = (
            json.dumps(meta)
            if session is not None and session.code_mode
            else f"cancel task={tid}: {status}"
        )
        return _response(
            rid, {"content": [{"type": "text", "text": text}], "_meta": meta}
        )

    # ------------------------------------------------------------------
    # Gist tool dispatch
    # ------------------------------------------------------------------

    def _gist_tool(
        self, rid, name: str, args: dict, session: ipc.Session | None = None
    ) -> dict:
        """Dispatch to a gist-registered tool handler.

        Handlers return str or JSON-serializable data; the text block goes
        through the same spill pipeline as exec/browser tools, since a
        handler is arbitrary code with no more bound on its output than an
        exec cell. `structuredContent` carries the dict as-is, it has no
        text-shaped preview to spill. A `content.Image`, or a list holding
        one, becomes one content block per item; an image is never spilled.
        A Code Mode session gets a spilled block as `_format_spill_pointer`'s
        JSON, as `exec` does, since a cut preview parses as nothing.
        """
        from .content import Image

        try:
            handler = _resolve_tool_on_loop(name, self.ctx.loop)
        except AttributeError as exc:
            return _error(rid, -32602, str(exc))
        if handler is None:
            return _error(rid, -32602, f"unknown tool: {name}")
        if tool_listing_state() != _gist_tools_state:
            refresh_gist_tools_on_loop(self.ctx.loop)
        schema = next((t for t in _gist_tools if t["name"] == name), None)
        problem = check_arguments(schema, args) if schema else None
        if problem:
            return _tool_error(rid, problem)
        try:
            result = handler(**args)
            if inspect.iscoroutine(result):
                result = self._run_async(result)
            body: dict = {}
            # A plain list stays one JSON text block; only an Image makes a list a sequence of blocks.
            mixed = isinstance(result, Image) or (
                isinstance(result, (list, tuple))
                and any(isinstance(i, Image) for i in result)
            )
            items = (
                list(result)
                if isinstance(result, (list, tuple)) and mixed
                else [result]
            )
            body["content"] = []
            for item in items:
                if isinstance(item, Image):
                    body["content"].append(
                        {
                            "type": "image",
                            "data": base64.b64encode(item.data).decode("ascii"),
                            "mimeType": item.mime_type,
                        }
                    )
                    continue
                text = item if isinstance(item, str) else json.dumps(item, indent=2)
                sp = _spill_text(text, label=name)
                # Dict returns ride as structuredContent too, no outputSchema
                # (nothing to infer one from), which the spec allows; only
                # objects qualify, since structuredContent is object-typed in
                # 2025-06-18. A spilled text block is a preview, so it would
                # no longer serialize the structure: skip the copy then.
                if (
                    isinstance(item, dict)
                    and "structuredContent" not in body
                    and not sp["truncated"]
                ):
                    body["structuredContent"] = item
                shown = (
                    _format_spill_pointer(sp["spill_path"])
                    if sp["truncated"] and session is not None and session.code_mode
                    else _format_spill(sp, text)
                )
                body["content"].append({"type": "text", "text": shown})
            return _response(rid, body)
        except Exception as exc:
            return _tool_error(rid, f"{name}: {exc}")

    # ------------------------------------------------------------------
    # Resource dispatch
    # ------------------------------------------------------------------

    def _resources_list(self, rid) -> dict:
        """Return the full resource catalogue including gist resources."""
        return _response(rid, {"resources": _build_resources()})

    def _read_resource(self, rid, params: dict) -> dict:
        """Resolve a `repld://` URI and return its text content."""
        uri = params.get("uri")
        if not isinstance(uri, str):
            return _error(rid, -32602, "resources/read needs a string uri")
        try:
            # help.py is imported here rather than at module scope so it
            # stays a read-time cost.
            reader = self._RESOURCE_DISPATCH.get(uri)
            if uri in DOC_HELP_ATTRS or uri in DOC_HELP_TOPICS:
                from . import help as _help

                text = _help.resolve_doc(uri)
            elif reader is not None:
                text = reader(self)
            elif uri.startswith("repld://gists/"):
                name = uri.removeprefix("repld://gists/")
                text = self._resource_gist(name)
            else:
                return _error(rid, -32002, f"unknown resource: {uri}", {"uri": uri})
            if len(text) <= _RESOURCE_MAX_BYTES:
                content = text
                mime = _RESOURCE_MIMETYPES.get(uri, "text/plain")
            else:
                sp = _spill_text(text, label=uri.split("/")[-1])
                # Preview + [full output: ...] marker is not valid JSON anymore.
                # The fallback is a marker, not `text`: it only fires if the
                # spill came back with neither preview nor truncation flag,
                # and emitting the whole >64KB payload there would be the one
                # thing _RESOURCE_MAX_BYTES exists to prevent.
                content, mime = _format_spill(sp, "(empty resource)"), "text/plain"
            return _response(
                rid,
                {"contents": [{"uri": uri, "mimeType": mime, "text": content}]},
            )
        except FileNotFoundError as exc:
            return _error(rid, -32002, str(exc), {"uri": uri})
        except Exception as exc:
            return _error(rid, -32603, f"resource read: {exc}")

    def _resource_tabs(self) -> str:
        """List attached tabs as target_id / url / title lines."""
        browser = self._get_browser()
        tabs = browser.tabs
        if not tabs:
            return "(no tabs attached)"
        lines: list[str] = []
        for t in tabs:
            lines.append(f"{t.target_id}  {t.url}  {t.title}")
        return "\n".join(lines)

    def _format_tab_rows(self, method: str, empty: str) -> str:
        """Format repr'd rows of `tab.<method>()` across all attached tabs."""
        browser = self._get_browser()
        lines = [repr(r) for tab in browser.tabs for r in getattr(tab, method)()]
        return "\n".join(lines) if lines else empty

    def _resource_network(self) -> str:
        """Return captured network events across all tabs."""
        return self._format_tab_rows("network", "(no network events captured)")

    def _resource_console(self) -> str:
        """Return captured console messages across all tabs."""
        return self._format_tab_rows("console", "(no console events captured)")

    def _resource_controls(self) -> str:
        """Return window.controls schemas across all tabs as JSON."""
        browser = self._get_browser()
        result: dict = {}
        for tab in browser.tabs:
            controls = self._run_async(tab.controls())
            if controls:
                result[tab.target_id] = controls
        if not result:
            return "(no controls found on attached tabs)"
        return json.dumps(result, indent=2)

    def _resource_gist(self, name: str) -> str:
        """Return the introspection text for one gist."""
        from . import gists

        return gists.introspect(name)

    def _resource_registry(self) -> str:
        """Return the gist registry summary."""
        from . import gists

        return gists.registry_summary()

    _RESOURCE_DISPATCH: ClassVar[dict] = {
        "repld://browser/tabs": _resource_tabs,
        "repld://browser/network": _resource_network,
        "repld://browser/console": _resource_console,
        "repld://browser/controls": _resource_controls,
        "repld://gists/_registry": _resource_registry,
    }

    # ------------------------------------------------------------------
    # Gates
    # ------------------------------------------------------------------

    def _gates_resolve(self, rid, params: dict) -> dict:
        """Answer one pending gate; `gates.answer_gate` owns the coercion."""
        from . import gates

        gate_id = params.get("gate_id")
        if not gate_id:
            return _error(rid, -32602, "missing gate_id")
        if "value" not in params and "action" not in params:
            return _error(rid, -32602, "missing value")
        try:
            if "action" in params:
                value = gates.answer_gate_typed(
                    gate_id, params["action"], params.get("content")
                )
            else:
                value = gates.answer_gate(gate_id, str(params["value"]))
        except gates.GateAnswerError as exc:
            return _error(rid, -32602, str(exc))
        return _response(rid, {"gate_id": gate_id, "value": value})

    def _gates_answer(self, method: str, rid, params: dict) -> dict:
        """Route a `gates/resolve` or `gates/elicit_result` call to its handler."""
        if method == "gates/resolve":
            return self._gates_resolve(rid, params)
        return self._gates_elicit_result(rid, params)

    def _gates_elicit_result(self, rid, params: dict) -> dict:
        """Hand the client's reply to one `elicitation/create` to `gates`."""
        from . import gates

        request_id = params.get("request_id")
        if not isinstance(request_id, str):
            return _error(rid, -32602, "missing request_id")
        gates.handle_elicit_result(
            request_id, params.get("result"), params.get("error")
        )
        return _response(rid, {})

    # ------------------------------------------------------------------
    # Tasks CLI (bare JSON-RPC, not MCP tools)
    # ------------------------------------------------------------------

    def _tasks_wait(self, rid, params: dict, session: ipc.Session) -> dict | None:
        """Block this connection's reader thread until a task finishes.

        Safe to block here: each IPC connection gets its own reader thread
        (`ipc.Server._read_loop`), and `done_event.wait()` releases the GIL,
        the kernel's asyncio loop is never touched. `session.closed` alone
        cannot see the CLI hang up mid-wait, because that flag is only set by
        the same reader thread's own `for line in session.rfile` loop, which
        cannot take its next turn until this call returns, so `_peer_gone`
        probes the socket directly instead.
        """
        from . import tasks

        tid = params.get("task_id")
        if not tid:
            return _error(rid, -32602, "missing task_id")
        task = tasks.get(tid)
        if task is None:
            return _unknown_task(rid, tid)
        done_event = task["done_event"]
        until_gate = params.get("until_gate") is True
        waited = task["wake_event"] if until_gate else done_event
        while not waited.wait(timeout=2.0):
            if session.closed or _peer_gone(session.sock):
                return None
        if not done_event.is_set():
            return _response(
                rid, {"task_id": tid, "done": False, "gate_id": _open_gate_of(tid)}
            )
        snap = self.ctx.snapshot(tid)
        if snap is None:
            return _error(rid, -32602, f"task evicted: {tid}")
        return _response(rid, snap)

    def _tasks_cancel(self, rid, params: dict) -> dict:
        """Cancel a task by id over the IPC socket."""
        tid = params.get("task_id")
        if not tid:
            return _error(rid, -32602, "missing task_id")
        return _response(rid, {"task_id": tid, "cancelled": self.ctx.cancel_task(tid)})

    def _requests_cancel(self, rid, params: dict, session: ipc.Session) -> dict:
        """Cancel the in-flight `exec` a bridge's client abandoned, matched by request id.

        The bridge sends this on a connection of its own, since the one that
        carries the request is parked inside that `exec`. Scoping by
        `peer_pid` keeps a cancel from reaching another bridge's request that
        happens to share the id. An unknown or finished id is a no-op.
        """
        found = (
            ipc.find_request_task(session.peer_pid, params.get("request_id"))
            if session.peer_pid is not None
            else None
        )
        if found is None:
            return _response(rid, {"cancelled": False})
        owner, task_id = found
        owner.cancelled_requests.add(params["request_id"])
        return _response(rid, {"cancelled": self.ctx.cancel_task(task_id)})

    def _sessions_register(self, rid, params: dict, session: ipc.Session) -> dict:
        """Make this connection the home of its bridge's Claude Code session.

        What `initialize` carried as bridge-identity fields, for a bridge whose
        client sends no `initialize` (MCP 2026-07-28). The bridge keeps the
        connection; its requests arrive on others.
        """
        ipc.register_home(
            session,
            params.get("session_id"),
            params.get("project_dir"),
            params.get("kind"),
            params.get("inbox_socket"),
        )
        return _response(rid, {})

    def _sessions_rebind(self, rid, params: dict) -> dict:
        """Re-key the connection under `params["pid"]`'s `claude` to `params["session_id"]`.

        A `LookupError` (no connection, or one kept pending) is a result, not an
        error: the hook has nothing further to do. An ambiguous pid is an error.
        """
        session_id, pid = params.get("session_id"), params.get("pid")
        if not isinstance(session_id, str) or not isinstance(pid, int):
            return _error(rid, -32602, "need session_id (str) and pid (int)")
        seat_pid = params.get("seat_pid")
        if type(seat_pid) is not int:
            seat_pid = None
        try:
            rebind = ipc.rebind_claude_session(session_id, pid, seat_pid=seat_pid)
        except LookupError as exc:
            return _response(rid, {"rebound": False, "message": str(exc)})
        except ValueError as exc:
            return _error(rid, -32602, str(exc))
        return _response(
            rid,
            {"rebound": True, "old_id": rebind.old_id, "flushed": rebind.flushed},
        )

    # ------------------------------------------------------------------
    # Peer calls (kernel-to-kernel, bare JSON-RPC)
    # ------------------------------------------------------------------

    def _peer(
        self, rid, method: str, params: dict, session: ipc.Session
    ) -> dict | None:
        """`peer/list`, `peer/inspect`, `peer/call`.

        The first request marks the connection `Session.peer`: it is one call's
        socket, not a session, so channel pushes and broadcasts skip it. A
        JSON-RPC error here always means the target did not run; one that ran
        and raised comes back as `result.error` (see `_peer_call`).
        """
        from . import peer_host

        session.peer = True
        try:
            if method == PEER_CALL_METHOD:
                return self._peer_call(rid, params, session)
            self.ctx.wait_ready()
            if method == PEER_LIST_METHOD:
                return _response(rid, peer_host.describe_surface())
            return _response(rid, peer_host.inspect_target(peer_host.target_of(params)))
        except peer_host.TargetError as exc:
            return _error(rid, exc.code, str(exc), exc.data)

    def _peer_call(self, rid, params: dict, session: ipc.Session) -> dict | None:
        """Resolve, vet and run one call; block this connection's reader thread
        until it finishes (the `_tasks_wait` pattern), or cancel it if the
        caller hangs up first. The loop is never touched from here."""
        from . import peer_host, tasks

        args = params.get("args", [])
        kwargs = params.get("kwargs", {})
        meta = params.get("_meta") or {}
        caller = meta.get("caller") if isinstance(meta, dict) else None
        if (
            not isinstance(args, list)
            or not isinstance(kwargs, dict)
            or (caller is not None and not isinstance(caller, dict))
        ):
            return _error(rid, -32602, "args must be a list, kwargs an object")
        reason = peer_host.check_chain(
            caller, str(ipc.socket_path()), socket.gethostname()
        )
        if reason is not None:
            raise peer_host.refusal(reason, caller)
        # Same wait the other lazy-spawn triggers take: the first call may be
        # what started this kernel, and `repld_init.py` has not run yet.
        self.ctx.wait_ready()
        target = peer_host.target_of(params)
        func = peer_host.resolve_target(target)
        peer_host.bind_check(func, args, kwargs)

        stamped = dict(caller or {})
        claimed_pid = (stamped.get("kernel") or {}).get("pid")
        # SO_PEERCRED is the one thing here the caller cannot lie about.
        stamped["pid_verified"] = (
            session.peer_pid is not None and claimed_pid == session.peer_pid
        )
        stamped["peer_pid"] = session.peer_pid
        task_id, done_event = self.ctx.start_peer_call(
            target, func, args, kwargs, stamped, origin=session
        )
        while not done_event.wait(timeout=0.25):
            if not (session.closed or _peer_gone(session.sock)):
                continue
            # The task may not have entered `_task_scope` yet, in which
            # case there is no asyncio task to cancel; retry briefly.
            for _ in range(8):
                if self.ctx.cancel_task(task_id) or done_event.wait(timeout=0.25):
                    break
            return None
        task = tasks.get(task_id)
        snap = self.ctx.snapshot(task_id)
        if task is None or snap is None:
            return _error(rid, -32603, f"peer task evicted: {task_id}")
        err = task.get("peer_error")
        if err is None and task["exception"]:
            err = {"type": task["exception"], "message": "", "traceback": ""}
        started = task["started_at"]
        elapsed_ms = ((task.get("finished_at") or time.time()) - started) * 1000
        result = {
            "task_id": task_id,
            "value": None if err else task.get("peer_value"),
            "error": {**err, "output": snap["text"]} if err else None,
            "elapsed_ms": round(elapsed_ms, 1),
            "spill_path": snap["spill_path"],
        }
        task.pop("peer_value", None)
        return _response(rid, result)


def _open_gate_of(task_id: str) -> str | None:
    """The oldest unanswered gate `task_id` opened, or None."""
    from . import gates

    return next(
        (g["gate_id"] for g in gates.open_gates() if g["task_id"] == task_id), None
    )


def _format_spill(sp: dict, fallback: str) -> str:
    """Render a `spill_text()`/`snapshot()` dict as tool/resource response text."""
    parts = []
    if sp["text"]:
        parts.append(sp["text"].rstrip())
    if sp["truncated"]:
        parts.append(spill_marker(sp["spill_path"]))
    return "\n".join(parts) or fallback


def _format_spill_pointer(spill_path: str) -> str:
    """Format the JSON a Code Mode script gets for output past the preview size.

    A head+tail preview is neither the data nor parseable; this names the file
    holding all of it, which the script reads itself.
    """
    return json.dumps(
        {
            "truncated": True,
            "spill_path": spill_path,
            "bytes": os.path.getsize(spill_path),
        }
    )


def _unknown_task_text(tid: str) -> str:
    """Build the message naming the kernel asked; a task is only known to the kernel it ran on."""
    try:
        lock = read_lock(lock_for(ipc.socket_path()))
        cwd = lock.get("cwd") if isinstance(lock, dict) else None
    except Exception:
        cwd = None
    return (
        f"unknown task_id: {tid} (kernel: {cwd or os.getcwd()}; a task is known "
        "only to the kernel it ran on, for an hour after it finishes)"
    )


def _unknown_task(rid, tid: str) -> dict:
    """Build the JSON-RPC error for the bare `tasks/*` methods, which answer a CLI."""
    return _error(rid, -32602, _unknown_task_text(tid))


def _peer_gone(sock: socket.socket) -> bool:
    """Whether the client end of `sock` already hung up.

    Used by `_tasks_wait` while blocked inside `Dispatcher.handle`, where
    `session.closed` cannot yet reflect a mid-wait disconnect (see there).
    """
    try:
        return sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
    except BlockingIOError:
        return False
    except OSError:
        return True


def _has_browser() -> bool:
    """Whether the `browser` builtin is installed in `__main__`."""
    return "browser" in __main__.__dict__


def _bridge_tool_names() -> frozenset[str]:
    """Return the set of tool names served by the bridge, not the kernel."""
    from . import bridge_tools

    return frozenset(bridge_tools.BRIDGE_TOOLS)


_gist_tools: list[dict] = []
_gist_tools_state: tuple | None = None


def refresh_gist_tools() -> None:
    """Re-scan gist `_tool_*` schemas into the list `tools/list` serves.

    Must run on the kernel loop: `scan_tools` imports the owning gists, and a
    module-level `create_task`/`defer`/`every` needs a running loop. A no-op
    while `tool_listing_state` still matches the last scan.
    """
    global _gist_tools, _gist_tools_state
    from . import gists

    # Taken before the scan, so an edit landing mid-scan reads as stale next time.
    state = tool_listing_state()
    if state == _gist_tools_state:
        return
    _gist_tools = gists.scan_tools()
    _gist_tools_state = state


def refresh_gist_tools_on_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Run `refresh_gist_tools` on `loop` from another thread, waiting for it.

    A wedged loop or a failed refresh leaves the previous scan in place.
    """
    done: concurrent.futures.Future[None] = concurrent.futures.Future()

    def run() -> None:
        """Run the refresh on the loop and settle `done`."""
        try:
            refresh_gist_tools()
            done.set_result(None)
        except Exception as e:
            done.set_exception(e)

    loop.call_soon_threadsafe(run)
    try:
        done.result(timeout=_REFRESH_WAIT_SECONDS)
    except Exception as e:
        print(f"repld: failed to refresh gist tools: {e}", file=sys.stderr)


def _resolve_tool_on_loop(
    name: str, loop: asyncio.AbstractEventLoop
) -> Callable | None:
    """Import the gist owning tool *name* on `loop` and return its handler.

    Raises what `gists.resolve_tool` raises. Module-level `create_task`/`defer`/
    `every` needs a running loop, which an IPC reader thread lacks.
    """
    from . import gists

    done: concurrent.futures.Future[Callable | None] = concurrent.futures.Future()

    def run() -> None:
        """Resolve the handler on the loop and settle `done`."""
        try:
            done.set_result(gists.resolve_tool(name))
        except Exception as e:
            done.set_exception(e)

    loop.call_soon_threadsafe(run)
    return done.result(timeout=_REFRESH_WAIT_SECONDS)


def _build_tools() -> list[dict]:
    """Build the full tool list for `tools/list`."""
    from . import bridge_tools

    has_browser = _has_browser()
    tools = [t for t in TOOLS if has_browser or not t["name"].startswith("browser_")]
    # bridge_tools.SCHEMAS is advertised from here rather than injected into
    # this response by the bridge: the bridge relays raw lines untouched in
    # both directions, and parsing + re-serializing every tools/list reply
    # just to append them would cost it that property. The bridge intercepts
    # the matching tools/call on the way in instead.
    return tools + bridge_tools.SCHEMAS + _gist_tools


def _build_resources() -> list[dict]:
    """Build the full resource list for `resources/list`."""
    from . import gists

    resources = _wire(STATIC_RESOURCES) + (
        list(_BROWSER_RESOURCES) if _has_browser() else []
    )
    for name, doc in gists.scan():
        resources.append(
            {
                "uri": f"repld://gists/{name}",
                "name": name,
                "description": doc,
                "mimeType": "text/plain",
            }
        )
    return resources


def listing_state() -> tuple[tuple, tuple]:
    """Cheap fingerprints of what `tools/list` and `resources/list` would say.

    Import-free, unlike `refresh_gist_tools`: `scan_tools` imports the owning
    gist, which must not happen on the poller's thread. A gist file's mtime
    stands in for its inferred schema, so an edit to a tool's signature changes it.
    """
    from . import gists

    return tool_listing_state(), (_has_browser(), tuple(gists.scan()))


def tool_listing_state() -> tuple:
    """The `tools/list` half of `listing_state`: import-free, safe on any thread."""
    from . import gists

    tool_files = []
    for p in gists._iter_gist_files():
        if gists._declared_tools(p):
            try:
                tool_files.append((str(p), p.stat().st_mtime_ns))
            except OSError:
                continue
    return (_has_browser(), tuple(tool_files))


def build_discovery_cache() -> dict:
    """Build the initialize/tools/resources triple for `kernel.cache`.

    Same composition `_initialize`/`_tools_list`/`_resources_list` produce,
    called once at boot so the bridge can answer MCP discovery methods without
    a live kernel (see `kernel._write_cache`).
    """
    from . import __version__

    return {
        "protocolVersion": PROTOCOL_VERSION,
        "version": __version__,
        "instructions": _build_instructions(),
        "tools": _build_tools(),
        "resources": _build_resources(),
    }


# `_response` / `_error` are imported from core_schemas at the top of this
# module: the bridge builds the same envelopes and cannot import this one.
