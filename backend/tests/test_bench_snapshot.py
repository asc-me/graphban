"""The published bench snapshot carries every field a row names (GRPH-P135, GRPH-2646)."""
from datetime import datetime, timezone

from app.db import SessionLocal
from app.services import bench_snapshot


def _env(client, auth):
    proj = client.post("/api/projects", json={"name": "SnapSrc"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "s", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    return proj, {"X-API-Key": key}


def _post(client, proj, h, **over):
    body = {"vendor": "claude", "model": "opus", "binary_version": "2.1.37",
            "gbfleet_version": "2026.12.3", "suite_id": "template", "suite_version": "0.4.0",
            "outcomes": [
                {"task_id": "t1", "outcome": "check_green", "capabilities": ["B3"]},
                {"task_id": "t2", "outcome": "check_red", "capabilities": ["B3", "H4"]},
                {"task_id": "t3", "outcome": "harness_error", "capabilities": ["H4"]},
            ], **over}
    r = client.post(f"/api/bench/results?project_id={proj}", headers=h, json=body)
    assert r.status_code < 300, r.text
    return r.json()


def _snap(proj, ids):
    with SessionLocal() as db:
        return bench_snapshot.build_snapshot(db, proj, ids)


def test_a_snapshot_row_carries_every_published_field(client, auth):
    proj, h = _env(client, auth)
    posted = _post(client, proj, h)
    snap = _snap(proj, [posted["id"]])
    assert snap["schema_version"] == bench_snapshot.SCHEMA_VERSION
    (row,) = snap["rows"]
    today = datetime.now(timezone.utc).date().isoformat()
    assert row == {
        "id": posted["id"], "vendor": "anthropic", "model": "opus", "adapter": "claude",
        "harness_version": "2.1.37", "gbfleet_version": "2026.12.3",
        "suite_id": "template", "suite_version": "0.4.0", "run_date": today, "mode": "full",
        "capabilities": {"B3": {"n": 2, "green": 1, "excluded": 0},
                         "H4": {"n": 1, "green": 0, "excluded": 1}},
    }


def test_a_quick_run_is_labelled_quick(client, auth):
    proj, h = _env(client, auth)
    posted = _post(client, proj, h, quick=True)
    assert _snap(proj, [posted["id"]])["rows"][0]["mode"] == "quick"


def test_an_explicit_adapter_wins_and_unreported_provenance_is_null(client, auth):
    proj, h = _env(client, auth)
    named = _post(client, proj, h, adapter="claude-code", model="sonnet")
    bare = _post(client, proj, h, model="haiku", gbfleet_version=None, binary_version=None)
    rows = {r["model"]: r for r in _snap(proj, [named["id"], bare["id"]])["rows"]}
    assert rows["sonnet"]["adapter"] == "claude-code"
    assert rows["haiku"]["gbfleet_version"] is None and rows["haiku"]["harness_version"] is None


def test_suites_are_listed_apart_and_a_run_not_named_is_absent(client, auth):
    proj, h = _env(client, auth)
    tmpl = _post(client, proj, h)
    repo = _post(client, proj, h, suite_id="repo:asc-me/graphban", suite_version="7")
    other = _post(client, proj, h, model="sonnet")
    snap = _snap(proj, [tmpl["id"], repo["id"]])
    assert {r["id"] for r in snap["rows"]} == {tmpl["id"], repo["id"]}
    assert other["id"] not in str(snap)
    assert snap["suites"] == [{"suite_id": "repo:asc-me/graphban", "rows": [repo["id"]]},
                              {"suite_id": "template", "rows": [tmpl["id"]]}]
    assert "score" not in str(snap)


def test_a_run_on_another_project_is_not_published(client, auth):
    proj, h = _env(client, auth)
    other, h2 = _env(client, auth)
    foreign = _post(client, other, h2)
    snap = _snap(proj, [foreign["id"]])
    assert snap["rows"] == [] and snap["missing"] == [foreign["id"]]
