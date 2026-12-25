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
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    Installation,
    InstallationCatalog,
    InstallationToken,
    SyncLink,
    SyncProject,
    utcnow,
)
from app.security import secrets as secret_store
from app.services import origin_app, projects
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
    for inst in projects.list_installations(db):
        view = projects.installation_view(inst)
        shelves.get(view["shelf"], other).append(view)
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


def installation_token(db: Session, *, installation_id: str, repo: str,
                       transport: httpx.BaseTransport | None = None) -> TokenResult:
    """Ask the org to mint a short-lived token for `repo` (`host/owner/name`).

    Refuses before any request when the row's connector is not in `KNOWN_CONNECTORS` — the
    list in code, never a stored flag — and when the org already answered that its secret is
    gone. `org_secret_missing` and `unknown_installation` are stored on the row and committed
    here; every other refusal is returned as the console named it and changes nothing.

    An Origin installation whose App key this box holds is minted here (`origin_app.mint`):
    an `oit_` token, never the key, and no console call (GRPH-2864).
    """
    inst = db.get(Installation, installation_id)
    if inst is None:
        return TokenResult(status="refused", reason="not_installed",
                           detail=f"this box has no installation {installation_id!r}")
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
                     or inst.token_stop or not repo_name)
    if not refused_first and inst.connector == "origin" and origin_app.holds_key(db, inst.id):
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
