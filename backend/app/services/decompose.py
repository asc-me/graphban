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

A finished job's result is handed out once by a resend, within `RESUME_SECONDS` of it
finishing (the next identical call is a new decompose, which is what a caller re-running a
dry run after editing nothing expects), and kept for `RESULT_TTL_SECONDS` for the GET. Jobs live in this process: a restart loses a
pending one, and a resend then starts it again — for `create=true` that is the rerun
GRPH-1995 already makes safe.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

logger = logging.getLogger("graphban.decompose")

#: How long a call waits for its decompose before answering `pending`. Under the proxy's
#: 120 s and the 60 s an MCP client commonly allows, with room for the rest of the request.
INLINE_SECONDS = 45.0
#: How long a finished job's result stays readable by the GET.
RESULT_TTL_SECONDS = 3600.0
#: How long after finishing a job still answers a resend. Later, the resend is a new
#: decompose: a result nobody came back for is not handed to a fresh call as current.
RESUME_SECONDS = 600.0


@dataclass
class _Job:
    id: str
    key: str
    prd_id: str
    project_id: str
    create: bool
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    result: dict | None = None
    error: BaseException | None = None
    done: threading.Event = field(default_factory=threading.Event)


_LOCK = threading.Lock()
_BY_KEY: dict[str, _Job] = {}
_BY_ID: dict[str, _Job] = {}


def _key(prd_id: str, body: str, kwargs: dict) -> str:
    raw = json.dumps({"prd": prd_id, "body": body or "", "args": kwargs},
                     sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _expire(now: float) -> None:
    for key, job in list(_BY_KEY.items()):
        if job.finished is not None and now - job.finished > RESUME_SECONDS:
            _BY_KEY.pop(key, None)
    for job in list(_BY_ID.values()):
        if job.finished is not None and now - job.finished > RESULT_TTL_SECONDS:
            _BY_ID.pop(job.id, None)
            if _BY_KEY.get(job.key) is job:
                _BY_KEY.pop(job.key, None)


def _work(job: _Job, kwargs: dict) -> None:
    from app.db import SessionLocal
    from app.services import prds as prd_svc

    db = SessionLocal()
    try:
        prd = prd_svc.get_prd(db, job.prd_id)
        if prd is None:
            raise LookupError(f"prd not found: {job.prd_id}")
        job.result = prd_svc.decompose(db, prd, **kwargs)
    except BaseException as e:  # noqa: BLE001 - handed to whoever collects the job
        job.error = e
        if job.result is None:
            logger.warning("decompose job %s for %s failed", job.id, job.prd_id, exc_info=True)
    finally:
        db.close()
        job.finished = time.monotonic()
        job.done.set()


def _pending(job: _Job, prd_key: str) -> dict:
    elapsed = time.monotonic() - job.started
    return {
        "prd_id": prd_key,
        # Declared on the tool's output schema; empty because nothing has been returned YET,
        # which `pending` says. Not "nothing to propose".
        "proposals": [],
        "created": [],
        "pending": True,
        "job": job.id,
        "status": "running",
        "elapsed_seconds": round(elapsed, 1),
        "create": job.create,
        "resume": (
            f"this decompose is still running after {elapsed:.0f}s; it was not cut off. "
            "Send the same decompose_prd call again (same prd_id and arguments) to wait "
            "for it and get its result"
            + ("; a resend joins this job and does not file the items twice" if job.create
               else "")
            + f", or GET /api/prds/{prd_key}/decompose/jobs/{job.id}"
        ),
    }


def _collect(job: _Job, prd_key: str, wait: float, consume: bool) -> dict:
    if not job.done.wait(timeout=max(wait, 0.0)):
        return _pending(job, prd_key)
    if consume:
        with _LOCK:
            if _BY_KEY.get(job.key) is job:
                _BY_KEY.pop(job.key, None)
    if job.error is not None:
        raise job.error
    out = dict(job.result or {})
    out["job"] = job.id
    return out


def run(db: Session, prd: Any, **kwargs) -> dict:
    """`prds.decompose(db, prd, **kwargs)`, answered within `INLINE_SECONDS` or `pending`.

    A refusal the call can know up front (`create=true` on an unapproved PRD) is raised
    here, before any thread, so its status code is the one the caller always got.
    """
    from app.services import prds as prd_svc

    if kwargs.get("create") and prd.status != "approved":
        raise prd_svc.DecomposeRequiresApproval(
            f"create=true files tasks; that needs approved, which the grill earns — "
            f"this PRD is {prd.status}. Dry-run (create=false) still proposes."
        )
    prd_key = getattr(prd, "key", None) or prd.id
    key = _key(prd.id, prd.body or "", kwargs)
    with _LOCK:
        now = time.monotonic()
        _expire(now)
        job = _BY_KEY.get(key)
        if job is None:
            job = _Job(id=f"dj_{uuid.uuid4().hex[:16]}", key=key, prd_id=prd.id,
                       project_id=prd.project_id, create=bool(kwargs.get("create")))
            _BY_KEY[key] = job
            _BY_ID[job.id] = job
            fresh = True
        else:
            fresh = False
    if fresh:
        # Whatever this request's session holds is committed first: the worker writes on
        # its own connection, and on SQLite an open write here would lock it out.
        db.commit()
        ctx = contextvars.copy_context()
        threading.Thread(target=ctx.run, args=(_work, job, dict(kwargs)),
                         name=f"decompose-{job.id}", daemon=True).start()
    else:
        logger.info("decompose %s resumed job %s (%.0fs in)", prd_key, job.id,
                    time.monotonic() - job.started)
    return _collect(job, prd_key, INLINE_SECONDS, consume=True)


def get_job(job_id: str, project_ids: set[str] | None = None) -> _Job | None:
    """The job by id, or None when unknown, expired, or outside `project_ids`."""
    with _LOCK:
        _expire(time.monotonic())
        job = _BY_ID.get(job_id)
    if job is None or (project_ids is not None and job.project_id not in project_ids):
        return None
    return job


def read_job(job: _Job, prd_key: str) -> dict:
    """The job's result if it is done, its `pending` reply if not. Never waits."""
    return _collect(job, prd_key, 0.0, consume=False)
