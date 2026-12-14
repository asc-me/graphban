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
