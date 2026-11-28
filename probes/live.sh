#!/usr/bin/env bash
# Probe: disposable Claude Code sessions against the real `repld bridge` of this worktree (through probes/tap.py) and a scratch kernel.
#
# Everything lives under .live.local/live (gitignored) and an isolated tmux
# server; nothing here touches another kernel, pane or session. Each verb is one
# step, so a row in RUNLOG.md is a few of these typed in order.
#
#   live.sh kernel            start the scratch kernel, print pid and socket
#   live.sh cell CODE         run a cell in it from outside any session
#   live.sh tui NAME [K=V..]  an interactive session in tmux window NAME
#   live.sh print NAME PROMPT [K=V..]   claude -p, output to stdout
#   live.sh bg NAME PROMPT [K=V..]      claude --bg
#   live.sh say NAME TEXT     type TEXT and Enter into window NAME
#   live.sh key NAME KEY..    raw tmux keys
#   live.sh see NAME [N]      last N non-blank screen lines
#   live.sh log NAME          the bridge's wire log, one short line per message
#   live.sh down              stop the kernel and the tmux server
#
# K=V pairs become the bridge's environment (REPLD_CODE_MODE=1).
# MCP2_ENV adds K=V words to claude's own environment (CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1).
# MCP2_CLAUDE_ARGS adds flags to a tui launch (--resume ID); MCP2_TOOLS names built-in tools (default none; `-` passes no --tools flag).
set -euo pipefail

WT=$(cd "$(dirname "$0")/.." && pwd)
ROOT=$WT/.live.local/live
PROJ=$ROOT/proj
export TMUX_TMPDIR=$XDG_RUNTIME_DIR/repld-live-tmux
unset TMUX
mkdir -p "$PROJ" "$TMUX_TMPDIR"

# The kernel gets a config and state home of its own: it writes a gist registry and a
# discovery cache there (RUNLOG, Session 1, "Left behind"). XDG_RUNTIME_DIR stays real,
# since the sessions' inbox sockets live under it.
export XDG_CONFIG_HOME=$ROOT/xdg-config XDG_STATE_HOME=$ROOT/xdg-state
repld() { (cd "$PROJ" && uv run --project "$WT" repld --project "$PROJ" "$@"); }
sock() { repld status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["kernel"]["socket_path"])'; }
clean() { env -i HOME="$HOME" USER="$USER" PATH=/usr/bin:/bin TERM=xterm-256color LANG=C.UTF-8 XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" ${MCP2_ENV:-} "$@"; }

config() { # NAME K=V... -> path of an --mcp-config file
  local name=$1; shift
  python3 - "$ROOT/$name.mcp.json" "$WT" "$ROOT/$name.jsonl" "$XDG_CONFIG_HOME" "$XDG_STATE_HOME" "$@" <<'PY'
import json, sys
out, wt, log, config, state, *pairs = sys.argv[1:]
env = {"XDG_CONFIG_HOME": config, "XDG_STATE_HOME": state, **dict(p.split("=", 1) for p in pairs)}
args = [wt + "/probes/tap.py", log, "/usr/bin/uv", "run", "--project", wt, "repld", "bridge"]
json.dump({"mcpServers": {"repld": {"command": "/usr/bin/python3", "args": args, "env": env}}}, open(out, "w"))
print(out)
PY
}

FLAGS=(--model haiku --strict-mcp-config --tools "${MCP2_TOOLS:-}" --allowedTools mcp__repld)
# Code Mode refuses a launch that names --tools at all, so `MCP2_TOOLS=-` leaves the flag out.
[ "${MCP2_TOOLS:-}" = - ] && FLAGS=(--model haiku --strict-mcp-config --allowedTools mcp__repld)

case $1 in
kernel)
  repld start
  repld status | head -3
  ;;
cell) repld exec "$2" ;;
tui)
  name=$2; shift 2
  cfg=$(config "$name" "$@")
  cmd="cd '$PROJ' && env -i HOME='$HOME' USER='$USER' PATH=/usr/bin:/bin TERM=xterm-256color LANG=C.UTF-8 XDG_RUNTIME_DIR='$XDG_RUNTIME_DIR' ${MCP2_ENV:-} /usr/bin/claude ${FLAGS[*]@Q} --mcp-config '$cfg' -n 'live-$name' ${MCP2_CLAUDE_ARGS:-}; echo CLAUDE-EXIT \$?; sleep 600"
  if tmux has-session -t probe 2>/dev/null; then
    tmux new-window -d -t probe -n "$name" "$cmd"
  else
    tmux new-session -d -s probe -n "$name" -x 140 -y 45 "$cmd"
  fi
  ;;
print)
  name=$2 prompt=$3; shift 3
  cfg=$(config "$name" "$@")
  (cd "$PROJ" && clean /usr/bin/claude "${FLAGS[@]}" --mcp-config "$cfg" -p "$prompt" </dev/null)
  ;;
bg)
  name=$2 prompt=$3; shift 3
  cfg=$(config "$name" "$@")
  # The prompt follows -n: after a variadic flag (--mcp-config, --allowedTools) it is read as that flag's value.
  (cd "$PROJ" && clean setsid -w /usr/bin/claude --bg "${FLAGS[@]}" --mcp-config "$cfg" -n "live-$name" "$prompt" </dev/null)
  ;;
say) tmux send-keys -t "probe:$2" -l "$3"; sleep 0.4; tmux send-keys -t "probe:$2" Enter ;;
key) name=$2; shift 2; tmux send-keys -t "probe:$name" "$@" ;;
see) tmux capture-pane -p -J -t "probe:$2" | grep -v '^\s*$' | tail -n "${3:-25}" ;;
log)
  python3 - "$ROOT/$2.jsonl" <<'PY'
import json, sys
for line in open(sys.argv[1]):
    r = json.loads(line)
    m = r["msg"]
    if isinstance(m, dict):
        p = m.get("params") or {}
        if isinstance(p, dict):
            p = {k: v for k, v in p.items() if k != "_meta"}
        brief = m.get("method") or ("result" in m and "result") or ("error" in m and "error") or ""
        body = json.dumps(p or m.get("result") or m.get("error") or (m if not brief else ""))[:230]
    else:
        brief, body = "", str(m)
    print(r["t"][11:23], r["dir"], m.get("id", "") if isinstance(m, dict) else "", brief, body)
PY
  ;;
down)
  tmux kill-server 2>/dev/null || true
  dir=$(dirname "$(sock)")
  repld stop || true
  rm -rf "$dir"
  rmdir "$TMUX_TMPDIR/tmux-$(id -u)" "$TMUX_TMPDIR" 2>/dev/null || true
  ;;
*) sed -n 2,20p "$0" ;;
esac
