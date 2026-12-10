"""Name what a wedged CI shard is doing before its job bound kills it (GRPH-2384).

Backend shards have died at their 15-minute `timeout-minutes` with pytest at 94-98% and no
FAILED line: the per-test pytest-timeout (SIGALRM) never fired, so the wedge is somewhere a
Python-level signal handler does not run. A cancelled job prints nothing about why.

This plugin is OFF unless `GB_STACKDUMP_DIR` is set. When it is, each pytest process (the
xdist controller and every worker) at configure time:

- registers a `faulthandler` handler for SIGUSR1 that writes every thread's stack to
  `stacks-<pid>` in that directory. faulthandler runs in C from the signal handler itself,
  so it answers even when the interpreter's main thread is stuck in C code or a lock;
- keeps `current-<pid>` holding the nodeid of the test this process is running.

The CI step's watchdog (`scripts/stackdump_watchdog.sh`) finds the processes by their
`stacks-<pid>` files, sends each SIGUSR1 a few minutes before the job bound, and prints
both files into the job log.

Unset, nothing is registered and nothing is written — a SIGUSR1 then has its default
action, as it always had.
"""
from __future__ import annotations

import faulthandler
import os
import signal

ENV_DIR = "GB_STACKDUMP_DIR"

# Held open for the life of the process: faulthandler writes to the file descriptor from a
# signal handler, so it must stay valid; `current` is rewritten in place per test.
_files: dict[str, object] = {}


def pytest_configure(config):
    install()


def install() -> bool:
    """Register the SIGUSR1 dump if `GB_STACKDUMP_DIR` is set. Idempotent."""
    directory = os.environ.get(ENV_DIR)
    if not directory or not hasattr(signal, "SIGUSR1") or "stacks" in _files:
        return False
    os.makedirs(directory, exist_ok=True)
    pid = os.getpid()
    stacks = open(os.path.join(directory, f"stacks-{pid}"), "w")
    current = open(os.path.join(directory, f"current-{pid}"), "w")
    _files["stacks"] = stacks
    _files["current"] = current
    faulthandler.register(signal.SIGUSR1, file=stacks, all_threads=True)
    return True


def pytest_runtest_logstart(nodeid, location):
    current = _files.get("current")
    if current is None:
        return
    current.seek(0)
    current.truncate()
    current.write(nodeid + "\n")
    current.flush()
