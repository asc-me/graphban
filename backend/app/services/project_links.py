"""One-way links between projects on this deployment (GRPH-P130).

The row records the two projects, who created the link and when. Audit is written
at the MCP and REST boundaries, not here: `record` commits, so the caller commits
this row first and then writes one event on each project's ledger.

Reach is the direct target list. A→B does not include what B links to, and the
reverse direction is a second call. Who may create or remove a link is a later item.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import NotFound, Validation
from app.models import Project, ProjectLink


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def as_dict(link: ProjectLink) -> dict:
    """Every field the MCP output declares, including null creators and empty lists."""
    return {
        "id": link.id,
        "from_project_id": link.from_project_id,
        "to_project_id": link.to_project_id,
        "created_by_agent_id": link.created_by_agent_id,
        "created_by_key_id": link.created_by_key_id,
        "created_by_user_id": link.created_by_user_id,
        "created_at": _iso(link.created_at),
        "rule_spec_ids": list(link.rule_spec_ids or []),
        "contract_spec_ids": list(link.contract_spec_ids or []),
    }


def _existing(db: Session, from_project_id: str, to_project_id: str) -> ProjectLink | None:
    return db.scalar(
        select(ProjectLink).where(
            ProjectLink.from_project_id == from_project_id,
            ProjectLink.to_project_id == to_project_id,
        )
    )


def create(
    db: Session,
    *,
    from_project_id: str,
    to_project_id: str,
    agent_id: str | None = None,
    key_id: str | None = None,
    user_id: str | None = None,
) -> tuple[ProjectLink, bool]:
    """Insert the direction, or return the row that already has it.

    The bool is whether this call inserted. A repeat returns the original creator
    and does not count as a new link, so the caller writes no second audit.
    """
    if not (agent_id or key_id or user_id):
        raise Validation("a link records who created it")
    to_project_id = (to_project_id or "").strip()
    if not to_project_id:
        raise Validation("to_project_id is required")
    if from_project_id == to_project_id:
        raise Validation("a project cannot link to itself")
    if db.get(Project, from_project_id) is None:
        raise NotFound(f"project {from_project_id!r} not found")
    if db.get(Project, to_project_id) is None:
        raise NotFound(f"project {to_project_id!r} not found")
    found = _existing(db, from_project_id, to_project_id)
    if found is not None:
        return found, False
    link = ProjectLink(
        id="pjl_" + uuid.uuid4().hex[:12],
        from_project_id=from_project_id,
        to_project_id=to_project_id,
        created_by_agent_id=agent_id,
        created_by_key_id=key_id,
        created_by_user_id=user_id,
        rule_spec_ids=[],
        contract_spec_ids=[],
    )
    db.add(link)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        again = _existing(db, from_project_id, to_project_id)
        if again is not None:
            return again, False
        raise
    db.refresh(link)
    return link, True


def reaches(db: Session, from_project_id: str) -> list[str]:
    """Project ids this one links to directly, ordered. Not what those link to."""
    return list(db.scalars(
        select(ProjectLink.to_project_id)
        .where(ProjectLink.from_project_id == from_project_id)
        .order_by(ProjectLink.to_project_id)
    ).all())


def list_touching(db: Session, project_id: str) -> list[dict]:
    """Links this project is an end of. `direction` is `out` when it is the source.

    A link that only touches a further project is absent. An empty list means this
    project has no links; the caller has already found the project.
    """
    rows = db.scalars(
        select(ProjectLink)
        .where(or_(
            ProjectLink.from_project_id == project_id,
            ProjectLink.to_project_id == project_id,
        ))
        .order_by(ProjectLink.id)
    ).all()
    out = []
    for row in rows:
        item = as_dict(row)
        item["direction"] = "out" if row.from_project_id == project_id else "in"
        out.append(item)
    return out
