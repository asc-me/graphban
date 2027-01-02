"""Runs S1 (GRPH-2214): a seat mint opens a run, the drain alert closes it.

Sabotage: drop the `runs_svc.close_from_alert` call in `alerts.post_drain_notice` and the
close tests fail; drop the join in `fleet.issue_enrolment` and the first-seat tests fail.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Agent, Enrolment, Membership, Run, utcnow
from app.services import fleet as fleet_svc
from app.services import prds as prds_svc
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
    return client.post("/api/projects", json={"name": "Runs"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def prd(db, proj):
    p = prds_svc.create_prd(db, title="Run me", project_id=proj)
    p.created_by = db.query(Membership).filter(
        Membership.project_id == proj, Membership.role == "owner").first().user_id
    db.commit()
    return p


def _mint(db, proj, prd, minter="GRPH-A1", wave="w1"):
    return fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave=wave,
                                     minted_by=minter, prd_id=prd.id)[0]


def _runs(db, proj):
    db.expire_all()
    return db.query(Run).filter(Run.project_id == proj).all()


def test_first_seat_opens_one_run_and_second_seat_joins_it(db, proj, prd):
    a, b = _mint(db, proj, prd), _mint(db, proj, prd)
    [run] = _runs(db, proj)
    assert a.run_id == b.run_id == run.id
    assert (run.name, run.scope_kind, run.scope_id, run.minted_by) == \
        ("w1", "prd", prd.id, "GRPH-A1")
    assert run.started_at is not None and run.closed_at is None


def test_another_supervisor_opens_its_own_run(db, proj, prd):
    _mint(db, proj, prd)
    _mint(db, proj, prd, minter="GRPH-A2", wave="w2")
    assert len(_runs(db, proj)) == 2


@pytest.mark.parametrize("outcome", ["drained", "stalled", "reach_refused"])
def test_drain_alert_closes_the_run(client, db, proj, prd, key, outcome):
    _mint(db, proj, prd)
    items = [{"item": "GRPH-9", "reason": "blocked"}] if outcome != "drained" else []
    r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                    json={"prd": prd.id, "outcome": outcome, "open_items": items})
    assert r.status_code == 200
    [run] = _runs(db, proj)
    assert run.outcome == outcome and run.closed_at is not None
    assert run.exit_reason == ("GRPH-9: blocked" if outcome == "stalled"
                               else run.exit_reason) and run.exit_reason
    assert runs_svc.run_dict(db, run)["state"] == outcome


def test_working_notice_leaves_the_run_open(client, db, proj, prd, key):
    _mint(db, proj, prd)
    client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                json={"prd": prd.id, "outcome": "working"})
    assert _runs(db, proj)[0].closed_at is None


def test_all_agents_offline_without_exit_reads_ended_not_drained(db, proj, prd):
    seat = _mint(db, proj, prd)
    db.add(Agent(id="GRPH-A9", number=9, project_id=proj, enrolment_id=seat.id,
                 last_seen_at=utcnow() - timedelta(days=1)))
    db.commit()
    [run] = _runs(db, proj)
    d = runs_svc.run_dict(db, run)
    assert d["state"] == "ended, no exit recorded" == d["outcome"]
    assert d["state"] != "drained"


def test_unrecorded_fields_read_not_recorded_never_blank(db, proj, prd):
    _mint(db, proj, prd)
    d = runs_svc.run_dict(db, _runs(db, proj)[0])
    assert d["machine"] == "not recorded" and d["exit_reason"] == "not recorded"
    assert d["closed_at"] is None


def test_drain_alert_does_not_close_another_supervisors_abandoned_run(client, db, proj, prd,
                                                                      key):
    """Bounce repro (lesson m_7d1286d89d): supervisor A's run is abandoned (its seat agent is
    offline); supervisor B drains the same PRD. B's alert closes B's run only — A's still
    reads `ended, no exit recorded`, never `drained`."""
    seat_a = _mint(db, proj, prd, minter="GRPH-A1", wave="wave")
    db.add(Agent(id="GRPH-A9", number=9, project_id=proj, enrolment_id=seat_a.id,
                 last_seen_at=utcnow() - timedelta(days=1)))
    db.commit()
    seat_b = _mint(db, proj, prd, minter="GRPH-A2", wave="wave")
    r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                    json={"prd": prd.id, "outcome": "drained"})
    assert r.status_code == 200
    by_id = {run.id: runs_svc.run_dict(db, run)["state"] for run in _runs(db, proj)}
    assert by_id[seat_b.run_id] == "drained"
    assert by_id[seat_a.run_id] == "ended, no exit recorded"
    assert sorted(by_id.values()) == ["drained", "ended, no exit recorded"]


def _fleet_registration_capabilities():
    """gbfleet's own `registration_capabilities`, read from source (the backend venv does not
    install gbfleet — same approach as test_fleet_blocker_contract)."""
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "fleet" / "src" / "gbfleet"
           / "until.py").read_text()
    [fn] = [n for n in ast.parse(src).body
            if isinstance(n, ast.FunctionDef) and n.name == "registration_capabilities"]
    ns: dict = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "until.py", "exec"),
         {}, ns)
    return ns["registration_capabilities"]


def test_a_supervisor_registered_the_way_gbfleet_registers_records_its_machine(
        client, db, proj, prd, key):
    """GRPH-2223: every real run read `machine` "not recorded" because `gbfleet until` never
    sent `capabilities.host`. Register through the real tool with the fleet's own payload."""
    caps = _fleet_registration_capabilities()(None, host="build-box-7")
    res = client.post("/api/mcp", headers={"X-API-Key": key}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "register_agent", "arguments": {
            "label": "gbfleet until (claude)", "role_hint": "planner",
            "worktree": "/tmp/repo", "capabilities": caps}}}).json()["result"]
    assert not res.get("isError"), res
    supervisor = res["structuredContent"]["agent_id"]

    _mint(db, proj, prd, minter=supervisor)
    [run] = _runs(db, proj)
    assert run.machine == "build-box-7"
    assert runs_svc.run_dict(db, run)["machine"] == "build-box-7"
