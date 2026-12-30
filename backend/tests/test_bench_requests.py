"""Bench requests: a person asks, the line's drain claims and records progress (GRPH-2089)."""
from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Agent, BenchBaseline, BenchRequest, Enrolment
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


def test_read_only_key_sees_lapsed_lease_without_requeuing_it(client, env):
    rid = _create(client, env).json()["id"]
    assert _claim(client, env).status_code == 200
    expired = _now() - timedelta(minutes=1)
    with SessionLocal() as db:
        db.get(BenchRequest, rid).lease_expires_at = expired
        db.commit()

    key = client.post("/api/api-keys", headers=env["auth"], json={
        "name": "reader", "project_id": env["proj"], "scopes": ["read"],
    }).json()["plaintext"]
    response = client.get(_url(env), headers={"X-API-Key": key})
    assert response.status_code == 200
    request = response.json()["request"]
    assert request["id"] == rid
    assert request["status"] == "queued"
    assert request["claimed_by"] is None
    with SessionLocal() as db:
        stored = db.get(BenchRequest, rid)
        assert stored.status == "running"
        assert stored.claimed_by == env["seats"]["drain1"]
        assert stored.lease_expires_at is not None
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


# GRPH-2248. Task-level progress: one claim is one task, not one pair.

def _plan(client, env, rid, pairs):
    return client.post(_url(env, f"/{rid}/progress"), headers=env["h"],
                       json={"agent_id": env["seats"]["drain1"], "pairs": pairs})


def _claim_task(client, env, who="drain1", **kw):
    return client.post(_url(env, "/claim-task"), headers=env["h"],
                       json={"agent_id": env["seats"][who], **kw})


def _outcome(client, env, rid, vendor, model, task, who="drain1", outcome="check_green", **kw):
    return client.post(_url(env, f"/{rid}/outcome"), headers=env["h"], json={
        "agent_id": env["seats"][who], "vendor": vendor, "model": model, "task_id": task,
        "outcome": outcome, "binary_version": "1.2.3", **kw})


def _lapse_task(rid, vendor, model, task):
    with SessionLocal() as db:
        req = db.get(BenchRequest, rid)
        pairs = [dict(p) for p in req.pairs]
        for p in pairs:
            if (p["vendor"], p["model"]) == (vendor, model):
                p["tasks"] = [({**t, "lease_expires_at": (_now() - timedelta(seconds=5)).isoformat()}
                               if t["task_id"] == task else t) for t in p["tasks"]]
        req.pairs = pairs
        db.commit()


def _two_by_three(client, env):
    rid = _create(client, env).json()["id"]
    _plan(client, env, rid, [
        {"vendor": "anthropic", "model": "sonnet", "state": "pending", "tasks": ["a", "b", "c"]},
        {"vendor": "openai", "model": "gpt", "state": "pending", "tasks": ["d", "e", "f"]}])
    return rid


def test_two_pairs_of_three_tasks_are_six_claims(client, env):
    _create(client, env)
    rid = _create(client, env).json()["id"]
    _plan(client, env, rid, [
        {"vendor": "anthropic", "model": "sonnet", "state": "pending", "tasks": ["a", "b", "c"]},
        {"vendor": "openai", "model": "gpt", "state": "pending", "tasks": ["d", "e", "f"]}])
    seen = []
    for _ in range(6):
        got = _claim_task(client, env).json()
        assert got["claimed"] is True
        seen.append((got["pair"]["model"], got["task"]["task_id"]))
        r = _outcome(client, env, rid, got["pair"]["vendor"], got["pair"]["model"],
                     got["task"]["task_id"])
        assert r.status_code == 200, r.text
    assert [t for _m, t in seen] == ["a", "b", "c", "d", "e", "f"]
    assert _claim_task(client, env).json()["claimed"] is False
    req = client.get(_url(env), headers=env["auth"]).json()["request"]
    assert req["status"] == "done"
    assert all(t["drain"] and t["binary_version"] == "1.2.3" for p in req["pairs"] for t in p["tasks"])


def test_a_lost_lease_keeps_the_other_outcomes_and_resumes_at_the_unfinished_task(client, env):
    rid = _two_by_three(client, env)
    for _ in range(2):
        got = _claim_task(client, env).json()
        _outcome(client, env, rid, got["pair"]["vendor"], got["pair"]["model"], got["task"]["task_id"])
    lost = _claim_task(client, env).json()
    assert lost["task"]["task_id"] == "c"
    _lapse_task(rid, "anthropic", "sonnet", "c")
    # Another drain asks the box next and gets the lapsed task from the pool.
    again = _claim_task(client, env, "drain2").json()
    assert again["task"]["task_id"] == "c"
    req = client.get(_url(env), headers=env["auth"]).json()["request"]
    states = {t["task_id"]: t["state"] for p in req["pairs"] for t in p["tasks"]}
    assert states == {"a": "done", "b": "done", "c": "running", "d": "pending", "e": "pending",
                      "f": "pending"}


def test_a_late_outcome_is_accepted_until_another_drain_claims_the_task(client, env):
    rid = _two_by_three(client, env)
    _claim_task(client, env)
    _lapse_task(rid, "anthropic", "sonnet", "a")
    r = _outcome(client, env, rid, "anthropic", "sonnet", "a", outcome="check_red")
    assert r.status_code == 200
    got = _claim_task(client, env, "drain2").json()
    assert got["task"]["task_id"] == "b"  # a is done and is not rerun
    assert _outcome(client, env, rid, "anthropic", "sonnet", "a", outcome="x").status_code == 409


def test_a_late_outcome_is_refused_once_another_drain_claimed_the_task(client, env):
    """Sabotage: accept any late post and the new run's outcome is overwritten."""
    rid = _two_by_three(client, env)
    _claim_task(client, env)
    _lapse_task(rid, "anthropic", "sonnet", "a")
    assert _claim_task(client, env, "drain2").json()["task"]["task_id"] == "a"
    assert _outcome(client, env, rid, "anthropic", "sonnet", "a", who="drain1").status_code == 409
    ok = _outcome(client, env, rid, "anthropic", "sonnet", "a", who="drain2", outcome="check_green")
    assert ok.status_code == 200
    req = client.get(_url(env), headers=env["auth"]).json()["request"]
    task = req["pairs"][0]["tasks"][0]
    assert task["outcome"] == "check_green" and task["drain"] == env["seats"]["drain2"]


def test_a_pair_that_cannot_run_skips_every_task_and_a_red_task_skips_none(client, env):
    rid = _two_by_three(client, env)
    _plan(client, env, rid, [{"vendor": "openai", "model": "gpt", "state": "skipped",
                              "skip_reason": "not signed in"}])
    got = _claim_task(client, env).json()
    _outcome(client, env, rid, "anthropic", "sonnet", got["task"]["task_id"], outcome="check_red")
    nxt = _claim_task(client, env).json()
    assert nxt["task"]["task_id"] == "b" and nxt["pair"]["model"] == "sonnet"
    req = client.get(_url(env), headers=env["auth"]).json()["request"]
    gpt = next(p for p in req["pairs"] if p["model"] == "gpt")
    assert gpt["state"] == "skipped"
    assert {(t["state"], t["detail"]) for t in gpt["tasks"]} == {("skipped", "not signed in")}
    assert [t["state"] for t in req["pairs"][0]["tasks"]] == ["done", "running", "pending"]


def test_request_is_quick_unless_full_is_chosen(client, env):
    assert _create(client, env).json()["suite"] == "quick"
    other = client.post(f"/api/bench/requests?project_id={env['proj']}&mode=full", headers=env["auth"])
    assert other.json()["suite"] == "quick"  # the open request is returned as it is
    with SessionLocal() as db:
        db.query(BenchRequest).delete()
        db.commit()
    full = client.post(f"/api/bench/requests?project_id={env['proj']}&mode=full", headers=env["auth"])
    assert full.json()["suite"] == "all"


def test_unknown_request_mode_is_refused(client, env):
    r = client.post(f"/api/bench/requests?project_id={env['proj']}&mode=half", headers=env["auth"])
    assert r.status_code == 422


# GRPH-2269. A task outcome carries the record it posted into, and the pair keeps it.

def _baseline(project_id, bid):
    with SessionLocal() as db:
        db.add(BenchBaseline(id=bid, source_project_id=project_id, vendor="anthropic",
                             model="sonnet", suite_id="s", suite_version="1", outcomes=[]))
        db.commit()
    return bid


def _sonnet(client, env, rid):
    return next(p for p in client.get(_url(env), headers=env["auth"]).json()["request"]["pairs"]
                if p["model"] == "sonnet")


def test_a_task_outcome_puts_its_baseline_on_the_pair_and_the_newest_wins(client, env):
    """Sabotage: drop `baseline_id` in post_task_outcome and the pair reads no baseline."""
    rid = _two_by_three(client, env)
    first, second = _baseline(env["proj"], "bnb_first"), _baseline(env["proj"], "bnb_second")
    _claim_task(client, env)
    assert _outcome(client, env, rid, "anthropic", "sonnet", "a",
                    baseline_id=first).status_code == 200
    assert _sonnet(client, env, rid)["baseline_id"] == first
    _claim_task(client, env)
    assert _outcome(client, env, rid, "anthropic", "sonnet", "b",
                    baseline_id=second).status_code == 200
    assert _sonnet(client, env, rid)["baseline_id"] == second
    # A later task that names none leaves the pair's baseline where it was.
    _claim_task(client, env)
    assert _outcome(client, env, rid, "anthropic", "sonnet", "c").status_code == 200
    assert _sonnet(client, env, rid)["baseline_id"] == second


def test_a_task_outcome_naming_a_baseline_outside_the_project_is_refused(client, env):
    rid = _two_by_three(client, env)
    other = client.post("/api/projects", json={"name": "Elsewhere"},
                        headers=env["auth"]).json()["id"]
    foreign = _baseline(other, "bnb_foreign")
    _claim_task(client, env)
    for bad in (foreign, "bnb_nope"):
        r = _outcome(client, env, rid, "anthropic", "sonnet", "a", baseline_id=bad)
        assert r.status_code == 422, r.text
    pair = _sonnet(client, env, rid)
    assert pair["baseline_id"] is None and pair["tasks"][0]["state"] == "running"


def test_an_older_drain_posting_no_baseline_is_accepted_and_the_pair_has_none(client, env):
    rid = _two_by_three(client, env)
    _claim_task(client, env)
    assert _outcome(client, env, rid, "anthropic", "sonnet", "a").status_code == 200
    pair = _sonnet(client, env, rid)
    assert pair["baseline_id"] is None and pair["tasks"][0]["state"] == "done"
