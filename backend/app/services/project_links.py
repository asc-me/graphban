"""One-way links between projects on this deployment (GRPH-P130).

The row records the two projects, who created the link and when. Audit is written
at the MCP and REST boundaries, not here: `record` commits, so the caller commits
this row first and then writes one event on each project's ledger. Who may call
those boundaries is decided there too — this module stays principal-free.

Removal sets `removed_at`. That row is still the link: reach ignores it, and a
list returns it with `filing` saying it is gone. No row is a different fact
(`filing_block` says there is no link). A live link's `filing` is `open`.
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


def _gone(from_project_id: str, to_project_id: str) -> str:
    return f"the link from {from_project_id} to {to_project_id} is gone"


def _absent(from_project_id: str, to_project_id: str) -> str:
    return f"no link from {from_project_id} to {to_project_id}"


def filing_state(link: ProjectLink) -> str:
    """`open` while the link can be filed through, or the gone sentence.

    Never empty. A missing row is not this function's answer — there is no link
    to ask, and `filing_block` is what says so.
    """
    if link.removed_at is not None:
        return _gone(link.from_project_id, link.to_project_id)
    return "open"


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
        "removed_at": _iso(link.removed_at),
        "removed_by_agent_id": link.removed_by_agent_id,
        "removed_by_key_id": link.removed_by_key_id,
        "removed_by_user_id": link.removed_by_user_id,
        "rule_spec_ids": list(link.rule_spec_ids or []),
        "contract_spec_ids": list(link.contract_spec_ids or []),
        "filing": filing_state(link),
    }


def find(db: Session, from_project_id: str, to_project_id: str) -> ProjectLink | None:
    """The row for this direction, removed or not. None means there is no row."""
    return _existing(db, from_project_id, (to_project_id or "").strip())


def _existing(db: Session, from_project_id: str, to_project_id: str) -> ProjectLink | None:
    return db.scalar(
        select(ProjectLink).where(
            ProjectLink.from_project_id == from_project_id,
            ProjectLink.to_project_id == to_project_id,
        )
    )


def assert_ends(db: Session, from_project_id: str, to_project_id: str) -> str:
    """The target id, after the checks that are not about who is calling.

    A self-link and a missing project are refused before a membership check, so
    a caller who cannot write the target still hears `itself` or `not_found`
    rather than a membership they were never going to be asked about.
    """
    to_project_id = (to_project_id or "").strip()
    if not to_project_id:
        raise Validation("to_project_id is required")
    if from_project_id == to_project_id:
        raise Validation("a project cannot link to itself")
    if db.get(Project, from_project_id) is None:
        raise NotFound(f"project {from_project_id!r} not found")
    if db.get(Project, to_project_id) is None:
        raise NotFound(f"project {to_project_id!r} not found")
    return to_project_id


def _revive(db: Session, link: ProjectLink, *, agent_id, key_id, user_id) -> ProjectLink:
    """A removed direction can be opened again. The new creator is who opened it."""
    link.removed_at = None
    link.removed_by_agent_id = None
    link.removed_by_key_id = None
    link.removed_by_user_id = None
    link.created_by_agent_id = agent_id
    link.created_by_key_id = key_id
    link.created_by_user_id = user_id
    link.created_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(link)
    return link


def create(
    db: Session,
    *,
    from_project_id: str,
    to_project_id: str,
    agent_id: str | None = None,
    key_id: str | None = None,
    user_id: str | None = None,
) -> tuple[ProjectLink, bool]:
    """Insert the direction, or return the live row that already has it.

    The bool is whether this call inserted or reopened a removed row. A repeat
    of a live link returns the original creator and does not count as a new
    link, so the caller writes no second audit. Reopening a removed row does:
    the link was gone, and this call is what makes it live again.
    """
    if not (agent_id or key_id or user_id):
        raise Validation("a link records who created it")
    to_project_id = assert_ends(db, from_project_id, to_project_id)
    found = _existing(db, from_project_id, to_project_id)
    if found is not None and found.removed_at is None:
        return found, False
    if found is not None:
        return _revive(db, found, agent_id=agent_id, key_id=key_id, user_id=user_id), True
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
        if again is None:
            raise
        if again.removed_at is None:
            return again, False
        return _revive(db, again, agent_id=agent_id, key_id=key_id, user_id=user_id), True
    db.refresh(link)
    return link, True


def _require_remover(*, agent_id, key_id, user_id) -> None:
    if not (agent_id or key_id or user_id):
        raise Validation("a link records who removed it")


def _mark_removed(link: ProjectLink, *, agent_id, key_id, user_id) -> bool:
    """True when this call set `removed_at`. A repeat changes nothing."""
    if link.removed_at is not None:
        return False
    link.removed_at = datetime.now(timezone.utc)
    link.removed_by_agent_id = agent_id
    link.removed_by_key_id = key_id
    link.removed_by_user_id = user_id
    return True


def remove(
    db: Session,
    *,
    from_project_id: str,
    to_project_id: str,
    agent_id: str | None = None,
    key_id: str | None = None,
    user_id: str | None = None,
) -> tuple[ProjectLink, bool]:
    """Mark this direction removed. The bool is whether this call did it.

    No row raises `not_found` naming the direction. That is not the gone
    sentence: gone means the row is still there with `removed_at` set. A second
    call returns that row and writes nothing further.
    """
    _require_remover(agent_id=agent_id, key_id=key_id, user_id=user_id)
    to_project_id = (to_project_id or "").strip()
    if not to_project_id:
        raise Validation("to_project_id is required")
    if from_project_id == to_project_id:
        raise Validation("a project cannot link to itself")
    found = _existing(db, from_project_id, to_project_id)
    if found is None:
        raise NotFound(_absent(from_project_id, to_project_id))
    changed = _mark_removed(found, agent_id=agent_id, key_id=key_id, user_id=user_id)
    if changed:
        db.commit()
        db.refresh(found)
    return found, changed


def filing_block(db: Session, from_project_id: str, to_project_id: str) -> str | None:
    """Why a new filing through this direction is refused, or None when it is live.

    Two absences stay distinct. No row is `no link from A to B`. A row with
    `removed_at` set is `the link from A to B is gone`. A live link returns
    None — filing is open, which an empty string would not say.
    """
    row = _existing(db, from_project_id, to_project_id)
    if row is None:
        return _absent(from_project_id, to_project_id)
    if row.removed_at is not None:
        return _gone(from_project_id, to_project_id)
    return None


def reaches(db: Session, from_project_id: str) -> list[str]:
    """Project ids this one links to directly, ordered. Not what those link to.

    A removed direction is absent here. That is "not linked", not "the link is
    gone" — the row is still listed, and its `filing` says which.
    """
    return list(db.scalars(
        select(ProjectLink.to_project_id)
        .where(
            ProjectLink.from_project_id == from_project_id,
            ProjectLink.removed_at.is_(None),
        )
        .order_by(ProjectLink.to_project_id)
    ).all())


def list_touching(db: Session, project_id: str) -> list[dict]:
    """Links this project is an end of, including ones that were removed.

    `direction` is `out` when it is the source. `filing` is `open` or the gone
    sentence — never omitted, so a removed link cannot be read as a live one
    and an empty list cannot be read as "we removed one". An empty list means
    this project has no link rows; the caller has already found the project.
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
