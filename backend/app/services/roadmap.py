"""Roadmap service — PRD lanes built from lifecycle state (`list_lanes`), and the legacy
hand-entered milestones grouped into phases (`list_roadmap`)."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Milestone

PHASE_META = {
    "mvp": {"key": "mvp", "name": "MVP", "window": "2–4 weeks", "color": "#c6f24e"},
    "post": {"key": "post", "name": "Post-MVP", "window": "Q3 2026", "color": "#7ca2ff"},
    "later": {"key": "later", "name": "Later", "window": "exploring", "color": "#a78bfa"},
}
PHASE_ORDER = ["mvp", "post", "later"]


def list_roadmap(db: Session, project_id: str | None = None) -> list[dict]:
    stmt = select(Milestone)
    if project_id:
        stmt = stmt.where(Milestone.project_id == project_id)
    milestones = list(db.scalars(stmt.order_by(Milestone.sort_order.asc())).all())

    out = []
    for key in PHASE_ORDER:
        group = [m for m in milestones if m.phase == key]
        if not group:
            continue
        done = sum(1 for m in group if m.done)
        meta = PHASE_META[key]
        out.append({
            **meta,
            "done": done,
            "total": len(group),
            "milestones": [
                {"title": m.title, "tag": m.tag, "done": m.done} for m in group
            ],
        })
    return out


# ---- Lanes: the roadmap builds itself from PRD state (GRPH-P119, GRPH-2345) ---------------
#
# Every PRD in the project sits in exactly one of Now, Next, Later or Shipped, placed on READ
# from the state at that read alone. Nothing from an earlier classification is stored or
# remembered: a card is at worst one refresh interval behind.

LANES = ("now", "next", "later", "shipped")
LANE_NAMES = {"now": "Now", "next": "Next", "later": "Later", "shipped": "Shipped"}

#: An item that has started: someone picked it up. `done` counts — a built and merged PRD
#: waits in Now for the person step that closes it.
STARTED = ("in_progress", "review", "done")
#: An item in flight right now.
ACTIVE = ("in_progress", "review")

RULE_CLOSED = "closed"
RULE_STARTED = "item started"
RULE_DRAIN = "drain live"
RULE_DECOMPOSED = "approved, decomposed, nothing started"
RULE_APPROVED = "approved, not decomposed"
RULE_UNGRILLED = "draft or under grill"

READY_TO_CLOSE = "all tasks done, ready to close"


def _drain_live(db: Session, run, now) -> bool:
    """An open, unsettled run — read the way the Runs report reads it, without writing.

    Settled means closed (any outcome, success or failure), ended with every seat agent out
    of presence, or past its idle window with no seat agent present (what `runs.settle`
    would close on its next pass). A public read must not write, so the settle rule is
    evaluated here rather than invoked.
    """
    from app.services import fleet as fleet_svc
    from app.services import runs as runs_svc

    if run.closed_at is not None or runs_svc.state(db, run) != "open":
        return False
    last = runs_svc.last_activity(db, run)
    if last is None or now - last <= runs_svc.idle_window(db, run):
        return True
    _seats, seat_agents, _sup = runs_svc._supervisors_and_seats(db, run)
    return any(fleet_svc.presence_state(a, now=now) != "offline" for a in seat_agents)


def _place(prd, statuses: list[str], drain: bool) -> tuple[str, str]:
    """(lane, rule) for one PRD. The order is the rule order: Shipped, Now, Next, Later."""
    if prd.close_record is not None:
        return "shipped", RULE_CLOSED
    if any(s in STARTED for s in statuses):
        return "now", RULE_STARTED
    if drain:
        return "now", RULE_DRAIN
    if prd.status == "approved":
        return ("next", RULE_DECOMPOSED) if statuses else ("next", RULE_APPROVED)
    return "later", RULE_UNGRILLED


def list_lanes(db: Session, project_id: str | None = None, *, now=None) -> dict:
    """`{"lanes": [{key, name, prds: [card]}]}` in Now, Next, Later, Shipped order.

    A card: `id`, `title`, `status`, `lane`, `rule` (what placed it), `done`, `total`,
    `active` (items in progress or review), `drain_live`, and `note` — "all tasks done,
    ready to close" when every item of an unclosed PRD is done.

    A drain is live on a PRD only through a run STARTED with that PRD id (`scope_kind`
    "prd"). A line or unscoped drain scopes no PRD and has no effect on any card.
    """
    from datetime import datetime, timezone

    from app.models import Item, Prd, Run

    now = now or datetime.now(timezone.utc)
    pstmt = select(Prd)
    istmt = select(Item.prd_id, Item.status).where(Item.prd_id.is_not(None))
    rstmt = select(Run).where(Run.closed_at.is_(None), Run.scope_kind == "prd",
                              Run.scope_id.is_not(None))
    if project_id:
        pstmt = pstmt.where(Prd.project_id == project_id)
        istmt = istmt.where(Item.project_id == project_id)
        rstmt = rstmt.where(Run.project_id == project_id)
    prds = list(db.scalars(pstmt.order_by(Prd.number.asc())))
    by_prd: dict[str, list] = {}
    for prd_id, status in db.execute(istmt):
        by_prd.setdefault(prd_id, []).append(status)
    live = {r.scope_id for r in db.scalars(rstmt) if _drain_live(db, r, now)}

    lanes: dict[str, list[dict]] = {k: [] for k in LANES}
    for prd in prds:
        statuses = by_prd.get(prd.id, [])
        lane, rule = _place(prd, statuses, prd.id in live)
        done = statuses.count("done")
        all_done = lane == "now" and bool(statuses) and done == len(statuses)
        lanes[lane].append({
            "id": prd.id, "title": prd.title, "status": prd.status, "lane": lane,
            "rule": rule, "done": done, "total": len(statuses),
            "active": sum(1 for s in statuses if s in ACTIVE),
            "drain_live": prd.id in live,
            "note": READY_TO_CLOSE if all_done else None,
        })
    # Next: a decomposed PRD with nothing started heads the lane; not-decomposed follows.
    lanes["next"].sort(key=lambda c: 0 if c["rule"] == RULE_DECOMPOSED else 1)
    return {"lanes": [{"key": k, "name": LANE_NAMES[k], "prds": lanes[k]} for k in LANES]}


VIEWS = ("phases", "lanes")


def read(db: Session, project_id: str | None, view: str = "phases"):
    """What every roadmap route returns: the project route, the public/embed route and the
    hosted `{org}/{path_id}/roadmap` route all read through here, so they read the same
    lanes. `view=phases` is the legacy milestone list the current board renders; `lanes` is
    the PRD lane board. Raises ValueError on any other view."""
    if view == "lanes":
        return list_lanes(db, project_id=project_id)
    if view == "phases":
        return list_roadmap(db, project_id=project_id)
    raise ValueError(f"view must be one of {', '.join(VIEWS)}")
