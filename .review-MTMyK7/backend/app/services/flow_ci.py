"""CI timings: how long each finished CI run on an item's pull request waited and ran
(GRPH-2979, P146 "CI and merge timings" part 1).

WHERE THE TIMES COME FROM. `ci_pull` already reads a head's check-runs (or Actions jobs) to
write `suite_green`. When that read reaches a verdict, it hands the same entries to `store()`,
which keeps one `FlowCiJob` row per job. A head whose `suite_green` the project's own workflow
already posted through the CI gate is never read for a verdict, so `ci_pull` reads its
timings once in a bounded, timing-only pass that writes no attestation (GRPH-3036). A head
that is never read has no timings, and that is reported as not measured; when the read
could not be made, the reason names the missing permission or token.

WHAT A JOB HOLDS. `queued_at` is when the job asked for a runner (an Actions job's
`created_at`; a check-run carries no such time), `started_at` when a runner took it, and
`completed_at` when it finished. Runner wait is `started - queued`; running is
`completed - started`.

NOT MEASURED IS NOT ZERO. A job with no start or no end time makes its whole run not
measured, and such a run is absent from every average. A job with no queue time has its
runner wait unmeasured but its running time still counts. A forge that cannot be read writes
nothing here, so the period reads as not measured and the summary carries the reason.

CI OVERLAPS REVIEW. These rows are never added to the stage record's total
(`flow_stages`); the run's elapsed time is the union of its jobs' intervals, so jobs that ran
side by side are counted once.
"""
# area: fleet
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CiPullNote, FlowCiJob, Item, utcnow
from app.services import flow_stages

NOT_MEASURED_MISSING_TIME = "a job in this run has no start or end time"
NOT_MEASURED_NO_RUNS = "no finished CI run was read for this period"
#: What the CI panel says beside the stage bar (P146 "CI and merge timings" part 2).
CI_PANEL_LABEL = "CI overlaps review: shown beside the stages, never added to the total"


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite hands datetimes back naive; every stored time here is UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_time(value) -> datetime | None:
    """A forge timestamp (`2026-12-25T01:02:03Z`) as an aware datetime, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _aware(parsed)


def _run_key(entry: dict, commit: str) -> str:
    """Jobs of one run share this. Actions: run id and attempt; check-runs: the suite."""
    run_id = entry.get("run_id")
    if run_id is not None and not isinstance(run_id, bool):
        attempt = entry.get("run_attempt")
        return f"run:{run_id}:{attempt if attempt is not None else 1}"
    suite = entry.get("check_suite")
    if isinstance(suite, dict) and suite.get("id") is not None:
        return f"suite:{suite['id']}"
    return f"head:{commit.lower()}"


def _job_key(entry: dict) -> str:
    if entry.get("id") is not None and not isinstance(entry.get("id"), bool):
        return str(entry["id"])
    return f"{entry.get('name') or ''}@{entry.get('started_at') or ''}"


#: GRPH-3036. Why the box could not read one project's CI timings, kept for every worker as a
#: `ci_pull_notes` row keyed by this prefix and the project. Its tail never names a commit, so
#: the done gate's `refusal_clause` (which matches the text after the last `@`) never reads it.
READ_ERROR_PREFIX = "flow-ci-read/"


def _read_error_key(project_id: str) -> str:
    return f"{READ_ERROR_PREFIX}{project_id}"


def note_read_error(db: Session, project_id: str, text: str) -> None:
    """Keep (or, with an empty `text`, clear) why `project_id`'s CI timings could not be read.

    Written by `ci_pull` on every read it makes for a project, the timing-only read included;
    the last outcome wins. Commits its own row.
    """
    if not project_id:
        return
    key = _read_error_key(project_id)
    row = db.get(CiPullNote, key)
    if not text:
        if row is not None:
            db.delete(row)
            db.commit()
        return
    if row is None:
        db.add(CiPullNote(key=key, body=text, updated_at=utcnow()))
    elif row.body != text:
        row.body = text
        row.updated_at = utcnow()
    else:
        return
    db.commit()


def read_error(db: Session, project_id: str) -> str | None:
    """Why the last read of `project_id`'s CI could not be made, or None."""
    row = db.get(CiPullNote, _read_error_key(project_id)) if project_id else None
    return (row.body or None) if row is not None else None


def stored(db: Session, item_id: str, commit: str) -> bool:
    """Whether any job is already kept for `item_id` at `commit` (GRPH-3036)."""
    return db.scalar(select(FlowCiJob.id).where(
        FlowCiJob.item_id == item_id, FlowCiJob.head_commit == commit).limit(1)) is not None


def store(db: Session, item: Item, commit: str, entries: list) -> int:
    """Keep the times of every finished job in `entries` for `item` at `commit`.

    Idempotent: a job already stored for this item and head is skipped. Entries that are not
    finished jobs (a queued workflow run with no job yet) are skipped. Returns how many rows
    were added. Commits its own rows.
    """
    if not commit or not entries:
        return 0
    have = set(db.scalars(select(FlowCiJob.job_key).where(
        FlowCiJob.item_id == item.id, FlowCiJob.head_commit == commit)).all())
    added = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "").lower() != "completed":
            continue
        key = _job_key(entry)
        if key in have:
            continue
        have.add(key)
        db.add(FlowCiJob(
            project_id=item.project_id, item_id=item.id, head_commit=commit,
            run_key=_run_key(entry, commit), job_key=key,
            name=str(entry.get("name") or ""),
            conclusion=str(entry.get("conclusion") or "").lower(),
            # A check-run has no queue time; `created_at` is the Actions job's.
            queued_at=parse_time(entry.get("created_at")),
            started_at=parse_time(entry.get("started_at")),
            completed_at=parse_time(entry.get("completed_at")),
            recorded_at=utcnow(),
        ))
        added += 1
    if added:
        db.commit()
    return added


def _seconds(a: datetime | None, b: datetime | None) -> float | None:
    if a is None or b is None:
        return None
    return max(0.0, (b - a).total_seconds())


def _union_seconds(intervals: list[tuple[datetime, datetime]]) -> float:
    """Total time covered by the intervals, overlaps counted once."""
    total = 0.0
    cur_start: datetime | None = None
    cur_end: datetime | None = None
    for start, end in sorted(intervals):
        if end < start:
            continue
        if cur_end is None or start > cur_end:
            if cur_end is not None:
                total += (cur_end - cur_start).total_seconds()
            cur_start, cur_end = start, end
        elif end > cur_end:
            cur_end = end
    if cur_end is not None:
        total += (cur_end - cur_start).total_seconds()
    return total


def run_timing(jobs: list[FlowCiJob]) -> dict:
    """One run's timings: per job, and the run's elapsed time with overlap counted once.

    `measured` is False when any job lacks a start or end time; the run's elapsed time is
    then None and the run is left out of averages.
    """
    rows = []
    intervals: list[tuple[datetime, datetime]] = []
    measured = bool(jobs)
    for job in sorted(jobs, key=lambda j: (_aware(j.started_at) or datetime.max.replace(
            tzinfo=timezone.utc), j.name)):
        queued, started, completed = (_aware(job.queued_at), _aware(job.started_at),
                                      _aware(job.completed_at))
        job_measured = started is not None and completed is not None
        if not job_measured:
            measured = False
        else:
            intervals.append((queued if queued is not None and queued <= started else started,
                              completed))
        rows.append({
            "name": job.name,
            "conclusion": job.conclusion,
            "runner_wait_seconds": _seconds(queued, started) if started else None,
            "running_seconds": _seconds(started, completed),
            "measured": job_measured,
        })
    first = jobs[0] if jobs else None
    return {
        "item_id": first.item_id if first else None,
        "commit": first.head_commit if first else None,
        "run_key": first.run_key if first else None,
        "measured": measured,
        "reason": None if measured else NOT_MEASURED_MISSING_TIME,
        "elapsed_seconds": _union_seconds(intervals) if measured else None,
        "jobs": rows,
    }


def _group(jobs: list[FlowCiJob]) -> list[list[FlowCiJob]]:
    runs: dict[tuple[str, str, str], list[FlowCiJob]] = {}
    for job in jobs:
        runs.setdefault((job.item_id, job.head_commit, job.run_key), []).append(job)
    return list(runs.values())


def item_runs(db: Session, item_id: str) -> list[dict]:
    """Every stored run on one item, oldest first."""
    jobs = db.scalars(select(FlowCiJob).where(FlowCiJob.item_id == item_id)
                      .order_by(FlowCiJob.id)).all()
    return [run_timing(run) for run in _group(list(jobs))]


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def summary(db: Session, project_id: str, start: datetime | None = None,
            end: datetime | None = None, *, forge_error: str | None = None,
            item_ids: set[str] | None = None) -> dict:
    """Average CI timings over the runs that finished in [start, end).

    `item_ids`, when given, keeps only the runs on those items (the Flow page's filters);
    an empty set keeps none.

    Only measured runs enter the averages; `not_measured` counts the rest. With no measured
    run every average is None and `reason` says why — the forge's read error when one is
    given, else the one `ci_pull` last noted for this project (a missing permission or
    token, GRPH-3036), else that no run was read. Never zero for an absence.
    """
    q = select(FlowCiJob).where(FlowCiJob.project_id == project_id)
    if item_ids is not None:
        q = q.where(FlowCiJob.item_id.in_(item_ids))
    jobs = list(db.scalars(q.order_by(FlowCiJob.id)).all())
    start, end = _aware(start), _aware(end)

    def finished_in(run: list[FlowCiJob]) -> bool:
        ends = [_aware(j.completed_at) for j in run if j.completed_at is not None]
        stamp = max(ends) if ends else _aware(max(j.recorded_at for j in run))
        return (start is None or stamp >= start) and (end is None or stamp < end)

    timings = [run_timing(run) for run in _group(jobs) if finished_in(run)]
    measured = [t for t in timings if t["measured"]]
    waits = [j["runner_wait_seconds"] for t in measured for j in t["jobs"]
             if j["runner_wait_seconds"] is not None]
    running = [j["running_seconds"] for t in measured for j in t["jobs"]
               if j["running_seconds"] is not None]
    reason = None
    if not measured:
        forge_error = forge_error or read_error(db, project_id)
        reason = (f"the forge could not be read: {forge_error}" if forge_error
                  else NOT_MEASURED_NO_RUNS)
    return {
        "measured": bool(measured),
        "reason": reason,
        "runs": len(measured),
        "not_measured": len(timings) - len(measured),
        "mean_elapsed_seconds": _mean([t["elapsed_seconds"] for t in measured]),
        "mean_job_runner_wait_seconds": _mean(waits),
        "mean_job_running_seconds": _mean(running),
        # CI runs while the item is in review; it is shown beside the stages, never summed.
        "overlaps": "review",
        "label": CI_PANEL_LABEL,
        "in_total": False,
    }


def _no_runs_reason(db: Session, project_id: str) -> str:
    error = read_error(db, project_id)
    return f"the forge could not be read: {error}" if error else NOT_MEASURED_NO_RUNS


def item_view(db: Session, item: Item, *, now: datetime | None = None) -> dict:
    """One item as the Flow page draws it: the stage bar, and the CI panel beside it.

    The stage bar holds only stages (`flow_stages.item_timeline`) and its parts add up to
    its total. CI has its own panel, labelled as overlapping with review; no CI time is
    ever part of the bar or its total, however long the runs took.
    """
    timeline = flow_stages.item_timeline(db, item, now=now)
    runs = item_runs(db, item.id)
    return {
        "item": timeline["item"],
        "stage_bar": {
            "stages": timeline["stages"],
            "ready_to_merged_hours": timeline["ready_to_merged_hours"],
            "handout_to_merged_hours": timeline["handout_to_merged_hours"],
            "measured": timeline["measured"],
        },
        "ci": {
            "overlaps": "review",
            "label": CI_PANEL_LABEL,
            "in_total": False,
            "measured": any(r["measured"] for r in runs),
            "reason": None if any(r["measured"] for r in runs) else (
                NOT_MEASURED_MISSING_TIME if runs else _no_runs_reason(db, item.project_id)),
            "runs": runs,
        },
    }
