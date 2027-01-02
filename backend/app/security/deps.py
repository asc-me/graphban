from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

import jwt

from app.db import get_db
from app.models import ApiKey, User
from app.models import Session as SessionRow
from app.security.apikey import is_api_key, refusal_act, verify_api_key
from app.security.jwt import decode_token
from app.services import handles


def _refuse_signin_token(db: Session, raw: str | None) -> None:
    """An MCP sign-in token works only at the MCP endpoint (GRPH-3072, P148 Tokens): anywhere
    else it gets a 401 that says where it works, never a generic "invalid token"."""
    from app.services import oauth_tokens  # lazy: it imports the sign-in services

    if oauth_tokens.is_oauth_token(raw):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, oauth_tokens.only_at_mcp(db))


def get_current_user(
    request: Request = None,  # type: ignore[assignment] - direct callers omit it
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    """Resolve the logged-in user from a `Bearer <access-jwt>` header."""
    if request is not None and hasattr(request, "headers"):
        _refuse_signin_token(db, request.headers.get("x-api-key"))
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token")
    token = authorization.split(" ", 1)[1]
    _refuse_signin_token(db, token)
    try:
        payload = decode_token(token, expected_type="access")
    except jwt.PyJWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired token")
    user = db.get(User, payload.get("sub"))
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "user not found")
    # Revocation check: a token minted before the user's last logout/password-change
    # carries a stale `tv` and is rejected even though its signature is still valid (AL-59).
    if payload.get("tv", 0) != user.token_version:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token revoked")
    # One sign-in revoked (gban logout, Settings' Sign out on a row) kills that session's
    # access tokens too, not only its refresh (GRPH-P137). A token minted before sessions
    # existed carries no sid and keeps validating on tv alone. Idle expiry is NOT checked
    # here: an access token lives 30 minutes against a 14-day window, and the refresh is
    # the gate that reads key activity — one PK lookup per request is the whole cost here.
    sid = payload.get("sid")
    if sid:
        ses = db.get(SessionRow, sid)
        if ses is None or ses.user_id != user.id or ses.revoked_at is not None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "session revoked")
    # So the one refusal handler can attribute a `Refused` to who asked (GRPH-1158).
    if request is not None:
        pid = request.path_params.get("project_id") if hasattr(request, "path_params") else None
        request.state.actor = ("user", user.id, handles.project_handle(db, user, pid) or user.name)
        request.state.session_id = sid
    return user


def get_agent_key(
    request: Request = None,  # type: ignore[assignment] - direct callers omit it
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> ApiKey:
    """Resolve an agent API key from `X-API-Key` or `Authorization: Bearer <key>`."""
    if isinstance(x_api_key, str):  # direct callers leave the Header default in place
        _refuse_signin_token(db, x_api_key)
    if isinstance(authorization, str) and authorization.lower().startswith("bearer "):
        _refuse_signin_token(db, authorization.split(" ", 1)[1])
    raw = x_api_key
    if not raw and authorization and authorization.lower().startswith("bearer "):
        candidate = authorization.split(" ", 1)[1]
        if is_api_key(candidate):  # any prefix we have ever minted
            raw = candidate
    key = verify_api_key(db, raw or "")
    if key is None:
        # An idled-out key says so in a field, not only in prose (GRPH-P137): `gban` and
        # `gbfleet` renew THAT key from the machine's session and never guess from a bare 401.
        if refusal_act(db, raw or "") == "idle":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, {
                "message": "api key idled out", "revoked_act": "idle",
                "hint": "renew it from this machine's gban session (POST /api/api-keys/renew)"})
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid api key")
    if request is not None:
        request.state.actor = ("apikey", key.id, key.name or key.id)
    if key.review_seat_id:
        # GRPH-3087. A review-seat key reaches the MCP endpoint and the routes `gbfleet up`
        # calls to start a child, and no other route. A caller that did not pass the request
        # cannot say which route it is, so it is refused too.
        path = _route_path(request)
        if path not in REVIEW_SEAT_KEY_ROUTES:
            from app.errors import Refused
            from app.security.authz import REVIEW_SEAT_KEY_RULE

            raise Refused(403, f"api key {key.name!r} is limited to one review seat and "
                          f"one item; it cannot call {path or 'this route'}",
                          rule_id=REVIEW_SEAT_KEY_RULE,
                          hint="this key reaches only " + ", ".join(sorted(REVIEW_SEAT_KEY_ROUTES)))
    if key.arbiter_seat_id and _route_path(request) not in ARBITER_KEY_ROUTES:
        # GRPH-3109. An arbiter key reaches the MCP endpoint only; there every tool it may
        # call is narrowed to its question (`authz.require_arbiter_key_call`).
        from app.errors import Refused
        from app.security.authz import ARBITER_KEY_RULE

        raise Refused(403, f"api key {key.name!r} is limited to one question; it cannot "
                      f"call {_route_path(request) or 'this route'}",
                      rule_id=ARBITER_KEY_RULE,
                      hint="this key reaches only " + ", ".join(sorted(ARBITER_KEY_ROUTES)))
    if key.negotiation_id and _route_path(request) not in NEGOTIATION_KEY_ROUTES:
        # GRPH-3670. A negotiation key reaches the MCP endpoint only; there every tool it may
        # call is narrowed (`authz.require_negotiation_key_call`).
        from app.errors import Refused
        from app.security.authz import NEGOTIATION_KEY_RULE

        raise Refused(403, f"api key {key.name!r} can only take its own side's turn; it "
                      f"cannot call {_route_path(request) or 'this route'}",
                      rule_id=NEGOTIATION_KEY_RULE,
                      hint="this key reaches only " + ", ".join(sorted(NEGOTIATION_KEY_ROUTES)))
    if key.arbiter_watcher and not watcher_route_allowed(_route_path(request)):
        from app.security.authz import refuse_arbiter_watcher

        refuse_arbiter_watcher(_route_path(request), ARBITER_WATCHER_KEY_ROUTES)
    return key


#: The only routes the arbiter watcher key reaches (GRPH-3426): list the questions that want
#: a recommendation, start one, record a try, and report that the watcher is running. A route
#: added later is refused until it is named here. `main.fence_arbiter_watcher_key` applies the
#: same list to every request, so a route that never reads a key still refuses one.
ARBITER_WATCHER_KEY_ROUTES = frozenset({
    "/api/arbiter/wanted", "/api/arbiter/starts", "/api/arbiter/tries", "/api/arbiter/watcher",
    # GRPH-3675: the same watcher also starts agents on contract negotiation turns.
    "/api/arbiter/turns", "/api/arbiter/turns/starts", "/api/arbiter/turns/tries"})


def watcher_route_allowed(path: str) -> bool:
    return path in ARBITER_WATCHER_KEY_ROUTES


#: The only route a negotiation key reaches (GRPH-3670).
NEGOTIATION_KEY_ROUTES = frozenset({"/api/mcp"})


#: The only route an arbiter key reaches (GRPH-3109).
ARBITER_KEY_ROUTES = frozenset({"/api/mcp"})


#: The only routes a review-seat key reaches (GRPH-3087): the MCP endpoint, and what
#: `gbfleet up` posts to start a child — the start-up seat check (`kind=seats`) and the
#: child's attempt record. Each route narrows the key further to its own seat.
REVIEW_SEAT_KEY_ROUTES = frozenset({"/api/mcp", "/api/fleet/observations", "/api/fleet/attempts"})


def _route_path(request) -> str:
    """The request's URL path; "" with no request. The routes in the allow-list take no
    path parameters, so the concrete path is the whole comparison."""
    if request is None:
        return ""
    return request.url.path


def get_user_or_agent_key(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User | ApiKey:
    """Either credential, for a read that both a human and an agent legitimately make.

    Deliberately narrow. Most routes want one or the other and saying so is the point —
    a dependency that quietly accepts anything is how a surface widens without anybody
    deciding to widen it. This exists for `graph_health` (GRPH-405), whose every input an
    agent key can already read via `get_code_map` and `get_backlog`; the gate there
    withheld the convenience of the answer, not the answer.

    **`/api/fleet/presence` must not adopt this.** Presence names which HUMAN is editing
    which file — `user_id`, `user_initials`, `user_color` — and its inputs are NOT already
    agent-readable. That pair of facts is exactly what makes health different, and it is
    the whole argument for the gate staying where it is there.

    Tries the JWT first, because a browser session sends `Authorization: Bearer` too and a
    user who holds both should be resolved as themselves.
    """
    if authorization and authorization.lower().startswith("bearer "):
        candidate = authorization.split(" ", 1)[1]
        if not is_api_key(candidate):
            return get_current_user(authorization=authorization, db=db)
    return get_agent_key(authorization=authorization, x_api_key=x_api_key, db=db)


def get_mcp_key(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> ApiKey:
    """`get_agent_key` for `POST /api/mcp`, with the OAuth challenge (GRPH-3068, P148 Discovery).

    A request that brought no API key, at the HTTPS sign-in address, gets its 401 with a
    `WWW-Authenticate` header naming the protected resource metadata, so a client that signs
    in by address knows where to go. The body is unchanged. A request that brought an API key
    (in `X-API-Key`, or a Bearer value shaped like one) keeps exactly the response it gets
    today, idled-out `revoked_act` included, and so does any request over plain HTTP.

    A sign-in access token (GRPH-3072, P148 Tokens) resolves here and only here, at the HTTPS
    sign-in address, to the person-owned credential its connection holds. A token in the web
    address is refused whatever the headers carry.
    """
    from app.services import oauth_tokens  # lazy: it imports the sign-in services

    if "access_token" in request.query_params or any(
            oauth_tokens.is_oauth_token(v) for v in request.query_params.values()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, oauth_tokens.IN_ADDRESS)
    bearer = authorization.split(" ", 1)[1] if authorization and authorization.lower().startswith("bearer ") else ""
    if oauth_tokens.is_oauth_token(bearer) and not x_api_key:
        return _signin_key(request, db, bearer)
    try:
        return get_agent_key(request=request, authorization=authorization, x_api_key=x_api_key, db=db)
    except HTTPException as e:
        bearer = authorization.split(" ", 1)[1] if authorization and authorization.lower().startswith("bearer ") else ""
        if e.status_code != status.HTTP_401_UNAUTHORIZED or x_api_key or is_api_key(bearer):
            raise
        from app.services import mcp_signin  # lazy: tls services import heavier modules

        if not mcp_signin.over_https(request.headers, request.url.scheme):
            raise
        addr = mcp_signin.address(db)
        if addr is None:
            raise
        raise HTTPException(e.status_code, e.detail,
                            headers={"WWW-Authenticate": mcp_signin.www_authenticate(addr)})


def _signin_key(request: Request, db: Session, raw: str) -> ApiKey:
    from app.services import mcp_signin, oauth_tokens

    addr = mcp_signin.address(db)
    if addr is None or not mcp_signin.over_https(request.headers, request.url.scheme):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            "sign-in tokens work only over HTTPS at the box's sign-in address")
    try:
        key = oauth_tokens.resolve(db, raw, addr)
    except oauth_tokens.TokenRefused as e:
        raise HTTPException(e.status, e.description, headers={
            "WWW-Authenticate": f'{mcp_signin.www_authenticate(addr)}, error="{e.error}"'})
    request.state.actor = ("apikey", key.id, key.name or key.id)
    return key
