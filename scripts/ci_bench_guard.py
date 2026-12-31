#!/usr/bin/env python3
"""Bound the CI Canvas perf bench and clear what a killed job left behind (GRPH-3542).

Two subcommands:

- ``sweep ROOT``: end every process whose working folder is inside ROOT (this runner's own
  work folder) and name each in the log. A process whose folder is elsewhere, such as another
  runner's work folder on the same host, is never touched. Matching is by working folder
  only, never by name.
- ``run --timeout SECONDS -- CMD...``: run CMD in its own session. If it outlives the
  timeout, kill its whole process tree (descendants are collected from /proc before the kill,
  so a browser that moved to its own session is still found), print a message saying the
  bench timed out, and exit 124. Otherwise exit with CMD's own exit code.
"""
from __future__ import annotations

import argparse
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


def run(timeout: float, cmd: list[str]) -> int:
    proc = subprocess.Popen(cmd, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    tree = descendants(proc.pid) + [proc.pid]
    print(f"::error::Canvas perf bench timed out after {timeout:g}s; "
          f"killing {len(tree)} process(es)", flush=True)
    try:
        os.killpg(proc.pid, signal.SIGSTOP)  # freeze so nothing respawns while we kill
    except OSError:
        pass
    tree = sorted(set(tree) | set(descendants(proc.pid)))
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
