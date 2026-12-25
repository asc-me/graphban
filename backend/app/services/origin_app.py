"""The Origin connector is an Origin App (GRPH-2864, GRPH-P136 "Origin").

The app is installed in the customer's namespace. The holder stores the app's **Ed25519
private key**; minting signs a short-lived app JWT with it and exchanges that JWT at Origin's
create-installation-access-token endpoint. What comes back is an installation access token
that starts with `oit_`, and that token — never the key — is what drains use.

The JWT is the contract's and nothing else (`docs/installations-contract.md`, the token
call): header `alg` `EdDSA` and `kid` the app id; claims `iss` the app id, `aud`
`origin-apps`, and `exp` about five minutes out. The box does not invent a second claim set.

The token's expiry is held to at most 15 minutes after the mint and never later than the JWT
it was minted with: a later `expires_at` from Origin is cut down to that, so no cache on this
box ever outlives it.

**A user API key and a team admin key are refused at install.** Neither acts as the
installation — they act as a person or a team — so storing one would make every drain act as
that person. Only an Ed25519 private key is stored; anything else is refused before a write.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy.orm import Session

from app.models import Installation, OriginAppKey, utcnow
from app.security import secrets

#: Drains call the Origin API here (GRPH-P136 "Origin").
API = "https://api.cursor.com/v1/origin"
#: Origin's create-installation-access-token endpoint, under `API`.
TOKEN_PATH = "/app/installations/{installation}/access_tokens"  # nosec B105 - a URL path, not a secret
AUDIENCE = "origin-apps"
ALGORITHM = "EdDSA"
#: "`exp` about five minutes."
JWT_TTL = timedelta(minutes=5)
#: An installation token never outlives this, counted from the mint.
TOKEN_MAX_TTL = timedelta(minutes=15)
TOKEN_PREFIX = "oit_"  # nosec B105 - the token type prefix, not a secret
TIMEOUT = 10.0

#: The refusal code (the contract's `origin_installation_required`).
INSTALLATION_REQUIRED = "origin_installation_required"
#: What the page says when the pasted secret is not the app's private key.
NOT_THE_INSTALLATION = (
    "that is not the Origin App's Ed25519 private key. A user API key or a team admin key "
    "does not act as the installation — it acts as a person or a team — so it is not stored. "
    "Install the Origin App in your namespace and paste the private key it gave you, "
    "including the BEGIN and END lines.")


class OriginAppError(Exception):
    """A refusal with a stable `code` and a sentence a person can act on. Never carries a
    key or a token."""

    def __init__(self, code: str, detail: str):
        self.code, self.detail = code, detail
        super().__init__(detail)


# ---- the key --------------------------------------------------------------------------------


def load_private_key(secret: str) -> Ed25519PrivateKey:
    """The pasted secret as an Ed25519 private key, or `OriginAppError(INSTALLATION_REQUIRED)`.

    PEM (PKCS#8) and OpenSSH encodings are read. An RSA or EC key, an encrypted key, a user API
    key and a team admin key are all the same refusal: none of them signs as the app.
    """
    data = (secret or "").strip().encode()
    key = None
    if data.startswith(b"-----BEGIN"):
        for load in (serialization.load_pem_private_key, serialization.load_ssh_private_key):
            try:
                key = load(data + b"\n", password=None)
                break
            except (ValueError, TypeError, UnicodeError):
                continue
    if not isinstance(key, Ed25519PrivateKey):
        raise OriginAppError(INSTALLATION_REQUIRED, NOT_THE_INSTALLATION)
    return key


def fingerprint(key: Ed25519PrivateKey) -> str:
    """`SHA256:AA:BB:…` over the DER public key, as `github_app.fingerprint` spells it."""
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    digest = hashlib.sha256(der).hexdigest().upper()
    return "SHA256:" + ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def store_key(db: Session, *, installation_id: str, app_id: str, origin_installation_id: str,
              secret: str) -> OriginAppKey:
    """Store the Origin App's private key for a box-held Origin installation. Flushes; the
    caller commits.

    Refuses, writing nothing: a secret that is not an Ed25519 private key (a user API key or a
    team admin key included), an installation that is not `origin`, one whose holder is not
    this box, and a missing app id or Origin installation id.
    """
    key = load_private_key(secret)
    app_id, origin_installation_id = (app_id or "").strip(), (origin_installation_id or "").strip()
    if not app_id or not origin_installation_id:
        raise OriginAppError("origin_app_incomplete",
                             "an Origin App needs its app id and the id of its installation "
                             "in your namespace")
    inst = db.get(Installation, installation_id)
    if inst is None:
        raise OriginAppError("not_installed", f"this box has no installation {installation_id!r}")
    if inst.connector != "origin":
        raise OriginAppError("not_origin", f"installation {installation_id!r} is "
                                           f"{inst.connector!r}, not an Origin installation")
    if inst.holder != "box":
        raise OriginAppError("holder_elsewhere", f"installation {installation_id!r} is held by "
                                                 f"the {inst.holder or 'unknown'} holder, not this box")
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    fp = fingerprint(key)
    row = db.get(OriginAppKey, installation_id)
    if row is None:
        row = OriginAppKey(installation_id=installation_id)
        db.add(row)
    row.app_id, row.origin_installation_id = app_id, origin_installation_id
    row.private_key, row.key_fingerprint = secrets.encrypt(pem), fp
    inst.key_fingerprint = fp
    db.flush()
    return row


def holds_key(db: Session, installation_id: str) -> bool:
    return db.get(OriginAppKey, installation_id) is not None


# ---- minting --------------------------------------------------------------------------------


def app_jwt(app_id: str, key: Ed25519PrivateKey, *, now: datetime) -> tuple[str, datetime]:
    """The app JWT and its `exp`. Exactly the contract's header and claims — no `iat`, no
    `sub`, nothing the contract does not name."""
    exp = now + JWT_TTL
    token = jwt.encode({"iss": app_id, "aud": AUDIENCE, "exp": int(exp.timestamp())},
                       key, algorithm=ALGORITHM, headers={"kid": app_id})
    return token, datetime.fromtimestamp(int(exp.timestamp()), tz=timezone.utc)


@dataclass
class OriginToken:
    """An `oit_` installation token. Never in a repr or a log."""

    token: str = field(repr=False)
    expires_at: datetime


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def mint(db: Session, *, installation_id: str, transport: httpx.BaseTransport | None = None,
         now: datetime | None = None) -> OriginToken:
    """Sign the app JWT with the stored key and exchange it for an installation token.

    Raises `OriginAppError` naming why when there is no key, the key no longer opens, Origin
    refuses or does not answer, or what comes back is not an `oit_` token.
    """
    row = db.get(OriginAppKey, installation_id)
    if row is None:
        raise OriginAppError("origin_key_missing",
                             f"this box holds no Origin App key for {installation_id!r}")
    pem = secrets.decrypt(row.private_key)
    if not pem:
        raise OriginAppError("origin_key_unreadable",
                             "the stored Origin App key could not be read — "
                             "SECRET_ENCRYPTION_KEY may have been rotated. Paste the key again.")
    key = load_private_key(pem)
    now = now or utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    signed, jwt_exp = app_jwt(row.app_id, key, now=now)
    url = API + TOKEN_PATH.format(installation=quote(row.origin_installation_id, safe=""))
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport) as client:
            resp = client.post(url, headers={"Authorization": f"Bearer {signed}",
                                             "Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise OriginAppError("origin_unreachable",
                             f"Origin did not answer ({type(exc).__name__})") from None
    if resp.status_code in (401, 403):
        raise OriginAppError("origin_refused",
                             f"Origin refused the app JWT ({resp.status_code}): check the app id "
                             f"and that the App is still installed in the namespace")
    if resp.status_code not in (200, 201):
        raise OriginAppError("origin_error", f"Origin answered {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    token = data.get("token")
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise OriginAppError("origin_not_installation_token",
                             "Origin answered without an installation token (`oit_…`)")
    expires_at = min(_parse_time(data.get("expires_at")) or now + TOKEN_MAX_TTL,
                     now + TOKEN_MAX_TTL, jwt_exp)
    if expires_at <= now:
        raise OriginAppError("origin_not_installation_token",
                             "Origin answered with an installation token that has already expired")
    return OriginToken(token=token, expires_at=expires_at)
