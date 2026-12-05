"""Bench requests: a person asks, the line's drain claims and records progress (GRPH-2089)."""
from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Agent, BenchRequest, Enrolment
from app.services.bench import _now


@pytest.fixture()
def env(client, auth):
    proj = client.post("/api/projects", json={"name": "BenchReq"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "drain", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    with SessionLocal() as db:
        seats = {}
        for name, line in (("drain1", "line-1"), ("drain2", "line-1"), ("plain", None)):
            seat = Enrolment(id=f"e-{name}", project_id=proj, code_hash=name, role="worker", expires_at=_now() + timedelta(hours=1),
                             line_id=line)
            db.add(seat)
            db.flush()
            db.add(Agent(id=f"a-{name}", project_id=proj, number=len(seats) + 1, enrolment_id=seat.id))
            seats[name] = f"a-{name}"
        db.commit()
    return {"proj": proj, "h": {"X-API-Key": key}, "auth": auth, "seats": seats}


def _url(env, path=""):
    return f"/api/bench/requests{path}?project_id={env['proj']}"


def _create(client, env):
    return client.post(_url(env), headers=env["auth"])


def _claim(client, env, who="drain1", **kw):
    return client.post(_url(env, "/claim"), headers=env["h"],
                       json={"agent_id": env["seats"][who], **kw})


def test_create_is_queued_and_idempotent_while_open(client, env):
    a = _create(client, env)
    assert a.status_code == 200 and a.json()["status"] == "queued"
    assert _create(client, env).json()["id"] == a.json()["id"]
    got = client.get(_url(env), headers=env["auth"]).json()["request"]
    assert got["id"] == a.json()["id"]


def test_api_key_cannot_create(client, env):
    assert client.post(_url(env), headers=env["h"]).status_code == 401


def test_claim_then_second_claim_409(client, env):
    _create(client, env)
    r = _claim(client, env)
    assert r.status_code == 200 and r.json()["request"]["status"] == "running"
    assert _claim(client, env, "drain2").status_code == 409


def test_claim_needs_a_line_drain(client, env):
    _create(client, env)
    assert _claim(client, env, "plain").status_code == 403


def test_claim_with_nothing_open(client, env):
    assert _claim(client, env).json() == {"claimed": False, "request": None}


def test_lapsed_lease_returns_to_queued(client, env):
    rid = _create(client, env).json()["id"]
    _claim(client, env)
    with SessionLocal() as db:
        db.get(BenchRequest, rid).lease_expires_at = _now() - timedelta(seconds=5)
        db.commit()
    assert client.get(_url(env), headers=env["auth"]).json()["request"]["status"] == "queued"
    assert _claim(client, env, "drain2").status_code == 200


def test_progress_per_pair_then_done(client, env):
    rid = _create(client, env).json()["id"]
    _claim(client, env)
    body = {"agent_id": env["seats"]["drain1"], "pairs": [
        {"vendor": "anthropic", "model": "sonnet", "state": "running"},
        {"vendor": "openai", "model": "gpt", "state": "skipped", "skip_reason": "not signed in"}]}
    r = client.post(_url(env, f"/{rid}/progress"), headers=env["h"], json=body).json()
    assert r["status"] == "running" and r["current"]["model"] == "sonnet"
    done = {"agent_id": env["seats"]["drain1"], "pairs": [
        {"vendor": "anthropic", "model": "sonnet", "state": "done", "baseline_id": "b1"}]}
    r = client.post(_url(env, f"/{rid}/progress"), headers=env["h"], json=done).json()
    assert r["status"] == "done"
    assert {p["state"] for p in r["pairs"]} == {"done", "skipped"}
    assert r["pairs"][0]["baseline_id"] == "b1"
    assert r["pairs"][1]["skip_reason"] == "not signed in"


def test_failure_and_failed_pair_still_done(client, env):
    rid = _create(client, env).json()["id"]
    _claim(client, env)
    h = env["seats"]["drain1"]
    r = client.post(_url(env, f"/{rid}/progress"), headers=env["h"], json={
        "agent_id": h, "pairs": [{"vendor": "anthropic", "model": "m", "state": "failed",
                                  "failure": "boom"}]}).json()
    assert r["status"] == "done"
    rid2 = _create(client, env).json()["id"]
    _claim(client, env)
    r = client.post(_url(env, f"/{rid2}/progress"), headers=env["h"],
                    json={"agent_id": h, "failure": "no pair opened"}).json()
    assert r["status"] == "failed" and r["failure"] == "no pair opened"


def test_cancel_and_heartbeat(client, env):
    rid = _create(client, env).json()["id"]
    _claim(client, env)
    hb = client.post(_url(env, f"/{rid}/heartbeat"), headers=env["h"],
                     json={"agent_id": env["seats"]["drain2"]})
    assert hb.status_code == 409
    hb = client.post(_url(env, f"/{rid}/heartbeat"), headers=env["h"],
                     json={"agent_id": env["seats"]["drain1"]})
    assert hb.status_code == 200
    assert client.post(_url(env, f"/{rid}/cancel"), headers=env["auth"]).json()["status"] == "cancelled"
    assert client.post(_url(env, f"/{rid}/cancel"), headers=env["auth"]).status_code == 409
    assert _create(client, env).json()["id"] != rid


# GRPH-2227. `gbfleet until --line` registers as a planner from its stored key, with no seat,
# and names the line it drives as `line_id` on the claim. That is the shape tested here,
# registered through the same MCP call the drain makes, not a seat it never holds.

def _register(client, env, role_hint="planner", **extra):
    r = client.post("/api/mcp", headers=env["h"], json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "register_agent", "arguments": {
            "label": "gbfleet until", "role_hint": role_hint, "worktree": "/tmp/repo",
            "project_id": env["proj"], **extra}}})
    sc = r.json()["result"]["structuredContent"]
    assert "agent_id" in sc, sc
    return sc


@pytest.fixture()
def line_key(client, env):
    return client.post(f"/api/projects/{env['proj']}/line", headers=env["auth"]).json()["id"]


def _claim_as(client, env, agent_id, **kw):
    return client.post(_url(env, "/claim"), headers=env["h"],
                       json={"agent_id": agent_id, **kw})


def test_a_line_drain_as_until_registers_it_claims_by_naming_its_line(client, env, line_key):
    """Sabotage: restore the enrolment-only check and this is a 403 again."""
    drain = _register(client, env)
    assert drain["active_role"] in ("planner", "all-in-one") and not drain.get("enrolled")
    _create(client, env)
    r = _claim_as(client, env, drain["agent_id"], line_id=line_key)
    assert r.status_code == 200, r.text
    assert r.json()["request"]["status"] == "running"
    assert r.json()["request"]["claimed_by"] == drain["agent_id"]


def test_the_line_signal_is_line_id_so_a_prd_drain_is_refused(client, env, line_key):
    """A `--prd` drain registers the same way and sends no line_id."""
    drain = _register(client, env)
    _create(client, env)
    r = _claim_as(client, env, drain["agent_id"])
    assert r.status_code == 403 and "line_id" in r.json()["detail"]


def test_a_line_that_is_not_this_projects_is_refused(client, env, line_key):
    drain = _register(client, env)
    _create(client, env)
    assert _claim_as(client, env, drain["agent_id"], line_id="GRPH-L999").status_code == 403


def test_a_worker_seat_naming_the_line_is_still_refused(client, env, line_key):
    """The seat is the grant: an item or PRD seat cannot borrow a line by naming it."""
    _create(client, env)
    assert _claim(client, env, "plain", line_id=line_key).status_code == 403


def test_a_seatless_worker_naming_the_line_is_refused(client, env, line_key):
    with SessionLocal() as db:
        db.add(Agent(id="a-loose", project_id=env["proj"], number=99, active_role="worker"))
        db.commit()
    _create(client, env)
    assert _claim_as(client, env, "a-loose", line_id=line_key).status_code == 403
