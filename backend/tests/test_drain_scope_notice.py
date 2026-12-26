"""A scope of a multi-scope drain says it left, and the drain ran on (GRPH-2399, P122).

`until --drain` posts the same `/api/fleet/drain-notices` a single-PRD drain posts, plus the
drain's name. The `drained` alert then says the PRD left that drain and the drain keeps
running for its other scopes; a stall says which drain it is in. A post without `drain` is
read exactly as before.

Sabotage: drop `drain` from the route's `alerts_svc.post_drain_notice` call and the two
named-drain tests fail (the alert reads as the whole drain finishing).
"""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import Alert, Membership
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
    return client.post("/api/projects", json={"name": "Scopes"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def prd(db, proj):
    p = prds_svc.create_prd(db, title="One scope", project_id=proj)
    owner = db.query(Membership).filter(Membership.project_id == proj,
                                        Membership.role == "owner").first().user_id
    p.created_by = owner
    db.commit()
    return p


def _post(client, key, prd, outcome, items=(), **extra):
    return client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                       json={"prd": prd.id, "outcome": outcome,
                             "open_items": [{"item": i, "reason": why} for i, why in items],
                             **extra})


def _live(db, prd):
    db.expire_all()
    return db.query(Alert).filter(Alert.prd_id == prd.id, Alert.cleared_at.is_(None)).all()


def test_a_scope_that_left_its_drain_says_so_and_that_the_drain_runs_on(client, key, prd, db):
    r = _post(client, key, prd, "drained", drain="main")
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True
    [row] = _live(db, prd)
    assert row.kind == "drain_drained"
    assert "left the drain" in row.body and "'main'" in row.body
    assert "keeps running for its other scopes" in row.body


def test_a_stalled_scope_names_its_drain_above_the_items(client, key, prd, db):
    r = _post(client, key, prd, "stalled", [("GRPH-9", "not ready: backlog")], drain="main")
    assert r.status_code == 200, r.text
    [row] = _live(db, prd)
    assert row.kind == "drain_stalled"
    assert row.body.splitlines() == ["In drain 'main':", "GRPH-9: not ready: backlog"]


def test_a_single_prd_drain_notice_reads_as_before(client, key, prd, db):
    assert _post(client, key, prd, "drained").status_code == 200
    [row] = _live(db, prd)
    assert "left the drain" not in row.body and "finished: nothing is left" in row.body


def test_the_same_scope_notice_twice_changes_nothing(client, key, prd, db):
    assert _post(client, key, prd, "drained", drain="main").json()["changed"] is True
    assert _post(client, key, prd, "drained", drain="main").json()["changed"] is False
    assert len(_live(db, prd)) == 1


# ---- the drain's held set rides on its scope notices (GRPH-3118) -------------------------------

HELD = [{"item": "X-1", "kind": "contention", "detail": "Its cluster is held by GRPH-A1."},
        {"item": "X-2", "kind": "delegate_held", "detail": "A stale review hold."}]


def _held_of(client, auth, proj, drain):
    r = client.get(f"/api/live?project_id={proj}", headers=auth)
    assert r.status_code == 200, r.text
    return {row["drain"]: row for row in r.json()["held"]}.get(drain)


@pytest.fixture()
def line(db, proj):
    from app.services import lines as lines_svc

    return lines_svc.create_line(db, proj)


def test_a_drain_scope_notice_stores_the_drains_held_set(client, auth, key, proj, prd, db):
    assert _post(client, key, prd, "working", drain="main", held=HELD).status_code == 200
    row = _held_of(client, auth, proj, "main")
    assert row["reported"] is True and row["items"] == HELD
    assert _post(client, key, prd, "working", drain="main", held=[]).status_code == 200
    row = _held_of(client, auth, proj, "main")
    assert row["reported"] is True and row["items"] == []


def test_a_line_scope_reports_its_held_set_and_writes_no_alert(client, auth, key, proj, line,
                                                              db):
    """Sabotage: route a line notice down the PRD path and it answers 422."""
    def post(**extra):
        return client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                           json={"line": line.id, "outcome": "working", "open_items": [],
                                 "drain": "upkeep", **extra})

    r = post(held=HELD)
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True and r.json()["alerts"] == 0
    row = _held_of(client, auth, proj, "upkeep")
    assert row["reported"] is True and row["items"] == HELD and row["prd_id"] is None
    assert post(held=HELD).json()["changed"] is False
    assert post(held=[]).json()["changed"] is True
    assert _held_of(client, auth, proj, "upkeep")["items"] == []
    db.expire_all()
    assert db.query(Alert).filter(Alert.project_id == proj).count() == 0


def test_a_line_scope_is_never_drained_or_stalled(client, key, line):
    for outcome in ("drained", "stalled"):
        r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                        json={"line": line.id, "outcome": outcome, "drain": "upkeep",
                              "held": []})
        assert r.status_code == 422, outcome


def test_a_line_outside_the_keys_projects_is_404(client, auth, key):
    other = client.post("/api/projects", json={"name": "Other"}, headers=auth).json()["id"]
    from app.services import lines as lines_svc

    s = SessionLocal()
    try:
        foreign = lines_svc.create_line(s, other).id
    finally:
        s.close()
    r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                    json={"line": foreign, "outcome": "working", "drain": "upkeep",
                          "held": []})
    assert r.status_code == 404, r.text
