"""Baseline bench runs, for an agent key (GRPH-P98 §4 and §6, GRPH-1856)."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.security import authz
from app.models import User
from app.security.deps import get_agent_key, get_current_user, get_user_or_agent_key
from app.services import bench as bench_svc
from app.services.harness import AttemptRefused

router = APIRouter(prefix="/bench", tags=["bench"])


def _project(key, project_id: str | None, db: Session) -> str:
    pid = project_id or getattr(key, "project_id", None)
    if not pid:
        raise HTTPException(422, "name a project_id")
    if pid not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "project not found")
    return pid


def _read_project(principal, project_id: str | None, db: Session) -> str:
    """A person's read access, or a key's own reach (scope project, owner's access)."""
    pid = project_id or getattr(principal, "project_id", None)
    if isinstance(principal, User):
        authz.require_readable(db, principal.id, pid)
        return pid
    if not pid or pid not in authz.key_readable_ids(db, principal):
        raise HTTPException(404, "project not found")
    return pid


@router.post("/runs")
def open_run(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
             key=Depends(get_agent_key)):
    """Open a bench run: a scratch project and one bound seat per task."""
    pid = _project(key, project_id, db)
    try:
        out = bench_svc.open_run(db, project_id=pid, user_id=key.user_id, body=body,
                                 asking_key=key)
    except AttemptRefused as e:
        raise HTTPException(e.status, str(e))
    db.commit()
    return out


@router.post("/seat")
def task_seat(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
              key=Depends(get_agent_key)):
    """A fresh seat for one task of an open run, minted as the task starts (GRPH-1888)."""
    pid = _project(key, project_id, db)
    try:
        out = bench_svc.issue_task_seat(db, project_id=pid, body=body)
    except AttemptRefused as e:
        raise HTTPException(e.status, str(e))
    db.commit()
    return out


@router.post("/results", status_code=201)
def post_result(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
                key=Depends(get_agent_key)):
    """Store one baseline record. Never touches telemetry or a grid rate."""
    pid = _project(key, project_id, db)
    try:
        out = bench_svc.post_result(db, project_id=pid, body=body)
    except AttemptRefused as e:
        raise HTTPException(e.status, str(e))
    db.commit()
    return out


@router.get("/results")
def list_results(project_id: str | None = None, vendor: str | None = None,
                 model: str | None = None, db: Session = Depends(get_db),
                 principal=Depends(get_user_or_agent_key)):
    """A read a person makes too: baselines are shown beside the grid (P98 D11)."""
    pid = _read_project(principal, project_id, db)
    return {"results": bench_svc.list_results(db, pid, vendor=vendor, model=model)}


def _suite_write(fn, body: dict, project_id: str | None, db: Session, key):
    pid = _project(key, project_id, db)
    try:
        out = fn(db, project_id=pid, body=body)
    except bench_svc.SuiteConflict as e:
        db.rollback()
        return JSONResponse(status_code=409, content={
            "error": "conflict", "code": e.code, "detail": str(e), "hint": e.hint,
            "current_version": e.current_version})
    except AttemptRefused as e:
        db.rollback()
        raise HTTPException(e.status, str(e))
    db.commit()
    return out


@router.get("/suite")
def get_suite(project_id: str | None = None, db: Session = Depends(get_db),
              principal=Depends(get_user_or_agent_key)):
    """The repo suite: its current version and tasks (GRPH-P98 §3)."""
    pid = _read_project(principal, project_id, db)
    return bench_svc.get_suite(db, pid)


@router.get("/readiness")
def readiness(vendor: str, model: str, project_id: str | None = None,
              db: Session = Depends(get_db), principal=Depends(get_user_or_agent_key)):
    """Whether a model is ready as builder, reviewer and planner, with its studies (GRPH-3707)."""
    pid = _read_project(principal, project_id, db)
    return bench_svc.readiness(db, pid, vendor=vendor, model=model)


@router.get("/sendback-pairs")
def sendback_pairs(project_id: str | None = None, limit: int = bench_svc.PAIRS_LIMIT_DEFAULT,
                   db: Session = Depends(get_db), principal=Depends(get_user_or_agent_key)):
    """Commits a reviewer sent back and the commit that was later signed off (GRPH-3725)."""
    pid = _read_project(principal, project_id, db)
    return {"pairs": bench_svc.sendback_pairs(db, pid, limit=limit)}


@router.post("/suite/adopt")
def adopt(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
          key=Depends(get_agent_key)):
    """Adopt tasks; `expected_version` must match or 409 with the current version."""
    return _suite_write(bench_svc.adopt_tasks, body, project_id, db, key)


@router.post("/suite/remove")
def remove(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
           key=Depends(get_agent_key)):
    """Remove tasks by id; `expected_version` must match or 409 with the current version."""
    return _suite_write(bench_svc.remove_tasks, body, project_id, db, key)


@router.post("/snapshot")
def publish_snapshot(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """The published snapshot of the runs a person names (GRPH-P135 "Publish snapshot",
    GRPH-2650). Session only: a person chooses what is published; an API key is 401.
    Body `{run_ids: [...]}`. Read-only: it writes nothing."""
    from app.services import bench_snapshot

    if not project_id:
        raise HTTPException(422, "name a project_id")
    authz.require_writable(db, user.id, project_id)
    run_ids = body.get("run_ids")
    if not isinstance(run_ids, list) or not run_ids or \
            not all(isinstance(i, str) and i for i in run_ids):
        raise HTTPException(422, "name the runs to publish: run_ids is a non-empty list of ids")
    return bench_snapshot.build_snapshot(db, project_id, run_ids)


# --- Bench requests (GRPH-P108 S1) -----------------------------------------------------------

def _req_project(project_id: str | None, db: Session, user_id: str, *, write: bool) -> str:
    if not project_id:
        raise HTTPException(422, "name a project_id")
    (authz.require_writable if write else authz.require_readable)(db, user_id, project_id)
    return project_id


def _refusable(fn):
    try:
        return fn()
    except AttemptRefused as e:
        raise HTTPException(e.status, str(e))


@router.post("/requests")
def create_request(project_id: str | None = None, mode: str = "quick", db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """A person asks for a benchmark. Session only; returns the open request if one exists.

    `mode` is `quick` (the default: the suite's fixed quick sample) or `full`."""
    pid = _req_project(project_id, db, user.id, write=True)
    out = _refusable(lambda: bench_svc.create_request(db, project_id=pid, user_id=user.id, mode=mode))
    db.commit()
    return out


@router.get("/requests")
def read_request(project_id: str | None = None, db: Session = Depends(get_db),
                 principal=Depends(get_user_or_agent_key)):
    """The open request, else the latest, else `{"request": null}`."""
    pid = _read_project(principal, project_id, db)
    can_write = (authz.can_write(db, principal.id, pid) if isinstance(principal, User)
                 else pid in authz.key_writable_ids(db, principal))
    out = bench_svc.read_request(db, pid, persist_lapse=can_write)
    if can_write:
        db.commit()
    return {"request": out}


@router.post("/requests/claim")
def claim_request(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
                  key=Depends(get_agent_key)):
    """A line drain takes the queued request as a lease; 409 when another drain holds it."""
    pid = _project(key, project_id, db)
    out = _refusable(lambda: bench_svc.claim_request(db, project_id=pid, body=body))
    db.commit()
    return out


@router.post("/requests/claim-task")
def claim_task(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
               key=Depends(get_agent_key)):
    """A line drain takes the next pending task, across all pairs, as its own lease."""
    pid = _project(key, project_id, db)
    out = _refusable(lambda: bench_svc.claim_task(db, project_id=pid, body=body))
    db.commit()
    return out


@router.post("/requests/{request_id}/task-heartbeat")
def task_heartbeat(request_id: str, body: dict, project_id: str | None = None,
                   db: Session = Depends(get_db), key=Depends(get_agent_key)):
    pid = _project(key, project_id, db)
    out = _refusable(lambda: bench_svc.heartbeat_task(
        db, project_id=pid, request_id=request_id, body=body))
    db.commit()
    return out


@router.post("/requests/{request_id}/outcome")
def task_outcome(request_id: str, body: dict, project_id: str | None = None,
                 db: Session = Depends(get_db), key=Depends(get_agent_key)):
    """One task's outcome; a late post is accepted only while no other drain claimed the task."""
    pid = _project(key, project_id, db)
    out = _refusable(lambda: bench_svc.post_task_outcome(
        db, project_id=pid, request_id=request_id, body=body))
    db.commit()
    return out


@router.post("/requests/{request_id}/cancel")
def cancel_request(request_id: str, project_id: str | None = None, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    pid = _req_project(project_id, db, user.id, write=True)
    out = _refusable(lambda: bench_svc.cancel_request(db, project_id=pid, request_id=request_id))
    db.commit()
    return out


@router.post("/requests/{request_id}/heartbeat")
def heartbeat_request(request_id: str, body: dict, project_id: str | None = None,
                      db: Session = Depends(get_db), key=Depends(get_agent_key)):
    pid = _project(key, project_id, db)
    out = _refusable(lambda: bench_svc.heartbeat_request(
        db, project_id=pid, request_id=request_id, body=body))
    db.commit()
    return out


@router.post("/requests/{request_id}/progress")
def request_progress(request_id: str, body: dict, project_id: str | None = None,
                     db: Session = Depends(get_db), key=Depends(get_agent_key)):
    pid = _project(key, project_id, db)
    out = _refusable(lambda: bench_svc.record_progress(
        db, project_id=pid, request_id=request_id, body=body))
    db.commit()
    return out


# --- Vendor terms for publication (GRPH-P135 "Publish snapshot", GRPH-2651) -----------------

@router.post("/vendor-terms")
def record_vendor_terms(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """A person records that a vendor's terms allow publishing its rows, with a link to them.
    Session only: an API key is 401."""
    from app.services import bench_snapshot

    pid = _req_project(project_id, db, user.id, write=True)
    out = _refusable(lambda: bench_snapshot.record_vendor_terms(
        db, project_id=pid, user_id=user.id, body=body))
    db.commit()
    return out


@router.get("/vendor-terms")
def list_vendor_terms(project_id: str | None = None, db: Session = Depends(get_db),
                      principal=Depends(get_user_or_agent_key)):
    from app.services import bench_snapshot

    pid = _read_project(principal, project_id, db)
    return {"vendor_terms": bench_snapshot.list_vendor_terms(db, pid)}


@router.post("/studies", status_code=201)
def add_study(body: dict, project_id: str | None = None, db: Session = Depends(get_db),
              key=Depends(get_agent_key)):
    """Store an outside study, shown beside the scores and never added to them (GRPH-3695)."""
    pid = _project(key, project_id, db)
    try:
        out = bench_svc.add_study(db, project_id=pid, body=body)
    except AttemptRefused as e:
        raise HTTPException(e.status, str(e))
    db.commit()
    return out


@router.get("/studies")
def list_studies(project_id: str | None = None, db: Session = Depends(get_db),
                 principal=Depends(get_user_or_agent_key)):
    pid = _read_project(principal, project_id, db)
    return {"studies": bench_svc.list_studies(db, pid)}


@router.get("/studies/{study_id}")
def get_study(study_id: str, project_id: str | None = None, db: Session = Depends(get_db),
              principal=Depends(get_user_or_agent_key)):
    pid = _read_project(principal, project_id, db)
    try:
        return bench_svc.get_study(db, pid, study_id)
    except AttemptRefused as e:
        raise HTTPException(e.status, str(e))


@router.post("/studies/{study_id}/replace")
def replace_study(study_id: str, body: dict, project_id: str | None = None,
                  db: Session = Depends(get_db), key=Depends(get_agent_key)):
    """Mark a study replaced by a bench run that measured the same thing; it stays readable."""
    pid = _project(key, project_id, db)
    try:
        out = bench_svc.replace_study(db, project_id=pid, study_id=study_id,
                                      run_id=body.get("run_id"))
    except AttemptRefused as e:
        raise HTTPException(e.status, str(e))
    db.commit()
    return out
