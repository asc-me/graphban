"""GRPH-3072, P148 Tokens: authorization code with PKCE, access and refresh tokens.

Acceptance:
- A request without a PKCE challenge is refused.
- A token issued for a different resource is refused.
- An access token is refused 30 minutes after it was issued, and its refresh token returns a
  working one.
- A replaced refresh token used again within 60 seconds returns working tokens.
- A replaced refresh token used again after 60 seconds ends the connection.
- A connection unused for 30 days is refused, and its person has a notice dated 7 days earlier.
- A token is refused on a route other than the MCP endpoint, and the message says where it works.
- A token sent in the query string is refused.
- Removing the person from the project makes the next call fail.
"""
import base64
import hashlib
import uuid
from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import (Alert, ApiKey, McpSignin, Membership, OAuthClient, OAuthConnection,
                        OAuthToken, Project, User, utcnow)
from app.security import apikey
from app.services import oauth_tokens

HTTPS = {"X-Forwarded-Proto": "https"}
ADDR = "https://box.example:8443"
RESOURCE = ADDR + "/api/mcp"
CLIENT = "dyn-client-1"
REDIRECT = "http://127.0.0.1:5555/callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


def _wipe(db):
    db.query(OAuthToken).delete()
    db.query(OAuthConnection).delete()
    db.query(OAuthClient).delete()
    db.query(McpSignin).delete()
    db.commit()


@pytest.fixture(autouse=True)
def clean(client, auth):
    with SessionLocal() as db:
        _wipe(db)
        db.add(OAuthClient(client_id=CLIENT, kind="dynamic", client_name="OpenCode",
                           redirect_uris=[REDIRECT], approved_at=utcnow()))
        db.commit()
    assert client.put("/api/https/signin", json={"address": ADDR},
                      headers=auth).status_code == 200
    yield
    with SessionLocal() as db:
        _wipe(db)


@pytest.fixture
def person():
    """A person with write access to a project of their own, outside any org."""
    uid, pid = "u_" + uuid.uuid4().hex[:8], "p_" + uuid.uuid4().hex[:8]
    with SessionLocal() as db:
        db.add(User(id=uid, name="Pat", handle=uid, email=f"{uid}@example.com",
                    password_hash="x"))
        db.add(Project(id=pid, name="Pat's", tag=pid.upper()))
        db.add(Membership(user_id=uid, project_id=pid, role="owner", access="write"))
        db.commit()
    return uid, pid


def _connect(person, scope="mcp:read mcp:write"):
    uid, pid = person
    with SessionLocal() as db:
        conn = oauth_tokens.connect(db, client_id=CLIENT, user_id=uid, project_id=pid, scope=scope)
        code = oauth_tokens.issue_code(db, conn, addr=ADDR, redirect_uri=REDIRECT,
                                       code_challenge=CHALLENGE, code_challenge_method="S256",
                                       resource_param=RESOURCE)
        return conn.id, code


def _token(client, **form):
    return client.post("/api/oauth/token", data=form, headers=HTTPS)


def _signin(client, person, scope="mcp:read mcp:write"):
    conn_id, code = _connect(person, scope)
    r = _token(client, grant_type="authorization_code", code=code, code_verifier=VERIFIER,
               redirect_uri=REDIRECT, client_id=CLIENT, resource=RESOURCE)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return conn_id, r.json()


def _refresh(client, rt):
    return _token(client, grant_type="refresh_token", refresh_token=rt, client_id=CLIENT)


def _mcp(client, access, body=LIST):
    return client.post("/api/mcp", json=body, headers={**HTTPS, "Authorization": f"Bearer {access}"})


def _later(monkeypatch, delta):
    base = utcnow()
    monkeypatch.setattr(oauth_tokens, "_now", lambda: base + delta)


def test_a_signin_resolves_to_the_persons_credential_and_works_at_mcp(client, person):
    conn_id, tok = _signin(client, person)
    assert tok["token_type"] == "Bearer" and tok["expires_in"] == 1800
    r = _mcp(client, tok["access_token"])
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        key = db.get(ApiKey, conn_id)
        assert (key.owner_kind, key.owner_id, key.project_id) == ("person", person[0], person[1])
        assert key.scopes == ["read", "write"] and key.roles == []
        stored = {t.token_hash for t in db.query(OAuthToken).filter_by(connection_id=conn_id)}
    assert tok["access_token"] not in stored  # only hashes are kept
    assert all(len(h) == 64 for h in stored)


def test_a_request_without_pkce_is_refused(person):
    uid, pid = person
    with SessionLocal() as db:
        conn = oauth_tokens.connect(db, client_id=CLIENT, user_id=uid, project_id=pid)
        for challenge, method in ((None, None), ("", "S256"), (CHALLENGE, "plain"), (CHALLENGE, None)):
            with pytest.raises(oauth_tokens.TokenRefused) as e:
                oauth_tokens.issue_code(db, conn, addr=ADDR, redirect_uri=REDIRECT,
                                        code_challenge=challenge, code_challenge_method=method)
            assert e.value.error == "invalid_request"


def test_a_code_needs_its_verifier(client, person):
    _, code = _connect(person)
    r = _token(client, grant_type="authorization_code", code=code, redirect_uri=REDIRECT,
               client_id=CLIENT)
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    r = _token(client, grant_type="authorization_code", code=code, code_verifier="w" * 64,
               redirect_uri=REDIRECT, client_id=CLIENT)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_a_token_for_a_different_resource_is_refused(client, auth, person):
    _, code = _connect(person)
    r = _token(client, grant_type="authorization_code", code=code, code_verifier=VERIFIER,
               redirect_uri=REDIRECT, client_id=CLIENT, resource="https://elsewhere.example/api/mcp")
    assert r.status_code == 400 and r.json()["error"] == "invalid_target"

    _, tok = _signin(client, person)
    assert _mcp(client, tok["access_token"]).status_code == 200
    # The sign-in address moves: a token issued for the old address is refused.
    assert client.put("/api/https/signin", json={"address": "https://other.example:8443"},
                      headers=auth).status_code == 200
    r = _mcp(client, tok["access_token"])
    assert r.status_code == 401
    assert 'error="invalid_token"' in r.headers["www-authenticate"]


def test_an_access_token_expires_after_30_minutes_and_its_refresh_renews_it(client, person, monkeypatch):
    _, tok = _signin(client, person)
    _later(monkeypatch, timedelta(minutes=30, seconds=1))
    r = _mcp(client, tok["access_token"])
    assert r.status_code == 401 and "refresh" in r.json()["detail"]
    r = _refresh(client, tok["refresh_token"])
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["refresh_token"] != tok["refresh_token"]
    assert _mcp(client, new["access_token"]).status_code == 200


def test_a_replaced_refresh_token_repeated_within_60_seconds_is_a_retry(client, person, monkeypatch):
    _, tok = _signin(client, person)
    assert _refresh(client, tok["refresh_token"]).status_code == 200
    _later(monkeypatch, timedelta(seconds=30))
    r = _refresh(client, tok["refresh_token"])
    assert r.status_code == 200, r.text
    assert _mcp(client, r.json()["access_token"]).status_code == 200


def test_a_replaced_refresh_token_repeated_after_60_seconds_ends_the_connection(client, person, monkeypatch):
    conn_id, tok = _signin(client, person)
    first = _refresh(client, tok["refresh_token"]).json()
    _later(monkeypatch, timedelta(seconds=61))
    r = _refresh(client, tok["refresh_token"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    # The whole connection is over: the replacement tokens die with it.
    assert _mcp(client, first["access_token"]).status_code == 401
    assert _refresh(client, first["refresh_token"]).status_code == 400
    with SessionLocal() as db:
        assert db.get(OAuthConnection, conn_id).revoked_at is not None
        assert db.get(ApiKey, conn_id).revoked_act == "refresh_replay"


def _backdate(conn_id, days):
    when = utcnow() - timedelta(days=days)
    with SessionLocal() as db:
        key = db.get(ApiKey, conn_id)
        key.last_used = when
        key.created_at = when
        db.commit()


def test_a_connection_unused_for_30_days_is_refused_after_a_notice_7_days_before(client, person):
    conn_id, tok = _signin(client, person)
    _backdate(conn_id, 23)
    with SessionLocal() as db:
        assert apikey.sweep_idle(db)["noticed"] == 1
        notice = db.query(Alert).filter_by(kind=apikey.IDLE_NOTICE_KIND, item_id=conn_id).one()
        assert notice.user_id == person[0]
        lapses = apikey.idle_lapses_at(db.get(ApiKey, conn_id))
    assert notice.created_at.date() == (lapses - timedelta(days=7)).date()
    assert lapses.date().isoformat() in notice.title and "MCP sign-in" in notice.title

    _backdate(conn_id, 31)
    r = _refresh(client, tok["refresh_token"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    with SessionLocal() as db:
        assert db.get(OAuthConnection, conn_id).revoked_at is not None


def test_a_token_elsewhere_is_refused_and_says_where_it_works(client, person):
    _, tok = _signin(client, person)
    for headers in ({"Authorization": f"Bearer {tok['access_token']}"},
                    {"X-API-Key": tok["access_token"]}):
        r = client.get("/api/projects", headers={**HTTPS, **headers})
        assert r.status_code == 401
        assert RESOURCE in r.json()["detail"] and "only at the MCP endpoint" in r.json()["detail"]


def test_a_token_in_the_query_string_is_refused(client, person):
    _, tok = _signin(client, person)
    r = client.post(f"/api/mcp?access_token={tok['access_token']}", json=LIST, headers=HTTPS)
    assert r.status_code == 401 and "web address" in r.json()["detail"]
    # Even alongside a good header.
    r = client.post(f"/api/mcp?access_token={tok['access_token']}", json=LIST,
                    headers={**HTTPS, "Authorization": f"Bearer {tok['access_token']}"})
    assert r.status_code == 401
    # And the token endpoint takes nothing from the address.
    r = client.post(f"/api/oauth/token?refresh_token={tok['refresh_token']}",
                    data={"grant_type": "refresh_token", "client_id": CLIENT}, headers=HTTPS)
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"


def test_removing_the_person_from_the_project_fails_the_next_call(client, person):
    conn_id, tok = _signin(client, person)
    assert _mcp(client, tok["access_token"]).status_code == 200
    with SessionLocal() as db:
        db.query(Membership).filter_by(user_id=person[0], project_id=person[1]).delete()
        db.commit()
    assert _mcp(client, tok["access_token"]).status_code == 401
    with SessionLocal() as db:
        assert db.get(OAuthConnection, conn_id).revoked_at is not None


def test_a_read_only_connection_gets_the_read_only_key_refusal_on_a_write(client, person):
    _, tok = _signin(client, person, scope="mcp:read")
    r = _mcp(client, tok["access_token"], {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "create_item", "arguments": {"title": "nope"}}})
    assert r.status_code == 200
    assert "mutates state" in r.text and "'write' scope" in r.text


def test_a_code_is_single_use(client, person):
    conn_id, code = _connect(person)
    form = dict(grant_type="authorization_code", code=code, code_verifier=VERIFIER,
                redirect_uri=REDIRECT, client_id=CLIENT)
    first = _token(client, **form)
    assert first.status_code == 200
    assert _token(client, **form).status_code == 400
    assert _mcp(client, first.json()["access_token"]).status_code == 401
