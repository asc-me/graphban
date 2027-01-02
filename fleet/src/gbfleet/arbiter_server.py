"""`gbfleet until --on ruling-wanted --all-projects`: one arbiter watcher for the whole server
(GRPH-3431, P163 "One watcher for every project").

Each cycle: record the children that ended, report that the watcher is running, read
`GET /api/arbiter/wanted`, then go down the list in the order given and ask
`POST /api/arbiter/starts` for each question until the server says its limit is reached. The
server chooses the order, the limit and the model; the command line names none of them. A start
hands back the seat and the child's key, so there is no agent registration and no
`mint_enrolment` here. The child is started with `watcher.spawn_arbiter`, reaped and recorded by
`watcher.reap_arbiters`, so a restarted watcher finds the children it had running.
"""
from __future__ import annotations

import socket
import time
from pathlib import Path
from typing import Callable

from . import negotiator, watcher as watcher_mod
from .client import Graphban, ObservationRefused, ToolFailed

#: The rules a 409 can name that hold for every question, not only the one asked: asking the
#: next question would be refused the same way.
STOP_RULES = ("arbiter.at_start_limit", "arbiter.model_not_chosen",
              "arbiter.model_below_frontier")


class ServerArbiterView:
    """`watcher.ArbiterView` for the whole server: tries are recorded by question id."""

    def __init__(self, client: Graphban) -> None:
        self.client = client

    def arbiter(self) -> dict | None:  # unused: this form reads the wanted list itself
        return None

    def record(self, *, wait: str, model: str, ended: str, detail: str,
               question_version: str = "", harness: str = "", seat: str = "",
               reset_at: str = "") -> dict:
        return self.client.post_arbiter_server_try(
            wait=wait, model=model, harness=harness, ended=ended, detail=detail,
            question_version=question_version, seat=seat, reset_at=reset_at)


def _stop_rule(exc: ObservationRefused) -> str:
    return next((r for r in STOP_RULES if r in (exc.body or "")), "")


def cycle(client: Graphban, view: ServerArbiterView, *, directory: Path, server: str,
          watcher_key: str, template: list[str], binary: str | None, every: int,
          machine: str, last_model: str = "",
          log: Callable[[str], None] = print,
          now: Callable[[], float] = time.time,
          kill: Callable[[int, str | None], None] = watcher_mod.stop_arbiter,
          command_for: Callable[[str, str | None], list[str]] | None = None) -> tuple[list[str], str]:
    """One cycle. Returns the questions started and the model the server named (or the last
    one when the list could not be read)."""
    from .adapters import AdapterError

    command_for = command_for or (lambda lane, b: watcher_mod.answer_command(
        lane, b, event=watcher_mod.RULING_WANTED))
    directory.mkdir(parents=True, exist_ok=True)
    for wait in watcher_mod.reap_arbiters(view, directory, now=now, kill=kill,
                                         log=log, read_exit=True):
        (directory / f"arbiter-{wait}{watcher_mod.ATTEMPT}").unlink(missing_ok=True)
    negotiator.reap(client, directory, now=now, kill=kill, log=log)
    try:
        client.put_arbiter_watcher(machine=machine, model=last_model, check_every_seconds=every)
    except (OSError, ToolFailed, ObservationRefused) as exc:
        log(f"watcher: could not report that it is running: {exc}")
    try:
        got = client.get_arbiter_wanted()
    except ObservationRefused as exc:
        if exc.status == 404:
            watcher_mod._log_once(
                directory, "no-arbiter-route",
                "watcher: this server has no /api/arbiter (it is older than the whole-server "
                "arbiter, GRPH-3427); starting no arbiter. Use --project for the per-project "
                "watcher, or upgrade the server", log)
        else:
            log(f"watcher: could not read the wanted list: {exc}")
        return [], last_model
    watcher_mod._unsay(directory, "no-arbiter-route")
    model = str(got.get("model") or "")
    lane = model if ":" in model else ""
    started: list[str] = []
    for row in got.get("wanted") or []:
        wait = str((row or {}).get("question") or "")
        if not wait:
            continue
        if watcher_mod._arbiter_files(directory, wait)[0].exists():
            log(f"watcher: {wait} skipped: its arbiter is still running")
            continue
        if not lane:
            watcher_mod._log_once(
                directory, "no-model",
                "watcher: the server has no arbiter model chosen (or one this watcher cannot "
                "read); starting no child until a server admin chooses one", log)
            break
        watcher_mod._unsay(directory, "no-model")
        version = str(row.get("question_version") or "")
        harness, _, mname = lane.partition(":")
        try:
            begun = client.post_arbiter_start(
                question=wait, question_version=version, machine=machine, model=mname,
                harness=harness)
        except ObservationRefused as exc:
            if exc.status == 409:
                # Not now. Nothing was recorded, no try was used: look again next cycle.
                watcher_mod._log_once(directory, f"409-{wait}",
                                      f"watcher: {wait}: the server said not now ({exc})", log)
                if _stop_rule(exc):
                    break
                continue
            log(f"watcher: {wait} could not start an arbiter: {exc}")
            continue
        watcher_mod._unsay(directory, f"409-{wait}")
        code, seat_id, key = (str(begun.get("enrolment_code") or ""),
                              str(begun.get("seat_id") or ""), str(begun.get("key") or ""))
        run_lane = str(begun.get("model") or lane)
        run_lane = run_lane if ":" in run_lane else lane
        n = len(row.get("tries") or []) + 1
        try:
            acommand = None
            if not template:
                try:
                    acommand = command_for(run_lane, binary)
                except AdapterError as exc:
                    raise OSError(str(exc)) from exc
            watcher_mod.spawn_arbiter(
                template, directory, wait, acommand, code=code, seat_id=seat_id, key=key,
                server=server, watcher_key=watcher_key, adapter=run_lane,
                model=run_lane.partition(":")[2] or run_lane, n=n, question_version=version,
                search=row.get("standards") is True, now=now)
        except (OSError, ValueError) as exc:
            # The server recorded the start. Without an ending it waits 20 minutes for nothing.
            log(f"watcher: {wait}'s arbiter could not be spawned: {exc}")
            try:
                view.record(wait=wait, model=run_lane.partition(":")[2], ended="failed_to_start",
                            detail=f"the watcher could not spawn the child: {exc}"[:500],
                            question_version=version, harness=run_lane.partition(":")[0],
                            seat=seat_id)
            except (OSError, ToolFailed, ObservationRefused) as why:
                log(f"watcher: {wait}'s failed start was not recorded: {why}")
            continue
        # POST /starts writes an ArbiterStart row for the running limit; `working_state`
        # still reads `decision.arbiter_working`, which only `ended=started` sets (GRPH-3351).
        watcher_mod._report_start(view, directory, wait, version, log)
        log(f"watcher: {wait} started arbiter try {n}")
        started.append(wait)
    # GRPH-3676: the contract agents, after the arbiter's questions.
    started += negotiator.start_turns(
        client, directory=directory, server=server, watcher_key=watcher_key, template=template,
        binary=binary, machine=machine, log=log, now=now, command_for=command_for)
    return started, model or last_model


def _running(directory: Path) -> bool:
    import json

    if negotiator.running(directory):
        return True
    for path in directory.glob(f"*{watcher_mod.ARBITER}"):
        try:
            rec = json.loads(path.read_text())
            if watcher_mod._ours(int(rec.get("pid") or 0), rec.get("token") or None):
                return True
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        return True  # an ended child still owes its record
    return False


def run(client: Graphban, *, directory: Path, server: str, watcher_key: str,
        template: list[str], binary: str | None, every: int,
        log: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep) -> int:
    """Cycle until nothing is running and nothing was started, as the other watchers do: the
    service manager restarts it, and a child must not outlive the watcher's cgroup."""
    view = ServerArbiterView(client)
    machine = socket.gethostname()
    model = ""
    while True:
        started, model = cycle(client, view, directory=directory, server=server,
                               watcher_key=watcher_key, template=template, binary=binary,
                               every=every, machine=machine, last_model=model, log=log)
        if not started and not _running(directory):
            return 0
        sleep(every)
