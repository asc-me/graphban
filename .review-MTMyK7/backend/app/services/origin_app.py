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

**Before it calls Origin, the box checks that the upload parses as an Ed25519 private key**
(GRPH-2868). An upload that does not parse is refused, the refusal says the key is malformed
and why, and Origin is never asked: `origin_key_malformed` for a key file that does not parse
(truncated or altered, passphrase-protected, a public key, an RSA or EC key), and
`origin_installation_required` for an upload that is no key file at all, which is what a user
API key or a team admin key is. Only a key that parsed reaches the test mint, so a failure
after that point is Origin's own and carries Origin's error text.

**The holder mints one test token before it saves the installation** (GRPH-2866). `install`
signs the app JWT with the uploaded key and exchanges it at Origin *before any write*. Origin
verifies that JWT against the public key it kept when it generated the pair, as GitHub does
for a GitHub App. A test mint that fails saves nothing — no installation, no key — and the
refusal carries Origin's own error text. The test token is discarded: it is never stored,
returned or logged.

**A rate limit is `origin_rate_limited` with its reset**, and no further Origin call for
that identity (the app id and its installation) is made before the reset: `exchange` answers
from the record without a request. The record is this process's, like the CI pull's backoff.

**A timeout or a 5xx is not a rejection** (GRPH-2869). Origin gave no verdict on the app id
or the key, so both are `origin_unreachable`: "Origin could not be reached (…). Try again."
A rejection — Origin answered and said no — is `origin_refused` or `origin_error` and quotes
Origin's own error text. The two never share a sentence, so a person who reads "try again"
is not being told their key was refused.
"""
# area: accounts
from __future__ import annotations

import hashlib
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy.orm import Session

from app.models import Installation, OriginAppKey, utcnow
from app.security import secrets
from app.services import projects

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
#: The reset assumed for a rate limit whose answer names none.
RATE_LIMIT_DEFAULT = timedelta(seconds=60)
#: Origin's own error text is quoted up to this many characters.
ORIGIN_ERROR_MAX = 300
RATE_LIMITED = "origin_rate_limited"
#: Origin gave no verdict: no answer in time, no connection, or a 5xx. Not a rejection.
UNREACHABLE = "origin_unreachable"

#: The refusal code (the contract's `origin_installation_required`).
INSTALLATION_REQUIRED = "origin_installation_required"
#: The refusal code for a key file that does not parse as an Ed25519 private key.
KEY_MALFORMED = "origin_key_malformed"
#: What a person does about an upload that did not parse.
_UPLOAD_THE_KEY = ("Upload the private key the Origin App gave you when you created it, "
                   "including the BEGIN and END lines.")
#: What the page says when the upload is not a key file at all: a user API key, a team admin
#: key, an empty upload, or a key pasted without its BEGIN and END lines.
NOT_THE_INSTALLATION = (
    "The key is malformed: the upload does not parse as the Origin App's Ed25519 private key, "
    "because it is not a private key file — it has no BEGIN and END lines. A user API key or "
    "a team admin key does not act as the installation — it acts as a person or a team — so "
    "it is not stored. Install the Origin App in your namespace. " + _UPLOAD_THE_KEY)
#: The PEM armour a key file carries. An upload without it is not a key file.
_ARMOUR = b"-----BEGIN"
_ARMOUR_LABEL = re.compile(rb"-----BEGIN ([A-Z0-9 ]+)-----")
#: A key that parsed but is not Ed25519, named for the person who uploaded it.
_OTHER_KEYS = ((rsa.RSAPrivateKey, "an RSA key"), (ec.EllipticCurvePrivateKey, "an EC key"))


class OriginAppError(Exception):
    """A refusal with a stable `code` and a sentence a person can act on. Never carries a
    key or a token.

    `origin_error` is Origin's own error text when Origin gave one ("" when it did not, or
    when Origin was never asked). `reset_at` is set on `origin_rate_limited` only.
    """

    def __init__(self, code: str, detail: str, *, origin_error: str = "",
                 reset_at: datetime | None = None):
        self.code, self.detail = code, detail
        self.origin_error, self.reset_at = origin_error, reset_at
        super().__init__(detail)


class OriginTestMintFailed(OriginAppError):
    """The one test mint an install makes did not return a token, so nothing was saved.
    `code`, `origin_error` and `reset_at` are the failed mint's own."""


def _unreachable(how: str, *, origin_error: str = "") -> OriginAppError:
    """Origin could not be reached, and to try again: the one sentence for a timeout, a failed
    connection and a 5xx. It never quotes Origin's text — what a failing server or a gateway
    says is not Origin's answer about this app — but `origin_error` keeps it for the record."""
    return OriginAppError(UNREACHABLE, f"Origin could not be reached ({how}). Try again.",
                          origin_error=origin_error)


# ---- the key --------------------------------------------------------------------------------


def _malformed(why: str) -> OriginAppError:
    """The refusal for a key file that does not parse. Says the key is malformed and why;
    never quotes the upload or the parser's own message, either of which could carry key bytes."""
    return OriginAppError(
        KEY_MALFORMED,
        f"The key is malformed: the upload does not parse as an Ed25519 private key — {why}. "
        + _UPLOAD_THE_KEY)


def load_private_key(secret: str) -> Ed25519PrivateKey:
    """The upload as an Ed25519 private key, or an `OriginAppError` that says it is malformed.

    This is the whole check the box makes before it calls Origin: it makes no request, and
    every caller that goes on to Origin calls it first. PEM (PKCS#8) and OpenSSH encodings are
    read, with or without text before the BEGIN line.

    An upload with no BEGIN line is not a key file — a user API key and a team admin key are
    that — and is `INSTALLATION_REQUIRED`. A key file that does not parse as an Ed25519
    private key is `KEY_MALFORMED`, naming which of these it was: a public key or a
    certificate, a passphrase-protected key, an RSA, EC or other key, or a file that is
    truncated or altered.
    """
    data = (secret or "").strip().lstrip("\ufeff").encode()
    if _ARMOUR not in data:
        raise OriginAppError(INSTALLATION_REQUIRED, NOT_THE_INSTALLATION)
    key, encrypted = None, False
    for load in (serialization.load_pem_private_key, serialization.load_ssh_private_key):
        try:
            key = load(data + b"\n", password=None)
            break
        except TypeError:  # what both loaders raise for a key that needs a passphrase
            encrypted = True
        except (ValueError, UnicodeError, UnsupportedAlgorithm):
            continue
    if isinstance(key, Ed25519PrivateKey):
        return key
    if key is not None:
        kind = next((name for cls, name in _OTHER_KEYS if isinstance(key, cls)),
                    "a private key of another kind")
        raise _malformed(f"it is {kind}, and an Origin App signs with an Ed25519 key")
    if encrypted:
        raise _malformed("it is protected by a passphrase, which the box does not have")
    label = _ARMOUR_LABEL.search(data)
    label = label.group(1).decode() if label else ""
    if "PRIVATE KEY" not in label and ("PUBLIC KEY" in label or "CERTIFICATE" in label):
        what = "a certificate" if "CERTIFICATE" in label else "a public key"
        raise _malformed(f"it is {what}, not the private key")
    raise _malformed("the key file is truncated or was altered, so it cannot be read")


def fingerprint(key: Ed25519PrivateKey) -> str:
    """`SHA256:AA:BB:…` over the DER public key, as `github_app.fingerprint` spells it."""
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    digest = hashlib.sha256(der).hexdigest().upper()
    return "SHA256:" + ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _ids(app_id: str, origin_installation_id: str) -> tuple[str, str]:
    app_id, origin_installation_id = (app_id or "").strip(), (origin_installation_id or "").strip()
    if not app_id or not origin_installation_id:
        raise OriginAppError("origin_app_incomplete",
                             "an Origin App needs its app id and the id of its installation "
                             "in your namespace")
    return app_id, origin_installation_id


def _box_held_origin(db: Session, installation_id: str) -> Installation:
    """The installation a key may be stored on: it exists, is `origin`, and this box holds it."""
    inst = db.get(Installation, installation_id)
    if inst is None:
        raise OriginAppError("not_installed", f"this box has no installation {installation_id!r}")
    if inst.connector != "origin":
        raise OriginAppError("not_origin", f"installation {installation_id!r} is "
                                           f"{inst.connector!r}, not an Origin installation")
    if inst.holder != "box":
        raise OriginAppError("holder_elsewhere", f"installation {installation_id!r} is held by "
                                                 f"the {inst.holder or 'unknown'} holder, not this box")
    return inst


def store_key(db: Session, *, installation_id: str, app_id: str, origin_installation_id: str,
              secret: str) -> OriginAppKey:
    """Store the Origin App's private key for a box-held Origin installation. Flushes; the
    caller commits.

    Refuses, writing nothing: a secret that does not parse as an Ed25519 private key (a
    malformed key file, and a user API key or a team admin key), an installation that is not
    `origin`, one whose holder is not this box, and a missing app id or Origin installation id.
    """
    key = load_private_key(secret)
    app_id, origin_installation_id = _ids(app_id, origin_installation_id)
    inst = _box_held_origin(db, installation_id)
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


# ---- the app JWT ----------------------------------------------------------------------------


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


# ---- the rate limit --------------------------------------------------------------------------

#: `(app id, Origin installation id)` -> the reset. While an identity is inside it `exchange`
#: makes no request for it (GRPH-P136 "Origin": `origin_rate_limited`).
_rate_limited_until: dict[tuple[str, str], datetime] = {}
_lock = threading.Lock()


def reset_state() -> None:
    """Forget every recorded rate limit. Tests, and a fresh process."""
    with _lock:
        _rate_limited_until.clear()


def rate_limited_until(app_id: str, origin_installation_id: str, *,
                       now: datetime | None = None) -> datetime | None:
    """The reset this identity is still inside, or None. A reset that has passed is dropped."""
    now = _aware(now or utcnow())
    identity = (app_id, origin_installation_id)
    with _lock:
        until = _rate_limited_until.get(identity)
        if until is not None and until <= now:
            del _rate_limited_until[identity]
            until = None
    return until


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _rate_limited(until: datetime, *, asked: bool, origin_error: str = "") -> OriginAppError:
    said = f' Origin said: "{origin_error}".' if origin_error else ""
    how = ("Origin rate-limited this App installation" if asked else
           "Origin rate-limited this App installation earlier")
    return OriginAppError(
        RATE_LIMITED,
        f"{RATE_LIMITED} until {_iso(until)}: {how}, and no Origin call is made for it "
        f"before then.{said}",
        origin_error=origin_error, reset_at=until)


def _reset_from(resp: httpx.Response, now: datetime) -> datetime:
    """When Origin says the limit resets: `Retry-After` (seconds or an HTTP date), else
    `X-RateLimit-Reset` (epoch seconds), else `RATE_LIMIT_DEFAULT` from now. Never in the past."""
    reset = None
    retry_after = (resp.headers.get("retry-after") or "").strip()
    if retry_after:
        try:
            reset = now + timedelta(seconds=max(0.0, float(retry_after)))
        except (ValueError, OverflowError):
            try:
                reset = _aware(parsedate_to_datetime(retry_after))
            except (TypeError, ValueError):
                reset = None
    if reset is None:
        try:
            reset = datetime.fromtimestamp(float(resp.headers.get("x-ratelimit-reset") or ""),
                                           tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            reset = None
    if reset is None or reset <= now:
        reset = now + RATE_LIMIT_DEFAULT
    return reset


def _is_rate_limit(resp: httpx.Response) -> bool:
    if resp.status_code == 429:
        return True
    return (resp.status_code == 403
            and (resp.headers.get("x-ratelimit-remaining") or "").strip() == "0")


# ---- minting --------------------------------------------------------------------------------


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def origin_error_text(resp: httpx.Response, *, never: tuple[str, ...] = ()) -> str:
    """Origin's own error text from an answer that is not a token: the body's `message`,
    `error`, `error_description` or `detail` (an `error` object's `message` too), else a
    plain-text body. One line, at most `ORIGIN_ERROR_MAX` characters, "" when Origin said
    nothing. Any string in `never` (the app JWT) is cut out, should Origin echo it."""
    text = ""
    try:
        data = resp.json()
    except ValueError:
        data = None
        if "html" not in (resp.headers.get("content-type") or "").lower():
            text = resp.text or ""
    if isinstance(data, dict):
        for name in ("message", "error", "error_description", "detail"):
            value = data.get(name)
            if isinstance(value, dict):
                value = value.get("message") or value.get("detail")
            if isinstance(value, str) and value.strip():
                text = value
                break
    elif isinstance(data, str):
        text = data
    for secret in never:
        if secret:
            text = text.replace(secret, "[removed]")
    text = " ".join(text.split())
    if len(text) > ORIGIN_ERROR_MAX:
        text = text[:ORIGIN_ERROR_MAX - 1].rstrip() + "…"
    return text


def exchange(app_id: str, origin_installation_id: str, key: Ed25519PrivateKey, *,
             transport: httpx.BaseTransport | None = None,
             now: datetime | None = None) -> OriginToken:
    """Sign the app JWT with `key` and exchange it at Origin for an installation token.

    The one call to Origin's create-installation-access-token endpoint: `mint` makes it with
    the stored key, `install` makes it with the uploaded key before anything is saved. Reads
    and writes no row. Raises `OriginAppError` naming why — with Origin's own error text when
    Origin gave one — when Origin refuses, rate-limits, or answers without an `oit_` token.
    A timeout, a failed connection and a 5xx are `origin_unreachable` ("could not be reached
    … Try again"), never worded as a rejection. Inside a recorded rate limit it raises
    `origin_rate_limited` without a request.
    """
    now = _aware(now or utcnow())
    identity = (app_id, origin_installation_id)
    until = rate_limited_until(app_id, origin_installation_id, now=now)
    if until is not None:
        raise _rate_limited(until, asked=False)
    signed, jwt_exp = app_jwt(app_id, key, now=now)
    url = API + TOKEN_PATH.format(installation=quote(origin_installation_id, safe=""))
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport) as client:
            resp = client.post(url, headers={"Authorization": f"Bearer {signed}",
                                             "Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise _unreachable(type(exc).__name__) from None
    if resp.status_code not in (200, 201):
        said = origin_error_text(resp, never=(signed,))
        quoted = f' Origin said: "{said}".' if said else ""
        if _is_rate_limit(resp):
            until = _reset_from(resp, now)
            with _lock:
                _rate_limited_until[identity] = max(
                    until, _rate_limited_until.get(identity, until))
            raise _rate_limited(until, asked=True, origin_error=said)
        if resp.status_code >= 500:
            raise _unreachable(f"it answered {resp.status_code}", origin_error=said)
        if resp.status_code in (401, 403):
            raise OriginAppError(
                "origin_refused",
                f"Origin refused the app JWT ({resp.status_code}).{quoted} Check the app id "
                f"and that the App is still installed in the namespace.", origin_error=said)
        raise OriginAppError("origin_error", f"Origin answered {resp.status_code}.{quoted}",
                             origin_error=said)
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


def mint(db: Session, *, installation_id: str, transport: httpx.BaseTransport | None = None,
         now: datetime | None = None) -> OriginToken:
    """Sign the app JWT with the stored key and exchange it for an installation token.

    Raises `OriginAppError` naming why when there is no key, the key no longer opens, Origin
    refuses, rate-limits or does not answer, or what comes back is not an `oit_` token.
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
    return exchange(row.app_id, row.origin_installation_id, load_private_key(pem),
                    transport=transport, now=now)


# ---- the install ----------------------------------------------------------------------------


def install(db: Session, *, app_id: str, origin_installation_id: str, secret: str,
            installation_id: str | None = None, account_label: str = "",
            permissions: list[str] | None = None, grants: list[dict] | None = None,
            transport: httpx.BaseTransport | None = None,
            now: datetime | None = None) -> OriginAppKey:
    """Install the Origin App on this box, the holder: mint one test token, then save.

    With no `installation_id` this saves a new box-held `origin` installation and its key
    together. With one, it stores the key on that installation, which must already be a
    box-held `origin` installation. Either way **the test mint comes before any write**: the
    uploaded key signs the app JWT and Origin is asked for a token. When that fails
    `OriginTestMintFailed` is raised with the mint's code and Origin's own error text, and
    nothing was written — no installation, no key, no fingerprint. The test token is dropped.

    Everything the box can refuse on its own is refused before Origin is asked. The upload is
    parsed first: one that does not parse as an Ed25519 private key is refused as malformed
    (`KEY_MALFORMED`, or `INSTALLATION_REQUIRED` for an upload that is no key file) and no
    call to Origin is made, so a failure after that point is Origin's answer about a key that
    parsed. Then a missing app id or installation id, an unknown, non-origin or org-held
    target, and grants a local save would refuse. Flushes; the caller commits.
    """
    key = load_private_key(secret)
    app_id, origin_installation_id = _ids(app_id, origin_installation_id)
    if installation_id is not None:
        _box_held_origin(db, installation_id)
    else:
        # The grants a local save would refuse are refused here, before Origin is asked.
        projects._clean_grants(grants, strict=True)
    try:
        exchange(app_id, origin_installation_id, key, transport=transport, now=now)
    except OriginAppError as e:
        raise OriginTestMintFailed(e.code, e.detail, origin_error=e.origin_error,
                                   reset_at=e.reset_at) from None
    if installation_id is None:
        installation_id = projects.save_installation(
            db, connector="origin", shelf="forge", account_label=account_label,
            permissions=permissions, holder="box", grants=grants).id
    return store_key(db, installation_id=installation_id, app_id=app_id,
                     origin_installation_id=origin_installation_id, secret=secret)
