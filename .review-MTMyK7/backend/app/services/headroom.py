"""The per-entitlement headroom ledger (PRD-62 S3).

Runners report events; the server DERIVES each entitlement's D4 state from them on read.
Nothing here stores a state, so there is no column that can disagree with the events.

States: `available` (a child registered), `unknown` (never measured — ranked below available,
never treated as available), `exhausted` (a VendorLimit; the vendor's text is quoted verbatim,
D5), `broken` (failed before registering for a non-quota reason; a runner re-declaring it at
register_agent lifts it to `unknown`), `unreachable` (every runner
that declared it has lapsed — derived from presence, never stored).

**No burst onto an unmeasured entitlement.** An `unknown` or `broken` entitlement admits ONE
in-flight child until its first event arrives; that child registering moves it to `available`.
`broken` is probed the same way, so one registering child is how it recovers.

**Only a runner that declares the entitlement may report on it.** The reporter must be a
registered agent whose `entitlement_ids` names it; otherwise any worker in the org could post
`limit_hit` and lock an entitlement out of every `spawn_start`. The way back from `exhausted`
is that same holder reporting `registered` once its own vendor session works again (D5: the
reset is never parsed here, so the server cannot lift it on a clock).
"""
# area: fleet
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import NotFound, Validation
from app.models import (Agent, Entitlement, EntitlementEvent, OrgUtilizationReport, Organization,
                        Project, User, utcnow)
from app.services import handles
from app.services import quotas

EVENTS: tuple[str, ...] = ("spawn_start", "registered", "limit_hit", "spawn_failed", "spend")
#: Events that settle the state. `spawn_start` and `spend` do not.
_SETTLING = {"registered": "available", "limit_hit": "exhausted", "spawn_failed": "broken"}
#: A `spawn_start` with no outcome stops counting as in flight after this long, so a runner
#: that died mid-spawn cannot hold the one slot forever.
INFLIGHT_TTL = timedelta(minutes=15)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _events(db: Session, entitlement_id: str) -> list[EntitlementEvent]:
    return list(db.scalars(select(EntitlementEvent)
                           .where(EntitlementEvent.entitlement_id == entitlement_id)
                           .order_by(EntitlementEvent.id)).all())


def _in_flight(events: list[EntitlementEvent], now: datetime) -> int:
    """Spawns started and not yet settled. A settling event closes the oldest open start."""
    open_starts: list[datetime] = []
    for e in events:
        if e.event == "spawn_start":
            open_starts.append(_aware(e.created_at))
        elif e.event in _SETTLING and open_starts:
            open_starts.pop(0)
    return sum(1 for t in open_starts if now - t < INFLIGHT_TTL)


def _declarers(db: Session, row: Entitlement) -> list[Agent]:
    # Scoped to the entitlement's org in SQL: a runner can only declare its own org's
    # entitlements, so agents elsewhere are never candidates. `entitlement_ids` is JSON, so
    # the membership test stays in Python, over this org's live agents only.
    return [a for a in db.scalars(
        select(Agent).join(Project, Project.id == Agent.project_id)
        .where(Agent.dismissed_at.is_(None), Project.org_id == row.org_id)).all()
            if row.id in (a.entitlement_ids or [])]


def _unreachable(db: Session, row: Entitlement) -> bool:
    from app.services import fleet as fleet_svc  # fleet imports widely; keep this lazy

    agents = _declarers(db, row)
    return bool(agents) and all(fleet_svc.presence_state(a) in ("offline", "quarantined")
                                for a in agents)


def headroom(db: Session, row: Entitlement, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    events = _events(db, row.id)
    settled = [e for e in events if e.event in _SETTLING]
    last = settled[-1] if settled else None
    state = _SETTLING[last.event] if last else "unknown"
    # D4: a runner re-declaring a `broken` entitlement lifts it to `unknown` — still probed by
    # one child, never `available` on a declaration alone. `limit_hit` is not lifted this way:
    # only the vendor session working again (a `registered` report) ends `exhausted`.
    if state == "broken" and any(e.event == "declared" and e.id > last.id for e in events):
        state = "unknown"
    # The state the events alone give, kept when presence overrides it: an unreachable
    # entitlement still says what it last reported, so the page can say "last known AVAILABLE".
    settled_state = state
    if _unreachable(db, row):
        state = "unreachable"
    spawns = sum(1 for e in events if e.event == "registered")
    reported = [e for e in events if e.event == "spend" and e.tokens is not None]
    return {
        "state": state,
        "last_known_state": settled_state if state == "unreachable" else None,
        # Verbatim (D5): never parsed into a time here, so no reset is invented.
        "vendor_text": last.vendor_text if last and state in ("exhausted", "broken") else "",
        "since": _aware(last.created_at).isoformat() if last else None,
        "in_flight": _in_flight(events, now),
        # Unreported is a count, never a zero spend (same shape as `spend.totals`).
        "spend": {"tokens": sum(e.tokens for e in reported), "reported": len(reported),
                  "unreported": max(spawns - len(reported), 0)},
    }


def note_declared(db: Session, agent: Agent, entitlement_ids: list[str]) -> None:
    """Record that `agent` re-declared these entitlements at register_agent (D4). The caller
    commits. Not a reportable event: it only lifts `broken` in `headroom`."""
    for ent_id in entitlement_ids:
        db.add(EntitlementEvent(entitlement_id=ent_id, event="declared", agent_id=agent.id,
                                vendor_text="", tokens=None, created_at=utcnow()))


def _runner(a: Agent) -> dict:
    return {"agent_id": a.id, "label": a.label or "", "worktree": a.worktree or ""}


def report(db: Session, org_id: str, entitlement_id: str, event: str, *,
           agent_id: str | None = None, vendor_text: str = "", tokens=None) -> dict:
    """Record one runner event. `spawn_start` is also the admission check: it answers
    `admitted`, and records nothing when it refuses."""
    quotas.require_capacity_routing(db, org_id)
    if event not in EVENTS:
        raise Validation(f"event must be one of: {', '.join(EVENTS)}")
    # Locked before the admission read: two `spawn_start`s on an `unknown` entitlement would
    # otherwise both read in_flight=0 and both be admitted — the burst this ledger forbids.
    # A no-op on SQLite, which serializes writers anyway; raced on Postgres in
    # tests/test_lock_concurrency.py (GRPH-432).
    row = db.get(Entitlement, entitlement_id, with_for_update=True)
    if row is None or row.org_id != org_id:
        raise NotFound(f"entitlement {entitlement_id!r} not found in this org")
    reporter = db.get(Agent, agent_id) if agent_id else None
    if reporter is None or entitlement_id not in (reporter.entitlement_ids or []):
        raise Validation("report_entitlement_event is the holder's report: call it as a "
                         "registered agent that declared this entitlement at register_agent")
    if event == "spend" and tokens is not None and (
            isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0):
        raise Validation("tokens must be a non-negative integer, or omitted when unreported")
    if event in ("limit_hit", "spawn_failed") and not str(vendor_text).strip():
        raise Validation(f"{event} needs vendor_text: the vendor's own words, verbatim")
    admitted, reason = True, ""
    if event == "spawn_start":
        before = headroom(db, row)
        if before["state"] in ("exhausted", "unreachable"):
            admitted, reason = False, f"entitlement is {before['state']}"
        elif before["state"] in ("unknown", "broken") and before["in_flight"] >= 1:
            admitted, reason = False, (f"entitlement is {before['state']} and already has one "
                                       "child in flight; wait for its first report")
        if not admitted:
            return {"admitted": False, "reason": reason, "headroom": before}
    db.add(EntitlementEvent(entitlement_id=row.id, event=event, agent_id=agent_id,
                            vendor_text=str(vendor_text).strip(),
                            tokens=tokens if event == "spend" else None, created_at=utcnow()))
    if event in ("limit_hit", "spawn_failed"):
        # S4: the reason to hold an item for this entitlement is gone, so the hold ends NOW and
        # routing recalculates from the ledger — not when the TTL runs out.
        from app.services import routing
        routing.end_reservations(db, row.id, event)
    db.commit()
    if event in ("limit_hit", "spawn_failed"):
        routing.release_failed_claims(db, row.id, agent_id)
    return {"admitted": admitted, "reason": reason, "headroom": headroom(db, row)}


# ---- PRD-62 S5: forecast and utilization ------------------------------------------------------

WEEK = timedelta(days=7)
#: R7: this many whole weeks are read, and this many of them must agree before a card fires.
CAPACITY_WEEKS, CAPACITY_MIN_WEEKS = 4, 3
#: R7: a week that used less than this share of a stated budget "reset with headroom unused".
UNUSED_SHARE = 0.5
#: R7: this many of those weeks with a limit hit is "routinely runs out early".
EARLY_MIN_WEEKS = 2
#: Said wherever a not-recorded count is shown, so a zero is never read where nobody looked.
NOT_RECORDED = ("not recorded: no supervisor reports it yet. This is unknown, not zero.")
UTILIZATION_KINDS: tuple[str, ...] = ("wave_ended_capacity", "item_deferred_reset")


def report_utilization(db: Session, org_id: str, kind: str, *, count: int,
                       agent_id: str | None = None) -> dict:
    """Record one supervisor count for the org utilization rollup (PRD-62 S5)."""
    quotas.require_capacity_routing(db, org_id)
    if kind not in UTILIZATION_KINDS:
        raise Validation(f"kind must be one of: {', '.join(UTILIZATION_KINDS)}")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise Validation("count must be a positive integer")
    reporter = db.get(Agent, agent_id) if agent_id else None
    if reporter is None:
        raise Validation("report_utilization needs a registered planner: pass agent_id")
    from app.services import fleet as fleet_svc

    if reporter.active_role not in (fleet_svc.ALL_IN_ONE, "planner"):
        raise Validation("report_utilization is the planner's wave-end report")
    project = db.get(Project, reporter.project_id)
    if project is None or project.org_id != org_id:
        raise Validation("agent_id is not in this org")
    db.add(OrgUtilizationReport(org_id=org_id, kind=kind, count=count, agent_id=agent_id,
                                created_at=utcnow()))
    db.commit()
    return {"recorded": True}


def _utilization_count(db: Session, org_id: str, kind: str, start: datetime,
                       end: datetime) -> dict:
    rows = [r for r in db.scalars(select(OrgUtilizationReport).where(
        OrgUtilizationReport.org_id == org_id,
        OrgUtilizationReport.kind == kind,
    )) if start <= _aware(r.created_at) < end]
    if not rows:
        return {"count": None, "note": NOT_RECORDED}
    return {"count": sum(r.count for r in rows), "note": ""}


def _spend_between(events: list[EntitlementEvent], start: datetime, end: datetime) -> dict:
    window = [e for e in events if start <= _aware(e.created_at) < end]
    reported = [e for e in window if e.event == "spend" and e.tokens is not None]
    spawns = sum(1 for e in window if e.event == "registered")
    return {"tokens": sum(e.tokens for e in reported), "reported": len(reported),
            "unreported": max(spawns - len(reported), 0),
            "limit_hits": sum(1 for e in window if e.event == "limit_hit")}


def _projection(row: Entitlement, events: list[EntitlementEvent], now: datetime,
                week: dict) -> dict:
    """When this entitlement runs out at this week's burn rate, or why that cannot be said.

    `token_budget` is read as the amount per reset period; the registry holds no other
    period, so the basis says so. No budget and no reported spend are each a stated reason,
    never a far-off date.
    """
    if row.token_budget is None:
        return {"at": None, "reason": "no token_budget stated"}
    spend = [e for e in events if e.event == "spend" and e.tokens is not None
             and now - WEEK <= _aware(e.created_at) <= now]
    if not spend or week["tokens"] <= 0:
        return {"at": None, "reason": "no reported spend this week"}
    remaining = row.token_budget - week["tokens"]
    if remaining <= 0:
        return {"at": now.isoformat(), "reason": "", "basis": "this week's tokens already "
                "meet or pass the stated token_budget"}
    elapsed_h = max((now - min(_aware(e.created_at) for e in spend)).total_seconds() / 3600, 1.0)
    rate = week["tokens"] / elapsed_h
    return {"at": (now + timedelta(hours=remaining / rate)).isoformat(), "reason": "",
            "basis": f"{week['tokens']} reported tokens over {elapsed_h:.1f}h, against a "
                     f"token_budget of {row.token_budget} read as per reset period"}


def daily_tokens(events: list[EntitlementEvent], now: datetime, days: int = 7) -> list[int | None]:
    """Reported tokens per UTC day for the trailing `days` days, oldest first, today last.
    A day with no spend report is None, never 0: nobody reporting is not the same as no spend."""
    today = now.astimezone(timezone.utc).date()
    out: dict = {today - timedelta(days=i): None for i in range(days)}
    for e in events:
        if e.event == "spend" and e.tokens is not None:
            d = _aware(e.created_at).astimezone(timezone.utc).date()
            if d in out:
                out[d] = (out[d] or 0) + e.tokens
    return [out[today - timedelta(days=i)] for i in range(days - 1, -1, -1)]


def _runner_label(db: Session, row: Entitlement) -> dict:
    """The runner or agent label this entitlement is declared on, and the owner of a
    subscription. `label` is None when nothing is bound or declared (not an empty string)."""
    labels = [a.label for a in _declarers(db, row) if a.label]
    label = row.runner or (", ".join(labels) if labels else None)
    owner = db.get(User, row.owner_user_id) if row.owner_user_id else None
    return {"label": label, "owner": (owner.name or handles.org_handle(db, owner, row.org_id)) if owner else None}


def forecast(db: Session, row: Entitlement, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    events = _events(db, row.id)
    base = headroom(db, row, now=now)
    week = _spend_between(events, now - WEEK, now + timedelta(seconds=1))
    # D4: a `broken` entitlement names the runner that reported the failure and the runners
    # that declare it, so a person knows whose login to fix. Empty otherwise.
    failed = [e for e in events if e.event in _SETTLING]
    last = failed[-1] if failed else None
    reporter = db.get(Agent, last.agent_id) if (
        base["state"] == "broken" and last and last.agent_id) else None
    return {
        "id": row.id, "vendor": row.vendor, "kind": row.kind, "plan_label": row.plan_label,
        "state": base["state"], "vendor_text": base["vendor_text"], "since": base["since"],
        "runner": _runner_label(db, row),
        "daily_tokens": daily_tokens(events, now),
        # When the vendor text in `vendor_text` was recorded; None when there is no text.
        "seen_at": base["since"] if base["vendor_text"] else None,
        # The vendor's reset words and the owner's stated cadence, verbatim: D5 never parses
        # a reset into a time, so there is no countdown to show.
        "reset_cadence": row.reset_cadence or None,
        "token_budget": row.token_budget,
        # Stated by the owner, never parsed from vendor text (D5). None = not stated.
        "next_reset_at": _aware(row.next_reset_at).isoformat() if row.next_reset_at else None,
        "last_known_state": base["last_known_state"],
        "week": week,
        "projected_exhaustion": _projection(row, events, now, week),
        "burn_down": burn_down(row, events, now, state=base["state"]),
        "reported_by": _runner(reporter) if reporter else None,
        "declared_by": ([_runner(a) for a in _declarers(db, row)]
                        if base["state"] == "broken" else []),
    }


# ---- Burn-down: the current budget period, graded here so the page only draws it -------------

#: The owner's cadence words this reads, exactly (case and surrounding space aside). Any other
#: cadence ("5h rolling", "") leaves the period unplaced and says so: a guessed period would
#: draw a confident curve over the wrong window.
BURN_CADENCES: dict[str, str] = {"daily": "daily", "day": "daily", "weekly": "weekly",
                                 "week": "weekly", "monthly": "monthly", "month": "monthly"}
#: The forecast reads the burn over this many of the period's steps (hours for a daily budget,
#: days otherwise) before now.
BURN_RECENT_STEPS = 3


def _add_months(dt: datetime, n: int) -> datetime:
    import calendar

    m = dt.month - 1 + n
    y, m = dt.year + m // 12, m % 12 + 1
    return dt.replace(year=y, month=m, day=min(dt.day, calendar.monthrange(y, m)[1]))


def _step(period: str, dt: datetime, n: int) -> datetime:
    if period == "monthly":
        return _add_months(dt, n)
    return dt + n * (timedelta(days=1) if period == "daily" else timedelta(days=7))


def _burn_period(row: Entitlement, now: datetime) -> tuple[str, datetime, datetime] | str:
    """(period, start, end) of the budget period `now` falls in, or the reason it cannot be
    placed. The end is the owner's stated `next_reset_at`, rolled forward by the cadence while
    it is in the past — the stated reset is an anchor, not a claim about today."""
    if row.token_budget is None:
        return "no token_budget stated"
    if row.next_reset_at is None:
        return "no next reset stated"
    cadence = (row.reset_cadence or "").strip().lower()
    period = BURN_CADENCES.get(cadence)
    if period is None:
        return (f"reset cadence {row.reset_cadence!r} is not daily, weekly or monthly, "
                "so the period cannot be placed" if cadence else "no reset cadence stated")
    # Every boundary is the ANCHOR stepped n periods, both ways (GRPH-1507). Stepping from
    # the previous boundary instead carries a month-end clamp forward: a monthly reset on the
    # 31st stated months ahead walked back Jan 31 -> Dec 31 -> Nov 30 -> Oct 30 and stayed
    # on the 30th. From the anchor, only the month that lacks a 31st is clamped.
    anchor = _aware(row.next_reset_at)
    n = 0
    while _step(period, anchor, n) <= now:
        n += 1
    while _step(period, anchor, n - 1) > now:  # a reset stated far ahead: walk back to now's
        n -= 1
    return period, _step(period, anchor, n - 1), _step(period, anchor, n)


def burn_down(row: Entitlement, events: list[EntitlementEvent], now: datetime, *,
              state: str) -> dict:
    """Budget left over the current period: the actual series and the server's forecast.

    The series is budget minus REPORTED tokens; a spawn with no spend report is counted in
    `unreported` and makes `left` an upper bound (`lower_bound` on the spend), never a zero
    spend. The forecast reads the last `BURN_RECENT_STEPS` steps; a `broken` entitlement's burn
    has stopped because spawns are failing, which is said rather than forecast.
    """
    placed = _burn_period(row, now)
    if isinstance(placed, str):
        return {"available": False, "reason": placed}
    period, start, end = placed
    unit = timedelta(hours=1) if period == "daily" else timedelta(days=1)
    budget = row.token_budget
    spends = sorted(((_aware(e.created_at), e.tokens) for e in events
                     if e.event == "spend" and e.tokens is not None
                     and start <= _aware(e.created_at) <= now), key=lambda t: t[0])
    spawns = sum(1 for e in events if e.event == "registered" and start <= _aware(e.created_at) <= now)
    spent = sum(t for _, t in spends)

    def left_at(t: datetime) -> int:
        return budget - sum(tok for at, tok in spends if at <= t)

    series, t = [], start
    while t < now:
        series.append({"at": t.isoformat(), "left": left_at(t)})
        t += unit
    series.append({"at": now.isoformat(), "left": left_at(now)})

    elapsed = max((now - start) / unit, 1.0)
    recent_from = max(start, now - BURN_RECENT_STEPS * unit)
    recent_steps = max((now - recent_from) / unit, 1.0)
    recent = sum(tok for at, tok in spends if at >= recent_from) / recent_steps
    left = budget - spent
    fc: dict = {"recent_steps": BURN_RECENT_STEPS, "recent_rate": round(recent, 1),
                "avg_rate": round(spent / elapsed, 1), "runs_out_at": None,
                "left_at_reset": None, "stopped_at": None}
    if state == "broken":
        fc["verdict"] = "stopped"
        fc["stopped_at"] = spends[-1][0].isoformat() if spends else None
        stopped_elapsed = max(((spends[-1][0] if spends else now) - start) / unit, 1.0)
        fc["avg_rate"] = round(spent / stopped_elapsed, 1)
    elif left <= 0:
        fc.update(verdict="run_out", runs_out_at=(spends[-1][0] if spends else now).isoformat(),
                  left_at_reset=0)
    elif recent <= 0:
        fc.update(verdict="on_track" if spent else "no_spend", left_at_reset=left)
    else:
        out = now + unit * (left / recent)
        if out < end:
            fc.update(verdict="runs_out_early", runs_out_at=out.isoformat(), left_at_reset=0)
        else:
            fc.update(verdict="on_track",
                      left_at_reset=max(0, round(left - recent * ((end - now) / unit))))
    return {"available": True, "period": period, "step": "hour" if period == "daily" else "day",
            "start": start.isoformat(), "end": end.isoformat(), "budget": budget,
            "spent": spent, "left": left, "unreported": max(spawns - len(spends), 0),
            "series": series, "forecast": fc}


def _capacity_rows(db: Session, org_id: str) -> list[Entitlement]:
    return list(db.scalars(select(Entitlement).where(Entitlement.org_id == org_id)
                           .order_by(Entitlement.vendor, Entitlement.kind,
                                     Entitlement.created_at)).all())


def utilization(db: Session, org_id: str, *, now: datetime | None = None) -> dict:
    """Org level: the share of stated headroom used last week, and what is not recorded."""
    now = now or datetime.now(timezone.utc)
    start, end = now - 2 * WEEK, now - WEEK
    used = budget = unreported = with_budget = without_budget = 0
    for row in _capacity_rows(db, org_id):
        if row.token_budget is None:
            without_budget += 1
            continue
        spent = _spend_between(_events(db, row.id), start, end)
        with_budget += 1
        budget += row.token_budget
        used += spent["tokens"]
        unreported += spent["unreported"]
    return {
        "week_start": start.isoformat(), "week_end": end.isoformat(),
        # None when no entitlement states a budget: nothing was measured against, so the
        # share is unknown, not 0%.
        "share_used": (used / budget) if budget else None,
        # A spend with no token count is not zero tokens: with any unreported, share_used only
        # counts what was reported, so it is a floor on the real share, never the share itself.
        "share_is_lower_bound": bool(budget) and unreported > 0,
        "tokens_used": used, "budget": budget or None,
        "entitlements_with_budget": with_budget, "entitlements_without_budget": without_budget,
        "unreported_spends": unreported,
        "items_routed": _items_routed(db, org_id, start, end),
        "waves_ended_by_capacity": _utilization_count(
            db, org_id, "wave_ended_capacity", start, end),
        "items_deferred_to_reset": _utilization_count(
            db, org_id, "item_deferred_reset", start, end),
    }


def _items_routed(db: Session, org_id: str, start: datetime, end: datetime) -> int:
    """Distinct items the router CLAIMED onto an entitlement or a ladder rung in the window. The
    router writes a claim row for every routed claim, so this zero is a measured zero."""
    from app.models import Item, RoutingDecision

    # The window is in the query (GRPH-1507): filtering it in Python loaded every claim the
    # org ever made, a scan that grows with the routing history.
    ids = db.scalars(select(RoutingDecision.item_id).distinct()
                     .join(Item, Item.id == RoutingDecision.item_id)
                     .join(Project, Project.id == Item.project_id)
                     .where(Project.org_id == org_id, RoutingDecision.kind == "claim",
                            RoutingDecision.created_at >= start,
                            RoutingDecision.created_at < end)).all()
    return len(set(ids))


def capacity(db: Session, org_id: str, *, now: datetime | None = None) -> dict:
    """The Observe Harness capacity block: per entitlement, then the org rollup."""
    quotas.require_capacity_routing(db, org_id)
    now = now or datetime.now(timezone.utc)
    from app.services import routing  # routing imports this module
    rows = _capacity_rows(db, org_id)
    org = db.get(Organization, org_id)
    return {"org_id": org_id, "as_of": now.isoformat(),
            "org": {"name": org.name if org else "", "entitlement_count": len(rows)},
            "routing_decisions": routing.decisions_by_verdict(db, org_id, now=now),
            "review_reserve": routing.reserve(routing.rank(db, org_id, now=now)),
            "entitlements": [forecast(db, r, now=now) for r in rows],
            "utilization": utilization(db, org_id, now=now)}


def routine_findings(db: Session, org_id: str, *, now: datetime | None = None) -> list[dict]:
    """R7's evidence: entitlements that routinely reset with headroom unused, or run out early.

    Reads the last `CAPACITY_WEEKS` whole weeks, only those that began after the entitlement
    existed. A week with unreported spend is skipped for the "unused" reading — missing numbers
    would look like headroom. Fewer than `CAPACITY_MIN_WEEKS` readable weeks fires nothing.
    """
    now = now or datetime.now(timezone.utc)
    out: list[dict] = []
    for row in _capacity_rows(db, org_id):
        events = _events(db, row.id)
        created = _aware(row.created_at)
        weeks = []
        for k in range(1, CAPACITY_WEEKS + 1):
            start, end = now - k * WEEK, now - (k - 1) * WEEK
            if start >= created:
                weeks.append(_spend_between(events, start, end))
        if len(weeks) < CAPACITY_MIN_WEEKS:
            continue
        unused = [w for w in weeks if row.token_budget and w["unreported"] == 0
                  and w["tokens"] < UNUSED_SHARE * row.token_budget]
        early = [w for w in weeks if w["limit_hits"]]
        base = {"entitlement_id": row.id, "vendor": row.vendor, "kind": row.kind,
                "plan_label": row.plan_label, "weeks_read": len(weeks)}
        if len(unused) >= CAPACITY_MIN_WEEKS:
            out.append({**base, "kind_of": "unused", "weeks": len(unused),
                        "token_budget": row.token_budget,
                        "tokens_by_week": [w["tokens"] for w in unused]})
        if len(early) >= EARLY_MIN_WEEKS:
            out.append({**base, "kind_of": "early", "weeks": len(early)})
    return out
