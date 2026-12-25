"""CI timings (GRPH-2979, P146 "CI and merge timings" part 1).

The box keeps the times of each finished CI run on an item's pull request — runner wait,
running and result, per job — from the CI read `ci_pull` already makes. Acceptance:

- a stored run with parallel jobs reports runner wait and running time per job, and counts
  overlapping jobs once in elapsed time;
- a run with a missing start time is counted as not measured and is absent from the averages.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from app.models import FlowCiJob
from app.services import ci_pull, flow_ci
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
                {"id": run_id, "html_url": f"https://github.com/asc-me/graphban/actions/runs/{run_id}"}]})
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
    assert flow_ci.summary(db, item.project_id)["reason"] == flow_ci.NOT_MEASURED_NO_RUNS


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
