"""Runs S2 (GRPH-2215): GET /api/runs lists the ledger, filters it, and retention deletes.

Sabotage: drop the `closed_at >= cutoff` clause in `list_runs` and the retention test fails;
drop `authz.require_readable` in the router and the stranger test fails.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Agent, Run, utcnow
from app.services import fleet as fleet_svc
from app.services import runs as runs_svc


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "RunsApi"}, headers=auth).json()["id"]


def _run(db, proj, id, *, started_days=1, closed_days=None, outcome=None, machine="m1",
         scope=("prd", "GRPH-P1")):
    r = Run(id=id, project_id=proj, name=id, scope_kind=scope[0], scope_id=scope[1],
            machine=machine, started_at=utcnow() - timedelta(days=started_days),
            closed_at=None if closed_days is None else utcnow() - timedelta(days=closed_days),
            outcome=outcome, exit_reason="done" if outcome else None)
    db.add(r)
    db.commit()
    return r


def _get(client, auth, proj, **q):
    r = client.get("/api/runs", params={"project_id": proj, **q}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_lists_newest_first_with_every_column(client, db, auth, proj):
    _run(db, proj, "run_old", started_days=5, closed_days=4, outcome="drained")
    _run(db, proj, "run_new", started_days=1, closed_days=0, outcome="stalled", machine="m2")
    body = _get(client, auth, proj)
    assert [r["id"] for r in body["runs"]] == ["run_new", "run_old"]
    row = body["runs"][0]
    for k in ("name", "scope", "machine", "started_at", "closed_at", "outcome", "items_built",
              "items_reviewed", "items_bounced", "items_merged", "pr_count", "tokens",
              "exit_reason"):
        assert k in row
    assert row["tokens"] == "not recorded" and row["scope"] == "prd:GRPH-P1"
    assert body["machines"] == ["m1", "m2"]


def test_filters_by_outcome_scope_and_machine(client, db, auth, proj):
    _run(db, proj, "a", closed_days=0, outcome="drained")
    _run(db, proj, "b", closed_days=0, outcome="stalled", machine="m2", scope=("line", "L1"))
    assert [r["id"] for r in _get(client, auth, proj, outcome="stalled")["runs"]] == ["b"]
    filtered = _get(client, auth, proj, machine="m2")
    assert [r["id"] for r in filtered["runs"]] == ["b"]
    # Picking a filter does not strip the other choices from the options.
    assert filtered["machines"] == ["m1", "m2"]
    assert filtered["scopes"] == ["line:L1", "prd:GRPH-P1"]
    assert [r["id"] for r in _get(client, auth, proj, scope="prd:GRPH-P1")["runs"]] == ["a"]


def test_open_run_with_no_agents_is_running_and_abandoned_reads_ended(client, db, auth, proj):
    _run(db, proj, "live")
    seat = fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave="w", minted_by="GRPH-A1")[0]
    gone = seat.run_id
    db.add(Agent(id="GRPH-A7", number=7, project_id=proj, enrolment_id=seat.id,
                 last_seen_at=utcnow() - timedelta(days=1)))
    db.commit()
    by = {r["id"]: r["outcome"] for r in _get(client, auth, proj)["runs"]}
    assert by["live"] == "running"
    assert by[gone] == "ended, no exit recorded"
    assert [r["id"] for r in _get(client, auth, proj, outcome="running")["runs"]] == ["live"]


def test_run_ended_past_retention_is_not_listed_and_is_purged(client, db, auth, proj):
    _run(db, proj, "ancient", started_days=120, closed_days=100, outcome="drained")
    _run(db, proj, "fresh", started_days=10, closed_days=5, outcome="drained")
    assert [r["id"] for r in _get(client, auth, proj)["runs"]] == ["fresh"]
    assert runs_svc.purge_expired(db) == 1
    assert [r.id for r in db.query(Run).filter(Run.project_id == proj)] == ["fresh"]


def test_stranger_cannot_read(client, auth, proj):
    r = client.get("/api/runs", params={"project_id": "nope"}, headers=auth)
    assert r.status_code in (403, 404)
