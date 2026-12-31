"""The arbiter's server setting and the per-project Follow / On / Off (GRPH-3424, P163)."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import Event, Project
from app.services import arbiter_config


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _member(client):
    r = client.post("/api/auth/register", json={
        "name": "Member", "email": "member@example.com", "handle": "member",
        "password": "s3cure-pass", "accept_license": True})
    assert r.status_code == 201, r.text
    token = client.post("/api/auth/login", json={
        "email": "member@example.com", "password": "s3cure-pass"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_the_server_setting_is_off_with_no_model_and_two_at_once(client, auth):
    out = client.get("/api/settings/arbiter", headers=auth).json()
    assert (out["on"], out["model"], out["max_running"]) == (False, "", 2)


def test_an_admin_changes_it_and_it_is_audited(client, auth, db):
    r = client.put("/api/settings/arbiter", json={"on": True, "max_running": 3}, headers=auth)
    assert r.status_code == 200, r.text
    assert (r.json()["on"], r.json()["max_running"]) == (True, 3)
    assert client.get("/api/settings/arbiter", headers=auth).json()["on"] is True
    db.expire_all()
    events = db.scalars(select(Event).where(Event.action == "set_arbiter_setting")).all()
    assert len(events) == 1


def test_a_member_and_an_api_key_are_refused_and_nothing_changes(client, auth, db):
    member = _member(client)
    r = client.put("/api/settings/arbiter", json={"on": True}, headers=member)
    assert r.status_code == 403 and "settings.arbiter_needs_box_admin" in r.text
    key = client.post("/api/api-keys", json={"name": "k", "project_id": "core", "scopes": ["read", "write"]}, headers=auth).json()["plaintext"]
    for h in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        r = client.put("/api/settings/arbiter", json={"on": True}, headers=h)
        assert r.status_code == 403 and "settings.arbiter_person_only" in r.text
    db.expire_all()
    assert arbiter_config.read(db)["on"] is False
    assert db.scalars(select(Event).where(Event.action == "set_arbiter_setting")).all() == []


def test_follow_on_off_and_the_old_form(client, auth, db):
    p = client.get("/api/projects/core/arbiter", headers=auth).json()
    assert (p["on"], p["mode"]) == (False, "follow")
    client.put("/api/settings/arbiter", json={"on": True}, headers=auth)
    assert client.get("/api/projects/core/arbiter", headers=auth).json()["on"] is True
    r = client.put("/api/projects/core/arbiter", json={"mode": "off"}, headers=auth).json()
    assert (r["on"], r["mode"]) == (False, "off")
    client.put("/api/settings/arbiter", json={"on": False}, headers=auth)
    r = client.put("/api/projects/core/arbiter", json={"mode": "on"}, headers=auth).json()
    assert (r["on"], r["mode"]) == (True, "on")
    r = client.put("/api/projects/core/arbiter", json={"on": False}, headers=auth).json()
    assert (r["on"], r["mode"]) == (False, "off")
    r = client.put("/api/projects/core/arbiter", json={"on": True}, headers=auth).json()
    assert (r["on"], r["mode"]) == (True, "on")


def test_a_project_made_after_the_server_setting_is_covered(client, auth, db):
    client.put("/api/settings/arbiter", json={"on": True}, headers=auth)
    r = client.post("/api/projects", json={"name": "Later", "tag": "LTR"}, headers=auth)
    assert r.status_code in (200, 201), r.text
    db.expire_all()
    later = db.get(Project, r.json()["id"])
    assert later.arbiter_mode == "follow" and arbiter_config.arbiter_is_on(db, later)


def test_the_server_setting_leaves_industry_standards_alone(client, auth, db):
    client.put("/api/projects/core/arbiter", json={"standards": True}, headers=auth)
    client.put("/api/settings/arbiter", json={"on": True}, headers=auth)
    assert client.get("/api/projects/core/arbiter", headers=auth).json()["standards"] is True
