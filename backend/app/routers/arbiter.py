"""The arbiter watcher's four calls (GRPH-3426, P163 "Keys").

Reached only by the watcher key (`gb_wk_…`, made at `POST /api/settings/arbiter/keys`); the
key is fenced to exactly these paths in `deps.get_agent_key` and `main.fence_arbiter_watcher_key`.
The report call is whole. The list, start and try calls answer 501 until the next ticket.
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

NOT_BUILT = "not built yet"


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


@router.get("/questions")
def list_questions(key: ApiKey = Depends(_watcher)):
    """The questions that want a recommendation. Built in the next ticket."""
    raise HTTPException(501, NOT_BUILT)


@router.post("/starts")
def start_one(key: ApiKey = Depends(_watcher)):
    """Start an arbiter on one question. Built in the next ticket."""
    raise HTTPException(501, NOT_BUILT)


@router.post("/tries")
def record_try(key: ApiKey = Depends(_watcher)):
    """Record a try on a question. Built in the next ticket."""
    raise HTTPException(501, NOT_BUILT)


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
