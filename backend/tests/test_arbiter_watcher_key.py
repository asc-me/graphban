"""The arbiter watcher's key (GRPH-3426, P163 "Keys").

Sabotage (a): make `deps.watcher_route_allowed` return True. The fence tests fail.
Sabotage (b): delete the `if row.arbiter_watcher: return None` in `apikey.idle_window`/`lapse_act`:
`test_it_is_not_revoked_for_being_idle` fails.
Sabotage (c): delete the `key.arbiter_watcher` line in `authz.key_readable_ids`: the reach test fails.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import ApiKey, ArbiterWatcherReport, Event, utcnow
from app.security import authz
from app.security.apikey import sweep_idle, verify_api_key
from app.security.deps import ARBITER_WATCHER_KEY_ROUTES

RULE = "keys.arbiter_watcher_limited"


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _make(client, auth):
    r = client.post("/api/settings/arbiter/keys", json={}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()


def _member(client):
    client.post("/api/auth/register", json={
        "name": "Member", "email": "member@example.com", "handle": "member",
        "password": "s3cure-pass", "accept_license": True})
    token = client.post("/api/auth/login", json={
        "email": "member@example.com", "password": "s3cure-pass"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_only_a_signed_in_admin_makes_lists_and_revokes_it(client, auth):
    made = _make(client, auth)
    member = _member(client)
    plain = client.post("/api/api-keys", json={"name": "k", "project_id": "core",
                        "scopes": ["read", "write"]}, headers=auth).json()["plaintext"]
    calls = (("post", "/api/settings/arbiter/keys", {"json": {}}),
             ("get", "/api/settings/arbiter/keys", {}),
             ("delete", f"/api/settings/arbiter/keys/{made['id']}", {}))
    for method, path, kw in calls:
        r = getattr(client, method)(path, headers=member, **kw)
        assert r.status_code == 403 and "settings.arbiter_key_needs_box_admin" in r.text
        for h in ({"X-API-Key": plain}, {"Authorization": f"Bearer {plain}"},
                  {"X-API-Key": made["plaintext"]}):
            r = getattr(client, method)(path, headers=h, **kw)
            assert r.status_code == 403, (path, r.text)
    listed = client.get("/api/settings/arbiter/keys", headers=auth).json()
    assert [k["id"] for k in listed] == [made["id"]] and listed[0]["revoked"] is False
    assert client.delete(f"/api/settings/arbiter/keys/{made['id']}", headers=auth).status_code == 204


def test_the_plaintext_is_returned_once_and_stored_nowhere(client, auth, db):
    made = _make(client, auth)
    raw = made["plaintext"]
    assert raw.startswith("gb_wk_")
    assert raw not in client.get("/api/settings/arbiter/keys", headers=auth).text
    assert raw not in client.get("/api/api-keys", headers=auth).text
    db.expire_all()
    assert raw not in str([(e.meta, e.detail if hasattr(e, "detail") else "")
                           for e in db.scalars(select(Event)).all()])
    row = db.get(ApiKey, made["id"])
    assert raw not in (row.hashed_key, row.prefix) and row.project_id is None
    assert row.expires_at is None


def test_it_reports_and_a_second_report_replaces_the_first(client, auth, db):
    raw = _make(client, auth)["plaintext"]
    h = {"X-API-Key": raw}
    r = client.put("/api/arbiter/watcher", json={
        "machine": "m1", "model": "sonnet", "check_every_seconds": 30}, headers=h)
    assert r.status_code == 200, r.text
    client.put("/api/arbiter/watcher", json={"machine": "m1", "model": "opus",
                                             "check_every_seconds": 60}, headers=h)
    client.put("/api/arbiter/watcher", json={"machine": "m2"}, headers=h)
    db.expire_all()
    rows = db.scalars(select(ArbiterWatcherReport).order_by(ArbiterWatcherReport.machine)).all()
    assert [(r.machine, r.model, r.check_every_seconds) for r in rows] == [
        ("m1", "opus", 60), ("m2", "", 0)]
    assert all(r.last_checked_at for r in rows)


def test_list_start_and_try_answer_501_until_built(client, auth):
    h = {"X-API-Key": _make(client, auth)["plaintext"]}
    assert client.get("/api/arbiter/questions", headers=h).status_code == 501
    assert client.post("/api/arbiter/starts", headers=h).status_code == 501
    assert client.post("/api/arbiter/tries", headers=h).status_code == 501


def test_every_registered_route_outside_its_four_calls_is_refused(client, auth):
    raw = _make(client, auth)["plaintext"]
    seen = 0
    for path, ops in client.app.openapi()["paths"].items():
        if path in ARBITER_WATCHER_KEY_ROUTES:
            continue
        for method in ops:
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            concrete = path.replace("{", "x").replace("}", "")
            for h in ({"X-API-Key": raw}, {"Authorization": f"Bearer {raw}"}):
                r = client.request(method, concrete, headers=h)
                assert r.status_code == 403 and RULE in r.text, (method, path, r.status_code)
                seen += 1
    assert seen > 100


def test_named_cases_and_mcp(client, auth):
    raw = _make(client, auth)["plaintext"]
    h = {"X-API-Key": raw}
    for method, path in (("get", "/api/items/GRPH-1"), ("post", "/api/mcp"),
                         ("post", "/api/items/GRPH-1/answer"),
                         ("post", "/api/arbiter/questions/x/accept"),
                         ("get", "/api/no-such-route")):
        r = getattr(client, method)(path, headers=h)
        assert r.status_code == 403 and RULE in r.text, (path, r.text)
    for call in ("get_item_details", "answer_wait", "recommend_ruling"):
        r = client.post("/api/mcp", headers=h, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": call, "arguments": {}}})
        assert r.status_code == 403 and RULE in r.text


def test_it_reaches_no_project(client, auth, db):
    row = db.get(ApiKey, _make(client, auth)["id"])
    assert authz.key_readable_ids(db, row) == []
    assert authz.key_writable_ids(db, row) == []
    row.scopes = ["read", "write"]
    assert authz.key_readable_ids(db, row) == [] and authz.key_writable_ids(db, row) == []


def test_it_is_not_revoked_for_being_idle(client, auth, db):
    made = _make(client, auth)
    row = db.get(ApiKey, made["id"])
    old = utcnow() - timedelta(days=400)
    row.created_at = old
    row.last_used = old
    db.commit()
    assert sweep_idle(db)["revoked"] == 0
    assert verify_api_key(db, made["plaintext"]) is not None
    assert client.put("/api/arbiter/watcher", json={"machine": "m"},
                      headers={"X-API-Key": made["plaintext"]}).status_code == 200


def test_revoking_stops_it_at_once(client, auth):
    made = _make(client, auth)
    h = {"X-API-Key": made["plaintext"]}
    assert client.put("/api/arbiter/watcher", json={"machine": "m"}, headers=h).status_code == 200
    assert client.delete(f"/api/settings/arbiter/keys/{made['id']}", headers=auth).status_code == 204
    assert client.put("/api/arbiter/watcher", json={"machine": "m"}, headers=h).status_code == 401
