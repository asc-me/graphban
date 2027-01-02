"""Box-side outbox of entities a fully synced project has changed (GRPH-1733, P89).

Capture writes here and nowhere else. There is no network I/O in this module: the flush
that drains `due()` is a later slice. A project at `digests`, and a project with no
`sync_project` row, write nothing.

Repeated changes to one entity update the same row. `version` counts the changes,
`dirty_at` moves, `first_dirty_at` stays. That counter is not the version on the wire:
`wire_version` adds it to the last confirmed version so a new row, which starts again
at 1, does not reuse a version the console already stored. The primary key is what
makes a second row impossible, and that is what holds the outbox inside `CAP_BYTES`
(D11): the table cannot grow by repetition.
"""
# area: cloud
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, or_, select
from sqlalchemy.orm import Session

from app.models import Item, SyncManifest, SyncOutbox, SyncProject

logger = logging.getLogger("graphban.project_sync_outbox")

#: Today's behaviour. Existing mappings, and any new mapping that does not opt in, stay here.
SYNC_LEVEL_DIGESTS = "digests"
#: Full replica. The only level that captures.
SYNC_LEVEL_SYNC = "sync"
SYNC_LEVELS = (SYNC_LEVEL_DIGESTS, SYNC_LEVEL_SYNC)

#: D4. `comments` is the default the migration stamps on rows that predate the column.
CLOUD_PERMISSION_READ_ONLY = "read_only"
CLOUD_PERMISSION_COMMENTS = "comments"
CLOUD_PERMISSION_PROPOSALS = "proposals"
CLOUD_PERMISSIONS = (
    CLOUD_PERMISSION_READ_ONLY, CLOUD_PERMISSION_COMMENTS, CLOUD_PERMISSION_PROPOSALS,
)

#: Flush order. Lower is sooner. `due()` orders by this, then by who has been waiting longest.
CHANGE_STATUS = "status"
CHANGE_NEW = "new"
CHANGE_EDIT = "edit"
CHANGE_HISTORY = "history"
CHANGE_CLASSES = (CHANGE_STATUS, CHANGE_NEW, CHANGE_EDIT, CHANGE_HISTORY)
_RANK = {name: i for i, name in enumerate(CHANGE_CLASSES)}

#: A spec version waiting on `publish_specs` (GRPH-2535). Not a replica entity: `due()`
#: leaves it out, and the specs flag — not `sync_level` — decides whether it is pushed.
SPEC_ENTITY = "spec"

#: D11. One row per entity is what enforces it; `backlog_bytes` is the estimate of the rows
#: actually stored. `backlog_full` compares that estimate to this cap. A read that did not
#: measure the table reports null, not "under the cap".
CAP_BYTES = 100 * 1024 * 1024

#: ``Number.MAX_SAFE_INTEGER``. The console refuses a version outside ``0..`` this as
#: ``invalid`` (``Number.isSafeInteger``). A 63-bit hash is above it almost every time.
MAX_SAFE_VERSION = 2**53 - 1

_STATUS_ACTIONS = frozenset({"claim_next", "release_item", "sign_off"})
_ENTITY_TYPES = {
    "item": "item",
    "prd": "prd",
    "comment": "comment",
    "request_comment": "comment",
}


def _now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _is_history(action: str, meta: dict) -> bool:
    if "evidence" in meta or "history" in meta:
        return True
    lowered = action.lower()
    return "evidence" in lowered or "history" in lowered


def classify(target_type: str, target_id: str, action: str,
             meta: dict | None) -> tuple[str, str, str] | None:
    """The entity a recorded change dirties, and which flush class it is.

    `None` means this event is not a synced change (a refusal, a heartbeat, a credential,
    anything with no entity). A create is `new` even when the payload also carries a status:
    the entity has not been sent yet. A later status change on the same row outranks it.
    """
    action = action or ""
    meta = meta if isinstance(meta, dict) else {}
    if "refus" in action or action == "heartbeat":
        return None
    if action == "request_comment" and meta.get("comment_id"):
        return "comment", str(meta["comment_id"]), CHANGE_NEW
    entity_type = _ENTITY_TYPES.get(target_type or "")
    if entity_type is None or not target_id:
        return None
    entity_id = str(target_id)
    if action.startswith("create"):
        return entity_type, entity_id, CHANGE_NEW
    if (action.startswith("blocker.") or action in _STATUS_ACTIONS
            or "status" in meta or "blocker" in meta):
        return entity_type, entity_id, CHANGE_STATUS
    if _is_history(action, meta):
        return entity_type, entity_id, CHANGE_HISTORY
    return entity_type, entity_id, CHANGE_EDIT


def version_in_range(version: object) -> bool:
    """True when ``version`` is an integer the console will accept."""
    return isinstance(version, int) and not isinstance(version, bool) and 0 <= version <= MAX_SAFE_VERSION


def wire_version(confirmed: int, captures: int) -> int:
    """The version to send for one entity.

    ``confirmed`` is the last version the console accepted, or 0 when there is
    no manifest. A stored value outside ``0..MAX_SAFE_VERSION`` was the old
    hash: the console refused it, so it is not a high-water mark.

    ``captures`` is this outbox row's change counter. The row is deleted on
    confirm, and the next row starts again at 1. Adding the counter to the
    confirmed version is what keeps a restart, a backfill, or a relink from
    reusing or lowering a version the console already has. A hash of the body
    is not ordered, so a later edit can sort before the one already stored.
    """
    base = confirmed if version_in_range(confirmed) else 0
    step = captures if version_in_range(captures) and captures > 0 else 1
    version = base + step
    if version > MAX_SAFE_VERSION:
        # The console will not take a larger one. This is the ceiling, not a wrap.
        return MAX_SAFE_VERSION
    return version


def _keep_class(current: str, incoming: str) -> str:
    """The better of the two pending classes. A worse later change must not hide a better one."""
    if current not in _RANK:
        return incoming if incoming in _RANK else CHANGE_EDIT
    if incoming not in _RANK:
        return current
    return current if _RANK[current] <= _RANK[incoming] else incoming


def _content_hash(entity_type: str, entity_id: str, action: str, meta: dict | None) -> str:
    payload = json.dumps(
        {"entity_type": entity_type, "entity_id": entity_id, "action": action,
         "meta": meta or {}},
        sort_keys=True, default=str, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _pending(db: Session, project_id: str, entity_type: str, entity_id: str) -> SyncOutbox | None:
    """The row already in this transaction, or the one committed earlier.

    `Session.get` does not see an instance added during the current flush and not yet
    expired into the identity map the way a same-flush second change needs, so the pending
    list is checked first.
    """
    for obj in db.new:
        if (isinstance(obj, SyncOutbox) and obj.project_id == project_id
                and obj.entity_type == entity_type and obj.entity_id == entity_id):
            return obj
    return db.get(SyncOutbox, (project_id, entity_type, entity_id))


def capture(db: Session, *, project_id: str, entity_type: str, entity_id: str,
            change_class: str, action: str = "", meta: dict | None = None,
            now: datetime | None = None) -> SyncOutbox | None:
    """Upsert the one outbox row for this entity. Does not commit.

    Returns `None` when the project is not at `sync` — including when it has no
    `sync_project` row at all. A parked row stays parked: a new change still advances the
    version, and unparking is a later slice.
    """
    if not project_id or not entity_type or not entity_id:
        return None
    mapping = db.get(SyncProject, project_id)
    if mapping is None or mapping.sync_level != SYNC_LEVEL_SYNC:
        return None
    if change_class not in _RANK:
        change_class = CHANGE_EDIT
    moment = _now(now)
    digest = _content_hash(entity_type, entity_id, action, meta)
    row = _pending(db, project_id, entity_type, entity_id)
    if row is None:
        row = SyncOutbox(
            project_id=project_id, entity_type=entity_type, entity_id=entity_id,
            version=1, hash=digest, dirty_at=moment, first_dirty_at=moment,
            attempts=0, change_class=change_class,
        )
        db.add(row)
        return row
    row.version = (row.version or 0) + 1
    row.hash = digest
    row.dirty_at = moment
    row.change_class = _keep_class(row.change_class, change_class)
    return row


def note_event(db: Session, *, project_id: str | None, target_type: str = "",
               target_id: str = "", action: str = "", meta: dict | None = None,
               now: datetime | None = None) -> SyncOutbox | None:
    """Capture one recorded change. A failure here does not fail the audit that called it.

    The caller flushes its own event first. The savepoint then rolls back only the outbox
    write, so a broken capture cannot take the audit row with it.
    """
    classified = classify(target_type, target_id, action, meta)
    if classified is None or not project_id:
        return None
    entity_type, entity_id, change_class = classified
    try:
        with db.begin_nested():
            return capture(
                db, project_id=project_id, entity_type=entity_type, entity_id=entity_id,
                change_class=change_class, action=action, meta=meta, now=now,
            )
    except Exception:  # noqa: BLE001 — capture must not break the write it observes
        logger.exception("sync outbox capture failed for %s %s", target_type, target_id)
        return None


def queue_spec(db: Session, *, project_id: str, doc_id: str, base_hash: str,
               now: datetime | None = None) -> SyncOutbox | None:
    """Remember one unpushed spec version. Does not commit.

    The row's `hash` is the `base_hash` of the version waiting to be pushed, not a
    content digest. Unlike `capture`, this does not look at `sync_level`: a spec is
    published when the project's specs flag is on, including a project that is not a
    full replica. One row per spec; a later edit replaces the hash.
    """
    if not project_id or not doc_id or not base_hash:
        return None
    moment = _now(now)
    row = _pending(db, project_id, SPEC_ENTITY, doc_id)
    if row is None:
        row = SyncOutbox(
            project_id=project_id, entity_type=SPEC_ENTITY, entity_id=doc_id,
            version=1, hash=base_hash, dirty_at=moment, first_dirty_at=moment,
            attempts=0, change_class=CHANGE_EDIT,
        )
        db.add(row)
        return row
    row.version = (row.version or 0) + 1
    row.hash = base_hash
    row.dirty_at = moment
    row.change_class = CHANGE_EDIT
    return row


def queued_spec(db: Session, project_id: str, doc_id: str) -> SyncOutbox | None:
    """The unpushed spec row, if one is waiting. None means nothing is queued."""
    if not project_id or not doc_id:
        return None
    return _pending(db, project_id, SPEC_ENTITY, doc_id)


def drop_spec(db: Session, *, project_id: str, doc_id: str) -> None:
    """Drop the queued spec version once the console has accepted it. Does not commit."""
    row = queued_spec(db, project_id, doc_id)
    if row is not None:
        db.delete(row)


def due(db: Session, now: datetime, debounce: int = 5, max_delay: int = 60) -> list[SyncOutbox]:
    """Rows ready to flush at `now`, unparked only.

    A `spec` row is not a replica entity. `publish_specs` drains it; handing it to the
    entity flush would raise on an unknown type.

    A row is due when `dirty_at` is at least `debounce` seconds old, or when
    `first_dirty_at` is at least `max_delay` seconds old (a busy entity whose last change
    keeps refreshing `dirty_at` still goes out). Order: status and blocker changes, then
    new entities, then edits, then history and evidence; within a class, the one waiting
    longest first.
    """
    moment = _now(now)
    quiet = moment - timedelta(seconds=debounce)
    waiting = moment - timedelta(seconds=max_delay)
    rank = case(
        (SyncOutbox.change_class == CHANGE_STATUS, 0),
        (SyncOutbox.change_class == CHANGE_NEW, 1),
        (SyncOutbox.change_class == CHANGE_EDIT, 2),
        else_=3,
    )
    rows = db.scalars(
        select(SyncOutbox)
        .where(SyncOutbox.entity_type != SPEC_ENTITY)
        .where(or_(SyncOutbox.parked_reason.is_(None), SyncOutbox.parked_reason == ""))
        .where(or_(SyncOutbox.dirty_at <= quiet, SyncOutbox.first_dirty_at <= waiting))
        .order_by(rank, SyncOutbox.first_dirty_at, SyncOutbox.entity_type, SyncOutbox.entity_id)
    ).all()
    return list(rows)


def _row_bytes(row: SyncOutbox) -> int:
    """A stored-row estimate: the text this row actually holds, plus the fixed columns."""
    parts = (
        row.project_id, row.entity_type, row.entity_id, row.hash or "",
        row.parked_reason or "", row.parked_contract or "", row.change_class or "",
    )
    return 64 + sum(len(part.encode()) for part in parts)


def backlog_bytes(db: Session) -> int:
    """Bytes the stored rows estimate to. Zero means the table was counted and is empty."""
    return sum(_row_bytes(row) for row in db.scalars(select(SyncOutbox)).all())


def backlog_full(measured: int | None) -> bool | None:
    """Whether a measured outbox is at or over `CAP_BYTES`.

    ``None`` means this read did not measure the table. That is not under the cap:
    a caller that did not look must not report false.
    """
    if measured is None:
        return None
    return measured >= CAP_BYTES


def project_queue(db: Session, project_id: str) -> dict:
    """Queued count, parked count and reasons, and backlog bytes for one project.

    An empty ``project_id`` matches nothing and returns zeros — the table was not
    scanned. Zeros on a real id mean that project was read and has no rows.
    """
    if not project_id:
        return {"queued": 0, "parked": 0, "reasons": [], "backlog_bytes": 0}
    rows = list(db.scalars(
        select(SyncOutbox).where(SyncOutbox.project_id == project_id)
    ).all())
    queued = parked = 0
    reasons: list[str] = []
    total = 0
    for row in rows:
        total += _row_bytes(row)
        reason = (row.parked_reason or "").strip()
        if reason:
            parked += 1
            if reason not in reasons:
                reasons.append(reason)
        else:
            queued += 1
    reasons.sort()
    return {"queued": queued, "parked": parked, "reasons": reasons, "backlog_bytes": total}


#: GRPH-3444. A row the triage pass queued carries this ahead of the body hash it saw, so the
#: next pass can tell it from a real change: queuing a record is not a change to the item and
#: must not start another pass. A real capture overwrites `hash`, which removes the mark.
TRIAGE_MARK = "triage:"


def note_link_change(db: Session, *, project_id: str | None, ends: list[str],
                     now: datetime | None = None) -> None:
    """A ticket link was added or removed between `ends` (item ids). Does not commit.

    Both ends are captured as edits: they are the seeds the flush-time pass
    (`requeue_triage`) walks from, and a removed link can no longer be found from the
    graph. Cheap: one read for the ends, no triage work in the request."""
    if not ends:
        return
    try:
        with db.begin_nested():
            for item in db.scalars(select(Item).where(Item.id.in_(set(ends)))).all():
                capture(db, project_id=item.project_id, entity_type="item",
                        entity_id=item.key, change_class=CHANGE_EDIT, action="link",
                        meta={"ends": sorted(ends)}, now=now)
    except Exception:  # noqa: BLE001 — capture must not break the write it observes
        logger.exception("sync outbox link capture failed")


def requeue_triage(db: Session, now: datetime) -> int:
    """Queue each ticket whose `triage` moved because another ticket changed (GRPH-3444).

    Runs in the flush, not in the request that made the change. For every project with a due
    item row that is a real change (not one this pass queued), the connected tickets are found
    with one read per level of the chain (`triage.linked_component`), their records are built
    once, and each whose body hash differs from the one the console confirmed is queued with
    a newer version. A ticket already waiting is left, since it goes out with its new body.
    A ticket with no confirmed copy is `backfill`'s. Returns the number queued."""
    from app.services import keys as keys_svc
    from app.services import project_sync_payload as payload
    from app.services import triage as triage_svc

    seeds: dict[str, list[str]] = {}
    for row in due(db, now):
        if row.entity_type == "item" and not (row.hash or "").startswith(TRIAGE_MARK):
            seeds.setdefault(row.project_id, []).append(row.entity_id)
    queued = 0
    for project_id, keys in seeds.items():
        if not payload.triage_facts_sent(db, project_id):
            continue
        ids = {i for i in (keys_svc.resolve_item(db, k) for k in keys) if i}
        component = triage_svc.linked_component(db, ids)
        others = {it.key for it in db.scalars(select(Item).where(
            Item.project_id == project_id, Item.id.in_(component - ids))).all()}
        if not others:
            continue
        pending = set(db.scalars(select(SyncOutbox.entity_id).where(
            SyncOutbox.project_id == project_id, SyncOutbox.entity_type == "item",
            SyncOutbox.entity_id.in_(others))).all())
        wanted = sorted(others - pending - set(keys))
        if not wanted:
            continue
        manifests = {m.entity_id: m for m in db.scalars(select(SyncManifest).where(
            SyncManifest.project_id == project_id, SyncManifest.entity_type == "item",
            SyncManifest.entity_id.in_(wanted))).all()}
        wanted = [k for k in wanted if k in manifests]
        if not wanted:
            continue
        records = payload.entities(db, project_id, [("item", k) for k in wanted])
        mapping = db.get(SyncProject, project_id)
        if mapping is None or mapping.sync_level != SYNC_LEVEL_SYNC:
            continue
        moment = _now(now)
        for key in wanted:
            record = records.get(("item", key))
            if record is None or manifests[key].hash == record["hash"]:
                continue
            # These keys were absent from the outbox a moment ago (`wanted` dropped
            # every pending row). Inserting here avoids `capture`'s per-ticket
            # SyncProject and SyncOutbox reads, which would grow with the chain.
            db.add(SyncOutbox(
                project_id=project_id, entity_type="item", entity_id=key,
                version=1, hash=TRIAGE_MARK + record["hash"],
                dirty_at=moment, first_dirty_at=moment,
                attempts=0, change_class=CHANGE_EDIT,
            ))
            queued += 1
    if queued:
        db.commit()
    return queued
