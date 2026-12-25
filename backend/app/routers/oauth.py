"""OAuth discovery for the MCP endpoint (GRPH-3068, P148 Discovery).

Mounted at the root, not under /api: RFC 9728 and RFC 8414 put the documents under
`/.well-known/`, and the MCP specification has clients look there. Every address in them is
built from the stored sign-in address (`services/mcp_signin`), never from the Host header.

A request over plain HTTP, or on a box with no HTTPS address, gets 404: sign-in is HTTPS only,
and there is no sign-in address to describe.

Client registration (GRPH-3069, P148): `POST /api/oauth/register` is RFC 7591 Dynamic Client
Registration, rate-limited by caller address because it needs no sign-in, and the admin switch
for Client ID Metadata Documents (`services/oauth_clients`).

Tokens (GRPH-3072, P148): `POST /api/oauth/token` exchanges an authorization code (PKCE S256)
or a refresh token (`services/oauth_tokens`). Parameters come in the form body only: one in
the web address is refused, so a secret never lands in a log line.
"""
from __future__ import annotations

from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import User
from app.security.deps import get_current_user
from app.security.net import client_ip
from app.services import mcp_signin, oauth_clients, oauth_tokens, ratelimit

router = APIRouter(tags=["oauth"])


def _address(request: Request, db: Session) -> str:
    addr = mcp_signin.address(db)
    if addr is None or not mcp_signin.over_https(request.headers, request.url.scheme):
        raise HTTPException(404, "sign-in is off: it needs the box's HTTPS address")
    return addr


@router.get(mcp_signin.PRM_PATH)
@router.get(mcp_signin.PRM_PATH + mcp_signin.MCP_PATH)
def protected_resource_metadata(request: Request, db: Session = Depends(get_db)):
    return mcp_signin.protected_resource(_address(request, db))


@router.get(mcp_signin.AS_PATH)
@router.get(mcp_signin.OIDC_PATH)
def authorization_server_metadata(request: Request, db: Session = Depends(get_db)):
    return oauth_clients.advertise(db, mcp_signin.authorization_server(_address(request, db)))


@router.post("/api/oauth/register", status_code=201)
async def register_client(request: Request, db: Session = Depends(get_db)):
    """RFC 7591 Dynamic Client Registration for public clients. Errors are the RFC's
    `{error, error_description}` bodies, not `{detail}`."""
    _address(request, db)
    ip = client_ip(request)
    if not ratelimit.allow(f"oauth:register:ip:{ip}", oauth_clients.REGISTER_RATE_PER_MIN):
        return JSONResponse({"error": "slow_down",
                             "error_description": "too many registrations from this address; "
                                                  "try again in a minute"},
                            status_code=429, headers={"Retry-After": "60"})
    try:
        body = await request.json()
    except ValueError:
        body = None
    try:
        out = oauth_clients.register(db, body, registered_from=ip)
    except oauth_clients.RegistrationRefused as e:
        return JSONResponse({"error": e.error, "error_description": e.description}, status_code=400)
    return JSONResponse(out, status_code=201,
                        headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _token_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description},
                        status_code=status, headers=_NO_STORE)


@router.post("/api/oauth/token")
async def token(request: Request, db: Session = Depends(get_db)):
    """RFC 6749 §3.2 token endpoint for public clients: `authorization_code` (with the PKCE
    `code_verifier`) and `refresh_token`. Errors are `{error, error_description}`."""
    addr = _address(request, db)
    if request.url.query:
        return _token_error("invalid_request", "parameters in the web address are not "
                            "accepted; send them form-encoded in the request body")
    raw = (await request.body()).decode("utf-8", "replace")
    form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items() if v}
    grant = form.get("grant_type", "")
    try:
        if grant == "authorization_code":
            out = oauth_tokens.exchange_code(
                db, addr=addr, code=form.get("code", ""), code_verifier=form.get("code_verifier"),
                redirect_uri=form.get("redirect_uri"), client_id=form.get("client_id"),
                resource_param=form.get("resource"))
        elif grant == "refresh_token":
            out = oauth_tokens.refresh(
                db, addr=addr, refresh_token=form.get("refresh_token", ""),
                client_id=form.get("client_id"), resource_param=form.get("resource"))
        else:
            return _token_error("unsupported_grant_type",
                                "grant_type must be authorization_code or refresh_token")
    except oauth_tokens.TokenRefused as e:
        return _token_error(e.error, e.description, e.status)
    return JSONResponse(out, headers=_NO_STORE)


class MetadataDocumentsIn(BaseModel):
    on: bool


def _operator(user: User = Depends(get_current_user)) -> User:
    if settings.hosted_mode:
        raise HTTPException(404, "MCP sign-in settings are a self-hosted feature")
    return user


@router.get("/api/oauth/metadata-documents")
def metadata_documents(db: Session = Depends(get_db), user: User = Depends(_operator)):
    return {"metadata_documents": oauth_clients.metadata_documents_on(db)}


@router.put("/api/oauth/metadata-documents")
def set_metadata_documents(body: MetadataDocumentsIn, db: Session = Depends(get_db),
                           user: User = Depends(_operator)):
    """Turn Client ID Metadata Documents on or off. Off, the server metadata advertises
    dynamic registration only, and a client ID that is a web address is refused."""
    return oauth_clients.set_metadata_documents(db, body.on, user.id)
