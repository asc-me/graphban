"""Console-issued PRD ids, and the rewrite a linked box does when one changes (GRPH-2537).

An unlinked box mints a stored id and never rewrites it (PRD-13). A linked box asks the
console for the id (``POST /api/sync/specs/ids``) and, when that call cannot be made,
mints a provisional id that is renamed to the console's id before the spec is pushed.
A link-time clash — the console already holds that id and answers ``renumbered`` — rewrites
the stored id everywhere this project points at it. The renumber row and the ledger event
keep the old id: that is the map. Reservation blocks are not implemented: the contract
does not state their wire shape, so the allocator stays the single-id call.

The console's counter may predate the link and answer from 1 while the box already holds
PRDs up to 136 (GRPH-2673). An answer already held here, or at or below the project's
highest number, is not usable: the box mints provisionally instead of storing a number
old commits, memory and docs already cite for a different PRD. The wire request carries
that highest number as ``floor`` (GBC-630, graphban-control docs/contract.md "Shared
specs"), so a current console answers above it in one request (GRPH-2682). An older
console ignores the field and the refusal above still holds.
"""
from __future__ import annotations

import re

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.db import Base
from app.models import (
    Drain,
    DrainScope,
    Event,
    Item,
    Prd,
    PrdRenumber,
    PrdVersion,
    RemoteSpec,
    SpecPublish,
    SyncOutbox,
    SyncState,
    utcnow,
)

# Child rows follow ``prds.id`` via ON UPDATE CASCADE. Rewriting them first would
# point a foreign key at an id the parent does not hold yet.
_CASCADED = frozenset({
    "grill_turns", "grill_dimensions", "verdicts", "prd_versions", "prd_request_links",
})
# The renumber row is the map. A pulled copy is the console's spec under the id it
# served, which is often the id this box just gave up.
_SKIP = _CASCADED | {"prds", "prd_renumbers", "remote_spec", "events"}
_ID_COLUMNS = ("prd_id", "supersedes_prd_id")


class SpecIdError(ValueError):
    """A rewrite or an allocation the box will not do."""


def linked(db: Session) -> bool:
    from app.services import code_sync

    return code_sync.link_status(db).get("linked") is True


def _number_for(db: Session, project_id: str, doc_id: str) -> int:
    """The per-project ``number`` for a console id: its trailing digits when free, else max+1."""
    from sqlalchemy import func

    match = re.search(r"(\d+)$", doc_id)
    if match:
        number = int(match.group(1))
        taken = db.scalar(
            select(Prd.id).where(Prd.project_id == project_id, Prd.number == number))
        if taken is None:
            return number
    return (db.scalar(select(func.max(Prd.number)).where(Prd.project_id == project_id)) or 0) + 1


def _floor(db: Session, project_id: str, exclude_id: str | None = None) -> int:
    """The highest PRD ``number`` this project holds. ``exclude_id`` leaves out the row
    being renamed: its own provisional number is not one another PRD cites."""
    from sqlalchemy import func

    stmt = select(func.max(Prd.number)).where(Prd.project_id == project_id)
    if exclude_id is not None:
        stmt = stmt.where(Prd.id != exclude_id)
    return db.scalar(stmt) or 0


def _usable(db: Session, project_id: str, doc_id: str, exclude_id: str | None = None) -> bool:
    """Whether a console-allocated id can be stored here (GRPH-2673).

    Not when the box already holds it, and not when its number is at or below the
    project's floor: an unseeded console counter answers low numbers that old commits,
    memory and docs already cite for a different PRD.
    """
    if db.get(Prd, (project_id, doc_id)) is not None:
        return False
    match = re.search(r"(\d+)$", doc_id)
    return match is None or int(match.group(1)) > _floor(db, project_id, exclude_id)


def allocate_for_create(db: Session, project_id: str) -> tuple[str, int, bool]:
    """``(stored id, number, provisional)`` for a new PRD.

    Unlinked, or a link the allocator cannot see (``not_linked``), mints locally and is
    not provisional: callers that only pretend the box is linked keep today's ids.
    A linked box whose allocator answers an id it can store takes that id. Any other
    outcome while linked — the console unreachable, or an answer already held or at or
    below the project's floor (an unseeded console counter, GRPH-2673) — mints a
    provisional id.
    """
    from app.services import keys
    from app.services import project_sync_client as client
    from app.services.spec_publish import cloud_project_of

    if not linked(db):
        stored, number = keys.mint(db, project_id, "prd")
        return stored, number, False
    cloud = cloud_project_of(db, project_id) or ""
    result = client.allocate_spec_id(db, project=cloud, kind="prd",
                                     floor=_floor(db, project_id))
    if result.reason == "not_linked":
        stored, number = keys.mint(db, project_id, "prd")
        return stored, number, False
    if result.status == "ok" and result.doc_id and _usable(db, project_id, result.doc_id):
        return result.doc_id, _number_for(db, project_id, result.doc_id), False
    stored, number = keys.mint(db, project_id, "prd")
    return stored, number, True


def claim_provisional(db: Session, prd: Prd) -> Prd | None:
    """Rename a provisional PRD to the console's id. None when the allocator still cannot,
    or its answer is not usable (already held, or at or below the floor — GRPH-2673).

    Does not push. A provisional id is never left for a clash to renumber.
    """
    from app.services import project_sync_client as client
    from app.services.spec_publish import cloud_project_of

    if not prd.spec_id_provisional:
        return prd
    if not linked(db):
        return None
    project_id = prd.project_id
    old = prd.id
    cloud = cloud_project_of(db, project_id) or ""
    # The floor leaves out this PRD's own provisional number: the console catching up
    # to it is a rename to the same number, not a reuse of another PRD's (GRPH-2673).
    result = client.allocate_spec_id(db, project=cloud, kind="prd",
                                     floor=_floor(db, project_id, exclude_id=old))
    if result.status != "ok" or not result.doc_id:
        return None
    if result.doc_id == old:
        prd.spec_id_provisional = False
        db.commit()
        return prd
    if not _usable(db, project_id, result.doc_id, exclude_id=old):
        return None
    citations = rewrite_prd_id(db, project_id, old, result.doc_id)
    db.commit()
    note_renumber(db, project_id, old, result.doc_id, citations)
    return db.get(Prd, (project_id, result.doc_id))


def _pattern(old: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w-]){re.escape(old)}(?![\w-])")


def _rewrite_text(db: Session, project_id: str, old: str, new: str) -> list[dict]:
    """Whole-token citations of ``old`` in this project's own text become ``new``."""
    pattern = _pattern(old)
    found: list[dict] = []

    def apply(table, column, where, owner: str, field: str) -> None:
        rows = db.execute(select(table.c.id, column).where(where)).all()
        for rid, text in rows:
            if not isinstance(text, str) or not pattern.search(text):
                continue
            changed = update(table).where(table.c.id == rid)
            if table.name == "prds":
                changed = changed.where(table.c.project_id == project_id)
            db.execute(changed.values({column.key: pattern.sub(new, text)}))
            found.append({"where": field, "id": rid, "owner": owner})

    apply(Prd.__table__, Prd.__table__.c.title,
          Prd.project_id == project_id, "prd", "prds.title")
    apply(Prd.__table__, Prd.__table__.c.body,
          Prd.project_id == project_id, "prd", "prds.body")
    apply(PrdVersion.__table__, PrdVersion.__table__.c.body,
          PrdVersion.project_id == project_id, "version", "prd_versions.body")
    apply(PrdVersion.__table__, PrdVersion.__table__.c.note,
          PrdVersion.project_id == project_id, "version", "prd_versions.note")
    apply(Item.__table__, Item.__table__.c.title,
          Item.project_id == project_id, "item", "items.title")
    apply(Item.__table__, Item.__table__.c.description,
          Item.project_id == project_id, "item", "items.description")
    return found


def _globally_unique(db: Session, old: str) -> bool:
    rows = db.execute(select(Prd.project_id).where(Prd.id == old).limit(2)).all()
    return len(rows) == 1


def _move_sync_state(db: Session, old: str, new: str, unique: bool) -> None:
    """``sync_state`` is keyed by the PRD id alone. A shared id is not stolen; a taken
    new id drops the old row rather than overwriting the other project's snapshot."""
    if not unique:
        row = db.get(SyncState, old)
        if row is not None:
            db.delete(row)
            db.flush()
        return
    if db.get(SyncState, new) is not None:
        row = db.get(SyncState, old)
        if row is not None:
            db.delete(row)
            db.flush()
        return
    row = db.get(SyncState, old)
    if row is None:
        return
    file_name, last_hash, updated_at = row.file_name, row.last_hash, row.updated_at
    db.delete(row)
    db.flush()
    db.add(SyncState(prd_id=new, file_name=file_name, last_hash=last_hash, updated_at=updated_at))


def _rewrite_columns(db: Session, project_id: str, old: str, new: str, unique: bool) -> None:
    for table in Base.metadata.sorted_tables:
        if table.name in _SKIP or table.name == "sync_state":
            continue
        if table.name == "prd_links":
            db.execute(update(table).where(
                table.c.project_a_id == project_id, table.c.prd_a_id == old,
            ).values(prd_a_id=new))
            db.execute(update(table).where(
                table.c.project_b_id == project_id, table.c.prd_b_id == old,
            ).values(prd_b_id=new))
            continue
        if table.name == "drain_scopes":
            # ``prd_id`` is unique on the box and the row has no project. The drain does,
            # so only this project's scope moves. Another project's ``PRD-1`` keeps its
            # own scope. When the new id is already a scope, the old row is removed: it
            # cannot keep naming an id this PRD no longer holds.
            ours = list(db.scalars(
                select(DrainScope.id).join(Drain, Drain.id == DrainScope.drain_id).where(
                    Drain.project_id == project_id, DrainScope.prd_id == old)))
            if not ours:
                continue
            taken = db.scalar(select(DrainScope.id).where(DrainScope.prd_id == new))
            if taken is not None:
                db.execute(delete(DrainScope).where(DrainScope.id.in_(ours)))
            else:
                db.execute(update(DrainScope).where(DrainScope.id.in_(ours)).values(prd_id=new))
            continue
        cols = [c for c in table.c if c.name in _ID_COLUMNS]
        if not cols:
            continue
        has_project = "project_id" in table.c
        if not has_project and not unique:
            continue
        for col in cols:
            stmt = update(table).where(col == old)
            if has_project:
                stmt = stmt.where(table.c.project_id == project_id)
            db.execute(stmt.values({col.name: new}))
    db.execute(update(SyncOutbox).where(
        SyncOutbox.project_id == project_id,
        SyncOutbox.entity_type == "spec",
        SyncOutbox.entity_id == old,
    ).values(entity_id=new))
    db.execute(update(Prd.__table__).where(
        Prd.project_id == project_id, Prd.supersedes_prd_id == old,
    ).values(supersedes_prd_id=new))
    db.execute(update(SpecPublish.__table__).where(
        SpecPublish.project_id == project_id, SpecPublish.prd_id == old,
    ).values(prd_id=new))


def rewrite_prd_id(db: Session, project_id: str, old: str, new: str) -> list[dict]:
    """Move this project's stored PRD id from ``old`` to ``new``. Does not commit.

    Refuses on an unlinked box, and when ``new`` is already a PRD in the project.
    Returns the citations it rewrote. The renumber row is inserted here; the ledger
    event is ``note_renumber``, after the caller commits, because recording commits.
    """
    if old == new:
        return []
    if not linked(db):
        raise SpecIdError("an unlinked box does not rewrite a PRD id")
    if db.get(Prd, (project_id, old)) is None:
        raise SpecIdError(f"{old} is not a PRD in this project")
    if db.get(Prd, (project_id, new)) is not None:
        raise SpecIdError(f"{new} is already a PRD in this project")
    unique = _globally_unique(db, old)
    # Drop identity-map copies before the core updates. A flush of the loaded PRD would
    # write the old id back over the rewrite.
    db.expire_all()
    citations = _rewrite_text(db, project_id, old, new)
    _move_sync_state(db, old, new, unique)
    _rewrite_columns(db, project_id, old, new, unique)
    db.execute(update(Prd.__table__).where(
        Prd.project_id == project_id, Prd.id == old,
    ).values(id=new, spec_id_provisional=False))
    db.add(PrdRenumber(
        project_id=project_id, old_id=old, new_id=new, citations=citations,
        console_spec="pending",
    ))
    db.flush()
    db.expire_all()
    return citations


def note_renumber(db: Session, project_id: str, old: str, new: str, citations: list[dict]) -> None:
    """The ledger event. Its meta keeps ``old`` → ``new``; the row text no longer does."""
    from app.services import events

    events.record(
        db, actor_type="system", actor_id="spec-sync", actor_label="spec sync",
        surface="sync", action="prd_renumbered", target_type="prd", target_id=new,
        project_id=project_id,
        meta={"old_id": old, "new_id": new, "citations": citations},
    )


def settle_notices(db: Session, project_id: str) -> None:
    """After a pull: the console either still holds a spec under the old id, or it does not."""
    rows = list(db.scalars(select(PrdRenumber).where(
        PrdRenumber.project_id == project_id,
        PrdRenumber.console_spec == "pending",
        PrdRenumber.dismissed_at.is_(None),
    )))
    if not rows:
        return
    for row in rows:
        remote = db.get(RemoteSpec, (project_id, row.old_id))
        held = remote is not None and remote.not_on_console_at is None
        row.console_spec = "held" if held else "absent"
    db.commit()


def _citation_label(citation: dict) -> str:
    """One changed citation, ``where (id)``. The notice on the page uses the same shape."""
    where = citation.get("where") or "unknown"
    ident = citation.get("id")
    if ident is None or ident == "":
        return str(where)
    return f"{where} ({ident})"


def _changed_citations(citations) -> str:
    """Name every citation the rewrite changed. An empty list was looked at and changed none."""
    labels = [
        _citation_label(item)
        for item in (citations or [])
        if isinstance(item, dict)
    ]
    if not labels:
        return "No citation was changed."
    return "Changed citations: " + ", ".join(labels) + "."


def _message(row: PrdRenumber) -> str:
    renamed = f"Renamed {row.old_id} to {row.new_id}."
    changed = _changed_citations(row.citations)
    if row.console_spec == "held":
        settlement = f"The console still holds a spec under {row.old_id}."
    elif row.console_spec == "absent":
        settlement = (f"The console holds no spec under {row.old_id}; "
                      f"local citations of {row.old_id} point at nothing.")
    else:
        settlement = f"The next sync checks whether the console still holds {row.old_id}."
    return f"{renamed} {changed} {settlement}"


def notice_dict(row: PrdRenumber) -> dict:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "prd_id": row.new_id,
        "old_id": row.old_id,
        "new_id": row.new_id,
        "console_spec": row.console_spec,
        "citations": list(row.citations or []),
        "message": _message(row),
    }


def _ids_this_prd_has_held(db: Session, project_id: str, prd_id: str) -> set[str]:
    """The stored ids in the rename chain that ends at ``prd_id``.

    A second renumber inserts a row; it does not update the first. That first notice's
    ``new_id`` is no longer the id the PRD holds, and there is no page left at the
    intermediate id, so the page of the PRD it became still has to list it.
    """
    rows = db.scalars(select(PrdRenumber).where(PrdRenumber.project_id == project_id)).all()
    by_new: dict[str, list[PrdRenumber]] = {}
    for row in rows:
        by_new.setdefault(row.new_id, []).append(row)
    held = {prd_id}
    frontier = [prd_id]
    while frontier:
        current = frontier.pop()
        for row in by_new.get(current, []):
            if row.old_id not in held:
                held.add(row.old_id)
                frontier.append(row.old_id)
    return held


def open_notices(db: Session, project_id: str | None = None, prd_id: str | None = None,
                 project_ids: set[str] | None = None) -> list[dict]:
    """Undismissed renames. ``prd_id`` is the id the PRD holds now."""
    stmt = select(PrdRenumber).where(PrdRenumber.dismissed_at.is_(None))
    if project_id is not None:
        stmt = stmt.where(PrdRenumber.project_id == project_id)
    if prd_id is not None and project_id is not None:
        stmt = stmt.where(PrdRenumber.new_id.in_(_ids_this_prd_has_held(db, project_id, prd_id)))
    elif prd_id is not None:
        stmt = stmt.where(PrdRenumber.new_id == prd_id)
    if project_ids is not None:
        if not project_ids:
            return []
        stmt = stmt.where(PrdRenumber.project_id.in_(project_ids))
    rows = db.scalars(stmt.order_by(PrdRenumber.id)).all()
    return [notice_dict(row) for row in rows]


def dismiss(db: Session, project_id: str, notice_id: int) -> PrdRenumber | None:
    row = db.get(PrdRenumber, notice_id)
    if row is None or row.project_id != project_id or row.dismissed_at is not None:
        return None
    row.dismissed_at = utcnow()
    db.commit()
    return row


def latest_event(db: Session, project_id: str, new_id: str) -> Event | None:
    return db.scalar(select(Event).where(
        Event.project_id == project_id, Event.action == "prd_renumbered", Event.target_id == new_id,
    ).order_by(Event.id.desc()))
