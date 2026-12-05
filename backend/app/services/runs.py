"""Runs: one row per supervisor drain (GRPH-2214, GRPH-P112 "Sources of truth").

The server writes the row from records it already receives, with no new agent-side reporting:
the first seat a supervisor mints opens the run, and that drain's `drained` / `stalled` alert
closes it. Everything else in a run is read from existing records joined on the run's seats.
A fact with no record serializes as `NOT_RECORDED`, never a blank or a zero.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Agent, AttemptTelemetry, Enrolment, Item, Run, utcnow

NOT_RECORDED = "not recorded"
#: What a run reads as when every seat agent has left presence and no exit alert closed it.
ENDED_NO_EXIT = "ended, no exit recorded"
CLOSING_OUTCOMES = ("drained", "stalled")


#: gbfleet's `--wave` default. A run tagged with it is named by its scope, never `wave`: every
#: drain started without `--wave` carries it, so it tells no two runs apart (GRPH-2224).
DEFAULT_WAVE = "wave"
UNSCOPED = "unscoped"


def _default_tag(wave: str | None) -> bool:
    return not wave or wave == DEFAULT_WAVE


def _scope(prd_id: str | None, line_id: str | None) -> tuple[str | None, str | None]:
    return ("prd", prd_id) if prd_id else ("line", line_id) if line_id else (None, None)


def _name(wave: str | None, kind: str | None, scope_id: str | None) -> str:
    if not _default_tag(wave):
        return wave  # type: ignore[return-value]
    return f"{kind}:{scope_id}" if kind else UNSCOPED


def _scope_named(run: Run) -> bool:
    """A run opened under the default tag: its name is its scope (or `unscoped`)."""
    return run.name == UNSCOPED or run.name.startswith(("prd:", "line:"))


def _machine(db: Session, minted_by: str | None) -> str | None:
    agent = db.get(Agent, minted_by) if minted_by else None
    caps = (agent.capabilities if agent is not None else None) or {}
    host = caps.get("host") if isinstance(caps, dict) else None
    return str(host) if host else None


def open_for_seat(db: Session, *, project_id: str, wave: str | None, minted_by: str | None,
                  issued_by: str | None, prd_id: str | None, line_id: str | None) -> Run:
    """The open run this seat belongs to, opening it on the supervisor's FIRST seat.

    A supervisor is its minter (agent or human) plus its wave tag; under the default tag
    (`wave` or none) its scope tells its drains apart. A second seat from the same supervisor
    joins the open run; it never opens a second.

    Scope is not only the first seat's (GRPH-2224): a line drain's first seats can carry no
    line id. A later seat that carries a prd or line id gives it to an open run that has none
    (renaming a scope-named run to match). A run that already has a scope keeps it. Flushes,
    does not commit — the caller's mint commits.
    """
    kind, scope_id = _scope(prd_id, line_id)
    name = _name(wave, kind, scope_id)
    minter = minted_by or (f"user:{issued_by}" if issued_by else None)
    stmt = select(Run).where(Run.project_id == project_id, Run.closed_at.is_(None))
    stmt = stmt.where(Run.minted_by == minter) if minter else stmt.where(Run.minted_by.is_(None))
    open_runs = list(db.scalars(stmt.order_by(Run.started_at.desc())))
    if _default_tag(wave):
        mine = [r for r in open_runs if _scope_named(r)]
        if kind:
            run = next((r for r in mine if (r.scope_kind, r.scope_id) == (kind, scope_id)),
                       None) or next((r for r in mine if r.scope_kind is None), None)
        else:
            run = mine[0] if mine else None
    else:
        run = next((r for r in open_runs if r.name == name), None)
    if run is None:
        run = Run(id="run_" + uuid.uuid4().hex[:12], project_id=project_id, name=name,
                  scope_kind=kind, scope_id=scope_id, machine=_machine(db, minted_by),
                  minted_by=minter, started_at=utcnow())
        db.add(run)
        db.flush()
    elif kind and run.scope_kind is None:
        run.scope_kind, run.scope_id = kind, scope_id
        if _default_tag(wave):
            run.name = name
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


# ---- the Runs report (GRPH-2215) ---------------------------------------------------------

#: Runs are kept this long after they END (matches `llm_span_retention_days`), then deleted.
#: 0 or negative keeps everything, as the span pass does.
RUNNING = "running"


def retention_days() -> int:
    return int(getattr(settings, "llm_span_retention_days", 90))


def _retention_cutoff(now: datetime | None = None) -> datetime | None:
    days = retention_days()
    if days <= 0:
        return None
    return (now or datetime.now(timezone.utc)) - timedelta(days=days)


def purge_expired(db: Session, *, now: datetime | None = None) -> int:
    """Delete runs that ended more than the retention window ago. An open run is never deleted
    here: it has no end yet. Commits."""
    cutoff = _retention_cutoff(now)
    if cutoff is None:
        return 0
    res = db.execute(delete(Run).where(Run.closed_at.is_not(None), Run.closed_at < cutoff))
    db.commit()
    return int(res.rowcount or 0)


def _counts(db: Session, run: Run) -> dict:
    """Items built / reviewed / bounced / merged, PR count and tokens, read from the records
    the run's seats already wrote. A count with no record behind it is `NOT_RECORDED`."""
    rows = db.execute(select(Enrolment.id, Agent.id).outerjoin(
        Agent, Agent.enrolment_id == Enrolment.id).where(Enrolment.run_id == run.id)).all()
    seat_ids = [r[0] for r in rows]
    agent_ids = [r[1] for r in rows if r[1]]
    if not seat_ids:
        return {k: NOT_RECORDED for k in ("items_built", "items_reviewed", "items_bounced",
                                          "items_merged", "pr_count", "tokens")}
    built = list(db.scalars(select(Item).where(Item.project_id == run.project_id,
                                               Item.built_by.in_(agent_ids)))) if agent_ids else []
    reviewed = db.scalar(select(func.count()).select_from(Item).where(
        Item.project_id == run.project_id, Item.reviewed_by.in_(agent_ids))) if agent_ids else 0
    atts = list(db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.enrolment_id.in_(seat_ids))))
    bounced = sum(1 for a in atts if a.outcome == "bounced")
    reported = [a for a in atts if a.tokens_in is not None or a.tokens_out is not None]
    tokens = sum((a.tokens_in or 0) + (a.tokens_out or 0) for a in reported) if reported \
        else NOT_RECORDED
    return {
        "items_built": len(built),
        "items_reviewed": int(reviewed or 0),
        "items_bounced": bounced,
        # `done` is the server's own merge-complete state: sign-off follows a green PR.
        "items_merged": sum(1 for i in built if i.status == "done"),
        "pr_count": sum(1 for i in built if i.pr or _is_pr(i.github_url)),
        "tokens": tokens,
    }


def _is_pr(url: str | None) -> bool:
    from app.services import items as items_svc

    return bool(url) and items_svc.is_pr_url(url)


def report_row(db: Session, run: Run) -> dict:
    d = run_dict(db, run)
    # "running" only while a seat agent is inside presence; `state` already derives that.
    d["outcome"] = RUNNING if d["state"] == "open" else d["state"]
    d["scope"] = (f"{run.scope_kind}:{run.scope_id}" if run.scope_kind and run.scope_id
                  else NOT_RECORDED)
    d.update(_counts(db, run))
    return d


def list_runs(db: Session, project_id: str, *, outcome: str | None = None,
              scope: str | None = None, machine: str | None = None, limit: int = 200,
              now: datetime | None = None) -> dict:
    """Every run in the project's ledger, newest first. Runs that ended past retention are
    not listed even before the purge deletes them."""
    stmt = select(Run).where(Run.project_id == project_id)
    cutoff = _retention_cutoff(now)
    if cutoff is not None:
        stmt = stmt.where(or_(Run.closed_at.is_(None), Run.closed_at >= cutoff))
    # The filter options come from the unfiltered (retained) ledger, so picking one machine
    # or scope does not strip the others from the choices.
    opts = db.execute(stmt.with_only_columns(Run.machine, Run.scope_kind, Run.scope_id)).all()
    machines = sorted({m for m, _, _ in opts if m})
    scopes = sorted({f"{k}:{i}" for _, k, i in opts if k and i})
    if machine:
        stmt = stmt.where(Run.machine == machine)
    if scope:
        stmt = stmt.where(Run.scope_id == scope.split(":", 1)[-1])
    runs = list(db.scalars(stmt.order_by(Run.started_at.desc())))
    rows = [report_row(db, r) for r in runs]
    if outcome:
        rows = [r for r in rows if r["outcome"] == outcome]
    return {"runs": rows[:max(1, limit)], "total": len(rows), "machines": machines,
            "scopes": scopes, "retention_days": retention_days(),
            "call_detail_retention_days": int(settings.agent_call_retention_days)}


# ---- the run detail (GRPH-2216) ----------------------------------------------------------

CALL_DETAIL_EXPIRED = "call detail expired"
#: tool -> timeline kind. Claims, reviews, bounces and merges (`sign_off` is the server's own
#: merge-complete step, as in `_counts`).
TIMELINE_TOOLS = {
    "claim_next": "claim", "claim_cluster": "claim", "next_cluster": "claim",
    "claim_item": "claim", "claim_review": "review", "bounce": "bounce", "sign_off": "merge",
}
CHECK_NAMES = ("orphaned_branches", "unsigned_reviews", "red_ci", "offline_agents")


def _seats(db: Session, run: Run) -> tuple[list[str], list[str]]:
    rows = db.execute(select(Enrolment.id, Agent.id).outerjoin(
        Agent, Agent.enrolment_id == Enrolment.id).where(Enrolment.run_id == run.id)).all()
    return [r[0] for r in rows], [r[1] for r in rows if r[1]]


def _built(db: Session, run: Run, agent_ids: list[str]) -> list[Item]:
    if not agent_ids:
        return []
    return list(db.scalars(select(Item).where(Item.project_id == run.project_id,
                                              Item.built_by.in_(agent_ids))))


def _timeline(db: Session, run: Run, agent_ids: list[str], now: datetime | None) -> dict:
    """Claims, reviews, bounces and merges from the run's agents' calls. Call rows are swept
    at `agent_call_retention_days`; a run that started before that cutoff says so rather than
    showing an empty (or short) timeline as if nothing happened."""
    from app.models import AgentCall

    days = int(settings.agent_call_retention_days)
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days) if days > 0 else None
    started = _aware(run.started_at)
    expired = cutoff is not None and started is not None and started < cutoff
    events: list[dict] = []
    if agent_ids:
        stmt = select(AgentCall).where(AgentCall.agent_id.in_(agent_ids),
                                       AgentCall.tool.in_(list(TIMELINE_TOOLS)),
                                       AgentCall.ok.is_(True)).order_by(AgentCall.ts)
        for c in db.scalars(stmt):
            ts = _aware(c.ts)
            events.append({"ts": ts.isoformat() if ts else NOT_RECORDED,
                           "kind": TIMELINE_TOOLS[c.tool], "agent_id": c.agent_id,
                           "item": c.target or NOT_RECORDED})
    return {"events": events, "call_detail": CALL_DETAIL_EXPIRED if expired else "available",
            "note": CALL_DETAIL_EXPIRED if expired else None}


def _children(db: Session, seat_ids: list[str]) -> list[dict]:
    if not seat_ids:
        return []
    rows = db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.enrolment_id.in_(seat_ids)).order_by(AttemptTelemetry.id))
    return [{
        "id": a.id, "item_id": a.item_id or NOT_RECORDED,
        "vendor": a.vendor or NOT_RECORDED, "model": a.model or NOT_RECORDED,
        "wall_seconds": a.wall_seconds if a.wall_seconds is not None else NOT_RECORDED,
        "outcome": a.outcome or NOT_RECORDED,
    } for a in rows]


def _check_orphaned_branches(db: Session, run: Run, agent_ids: list[str]) -> list[str]:
    return [f"{i.id}: {i.branch}" for i in _built(db, run, agent_ids)
            if i.branch and i.status != "done" and not (i.pr or _is_pr(i.github_url))]


def _check_unsigned_reviews(db: Session, run: Run, agent_ids: list[str]) -> list[str]:
    if not agent_ids:
        return []
    items = db.scalars(select(Item).where(
        Item.project_id == run.project_id, Item.status == "review",
        Item.built_by.in_(agent_ids)))
    return [f"{i.id}: in review, not signed off" for i in items]


def _check_red_ci(db: Session, run: Run, agent_ids: list[str]) -> list[str]:
    from app.services import ci_pull

    prs = [i for i in _built(db, run, agent_ids) if i.pr or _is_pr(i.github_url)]
    red: list[str] = []
    unanswered = 0
    for i in prs:
        verdicts = [q.get("passed") for a in (i.evidence or []) if isinstance(a, dict)
                    and a.get("kind") == "attestation"
                    for q in (a.get("predicates") or [])
                    if isinstance(q, dict) and q.get("name") == "suite_green"]
        if not verdicts:
            unanswered += 1
        elif verdicts[-1] is False:
            red.append(f"{i.id}: suite_green failed")
    err = ci_pull.last_error()
    if unanswered and err:
        raise RuntimeError(f"CI pull refused ({err})")
    return red


def _check_offline_agents(db: Session, run: Run, agent_ids: list[str]) -> list[str]:
    from app.services import fleet as fleet_svc

    if not agent_ids:
        return []
    out = []
    for a in db.scalars(select(Agent).where(Agent.id.in_(agent_ids))):
        if fleet_svc.presence_state(a) != "offline":
            continue
        held = list(db.scalars(select(Item.id).where(
            Item.project_id == run.project_id, Item.claimed_by == a.id,
            Item.status.in_(("in_progress", "review")))))
        if held:
            out.append(f"{a.id} holds {', '.join(held)}")
    return out


CHECKS = {
    "orphaned_branches": _check_orphaned_branches,
    "unsigned_reviews": _check_unsigned_reviews,
    "red_ci": _check_red_ci,
    "offline_agents": _check_offline_agents,
}


def left_behind(db: Session, run: Run, agent_ids: list[str]) -> dict:
    """Each check runs now, on read. `ran, found N` | `ran, found nothing` | `could not run:
    <why>`. A check that raises is `could not run`, never `found nothing`; `nothing_left_behind`
    is true only when every check ran and found nothing."""
    checks = []
    for name in CHECK_NAMES:
        try:
            found = list(CHECKS[name](db, run, agent_ids))
        except Exception as exc:  # noqa: BLE001 — a failing check must not read as clean
            db.rollback()
            why = str(exc) or exc.__class__.__name__
            checks.append({"name": name, "state": "could_not_run", "found": [],
                           "result": f"could not run: {why}"})
            continue
        checks.append({"name": name, "state": "found" if found else "nothing", "found": found,
                       "result": f"ran, found {len(found)}" if found else "ran, found nothing"})
    return {"checks": checks, "nothing_left_behind": all(c["state"] == "nothing" for c in checks)}


def get_run(db: Session, project_id: str, run_id: str, *, now: datetime | None = None) -> dict | None:
    run = db.get(Run, run_id)
    if run is None or run.project_id != project_id:
        return None
    seat_ids, agent_ids = _seats(db, run)
    return {"run": report_row(db, run), "timeline": _timeline(db, run, agent_ids, now),
            "children": _children(db, seat_ids), "left_behind": left_behind(db, run, agent_ids),
            "call_detail_retention_days": int(settings.agent_call_retention_days)}
