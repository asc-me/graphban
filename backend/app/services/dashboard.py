"""Dashboard aggregation (Phase 4) — one call powering all widgets."""
# area: core
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Event, Item, MemoryShard, Prd, Request
from app.services import mcp_stats
from app.services.items import STATUSES


def build(db: Session, project_id: str | None = None) -> dict:
    def item_q():
        q = select(Item)
        return q.where(Item.project_id == project_id) if project_id else q

    items = list(db.scalars(item_q()).all())
    by_status = {s: 0 for s in STATUSES}
    effort_total = 0
    for it in items:
        by_status[it.status] = by_status.get(it.status, 0) + 1
        effort_total += it.effort or 0

    # Scope every aggregate to the project (tenant isolation, AL-70).
    def _scoped(model):
        q = select(model)
        return q.where(model.project_id == project_id) if project_id else q

    requests = list(db.scalars(_scoped(Request)).all())
    req_by_type: dict[str, int] = {}
    req_by_status: dict[str, int] = {}
    for r in requests:
        req_by_type[r.type] = req_by_type.get(r.type, 0) + 1
        req_by_status[r.status] = req_by_status.get(r.status, 0) + 1

    recent = sorted(items, key=lambda it: it.updated_at, reverse=True)[:6]
    actors = _last_actors(db, recent)

    return {
        "items_total": len(items),
        "items_by_status": by_status,
        "effort_total": effort_total,
        "done_count": by_status.get("done", 0),
        "in_progress_count": by_status.get("in_progress", 0),
        "blocked_count": by_status.get("blocked", 0),
        "requests_total": len(requests),
        "requests_by_type": req_by_type,
        "requests_by_status": req_by_status,
        "shard_count": db.scalar(select(func.count()).select_from(_scoped(MemoryShard).subquery())) or 0,
        "prd_count": db.scalar(select(func.count()).select_from(_scoped(Prd).subquery())) or 0,
        "mcp_calls": mcp_stats.total(db),
        "recent_items": [
            # Rendered, not stored — this feeds the "recent activity" tiles (PRD-13).
            # `updated_at` lets the row say *when* it moved (GRPH-2145); `date` is a display
            # string from the design and cannot be turned into a relative time.
            {
                "id": it.key,
                "title": it.title,
                "status": it.status,
                "date": it.date,
                "updated_at": it.updated_at.isoformat() if it.updated_at else None,
                # WHO moved it (GRPH-2343): the newest audit event on the item, else the
                # agent that built it. None when neither knows — the row says so rather than
                # inventing somebody.
                "actor": actors.get(it.id) or it.built_by or it.assignee or None,
            }
            for it in recent
        ],
    }


def _last_actors(db: Session, items: list[Item]) -> dict[str, str]:
    """Item id -> who made its newest audited change. Events name an item by id or by key
    (the MCP dispatcher echoes the key), so both are matched. The agent behind a shared
    key wins over the key's label, as Activity does."""
    if not items:
        return {}
    by_ref: dict[str, str] = {}
    for it in items:
        by_ref[it.id] = it.id
        by_ref[it.key] = it.id
    rows = db.scalars(
        select(Event)
        .where(Event.target_type == "item", Event.target_id.in_(list(by_ref)))
        .order_by(Event.ts.desc(), Event.id.desc())
    ).all()
    out: dict[str, str] = {}
    for e in rows:
        item_id = by_ref[e.target_id]
        if item_id in out:
            continue
        meta = e.meta or {}
        who = str(meta.get("agent_id") or "") or e.actor_label or e.actor_id
        if who:
            out[item_id] = who
    return out
