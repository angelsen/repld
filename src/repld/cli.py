"""CLI entry point and subcommand dispatch.

Fourteen subcommands live in `_SUBCOMMANDS`, the single table driving both
dispatch and the `--help` listing.  A bare `repld` (no subcommand) falls
through to the kernel's argparse.  Handlers are lazy-imported on match,
keeping `repld bridge` (spawned every session) a dict lookup plus one import.
"""

import argparse
import os
import subprocess
import sys
from importlib import import_module
from pathlib import Path

from . import paths

# name: (module, func, one-line help).  Single source for both dispatch and
# the help listing, so they cannot drift.
_SUBCOMMANDS = {
    "bridge": ("bridge", "run_bridge", "stdio MCP bridge (Claude Code spawns this)"),
    "exec": ("exec_cmd", "run_exec", "one-shot code or interactive REPL"),
    "log": ("log_cmd", "run_log", "recent kernel activity (-f to follow)"),
    "status": ("lifecycle_cmd", "run_status", "kernel pid/uptime + live siblings"),
    "stop": (
        "lifecycle_cmd",
        "run_stop",
        "stop this project's kernel (--all for every one)",
    ),
    "start": (
        "lifecycle_cmd",
        "run_start",
        "start a headless kernel if none is running",
    ),
    "restart": (
        "lifecycle_cmd",
        "run_restart",
        "stop, then start a fresh headless kernel",
    ),
    "dashboard": (
        "dashboard_cmd",
        "run_dashboard",
        "open the kernel's web control panel",
    ),
    "gate": ("gate_cmd", "run_gate", "list / answer pending human gates"),
    "tasks": ("tasks_cmd", "run_tasks", "in-flight tasks and active tickers"),
    "rebind": (
        "rebind_cmd",
        "run_rebind",
        "SessionStart hook: re-key this pane's connection after /clear or a resume",
    ),
    "peer-pipe": (
        "peer_pipe_cmd",
        "run_peer_pipe",
        'far end of a peer call over ssh (run by peers.get("host:name"))',
    ),
    "help": ("help", "run_help", "agent/human docs"),
    "gist": (
        "gist_cmd",
        "run_gist",
        "new / fetch / stub / add / rm / list / lint gists",
    ),
    "browser": (
        "relaunch",
        "run_browser",
        "re-exec via `uv run` with duckdb/websockets/pillow/httpx",
    ),
}


# Subcommands that end up running a kernel process, and so need to be under
# the project's interpreter.  A bare `repld` (no subcommand, or kernel flags)
# counts too and is handled separately in `main`.
BINDING_COMMANDS = frozenset({"bridge", "start", "restart"})


def _format_subcommands() -> str:
    """Render the subcommand listing for `--help` and unknown-command output."""
    lines = ["subcommands:"]
    width = max(len(n) for n in _SUBCOMMANDS)
    for name, (_, _, desc) in _SUBCOMMANDS.items():
        lines.append(f"  {name:<{width}} {desc}")
    return "\n".join(lines)


def _resolve_main_worktree(cwd: Path) -> Path:
    """Return the main checkout of the git repo containing `cwd`.

    The main checkout is `git worktree list`'s first entry.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(
            f"repld: --project-git: {cwd} is not in a git repository ({exc})"
        )
    lines = out.splitlines()
    if len(lines) > 1 and lines[1] == "bare":
        raise SystemExit("repld: --project-git: a bare repository has no main checkout")
    return Path(lines[0].removeprefix("worktree "))


def _apply_project(argv: list[str]) -> list[str]:
    """Consume leading `--project DIR` / `--project-git` and chdir there.

    Also reads `REPLD_PROJECT` / `REPLD_PROJECT_GIT` from the environment.
    Returns the remaining argv.

    Before the subcommand only, so no flag parser ever enters `gate answer`'s
    verbatim region.  The chdir is the whole mechanism: identity (`paths`),
    binding (`bind`), spawn cwd, gists and `repld_init.py` all follow cwd.
    """
    project: str | None = None
    use_git = False
    while argv and (
        argv[0] in ("--project", "--project-git") or argv[0].startswith("--project=")
    ):
        flag = argv.pop(0)
        if flag == "--project-git":
            use_git = True
            continue
        if flag == "--project":
            if not argv:
                raise SystemExit("repld: --project needs a directory")
            project = argv.pop(0)
            continue
        project = flag.split("=", 1)[1]

    if project is None and not use_git:
        project = os.environ.get("REPLD_PROJECT") or None
        use_git = os.environ.get("REPLD_PROJECT_GIT", "") not in ("", "0")
    if project is None and not use_git:
        return argv
    if project is not None and use_git:
        raise SystemExit("repld: --project and --project-git are mutually exclusive")
    if os.environ.get("REPLD_SOCKET"):
        raise SystemExit(paths.PROJECT_SOCKET_CONFLICT)

    if project is None:
        target = _resolve_main_worktree(Path.cwd())
    else:
        target = Path(project).expanduser()
        if not target.is_dir():
            raise SystemExit(f"repld: --project: {target} is not a directory")

    os.chdir(target.resolve())
    paths.project_pinned = True
    # Applied once: the cwd now carries it to re-execs and spawned kernels,
    # where a relative REPLD_PROJECT would resolve against the new cwd.
    os.environ.pop("REPLD_PROJECT", None)
    os.environ.pop("REPLD_PROJECT_GIT", None)
    return argv


def _check_subcommand_order(argv: list[str]) -> None:
    """Refuse a subcommand buried after flags.

    `repld --socket S stop` would otherwise reach the kernel's argparse and
    print its usage; only `--project` / `--project-git` may precede a
    subcommand.
    """
    if not argv or not argv[0].startswith("-"):
        return
    for i, arg in enumerate(argv):
        if arg in _SUBCOMMANDS and argv[i - 1] != "--socket":
            rest = " ".join(a for j, a in enumerate(argv) if j != i)
            raise SystemExit(
                f"repld: the subcommand comes first, its options after it: "
                f"repld {arg} {rest}"
            )


def main() -> None:
    """Parse argv, dispatch to a subcommand or fall through to the kernel."""
    argv = _apply_project(sys.argv[1:])
    if argv and argv[0] in ("--version", "-V"):
        from importlib.metadata import version

        print(f"repld-tool {version('repld-tool')}")
        return
    _check_subcommand_order(argv)

    # Commands that *become* a kernel, or spawn one, may re-exec under the
    # project's interpreter here and never return.  Everything else is left
    # alone: routing it through `uv run` costs ~250 ms per invocation and buys
    # nothing.  `exec` is notably absent; it only resolves a lock path and
    # talks IPC, while the code runs in the kernel, which is already bound.
    if not argv or argv[0].startswith("-") or argv[0] in BINDING_COMMANDS:
        from . import bind

        bind.rebind_exec(argv)

    sub = _SUBCOMMANDS.get(argv[0]) if argv else None
    if sub:
        mod, func, _ = sub
        # The smoketest's `--mcp2` switch: the 2026-07-28 front, until it
        # replaces `bridge.py`.
        if mod == "bridge" and os.environ.get("REPLD_FRONT") == "1":
            mod = "front"
        handler = getattr(import_module(f".{mod}", __package__), func)
        raise SystemExit(handler(argv[1:]))

    # A bare word that is not a known subcommand (and is not a kernel flag):
    # show the command list rather than letting argparse fall through.
    if argv and not argv[0].startswith("-"):
        print(f"repld: unknown command '{argv[0]}'\n", file=sys.stderr)
        print(_format_subcommands(), file=sys.stderr)
        raise SystemExit(2)

    parser = argparse.ArgumentParser(
        prog="repld",
        description="Persistent Python runtime with MCP channel push. "
        "Run `repld help` for the substrate-level overview. Register with "
        "`claude mcp add repld -- repld bridge`. A `repld_init.py` in the cwd "
        "is executed into __main__ at boot, for every kernel in this project.",
        epilog=_format_subcommands(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Unix socket path (default: $XDG_RUNTIME_DIR/repld/projects/<slug>/kernel.sock)",
    )
    parser.add_argument(
        "--project",
        metavar="DIR",
        help="Act on DIR's kernel as if run from DIR; before any subcommand "
        "(`repld --project DIR bridge`). Env: REPLD_PROJECT.",
    )
    parser.add_argument(
        "--project-git",
        action="store_true",
        help="--project for this git repo's main checkout, so worktrees share "
        "its kernel. Env: REPLD_PROJECT_GIT=1.",
    )
    parser.add_argument(
        "--no-display",
        action="store_true",
        help="Skip the display thread (headless/CI mode; kernel still runs IPC).",
    )
    args = parser.parse_args(argv)
    if args.socket and paths.project_pinned:
        raise SystemExit(paths.PROJECT_SOCKET_CONFLICT)

    from .kernel import run_kernel

    raise SystemExit(run_kernel(socket_path=args.socket, display=not args.no_display))
