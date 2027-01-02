"""Planner hold reasons (GRPH-2935, PRD GRPH-P144).

A drain notice carries the ready tickets gbfleet held back; the server keeps the latest set
per drain and the Live board returns it with the time it was posted.

Sabotage: drop the `hold_svc.record` call in `alerts.post_drain_notice` and every stored-set
test fails. Make `clean(None)` return `[]` and the older-gbfleet test fails ("not reported"
reads as an empty list). Drop `require_readable` from `GET /api/live` and the stranger test
fails.
"""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.services import hold_reasons as hold_svc
from app.services import prds as prds_svc


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Holds"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def prd(db, proj):
    p = prds_svc.create_prd(db, title="Hold me", project_id=proj)
    db.commit()
    return p


def _post(client, key, prd, outcome="stalled", **extra):
    r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                    json={"prd": prd.id, "outcome": outcome,
                          "open_items": [{"item": "X-1", "reason": "held"}], **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _held(client, auth, proj):
    r = client.get(f"/api/live?project_id={proj}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["held"]


TWO = [{"item": "X-1", "kind": "contention", "detail": "Its cluster is held by GRPH-A1."},
       {"item": "X-2", "kind": "review_hold_stale", "detail": "A stale review hold."}]


def test_two_held_tickets_are_stored_and_read(client, auth, key, proj, prd):
    _post(client, key, prd, held=TWO)
    held = _held(client, auth, proj)
    assert len(held) == 1
    row = held[0]
    assert row["prd_id"] == prd.id and row["reported"] is True
    assert row["items"] == TWO
    assert row["posted_at"]


def test_a_second_notice_replaces_the_set(client, auth, key, proj, prd):
    _post(client, key, prd, held=TWO)
    first = _held(client, auth, proj)[0]["posted_at"]
    one = [{"item": "X-3", "kind": "proposal_held_undeclared", "detail": "Undeclared files."}]
    # The same outcome and text: the alert does not change, the held set still does.
    _post(client, key, prd, held=one)
    held = _held(client, auth, proj)
    assert len(held) == 1
    assert held[0]["items"] == one
    assert held[0]["posted_at"] >= first


def test_a_drain_that_posts_none_clears_it(client, auth, key, proj, prd):
    _post(client, key, prd, held=TWO)
    _post(client, key, prd, outcome="working", held=[])
    held = _held(client, auth, proj)
    assert held[0]["reported"] is True and held[0]["items"] == []


def test_an_older_gbfleet_reads_not_reported(client, auth, key, proj, prd):
    _post(client, key, prd, held=TWO)
    _post(client, key, prd)  # no held field at all
    held = _held(client, auth, proj)
    assert held[0]["reported"] is False
    assert held[0]["items"] is None


def test_named_drains_keep_their_own_sets(client, auth, key, proj, prd):
    _post(client, key, prd, held=TWO, drain="main")
    _post(client, key, prd, held=[], drain="side")
    by = {r["drain"]: r for r in _held(client, auth, proj)}
    assert by["main"]["items"] == TWO and by["side"]["items"] == []


def test_a_caller_without_access_gets_no_held_set(client, auth, key, proj, prd):
    _post(client, key, prd, held=TWO)
    r = client.post("/api/auth/login", json={"email": "ops@ascme-labs.com",
                                             "password": "graphban"})
    ops = {"Authorization": f"Bearer {r.json()['access_token']}"}
    got = client.get(f"/api/live?project_id={proj}", headers=ops)
    assert got.status_code in (403, 404)
    assert "X-1" not in got.text
    rooms = client.get(f"/api/live/rooms?project_id={proj}", headers=ops)
    assert rooms.status_code in (403, 404)
    assert "X-1" not in rooms.text


def test_rooms_carry_the_held_set(client, auth, key, proj, prd):
    _post(client, key, prd, held=TWO)
    r = client.get(f"/api/live/rooms?project_id={proj}", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["rooms"][0]["board"]["held"][0]["items"] == TWO


def test_clean_bounds_and_normalises():
    assert hold_svc.clean(None) is None
    got = hold_svc.clean([{"item": " A-1 ", "kind": "Review Hold-Stale", "detail": "a\n b"},
                          {"item": "A-1", "kind": "dup"}, {"item": ""}, {"item": "A-2"}])
    assert got == [{"item": "A-1", "kind": "review_hold_stale", "detail": "a b"},
                   {"item": "A-2", "kind": hold_svc.UNKNOWN_KIND, "detail": ""}]
