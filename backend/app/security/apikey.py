"""Scoped API keys for agent / MCP authentication.

Keys look like `<prefix>_sk_<40 hex>`. Only the SHA-256 hash is stored; the plaintext is
shown to the user exactly once at creation.

The product rename (AgentLedger → Graphban) moves the prefix, so verification accepts
**every prefix this product has ever minted** while creation uses exactly one. A key is
matched by the hash of its full plaintext, so the prefix is only a routing hint — but the
`startswith` gate is what stops an unrelated bearer token from being hashed and looked up,
so it has to know the full set.

Order matters for the cut-over: this accept-both change must be deployed to every
instance BEFORE `MINT_PREFIX` moves, or a credential minted by one instance is rejected
by another. The self-host and the hosted tenant sync to each other with exactly such a
key (AL-262 / AL-263).
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
import uuid
from datetime import timedelta, timezone

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.models import (
    ApiKey,
    Membership,
    Organization,
    OrgMembership,
    Project,
    User,
    utcnow,
)
from app.models import Session as SessionRow

# Every prefix this product has ever issued. NOTHING is ever removed from this tuple:
# keys are long-lived, stored only as a hash, and cannot be rewritten in place.
ACCEPTED_PREFIXES = ("gb_sk_", "al_sk_")

# The one used for new keys. Moved to gb_sk_ in AL-263, once AL-262 (accept-both) was
# confirmed live on both the self-host and the hosted tenant. Existing al_sk_ keys keep
# working forever — only the hash is stored, so nothing needs re-issuing.
MINT_PREFIX = "gb_sk_"

# Back-compat alias: `KEY_PREFIX` was the single source of truth before the rename.
KEY_PREFIX = MINT_PREFIX

#: Surfaces whose mint is owned by the sign-in that made it (GRPH-P137 Key owners §1).
SESSION_ORIGINS = ("gban_setup", "gban_swamp_setup", "fleet")
#: The one setup origin that must not leave two live keys for the same session+project.
SETUP_ORIGINS = ("gban_setup", "gban_swamp_setup")
OWNER_KINDS = ("session", "person", "org")
REVOKE_ACTS = ("sign_out", "idle", "adoption", "owner_ending", "person")


def is_api_key(raw: str) -> bool:
    """Does this look like one of our keys? Used by the Bearer sniff in security/deps."""
    return bool(raw) and raw.startswith(ACCEPTED_PREFIXES)


def _hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def generate_api_key(
    db: Session,
    user_id: str,
    name: str,
    scopes: list[str] | None = None,
    project_id: str | None = None,
    expires_in_days: int | None = None,
    tool_tiers: list[str] | None = None,
    origin: str | None = None,
    roles: list[str] | None = None,
    posture: str | None = None,
    commit: bool = True,
    owner_kind: str | None = None,
    owner_id: str | None = None,
    session_id: str | None = None,
) -> tuple[ApiKey, str]:
    """Create a key row and return (row, plaintext). Plaintext is not persisted.

    `project_id` scopes the key to one project (agent writes target it by default);
    None makes a global key. `expires_in_days` sets an optional lifetime; None =
    non-expiring. `origin` records which surface minted it (NULL = unknown). `commit=False`
    flushes instead, so a caller (the rotate route) can finish a larger transaction.

    `owner_kind` / `owner_id` record who the key belongs to (GRPH-2720). Direct callers
    that omit them mint an unowned key, which still authenticates — those are the keys
    GRPH-2722 adopts. HTTP mint paths always pass an owner.
    """
    if owner_kind is not None and owner_kind not in OWNER_KINDS:
        raise ValueError(f"owner_kind must be one of: {', '.join(OWNER_KINDS)}")
    if owner_kind == "session":
        session_id = session_id or owner_id
        owner_id = owner_id or session_id
    raw = MINT_PREFIX + secrets.token_hex(20)
    row = ApiKey(
        id=str(uuid.uuid4()),
        user_id=user_id,
        project_id=project_id,
        name=name,
        prefix=raw[: len(MINT_PREFIX) + 4],  # display fragment, e.g. gb_sk_ab12
        hashed_key=_hash_key(raw),
        scopes=scopes or ["read", "write"],
        # `or None` rather than `or []`: an empty list and NULL both mean core-only, and
        # storing one shape keeps a hand-minted key indistinguishable from a migrated one.
        tool_tiers=list(tool_tiers) if tool_tiers else None,
        expires_at=utcnow() + timedelta(days=expires_in_days) if expires_in_days else None,
        origin=origin,
        posture=posture,
        owner_kind=owner_kind,
        owner_id=owner_id,
        session_id=session_id,
    )
    if roles is not None:
        row.roles = list(roles)
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row, raw


def mark_revoked(row: ApiKey, act: str, *, user_id: str | None = None,
                 successor_id: str | None = None) -> None:
    """Record the single act that revoked this key. The first act wins: a later
    revoke of an already-dead key does not rewrite history."""
    if act not in REVOKE_ACTS:
        raise ValueError(f"revoked_act must be one of: {', '.join(REVOKE_ACTS)}")
    if row.revoked:
        if successor_id and not row.successor_id:
            row.successor_id = successor_id
        return
    row.revoked = True
    row.revoked_act = act
    row.revoked_at = utcnow()
    if act == "person":
        row.revoked_by_user_id = user_id
    if successor_id:
        row.successor_id = successor_id


def _session_owner_id(row: ApiKey) -> str | None:
    if row.owner_kind == "session":
        return row.owner_id or row.session_id
    if row.owner_kind is None and row.session_id:
        # GRPH-2719 linked keys to sessions before owners shipped; that link is
        # ownership for the lookup even when owner_kind was never written.
        return row.session_id
    return None


def _key_with_owner_facts(db: Session, criterion) -> tuple | None:
    """The key row plus every fact its owner's validity needs, in ONE joined read
    (GRPH-P137 "one join", GRPH-2781): the owning session and the freshest `last_used`
    of its live keys, the person or org owner, and the membership that keeps a person
    key alive. Each join is gated on the owner kind and matches at most one row (primary
    keys, or the (user, project) / (org, user) unique constraints), so the read returns
    one row per key. `nullif(…, "")` mirrors the Python truthiness the verdict applies.
    """
    from app.services import sessions as sessions_svc

    live = aliased(ApiKey)
    key_last = (
        select(func.max(live.last_used))
        .where(live.session_id == SessionRow.id, *sessions_svc._live_key_filter(live))
        .correlate(SessionRow)
        .scalar_subquery()
    )
    uid = func.coalesce(func.nullif(ApiKey.owner_id, ""), ApiKey.user_id)
    sid = case(
        (ApiKey.owner_kind == "session",
         func.coalesce(func.nullif(ApiKey.owner_id, ""), ApiKey.session_id)),
        (ApiKey.owner_kind.is_(None), ApiKey.session_id),
        else_=None,
    )
    person = ApiKey.owner_kind == "person"
    stmt = (
        select(ApiKey, SessionRow, key_last, User, Project,
               OrgMembership.id, Membership.id, Organization)
        .outerjoin(SessionRow, SessionRow.id == sid)
        .outerjoin(User, and_(person, User.id == uid))
        .outerjoin(Project, and_(person, Project.id == ApiKey.project_id))
        .outerjoin(OrgMembership, and_(
            person, func.nullif(Project.org_id, "").isnot(None),
            OrgMembership.org_id == Project.org_id, OrgMembership.user_id == uid))
        .outerjoin(Membership, and_(
            person, func.nullif(ApiKey.project_id, "").isnot(None),
            or_(Project.id.is_(None), func.nullif(Project.org_id, "").is_(None)),
            Membership.project_id == ApiKey.project_id, Membership.user_id == uid,
            Membership.access != "none"))
        .outerjoin(Organization, and_(
            ApiKey.owner_kind == "org", Organization.id == ApiKey.owner_id))
        .where(criterion)
    )
    return db.execute(stmt).one_or_none()


def _owner_verdict(facts: tuple) -> tuple[bool, str | None]:
    """The owner-validity decision, pure over the facts `_key_with_owner_facts` reads.

    Unowned keys (minted before owners) stay alive here; GRPH-2722 is their idle window.
    """
    from app.services import sessions as sessions_svc

    row, ses, key_last, user, project, seat_id, membership_id, org = facts
    if _session_owner_id(row):
        if ses is None or ses.revoked_at is not None:
            return False, "sign_out"
        activity = sessions_svc.activity_from(ses, key_last)
        if sessions_svc._state(ses, activity, utcnow()) == "expired":
            return False, "idle"
        return True, None
    if row.owner_kind == "person":
        if user is None:
            return False, "owner_ending"
        if row.project_id:
            if project is not None and project.org_id:
                if seat_id is None:
                    return False, "owner_ending"
            elif membership_id is None:
                return False, "owner_ending"
        return True, None
    if row.owner_kind == "org":
        if not row.owner_id or org is None:
            return False, "owner_ending"
        return True, None
    return True, None


def owner_alive(db: Session, row: ApiKey) -> tuple[bool, str | None]:
    """Whether this key's owner still holds. `(True, None)` or `(False, act)`.

    Reads the owner facts in the same single joined read the key lookup uses; a key row
    that no longer exists is judged on its in-memory facts alone.
    """
    facts = _key_with_owner_facts(db, ApiKey.id == row.id)
    if facts is None:
        facts = (row, None, None, None, None, None, None, None)
    return _owner_verdict(facts)


def revoke_matching(db: Session, keys: list[ApiKey], act: str, *,
                    user_id: str | None = None, commit: bool = True) -> int:
    n = 0
    for key in keys:
        if not key.revoked:
            mark_revoked(key, act, user_id=user_id)
            n += 1
    if commit and n:
        db.commit()
    return n


def revoke_keys_of_session(db: Session, session_id: str, *, act: str = "sign_out",
                           commit: bool = False) -> int:
    keys = list(db.scalars(select(ApiKey).where(
        ApiKey.revoked.is_(False),
        or_(ApiKey.owner_kind == "session", ApiKey.owner_kind.is_(None)),
        or_(ApiKey.session_id == session_id, ApiKey.owner_id == session_id),
    )).all())
    return revoke_matching(db, keys, act, commit=commit)


def revoke_keys_of_sessions(db: Session, session_ids: list[str], *,
                            act: str = "sign_out", commit: bool = False) -> int:
    if not session_ids:
        return 0
    keys = list(db.scalars(select(ApiKey).where(
        ApiKey.revoked.is_(False),
        or_(ApiKey.owner_kind == "session", ApiKey.owner_kind.is_(None)),
        or_(ApiKey.session_id.in_(session_ids), ApiKey.owner_id.in_(session_ids)),
    )).all())
    return revoke_matching(db, keys, act, commit=commit)


def revoke_person_keys(db: Session, user_id: str, *, org_id: str | None = None,
                       commit: bool = False) -> int:
    """Person-owned keys of this user. When `org_id` is set, only keys whose
    project belongs to that org (plus global person keys of theirs)."""
    stmt = select(ApiKey).where(
        ApiKey.revoked.is_(False),
        ApiKey.owner_kind == "person",
        ApiKey.owner_id == user_id,
    )
    keys = list(db.scalars(stmt).all())
    if org_id is not None:
        project_ids = {p.id for p in db.scalars(
            select(Project).where(Project.org_id == org_id))}
        keys = [k for k in keys if k.project_id is None or k.project_id in project_ids]
    return revoke_matching(db, keys, "owner_ending", commit=commit)


def revoke_org_keys(db: Session, org_id: str, *, commit: bool = False) -> int:
    keys = list(db.scalars(select(ApiKey).where(
        ApiKey.revoked.is_(False),
        ApiKey.owner_kind == "org",
        ApiKey.owner_id == org_id,
    )).all())
    return revoke_matching(db, keys, "owner_ending", commit=commit)


def live_setup_key(db: Session, session_id: str, project_id: str | None) -> ApiKey | None:
    """The live setup key this session already owns for the project, if any."""
    stmt = select(ApiKey).where(
        ApiKey.revoked.is_(False),
        ApiKey.origin.in_(SETUP_ORIGINS),
        or_(ApiKey.session_id == session_id,
            and_(ApiKey.owner_kind == "session", ApiKey.owner_id == session_id)),
    )
    if project_id is None:
        stmt = stmt.where(ApiKey.project_id.is_(None))
    else:
        stmt = stmt.where(ApiKey.project_id == project_id)
    return db.scalars(stmt.order_by(ApiKey.created_at.desc())).first()


def verify_api_key(db: Session, raw: str) -> ApiKey | None:
    if not is_api_key(raw):
        return None
    # One joined read: the key row with every fact its owner's validity needs, so a
    # revoked or idle-expired owner refuses the key on this lookup rather than a later
    # round-trip (GRPH-P137 "one join", GRPH-2781).
    facts = _key_with_owner_facts(db, ApiKey.hashed_key == _hash_key(raw))
    if facts is None:
        return None
    row = facts[0]
    # Lifecycle gate (AL-72): a revoked or expired key authenticates no one.
    if row.revoked:
        return None
    if row.expires_at is not None:
        expires_at = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= utcnow():
            return None
    alive, act = _owner_verdict(facts)
    if not alive:
        mark_revoked(row, act or "owner_ending")
        db.commit()
        return None
    _touch_last_used(db, row)
    return row


# `last_used` is the first-call proof for quick-start step ③ (GRPH-1362, G13), so it has two
# rules: the FIRST authenticated call stamps it immediately (a person is watching for it), and
# every later stamp is throttled to once a minute per key from this in-process cache. Both
# writes go through their own short session, never the request's transaction: the old
# `db.commit()` here committed whatever the caller had pending and put a write on every call.
LAST_USED_THROTTLE_SECONDS = 60
_last_stamped: dict[str, float] = {}
_stamp_lock = threading.Lock()


def _touch_last_used(db: Session, row: ApiKey) -> None:
    now = time.monotonic()
    first = row.last_used is None
    with _stamp_lock:
        prev = _last_stamped.get(row.id)
        if not first and prev is not None and now - prev < LAST_USED_THROTTLE_SECONDS:
            return
        _last_stamped[row.id] = now
    try:
        with Session(bind=db.get_bind()) as side:
            side.execute(update(ApiKey).where(ApiKey.id == row.id).values(last_used=utcnow()))
            side.commit()
    except Exception:  # noqa: BLE001 — a failed stamp must never fail the call it describes
        with _stamp_lock:
            _last_stamped.pop(row.id, None)
