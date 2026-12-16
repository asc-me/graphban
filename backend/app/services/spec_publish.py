"""The box publishes its specs (PRDs) to the console (GRPH-1676).

The box that holds a PRD is its home and its only author on the box side; the console
holds the published copy. On each sync, for every project whose `publish_to_org` specs
flag is on (`box_push.publish_enabled(..., "specs")`, GRPH-1674):

- a PRD whose current version (`base_hash`, the hash `get_prd` returns) differs from the
  version last published is sent with `POST /api/sync/specs`, one request per PRD, under an
  `Idempotency-Key` per (prd_id, base_hash). An unchanged PRD is not re-sent.
- a PRD that was published and is now gone — deleted, or its project turned the flag off —
  is purged with `DELETE /api/sync/specs`. Turning the flag back on finds nothing recorded
  as published, so every PRD is republished on the next sync.

What was published lives in `spec_publish` (one row per PRD, written only after the console
accepted it), so a failed call is retried on the next sync and a restart re-sends nothing.
An unlinked box publishes nothing and purges nothing: whether to purge is a question about
the org, and an unlinked box has no org to ask.

An older console must keep working unchanged: nothing is sent unless the console's public
`/api/config` advertises `specs`, and a 404 from the ingest (advertised, then rolled back)
reads as "not served" too. In both cases `publish_specs` returns None, records nothing more,
and the sync result carries no `specs` key.

The published unit is the version, and the version is the body (`base_hash`). A change to the
title, status, grill state or decomposed items with the body unchanged is not a new version,
so it is not re-sent: the console's copy of those fields is as of the last body edit. That is
deliberate — the `Idempotency-Key` is per (prd_id, base_hash), so a console would treat such
a resend as a replay of the version it already holds.

Spec sync protocol 2 (GRPH-2531, graphban-control docs/spec-sync-contract.md section 2): every
spec call carries `X-Spec-Protocol: 2` (`spec_headers`). A console that answers with the same
header speaks protocol 2: an accepted push records the console's `base_hash` as the version
the box holds (`SpecPublish.held_hash`), and the next push of that spec names it as
`parent_hash`, with a `base_hash` that mixes the parent in (section 4) so restored text is a
new version and not a repeat. A protocol 2 purge is refused `purge_in_console` (section 10):
deleting is a console action, so the box stops asking and reports the spec under `kept`.
Until a protocol 2 console has answered for a spec the push is the protocol 1 body.

A spec a protocol 2 pull came back without was purged in the console (GRPH-2532, contract
section 7): `spec_pull` marks its row `not_on_console_at`, and from then on this box neither
pushes that PRD nor asks the console to purge it. The mark is cleared only by a pull that
serves the spec again.

An unpushed spec version is queued (GRPH-2535) as one outbox row whose hash is the
`base_hash` waiting to go out. A push that does not land leaves the row and the local
body where they are, and the next sync sends the same version. A pulled PRD this box did
not create is edited with `edit_pulled_prd` and pushed from that queue. The push echoes
the console's current `grill_state`: this box does not hold the grill, and omitting the
field is read as a change (`grill_not_held`). Provisional ids and renaming a clash are
GRPH-2537.

A push the console refuses `409 unknown_parent` (GRPH-2536, contract sections 3 and 5) means
the console purged that spec or never held the parent. The box keeps the PRD, marks the same
`not_on_console_at` so it does not push the spec again by itself, and names `unknown_parent`
on the sync result. Any other refusal is still retried. A repeat of a `base_hash` the console
already holds answers `200` with `stored: false` and is recorded as landed, so a push whose
answer was lost is safe to send again.
"""
from __future__ import annotations

import hashlib
import logging

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Item, Prd, Project, RemoteSpec, SpecPublish, SyncOutbox, utcnow

logger = logging.getLogger("graphban.spec_publish")

_TIMEOUT = 30.0
_PATH = "/api/sync/specs"
SPECS_FEATURE = "specs"
#: Contract section 2: the marker the box sends on every spec call, and a protocol 2
#: console's answer carries back.
SPEC_PROTOCOL_HEADER = "X-Spec-Protocol"
SPEC_PROTOCOL = "2"
PURGE_IN_CONSOLE = "purge_in_console"
#: Contract section 5: the parent this push names is not a version the console holds.
UNKNOWN_PARENT = "unknown_parent"


class NotServed(Exception):
    """The console answered 404 on the specs ingest: it does not serve specs."""


def console_serves_specs(cloud_url: str) -> bool:
    """Has the console advertised `specs` on its public `/api/config`? Anything else (an older
    console, an error, a body that is not JSON) is False, and nothing is sent."""
    from app.services import box_push

    try:
        resp = httpx.get(f"{cloud_url.rstrip('/')}/api/config", timeout=box_push._PROBE_TIMEOUT)
        if getattr(resp, "status_code", None) != 200:
            return False
        return box_push._advertises(resp.json(), SPECS_FEATURE)
    except Exception:  # noqa: BLE001 — a probe failure means "not served", never an error
        return False


def spec_headers(api_key: str, cloud_project: str | None = None) -> dict:
    """The headers of every spec call: the key, the protocol marker, and the console project
    when the box has one mapped (contract section 3: a pinned key needs none)."""
    headers = {"X-API-Key": api_key, SPEC_PROTOCOL_HEADER: SPEC_PROTOCOL}
    if cloud_project:
        headers["X-Cloud-Project"] = cloud_project
    return headers


def speaks_protocol_2(resp: object) -> bool:
    """Did the console answer with the protocol 2 marker (contract section 2)?"""
    headers = getattr(resp, "headers", None) or {}
    return str(headers.get(SPEC_PROTOCOL_HEADER) or "").strip() == SPEC_PROTOCOL


def cloud_project_of(db: Session, project_id: str) -> str | None:
    """The console project a local project is mapped to, if the box holds a mapping."""
    from app.services import link_device

    row = link_device.mappings(db).get(project_id)
    return (row.cloud_project_id or None) if row is not None else None


def push_hash(body: str, parent_hash: str | None) -> str:
    """The `base_hash` a push names. With no console version held it is the body hash the box
    always sent (protocol 1 revisions are checked against it); with one held it mixes the
    parent in (contract section 4)."""
    from app.services import prds as prd_svc
    from app.services import project_sync_client as psc

    if not parent_hash:
        return prd_svc.body_hash(body or "")
    return psc.derive_base_hash(body or "", parent_hash)


def idempotency_key(prd_id: str, base_hash: str) -> str:
    """One key per (prd_id, base_hash): a resend of the same version is a replay."""
    return hashlib.sha256(f"spec:{prd_id}:{base_hash}".encode()).hexdigest()


def spec_payload(db: Session, prd: Prd, project: Project,
                 parent_hash: str | None = None) -> dict:
    """The console's copy of one PRD version. `parent_hash` is the console version the box
    holds (protocol 2); without one the body is the protocol 1 body."""
    from app.services import prds as prd_svc

    grill = prd_svc.completion(db, prd.id)
    items = list(db.scalars(select(Item.id).where(Item.prd_id == prd.id).order_by(Item.id)))
    payload = {
        "project": (project.name or "").strip(),
        "prd_id": prd.id,
        "title": prd.title,
        "status": prd.status,
        "body_markdown": prd.body or "",
        "base_hash": push_hash(prd.body or "", parent_hash),
        "grill": {"complete": bool(grill["complete"]),
                  "outstanding": len(grill["outstanding"])},
        "items": items,
    }
    version = (prd.version or "").strip()
    if version:
        payload["version"] = version
    if parent_hash:
        payload["parent_hash"] = parent_hash
    return payload


def edit_pulled_prd(db: Session, doc_id: str, body: str) -> dict:
    """Edit a PRD this box holds only as a pull, and queue that version for the next sync.

    The console's hash stays on the remote row until the push is accepted: it is the
    `parent_hash` of the version being queued. The local body changes now and is not
    discarded when the console cannot be reached. A board, an intent, a strategy, or a
    spec the console purged is not a PRD this box may push.
    """
    from app.services import project_sync_outbox as outbox
    from app.services import spec_pull

    row = db.get(RemoteSpec, doc_id)
    if row is None or not spec_pull.is_prd_copy(row):
        raise ValueError(f"{doc_id} is not a pulled PRD on this box")
    if row.not_on_console_at is not None:
        raise ValueError(f"{doc_id} is not on the console; the box does not push it")
    parent = row.base_hash or ""
    if not parent:
        raise ValueError(f"{doc_id} has no console version to edit from")
    row.body = body
    base_hash = push_hash(body, parent)
    outbox.queue_spec(db, project_id=row.project_id, doc_id=doc_id, base_hash=base_hash)
    db.commit()
    return {"prd_id": doc_id, "base_hash": base_hash, "parent_hash": parent}


def _post(base: str, api_key: str, body: dict, cloud_project: str | None = None
          ) -> httpx.Response:
    headers = spec_headers(api_key, cloud_project)
    headers["Idempotency-Key"] = idempotency_key(body["prd_id"], body["base_hash"])
    return httpx.post(f"{base}{_PATH}", json=body, timeout=_TIMEOUT, headers=headers)


def _delete(base: str, api_key: str, row: SpecPublish, cloud_project: str | None = None
            ) -> httpx.Response:
    return httpx.request("DELETE", f"{base}{_PATH}", timeout=_TIMEOUT,
                         headers=spec_headers(api_key, cloud_project),
                         json={"project": row.project_name, "prd_id": row.prd_id})


def _detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001 — a refusal without a JSON body names nothing
        return ""
    return str(data.get("detail") or "") if isinstance(data, dict) else ""


def _renumbered_to(resp: httpx.Response) -> str | None:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict) or data.get("renumbered") is not True:
        return None
    got = data.get("doc_id")
    return got if isinstance(got, str) and got else None


def _answered_hash(resp: httpx.Response, sent: str) -> str:
    """The `base_hash` a protocol 2 console answered for the version stored (or repeated)."""
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return sent
    got = data.get("base_hash") if isinstance(data, dict) else None
    return got if isinstance(got, str) and got else sent


def _accepted(resp: httpx.Response) -> bool:
    """2xx is landed. A 404 is not a refusal but "specs not served" (see NotServed).

    `stored: false` on a 200 (contract section 5) means the console already holds this
    `base_hash`. That still counts as landed: the box records the version, so a push whose
    answer was lost is retried and then stops. A 200 that does not say `stored` is a
    protocol 1 accept and lands the same way.
    """
    return 200 <= resp.status_code < 300


def _current_grill_state(base: str, api_key: str, *, project_name: str,
                         cloud_project: str | None, doc_id: str) -> tuple[str | None, dict | None]:
    """The `grill_state` on the console's current version of `doc_id`.

    A box that did not create the PRD does not hold its grill, so the push has to send
    the console's state unchanged (contract section 8). Omitting the field is a different
    state, and the console refuses `grill_not_held`. `(state, None)` when the current row
    was read — `state` is None when the console holds none. `(None, failure)` when it was
    not, and the caller leaves the edit queued.
    """
    try:
        resp = httpx.get(f"{base}{_PATH}", params={"project": project_name},
                         headers=spec_headers(api_key, cloud_project), timeout=_TIMEOUT)
    except (httpx.HTTPError, OSError) as e:
        return None, {"prd_id": doc_id, "op": "publish", "error": type(e).__name__}
    if resp.status_code == 404:
        raise NotServed()
    if not _accepted(resp) or not speaks_protocol_2(resp):
        return None, {"prd_id": doc_id, "op": "publish", "status": resp.status_code,
                      "detail": _detail(resp)}
    record = resp.json()
    specs = record.get("specs") if isinstance(record, dict) else None
    if not isinstance(specs, list):
        return None, {"prd_id": doc_id, "op": "publish", "error": "version unreadable"}
    for spec in specs:
        if not isinstance(spec, dict):
            continue
        if str(spec.get("doc_id") or spec.get("prd_id") or "") != doc_id:
            continue
        latest = spec.get("latest") if isinstance(spec.get("latest"), dict) else {}
        grill = latest.get("grill_state") if "grill_state" in latest else spec.get("grill_state")
        if grill is not None and not isinstance(grill, str):
            return None, {"prd_id": doc_id, "op": "publish", "error": "version unreadable"}
        return grill, None
    return None, {"prd_id": doc_id, "op": "publish", "error": "version unreadable"}


def _publish_queued_specs(db: Session, *, base: str, api_key: str) -> tuple[list[str], list[dict]]:
    """Push pulled PRDs this box did not create. A local PRD is the other loop's.

    The queue row stays until the console accepts the version. A refusal, including one
    this box cannot retry (a clash to rename is GRPH-2537), leaves the edit in place.
    `grill_state` is the console's current one, read just before the push: this box does
    not hold the grill and must not change it.
    """
    from app.services import box_push
    from app.services import project_sync_outbox as outbox
    from app.services import spec_pull

    published: list[str] = []
    failed: list[dict] = []
    rows = list(db.scalars(
        select(SyncOutbox).where(SyncOutbox.entity_type == outbox.SPEC_ENTITY)))
    for queued in rows:
        doc_id = queued.entity_id
        if db.get(Prd, doc_id) is not None:
            continue
        remote = db.get(RemoteSpec, doc_id)
        if remote is None or remote.project_id != queued.project_id:
            continue
        if remote.not_on_console_at is not None:
            continue
        if not box_push.publish_enabled(db, remote.project_id, "specs"):
            continue
        project = db.get(Project, remote.project_id)
        parent = remote.base_hash or None
        text = remote.body or ""
        base_hash = push_hash(text, parent)
        if queued.hash != base_hash:
            queued.hash = base_hash
            db.commit()
        name = (project.name if project is not None and project.name else remote.project_name) or ""
        name = name.strip()
        cloud_project = cloud_project_of(db, remote.project_id)
        grill, problem = _current_grill_state(
            base, api_key, project_name=name, cloud_project=cloud_project,
            doc_id=spec_pull.doc_id_of(remote))
        if problem is not None:
            failed.append(problem)
            continue
        payload = {
            "project": name,
            "prd_id": spec_pull.doc_id_of(remote),
            "title": remote.title or "",
            "status": "draft",
            "body_markdown": text,
            "base_hash": base_hash,
            "grill_state": grill,
        }
        if parent:
            payload["parent_hash"] = parent
        try:
            resp = _post(base, api_key, payload, cloud_project)
        except (httpx.HTTPError, OSError) as e:
            failed.append({"prd_id": doc_id, "op": "publish", "error": type(e).__name__})
            continue
        if resp.status_code == 404:
            raise NotServed()
        if not _accepted(resp):
            failed.append({"prd_id": doc_id, "op": "publish", "status": resp.status_code,
                           "detail": _detail(resp)})
            continue
        renamed = _renumbered_to(resp)
        if speaks_protocol_2(resp) and renamed not in (None, doc_id):
            failed.append({"prd_id": doc_id, "op": "publish", "renumbered_to": renamed})
            continue
        if speaks_protocol_2(resp):
            remote.base_hash = _answered_hash(resp, base_hash)
        outbox.drop_spec(db, project_id=remote.project_id, doc_id=doc_id)
        db.commit()
        published.append(doc_id)
    return published, failed


def publish_specs(db: Session, *, cloud_url: str, api_key: str) -> dict | None:
    """Publish changed PRDs and purge withdrawn ones. One failure never stops the rest:
    it is reported, nothing is recorded for it, and the next sync tries again.
    `unknown_parent` is the exception: the PRD is kept, the reason is named, and that
    spec is not pushed again.

    None when the console does not serve specs (not advertised, or a 404 from the ingest)."""
    try:
        return _publish_specs(db, cloud_url=cloud_url, api_key=api_key)
    except NotServed:
        db.rollback()
        return None


def _publish_specs(db: Session, *, cloud_url: str, api_key: str) -> dict:
    from app.services import box_push, code_sync
    from app.services import prds as prd_svc
    from app.services import project_sync_outbox as outbox

    if code_sync.link_status(db)["linked"] is not True:
        return {"published": [], "purged": [], "reason": "not linked"}
    if not console_serves_specs(cloud_url):
        raise NotServed()
    base = cloud_url.rstrip("/")
    recorded = {r.prd_id: r for r in db.scalars(select(SpecPublish))}
    wanted: dict[str, tuple[Prd, Project]] = {}
    for project in db.scalars(select(Project).order_by(Project.id)):
        if not box_push.publish_enabled(db, project.id, "specs"):
            continue
        for prd in prd_svc.list_prds(db, project.id):
            wanted[prd.id] = (prd, project)

    published: list[str] = []
    purged: list[str] = []
    kept: list[str] = []
    not_on_console: list[str] = []
    refused: list[dict] = []
    failed: list[dict] = []

    for prd_id, row in sorted(recorded.items()):
        if prd_id in wanted:
            continue
        if row.not_on_console_at is not None:
            # Purged in the console already: there is nothing to ask it to delete. The mark
            # stays while the PRD does, so turning publishing back on does not push it again.
            if db.get(Prd, prd_id) is None:
                db.delete(row)
                db.commit()
            continue
        try:
            resp = _delete(base, api_key, row, cloud_project_of(db, row.project_id))
        except (httpx.HTTPError, OSError) as e:
            failed.append({"prd_id": prd_id, "op": "purge", "error": type(e).__name__})
            continue
        if resp.status_code == 404:
            raise NotServed()
        if _accepted(resp):
            db.delete(row)
            db.commit()
            purged.append(prd_id)
        elif speaks_protocol_2(resp) and _detail(resp) == PURGE_IN_CONSOLE:
            # Section 10: deleting is a console action. The console keeps the spec, so the
            # box stops asking; it is not a failure to retry on every sync.
            db.delete(row)
            db.commit()
            kept.append(prd_id)
        else:
            logger.warning("console refused the spec purge for %s: %s", prd_id, resp.status_code)
            failed.append({"prd_id": prd_id, "op": "purge", "status": resp.status_code})

    for prd_id, (prd, project) in sorted(wanted.items()):
        current = prd_svc.body_hash(prd.body or "")
        row = recorded.get(prd_id)
        if row is not None and row.base_hash == current:
            continue
        if row is not None and row.not_on_console_at is not None:
            # Not on the console: a pull came back without it, or a push was refused
            # unknown_parent. The box keeps its copy and does not push it again by itself.
            not_on_console.append(prd_id)
            continue
        parent = (row.held_hash or None) if row is not None else None
        body = spec_payload(db, prd, project, parent_hash=parent)
        # Queued before the call: a crash or a refusal leaves the version here, and the
        # body on the PRD, so the next sync sends it again.
        outbox.queue_spec(db, project_id=project.id, doc_id=prd_id, base_hash=body["base_hash"])
        db.commit()
        try:
            resp = _post(base, api_key, body, cloud_project_of(db, project.id))
        except (httpx.HTTPError, OSError) as e:
            failed.append({"prd_id": prd_id, "op": "publish", "error": type(e).__name__})
            continue
        if resp.status_code == 404:
            raise NotServed()
        if speaks_protocol_2(resp) and _detail(resp) == UNKNOWN_PARENT:
            # The console purged this spec or never held the parent. The PRD stays; the same
            # mark a pull uses for a purged spec stops the next sync from pushing it again.
            # The reason is named here, which is what the person is told. A `stale_base_hash`
            # ("behind") is not this: it stays in `failed` and is retried.
            _mark_not_on_console(db, prd, project, row, body["project"])
            not_on_console.append(prd_id)
            refused.append({"prd_id": prd_id, "reason": UNKNOWN_PARENT})
            logger.warning("console refused the spec %s: unknown_parent; kept locally, "
                           "not pushed again", prd_id)
            continue
        if not _accepted(resp):
            logger.warning("console refused the spec %s: %s", prd_id, resp.status_code)
            failed.append({"prd_id": prd_id, "op": "publish", "status": resp.status_code})
            continue
        if speaks_protocol_2(resp) and _renumbered_to(resp) not in (None, prd_id):
            # A link-time clash (contract section 5 step 5): the console stored this version
            # under another id. Nothing is recorded under this id; renaming is GRPH-2537.
            failed.append({"prd_id": prd_id, "op": "publish",
                           "renumbered_to": _renumbered_to(resp)})
            continue
        if row is None:
            row = SpecPublish(prd_id=prd_id, project_id=project.id)
            db.add(row)
        row.project_id = project.id
        row.project_name = body["project"]
        row.base_hash = current
        if speaks_protocol_2(resp):
            row.held_hash = _answered_hash(resp, body["base_hash"])
        row.published_at = utcnow()
        outbox.drop_spec(db, project_id=project.id, doc_id=prd_id)
        db.commit()
        published.append(prd_id)

    queued_published, queued_failed = _publish_queued_specs(db, base=base, api_key=api_key)
    published.extend(queued_published)
    failed.extend(queued_failed)

    out: dict = {"published": published, "purged": purged}
    if kept:
        out["kept"] = kept
    if not_on_console:
        out["not_on_console"] = not_on_console
    if refused:
        out["refused"] = refused
    if failed:
        out["failed"] = failed
    return out


def _mark_not_on_console(db: Session, prd: Prd, project: Project, row: SpecPublish | None,
                         project_name: str) -> None:
    """Remember that the console does not hold this spec, without dropping the PRD.

    `base_hash` stays the last version that landed, so this refusal is not recorded as a
    publish. A row is created when the box has none yet: the mark has to outlive this sync
    or the next one would push again.
    """
    if row is None:
        row = SpecPublish(prd_id=prd.id, project_id=project.id)
        db.add(row)
    row.project_id = project.id
    row.project_name = project_name
    if row.not_on_console_at is None:
        row.not_on_console_at = utcnow()
    db.commit()
