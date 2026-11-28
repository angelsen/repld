#!/usr/bin/env python3
"""Probe: cut a probes/tap.py wire log down to the rows a RUNLOG row cites.

    trim_log.py NOTE IN.jsonl [IN.jsonl...] > probes/logs/NAME.jsonl

Drops `tools/list`, `resources/*` and discovery traffic, every `tasks/get`
whose answer is still `working`, and each request's `_meta` after a session's
first `tools/call`; cuts a string past 300 characters; replaces runtime paths
(spill files, sockets) with `<path>`. The first line is NOTE.
"""

import json
import re
import sys

SKIP = {"tools/list", "resources/list", "resources/templates/list", "server/discover"}
PATH = re.compile(r"/(?:run/user/\d+|tmp|home)/[^\s\"'\\\]]+")


def clip(value: object) -> object:
    """`value` with every string inside it cut at 300 characters."""
    if isinstance(value, str):
        return value if len(value) <= 300 else value[:300] + f"...({len(value)} chars)"
    if isinstance(value, dict):
        return {k: clip(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clip(v) for v in value]
    return value


print(json.dumps({"note": sys.argv[1]}))


def split_runs(rows: list[dict]) -> list[list[dict]]:
    """`rows` cut where a request id repeats: a reconnected server starts its ids over."""
    runs: list[list[dict]] = [[]]
    seen: set[object] = set()
    for row in rows:
        msg = row["msg"]
        if row["dir"] == "in" and isinstance(msg, dict) and "id" in msg:
            if msg["id"] in seen:
                runs.append([])
                seen = set()
            seen.add(msg["id"])
        runs[-1].append(row)
    return runs


def keep(rows: list[dict], session: str) -> None:
    """Print the rows of one server run that a RUNLOG row would cite."""
    methods = {
        r["msg"]["id"]: r["msg"].get("method")
        for r in rows
        if r["dir"] == "in" and isinstance(r["msg"], dict) and "id" in r["msg"]
    }
    working = {
        r["msg"]["id"]
        for r in rows
        if r["dir"] == "out"
        and isinstance(r["msg"], dict)
        and (r["msg"].get("result") or {}).get("status") == "working"
        and methods.get(r["msg"].get("id")) == "tasks/get"
    }
    seen_meta = False
    for r in rows:
        msg = r["msg"]
        if not isinstance(msg, dict):
            continue
        method = msg.get("method") or methods.get(msg.get("id"))
        if method in SKIP or msg.get("id") in working:
            continue
        params = msg.get("params")
        if r["dir"] == "in" and isinstance(params, dict) and "_meta" in params:
            if seen_meta:
                params.pop("_meta")
            seen_meta = seen_meta or msg.get("method") == "tools/call"
        row = {**r, "msg": clip(msg), "session": session}
        print(PATH.sub("<path>", json.dumps(row)))


for path in sys.argv[2:]:
    with open(path) as f:
        rows = [json.loads(line) for line in f]
    for run in split_runs(rows):
        keep(run, path.rsplit("/", 1)[-1][:-6])
