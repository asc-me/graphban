"""decompose_prd that answers inside the proxy's timeout, or says how to resume (GRPH-2377).

A decompose of GRPH-P121 (4 implementable sections, 14 pieces) took 125–290 s on the box.
The web proxy gives up at 120 s (`response_header_timeout` in web/Caddyfile) and MCP
clients sooner, so the caller got a 504 or "The operation timed out" and no answer, while
a `create=true` kept filing items behind the dropped connection.

`run` does the work on a worker thread with its own session and waits `INLINE_SECONDS`.
Done by then, the caller gets the reply as before. Not done, the caller gets a reply that
says so — `pending: true`, a `job` id, and how to resume — and the work carries on:

- Sending the SAME call again (same PRD, same body, same arguments) joins that job, waits
  again, and returns its result once it is done. A pending `create=true` is never started a
  second time by the resend: the resend is the same job.
- `GET /api/prds/{prd_id}/decompose/jobs/{job}` reads it without waiting.

**The job is a `decompose_jobs` row, not process memory.** On Postgres the API runs several
worker processes (`serve.effective_workers`), and a resend or a poll lands on whichever is
free. The row's unique `live_key` is the call's hash, so inserting it is the claim: one
worker runs a given call and every other worker finds that row, waits on it by reading it,
and answers from it. `_LOCAL` holds only what cannot cross a process — the thread's event
and the exception object — so the worker that owns a job wakes at once and raises the
error with its own type; another worker raises the recorded text.

The owning worker writes `heartbeat_at` every `BEAT_SECONDS` while the job runs. A `running`
row whose heartbeat is older than `STALE_SECONDS` belongs to a process that died (a restart).
It reads as `lost`, never as still running, and a resend then claims the call again — for
`create=true` that is the rerun GRPH-1995 already makes safe.

A finished job answers one resend, within `RESUME_SECONDS` of finishing; the next identical
call is a new decompose. Reading the finished job through the GET collects it the same way:
a result the caller has already read is not handed to its next identical call (GRPH-3172).
A resend that finds the job already finished gets `computed_seconds_ago` with the result,
because nothing was read again for it. The row stays readable by the GET, by its id, for
`RESULT_TTL_SECONDS`.
"""
# area: core
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app import errors
from app.models import DecomposeJob

logger = logging.getLogger("graphban.decompose")

#: How long a call waits for its decompose before answering `pending`. Under the proxy's
#: 120 s and the 60 s an MCP client commonly allows, with room for the rest of the request.
INLINE_SECONDS = 45.0
#: How long a finished job's result stays readable by the GET.
RESULT_TTL_SECONDS = 3600.0
#: How long after finishing a job still answers a resend. Later, the resend is a new
#: decompose: a result nobody came back for is not handed to a fresh call as current.
RESUME_SECONDS = 600.0
#: How often the owning worker writes the job's heartbeat.
BEAT_SECONDS = 5.0
#: A running job with no heartbeat for this long is lost. Twelve missed beats: a slow
#: database delays a beat by seconds, and calling a live `create=true` dead would start a
#: second one beside it.
STALE_SECONDS = 60.0
#: How often a worker that does not own the job reads its row while waiting on it.
POLL_SECONDS = 0.25


class DecomposeJobFailed(errors.AppError):
    """The decompose failed on another worker; the message carries that error's type and
    text. An `AppError`, so an MCP caller is given the message and not a bare internal error."""


@dataclass
class _Local:
    """The part of a running job only its own process has."""
    done: threading.Event = field(default_factory=threading.Event)
    result: dict | None = None
    error: BaseException | None = None


@dataclass(frozen=True)
class Job:
    """A `decompose_jobs` row as read. `state` is `running`, `done`, `failed` or `lost`."""
    id: str
    prd_id: str
    create: bool
    state: str
    result: dict | None
    error: dict | None
    started_at: datetime
    finished_at: datetime | None


_LOCK = threading.Lock()
_LOCAL: dict[str, _Local] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; every one stored here is UTC."""
    return dt if dt is None or dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _session() -> Session:
    from app.db import SessionLocal
    return SessionLocal()


def _sql(statement):
    """A bulk UPDATE or DELETE run as written. The default also replays the WHERE in Python
    over the session's loaded rows, where SQLite's naive datetimes do not compare with ours."""
    return statement.execution_options(synchronize_session=False)


def _key(prd_id: str, body: str, kwargs: dict) -> str:
    raw = json.dumps({"prd": prd_id, "body": body or "", "args": kwargs},
                     sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _job(row: DecomposeJob, now: datetime) -> Job:
    state = row.status
    # The heartbeat decides for a job another process runs. One this process runs is alive
    # while its thread is, whatever a late beat says.
    if (state == "running" and row.id not in _LOCAL
            and (now - _aware(row.heartbeat_at)).total_seconds() > STALE_SECONDS):
        state = "lost"
    return Job(id=row.id, prd_id=row.prd_id, create=bool(row.creates), state=state,
               result=row.result, error=row.error, started_at=_aware(row.started_at),
               finished_at=_aware(row.finished_at))


def _load(job_id: str) -> Job | None:
    with _session() as s:
        row = s.get(DecomposeJob, job_id)
        return None if row is None else _job(row, _now())


def _expire(s: Session, now: datetime) -> None:
    """Finished jobs stop answering resends after `RESUME_SECONDS`; rows go after the TTL.
    `heartbeat_at` is the last time anything was written, for every status."""
    s.execute(_sql(update(DecomposeJob))
              .where(DecomposeJob.live_key.is_not(None), DecomposeJob.status != "running",
                     DecomposeJob.heartbeat_at < now - timedelta(seconds=RESUME_SECONDS))
              .values(live_key=None))
    s.execute(_sql(delete(DecomposeJob))
              .where(DecomposeJob.heartbeat_at < now - timedelta(seconds=RESULT_TTL_SECONDS)))


def _claim(db: Session, key: str, prd_id: str,
           create: bool) -> tuple[Job, _Local | None, bool]:
    """The job answering `key`, this process's half of it if it runs here, and whether
    this call started it.

    The insert is the claim: `live_key` is unique, so of two workers sending the same call
    at once one inserts and the other reads the row the first one wrote.
    """
    # Whatever this request's session holds is committed first: the claim and the worker
    # write on their own connections, and on SQLite an open write here would lock them out.
    db.commit()
    for _attempt in range(5):
        now = _now()
        with _session() as s:
            _expire(s, now)
            s.commit()
            row = s.scalar(select(DecomposeJob).where(DecomposeJob.live_key == key))
            if row is not None:
                # Read before the state: a job that finishes in between is then still
                # collected from this process, with its own exception.
                local = _LOCAL.get(row.id)
                job = _job(row, now)
                if job.state != "lost":
                    return job, local, False
                # Its process died. Retire the row so the call can be claimed again; the
                # heartbeat condition leaves a job that beat in the meantime alone.
                s.execute(_sql(update(DecomposeJob))
                          .where(DecomposeJob.id == row.id, DecomposeJob.status == "running",
                                 DecomposeJob.heartbeat_at
                                 < now - timedelta(seconds=STALE_SECONDS))
                          .values(status="lost", live_key=None, heartbeat_at=now,
                                  finished_at=now))
                s.commit()
                logger.warning("decompose job %s for %s was lost (no heartbeat for %.0fs); "
                               "the call is claimed again", job.id, prd_id, STALE_SECONDS)
                continue
            row = DecomposeJob(id=f"dj_{uuid.uuid4().hex[:16]}", live_key=key, prd_id=prd_id,
                               creates=create, status="running", started_at=now,
                               heartbeat_at=now)
            s.add(row)
            # Registered before the row is visible, so no reader in this process can take
            # the new job for one another process runs.
            local = _Local()
            with _LOCK:
                _LOCAL[row.id] = local
            try:
                s.commit()
            except IntegrityError:  # another worker claimed the same call first
                s.rollback()
                with _LOCK:
                    _LOCAL.pop(row.id, None)
                continue
            return _job(row, now), local, True
    raise DecomposeJobFailed(f"could not claim a decompose job for {prd_id}; send the call again")


def _sqlite_locked(exc: BaseException) -> bool:
    """A SQLite writer already holds the file. Postgres does not say this."""
    orig = getattr(exc, "orig", None)
    text = f"{exc} {orig or ''}".lower()
    return isinstance(exc, OperationalError) and "locked" in text


def _write_outcome(job_id: str, values: dict) -> int:
    with _session() as s:
        wrote = s.execute(_sql(update(DecomposeJob))
                          .where(DecomposeJob.id == job_id,
                                 DecomposeJob.status == "running")
                          .values(**values)).rowcount
        s.commit()
        return wrote


def _store_outcome(job_id: str, values: dict) -> int:
    """Write the outcome. A `database is locked` is the other shard's writer, not a
    failed decompose: wait it out so the row reaches done instead of staying `running`
    (GRPH-2789). Past `STALE_SECONDS` the lock is not a shard hiccup — raise, and the
    row can be read as lost. Any other error still propagates."""
    started = time.monotonic()
    while True:
        try:
            return _write_outcome(job_id, values)
        except OperationalError as exc:
            if not _sqlite_locked(exc) or time.monotonic() - started > STALE_SECONDS:
                raise
            logger.warning("decompose job %s outcome is waiting on a database lock", job_id)
            time.sleep(POLL_SECONDS)


def _beat(job_id: str, stop: threading.Event) -> None:
    while not stop.wait(BEAT_SECONDS):
        try:
            with _session() as s:
                s.execute(_sql(update(DecomposeJob))
                          .where(DecomposeJob.id == job_id, DecomposeJob.status == "running")
                          .values(heartbeat_at=_now()))
                s.commit()
        except Exception:  # noqa: BLE001 - a missed beat is retried in BEAT_SECONDS
            logger.warning("decompose job %s heartbeat failed", job_id, exc_info=True)


def _error(e: BaseException) -> dict:
    from app.services import prds as prd_svc

    kind = ("approval" if isinstance(e, prd_svc.DecomposeRequiresApproval)
            else "validation" if isinstance(e, ValueError) else "error")
    return {"kind": kind, "type": type(e).__name__, "message": str(e)}


def _work(job_id: str, prd_id: str, project_id: str, kwargs: dict, local: _Local) -> None:
    from app.services import prds as prd_svc

    stop = threading.Event()
    threading.Thread(target=_beat, args=(job_id, stop), name=f"decompose-beat-{job_id}",
                     daemon=True).start()
    db = _session()
    try:
        prd = prd_svc.get_prd(
            db, prd_id, project_ids=[project_id] if project_id else None)
        if prd is None:
            raise LookupError(f"prd not found: {prd_id}")
        local.result = prd_svc.decompose(db, prd, **kwargs)
    except BaseException as e:  # noqa: BLE001 - handed to whoever collects the job
        local.error = e
        logger.warning("decompose job %s for %s failed", job_id, prd_id, exc_info=True)
    finally:
        db.close()
        try:
            now = _now()
            values: dict[str, Any] = {"heartbeat_at": now, "finished_at": now}
            if local.error is None:
                # GRPH-2767. The dry run's touchpoint resolution stays on the row so a
                # later create, possibly on another worker, files what this dry run
                # showed. The caller-facing reply does not carry it.
                stored = dict(local.result or {})
                if isinstance(local.result, dict):
                    local.result.pop("touchpoint_resolution", None)
                values |= {"status": "done",
                           "result": json.loads(json.dumps(stored, default=str))}
            else:
                values |= {"status": "failed", "error": _error(local.error)}
            # The beat stays up through this write. Stopping it first, then swallowing
            # a SQLite lock, left the row `running` with a dead heartbeat (GRPH-2789).
            wrote = _store_outcome(job_id, values)
            if not wrote:
                logger.warning("decompose job %s finished after it was retired as lost; "
                               "its result is not stored", job_id)
        except Exception:  # noqa: BLE001 - this process still answers from `local`
            logger.warning("decompose job %s could not store its outcome", job_id,
                           exc_info=True)
        finally:
            stop.set()
            with _LOCK:
                _LOCAL.pop(job_id, None)
            local.done.set()


def _public_result(result: dict | None) -> dict:
    """The reply a caller reads. The dry run's touchpoint resolution stays on the row."""
    out = dict(result or {})
    out.pop("touchpoint_resolution", None)
    return out


def _base(job: Job, prd_key: str) -> dict:
    return {
        "prd_id": prd_key,
        # Declared on the tool's output schema; empty because this reply carries no
        # result, which `status` says. Not "nothing to propose".
        "proposals": [],
        "created": [],
        "job": job.id,
        "create": job.create,
    }


def _pending(job: Job, prd_key: str) -> dict:
    elapsed = max((_now() - job.started_at).total_seconds(), 0.0)
    return _base(job, prd_key) | {
        "pending": True,
        "status": "running",
        "elapsed_seconds": round(elapsed, 1),
        "resume": (
            f"this decompose is still running after {elapsed:.0f}s; it was not cut off. "
            "Send the same decompose_prd call again (same prd_id and arguments) to wait "
            "for it and get its result"
            + ("; a resend joins this job and does not file the items twice" if job.create
               else "")
            + f", or GET /api/prds/{prd_key}/decompose/jobs/{job.id}"
        ),
    }


def _lost(job: Job, prd_key: str) -> dict:
    return _base(job, prd_key) | {
        "pending": False,
        "status": "lost",
        "resume": (
            "the server process running this decompose stopped before it finished, so it "
            "has no result. Send the same decompose_prd call again: it starts a new "
            "decompose"
            + ("; items the lost one already filed are kept and are not filed twice"
               if job.create else "")
        ),
    }


def _failed(job: Job, prd_key: str) -> dict:
    err = job.error or {}
    return _base(job, prd_key) | {
        "pending": False,
        "status": "failed",
        "error": f"{err.get('type', 'Error')}: {err.get('message', '')}",
    }


def _raise_recorded(job: Job) -> None:
    from app.services import prds as prd_svc

    err = job.error or {}
    message = err.get("message", "")
    if err.get("kind") == "approval":
        raise prd_svc.DecomposeRequiresApproval(message)
    if err.get("kind") == "validation":
        raise ValueError(message)
    raise DecomposeJobFailed(
        f"decompose job {job.id} failed: {err.get('type', 'Error')}: {message}")


def _consume(job_id: str) -> None:
    """The result has been handed to a resend: the next identical call is a new decompose."""
    with _session() as s:
        s.execute(_sql(update(DecomposeJob)).where(DecomposeJob.id == job_id).values(live_key=None))
        s.commit()


def _wait(job: Job, local: _Local | None, wait: float) -> tuple[Job, bool]:
    """`job` once it is no longer running, or as it stands after `wait` seconds; and
    whether it finished in this process, so `local` holds its outcome."""
    if local is not None:
        # This process runs it: its event wakes the caller the moment it finishes.
        return job, local.done.wait(timeout=max(wait, 0.0))
    deadline = time.monotonic() + max(wait, 0.0)
    while job.state == "running":
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(POLL_SECONDS, left))
        job = _load(job.id) or job
    return job, False


def run(db: Session, prd: Any, **kwargs) -> dict:
    """`prds.decompose(db, prd, **kwargs)`, answered within `INLINE_SECONDS` or `pending`.

    A refusal the call can know up front (`create=true` on an unapproved PRD) is raised
    here, before any job, so its status code is the one the caller always got.
    """
    from app.services import prds as prd_svc

    if kwargs.get("create") and prd.status != "approved":
        raise prd_svc.DecomposeRequiresApproval(
            f"create=true files tasks; that needs approved, which the grill earns — "
            f"this PRD is {prd.status}. Dry-run (create=false) still proposes."
        )
    prd_key = getattr(prd, "key", None) or prd.id
    key = _key(prd.id, prd.body or "", kwargs)
    deadline = time.monotonic() + INLINE_SECONDS
    while True:
        job, local, fresh = _claim(db, key, prd.id, bool(kwargs.get("create")))
        if fresh:
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run,
                             args=(_work, job.id, prd.id, prd.project_id, dict(kwargs), local),
                             name=f"decompose-{job.id}", daemon=True).start()
        else:
            logger.info("decompose %s resumed job %s (%s, %s)", prd_key, job.id, job.state,
                        "running on this worker" if local is not None
                        else "read from its row")
        # Finished before this call arrived: the result was computed for an earlier one.
        stored = job.finished_at if job.state == "done" else None
        job, here = _wait(job, local, deadline - time.monotonic())
        if here:
            _consume(job.id)
            if local.error is not None:
                raise local.error
            return _public_result(local.result) | {"job": job.id}
        if job.state == "lost":
            continue  # its process died while this call waited: claim the call again
        if job.state == "running":
            return _pending(job, prd_key)
        _consume(job.id)
        if job.state == "failed":
            _raise_recorded(job)
        out = _public_result(job.result) | {"job": job.id}
        if stored is not None:
            out["computed_seconds_ago"] = round(
                max((_now() - stored).total_seconds(), 0.0), 1)
        return out


def get_job(job_id: str) -> Job | None:
    """The job by id as any worker sees it, or None when unknown or expired."""
    return _load(job_id)


def read_job(job: Job, prd_key: str) -> dict:
    """What the job has to say now, without waiting: its result when `done`, else a reply
    whose `status` is `running` (with `pending: true`), `failed` (with `error`) or `lost`.

    Reading a finished job collects it, as a resend that returns it does (GRPH-3172): the
    caller has its outcome, so the next identical call is a new decompose and not this
    result handed again — after a `create=true` in between, that result is out of date.
    The row stays readable here by its id."""
    if job.state == "done":
        _consume(job.id)
        return _public_result(job.result) | {"job": job.id}
    if job.state == "running":
        return _pending(job, prd_key)
    if job.state == "failed":
        _consume(job.id)
        return _failed(job, prd_key)
    return _lost(job, prd_key)
