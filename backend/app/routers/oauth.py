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

Approval (GRPH-3070, P148): `GET /api/oauth/authorize` hands the client's request to the web
app's approval page (`/oauth/authorize`). The page asks `POST /api/oauth/authorize/request`
what to show and approves with `POST /api/oauth/authorize`. Both need a signed-in session:
an API key cannot approve.

Managing connections (GRPH-3076, P148): `GET /api/oauth/connections` lists the live
connections a signed-in person may manage — the ones they approved and every one on a project
they administer — and `DELETE /api/oauth/connections/{id}` ends one: its access token, refresh
token and any unused code stop working at once. Both need a signed-in session; an API key and
an MCP sign-in token are refused.
"""
from __future__ import annotations

from typing import Literal
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.errors import Refused
from app.models import OAuthConnection, Project, User, utcnow
from app.security import authz
from app.security.apikey import is_api_key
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


# ---------------------------------------------------------------- approval (GRPH-3070)

CONSENT_PAGE = "/oauth/authorize"
NOT_VERIFIED = ("This name was supplied by the client and is not verified. Check the return "
                "address before you approve.")
#: The registry rule (`services/rules.py`) every approval refusal names.
APPROVAL_RULE = "keys.signin_approval"
WRITE_RULE = "keys.signin_write_needs_write"
API_KEY_CANNOT_APPROVE = ("approving an MCP client needs a signed-in session; "
                          "an API key cannot approve")


def _signed_in_person(request: Request, authorization: str | None = Header(default=None),
                      db: Session = Depends(get_db)) -> User:
    """A person signed in to the web app, and nothing else. An API key — in `X-API-Key` or as
    a Bearer — is refused by name: a key has no person present to approve anything."""
    bearer = (authorization or "").split(" ", 1)[1].strip() if (
        (authorization or "").lower().startswith("bearer ")) else ""
    if request.headers.get("x-api-key") and not oauth_tokens.is_oauth_token(
            request.headers.get("x-api-key")):
        raise Refused(403, API_KEY_CANNOT_APPROVE, rule_id=APPROVAL_RULE,
                      hint="sign in to the web app and approve the client there")
    if bearer and is_api_key(bearer):
        raise Refused(403, API_KEY_CANNOT_APPROVE, rule_id=APPROVAL_RULE,
                      hint="sign in to the web app and approve the client there")
    return get_current_user(request=request, authorization=authorization, db=db)


class AuthorizeRequest(BaseModel):
    """The client's authorization request (RFC 6749 §4.1.1 with PKCE), as the page read it
    from the web address the client sent the person to."""
    client_id: str = ""
    redirect_uri: str = ""
    response_type: str = "code"
    scope: str = ""
    state: str | None = None
    code_challenge: str | None = None
    code_challenge_method: str | None = None
    resource: str | None = None


class ApproveIn(AuthorizeRequest):
    project_id: str
    access: Literal["read", "write"] = "read"


def _asked(scope: str) -> list[str]:
    return [s for s in (scope or "").split() if s]


def _offers_write(scope: str) -> bool:
    """Write is offered when the client asks for it, or asks for nothing in particular."""
    asked = _asked(scope)
    return not asked or "mcp:write" in asked


def _checked(db: Session, addr: str, req: AuthorizeRequest):
    """The client, if the request is one this box would issue a code for; else 400 naming
    why. Never a redirect: an unchecked return address is not one to send anybody to."""
    if req.response_type != "code":
        raise HTTPException(400, "response_type must be code")
    try:
        client = oauth_clients.client_for_signin(db, req.client_id, req.redirect_uri)
    except oauth_clients.ClientRefused as e:
        raise HTTPException(400, e.message())
    try:
        oauth_tokens.check_request(addr, req.code_challenge, req.code_challenge_method,
                                   req.resource)
    except oauth_tokens.TokenRefused as e:
        raise HTTPException(400, e.description)
    return client


def _projects_for(db: Session, user_id: str) -> list[dict]:
    readable = authz.readable_project_ids(db, user_id)
    writable = set(authz.writable_project_ids(db, user_id))
    rows = db.query(Project).filter(Project.id.in_(readable)).order_by(Project.name).all() \
        if readable else []
    return [{"id": p.id, "name": p.name, "tag": p.tag, "can_write": p.id in writable}
            for p in rows]


def _back_to_client(redirect_uri: str, params: dict) -> str:
    sep = "&" if urlsplit(redirect_uri).query else "?"
    return redirect_uri + sep + urlencode({k: v for k, v in params.items() if v is not None})


@router.get("/api/oauth/authorize")
def authorize(request: Request, db: Session = Depends(get_db)):
    """The authorization endpoint the server metadata names. The person's browser lands here
    from the client; the approval page is a web-app route, so hand the request on to it."""
    _address(request, db)
    query = request.url.query
    return RedirectResponse(CONSENT_PAGE + (f"?{query}" if query else ""), status_code=302)


@router.post("/api/oauth/authorize/request")
def describe_request(body: AuthorizeRequest, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(_signed_in_person)):
    """What the approval page shows: the client's name (as the client gave it, unverified),
    the address it returns to, what it asks for, and the projects the person may grant it —
    each saying whether write access can be offered. Read-only is the starting choice."""
    addr = _address(request, db)
    client = _checked(db, addr, body)
    return {
        "client_id": client.client_id,
        "client_name": client.client_name or client.client_id,
        "client_name_verified": False,
        "client_name_note": NOT_VERIFIED,
        "client_uri": client.client_uri or None,
        "redirect_uri": body.redirect_uri,
        "scopes_requested": _asked(body.scope),
        "write_offered": _offers_write(body.scope),
        "default_access": "read",
        "projects": _projects_for(db, user.id),
    }


@router.post("/api/oauth/authorize")
def approve(body: ApproveIn, request: Request, db: Session = Depends(get_db),
            user: User = Depends(_signed_in_person)):
    """The person approves one client for one project, read-only or read and write. Write is
    refused on a project the person cannot write to, and when the client did not ask for it.
    Returns where to send the browser: the client's return address with the code."""
    addr = _address(request, db)
    client = _checked(db, addr, body)
    authz.require_readable(db, user.id, body.project_id)
    if body.access == "write":
        if not _offers_write(body.scope):
            raise HTTPException(400, "the client did not ask for write access")
        if not authz.can_write(db, user.id, body.project_id):
            raise Refused(403, "you cannot write to this project, so you cannot "
                               "give a client write access to it", rule_id=WRITE_RULE,
                          hint="approve it read-only, or ask a project owner for write access")
    if client.approved_at is None:
        client.approved_at = utcnow()
    scope = "mcp:read mcp:write" if body.access == "write" else "mcp:read"
    conn = oauth_tokens.connect(db, client_id=client.client_id, user_id=user.id,
                                project_id=body.project_id, scope=scope)
    code = oauth_tokens.issue_code(db, conn, addr=addr, redirect_uri=body.redirect_uri,
                                   code_challenge=body.code_challenge,
                                   code_challenge_method=body.code_challenge_method,
                                   resource_param=body.resource)
    return JSONResponse({"redirect_to": _back_to_client(
        body.redirect_uri, {"code": code, "state": body.state, "iss": addr})}, headers=_NO_STORE)


@router.post("/api/oauth/authorize/deny")
def deny(body: AuthorizeRequest, request: Request, db: Session = Depends(get_db),
         user: User = Depends(_signed_in_person)):
    """The person says no: back to the client with `access_denied` (RFC 6749 §4.1.2.1)."""
    addr = _address(request, db)
    _checked(db, addr, body)
    return {"redirect_to": _back_to_client(
        body.redirect_uri, {"error": "access_denied", "state": body.state, "iss": addr})}


#: The registry rule (`services/rules.py`) a refused ending names.
END_RULE = "keys.signin_end_connection"


@router.get("/api/oauth/connections")
def list_connections(db: Session = Depends(get_db), user: User = Depends(_signed_in_person)):
    """Connected MCP clients beside the person's API keys: client, person, project, access
    and last use. Each row says whether the caller approved it; every row listed they can end."""
    return {"connections": oauth_tokens.list_connections(db, user.id)}


@router.delete("/api/oauth/connections/{connection_id}")
def end_connection(connection_id: str, db: Session = Depends(get_db),
                   user: User = Depends(_signed_in_person)):
    """End one connection. Only its approver or an owner/admin of its project may; anybody
    else who can see the project gets 403, and a connection they cannot see is 404."""
    conn = db.get(OAuthConnection, connection_id)
    if conn is None or conn.revoked_at is not None or not (
            conn.user_id == user.id or authz.can_read(db, user.id, conn.project_id)):
        raise HTTPException(404, "connection not found")
    if not oauth_tokens.can_end(db, user.id, conn):
        raise Refused(403, "only the person who approved this connection, or an admin of its "
                           "project, can end it", rule_id=END_RULE,
                      hint="ask the person who approved it or a project admin")
    oauth_tokens.end_connection(db, conn, "person", user_id=user.id)
    return {"ended": connection_id}


class MetadataDocumentsIn(BaseModel):
    on: bool


def _operator(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> User:
    if settings.hosted_mode:
        raise HTTPException(404, "MCP sign-in settings are a self-hosted feature")
    from app.services import code_sync

    if not code_sync.is_box_admin(db, user):
        raise Refused(403, "Only the admin of this box can change its box-wide settings.", rule_id="settings.needs_box_admin")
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
