"""MCP client registration (GRPH-3069, P148 Client registration).

Two routes make a client known to the box:

- **Client ID Metadata Documents** (the main route; the 2026-07-28 MCP specification prefers
  them). The client's `client_id` is the https address of a JSON document describing it. The
  box fetches it the first time the client asks a person to sign in, checks that the
  document's own `client_id` is that address, and caches it in `oauth_clients`.
- **Dynamic Client Registration** (RFC 7591), the fallback for a box with no internet access,
  which cannot fetch a document. `POST /api/oauth/register` returns a random `client_id`. A
  dynamically registered client nobody approves is refused after one day.

Owner decisions this module holds (2026-12-25): an admin can turn metadata documents off,
and the box then advertises dynamic registration only. A person cannot type in a client ID
by hand: a client is either a metadata document address or a registered id.

Fetching a metadata document is an outbound request to an address a stranger chose, so it is
HTTPS only, refuses private and loopback addresses BEFORE any request is sent, connects to
the address it checked (no second DNS lookup to rebind), follows no redirects, and has a size
and a time limit.

Redirect addresses must match a registered one exactly, except that a loopback address may
use any port (RFC 8252 §7.3: a native client picks a free port at sign-in time).
"""
# area: accounts
from __future__ import annotations

import ipaddress
import json
import secrets
import socket
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from app.models import McpSignin, OAuthClient, utcnow

DYNAMIC_TTL = timedelta(days=1)  # an unapproved dynamic client is refused after this
CACHE_TTL = timedelta(hours=1)  # a cached metadata document is refetched after this
MAX_DOCUMENT_BYTES = 64 * 1024
FETCH_TIMEOUT_SECONDS = 5.0
MAX_REDIRECT_URIS = 20
MAX_CLIENT_ID_LENGTH = 512
REGISTER_RATE_PER_MIN = 10  # per caller address: registration needs no sign-in

_ROW_ID = "box"  # the one mcp_signin row (services/mcp_signin)
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_FORBIDDEN_SCHEMES = {"javascript", "data", "file", "vbscript", "about", "blob"}
_GRANTS = {"authorization_code", "refresh_token"}

FETCH_HINT = ("An admin can turn metadata documents off in Settings, HTTPS, so clients "
              "register with the box instead, or the client can connect with an API key.")


class ClientRefused(ValueError):
    """The sign-in endpoint will not accept this client. `str()` names the reason; `hint`,
    when set, says what a person can do about it."""

    def __init__(self, reason: str, hint: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.hint = hint

    def message(self) -> str:
        return f"{self.reason} {self.hint}".strip()


class RegistrationRefused(ValueError):
    """RFC 7591 §3.2.2: `error` is `invalid_redirect_uri` or `invalid_client_metadata`."""

    def __init__(self, error: str, description: str):
        super().__init__(description)
        self.error = error
        self.description = description


class FetchRefused(ValueError):
    """A metadata document could not be fetched or was not acceptable; names why."""


# --- the admin switch ---------------------------------------------------------------------


def metadata_documents_on(db: Session) -> bool:
    row = db.get(McpSignin, _ROW_ID)
    return True if row is None or row.metadata_documents is None else bool(row.metadata_documents)


def set_metadata_documents(db: Session, on: bool, by: str) -> dict:
    row = db.get(McpSignin, _ROW_ID)
    if row is None:
        row = McpSignin(id=_ROW_ID, address="")
        db.add(row)
    row.metadata_documents, row.updated_by, row.updated_at = bool(on), by, utcnow()
    db.commit()
    return {"metadata_documents": bool(on)}


def advertise(db: Session, document: dict) -> dict:
    """Add the registration routes to RFC 8414 server metadata. Dynamic registration is
    always advertised (`registration_endpoint`, already in the document); metadata documents
    only while they are on."""
    out = dict(document)
    if metadata_documents_on(db):
        out["client_id_metadata_document_supported"] = True
    else:
        out.pop("client_id_metadata_document_supported", None)
    return out


# --- redirect addresses -------------------------------------------------------------------


def _is_loopback_host(host: str | None) -> bool:
    return (host or "").lower().strip("[]") in _LOOPBACK_HOSTS


def check_redirect_uri(raw) -> str:
    """A redirect address a client may register. https anywhere, http only on loopback, or a
    private-use scheme for a native app; never a fragment, credentials, or a script/data
    scheme. Raises RegistrationRefused(invalid_redirect_uri)."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 1000:
        raise RegistrationRefused("invalid_redirect_uri", "each redirect_uri must be a non-empty address")
    value = raw.strip()
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 — raises on a bad port
    except ValueError:
        raise RegistrationRefused("invalid_redirect_uri", f"{value!r} is not an address")
    scheme = parts.scheme.lower()
    if not scheme or scheme in _FORBIDDEN_SCHEMES:
        raise RegistrationRefused("invalid_redirect_uri", f"{value!r} has no usable scheme")
    if parts.fragment or "#" in value:
        raise RegistrationRefused("invalid_redirect_uri", f"{value!r} has a fragment")
    if parts.username or parts.password:
        raise RegistrationRefused("invalid_redirect_uri", f"{value!r} carries credentials")
    if scheme in ("http", "https") and not parts.hostname:
        raise RegistrationRefused("invalid_redirect_uri", f"{value!r} names no host")
    if scheme == "http" and not _is_loopback_host(parts.hostname):
        raise RegistrationRefused("invalid_redirect_uri",
                                  f"{value!r} is plain http on a host that is not loopback")
    return value


def redirect_matches(registered: list, given: str) -> bool:
    """Exact match against a registered address, except that a loopback http(s) address may
    use any port. Nothing else is normalised: case, trailing slash and query must match."""
    if not isinstance(given, str) or not given:
        return False
    if given in (registered or []):
        return True
    try:
        g = urlsplit(given)
        g.port  # noqa: B018
    except ValueError:
        return False
    if g.scheme not in ("http", "https") or not _is_loopback_host(g.hostname) or g.fragment:
        return False
    for reg in registered or []:
        try:
            r = urlsplit(reg)
        except ValueError:
            continue
        if (r.scheme == g.scheme and _is_loopback_host(r.hostname)
                and (r.hostname or "").lower() == (g.hostname or "").lower()
                and r.path == g.path and r.query == g.query
                and not r.username and not g.username):
            return True
    return False


# --- Client ID Metadata Documents ---------------------------------------------------------


def is_metadata_client_id(client_id: str) -> bool:
    return isinstance(client_id, str) and client_id.lower().startswith("https://")


def check_metadata_address(url: str):
    """The checks a metadata document address must pass before anything is resolved. Returns
    the split address. Raises FetchRefused naming the problem."""
    if len(url) > MAX_CLIENT_ID_LENGTH:
        raise FetchRefused(f"the client ID is longer than {MAX_CLIENT_ID_LENGTH} characters")
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018
    except ValueError:
        raise FetchRefused("the client ID is not a web address")
    if parts.scheme != "https":
        raise FetchRefused("a metadata document address must be https")
    if not parts.hostname:
        raise FetchRefused("the client ID names no host")
    if parts.username or parts.password:
        raise FetchRefused("the client ID carries a user name or password")
    if parts.fragment or "#" in url:
        raise FetchRefused("the client ID has a fragment")
    if parts.path in ("", "/"):
        raise FetchRefused("a metadata document address must have a path")
    if any(seg in (".", "..") for seg in parts.path.split("/")):
        raise FetchRefused("the client ID has a dot segment in its path")
    return parts


def _refused_address(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (not ip.is_global or ip.is_loopback or ip.is_private or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _resolve(host: str, port: int) -> list[str]:
    """Every address a name resolves to. Monkeypatched by tests."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({info[4][0].split("%", 1)[0] for info in infos})


def public_address(host: str, port: int) -> str:
    """The one public address to connect to. Refuses when ANY address the name resolves to is
    private, loopback, link-local or otherwise not public — before any request is sent."""
    try:
        addrs = _resolve(host, port)
    except (OSError, UnicodeError) as e:
        raise FetchRefused(f"{host} does not resolve ({e.__class__.__name__})")
    if not addrs:
        raise FetchRefused(f"{host} does not resolve")
    for a in addrs:
        try:
            ip = ipaddress.ip_address(a)
        except ValueError:
            raise FetchRefused(f"{host} resolves to {a!r}, which is not an address")
        if _refused_address(ip):
            raise FetchRefused(f"{host} resolves to {a}, a private or loopback address; the box "
                               "does not send requests there")
    return addrs[0]


def _http_get(url: str, *, host: str, ip: str, port: int) -> tuple[int, str, bytes]:
    """GET `url` by connecting to `ip` (already checked) with TLS verified for `host`. No
    redirects, no proxies from the environment, a time limit over the whole read and a size
    limit. Returns (status, content type, body); a body over the limit raises FetchRefused.
    Monkeypatched by tests."""
    parts = urlsplit(url)
    ip_host = f"[{ip}]" if ":" in ip else ip
    target = parts._replace(netloc=f"{ip_host}:{port}").geturl()
    host_header = parts.hostname if port == 443 else f"{parts.hostname}:{port}"
    deadline = time.monotonic() + FETCH_TIMEOUT_SECONDS
    with httpx.Client(timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=False, trust_env=False) as c:
        with c.stream("GET", target, headers={"Host": host_header, "Accept": "application/json"},
                      extensions={"sni_hostname": host}) as resp:
            body = b""
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > MAX_DOCUMENT_BYTES:
                    raise FetchRefused(f"the document is larger than {MAX_DOCUMENT_BYTES // 1024} KiB")
                if time.monotonic() > deadline:
                    raise FetchRefused(f"the document took longer than {FETCH_TIMEOUT_SECONDS:g} s")
            return resp.status_code, resp.headers.get("content-type", ""), body


def fetch_document(url: str) -> dict:
    """Fetch and check one metadata document. Raises FetchRefused naming why it was not used."""
    parts = check_metadata_address(url)
    port = parts.port or 443
    ip = public_address(parts.hostname, port)
    try:
        status, _ctype, body = _http_get(url, host=parts.hostname, ip=ip, port=port)
    except FetchRefused:
        raise
    except httpx.TimeoutException:
        raise FetchRefused(f"{parts.hostname} did not answer within {FETCH_TIMEOUT_SECONDS:g} s")
    except httpx.HTTPError as e:
        raise FetchRefused(f"could not reach {parts.hostname} ({e.__class__.__name__})")
    if 300 <= status < 400:
        raise FetchRefused(f"{parts.hostname} answered with a redirect ({status}); redirects are not followed")
    if status != 200:
        raise FetchRefused(f"{parts.hostname} answered {status}")
    try:
        doc = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise FetchRefused("the document is not JSON")
    return check_document(url, doc)


def check_document(url: str, doc) -> dict:
    """A fetched document's contents. Raises FetchRefused naming the problem."""
    if not isinstance(doc, dict):
        raise FetchRefused("the document is not a JSON object")
    if doc.get("client_id") != url:
        raise FetchRefused("the document's client_id is not the address it was fetched from")
    method = doc.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise FetchRefused(f"token_endpoint_auth_method {method!r} is not supported; this box "
                           "accepts public clients (\"none\") only")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECT_URIS:
        raise FetchRefused(f"the document must list 1 to {MAX_REDIRECT_URIS} redirect_uris")
    try:
        checked = [check_redirect_uri(u) for u in uris]
    except RegistrationRefused as e:
        raise FetchRefused(f"the document's redirect_uris are not acceptable: {e.description}")
    name = doc.get("client_name", "")
    return {
        "client_name": name.strip()[:200] if isinstance(name, str) else "",
        "client_uri": _optional_https(doc.get("client_uri")),
        "redirect_uris": checked,
    }


def _optional_https(value) -> str:
    if isinstance(value, str) and value.startswith("https://") and len(value) <= 512:
        return value
    return ""


# --- the sign-in endpoint's check ---------------------------------------------------------


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _metadata_client(db: Session, client_id: str) -> OAuthClient:
    if not metadata_documents_on(db):
        raise ClientRefused("This box has client metadata documents turned off, so a client "
                            "ID that is a web address is not accepted.",
                            "The client should register with the box, or connect with an API key.")
    row = db.get(OAuthClient, client_id)
    fetched = _aware(row.fetched_at) if row is not None else None
    if row is not None and row.kind == "metadata" and fetched and utcnow() - fetched < CACHE_TTL:
        return row
    try:
        doc = fetch_document(client_id)
    except FetchRefused as e:
        raise ClientRefused(f"The client's metadata document could not be used: {e}.", FETCH_HINT)
    if row is None:
        row = OAuthClient(client_id=client_id, kind="metadata", created_at=utcnow())
        db.add(row)
    row.kind = "metadata"
    row.client_name, row.client_uri = doc["client_name"], doc["client_uri"]
    row.redirect_uris, row.fetched_at, row.expires_at = doc["redirect_uris"], utcnow(), None
    db.commit()
    return row


def client_for_signin(db: Session, client_id: str, redirect_uri: str) -> OAuthClient:
    """The client the sign-in (authorization) endpoint is asked about, or ClientRefused
    naming why it is not accepted. A metadata document address is accepted without
    registering first; any other client ID must have been registered with this box."""
    if not isinstance(client_id, str) or not client_id:
        raise ClientRefused("The request names no client.")
    if is_metadata_client_id(client_id):
        row = _metadata_client(db, client_id)
    else:
        row = db.get(OAuthClient, client_id)
        if row is None or row.kind != "dynamic":
            raise ClientRefused("This client is not known to the box. A client is either the "
                                "address of its metadata document or registered with the box; "
                                "a client ID cannot be entered by hand.")
        expires = _aware(row.expires_at)
        if row.approved_at is None and expires is not None and utcnow() >= expires:
            raise ClientRefused("This client registered more than a day ago and nobody approved "
                                "it, so its registration has expired.",
                                "The client can register again.")
    if not redirect_matches(row.redirect_uris or [], redirect_uri):
        raise ClientRefused("The redirect address is not one this client registered.")
    return row


# --- Dynamic Client Registration (RFC 7591) -----------------------------------------------


def register(db: Session, body, registered_from: str = "") -> dict:
    """Register a public client and return the RFC 7591 §3.2.1 response. Raises
    RegistrationRefused."""
    if not isinstance(body, dict):
        raise RegistrationRefused("invalid_client_metadata", "the body must be a JSON object")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECT_URIS:
        raise RegistrationRefused("invalid_redirect_uri",
                                  f"redirect_uris must list 1 to {MAX_REDIRECT_URIS} addresses")
    checked = [check_redirect_uri(u) for u in uris]
    method = body.get("token_endpoint_auth_method", "none")
    if method != "none":
        raise RegistrationRefused("invalid_client_metadata",
                                  f"token_endpoint_auth_method {method!r} is not supported; "
                                  "only public clients (\"none\") can register")
    grants = body.get("grant_types", ["authorization_code"])
    if not isinstance(grants, list) or not grants or not set(grants) <= _GRANTS:
        raise RegistrationRefused("invalid_client_metadata",
                                  "grant_types may only be authorization_code and refresh_token")
    responses = body.get("response_types", ["code"])
    if responses != ["code"]:
        raise RegistrationRefused("invalid_client_metadata", "response_types must be [\"code\"]")
    name = body.get("client_name", "")
    if not isinstance(name, str):
        raise RegistrationRefused("invalid_client_metadata", "client_name must be text")
    now = utcnow()
    row = OAuthClient(
        client_id=f"gbc_{secrets.token_urlsafe(24)}", kind="dynamic",
        client_name=name.strip()[:200], client_uri=_optional_https(body.get("client_uri")),
        redirect_uris=checked, registered_from=(registered_from or "")[:64],
        created_at=now, expires_at=now + DYNAMIC_TTL,
    )
    db.add(row)
    db.commit()
    return {
        "client_id": row.client_id,
        "client_id_issued_at": int(now.timestamp()),
        "client_name": row.client_name,
        "redirect_uris": checked,
        "grant_types": grants,
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",  # nosec B105 — the RFC 7591 auth method name, not a secret
    }
