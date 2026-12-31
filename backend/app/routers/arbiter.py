"""The arbiter watcher's four calls (GRPH-3426, P163 "Keys").

Reached only by the watcher key (`gb_wk_…`, made at `POST /api/settings/arbiter/keys`); the
key is fenced to exactly these paths in `deps.get_agent_key` and `main.fence_arbiter_watcher_key`.
Four calls: the ordered list (`/wanted`), the start, the try and the report (GRPH-3427).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import Refused
from app.models import ApiKey, ArbiterWatcherReport, utcnow
from app.security.authz import ARBITER_WATCHER_KEY_RULE
from app.security.deps import get_agent_key

router = APIRouter(prefix="/arbiter", tags=["arbiter"])


def _watcher(key: ApiKey = Depends(get_agent_key)) -> ApiKey:
    if not key.arbiter_watcher:
        raise Refused(403, "only the arbiter watcher key reaches /api/arbiter",
                      rule_id=ARBITER_WATCHER_KEY_RULE,
                      hint="a server admin makes one at POST /api/settings/arbiter/keys")
    return key


class WatcherReportIn(BaseModel):
    machine: str = Field(min_length=1, max_length=200)
    model: str = Field(default="", max_length=200)
    check_every_seconds: int = Field(default=0, ge=0, le=86400 * 7)


def report_out(row: ArbiterWatcherReport) -> dict:
    return {"machine": row.machine, "model": row.model,
            "check_every_seconds": row.check_every_seconds,
            "last_checked_at": row.last_checked_at}


class StartIn(BaseModel):
    question: str = Field(min_length=1, max_length=200)
    #: The version from the wanted list; a start on any other version is refused.
    question_version: str = Field(min_length=1, max_length=200)
    machine: str = Field(default="", max_length=200)
    model: str = Field(default="", max_length=200)
    harness: str = Field(default="", max_length=200)


class TryIn(BaseModel):
    wait: str = Field(min_length=1, max_length=200)
    model: str = ""
    harness: str = ""
    ended: str
    detail: str = ""
    question_version: str = ""
    agent_id: str | None = None
    seat: str = ""
    #: When the model's quota resets or it can be used again, ISO 8601; for `out_of_quota` and
    #: `signed_out`. Missing, past or more than 8 days ahead reads as unknown (GRPH-3429).
    reset_at: str = Field(default="", max_length=64)


@router.get("/pause")
def read_pause(key: ApiKey = Depends(_watcher), db: Session = Depends(get_db)):
    """Whether the arbiter is paused (its model is out of quota or signed out), and per machine."""
    from app.services import arbiter_pause

    return arbiter_pause.read(db)


@router.get("/wanted")
def list_wanted(key: ApiKey = Depends(_watcher), db: Session = Depends(get_db)):
    """The questions that want a recommendation, in every project where the arbiter is on and
    that is not archived, in the order they should start (GRPH-3427): those holding up a drain
    first, then the projects take turns. The server chooses; the watcher reads top down."""
    from app.services import arbiter_config, arbiter_queue

    from app.services import arbiter_pause

    cfg = arbiter_config.read(db)
    return {"max_running": cfg["max_running"], "model": cfg["model"],
            "pause": arbiter_pause.read(db),
            "wanted": arbiter_queue.wanted_in_order(db)}


@router.post("/starts", status_code=201)
def start_one(body: StartIn, key: ApiKey = Depends(_watcher), db: Session = Depends(get_db)):
    """Start an arbiter on one question version: records the start and makes the seat and the
    child's one-question key together, in one transaction. 409 (no try used, nothing left
    behind) when the limit is reached, the arbiter is off, or the question is no longer wanted
    at that version."""
    from app.services import arbiter_starts

    return arbiter_starts.start_one(
        db, user_id=key.user_id, question_ref=body.question, version=body.question_version,
        machine=body.machine, model=body.model, harness=body.harness)


@router.post("/tries", status_code=201)
def record_try(body: TryIn, key: ApiKey = Depends(_watcher), db: Session = Depends(get_db)):
    """What `/api/projects/{id}/arbiter/tries` does, for the project the question is in."""
    from app.models import Item, Project
    from app.services import keys as keys_svc, rulings as rulings_svc

    stored = keys_svc.resolve_item(db, body.wait.strip())
    item = db.get(Item, stored) if stored else None
    project = db.get(Project, item.project_id) if item is not None else None
    if project is None or project.archived_at is not None:
        raise HTTPException(404, "question not found")
    try:
        return rulings_svc.record_try(db, project.id, body.wait, model=body.model,
                                      harness=body.harness, ended=body.ended, detail=body.detail,
                                      question_version=body.question_version,
                                      agent_id=body.agent_id, seat=body.seat,
                                      reset_at=body.reset_at)
    except rulings_svc.ArbiterTryRefused as e:
        raise HTTPException(422, str(e)) from e


@router.put("/watcher")
def report_watcher(body: WatcherReportIn, key: ApiKey = Depends(_watcher),
                   db: Session = Depends(get_db)):
    """The watcher says it is running: machine, model, how often it checks, and now as its
    last check-in. One row per key and machine; a second report from the same machine
    replaces the first."""
    row = db.scalar(select(ArbiterWatcherReport).where(
        ArbiterWatcherReport.key_id == key.id, ArbiterWatcherReport.machine == body.machine))
    if row is None:
        row = ArbiterWatcherReport(key_id=key.id, machine=body.machine)
        db.add(row)
    row.model = body.model
    row.check_every_seconds = body.check_every_seconds
    row.last_checked_at = utcnow()
    db.commit()
    return report_out(row)
