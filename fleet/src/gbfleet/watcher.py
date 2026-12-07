"""Standing watchers (GRPH-P115 D1): `gbfleet until --on <event>`.

A watcher polls. Each cycle it reads the server's current state and decides from that state
alone, so a network blip or a restart costs one cycle and loses nothing. It has no model in
its loop: it starts `gbfleet until --prd X` as a child process, the same command a person
would type, under the watcher's own project credential.

The one thing kept on the box is a pidfile per started drain. That is not memory of events —
it answers "is a drain for this PRD running right now", which the server cannot see.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, Protocol

from .client import Graphban, ToolFailed
from .service import CONFIG_DIR

PRD_APPROVED = "prd-approved"
EVENTS = (PRD_APPROVED,)

#: The reads a watcher makes, and nothing else.
WATCHER_TOOLS: frozenset[str] = frozenset({"search_items", "get_prd"})

_OPEN = ("backlog", "next", "in_progress", "review", "blocked")


class View(Protocol):
    def prds(self) -> list[dict]:
        """Each PRD with filed tasks: id, status, watcher_opt_in, task_count."""


class ServerView:
    """The server's current state, read through the watcher's own credential."""

    def __init__(self, client: Graphban) -> None:
        self.client = client

    def prds(self) -> list[dict]:
        counts: dict[str, int] = {}
        for status in _OPEN:
            got = self.client.call("search_items", status=status, fields="full", limit=10_000)
            for item in got.get("items") or got.get("results") or []:
                prd = item.get("prd_id")
                if prd:
                    counts[prd] = counts.get(prd, 0) + 1
        out = []
        for prd, count in sorted(counts.items()):
            try:
                got = self.client.call("get_prd", prd_id=prd)
            except ToolFailed:
                continue
            out.append({
                "id": prd,
                "status": got.get("status", ""),
                "watcher_opt_in": bool(got.get("watcher_opt_in")),
                "task_count": count,
            })
        return out


def state_dir(name: str) -> Path:
    return CONFIG_DIR / "watchers" / name


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def drain_running(directory: Path, prd: str) -> bool:
    try:
        return _alive(int((directory / f"{prd}.pid").read_text().strip()))
    except (OSError, ValueError):
        return False


def child_argv(argv: list[str], prd: str) -> list[str]:
    """The watcher's own `until` argv with `--on` swapped for `--prd PRD`."""
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
        elif arg == "--on":
            skip = True
        elif arg.startswith("--on="):
            continue
        else:
            out.append(arg)
    return [*out, "--prd", prd]


def spawn_drain(argv: list[str], directory: Path, prd: str) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    cmd = [sys.argv[0] if Path(sys.argv[0]).name.startswith("gbfleet") else "gbfleet",
           "until", *child_argv(argv, prd)]
    proc = subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL)
    (directory / f"{prd}.pid").write_text(str(proc.pid))
    return proc.pid


def cycle(view: View, *, directory: Path, start: Callable[[str], object],
          log: Callable[[str], None] = print) -> list[str]:
    """One poll. Returns the PRDs a drain was started for."""
    started: list[str] = []
    for prd in view.prds():
        pid = prd["id"]
        if prd.get("status") != "approved":
            log(f"watcher: {pid} skipped: status is {prd.get('status')!r}, not approved")
        elif not prd.get("watcher_opt_in"):
            log(f"watcher: {pid} skipped: not opted in to a standing watcher")
        elif not prd.get("task_count"):
            log(f"watcher: {pid} skipped: no tasks filed")
        elif drain_running(directory, pid):
            log(f"watcher: {pid} skipped: a drain is already running")
        else:
            start(pid)
            log(f"watcher: {pid} started a PRD drain")
            started.append(pid)
    return started
