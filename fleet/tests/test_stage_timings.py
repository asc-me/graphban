"""GRPH-2457: each drain pass records where each touched item's time went, stage by stage,
and `gbfleet service status` prints the totals of the last item the drain completed.

The time between two reads of an item is charged to the stage the EARLIER read saw: that is
what was true over the span. A fake clock drives one item through every stage.
"""
from __future__ import annotations

import json
from pathlib import Path

from gbfleet import drain_outcome, propose, service, until
from gbfleet.cli import main
from gbfleet.drain_outcome import (
    BUILDING, COMPLETE, DONE_UNMERGED, PARKED, REVIEWING, STAGES, WAITING_FOR_REVIEWER,
    WAITING_ON_CI, WAITING_TO_BE_PICKED, WAITING_TO_MERGE, note_stages, stage_of,
)
from gbfleet.supervisor import Wave

from tests.test_no_progress_drain import _pass, _Server

HEAD = "a" * 40


def _att(passed: bool | None, commit: str = HEAD) -> dict:
    preds = [] if passed is None else [{"name": "suite_green", "passed": passed}]
    return {"kind": "attestation", "commit": commit, "predicates": preds}


def _signed_off(commit: str = HEAD) -> dict:
    return {"kind": "attestation", "adapter": propose.SIGN_OFF_ADAPTER, "commit": commit}


def _receipt(commit: str = "abc123def456") -> dict:
    return {"kind": "url", "commit": commit, "url": "https://example.test/pull/1",
            "detail": f"{propose.MERGE_RECEIPT_PREFIX}: squash of #1 landed as {commit}"}


class _Planner:
    def __init__(self, rows: dict):
        self.rows = rows
        self.read: list[str] = []

    def call(self, tool, **kw):
        assert tool == "get_item_details", tool
        self.read.append(kw["id"])
        row = self.rows.get(kw["id"])
        if row is None:
            raise until.ServerUnreachable("get_item_details", "timeout")
        return {"id": kw["id"], **row}


class _Merged:
    def __init__(self, ok: bool, skipped: bool = False):
        self.ok = ok
        self.skipped = skipped

    @property
    def final(self) -> bool:
        return self.ok or self.skipped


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
    # `done` waits to merge only while a merger here is still going to try.
    assert stage_of({"status": "done"}, merging=True) == WAITING_TO_MERGE
    assert stage_of({"status": "done"}) == DONE_UNMERGED
    assert stage_of({"status": "done"}, merged=True) == COMPLETE
    assert stage_of({"status": "done"}, merged=True, merging=True) == COMPLETE
    assert stage_of({"status": "blocked"}) == PARKED == stage_of({"status": "backlog"})
    # `next` under a blocker is not pickable: it waits on a person, like `blocked`.
    assert stage_of({"status": "next", "blocker": "stopped: no progress"}) == PARKED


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
        got = until.time_stages(planner, wave, path, progress, merging={"A"}, clock=clock)
        assert got["items"] == ({"A": expected} if expected else {}), (step, got)
        summaries.append(got)

    done = summaries[-1]["completed"]
    totals = {WAITING_TO_BE_PICKED: 60.0, BUILDING: 600.0, WAITING_ON_CI: 1800.0,
              WAITING_FOR_REVIEWER: 120.0, REVIEWING: 300.0, WAITING_TO_MERGE: 900.0}
    assert done == [{"item": "A", "completed_at": clock.t, "merged": True, "totals": totals}]
    # Merged this pass: the merge is the answer, so the row was not read again.
    assert len(planner.read) == len(walk) - 1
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
    until.time_stages(_Planner(rows), wave, path, {"items": {}}, merging={"C-2"}, clock=clock)
    assert set(json.loads(path.read_text())["items"]) == {"B-1", "C-2"}
    clock.t += 30
    wave = Wave()
    wave.merged = {"C-2": _Merged(True)}
    got = until.time_stages(_Planner(rows), wave, path, {"items": {}}, merging=set(),
                            clock=clock)
    assert got["items"] == {"B-1": {WAITING_ON_CI: 30.0}, "C-2": {WAITING_TO_MERGE: 30.0}}
    assert service.last_stage_totals("st-drain") == got["completed"][0]


def test_note_stages_keeps_the_last_completed_item_across_passes():
    rec, _, done = note_stages({}, {"A": BUILDING}, 0)
    rec, _, done = note_stages(rec, {"A": COMPLETE}, 10)
    assert done[0]["totals"] == {BUILDING: 10.0} and done[0]["merged"] is True
    rec, passed, done = note_stages(rec, {}, 20)
    assert done == [] and passed == {} and rec["last_completed"]["item"] == "A"


# --- time waiting on a person is charged to no stage ---------------------------------------

def test_time_parked_is_charged_to_no_stage():
    """The reviewer's case: `next` at 0, blocked for three hours, `next` again. The span up
    to the read that saw it blocked is the stage it was in; the blocked span is nobody's.

    Sabotage: leave a parked reading out of what `note_stages` records (keep the old entry)
    and the three hours land on `waiting_to_be_picked`.
    """
    rec, _, _ = note_stages({}, {"A": WAITING_TO_BE_PICKED}, 0)
    rec, passed, _ = note_stages(rec, {"A": PARKED}, 100)
    assert passed == {"A": {WAITING_TO_BE_PICKED: 100.0}}
    assert rec["items"]["A"]["stage"] == PARKED
    rec, passed, done = note_stages(rec, {"A": WAITING_TO_BE_PICKED}, 3 * 3600)
    assert passed == {} and done == []
    rec, passed, _ = note_stages(rec, {"A": BUILDING}, 3 * 3600 + 60)
    assert passed == {"A": {WAITING_TO_BE_PICKED: 60.0}}
    assert rec["items"]["A"]["totals"] == {WAITING_TO_BE_PICKED: 160.0}


def test_a_parked_item_is_not_read_again_until_the_pass_touches_it(tmp_path):
    """Through `time_stages`: the pass that sees a tracked item blocked records it parked,
    later passes do not read it, and the time it was parked is in no pass's summary."""
    path = tmp_path / "st.json"
    clock = _Clock()
    rows = {"A": {"status": "next"}}
    planner = _Planner(rows)
    until.time_stages(planner, Wave(), path, {"items": {"A": "next"}}, clock=clock)
    clock.t += 100
    rows["A"] = {"status": "blocked", "blocker": "needs a person"}
    got = until.time_stages(planner, Wave(), path, {"items": {}}, clock=clock)
    assert got["items"] == {"A": {WAITING_TO_BE_PICKED: 100.0}}
    planner.read.clear()
    for _ in range(3):                      # three hours of passes while it is blocked
        clock.t += 3600
        assert until.time_stages(planner, Wave(), path, {"items": {}}, clock=clock) == {
            "items": {}, "completed": []}
    assert planner.read == []
    clock.t += 60                           # unblocked, and the drain spawns for it again
    rows["A"] = {"status": "next"}
    got = until.time_stages(planner, Wave(), path, {"items": {"A": "next"}}, clock=clock)
    assert got["items"] == {}
    clock.t += 30
    rows["A"] = {"status": "in_progress"}
    got = until.time_stages(planner, Wave(), path, {"items": {}}, clock=clock)
    assert got["items"] == {"A": {WAITING_TO_BE_PICKED: 30.0}}
    assert json.loads(path.read_text())["items"]["A"]["totals"] == {WAITING_TO_BE_PICKED: 130.0}


def test_an_item_first_seen_parked_or_parked_with_nothing_measured_is_not_kept(tmp_path):
    path = tmp_path / "st.json"
    clock = _Clock()
    rows = {"A": {"status": "blocked"}, "B": {"status": "next"}}
    planner = _Planner(rows)
    until.time_stages(planner, Wave(), path, {"items": {"A": "", "B": ""}}, clock=clock)
    assert set(json.loads(path.read_text())["items"]) == {"B"}
    rows["B"] = {"status": "backlog"}       # same instant: no span, so no totals to keep
    until.time_stages(planner, Wave(), path, {"items": {}}, clock=clock)
    assert json.loads(path.read_text())["items"] == {}


# --- a done item this drain will not merge stops being tracked -----------------------------

def test_a_done_item_no_merger_here_will_merge_completes_at_done(tmp_path, monkeypatch):
    """The reviewer's case: a drain that does not merge. `done` is the end of what it does,
    so the item completes there, leaves the record, is not read again, and `service status`
    has totals to print.

    Sabotage: read every unmerged `done` row as `WAITING_TO_MERGE` and the item is tracked
    and re-read on every later pass, with nothing completed.
    """
    monkeypatch.setenv(until._SERVICE_NAME_ENV, "st-nomerge")
    monkeypatch.setenv(until._SERVICE_EVERY_ENV, "300")
    path = tmp_path / "st.json"
    clock = _Clock(20_000.0)
    rows = {"A": {"status": "review", "review_claimed_by": "GRPH-A2"}}
    planner = _Planner(rows)
    until.time_stages(planner, Wave(), path, {"items": {"A": ""}}, clock=clock)
    clock.t += 300
    # Signed off, with a PR: a merge candidate, and no merger here to take it.
    rows["A"] = {"status": "done", "branch": "gb/a", "evidence": [_signed_off()]}
    got = until.time_stages(planner, Wave(), path, {"items": {}}, merging=None, clock=clock)
    assert got == {"items": {"A": {REVIEWING: 300.0}}, "completed": [{
        "item": "A", "completed_at": clock.t, "merged": False, "totals": {REVIEWING: 300.0}}]}
    assert service.last_stage_totals("st-nomerge") == got["completed"][0]
    assert service.stage_lines(got["completed"][0]) == [
        "  last completed: A: waiting to be picked 0s, building 0s, waiting on ci 0s, "
        "waiting for reviewer 0s, reviewing 5m00s, waiting to merge 0s "
        "(total 5m00s; done, not merged by this drain)"]
    planner.read.clear()
    for dt in (10_000, 60_000):
        clock.t += dt
        assert until.time_stages(planner, Wave(), path, {"items": {}}, merging=None,
                                 clock=clock) == {"items": {}, "completed": []}
    assert planner.read == []
    assert json.loads(path.read_text()) == {"items": {}, "last_completed": got["completed"][0]}


def test_a_done_item_waits_to_merge_only_while_a_merger_can_still_end_the_wait(tmp_path):
    path = tmp_path / "st.json"
    clock = _Clock()
    candidate = {"status": "done", "branch": "gb/x", "evidence": [_signed_off()]}
    rows = {
        "W-1": {"status": "review"},   # watched by the merger, then merged by another host
        "C-2": {"status": "review"},   # a candidate the merger has not taken up yet
        "S-3": {"status": "review"},   # the merger gives it up: a final skip
        "H-4": {"status": "review"},   # signed off by hand: no sign-off attestation, no merge
    }
    planner = _Planner(rows)
    until.time_stages(planner, Wave(), path, {"items": dict.fromkeys(rows, "")}, clock=clock)

    clock.t += 10
    rows.update({"W-1": {"status": "done"}, "C-2": dict(candidate), "S-3": dict(candidate),
                 "H-4": {"status": "done"}})
    got = until.time_stages(planner, Wave(), path, {"items": {}}, merging={"W-1", "S-3"},
                            clock=clock)
    assert [c["item"] for c in got["completed"]] == ["H-4"]
    assert got["completed"][0]["merged"] is False
    tracked = json.loads(path.read_text())["items"]
    assert {k: v["stage"] for k, v in tracked.items()} == {
        "W-1": WAITING_TO_MERGE, "C-2": WAITING_TO_MERGE, "S-3": WAITING_TO_MERGE}

    clock.t += 50
    rows["W-1"] = {"status": "done", "evidence": [_receipt()]}   # a receipt: merged elsewhere
    wave = Wave()
    wave.merged = {"S-3": _Merged(False, skipped=True)}
    got = until.time_stages(planner, wave, path, {"items": {}}, merging={"C-2"}, clock=clock)
    assert got["items"] == {k: {WAITING_TO_MERGE: 50.0} for k in ("W-1", "C-2", "S-3")}
    assert {c["item"]: c["merged"] for c in got["completed"]} == {"W-1": True, "S-3": False}
    assert set(json.loads(path.read_text())["items"]) == {"C-2"}


def test_an_item_first_seen_already_merged_is_neither_tracked_nor_reported(tmp_path):
    """A long-merged item the merger names again (`already merged and recorded`) was never
    timed: it must not become the `last completed` item with every stage at 0s."""
    path = tmp_path / "st.json"
    wave = Wave()
    wave.merged = {"A": _Merged(False, skipped=True), "B": _Merged(True)}
    rows = {"A": {"status": "done", "evidence": [_receipt()]}}
    got = until.time_stages(_Planner(rows), wave, path, {"items": {}}, merging=set(),
                            clock=_Clock())
    assert got == {"items": {}, "completed": []}
    assert json.loads(path.read_text()) == {"items": {}}


def test_a_drain_pass_puts_stages_on_its_summary_and_persists_the_record(
        git_repo: Path, tmp_path: Path, scripts, state: Path):
    workspace = tmp_path / "ws"
    server = _Server(workspace)
    result = _pass(server, git_repo, scripts, state, workspace, [])
    assert result.as_json()["stages"] == {"items": {}, "completed": []}
    record = json.loads(until.stage_timings_path(git_repo, state).read_text())
    assert record["items"]["GRPH-9"]["stage"] == WAITING_ON_CI


def test_the_drain_hands_the_pass_what_its_merger_still_watches(
        git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch):
    """A drain that does not merge says so (None: `done` ends the tracking); one that merges
    hands over the merger's watch set, read when the pass ends.

    Sabotage: drop `progress["merging"]` from `_loop` and the merging drain reads None too.
    """
    from tests import test_idle_drain as idle

    seen: list = []
    real = until.time_stages

    def spy(*args, **kw):
        seen.append(kw.get("merging", "absent"))
        return real(*args, **kw)

    monkeypatch.setattr(until, "time_stages", spy)
    for merge in (False, True):
        workspace = tmp_path / f"ws-{merge}"
        planner, supervisor = idle._clients(workspace, [], done=[])
        result = idle._run(git_repo, scripts, state, workspace, planner, supervisor,
                           merge=merge)
        assert result.reason == "idle", result.as_json()
    assert seen == [None, set()]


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
    # A merged item says nothing more; one that ended at `done` says its merge was not timed.
    assert service.stage_lines({**completed, "merged": True})[0].endswith("(total 1h38m08s)")
    assert service.stage_lines({**completed, "merged": False})[0].endswith(
        "(total 1h38m08s; done, not merged by this drain)")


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


# GRPH-2950. Window replay uses the actual receipt writer and cycle observer.
_REPO = "owner/project"
_DAY = 86400


def _job(key, pool, created, started, completed, *needs):
    return {"id": key, "pool": pool, "created_at": created, "started_at": started,
            "completed_at": completed, "needs": list(needs), "conclusion": "success"}


def _capture():
    return {
        "project_id": "demo", "p143_at": 0,
        "windows": [{"start": 0, "runner_capacity": {"linux": 4, "windows": 2, "ledger": 1},
                     "change_mix": {"fleet": 1}, "complete": True, "reverts": 0,
                     "conflict_resolutions": 1, "escaped_defects": 0}],
        "prs": [{"number": 1, "repository": _REPO, "head_sha": HEAD,
                 "created_at": -20, "merged_at": 300}],
        "runs": [{"repository": _REPO, "id": 42, "run_attempt": 1, "head_sha": HEAD,
                  "created_at": 100, "event": "pull_request", "conclusion": "success", "jobs": [
                      _job(1, "linux", 100, 110, 120),
                      _job(2, "linux", 120, 150, 180, 1),
                      _job(3, "windows", 110, 130, 210, 1),
                      _job(4, "ledger", 180, 215, 220, 2, 3),
                  ]}],
    }


def _ledger_row():
    import runpy

    receipt = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/attest_ci.py"))[
        "receipt"]
    url = f"https://github.com/{_REPO}/actions/runs/42/attempts/1"
    predicate = {"name": "suite_green", "passed": True}
    ev = receipt(commit=HEAD, branch="gb/demo", run_url=url, run_attempt="1", predicate=predicate)
    assert ev["run_ref"] == url and ev["predicates"] == [predicate]
    assert receipt(commit=HEAD, branch="gb/demo", run_url=url, run_attempt="2",
                   predicate=predicate)["run_ref"] == url[:-1] + "2"
    return {"project_id": "demo", "prd_id": "P", "head_commit": HEAD, "built_by": "author",
            "reviewed_by": "second", "evidence": [ev, _signed_off()], "status": "done"}


def test_replay_deduplicates_attempts_counts_parallel_capacity_and_reports_gaps():
    capture = _capture()
    first = capture["runs"][0]
    second = {**first, "run_attempt": 2, "conclusion": "cancelled", "jobs": [
        {**_job(1, "linux", 225, 230, 245), "conclusion": "cancelled"}]}
    trunk = {**first, "event": "push", "id": 43, "conclusion": "failure", "cause": "schema",
             "jobs": [_job(1, "ledger", 250, 255, 275)]}
    missing = {**first, "id": 44, "jobs": [_job(1, "linux", 250, None, None)]}
    limited = {**first, "id": 45, "jobs": [], "error": "rate-limited"}
    capture["runs"].extend([second, trunk, missing, limited])
    record, _, _ = note_stages({}, {"A": COMPLETE}, 299, verification={
        "project_id": "demo", "rows": {"A": _ledger_row()}, "ready": ["B"], "unread": 0})
    capture["events"] = [{"event": "verification_cycle", **record["verification"]}]
    report = drain_outcome.verification_report(capture)
    row = report["windows"][0]
    assert row["accepted_items"] == 1
    assert row["starts"] == {"pull_request": 3, "push": 1}
    assert row["attempts"] == {"pull_request": 4, "push": 1}
    # Last-finishing path 1->3->4 queue 10+10+5, execution 10+80+5,
    # plus one cancelled retry and the trunk failure.
    assert row["queue_seconds"] == {"total": 35, "p50": 5, "p90": 25}
    assert row["execution_seconds"] == 130
    assert row["runner_minutes"] == {"linux": 55 / 60, "ledger": 25 / 60, "windows": 80 / 60}
    assert row["trunk_failures"] == {"schema": 1}
    assert row["coverage"] == {
        "jobs": 7, "timed": 6, "skipped": 0, "attempts": 5, "measured": 3,
        "ready_samples": 1, "incomplete": {"incomplete timing": 1, "rate-limited": 1}}
    assert row["runner_minutes_per_merge"] is None
    assert report["comparison"] == "inconclusive"
    # Replayed pages, logs and identical job IDs in a second repository.
    capture["runs"] *= 2
    capture["prs"] *= 2
    capture["events"] *= 2
    assert drain_outcome.verification_report(capture) == report
    capture["runs"].append({**trunk, "repository": "owner/second"})
    assert drain_outcome.verification_report(capture)["windows"][0]["runner_minutes"]["ledger"] == .75


def test_cycle_reuses_scoped_reads_and_report_compares_full_post_rollout_days(
        tmp_path, monkeypatch, capsys):
    from gbfleet import observe

    planner = _Planner({"A": _ledger_row()})
    planner.project_id = "demo"
    events = []

    def record(name, fields):
        if name == "verification_cycle":
            events.append({"event": name, **fields})

    wave = Wave()
    wave.cycle.note_ready("P", ["B", "C"])
    wave.cycle.note_ready("line", ["C", "D"])
    wave.cycle.note_ready("other", ["unrelated"])
    wave.cycle.only = {"P", "line"}
    wave.review_waits = ["A: pending"]
    path = tmp_path / "stage-timings.demo.json"
    capture = _capture()
    first = capture["runs"][0]
    capture["windows"].append({**capture["windows"][0], "start": _DAY})
    # Opened in day one, merged in day two. Its first attempt also starts day two.
    capture["prs"].append({**capture["prs"][0], "number": 2, "created_at": 200,
                           "merged_at": _DAY + 300, "head_sha": "b" * 40})
    capture["runs"].append({**first, "id": 43, "head_sha": "b" * 40, "created_at": _DAY,
                            "jobs": [_job(1, "linux", _DAY, _DAY + 20, _DAY + 80)]})
    for day in (0, 1):
        final = _ledger_row()
        if day:
            final["head_commit"] = "b" * 40
            for ev in final["evidence"]:
                ev["commit"] = final["head_commit"]
            ev = final["evidence"][0]
            ev["run_ref"] = ev["run_ref"].replace("/42/", "/43/")
        for at, row in [(200, {**final, "status": "review", "review_claimed_by": "first",
                               "evidence": final["evidence"][:1]}), (299, final)]:
            planner.rows["A"] = row
            now = day * _DAY + at
            with observe.listening(record):
                until.time_stages(planner, wave, path, {"items": {"A": ""}}, clock=_Clock(now))
            expected = note_stages({}, {}, now, verification={
                "project_id": "demo", "ready": ["B", "C", "D"], "rows": {"A": row},
                "unread": 0})[0]["verification"]
            assert events[-1] == {"event": "verification_cycle", **expected}
            assert "verification" not in json.loads(path.read_text())
    assert planner.read == ["A"] * 4  # the existing stage read only, once per pass
    file = tmp_path / "capture.json"
    log = tmp_path / "gbfleet.log"
    file.write_text(json.dumps(capture))
    log.write_text("\n".join(map(json.dumps, events)))
    monkeypatch.setattr("sys.argv", ["drain_outcome", str(file), str(log)])
    drain_outcome._main()
    report = json.loads(capsys.readouterr().out)
    assert report["comparison"] == "comparable", report["reasons"]
    before, after = report["windows"]
    assert [before["opened"], after["opened"]] == [1, 0]
    assert [before["open_at_end"], after["open_at_end"]] == [1, 0]
    assert after["starts"] == {"pull_request": 1}
    assert after["runner_minutes_per_merge"] == 1
    for result in report["windows"]:
        assert result["merges_per_hour"] == 1 / 24
        assert result["controls"]["ready_backlog"] == 3
        assert result["accepted_items"] == result["repeat_reviews"] == 1
        assert result["reverts"] == result["escaped_defects"] == 0
        assert result["conflict_resolutions"] == 1
    # No unattended rollout inference from uneven, short or partial samples.
    for key in ("change_mix", "runner_capacity", "reverts", "escaped_defects", "complete"):
        value = capture["windows"][1].pop(key)
        assert drain_outcome.verification_report(capture, events)["comparison"] == "inconclusive"
        capture["windows"][1][key] = value
    assert drain_outcome.verification_report(
        capture, [{**ev, "ready": None} for ev in events])["comparison"] == "inconclusive"
    assert drain_outcome.verification_report(
        {**capture, "p143_at": 1}, events)["comparison"] == "inconclusive"


def test_missing_or_impossible_measurements_are_not_zeroes():
    capture = _capture()
    run = capture["runs"][0]
    run["jobs"][0]["needs"] = [4]
    row = drain_outcome.verification_report(capture)["windows"][0]
    assert row["queue_seconds"]["p50"] is None
    assert row["coverage"]["incomplete"]["dependency cycle"] == 1
    assert row["accepted_items"] is row["repeat_reviews"] is None
    run["jobs"] = [_job(1, "linux", 200, 199, 205)]
    assert drain_outcome.verification_report(capture)["windows"][0]["coverage"]["measured"] == 0
    run["jobs"] = [_job(1, "linux", 200, 210, 205)]
    assert drain_outcome.verification_report(capture)["windows"][0]["coverage"]["timed"] == 0


def test_capacity_clipped_at_midnight_and_identity_scoped_to_project():
    capture = _capture()
    capture["windows"].append({**capture["windows"][0], "start": _DAY})
    run = capture["runs"][0]
    run["jobs"] = [_job(1, "linux", _DAY - 70, _DAY - 60, _DAY + 120)]
    capture["runs"].append({**run, "project_id": "other", "id": 200})
    before, after = drain_outcome.verification_report(capture)["windows"]
    assert before["runner_minutes"]["linux"] == 1
    assert after["runner_minutes"]["linux"] == 2
    assert before["starts"] == {"pull_request": 1}
    assert after["starts"] == {} and after["runner_minutes_per_merge"] is None


def test_ready_samples_reuse_only_the_project_and_scope_candidates(tmp_path):
    from gbfleet import observe

    planner = _Planner({})
    planner.project_id = "demo"
    for key in ("GRPH-P1", "line"):
        existing = '{"items":{}}\n'
        (tmp_path / key).write_text(existing)
        for n in (1, 100):
            wave = Wave()
            expected = sorted(f"A-{i}" for i in range(n))
            wave.cycle.note_ready(key, expected)
            emissions = []
            with observe.listening(lambda event, fields: emissions.append((event, fields))):
                until.time_stages(planner, wave, tmp_path / key, {}, clock=_Clock())
            assert [fields["ready"] for event, fields in emissions
                    if event == "verification_cycle"] == [expected]
            assert planner.read == []
            assert (tmp_path / key).read_text() == existing  # idle did not rewrite state


def test_verification_ignores_wrong_head_failed_attempt_and_self_review():
    for defect in ("head", "receipt", "run", "reviewer", "project"):
        row = _ledger_row()
        capture = _capture()
        if defect == "head":
            row["head_commit"] = "b" * 40
        elif defect == "receipt":
            row["evidence"][0]["predicates"][0]["passed"] = False
        elif defect == "run":
            capture["runs"][0]["conclusion"] = "failure"
        elif defect == "reviewer":
            row["reviewed_by"] = row["built_by"]
        record = note_stages({}, {}, 200, verification={
            "project_id": "other" if defect == "project" else "demo", "ready": ["B"],
            "rows": {"A": row}, "unread": 0})[0]
        event = {"event": "verification_cycle", **record["verification"]}
        window = drain_outcome.verification_report(capture, [event])["windows"][0]
        assert window["accepted_items"] is None
        assert window["coverage"]["incomplete"]["unmatched merge"] == 1
