"""A PRD's opt-in to a standing watcher (GRPH-P115 D2).

Refusal tests: each clause is shown by the wrong caller being turned away, next to a control
showing the right caller let in."""
from __future__ import annotations

import pytest

from app.models import Membership, Prd, User


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _login(client, db, uid, role, project_id):
    from app.security.passwords import hash_password

    db.add(User(id=uid, name=uid, handle=uid, email=f"{uid}@example.com", initials="X",
                password_hash=hash_password("graphban")))
    db.add(Membership(user_id=uid, project_id=project_id, role=role))
    db.commit()
    t = client.post("/api/auth/login", json={
        "email": f"{uid}@example.com", "password": "graphban"}).json()["access_token"]
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture()
def prd_id(client, auth):
    proj = client.post("/api/projects", json={"name": "Watched"}, headers=auth).json()["id"]
    r = client.post("/api/prds", json={"title": "P", "project_id": proj}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _put(client, hdr, prd_id, value=True):
    return client.put(f"/api/prds/{prd_id}/watcher-opt-in", json={"opt_in": value}, headers=hdr)


def test_default_is_not_opted_in(client, auth, prd_id):
    assert client.get(f"/api/prds/{prd_id}", headers=auth).json()["watcher_opt_in"] is False


def test_the_prd_owner_can_opt_in_and_out(client, auth, prd_id):
    assert _put(client, auth, prd_id).json()["watcher_opt_in"] is True
    assert client.get(f"/api/prds/{prd_id}", headers=auth).json()["watcher_opt_in"] is True
    assert _put(client, auth, prd_id, False).json()["watcher_opt_in"] is False


def test_a_project_admin_who_is_not_the_owner_can_opt_in(client, auth, db, prd_id):
    project_id = db.get(Prd, prd_id).project_id
    admin = _login(client, db, "u_adm", "admin", project_id)
    assert _put(client, admin, prd_id).status_code == 200


def test_another_person_is_refused(client, auth, db, prd_id):
    project_id = db.get(Prd, prd_id).project_id
    member = _login(client, db, "u_mem", "member", project_id)
    r = _put(client, member, prd_id)
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "prd.watcher_opt_in_owner_or_admin"
    db.expire_all()
    assert db.get(Prd, prd_id).watcher_opt_in is False


def test_an_agent_credential_cannot_set_it(client, auth, prd_id):
    key = client.post("/api/api-keys", json={"name": "k"}, headers=auth).json()["plaintext"]
    r = client.put(f"/api/prds/{prd_id}/watcher-opt-in", json={"opt_in": True},
                   headers={"X-API-Key": key})
    assert r.status_code == 401, r.text
    r = client.put(f"/api/prds/{prd_id}/watcher-opt-in", json={"opt_in": True},
                   headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 401, r.text
    assert _put(client, auth, prd_id).status_code == 200  # control


# ---- the MCP read the fleet watcher depends on --------------------------------------------


def _mcp_get_prd(client, key, prd_id):
    """Over HTTP, through tools/call, the way `gbfleet until --on prd-approved` reads it."""
    res = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "get_prd", "arguments": {"prd_id": prd_id}}},
        headers={"X-API-Key": key},
    ).json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


def test_get_prd_over_mcp_carries_the_opt_in(client, auth):
    """The PRD watcher starts a drain only when `get_prd` says `watcher_opt_in: true`. If the
    field were dropped from the MCP reply, every fleet test (which fakes the server) would still
    pass and the real watcher would log "not opted in" for every PRD forever."""
    r = client.post("/api/prds", json={"title": "P", "project_id": "core"}, headers=auth)
    assert r.status_code in (200, 201), r.text
    pid = r.json()["id"]
    key = client.post("/api/api-keys", json={"name": "watcher"}, headers=auth).json()["plaintext"]

    assert _mcp_get_prd(client, key, pid)["watcher_opt_in"] is False
    assert _put(client, auth, pid).status_code == 200
    assert _mcp_get_prd(client, key, pid)["watcher_opt_in"] is True
    assert _put(client, auth, pid, False).status_code == 200
    assert _mcp_get_prd(client, key, pid)["watcher_opt_in"] is False


def test_get_prd_over_mcp_names_who_set_the_opt_in(client, auth):
    """`--include-unopted` keeps a person's off only when `get_prd` sends
    `watcher_opt_in_source`. The fleet tests fake that key onto the reply, so they
    stay green when the live tool omits it, and a missing key then reads as nobody
    having set it. The key has to be present even when the value is null."""
    r = client.post("/api/prds", json={"title": "P", "project_id": "core"}, headers=auth)
    assert r.status_code in (200, 201), r.text
    pid = r.json()["id"]
    key = client.post("/api/api-keys", json={"name": "watcher-source"}, headers=auth).json()["plaintext"]

    fresh = _mcp_get_prd(client, key, pid)
    assert "watcher_opt_in_source" in fresh
    assert fresh["watcher_opt_in_source"] is None

    assert _put(client, auth, pid, False).status_code == 200
    turned_off = _mcp_get_prd(client, key, pid)
    assert turned_off["watcher_opt_in"] is False
    assert turned_off["watcher_opt_in_source"] == "person"


def test_merge_is_off_by_default_set_by_the_person_and_cleared_on_opt_out(client, auth, prd_id):
    def get():
        return client.get(f"/api/prds/{prd_id}", headers=auth).json()["watcher_merge"]

    assert get() is False
    assert _put(client, auth, prd_id).json()["watcher_merge"] is False
    r = client.put(f"/api/prds/{prd_id}/watcher-opt-in",
                   json={"opt_in": True, "merge": True}, headers=auth)
    assert r.json()["watcher_merge"] is True and get() is True
    assert _put(client, auth, prd_id, False).json()["watcher_merge"] is False


# GRPH-2307: the box UI reads the opt-in and whether THIS person may switch it.

def _read(client, hdr, prd_id):
    return client.get(f"/api/prds/{prd_id}/watcher-opt-in", headers=hdr)


def test_the_owner_reads_the_state_and_may_set_it(client, auth, prd_id):
    client.put(f"/api/prds/{prd_id}/watcher-opt-in", json={"opt_in": True, "merge": False},
               headers=auth)
    got = _read(client, auth, prd_id)
    assert got.status_code == 200, got.text
    assert got.json() == {"prd": prd_id, "opt_in": True, "merge": False, "source": "person", "can_set": True,
                          "reason": None}


def test_a_member_reads_it_read_only_with_the_reason(client, auth, db, prd_id):
    project_id = db.get(Prd, prd_id).project_id
    member = _login(client, db, "u_ro", "member", project_id)
    got = _read(client, member, prd_id).json()
    assert got["can_set"] is False
    assert "owner or a project admin" in got["reason"]
    # The control: an admin who is not the owner may set it.
    admin = _login(client, db, "u_ad2", "admin", project_id)
    assert _read(client, admin, prd_id).json()["can_set"] is True


def test_opting_out_clears_merge_on_the_read(client, auth, prd_id):
    client.put(f"/api/prds/{prd_id}/watcher-opt-in", json={"opt_in": True, "merge": True},
               headers=auth)
    assert _read(client, auth, prd_id).json()["merge"] is True
    _put(client, auth, prd_id, False)
    got = _read(client, auth, prd_id).json()
    assert got["opt_in"] is False and got["merge"] is False
