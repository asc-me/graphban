"""`gbfleet until --on prd-approved`: every approved, opted-in PRD on ONE drain record the
watcher owns, drained by one `until --drain` child (GRPH-2729, was one drain per PRD)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import subprocess
import sys

from gbfleet import watcher
from gbfleet.client import ProtocolError, ToolFailed

#: The record a prd-approved watcher owns: deterministic per event, found again after a restart.
REC = watcher.drain_record_name(watcher.PRD_APPROVED)


class FakeView:
    def __init__(self, *prds: dict) -> None:
        self._prds = list(prds)

    def prds(self) -> list[dict]:
        return self._prds


def _prd(pid="GRPH-P1", status="approved", opt=True, tasks=3) -> dict:
    return {"id": pid, "status": status, "watcher_opt_in": opt, "task_count": tasks}


class FakeRecord:
    """The watcher's one drain record, in memory, with the server's refusals on demand."""

    def __init__(self, *prds: str, name: str = REC) -> None:
        self.name = name
        self._prds = list(prds)
        self.unreadable = False
        self.refuse_add = ""
        self.refuse_remove = ""
        self.added: list[str] = []
        self.removed: list[str] = []

    def prds(self) -> list[str] | None:
        return None if self.unreadable else list(self._prds)

    def add(self, prd: str) -> None:
        if self.refuse_add:
            raise ToolFailed("add_to_drain", "validation", self.refuse_add)
        self.added.append(prd)
        if prd not in self._prds:
            self._prds.append(prd)

    def remove(self, prd: str) -> None:
        if self.refuse_remove:
            raise ToolFailed("remove_from_drain", "validation", self.refuse_remove)
        self.removed.append(prd)
        self._prds = [p for p in self._prds if p != prd]


def _run(view, tmp_path, started, logs, record=None, **kw):
    record = record if record is not None else FakeRecord()

    def start(rec, merge_prds=()):
        started.append(rec)
        (tmp_path / f"{rec}.pid").write_text(str(os.getpid()))  # a live pid
    return watcher.cycle(view, directory=tmp_path, start=start, record=record,
                         log=logs.append, **kw)


# ---- the acceptance: two approved PRDs drained together (GRPH-2729) ----------------------------

def test_two_approved_prds_share_one_record_and_one_drain(tmp_path):
    """Sabotage: go back to one `until --prd` per PRD — B waits on 'one until per clone'
    while A drains, and this test goes red."""
    started, logs = [], []
    record = FakeRecord()
    view = FakeView(_prd("A"), _prd("B"))
    assert _run(view, tmp_path, started, logs, record) == ["A", "B"]
    assert record.prds() == ["A", "B"]
    assert started == [REC]  # ONE child for both, under the record's name
    assert any(f"started drain {REC} for A, B" in line for line in logs)
    assert not any("one until per clone" in line for line in logs)


def test_a_second_cycle_starts_nothing_while_the_shared_drain_runs(tmp_path):
    started, logs = [], []
    record = FakeRecord()
    view = FakeView(_prd("A"), _prd("B"))
    assert _run(view, tmp_path, started, logs, record) == ["A", "B"]
    assert _run(view, tmp_path, started, logs, record) == []
    assert started == [REC]
    assert any("already running" in line and "re-reads its record" in line for line in logs)


def test_a_prd_approved_later_joins_the_running_drains_record_without_a_second_child(tmp_path):
    """The running child re-reads the record each cycle: the watcher only writes it."""
    started, logs = [], []
    record = FakeRecord()
    assert _run(FakeView(_prd("A")), tmp_path, started, logs, record) == ["A"]
    got = _run(FakeView(_prd("A"), _prd("B")), tmp_path, started, logs, record)
    assert got == ["B"]
    assert record.prds() == ["A", "B"]
    assert started == [REC]  # no restart, no second `until`
    assert any(f"B added to drain {REC}" in line for line in logs)


def test_dead_drain_is_started_again(tmp_path):
    (tmp_path / f"{REC}.pid").write_text("999999999")
    started: list[str] = []
    assert _run(FakeView(_prd()), tmp_path, started, []) == ["GRPH-P1"]
    assert started == [REC]


def test_not_opted_in_not_approved_or_no_tasks_start_nothing_and_say_why(tmp_path):
    started, logs = [], []
    record = FakeRecord()
    view = FakeView(_prd("A", opt=False), _prd("B", status="draft"), _prd("C", tasks=0))
    assert _run(view, tmp_path, started, logs, record) == []
    assert started == [] and record.prds() == []
    text = "\n".join(logs)
    assert "A skipped: not opted in" in text
    assert "B skipped: status is 'draft'" in text
    assert "C skipped: no tasks filed" in text


# ---- opt-out: taken off the record on the next cycle, children left to finish ------------------

def test_a_prd_a_person_turned_off_is_taken_off_the_record_and_its_children_finish(tmp_path):
    record = FakeRecord("A", "B")
    (tmp_path / f"{REC}.pid").write_text(str(os.getpid()))  # the shared drain is running
    started, logs = [], []
    off = {**_prd("B", opt=False), "watcher_opt_in_source": watcher.OPT_IN_SOURCE_PERSON}
    got = _run(FakeView(_prd("A"), off), tmp_path, started, logs, record)
    assert got == []
    assert record.prds() == ["A"] and record.removed == ["B"]
    assert started == []  # the running child is not restarted...
    assert (tmp_path / f"{REC}.pid").read_text() == str(os.getpid())  # ...nor killed
    assert any(f"B taken off drain {REC}; its running children finish" in line for line in logs)


def test_a_prd_no_longer_approved_is_taken_off_the_record(tmp_path):
    record = FakeRecord("A", "B")
    started, logs = [], []
    got = _run(FakeView(_prd("A"), _prd("B", status="closed")), tmp_path, started, logs, record)
    assert got == []
    assert record.prds() == ["A"] and record.removed == ["B"]
    assert started == [REC]  # A still drains


def test_a_prd_with_no_tasks_is_left_to_the_drains_own_scope_pass(tmp_path):
    record = FakeRecord("A")
    started, logs = [], []
    assert _run(FakeView(_prd("A", tasks=0)), tmp_path, started, logs, record) == []
    assert record.prds() == ["A"] and record.removed == []
    assert started == []
    assert any("no tasks filed" in line for line in logs)


def test_an_unreadable_record_takes_nothing_off_on_a_guess(tmp_path):
    """An unread record is not an empty one: nothing is removed, and the cycle says so."""
    record = FakeRecord("A", "B")
    record.unreadable = True
    started, logs = [], []
    _run(FakeView(_prd("A")), tmp_path, started, logs, record)
    assert record.removed == []
    assert any(f"could not read its drain record {REC!r}" in line for line in logs)


def test_a_refused_remove_is_logged_and_asked_again_next_cycle(tmp_path):
    record = FakeRecord("A", "B")
    record.refuse_remove = "remove_from_drain: internal: down"
    logs = []
    view = FakeView(_prd("A"), _prd("B", status="closed"))
    _run(view, tmp_path, [], logs, record)
    assert any("B could not be taken off drain" in line for line in logs)
    record.refuse_remove = ""
    logs.clear()
    _run(view, tmp_path, [], logs, record)
    assert record.prds() == ["A"]


# ---- a refused add is never silent, and never starts an empty drain ----------------------------

def test_a_refused_add_posts_a_notice_and_starts_nothing_when_no_eligible_prd_is_on_record(
        tmp_path):
    record = FakeRecord()
    record.refuse_add = "A is already in drain 'other'; a prd can be in one drain only"
    notices, started, logs = [], [], []
    got = _run(FakeView(_prd("A")), tmp_path, started, logs, record,
               notify=lambda p, why: notices.append((p, why)))
    assert got == [] and started == []
    assert notices == [("A", "add_to_drain: validation: " + record.refuse_add)]
    assert any("A refused by the server" in line for line in logs)


def test_a_refused_add_does_not_stop_the_prds_already_on_the_record(tmp_path):
    record = FakeRecord("A")
    record.refuse_add = "B is draft, not approved"
    notices, started, logs = [], [], []
    got = _run(FakeView(_prd("A"), _prd("B")), tmp_path, started, logs, record,
               notify=lambda p, why: notices.append((p, why)))
    assert got == []  # B's add refused; A was already on the record
    assert [p for p, _ in notices] == ["B"]
    assert started == [REC]  # A drains regardless


# ---- one `until` per clone (lock.py holds the repository) --------------------------------------

def test_a_clone_held_by_another_supervisor_starts_nothing_and_says_so(tmp_path, git_repo):
    from gbfleet.lock import hold

    started, logs = [], []
    record = FakeRecord()
    with hold(git_repo):
        reason = watcher.clone_busy(git_repo, tmp_path)
        assert reason and "another supervisor holds this clone" in reason
        got = watcher.cycle(FakeView(_prd()), directory=tmp_path, start=started.append,
                            record=record, log=logs.append,
                            busy=lambda: watcher.clone_busy(git_repo, tmp_path))
    # The record is kept in step even while the clone is busy; only the START waits.
    assert got == ["GRPH-P1"] and record.prds() == ["GRPH-P1"]
    assert started == []
    assert any("waiting: one until per clone, and another supervisor holds this clone" in line
               for line in logs)
    assert watcher.clone_busy(git_repo, tmp_path) is None


def test_clone_busy_names_this_watchers_running_drain(tmp_path):
    (tmp_path / f"{REC}.pid").write_text(str(os.getpid()))
    reason = watcher.clone_busy(tmp_path, tmp_path)
    assert reason == f"this watcher's drain for {REC} is still running"


def test_the_gate_holds_the_start_but_not_the_record(tmp_path):
    record = FakeRecord()
    started, logs = [], []
    got = _run(FakeView(_prd()), tmp_path, started, logs, record,
               gate=lambda: "spend cap reached")
    assert got == ["GRPH-P1"] and record.prds() == ["GRPH-P1"]
    assert started == []
    assert any("waiting: spend cap reached" in line for line in logs)


# ---- the child's argv: `--drain RECORD`, one shared wave, per-PRD merge ------------------------

def test_child_argv_swaps_on_for_the_shared_drain():
    argv = ["--repo", "/r", "--on", "prd-approved", "--server", "http://s", "--adapter", "claude"]
    assert watcher.child_argv(argv, REC) == [
        "--repo", "/r", "--server", "http://s", "--adapter", "claude",
        "--merge", "--follow-watcher-merge",
        "--max-children", "standing", "--drain", REC, "--wave", "watch-prd-approved-shared"]
    assert watcher.child_argv(["--on=prd-approved", "--repo", "/r", "--wave=mine"], REC) == [
        "--repo", "/r", "--merge", "--follow-watcher-merge",
        "--max-children", "standing", "--drain", REC, "--wave", "watch-prd-approved-shared"]


def test_the_record_name_is_the_wave_tag_without_the_dash():
    assert REC == "watch-prd-approved"
    assert watcher.drain_record_name(watcher.PRD_APPROVED) == watcher.wave_tag(
        watcher.PRD_APPROVED).rstrip("-")


def test_spawn_drain_records_a_live_pid(tmp_path, monkeypatch):
    seen = {}

    class P:
        pid = os.getpid()

    monkeypatch.setattr(watcher, "Popen", lambda cmd, **kw: seen.update(cmd=cmd) or P())
    watcher.spawn_drain(["--on", "prd-approved", "--repo", "/r"], tmp_path, REC)
    assert seen["cmd"][1:] == ["until", "--repo", "/r",
                               "--merge", "--follow-watcher-merge",
                               "--max-children", "standing",
                               "--drain", REC, "--wave", "watch-prd-approved-shared"]
    assert watcher.drain_running(tmp_path, REC)


def test_a_spawned_drain_does_not_inherit_the_watchers_service_name(tmp_path, monkeypatch):
    """GRPH-2336: a drain started by a watcher running as a `gbfleet service` must not read the
    watcher's service name as its own, or quieting its PRD would boot the watcher out."""
    # The stub is a Python script run through this interpreter, not a `#!/bin/sh` file: Windows
    # cannot exec a shebang script. The real `spawn_drain` still builds the command and the env;
    # only the executable at cmd[0] is swapped for the interpreter running the stub.
    stub = tmp_path / "gbfleet-stub.py"
    dump = tmp_path / "env.txt"
    stub.write_text(
        "import os, sys\n"
        "open(sys.argv[1], 'w').write('\\n'.join(os.environ))\n")
    monkeypatch.setattr(watcher.sys, "argv", [str(stub)])
    real_popen = watcher.Popen
    commands = []

    def popen(cmd, **kw):
        commands.append(cmd)
        return real_popen([sys.executable, cmd[0], str(dump)], **kw)

    monkeypatch.setattr(watcher, "Popen", popen)
    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "gbfleet-watch-prd")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "300")
    monkeypatch.setenv("GBFLEET_KEPT", "yes")
    proc = watcher.spawn_drain(["--on", "prd-approved", "--repo", "/r"], tmp_path / "d", "P")
    assert proc.wait(timeout=10) == 0
    assert commands[0][0] == str(stub) and commands[0][1] == "until"
    names = set(dump.read_text().splitlines())
    assert "GBFLEET_SERVICE_NAME" not in names
    assert "GBFLEET_SERVICE_EVERY" not in names
    assert "GBFLEET_KEPT" in names


def test_every_watcher_child_runs_without_the_service_env(tmp_path, monkeypatch):
    """The answer, unstick and reviewer children go through the same environment."""
    envs = []

    class P:
        pid = os.getpid()

    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "gbfleet-watch")
    monkeypatch.setattr(watcher, "Popen", lambda cmd, **kw: envs.append(kw["env"]) or P())
    watcher.spawn_answer([], tmp_path, "W-1", ["claude"])
    watcher.spawn_unstick([], tmp_path, "drain", "reason", "CODE", command=["claude"])
    watcher.spawn_reviewer([], tmp_path, "GRPH-1", "CODE")
    assert len(envs) == 3
    assert all("GBFLEET_SERVICE_NAME" not in env for env in envs)


# ---- the watcher outlives its drains (systemd KillMode=control-group) --------------------------

class FakeProc:
    pid = 999999999
    def __init__(self, polls_alive: int) -> None:
        self.left = polls_alive

    def poll(self):
        if self.left > 0:
            self.left -= 1
            return None
        return 0


def test_watch_does_not_return_while_a_started_drain_runs(tmp_path):
    """Returning would end the service's main process and systemd would kill the drain with
    the cgroup. The watcher keeps cycling every `every` seconds until its drain exits."""
    proc = FakeProc(polls_alive=3)
    sleeps: list[float] = []
    starts: list[str] = []

    def start(rec, merge_prds=()):
        starts.append(rec)
        (tmp_path / f"{rec}.pid").write_text(str(os.getpid()))  # live: later cycles skip it
        return proc

    sleep = sleeps.append

    watcher.watch(FakeView(_prd()), directory=tmp_path, start=start, every=7,
                  record=FakeRecord(), log=lambda _l: None, sleep=sleep)
    assert sleeps == [7, 7, 7]
    assert proc.left == 0
    assert starts == [REC]


def test_watch_returns_at_once_when_it_started_nothing(tmp_path):
    sleeps: list[float] = []
    watcher.watch(FakeView(_prd(opt=False)), directory=tmp_path,
                  start=lambda rec, merge_prds=(): FakeProc(5), every=7,
                  record=FakeRecord(), log=lambda _l: None, sleep=sleeps.append)
    assert sleeps == []


def test_a_prd_approved_watch_without_a_record_is_refused_not_a_nameless_drain(tmp_path):
    with pytest.raises(ValueError, match="record"):
        watcher.watch(FakeView(_prd()), directory=tmp_path,
                      start=lambda rec, merge_prds=(): FakeProc(0), every=1,
                      log=lambda _l: None, sleep=lambda _s: None)


def test_a_zombie_drain_is_not_running(tmp_path):
    proc = subprocess.Popen(["true"])
    import time
    deadline = time.time() + 5
    from gbfleet.hostos import pid_is_zombie
    while not pid_is_zombie(proc.pid) and time.time() < deadline:
        time.sleep(0.02)
    (tmp_path / "Z.pid").write_text(str(proc.pid))
    assert not watcher.drain_running(tmp_path, "Z")
    proc.wait()


# ---- per-PRD merge opt-in inside the shared drain (GRPH-2729) ----------------------------------

def test_cycle_starts_one_drain_without_freezing_the_merge_set(tmp_path):
    """The spawn does not take the opt-in this cycle happens to see. A and C chose merge
    and B did not; the child re-reads that, so start is handed the record alone."""
    seen = []

    def start(*args):
        seen.append(args)

    view = FakeView({**_prd("A"), "watcher_merge": True}, _prd("B"),
                    {**_prd("C"), "watcher_merge": True})
    watcher.cycle(view, directory=tmp_path, start=start, record=FakeRecord(),
                  log=lambda _l: None)
    assert seen == [(REC,)]


def test_cycle_with_no_merge_prd_still_starts_the_drain(tmp_path):
    """No PRD has watcher_merge yet. The child is still started, so one that opts in
    later is landed — a drain with no --merge at all never would be."""
    seen = []

    def start(*args):
        seen.append(args)

    watcher.cycle(FakeView(_prd("A")), directory=tmp_path, start=start, record=FakeRecord(),
                  log=lambda _l: None)
    assert seen == [(REC,)]


def test_watch_starts_the_shared_drain_once(tmp_path):
    seen = []

    def start(*args):
        seen.append(args)
        return FakeProc(polls_alive=0)

    watcher.watch(FakeView({**_prd("A"), "watcher_merge": True}, _prd("B")),
                  directory=tmp_path, start=start, every=1, record=FakeRecord(),
                  log=lambda _l: None, sleep=lambda _s: None)
    assert seen == [(REC,)]


def test_watcher_drain_follows_watcher_merge_instead_of_a_frozen_list():
    """The installer's --merge is dropped. The child always re-reads, even when this
    cycle's eligible PRDs have not opted in: a frozen list would miss a later opt-in."""
    argv = ["--on", "prd-approved", "--merge", "--repo", "/r"]
    out = watcher.child_argv(argv, REC)
    assert out[out.index("--merge"):out.index("--merge") + 2] == [
        "--merge", "--follow-watcher-merge"]
    assert "--prd-merge" not in out
    assert watcher.child_argv(["--on", "prd-approved"], REC).count("--merge") == 1


def test_watcher_drain_drops_an_abbreviated_merge_too():
    """argparse allow_abbrev is on for `until`: `--merg` / `--me` are the installer's
    --merge and are dropped. The child still carries the explicit live flags."""
    from gbfleet.cli import build_parser
    for flag in ("--merg", "--mer", "--me"):
        argv = ["--on", "prd-approved", flag, "--server", "s", "--adapter", "claude", "--repo", "/r"]
        child = watcher.child_argv(argv, REC)
        assert flag not in child
        parsed = build_parser().parse_args(["until", *child])
        assert parsed.merge is True and parsed.follow_watcher_merge is True
        assert parsed.merge_prds == ""
    assert watcher.child_argv(["--on", "prd-approved", "--merg"], REC).count("--merge") == 1


def test_watcher_drain_drops_the_installers_prd_merge():
    """The installer's own `--prd-merge` is not the PRD owners' choice; it is dropped.
    The child follows watcher_merge live instead of rebuilding that frozen list."""
    argv = ["--on", "prd-approved", "--merge", "--prd-merge", "X", "--repo", "/r"]
    child = watcher.child_argv(argv, REC)
    assert "--prd-merge" not in child and "X" not in child
    assert "--follow-watcher-merge" in child
    assert child.count("--merge") == 1


def test_child_argv_drops_abbreviated_on_cap_and_wave():
    argv = ["--on", "prd-approved", "--ca", "5", "--wav", "mine", "--repo", "/r"]
    assert watcher.child_argv(argv, REC) == [
        "--repo", "/r", "--merge", "--follow-watcher-merge",
        "--max-children", "standing", "--drain", REC, "--wave", "watch-prd-approved-shared"]


@pytest.mark.parametrize("argv,needle", [
    (["--prd", "P1", "--merge", "--prd-merge", "P1"], "--drain"),
    (["--drain", "main", "--prd-merge", "P1"], "--merge"),
    (["--prd", "P1", "--merge", "--follow-watcher-merge"], "--drain"),
    (["--drain", "main", "--follow-watcher-merge"], "--merge"),
    (["--drain", "main", "--merge", "--prd-merge", "P1", "--follow-watcher-merge"],
     "frozen --prd-merge"),
])
def test_prd_merge_is_refused_without_drain_or_merge(argv, needle, monkeypatch, capsys):
    from gbfleet import cli

    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    code = cli.main(["until", *argv, "--server", "http://graphban.invalid",
                     "--adapter", "claude", "--repo", "/r"])
    assert code == 2
    assert needle in capsys.readouterr().err


def test_prd_merge_parses_and_merg_stays_an_abbreviation_of_merge():
    from gbfleet.cli import build_parser

    base = ["--server", "http://s", "--adapter", "claude"]
    args = build_parser().parse_args(["until", "--drain", "main", "--merge",
                                      "--prd-merge", "A,B", *base])
    assert args.merge_prds == "A,B" and args.merge is True
    assert args.follow_watcher_merge is False
    live = build_parser().parse_args(["until", "--drain", "main", "--merge",
                                      "--follow-watcher-merge", *base])
    assert live.follow_watcher_merge is True and live.merge_prds == ""
    assert build_parser().parse_args(["until", "--drain", "main", "--merg", *base]).merge is True
    assert watcher.until_option("--merg") == "--merge"
    assert watcher.until_option("--follow-watcher-merge") == "--follow-watcher-merge"


# ---- ServerRecord: the record through the watcher's own credential -----------------------------

class RecClient:
    def __init__(self, drains=None, off=()):
        self.calls: list[tuple[str, dict]] = []
        self.drains = drains
        self.off = list(off)

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "fleet_status":
            if self.drains is None:
                raise ToolFailed("fleet_status", "internal", "down")
            return {"agents": [], "drains": self.drains}
        if tool == "register_agent":
            return {"agent_id": "GRPH-AW", "tools_off_limits": self.off}
        return {}


def _record_row(*scopes, name=REC):
    return {"id": f"drn_{name}", "name": name,
            "scopes": [{"scope": s, "kind": "line" if s.startswith("GRPH-L") else "prd"}
                       for s in scopes]}


def test_server_record_reads_its_prd_scopes_by_name_or_id():
    row = _record_row("A", "GRPH-L1", "B")
    for ref in (REC, f"drn_{REC}"):
        client = RecClient(drains=[row])
        assert watcher.ServerRecord(client, ref, label="w").prds() == ["A", "B"]


def test_server_record_an_unreadable_record_is_none_not_empty():
    assert watcher.ServerRecord(RecClient(drains=None), REC, label="w").prds() is None

    class Revoked:
        def call(self, tool, **kw):
            raise ProtocolError("http://s/api/mcp: HTTP 401: invalid api key")
    assert watcher.ServerRecord(Revoked(), REC, label="w").prds() is None

    class NoDrains:
        def call(self, tool, **kw):
            return {"agents": []}  # a server that keeps no drain records
    assert watcher.ServerRecord(NoDrains(), REC, label="w").prds() is None


def test_server_record_a_record_that_does_not_exist_yet_is_empty():
    assert watcher.ServerRecord(RecClient(drains=[]), REC, label="w").prds() == []
    assert watcher.ServerRecord(RecClient(drains=[_record_row("A", name="other")]),
                                REC, label="w").prds() == []


def test_server_record_registers_a_planner_once_and_writes_with_that_identity():
    client = RecClient(drains=[])
    record = watcher.ServerRecord(client, REC, label="w")
    record.add("A")
    record.add("B")
    record.remove("B")
    regs = [kw for t, kw in client.calls if t == "register_agent"]
    assert len(regs) == 1 and regs[0]["role_hint"] == "planner"
    writes = [(t, kw) for t, kw in client.calls if t in ("add_to_drain", "remove_from_drain")]
    assert [(t, kw["drain"], kw["scope"], kw["agent_id"]) for t, kw in writes] == [
        ("add_to_drain", REC, "A", "GRPH-AW"),
        ("add_to_drain", REC, "B", "GRPH-AW"),
        ("remove_from_drain", REC, "B", "GRPH-AW")]


def test_server_record_a_key_that_cannot_plan_is_refused_with_the_way_out():
    client = RecClient(drains=[], off=["add_to_drain"])
    with pytest.raises(ToolFailed, match="planner credential"):
        watcher.ServerRecord(client, REC, label="w").add("A")


# ---- against the server's real reply shapes, through `main` ------------------------------------

#: Shorter than any service interval, standing in for `gbfleet.lock`'s reclaim loop polling
#: while a byte-range lock's release trails process teardown on Windows (GRPH-2000).
#: `time.sleep` is patched process-wide, so such polls land in the same record as the
#: watcher's wait (GRPH-2382). Sub-second like the real 0.05s poll, but a value NO module
#: sleeps at: `gbfleet.client._wait_bounded` also polls at 0.05s, and under contention its
#: first look misses, the patched sleep returns at once, and it spins thousands of 0.05s
#: entries into the record (GRPH-2475). Counting this value counts only the simulated polls.
LOCK_POLL = 0.0473


def watcher_waits(sleeps: list[float]) -> list[float]:
    """The watcher's own interval waits among every `time.sleep` the run made: a service
    interval is whole seconds, so a sub-second sleep is some other module polling."""
    return [s for s in sleeps if s >= 1]


@pytest.mark.parametrize("lock_polls", [0, 3])
def test_main_drains_two_approved_prds_on_one_record_each_reported_under_its_own_prd(
        tmp_path, git_repo, monkeypatch, lock_polls, capsys):
    """The acceptance through `main`: GRPH-P7 and GRPH-P8 are approved and opted in; ONE
    `until --drain watch-prd-approved` child starts for both, the record holds both, and the
    log names each PRD. P7 chose merge and P8 did not, but the child is not handed that
    frozen list: it re-reads watcher_merge each cycle."""
    import json

    import httpx

    from gbfleet import cli

    def reply(payload):
        return {"content": [{"type": "text", "text": json.dumps(payload)}],
                "structuredContent": payload}

    calls: list[tuple[str, dict]] = []
    record_scopes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/watcher-attempts":
            # The cap reads only THIS watcher's children (GRPH-2288).
            assert request.url.params["wave_prefix"] == "watch-prd-approved-"
            return httpx.Response(200, json={"attempts": []})
        if request.url.path == "/api/fleet/spend-limits":
            # GRPH-2746. Null is "none stated", so this test's --cap is what binds.
            return httpx.Response(200, json={"deployment": None, "org": None,
                                             "org_basis": "none stated"})
        body = json.loads(request.content)
        if body.get("method") != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        name, args = body["params"]["name"], body["params"]["arguments"]
        calls.append((name, args))
        if name == "search_items":
            rows = {"next": [{"id": "GRPH-1", "prd_id": "GRPH-P7", "status": "next"},
                             {"id": "GRPH-2", "prd_id": "GRPH-P8", "status": "next"},
                             {"id": "GRPH-3", "prd_id": None, "status": "next"}]}
            page = rows.get(args["status"], [])
            payload = {"results": page, "total": len(page), "limit": args["limit"],
                       "offset": 0, "has_more": False}
        elif name == "get_prd":
            payload = {"id": args["prd_id"], "status": "approved", "watcher_opt_in": True,
                       "watcher_merge": args["prd_id"] == "GRPH-P7", "body": ""}
        elif name == "fleet_status":
            payload = {"agents": [], "drains": [_record_row(*record_scopes)] if record_scopes
                       else []}
        elif name == "register_agent":
            payload = {"agent_id": "GRPH-AW", "tools_off_limits": []}
        elif name == "add_to_drain":
            assert args["drain"] == REC and args["agent_id"] == "GRPH-AW"
            record_scopes.append(args["scope"])
            payload = {"scopes": list(record_scopes)}
        else:
            raise AssertionError(name)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": reply(payload)})

    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "11")
    spawned: list[list[str]] = []
    sleeps: list[float] = []

    def fake_popen(cmd, **kw):
        spawned.append(cmd)
        for _ in range(lock_polls):  # a lock reclaim polling before the drain starts
            watcher.time.sleep(LOCK_POLL)
        proc = FakeProc(polls_alive=1)
        proc.pid = os.getpid()  # live, so the second cycle sees the drain running
        return proc

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher.time, "sleep", sleeps.append)

    code = cli.main(["until", "--on", "prd-approved", "--cap", "1000", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude"])
    assert code == 0
    assert [c[2:] for c in spawned] == [["--repo", str(git_repo), "--server",
                                         "http://graphban.invalid", "--project", "agentledger",
                                         "--adapter", "claude",
                                         "--merge", "--follow-watcher-merge",
                                         "--max-children", "standing",
                                         "--drain", REC,
                                         "--wave", "watch-prd-approved-shared"]]
    assert spawned[0][1] == "until"
    assert record_scopes == ["GRPH-P7", "GRPH-P8"]
    # Held the process while the drain ran, at the service's interval — however many short
    # polls other modules made through the same patched `time.sleep` (GRPH-2382).
    assert watcher_waits(sleeps) == [11]
    # The simulated polls reached the same record — the filter above is what kept them out.
    assert sleeps.count(LOCK_POLL) == lock_polls
    assert {n for n, _ in calls} == {"search_items", "get_prd", "fleet_status",
                                     "register_agent", "add_to_drain"}
    assert all(a.get("project_id") == "agentledger" for _, a in calls)
    # Two cycles: both PRDs read each cycle; the record written once, the planner registered once.
    assert sorted(a["prd_id"] for n, a in calls if n == "get_prd") == [
        "GRPH-P7", "GRPH-P7", "GRPH-P8", "GRPH-P8"]
    assert len([1 for n, _ in calls if n == "register_agent"]) == 1
    assert len([1 for n, _ in calls if n == "add_to_drain"]) == 2
    out = capsys.readouterr().out
    assert f"GRPH-P7 added to drain {REC}" in out
    assert f"GRPH-P8 added to drain {REC}" in out
    assert f"started drain {REC} for GRPH-P7, GRPH-P8" in out


# ---- --on wait-decision ------------------------------------------------------------------------

class FakeWaits:
    def __init__(self, *ids: str) -> None:
        self.ids = list(ids)

    def waits(self) -> list[str]:
        return self.ids


def test_wait_decision_one_open_wait_spawns_one_answer_child(tmp_path):
    started, logs = [], []

    def start(w):
        started.append(w)
        (tmp_path / f"{w}.pid").write_text(str(os.getpid()))

    view = FakeWaits("GRPH-9")
    assert watcher.cycle_waits(view, directory=tmp_path, start=start, log=logs.append) == ["GRPH-9"]
    assert watcher.cycle_waits(view, directory=tmp_path, start=start, log=logs.append) == []
    assert started == ["GRPH-9"]


def test_wait_left_open_is_not_retried_and_never_closed(tmp_path):
    (tmp_path / "GRPH-9.pid").write_text("999999999")  # the child ran and exited
    started, logs = [], []
    assert watcher.cycle_waits(FakeWaits("GRPH-9"), directory=tmp_path, start=started.append,
                               log=logs.append) == []
    assert started == [] and any("left it open" in line for line in logs)
    # once the wait is gone the marker goes with it
    watcher.cycle_waits(FakeWaits(), directory=tmp_path, start=started.append, log=logs.append)
    assert not (tmp_path / "GRPH-9.pid").exists()


def test_answer_argv_default_and_template():
    got = watcher.answer_argv([], "GRPH-9")
    assert got[0] == "claude" and got[-2] == "-p" and "GRPH-9" in got[-1]
    assert watcher.answer_argv(["x", "{wait}"], "GRPH-9") == ["x", "GRPH-9"]


# ---- GRPH-3145: the default answer child is granted its tools by name ---------------------------

def test_the_default_answer_command_grants_the_skills_tools_and_never_skips_permissions(tmp_path):
    """A headless child cannot ask for approval, so on a host with no permission rules every
    ungranted call is refused. The default command grants the Graphban tools the answer skill
    calls, Read of its own seat file and the skill, denies shell, writes and web, and never
    skips permissions: it reads text others wrote."""
    seat = tmp_path / "GRPH-9.seat"
    argv = watcher.answer_argv([], "GRPH-9", ["claude", "--output-format", "json"], str(seat))
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert allowed == [
        "mcp__graphban__register_agent", "mcp__graphban__get_context",
        "mcp__graphban__search_items", "mcp__graphban__get_item_details",
        "mcp__graphban__get_prd", "mcp__graphban__search_memory",
        "mcp__graphban__related_work", "mcp__graphban__answer_wait",
        "mcp__graphban__link_items", "mcp__graphban__add_memory",
        "mcp__graphban__heartbeat", "mcp__graphban__report_entitlement_event",
        f"Read(//{seat.resolve().as_posix().lstrip('/')})", "Skill(graphban-answer)"]
    assert allowed[-2].startswith("Read(//") and not allowed[-2].startswith("Read(///")
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    assert set(denied) == {"Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"}
    assert not [a for a in argv if "skip-permissions" in a or "bypassPermissions" in a]
    assert argv[-2] == "-p" and argv.index("--disallowedTools") < argv.index("-p")
    # What the skill tells the child to call on a wait is all granted.
    for tool in ("search_items", "get_item_details", "get_prd", "search_memory", "related_work",
                 "answer_wait", "link_items"):
        assert f"mcp__graphban__{tool}" in allowed
    # With no seat there is no seat file to read, and nothing else is opened in its place.
    bare = watcher.answer_argv([], "GRPH-9", ["claude"])
    assert not [a for a in bare[bare.index("--allowedTools") + 1].split(",")
                if a.startswith("Read")]


def test_an_answer_template_is_the_operators_and_gets_no_grant_added():
    argv = watcher.answer_argv(["mytool", "{prompt}"], "GRPH-9", None, "/s")
    assert argv[0] == "mytool" and "--allowedTools" not in argv


def test_a_vendor_that_cannot_be_granted_tools_is_refused_at_watcher_start(
        tmp_path, git_repo, monkeypatch, capsys):
    """No child is started, nothing is minted, and the message says to pass a command after
    `--`: a default command for a vendor with no by-name grant would have every call refused."""
    import pytest

    from gbfleet import cli
    from gbfleet.adapters import AdapterError

    monkeypatch.setattr(watcher, "GRANT_VENDORS", frozenset())
    with pytest.raises(AdapterError, match="cannot be granted .* after `--`"):
        watcher.answer_command("claude:sonnet")

    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(watcher, "Popen", lambda *a, **kw: pytest.fail("a child was started"))
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    for event in ("wait-decision", "stuck"):
        code = cli.main(["until", "--on", event, "--cap", "1000000", "--repo", str(git_repo),
                         "--server", "http://graphban.invalid", "--project", "agentledger",
                         "--adapter", "claude:sonnet"])
        err = capsys.readouterr().err
        assert code == 2
        assert f"gbfleet until --on {event}" in err and "cannot be granted" in err
        assert "after `--`" in err


def test_a_refused_answer_child_is_logged_as_refused_not_as_left_open(tmp_path):
    """The record is the one claude 2.1.348 printed for a run whose `touch` was refused
    (fixture `claude_result_refused.json`): exit 0, `is_error: false`, and the refused call in
    `permission_denials`. The reap names it once, and the next cycle says refused."""
    import json

    record = (Path(__file__).parent / "fixtures" / "claude_result_refused.json").read_text()
    (tmp_path / "GRPH-9.pid").write_text("999999999")  # the child ran and exited
    (tmp_path / "GRPH-9.out").write_text(record)
    (tmp_path / "GRPH-9.attempt").write_text(json.dumps(
        {"seat_id": "seat-1", "pid": 0, "out": "GRPH-9.out", "adapter": "claude:sonnet",
         "subject": "GRPH-9"}))
    logs: list[str] = []
    # The post does not land the first time: the refusal is still said once, not twice.
    assert watcher.report_attempts(tmp_path, lambda **kw: None, log=logs.append) == []
    assert watcher.report_attempts(tmp_path, lambda **kw: {}, log=logs.append) == ["GRPH-9"]
    said = [line for line in logs if "was refused tool calls" in line]
    assert len(said) == 1 and "GRPH-9" in said[0] and "Bash(touch)" in said[0]
    assert "after `--`" in said[0] and "made-b" not in said[0]  # the program, not its arguments
    assert (tmp_path / "GRPH-9.refused").read_text() == "Bash(touch)\n"

    started: list[str] = []
    logs.clear()
    assert watcher.cycle_waits(FakeWaits("GRPH-9"), directory=tmp_path, start=started.append,
                               log=logs.append) == []
    assert started == []  # one try per wait, as before
    assert any("GRPH-9 skipped: its answer child was refused tool calls" in line
               and "Bash(touch)" in line for line in logs)
    assert not any("left it open" in line for line in logs)
    # A person who fixed the grant removes the pidfile: the next child starts with no record
    # of the last one's refusal.
    (tmp_path / "GRPH-9.pid").unlink()

    def start(w):
        started.append(w)
        (tmp_path / f"{w}.pid").write_text("999999999")

    assert watcher.cycle_waits(FakeWaits("GRPH-9"), directory=tmp_path, start=start,
                               log=logs.append) == ["GRPH-9"]
    assert not (tmp_path / "GRPH-9.refused").exists()
    # once the wait is gone the markers go with it
    (tmp_path / "GRPH-9.refused").write_text("Read\n")
    watcher.cycle_waits(FakeWaits(), directory=tmp_path, start=started.append, log=logs.append)
    assert not list(tmp_path.glob("GRPH-9.*"))


def test_a_child_that_was_refused_nothing_still_reads_as_left_open(tmp_path):
    import json

    record = (Path(__file__).parent / "fixtures" / "claude_result.json").read_text()
    (tmp_path / "GRPH-9.pid").write_text("999999999")
    (tmp_path / "GRPH-9.out").write_text(record)
    (tmp_path / "GRPH-9.attempt").write_text(json.dumps(
        {"seat_id": "seat-1", "pid": 0, "out": "GRPH-9.out", "adapter": "claude",
         "subject": "GRPH-9"}))
    logs: list[str] = []
    watcher.report_attempts(tmp_path, lambda **kw: {}, log=logs.append)
    watcher.cycle_waits(FakeWaits("GRPH-9"), directory=tmp_path, start=lambda w: None,
                        log=logs.append)
    assert not (tmp_path / "GRPH-9.refused").exists()
    assert not any("refused" in line for line in logs)
    assert any("ran and left it open" in line for line in logs)


def test_refused_tools_names_each_tool_once_and_a_shell_call_by_its_program():
    """The list's shape is the measured one; the MCP and Read rows here are written by hand in
    that shape (GRPH-3145 measured both refused on claude 2.1 with no user settings)."""
    import json

    from gbfleet import adapters

    def out(denials):
        return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                           "result": "x", "permission_denials": denials}) + "\n"

    denials = [
        {"tool_name": "mcp__graphban__register_agent", "tool_use_id": "t1", "tool_input": {}},
        {"tool_name": "Read", "tool_use_id": "t2", "tool_input": {"file_path": "/s/GRPH-9.seat"}},
        {"tool_name": "mcp__graphban__register_agent", "tool_use_id": "t3", "tool_input": {}},
        {"tool_name": "Bash", "tool_use_id": "t4",
         "tool_input": {"command": "/usr/bin/gh api -H 'X-API-Key: gbk_secret' /x"}},
        {"tool_name": "Bash", "tool_use_id": "t5", "tool_input": {"command": "KEY=gbk_secret env"}},
        {"tool_name": 7}, "junk",
    ]
    got = adapters.refused_tools("claude", out(denials))
    assert got == ["mcp__graphban__register_agent", "Read", "Bash(gh)", "Bash"]
    assert "gbk_secret" not in " ".join(got)
    # Not known is not "nothing refused", and neither is a crash: no record, no list, a vendor
    # with no reader.
    assert adapters.refused_tools("claude", "") == []
    assert adapters.refused_tools("claude", out("nope")) == []
    assert adapters.refused_tools("claude", out([])) == []
    assert adapters.refused_tools("gbagent", out(denials)) == []
    assert adapters.refused_tools("no-such-vendor", out(denials)) == []


def test_server_view_waits_finds_open_waits_in_every_non_done_status():
    # A wait is filed `backlog` by default (create_item question=...), and the server treats any
    # unanswered, not-done `wait:decision` as open. Reading only `blocked` missed it (bounce).
    rows = {
        "backlog": [{"id": "GRPH-7", "decision": {"question": "q?"}}],
        "blocked": [{"id": "GRPH-9"}],
        "next": [{"id": "GRPH-8", "decision": {"question": "q?", "answer": "yes"}}],
    }
    seen = []

    class C:
        def call(self, tool, **kw):
            assert tool == "search_items" and kw["tags"] == ["wait:decision"]
            seen.append(kw["status"])
            return {"results": rows.get(kw["status"], [])}

    assert watcher.ServerView(C()).waits() == ["GRPH-7", "GRPH-9"]
    assert "done" not in seen and {"backlog", "next", "in_progress", "review", "blocked"} <= set(seen)


# ---- the default answer command is resolved through the adapter layer (bounce) ------------------

def test_adapter_with_a_model_and_no_template_gives_a_launchable_argv(tmp_path):
    from conftest import make_stub_binary

    stub = make_stub_binary(tmp_path / "claude", prints="2.1.233 (Claude Code)")
    command = watcher.answer_command("claude:sonnet", binary=str(stub))
    got = watcher.answer_argv([], "GRPH-9", command)
    assert got[0] == str(stub) and os.path.exists(got[0])  # not "claude:sonnet"
    assert got[1:3] == ["--model", "sonnet"]
    # GRPH-2309: the result record is where the child's tokens are read from at reap.
    assert got[3:5] == ["--output-format", "json"]
    assert got[-2] == "-p" and "GRPH-9" in got[-1]


def test_an_adapter_with_no_known_prompt_shape_refuses_without_a_template():
    import pytest

    from gbfleet.adapters import AdapterError

    for name in ("grok", "agy", "gbagent", "grok:grok-4"):
        with pytest.raises(AdapterError, match="after `--`"):
            watcher.answer_command(name)


def test_a_start_that_raises_oserror_is_logged_not_a_crash(tmp_path):
    logs = []

    def start(w):
        raise FileNotFoundError(2, "No such file or directory", "claude:sonnet")

    assert watcher.cycle_waits(FakeWaits("GRPH-9"), directory=tmp_path, start=start,
                               log=logs.append) == []
    assert any("could not start" in line for line in logs)
    assert not (tmp_path / "GRPH-9.pid").exists()  # tried again next cycle


def test_main_wait_decision_mints_one_seat_and_posts_the_childs_attempt(
        tmp_path, git_repo, monkeypatch):
    """GRPH-2309. One cycle against a fake server: one seat minted on this watcher's tag, one
    answer child started on it (the code in a 0600 file, never argv), and once the child exits
    its attempt is posted to that seat with the tokens its stdout reported."""
    import json
    import stat

    import httpx

    from gbfleet import cli

    fixture = Path(__file__).parent / "fixtures" / "claude_result.json"
    calls: list[tuple[str, dict]] = []
    attempts: list[dict] = []

    def reply(rid, payload):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload}})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if request.url.path == "/api/fleet/watcher-attempts":
                calls.append(("watcher-attempts", dict(request.url.params)))
                return httpx.Response(200, json={"attempts": []})
            if request.url.path == "/api/fleet/spend-limits":
                return httpx.Response(200, json={"deployment": None, "org": None,
                                                 "org_basis": "none stated"})
            return httpx.Response(200, json={})
        body = json.loads(request.content)
        if request.url.path == "/api/fleet/attempts":
            attempts.append(body)
            return httpx.Response(202, json={"id": "at_1"})
        if "method" not in body:
            return httpx.Response(200, json={})
        if body["method"] != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        name, args = body["params"]["name"], body["params"]["arguments"]
        calls.append((name, args))
        if name == "search_items":
            rows = [{"id": "GRPH-9", "decision": {"question": "q?"}}] \
                if args["status"] == "backlog" else []
            return reply(body["id"], {"results": rows})
        if name == "register_agent":
            return reply(body["id"], {"agent_id": "GRPH-A9", "active_role": "planner",
                                      "tools_off_limits": []})
        if name == "mint_enrolment":
            return reply(body["id"], {"enrolment_code": "WORKER-ANS001", "seat_id": "seat-9",
                                      "role": "worker", "review_only": True})
        raise AssertionError(name)

    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(watcher, "answer_command",
                        lambda adapter, binary=None, event="": ["claude", "--output-format",
                                                               "json"])
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "7")
    spawned, procs = [], []

    class Proc:
        def __init__(self):
            self.left, self.pid = 1, os.getpid()

        def poll(self):
            if self.left:
                self.left -= 1
                return None
            return 0

    def fake_popen(cmd, **kw):
        spawned.append(cmd)
        kw["stdout"].write(fixture.read_bytes())
        procs.append(Proc())
        return procs[-1]

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher, "_alive", lambda pid: any(p.left for p in procs))
    monkeypatch.setattr(watcher.time, "sleep", lambda s: None)

    code = cli.main(["until", "--on", "wait-decision", "--cap", "1000000",
                     "--repo", str(git_repo), "--server", "http://graphban.invalid",
                     "--project", "agentledger", "--adapter", "claude:sonnet"])
    assert code == 0
    mints = [a for n, a in calls if n == "mint_enrolment"]
    assert len(mints) == 1 and mints[0]["wave"] == "watch-wait-decision-GRPH-9"
    assert mints[0]["agent_id"] == "GRPH-A9" and mints[0]["review_only"] is True
    assert len(spawned) == 1
    seat = tmp_path / "wait-decision" / "GRPH-9.seat"
    assert seat.read_text().strip() == "WORKER-ANS001" and str(seat) in spawned[0][-1]
    assert "WORKER-ANS001" not in " ".join(spawned[0])
    if os.name != "nt":
        assert stat.S_IMODE(seat.stat().st_mode) == 0o600
    reads = [a for n, a in calls if n == "watcher-attempts"]
    assert reads and all(a["wave_prefix"] == "watch-wait-decision-" for a in reads)
    record = json.loads(fixture.read_text())
    assert len(attempts) == 1 and attempts[0]["enrolment_id"] == "seat-9"
    assert attempts[0]["tokens_out"] == record["usage"]["output_tokens"]
    assert attempts[0]["tokens_in"] > 0 and attempts[0]["adapter"] == "claude:sonnet"
    assert not list((tmp_path / "wait-decision").glob("*.attempt"))


# ---- a refused start is never silent (GRPH-P115 D2) ---------------------------------------------

def test_refused_prd_posts_one_notice_and_is_tried_again_next_cycle(tmp_path):
    notices, started, logs = [], [], []
    refused = {"id": "GRPH-P9", "refused": "get_prd: forbidden: key revoked"}
    record = FakeRecord()
    for _ in range(2):
        got = watcher.cycle(FakeView(refused, _prd("GRPH-P1")), directory=tmp_path,
                            start=lambda rec, merge_prds=(): started.append(rec),
                            record=record, log=logs.append,
                            notify=lambda p, why: notices.append((p, why)))
        assert got == ["GRPH-P1"] or got == []
    assert notices == [("GRPH-P9", "get_prd: forbidden: key revoked")] * 2  # asked again each cycle
    assert any("GRPH-P9 refused by the server: get_prd: forbidden" in l for l in logs)
    assert "GRPH-P9" not in started


def test_notice_that_cannot_post_does_not_stop_the_cycle(tmp_path):
    def boom(p, why):
        raise RuntimeError("down")
    logs, started = [], []
    watcher.cycle(FakeView({"id": "X", "refused": "no"}, _prd()), directory=tmp_path,
                  start=lambda rec, merge_prds=(): started.append(rec),
                  record=FakeRecord(), log=logs.append, notify=boom)
    assert started == [REC] and any("notice not posted" in l for l in logs)


def test_server_view_reports_a_prd_outside_the_project_as_refused():
    class C:
        def call(self, tool, **kw):
            if tool == "search_items":
                return {"results": [{"id": "I", "prd_id": "GRPH-P9"}] if kw["status"] == "next" else []}
            raise ToolFailed("get_prd", "not_found", "no such PRD in this project")

    rows = watcher.ServerView(C()).prds()
    assert rows == [{"id": "GRPH-P9", "refused": "get_prd: not_found: no such PRD in this project"}]


def test_a_refused_listing_is_a_refusal_not_an_exit(tmp_path):
    """A revoked key fails `search_items` before any PRD is named (GRPH-2290 bounce)."""
    class Revoked:
        def prds(self):
            raise ProtocolError("http://s/api/mcp: HTTP 401: invalid api key")

    notices, logs = [], []
    assert watcher.cycle(Revoked(), directory=tmp_path, start=lambda p: pytest.fail("no start"),
                         record=FakeRecord(), log=logs.append,
                         notify=lambda p, why: notices.append((p, why))) == []
    assert notices == [(watcher.ALL_PRDS, "http://s/api/mcp: HTTP 401: invalid api key")]
    assert any("the PRD listing refused by the server: " in line for line in logs)


# ---- the real wiring, through `main` and the server's reply shapes (GRPH-2290) ----------------

def _mcp_reply(body, payload=None, error=None):
    import json

    import httpx

    if error is not None:
        result = {"isError": True, "content": [{"type": "text", "text": error[1]}],
                  "structuredContent": {"error": {"code": error[0], "message": error[1]}}}
    else:
        result = {"content": [{"type": "text", "text": json.dumps(payload)}],
                  "structuredContent": payload}
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})


def _wire(monkeypatch, tmp_path, handler):
    import httpx

    from gbfleet import cli

    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "11")
    return cli


def test_main_posts_a_landing_notice_for_a_refused_prd_and_asks_again_next_cycle(
        tmp_path, git_repo, monkeypatch):
    """GRPH-P9 is outside the key's project: `get_prd` refuses it. The watcher posts one
    watcher-scoped `refused` notice to its own project per cycle (the server keeps one live
    row), drains the PRD it can read on the shared record, and on its next cycle asks for
    GRPH-P9 again."""
    import json

    import httpx

    calls: list[tuple[str, dict]] = []
    notices: list[dict] = []
    record_scopes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/watcher-attempts":
            return httpx.Response(200, json={"attempts": []})
        if request.url.path == "/api/fleet/spend-limits":
            return httpx.Response(200, json={"deployment": None, "org": None,
                                             "org_basis": "none stated"})
        if request.url.path == "/api/fleet/drain-notices/latest":
            return httpx.Response(200, json={"condition": None, "started_since": False})
        if request.url.path == "/api/fleet/drain-notices":
            notices.append(json.loads(request.content))
            return httpx.Response(200, json={"outcome": "refused", "changed": len(notices) == 1})
        body = json.loads(request.content)
        if body.get("method") != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        name, args = body["params"]["name"], body["params"]["arguments"]
        calls.append((name, args))
        if name == "search_items":
            page = ([{"id": "GRPH-1", "prd_id": "GRPH-P7"}, {"id": "GRPH-9", "prd_id": "GRPH-P9"}]
                    if args["status"] == "next" else [])
            return _mcp_reply(body, {"results": page, "total": len(page), "has_more": False})
        if name == "get_prd" and args["prd_id"] == "GRPH-P9":
            return _mcp_reply(body, error=("not_found", "no such PRD in this project"))
        if name == "get_prd":
            return _mcp_reply(body, {"id": "GRPH-P7", "status": "approved",
                                     "watcher_opt_in": True, "body": ""})
        if name == "fleet_status":
            return _mcp_reply(body, {"agents": [], "drains": [_record_row(*record_scopes)]
                                     if record_scopes else []})
        if name == "register_agent":
            return _mcp_reply(body, {"agent_id": "GRPH-AW", "tools_off_limits": []})
        if name == "add_to_drain":
            record_scopes.append(args["scope"])
            return _mcp_reply(body, {"scopes": list(record_scopes)})
        raise AssertionError(name)

    cli = _wire(monkeypatch, tmp_path, handler)

    def fake_popen(cmd, **kw):
        proc = FakeProc(polls_alive=1)  # alive through one sleep: a second cycle runs
        proc.pid = os.getpid()
        return proc

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher.time, "sleep", lambda s: None)
    code = cli.main(["until", "--on", "prd-approved", "--cap", "1000", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude"])
    assert code == 0
    assert [a["prd_id"] for n, a in calls if n == "get_prd"].count("GRPH-P9") == 2
    assert record_scopes == ["GRPH-P7"]  # the refused PRD never lands on the record
    refused = [n for n in notices if n["outcome"] == "refused"]  # not the start/finish notices
    assert len(refused) == 2  # one per cycle; the server dedupes an unchanged refusal
    n = refused[0]
    assert n["outcome"] == "refused" and n["prd"] == "GRPH-P9"
    assert n["watcher"] == "watch-prd-approved-" and n["project_id"] == "agentledger"
    assert "GRPH-P9" in n["text"] and "not_found: no such PRD in this project" in n["text"]


def test_main_with_a_revoked_key_logs_tells_the_hook_and_does_not_exit_failed(
        tmp_path, git_repo, monkeypatch, capsys):
    """A revoked key answers 401 to `search_items` and to the notice. The watcher says so in
    its log and through `--on-notify`, starts nothing, and returns 0 so the service's next
    cycle asks again; it does not die with the exit code of a broken watcher."""
    import httpx

    from gbfleet import service as service_mod

    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/fleet/drain-notices":
            posts.append(request.url.path)
        return httpx.Response(401, json={"detail": "invalid api key"})

    cli = _wire(monkeypatch, tmp_path, handler)
    hooked: list[dict] = []
    monkeypatch.setattr(service_mod, "run_hook", lambda command, notice: hooked.append(notice))
    monkeypatch.setattr(watcher, "Popen", lambda *a, **k: pytest.fail("nothing may start"))
    code = cli.main(["until", "--on", "prd-approved", "--cap", "1000", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude", "--on-notify", "notify-me"])
    out = capsys.readouterr().out
    assert code == 0
    assert "the PRD listing refused by the server" in out and "401" in out
    assert posts == ["/api/fleet/drain-notices"]  # the notice was attempted
    assert "refusal notice not posted" in out
    assert [h["event"] for h in hooked] == ["watcher_refused"]
    assert "could not list PRDs" in hooked[0]["message"] and "401" in hooked[0]["message"]


@pytest.fixture(autouse=True)
def _adapters_report_tokens(monkeypatch):
    """These tests are about what a watcher starts; the cap's adapter check has its own tests
    (test_watcher_spend_cap.py)."""
    # `cli` binds `reports_tokens` by name when it is first imported. Imported here, before the
    # patch, it binds the real one; first imported by a test under the patch, it kept the
    # stand-in for the rest of the process and test_watcher_spend_cap.py read every adapter as
    # reporting (GRPH-3145: seen when these files run without an earlier import of `cli`).
    from gbfleet import adapters, cli  # noqa: F401
    monkeypatch.setattr(adapters, "reports_tokens", lambda name: True)


# ---- --include-unopted (GRPH-2585) --------------------------------------------------------------

def _unopted(pid, source=""):
    return {**_prd(pid, opt=False), "watcher_opt_in_source": source}


def test_without_include_unopted_an_unopted_prd_is_still_skipped(tmp_path):
    started, logs = [], []
    assert _run(FakeView(_unopted("A", "project_setting"), _unopted("B")), tmp_path,
                started, logs) == []
    assert started == []
    assert "A skipped: not opted in to a standing watcher" in logs[0]
    assert "B skipped: not opted in to a standing watcher" in logs[1]
    assert not any("person" in line for line in logs)


def test_include_unopted_takes_every_unopted_prd_onto_the_one_record(tmp_path):
    started, logs = [], []
    record = FakeRecord()
    view = FakeView(_unopted("A"), _unopted("B", "project_setting"), _prd("C"))
    assert _run(view, tmp_path, started, logs, record, unopted=True) == ["A", "B", "C"]
    assert record.prds() == ["A", "B", "C"]
    assert started == [REC]  # one shared drain, not one per clone per cycle


def test_include_unopted_still_skips_a_prd_a_person_turned_off(tmp_path):
    started, logs = [], []
    view = FakeView(_unopted("A", watcher.OPT_IN_SOURCE_PERSON))
    for unopted in (False, True):
        logs.clear()
        assert watcher.cycle(view, directory=tmp_path, start=started.append,
                             record=FakeRecord(), log=logs.append, unopted=unopted) == []
        assert logs == ["watcher: A skipped: not opted in to a standing watcher; "
                        "a person turned it off"]
    assert started == []


def test_include_unopted_does_not_freeze_a_merge_list(tmp_path):
    """`--include-unopted` does not decide merge. The spawn is the same whether or not
    the PRD currently chose merge; the child re-reads watcher_merge."""
    seen = []

    def start(*args):
        seen.append(args)

    watcher.cycle(FakeView(_unopted("A")), directory=tmp_path, start=start,
                  record=FakeRecord(), log=lambda _l: None, unopted=True)
    assert seen == [(REC,)]
    seen.clear()
    watcher.cycle(FakeView({**_unopted("B"), "watcher_merge": True}), directory=tmp_path,
                  start=start, record=FakeRecord(), log=lambda _l: None, unopted=True)
    assert seen == [(REC,)]
    child = watcher.child_argv(["--on", "prd-approved", "--include-unopted"], REC)
    assert "--follow-watcher-merge" in child and "--prd-merge" not in child
    assert "A" not in child and "B" not in child


def test_child_argv_drops_include_unopted():
    from gbfleet.cli import build_parser

    for flag in ("--include-unopted", "--include"):
        child = watcher.child_argv(["--on", "prd-approved", flag, "--server", "s",
                                    "--adapter", "claude", "--repo", "/r"], REC)
        assert flag not in child
        assert build_parser().parse_args(["until", *child]).include_unopted is False


def test_include_unopted_help_says_what_it_takes_and_that_a_persons_off_holds():
    from gbfleet.cli import build_parser

    sub = next(a for a in build_parser()._actions if hasattr(a, "choices") and
               isinstance(a.choices, dict) and "until" in a.choices)
    act = next(a for a in sub.choices["until"]._actions
               if "--include-unopted" in a.option_strings)
    text = " ".join(act.help.split())
    assert "approved PRDs with open work that have not been opted in" in text
    assert "A PRD a person turned off still holds" in text


@pytest.mark.parametrize("argv", [["--on", "wait-decision"], []])
def test_include_unopted_is_refused_outside_prd_approved(argv, monkeypatch, capsys):
    from gbfleet import cli

    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    code = cli.main(["until", *argv, "--include-unopted", "--cap", "1000",
                     "--server", "http://graphban.invalid", "--adapter", "claude"])
    assert code == 2
    assert "--include-unopted" in capsys.readouterr().err


def test_server_view_reads_who_set_the_opt_in():
    class Client:
        def call(self, name, **kw):
            if name == "search_items":
                return {"results": [{"id": "X", "prd_id": "P"}] if kw["status"] == "next" else []}
            return {"status": "approved", "watcher_opt_in": False,
                    "watcher_opt_in_source": "person"}

    [row] = watcher.ServerView(Client()).prds()
    assert row["watcher_opt_in_source"] == "person"


def test_server_view_does_not_invent_a_source_the_reply_omitted():
    """A get_prd that never sends the key is not the same as one that sends null.
    Inventing "" here is what made `--include-unopted` start a person's off."""
    class Client:
        def call(self, name, **kw):
            if name == "search_items":
                return {"results": [{"id": "X", "prd_id": "P"}] if kw["status"] == "next" else []}
            return {"status": "approved", "watcher_opt_in": False, "watcher_merge": False}

    [row] = watcher.ServerView(Client()).prds()
    assert "watcher_opt_in_source" not in row


def test_include_unopted_skips_when_the_server_did_not_say_who_set_it(tmp_path):
    started, logs = [], []
    # No source key at all: the reply the live get_prd used to return.
    view = FakeView(_prd("A", opt=False))
    assert watcher.cycle(view, directory=tmp_path, start=started.append, record=FakeRecord(),
                         log=logs.append, unopted=True) == []
    assert started == []
    assert logs == ["watcher: A skipped: not opted in to a standing watcher; "
                    "the server did not say who set it"]
    # An empty source is an answer: nobody recorded one, so the flag may take it.
    logs.clear()
    assert watcher.cycle(FakeView(_unopted("B")), directory=tmp_path,
                         start=lambda rec, merge_prds=(): started.append(rec),
                         record=FakeRecord(), log=logs.append, unopted=True) == ["B"]
