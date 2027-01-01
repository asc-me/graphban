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

On `409 stale_base_hash` (GRPH-2533, contract sections 4 and 6) the box reads the parent
version and the console's newer version with `GET /api/sync/specs/version` — the parent is
not held locally, only its hash — and compares `## ` headings as exact strings. A section
is the heading it had in that parent (GRPH-2534): a change to the heading text, even one
character, is a change to that section, as is a new body, a removal, or an added heading.
Sections both sides changed ask a person. Changes that do not overlap are reapplied onto
the console's version and pushed again with `parent_hash` set to `current_hash`. The local
PRD stays, the console stays, and the result names that spec `behind` with the console's
newer version and the base headings both sides changed. A merged body that
`update_prd` would refuse — the PRD is approved or closed, or the merge would add a
section during a rebaseline — is not pushed. That check runs before the POST. Once the
console accepts the reapply, the body is stored through `update_prd` and a version note
records which console hash it was reapplied onto.
"""
# area: cloud
from __future__ import annotations

import hashlib
import logging
import re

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
    holds (protocol 2); without one the body is the protocol 1 body.

    This payload does not carry the Security review section yet: reviews are keyed by
    system-spec slug, and this publish is a PRD. Finding details still must not appear
    here (GRPH-3471); `get_document` carries the public section for a system spec."""
    from app.services import prds as prd_svc

    grill = prd_svc.completion(db, prd.id, project_id=prd.project_id)
    items = list(db.scalars(select(Item.id).where(
        Item.prd_id == prd.id, Item.project_id == prd.project_id).order_by(Item.id)))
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


# A heading line outside a fence. The key is the exact remainder of the line after `##`,
# including the separating whitespace: `## Goals` and `## goals`, and `## Goals` and
# `##  Goals`, are different headings (GRPH-P129: no normalization, even one character).
_FENCE_RE = re.compile(r"^(?:`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^##(\s.*)$")
#: The preamble (bytes before the first heading) is compared as its own section. It cannot
#: collide with a heading key, which always includes the whitespace after `##`.
_PREAMBLE = ""


def _split_doc(body: str) -> tuple[str, list[tuple[str, str]]]:
    """`(preamble, [(heading key, content), ...])` for a markdown body.

    Fence-aware, same rule as `prds.section_spans`: a `## ` line inside a code fence is
    sample text. `section_spans` itself strips the heading, which would hide a whitespace
    or trailing-space change, so this walk keeps the bytes.
    """
    preamble: list[str] = []
    sections: list[tuple[str, str]] = []
    current_key: str | None = None
    current: list[str] = []
    fenced = False
    for line in (body or "").splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if _FENCE_RE.match(bare):
            fenced = not fenced
        matched = _HEADING_RE.match(bare) if not fenced else None
        if matched is not None and matched.group(1).strip():
            if current_key is None:
                pass
            else:
                sections.append((current_key, "".join(current)))
            current_key = matched.group(1)
            current = []
            continue
        if current_key is None:
            preamble.append(line)
        else:
            current.append(line)
    if current_key is not None:
        sections.append((current_key, "".join(current)))
    return "".join(preamble), sections


def _render_doc(preamble: str, sections: list[tuple[str, str]]) -> str:
    out = preamble
    for key, content in sections:
        out += "##" + key + "\n" + content
    return out


def _grouped(sections: list[tuple[str, str]]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for key, content in sections:
        grouped.setdefault(key, []).append(content)
    return grouped


def changed_headings(base: str, edited: str) -> set[str]:
    """Heading keys whose section changed between `base` and `edited`.

    A change is any of: the section body, the heading text (capitalization and whitespace
    included), or the heading being added or removed. The preamble's key is `""`.
    """
    base_pre, base_secs = _split_doc(base)
    edit_pre, edit_secs = _split_doc(edited)
    changed: set[str] = set()
    if base_pre != edit_pre:
        changed.add(_PREAMBLE)
    base_map, edit_map = _grouped(base_secs), _grouped(edit_secs)
    for key, contents in base_map.items():
        if edit_map.get(key) != contents:
            changed.add(key)
    for key in edit_map:
        if key not in base_map:
            changed.add(key)
    return changed


def _heading_label(key: str) -> str:
    if key == _PREAMBLE:
        return "(before the first heading)"
    return "##" + key


def _align_to_base(base: list[tuple[str, str]], edit: list[tuple[str, str]]
                   ) -> tuple[list[int | None], list[int | None]]:
    """Pair each edited section with the base section it continues, or None if it is new.

    The same heading text is the same section, even if it moved. When the edit still has
    one section for each base section, a heading that matches none of them is that slot's
    heading with its text changed — the section it had in the base, not a section that was
    added. A longer or shorter document added or removed a section instead, and those are
    not paired with a base heading.
    """
    n, m = len(base), len(edit)
    base_of_edit: list[int | None] = [None] * m
    for i in range(min(n, m)):
        if base[i][0] == edit[i][0]:
            base_of_edit[i] = i
    used = {b for b in base_of_edit if b is not None}
    for ei, (key, _content) in enumerate(edit):
        if base_of_edit[ei] is not None:
            continue
        for bj in range(n):
            if bj in used or base[bj][0] != key:
                continue
            base_of_edit[ei] = bj
            used.add(bj)
            break
    if n == m:
        free_base = [i for i in range(n) if i not in used]
        free_edit = [i for i, paired in enumerate(base_of_edit) if paired is None]
        for bj, ei in zip(free_base, free_edit):
            base_of_edit[ei] = bj
            used.add(bj)
    edit_of_base: list[int | None] = [None] * n
    for ei, bj in enumerate(base_of_edit):
        if bj is not None:
            edit_of_base[bj] = ei
    return edit_of_base, base_of_edit


def _base_changes(base: list[tuple[str, str]], edit: list[tuple[str, str]],
                  edit_of_base: list[int | None]) -> set[int]:
    """Base sections whose heading text or body differs in `edit`, plus removals."""
    changed: set[int] = set()
    for i, (key, content) in enumerate(base):
        ei = edit_of_base[i]
        if ei is None or edit[ei][0] != key or edit[ei][1] != content:
            changed.add(i)
    return changed


def _added_keys(edit: list[tuple[str, str]], base_of_edit: list[int | None]) -> set[str]:
    return {edit[i][0] for i, paired in enumerate(base_of_edit) if paired is None}


def merge_headings(base: str, local: str, console: str) -> tuple[str | None, list[str]]:
    """Reapply `local` onto `console` when the two sides changed different base sections.

    A section is its heading in `base`. Changing that heading's text, even by one
    character, changes that section; so does a new body or removing it. Adding a heading
    counts as a section that was not in the base. Both sides changing the same base
    section, or adding the same new heading, asks a person: `(None, labels)`. `None`
    means do not write either side. Otherwise `(merged, [])` is the console's document
    with each section only the local side changed taken from local.
    """
    base_pre, base_secs = _split_doc(base)
    local_pre, local_secs = _split_doc(local)
    console_pre, console_secs = _split_doc(console)
    local_of_base, local_at = _align_to_base(base_secs, local_secs)
    _console_of_base, console_at = _align_to_base(base_secs, console_secs)
    shared = _base_changes(base_secs, local_secs, local_of_base) & _base_changes(
        base_secs, console_secs, _console_of_base)
    labels = [_heading_label(base_secs[i][0]) for i in shared]
    labels.extend(_heading_label(key) for key in
                  _added_keys(local_secs, local_at) & _added_keys(console_secs, console_at))
    if base_pre != local_pre and base_pre != console_pre:
        labels.append(_heading_label(_PREAMBLE))
    if labels:
        return None, sorted(set(labels))
    preamble = local_pre if base_pre != local_pre else console_pre
    local_changed = _base_changes(base_secs, local_secs, local_of_base)
    return _reapply_base(base_secs, local_secs, console_secs, local_changed, local_of_base,
                         console_at, local_at, preamble), []


def _reapply_base(base_secs: list[tuple[str, str]], local_secs: list[tuple[str, str]],
                  console_secs: list[tuple[str, str]], local_changed: set[int],
                  local_of_base: list[int | None], console_at: list[int | None],
                  local_at: list[int | None], preamble: str) -> str:
    """Console's sections, local's version dropped in where only the local side changed.

    A local addition is inserted after the base section that precedes it in the local
    document, which keeps it next to the section the author put it beside.
    """
    after: dict[int, list[tuple[str, str]]] = {}
    for ei, paired in enumerate(local_at):
        if paired is not None:
            continue
        anchor = -1
        for pj in range(ei - 1, -1, -1):
            prev = local_at[pj]
            if prev is not None:
                anchor = prev
                break
        after.setdefault(anchor, []).append(local_secs[ei])
    placed: set[int] = set()
    result: list[tuple[str, str]] = list(after.get(-1, []))
    for ei, (key, content) in enumerate(console_secs):
        bj = console_at[ei]
        if bj is None:
            result.append((key, content))
            continue
        placed.add(bj)
        if bj in local_changed:
            le = local_of_base[bj]
            if le is not None:
                result.append(local_secs[le])
        else:
            result.append((key, content))
        result.extend(after.get(bj, []))
    for bj in range(len(base_secs)):
        if bj not in placed:
            result.extend(after.get(bj, []))
    return _render_doc(preamble, result)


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


def _json_object(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001 — a refusal without a JSON body names nothing
        return {}
    return data if isinstance(data, dict) else {}


def _current_hash(resp: httpx.Response) -> str | None:
    got = _json_object(resp).get("current_hash")
    return got if isinstance(got, str) and got else None


def _read_version(base: str, api_key: str, cloud_project: str | None, doc_id: str,
                  version_hash: str) -> str | None:
    """One stored version's body, via `GET /api/sync/specs/version`. None when it cannot
    be read: the caller must not guess a merge from a version it did not see."""
    try:
        resp = httpx.get(
            f"{base}{_PATH}/version",
            params={"doc_id": doc_id, "base_hash": version_hash},
            headers=spec_headers(api_key, cloud_project), timeout=_TIMEOUT)
    except (httpx.HTTPError, OSError):
        return None
    if not _accepted(resp) or not speaks_protocol_2(resp):
        return None
    data = _json_object(resp)
    text = data.get("body")
    if text is None:
        text = data.get("body_markdown")
    return text if isinstance(text, str) else None


def _store_accepted(db: Session, prd: Prd, project: Project, body: dict,
                    resp: httpx.Response, row: SpecPublish | None) -> SpecPublish:
    from app.services import prds as prd_svc

    if row is None:
        row = SpecPublish(prd_id=prd.id, project_id=project.id)
        db.add(row)
    row.project_id = project.id
    row.project_name = body["project"]
    row.base_hash = prd_svc.body_hash(prd.body or "")
    if speaks_protocol_2(resp):
        row.held_hash = _answered_hash(resp, body["base_hash"])
    row.published_at = utcnow()
    db.commit()
    return row


def _body_change_refused(db: Session, prd: Prd, body: str) -> str | None:
    """Why ``update_prd`` would refuse writing ``body``, or None when it would accept it.

    Checked before the POST. ``update_prd`` commits, so it cannot be the probe: a
    refusal has to stop the push, and a push the box then refuses would leave the
    console holding a version this box will not store. The three exceptions are the
    ones ``spec_pull`` catches and does not apply. A closed PRD is refused even when
    the text is unchanged, because ``update_prd`` rejects any write to one.
    """
    from app.services import prds as prd_svc

    if prd.close_record is not None:
        return "PrdClosed"
    if body == (prd.body or ""):
        return None
    if prd.status == "approved":
        return "PrdApproved"
    if prd_svc.rebaseline_added_sections(db, prd, body):
        return "RebaselineExpandsScope"
    return None


def _push_body(db: Session, prd: Prd, project: Project, body: str, parent_hash: str) -> dict:
    """The push payload for ``body``, without writing that body onto the PRD first."""
    payload = spec_payload(db, prd, project, parent_hash=parent_hash)
    payload["body_markdown"] = body
    payload["base_hash"] = push_hash(body, parent_hash)
    return payload


def _apply_reapplied(db: Session, prd: Prd, merged: str, console_hash: str) -> None:
    """Store a merge the console accepted, through the same writes a pull uses."""
    from app.services import prds as prd_svc

    prd_svc.update_prd(db, prd.id, body=merged)
    prd_svc.create_version(db, prd.id, note=f"Reapplied onto console {console_hash}.")


def _guard_refusal(prd_id: str, reason: str, current_hash: str) -> dict:
    """A merge this box will not hold: no further push, and the 409 stays visible."""
    return {"refused": {"prd_id": prd_id, "reason": reason},
            "failed": {"status": 409, "detail": "stale_base_hash", "current_hash": current_hash}}


def _on_stale(db: Session, *, base: str, api_key: str, prd: Prd, project: Project,
              parent: str, resp: httpx.Response, cloud_project: str | None,
              row: SpecPublish | None) -> str | dict:
    """Settle one `409 stale_base_hash`.

    `'published'` once the reapplied change is accepted and stored through `update_prd`
    plus a version note. `{"behind": ...}` when the same base section changed on both
    sides — the local body is left as it was and nothing further is pushed. `{"refused": ...,
    "failed": ...}` when the merged body is one `update_prd` will not hold, so the
    reapply is not posted. `{"failed": ...}` when the versions could not be read or the
    retry was refused for something other than a heading overlap.
    """
    from app.services import prds as prd_svc

    seen = _current_hash(resp)
    if not seen:
        return {"failed": {"status": 409, "detail": "stale_base_hash",
                           "error": "no current_hash"}}
    for _attempt in range(3):
        parent_body = _read_version(base, api_key, cloud_project, prd.id, parent)
        current_body = _read_version(base, api_key, cloud_project, prd.id, seen)
        if parent_body is None or current_body is None:
            return {"failed": {"status": 409, "detail": "stale_base_hash",
                               "current_hash": seen, "error": "version unreadable"}}
        merged, shared = merge_headings(parent_body, prd.body or "", current_body)
        if merged is None:
            return {"behind": {"prd_id": prd.id, "current_hash": seen, "headings": shared}}
        refusal = _body_change_refused(db, prd, merged)
        if refusal is not None:
            return _guard_refusal(prd.id, refusal, seen)
        payload = _push_body(db, prd, project, merged, seen)
        try:
            again = _post(base, api_key, payload, cloud_project)
        except (httpx.HTTPError, OSError) as e:
            return {"failed": {"error": type(e).__name__}}
        if again.status_code == 404:
            raise NotServed()
        if not _accepted(again):
            if speaks_protocol_2(again) and _detail(again) == "stale_base_hash":
                nxt = _current_hash(again)
                if nxt and nxt != seen:
                    seen = nxt
                    continue
            return {"failed": {"status": again.status_code,
                               "detail": _detail(again) or "stale_base_hash",
                               "current_hash": seen}}
        if speaks_protocol_2(again) and _renumbered_to(again) not in (None, prd.id):
            return {"failed": {"renumbered_to": _renumbered_to(again)}}
        try:
            _apply_reapplied(db, prd, merged, seen)
        except (prd_svc.PrdClosed, prd_svc.RebaselineExpandsScope, prd_svc.PrdApproved) as e:
            # The pre-check and the write disagreed. The console already accepted the
            # body; do not also store it by assigning the column.
            db.rollback()
            return _guard_refusal(prd.id, type(e).__name__, seen)
        db.refresh(prd)
        _store_accepted(db, prd, project, payload, again, row)
        return "published"
    return {"failed": {"status": 409, "detail": "stale_base_hash", "current_hash": seen}}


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

    The queue row stays until the console accepts the version. A link-time clash renames
    the pulled copy to the id the console stored (GRPH-2537) instead of leaving the edit.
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
        if db.get(Prd, (queued.project_id, doc_id)) is not None:
            continue
        remote = db.get(RemoteSpec, (queued.project_id, doc_id))
        if remote is None:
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
            remote.prd_id = renamed
            outbox.drop_spec(db, project_id=remote.project_id, doc_id=doc_id)
            if speaks_protocol_2(resp):
                remote.base_hash = _answered_hash(resp, base_hash)
            db.commit()
            published.append(renamed)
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
    from app.services import project_sync_lifecycle as lifecycle
    from app.services import project_sync_outbox as outbox

    if code_sync.link_status(db)["linked"] is not True:
        return {"published": [], "purged": [], "reason": "not linked"}
    if not console_serves_specs(cloud_url):
        raise NotServed()
    from app.services import spec_id_claims, spec_ids

    base = cloud_url.rstrip("/")
    recorded = {(r.project_id, r.prd_id): r for r in db.scalars(select(SpecPublish))}
    wanted: dict[tuple[str, str], tuple[Prd, Project]] = {}
    for project in db.scalars(select(Project).order_by(Project.id)):
        if not box_push.publish_enabled(db, project.id, "specs"):
            continue
        for prd in prd_svc.list_prds(db, project.id):
            if prd.spec_id_provisional:
                # A provisional id is renamed from the allocator before it is pushed, so a
                # clash never renumbers it. Still unreachable: leave it for the next sync.
                claimed = spec_id_claims.claim_provisional(db, prd)
                if claimed is None:
                    continue
                prd = claimed
            wanted[(project.id, prd.id)] = (prd, project)

    published: list[str] = []
    purged: list[str] = []
    kept: list[str] = []
    not_on_console: list[str] = []
    refused: list[dict] = []
    behind: list[dict] = []
    failed: list[dict] = []

    for key, row in sorted(recorded.items()):
        if key in wanted:
            continue
        prd_id = row.prd_id
        if row.not_on_console_at is not None:
            # Purged in the console already: there is nothing to ask it to delete. The mark
            # stays while the PRD does, so turning publishing back on does not push it again.
            if db.get(Prd, (row.project_id, prd_id)) is None:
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

    for key, (prd, project) in sorted(wanted.items()):
        prd_id = prd.id
        current = prd_svc.body_hash(prd.body or "")
        row = recorded.get(key)
        if row is not None and row.base_hash == current:
            continue
        if row is not None and row.not_on_console_at is not None:
            # Not on the console: a pull came back without it, or a push was refused
            # unknown_parent. The box keeps its copy and does not push it again by itself.
            not_on_console.append(prd_id)
            continue
        parent = lifecycle.held_parent_hash(db, prd_id, project.id)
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
            settled = None
            if speaks_protocol_2(resp) and _detail(resp) == "stale_base_hash" and parent:
                settled = _on_stale(
                    db, base=base, api_key=api_key, prd=prd, project=project, parent=parent,
                    resp=resp, cloud_project=cloud_project_of(db, project.id), row=row)
            if settled == "published":
                # The reapplied body landed. The queue row is the version that was
                # refused as stale; leaving it would read as an edit still waiting.
                outbox.drop_spec(db, project_id=project.id, doc_id=prd_id)
                db.commit()
                published.append(prd_id)
                continue
            if isinstance(settled, dict) and settled.get("refused"):
                # The merge is a body this box will not hold. Nothing was pushed on top
                # of the 409, and the refusal is named the way a pull names one.
                refused.append(settled["refused"])
                if settled.get("failed"):
                    failed.append({"prd_id": prd_id, "op": "publish", **settled["failed"]})
                continue
            if isinstance(settled, dict) and settled.get("behind"):
                # Same base section on both sides: keep the local PRD, leave the console,
                # and name the refusal so a person can see it. The 409 stays in `failed`
                # so a sync that did not land is not reported as a clean publish.
                behind.append(settled["behind"])
                failed.append({"prd_id": prd_id, "op": "publish", "status": 409,
                               "detail": "stale_base_hash",
                               "current_hash": settled["behind"]["current_hash"]})
                continue
            if isinstance(settled, dict) and settled.get("failed"):
                failed.append({"prd_id": prd_id, "op": "publish", **settled["failed"]})
                continue
            logger.warning("console refused the spec %s: %s", prd_id, resp.status_code)
            failed.append({"prd_id": prd_id, "op": "publish", "status": resp.status_code})
            continue
        renamed_to = _renumbered_to(resp) if speaks_protocol_2(resp) else None
        if renamed_to not in (None, prd_id):
            # A link-time clash (contract section 5): the console stored this version under
            # another id. The stored id moves with it. A provisional was renamed before
            # this push, so a clash is never how a provisional id changes.
            if prd.spec_id_provisional:
                failed.append({"prd_id": prd_id, "op": "publish", "renumbered_to": renamed_to})
                continue
            try:
                citations = spec_id_claims.rewrite_prd_id(db, project.id, prd_id, renamed_to)
            except spec_ids.SpecIdError as exc:
                failed.append({"prd_id": prd_id, "op": "publish", "renumbered_to": renamed_to,
                               "detail": str(exc)})
                continue
            db.commit()
            spec_ids.note_renumber(db, project.id, prd_id, renamed_to, citations)
            row = db.get(SpecPublish, (project.id, renamed_to))
            if row is None:
                row = SpecPublish(prd_id=renamed_to, project_id=project.id)
                db.add(row)
            row.project_name = body["project"]
            row.base_hash = current
            row.held_hash = _answered_hash(resp, body["base_hash"])
            row.published_at = utcnow()
            row.not_on_console_at = None
            outbox.drop_spec(db, project_id=project.id, doc_id=renamed_to)
            outbox.drop_spec(db, project_id=project.id, doc_id=prd_id)
            db.commit()
            published.append(renamed_to)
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
    if behind:
        out["behind"] = behind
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
