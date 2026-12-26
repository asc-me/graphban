"""GRPH-3076, P148 "Managing connections".

Acceptance:
- Ending a connection makes its access token fail on the next call.
- The connections list shows client, person, project, access and last use.
- A person who is neither the approver nor a project admin cannot end the connection.
"""
import uuid

from app.db import SessionLocal
from app.models import ApiKey, Membership, OAuthConnection, OAuthToken, Project, User
from app.security import apikey
from app.security.jwt import create_access_token
from app.services import oauth_tokens
from tests.test_oauth_tokens import (CHALLENGE, CLIENT, HTTPS, REDIRECT, RESOURCE, VERIFIER,
                                     ADDR, _connect, _mcp, _refresh, _signin, _token, clean,
                                     person)  # noqa: F401  (fixtures)


def _user(name="Sam"):
    uid = "u_" + uuid.uuid4().hex[:8]
    with SessionLocal() as db:
        db.add(User(id=uid, name=name, handle=uid, email=f"{uid}@example.com",
                    password_hash="x"))
        db.commit()
    return uid


def _member(uid, pid, role="member", access="write"):
    with SessionLocal() as db:
        db.add(Membership(user_id=uid, project_id=pid, role=role, access=access))
        db.commit()


def _project():
    pid = "p_" + uuid.uuid4().hex[:8]
    with SessionLocal() as db:
        db.add(Project(id=pid, name="Other " + pid, tag=pid.upper()))
        db.commit()
    return pid


def _as(uid):
    return {"Authorization": f"Bearer {create_access_token(uid)}"}


def _list(client, uid):
    r = client.get("/api/oauth/connections", headers=_as(uid))
    assert r.status_code == 200, r.text
    return r.json()["connections"]


def _end(client, uid, conn_id, headers=None):
    return client.delete(f"/api/oauth/connections/{conn_id}", headers=headers or _as(uid))


def test_the_list_shows_client_person_project_access_and_last_use(client, person):
    uid, pid = person
    conn_id, tok = _signin(client, person)
    assert _mcp(client, tok["access_token"]).status_code == 200
    rows = _list(client, uid)
    assert [r["id"] for r in rows] == [conn_id]
    row = rows[0]
    assert row["client_name"] == "OpenCode" and row["client_id"] == CLIENT
    assert (row["user_id"], row["user_name"]) == (uid, "Pat")
    assert row["project_id"] == pid and row["project_name"] == "Pat's"
    assert row["access"] == "write" and row["approved_by_you"] is True
    assert row["last_used_at"] is not None


def test_a_read_only_connection_lists_as_read(client, person):
    uid, _ = person
    _signin(client, person, scope="mcp:read")
    assert [r["access"] for r in _list(client, uid)] == ["read"]


def test_ending_a_connection_kills_its_access_refresh_and_unused_code(client, person):
    uid, _ = person
    conn_id, tok = _signin(client, person)
    # A second, unused code issued on the same connection.
    with SessionLocal() as db:
        conn = db.get(OAuthConnection, conn_id)
        code = oauth_tokens.issue_code(db, conn, addr=ADDR, redirect_uri=REDIRECT,
                                       code_challenge=CHALLENGE, code_challenge_method="S256",
                                       resource_param=RESOURCE)
    assert _mcp(client, tok["access_token"]).status_code == 200

    r = _end(client, uid, conn_id)
    assert r.status_code == 200, r.text

    assert _mcp(client, tok["access_token"]).status_code == 401
    assert _refresh(client, tok["refresh_token"]).json()["error"] == "invalid_grant"
    r = _token(client, grant_type="authorization_code", code=code, code_verifier=VERIFIER,
               redirect_uri=REDIRECT, client_id=CLIENT, resource=RESOURCE)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    with SessionLocal() as db:
        assert db.get(OAuthConnection, conn_id).revoked_at is not None
        assert all(t.revoked_at is not None
                   for t in db.query(OAuthToken).filter_by(connection_id=conn_id))
        key = db.get(ApiKey, conn_id)
        assert key.revoked and key.revoked_act == "person" and key.revoked_by_user_id == uid
    assert _list(client, uid) == []
    assert _end(client, uid, conn_id).status_code == 404


def test_a_project_admin_sees_and_ends_another_persons_connection(client, person):
    _, pid = person
    admin = _user("Ada")
    _member(admin, pid, role="admin")
    conn_id, tok = _signin(client, person)
    rows = _list(client, admin)
    assert [(r["id"], r["approved_by_you"]) for r in rows] == [(conn_id, False)]
    assert _end(client, admin, conn_id).status_code == 200
    assert _mcp(client, tok["access_token"]).status_code == 401


def test_neither_approver_nor_admin_cannot_end_it(client, person):
    _, pid = person
    writer = _user("Wes")
    _member(writer, pid, role="member", access="write")
    conn_id, tok = _signin(client, person)
    assert _list(client, writer) == []
    r = _end(client, writer, conn_id)
    assert r.status_code == 403, r.text
    assert "keys.signin_end_connection" in r.text
    outsider = _user("Out")
    assert _end(client, outsider, conn_id).status_code == 404
    assert _mcp(client, tok["access_token"]).status_code == 200


def test_an_admin_elsewhere_neither_sees_nor_ends_it(client, person):
    other = _project()
    admin = _user("Eve")
    _member(admin, other, role="owner")
    conn_id, tok = _signin(client, person)
    assert _list(client, admin) == []
    assert _end(client, admin, conn_id).status_code == 404
    assert _mcp(client, tok["access_token"]).status_code == 200


def test_the_admin_list_shows_only_connections_of_projects_they_administer(client, person):
    uid, pid = person
    other = _project()
    _member(uid, other, role="member", access="write")
    mine, _ = _signin(client, person)
    in_other, _ = _signin(client, (uid, other))
    admin = _user("Ada")
    _member(admin, pid, role="admin")
    assert [r["id"] for r in _list(client, admin)] == [mine]
    assert {r["id"] for r in _list(client, uid)} == {mine, in_other}


def test_an_api_key_and_a_signin_token_are_refused(client, person):
    uid, _ = person
    conn_id, tok = _signin(client, person)
    with SessionLocal() as db:
        _, raw = apikey.generate_api_key(db, uid, "k", scopes=["read", "write"])
    for headers in ({"X-API-Key": raw}, {"Authorization": f"Bearer {raw}"}):
        assert client.get("/api/oauth/connections", headers=headers).status_code == 403
        assert _end(client, uid, conn_id, headers=headers).status_code == 403
    signin = {**HTTPS, "Authorization": f"Bearer {tok['access_token']}"}
    assert client.get("/api/oauth/connections", headers=signin).status_code == 401
    assert _end(client, uid, conn_id, headers=signin).status_code == 401
    assert _mcp(client, tok["access_token"]).status_code == 200


def test_a_connection_whose_key_died_is_not_listed(client, person):
    uid, _ = person
    conn_id, _ = _connect(person)
    with SessionLocal() as db:
        apikey.mark_revoked(db.get(ApiKey, conn_id), "idle")
        db.commit()
    assert _list(client, uid) == []
