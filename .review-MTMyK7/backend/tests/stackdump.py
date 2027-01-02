"""Name what a wedged CI shard is doing before its job bound kills it (GRPH-2384).

Backend shards have died at their 15-minute `timeout-minutes` with pytest at 94-98% and no
FAILED line: the per-test pytest-timeout (SIGALRM) never fired, so the wedge is somewhere a
Python-level signal handler does not run. A cancelled job prints nothing about why.

This plugin is OFF unless `GB_STACKDUMP_DIR` is set. When it is, each pytest process (the
xdist controller and every worker) at configure time:

- registers a SIGUSR1 dump to `stacks-<pid>` in that directory, in two parts (GRPH-2391):
  1. a `faulthandler` handler that writes the stack of the thread the signal interrupted.
     It runs in C from the signal handler itself, so it answers even when the interpreter
     is stuck in C code or a lock;
  2. chained after it, a Python-level handler that writes EVERY thread's stack. It runs on
     the main thread between bytecodes, holding the GIL, so no other thread can push, pop
     or free a frame or a thread state while it walks them.
  Never `faulthandler.register(..., all_threads=True)`: that walks every other thread from
  inside the signal handler, without the GIL, while those threads keep running. One dump
  of a process that is starting or ending threads (a TestClient request does) segfaults
  it, and the CI watchdog turned a slow but passing shard red as "worker 'gwN' crashed";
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
    # Python's handler first, then faulthandler chained in front of it: the signal runs the
    # C dump at once and then trips the Python one for the main thread's next bytecode.
    signal.signal(signal.SIGUSR1, _dump_all_threads)
    faulthandler.register(signal.SIGUSR1, file=stacks, all_threads=False, chain=True)
    return True


def pytest_unconfigure(config):
    """Ignore SIGUSR1 from here to exit (GRPH-2391).

    Interpreter shutdown resets a handler Python installed to the default action, which
    ends the process: a dump landing on a worker that has run its last test would kill it
    on its way out. SIG_IGN survives shutdown; the handlers are no use past this point.
    """
    if "stacks" not in _files:
        return
    faulthandler.unregister(signal.SIGUSR1)
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)


def _dump_all_threads(signum, frame):
    """Every thread's stack, written with the GIL held (see the module docstring)."""
    stacks = _files.get("stacks")
    if stacks is None:
        return
    try:
        stacks.write("--- all threads, taken holding the GIL:\n")
        stacks.flush()
        faulthandler.dump_traceback(file=stacks, all_threads=True)
    except Exception:
        pass    # a dump must never be what ends the test it was asked to describe


def pytest_runtest_logstart(nodeid, location):
    current = _files.get("current")
    if current is None:
        return
    current.seek(0)
    current.truncate()
    current.write(nodeid + "\n")
    current.flush()
