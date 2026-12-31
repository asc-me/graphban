#!/usr/bin/env python3
"""Bound the CI Canvas perf bench and clear what a killed job left behind (GRPH-3542).

Two subcommands:

- ``sweep ROOT``: end every process whose working folder is inside ROOT (this runner's own
  work folder) and name each in the log. A process whose folder is elsewhere, such as another
  runner's work folder on the same host, is never touched. Matching is by working folder
  only, never by name.
- ``run --timeout SECONDS -- CMD...``: run CMD in its own session. If it outlives the
  timeout, kill every process the bench started, print a message saying the bench timed
  out, and exit 124. The guard is a child subreaper and records descendants while CMD
  runs, so a browser that moved to its own session is still killed after its worker
  exits and it is reparented. Otherwise exit with CMD's own exit code.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import signal
import subprocess
import sys
import time

TIMED_OUT = 124


def _proc_ids() -> list[int]:
    return [int(n) for n in os.listdir("/proc") if n.isdigit()]


def _ppid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            data = fh.read()
        return int(data.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        return ""


def _starttime(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            data = fh.read()
        return data.rsplit(")", 1)[1].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def _become_subreaper() -> None:
    # Orphans of a dead worker reparent here instead of PID 1, so they stay in our tree.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        err = ctypes.get_errno()
        print(f"warning: PR_SET_CHILD_SUBREAPER failed: {os.strerror(err)}", flush=True)


def descendants(root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for pid in _proc_ids():
        pp = _ppid(pid)
        if pp is not None:
            children.setdefault(pp, []).append(pid)
    out: list[int] = []
    stack = [root]
    while stack:
        for c in children.get(stack.pop(), []):
            out.append(c)
            stack.append(c)
    return out


def _kill(pids: list[int]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive = []
        for pid in pids:
            try:
                os.kill(pid, sig)
                alive.append(pid)
            except (ProcessLookupError, PermissionError):
                pass
        if sig == signal.SIGTERM and alive:
            time.sleep(1)


def sweep(root: str) -> int:
    root = os.path.realpath(root)
    me = {os.getpid()}
    up = os.getppid()
    while up and up not in me:  # never the step's own shell or its ancestors
        me.add(up)
        up = _ppid(up) or 0
    victims = []
    for pid in _proc_ids():
        if pid in me:
            continue
        try:
            cwd = os.path.realpath(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            continue
        if cwd == root or cwd.startswith(root + os.sep):
            victims.append(pid)
            print(f"leftover process {pid} (cwd {cwd}): {_cmdline(pid)[:200]}", flush=True)
    _kill(victims)
    print(f"swept {len(victims)} leftover process(es) under {root}", flush=True)
    return 0


def _remember(owned: dict[int, str]) -> None:
    for pid in descendants(os.getpid()):
        st = _starttime(pid)
        if st is not None:
            owned[pid] = st


def _still_owned(owned: dict[int, str]) -> list[int]:
    live = []
    for pid, st in owned.items():
        if _starttime(pid) == st:
            live.append(pid)
    return live


def _reap_children() -> None:
    while True:
        try:
            waited, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if waited == 0:
            return


def run(timeout: float, cmd: list[str]) -> int:
    _become_subreaper()
    proc = subprocess.Popen(cmd, start_new_session=True)
    owned: dict[int, str] = {}
    deadline = time.monotonic() + timeout
    while True:
        _remember(owned)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            return proc.wait(timeout=min(0.25, remaining))
        except subprocess.TimeoutExpired:
            continue
    _remember(owned)
    tree = sorted(set(_still_owned(owned)) | set(descendants(os.getpid())))
    print(f"::error::Canvas perf bench timed out after {timeout:g}s; "
          f"killing {len(tree)} process(es)", flush=True)
    for pid in tree:
        try:
            os.kill(pid, signal.SIGSTOP)  # freeze so nothing respawns while we kill
        except OSError:
            pass
    _remember(owned)
    tree = sorted(set(tree) | set(_still_owned(owned)) | set(descendants(os.getpid())))
    for pid in tree:
        try:
            os.kill(pid, signal.SIGCONT)
        except OSError:
            pass
    _kill(tree)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    _reap_children()
    return TIMED_OUT


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sweep")
    s.add_argument("root")
    r = sub.add_parser("run")
    r.add_argument("--timeout", type=float, required=True)
    r.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    if a.cmd == "sweep":
        return sweep(a.root)
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not cmd:
        ap.error("run needs a command")
    return run(a.timeout, cmd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
