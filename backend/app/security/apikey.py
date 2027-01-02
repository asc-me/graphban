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
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.config import settings
from app.models import (
    Alert,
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
ACCEPTED_PREFIXES = ("gb_sk_", "al_sk_", "gb_wk_")

# The arbiter watcher key's own prefix (GRPH-3426): the request fence knows a watcher key from
# its text alone, so every route and every unmatched path is fenced without a lookup.
WATCHER_PREFIX = "gb_wk_"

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
REVOKE_ACTS = ("sign_out", "idle", "adoption", "owner_ending", "person",
               "wave_ending", "bench_ending", "expiry", "refresh_replay")

#: A key minted before owners lapses after this many days unused — the same window a
#: person-owned key gets (GRPH-2722 owner decision 2026-12-21). One in use never lapses.
UNOWNED_IDLE_DAYS = 30
#: An adoption successor nobody ever used lapses after this many hours, so a failed swap
#: leaves no live key behind for long (GRPH-2722 owner decision 2026-12-22).
ADOPTION_PENDING_HOURS = 24
#: The stored adoption error is one line on a keys page, not a log.
_ADOPTION_ERROR_MAX = 300
#: Idle windows (GRPH-P137 "Idle expiry and renewal"). A session-owned agent key lapses
#: after `settings.agent_key_idle_hours` (12 or 24) without use; a person's or the org's
#: key after 30 days, with a notice to its owner 7 days before. An unowned key (minted
#: before owners) is on neither window: GRPH-2722 adopts those.
OWNER_IDLE_DAYS = 30
OWNER_NOTICE_DAYS = 7
#: The alert kind the 7-day notice writes; `item_id` is the key's id. Dedup is per idle
#: period (`created_at >= idle_since`), so a later unused stretch can notify again.
IDLE_NOTICE_KIND = "key_idle_notice"
#: `origin` of the person-owned key an MCP sign-in resolves to (GRPH-3072, P148 Tokens). It
#: has no plaintext: only `services/oauth_tokens` reaches it, by id.
OAUTH_ORIGIN = "oauth"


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
        unowned_idle_from=(utcnow() if owner_kind is None and not session_id else None),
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


def generate_watcher_key(db: Session, user_id: str, name: str) -> tuple[ApiKey, str]:
    """The arbiter watcher key (GRPH-3426): no project, no expiry, no owner session and no idle
    window. Returns (row, plaintext); the plaintext is not persisted. Commits."""
    raw = WATCHER_PREFIX + secrets.token_hex(20)
    row = ApiKey(
        id=str(uuid.uuid4()), user_id=user_id, project_id=None, name=name,
        prefix=raw[: len(WATCHER_PREFIX) + 4], hashed_key=_hash_key(raw),
        scopes=[], roles=[], tool_tiers=None, expires_at=None, origin="arbiter_watcher",
        arbiter_watcher=True, owner_kind=None, owner_id=None, session_id=None,
        unowned_idle_from=None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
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
        state = sessions_svc._state(ses, activity, utcnow())
        if state == "max_age":
            return False, "sign_out"
        if state == "expired":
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


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def idle_window(row: ApiKey) -> timedelta | None:
    """How long this key may go unused, or None when no idle window applies to it.

    A key a session owns is an agent's: the box's 12- or 24-hour window. A key a person
    or the org owns sits in somebody's secret store: 30 days. Unowned keys: None. The arbiter
    watcher key has none: it lasts until it is revoked (GRPH-3426).
    """
    if row.arbiter_watcher:
        return None
    if _session_owner_id(row):
        return timedelta(hours=settings.agent_key_idle_hours)
    if row.owner_kind in ("person", "org"):
        return timedelta(days=OWNER_IDLE_DAYS)
    return None


def idle_since(row: ApiKey) -> datetime:
    """The last use, or the mint for a key that was never used."""
    return _aware(row.last_used or row.created_at or utcnow())


def idle_lapses_at(row: ApiKey) -> datetime | None:
    window = idle_window(row)
    return None if window is None else idle_since(row) + window


def idle_lapsed(row: ApiKey, now: datetime | None = None) -> bool:
    lapses = idle_lapses_at(row)
    return lapses is not None and lapses <= (now or utcnow())


def renewable(row: ApiKey) -> bool:
    """Only an agent key renews itself: one a session owns. A person's or the org's key was
    pasted into a store by a person, and a person mints its replacement."""
    return _session_owner_id(row) is not None


def sweep_idle(db: Session, now: datetime | None = None) -> dict:
    """Revoke every live owned key past its idle window, and write the 7-day notice for a
    person- or org-owned key about to lapse. Commits. Idempotent: a revoked key is not
    revisited and a key already noticed in this idle period is not noticed again.

    The key lookup revokes a lapsed key on its next call anyway; this is what makes the
    keys page say so before anyone tries the key, and what gives the owner the notice.
    """
    now = now or utcnow()
    owned = list(db.scalars(select(ApiKey).where(
        ApiKey.revoked.is_(False),
        or_(ApiKey.owner_kind.in_(OWNER_KINDS), ApiKey.session_id.is_not(None)),
    )).all())
    revoked = 0
    noticed = 0
    for row in owned:
        if idle_lapsed(row, now):
            mark_revoked(row, "idle")
            revoked += 1
            continue
        if row.owner_kind in ("person", "org"):
            lapses = idle_lapses_at(row)
            if lapses is not None and lapses - timedelta(days=OWNER_NOTICE_DAYS) <= now:
                noticed += _notice_idle(db, row, lapses)
    db.commit()
    return {"revoked": revoked, "noticed": noticed}


def _notice_idle(db: Session, row: ApiKey, lapses: datetime) -> int:
    """One alert per owner, once per idle period. The person for a person's key; the org's
    owners for the org's. A notice written before the last use belongs to the previous
    period, so using the key (as the notice asks) lets a later unused stretch notify again.
    Returns how many were written."""
    since = idle_since(row)
    prior = list(db.scalars(select(Alert).where(
        Alert.kind == IDLE_NOTICE_KIND, Alert.item_id == row.id)))
    if any(_aware(alert.created_at) >= since for alert in prior):
        return 0
    if row.owner_kind == "org":
        recipients = list(db.scalars(select(OrgMembership.user_id).where(
            OrgMembership.org_id == row.owner_id, OrgMembership.role == "owner")))
    else:
        recipients = [row.owner_id or row.user_id]
    if row.origin == OAUTH_ORIGIN:
        # An MCP sign-in's credential (GRPH-3072): the person approved a client, not a key.
        title = (f"{row.name} ends on {lapses.date().isoformat()} unless the client is used")
        body = (f"The client has not called Graphban since {idle_since(row).date().isoformat()}. "
                f"A connection nobody uses for {OWNER_IDLE_DAYS} days ends; use the client, "
                "or sign in from it again when you need it.")
    else:
        title = (f"API key {row.name or row.prefix} lapses on {lapses.date().isoformat()} "
                 f"unless it is used")
        body = (f"{row.prefix}… has not been used since {idle_since(row).date().isoformat()}. "
                f"A key nobody uses for {OWNER_IDLE_DAYS} days is revoked; use it, or mint a "
                "new one when you need it again.")
    n = 0
    for uid in dict.fromkeys(r for r in recipients if r):
        db.add(Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid,
                     project_id=row.project_id or "", kind=IDLE_NOTICE_KIND, item_id=row.id,
                     title=title, body=body))
        n += 1
    return n


class RenewRefused(Exception):
    """A renewal the box will not make. `status` is the HTTP answer, `message` the one line."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def renew_idle_key(db: Session, user: User, session_id: str | None,
                   raw: str) -> tuple[ApiKey, ApiKey, str]:
    """Mint the successor of an idled-out agent key from the caller's session.

    `(old, new, plaintext)`. Flushes, does not commit. Refuses (`RenewRefused`):
    - without a session: renewal is a mint from a session, like any other agent key;
    - a key that is not the caller's, or does not exist (404, indistinguishable);
    - a key still live — a key in use is never rotated (owner decision 2026-12-21);
    - a key revoked by anything but idling out (sign-out, owner ending, a person);
    - a person's or the org's key, which a person replaces;
    - a key already renewed: its successor is the key to use.

    A refresh of a revoked session never reaches here (`get_current_user` refuses its
    access token), so a sign-out racing a renewal loses or wins by which lands second.
    """
    if not session_id:
        raise RenewRefused(422, "renewal is a mint from a gban session; sign in with "
                                "`gban login` on this machine")
    row = db.query(ApiKey).filter(ApiKey.hashed_key == _hash_key(raw)).one_or_none() \
        if is_api_key(raw) else None
    if row is None or row.user_id != user.id:
        raise RenewRefused(404, "key not found")
    if not renewable(row):
        raise RenewRefused(409, "only a session's agent key renews itself; a person's or "
                                "the org's key is replaced by a person")
    if not row.revoked:
        alive, act = owner_alive(db, row)
        if not alive:
            mark_revoked(row, act or "owner_ending")
        elif idle_lapsed(row):
            mark_revoked(row, "idle")
        else:
            raise RenewRefused(409, "this key is live; a key in use is never rotated")
    if row.revoked_act != "idle":
        why = row.revoked_act or "revoke"
        raise RenewRefused(409, f"this key was revoked by {why}, not by idling out; "
                                "only an idled-out key is renewed")
    if row.successor_id:
        raise RenewRefused(409, f"this key was already renewed as {row.successor_id}")
    new, plaintext = generate_api_key(
        db, row.user_id, row.name, list(row.scopes or []), row.project_id,
        tool_tiers=list(row.tool_tiers) if row.tool_tiers else None, origin=row.origin,
        roles=list(row.roles or []), posture=row.posture, commit=False,
        owner_kind="session", owner_id=session_id, session_id=session_id)
    new.prd_id = row.prd_id
    new.fleet_wave = row.fleet_wave
    # A seat-bound key keeps the seat, item and question that bound it; dropping them
    # would widen the successor to an unrestricted key.
    new.review_seat_id = row.review_seat_id
    new.review_item_id = row.review_item_id
    new.arbiter_seat_id = row.arbiter_seat_id
    new.arbiter_question_id = row.arbiter_question_id
    new.spec_review_seat_id = row.spec_review_seat_id
    new.spec_review_slug = row.spec_review_slug
    new.negotiation_id = row.negotiation_id
    new.negotiation_side = row.negotiation_side
    new.negotiation_round = row.negotiation_round
    new.build_only = bool(getattr(row, "build_only", False))
    # Dropping this would let the successor outlive the key that asked for the old one.
    new.minted_by_key_id = row.minted_by_key_id
    new.base_url = row.base_url
    if row.expires_at is not None:
        new.expires_at = row.expires_at
    # The chain is the audit trail: old -> new, kept whatever later happens to `new`.
    row.successor_id = new.id
    db.flush()
    return row, new, plaintext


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


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_unowned(row: ApiKey) -> bool:
    """Minted before owners: no owner recorded and no session link (GRPH-2722).

    A key GRPH-2719 linked to a session before owners shipped is that session's key
    (`_session_owner_id`), so it is not unowned here either. The watcher key (GRPH-3426)
    is nobody's to adopt."""
    return row.owner_kind is None and not row.session_id and not row.arbiter_watcher


def stamp_unowned_idle_windows(db: Session, *, commit: bool = True) -> int:
    """Start the unowned 30-day window for keys that do not have one yet.

    SQLite uses `create_all` and never runs 0301, so boot stamps any unowned key whose
    `unowned_idle_from` is still NULL. A missing stamp is not a lapsed key.
    """
    now = utcnow()
    rows = db.scalars(select(ApiKey).where(
        ApiKey.owner_kind.is_(None),
        ApiKey.session_id.is_(None),
        ApiKey.arbiter_watcher.is_(False),
        ApiKey.unowned_idle_from.is_(None),
        ApiKey.revoked.is_(False),
    )).all()
    for row in rows:
        row.unowned_idle_from = now
    if commit and rows:
        db.commit()
    return len(rows)


def is_superseded(row: ApiKey) -> bool:
    """A live unowned key whose successor has made its first call (GRPH-2812).

    The machine that adopted it holds the successor now; any other machine still holds this
    key, and the box cannot tell from here whether one does."""
    return is_unowned(row) and not row.revoked and row.successor_id is not None


def lapse_act(row: ApiKey, now=None) -> str | None:
    """The act that ends this key for want of use, or None while it stands (GRPH-2722).

    - `adoption`: a superseded key unused for `settings.agent_key_idle_hours`, counted from
      its last use or the swap, whichever is later. While another machine calls with it, it
      stays valid (GRPH-2812: revoking it on the swap killed every drain on another host).
    - `idle`: an unowned key unused for `UNOWNED_IDLE_DAYS`. The window starts no earlier
      than `unowned_idle_from` (when owners shipped, or when the key was minted unowned), so
      a key last used before this shipped still authenticates on ship day. One still in
      use keeps working until it is adopted. A missing stamp is not a lapse.
    - `idle`: an adoption successor never used within `ADOPTION_PENDING_HOURS` of its mint:
      the swap failed, and the old key is still the one in the key file.
    """
    if row.arbiter_watcher:
        return None  # lasts until revoked (GRPH-3426)
    now = now or utcnow()
    if row.adopts_key_id and row.last_used is None:
        if _aware(row.created_at) + timedelta(hours=ADOPTION_PENDING_HOURS) <= now:
            return "idle"
    if is_unowned(row):
        floor = _aware(row.unowned_idle_from)
        if floor is None:
            return None
        last = _aware(row.last_used or row.created_at)
        start = floor if last is None else max(last, floor)
        if is_superseded(row):
            window, act = timedelta(hours=settings.agent_key_idle_hours), "adoption"
        else:
            window, act = timedelta(days=UNOWNED_IDLE_DAYS), "idle"
        if start + window <= now:
            return act
    return None


def revoke_lapsed_keys(db: Session, user_id: str, *, commit: bool = True) -> int:
    """Revoke this person's keys that `lapse_act` says are dead, with the act it names.

    The lookup refuses such a key on its next call; this sweep is what makes a key that is
    never called again stop being listed as live (the nine hand-revoked keys of 2026-12-21
    are exactly that case)."""
    now = utcnow()
    rows = db.scalars(select(ApiKey).where(
        ApiKey.user_id == user_id,
        ApiKey.revoked.is_(False),
        or_(and_(ApiKey.owner_kind.is_(None), ApiKey.session_id.is_(None)),
            ApiKey.adopts_key_id.isnot(None)),
    )).all()
    lapsed = 0
    for row in rows:
        act = lapse_act(row, now)
        if act:
            mark_revoked(row, act)
            lapsed += 1
    if commit and lapsed:
        db.commit()
    return lapsed


class AdoptionRefused(Exception):
    """An adoption that cannot go ahead. `status` is the HTTP answer; `reason` its words."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def _find_by_plaintext(db: Session, raw: str) -> ApiKey | None:
    if not is_api_key(raw or ""):
        return None
    return db.scalar(select(ApiKey).where(ApiKey.hashed_key == _hash_key(raw)))


def record_adoption_failure(db: Session, row: ApiKey, error: str, *,
                            commit: bool = True) -> None:
    """Mark the OLD key 'adoption failing' with the last error. Nothing retries: the next
    run of gban or gbfleet on that machine tries again (owner decision 2026-12-22)."""
    row.adoption_error = (" ".join((error or "adoption failed").split()))[:_ADOPTION_ERROR_MAX]
    row.adoption_failed_at = utcnow()
    if commit:
        db.commit()


def adopt_key(db: Session, *, user_id: str, session_id: str | None, raw: str) -> dict:
    """Mint a session-owned successor for the unowned key `raw` (GRPH-2722).

    Returns `{state: "owned", id}` when the key already has an owner (nothing to do — the
    caller remembers it) or `{state: "minted", id, adopts_key_id, plaintext}`. The OLD key
    is NOT revoked here, nor by the successor's first call: that only starts its idle window
    (`_complete_adoption`), so another machine holding the same key keeps working and adopts
    it in its own turn (GRPH-2812).
    An earlier successor of the same key that was never used is retired, so repeated
    failing runs do not pile up live keys. Raises `AdoptionRefused`.
    """
    old = _find_by_plaintext(db, raw)
    if old is None or old.user_id != user_id:
        # Another person's key is "not found" too: the plaintext proves possession, not
        # ownership, and existence is not this caller's to learn.
        raise AdoptionRefused(404, "no such key")
    if old.revoked:
        raise AdoptionRefused(410, "this key is revoked; there is nothing to adopt")
    expires_at = _aware(old.expires_at)
    if expires_at is not None and expires_at <= utcnow():
        raise AdoptionRefused(410, "this key has expired; there is nothing to adopt")
    if not is_unowned(old):
        return {"state": "owned", "id": old.id}
    act = lapse_act(old)
    if act:
        mark_revoked(old, act)
        db.commit()
        raise AdoptionRefused(410, "this key was already replaced and has gone unused since"
                              if act == "adoption" else
                              f"this key went {UNOWNED_IDLE_DAYS} days unused and lapsed")
    if not session_id:
        record_adoption_failure(db, old, "the signed-in session carries no session id; "
                                         "run `gban login` on this machine")
        raise AdoptionRefused(422, "adoption needs a signed-in session: run `gban login`")
    ses = db.get(SessionRow, session_id)
    if ses is None or ses.revoked_at is not None or ses.user_id != user_id:
        record_adoption_failure(db, old, "this machine's session is signed out; "
                                         "run `gban login` on this machine")
        raise AdoptionRefused(401, "session revoked")
    row, plaintext = generate_api_key(
        db, old.user_id, old.name, list(old.scopes or []), old.project_id, None,
        tool_tiers=list(old.tool_tiers) if old.tool_tiers else None, origin=old.origin,
        roles=list(old.roles or []), posture=old.posture, commit=False,
        owner_kind="session", owner_id=session_id, session_id=session_id)
    # The successor never outlives a fixed expiry the old key carried, and keeps every
    # binding a person chose for it: PRD, wave, the deployment's address.
    row.expires_at = old.expires_at
    row.prd_id = old.prd_id
    row.fleet_wave = old.fleet_wave
    row.base_url = old.base_url or ""
    row.adopts_key_id = old.id
    db.flush()
    stale = db.scalars(select(ApiKey).where(
        ApiKey.adopts_key_id == old.id, ApiKey.id != row.id,
        ApiKey.revoked.is_(False), ApiKey.last_used.is_(None))).all()
    for prior in stale:
        mark_revoked(prior, "adoption", successor_id=row.id)
    db.commit()
    db.refresh(row)
    return {"state": "minted", "id": row.id, "adopts_key_id": old.id, "plaintext": plaintext}


def report_adoption_failure(db: Session, *, user_id: str, raw: str, error: str) -> ApiKey:
    """The client's half of a failed swap: the successor's first call did not land, or the
    key file could not be written. Recorded on the OLD key; raises `AdoptionRefused` for a
    key this person does not hold."""
    old = _find_by_plaintext(db, raw)
    if old is None or old.user_id != user_id:
        raise AdoptionRefused(404, "no such key")
    if not is_unowned(old):
        raise AdoptionRefused(409, "this key already has an owner")
    record_adoption_failure(db, old, error)
    return old


def _complete_adoption(db: Session, row: ApiKey) -> None:
    """The successor's first successful call: the key it adopts is superseded, not revoked.

    `lapse_act` revokes it once nothing has used it for the idle window counted from now.
    The adopting client cannot see copies on other machines, so use is the only evidence
    that one exists (GRPH-2812)."""
    old = db.get(ApiKey, row.adopts_key_id)
    if old is not None and not old.revoked:
        old.successor_id = row.id
        old.unowned_idle_from = utcnow()
        old.adoption_error = None
        old.adoption_failed_at = None
        db.commit()


def review_seat_alive(db: Session, row: ApiKey) -> bool:
    """Whether a review-seat key still grants anything (GRPH-3087, GRPH-3503).

    Alive while its seat is `unused` (not yet redeemed, inside its TTL) or `consumed`
    (redeemed, wave not ended), AND the item it reviews is still in `review`. The item
    leaving review, a revoked seat, an expired unredeemed seat, a missing seat or item,
    and the key's own one-day expiry (checked in `_verified`) each end it. Derived on
    every call, so nothing has to revoke the key.
    """
    from app.models import Enrolment
    from app.services.fleet import enrolment_state, review_item_in_review

    seat = db.get(Enrolment, row.review_seat_id)
    if seat is None or enrolment_state(seat) not in ("unused", "consumed"):
        return False
    return review_item_in_review(db, row.review_item_id)


def arbiter_key_alive(db: Session, row: ApiKey) -> bool:
    """Whether an arbiter key still grants anything (GRPH-3109).

    Alive while its seat is (`unused` or `consumed`) AND its question is still open: not
    `done`, no recorded answer, and still there.
    """
    from app.models import Enrolment
    from app.services.fleet import enrolment_state
    from app.services.rulings import question_open

    seat = db.get(Enrolment, row.arbiter_seat_id)
    if seat is None or enrolment_state(seat) not in ("unused", "consumed"):
        return False
    return question_open(db, row.arbiter_question_id)


def spec_review_key_alive(db: Session, row: ApiKey) -> bool:
    """Whether a spec-review key still grants anything (GRPH-3467): while its seat is."""
    from app.models import Enrolment
    from app.services.fleet import enrolment_state

    seat = db.get(Enrolment, row.spec_review_seat_id)
    return seat is not None and enrolment_state(seat) in ("unused", "consumed")


def negotiation_key_alive(db: Session, row: ApiKey) -> bool:
    """Whether a negotiation key still grants anything (GRPH-3670): while the negotiation is
    open, it is still this key's side's turn, and no turn has been stored since the key was
    minted. Taking the turn, a stop, or any later round ends it; so does expiry (20 minutes,
    set at mint)."""
    from app.models import ContractNegotiation
    from app.services.negotiations import TURN_STATES

    neg = db.get(ContractNegotiation, row.negotiation_id)
    return (neg is not None and neg.state in TURN_STATES
            and neg.turn_side == row.negotiation_side
            and neg.rounds == row.negotiation_round)


def _minting_key_alive(db: Session, row: ApiKey) -> bool:
    parent = db.get(ApiKey, row.minted_by_key_id)
    if parent is None or parent.revoked:
        return False
    if parent.expires_at is not None:
        ends = parent.expires_at if parent.expires_at.tzinfo else parent.expires_at.replace(tzinfo=timezone.utc)
        if ends <= utcnow():
            return False
    return True


def verify_api_key(db: Session, raw: str) -> ApiKey | None:
    if not is_api_key(raw):
        return None
    # One joined read: the key row with every fact its owner's validity needs, so a
    # revoked or idle-expired owner refuses the key on this lookup rather than a later
    # round-trip (GRPH-P137 "one join", GRPH-2781).
    return _verified(db, _key_with_owner_facts(db, ApiKey.hashed_key == _hash_key(raw)))


def verify_key_id(db: Session, key_id: str) -> ApiKey | None:
    """`verify_api_key` for a key reached by id rather than by plaintext: the credential an
    MCP sign-in resolves to (GRPH-3072, P148 Tokens). The same gates apply — revoked,
    expired, the owner's membership, the idle window — so a connection's ownership,
    project reach and idle expiry follow exactly the rules a person's API key follows."""
    return _verified(db, _key_with_owner_facts(db, ApiKey.id == key_id))


def _verified(db: Session, facts: tuple | None) -> ApiKey | None:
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
    # A review-seat key dies with its seat (GRPH-3087): revoked, or expired before it was
    # redeemed, and the next call is refused. Derived on every call, like the seat's own
    # state, so there is no sweep to forget.
    if row.review_seat_id and not review_seat_alive(db, row):
        return None
    # An arbiter key dies with its seat and with its question (GRPH-3109): once the question
    # is answered, or the seat revoked, every call is refused. Derived on every call.
    if row.arbiter_seat_id and not arbiter_key_alive(db, row):
        return None
    # A spec-review key dies with its seat (GRPH-3467), derived on every call.
    if row.spec_review_seat_id and not spec_review_key_alive(db, row):
        return None
    # A negotiation key dies with its turn (GRPH-3670), derived on every call.
    if row.negotiation_id and not negotiation_key_alive(db, row):
        return None
    # A key minted on another key's say dies with that key: revoked, expired or gone.
    if row.minted_by_key_id and not _minting_key_alive(db, row):
        mark_revoked(row, "owner_ending")
        db.commit()
        return None
    alive, act = _owner_verdict(facts)
    if not alive:
        mark_revoked(row, act or "owner_ending")
        db.commit()
        return None
    # GRPH-2722: an unowned key unused for 30 days, an adoption successor nobody used within
    # a day, or a superseded key past the idle window is dead on its next call.
    lapsed = lapse_act(row)
    if lapsed:
        mark_revoked(row, lapsed)
        db.commit()
        return None
    # Idle expiry (GRPH-P137): owner and idle window both apply, whichever ends the key
    # first. Revoked here on the call that finds it lapsed, so the act is `idle` and the
    # holder can renew it from its session. Unowned keys have no window here.
    if idle_lapsed(row):
        mark_revoked(row, "idle")
        db.commit()
        return None
    if row.adopts_key_id and row.last_used is None:
        _complete_adoption(db, row)
    _touch_last_used(db, row)
    return row


def refusal_act(db: Session, raw: str) -> str | None:
    """Why a key the lookup just refused is dead: its `revoked_act`, or None for a key the
    box does not know. Only the holder of the plaintext can ask, and the answer is what
    lets `gban` / `gbfleet` tell a renewable key from one that needs a person."""
    if not is_api_key(raw):
        return None
    return db.scalar(select(ApiKey.revoked_act).where(ApiKey.hashed_key == _hash_key(raw)))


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
