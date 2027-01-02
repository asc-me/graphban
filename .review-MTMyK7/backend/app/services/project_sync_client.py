"""Box → console project-sync client (GRPH-P89 S0).

One function per contract call. Every call returns ``ok``, ``refused`` (the console
said no, and ``reason`` is its ``detail``), or ``unknown`` (no answer: the link is
missing, the network failed, the call timed out, or the console answered 408, 425,
429, or 5xx). ``unknown`` is never a refusal. A 429 carries ``retry_after`` seconds
from ``Retry-After``.

The credential is the deployment token (or the migrated key) from
``code_sync._console_auth`` — the same headers ``code_sync`` already sends, including
``X-Cloud-Project`` on a project-scoped call. The token is not a result field and is
not written to the log. Unlink and device-sign-in relink are not calls here; see
``docs/project-sync.md``.
"""
# area: cloud
from __future__ import annotations

import gzip
import hashlib
import json
import logging
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import NotRequired, TypedDict

import httpx
from sqlalchemy.orm import Session

from app.services.code_sync import NotLinked, _console_auth

log = logging.getLogger(__name__)

CONTRACT = "1"
DEFAULT_MAX_DELAY = 60  # P89 D11: the box's max flush delay, sent as X-Sync-Max-Delay
# One entity that cannot fit a D11 backfill batch (1 MiB, whichever of count or
# bytes comes first) is refused ``too_large``. The console measures canonical JSON,
# not the gzip wire size — gzip would hide the entity that cannot fit.
MAX_ENTITY_BYTES = 1024 * 1024
TIMEOUT = 30.0

ENTITY_TYPES = ("item", "prd", "comment", "wait")
PROPOSAL_KINDS = ("comment", "answer", "edit", "create")
OUTCOME_STATUSES = ("applied", "refused", "conflict")
ENTITY_REFUSAL_REASONS = ("too_large", "invalid", "forbidden_type")


class Entity(TypedDict):
    type: str
    id: str
    version: int
    hash: str
    body: dict


class Outcome(TypedDict):
    id: str
    status: str
    reason: NotRequired[str]
    current_version: NotRequired[int]


@dataclass
class SyncResult:
    """One contract call. ``status`` is ``ok``, ``refused``, or ``unknown``.

    A push that stored some entities and refused others is still ``ok``: the
    per-entity refusals are ``refused``, and the call itself succeeded. ``refused``
    on the call means the console refused the whole request.
    """

    status: str
    reason: str | None = None
    retry_after: int | None = None
    field: str | None = None
    owner_label: str | None = None
    version: str | None = None
    cloud_project_id: str | None = None
    tag: str | None = None
    adopted: bool | None = None
    stored: list[dict] = dc_field(default_factory=list)
    refused: list[dict] = dc_field(default_factory=list)
    deleted: int | None = None
    cursor: str | None = None
    proposals: list[dict] = dc_field(default_factory=list)
    etag: str | None = None
    not_modified: bool = False


def get_contract(db: Session, *, transport: httpx.BaseTransport | None = None) -> SyncResult:
    """``GET /api/sync/contract`` → ``{version: "1"}``."""
    result, resp = _call(db, "GET", "/api/sync/contract", transport=transport)
    if result is not None:
        return result
    data = _object(resp)
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str) or not version:
        return SyncResult(status="unknown", reason="the console answered without contract version 1")
    # A different version is a refusal that still names what the console speaks.
    # Dropping it made a contract change indistinguishable from a network failure,
    # and the flusher could not park against the version it was shown.
    if version != CONTRACT:
        return SyncResult(status="refused", reason="contract", version=version, field="version")
    return SyncResult(status="ok", version=version)


def register_project(db: Session, *, tag: str, name: str,
                     transport: httpx.BaseTransport | None = None) -> SyncResult:
    """``POST /api/sync/projects`` ``{tag, name}``.

    ``201`` is a new replica. ``200`` with ``adopted`` re-attaches to the tag's
    existing replica after its home deployment was revoked for the same engineer.
    ``409`` ``tag_taken`` names ``owner_label``.
    """
    result, resp = _call(db, "POST", "/api/sync/projects",
                         json_body={"tag": tag, "name": name}, transport=transport)
    if result is not None:
        return result
    data = _object(resp)
    if data is None:
        return SyncResult(status="unknown", reason="the console answered without a project")
    cloud_id, answered_tag = data.get("cloud_project_id"), data.get("tag")
    if not isinstance(cloud_id, str) or not cloud_id or not isinstance(answered_tag, str):
        return SyncResult(status="unknown", reason="the console answered without a project")
    adopted = data.get("adopted")
    if isinstance(adopted, bool):
        flag = adopted
    else:
        # 200 is the adopt answer. A 201 that omits the field did not adopt.
        flag = resp.status_code == 200
    return SyncResult(status="ok", cloud_project_id=cloud_id, tag=answered_tag, adopted=flag)


def encode_body(entities: list[Entity]) -> bytes:
    """The uncompressed ``POST /api/sync/project-entities`` body. The console charges this
    length against its ceiling, so the flusher budgets by it too (GRPH-2803)."""
    return json.dumps({"contract": CONTRACT, "entities": list(entities)},
                      separators=(",", ":"), sort_keys=True).encode()


def push_entities(db: Session, *, cloud_project_id: str, entities: list[Entity],
                  max_delay: int = DEFAULT_MAX_DELAY,
                  transport: httpx.BaseTransport | None = None) -> SyncResult:
    """``POST /api/sync/project-entities``. Gzip body, ``X-Cloud-Project``, and
    ``X-Sync-Max-Delay`` (the box's max flush delay; D11 default 60).

    ``ok`` carries ``stored`` and the per-entity ``refused`` list (``too_large``,
    ``invalid``, ``forbidden_type``). The call is ``ok`` even when some entities
    were refused — the flusher parks those and counts the rest as stored.
    """
    try:
        raw = encode_body(entities)
    except (TypeError, ValueError):
        return SyncResult(status="unknown", reason="unreadable_entity")
    result, resp = _call(
        db, "POST", "/api/sync/project-entities", content=gzip.compress(raw),
        extra_headers={
            "X-Cloud-Project": cloud_project_id,
            "X-Sync-Max-Delay": str(int(max_delay)),
            "Content-Encoding": "gzip",
            "Content-Type": "application/json",
        },
        transport=transport,
    )
    if result is not None:
        return result
    data = _object(resp)
    parsed = _entity_lists(data) if data is not None else None
    if parsed is None:
        return SyncResult(status="unknown", reason="the console answered without stored and refused")
    stored, refused = parsed
    return SyncResult(status="ok", stored=stored, refused=refused)


#: GBC-P23: the levels the console stores per box. ``full`` lets holder fields and a
#: non-home box's ``item`` records through; ``summaries`` refuses both.
EFFECTIVE_SYNC_LEVELS = ("full", "summaries")


def report_effective_sync(db: Session, *, cloud_project_id: str, effective_sync: str,
                          sends: list[str] | None = None, detail_sharing: str | None = None,
                          transport: httpx.BaseTransport | None = None) -> SyncResult:
    """``POST /api/sync/project-sync`` ``{effective_sync}`` with ``X-Cloud-Project``.

    The console answers ``200 {project_id, effective_sync}`` and stores the level for this
    box. Any other value is a 422 naming ``effective_sync``, so the box refuses to send one.
    """
    if effective_sync not in EFFECTIVE_SYNC_LEVELS:
        raise ValueError(f"effective_sync must be one of {', '.join(EFFECTIVE_SYNC_LEVELS)}")
    body: dict = {"effective_sync": effective_sync}
    if sends is not None:  # GRPH-3440: only once the capability each depends on was seen
        body["sends"] = list(sends)
    if detail_sharing is not None:
        body["detail_sharing"] = detail_sharing
    result, resp = _call(db, "POST", "/api/sync/project-sync",
                         json_body=body,
                         extra_headers={"X-Cloud-Project": cloud_project_id},
                         transport=transport)
    if result is not None:
        return result
    data = _object(resp)
    answered = data.get("effective_sync") if isinstance(data, dict) else None
    if answered not in EFFECTIVE_SYNC_LEVELS:
        return SyncResult(status="unknown", reason="the console answered without effective_sync")
    return SyncResult(status="ok", version=answered)


def purge_entities(db: Session, *, project: str,
                   transport: httpx.BaseTransport | None = None) -> SyncResult:
    """``DELETE /api/sync/project-entities?project=`` → ``{deleted}``.

    ``project`` is the cloud project id. The console closes open proposals as
    ``refused: project unsynced``; that close is console state, not a field here.
    """
    result, resp = _call(db, "DELETE", "/api/sync/project-entities",
                         params={"project": project},
                         extra_headers={"X-Cloud-Project": project}, transport=transport)
    if result is not None:
        return result
    data = _object(resp)
    deleted = data.get("deleted") if isinstance(data, dict) else None
    if not _is_int(deleted):
        return SyncResult(status="unknown", reason="the console answered without a deleted count")
    return SyncResult(status="ok", deleted=deleted)


def pull_proposals(db: Session, *, project: str, after: str = "", etag: str | None = None,
                   transport: httpx.BaseTransport | None = None) -> SyncResult:
    """``GET /api/sync/proposals?project=&after=``.

    ``304`` is ``ok`` with ``not_modified`` (an idle poll, which is what keeps the
    console from marking the project stale). The caller keeps its previous cursor:
    a 304 body has none. A ``200`` returns ``cursor``, ``proposals``, and ``etag``.
    """
    result, resp = _call(db, "GET", "/api/sync/proposals",
                         params={"project": project, "after": after},
                         extra_headers={"X-Cloud-Project": project},
                         etag=etag, transport=transport)
    if result is not None:
        return result
    data = _object(resp)
    proposals = _proposals(data) if data is not None else None
    cursor = data.get("cursor") if isinstance(data, dict) else None
    if proposals is None or not isinstance(cursor, str):
        return SyncResult(status="unknown", reason="the console answered without a proposal page")
    return SyncResult(status="ok", cursor=cursor, proposals=proposals,
                      etag=resp.headers.get("etag"), not_modified=False)


def report_outcomes(db: Session, *, project: str, outcomes: list[Outcome],
                    transport: httpx.BaseTransport | None = None) -> SyncResult:
    """``POST /api/sync/proposals/outcomes?project=``. The same outcome again is ``ok``.
    A different status for an id the console already resolved is ``refused``
    with ``already_resolved``.

    ``project`` is the cloud project id. The console answers ``422 project is
    required`` without it (GRPH-1842), so it goes as ``?project=`` and as
    ``X-Cloud-Project``, the same as ``pull_proposals``. One call names one project.
    """
    result, resp = _call(db, "POST", "/api/sync/proposals/outcomes",
                         json_body={"outcomes": list(outcomes)},
                         params={"project": project},
                         extra_headers={"X-Cloud-Project": project}, transport=transport)
    if result is not None:
        return result
    if _object(resp) is None:
        return SyncResult(status="unknown", reason="the console answered without an outcome result")
    return SyncResult(status="ok")


# ---- wire -------------------------------------------------------------------------------

#: Set in ``session.info`` by a background pass that owns its session (the flush loop): the
#: session's transaction is committed before each request goes out. Unset for everyone
#: else. A request handler calling the console in the middle of its own write keeps its
#: transaction, and its commit, to itself.
RELEASE_BEFORE_REQUEST = "gb_release_before_request"

def _call(db: Session, method: str, path: str, *, json_body: dict | None = None,
          content: bytes | None = None, params: dict | None = None,
          extra_headers: dict | None = None, etag: str | None = None,
          transport: httpx.BaseTransport | None = None,
          ) -> tuple[SyncResult | None, httpx.Response | None]:
    """Send one call. ``(result, None)`` is finished; ``(None, response)`` is a 2xx
    the caller still has to read. Network failures stay in this function so a
    timeout cannot be reported as ``refused`` by a caller that only sees a result.
    """
    try:
        base, auth = _console_auth(db)
    except NotLinked:
        _logged(method, path, "unknown")
        return SyncResult(status="unknown", reason="not_linked"), None
    if db.info.get(RELEASE_BEFORE_REQUEST):
        # The link was just read on this session. Left open, that transaction is `idle in
        # transaction` for the whole request, up to TIMEOUT (GRPH-2797).
        db.commit()
    headers = {**auth, "X-Sync-Contract": CONTRACT, **(extra_headers or {})}
    if etag:
        headers["If-None-Match"] = etag
    url = f"{base.rstrip('/')}{path}"
    try:
        with httpx.Client(transport=transport, timeout=TIMEOUT, follow_redirects=False) as client:
            resp = client.request(method, url, headers=headers, params=params,
                                  json=json_body, content=content)
    except (httpx.HTTPError, OSError) as e:
        # Class name only. str(e) can carry the request, and the request carries
        # the Authorization header. A timeout mapped to refused fails
        # test_a_timeout_is_unknown_and_not_refused.
        _logged(method, path, "unknown")
        return SyncResult(status="unknown",
                          reason=f"could not reach the console: {type(e).__name__}"), None
    finished = _terminal(resp)
    if finished is not None:
        _logged(method, path, "ok" if finished.not_modified else finished.status)
        return finished, None
    _logged(method, path, "ok")
    return None, resp


def _terminal(resp: httpx.Response) -> SyncResult | None:
    """Map everything that is not a 2xx body. ``None`` means the caller reads the body.

    304 is ``ok``: an idle poll must not look like a failure or the console marks
    the project stale. 429 is ``unknown`` plus ``retry_after``, not a no.
    """
    code = resp.status_code
    if code == 304:
        return SyncResult(status="ok", not_modified=True, etag=resp.headers.get("etag"))
    if 200 <= code < 300:
        return None
    if code == 429:
        raw = (resp.headers.get("retry-after") or "").strip()
        seconds = int(raw) if raw.isdigit() else None
        return SyncResult(status="unknown", reason="rate_limited", retry_after=seconds)
    if 400 <= code < 500 and code not in (408, 425):
        reason, field_name, owner, version = _refusal(resp, code)
        return SyncResult(status="refused", reason=reason, field=field_name,
                          owner_label=owner, version=version)
    return SyncResult(status="unknown", reason=f"the console answered {code}")


def _refusal(resp: httpx.Response, code: int) -> tuple[str, str | None, str | None, str | None]:
    data = _object(resp)
    if not isinstance(data, dict):
        return f"http_{code}", None, None, None
    reason = None
    for key in ("detail", "reason", "error"):
        found = data.get(key)
        if isinstance(found, str) and found:
            reason = found
            break
    field_name = data.get("field") if isinstance(data.get("field"), str) else None
    owner = data.get("owner_label") if isinstance(data.get("owner_label"), str) else None
    version = data.get("version") if isinstance(data.get("version"), str) and data.get("version") else None
    return reason or f"http_{code}", field_name, owner, version


def _object(resp: httpx.Response) -> dict | None:
    if not resp.content:
        return {}
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _logged(method: str, path: str, status: str) -> None:
    # Path and status only. The credential is a header and must not be interpolated.
    log.info("project sync %s %s -> %s", method, path, status)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _entity_row(row: object, *, with_reason: bool) -> dict | None:
    """The four contract fields. Anything else the console echoed — a body, a
    header — is dropped, so a result cannot carry the credential back."""
    if not isinstance(row, dict):
        return None
    out = {
        "type": row.get("type") if isinstance(row.get("type"), str) else "",
        "id": row.get("id") if isinstance(row.get("id"), str) else "",
        "version": row.get("version") if _is_int(row.get("version")) else 0,
    }
    if with_reason:
        reason = row.get("reason")
        out["reason"] = reason if isinstance(reason, str) else ""
    return out


def _entity_lists(data: dict | None) -> tuple[list[dict], list[dict]] | None:
    if not isinstance(data, dict):
        return None
    stored, refused = data.get("stored"), data.get("refused")
    if not isinstance(stored, list) or not isinstance(refused, list):
        return None
    parsed_stored, parsed_refused = [], []
    for row in stored:
        item = _entity_row(row, with_reason=False)
        if item is None:
            return None
        parsed_stored.append(item)
    for row in refused:
        item = _entity_row(row, with_reason=True)
        if item is None:
            return None
        parsed_refused.append(item)
    return parsed_stored, parsed_refused


#: The console's pull row (graphban-control docs/contract.md, Proposals). Flat:
#: the target is ``target_type`` + ``target_id`` and the proposer is
#: ``proposer_label``. A key the console omitted reads as ``None``.
_PROPOSAL_KEYS = ("id", "kind", "target_type", "target_id", "base_version", "payload",
                  "proposer_label", "created_at")


def _proposals(data: dict | None) -> list[dict] | None:
    if not isinstance(data, dict) or not isinstance(data.get("proposals"), list):
        return None
    out = []
    for row in data["proposals"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            return None
        out.append({key: row.get(key) for key in _PROPOSAL_KEYS})
    return out


# ---- spec sync, protocol 2 (GRPH-P129) --------------------------------------------------
#
# graphban-control ``docs/spec-sync-contract.md`` (protocol 2, GBC-595). Where GRPH-P129 and
# that file differ, the file wins. The routes are ``/api/sync/specs*``; every call sends
# ``X-Spec-Protocol: 2`` and checks the answer for the same header. An answer without it
# came from a console that predates protocol 2: the result is ``unknown`` with
# ``served=False`` and reason ``spec_protocol_not_served``, and the caller keeps protocol 1
# behaviour for that console (contract section 2). The marker is the console's word, so a
# refusal without it is not read as a protocol 2 refusal either.
#
# Hashes (contract section 4): ``base_hash`` names the version pushed, ``parent_hash`` the
# version the change was made from (``None`` only for a spec the box holds no console
# version of). A pulled version's ``base_hash`` is the console's and is returned verbatim:
# nothing here recomputes it, and ``derive_base_hash`` is only for a version the box writes.

SPEC_PROTOCOL = "2"
SPEC_PROTOCOL_HEADER = "X-Spec-Protocol"
#: kind -> format (contract section 1).
SPEC_KINDS = {"prd": "markdown", "intent": "markdown", "strategy": "markdown", "board": "yaml"}
#: The singleton kinds and the one id each may live under.
SPEC_SINGLETONS = {"intent": "INTENT", "strategy": "STRATEGY"}
#: The ``detail`` codes the contract names (section 3). The box branches on these.
SPEC_REFUSALS = ("stale_base_hash", "unknown_parent", "singleton_exists", "grill_held",
                 "grill_not_held", "spec_frozen", "purge_in_console")
SPEC_NOT_SERVED = "spec_protocol_not_served"

#: The version fields a pull row's ``latest`` and the version read carry.
_SPEC_VERSION_KEYS = ("base_hash", "parent_hash", "title", "body", "body_markdown",
                      "grill_state", "frozen", "note", "version", "published_at", "source")
_SPEC_ROW_KEYS = ("doc_id", "prd_id", "kind", "format", "title", "rules", "grill_state",
                  "grill_applies", "frozen", "grill_hold", "home")


@dataclass
class SpecResult:
    """One protocol 2 spec call. ``status`` is ``ok``, ``refused`` or ``unknown``.

    ``served`` is whether the answer carried ``X-Spec-Protocol: 2``. On a refusal
    ``reason`` is the console's ``detail`` and the contract's sibling facts are lifted
    out: ``current_hash`` (``stale_base_hash``, ``spec_frozen``), ``doc_id``
    (``singleton_exists``), ``by`` (``grill_held``) and ``field`` (``422``).
    """

    status: str
    served: bool = False
    reason: str | None = None
    field: str | None = None
    retry_after: int | None = None
    current_hash: str | None = None
    by: dict | None = None
    doc_id: str | None = None
    was: str | None = None
    base_hash: str | None = None
    stored: bool | None = None
    renumbered: bool = False
    specs: list[dict] = dc_field(default_factory=list)
    revisions: list[dict] = dc_field(default_factory=list)
    version: dict | None = None
    recorded: int | None = None
    held: bool | None = None
    since: str | None = None


def derive_base_hash(body: str, parent_hash: str | None) -> str:
    """A ``base_hash`` for a version the box writes. ``parent_hash`` is mixed in (contract
    section 4) so a change that restores earlier text is a new version, not a repeat of the
    old one. Never used on a pulled version: that hash is the console's."""
    seed = json.dumps([parent_hash, body], separators=(",", ":")).encode()
    return hashlib.sha256(seed).hexdigest()[:32]


def push_spec(db: Session, *, project: str, doc_id: str, base_hash: str,
              parent_hash: str | None, body: str, kind: str = "prd", title: str | None = None,
              grill_state: str | None = None, note: str | None = None,
              version: str | None = None,
              transport: httpx.BaseTransport | None = None) -> SpecResult:
    """``POST /api/sync/specs`` (contract section 5).

    ``base_hash`` and ``parent_hash`` are both required keywords: every push names the
    version pushed and the version it was made from, and ``parent_hash=None`` has to be
    said, not defaulted. ``ok`` carries ``doc_id``, ``base_hash`` and ``stored``; a clash
    at link time carries ``renumbered`` and ``was`` (the id pushed), and the box renames its
    spec to ``doc_id``. Refusals are the contract's ``detail`` codes (``SPEC_REFUSALS``).
    """
    if kind not in SPEC_KINDS:
        raise ValueError(f"kind must be one of {', '.join(SPEC_KINDS)}")
    if not isinstance(base_hash, str) or not base_hash:
        raise ValueError("base_hash names the version pushed and is required")
    payload: dict = {"doc_id": doc_id, "kind": kind, "format": SPEC_KINDS[kind],
                     "base_hash": base_hash, "parent_hash": parent_hash, "body": body}
    if title is not None:
        payload["title"] = title
    if kind == "prd":
        payload["grill_state"] = grill_state
    if note is not None:
        payload["note"] = note
    if version:
        payload["version"] = version
    result, data = _spec_call(db, "POST", "/api/sync/specs", project=project,
                              json_body=payload, transport=transport)
    if result is not None:
        return result
    answered, stored = data.get("doc_id"), data.get("stored")
    answered_hash = data.get("base_hash")
    if not isinstance(answered, str) or not answered or not isinstance(stored, bool) \
            or not isinstance(answered_hash, str):
        return SpecResult(status="unknown", served=True,
                          reason="the console answered without doc_id, base_hash and stored")
    renumbered = data.get("renumbered") is True
    was = data.get("was") if isinstance(data.get("was"), str) else None
    return SpecResult(status="ok", served=True, doc_id=answered, base_hash=answered_hash,
                      stored=stored, renumbered=renumbered, was=was)


def pull_specs(db: Session, *, project: str,
               transport: httpx.BaseTransport | None = None) -> SpecResult:
    """``GET /api/sync/specs?project=`` (contract section 7): every spec of every kind.

    Each row keeps the console's fields; ``latest.base_hash`` is the console's hash for
    that version, returned as served. A body with ``protocol`` other than 2 is ``unknown``.
    """
    result, data = _spec_call(db, "GET", "/api/sync/specs", project=project,
                              params={"project": project}, transport=transport)
    if result is not None:
        return result
    rows, revisions = data.get("specs"), data.get("revisions", [])
    if data.get("protocol") != int(SPEC_PROTOCOL) or not isinstance(rows, list) \
            or not isinstance(revisions, list):
        return SpecResult(status="unknown", served=True,
                          reason="the console answered without a protocol 2 spec list")
    specs = []
    for row in rows:
        parsed = _spec_row(row)
        if parsed is None:
            return SpecResult(status="unknown", served=True,
                              reason="the console answered a spec row without doc_id and latest")
        specs.append(parsed)
    return SpecResult(status="ok", served=True, specs=specs,
                      revisions=[r for r in revisions if isinstance(r, dict)])


def get_spec_version(db: Session, *, project: str, doc_id: str, base_hash: str,
                     transport: httpx.BaseTransport | None = None) -> SpecResult:
    """``GET /api/sync/specs/version`` — one stored version, or ``refused`` (404) when the
    console does not hold it."""
    result, data = _spec_call(db, "GET", "/api/sync/specs/version", project=project,
                              params={"project": project, "doc_id": doc_id,
                                      "base_hash": base_hash},
                              transport=transport)
    if result is not None:
        return result
    version = _spec_version(data, extra=("doc_id", "kind", "format"))
    if version is None:
        return SpecResult(status="unknown", served=True,
                          reason="the console answered without a version")
    return SpecResult(status="ok", served=True, version=version,
                      doc_id=version.get("doc_id"), base_hash=version["base_hash"])


def report_held_specs(db: Session, *, project: str, specs: list[dict],
                      transport: httpx.BaseTransport | None = None) -> SpecResult:
    """``POST /api/sync/specs/held`` ``{specs: [{doc_id, base_hash}]}``. Replaces this
    deployment's report whole; ``ok`` carries ``recorded``."""
    rows = [{"doc_id": s["doc_id"], "base_hash": s["base_hash"]} for s in specs]
    result, data = _spec_call(db, "POST", "/api/sync/specs/held", project=project,
                              json_body={"specs": rows}, transport=transport)
    if result is not None:
        return result
    recorded = data.get("recorded")
    if not _is_int(recorded):
        return SpecResult(status="unknown", served=True,
                          reason="the console answered without a recorded count")
    return SpecResult(status="ok", served=True, recorded=recorded)


def take_grill_hold(db: Session, *, project: str, doc_id: str,
                    transport: httpx.BaseTransport | None = None) -> SpecResult:
    """``POST /api/sync/specs/grill-hold {doc_id}``. Another holder is ``refused``
    ``grill_held`` with ``by``."""
    result, data = _spec_call(db, "POST", "/api/sync/specs/grill-hold", project=project,
                              json_body={"doc_id": doc_id}, transport=transport)
    if result is not None:
        return result
    return _hold_answer(data, want=True)


def release_grill_hold(db: Session, *, project: str, doc_id: str,
                       transport: httpx.BaseTransport | None = None) -> SpecResult:
    """``DELETE /api/sync/specs/grill-hold?doc_id=``. ``ok`` also when nothing was held."""
    result, data = _spec_call(db, "DELETE", "/api/sync/specs/grill-hold", project=project,
                              params={"doc_id": doc_id}, transport=transport)
    if result is not None:
        return result
    return _hold_answer(data, want=False)


def allocate_spec_id(db: Session, *, project: str, kind: str, floor: int | None = None,
                     transport: httpx.BaseTransport | None = None) -> SpecResult:
    """``POST /api/sync/specs/ids {kind[, floor]}`` → ``{doc_id}`` (contract section 9).
    ``floor`` is the highest number the box already holds of this kind; a current console
    answers above it (GBC-630, graphban-control docs/contract.md "Shared specs"). Omitted
    sends no floor, which is what consoles before GBC-630 understand."""
    if kind not in SPEC_KINDS:
        raise ValueError(f"kind must be one of {', '.join(SPEC_KINDS)}")
    body: dict = {"kind": kind}
    if floor is not None:
        body["floor"] = floor
    result, data = _spec_call(db, "POST", "/api/sync/specs/ids", project=project,
                              json_body=body, transport=transport)
    if result is not None:
        return result
    answered = data.get("doc_id")
    if not isinstance(answered, str) or not answered:
        return SpecResult(status="unknown", served=True,
                          reason="the console answered without a doc_id")
    return SpecResult(status="ok", served=True, doc_id=answered)


def _hold_answer(data: dict, *, want: bool) -> SpecResult:
    held = data.get("held")
    if held is not want or not isinstance(data.get("doc_id"), str):
        return SpecResult(status="unknown", served=True,
                          reason="the console answered without the hold")
    since = data.get("since") if isinstance(data.get("since"), str) else None
    return SpecResult(status="ok", served=True, doc_id=data["doc_id"], held=held, since=since)


def _spec_call(db: Session, method: str, path: str, *, project: str,
               json_body: dict | None = None, params: dict | None = None,
               transport: httpx.BaseTransport | None = None,
               ) -> tuple[SpecResult | None, dict]:
    """Send one protocol 2 call. ``(result, {})`` is finished; ``(None, body)`` is a 2xx
    protocol 2 body the caller still has to read."""
    try:
        base, auth = _console_auth(db)
    except NotLinked:
        _logged(method, path, "unknown")
        return SpecResult(status="unknown", reason="not_linked"), {}
    headers = {**auth, SPEC_PROTOCOL_HEADER: SPEC_PROTOCOL, "X-Cloud-Project": project}
    url = f"{base.rstrip('/')}{path}"
    try:
        with httpx.Client(transport=transport, timeout=TIMEOUT, follow_redirects=False) as client:
            resp = client.request(method, url, headers=headers, params=params, json=json_body)
    except (httpx.HTTPError, OSError) as e:
        _logged(method, path, "unknown")
        return SpecResult(status="unknown",
                          reason=f"could not reach the console: {type(e).__name__}"), {}
    code = resp.status_code
    if code == 429:
        raw = (resp.headers.get("retry-after") or "").strip()
        _logged(method, path, "unknown")
        return SpecResult(status="unknown", reason="rate_limited",
                          retry_after=int(raw) if raw.isdigit() else None), {}
    if code >= 500 or code in (408, 425):
        _logged(method, path, "unknown")
        return SpecResult(status="unknown", reason=f"the console answered {code}"), {}
    served = (resp.headers.get(SPEC_PROTOCOL_HEADER) or "").strip() == SPEC_PROTOCOL
    if not served:
        _logged(method, path, "unknown")
        return SpecResult(status="unknown", reason=SPEC_NOT_SERVED), {}
    data = _object(resp)
    if 200 <= code < 300:
        if data is None:
            _logged(method, path, "unknown")
            return SpecResult(status="unknown", served=True,
                              reason="the console answered a body that is not JSON"), {}
        _logged(method, path, "ok")
        return None, data
    _logged(method, path, "refused")
    return _spec_refusal(data, code), {}


def _spec_refusal(data: dict | None, code: int) -> SpecResult:
    data = data if isinstance(data, dict) else {}
    detail = data.get("detail")
    reason = detail if isinstance(detail, str) and detail else f"http_{code}"

    def text(key: str) -> str | None:
        value = data.get(key)
        return value if isinstance(value, str) and value else None

    by = data.get("by")
    if isinstance(by, dict):
        by = {k: by.get(k) for k in ("deployment_id", "label", "since")}
    else:
        by = None
    return SpecResult(status="refused", served=True, reason=reason, field=text("field"),
                      current_hash=text("current_hash"), doc_id=text("doc_id"), by=by)


def _spec_version(data: object, *, extra: tuple[str, ...] = ()) -> dict | None:
    if not isinstance(data, dict) or not isinstance(data.get("base_hash"), str) \
            or not data["base_hash"]:
        return None
    return {key: data.get(key) for key in (*extra, *_SPEC_VERSION_KEYS) if key in data}


def _spec_row(row: object) -> dict | None:
    if not isinstance(row, dict) or not isinstance(row.get("doc_id"), str):
        return None
    latest = _spec_version(row.get("latest"))
    if latest is None:
        return None
    out = {key: row.get(key) for key in _SPEC_ROW_KEYS}
    out["latest"] = latest
    return out
