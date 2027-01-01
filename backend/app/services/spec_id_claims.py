"""The parts of console-issued PRD ids that talk to the console (GRPH-2537).

Split from ``spec_ids`` so that module, which is shared, uses no module in another area.
This one lives in the ``cloud`` area: it asks the console for an id, renames a
provisional id to the console's, and refuses a rewrite on an unlinked box.
"""
# area: cloud
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import Prd
from app.services import code_sync, spec_ids
from app.services import project_sync_client as client


def linked(db: Session) -> bool:
    return code_sync.link_status(db).get("linked") is True


def rewrite_prd_id(db: Session, project_id: str, old: str, new: str) -> list[dict]:
    """``spec_ids.rewrite_stored_id``, refused on an unlinked box."""
    if old != new and not linked(db):
        raise spec_ids.SpecIdError("an unlinked box does not rewrite a PRD id")
    return spec_ids.rewrite_stored_id(db, project_id, old, new)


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

    from app.services.spec_publish import cloud_project_of

    if not linked(db):
        stored, number = keys.mint(db, project_id, "prd")
        return stored, number, False
    cloud = cloud_project_of(db, project_id) or ""
    result = client.allocate_spec_id(db, project=cloud, kind="prd",
                                     floor=spec_ids.floor(db, project_id))
    if result.reason == "not_linked":
        stored, number = keys.mint(db, project_id, "prd")
        return stored, number, False
    if result.status == "ok" and result.doc_id and spec_ids.usable(db, project_id, result.doc_id):
        return result.doc_id, spec_ids.number_for(db, project_id, result.doc_id), False
    stored, number = keys.mint(db, project_id, "prd")
    return stored, number, True


def claim_provisional(db: Session, prd: Prd) -> Prd | None:
    """Rename a provisional PRD to the console's id. None when the allocator still cannot,
    or its answer is not usable (already held, or at or below the floor — GRPH-2673).

    Does not push. A provisional id is never left for a clash to renumber.
    """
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
                                     floor=spec_ids.floor(db, project_id, exclude_id=old))
    if result.status != "ok" or not result.doc_id:
        return None
    if result.doc_id == old:
        prd.spec_id_provisional = False
        db.commit()
        return prd
    if not spec_ids.usable(db, project_id, result.doc_id, exclude_id=old):
        return None
    citations = rewrite_prd_id(db, project_id, old, result.doc_id)
    db.commit()
    spec_ids.note_renumber(db, project_id, old, result.doc_id, citations)
    return db.get(Prd, (project_id, result.doc_id))
