"""Runs lifecycle (GRPH-2238): one installed drain service is one run, and runs close on
their own.

`gbfleet service` restarts `until` every interval; each start registers a NEW supervisor. A
run keyed on its minter became a new run every ~5 minutes, and since only a PRD notice closed
a run, none of them ever closed.

Sabotage: key the open-run match on the minter again (drop the `service` branch in
`runs.open_for_seat`) and `test_consecutive_service_starts_extend_one_run` fails; drop the
close loop in `runs.settle` and `test_a_line_run_closes_with_no_alert` fails.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Agent, Enrolment, Run, utcnow
from app.services import fleet as fleet_svc
from app.services import runs as runs_svc

LINE = "GRPH-L1"
HOST = "vicious-apogee"


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "RunsLife"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


def _fleet_registration_capabilities():
    """gbfleet's own `registration_capabilities`, read from source (as test_runs does)."""
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "fleet" / "src" / "gbfleet"
           / "until.py").read_text()
    [fn] = [n for n in ast.parse(src).body
            if isinstance(n, ast.FunctionDef) and n.name == "registration_capabilities"]
    ns: dict = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "until.py", "exec"), {}, ns)
    return ns["registration_capabilities"]


def _register(client, key, *, service: str | None = "drain", every: int = 300,
              host: str = HOST) -> str:
    """Register a supervisor exactly as `gbfleet until` does — as a service start when
    `service` is set (the unit's env), else as a one-off."""
    drain = {"service": service, "every": every, "prd": None} if service else None
    caps = _fleet_registration_capabilities()(drain, host=host)
    res = client.post("/api/mcp", headers={"X-API-Key": key}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "register_agent", "arguments": {
            "label": "gbfleet until (claude)", "role_hint": "planner",
            "worktree": "/tmp/repo", "capabilities": caps}}}).json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]["agent_id"]


def _mint(db, proj, minter, line=LINE):
    return fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave="wave",
                                     minted_by=minter, line_id=line)[0]


def _age(db, run_id: str, minutes: float) -> None:
    """Move everything a run (and its supervisors) recorded `minutes` into the past."""
    db.expire_all()
    then = utcnow() - timedelta(minutes=minutes)
    run = db.get(Run, run_id)
    run.started_at = then
    for seat in db.query(Enrolment).filter(Enrolment.run_id == run_id):
        seat.created_at = then
        for a in db.query(Agent).filter(Agent.id.in_([seat.minted_by, seat.consumed_by])):
            a.last_seen_at = then
        for a in db.query(Agent).filter(Agent.enrolment_id == seat.id):
            a.last_seen_at = then
    db.commit()


def _runs(db, proj):
    db.expire_all()
    return db.query(Run).filter(Run.project_id == proj).order_by(Run.started_at).all()


def _listed(client, auth, proj):
    r = client.get("/api/runs", params={"project_id": proj}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["runs"]


def test_consecutive_service_starts_extend_one_run(client, db, proj, key):
    first = _register(client, key)
    seat_a = _mint(db, proj, first)
    _age(db, seat_a.run_id, minutes=5)  # the first cycle exited; launchd restarts it
    second = _register(client, key)
    assert second != first, "each service start registers a new supervisor"
    seat_b = _mint(db, proj, second)
    [run] = _runs(db, proj)
    assert seat_a.run_id == seat_b.run_id == run.id
    assert run.closed_at is None and run.machine == HOST
    assert (run.scope_kind, run.scope_id) == ("line", LINE)


def test_another_service_or_machine_is_another_run(client, db, proj, key):
    _mint(db, proj, _register(client, key))
    _mint(db, proj, _register(client, key, service="other"))
    _mint(db, proj, _register(client, key, host="other-box"))
    assert len(_runs(db, proj)) == 3


def test_a_restart_after_the_idle_window_opens_a_new_run_and_closes_the_old(
        client, db, proj, key):
    seat_a = _mint(db, proj, _register(client, key))
    window = runs_svc.RUN_IDLE_WINDOW_SECONDS / 60
    _age(db, seat_a.run_id, minutes=window + 5)
    seat_b = _mint(db, proj, _register(client, key))
    old, new = _runs(db, proj)
    assert seat_b.run_id == new.id != old.id == seat_a.run_id
    assert old.closed_at is not None and old.outcome == runs_svc.IDLE
    assert new.closed_at is None


def test_a_line_run_closes_with_no_alert(client, db, auth, proj, key):
    """A one-off `until` on a line: no PRD notice will ever come. Once it and its seats are
    gone past the idle window the run closes `exited`; a service's run closes `idle`."""
    one_off = _mint(db, proj, _register(client, key, service=None))
    service = _mint(db, proj, _register(client, key), line="GRPH-L2")
    gone = utcnow() - timedelta(days=1)
    db.add(Agent(id="GRPH-A901", number=901, project_id=proj, enrolment_id=one_off.id,
                 last_seen_at=gone))
    db.commit()
    for seat in (one_off, service):
        _age(db, seat.run_id, minutes=runs_svc.RUN_IDLE_WINDOW_SECONDS / 60 + 1)
    by = {r["id"]: r for r in _listed(client, auth, proj)}
    assert by[one_off.run_id]["outcome"] == runs_svc.EXITED
    assert by[service.run_id]["outcome"] == runs_svc.IDLE
    for run in _runs(db, proj):
        assert run.closed_at is not None and run.exit_reason


def test_a_live_seat_keeps_its_run_open_past_the_window(client, db, auth, proj, key):
    seat = _mint(db, proj, _register(client, key, service=None))
    _age(db, seat.run_id, minutes=runs_svc.RUN_IDLE_WINDOW_SECONDS / 60 + 1)
    db.add(Agent(id="GRPH-A902", number=902, project_id=proj, enrolment_id=seat.id,
                 last_seen_at=utcnow()))
    db.commit()
    [row] = _listed(client, auth, proj)
    assert row["outcome"] == "running" and row["closed_at"] is None


def test_each_one_off_until_gets_its_own_run(client, db, proj, key):
    a = _mint(db, proj, _register(client, key, service=None))
    _age(db, a.run_id, minutes=1)
    b = _mint(db, proj, _register(client, key, service=None))
    assert a.run_id != b.run_id
    assert all(r.closed_at is None for r in _runs(db, proj))


def test_runs_opened_before_the_fix_are_merged_and_closed_on_first_read(
        client, db, auth, proj, key):
    """The box's existing rows: one service, a new run per start 5 minutes apart, none
    closed. The first read folds them into one run and closes it."""
    seats = []
    for n in range(4):
        sup = _register(client, key)
        run = Run(id=f"run_old{n}", project_id=proj, name=f"line:{LINE}", scope_kind="line",
                  scope_id=LINE, machine=HOST, minted_by=sup)
        db.add(run)
        db.flush()
        seat = Enrolment(id=f"seat-old-{n}", project_id=proj, code_hash=f"h{n}",
                         role="worker", wave="wave", minted_by=sup, line_id=LINE,
                         run_id=run.id, expires_at=utcnow())
        db.add(seat)
        db.commit()
        _age(db, run.id, minutes=60 - 5 * n)
        seats.append(seat.id)
    rows = _listed(client, auth, proj)
    assert len(rows) == 1
    [run] = _runs(db, proj)
    assert run.id == "run_old0" and run.outcome == runs_svc.IDLE and run.closed_at
    assert {e.run_id for e in db.query(Enrolment).filter(Enrolment.id.in_(seats))} == {run.id}
