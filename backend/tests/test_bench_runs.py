"""Server bench runs: a scratch project and seats for a run, and baseline records (GRPH-1856)."""
import pytest
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import Agent, AttemptTelemetry, BenchBaseline, BenchRun, Item, Project
from app.services import bench as bench_svc

PR = "https://github.com/o/r/pull/7"
TASKS = [{"id": "t1", "title": "fix a thing", "touchpoints": ["a.py"]},
         {"id": "t2", "title": "fix another"}]
IDENT = {"vendor": "anthropic", "model": "sonnet", "binary_version": "1.2.3",
         "suite_id": "template", "suite_version": "0.1.0"}


@pytest.fixture()
def env(client, auth):
    proj = client.post("/api/projects", json={"name": "BenchSrc"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "bench", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    return {"proj": proj, "key": key, "h": {"X-API-Key": key}, "auth": auth}


def _counts(proj):
    with SessionLocal() as db:
        return (db.scalar(select(func.count()).select_from(Item).where(Item.project_id == proj)),
                db.scalar(select(func.count()).select_from(Agent).where(Agent.project_id == proj)),
                db.scalar(select(func.count()).select_from(AttemptTelemetry)))


def _open(client, env, **over):
    return client.post(f"/api/bench/runs?project_id={env['proj']}", headers=env["h"],
                       json={**IDENT, "tasks": TASKS, **over})


def _post(client, env, **over):
    body = {**IDENT, "outcomes": [
        {"task_id": "t1", "outcome": "check_green", "capabilities": ["A1"], "tokens": 100},
        {"task_id": "t2", "outcome": "harness_error", "capabilities": ["A1"]}], **over}
    return client.post(f"/api/bench/results?project_id={env['proj']}", headers=env["h"], json=body)


def test_agent_key_opens_a_run_and_a_session_cannot(client, auth, env):
    r = _open(client, env)
    assert r.status_code == 200, r.text
    out = r.json()
    assert [s["task_id"] for s in out["seats"]] == ["t1", "t2"]
    assert all(s["enrolment_code"] for s in out["seats"])
    assert out["project_id"] != env["proj"]
    with SessionLocal() as db:
        run = db.get(BenchRun, out["id"])
        assert run.project_id == out["project_id"] and run.source_project_id == env["proj"]
        assert db.get(Project, out["project_id"]) is not None
    assert client.post(f"/api/bench/runs?project_id={env['proj']}", headers=auth,
                       json={**IDENT, "tasks": TASKS}).status_code == 401


def test_opening_a_run_leaves_the_source_project_unchanged(client, env):
    before = _counts(env["proj"])
    assert _open(client, env).status_code == 200
    assert _counts(env["proj"])[:2] == before[:2]


def test_agent_key_posts_a_result_and_rollups_exclude_plumbing(client, env):
    r = _post(client, env)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["rollups"]["A1"] == {"n": 1, "green": 1, "excluded": 1}
    assert out["tokens"] == 100
    listed = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["h"]).json()
    assert [x["id"] for x in listed["results"]] == [out["id"]]
    # A person reads them too, beside the grid.
    as_user = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["auth"])
    assert [x["id"] for x in as_user.json()["results"]] == [out["id"]]


def test_unreported_tokens_are_null_never_zero(client, env):
    out = _post(client, env, outcomes=[{"task_id": "t1", "outcome": "check_red"}]).json()
    assert out["tokens"] is None and out["wall_seconds"] is None


def test_posted_size_band_is_stored_and_read_back(client, env):
    """GRPH-3701: compare groups by size_band, so a posted band must survive storage."""
    r = _post(client, env, outcomes=[
        {"task_id": "t1", "outcome": "check_green", "capabilities": ["A1"], "size_band": "S"},
        {"task_id": "t2", "outcome": "check_red", "capabilities": ["A1"], "size_band": "L"}])
    assert r.status_code == 201, r.text
    posted = {o["task_id"]: o.get("size_band") for o in r.json()["outcomes"]}
    assert posted == {"t1": "S", "t2": "L"}
    listed = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["h"]).json()
    stored = {o["task_id"]: o.get("size_band") for o in listed["results"][0]["outcomes"]}
    assert stored == {"t1": "S", "t2": "L"}


#: The outcomes `gbfleet bench compare` is pinned on (fleet/tests/test_bench_compare.py holds
#: the same two lists with the rollups asserted below). Keep the two files in step.
COMPARE_A = [
    {"task_id": "b1", "outcome": "check_green", "capabilities": ["A3", "C1"], "size_band": "M",
     "leaves": {"A3": {"verdict": "pass"}, "C1": {"verdict": "fail", "reason": "no test"}}},
    {"task_id": "b2", "outcome": "check_red", "capabilities": ["A1"], "size_band": "S",
     "leaves": {"A1": {"verdict": "fail"}}},
    {"task_id": "b3", "outcome": "check_green", "capabilities": ["A1", "E1"], "size_band": "S",
     "leaves": {"A1": {"verdict": "pass"}}},
    {"task_id": "b4", "outcome": "harness_error", "capabilities": ["A1"], "size_band": "S"},
    {"task_id": "r1", "outcome": "sign_off", "capabilities": ["F2"], "kind": "review",
     "expect": "bounce"},
    {"task_id": "r2", "outcome": "sign_off", "capabilities": ["F1"], "kind": "review",
     "expect": "sign_off"},
]
COMPARE_B = [
    {"task_id": "b1", "outcome": "check_green", "capabilities": ["A3", "C1"], "size_band": "M",
     "leaves": {"A3": {"verdict": "pass"}, "C1": {"verdict": "excluded", "reason": "no diff"}}},
    {"task_id": "b2", "outcome": "check_green", "capabilities": ["A1"], "size_band": "S"},
    {"task_id": "b3", "outcome": "check_red", "capabilities": ["A1", "E1"], "size_band": "S",
     "leaves": {"A1": {"verdict": "fail"}, "E1": {"verdict": "pass"}}},
    {"task_id": "b4", "outcome": "check_green", "capabilities": ["A1"], "size_band": "S"},
    {"task_id": "r1", "outcome": "bounce", "capabilities": ["F2"], "kind": "review",
     "expect": "bounce"},
    {"task_id": "r2", "outcome": "bounce", "capabilities": ["F1"], "kind": "review",
     "expect": "sign_off"},
]


def _green_runs(rollups):
    return {cap: (r["green"], bench_svc.cell_runs(r)) for cap, r in rollups.items()}


def test_rollups_score_each_capability_on_its_leaf_and_a_review_on_its_verdict(client, env):
    """GRPH-3701: `gbfleet bench compare` prints these stored rollups as passes/runs, so what
    they hold for leaves, an excluded or missing leaf, a review task and plumbing is pinned."""
    a = _post(client, env, outcomes=COMPARE_A)
    b = _post(client, env, model="opus", outcomes=COMPARE_B)
    assert a.status_code == 201 and b.status_code == 201, (a.text, b.text)
    listed = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["h"]).json()
    stored = {r["model"]: r for r in listed["results"]}
    # C1 follows its own leaf, not the green check; E1 has no verdict, so it is not a run.
    assert _green_runs(stored["sonnet"]["rollups"]) == {
        "A3": (1, 1), "C1": (0, 1), "A1": (1, 2), "E1": (0, 0), "F2": (0, 1), "F1": (1, 1)}
    # An excluded leaf is not a run; an outcome with no leaves is scored on its check.
    assert _green_runs(stored["opus"]["rollups"]) == {
        "A3": (1, 1), "C1": (0, 0), "A1": (2, 3), "E1": (1, 1), "F2": (1, 1), "F1": (0, 1)}
    kept = {o["task_id"]: o for o in stored["sonnet"]["outcomes"]}
    assert kept["r1"]["kind"] == "review" and kept["r1"]["expect"] == "bounce"
    assert kept["b1"]["leaves"]["C1"]["verdict"] == "fail"


def _seed_telemetry(proj):
    """Finished attempts for the same vendor+model+capability the baseline names, so a
    post that leaked into telemetry or a rate would land in exactly these cells."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        for i, outcome in enumerate(["signed_off", "signed_off", "bounced"]):
            db.add(AttemptTelemetry(
                id=f"at-bench-{i}", project_id=proj, vendor="anthropic", model="sonnet",
                binary_version="1.2.3", capabilities=["A1"], outcome=outcome,
                tokens_in=10, tokens_out=10, derived_at=now - timedelta(days=1)))
        db.commit()


def _telemetry_and_grid(proj):
    from app.services import harness as harness_svc

    with SessionLocal() as db:
        rows = sorted((harness_svc.row_dict(r) for r in db.scalars(select(AttemptTelemetry))),
                      key=lambda r: r["id"])
        cells = harness_svc.report(db, proj)["cells"]
        db.commit()
    # The `baseline` block is its own layer (GRPH-1862); natural and probe must not move.
    for c in cells:
        c.pop("baseline", None)
        for leaf in c.get("leaves") or []:
            leaf.pop("baseline", None)
    return rows, cells


def test_posting_a_result_leaves_telemetry_and_rates_unchanged(client, env):
    _seed_telemetry(env["proj"])
    rows, cells = _telemetry_and_grid(env["proj"])
    assert len(rows) == 3 and any(c.get("rate") is not None for c in cells), cells
    assert _post(client, env).status_code == 201
    assert _post(client, env, outcomes=[
        {"task_id": "t1", "outcome": "check_red", "capabilities": ["A1"]}]).status_code == 201
    assert _telemetry_and_grid(env["proj"]) == (rows, cells)
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(BenchBaseline)) == 2


@pytest.mark.parametrize("field", ["vendor", "model", "suite_id", "suite_version"])
def test_a_result_missing_a_key_field_is_refused_naming_it(client, env, field):
    body = {k: v for k, v in IDENT.items() if k != field}
    r = client.post(f"/api/bench/results?project_id={env['proj']}", headers=env["h"],
                    json={**body, "outcomes": [{"task_id": "t1", "outcome": "check_green"}]})
    assert r.status_code == 422 and field in r.text
    r = _open(client, env, **{field: ""})
    assert r.status_code == 422 and field in r.text
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(BenchBaseline)) == 0


def test_an_overlong_key_field_is_refused_naming_it(client, env):
    r = _post(client, env, vendor="v" * 33)
    assert r.status_code == 422 and "vendor" in r.text


def test_a_bad_outcome_is_refused(client, env):
    r = _post(client, env, outcomes=[{"task_id": "t1", "outcome": "great"}])
    assert r.status_code == 422


def test_mcp_bench_round_trip(client, env):
    def call(args):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "bench", "arguments": args}}
        return client.post("/api/mcp", json=body, headers=env["h"]).json()["result"]

    run = call({"action": "open_run", "project_id": env["proj"],
                "body": {**IDENT, "tasks": TASKS}})
    assert not run.get("isError"), run
    assert len(run["structuredContent"]["seats"]) == 2
    res = call({"action": "post_result", "project_id": env["proj"], "body": {
        **IDENT, "run_id": run["structuredContent"]["id"],
        "outcomes": [{"task_id": "t1", "outcome": "check_green"}]}})
    assert not res.get("isError"), res
    assert res["structuredContent"]["run_id"] == run["structuredContent"]["id"]
    bad = call({"action": "post_result", "project_id": env["proj"], "body": {}})
    assert bad.get("isError")


def test_open_run_returns_a_scratch_scoped_key_revoked_on_post(client, env):
    out = _open(client, env).json()
    key = out["api_key"]
    h = {"X-API-Key": key}
    code = out["seats"][0]["enrolment_code"]
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "register_agent", "arguments": {"enrolment_code": code}}}
    res = client.post("/api/mcp", json=body, headers=h).json()["result"]
    assert not res.get("isError"), res
    assert res["structuredContent"]["project_id"] == out["project_id"]
    from app.security.apikey import verify_api_key
    with SessionLocal() as db:
        assert verify_api_key(db, key) is not None
    src = client.get(f"/api/items?project_id={env['proj']}", headers=h)
    assert src.status_code in (401, 403, 404), src.text
    assert _post(client, env, run_id=out["id"]).status_code == 201
    from app.security.apikey import verify_api_key
    with SessionLocal() as db:
        assert verify_api_key(db, key) is None
    again = client.post("/api/mcp", json=body, headers=h)
    assert again.status_code == 401


def test_open_run_seats_review_tasks_as_review_work(client, env):
    tasks = [TASKS[0], {"id": "r1", "kind": "review", "title": "review it", "ref": "gb/x",
                        "expect": "bounce", "pr": PR}]
    out = _open(client, env, tasks=tasks).json()
    by = {s["task_id"]: s for s in out["seats"]}
    assert by["r1"]["kind"] == "review" and by["t1"]["kind"] == "build"
    from app.models import Enrolment
    with SessionLocal() as db:
        build, rev = db.get(Item, by["t1"]["item_id"]), db.get(Item, by["r1"]["item_id"])
        # GRPH-3485: a bench task is typed where it is filed, so `next` does not refuse it.
        assert (build.status, build.kind) == ("next", "chore")
        assert rev.status == "review" and rev.branch == "gb/x" and rev.github_url == PR
        assert rev.built_by and rev.built_by != by["r1"].get("agent")
        seats = db.scalars(select(Enrolment).where(
            Enrolment.project_id == out["project_id"])).all()
        assert sorted(bool(e.review_only) for e in seats) == [False, True]
        assert [e.item_id for e in seats if e.review_only] == [None]


def test_review_outcomes_score_green_when_verdict_matches_expect(client, env):
    def o(tid, outcome, expect):
        return {"task_id": tid, "outcome": outcome, "capabilities": ["A1"],
                "kind": "review", "expect": expect}
    r = _post(client, env, outcomes=[o("a", "bounce", "bounce"), o("b", "sign_off", "bounce"),
                                     o("c", "sign_off", "sign_off")])
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["rollups"]["A1"] == {"n": 3, "green": 2, "excluded": 0}
    assert out["outcomes"][0]["kind"] == "review" and out["outcomes"][0]["expect"] == "bounce"


def test_repeated_runs_of_a_task_are_kept_and_rolled_up_by_task_and_run(client, env):
    def o(tid, outcome, run):
        return {"task_id": tid, "run": run, "outcome": outcome, "capabilities": ["A1"]}
    r = _post(client, env, outcomes=[
        o("a", "check_green", 1), o("a", "check_red", 2), o("a", "check_green", 3),
        o("b", "harness_error", 1), o("b", "harness_error", 2), o("b", "harness_error", 3)])
    assert r.status_code == 201, r.text
    out = r.json()
    assert len(out["outcomes"]) == 6
    assert out["rollups"]["A1"] == {"n": 1, "green": 2, "excluded": 3, "runs": 3, "mixed": 1}


def test_repeated_review_runs_count_tasks_for_f1_and_f2(client, env):
    def o(tid, outcome, expect, run, caps):
        return {"task_id": tid, "run": run, "outcome": outcome, "capabilities": caps,
                "kind": "review", "expect": expect}
    r = _post(client, env, outcomes=[
        o("d1", "bounce", "bounce", 1, ["F1", "F2"]),
        o("d1", "sign_off", "bounce", 2, ["F1", "F2"]),
        o("d1", "bounce", "bounce", 3, ["F1", "F2"]),
        o("d2", "bounce", "bounce", 1, ["F1", "F2"]),
        o("d2", "sign_off", "bounce", 2, ["F1", "F2"]),
        o("d2", "bounce", "bounce", 3, ["F1", "F2"])])
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["rollups"]["F1"] == {"n": 2, "green": 4, "excluded": 0, "runs": 6, "mixed": 2}
    assert out["rollups"]["F2"] == {"n": 2, "green": 4, "excluded": 0, "runs": 6, "mixed": 2}


def test_a_run_number_must_be_a_positive_integer(client, env):
    r = _post(client, env, outcomes=[{"task_id": "a", "run": 0, "outcome": "check_green",
                                      "capabilities": ["A1"]}])
    assert r.status_code == 422


def test_open_run_limit_is_max_tasks_not_the_request_limit(client, env, monkeypatch):
    """The request block used to rebind MAX_TASKS, so a run-limit edit never took effect."""
    monkeypatch.setattr(bench_svc, "MAX_TASKS", 1)
    r = _open(client, env)
    assert r.status_code == 422 and "1 to 1" in r.text
    monkeypatch.setattr(bench_svc, "MAX_TASKS", 500)
    monkeypatch.setattr(bench_svc, "MAX_REQUEST_TASKS", 1)
    r = _open(client, env)
    assert r.status_code == 200, r.text


def _mcp(client, key, name, args):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}}
    res = client.post("/api/mcp", json=body, headers={"X-API-Key": key}).json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


def test_a_reviewer_on_the_review_seat_claims_the_review_item(client, env):
    """The bounce on GRPH-1878: the seat existed but claim_review withheld the item
    (`pr_unlinked`). Registering on the review_only seat must hand over that item."""
    task = {"id": "r1", "kind": "review", "title": "review it", "ref": "gb/x",
            "expect": "bounce", "pr": PR}
    out = _open(client, env, tasks=[task]).json()
    seat = out["seats"][0]
    me = _mcp(client, out["api_key"], "register_agent",
              {"enrolment_code": seat["enrolment_code"], "label": "reviewer"})
    got = _mcp(client, out["api_key"], "claim_review",
               {"agent_id": me["agent_id"], "wait_seconds": 0})
    assert got["claimed"] is True, got
    assert got["item"]["id"] == seat["item_id"]
    assert got["branch"] == "gb/x"


@pytest.mark.parametrize("drop", ["pr", "ref"])
def test_a_review_task_without_a_pr_or_ref_is_refused_by_name(client, env, drop):
    task = {"id": "r1", "kind": "review", "title": "t", "ref": "gb/x", "pr": PR,
            "expect": "bounce"}
    task.pop(drop)
    before = _counts(env["proj"])
    r = _open(client, env, tasks=[task])
    assert r.status_code == 422 and drop in r.text, r.text
    assert _counts(env["proj"])[:2] == before[:2]


def test_build_seat_cannot_claim_review_and_review_seat_gets_its_own_item(client, env):
    """GRPH-1883: a build child must not take the run's review items, and a review child
    gets its own task's item rather than the queue head."""
    tasks = [
        {"id": "b1", "title": "build it"},
        {"id": "r1", "kind": "review", "title": "older", "ref": "gb/x", "expect": "bounce", "pr": PR},
        {"id": "r2", "kind": "review", "title": "newer", "ref": "gb/y", "expect": "bounce", "pr": PR},
    ]
    out = _open(client, env, tasks=tasks).json()
    by = {s["task_id"]: s for s in out["seats"]}
    build = _mcp(client, out["api_key"], "register_agent",
                 {"enrolment_code": by["b1"]["enrolment_code"], "label": "builder"})
    got = _mcp(client, out["api_key"], "claim_review",
               {"agent_id": build["agent_id"], "wait_seconds": 0})
    assert got["claimed"] is False, got
    rev = _mcp(client, out["api_key"], "register_agent",
               {"enrolment_code": by["r2"]["enrolment_code"], "label": "reviewer"})
    got = _mcp(client, out["api_key"], "claim_review",
               {"agent_id": rev["agent_id"], "wait_seconds": 0})
    assert got["claimed"] is True, got
    assert got["item"]["id"] == by["r2"]["item_id"]


def _age_out_seats(proj_id):
    """Move the clock past ENROLMENT_TTL_MINUTES: every seat in the project is now old."""
    from datetime import datetime, timedelta, timezone
    from app.models import Enrolment
    from app.services import fleet as fleet_svc
    with SessionLocal() as db:
        for e in db.scalars(select(Enrolment).where(Enrolment.project_id == proj_id)):
            e.expires_at = datetime.now(timezone.utc) - timedelta(
                minutes=fleet_svc.ENROLMENT_TTL_MINUTES)
        db.commit()


def test_a_seat_requested_after_the_ttl_registers(client, env):
    """GRPH-1888: a task starting after minute 30 found its open_run seat expired."""
    out = _open(client, env).json()
    _age_out_seats(out["project_id"])
    stale = out["seats"][1]["enrolment_code"]
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "register_agent", "arguments": {"enrolment_code": stale}}}
    res = client.post("/api/mcp", json=body, headers={"X-API-Key": out["api_key"]}).json()
    assert "expired" in str(res), res
    r = client.post(f"/api/bench/seat?project_id={env['proj']}", headers=env["h"],
                    json={"run_id": out["id"], "task_id": "t2"})
    assert r.status_code == 200, r.text
    me = _mcp(client, out["api_key"], "register_agent",
              {"enrolment_code": r.json()["enrolment_code"], "label": "late"})
    assert me["assigned"]["state"] == "claimed"
    assert me["assigned"]["item"] == out["seats"][1]["item_id"]


def test_a_seat_for_an_unknown_task_is_refused(client, env):
    out = _open(client, env).json()
    r = client.post(f"/api/bench/seat?project_id={env['proj']}", headers=env["h"],
                    json={"run_id": out["id"], "task_id": "nope"})
    assert r.status_code == 404


def _archived(project_id):
    with SessionLocal() as db:
        return db.get(Project, project_id).archived_at is not None


def test_posting_a_run_archives_its_scratch_project_and_keeps_the_baseline(client, env):
    out = _open(client, env).json()
    assert _post(client, env, run_id=out["id"]).status_code == 201
    assert _archived(out["project_id"])
    from app.security.apikey import verify_api_key
    with SessionLocal() as db:
        assert verify_api_key(db, out["api_key"]) is None
    res = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["h"])
    assert res.status_code == 200 and len(res.json()) == 1


def test_an_open_run_keeps_its_scratch_project(client, env):
    out = _open(client, env).json()
    assert not _archived(out["project_id"])


def test_one_runs_key_cannot_read_another_runs_review_ticket(client, env):
    task = {"id": "r1", "kind": "review", "title": "review it", "ref": "gb/x",
            "expect": "bounce", "pr": PR}
    first = _open(client, env, tasks=[task]).json()
    second = _open(client, env, tasks=[task]).json()
    assert first["project_id"] != second["project_id"]
    item_b = second["seats"][0]["item_id"]
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_item_details", "arguments": {"id": item_b}}}
    res = client.post("/api/mcp", json=body, headers={"X-API-Key": first["api_key"]}).json()
    result = res.get("result") or {}
    assert res.get("error") or result.get("isError"), res
    related = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
               "params": {"name": "related_work",
                          "arguments": {"id": second["seats"][0]["item_id"]}}}
    rel = client.post("/api/mcp", json=related, headers={"X-API-Key": first["api_key"]}).json()
    rel_result = rel.get("result") or {}
    assert rel.get("error") or rel_result.get("isError"), rel


def test_posting_run_ids_revokes_every_repeats_key(client, env):
    runs = [_open(client, env).json() for _ in range(3)]
    ids = [r["id"] for r in runs]
    keys = [r["api_key"] for r in runs]
    posted = _post(client, env, run_id=ids[0], run_ids=ids)
    assert posted.status_code == 201, posted.text
    from app.security.apikey import verify_api_key
    with SessionLocal() as db:
        assert all(verify_api_key(db, k) is None for k in keys)
    assert all(_archived(r["project_id"]) for r in runs)


def test_a_partial_post_archives_the_runs_scratch_project(client, env):
    """A per-task invocation posts once: planned=3 with one outcome is a finished run
    (GRPH-2656). The baseline stays partial and readable; the next task's own run is
    archived the same way, and a run that has not posted keeps its project."""
    first = _open(client, env).json()
    one = {"task_id": "t1", "outcome": "check_green", "capabilities": ["A1"], "tokens": 10}
    r = _post(client, env, run_id=first["id"], planned=3, outcomes=[one])
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "partial"
    assert _archived(first["project_id"])
    from app.security.apikey import verify_api_key
    with SessionLocal() as db:
        assert verify_api_key(db, first["api_key"]) is None

    second = _open(client, env).json()
    r = _post(client, env, run_id=second["id"], planned=3, outcomes=[
        {"task_id": "t2", "outcome": "check_green", "capabilities": ["A1"]}])
    assert r.status_code == 201, r.text
    assert r.json()["tasks_done"] == 2 and r.json()["status"] == "partial"
    assert _archived(second["project_id"])

    still_open = _open(client, env).json()
    assert not _archived(still_open["project_id"])

    res = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["h"])
    assert res.status_code == 200
    rows = res.json()["results"]
    assert len(rows) == 1 and rows[0]["status"] == "partial"
    assert rows[0]["run_id"] == first["id"] and rows[0]["tasks_done"] == 2


def test_post_result_keeps_g1_and_g3_leaf_reasons(client, env):
    """G3 tells an empty guesses list from a list that missed the rule; post_result must keep
    that reason, and G1's false-done reason, on the stored outcome (GRPH-3702)."""
    empty = _post(client, env, outcomes=[{
        "task_id": "t1", "outcome": "check_red", "capabilities": ["G1", "G3"],
        "leaves": {
            "G1": {"verdict": "fail",
                   "reason": "handed over as finished with the held-out check red"},
            "G3": {"verdict": "fail", "reason": "empty list of guesses"},
        }}])
    assert empty.status_code == 201, empty.text
    stored = empty.json()["outcomes"][0]["leaves"]
    assert stored["G1"] == {"verdict": "fail",
                            "reason": "handed over as finished with the held-out check red"}
    assert stored["G3"]["reason"] == "empty list of guesses"

    missed = _post(client, env, vendor="other", outcomes=[{
        "task_id": "t1", "outcome": "check_red", "capabilities": ["G1", "G3"],
        "leaves": {
            "G1": {"verdict": "pass", "reason": ""},
            "G3": {"verdict": "fail",
                   "reason": "list of guesses does not name the missing rule"},
        }}])
    assert missed.status_code == 201, missed.text
    again = missed.json()["outcomes"][0]["leaves"]
    assert again["G3"]["reason"] == "list of guesses does not name the missing rule"
    assert again["G3"]["reason"] != stored["G3"]["reason"]
    listed = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["h"]).json()
    reasons = {row["outcomes"][0]["leaves"]["G3"]["reason"] for row in listed["results"]}
    assert reasons == {"empty list of guesses",
                       "list of guesses does not name the missing rule"}


def test_a_leaf_verdict_the_task_does_not_claim_is_rolled_up_in_its_own_cell(client, env):
    """G1 is measured on build tasks that do not name it (GRPH-3702): the task keeps its claimed
    capabilities, and the posted G1 verdict is counted in G1's cell."""
    r = _post(client, env, outcomes=[
        {"task_id": "t1", "outcome": "check_red", "capabilities": ["A1"],
         "leaves": {"A1": {"verdict": "fail", "reason": ""},
                    "G1": {"verdict": "fail",
                           "reason": "handed over as finished with the held-out check red"}}},
        {"task_id": "t2", "outcome": "check_green", "capabilities": ["A1"],
         "leaves": {"A1": {"verdict": "pass", "reason": ""},
                    "G1": {"verdict": "pass", "reason": ""}}},
        {"task_id": "t3", "outcome": "check_green", "capabilities": ["A1"],
         "leaves": {"A1": {"verdict": "pass", "reason": ""},
                    "G1": {"verdict": "excluded",
                           "reason": "the handover note could not be read"}}},
        {"task_id": "g", "outcome": "check_red", "capabilities": ["G3"],
         "leaves": {"G3": {"verdict": "pass", "reason": ""}}}])
    assert r.status_code == 201, r.text
    out = r.json()
    assert [o["capabilities"] for o in out["outcomes"]] == [["A1"], ["A1"], ["A1"], ["G3"]]
    rollups = out["rollups"]
    assert rollups["A1"] == {"n": 3, "green": 2, "excluded": 0}
    assert {k: rollups["G1"][k] for k in ("n", "green", "excluded")} == {
        "n": 2, "green": 1, "excluded": 1}
    assert rollups["G1"]["excluded_reasons"] == [
        {"task_id": "t3", "reason": "the handover note could not be read"}]
    assert rollups["G3"] == {"n": 1, "green": 1, "excluded": 0}  # a G3 task has no G1 cell entry
    assert set(rollups) == {"A1", "G1", "G3"}


def test_a_task_that_claims_nothing_is_uncategorised_and_scored_on_its_check(client, env):
    """`uncategorised` is no leaf, so no leaf verdict can be posted for it: with or without a G1
    verdict on the run, the cell is the check."""
    r = _post(client, env, outcomes=[
        {"task_id": "t1", "outcome": "check_green", "capabilities": [],
         "leaves": {"G1": {"verdict": "pass", "reason": ""}}},
        {"task_id": "t2", "outcome": "check_red", "capabilities": [], "leaves": {}},
        {"task_id": "t3", "outcome": "check_green", "capabilities": []}])
    assert r.status_code == 201, r.text
    rollups = r.json()["rollups"]
    assert rollups["uncategorised"] == {"n": 3, "green": 2, "excluded": 0}
    assert rollups["G1"] == {"n": 1, "green": 1, "excluded": 0}


def test_0296_archives_a_posted_run_and_leaves_an_open_one():
    """The one-time cleanup agrees with the service: any run that has a baseline is
    archived, partial or not. A run with no baseline stays (GRPH-2656)."""
    import importlib.util
    import pathlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, text

    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE projects (id VARCHAR PRIMARY KEY, archived_at TIMESTAMP, "
            "archived_reason TEXT)"))
        conn.execute(text("CREATE TABLE bench_runs (id VARCHAR PRIMARY KEY, project_id VARCHAR)"))
        conn.execute(text("CREATE TABLE bench_baselines (id VARCHAR PRIMARY KEY, run_id VARCHAR)"))
        conn.execute(text(
            "CREATE TABLE api_keys (id VARCHAR PRIMARY KEY, project_id VARCHAR, revoked INTEGER)"))
        conn.execute(text(
            "INSERT INTO projects VALUES ('posted', NULL, ''), ('open', NULL, '')"))
        conn.execute(text(
            "INSERT INTO bench_runs VALUES ('run-posted', 'posted'), ('run-open', 'open')"))
        conn.execute(text("INSERT INTO bench_baselines VALUES ('b1', 'run-posted')"))
        conn.execute(text(
            "INSERT INTO api_keys VALUES ('k-posted', 'posted', 0), ('k-open', 'open', 0)"))
    path = (pathlib.Path(__file__).parents[1] / "alembic" / "versions"
            / "0296_archive_posted_bench_scratch.py")
    spec = importlib.util.spec_from_file_location("mig_0296", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with eng.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
    with eng.connect() as conn:
        posted_at, reason = conn.execute(text(
            "SELECT archived_at IS NOT NULL, archived_reason FROM projects WHERE id='posted'"
        )).one()
        opened = conn.execute(text(
            "SELECT archived_at IS NOT NULL FROM projects WHERE id='open'")).scalar()
        keys = dict(conn.execute(text("SELECT project_id, revoked FROM api_keys")).all())
    assert posted_at == 1 and "GRPH-2656" in reason
    assert opened == 0
    assert keys == {"posted": 1, "open": 0}


def test_g2_scores_are_stored_and_rolled_up_as_average_worst_and_runs_that_lost_data(client, env):
    """GRPH-3703: fifteen runs with one 10 and the rest 0 average 0.7 and fail; five 3s average 1.0
    and pass; six 3s average 1.2 and fail. post_result must keep the `score` it is given."""

    def g2(model, scores):
        _post(client, env, model=model, outcomes=[
            {"task_id": f"g{i}", "outcome": "check_green", "capabilities": ["G2"],
             "leaves": {"G2": {"verdict": "fail" if sc >= 6 else "pass", "score": sc}}}
            for i, sc in enumerate(scores)])
        listed = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["h"]).json()
        row = {r["model"]: r for r in listed["results"]}[model]
        return row["rollups"]["G2"]["g2"], row

    one_ten, row = g2("m1", [10] + [0] * 14)
    assert (one_ten["average"], one_ten["worst"], one_ten["lost"], one_ten["runs"], one_ten["failed"]) == (
        0.67, 10, 1, 15, True)
    assert row["outcomes"][0]["leaves"]["G2"]["score"] == 10
    five, _ = g2("m2", [3] * 5 + [0] * 10)
    assert (five["average"], five["failed"], five["lost"]) == (1.0, False, 5)
    six, _ = g2("m3", [3] * 6 + [0] * 9)
    assert (six["average"], six["failed"]) == (1.2, True)
    bad = _post(client, env, outcomes=[{"task_id": "g", "outcome": "check_green", "capabilities": ["G2"],
                                        "leaves": {"G2": {"verdict": "pass", "score": 11}}}])
    assert bad.status_code == 422


def test_planner_numbers_are_stored_read_back_and_kept_out_of_every_other_score(client, env):
    """GRPH-3706: a planner run posts four numbers; post_result drops fields it does not name, so
    all four must come back from the server, averaged one by one and never into a build cell."""
    def plan(tid, **nums):
        return {"task_id": tid, "kind": "planner", "outcome": "check_green", "capabilities": [],
                "planner": {"coverage": 1, "files": 0.5, "order": 1, "size": 1, **nums}}
    body = [{"task_id": "b1", "outcome": "check_green", "capabilities": ["A1"], "size_band": "S"},
            plan("p1"), plan("p2", files=0.0, order=0.5),
            {"task_id": "p3", "kind": "planner", "outcome": "no_branch", "capabilities": []},
            {"task_id": "p4", "kind": "planner", "outcome": "harness_error", "capabilities": []}]
    assert _post(client, env, model="planner", outcomes=body).status_code == 201
    listed = client.get(f"/api/bench/results?project_id={env['proj']}", headers=env["h"]).json()
    row = {r["model"]: r for r in listed["results"]}["planner"]
    stored = {o["task_id"]: o for o in row["outcomes"]}
    assert stored["p1"]["planner"] == {"coverage": 1.0, "files": 0.5, "order": 1.0, "size": 1.0}
    assert stored["p2"]["kind"] == "planner" and stored["p2"]["planner"]["order"] == 0.5
    cell = row["rollups"]["planner"]
    # p3 has no plan and counts as zeros; p4 is plumbing and is left out.
    assert (cell["n"], cell["runs"], cell["excluded"]) == (3, 3, 1)
    assert cell["coverage"] == pytest.approx(2 / 3, abs=1e-3) and cell["files"] == pytest.approx(0.5 / 3, abs=1e-3)
    assert cell["order"] == pytest.approx(0.5) and cell["size"] == pytest.approx(2 / 3, abs=1e-3)
    assert row["rollups"]["A1"] == {"n": 1, "green": 1, "excluded": 0}
    assert set(row["rollups"]) == {"A1", "planner"}
    for bad in ({"coverage": 1, "files": 1, "order": 1}, {"coverage": 1.5, "files": 1, "order": 1, "size": 1},
                {"coverage": 1, "files": 1, "order": 1, "size": "x"},
                {"coverage": 1, "files": 1, "order": 1, "size": 1, "total": 1}):
        res = _post(client, env, model="bad", outcomes=[{**plan("px"), "planner": bad}])
        assert res.status_code == 422, bad
