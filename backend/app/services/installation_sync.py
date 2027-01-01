"""Box → console installations sync: the catalog pull and the token pull (GRPH-2846, P136).

The wire is `docs/installations-contract.md` (draft 1). That file wins over the PRD.

**The catalog is `unknown` until a pull succeeds, and again after one fails.** A failed pull
(no link, a timeout, a 5xx, a console that answers 404 because it does not serve the draft,
a refusal, a body this box cannot read) writes why on `installation_catalog` and touches no
cached row. Only a body the console actually sent changes the cache:

- no `since` is a snapshot: the cache becomes that list, and an empty list is an empty shelf;
- a `since` is a delta: its rows are stored, the ids in `removed` are dropped, and every other
  cached row stays. An empty delta at the same revision changes nothing.

A row this box saved and never published (`base_hash` NULL) is not a catalog row, so neither a
snapshot nor `removed` takes it. A dropped row whose key this box holds stays as that local
row: deleting the catalog row does not delete a key the box still holds.

**A token pull that the org answers `org_secret_missing` or `unknown_installation` is the
last one.** The answer is stored on the row and every later call refuses without a request,
saying the org secret is gone. A person starts the new consent on the console. Nothing here
starts it, and a catalog pull that brings the row back at another `base_hash` lifts the stop.

The transport is not `project_sync_client._call`: this contract puts the facts the box
branches on in the status code and in sibling fields (`revision`, `holder`, `reset_at`), and
`SyncResult` keeps neither.
"""
# area: cloud
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import Base
from app.models import (
    Installation,
    InstallationCatalog,
    InstallationToken,
    Project,
    SyncLink,
    SyncProject,
    utcnow,
)
from app.security import secrets as secret_store
from app.services import gitlab, origin_app, projects
from app.services.code_sync import NotLinked, _console_auth
from app.services.project_sync_client import CONTRACT, RELEASE_BEFORE_REQUEST, TIMEOUT

log = logging.getLogger(__name__)

CATALOG_ID = "instance"
PATH = "/api/sync/installations"
#: The two answers that tell a box the org cannot mint (contract, the token call).
STOP_ANSWERS = ("org_secret_missing", "unknown_installation")
NEVER_PULLED = "this box has not pulled the installations catalog yet"
NOT_SERVED = "the console does not serve the installations catalog yet (it answered 404)"
#: Statuses that are no answer at all, as in `project_sync_client._terminal`.
_NO_ANSWER = (408, 425, 429)


def _send(db: Session, method: str, path: str, *, params: dict | None = None,
          json_body: dict | None = None, transport: httpx.BaseTransport | None = None,
          ) -> tuple[httpx.Response | None, str]:
    """One call with the deployment's sync credential. `(response, "")`, or `(None, why)`
    when there is no response to read. The credential is a header and is never in `why`."""
    try:
        base, auth = _console_auth(db)
    except NotLinked:
        log.info("installations sync %s %s -> not linked", method, path)
        return None, "this box is not linked to an org"
    if db.info.get(RELEASE_BEFORE_REQUEST):
        db.commit()
    try:
        with httpx.Client(transport=transport, timeout=TIMEOUT, follow_redirects=False) as client:
            resp = client.request(method, f"{base.rstrip('/')}{path}", params=params,
                                  json=json_body, headers={**auth, "X-Sync-Contract": CONTRACT})
    except (httpx.HTTPError, OSError) as e:
        # Class name only: str(e) can carry the request, and the request carries the token.
        log.info("installations sync %s %s -> no answer", method, path)
        return None, f"could not reach the console: {type(e).__name__}"
    log.info("installations sync %s %s -> %s", method, path, resp.status_code)
    return resp, ""


def _body(resp: httpx.Response) -> dict | None:
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _detail(resp: httpx.Response) -> str:
    """The code the box branches on (`detail`), or `http_<status>` when the body has none."""
    data = _body(resp) or {}
    found = data.get("detail")
    # Cut: it is stored as the reason, and the console is the one that chose its length.
    return found[:200] if isinstance(found, str) and found else f"http_{resp.status_code}"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---- the catalog pull -----------------------------------------------------------------------

@dataclass
class _Answer:
    """One catalog GET, read. `failure` set means nothing in it is applied."""

    failure: str = ""
    #: The next pull sends no `since`.
    discard_since: bool = False
    #: The contract says to discard `since` and snapshot: this pull asks again without it.
    snapshot_now: bool = False
    mode: str = ""
    revision: int | None = None
    rows: list[dict] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


def _malformed(what: str, since: int | None) -> _Answer:
    # A delta this box cannot read is not applied, and the next pull snapshots.
    return _Answer(failure=f"the console's answer was malformed: {what}",
                   discard_since=since is not None)


def _read(data: dict | None, since: int | None) -> _Answer:
    """A 200 body against the contract. Omitted is not empty: a missing `installations` or
    `removed` is a malformed body, never an empty list."""
    if data is None:
        return _malformed("it is not an object", since)
    revision = data.get("revision")
    if not _is_int(revision) or revision < 0:
        return _malformed("it has no `revision`", since)
    rows = data.get("installations")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return _malformed("it has no `installations` list", since)
    for row in rows:
        try:
            projects.installation_fields_from_catalog(row)
        except (ValueError, TypeError, AttributeError) as e:
            return _malformed(str(e) if isinstance(e, ValueError)
                              else "a row is not a catalog record", since)
    asked = "snapshot" if since is None else "delta"
    mode = data.get("mode")
    if mode != asked:
        return _malformed(f"it answered a {asked} pull with `mode` {mode!r}", since)
    if since is None:
        return _Answer(mode=mode, revision=revision, rows=rows)
    removed = data.get("removed")
    if not isinstance(removed, list) or not all(isinstance(i, str) and i for i in removed):
        return _malformed("a delta without `removed`", since)
    if revision < since:
        return _malformed(f"revision {revision} is behind the `since` {since} it answers", since)
    if revision > since and not rows and not removed:
        return _Answer(failure=f"the catalog moved from revision {since} to {revision} and the "
                               "delta showed nothing", discard_since=True, snapshot_now=True)
    return _Answer(mode=mode, revision=revision, rows=rows, removed=removed)


def _fetch(db: Session, since: int | None, transport: httpx.BaseTransport | None) -> _Answer:
    resp, why = _send(db, "GET", PATH, params=None if since is None else {"since": since},
                      transport=transport)
    if resp is None:
        return _Answer(failure=why)
    code = resp.status_code
    if code == 200:
        return _read(_body(resp), since)
    if code == 404:
        return _Answer(failure=NOT_SERVED)
    if code in _NO_ANSWER or code >= 500 or code < 400:
        return _Answer(failure=f"the console answered {code}")
    detail = _detail(resp)
    if code == 409 and detail == "unknown_revision" and since is not None:
        return _Answer(failure=f"the console does not remember revision {since}",
                       discard_since=True, snapshot_now=True)
    return _Answer(failure=f"the console refused the pull: {detail}")


def _this_box(db: Session) -> set[str]:
    link = db.get(SyncLink, "instance")
    return {i for i in ((link.instance_id, link.deployment_id) if link else ()) if i}


def _drop(db: Session, inst: Installation, me: set[str]) -> None:
    """The console no longer has this row. A row whose key this box holds stays, as a row the
    console holds no version of; any other cached row goes."""
    if inst.holder == "box" and inst.holder_deployment_id in me:
        inst.base_hash = None
    elif inst.local_copy:
        # The org's secret went with its row. The copy a person kept here is the only key.
        from app.services.registration import deployment_id
        inst.holder, inst.holder_deployment_id = "box", deployment_id(db)
        inst.local_copy, inst.base_hash = False, None
        inst.token_stop, inst.token_stopped_at = None, None
    else:
        db.delete(inst)


def _apply(db: Session, answer: _Answer) -> None:
    local = {m.cloud_project_id: m.local_project_id
             for m in db.scalars(select(SyncProject)) if m.cloud_project_id}
    kept = {projects.cache_catalog_row(db, row, local_projects=local).id for row in answer.rows}
    cached = select(Installation).where(Installation.base_hash.is_not(None))
    if answer.mode == "snapshot":
        gone = [i for i in db.scalars(cached) if i.id not in kept]
    else:
        gone = list(db.scalars(cached.where(Installation.id.in_(answer.removed)))) \
            if answer.removed else []
    me = _this_box(db)
    for inst in gone:
        _drop(db, inst, me)
    db.flush()


def pull_catalog(db: Session, *, transport: httpx.BaseTransport | None = None) -> dict:
    """Pull the catalog once and return `catalog_view`. Commits.

    Sends the revision the last pull applied as `since`; sends none (a snapshot) on the first
    pull, after a discarded `since`, and when the box is linked as another deployment than
    the one the cache was pulled with. `409 unknown_revision`, and a delta that moved the
    revision and showed nothing, discard `since` and snapshot in this same pull.
    """
    state = db.get(InstallationCatalog, CATALOG_ID)
    link = db.get(SyncLink, "instance")
    deployment = (link.deployment_id or "") if link else ""
    since = state.revision if state is not None and state.deployment == deployment else None
    answer = _fetch(db, since, transport)
    discard = answer.discard_since
    if answer.snapshot_now:
        answer = _fetch(db, None, transport)
    if not answer.failure:
        try:
            with db.begin_nested():
                _apply(db, answer)
        except Exception as e:  # noqa: BLE001 — a pull that cannot be stored keeps the cache
            log.exception("installations catalog: the pulled body could not be stored")
            answer = _Answer(failure=f"the pulled catalog could not be stored: {type(e).__name__}")
    state = db.get(InstallationCatalog, CATALOG_ID)
    if state is None:
        state = InstallationCatalog(id=CATALOG_ID)
        db.add(state)
    now = utcnow()
    if answer.failure:
        state.failure, state.failed_at = answer.failure, now
        if discard:
            state.revision = None
    else:
        state.revision, state.deployment = answer.revision, deployment
        state.pulled_at, state.failure, state.failed_at = now, "", None
    db.commit()
    return catalog_view(db)


def _linear_held_elsewhere(db: Session, inst: Installation) -> tuple[str, str] | None:
    """A `linear` row whose token another deployment holds offers no action here: the refusal
    code and sentence, before any request. None for every other row (GRPH-2882)."""
    from app.services import linear
    holder = linear.holding_deployment(db, inst)
    if holder is None:
        return None
    return linear.HELD_ELSEWHERE, linear.held_elsewhere_detail(holder)


def catalog_view(db: Session) -> dict:
    """The installations as the Settings page reads them, by shelf, with what the box knows.

    `catalog.state` is `known` only while the last pull succeeded. `unknown` names its
    `reason` and still carries every cached row: an empty shelf under `unknown` is not a claim
    that nothing is installed. `other` holds rows whose shelf is unknown or is one this
    version does not have.
    """
    state = db.get(InstallationCatalog, CATALOG_ID)
    if state is None or (state.pulled_at is None and not state.failure):
        known, reason = False, NEVER_PULLED
    else:
        known, reason = not state.failure, state.failure or None
    shelves: dict[str, list[dict]] = {shelf: [] for shelf in projects.SHELVES}
    other: list[dict] = []
    from app.services import linear
    for inst in projects.list_installations(db):
        # A `linear` row whose token another deployment holds is read-only here (GRPH-2882).
        view = linear.read_only_view(db, inst, projects.installation_view(inst))
        if inst.connector == "gitlab":
            # The service account's token as the page shows it: expiry and fingerprint, never
            # the token (GRPH-2859). None when this box holds no token for the row.
            view["gitlab"] = gitlab.account_view(db, inst.id)
        shelves.get(view["shelf"], other).append(view)
    # The existing Linear OAuth link is the tracker shelf's `linear` row (GRPH-2879), unless a
    # stored `linear` row this box holds already stands there. Derived on read; nothing calls
    # Linear. A row pulled from another deployment does not stand in for this box's own link:
    # after a new OAuth here this box is the holder, and the old row stays read-only until a
    # person removes it on the console (GRPH-2883).
    if not any(v["connector"] == "linear" and not v.get("held_elsewhere")
               for v in shelves["tracker"]):
        derived = linear.tracker_installation(db)
        if derived is not None:
            shelves["tracker"].append(derived)
    return {
        "catalog": {
            "state": "known" if known else projects.UNKNOWN,
            "reason": reason,
            "revision": state.revision if state else None,
            "pulled_at": projects.iso_utc(state.pulled_at) if state else None,
            "failed_at": projects.iso_utc(state.failed_at) if state else None,
        },
        "shelves": shelves,
        "other": other,
    }


# ---- the token pull -------------------------------------------------------------------------

@dataclass
class TokenResult:
    """One token call. `status` is `ok`, `refused` (a no, and `reason` is its code) or
    `unknown` (no answer; `reason` says why). The token is never in the repr or the log."""

    status: str
    reason: str | None = None
    detail: str | None = None
    token: str | None = field(default=None, repr=False)
    expires_at: str | None = None
    forge: str | None = None
    holder: str | None = None
    reset_at: str | None = None
    #: The org answered that it cannot mint. No further pull is made for this installation.
    org_secret_gone: bool = False
    #: `forge_token` only: the token came from the box's cache and no request was made.
    cached: bool = False


def _mint_origin_here(db: Session, inst: Installation, repo_name: str,
                      transport: httpx.BaseTransport | None) -> TokenResult:
    """This box holds the Origin App's key: it is the holder, so it mints, and the console is
    not asked (it would answer `holder_elsewhere`). Same grant rule as the console's."""
    if repo_name not in {g.repo_url for g in inst.grants}:
        return TokenResult(status="refused", reason="repo_not_granted",
                           detail=f"{repo_name} is not granted to installation {inst.id!r}")
    try:
        minted = origin_app.mint(db, installation_id=inst.id, transport=transport)
    except origin_app.OriginAppError as e:
        if e.code == origin_app.RATE_LIMITED:
            # The same answer the console gives for a holder inside a forge backoff: callers
            # make no Origin call for this installation before `reset_at`.
            reset_at = (e.reset_at.isoformat(timespec="seconds").replace("+00:00", "Z")
                        if e.reset_at else None)
            return TokenResult(status="refused", reason="rate_limited", detail=e.detail,
                               reset_at=reset_at, forge="origin", holder="box")
        unknown = e.code in (origin_app.UNREACHABLE, "origin_error")
        return TokenResult(status="unknown" if unknown else "refused",
                           reason=e.code, detail=e.detail, forge="origin", holder="box")
    return TokenResult(status="ok", token=minted.token,
                       expires_at=minted.expires_at.isoformat().replace("+00:00", "Z"),
                       forge="origin", holder="box")


def _mint_gitlab_here(db: Session, inst: Installation, repo_name: str,
                      transport: httpx.BaseTransport | None) -> TokenResult:
    """This box holds the GitLab service account's token: it mints a project access token
    with it, and the console is not asked (GRPH-2859). The token is handed out for 55 minutes
    and `gitlab.mint` records it so it is revoked at GitLab inside the hour."""
    if repo_name not in {g.repo_url for g in inst.grants}:
        return TokenResult(status="refused", reason="repo_not_granted",
                           detail=f"{repo_name} is not granted to installation {inst.id!r}")
    try:
        minted = gitlab.mint(db, installation_id=inst.id, repo_url=repo_name,
                             transport=transport)
    except gitlab.GitLabError as e:
        if e.code == gitlab.RATE_LIMITED:
            return TokenResult(status="refused", reason="rate_limited", detail=e.detail,
                               forge="gitlab", holder="box")
        unknown = e.code in (gitlab.UNREACHABLE, "gitlab_error")
        return TokenResult(status="unknown" if unknown else "refused",
                           reason=e.code, detail=e.detail, forge="gitlab", holder="box")
    return TokenResult(status="ok", token=minted.token,
                       expires_at=minted.expires_at.isoformat().replace("+00:00", "Z"),
                       forge="gitlab", holder="box")


def installation_token(db: Session, *, installation_id: str, repo: str,
                       transport: httpx.BaseTransport | None = None) -> TokenResult:
    """Ask the org to mint a short-lived token for `repo` (`host/owner/name`).

    Refuses before any request when the row's connector is not in `KNOWN_CONNECTORS` — the
    list in code, never a stored flag — and when the org already answered that its secret is
    gone. `org_secret_missing` and `unknown_installation` are stored on the row and committed
    here; every other refusal is returned as the console named it and changes nothing.

    An Origin installation whose App key this box holds is minted here (`origin_app.mint`):
    an `oit_` token, never the key, and no console call (GRPH-2864). A GitLab installation
    whose service-account token this box holds is minted here too (`gitlab.mint`): a project
    access token handed out for 55 minutes and revoked at GitLab inside the hour (GRPH-2859).
    """
    inst = db.get(Installation, installation_id)
    if inst is None:
        return TokenResult(status="refused", reason="not_installed",
                           detail=f"this box has no installation {installation_id!r}")
    elsewhere = _linear_held_elsewhere(db, inst)
    if elsewhere is not None:
        return TokenResult(status="refused", reason=elsewhere[0], detail=elsewhere[1])
    if inst.connector not in projects.KNOWN_CONNECTORS:
        return TokenResult(status="refused", reason="unsupported_connector",
                           detail=f"this version does not support the connector "
                                  f"{inst.connector!r}, so it makes no call for it")
    if inst.token_stop:
        return TokenResult(status="refused", reason=inst.token_stop, org_secret_gone=True,
                           detail=projects.ORG_SECRET_GONE)
    try:
        repo_name = projects.normalize_repo_url(repo)
    except ValueError as e:
        return TokenResult(status="refused", reason="invalid_repo", detail=str(e))
    if not repo_name:
        return TokenResult(status="refused", reason="invalid_repo",
                           detail="a token is for one repository, host/owner/name")
    if inst.connector == "origin" and origin_app.holds_key(db, inst.id):
        return _mint_origin_here(db, inst, repo_name, transport)
    if gitlab.box_is_holder(db, inst):
        # Only when this box is the named holder (GRPH-2862). A copy kept after the org became
        # the holder is not used: the org is asked, and its refusal (`gitlab_token_unavailable`
        # included) is the answer — never replaced with the stored service-account token.
        return _mint_gitlab_here(db, inst, repo_name, transport)
    resp, why = _send(db, "POST", f"{PATH}/{quote(inst.id, safe='')}/token",
                      json_body={"repo": repo_name}, transport=transport)
    if resp is None:
        return TokenResult(status="unknown", reason=why)
    code, data = resp.status_code, _body(resp) or {}
    if code == 200:
        token, expires_at = data.get("token"), data.get("expires_at")
        if not isinstance(token, str) or not token or not isinstance(expires_at, str):
            return TokenResult(status="unknown",
                               reason="the console answered without a token and its expiry")
        forge = data.get("forge")
        return TokenResult(status="ok", token=token, expires_at=expires_at,
                           forge=forge if isinstance(forge, str) else None)
    detail = _detail(resp)
    reset_at = data.get("reset_at")
    if code == 429 and detail == "rate_limited":
        # The contract's own refusal: the holder is inside a forge backoff until `reset_at`.
        return TokenResult(status="refused", reason=detail,
                           reset_at=reset_at if isinstance(reset_at, str) else None)
    if code in _NO_ANSWER or code >= 500 or code < 400:
        return TokenResult(status="unknown", reason=f"the console answered {code}")
    if detail in STOP_ANSWERS:
        inst.token_stop, inst.token_stopped_at = detail, utcnow()
        db.commit()
        return TokenResult(status="refused", reason=detail, org_secret_gone=True,
                           detail=projects.ORG_SECRET_GONE)
    holder = data.get("holder")
    return TokenResult(status="refused", reason=detail,
                       holder=holder if isinstance(holder, str) else None)


# ---- publishing, the credential transfer, unpublishing (GRPH-2852) --------------------------
#
# Each call is one request a person asked for. Nothing here retries by itself, and nothing here
# stores a secret: the credential call is the only request that carries one, and the caller
# owns the copy it sent (`CredentialResult.drop_local_copy` says when to delete it).

#: The two refusals of a publish that keep this box's change (contract, the catalog POST).
CONFLICTS = ("stale_base_hash", "unknown_parent")


@dataclass
class PublishResult:
    """One publish. `status` is `published`, `unchanged` (`stored: false`: the console already
    holds this version), `conflict` (`reason` is `stale_base_hash` or `unknown_parent`; the
    box kept its change), `refused` or `unknown` (no answer; nothing changed)."""

    status: str
    reason: str | None = None
    detail: str | None = None
    id: str | None = None
    base_hash: str | None = None
    current_hash: str | None = None
    revision: int | None = None


def _cloud_projects(db: Session) -> dict[str, str]:
    """This box's project id → the console's, for every project published to the console."""
    return {m.local_project_id: m.cloud_project_id
            for m in db.scalars(select(SyncProject)) if m.cloud_project_id}


def catalog_body(db: Session, inst: Installation) -> dict:
    """The catalog row this box would publish for `inst`, without `id` and the two hashes.

    Built from named fields only, so no secret can ride along. Grants name the console's
    project id; a grant pulled onto a console project this box does not have already names
    it. Raises `ValueError` naming a project of this box the console has not got."""
    cloud = _cloud_projects(db)
    grants = []
    for g in inst.grants:
        if g.project_id not in cloud and db.get(Project, g.project_id) is None:
            grants.append({"project": g.project_id, "repo": g.repo_url})
            continue
        if g.project_id not in cloud:
            raise ValueError(f"project {g.project_id!r} is not published to the console, so "
                             "a grant onto it cannot be published")
        grants.append({"project": cloud[g.project_id], "repo": g.repo_url})
    body = {
        "shelf": inst.shelf, "connector": inst.connector, "account": inst.account_label or "",
        "permissions": list(inst.permissions or []),
        "grants": sorted(grants, key=lambda g: (g["project"], g["repo"])),
        "holder": inst.holder, "fingerprint": inst.key_fingerprint,
    }
    if inst.holder == "box":
        body["holder_deployment"] = inst.holder_deployment_id
    if inst.holder == "org":
        body["local_copy"] = bool(inst.local_copy)
    return body


def row_hash(body: dict) -> str:
    """`base_hash` of a catalog row: the whole row (account, permissions, grants, holder,
    fingerprint, shelf and connector), canonical JSON, SHA-256. Any change to the row changes
    it; the permission list is hashed as a set, so its order alone is not a change."""
    canon = {**body, "permissions": sorted(body.get("permissions") or [])}
    raw = json.dumps(canon, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


def _children_of_installation() -> list:
    """Every column, on any table, with a foreign key to `installations.id`: the grants, the
    Origin App key, and whatever is added later. Read off the metadata, not kept as a list."""
    target = Installation.__table__.c.id
    return [col for table in Base.metadata.sorted_tables for col in table.columns
            if any(fk.column is target for fk in col.foreign_keys)]


def _rekey(db: Session, inst: Installation, new_id: str) -> Installation:
    """The console named the row on its first publish: the row takes that id. A primary key
    that other rows point at is not updated in place. The row is copied under the new id,
    every row that hangs off the old id is moved to the copy, and then the old row goes.

    The order matters: those foreign keys are `ON DELETE CASCADE`, so deleting the old row
    first would delete what points at it — the Origin App private key among them (GRPH-2852).
    """
    old_id = inst.id
    if new_id == old_id:
        return inst
    if db.get(Installation, new_id) is not None:
        raise ValueError(f"the console answered id {new_id!r}, which this box already has")
    copy = Installation(id=new_id, **{
        c: getattr(inst, c) for c in (
            "shelf", "connector", "account_label", "permissions", "key_fingerprint", "holder",
            "holder_deployment_id", "local_copy", "base_hash", "token_stop",
            "token_stopped_at", "publish_conflict", "publish_current_hash", "created_at")})
    db.add(copy)
    db.flush()
    children = _children_of_installation()
    # What the session already holds of those rows is stale after the move. A row keyed by
    # the installation id is another identity now, so it leaves the session; the rest reload.
    for obj in list(db.identity_map.values()):
        mapper = sa_inspect(obj).mapper
        for col in children:
            if mapper.local_table is not col.table:
                continue
            if getattr(obj, mapper.get_property_by_column(col).key) != old_id:
                continue
            if col.primary_key:
                db.expunge(obj)
            else:
                db.expire(obj)
            break
    for col in children:
        db.execute(col.table.update().where(col == old_id).values({col: new_id}))
    db.expire(inst)  # its grants are the copy's now: the delete below takes none with it
    db.delete(inst)
    db.flush()
    db.expire(copy)
    return copy


def publish_installation(db: Session, *, installation_id: str, over_current: bool = False,
                         transport: httpx.BaseTransport | None = None) -> PublishResult:
    """Publish or update one catalog row. Commits what the answer changed.

    `parent_hash` is the console version this box holds (`base_hash`), null when it holds
    none. `over_current` is a person choosing, after a `stale_base_hash`, to publish this
    box's change over the console's `current_hash`: the parent sent is that hash. A
    `stale_base_hash` or `unknown_parent` is stored on the row and changes nothing else:
    both versions stay as they are. Publishing does not change the holder.
    """
    inst = db.get(Installation, installation_id)
    if inst is None:
        return PublishResult(status="refused", reason="not_installed",
                             detail=f"this box has no installation {installation_id!r}")
    elsewhere = _linear_held_elsewhere(db, inst)
    if elsewhere is not None:
        return PublishResult(status="refused", reason=elsewhere[0], detail=elsewhere[1])
    if inst.connector not in projects.KNOWN_CONNECTORS:
        return PublishResult(status="refused", reason="unsupported_connector",
                             detail=f"{inst.connector!r} is {projects.UNSUPPORTED_LABEL}")
    if inst.shelf not in projects.SHELVES or inst.holder not in projects.HOLDERS:
        return PublishResult(status="refused", reason="incomplete_row",
                             detail="a published row needs a known shelf and holder")
    try:
        body = catalog_body(db, inst)
    except ValueError as e:
        return PublishResult(status="refused", reason="project_not_published", detail=str(e))
    if over_current:
        if inst.publish_conflict != "stale_base_hash" or not inst.publish_current_hash:
            return PublishResult(status="refused", reason="no_current_hash",
                                 detail="publishing over the console's version needs the "
                                        "current_hash a stale_base_hash named")
        parent = inst.publish_current_hash
    else:
        parent = inst.base_hash or None
    pushed = row_hash(body)
    first = inst.base_hash is None
    resp, why = _send(db, "POST", PATH, json_body={
        **body, "id": None if first else inst.id, "parent_hash": parent, "base_hash": pushed},
        transport=transport)
    if resp is None:
        return PublishResult(status="unknown", reason=why)
    code, data = resp.status_code, _body(resp) or {}
    if code == 200:
        new_id, revision = data.get("id"), data.get("revision")
        if first and (not isinstance(new_id, str) or not new_id):
            return PublishResult(status="unknown",
                                 reason="the console answered a first publish without an id")
        stored_hash = data.get("base_hash") if isinstance(data.get("base_hash"), str) else pushed
        if first:
            try:
                inst = _rekey(db, inst, new_id)
            except ValueError as e:
                db.rollback()
                return PublishResult(status="unknown", reason=str(e))
        inst.base_hash = stored_hash or pushed
        inst.publish_conflict, inst.publish_current_hash = None, None
        db.commit()
        return PublishResult(status="published" if data.get("stored") is not False
                             else "unchanged", id=inst.id, base_hash=inst.base_hash,
                             revision=revision if _is_int(revision) else None)
    if code in _NO_ANSWER or code >= 500 or code < 400:
        return PublishResult(status="unknown", reason=f"the console answered {code}")
    detail = _detail(resp)
    if code == 409 and detail in CONFLICTS:
        current = data.get("current_hash")
        inst.publish_conflict = detail
        inst.publish_current_hash = current if isinstance(current, str) and current else None
        db.commit()
        return PublishResult(status="conflict", reason=detail, id=inst.id,
                             base_hash=pushed, current_hash=inst.publish_current_hash,
                             detail="the console moved; this box kept its change and wrote "
                                    "over neither side" if detail == "stale_base_hash" else
                                    "the console never held the version this change was made "
                                    "from; this box kept its copy and will not push it again "
                                    "by itself")
    return PublishResult(status="refused", reason=detail, id=inst.id)


def discard_local_change(db: Session, *, installation_id: str) -> bool:
    """A person gives up this box's refused change: the conflict is cleared, and the next pull
    is a snapshot, which takes the console's row. False when there was no conflict. Commits.

    The snapshot is what makes the discard real. A pull made while the conflict stood skipped
    the console's row and still moved `revision` past it, so a delta from that revision would
    never carry the row again and the refused change would stay for good. Dropping the
    revision sends the next pull without `since`. Until that pull lands the row still shows
    this box's change; the conflict is gone, so nothing protects it from the pull."""
    inst = db.get(Installation, installation_id)
    if inst is None or not inst.publish_conflict:
        return False
    inst.publish_conflict, inst.publish_current_hash = None, None
    state = db.get(InstallationCatalog, CATALOG_ID)
    if state is not None:
        state.revision = None
    db.commit()
    return True


@dataclass
class CredentialResult:
    """One credential send. `status` is `landed` (the org holds the secret and `fingerprint`
    names it), `refused` (`reason` is the console's code; the stored secret is as it was) or
    `unknown` (no answer: retry with the same secret). `drop_local_copy` tells the caller to
    delete the copy it sent. The secret is never on this object."""

    status: str
    reason: str | None = None
    detail: str | None = None
    fingerprint: str | None = None
    rotation: bool = False
    drop_local_copy: bool = False


def transfer_credential(db: Session, *, installation_id: str, secret: str,
                        local_copy: bool = False,
                        transport: httpx.BaseTransport | None = None) -> CredentialResult:
    """Send the secret this box holds to the org: the transfer, or a rotation.

    It is a rotation only once this box has stored the org's fingerprint, and then the body
    carries that fingerprint. Before that every send is the transfer (or its retry, including
    a person starting it again), and it carries no fingerprint: a `holder_set` answer to it
    has landed, and its fingerprint is kept. A `holder_set` to a rotation has not landed and
    changes nothing. On landing the holder is the org and `local_copy` is recorded. Commits.
    """
    inst = db.get(Installation, installation_id)
    if inst is None:
        return CredentialResult(status="refused", reason="not_installed",
                                detail=f"this box has no installation {installation_id!r}")
    if inst.connector not in projects.KNOWN_CONNECTORS:
        return CredentialResult(status="refused", reason="unsupported_connector",
                                detail=f"{inst.connector!r} is {projects.UNSUPPORTED_LABEL}")
    if inst.connector == "linear":
        return CredentialResult(status="refused", reason="linear_credential_stays_on_box",
                                detail="the Linear token stays on the box that completed OAuth")
    if inst.base_hash is None:
        return CredentialResult(status="refused", reason="not_published",
                                detail="publish the installation before transferring its key")
    if not isinstance(secret, str) or not secret:
        return CredentialResult(status="refused", reason="no_secret",
                                detail="the credential call sends the secret this box holds")
    held = inst.key_fingerprint if inst.holder == "org" else None
    body = {"secret": secret}
    if held:
        body["fingerprint"] = held
    resp, why = _send(db, "POST", f"{PATH}/{quote(inst.id, safe='')}/credential",
                      json_body=body, transport=transport)
    if resp is None:
        return CredentialResult(status="unknown", reason=why, rotation=bool(held))
    code, data = resp.status_code, _body(resp) or {}
    fingerprint = data.get("fingerprint")
    fingerprint = fingerprint if isinstance(fingerprint, str) and fingerprint else None
    detail = _detail(resp) if code != 200 else ""
    landed = (code == 200 or (code == 409 and detail == "holder_set" and not held))
    if landed:
        if fingerprint is None:
            return CredentialResult(status="unknown", rotation=bool(held),
                                    reason="the console answered without a fingerprint")
        inst.key_fingerprint, inst.holder, inst.holder_deployment_id = fingerprint, "org", None
        inst.local_copy = bool(local_copy)
        inst.token_stop, inst.token_stopped_at = None, None
        db.commit()
        return CredentialResult(status="landed", fingerprint=fingerprint, rotation=bool(held),
                                drop_local_copy=not local_copy,
                                reason=None if code == 200 else "holder_set")
    if code in _NO_ANSWER or code >= 500 or code < 400:
        return CredentialResult(status="unknown", reason=f"the console answered {code}",
                                rotation=bool(held))
    return CredentialResult(
        status="refused", reason=detail, rotation=bool(held), fingerprint=fingerprint,
        detail="the fingerprint sent is not the org's current one; the stored secret is "
               "unchanged" if detail == "holder_set" else None)


@dataclass
class UnpublishResult:
    """One unpublish. `status` is `deleted`, `refused` or `unknown` (no answer)."""

    status: str
    reason: str | None = None
    detail: str | None = None
    revision: int | None = None


def unpublish_installation(db: Session, *, installation_id: str,
                           transport: httpx.BaseTransport | None = None) -> UnpublishResult:
    """Remove the catalog row and the org-held secret. A key this box still holds stays, as a
    row the console holds no version of. A `404 unknown_installation` is a row already gone.
    Commits."""
    inst = db.get(Installation, installation_id)
    if inst is None:
        return UnpublishResult(status="refused", reason="not_installed",
                               detail=f"this box has no installation {installation_id!r}")
    elsewhere = _linear_held_elsewhere(db, inst)
    if elsewhere is not None:
        return UnpublishResult(status="refused", reason=elsewhere[0], detail=elsewhere[1])
    if inst.base_hash is None:
        return UnpublishResult(status="refused", reason="not_published",
                               detail="the console holds no version of this installation")
    resp, why = _send(db, "DELETE", f"{PATH}/{quote(inst.id, safe='')}", transport=transport)
    if resp is None:
        return UnpublishResult(status="unknown", reason=why)
    code, data = resp.status_code, _body(resp) or {}
    if code == 200 or (code == 404 and _detail(resp) == "unknown_installation"):
        inst.publish_conflict, inst.publish_current_hash = None, None
        _drop(db, inst, _this_box(db))
        db.commit()
        revision = data.get("revision")
        return UnpublishResult(status="deleted",
                               revision=revision if _is_int(revision) else None)
    if code in _NO_ANSWER or code >= 500 or code < 400:
        return UnpublishResult(status="unknown", reason=f"the console answered {code}")
    return UnpublishResult(status="refused", reason=_detail(resp))


def release_on_unlink(db: Session) -> dict:
    """Unlinking the deployment: the org's record stays where it is, and this box lets go of
    what the org gave it. Every cached token of a row the org holds is dropped: the org minted
    it. A row the org holds goes, unless `local_copy` is set: then the copy a person kept is
    the only key here, so the row becomes box-held (its org-minted tokens still go, and the
    next call mints with the kept key). A row this box holds stays as it is, with the tokens
    this box minted for it. Nothing is sent to the console. Does not commit; the caller's
    request does."""
    from app.services.registration import deployment_id
    here = deployment_id(db)  # read once, before anything is pending: it may flush
    dropped = kept = tokens = 0
    for inst in list(db.scalars(select(Installation).where(Installation.holder == "org"))):
        for t in list(db.scalars(select(InstallationToken).where(
                InstallationToken.installation_id == inst.id))):
            db.delete(t)
            tokens += 1
        db.flush()
        if inst.local_copy:
            inst.holder, inst.holder_deployment_id = "box", here
            inst.local_copy = False
            inst.token_stop, inst.token_stopped_at = None, None
            kept += 1
        else:
            db.delete(inst)
            dropped += 1
    db.flush()
    return {"tokens_dropped": tokens, "rows_dropped": dropped, "keys_kept": kept}


# ---- the on-demand token cache (GRPH-2870) ---------------------------------------------------

def _expiry(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _aware(when: datetime) -> datetime:
    # SQLite hands a timezone column back naive; it was written as UTC.
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def forge_token(db: Session, *, installation_id: str, repo: str, now: datetime | None = None,
                transport: httpx.BaseTransport | None = None) -> TokenResult:
    """A token for one forge call on `repo`, minted only when the box has none that is live.

    The same on-demand rule for every forge — GitHub, GitLab and Origin: the box mints when
    its cached token for this installation and repository is missing or past `expires_at`,
    and reuses it otherwise. There is no refresh timer. The token a call started with is the
    caller's to keep; a later mint replaces only the cache. So a drain that outlives one
    token (Origin's last 15 minutes) does not abort — its next call here mints a new one.

    Every refusal `installation_token` makes before a request (no row, a connector this box
    does not know, an org secret that is gone, a repository that is not `host/owner/name`) is
    made here first, so a stopped installation never hands out a cached token. A minted token
    whose expiry this box cannot read is returned and not cached.
    """
    now = _aware(now or utcnow())
    inst = db.get(Installation, installation_id)
    try:
        repo_name = projects.normalize_repo_url(repo)
    except ValueError:
        repo_name = ""
    refused_first = (inst is None or inst.connector not in projects.KNOWN_CONNECTORS
                     or inst.token_stop or not repo_name
                     or _linear_held_elsewhere(db, inst) is not None)
    if not refused_first and ((inst.connector == "origin" and origin_app.holds_key(db, inst.id))
                              or gitlab.box_is_holder(db, inst)):
        # The box is the holder: its own grant rule is a refusal before any request too.
        refused_first = repo_name not in {g.repo_url for g in inst.grants}
    if refused_first:
        return installation_token(db, installation_id=installation_id, repo=repo,
                                  transport=transport)
    row = _cached(db, inst.id, repo_name)
    if row is not None and _aware(row.expires_at) > now:
        held = secret_store.decrypt(row.token)
        if held:  # unreadable (a rotated SECRET_ENCRYPTION_KEY) is a missing cache: mint
            return TokenResult(status="ok", token=held,
                               expires_at=_aware(row.expires_at).isoformat(), forge=row.forge,
                               cached=True)
    out = installation_token(db, installation_id=installation_id, repo=repo,
                             transport=transport)
    if out.status != "ok":
        return out
    expires = _expiry(out.expires_at)
    if expires is None or expires <= now:
        log.info("installations token for %s: expiry unreadable or past, not cached", inst.id)
        return out
    sealed = secret_store.encrypt(out.token)
    for _ in range(2):
        row = _cached(db, inst.id, repo_name)
        if row is not None:
            row.token, row.forge, row.expires_at, row.minted_at = sealed, out.forge, expires, now
            break
        try:
            with db.begin_nested():
                db.add(InstallationToken(installation_id=inst.id, repo=repo_name, token=sealed,
                                         forge=out.forge, expires_at=expires, minted_at=now))
            break
        except IntegrityError:
            # Two calls minted with an empty cache. Both tokens are valid and neither call
            # waited; the cache keeps whichever arrives last, so read the row and overwrite.
            continue
    db.commit()
    return out


def _cached(db: Session, installation_id: str, repo_name: str) -> InstallationToken | None:
    return db.scalar(select(InstallationToken).where(
        InstallationToken.installation_id == installation_id,
        InstallationToken.repo == repo_name))


def forget_token(db: Session, *, installation_id: str, repo: str) -> bool:
    """Drop the cached token for one installation and repository, so the next `forge_token`
    call mints. For a caller whose forge answered 401 to a token the cache still calls live
    (revoked, or a key that was replaced): without this the dead token would be handed out
    until `expires_at`. Returns whether a row was dropped. Commits."""
    try:
        repo_name = projects.normalize_repo_url(repo)
    except ValueError:
        return False
    row = _cached(db, installation_id, repo_name) if repo_name else None
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True
