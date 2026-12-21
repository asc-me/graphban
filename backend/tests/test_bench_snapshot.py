"""The published bench snapshot (GRPH-P135 "What is published"): every field a row names
(GRPH-2646); a thin cell, plumbing exclusions and quick runs read honestly (GRPH-2647)."""
from datetime import datetime, timezone

from app.db import SessionLocal
from app.services import bench_snapshot


def _env(client, auth):
    proj = client.post("/api/projects", json={"name": "SnapSrc"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "s", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    # A person has approved anthropic's terms (GRPH-2651): its rows are publishable.
    r = client.post(f"/api/bench/vendor-terms?project_id={proj}", headers=auth,
                    json={"vendor": "claude", "terms_url": "https://www.anthropic.com/legal"})
    assert r.status_code == 200, r.text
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
    assert snap["snapshot_date"] == today
    assert row == {
        "id": posted["id"], "vendor": "anthropic", "model": "opus", "adapter": "claude",
        "harness_version": "2.1.37", "gbfleet_version": "2026.12.3",
        "suite_id": "template", "suite_version": "0.4.0", "run_date": today, "mode": "full",
        "capabilities": {
            "B3": {"n": 2, "green": 1, "excluded": 0, "rate": None, "shown": "not enough data"},
            "H4": {"n": 1, "green": 0, "excluded": 1, "rate": None, "shown": "not enough data"}},
        "label": None,
        "manifest_version": None,
        "tasks": [{"task_id": t, "suite_id": "template", "suite_version": "0.4.0",
                   "base_sha": None, "title": None, "brief": None} for t in ("t1", "t2", "t3")],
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
    assert snap["suites"] == [
        {"suite_id": "repo:asc-me/graphban", "mode": "full", "rows": [repo["id"]]},
        {"suite_id": "template", "mode": "full", "rows": [tmpl["id"]]}]
    assert "score" not in str(snap)


def test_a_run_on_another_project_is_not_published(client, auth):
    proj, h = _env(client, auth)
    other, h2 = _env(client, auth)
    foreign = _post(client, other, h2)
    snap = _snap(proj, [foreign["id"]])
    assert snap["rows"] == [] and snap["missing"] == [foreign["id"]]


def _scored(k: int, green: int) -> list[dict]:
    return [{"task_id": f"s{i}", "outcome": "check_green" if i < green else "check_red",
             "capabilities": ["B3"]} for i in range(k)]


def test_a_cell_below_the_floor_is_not_enough_data_and_at_the_floor_is_a_rate(client, auth):
    proj, h = _env(client, auth)
    floor = bench_snapshot.FLOOR
    thin = _post(client, proj, h, model="thin", outcomes=_scored(floor - 1, floor - 1))
    enough = _post(client, proj, h, model="enough", outcomes=_scored(floor, floor - 1))
    snap = _snap(proj, [thin["id"], enough["id"]])
    assert snap["floor"] == floor
    rows = {r["model"]: r["capabilities"]["B3"] for r in snap["rows"]}
    # n = floor - 1, every task green: still not a percentage.
    assert rows["thin"] == {"n": floor - 1, "green": floor - 1, "excluded": 0,
                            "rate": None, "shown": "not enough data"}
    assert rows["enough"]["n"] == floor
    assert rows["enough"]["rate"] == round((floor - 1) / floor, 3)
    assert rows["enough"]["shown"] == f"{round(100 * (floor - 1) / floor)}%"


def test_plumbing_outcomes_are_excluded_from_n_and_counted_as_excluded(client, auth):
    proj, h = _env(client, auth)
    scored = _scored(6, 4)
    plumbing = [{"task_id": f"p-{o}", "outcome": o, "capabilities": ["B3"]}
                for o in ("harness_error", "never_registered", "vendor_refused")]
    clean = _post(client, proj, h, model="clean", outcomes=scored)
    noisy = _post(client, proj, h, model="noisy", outcomes=scored + plumbing)
    rows = {r["model"]: r["capabilities"]["B3"] for r in _snap(proj, [clean["id"],
                                                                      noisy["id"]])["rows"]}
    assert rows["noisy"]["n"] == rows["clean"]["n"] == 6
    assert rows["noisy"]["green"] == rows["clean"]["green"] == 4
    assert rows["noisy"]["excluded"] == 3 and rows["clean"]["excluded"] == 0
    # Never a failure of the model: the rate is the same with or without the plumbing.
    assert rows["noisy"]["rate"] == rows["clean"]["rate"] == round(4 / 6, 3)


def test_a_quick_run_is_never_grouped_beside_a_full_run(client, auth):
    proj, h = _env(client, auth)
    full = _post(client, proj, h)
    quick = _post(client, proj, h, model="sonnet", quick=True)
    snap = _snap(proj, [full["id"], quick["id"]])
    assert snap["suites"] == [
        {"suite_id": "template", "mode": "full", "rows": [full["id"]]},
        {"suite_id": "template", "mode": "quick", "rows": [quick["id"]]}]


def test_a_row_on_an_older_suite_or_harness_version_is_labelled(client, auth):
    """GRPH-2648: older suite or harness version than the newest in the snapshot for that
    suite and adapter reads "older suite version"; the newest does not."""
    proj, h = _env(client, auth)
    new = _post(client, proj, h, model="new", suite_version="0.10.0", binary_version="2.1.40")
    old_suite = _post(client, proj, h, model="old-suite", suite_version="0.9.1",
                      binary_version="2.1.40")
    old_harness = _post(client, proj, h, model="old-harness", suite_version="0.10.0",
                        binary_version="2.1.9")
    # Another adapter on the same suite is compared only with its own adapter's rows.
    other_adapter = _post(client, proj, h, model="other", adapter="codex",
                          suite_version="0.4.0", binary_version="1.0.0")
    # Another suite is compared only with itself.
    repo = _post(client, proj, h, model="repo", suite_id="repo:asc-me/graphban",
                 suite_version="7", binary_version="2.1.9")
    # Unreported harness version is never older.
    bare = _post(client, proj, h, model="bare", suite_version="0.10.0", binary_version=None)
    ids = [x["id"] for x in (new, old_suite, old_harness, other_adapter, repo, bare)]
    rows = {r["model"]: r for r in _snap(proj, ids)["rows"]}
    assert rows["old-suite"]["label"] == bench_snapshot.OLDER_SUITE_VERSION == "older suite version"
    assert rows["old-harness"]["label"] == "older suite version"
    assert rows["new"]["label"] is None
    assert rows["other"]["label"] is None
    assert rows["repo"]["label"] is None
    assert rows["bare"]["label"] is None
    # Nothing expires: the older rows are still published, each with its run date.
    assert all(r["run_date"] for r in rows.values()) and len(rows) == 6


def test_the_snapshot_date_is_the_build_date(client, auth):
    proj, h = _env(client, auth)
    posted = _post(client, proj, h)
    with SessionLocal() as db:
        snap = bench_snapshot.build_snapshot(
            db, proj, [posted["id"]], now=datetime(2027, 1, 5, 12, tzinfo=timezone.utc))
    assert snap["snapshot_date"] == "2027-01-05"
