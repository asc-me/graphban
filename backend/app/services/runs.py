"""Runs: one row per supervisor drain (GRPH-2214, GRPH-P112 "Sources of truth").

The server writes the row from records it already receives, with no new agent-side reporting:
the first seat a supervisor mints opens the run, and that drain's `drained` / `stalled` alert
closes it. Everything else in a run is read from existing records joined on the run's seats.
A fact with no record serializes as `NOT_RECORDED`, never a blank or a zero.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Agent, Enrolment, Run, utcnow

NOT_RECORDED = "not recorded"
#: What a run reads as when every seat agent has left presence and no exit alert closed it.
ENDED_NO_EXIT = "ended, no exit recorded"
CLOSING_OUTCOMES = ("drained", "stalled")


def _name(wave: str | None, prd_id: str | None, line_id: str | None) -> str:
    return wave or (f"prd:{prd_id}" if prd_id else f"line:{line_id}" if line_id else "unscoped")


def _machine(db: Session, minted_by: str | None) -> str | None:
    agent = db.get(Agent, minted_by) if minted_by else None
    caps = (agent.capabilities if agent is not None else None) or {}
    host = caps.get("host") if isinstance(caps, dict) else None
    return str(host) if host else None


def open_for_seat(db: Session, *, project_id: str, wave: str | None, minted_by: str | None,
                  issued_by: str | None, prd_id: str | None, line_id: str | None) -> Run:
    """The open run this seat belongs to, opening it on the supervisor's FIRST seat.

    A supervisor is its minter (agent or human) plus its name (wave tag, else scope). A second
    seat from the same supervisor joins the open run; it never opens a second. Flushes, does
    not commit — the caller's mint commits.
    """
    name = _name(wave, prd_id, line_id)
    minter = minted_by or (f"user:{issued_by}" if issued_by else None)
    stmt = select(Run).where(Run.project_id == project_id, Run.name == name,
                             Run.closed_at.is_(None))
    stmt = stmt.where(Run.minted_by == minter) if minter else stmt.where(Run.minted_by.is_(None))
    run = db.scalars(stmt.order_by(Run.started_at.desc())).first()
    if run is None:
        run = Run(id="run_" + uuid.uuid4().hex[:12], project_id=project_id, name=name,
                  scope_kind="prd" if prd_id else "line" if line_id else None,
                  scope_id=prd_id or line_id or None, machine=_machine(db, minted_by),
                  minted_by=minter, started_at=utcnow())
        db.add(run)
        db.flush()
    return run


def close_from_alert(db: Session, *, project_id: str, prd_id: str, outcome: str,
                     text: str) -> list[Run]:
    """Close the PRD's open run from its drain alert: outcome = the alert's kind, exit reason
    = its text. A `stalled` run a later `drained` follows is updated, not left stalled.

    An open run whose seat agents have all left presence already reads `ended, no exit
    recorded`: it is an ABANDONED supervisor's run, not the one that sent this alert, so the
    alert does not rewrite it (another supervisor draining the same PRD must not turn it into
    `drained`). Does not commit."""
    if outcome not in CLOSING_OUTCOMES:
        return []
    base = select(Run).where(Run.project_id == project_id, Run.scope_kind == "prd",
                             Run.scope_id == prd_id)
    runs = [r for r in db.scalars(base.where(Run.closed_at.is_(None)))
            if state(db, r) != ENDED_NO_EXIT]
    if not runs:
        last = db.scalars(base.order_by(Run.started_at.desc())).first()
        if last is not None and last.outcome == "stalled":
            runs = [last]
    now = utcnow()
    for run in runs:
        run.closed_at, run.outcome, run.exit_reason = now, outcome, text
    return runs


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def state(db: Session, run: Run) -> str:
    """`open` | the closing outcome | `ended, no exit recorded`. DERIVED, never swept: an open
    run whose seat agents have all left presence reads as ended, never as `drained`."""
    from app.services import fleet as fleet_svc

    if run.closed_at is not None:
        return run.outcome or NOT_RECORDED
    agents = list(db.scalars(select(Agent).join(Enrolment, Agent.enrolment_id == Enrolment.id)
                             .where(Enrolment.run_id == run.id)))
    if agents and all(fleet_svc.presence_state(a) == "offline" for a in agents):
        return ENDED_NO_EXIT
    return "open"


def run_dict(db: Session, run: Run) -> dict:
    st = state(db, run)
    return {
        "id": run.id, "name": run.name, "scope_kind": run.scope_kind or NOT_RECORDED,
        "scope_id": run.scope_id or NOT_RECORDED, "machine": run.machine or NOT_RECORDED,
        "minted_by": run.minted_by or NOT_RECORDED,
        "started_at": _aware(run.started_at).isoformat() if run.started_at else NOT_RECORDED,
        "closed_at": _aware(run.closed_at).isoformat() if run.closed_at else None,
        "state": st,
        "outcome": run.outcome if run.closed_at is not None else
                   (ENDED_NO_EXIT if st == ENDED_NO_EXIT else None),
        "exit_reason": run.exit_reason or NOT_RECORDED,
    }
