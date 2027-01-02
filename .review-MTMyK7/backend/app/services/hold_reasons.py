"""Planner hold reasons (GRPH-2935, PRD GRPH-P144 "Planner hold reasons").

gbfleet knows why it held a ready ticket back. With the drain notice it already posts it now
sends the held set: each ticket, the reason kind and one sentence of detail. The server keeps
the latest set per drain — a new notice replaces it whole — and the Live board returns the
sets of its project with the time each was posted.

A notice from an older gbfleet carries no held field. That is stored as "not reported"
(`held` NULL), never as an empty list: an empty list is a drain that said it held nothing.
"""
# area: shared
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import DrainHeldSet

#: Bounds on what one notice may store. A longer set is cut, not refused: the notice is
#: the drain's alert first.
MAX_HELD = 200
MAX_ITEM = 64
MAX_KIND = 64
MAX_DETAIL = 500
#: The kind a row without a usable one is stored under.
UNKNOWN_KIND = "unspecified"
_KIND_RE = re.compile(r"[^a-z0-9_]+")


def _kind(raw: object) -> str:
    kind = _KIND_RE.sub("_", str(raw or "").strip().lower()).strip("_")[:MAX_KIND]
    return kind or UNKNOWN_KIND


def clean(held: list[dict] | None) -> list[dict] | None:
    """The stored form of a notice's held set. None stays None ("not reported")."""
    if held is None:
        return None
    out: list[dict] = []
    seen: set[str] = set()
    for row in held:
        item = str((row or {}).get("item") or "").strip()[:MAX_ITEM]
        if not item or item in seen:
            continue
        seen.add(item)
        out.append({"item": item, "kind": _kind(row.get("kind")),
                    "detail": " ".join(str(row.get("detail") or "").split())[:MAX_DETAIL]})
        if len(out) >= MAX_HELD:
            break
    return out


def drain_key(prd_id: str | None, drain: str = "") -> str:
    """One drain's identity in a project: its name, else the PRD its notice names."""
    return f"drain:{drain}" if drain else f"prd:{prd_id or ''}"


def record(db: Session, project_id: str, *, prd_id: str | None, drain: str = "",
           held: list[dict] | None) -> DrainHeldSet:
    """Replace this drain's held set with the notice's. Does not commit."""
    key = drain_key(prd_id, drain)
    row = db.scalar(select(DrainHeldSet).where(DrainHeldSet.project_id == project_id,
                                               DrainHeldSet.drain_key == key))
    if row is None:
        row = DrainHeldSet(id="dh_" + uuid.uuid4().hex[:12], project_id=project_id,
                           drain_key=key)
        db.add(row)
    row.prd_id = prd_id
    row.drain = drain
    row.held = clean(held)
    row.posted_at = datetime.now(timezone.utc)
    return row


def record_changed(db: Session, project_id: str, *, prd_id: str | None, drain: str = "",
                   held: list[dict] | None) -> bool:
    """`record`, answering whether the stored set differs from the one it replaced."""
    old = db.scalar(select(DrainHeldSet).where(
        DrainHeldSet.project_id == project_id,
        DrainHeldSet.drain_key == drain_key(prd_id, drain)))
    before = (old is not None, list(old.held) if old is not None and old.held is not None
              else None)
    row = record(db, project_id, prd_id=prd_id, drain=drain, held=held)
    return not before[0] or before[1] != row.held


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def for_project(db: Session, project_id: str) -> list[dict]:
    """Every drain's last held set in `project_id`, newest post first.

    The caller has already checked the project is readable. `reported: false` with
    `items: null` is a drain whose last notice carried no held field.
    """
    rows = db.scalars(select(DrainHeldSet).where(DrainHeldSet.project_id == project_id)
                      .order_by(DrainHeldSet.posted_at.desc(), DrainHeldSet.id))
    return [{
        "drain": row.drain or None,
        "prd_id": row.prd_id,
        "reported": row.held is not None,
        "items": list(row.held) if row.held is not None else None,
        "posted_at": _iso(row.posted_at),
    } for row in rows]
