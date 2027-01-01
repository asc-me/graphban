"""Runs: one row per supervisor drain (GRPH-2214, GRPH-P112 "Sources of truth").

The server writes the row from records it already receives, with no new agent-side reporting:
the first seat a supervisor mints opens the run, and that drain's `drained` / `stalled` alert
closes it. Everything else in a run is read from existing records joined on the run's seats.
A fact with no record serializes as `NOT_RECORDED`, never a blank or a zero.

GRPH-2238: an installed drain service (`gbfleet service`) restarts `until` every interval and
each start registers a NEW supervisor, so a run keyed on its minter became a new run every
few minutes. A service's run is keyed on the drain it declared at `register_agent`
(`capabilities.drain.service`) and the machine it runs on, and consecutive starts with no gap
longer than `idle_window` extend one run. A run no seat or supervisor has touched for its idle
window closes on its own (`idle` for a service, `exited` for a one-off `until`) — it no longer
waits for a PRD notice, so line runs close too. `settle` applies both rules on read and at
every mint, which is also what folds runs opened before this change.
"""
# area: fleet
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Agent, AttemptTelemetry, Delegation, Enrolment, Item, Run, utcnow

NOT_RECORDED = "not recorded"
#: What a run reads as when every seat agent has left presence and no exit alert closed it.
ENDED_NO_EXIT = "ended, no exit recorded"
#: `reach_refused` (GRPH-2727): the drain's only remaining work is reach-refused items. It
#: closes the run like a stall does — the run ended and said why — but the watcher reads it
#: as finished for the PRD, so the next queued PRD may start.
CLOSING_OUTCOMES = ("drained", "stalled", "reach_refused")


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


#: GRPH-2238. How long a run may go with no seat mint and no seat or supervisor seen before it
#: is over. A service drain's window is the larger of this and its own restart interval plus
#: `fleet.DRAIN_RESTART_MARGIN_SECONDS`: a start inside it extends the run, and a run past it
#: with no live seat closes.
RUN_IDLE_WINDOW_SECONDS = 600
#: The outcome a run closed by its idle window carries: a service whose restarts stopped
#: coming went `idle`; a one-off `until` that left presence `exited`.
IDLE = "idle"
EXITED = "exited"


def _service_key(db: Session, minted_by: str | None) -> tuple[str, str | None, int] | None:
    """(service name, machine, interval) a supervisor declared as an installed drain service,
    or None for a one-off `until`, a human mint, or an agent that declared no drain."""
    from app.services import fleet as fleet_svc

    agent = db.get(Agent, minted_by) if minted_by else None
    record = fleet_svc.drain_record(agent) if agent is not None else None
    if record is None:
        return None
    return record["service"], _machine(db, minted_by), record["every"]


def idle_window(db: Session, run: Run) -> timedelta:
    """The gap after which `run` is over (GRPH-2238): `RUN_IDLE_WINDOW_SECONDS`, or a service
    drain's restart interval plus margin when that is longer."""
    from app.services import fleet as fleet_svc

    secs = RUN_IDLE_WINDOW_SECONDS
    key = _service_key(db, run.minted_by)
    if key is not None:
        secs = max(secs, key[2] + fleet_svc.DRAIN_RESTART_MARGIN_SECONDS)
    return timedelta(seconds=secs)


def _supervisors_and_seats(db: Session, run: Run) -> tuple[list[Enrolment], list[Agent],
                                                            list[Agent]]:
    seats = list(db.scalars(select(Enrolment).where(Enrolment.run_id == run.id)))
    seat_agents = list(db.scalars(select(Agent).where(
        Agent.enrolment_id.in_([e.id for e in seats])))) if seats else []
    minters = {m for m in [run.minted_by] + [e.minted_by for e in seats] if m}
    supervisors = list(db.scalars(select(Agent).where(Agent.id.in_(minters)))) \
        if minters else []
    return seats, seat_agents, supervisors


def last_activity(db: Session, run: Run) -> datetime | None:
    """The newest record of the run doing anything: its start, a seat mint, or any of its
    seat agents or supervisors seen. None when the run has no seat at all — nothing to judge
    it by, so it is never closed on a guess."""
    seats, seat_agents, supervisors = _supervisors_and_seats(db, run)
    if not seats:
        return None
    stamps = [_aware(run.started_at)] + [_aware(e.created_at) for e in seats] + \
        [_aware(a.last_seen_at) for a in seat_agents + supervisors]
    return max((t for t in stamps if t is not None), default=None)


def _same_drain(a: Run, b: Run) -> bool:
    """Two runs of one drain share a scope, or one of them has none yet (GRPH-2224)."""
    if a.scope_kind is None or b.scope_kind is None:
        return True
    return (a.scope_kind, a.scope_id) == (b.scope_kind, b.scope_id)


def _merge(db: Session, into: Run, other: Run) -> None:
    for seat in db.scalars(select(Enrolment).where(Enrolment.run_id == other.id)):
        seat.run_id = into.id
    if into.scope_kind is None and other.scope_kind is not None:
        into.scope_kind, into.scope_id = other.scope_kind, other.scope_id
        if _scope_named(into):
            into.name = other.name
    db.delete(other)


def settle(db: Session, project_id: str, *, now: datetime | None = None) -> None:
    """Fold and close the project's open runs by the idle-window rule (GRPH-2238).

    Merge: open runs of the same installed drain service on the same machine and scope,
    where one started within the idle window of the previous one's last activity, are one
    run — the earlier keeps the seats of the later. Close: an open run whose last activity
    is older than its idle window and none of whose seat agents is inside presence closes
    with `closed_at` = that last activity and outcome `idle` (a service) or `exited`.
    Flushes, does not commit."""
    from app.services import fleet as fleet_svc

    now = now or datetime.now(timezone.utc)
    open_runs = list(db.scalars(select(Run).where(
        Run.project_id == project_id, Run.closed_at.is_(None)).order_by(Run.started_at)))
    by_service: dict[tuple, list[Run]] = {}
    for run in open_runs:
        key = _service_key(db, run.minted_by)
        if key is not None:
            by_service.setdefault((key[0], key[1], run.name if not _scope_named(run) else ""),
                                  []).append(run)
    gone: set[str] = set()
    for runs in by_service.values():
        kept: list[Run] = []
        for run in runs:
            prev = next((k for k in reversed(kept) if _same_drain(k, run)), None)
            last = last_activity(db, prev) if prev is not None else None
            if prev is not None and (last is None or
                                     _aware(run.started_at) - last <= idle_window(db, prev)):
                _merge(db, prev, run)
                gone.add(run.id)
                db.flush()
            else:
                kept.append(run)
    for run in open_runs:
        if run.id in gone:
            continue
        last = last_activity(db, run)
        if last is None or now - last <= idle_window(db, run):
            continue
        _seats_, seat_agents, _sup = _supervisors_and_seats(db, run)
        if any(fleet_svc.presence_state(a, now=now) != "offline" for a in seat_agents):
            continue
        service = _service_key(db, run.minted_by) is not None
        run.closed_at = last
        run.outcome = IDLE if service else EXITED
        window = int(idle_window(db, run).total_seconds())
        run.exit_reason = (f"no seat minted and no seat or supervisor seen for {window}s "
                           f"after {last.isoformat()}")
    db.flush()


def open_for_seat(db: Session, *, project_id: str, wave: str | None, minted_by: str | None,
                  issued_by: str | None, prd_id: str | None, line_id: str | None) -> Run:
    """The open run this seat belongs to, opening it on the supervisor's FIRST seat.

    A supervisor is its minter (agent or human) plus its wave tag; under the default tag
    (`wave` or none) its scope tells its drains apart. A second seat from the same supervisor
    joins the open run; it never opens a second. An installed drain service is the exception
    (GRPH-2238): its supervisor is the service name and machine it declared, so a restart's
    new supervisor joins the run the last start left open inside the idle window.

    Scope is not only the first seat's (GRPH-2224): a line drain's first seats can carry no
    line id. A later seat that carries a prd or line id gives it to an open run that has none
    (renaming a scope-named run to match). A run that already has a scope keeps it. Flushes,
    does not commit — the caller's mint commits.
    """
    kind, scope_id = _scope(prd_id, line_id)
    name = _name(wave, kind, scope_id)
    minter = minted_by or (f"user:{issued_by}" if issued_by else None)
    settle(db, project_id)
    stmt = select(Run).where(Run.project_id == project_id, Run.closed_at.is_(None))
    service = _service_key(db, minted_by)
    if service is not None:
        # GRPH-2238: every start of an installed drain service registers a new supervisor;
        # the drain is the service on this machine, not whoever minted.
        open_runs = [r for r in db.scalars(stmt.order_by(Run.started_at.desc()))
                     if (_service_key(db, r.minted_by) or (None,))[:2] == service[:2]]
    else:
        stmt = stmt.where(Run.minted_by == minter) if minter else \
            stmt.where(Run.minted_by.is_(None))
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
    the run's seats already wrote. A count with no record behind it is `NOT_RECORDED`.

    Merged and PRs are read the way the run's own timeline and children read them
    (GRPH-2225): an item is merged when it is `done` and the run built it, signed it off, or
    has a `sign_off` on its timeline; it is a PR when it carries a PR receipt — `github_url`,
    a legacy `pr` dict, or the `url` evidence gbfleet stamps when it opens one — and the run
    built, reviewed, signed off or delegated it. Counting only `built_by` items with a
    `github_url` read 0 for a drain whose merges and PRs were all on its timeline."""
    seat_ids, agent_ids = _seats(db, run)
    if not seat_ids:
        return {k: NOT_RECORDED for k in ("items_built", "items_reviewed", "items_bounced",
                                          "items_merged", "pr_count", "tokens")}
    built = _built(db, run, agent_ids)
    reviewed = db.scalar(select(func.count()).select_from(Item).where(
        Item.project_id == run.project_id, Item.reviewed_by.in_(agent_ids))) if agent_ids else 0
    atts = list(db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.enrolment_id.in_(seat_ids))))
    bounced = sum(1 for a in atts if a.outcome == "bounced")
    reported = [a for a in atts if a.tokens_in is not None or a.tokens_out is not None]
    tokens = sum((a.tokens_in or 0) + (a.tokens_out or 0) for a in reported) if reported \
        else NOT_RECORDED
    touched = _touched(db, run, seat_ids, agent_ids, built, atts)
    signed = set(_signed_off_ids(db, agent_ids))
    merged = [i for i in touched.values() if i.status == "done"
              and (i.built_by in agent_ids or i.reviewed_by in agent_ids or i.id in signed)]
    return {
        "items_built": len(built),
        "items_reviewed": int(reviewed or 0),
        "items_bounced": bounced,
        # `done` is the server's own merge-complete state: sign-off follows a green PR.
        "items_merged": len(merged),
        "pr_count": sum(1 for i in touched.values() if pr_url(i)),
        "tokens": tokens,
    }


def _signed_off_ids(db: Session, agent_ids: list[str]) -> list[str]:
    """Item ids the run's agents signed off, from their calls (swept by age, so the durable
    `reviewed_by` is read beside it)."""
    from app.models import AgentCall

    if not agent_ids:
        return []
    return [t for t in db.scalars(select(AgentCall.target).where(
        AgentCall.agent_id.in_(agent_ids), AgentCall.tool == "sign_off",
        AgentCall.ok.is_(True))) if t]


def _touched(db: Session, run: Run, seat_ids: list[str], agent_ids: list[str],
             built: list[Item], atts: list[AttemptTelemetry]) -> dict[str, Item]:
    """Every item the run had a hand in: built, reviewed, signed off on its timeline, or
    named by one of its children's seats, delegations or attempts."""
    out = {i.id: i for i in built}
    ids: set[str] = set(_signed_off_ids(db, agent_ids))
    ids |= {a.item_id for a in atts if a.item_id}
    ids |= {i for i in db.scalars(select(Enrolment.item_id).where(
        Enrolment.id.in_(seat_ids))) if i}
    deleg_ids = [d for d in db.scalars(select(Enrolment.delegation_id).where(
        Enrolment.id.in_(seat_ids))) if d] + [a.delegation_id for a in atts if a.delegation_id]
    if deleg_ids:
        ids |= set(db.scalars(select(Delegation.item_id).where(Delegation.id.in_(deleg_ids))))
    stmt = select(Item).where(Item.project_id == run.project_id)
    conds = []
    if agent_ids:
        conds.append(Item.reviewed_by.in_(agent_ids))
    ids -= set(out)
    if ids:
        conds.append(Item.id.in_(ids))
    if conds:
        for i in db.scalars(stmt.where(or_(*conds))):
            out.setdefault(i.id, i)
    return out


def pr_url(item: Item) -> str:
    """The item's PR receipt: `github_url` / legacy `pr` dict, else the latest PR url in its
    evidence (gbfleet's `pr_opened` receipt). "" when it has none."""
    from app.services import items as items_svc

    url = items_svc.recorded_pr_url(item)
    if url:
        return url
    for e in reversed(list(item.evidence or [])):
        if isinstance(e, dict) and _is_pr(str(e.get("url") or "")):
            return str(e["url"])
    return ""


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
    settle(db, project_id, now=now)  # GRPH-2238: runs past their idle window close on read
    db.commit()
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
#: What happened, per tool: a review entry says whether it was a claim, a sign-off or a
#: bounce (GRPH-2225), not only that "a review" occurred.
TIMELINE_ACTIONS = {
    "claim_next": "claimed", "claim_cluster": "claimed", "next_cluster": "claimed",
    "claim_item": "claimed", "claim_review": "claimed for review", "bounce": "bounced",
    "sign_off": "signed off",
}
VERDICT_TOOLS = ("sign_off", "bounce")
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
    showing an empty (or short) timeline as if nothing happened.

    `claim_review` takes no item argument, so its call row carries no target. Its item is
    read from the ledger (GRPH-2225): the item that agent next signed off or bounced, else
    the review it holds now. A `claim_review` none of those names claimed nothing — the
    queue was empty — and is not an event (GRPH-2242)."""
    days = int(settings.agent_call_retention_days)
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days) if days > 0 else None
    started = _aware(run.started_at)
    expired = cutoff is not None and started is not None and started < cutoff
    events: list[dict] = []
    for c, item in _timeline_calls(db, run.project_id, agent_ids):
        ts = _aware(c.ts)
        events.append({"ts": ts.isoformat() if ts else NOT_RECORDED,
                       "kind": TIMELINE_TOOLS[c.tool], "action": TIMELINE_ACTIONS[c.tool],
                       "agent_id": c.agent_id, "item": item or NOT_RECORDED})
    return {"events": events, "call_detail": CALL_DETAIL_EXPIRED if expired else "available",
            "note": CALL_DETAIL_EXPIRED if expired else None}


def _timeline_calls(db: Session, project_id: str, agent_ids: list[str]) -> list[tuple]:
    """The agents' accepted timeline calls, oldest first, each with the item it names. A
    target-less `claim_review` reads its item from the ledger (`_review_claim_item`); one
    nothing names claimed nothing and is dropped (GRPH-2242). The timeline and the review
    children's rows (GRPH-2243) both read claims from here, so they cannot disagree."""
    from app.models import AgentCall

    if not agent_ids:
        return []
    calls = list(db.scalars(select(AgentCall).where(
        AgentCall.agent_id.in_(agent_ids), AgentCall.tool.in_(list(TIMELINE_TOOLS)),
        AgentCall.ok.is_(True)).order_by(AgentCall.ts, AgentCall.id)))
    held = {i.review_claimed_by: i.id for i in db.scalars(select(Item).where(
        Item.project_id == project_id, Item.status == "review",
        Item.review_claimed_by.in_(agent_ids)))}
    out = []
    for n, c in enumerate(calls):
        item = c.target
        if not item and c.tool == "claim_review":
            item = _review_claim_item(c, calls[n + 1:], held)
            if not item:
                # Nothing names what it claimed: an empty queue returns `claimed: false`
                # with ok=True (GRPH-2242). That is not a claim; leave it out.
                continue
        out.append((c, item))
    return out


def _review_claims(db: Session, project_id: str, agent_ids: list[str]) -> dict[str, list[str]]:
    """Each agent's review-claimed items, oldest first, once each (GRPH-2243)."""
    out: dict[str, list[str]] = {}
    for c, item in _timeline_calls(db, project_id, agent_ids):
        if c.tool == "claim_review" and item and item not in out.setdefault(c.agent_id, []):
            out[c.agent_id].append(item)
    return out


def _review_claim_item(call, later: list, held: dict[str, str]) -> str:
    """The item a target-less `claim_review` call took: that agent's next verdict, or a later
    claim naming an item, before its next `claim_review`; the review it holds now when this
    is its last `claim_review`. "" when nothing names one — the call claimed nothing."""
    for c in later:
        if c.agent_id != call.agent_id:
            continue
        if c.tool == "claim_review":
            return c.target or ""
        if c.tool in VERDICT_TOOLS and c.target:
            return c.target
    return held.get(call.agent_id, "")


#: verdict tool -> the outcome a review child's row reads (GRPH-2242).
VERDICT_OUTCOMES = {"sign_off": "signed_off", "bounce": "bounced"}
#: A review child that claimed for review and gave no sign_off or bounce (GRPH-2243).
NO_VERDICT = "no verdict"


def _verdicts(db: Session, agent_ids: list[str]) -> dict[str, list[tuple[str, str]]]:
    """Each agent's accepted verdict calls, oldest first, as (item, outcome)."""
    from app.models import AgentCall

    if not agent_ids:
        return {}
    out: dict[str, list[tuple[str, str]]] = {}
    for c in db.scalars(select(AgentCall).where(
            AgentCall.agent_id.in_(agent_ids), AgentCall.tool.in_(list(VERDICT_OUTCOMES)),
            AgentCall.ok.is_(True), AgentCall.target != "").order_by(AgentCall.ts,
                                                                      AgentCall.id)):
        out.setdefault(c.agent_id, []).append((c.target, VERDICT_OUTCOMES[c.tool]))
    return out


def _declared(caps: dict | None, key: str) -> str | None:
    v = (caps or {}).get(key) if isinstance(caps, dict) else None
    return v.strip() if isinstance(v, str) and v.strip() and v != "undeclared" else None


def _children(db: Session, project_id: str, seat_ids: list[str]) -> list[dict]:
    """One row per child attempt. Vendor, model and item come from the attempt; where the
    attempt has none, from the seat's agent's declaration, then the seat's delegation and
    the supervisor's launch record (`adapter_launched`, `chosen_winner` = `adapter:model`)
    (GRPH-2225). A review seat is bound to no item: its row's item and outcome come from
    that seat agent's own sign_off / bounce calls (GRPH-2242); with no verdict at all, from its
    review claims as the timeline reads them, outcome `no verdict` (GRPH-2243). `not recorded`
    only when none of those holds it."""
    from app.services.fleet import canonical_vendor

    if not seat_ids:
        return []
    seats = {e.id: e for e in db.scalars(select(Enrolment).where(Enrolment.id.in_(seat_ids)))}
    agents = {a.enrolment_id: a for a in db.scalars(select(Agent).where(
        Agent.enrolment_id.in_(seat_ids)))}
    rows = list(db.scalars(select(AttemptTelemetry).where(
        AttemptTelemetry.enrolment_id.in_(seat_ids)).order_by(AttemptTelemetry.id)))
    verdicts = _verdicts(db, [a.id for a in agents.values()])
    claims = _review_claims(db, project_id, [a.id for a in agents.values()])
    out = []
    for a in rows:
        seat = seats.get(a.enrolment_id)
        agent = agents.get(a.enrolment_id)
        deleg_id = a.delegation_id or (seat.delegation_id if seat else None)
        deleg = db.get(Delegation, deleg_id) if deleg_id else None
        if deleg is None and agent is not None:
            deleg = db.scalars(select(Delegation).where(Delegation.agent_id == agent.id)
                               .order_by(Delegation.created_at.desc())).first()
        child = db.get(Agent, deleg.agent_id) if deleg is not None and deleg.agent_id else None
        winner = (a.chosen_winner or "").split(":", 1)
        adapter = a.adapter_launched or (winner[0] if winner[0] else None)
        vendor = (a.vendor or _declared(agent.capabilities if agent else None, "vendor")
                  or _declared(child.capabilities if child else None, "vendor")
                  or (canonical_vendor(adapter) if adapter else None))
        model = (a.model or _declared(agent.capabilities if agent else None, "model")
                 or (deleg.declared_model if deleg is not None else None)
                 or (winner[1] if len(winner) == 2 and winner[1] else None))
        item = (a.item_id or (deleg.item_id if deleg is not None else None)
                or (seat.item_id if seat else None))
        mine = verdicts.get(agent.id, []) if agent is not None else []
        # The verdict on this row's item; with no item, the agent's latest verdict.
        verdict = next((v for v in reversed(mine) if v[0] == item), None) if item else (
            mine[-1] if mine else None)
        # No verdict at all: the review seat claimed and left (GRPH-2243). Its row names what
        # it claimed — the same inference the timeline draws — and says it gave no verdict.
        claimed = claims.get(agent.id, []) if agent is not None and not mine else []
        item = item or (verdict[0] if verdict else None) or (", ".join(claimed) or None)
        outcome = a.outcome or (verdict[1] if verdict else None) or (
            NO_VERDICT if claimed else None)
        out.append({
            "id": a.id, "item_id": item or NOT_RECORDED,
            "vendor": vendor or NOT_RECORDED, "model": model or NOT_RECORDED,
            "wall_seconds": a.wall_seconds if a.wall_seconds is not None else NOT_RECORDED,
            "outcome": outcome or NOT_RECORDED,
        })
    return out


#: An item whose branch is still live work: in flight, or awaiting a verdict.
LIVE_STATUSES = ("in_progress", "review")


def _check_orphaned_branches(db: Session, run: Run, agent_ids: list[str]) -> list[str]:
    """A branch left behind: its item is not done, not in flight or review, and has no PR
    (GRPH-2225). A branch with an open PR — gbfleet's `url` receipt counts — or whose item
    is in review or in progress is live work, not an orphan."""
    return [f"{i.id}: {i.branch}" for i in _built(db, run, agent_ids)
            if i.branch and i.status != "done" and i.status not in LIVE_STATUSES
            and not pr_url(i)]


def _check_unsigned_reviews(db: Session, run: Run, agent_ids: list[str]) -> list[str]:
    if not agent_ids:
        return []
    items = db.scalars(select(Item).where(
        Item.project_id == run.project_id, Item.status == "review",
        Item.built_by.in_(agent_ids)))
    return [f"{i.id}: in review, not signed off" for i in items]


def _check_red_ci(db: Session, run: Run, agent_ids: list[str]) -> list[str]:
    from app.services import ci_pull

    prs = [i for i in _built(db, run, agent_ids) if pr_url(i)]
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
    settle(db, project_id, now=now)
    db.commit()
    run = db.get(Run, run_id)
    if run is None:  # folded into an earlier run of the same drain
        return None
    seat_ids, agent_ids = _seats(db, run)
    return {"run": report_row(db, run), "timeline": _timeline(db, run, agent_ids, now),
            "children": _children(db, run.project_id, seat_ids),
            "left_behind": left_behind(db, run, agent_ids),
            "call_detail_retention_days": int(settings.agent_call_retention_days)}
