"""GRPH-2457: each drain pass records where each touched item's time went, stage by stage,
and `gbfleet service status` prints the totals of the last item the drain completed.

The time between two reads of an item is charged to the stage the EARLIER read saw: that is
what was true over the span. A fake clock drives one item through every stage.
"""
from __future__ import annotations

import json
from pathlib import Path

from gbfleet import drain_outcome, service, until
from gbfleet.cli import main
from gbfleet.drain_outcome import (
    BUILDING, COMPLETE, REVIEWING, STAGES, WAITING_FOR_REVIEWER, WAITING_ON_CI,
    WAITING_TO_BE_PICKED, WAITING_TO_MERGE, note_stages, stage_of,
)
from gbfleet.supervisor import Wave

from tests.test_no_progress_drain import _pass, _Server

HEAD = "a" * 40


def _att(passed: bool | None, commit: str = HEAD) -> dict:
    preds = [] if passed is None else [{"name": "suite_green", "passed": passed}]
    return {"kind": "attestation", "commit": commit, "predicates": preds}


class _Planner:
    def __init__(self, rows: dict):
        self.rows = rows

    def call(self, tool, **kw):
        assert tool == "get_item_details", tool
        row = self.rows.get(kw["id"])
        if row is None:
            raise until.ServerUnreachable("get_item_details", "timeout")
        return {"id": kw["id"], **row}


class _Merged:
    def __init__(self, ok: bool):
        self.ok = ok


class _Clock:
    def __init__(self, t: float = 1_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_stage_of_names_every_stage_from_the_row():
    assert stage_of({"status": "next"}) == WAITING_TO_BE_PICKED
    assert stage_of({"status": "in_progress"}) == BUILDING
    assert stage_of({"status": "review", "evidence": []}) == WAITING_ON_CI
    assert stage_of({"status": "review", "evidence": [_att(None)]}) == WAITING_ON_CI
    assert stage_of({"status": "review", "evidence": [_att(False)]}) == WAITING_ON_CI
    # Green on an OLD head is not green on this one.
    assert stage_of({"status": "review", "head_commit": "b" * 40,
                     "evidence": [_att(True)]}) == WAITING_ON_CI
    assert stage_of({"status": "review", "evidence": [_att(True)]}) == WAITING_FOR_REVIEWER
    assert stage_of({"status": "review", "review_claimed_by": "GRPH-A1",
                     "evidence": []}) == REVIEWING
    assert stage_of({"status": "done"}) == WAITING_TO_MERGE
    assert stage_of({"status": "done"}, merged=True) == COMPLETE
    assert stage_of({"status": "blocked"}) == "" and stage_of({"status": "backlog"}) == ""


def test_a_pass_summary_carries_each_stage_for_an_item_driven_through_all_of_them(tmp_path):
    """THE ACCEPTANCE. One item, seven passes, a fake clock: every pass's summary names the
    seconds spent in the stage the item was in since the pass before, and the merge pass
    completes it with the totals of all six stages.

    Sabotage: charge the span to the stage the LATER read saw (`stage` instead of `was` in
    `note_stages`) and every duration below lands one stage late.
    """
    path = tmp_path / "stage-timings.json"
    clock = _Clock()
    rows = {"A": {"status": "next"}}
    planner = _Planner(rows)
    walk = [
        # (seconds since the last pass, row now, merged now, expected this pass)
        (0, {"status": "next"}, False, {}),
        (60, {"status": "in_progress"}, False, {WAITING_TO_BE_PICKED: 60.0}),
        (600, {"status": "review", "evidence": [_att(None)]}, False, {BUILDING: 600.0}),
        (1800, {"status": "review", "evidence": [_att(True)]}, False, {WAITING_ON_CI: 1800.0}),
        (120, {"status": "review", "review_claimed_by": "GRPH-A2", "evidence": [_att(True)]},
         False, {WAITING_FOR_REVIEWER: 120.0}),
        (300, {"status": "done"}, False, {REVIEWING: 300.0}),
        (900, {"status": "done"}, True, {WAITING_TO_MERGE: 900.0}),
    ]
    summaries = []
    for step, (dt, row, merged, expected) in enumerate(walk):
        clock.t += dt
        rows["A"] = row
        wave = Wave()
        wave.merged = {"A": _Merged(True)} if merged else {}
        # The first pass spawned for it; later passes only see it because the record tracks it.
        progress = {"items": {"A": "next"}} if step == 0 else {"items": {}}
        got = until.time_stages(planner, wave, path, progress, clock=clock)
        assert got["items"] == ({"A": expected} if expected else {}), (step, got)
        summaries.append(got)

    done = summaries[-1]["completed"]
    totals = {WAITING_TO_BE_PICKED: 60.0, BUILDING: 600.0, WAITING_ON_CI: 1800.0,
              WAITING_FOR_REVIEWER: 120.0, REVIEWING: 300.0, WAITING_TO_MERGE: 900.0}
    assert done == [{"item": "A", "completed_at": clock.t, "totals": totals}]
    assert list(done[0]["totals"]) == list(STAGES)
    record = json.loads(path.read_text())
    assert record == {"items": {}, "last_completed": done[0]}
    # The summary carries it, as JSON.
    report = until.Report(ok=True, reason="idle", exit=0, stages=summaries[-1])
    assert report.as_json()["stages"]["completed"][0]["totals"] == totals
    assert "stages" not in until.Report(ok=True, reason="idle", exit=0).as_json()


def test_an_unreadable_row_is_charged_on_the_next_read(tmp_path):
    path = tmp_path / "st.json"
    clock = _Clock()
    rows = {"A": {"status": "in_progress"}}
    until.time_stages(_Planner(rows), Wave(), path, {"items": {"A": ""}}, clock=clock)
    clock.t += 100
    assert until.time_stages(_Planner({}), Wave(), path, {"items": {}}, clock=clock) == {
        "items": {}, "completed": []}
    clock.t += 50
    rows["A"] = {"status": "review"}
    got = until.time_stages(_Planner(rows), Wave(), path, {"items": {}}, clock=clock)
    assert got["items"] == {"A": {BUILDING: 150.0}}


def test_items_named_by_waits_are_touched_and_a_service_mirrors_the_completion(
        tmp_path, monkeypatch):
    monkeypatch.setenv(until._SERVICE_NAME_ENV, "st-drain")
    monkeypatch.setenv(until._SERVICE_EVERY_ENV, "300")
    path = tmp_path / "st.json"
    clock = _Clock()
    rows = {"B-1": {"status": "review"}, "C-2": {"status": "done"}}
    wave = Wave()
    wave.review_waits = ["B-1: review_waits_on_ci: running"]
    wave.merge_pending = ["C-2: CI not attested"]
    until.time_stages(_Planner(rows), wave, path, {"items": {}}, clock=clock)
    assert set(json.loads(path.read_text())["items"]) == {"B-1", "C-2"}
    clock.t += 30
    wave = Wave()
    wave.merged = {"C-2": _Merged(True)}
    got = until.time_stages(_Planner(rows), wave, path, {"items": {}}, clock=clock)
    assert got["items"] == {"B-1": {WAITING_ON_CI: 30.0}, "C-2": {WAITING_TO_MERGE: 30.0}}
    assert service.last_stage_totals("st-drain") == got["completed"][0]


def test_note_stages_keeps_the_last_completed_item_across_passes():
    rec, _, done = note_stages({}, {"A": BUILDING}, 0)
    rec, _, done = note_stages(rec, {"A": COMPLETE}, 10)
    assert done[0]["totals"] == {BUILDING: 10.0}
    rec, passed, done = note_stages(rec, {}, 20)
    assert done == [] and passed == {} and rec["last_completed"]["item"] == "A"


def test_a_drain_pass_puts_stages_on_its_summary_and_persists_the_record(
        git_repo: Path, tmp_path: Path, scripts, state: Path):
    workspace = tmp_path / "ws"
    server = _Server(workspace)
    result = _pass(server, git_repo, scripts, state, workspace, [])
    assert result.as_json()["stages"] == {"items": {}, "completed": []}
    record = json.loads(until.stage_timings_path(git_repo, state).read_text())
    assert record["items"]["GRPH-9"]["stage"] == WAITING_ON_CI


# --- service status ------------------------------------------------------------------------

def test_service_status_prints_the_stage_totals_of_the_last_completed_item(
        monkeypatch, capsys):
    """Sabotage: drop the `stage_lines` print from `cli._service_status` and the line is gone."""
    completed = {"item": "GRPH-9", "completed_at": 0.0, "totals": {
        WAITING_TO_BE_PICKED: 60.0, BUILDING: 3723.0, WAITING_ON_CI: 1800.0,
        REVIEWING: 300.0, WAITING_TO_MERGE: 5.0}}
    service.record_stage_totals("drain", completed)
    assert service.last_stage_totals("drain") == completed
    monkeypatch.setattr(service, "host", lambda: service.Host("launchd"))
    monkeypatch.setattr(service, "installed_names", lambda kind="": ["drain"])

    def fake(name, kind=""):
        return service.Status(
            name=name, kind="launchd", installed=True, running=False, last_exit=0,
            unit_path=service.unit_path_for(name, "launchd"), path_env="/usr/bin",
            stage_totals=service.last_stage_totals(name))

    monkeypatch.setattr(service, "status", fake)
    code = main(["service", "status", "--name", "drain"])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert ("  last completed: GRPH-9: waiting to be picked 1m00s, building 1h02m03s, "
            "waiting on ci 30m00s, waiting for reviewer 0s, reviewing 5m00s, "
            "waiting to merge 5s (total 1h38m08s)") in out.out.splitlines()


def test_status_reads_the_recorded_totals(monkeypatch, tmp_path):
    unit = tmp_path / "unit.plist"
    unit.write_text("x")
    monkeypatch.setattr(service, "host", lambda: service.Host("launchd"))
    monkeypatch.setattr(service, "unit_path_for", lambda name, kind: unit)
    monkeypatch.setattr(service, "_running_launchd", lambda label: (True, "", None))
    monkeypatch.setattr(service, "_drain_log", lambda name: (False, "live"))
    monkeypatch.setattr(service, "linger", lambda: None)
    assert service.status("st-none").stage_totals is None
    service.record_stage_totals("st-none", {"item": "X-1", "totals": {}})
    assert service.status("st-none").stage_totals == {"item": "X-1", "totals": {}}
    assert service.stage_lines(None) == []
    assert drain_outcome.stage_totals_line(None) == ""
