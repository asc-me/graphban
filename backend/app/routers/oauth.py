"""OAuth discovery for the MCP endpoint (GRPH-3068, P148 Discovery).

Mounted at the root, not under /api: RFC 9728 and RFC 8414 put the documents under
`/.well-known/`, and the MCP specification has clients look there. Every address in them is
built from the stored sign-in address (`services/mcp_signin`), never from the Host header.

A request over plain HTTP, or on a box with no HTTPS address, gets 404: sign-in is HTTPS only,
and there is no sign-in address to describe.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.services import mcp_signin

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
    return mcp_signin.authorization_server(_address(request, db))
