"""GRPH-3070, P148 Approval (part 2): the page a signed-in person approves a client on.

Acceptance:
- The page shows the client name, return address, project choice and access choice, with
  read-only selected.
- A person without write access to a project is not offered write access to it.
- An approval request authenticated by an API key is refused.

GRPH-3071, P148 Approval (remainder):
- After approval, the client exchanges its code for a token that can list tools.
"""
import base64
import hashlib
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest

from app.db import SessionLocal
from app.models import (ApiKey, McpSignin, Membership, OAuthClient, OAuthConnection,
                        OAuthToken, Project, User)
from app.security import apikey
from app.security.jwt import create_access_token

HTTPS = {"X-Forwarded-Proto": "https"}
ADDR = "https://box.example:8443"
RESOURCE = ADDR + "/api/mcp"
CLIENT = "dyn-client-approval"
REDIRECT = "http://127.0.0.1:5555/callback"
VERIFIER = "w" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
REQUEST = {"client_id": CLIENT, "redirect_uri": REDIRECT, "response_type": "code",
           "scope": "mcp:read mcp:write", "state": "s-123", "code_challenge": CHALLENGE,
           "code_challenge_method": "S256", "resource": RESOURCE}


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
        # Unapproved: the person's approval is what marks a registered client approved.
        db.add(OAuthClient(client_id=CLIENT, kind="dynamic", client_name="Totally Official",
                           redirect_uris=[REDIRECT]))
        db.commit()
    assert client.put("/api/https/signin", json={"address": ADDR},
                      headers=auth).status_code == 200
    yield
    with SessionLocal() as db:
        _wipe(db)


@pytest.fixture
def person():
    """A person who writes to one project and only reads another."""
    uid = "u_" + uuid.uuid4().hex[:8]
    mine, theirs = "p_" + uuid.uuid4().hex[:8], "p_" + uuid.uuid4().hex[:8]
    with SessionLocal() as db:
        db.add(User(id=uid, name="Pat", handle=uid, email=f"{uid}@example.com",
                    password_hash="x"))
        db.add(Project(id=mine, name="A mine", tag=mine.upper()))
        db.add(Project(id=theirs, name="B theirs", tag=theirs.upper()))
        db.add(Membership(user_id=uid, project_id=mine, role="owner", access="write"))
        db.add(Membership(user_id=uid, project_id=theirs, role="member", access="read"))
        db.commit()
    return {"uid": uid, "writes": mine, "reads": theirs,
            "headers": {**HTTPS, "Authorization": f"Bearer {create_access_token(uid)}"}}


def _describe(client, person, **over):
    return client.post("/api/oauth/authorize/request", json={**REQUEST, **over},
                       headers=person["headers"])


def _approve(client, headers, project_id, access="read", **over):
    return client.post("/api/oauth/authorize",
                       json={**REQUEST, **over, "project_id": project_id, "access": access},
                       headers=headers)


def test_the_authorize_endpoint_hands_the_request_to_the_approval_page(client):
    r = client.get("/api/oauth/authorize", params={"client_id": CLIENT, "state": "x"},
                   headers=HTTPS, follow_redirects=False)
    assert r.status_code == 302
    loc = urlsplit(r.headers["location"])
    assert loc.path == "/oauth/authorize"
    assert parse_qs(loc.query) == {"client_id": [CLIENT], "state": ["x"]}


def test_the_page_shows_name_return_address_projects_and_access_with_read_only_selected(
        client, person):
    r = _describe(client, person)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["client_name"] == "Totally Official"
    assert body["client_name_verified"] is False
    assert "supplied by the client and is not verified" in body["client_name_note"]
    assert body["redirect_uri"] == REDIRECT
    assert body["scopes_requested"] == ["mcp:read", "mcp:write"]
    assert body["default_access"] == "read"
    assert [p["id"] for p in body["projects"]] == [person["writes"], person["reads"]]


def test_a_person_without_write_access_is_not_offered_write_on_that_project(client, person):
    projects = {p["id"]: p for p in _describe(client, person).json()["projects"]}
    assert projects[person["writes"]]["can_write"] is True
    assert projects[person["reads"]]["can_write"] is False
    # And the server holds the line, not only the page.
    r = _approve(client, person["headers"], person["reads"], access="write")
    assert r.status_code == 403
    assert r.json()["rule_id"] == "keys.signin_write_needs_write"
    with SessionLocal() as db:
        assert db.query(OAuthConnection).count() == 0


def test_read_only_on_a_read_project_is_approved_with_read_scope(client, person):
    r = _approve(client, person["headers"], person["reads"])
    assert r.status_code == 200, r.text
    back = urlsplit(r.json()["redirect_to"])
    q = parse_qs(back.query)
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    assert q["state"] == ["s-123"] and q["iss"] == [ADDR] and q["code"][0].startswith("gb_ac_")
    with SessionLocal() as db:
        conn = db.query(OAuthConnection).one()
        assert (conn.user_id, conn.project_id, conn.scope) == (person["uid"], person["reads"],
                                                               "mcp:read")
        assert db.get(ApiKey, conn.id).scopes == ["read"]
        assert db.get(OAuthClient, CLIENT).approved_at is not None


def test_write_on_a_writable_project_grants_write(client, person):
    r = _approve(client, person["headers"], person["writes"], access="write")
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        assert db.query(OAuthConnection).one().scope == "mcp:read mcp:write"


def test_write_is_not_offered_when_the_client_asked_only_to_read(client, person):
    assert _describe(client, person, scope="mcp:read").json()["write_offered"] is False
    r = _approve(client, person["headers"], person["writes"], access="write", scope="mcp:read")
    assert r.status_code == 400


def test_an_approval_authenticated_by_an_api_key_is_refused(client, person):
    with SessionLocal() as db:
        _key, raw = apikey.generate_api_key(db, person["uid"], "k", scopes=["read", "write"],
                                            project_id=person["writes"])
    for headers in ({**HTTPS, "X-API-Key": raw}, {**HTTPS, "Authorization": f"Bearer {raw}"}):
        r = _approve(client, headers, person["writes"])
        assert r.status_code == 403, r.text
        assert "an API key cannot approve" in r.json()["detail"]
        assert r.json()["rule_id"] == "keys.signin_approval"
        assert _describe(client, {"headers": headers}).status_code == 403
    with SessionLocal() as db:
        assert db.query(OAuthConnection).count() == 0


def test_approving_without_a_session_is_refused(client, person):
    assert _approve(client, HTTPS, person["writes"]).status_code == 401


def test_a_project_the_person_cannot_see_is_refused(client, person, auth):
    other = "p_" + uuid.uuid4().hex[:8]
    with SessionLocal() as db:
        db.add(Project(id=other, name="Elsewhere", tag=other.upper()))
        db.commit()
    assert _approve(client, person["headers"], other).status_code == 404


def test_an_unregistered_return_address_or_missing_pkce_is_refused_without_a_redirect(
        client, person):
    r = _describe(client, person, redirect_uri="https://evil.example/cb")
    assert r.status_code == 400 and "redirect address" in r.json()["detail"]
    r = _approve(client, person["headers"], person["writes"], code_challenge=None)
    assert r.status_code == 400 and "PKCE" in r.json()["detail"]
    with SessionLocal() as db:
        assert db.query(OAuthConnection).count() == 0


def test_deny_returns_access_denied_to_the_client(client, person):
    r = client.post("/api/oauth/authorize/deny", json=REQUEST, headers=person["headers"])
    assert r.status_code == 200
    q = parse_qs(urlsplit(r.json()["redirect_to"]).query)
    assert q["error"] == ["access_denied"] and q["state"] == ["s-123"]


def _exchange(client, code, **over):
    form = {"grant_type": "authorization_code", "code": code, "code_verifier": VERIFIER,
            "redirect_uri": REDIRECT, "client_id": CLIENT, "resource": RESOURCE, **over}
    return client.post("/api/oauth/token", data=form, headers=HTTPS)


def _tools(client, access):
    return client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                       headers={**HTTPS, "Authorization": f"Bearer {access}"})


@pytest.mark.parametrize("access,project", [("read", "reads"), ("write", "writes")])
def test_after_approval_the_client_exchanges_its_code_for_a_token_that_lists_tools(
        client, person, access, project):
    r = _approve(client, person["headers"], person[project], access=access)
    assert r.status_code == 200, r.text
    code = parse_qs(urlsplit(r.json()["redirect_to"]).query)["code"][0]
    t = _exchange(client, code)
    assert t.status_code == 200, t.text
    tok = t.json()
    assert tok["token_type"] == "Bearer" and tok["access_token"] and tok["refresh_token"]
    listed = _tools(client, tok["access_token"])
    assert listed.status_code == 200, listed.text
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert "get_context" in names and "search_items" in names
    assert ("create_item" in names) is (access == "write")


def test_a_code_from_a_denied_or_unanswered_request_gets_no_token(client, person):
    r = client.post("/api/oauth/authorize/deny", json=REQUEST, headers=person["headers"])
    assert "code" not in parse_qs(urlsplit(r.json()["redirect_to"]).query)
    assert _exchange(client, "gb_ac_never_issued").status_code == 400
    assert _tools(client, "gb_at_never_issued").status_code == 401
