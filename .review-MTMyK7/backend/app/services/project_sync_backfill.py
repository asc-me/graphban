"""Resumable initial backfill (GRPH-1736, P89 S4).

When a project moves to ``sync``, every item, PRD, comment and wait is seeded into
the outbox once. The flusher (GRPH-1735) sends those rows under the same budget.
This module does not push.

A ``200`` that stored the entity is the only confirmation. ``SyncManifest`` is that
record: the flusher writes it, and a later ``start_backfill`` does not reseed an
entity whose manifest hash is still the body's hash. A timeout, a ``429``, a
``5xx``, or a per-entity refusal leaves no matching manifest row, so the entity
stays unconfirmed.
"""
# area: cloud
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Project, SyncManifest, SyncOutbox, SyncProject
from app.services.project_sync_client import register_project
from app.services.project_sync_outbox import CHANGE_NEW, SYNC_LEVEL_SYNC, _content_hash
from app.services.project_sync_payload import backfill as list_entities, entity_hashes

logger = logging.getLogger(__name__)

#: A parked row whose reason is one of these was refused as an entity. Anything
#: else that parks the remainder (``contract``, ``not_home``) refused the call.
_ENTITY_PARKED = frozenset({"too_large", "invalid", "forbidden_type"})


def _now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _confirmed(manifest_hash: str | None, record: dict) -> bool:
    """True only when the console's stored hash is still this body.

    A missing row (``None``) has never been confirmed. An empty hash is not a
    confirmation of an empty body: the payload hash is ``sha256:`` plus a
    digest, and a blank manifest hash does not equal it.
    """
    return bool(manifest_hash) and manifest_hash == record["hash"]


def _manifest_hashes(db: Session, project_id: str) -> dict[tuple[str, str], str]:
    """Every confirmed ``(type, id) -> hash`` for the project, in one query.

    GRPH-2660: one ``db.get`` per entity was minutes of ORM work on a large
    project, inside the save request.
    """
    rows = db.execute(
        select(SyncManifest.entity_type, SyncManifest.entity_id, SyncManifest.hash)
        .where(SyncManifest.project_id == project_id)
    ).all()
    return {(kind, entity): (digest or "") for kind, entity, digest in rows}


def _outbox_reasons(db: Session, project_id: str) -> dict[tuple[str, str], str]:
    """Every queued ``(type, id) -> parked reason`` ("" when not parked), in one query."""
    rows = db.execute(
        select(SyncOutbox.entity_type, SyncOutbox.entity_id, SyncOutbox.parked_reason)
        .where(SyncOutbox.project_id == project_id)
    ).all()
    return {(kind, entity): (reason or "").strip() for kind, entity, reason in rows}


def _state(total: int, confirmed: int, pending: int, reasons: list[str]) -> str:
    if confirmed == total:
        return "done"
    if pending or not reasons:
        # Unconfirmed and not parked: still to send, or not seeded yet.
        # Both are running. Neither is done — nothing has been confirmed.
        return "running"
    if any(reason in _ENTITY_PARKED for reason in reasons):
        return "parked"
    return "refused"


def backfill_status(db: Session, project_id: str) -> dict:
    """``{total, confirmed, parked, state}`` from the manifest and the outbox.

    ``state`` is ``running``, ``done``, ``parked``, or ``refused``. ``done`` is
    ``confirmed == total`` after the project was found. A missing project is
    ``refused`` with ``total`` 0: the same numbers on a project that exists and
    has nothing to send are ``done``, and the state is what keeps the two apart.
    """
    records = entity_hashes(db, project_id)
    if records is None:
        return {"total": 0, "confirmed": 0, "parked": 0, "state": "refused"}
    manifest = _manifest_hashes(db, project_id)
    queued = _outbox_reasons(db, project_id)
    confirmed = parked = pending = 0
    reasons: list[str] = []
    for type_, entity_id, digest in records:
        key = (type_, entity_id)
        if _confirmed(manifest.get(key), {"hash": digest}):
            confirmed += 1
            continue
        reason = queued.get(key, "")
        if reason:
            parked += 1
            reasons.append(reason)
        else:
            pending += 1
    return {
        "total": len(records),
        "confirmed": confirmed,
        "parked": parked,
        "state": _state(len(records), confirmed, pending, reasons),
    }


def _cloud_id(mapping: SyncProject | None) -> str:
    if mapping is None:
        return ""
    return (mapping.cloud_project_id or "").strip()


def _store_cloud(db: Session, project: Project, *, cloud_project_id: str, tag: str,
                 now: datetime) -> None:
    """Remember the replica and move the project to ``sync``. Does not commit."""
    row = db.get(SyncProject, project.id)
    if row is None:
        row = SyncProject(
            local_project_id=project.id,
            cloud_project_id=cloud_project_id,
            cloud_project_tag=tag,
            sync_level=SYNC_LEVEL_SYNC,
            enabled_at=now,
        )
        db.add(row)
    else:
        # An id already stored is the replica. Replacing it would rename the link.
        if not (row.cloud_project_id or "").strip():
            row.cloud_project_id = cloud_project_id
            row.cloud_project_tag = tag
            row.share_details = False  # a new console project needs its own yes (GRPH-3481)
        row.sync_level = SYNC_LEVEL_SYNC
        if row.enabled_at is None:
            row.enabled_at = now
    db.flush()


def _seed(db: Session, project_id: str, records: list[dict], now: datetime) -> tuple[int, int]:
    """Queue entities the manifest does not already confirm. Returns (seeded, skipped).

    Two reads for the whole project, then one insert per new row. The row is the
    one ``capture`` would write for a first change: version 1, class ``new``,
    action ``backfill``. ``capture`` itself scans the session's pending list per
    call, which is quadratic over a 5,000-entity seed. Nothing is queued unless
    the project is at ``sync``.
    """
    mapping = db.get(SyncProject, project_id)
    manifest = _manifest_hashes(db, project_id)
    queued = _outbox_reasons(db, project_id)
    syncing = mapping is not None and mapping.sync_level == SYNC_LEVEL_SYNC
    seeded = skipped = 0
    fresh: list[SyncOutbox] = []
    for record in records:
        key = (record["type"], record["id"])
        # Unchanged and already confirmed: do not reseed. Deleting this consult
        # puts the entity back on the outbox and fails
        # test_a_restart_sends_no_entity_the_manifest_already_confirmed.
        if _confirmed(manifest.get(key), record):
            skipped += 1
            continue
        if key in queued or not syncing:
            # Already queued. Capturing again would bump the outbox version and
            # the flusher would treat the row as a newer edit than the one it read.
            continue
        queued[key] = ""
        fresh.append(SyncOutbox(
            project_id=project_id, entity_type=record["type"], entity_id=record["id"],
            version=1, hash=_content_hash(record["type"], record["id"], "backfill", None),
            dirty_at=now, first_dirty_at=now, attempts=0, change_class=CHANGE_NEW,
        ))
    if fresh:
        db.add_all(fresh)
        seeded = len(fresh)
    return seeded, skipped


def seed_project(project_id: str, *, resume: bool = False,
                 now: datetime | None = None) -> dict | None:
    """Seed one project's outbox in its own session (GRPH-2660).

    The save request stores the mapping and level, commits, and hands this to a
    background task, so no request holds a transaction across the seeding. A
    project that is no longer at ``sync`` when this runs seeds nothing. ``resume``
    first re-queues what changed since the last confirmation, the work
    ``set_level(sync)`` does when it is not told ``resume=False``. Returns
    ``{seeded, skipped}``, or None when the project was not seeded.
    """
    from app.db import SessionLocal
    from app.services import project_sync_lifecycle as lifecycle

    db = SessionLocal()
    try:
        mapping = db.get(SyncProject, project_id)
        if mapping is None or mapping.sync_level != SYNC_LEVEL_SYNC:
            return None
        moment = _now(now)
        if resume:
            lifecycle.resume(db, project_id, moment)
            db.flush()
        records = list_entities(db, project_id)
        if records is None:
            return None
        seeded, skipped = _seed(db, project_id, records, moment)
        db.commit()
        return {"seeded": seeded, "skipped": skipped}
    except Exception:  # noqa: BLE001 — a background seed has no caller to raise to
        db.rollback()
        logger.exception("project sync seed failed for %s", project_id)
        return None
    finally:
        db.close()


def start_backfill(db: Session, project_id: str, create_in_org: bool = False, *,
                   transport=None, now: datetime | None = None, seed: bool = True) -> dict:
    """Seed the outbox for one project. The flusher sends it.

    ``seed=False`` (the save request, GRPH-2660) stores the mapping, commits, and
    returns ``state: running`` without reading a single entity: the caller seeds
    with ``seed_project`` off the request. Its return carries no counts.

    ``create_in_org`` and no stored cloud id: ``POST /api/sync/projects`` with
    the project's tag and name. ``409 tag_taken`` stops, stores no mapping, and
    returns ``owner_label``. Any other answer that is not a created or adopted
    project also stores nothing and seeds nothing.

    The return always carries ``backfill_status`` plus ``owner_label`` (None
    unless the tag is taken), ``reason`` (None on a seed), ``seeded`` and
    ``skipped``.
    """
    moment = _now(now)
    project = db.get(Project, project_id)
    if project is None:
        status = backfill_status(db, project_id)
        return {**status, "owner_label": None, "reason": "absent", "seeded": 0, "skipped": 0}

    mapping = db.get(SyncProject, project_id)
    if create_in_org and not _cloud_id(mapping):
        # Nothing of this request's is held across the console call.
        db.commit()
        result = register_project(
            db, tag=project.tag, name=project.name, transport=transport,
        )
        if result.status == "refused" and result.reason == "tag_taken":
            # Stop. The tag names someone else's project. Writing a mapping, or
            # sending under a renamed tag, would break that identity.
            status = backfill_status(db, project_id)
            return {
                **status, "state": "refused", "owner_label": result.owner_label,
                "reason": "tag_taken", "seeded": 0, "skipped": 0,
            }
        if result.status != "ok" or not result.cloud_project_id:
            status = backfill_status(db, project_id)
            # A definite no stays refused. No answer is not a no: the entities
            # are simply not confirmed, which ``backfill_status`` already says.
            state = "refused" if result.status == "refused" else status["state"]
            return {
                **status, "state": state, "owner_label": None,
                "reason": result.reason, "seeded": 0, "skipped": 0,
            }
        _store_cloud(
            db, project, cloud_project_id=result.cloud_project_id,
            tag=result.tag or project.tag, now=moment,
        )
        # The console said yes: keep the mapping now. A request that dies after
        # this finds it on retry and does not register again.
        db.commit()

    if not seed:
        return {"state": "running", "seeding": True, "owner_label": None, "reason": None,
                "seeded": 0, "skipped": 0}
    records = list_entities(db, project_id) or []
    seeded, skipped = _seed(db, project_id, records, moment)
    db.commit()
    status = backfill_status(db, project_id)
    return {**status, "owner_label": None, "reason": None, "seeded": seeded, "skipped": skipped}
