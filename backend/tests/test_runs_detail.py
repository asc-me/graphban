"""Runs S3 (GRPH-2216): GET /api/runs/{id} — timeline, children and left-behind checks.

Sabotage: make `left_behind` swallow a raising check as "found nothing" and the raise test
fails; drop the `expired` branch in `_timeline` and the expiry test fails.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Agent, AgentCall, ApiKey, AttemptTelemetry, Item, Run, utcnow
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
    return client.post("/api/projects", json={"name": "RunsDetail"}, headers=auth).json()["id"]


def _seeded(db, proj, *, started_days=0):
    seat = fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave="w", minted_by="GRPH-A1")[0]
    run = db.get(Run, seat.run_id)
    run.started_at = utcnow() - timedelta(days=started_days)
    db.add(Agent(id="GRPH-A9", number=9, project_id=proj, enrolment_id=seat.id,
                 last_seen_at=utcnow()))
    db.commit()
    return run, seat


def _get(client, auth, proj, run_id):
    r = client.get(f"/api/runs/{run_id}", params={"project_id": proj}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_children_and_clean_left_behind(client, db, auth, proj):
    run, seat = _seeded(db, proj)
    db.add(AttemptTelemetry(id="at1", enrolment_id=seat.id, project_id=proj, vendor="anthropic",
                            model="sonnet", wall_seconds=90, outcome="signed_off"))
    db.commit()
    body = _get(client, auth, proj, run.id)
    assert body["children"][0]["vendor"] == "anthropic"
    assert body["children"][0]["wall_seconds"] == 90 and body["children"][0]["outcome"] == "signed_off"
    assert body["left_behind"]["nothing_left_behind"] is True
    assert all(c["result"] == "ran, found nothing" for c in body["left_behind"]["checks"])


def test_timeline_and_found_checks(client, db, auth, proj):
    run, seat = _seeded(db, proj)
    from app.models import User
    key = ApiKey(id="k1", user_id=db.query(User).first().id, project_id=proj, prefix="gb_sk_x",
                 hashed_key="h")
    db.add(key)
    db.flush()
    db.add(AgentCall(project_id=proj, agent_id="GRPH-A9", api_key_id=key.id,
                         tool="claim_next", target="GRPH-1"))
    db.add(Item(id="GRPH-1", number=1, project_id=proj, title="x", status="review", built_by="GRPH-A9",
                branch="gb/x"))
    db.commit()
    body = _get(client, auth, proj, run.id)
    assert [e["kind"] for e in body["timeline"]["events"]] == ["claim"]
    by = {c["name"]: c for c in body["left_behind"]["checks"]}
    assert by["orphaned_branches"]["result"] == "ran, found 1"
    assert by["unsigned_reviews"]["result"] == "ran, found 1"
    assert body["left_behind"]["nothing_left_behind"] is False


def test_call_detail_past_retention_reads_expired(client, db, auth, proj):
    run, _ = _seeded(db, proj, started_days=30)
    body = _get(client, auth, proj, run.id)
    assert body["timeline"]["call_detail"] == "call detail expired"
    assert body["timeline"]["note"] == "call detail expired"


def test_a_raising_check_is_could_not_run_not_nothing(client, db, auth, proj, monkeypatch):
    run, _ = _seeded(db, proj)

    def boom(*a, **k):
        raise RuntimeError("CI pull refused (403)")
    monkeypatch.setitem(runs_svc.CHECKS, "red_ci", boom)
    body = _get(client, auth, proj, run.id)
    by = {c["name"]: c for c in body["left_behind"]["checks"]}
    assert by["red_ci"]["result"] == "could not run: CI pull refused (403)"
    assert by["orphaned_branches"]["result"] == "ran, found nothing"
    assert body["left_behind"]["nothing_left_behind"] is False


def test_unknown_run_is_404(client, auth, proj):
    r = client.get("/api/runs/nope", params={"project_id": proj}, headers=auth)
    assert r.status_code == 404
