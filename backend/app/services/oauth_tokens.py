"""Tokens for MCP sign-in (GRPH-3072, P148 Tokens).

Authorization code with PKCE (S256 only), then a 30-minute access token and a refresh token
the client renews it with, without the person. Owner decisions this module holds
(2026-12-25):

- How long a sign-in lasts: an access token lasts 30 minutes. A connection ends after 30
  days without use, and the person who approved it is told 7 days before.
- Interrupted renewal: a refresh token is used once and replaced. A repeat of the old one
  within 60 seconds is a retry and gets new tokens; a repeat after that ends the connection.
- Refusals: a token on any route but the MCP endpoint gets a 401 saying it works only there;
  a token in a web address is never accepted.

**Every connection resolves to a credential.** Opening one mints a person-owned API key
(`origin="oauth"`, scopes from what the person approved, no roles) whose id IS the
connection id. That key has no plaintext anyone holds; this module reaches it by id with
`apikey.verify_key_id`, so ownership, project reach, metering, losing project access and the
30-day idle window with its 7-day notice (`apikey.sweep_idle`) all follow the rules a
person's API key follows — nothing here re-implements them.

**Bound to the sign-in address.** Only a SHA-256 of each secret is stored, and the hash is
taken over the MCP resource address it was issued for together with the secret. A token
presented after the address moved hashes to a row that does not exist, so a token issued for
another address is refused without a column to compare.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.models import (ApiKey, Membership, OAuthClient, OAuthConnection, OAuthToken,
                        Project, User, utcnow)
from app.security import apikey
from app.services import mcp_signin

ACCESS_TTL = timedelta(minutes=30)
CODE_TTL = timedelta(minutes=10)
REFRESH_RETRY_WINDOW = timedelta(seconds=60)
IDLE_DAYS = apikey.OWNER_IDLE_DAYS  # 30: the person-owned key's window, notice 7 days before
LAST_USED_EVERY = timedelta(seconds=60)

CODE_PREFIX = "gb_ac_"
ACCESS_PREFIX = "gb_at_"
REFRESH_PREFIX = "gb_rt_"
_PREFIXES = (CODE_PREFIX, ACCESS_PREFIX, REFRESH_PREFIX)
# RFC 7636 §4.1/§4.2: a verifier is 43-128 unreserved characters; an S256 challenge is the
# unpadded base64url of a SHA-256, so exactly 43.
_VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9\-_]{43}$")
# What the person approved (P148 Approval) -> the API key scopes the MCP endpoint reads.
_SCOPES = {"mcp:read": "read", "mcp:write": "write"}


class TokenRefused(Exception):
    """A refusal in RFC 6749 §5.2 terms: `error`, `description`, and the HTTP status."""

    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


def _now() -> datetime:
    return utcnow()


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_oauth_token(raw: str | None) -> bool:
    return bool(raw) and raw.startswith(_PREFIXES)


def resource(addr: str) -> str:
    """The MCP resource a token is bound to: the one protected resource metadata names."""
    return f"{addr}{mcp_signin.MCP_PATH}"


def _hash(raw: str, bound_to: str) -> str:
    return hashlib.sha256(f"{bound_to}\n{raw}".encode()).hexdigest()


def only_at_mcp(db: Session) -> str:
    """The 401 message for a token used anywhere but the MCP endpoint."""
    addr = mcp_signin.address(db)
    where = resource(addr) if addr else mcp_signin.MCP_PATH
    return (f"this sign-in token works only at the MCP endpoint, {where}; "
            "use an API key or the web sign-in for anything else")


IN_ADDRESS = ("a token in the web address is never accepted; "
              "send it in the Authorization header")


def scopes_for(scope: str) -> list[str]:
    """`mcp:read` -> ["read"]; `mcp:read mcp:write` -> ["read", "write"]. Write implies read."""
    asked = {_SCOPES[s] for s in (scope or "").split() if s in _SCOPES}
    if "write" in asked:
        asked.add("read")
    return [s for s in ("read", "write") if s in asked] or ["read"]


# ---------------------------------------------------------------- connections


def connect(db: Session, *, client_id: str, user_id: str, project_id: str,
            scope: str = "mcp:read") -> OAuthConnection:
    """One person's approval of one client for one project, with the person-owned key it
    resolves to (same id). The Approval section calls this when the person approves."""
    client = db.get(OAuthClient, client_id)
    name = (client.client_name if client is not None and client.client_name else client_id)
    key, _plaintext = apikey.generate_api_key(  # the plaintext is dropped: nobody holds it
        db, user_id, f"MCP sign-in: {name}"[:200], scopes=scopes_for(scope),
        # `roles=[]` on this origin means NO role (GRPH-3073): `fleet.eligible_roles` reads it
        # as none, never as the "every role" an empty list means on any other key.
        project_id=project_id, origin=apikey.OAUTH_ORIGIN, roles=[], commit=False,
        owner_kind="person", owner_id=user_id)
    granted = " ".join(f"mcp:{s}" for s in key.scopes)
    conn = OAuthConnection(id=key.id, client_id=client_id, user_id=user_id,
                           project_id=project_id, scope=granted)
    db.add(conn)
    db.commit()
    return conn


def end_connection(db: Session, conn: OAuthConnection, act: str, *,
                   user_id: str | None = None) -> None:
    """End one connection: it, every token on it (access, refresh and any unused code), and
    its key. `user_id` names the person who ended it when `act` is "person". Commits."""
    now = _now()
    if conn.revoked_at is None:
        conn.revoked_at = now
    db.execute(update(OAuthToken).where(OAuthToken.connection_id == conn.id,
                                        OAuthToken.revoked_at.is_(None))
               .values(revoked_at=now))
    key = db.get(ApiKey, conn.id)
    if key is not None:
        apikey.mark_revoked(key, act, user_id=user_id)
    db.commit()


# ---------------------------------------------------------------- managing connections
# P148 "Managing connections" (GRPH-3076): the person who approved a connection, or an admin
# of its project, sees it beside their API keys and can end it.

ADMIN_ROLES = ("owner", "admin")


def _admin_project_ids(db: Session, user_id: str) -> set[str]:
    return set(db.scalars(select(Membership.project_id).where(
        Membership.user_id == user_id, Membership.role.in_(ADMIN_ROLES))))


def can_end(db: Session, user_id: str, conn: OAuthConnection) -> bool:
    """The approver, or an owner/admin of the connection's project."""
    return conn.user_id == user_id or conn.project_id in _admin_project_ids(db, user_id)


def access_of(scope: str) -> str:
    return "write" if "mcp:write" in (scope or "").split() else "read"


def list_connections(db: Session, user_id: str) -> list[dict]:
    """Live connections this person may manage: the ones they approved, and every one on a
    project they administer. Client, person, project, access and last use, newest first."""
    admin_of = _admin_project_ids(db, user_id)
    mine = OAuthConnection.user_id == user_id
    rows = (db.query(OAuthConnection, OAuthClient, User, Project)
            .join(OAuthClient, OAuthClient.client_id == OAuthConnection.client_id)
            .join(User, User.id == OAuthConnection.user_id)
            .join(Project, Project.id == OAuthConnection.project_id)
            .join(ApiKey, ApiKey.id == OAuthConnection.id)
            .filter(OAuthConnection.revoked_at.is_(None), ApiKey.revoked.is_(False),
                    or_(mine, OAuthConnection.project_id.in_(admin_of)) if admin_of else mine)
            .order_by(OAuthConnection.created_at.desc(), OAuthConnection.id)
            .all())
    return [{
        "id": conn.id,
        "client_id": client.client_id,
        "client_name": client.client_name or client.client_id,
        "user_id": person.id,
        "user_name": person.name,
        "user_handle": person.handle,
        "project_id": project.id,
        "project_name": project.name,
        "access": access_of(conn.scope),
        "scope": conn.scope,
        "created_at": _aware(conn.created_at).isoformat() if conn.created_at else None,
        "last_used_at": _aware(conn.last_used_at).isoformat() if conn.last_used_at else None,
        "approved_by_you": conn.user_id == user_id,
    } for conn, client, person, project in rows]


def _store(db: Session, conn: OAuthConnection, kind: str, prefix: str, ttl: timedelta,
           bound_to: str, **extra) -> str:
    raw = prefix + secrets.token_urlsafe(32)
    now = _now()
    db.add(OAuthToken(id="ot_" + uuid.uuid4().hex, connection_id=conn.id, kind=kind,
                      token_hash=_hash(raw, bound_to), created_at=now, expires_at=now + ttl,
                      **extra))
    return raw


def _find(db: Session, raw: str, kind: str, bound_to: str) -> OAuthToken | None:
    row = db.query(OAuthToken).filter(OAuthToken.token_hash == _hash(raw, bound_to)).one_or_none()
    return row if row is not None and row.kind == kind else None


# ---------------------------------------------------------------- codes


def issue_code(db: Session, conn: OAuthConnection, *, addr: str, redirect_uri: str,
               code_challenge: str | None, code_challenge_method: str | None,
               resource_param: str | None = None) -> str:
    """The authorization code for an approved request. A request without an S256 PKCE
    challenge is refused (`invalid_request`), as is one naming another resource."""
    check_request(addr, code_challenge, code_challenge_method, resource_param)
    raw = _store(db, conn, "code", CODE_PREFIX, CODE_TTL, resource(addr),
                 redirect_uri=redirect_uri, code_challenge=code_challenge)
    db.commit()
    return raw


def check_request(addr: str, code_challenge: str | None, code_challenge_method: str | None,
                  resource_param: str | None = None) -> None:
    """What `issue_code` refuses, checked on its own: the approval page asks this before the
    person approves, so a request that could never get a code opens no connection."""
    if not code_challenge:
        raise TokenRefused("invalid_request", "a PKCE code_challenge is required (S256)")
    if (code_challenge_method or "") != "S256":
        raise TokenRefused("invalid_request", "code_challenge_method must be S256")
    if not _CHALLENGE.match(code_challenge):
        raise TokenRefused("invalid_request", "code_challenge is not an S256 challenge")
    _check_resource(addr, resource_param)


def _check_resource(addr: str, resource_param: str | None) -> None:
    if resource_param and resource_param.rstrip("/") != resource(addr):
        raise TokenRefused("invalid_target",
                           f"tokens here are issued only for {resource(addr)}")


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _pair(db: Session, conn: OAuthConnection, bound_to: str) -> dict:
    access = _store(db, conn, "access", ACCESS_PREFIX, ACCESS_TTL, bound_to)
    refresh = _store(db, conn, "refresh", REFRESH_PREFIX, timedelta(days=IDLE_DAYS), bound_to)
    conn.last_used_at = _now()
    db.commit()
    return {"access_token": access, "token_type": "Bearer",  # nosec B105 — the RFC 6749 token type name, not a secret
            "expires_in": int(ACCESS_TTL.total_seconds()), "refresh_token": refresh,
            "scope": conn.scope}


def _live_connection(db: Session, conn: OAuthConnection | None, client_id: str | None,
                     *, check_client: bool = True) -> OAuthConnection:
    if conn is None or conn.revoked_at is not None:
        raise TokenRefused("invalid_grant", "this connection has ended; sign in again")
    if check_client and conn.client_id != client_id:
        raise TokenRefused("invalid_grant", "this grant was issued to another client")
    if apikey.verify_key_id(db, conn.id) is None:
        end_connection(db, conn, _why_dead(db, conn))
        raise TokenRefused("invalid_grant", "this connection has ended: it went unused for "
                           f"{IDLE_DAYS} days or its person lost access to the project; "
                           "sign in again")
    return conn


def _why_dead(db: Session, conn: OAuthConnection) -> str:
    key = db.get(ApiKey, conn.id)
    return (key.revoked_act if key is not None and key.revoked_act else "owner_ending")


def exchange_code(db: Session, *, addr: str, code: str, code_verifier: str | None,
                  redirect_uri: str | None, client_id: str | None,
                  resource_param: str | None = None) -> dict:
    """`grant_type=authorization_code`. A code is single use; a second exchange ends the
    connection it was issued on (RFC 6749 §4.1.2)."""
    _check_resource(addr, resource_param)
    row = _find(db, code or "", "code", resource(addr))
    if row is None:
        raise TokenRefused("invalid_grant", "unknown authorization code")
    conn = db.get(OAuthConnection, row.connection_id)
    if row.used_at is not None or row.revoked_at is not None:
        if conn is not None:
            end_connection(db, conn, "refresh_replay")
        raise TokenRefused("invalid_grant", "this authorization code was already used")
    if _aware(row.expires_at) <= _now():
        raise TokenRefused("invalid_grant", "this authorization code has expired")
    if not code_verifier or not _VERIFIER.match(code_verifier):
        raise TokenRefused("invalid_request", "a PKCE code_verifier is required")
    if not secrets.compare_digest(_s256(code_verifier), row.code_challenge or ""):
        raise TokenRefused("invalid_grant", "code_verifier does not match the code_challenge")
    if (redirect_uri or "") != row.redirect_uri:
        raise TokenRefused("invalid_grant", "redirect_uri differs from the authorization request")
    conn = _live_connection(db, conn, client_id)
    row.used_at = _now()
    return _pair(db, conn, resource(addr))


def refresh(db: Session, *, addr: str, refresh_token: str, client_id: str | None,
            resource_param: str | None = None) -> dict:
    """`grant_type=refresh_token`: used once and replaced. A repeat within 60 seconds is a
    retry and gets new tokens; after that, the connection ends."""
    _check_resource(addr, resource_param)
    row = _find(db, refresh_token or "", "refresh", resource(addr))
    if row is None:
        raise TokenRefused("invalid_grant", "unknown refresh token")
    conn = db.get(OAuthConnection, row.connection_id)
    if row.revoked_at is not None or _aware(row.expires_at) <= _now():
        raise TokenRefused("invalid_grant", "this connection has ended; sign in again")
    now = _now()
    if row.used_at is not None and now - _aware(row.used_at) > REFRESH_RETRY_WINDOW:
        if conn is not None:
            end_connection(db, conn, "refresh_replay")
        raise TokenRefused("invalid_grant",
                           "this refresh token was already replaced; a repeat after "
                           f"{int(REFRESH_RETRY_WINDOW.total_seconds())} seconds ends the "
                           "connection. Sign in again")
    conn = _live_connection(db, conn, client_id)
    if row.used_at is None:
        row.used_at = now
    return _pair(db, conn, resource(addr))


# ---------------------------------------------------------------- resolving a call


def resolve(db: Session, raw: str, addr: str) -> ApiKey:
    """The credential an access token resolves to, or `TokenRefused(status=401)`."""
    row = _find(db, raw, "access", resource(addr))
    if row is None:
        raise TokenRefused("invalid_token", "invalid access token, or one issued for another "
                           f"address; tokens here work only at {resource(addr)}", 401)
    if row.revoked_at is not None:
        raise TokenRefused("invalid_token", "this connection has ended; sign in again", 401)
    if _aware(row.expires_at) <= _now():
        raise TokenRefused("invalid_token",
                           "access token expired; renew it with the refresh token", 401)
    conn = db.get(OAuthConnection, row.connection_id)
    if conn is None or conn.revoked_at is not None:
        raise TokenRefused("invalid_token", "this connection has ended; sign in again", 401)
    key = apikey.verify_key_id(db, conn.id)
    if key is None:
        end_connection(db, conn, _why_dead(db, conn))
        raise TokenRefused("invalid_token", "this connection has ended: its person no longer "
                           "has access to the project, or it went unused; sign in again", 401)
    _touch(db, conn)
    return key


def _touch(db: Session, conn: OAuthConnection) -> None:
    """Stamp `last_used_at` at most once a minute, through its own short session so the
    request's transaction is never committed from here (the reason `apikey` does the same)."""
    now = _now()
    last = _aware(conn.last_used_at)
    if last is not None and now - last < LAST_USED_EVERY:
        return
    try:
        with Session(bind=db.get_bind()) as side:
            side.execute(update(OAuthConnection).where(OAuthConnection.id == conn.id)
                         .values(last_used_at=now))
            side.commit()
    except Exception:  # noqa: BLE001 — a failed stamp must never fail the call it describes
        return
