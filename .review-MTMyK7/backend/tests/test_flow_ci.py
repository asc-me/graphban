"""CI timings (GRPH-2979, P146 "CI and merge timings" part 1).

The box keeps the times of each finished CI run on an item's pull request — runner wait,
running and result, per job — from the CI read `ci_pull` already makes. Acceptance:

- a stored run with parallel jobs reports runner wait and running time per job, and counts
  overlapping jobs once in elapsed time;
- a run with a missing start time is counted as not measured and is absent from the averages;
- a test counts forge requests over one cycle with 50 open items and finds no more than before
  the change (part 3);
- the stage bar holds only stages and adds up to the total; CI has its own panel, labelled as
  overlapping with review, and is never part of the total (part 2).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.models import FlowCiJob, FlowStage
from app.services import ci_pull, flow_ci
from app.services import flow_stages as fs
from tests.test_ci_pull import _Resp, _github, _item, _quiet_pull, _sha, _suite, db  # noqa: F401

T0 = "2026-12-25T01:00:00Z"


def _at(minute: int, second: int = 0) -> str:
    return f"2026-12-25T01:{minute:02d}:{second:02d}Z"


def _job(job_id, name, *, queued=T0, started=None, completed=None, conclusion="success",
         run_id=77, attempt=1):
    return {"id": job_id, "run_id": run_id, "run_attempt": attempt, "name": name,
            "status": "completed", "conclusion": conclusion, "created_at": queued,
            "started_at": started, "completed_at": completed,
            "html_url": f"https://github.com/asc-me/graphban/actions/runs/{run_id}/job/{job_id}"}


def _actions(monkeypatch, jobs, run_id=77):
    """Check-runs refused (fine-grained token), so the Actions route answers with `jobs`."""
    def respond(url, headers):
        if "/check-runs" in url:
            return _Resp(403)
        if url.split("?")[0].endswith("/actions/runs"):
            return _Resp(200, {"total_count": 1, "workflow_runs": [
                {"id": run_id, "status": "completed", "conclusion": "success",
                 "html_url": f"https://github.com/asc-me/graphban/actions/runs/{run_id}"}]})
        if f"/runs/{run_id}/jobs" in url:
            return _Resp(200, {"total_count": len(jobs), "jobs": jobs})
        return _Resp(404)
    return _github(monkeypatch, respond)


def test_parallel_jobs_report_wait_and_running_per_job_and_overlap_counts_once(db, monkeypatch):
    head = _sha("parallel")
    item = _item(db, head=head)
    _actions(monkeypatch, [
        _job(1, "backend", started=_at(1), completed=_at(5)),
        _job(2, "frontend", started=_at(3), completed=_at(7)),
    ])
    ci_pull.run_once(db, now=0)

    [run] = flow_ci.item_runs(db, item.id)
    assert run["measured"] is True
    assert run["commit"] == head
    by_name = {j["name"]: j for j in run["jobs"]}
    assert by_name["backend"]["runner_wait_seconds"] == 60
    assert by_name["backend"]["running_seconds"] == 240
    assert by_name["frontend"]["runner_wait_seconds"] == 180
    assert by_name["frontend"]["running_seconds"] == 240
    assert by_name["backend"]["conclusion"] == "success"
    # 01:00 to 01:07: the two jobs overlap from 01:03 to 01:05, counted once (not 60+240+180+240).
    assert run["elapsed_seconds"] == 420
    # The gate still got its verdict from the same read.
    db.refresh(item)
    assert _suite(item)

    s = flow_ci.summary(db, item.project_id)
    assert s["measured"] is True and s["runs"] == 1 and s["not_measured"] == 0
    assert s["mean_elapsed_seconds"] == 420
    assert s["mean_job_runner_wait_seconds"] == 120
    assert s["mean_job_running_seconds"] == 240
    assert s["overlaps"] == "review"


def test_a_run_with_a_missing_start_is_not_measured_and_left_out_of_averages(db):
    good = _item(db, head=_sha("good"))
    bad = _item(db, head=_sha("bad"))
    flow_ci.store(db, good, _sha("good"), [_job(10, "test", started=_at(1), completed=_at(3))])
    flow_ci.store(db, bad, _sha("bad"), [
        _job(20, "test", started=_at(0, 30), completed=_at(30), run_id=88),
        _job(21, "lint", started=None, completed=_at(30), run_id=88),
    ])

    [bad_run] = flow_ci.item_runs(db, bad.id)
    assert bad_run["measured"] is False
    assert bad_run["elapsed_seconds"] is None
    assert bad_run["reason"] == flow_ci.NOT_MEASURED_MISSING_TIME
    lint = next(j for j in bad_run["jobs"] if j["name"] == "lint")
    assert lint["running_seconds"] is None and lint["runner_wait_seconds"] is None

    s = flow_ci.summary(db, good.project_id)
    assert s["runs"] == 1 and s["not_measured"] == 1
    # Only the good run: a 29.5-minute job in the bad run would pull these up if it counted.
    assert s["mean_elapsed_seconds"] == 180
    assert s["mean_job_running_seconds"] == 120
    assert s["mean_job_runner_wait_seconds"] == 60


def test_a_second_read_of_the_same_head_stores_nothing_new(db):
    item = _item(db, head=_sha("again"))
    jobs = [_job(30, "test", started=_at(1), completed=_at(2))]
    assert flow_ci.store(db, item, _sha("again"), jobs) == 1
    assert flow_ci.store(db, item, _sha("again"), jobs) == 0
    assert len(db.scalars(select(FlowCiJob).where(FlowCiJob.item_id == item.id)).all()) == 1


def test_a_check_run_has_no_queue_time_so_runner_wait_is_unmeasured_not_zero(db, monkeypatch):
    head = _sha("checkrun")
    item = _item(db, head=head)
    _github(monkeypatch, lambda url, headers: _Resp(200, {"total_count": 1, "check_runs": [{
        "id": 5, "name": "test", "status": "completed", "conclusion": "success",
        "check_suite": {"id": 9}, "started_at": _at(1), "completed_at": _at(4),
        "html_url": "https://github.com/asc-me/graphban/runs/5"}]}))
    ci_pull.run_once(db, now=0)
    [run] = flow_ci.item_runs(db, item.id)
    assert run["measured"] is True
    assert run["run_key"] == "suite:9"
    [job] = run["jobs"]
    assert job["runner_wait_seconds"] is None
    assert job["running_seconds"] == 180
    assert flow_ci.summary(db, item.project_id)["mean_job_runner_wait_seconds"] is None


def test_an_unread_forge_is_not_measured_with_its_reason(db, monkeypatch):
    item = _item(db, head=_sha("unread"))
    _github(monkeypatch, lambda url, headers: _Resp(401))
    ci_pull.run_once(db, now=0)
    assert flow_ci.item_runs(db, item.id) == []
    s = flow_ci.summary(db, item.project_id, forge_error=ci_pull.last_error())
    assert s["measured"] is False
    assert s["mean_elapsed_seconds"] is None
    assert "401" in s["reason"]
    # GRPH-3036: the page passes no forge error; the box's own note for the project names it.
    assert "401" in flow_ci.summary(db, item.project_id)["reason"]


def test_the_period_bounds_select_runs_by_when_they_finished(db):
    item = _item(db, head=_sha("period"))
    flow_ci.store(db, item, _sha("period"), [_job(40, "test", started=_at(1), completed=_at(2))])
    after = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    before = datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc)
    assert flow_ci.summary(db, item.project_id, start=after)["runs"] == 0
    assert flow_ci.summary(db, item.project_id, start=before, end=after)["runs"] == 1


def test_a_timing_that_cannot_be_stored_never_costs_the_verdict(db, monkeypatch):
    head = _sha("boom")
    item = _item(db, head=head)
    _actions(monkeypatch, [_job(50, "test", started=_at(1), completed=_at(2))])

    def explode(*a, **k):
        raise RuntimeError("timings broke")
    monkeypatch.setattr(flow_ci, "store", explode)
    ci_pull.run_once(db, now=0)
    db.refresh(item)
    [(receipt, preds)] = _suite(item)
    assert preds[0]["passed"] is True


# ---- part 3: no forge request is added per item ------------------------------------------

_OPEN_ITEMS = 50


def _open_items(db, tag: str) -> list:
    """50 items in review, each on its own pull request with its own head."""
    return [_item(db, head=_sha(f"{tag}-{n}"),
                  github_url=f"https://github.com/asc-me/graphban/pull/{1000 + n}")
            for n in range(_OPEN_ITEMS)]


def _one_cycle(db, monkeypatch, tag: str) -> tuple[list, list]:
    """One `ci_pull` cycle over 50 fresh open items on the Actions route; its forge calls."""
    ci_pull.reset_state()
    items = _open_items(db, tag)
    calls = _actions(monkeypatch, [
        _job(1, "backend", started=_at(1), completed=_at(5)),
        _job(2, "frontend", started=_at(3), completed=_at(7)),
    ])
    ci_pull.run_once(db, now=0)
    return items, calls


def test_one_cycle_over_50_open_items_makes_no_more_forge_requests_than_before(db, monkeypatch):
    """Storing CI timings reads the entries the verdict read already fetched: not one call more.

    "Before the change" is the same cycle with the timing hook made a no-op. Sabotage: have
    `flow_ci.store` fetch the run again (an `httpx.get` per item) and the counts part.
    """
    hook = ci_pull._store_timings
    monkeypatch.setattr(ci_pull, "_store_timings", lambda *a, **k: None)
    before_items, before = _one_cycle(db, monkeypatch, "before")
    assert all(flow_ci.item_runs(db, i.id) == [] for i in before_items)
    monkeypatch.setattr(ci_pull, "_store_timings", hook)

    after_items, after = _one_cycle(db, monkeypatch, "after")
    # Every item was read and its timings kept, so the hook really ran in this cycle.
    assert all(len(flow_ci.item_runs(db, i.id)) == 1 for i in after_items)
    assert before, "the baseline cycle made no forge request at all"
    assert len(after) <= len(before)
    # Same routes, too: no new kind of request rides along under the same count.
    assert sorted(c["url"].split("?")[0].rsplit("/", 1)[-1] for c in after) == sorted(
        c["url"].split("?")[0].rsplit("/", 1)[-1] for c in before)


def test_storing_timings_never_calls_the_forge(db, monkeypatch):
    item = _item(db, head=_sha("offline"))

    def refuse(*a, **k):
        raise AssertionError("flow_ci.store reached the forge")
    monkeypatch.setattr(ci_pull.httpx, "get", refuse)
    monkeypatch.setattr(ci_pull.httpx, "post", refuse)
    assert flow_ci.store(db, item, _sha("offline"), [
        _job(60, "test", started=_at(1), completed=_at(2))]) == 1


# ---- part 2: the stage bar holds only stages; CI is its own panel -------------------------

def _walk(db, item, start: datetime) -> datetime:
    """A closed ready -> building -> waiting for review -> reviewing -> waiting to merge walk.

    Returns its end. Review lasts 01:10 to 01:20, so a CI run inside it overlaps review.
    """
    db.execute(delete(FlowStage).where(FlowStage.item_id == item.id))
    cuts = [(fs.READY, 0, 5), (fs.BUILDING, 5, 10), (fs.WAITING_FOR_REVIEW, 10, 12),
            (fs.REVIEWING, 12, 20), (fs.WAITING_TO_MERGE, 20, 22)]
    for stage, a, b in cuts:
        db.add(FlowStage(project_id=item.project_id, item_id=item.id, stage=stage,
                         started_at=start + timedelta(minutes=a),
                         ended_at=start + timedelta(minutes=b), derived=False))
    db.commit()
    return start + timedelta(minutes=22)


def test_the_stage_bar_holds_only_stages_and_adds_up_without_ci(db):
    item = _item(db, head=_sha("bar"))
    start = datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc)
    _walk(db, item, start)
    # A long CI run during review, with parallel jobs: 01:11 to 01:19, plus a job that ran
    # past merge. None of it may reach the bar.
    flow_ci.store(db, item, _sha("bar"), [
        _job(70, "backend", queued=_at(10), started=_at(11), completed=_at(19)),
        _job(71, "frontend", queued=_at(10), started=_at(12), completed=_at(30)),
    ])

    view = flow_ci.item_view(db, item)
    bar = view["stage_bar"]
    assert [s["stage"] for s in bar["stages"]] == [
        fs.READY, fs.BUILDING, fs.WAITING_FOR_REVIEW, fs.REVIEWING, fs.WAITING_TO_MERGE]
    assert set(s["stage"] for s in bar["stages"]) <= set(fs.STAGES)
    total = bar["ready_to_merged_hours"]
    assert total == pytest.approx(22 / 60)
    assert sum(s["hours"] for s in bar["stages"]) == pytest.approx(total)
    # The same total the stage record reports on its own: CI added nothing.
    assert total == pytest.approx(fs.item_timeline(db, item)["ready_to_merged_hours"])

    ci = view["ci"]
    assert ci["overlaps"] == "review" and ci["in_total"] is False
    assert "overlaps review" in ci["label"] and "never added to the total" in ci["label"]
    [run] = ci["runs"]
    assert run["measured"] is True and run["elapsed_seconds"] == 20 * 60
    assert ci["measured"] is True and ci["reason"] is None

    s = flow_ci.summary(db, item.project_id)
    assert s["in_total"] is False and s["label"] == flow_ci.CI_PANEL_LABEL


def test_an_item_with_no_ci_shows_the_panel_as_not_measured_not_zero(db):
    item = _item(db, head=_sha("noci"))
    _walk(db, item, datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc))
    view = flow_ci.item_view(db, item)
    assert view["stage_bar"]["ready_to_merged_hours"] == pytest.approx(22 / 60)
    ci = view["ci"]
    assert ci["runs"] == [] and ci["measured"] is False
    assert ci["reason"] == flow_ci.NOT_MEASURED_NO_RUNS


# ---- GRPH-3036: heads whose own workflow already posted `suite_green` ---------------------

def _gate_answered(db, tag: str, *, status: str = "review"):
    """An item whose head got `suite_green` from the CI gate (adapter `github-actions`)."""
    head = _sha(tag)
    item = _item(db, head=head, github_url=f"https://github.com/asc-me/graphban/pull/"
                 f"{int(head[:6], 16) % 9000 + 100}", evidence=[{
                     "kind": "attestation", "adapter": "github-actions", "commit": head,
                     "run_ref": "https://github.com/asc-me/graphban/actions/runs/77",
                     "predicates": [{"name": "suite_green", "passed": True, "detail": "ok"}]}])
    if status != "review":
        item = ci_pull.items_svc.update_item(db, item.id, status=status)
    return item


def test_a_head_answered_by_the_ci_gate_has_its_jobs_stored_and_nothing_else_changes(
        db, monkeypatch):
    item = _gate_answered(db, "gate-answered")
    evidence, status = list(item.evidence), item.status
    calls = _actions(monkeypatch, [
        _job(1, "backend", started=_at(1), completed=_at(5)),
        _job(2, "frontend", started=_at(3), completed=_at(7)),
    ])
    ci_pull.run_once(db, now=0)

    assert calls, "the answered head was never read"
    [run] = flow_ci.item_runs(db, item.id)
    assert run["measured"] is True and run["elapsed_seconds"] == 420
    db.refresh(item)
    # Timing only: no attestation written, no status or evidence change.
    assert item.evidence == evidence
    assert item.status == status
    s = flow_ci.summary(db, item.project_id)
    assert s["measured"] is True and s["runs"] == 1
    assert flow_ci.item_view(db, item)["ci"]["measured"] is True


def test_a_head_whose_timings_are_stored_is_not_read_again(db, monkeypatch):
    _gate_answered(db, "read-once")
    calls = _actions(monkeypatch, [_job(1, "test", started=_at(1), completed=_at(2))])
    ci_pull.run_once(db, now=0)
    first = len(calls)
    assert first > 0
    ci_pull.run_once(db, now=10_000)
    assert len(calls) == first


def test_a_head_whose_jobs_are_still_running_is_stored_once_they_finish(db, monkeypatch):
    item = _gate_answered(db, "still-running")
    running = dict(_job(2, "frontend", started=_at(3), completed=None),
                   status="in_progress", conclusion=None)
    _actions(monkeypatch, [_job(1, "backend", started=_at(1), completed=_at(5)), running])
    ci_pull.run_once(db, now=0)
    assert flow_ci.item_runs(db, item.id) == []

    _actions(monkeypatch, [_job(1, "backend", started=_at(1), completed=_at(5)),
                           _job(2, "frontend", started=_at(3), completed=_at(7))])
    ci_pull.run_once(db, now=10_000)
    [run] = flow_ci.item_runs(db, item.id)
    assert len(run["jobs"]) == 2


def test_a_done_item_signed_off_on_the_gate_verdict_still_gets_its_timings(db, monkeypatch):
    item = _gate_answered(db, "done-already", status="done")
    _actions(monkeypatch, [_job(1, "test", started=_at(1), completed=_at(2))])
    ci_pull.run_once(db, now=0)
    assert len(flow_ci.item_runs(db, item.id)) == 1


def test_timing_reads_are_bounded_per_pass(db, monkeypatch):
    items = [_gate_answered(db, f"bounded-{n}") for n in range(ci_pull.TIMING_PER_PASS + 3)]
    _actions(monkeypatch, [_job(1, "test", started=_at(1), completed=_at(2))])
    ci_pull.run_once(db, now=0)
    read = [i for i in items if flow_ci.item_runs(db, i.id)]
    assert len(read) == ci_pull.TIMING_PER_PASS
    ci_pull.run_once(db, now=10_000)
    assert all(flow_ci.item_runs(db, i.id) for i in items)


def test_an_unreadable_timing_names_the_missing_permission(db, monkeypatch):
    item = _gate_answered(db, "no-permission")
    _github(monkeypatch, lambda url, headers: _Resp(403))
    ci_pull.run_once(db, now=0)
    assert flow_ci.item_runs(db, item.id) == []
    s = flow_ci.summary(db, item.project_id)
    assert s["measured"] is False
    assert "Actions: Read" in s["reason"]
    assert s["reason"] != flow_ci.NOT_MEASURED_NO_RUNS
    assert "Actions: Read" in flow_ci.item_view(db, item)["ci"]["reason"]
    # The Flow sentence is never a done-gate sentence for the head.
    assert ci_pull.refusal_clause([item.head_commit], db) == ""


def test_an_unreadable_timing_names_the_missing_token(db, monkeypatch):
    item = _gate_answered(db, "no-token")
    monkeypatch.setattr(ci_pull.settings, "github_token", "", raising=False)
    calls = _github(monkeypatch, lambda url, headers: _Resp(200, {}))
    ci_pull.run_once(db, now=0)
    assert calls == []
    reason = flow_ci.summary(db, item.project_id)["reason"]
    assert ci_pull.NO_TOKEN in reason
