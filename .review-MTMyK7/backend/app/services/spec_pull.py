"""The box reads specs published by other deployments and applies console edits (GRPH-1677).

The console never reaches into a box, so both arrive as records the box chooses to read, the
same pattern as org rule decisions. On each sync, per project, `GET /api/sync/specs?project=…`
returns `{"specs": [...], "revisions": [...]}`:

- `specs`: specs whose home is another deployment (`prd_id, title, home, base_hash,
  body_markdown`). They are stored in `remote_spec`, never as a `Prd`, so they are read-only
  here and `decompose` refuses them with a hint naming the home box. The set is replaced each
  pull; a spec the console stops serving is dropped. A row in the console's contract shape
  carries its version under `latest` and `home` as `{kind, id, label, is_you}`; the stored
  `base_hash` is `latest.base_hash` exactly as served (spec-sync contract, protocol 2,
  section 4: the box never recomputes the hash of a pulled version — a version written in
  the console has a hash the console assigned, which no hash of the body reproduces).
- `revisions`: console edits to a spec THIS box is home for (`id, prd_id, base_hash,
  body_markdown, author`). `base_hash` is the version the editor saw. If it equals the PRD's
  current hash the body becomes a new PRD version attributed to the author and is reported
  `applied`; if the PRD moved since it is NOT applied and is reported `conflict` with the
  current hash; a closed PRD, or an edit that would break the baseline, is `refused`.
  Reports go to `POST /api/sync/specs/applied`. A report that failed to send is retried by the
  console re-serving the revision; one whose body already is the current body reads as `applied`.

An older console is untouched: nothing is requested unless `/api/config` advertises `specs`,
and a 404 reads as "not served" (None; the sync result carries no `specs_pull` key).

Spec sync protocol 2 (GRPH-2531, graphban-control docs/spec-sync-contract.md sections 2 and
7): the pull and the report carry `X-Spec-Protocol: 2`. When the console answers with the
marker, the pull is every spec in the project, the box's own included, and the box replaces
its local copy of a PRD it holds when the console's `latest.base_hash` differs from the one
it holds (`SpecPublish.held_hash`) and it has no unpushed local change (its body still hashes
to `SpecPublish.base_hash`). A PRD with an unpushed change is left alone and reported under
`pending_push`: publish runs first on a sync, so its push is the next word. A replacement is
a new PRD version, noted as pulled from the console; a closed PRD, or one whose baseline the
console's body would break, is not replaced and is reported under `refused`.

Kinds (GRPH-2540, contract section 1): `prd`, `intent`, `strategy` and `board` are stored;
any other kind is skipped. Intent, strategy and boards have the same id in every project
(`INTENT`, `STRATEGY`, `BOARD-n`), so their rows are keyed `<project id>:<doc id>`
(`row_key`). With several linked projects each keeps its own, and the grill reads the
intent and strategy of the PRD's project (`project_direction`).

Protocol 2, the rest of section 7 (GRPH-2532). A pull is protocol 2 only when the answer
carries the marker AND `protocol: 2` in its body; anything else is a console that predates
the contract, and the box does exactly what it did before: remote specs replaced whole, one
the console stops serving dropped, no held report, no mark.

- Every spec the answer lists that is not a PRD of this box is held in `remote_spec` under
  `row_key`, for the stored kinds (`prd`, `intent`, `strategy`, `board`), so a new box holds
  the whole project after its first sync.
- A spec the box holds that the answer does not list was purged in the console. The box
  keeps its copy and sets `not_on_console_at` on it (`remote_spec` for a pulled copy,
  `spec_publish` for its own PRD), and `spec_publish` stops pushing it. The pull result lists
  every marked spec under `not_on_console` on every sync, not only the one that marked it. A
  PRD the box never pushed (no `spec_publish` row) is not marked: it is not purged, it is new.
- `POST /api/sync/specs/held {specs: [{doc_id, base_hash}]}` after every sync that changed
  what the box holds, the whole report each time (`held_specs`). "Changed" is read from a
  digest of the last report the console acknowledged (`Project.spec_held_digest`), so a
  version the publish half of the sync pushed counts, a report that failed to send is sent
  again on the next sync, and the first protocol 2 sync reports even an empty project (a
  deployment that never reported reads in the console as unavailable). A marked spec is
  left out: the console holds no version of it and refuses a report that names it.

The console knows a spec by its doc id, never by the `remote_spec` key: the report, the
`not_on_console` list and `list_remote` all name `doc_id_of(row)`, so an `INTENT` held in
two linked projects is reported as `INTENT` in each and marked per project.
"""
# area: cloud
from __future__ import annotations

import hashlib
import json
import logging

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Prd, Project, RemoteSpec, SpecPublish, utcnow

logger = logging.getLogger("graphban.spec_pull")

_TIMEOUT = 30.0
_PATH = "/api/sync/specs"


#: The rule a remote-spec refusal names (registered in `services/rules.py`).
REMOTE_SPEC_RULE = "spec.remote_is_read_only"


class RemoteSpecRefused(ValueError):
    """The spec's home is another deployment; it cannot be changed or decomposed here."""


def remote_spec(db: Session, prd_id: str) -> RemoteSpec | None:
    return db.get(RemoteSpec, prd_id)


def refuse_if_remote(db: Session, prd_id: str) -> None:
    """Raise RemoteSpecRefused (hint names the home box) when `prd_id` is a spec owned elsewhere."""
    row = remote_spec(db, prd_id)
    if row is not None:
        raise RemoteSpecRefused(
            f"{prd_id} is owned by {row.home or 'another deployment'} and is read-only here. "
            f"Decompose it on {row.home or 'its home box'}, where it can be edited.")


#: The singleton kinds the grill reads (contract section 1): one each per project, under a
#: fixed id. Boards (`BOARD-*`, YAML) are stored like any remote spec and stay read-only.
DIRECTION_IDS = {"intent": "INTENT", "strategy": "STRATEGY"}

#: Kinds the console numbers per project: every project has its own INTENT, STRATEGY and
#: BOARD-1. A PRD id carries its project's tag and is unique across the box.
_PER_PROJECT_KINDS = ("intent", "strategy", "board")


def _per_project(doc_id: str, kind: object = None) -> bool:
    return (kind in _PER_PROJECT_KINDS or doc_id in DIRECTION_IDS.values()
            or doc_id.startswith("BOARD-"))


def row_key(project_id: str, doc_id: str, kind: object = None) -> str:
    """The `remote_spec` key a pulled spec is stored under.

    `remote_spec` is keyed by one id. An intent, strategy or board has the same id in
    every project, so it is stored as `<project id>:<doc id>`: with two linked projects
    each keeps its own, and one project's pull never rewrites or prunes the other's. A PRD
    is stored under its id as served.
    """
    return f"{project_id}:{doc_id}" if _per_project(doc_id, kind) else doc_id


def doc_id_of(row: RemoteSpec) -> str:
    """The id the console serves this row under: the key without its project scope."""
    scope = f"{row.project_id}:"
    return row.prd_id[len(scope):] if row.prd_id.startswith(scope) else row.prd_id


def is_prd_copy(row: RemoteSpec) -> bool:
    """Whether the row is a pulled PRD. False for an intent, strategy or board, which are
    never made into PRDs (unlink leaves them as pulled)."""
    return row.prd_id == doc_id_of(row) and not _per_project(row.prd_id)


def project_direction(db: Session, project_id: str) -> dict[str, str | None]:
    """The project's intent and strategy as last pulled: `{intent, strategy}`, each the
    Markdown body or None when the console has not served that spec (GRPH-P129). A copy
    kept after the console purged it (`not_on_console_at`, GRPH-2532) reads as None too:
    the console is the reference, so the project has no such spec any more."""
    out: dict[str, str | None] = {}
    for kind, doc_id in DIRECTION_IDS.items():
        row = db.get(RemoteSpec, row_key(project_id, doc_id, kind))
        out[kind] = row.body if row is not None and row.project_id == project_id \
            and row.not_on_console_at is None and (row.body or "").strip() else None
    return out


def list_remote(db: Session, project_id: str) -> list[dict]:
    """The project's pulled copies, in doc id order. Sorted here, not by the row key in SQL:
    a scoped key starts with the project id, and where that sorts against a PRD id depends
    on the database's collation."""
    rows = db.scalars(select(RemoteSpec).where(RemoteSpec.project_id == project_id))
    return [{"id": doc_id_of(r), "title": r.title, "home": r.home, "version": r.base_hash,
             "read_only": True, "on_console": r.not_on_console_at is None}
            for r in sorted(rows, key=doc_id_of)]


def spec_doc_id(db: Session, *, project: str, kind: str, transport=None) -> str:
    """The id a spec of `kind` lives under on the console (GRPH-P129).

    Intent and strategy are keyed by kind: each is the one `INTENT` / `STRATEGY` document of
    the project, so they are never given an allocated id and the console is never asked for
    one. Any other kind takes an id the console allocates.
    """
    from app.services import project_sync_client as client

    if kind in client.SPEC_SINGLETONS:
        return client.SPEC_SINGLETONS[kind]
    result = client.allocate_spec_id(db, project=project, kind=kind, transport=transport)
    if result.status != "ok" or not result.doc_id:
        raise ValueError(f"the console allocated no id for a {kind}: {result.reason}")
    return result.doc_id


def stored_doc_id(kind: str, answered_id: str) -> str:
    """The id the box keeps after a push. A singleton kind is never renumbered: it keeps its
    kind key whatever the console answered; any other kind takes the console's id."""
    from app.services import project_sync_client as client

    return client.SPEC_SINGLETONS.get(kind, answered_id)


class BoardReadOnly(ValueError):
    """A board is a pulled copy of the console's; it cannot be edited or pushed from the box."""


def refuse_board_edit(kind: str, doc_id: str = "") -> None:
    """Raise BoardReadOnly for a board; boards are read-only on the box (GRPH-P129)."""
    if kind == "board":
        raise BoardReadOnly(f"{doc_id or 'a board'} is a board pulled from the console. "
                            "Boards are read-only on the box; edit it in the console.")


def board_replaced(held_hash: str | None, row: dict) -> bool:
    """Whether a pulled board row replaces the box's copy: its `latest.base_hash` differs
    from the one held (contract section 7). The box never pushes a board, so it holds no
    parent_hash of its own for one and sends none."""
    served, _ = _served_version(row)
    return served != (held_hash or "")


def _apply_revision(db: Session, rev: dict) -> dict:
    from app.services import prds as prd_svc

    rid, prd_id = rev.get("id"), str(rev.get("prd_id") or "")
    out = {"id": rid, "prd_id": prd_id}
    prd = db.get(Prd, prd_id)
    if prd is None:
        return {**out, "status": "refused", "reason": "not a spec on this box"}
    body = rev.get("body_markdown")
    if not isinstance(body, str):
        return {**out, "status": "refused", "reason": "revision carries no body"}
    current = prd_svc.body_hash(prd.body or "")
    if (prd.body or "") == body:  # already applied; the report is what was lost
        return {**out, "status": "applied", "base_hash": current}
    if rev.get("base_hash") != current:
        return {**out, "status": "conflict", "base_hash": current}
    try:
        prd_svc.update_prd(db, prd.id, body=body)
    except (prd_svc.PrdClosed, prd_svc.RebaselineExpandsScope, prd_svc.PrdApproved) as e:
        db.rollback()
        return {**out, "status": "refused", "reason": str(e), "base_hash": current}
    prd_svc.create_version(
        db, prd.id, note=f"Console revision by {rev.get('author') or 'a console user'}.")
    db.refresh(prd)
    return {**out, "status": "applied", "base_hash": prd_svc.body_hash(prd.body or "")}


def _served_version(spec: dict) -> tuple[str, str]:
    """`(base_hash, body)` of a pulled spec row, as the console served them.

    The console's row carries the version under `latest`; the flat `base_hash` /
    `body_markdown` is the shape this box read before. The hash is the console's name for
    that version and is returned untouched: it is never derived from the body here (GRPH-2530).
    """
    latest = spec.get("latest")
    if isinstance(latest, dict):
        body = latest.get("body_markdown")
        if not isinstance(body, str):
            body = latest.get("body")
        return str(latest.get("base_hash") or ""), body if isinstance(body, str) else ""
    return str(spec.get("base_hash") or ""), str(spec.get("body_markdown") or "")


def _home_label(home: object) -> str:
    """The console serves `home` as `{kind, id, label, is_you}`; an older row is a name."""
    if isinstance(home, dict):
        return str(home.get("label") or "")
    return str(home or "")


#: Spec kinds the box stores (contract section 1): prd, intent, strategy, board.
_ACCEPTED_KINDS = ("prd", "intent", "strategy", "board")


def _doc_id(spec: object) -> str:
    if not isinstance(spec, dict):
        return ""
    return str(spec.get("doc_id") or spec.get("prd_id") or "")


def _replace_own(db: Session, project: Project, specs: list) -> dict[str, list[str]]:
    """Protocol 2 (contract section 7): replace the local copy of each PRD this box holds
    whose console version differs from the one it holds, unless it has an unpushed change.

    Scoped to ``project``. A console doc id is per project, so ``PRD-1`` in another
    project on this box is not this project's spec (GRPH-2537)."""
    from app.services import prds as prd_svc

    out: dict[str, list[str]] = {"replaced": [], "pending_push": [], "refused": []}
    for s in specs:
        pid = _doc_id(s)
        if not pid or (s.get("kind") or "prd") != "prd":
            continue
        prd = db.get(Prd, (project.id, pid))
        if prd is None:
            continue
        served, body = _served_version(s)
        if not served:
            continue
        rec = db.get(SpecPublish, (project.id, pid))
        held = (rec.held_hash or rec.base_hash) if rec is not None else ""
        if served == held:
            if rec is not None and not rec.held_hash:
                rec.held_hash = served  # a protocol 1 push: the body hash is its name
                db.commit()
            continue
        if rec is None or rec.base_hash != prd_svc.body_hash(prd.body or ""):
            out["pending_push"].append(pid)  # never overwrite an unpushed change
            continue
        title = str(s.get("title") or (s.get("latest") or {}).get("title") or "")
        if (prd.body or "") != body or (title and title != prd.title):
            fields: dict = {"body": body}
            if title and title != prd.title:
                fields["title"] = title
            try:
                prd_svc.update_prd(db, prd.id, row=prd, **fields)
            except (prd_svc.PrdClosed, prd_svc.RebaselineExpandsScope, prd_svc.PrdApproved):
                db.rollback()
                out["refused"].append(pid)
                continue
            prd_svc.create_version(db, prd.id, note=f"Pulled from the console ({served}).", row=prd)
            db.refresh(prd)
        rec = db.get(SpecPublish, (project.id, pid))
        rec.base_hash = prd_svc.body_hash(prd.body or "")
        rec.held_hash = served
        db.commit()
        out["replaced"].append(pid)
    return out


def _queued_spec_edit(db: Session, project_id: str, doc_id: str) -> bool:
    """True when this project has an unpushed edit of `doc_id`. False is 'nothing queued'."""
    from app.services import project_sync_outbox as outbox

    return outbox.queued_spec(db, project_id, doc_id) is not None


def _store_remote(db: Session, project: Project, specs: list, *,
                  protocol_2: bool = False) -> list[str]:
    """Hold this project's served specs that are not PRDs of this box. Returns the doc ids
    stored.

    Only rows of `project` are written, pruned or marked. A row is stored under `row_key`, so
    an id every project has (INTENT, STRATEGY, BOARD-n) is this project's own row. A held
    spec the answer does not list is dropped (protocol 1) or kept and marked as not on the
    console (protocol 2). A queued local edit of that spec is never dropped — the edited
    body stays — and under protocol 2 it is still marked, so the edit is not pushed again.
    A row the box no longer holds under that key is dropped either
    way, never marked: one the console did list but the box does not store (its own PRD, a
    kind it does not take), and one left under the bare id of a per-project spec.
    """
    seen: set[str] = set()
    stored: set[str] = set()
    not_stored: set[str] = set()
    for s in specs:
        pid = _doc_id(s)
        if not pid:
            continue
        kind = s.get("kind")
        key = row_key(project.id, pid, kind)
        if kind not in (None, *_ACCEPTED_KINDS):
            not_stored.add(key)
            continue
        # Ours: this project's copy wins. Another project's PRD-1 is not this spec.
        if key == pid and db.get(Prd, (project.id, pid)) is not None:
            not_stored.add(key)
            continue
        # An edit this box has not pushed yet (GRPH-2535). The console's older body must
        # not replace it: publish runs first, and a push that could not land leaves the
        # edit queued for the next sync.
        if _queued_spec_edit(db, project.id, pid) and db.get(RemoteSpec, (project.id, key)) is not None:
            row = db.get(RemoteSpec, (project.id, key))
            row.project_id, row.project_name = project.id, (project.name or "").strip()
            row.title, row.home = str(s.get("title") or row.title), _home_label(s.get("home"))
            row.pulled_at = utcnow()
            row.not_on_console_at = None
            seen.add(key)
            stored.add(pid)
            continue
        row = db.get(RemoteSpec, (project.id, key)) or RemoteSpec(
            prd_id=key, project_id=project.id)
        row.project_id, row.project_name = project.id, (project.name or "").strip()
        row.title, row.home = str(s.get("title") or ""), _home_label(s.get("home"))
        row.base_hash, row.body = _served_version(s)
        row.pulled_at = utcnow()
        row.not_on_console_at = None
        db.add(row)
        seen.add(key)
        stored.add(pid)
    for row in db.scalars(select(RemoteSpec).where(RemoteSpec.project_id == project.id)):
        if row.prd_id in seen:
            continue
        queued_edit = _queued_spec_edit(db, project.id, doc_id_of(row))
        stale_key = row.prd_id == doc_id_of(row) and _per_project(row.prd_id)
        if queued_edit:
            # The row and its edited body stay. A protocol 2 answer that left the spec
            # out purged it in the console: mark it so the edit is not pushed again
            # (`_publish_queued_specs` skips a marked row). Protocol 1 does not mark.
            if (protocol_2 and not stale_key and row.prd_id not in not_stored
                    and row.not_on_console_at is None):
                row.not_on_console_at = utcnow()
            continue
        if not protocol_2 or stale_key or row.prd_id in not_stored:
            db.delete(row)
        elif row.not_on_console_at is None:
            row.not_on_console_at = utcnow()  # purged in the console: the copy is kept
    db.commit()
    return sorted(stored)


def _mark_own(db: Session, project: Project, specs: list) -> None:
    """Protocol 2 (contract section 7): a PRD this box pushed that the pull does not list
    was purged in the console. Mark its `spec_publish` row; a spec served again is unmarked."""
    served = {_doc_id(s) for s in specs}
    for rec in db.scalars(select(SpecPublish).where(SpecPublish.project_id == project.id)):
        if rec.prd_id in served:
            rec.not_on_console_at = None
        elif rec.not_on_console_at is None and db.get(Prd, (project.id, rec.prd_id)) is not None:
            rec.not_on_console_at = utcnow()
    db.commit()


def not_on_console(db: Session, project_id: str) -> list[str]:
    """Doc ids (as the console names them, never a `remote_spec` key) of the specs this box
    holds for a project that a protocol 2 pull came back without: kept here, purged in the
    console, and not pushed again by the box."""
    own = db.scalars(select(SpecPublish.prd_id).where(
        SpecPublish.project_id == project_id, SpecPublish.not_on_console_at.is_not(None)))
    pulled = db.scalars(select(RemoteSpec).where(
        RemoteSpec.project_id == project_id, RemoteSpec.not_on_console_at.is_not(None)))
    return sorted({pid for pid in own if db.get(Prd, (project_id, pid)) is not None}
                  | {doc_id_of(row) for row in pulled})


def held_specs(db: Session, project_id: str) -> list[dict]:
    """The versions this box holds for a project, as `POST /api/sync/specs/held` names them:
    `{doc_id, base_hash}` with the console's hash, never one derived from a body. Its own PRDs
    carry the console version last pushed or pulled (`SpecPublish.held_hash`; a PRD with an
    unpushed change still holds that version). A spec marked as not on the console, and a PRD
    no protocol 2 console has answered for, are left out."""
    held: dict[str, str] = {}
    for rec in db.scalars(select(SpecPublish).where(SpecPublish.project_id == project_id)):
        if rec.held_hash and rec.not_on_console_at is None \
                and db.get(Prd, (project_id, rec.prd_id)) is not None:
            held[rec.prd_id] = rec.held_hash
    for row in db.scalars(select(RemoteSpec).where(RemoteSpec.project_id == project_id)):
        if row.base_hash and row.not_on_console_at is None:
            held.setdefault(doc_id_of(row), row.base_hash)
    return [{"doc_id": pid, "base_hash": held[pid]} for pid in sorted(held)]


def _held_digest(cloud_url: str, api_key: str, rows: list[dict]) -> str:
    """One digest per (console, credential, report). A new link is a new credential, so a
    box that links again reports again even when it holds the same versions."""
    seed = json.dumps([cloud_url.rstrip("/"), api_key, rows], separators=(",", ":"))
    return hashlib.sha256(seed.encode()).hexdigest()


def _report_held(db: Session, project: Project, *, cloud_url: str, api_key: str,
                 headers: dict) -> dict | None:
    """Send the whole held report when it differs from the last one the console
    acknowledged. None when nothing changed; `{"specs": n}` when it was recorded; a row
    naming the failure otherwise, and then the next sync sends it again."""
    from app.services import spec_publish

    rows = held_specs(db, project.id)
    digest = _held_digest(cloud_url, api_key, rows)
    if project.spec_held_digest == digest:
        return None
    try:
        resp = httpx.post(f"{cloud_url.rstrip('/')}{_PATH}/held", headers=headers,
                          timeout=_TIMEOUT, json={"specs": rows})
    except (httpx.HTTPError, OSError) as e:
        return {"op": "held", "error": type(e).__name__}
    if not 200 <= resp.status_code < 300 or not spec_publish.speaks_protocol_2(resp):
        return {"op": "held", "status": resp.status_code}
    project.spec_held_digest = digest
    db.commit()
    return {"specs": len(rows)}


def pull_specs(db: Session, *, cloud_url: str, api_key: str) -> dict | None:
    """Read remote specs and apply console revisions. None when the console does not serve specs."""
    from app.services import code_sync, spec_publish

    if code_sync.link_status(db)["linked"] is not True:
        return {"remote": [], "applied": [], "conflicts": [], "reason": "not linked"}
    if not spec_publish.console_serves_specs(cloud_url):
        return None
    base = cloud_url.rstrip("/")
    remote: list[str] = []
    applied: list[str] = []
    conflicts: list[str] = []
    refused: list[str] = []
    replaced: list[str] = []
    pending: list[str] = []
    absent: list[str] = []
    reported: list[dict] = []
    failed: list[dict] = []
    for project in db.scalars(select(Project).order_by(Project.id)):
        name = (project.name or "").strip()
        headers = spec_publish.spec_headers(api_key, spec_publish.cloud_project_of(db, project.id))
        try:
            resp = httpx.get(f"{base}{_PATH}", params={"project": name}, headers=headers,
                             timeout=_TIMEOUT)
        except (httpx.HTTPError, OSError) as e:
            failed.append({"project": name, "error": type(e).__name__})
            continue
        if resp.status_code == 404:
            return None
        if not 200 <= resp.status_code < 300:
            failed.append({"project": name, "status": resp.status_code})
            continue
        record = resp.json()
        if not isinstance(record, dict):
            continue
        specs = record.get("specs") or []
        # Contract section 2: the marker in the answer AND `protocol: 2` in the pull body.
        # Without both this console predates the contract and none of what follows applies.
        protocol_2 = (spec_publish.speaks_protocol_2(resp) and record.get("protocol") == 2
                      and isinstance(specs, list))
        if protocol_2:
            own = _replace_own(db, project, specs)
            replaced += own["replaced"]
            pending += own["pending_push"]
            refused += own["refused"]
        remote += _store_remote(db, project, specs, protocol_2=protocol_2)
        if protocol_2:
            from app.services import spec_ids
            spec_ids.settle_notices(db, project.id)
            _mark_own(db, project, specs)
            absent += not_on_console(db, project.id)
            sent = _report_held(db, project, cloud_url=base, api_key=api_key, headers=headers)
            if sent is not None and "op" in sent:
                failed.append({"project": name, **sent})
            elif sent is not None:
                reported.append({"project": name, **sent})
        results = [_apply_revision(db, r) for r in (record.get("revisions") or [])
                   if isinstance(r, dict)]
        if not results:
            continue
        for r in results:
            {"applied": applied, "conflict": conflicts}.get(r["status"], refused).append(r["prd_id"])
        try:
            httpx.post(f"{base}{_PATH}/applied", headers=headers, timeout=_TIMEOUT,
                       json={"project": name, "results": results}).raise_for_status()
        except (httpx.HTTPError, OSError) as e:
            failed.append({"project": name, "op": "report", "error": type(e).__name__})
    out: dict = {"remote": remote, "applied": applied, "conflicts": conflicts}
    if replaced:
        out["replaced"] = replaced
    if pending:
        out["pending_push"] = pending
    if absent:
        out["not_on_console"] = absent
    if reported:
        out["held_reported"] = reported
    if refused:
        out["refused"] = refused
    if failed:
        out["failed"] = failed
    return out


class NoteRequired(ValueError):
    """An intent or strategy change needs a non-blank note before it can be pushed."""


def singleton_text(specs: list[dict], kind: str) -> str | None:
    """The console's text of `INTENT` / `STRATEGY` in a pull, or None when it is not written.

    No row is "not written" (contract section 7), never empty text."""
    from app.services import project_sync_client as client

    want = client.SPEC_SINGLETONS[kind]
    for row in specs:
        if row.get("doc_id") == want:
            _, body = _served_version(row)
            return body
    return None


def push_singleton(db: Session, *, project: str, kind: str, body: str, base_hash: str,
                   parent_hash: str | None, note: str | None = None, transport=None) -> dict:
    """Push intent or strategy. Every version after the first needs a non-blank `note`: the
    box refuses without one and sends nothing. A first push that finds the project already
    holds one (`singleton_exists`) is reported as `needs_person` with the held doc_id; the
    box keeps its copy and never renumbers."""
    from app.services import project_sync_client as client

    if kind not in client.SPEC_SINGLETONS:
        raise ValueError("kind must be intent or strategy")
    if parent_hash is not None and not (note or "").strip():
        raise NoteRequired(f"a change to the {kind} needs a note saying what changed and why")
    res = client.push_spec(db, project=project, doc_id=client.SPEC_SINGLETONS[kind],
                           base_hash=base_hash, parent_hash=parent_hash, body=body, kind=kind,
                           note=note, transport=transport)
    if res.status == "refused" and res.reason == "singleton_exists":
        return {"status": "needs_person", "reason": "singleton_exists", "doc_id": res.doc_id}
    if res.status != "ok":
        return {"status": res.status, "reason": res.reason}
    return {"status": "ok", "doc_id": client.SPEC_SINGLETONS[kind], "base_hash": res.base_hash}
