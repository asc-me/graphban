from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import Refused
from app.mcp_server import manifest_tool_count
from app.models import ApiKey, Prd, Project, User
from app.schemas import (
    ApiKeyAdoptConfirmOut,
    ApiKeyAdoptFailedIn,
    ApiKeyAdoptIn,
    ApiKeyAdoptOut,
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyOut,
    ApiKeyRotate,
)
from app.security import authz
from app.security.apikey import (
    SESSION_ORIGINS,
    SETUP_ORIGINS,
    AdoptionRefused,
    RenewRefused,
    adopt_key,
    generate_api_key,
    is_unowned,
    live_setup_key,
    mark_revoked,
    renew_idle_key,
    report_adoption_failure,
    revoke_lapsed_keys,
)
from app.security.deps import get_agent_key, get_current_user
from app.services import events as events_svc
from app.services import keys as keys_svc

router = APIRouter(prefix="/api-keys", tags=["api-keys"])


def _out(row: ApiKey) -> ApiKeyOut:
    """A key as the registry shows it, with the size of the manifest it is actually shipped —
    computed here rather than stored, so a change to what is core is reflected on every
    existing key the moment it deploys."""
    out = ApiKeyOut.model_validate(row)
    out.tool_count = manifest_tool_count(row)
    out.unowned = is_unowned(row)
    return out


@router.get("", response_model=list[ApiKeyOut])
def list_keys(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # GRPH-2722: a key that lapsed for want of use is revoked before it is listed, so a
    # key nothing calls any more does not keep reading as live under "No owner".
    revoke_lapsed_keys(db, user.id)
    return [_out(row) for row in db.scalars(select(ApiKey).where(
        ApiKey.user_id == user.id, ApiKey.arbiter_watcher.is_(False)))]


@router.post("/adopt", response_model=ApiKeyAdoptOut)
def adopt(body: ApiKeyAdoptIn, request: Request, db: Session = Depends(get_db),
          user: User = Depends(get_current_user)):
    """Swap a key minted before owners for one owned by the caller's session (GRPH-2722).

    gban and gbfleet call this with the key from the machine's key file. The old key stays
    live: the successor's first successful call (`/adopt/confirm`) marks it superseded, and
    it is revoked once nothing has used it for the idle window (GRPH-2812).
    `owned` means the key already has an owner and nothing was minted."""
    try:
        out = adopt_key(db, user_id=user.id, session_id=getattr(request.state, "session_id", None),
                        raw=body.key)
    except AdoptionRefused as exc:
        raise HTTPException(exc.status, exc.reason)
    if out["state"] == "minted":
        events_svc.record_user(db, user, action="adopt_api_key", target_type="api_key",
                               target_id=out["adopts_key_id"], project_id=None,
                               meta={"successor_id": out["id"]})
    return out


@router.post("/adopt/failed", response_model=ApiKeyOut)
def adopt_failed(body: ApiKeyAdoptFailedIn, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Record why an adoption failed on the OLD key, so the keys page marks it 'adoption
    failing' with the last error. No retry follows: the next run tries again."""
    try:
        row = report_adoption_failure(db, user_id=user.id, raw=body.key, error=body.error)
    except AdoptionRefused as exc:
        raise HTTPException(exc.status, exc.reason)
    return _out(row)


@router.post("/adopt/confirm", response_model=ApiKeyAdoptConfirmOut)
def adopt_confirm(key: ApiKey = Depends(get_agent_key)):
    """Called WITH the successor key: its first successful call, which supersedes the key it
    adopts (`verify_api_key` did that before this body ran). The old key keeps working while
    another machine still uses it. gban writes the new key into the key file only after this
    answers."""
    return {"id": key.id, "adopted": key.adopts_key_id}


def _assign_owner(body: ApiKeyCreate, db: Session, user: User, request: Request,
                  project_id: str | None) -> tuple[str, str, str | None]:
    """`(owner_kind, owner_id, session_id)` for a key minted on this request."""
    sid = getattr(request.state, "session_id", None)
    if body.origin in SESSION_ORIGINS:
        if not sid:
            raise HTTPException(422, "a session-owned key needs a signed-in session")
        return "session", sid, sid
    if body.owner == "org":
        if not project_id:
            raise HTTPException(422, "an org-owned key must target one project")
        project = db.get(Project, project_id)
        if project is None or not project.org_id:
            raise HTTPException(422, "an org-owned key needs a project that belongs to an org")
        authz.require_org_admin(db, user.id, project.org_id)
        return "org", project.org_id, None
    return "person", user.id, None


@router.post("", response_model=ApiKeyCreated, status_code=201)
def create_key(body: ApiKeyCreate, request: Request, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    prd = None
    if body.prd_id is not None:
        # A key limited to one PRD (GRPH-1973): one per drain, so a leaked one cannot claim
        # other work. 404 for a PRD the caller cannot see, the same existence-hiding answer
        # `require_writable` gives, and every refusal here comes before anything is minted.
        stored = keys_svc.resolve_prd(db, body.prd_id)
        prd = db.get(Prd, stored) if stored else None
        if prd is None or not authz.can_read(db, user.id, prd.project_id):
            raise HTTPException(404, f"prd not found: {body.prd_id!r}")
        if body.project_id is not None and body.project_id != prd.project_id:
            raise HTTPException(
                422, f"prd {body.prd_id!r} is not in project {body.project_id!r}")
        # Claiming is a write, so the minter must be able to write the PRD's project; the key
        # never out-ranks them (design philosophy §2).
        authz.require_writable(db, user.id, prd.project_id)
        # Pinned to the PRD's project, so no `project_id` argument can take it elsewhere.
        body.project_id = prd.project_id
    if body.project_id is not None:
        if db.get(Project, body.project_id) is None:
            raise HTTPException(404, "project not found")
        # A key inherits its power from its owner's memberships; minting one for a
        # project the owner can't read would only produce a dead key.
        authz.require_readable(db, user.id, body.project_id)
    if "sync" in body.scopes or "gate" in body.scopes:
        # A sync credential MUST pin to one project (AL-219 D6). Left global, the
        # `key_sync_ids` fallback would resolve the ingest target to EVERY project its
        # owner can write — so one leaked key distributed to a Cursor Team could push a
        # code graph into all of them. Pinning is the blast radius.
        #
        # Gate keys get the same treatment (GRPH-580). `key_gate_ids` falls back to every
        # writable project when `project_id` is null, so one leaked CI secret would attest
        # completions across all of them. Sync already refused to be global for this
        # reason; gate was not given the same rule.
        kind = "gate" if "gate" in body.scopes else "sync"
        if body.project_id is None:
            raise HTTPException(422, f"a {kind!r} credential must target one project")
        # Ingest / attestation writes; require_readable above is not enough. Without this
        # a key minted on a read-only project mints fine and then 403s at use time.
        authz.require_writable(db, user.id, body.project_id)
    # A PRD-limited key is a drain's key, so it carries the fleet tools.
    tiers = (list(dict.fromkeys([*body.tool_tiers, "fleet"])) if prd is not None
             else body.tool_tiers)
    owner_kind, owner_id, session_id = _assign_owner(
        body, db, user, request, body.project_id)
    replaced = None
    if body.origin in SETUP_ORIGINS and session_id:
        replaced = live_setup_key(db, session_id, body.project_id)
    row, plaintext = generate_api_key(
        db, user.id, body.name, body.scopes, body.project_id, body.expires_in_days,
        tool_tiers=tiers, origin=body.origin, commit=False,
        owner_kind=owner_kind, owner_id=owner_id, session_id=session_id,
    )
    row.prd_id = prd.id if prd is not None else None
    if replaced is not None:
        # A second `gban setup` on this machine replaces the session's live key
        # rather than leaving two beside each other (GRPH-P137 Key owners §6).
        mark_revoked(replaced, "adoption", successor_id=row.id)
    db.commit()
    db.refresh(row)
    events_svc.record_user(db, user, action="create_api_key", target_type="api_key",
                           target_id=row.id, project_id=row.project_id,
                           meta={"name": row.name, "scopes": row.scopes,
                                 "tool_tiers": row.tool_tiers, "prd_id": row.prd_id})
    out = ApiKeyCreated.model_validate({**_out(row).model_dump(), "plaintext": plaintext})
    return out


class ApiKeyRenew(BaseModel):
    """The idled-out key's plaintext. The holder has nothing else: it never knew the id."""

    key: str


RENEW_RULE = "keys.renew_only_an_idled_out_key"


@router.post("/renew", response_model=ApiKeyCreated, status_code=201)
def renew_key(body: ApiKeyRenew, request: Request, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """Renew an idled-out agent key from this machine's session (GRPH-P137).

    `gban` and `gbfleet` call this when a call is refused with `revoked_act: idle`, write
    the new key where the old one was, and carry on. The box links the old key to the new
    (`successor_id`), so the chain is the audit trail. Never rotates a live key.
    """
    try:
        old, row, plaintext = renew_idle_key(
            db, user, getattr(request.state, "session_id", None), body.key)
    except RenewRefused as exc:
        db.rollback()
        if exc.status == 409:
            raise Refused(409, exc.message, rule_id=RENEW_RULE) from None
        raise HTTPException(exc.status, exc.message) from None
    db.commit()
    db.refresh(row)
    events_svc.record_user(db, user, action="renew_api_key", target_type="api_key",
                           target_id=old.id, project_id=row.project_id,
                           meta={"name": row.name, "new_id": row.id,
                                 "session_id": row.session_id})
    return ApiKeyCreated.model_validate({**_out(row).model_dump(), "plaintext": plaintext})


@router.delete("/{key_id}", status_code=204)
def revoke_key(key_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Revoke a credential. SOFT — the row stays and `revoked` is set (GRPH-788).

    This deleted the row until a key that had ever been USED became undeletable. PRD-38 added
    `agent_calls.api_key_id` as a NOT NULL foreign key with no `ondelete`, so `db.delete`
    raised `IntegrityError` on commit and the route 500'd — for every key with call history,
    which is every key worth revoking. An unused key deleted fine, so the failure arrived
    exactly backwards, and the Settings trash button reported nothing at all.

    Soft is the right answer rather than a cascade, and the codebase had already decided so
    twice: `end_wave` and `revoke-expired` both set this flag, and `verify_api_key` refuses a
    revoked key outright, so this is a real revocation and not a cosmetic one. Keeping the row
    also keeps the telemetry the foreign key exists to protect — a deletion would have to
    orphan or destroy the call history that answers "what did this credential do".

    Idempotent: revoking an already-revoked key succeeds and records the event again, because
    the caller asked for a state and that state is what it gets.
    """
    row = db.get(ApiKey, key_id)
    if row is None or row.user_id != user.id or row.arbiter_watcher:
        raise HTTPException(404, "key not found")  # a watcher key is revoked in settings
    project_id, name = row.project_id, row.name
    mark_revoked(row, "person", user_id=user.id)
    db.commit()
    # GRPH-2632 (P134 owner decision 7): a revoked drain credential takes its outstanding
    # GitHub installation tokens with it, so a lost host's token dies at once.
    from app.services import drains as drains_svc

    tokens = drains_svc.revoke_github_tokens_for_key(db, key_id)
    events_svc.record_user(db, user, action="revoke_api_key", target_type="api_key",
                           target_id=key_id, project_id=project_id,
                           meta={"name": name, "github_tokens_revoked": tokens["revoked"],
                                 "github_token_revoke_problems": tokens["problems"]})


ROTATE_RULE = "keys.rotate_only_where_it_replaces"
_RERUN = {"gban_setup": "gban setup", "gban_swamp_setup": "gban swamp setup --replace"}


@router.post("/{key_id}/rotate", response_model=ApiKeyCreated, status_code=201)
def rotate_key(key_id: str, body: ApiKeyRotate, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    """Replace a credential with an identical one and revoke the old, in ONE transaction.

    The replacement is flushed, the old row is marked revoked, and a single commit publishes
    both — so a failure between them leaves neither change behind. The browser never builds
    this out of create plus the soft delete, which could strand a user with no working key.
    """
    old = db.get(ApiKey, key_id)
    if old is None or old.user_id != user.id or old.arbiter_watcher:
        raise HTTPException(404, "key not found")
    if old.revoked:
        raise Refused(409, "key is already revoked", rule_id=ROTATE_RULE)
    if "sync" in (old.scopes or []):
        raise Refused(409, "a link credential is relinked, not rotated", rule_id=ROTATE_RULE)
    if old.fleet_wave:
        raise Refused(409, "a fleet wave key is not rotated; end the wave instead", rule_id=ROTATE_RULE)
    if old.origin in _RERUN:
        raise Refused(409, f"this key was minted by `{_RERUN[old.origin]}`; rerun that command",
                      rule_id=ROTATE_RULE)
    if old.project_id is not None:
        # Same guards as create: a user who lost access must not rotate into a dead key.
        authz.require_readable(db, user.id, old.project_id)
        if "gate" in (old.scopes or []):
            authz.require_writable(db, user.id, old.project_id)
    try:
        row, plaintext = generate_api_key(
            db, user.id, old.name, list(old.scopes or []), old.project_id, body.expires_in_days,
            tool_tiers=list(old.tool_tiers) if old.tool_tiers else None, origin=old.origin,
            roles=list(old.roles or []), posture=old.posture, commit=False,
            owner_kind=old.owner_kind, owner_id=old.owner_id, session_id=old.session_id)
        row.prd_id = old.prd_id  # GRPH-1973: a replacement keeps the old key's PRD bound
        mark_revoked(old, "person", user_id=user.id, successor_id=row.id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    # GRPH-2632: the old credential is revoked, so its outstanding GitHub tokens go with it.
    from app.services import drains as drains_svc

    drains_svc.revoke_github_tokens_for_key(db, old.id)
    db.refresh(row)
    events_svc.record_user(db, user, action="rotate_api_key", target_type="api_key",
                           target_id=old.id, project_id=row.project_id,
                           meta={"name": row.name, "new_id": row.id})
    return ApiKeyCreated.model_validate({**_out(row).model_dump(), "plaintext": plaintext})
