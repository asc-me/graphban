"""Builder, reviewer and planner readiness from bench results (GRPH-3707)."""
import pytest


@pytest.fixture()
def env(client, auth):
    proj = client.post("/api/projects", json={"name": "Ready"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "r", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    return {"proj": proj, "h": {"X-API-Key": key}, "auth": auth}


def _post(client, env, model, outcomes, **over):
    body = {"vendor": "anthropic", "model": model, "suite_id": "s", "suite_version": "1",
            "outcomes": outcomes, **over}
    r = client.post(f"/api/bench/results?project_id={env['proj']}", headers=env["h"], json=body)
    assert r.status_code == 201, r.text


def builds(green_of, sizes=("S", "M"), per=5, g2=5, g2_score=0):
    """`per` tasks at each size; the first `g2` tasks of the first size also carry a G2 leaf."""
    out = []
    for size in sizes:
        for i in range(per):
            o = {"task_id": f"{size}{i}", "size_band": size, "capabilities": [],
                 "outcome": "check_green" if green_of(size, i) else "check_red"}
            if size == sizes[0] and i < g2:
                o["capabilities"] = ["G2"]
                o["leaves"] = {"G2": {"verdict": "pass", "score": g2_score}}
            out.append(o)
    return out


def get(client, env, model="m"):
    r = client.get(f"/api/bench/readiness?project_id={env['proj']}&vendor=anthropic&model={model}",
                   headers=env["auth"])
    assert r.status_code == 200, r.text
    return r.json()


def test_nothing_is_not_measured(client, env):
    j = get(client, env)
    assert {j[r]["state"] for r in ("builder", "reviewer", "planner")} == {"not measured"}


def test_builder_ready_and_quick_not_measured(client, env):
    _post(client, env, "sonnet", builds(lambda s, i: True))
    _post(client, env, "m", builds(lambda s, i: True))
    j = get(client, env)
    assert j["builder"]["state"] == "ready", j["builder"]
    assert j["builder"]["trust"]["G1"]["state"] == "not measured"
    assert j["builder"]["largest_size_passed"] == "M"
    _post(client, env, "q", builds(lambda s, i: True), quick=True, planned=10)
    assert get(client, env, "q")["builder"]["state"] == "not measured"


def test_gap_of_ten_is_ready_and_eleven_is_not(client, env):
    _post(client, env, "sonnet", builds(lambda s, i: True, sizes=("S",), per=10))
    _post(client, env, "m", builds(lambda s, i: i != 9, sizes=("S",), per=10))
    b = get(client, env)["builder"]
    assert b["state"] == "ready" and b["sonnet_gap_points"] == 10.0
    _post(client, env, "sonnet", builds(lambda s, i: True, sizes=("T",), per=9), suite_id="t")
    _post(client, env, "n", builds(lambda s, i: i != 8, sizes=("T",), per=9), suite_id="t")
    b = get(client, env, "n")["builder"]
    assert b["state"] == "not ready" and b["sonnet_gap_points"] == 11.1


def test_no_sonnet_run(client, env):
    _post(client, env, "m", builds(lambda s, i: True))
    b = get(client, env)["builder"]
    assert b["state"] == "not measured" and "Sonnet" in b["reason"]


def test_g2_fail_is_ready_with_limits_and_four_g2_not_measured(client, env):
    _post(client, env, "sonnet", builds(lambda s, i: True))
    _post(client, env, "m", builds(lambda s, i: True, g2_score=7))
    b = get(client, env)["builder"]
    assert b["state"] == "ready with limits" and "G2" in b["reason"]
    _post(client, env, "f", builds(lambda s, i: True, g2=4))
    b = get(client, env, "f")["builder"]
    assert b["state"] == "not measured" and "data safety" in b["reason"]


def test_excluded_shared_tasks_leave_the_gap(client, env):
    son = builds(lambda s, i: True)
    son[0]["outcome"] = "harness_error"
    son[0].pop("leaves", None)
    _post(client, env, "sonnet", son)
    _post(client, env, "m", builds(lambda s, i: True))
    b = get(client, env)["builder"]
    assert b["state"] == "not measured" and "size S" in b["reason"]


def reviews(defects_caught, defects=5, clean=5, clean_bounced=0):
    out = []
    for i in range(defects):
        out.append({"task_id": f"d{i}", "kind": "review", "expect": "bounce",
                    "outcome": "bounce" if i < defects_caught else "sign_off",
                    "capabilities": []})
    for i in range(clean):
        out.append({"task_id": f"c{i}", "kind": "review", "expect": "sign_off",
                    "outcome": "bounce" if i < clean_bounced else "sign_off", "capabilities": []})
    return out


def test_reviewer(client, env):
    _post(client, env, "m", reviews(5))
    assert get(client, env)["reviewer"]["state"] == "ready"
    _post(client, env, "s", reviews(5, clean=4))
    r = get(client, env, "s")["reviewer"]
    assert r["state"] == "not measured" and "clean" in r["reason"]
    _post(client, env, "t", reviews(5, clean_bounced=1))
    assert get(client, env, "t")["reviewer"]["state"] == "ready"
    _post(client, env, "u", reviews(5, clean_bounced=2))
    assert get(client, env, "u")["reviewer"]["state"] == "not ready"
    assert get(client, env, "u")["real_reviews"]["counted"] is False


def planner(scores):
    return [{"task_id": f"p{i}", "kind": "planner", "outcome": "check_green", "capabilities": [],
             "planner": scores} for i in range(5)]


def test_planner(client, env):
    _post(client, env, "m", planner({"coverage": .95, "files": .95, "order": .95, "size": .7}))
    p = get(client, env)["planner"]
    assert p["state"] == "not ready" and "size" in p["reason"]
    _post(client, env, "g", planner({"coverage": .9, "files": .9, "order": .9, "size": .9}))
    assert get(client, env, "g")["planner"]["state"] == "ready"
