"""OAuth discovery for the MCP endpoint (GRPH-3068, P148 Discovery).

Mounted at the root, not under /api: RFC 9728 and RFC 8414 put the documents under
`/.well-known/`, and the MCP specification has clients look there. Every address in them is
built from the stored sign-in address (`services/mcp_signin`), never from the Host header.

A request over plain HTTP, or on a box with no HTTPS address, gets 404: sign-in is HTTPS only,
and there is no sign-in address to describe.

Client registration (GRPH-3069, P148): `POST /api/oauth/register` is RFC 7591 Dynamic Client
Registration, rate-limited by caller address because it needs no sign-in, and the admin switch
for Client ID Metadata Documents (`services/oauth_clients`).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import User
from app.security.deps import get_current_user
from app.security.net import client_ip
from app.services import mcp_signin, oauth_clients, ratelimit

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
