#!/usr/bin/env python3
"""Probe: run an stdio MCP server and log every line that crosses, both ways.

    tap.py LOG CMD [ARG...]

One JSON object per line in LOG: `t` (UTC), `dir` (`in` from the client, `out`
to it) and `msg`. The server's stderr goes to LOG.stderr. Nothing is changed
on the way through.
"""

import json
import subprocess
import sys
import threading
from datetime import UTC, datetime
from typing import IO

log = open(sys.argv[1], "a", buffering=1)  # noqa: SIM115  # held for the whole relay; the process exit closes it
lock = threading.Lock()


def record(direction: str, line: bytes) -> None:
    """Append one crossing line to the log."""
    try:
        msg = json.loads(line)
    except ValueError:
        msg = line.decode("utf-8", "replace")
    row = {"t": datetime.now(UTC).isoformat(timespec="milliseconds"), "dir": direction}
    with lock:
        log.write(json.dumps({**row, "msg": msg}) + "\n")


def pump(src: IO[bytes], dst: IO[bytes], direction: str) -> None:
    """Copy lines from `src` to `dst`, recording each; close `dst` at EOF."""
    for line in src:
        record(direction, line)
        dst.write(line)
        dst.flush()
    dst.close()


with open(sys.argv[1] + ".stderr", "ab") as err:
    child = subprocess.Popen(
        sys.argv[2:], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err
    )
    assert child.stdin is not None and child.stdout is not None
    threading.Thread(
        target=pump, args=(sys.stdin.buffer, child.stdin, "in"), daemon=True
    ).start()
    pump(child.stdout, sys.stdout.buffer, "out")
    sys.exit(child.wait())
