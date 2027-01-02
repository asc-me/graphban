"""The questions that want an arbiter, across every project, in the order they should start
(GRPH-3427, GRPH-P163 "One watcher for every project").

The server does all the choosing, so the whole-server watcher needs no rules of its own: it
reads this list top to bottom and asks for a start on each.

Order:
1. A question holding up a drain, by the one rule the bell and Triage share
   (`alerts.impact_of` over `alerts.drain_for_rank`), oldest first.
2. Then the projects take turns, oldest question first within each, so a project with ten
   waiting questions cannot keep another's one at the back.

The statement count depends on the number of projects, never on the number of questions:
`rulings.wanted_rows` reads once for all of them, the dependants and the drain are read once
for the covered projects and once per project respectively.
"""
# area: fleet
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Item, Project
from app.services import alerts as alerts_svc
from app.services import arbiter_config, rulings


def covered_projects(db: Session) -> list[Project]:
    """Projects the arbiter is on for, archived ones left out."""
    return [p for p in db.scalars(select(Project).where(Project.archived_at.is_(None))).all()
            if arbiter_config.arbiter_is_on(db, p)]


def _when(item: Item) -> datetime:
    dt = item.created_at or datetime.min.replace(tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def wanted_in_order(db: Session, projects: list[Project] | None = None) -> list[dict]:
    projects = covered_projects(db) if projects is None else projects
    by_id = {p.id: p for p in projects}
    pairs = rulings.wanted_rows(db, list(by_id))
    if not pairs:
        return []
    from app.services import fleet as fleet_svc

    dependants = alerts_svc.unfinished_dependants(db, [i.id for i, _ in pairs])
    holders = {}
    for item, _row in pairs:
        mine = sorted(dependants.get(item.id, []), key=lambda t: (t.number or 0, t.key))
        holders[item.id] = (mine[0] if mine else None,
                            alerts_svc.wait_holder(item, mine[0] if mine else None))
    drains: dict[str, dict] = {}
    for pid in by_id:
        prds = {h.prd_id for (_t, h) in holders.values() if h is not None and h.project_id == pid}
        if prds:
            drains[pid] = fleet_svc.drain_status_many(db, pid, prds)

    def drain_of(pid: str):
        return lambda prd_id: drains.get(pid, {}).get(prd_id, "unknown")

    rows = []
    for item, row in pairs:
        ticket, holder = holders[item.id]
        drain = alerts_svc.drain_for_rank(holder, drain_of(item.project_id))
        impact = alerts_svc.impact_of(drain, ticket is not None)
        rows.append((item, {
            "question": row["id"], "question_version": row["question_version"],
            "project_id": item.project_id, "tries": row["tries"],
            "standards": bool(by_id[item.project_id].arbiter_standards),
            "asker_model": row["asker_model"], "impact": impact}))
    rows.sort(key=lambda r: (_when(r[0]), r[0].number or 0))
    first = [r for r in rows if r[1]["impact"] == "drain_waiting"]
    queues: dict[str, list] = {}
    for r in rows:
        if r[1]["impact"] != "drain_waiting":
            queues.setdefault(r[0].project_id, []).append(r)
    # Projects take turns; the project whose oldest question is oldest goes first.
    order = sorted(queues.values(), key=lambda q: _when(q[0][0]))
    rest = []
    for turn in range(max((len(q) for q in order), default=0)):
        rest.extend(q[turn] for q in order if turn < len(q))
    return [r[1] for r in first + rest]
