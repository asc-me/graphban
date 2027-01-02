"""Unsync, purge, and the level change a box admin records (GRPH-1738, P89).

``set_level`` is the only way a project's ``sync_level`` changes. Leaving ``sync``
stops capture and clears that project's outbox. ``purge`` (the default) calls
``DELETE /api/sync/project-entities`` and clears ``sync_manifest`` only after the
console confirms with 200. ``unknown`` — no answer, including a timeout — stores
``pending_purge`` and leaves the manifest. It does not report the purge as done.
A later ``retry_pending_purges`` tries those rows again.

Local only is the absence of a ``sync_project`` row, not a third stored level.
The row stays while a purge of it is still unconfirmed, so the marker has
somewhere to live. Unlink itself is ``link_device.clear``: it drops the
credential and the mappings and keeps the manifest.
"""
# area: cloud
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import (Prd, PrdVersion, Project, RemoteSpec, SpecPublish, SyncManifest,
                        SyncOutbox, SyncProject, User)
from app.services import project_sync_client as client
from app.services import project_sync_outbox as outbox
from app.services import project_sync_payload as payload

#: Not stored on the row. Applying it deletes the mapping once any purge has
#: been confirmed, or immediately when the caller declined the purge.
LEVEL_LOCAL = "local"
_LEVELS = (outbox.SYNC_LEVEL_DIGESTS, outbox.SYNC_LEVEL_SYNC, LEVEL_LOCAL)


def _now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _actor(user: User) -> str:
    """Who changed the level. The email is the name the audit shows; the id is
    only the fallback when the account has none."""
    email = (user.email or "").strip()
    return email or user.id


def _require_admin(db: Session, user: User, action: str) -> None:
    # The router's check, not a second copy of it. A service that grew its own
    # admin test would pass this module's tests while the rule the product
    # names was no longer the one being called.
    from app.routers.sync import refuse_unless_box_admin

    refuse_unless_box_admin(db, user, action)


def _audit(mapping: SyncProject, user: User, now: datetime) -> None:
    mapping.enabled_by = _actor(user)
    mapping.enabled_at = now


def _answer(project_id: str, level: str, *, purged: bool, pending: bool,
            reason: str | None = None, deleted: int | None = None) -> dict:
    out = {
        "project_id": project_id,
        "level": level,
        "purged": purged,
        "pending_purge": pending,
    }
    if reason is not None:
        out["reason"] = reason
    if deleted is not None:
        out["deleted"] = deleted
    return out


def _clear_outbox(db: Session, project_id: str) -> None:
    db.execute(delete(SyncOutbox).where(SyncOutbox.project_id == project_id))


def _clear_manifest(db: Session, project_id: str) -> None:
    db.execute(delete(SyncManifest).where(SyncManifest.project_id == project_id))


def _resume(db: Session, project_id: str, now: datetime) -> int:
    """Queue entities whose hash is not the confirmed one.

    An unchanged entity is not queued. The flush then has nothing to send for
    it, which is the relink skipping a full re-backfill. ``None`` from
    ``backfill`` means the project itself is missing — not an empty project —
    and queues nothing rather than reporting it caught up.

    The manifest and the outbox are each read once (GRPH-2660). An entity
    already queued is captured as before (its version climbs). New rows are
    added after those, so ``capture``'s scan of the session's pending rows
    stays empty instead of growing with every entity.
    """
    records = payload.backfill(db, project_id)
    if not records:
        return 0
    confirmed = {
        (kind, entity): digest for kind, entity, digest in db.execute(
            select(SyncManifest.entity_type, SyncManifest.entity_id, SyncManifest.hash)
            .where(SyncManifest.project_id == project_id)).all()
    }
    pending = {
        (row.entity_type, row.entity_id): row for row in db.scalars(
            select(SyncOutbox).where(SyncOutbox.project_id == project_id)).all()
    }
    mapping = db.get(SyncProject, project_id)
    syncing = mapping is not None and mapping.sync_level == outbox.SYNC_LEVEL_SYNC
    queued = 0
    fresh: list[SyncOutbox] = []
    for record in records:
        key = (record["type"], record["id"])
        digest = confirmed.get(key)
        if digest is not None and digest == record["hash"]:
            stale = pending.get(key)
            if stale is not None:
                db.delete(stale)
            continue
        queued += 1
        if key in pending:
            outbox.capture(
                db, project_id=project_id, entity_type=record["type"], entity_id=record["id"],
                change_class=outbox.CHANGE_EDIT, action="resume", now=now,
            )
        elif syncing:
            fresh.append(SyncOutbox(
                project_id=project_id, entity_type=record["type"], entity_id=record["id"],
                version=1, hash=outbox._content_hash(record["type"], record["id"], "resume", None),
                dirty_at=now, first_dirty_at=now, attempts=0, change_class=outbox.CHANGE_EDIT,
            ))
    if fresh:
        db.add_all(fresh)
    return queued


def resume(db: Session, project_id: str, now: datetime | None = None) -> int:
    """``_resume`` for a caller that moved the level with ``resume=False``. Does not commit."""
    return _resume(db, project_id, _now(now))


def _finish_purge(db: Session, mapping: SyncProject, requested: str, *,
                  transport) -> dict:
    """One DELETE. The manifest moves only inside the ``ok`` branch.

    Clearing it before that branch is what
    ``test_a_timeout_keeps_the_manifest_until_the_purge_is_confirmed`` exists
    to catch: a timeout would then look the same as a confirmed purge.
    """
    project_id = mapping.local_project_id
    result = client.purge_entities(
        db, project=mapping.cloud_project_id, transport=transport)
    mapping = db.get(SyncProject, project_id)
    if mapping is None:
        # The row held the marker. Without it a missing answer cannot be retried,
        # so this is not reported as purged.
        return _answer(project_id, requested, purged=False, pending=False,
                       reason="the mapping was removed before the purge was confirmed")
    if result.status == "ok":
        _clear_manifest(db, project_id)
        if requested == LEVEL_LOCAL:
            db.delete(mapping)
            db.commit()
            return _answer(project_id, LEVEL_LOCAL, purged=True, pending=False,
                           deleted=result.deleted)
        mapping.pending_purge = None
        mapping.sync_level = outbox.SYNC_LEVEL_DIGESTS
        db.commit()
        return _answer(project_id, outbox.SYNC_LEVEL_DIGESTS, purged=True, pending=False,
                       deleted=result.deleted)
    if result.status == "unknown":
        mapping.pending_purge = requested
        db.commit()
        return _answer(project_id, requested, purged=False, pending=True, reason=result.reason)
    mapping.pending_purge = None
    db.commit()
    return _answer(project_id, mapping.sync_level, purged=False, pending=False,
                   reason=result.reason)


def set_level(db: Session, project_id: str, level: str, purge: bool = True, *,
              user: User, now: datetime | None = None, transport=None,
              resume: bool = True) -> dict:
    """Move a project between ``sync``, ``digests``, and local only.

    ``purged`` is true only after DELETE returns 200. ``pending_purge`` is true
    when the console gave no answer; the manifest is still there and
    ``retry_pending_purges`` will try again. A box admin is required. The
    change records ``enabled_by`` and ``enabled_at``. ``resume=False`` moves
    the level and queues nothing: the save request (GRPH-2660) runs ``resume``
    off the request, in ``project_sync_backfill.seed_project``.
    """
    if level not in _LEVELS:
        raise ValueError(
            f"invalid sync level: {level!r} — one of {', '.join(_LEVELS)}")
    _require_admin(db, user, "change the sync level for")
    if db.get(Project, project_id) is None:
        raise ValueError(f"unknown project: {project_id!r}")
    moment = _now(now)
    mapping = db.get(SyncProject, project_id)

    if level == outbox.SYNC_LEVEL_SYNC:
        if mapping is None or not mapping.cloud_project_id:
            raise ValueError("a local-only project has no cloud project to sync")
        mapping.sync_level = outbox.SYNC_LEVEL_SYNC
        # Re-opting in cancels a purge that never confirmed. The replica is
        # still there; deleting it later would throw away the sync just turned on.
        mapping.pending_purge = None
        _audit(mapping, user, moment)
        if resume:
            _resume(db, project_id, moment)
        db.commit()
        return _answer(project_id, level, purged=False, pending=False)

    if level == outbox.SYNC_LEVEL_DIGESTS and mapping is None:
        raise ValueError("a local-only project has no mapping to set to digests")

    previous = mapping.sync_level if mapping is not None else LEVEL_LOCAL
    pending = (mapping.pending_purge or "") if mapping is not None else ""
    leaving_sync = previous == outbox.SYNC_LEVEL_SYNC
    should_purge = bool(
        purge and mapping is not None and mapping.cloud_project_id
        and (leaving_sync or pending or (level == LEVEL_LOCAL and previous != LEVEL_LOCAL))
    )

    if mapping is not None and (leaving_sync or level != previous or pending):
        _audit(mapping, user, moment)
        _clear_outbox(db, project_id)
        # Capture reads sync_level. Anything but sync stops it, including the
        # hold while a local-only purge is still unconfirmed.
        if previous == outbox.SYNC_LEVEL_SYNC or level == outbox.SYNC_LEVEL_DIGESTS:
            mapping.sync_level = outbox.SYNC_LEVEL_DIGESTS
        if should_purge:
            mapping.pending_purge = level
        db.commit()
        mapping = db.get(SyncProject, project_id)

    if not should_purge:
        if level == LEVEL_LOCAL and mapping is not None:
            db.delete(mapping)
            db.commit()
            return _answer(project_id, LEVEL_LOCAL, purged=False, pending=False)
        if mapping is not None:
            db.commit()
        stored = LEVEL_LOCAL if db.get(SyncProject, project_id) is None else (
            db.get(SyncProject, project_id).sync_level)
        return _answer(project_id, stored, purged=False, pending=False)

    return _finish_purge(db, mapping, level, transport=transport)


def set_cloud_permission(db: Session, project_id: str, permission: str, *,
                         user: User, now: datetime | None = None) -> dict:
    """Change what the cloud may propose. Box admin, and the same audit columns
    as a level change. A local-only project has no row to record it on."""
    if permission not in outbox.CLOUD_PERMISSIONS:
        raise ValueError(
            f"invalid cloud permission: {permission!r} — one of "
            f"{', '.join(outbox.CLOUD_PERMISSIONS)}")
    _require_admin(db, user, "change the cloud permission for")
    mapping = db.get(SyncProject, project_id)
    if mapping is None:
        raise ValueError("a local-only project has no cloud permission to set")
    moment = _now(now)
    mapping.cloud_permission = permission
    _audit(mapping, user, moment)
    enabled_by, enabled_at = mapping.enabled_by, mapping.enabled_at
    db.commit()
    return {
        "project_id": project_id,
        "cloud_permission": permission,
        "enabled_by": enabled_by,
        "enabled_at": enabled_at,
    }


def retry_pending_purges(db: Session, *, transport=None) -> list[dict]:
    """Try every purge the console has not confirmed.

    A row with no marker is not tried. An empty result is "nothing was owed",
    not "every purge succeeded".
    """
    rows = list(db.scalars(select(SyncProject).where(
        SyncProject.pending_purge.is_not(None),
        SyncProject.pending_purge != "",
    )).all())
    out = []
    for row in rows:
        requested = row.pending_purge
        if requested not in (outbox.SYNC_LEVEL_DIGESTS, LEVEL_LOCAL):
            continue
        out.append(_finish_purge(db, row, requested, transport=transport))
    return out


# ---- the console's choice and the effective level (GRPH-1978, GBC-P23) ---------------------

#: What the box reports on ``POST /api/sync/project-sync``. Only ``full`` lets holders out.
EFFECTIVE_FULL = "full"
EFFECTIVE_SUMMARIES = "summaries"


def effective_sync(mapping: SyncProject | None) -> str:
    """``full`` only when the console chose ``full`` AND the box admin chose ``sync``.

    The console narrows, never widens (owner, 2026-11-27): console ``full`` on a box at
    ``digests`` is ``summaries``. A null console choice is ``summaries``.
    """
    if mapping is None:
        return EFFECTIVE_SUMMARIES
    if mapping.console_sync == EFFECTIVE_FULL and mapping.sync_level == outbox.SYNC_LEVEL_SYNC:
        return EFFECTIVE_FULL
    return EFFECTIVE_SUMMARIES


def holders_on(mapping: SyncProject | None) -> bool:
    """May this project's pushes carry ``assignee`` / ``held_by``?

    Both the effective level and the level the console last stored must be ``full``. The
    second half is what makes "report before the first holder push" structural: a holder
    field cannot go out ahead of the 200 that stored ``full``.
    """
    return (mapping is not None and effective_sync(mapping) == EFFECTIVE_FULL
            and mapping.reported_sync == EFFECTIVE_FULL)


#: GRPH-3440: the groups this release can send. `answer_decision` (GRPH-3447): it applies an
#: `answer` decision from the console.
SENDS_TRIAGE = "triage_facts"
SENDS_SHARING = "detail_sharing"
SENDS_ANSWER = "answer_decision"


def wanted_report(db: Session, mapping: SyncProject) -> tuple[str, list[str] | None, str | None]:
    """(level, sends, detail_sharing) this box would report now. A part whose capability the
    console has not listed is None and is left out of the body, so against a console that lists
    neither the body is what it was before GRPH-3440."""
    from app.services import box_push

    triage_seen, sharing_seen = box_push.group_capabilities(db)
    sends = None
    if triage_seen:
        sends = [SENDS_TRIAGE] + ([SENDS_SHARING] if sharing_seen else []) + [SENDS_ANSWER]
    sharing = ("on" if mapping.share_details else "off") if sharing_seen else None
    return effective_sync(mapping), sends, sharing


def _stored_sends(mapping: SyncProject) -> list[str] | None:
    if mapping.reported_sends is None:
        return None
    return [x for x in mapping.reported_sends.split(",") if x]


def triage_facts_on(db: Session, mapping: SyncProject | None) -> bool:
    """May this project's item records carry `triage`, `question`, `model`, `harness` and
    `asked_by`? Open only after the 200 that stored a report naming `triage_facts` (GRPH-3440)."""
    from app.services import box_push

    return (mapping is not None and box_push.group_capabilities(db)[0]
            and SENDS_TRIAGE in (_stored_sends(mapping) or []))


def detail_fields_on(db: Session, mapping: SyncProject | None) -> bool:
    """May item records carry `host`, `recommendations` and `arbiter`? The sharing setting is
    on now, the console listed `detail_sharing`, and it stored `on` (the 200). Turning sharing
    off closes this at once, before any report is answered."""
    from app.services import box_push

    return (details_may_go_out(mapping) and box_push.group_capabilities(db)[1]
            and mapping.reported_detail_sharing == "on")


#: The audit ledger action a change of the sharing setting is recorded under.
SHARE_DETAILS_ACTION = "set_sync_share_details"


def details_may_go_out(mapping: SyncProject | None) -> bool:
    """May host names, recommendations and arbiter status go to the console (GRPH-3438)?

    True only when the project's sharing setting is on AND ``holders_on`` is true, so
    sharing never widens what full sync allows.
    """
    return mapping is not None and bool(mapping.share_details) and holders_on(mapping)


def set_share_details(db: Session, project_id: str, share: bool, *,
                      user: User, now: datetime | None = None) -> dict:
    """Turn detail sharing on or off. Box admin. The sync level is not touched.

    A change writes one audit event (``set_sync_share_details``, who and when) and the
    same audit columns as a level change. Saving the stored value again is not a change:
    it writes neither.
    """
    _require_admin(db, user, "change detail sharing for")
    mapping = db.get(SyncProject, project_id)
    if mapping is None:
        raise ValueError("a local-only project has no detail sharing to set")
    was, share = bool(mapping.share_details), bool(share)
    if share != was:
        mapping.share_details = share
        _audit(mapping, user, _now(now))
    enabled_by, enabled_at = mapping.enabled_by, mapping.enabled_at
    db.commit()
    if share != was:
        from app.services import events  # lazy: events reaches the outbox, which is below this

        events.record_user(
            db, user, action=SHARE_DETAILS_ACTION, target_type="project",
            target_id=project_id, project_id=project_id,
            meta={"share_details": share, "was": was})
    return {"project_id": project_id, "share_details": share, "changed": share != was,
            "enabled_by": enabled_by, "enabled_at": enabled_at}


def held_parent_hash(db: Session, prd_id: str, project_id: str | None = None) -> str | None:
    """The console's protocol-2 version of ``prd_id``: the ``parent_hash`` a push sends.

    ``SpecPublish.held_hash`` is the ``base_hash`` the console assigned on the last push or
    pull (GRPH-2531). It is not ``base_hash`` on that row, which is the box's protocol-1
    hash of the body. Unlink leaves the row where it is (contract section 11), so a box
    that links again pushes a spec the console still holds as an ordinary push on this
    hash, behind-retries included. ``None`` is a spec the box holds no console version of;
    only that push goes out with no parent and can be renumbered.
    """
    if project_id is None:
        row = db.get(SpecPublish, prd_id)
    else:
        row = db.get(SpecPublish, (project_id, prd_id))
    if row is None:
        return None
    return row.held_hash or None


def keep_last_copy(db: Session) -> list[str]:
    """Unlink: every spec last pulled from the console becomes this box's own PRD.

    A linked box holds the console's specs as read-only ``remote_spec`` rows. Unlinking makes
    the box the reference again, so each is kept as a local, editable ``Prd`` carrying the last
    title and body, under the id the console gave it when that id and number are free here;
    otherwise it is numbered locally, never dropped or overwritten. A spec whose project is
    gone is dropped with its row. Returns the ids kept. Calling it twice changes nothing.
    """
    from app.services import keys, spec_pull

    kept: list[str] = []
    for row in db.scalars(select(RemoteSpec).order_by(RemoteSpec.prd_id)).all():
        if not spec_pull.is_prd_copy(row):
            continue  # intent, strategy and boards are not PRDs: left as pulled
        project = db.get(Project, row.project_id)
        if project is not None and db.get(Prd, (project.id, row.prd_id)) is None:
            number = _free_number(db, project.id, row.prd_id)
            if number is not None:
                prd_id = row.prd_id
            else:
                prd_id, number = keys.mint(db, project.id, "prd")
            body = row.body or ""
            db.add(Prd(id=prd_id, number=number, project_id=project.id,
                       title=row.title or prd_id, status="draft", version="v0.1",
                       body=body, linked=[], created_by=None))
            db.flush()
            db.add(PrdVersion(prd_id=prd_id, project_id=project.id, version="v0.1",
                              date="just now", body=body,
                              note="Kept from the console's last copy on unlink."))
            kept.append(prd_id)
        db.delete(row)
        db.flush()
    db.commit()
    return kept


def _free_number(db: Session, project_id: str, prd_id: str) -> int | None:
    """The number inside ``prd_id`` (``TAG-P129`` -> 129) when this project has not used it."""
    tail = prd_id.rsplit("-P", 1)[-1]
    if not tail.isdigit():
        return None
    n = int(tail)
    taken = db.scalar(select(Prd.id).where(Prd.project_id == project_id, Prd.number == n))
    return None if taken else n


def non_home(mapping: SyncProject | None) -> bool:
    """The console said explicitly that this box is not the project's home.

    A missing ``home`` is null and is NOT this: such a box pushes as before and the
    console's ``403 not_home`` still decides.
    """
    return mapping is not None and mapping.console_home is False


def note_console_choice(db: Session, rows: list[dict]) -> None:
    """Store each mapped project's ``sync`` and ``home`` from ``GET /api/sync/projects``.

    ``rows`` are the console's entries, keyed by ``id`` (the cloud project id). A mapping the
    console did not list keeps what it had: absence from one read is not a change of choice.
    A ``sync`` key that is null or anything but ``full`` is stored as ``summaries`` — what it
    counts as. An entry with no ``sync`` key at all is a console that predates the choice:
    stored null, and nothing is reported for it. A ``home`` that is not a bool is null
    (unknown), never false.
    """
    by_cloud = {str(r.get("id")): r for r in rows if isinstance(r, dict) and r.get("id")}
    changed = False
    for mapping in db.scalars(select(SyncProject)).all():
        row = by_cloud.get(mapping.cloud_project_id or "")
        if row is None:
            continue
        if "sync" in row:
            sync = EFFECTIVE_FULL if row["sync"] == EFFECTIVE_FULL else EFFECTIVE_SUMMARIES
        else:
            sync = None
        home = row.get("home")
        home = home if isinstance(home, bool) else None
        if mapping.console_sync != sync or mapping.console_home is not home:
            mapping.console_sync = sync
            mapping.console_home = home
            changed = True
    if changed:
        db.commit()


def record_refusal(db: Session, mapping: SyncProject | None, what: str, *,
                   reason: str | None, field: str | None = None,
                   now: datetime | None = None) -> None:
    """A 403 or 422 on a GBC-P23 push, written where link status reads it.

    ``last_push_result`` / ``last_push_reason`` are what ``GET /api/sync/status`` shows per
    mapping. Swallowing the refusal would leave the panel saying ``ok`` while nothing landed.
    """
    if mapping is None:
        return
    detail = reason or "refused"
    if field:
        detail = f"{detail} ({field})"
    mapping.last_push_at = _now(now)
    mapping.last_push_result = "refused"
    mapping.last_push_reason = f"{what}: {detail}"
    db.commit()


def report(db: Session, mapping: SyncProject, *, transport=None,
           now: datetime | None = None, force: bool = False) -> str | None:
    """Report this mapping's effective level, `sends` and `detail_sharing` when any differs from
    what the console stored (GRPH-3440).

    Returns the level the console now holds for this box (``reported_sync``), or None when
    nothing has been stored yet. A refusal is recorded on link status; no answer leaves
    ``reported_sync`` as it was, so holders stay off until a 200 says ``full``. When the
    stored level moves on a synced project, its entities are requeued: their bodies gain or
    lose the holder fields.
    """
    if not mapping.cloud_project_id:
        return mapping.reported_sync
    if mapping.console_sync is None and mapping.reported_sync is None:
        # The console has not stated a choice (not read yet, or it predates GBC-P23).
        # There is nothing to answer, and an older console does not serve the route.
        return None
    wanted, sends, sharing = wanted_report(db, mapping)
    unchanged = (mapping.reported_sync == wanted
                 and (sends is None or _stored_sends(mapping) == sends)
                 and (sharing is None or mapping.reported_detail_sharing == sharing))
    if unchanged and not force:
        return wanted
    project_id = mapping.local_project_id
    result = client.report_effective_sync(
        db, cloud_project_id=mapping.cloud_project_id, effective_sync=wanted,
        sends=sends, detail_sharing=sharing, transport=transport)
    mapping = db.get(SyncProject, project_id)
    if mapping is None:
        return None
    if result.status == "refused":
        record_refusal(db, mapping, "project-sync", reason=result.reason, field=result.field,
                       now=now)
        return mapping.reported_sync
    if result.status != "ok":
        return mapping.reported_sync
    moved = (mapping.reported_sync != result.version
             or (sends is not None and _stored_sends(mapping) != sends)
             or (sharing is not None and mapping.reported_detail_sharing != sharing))
    mapping.reported_sync = result.version
    if sends is not None:
        mapping.reported_sends = ",".join(sends)
    if sharing is not None:
        mapping.reported_detail_sharing = sharing
    if moved and mapping.sync_level == outbox.SYNC_LEVEL_SYNC:
        _resume(db, project_id, _now(now))
    db.commit()
    return mapping.reported_sync


def report_all(db: Session, *, transport=None, now: datetime | None = None,
               force: bool = False) -> dict[str, str | None]:
    """``report`` for every mapping with a cloud project. Keyed by local project id."""
    rows = list(db.scalars(select(SyncProject).order_by(SyncProject.local_project_id)).all())
    return {row.local_project_id: report(db, row, transport=transport, now=now, force=force)
            for row in rows if row.cloud_project_id}


def refresh(db: Session, *, transport=None, now: datetime | None = None) -> dict | None:
    """Re-read the console's choice and re-report every mapping. The holder-422 path.

    Returns ``report_all``'s answer, or None when the projects read got no ``ok``: the
    stored choice then stands, and so does the level the console last stored.
    """
    from app.services import code_sync

    try:
        read = code_sync.console_projects(db)
    except code_sync.NotLinked:
        return None
    if read.get("status") != "ok":
        return None
    # Forced: the 422 is the console saying its stored level is not the one this box
    # believes it reported, so "already reported" is exactly the fact in doubt.
    return report_all(db, transport=transport, now=now, force=True)
