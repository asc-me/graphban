"""The MCP sign-in address and the OAuth discovery documents built from it (GRPH-3068, P148
Discovery).

Owner decisions this module holds (2026-12-25):
- Sign-in requires HTTPS and uses the HTTPS address the box already serves. API keys keep
  working over plain HTTP.
- Clients use ONE sign-in address, chosen by an admin in Settings, HTTPS. Its starting value
  is the HTTPS address the box reports. Every address in the metadata is built from it and
  never from a request's Host header, so a forged Host cannot point a client anywhere else.

The documents are protected resource metadata (RFC 9728) for the MCP endpoint and
authorization server metadata (RFC 8414). The issuer is the sign-in address itself, so the
server metadata lives at the root `/.well-known/` paths with no path suffix to insert.
"""
# area: accounts
from __future__ import annotations

from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.config import settings
from app.models import McpSignin, TlsAuthority, utcnow

_ROW_ID = "box"

MCP_PATH = "/api/mcp"
PRM_PATH = "/.well-known/oauth-protected-resource"
AS_PATH = "/.well-known/oauth-authorization-server"
OIDC_PATH = "/.well-known/openid-configuration"
# Read-only or read and write: the two choices the approval page offers (P148 Approval).
SCOPES = ("mcp:read", "mcp:write")


class AddressRefused(ValueError):
    pass


def _origin(host: str, port: int | None) -> str:
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    return f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"


def normalise(raw: str) -> str:
    """An https origin, lower-cased, with no path, query, fragment or credentials. Raises
    AddressRefused naming what is wrong."""
    value = (raw or "").strip()
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise AddressRefused(f"{value!r} is not a web address")
    if parts.scheme.lower() != "https":
        raise AddressRefused("the sign-in address must start with https:// — sign-in needs HTTPS")
    if not parts.hostname:
        raise AddressRefused(f"{value!r} names no host")
    if parts.username or parts.password:
        raise AddressRefused("the sign-in address cannot carry a user name or password")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise AddressRefused("the sign-in address is the box's address alone: no path, query or fragment")
    return _origin(parts.hostname.lower().rstrip("."), port)


def reported_address(db: Session) -> str | None:
    """The HTTPS address the box reports in Settings, HTTPS — the starting value. An active
    uploaded or Let's Encrypt certificate's box address wins over the box CA's first name,
    because that is the certificate the front end serves."""
    if settings.hosted_mode:
        return None
    from app.services import tls_byo, tls_names  # lazy: tls_* import heavier modules

    port = settings.web_https_port
    custom = tls_byo._row(db)
    if custom is not None and custom.state == "active" and custom.box_address:
        return _origin(custom.box_address, port)
    row = db.get(TlsAuthority, "box")
    if row is None or not row.leaf_cert:
        return None
    names = tls_names.list_names(db)
    if not names:
        return None
    return _origin(names[0].name, port)


def _row(db: Session) -> McpSignin | None:
    return db.get(McpSignin, _ROW_ID)


def address(db: Session) -> str | None:
    """The sign-in address, or None when sign-in is off (no HTTPS address on this box)."""
    if settings.hosted_mode:
        return None
    row = _row(db)
    if row is not None and row.address:
        return row.address
    return reported_address(db)


def state(db: Session) -> dict:
    """The Settings read: what clients sign in at, and when that is nothing, why."""
    reported = reported_address(db)
    row = _row(db)
    chosen = row.address if row is not None and row.address else ""
    current = None if settings.hosted_mode else (chosen or reported)
    reason = ""
    if current is None:
        reason = ("sign-in is managed by the hosted deployment's operator" if settings.hosted_mode
                  else "this box has no HTTPS address yet, and sign-in needs HTTPS; "
                       "API keys keep working over plain HTTP")
    return {
        "enabled": current is not None,
        "address": current,
        "chosen": chosen,
        "reported": reported,
        "reason": reason,
        "mcp_url": f"{current}{MCP_PATH}" if current else None,
        "metadata_url": resource_metadata_url(current) if current else None,
    }


def set_address(db: Session, raw: str | None, by: str) -> dict:
    """Choose the sign-in address. Empty goes back to the reported HTTPS address."""
    value = normalise(raw) if (raw or "").strip() else ""
    row = _row(db)
    if row is None:
        row = McpSignin(id=_ROW_ID)
        db.add(row)
    row.address, row.updated_by, row.updated_at = value, by, utcnow()
    db.commit()
    return state(db)


def resource_metadata_url(addr: str) -> str:
    """RFC 9728 §3.1: the well-known path inserted before the resource's own path."""
    return f"{addr}{PRM_PATH}{MCP_PATH}"


def www_authenticate(addr: str) -> str:
    """The challenge an unauthenticated MCP request gets at the sign-in address (RFC 9728 §5.1)."""
    return (f'Bearer resource_metadata="{resource_metadata_url(addr)}", '
            f'scope="{" ".join(SCOPES)}"')


def protected_resource(addr: str) -> dict:
    return {
        "resource": f"{addr}{MCP_PATH}",
        "authorization_servers": [addr],
        "scopes_supported": list(SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_name": "Graphban",
    }


def authorization_server(addr: str) -> dict:
    """RFC 8414. The endpoints named here are served by the later P148 sections (client
    registration, approval, tokens); this document is where a client learns their addresses."""
    oauth = f"{addr}/api/oauth"
    return {
        "issuer": addr,
        "authorization_endpoint": f"{oauth}/authorize",
        "token_endpoint": f"{oauth}/token",
        "registration_endpoint": f"{oauth}/register",
        "scopes_supported": list(SCOPES),
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
    }


def over_https(headers, scheme: str) -> bool:
    """Whether the request reached the box over HTTPS. Caddy sets X-Forwarded-Proto from the
    listener it answered on and overwrites any value the caller sent."""
    proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or (not proto and scheme == "https")
