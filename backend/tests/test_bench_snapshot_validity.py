"""The snapshot drops invalid tasks and flags tasks every run fails (GRPH-P135, GRPH-2649)."""
import pytest

from app.db import SessionLocal
from app.services import bench_snapshot


def _env(client, auth):
    proj = client.post("/api/projects", json={"name": "SnapValid"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "s", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    # A person has approved anthropic's terms (GRPH-2651): its rows are publishable.
    r = client.post(f"/api/bench/vendor-terms?project_id={proj}", headers=auth,
                    json={"vendor": "claude", "terms_url": "https://www.anthropic.com/legal"})
    assert r.status_code == 200, r.text
    return proj, {"X-API-Key": key}


def _post(client, proj, h, model, outcomes, suite_id="template"):
    body = {"vendor": "claude", "model": model, "suite_id": suite_id, "suite_version": "1.0.4",
            "outcomes": outcomes}
    r = client.post(f"/api/bench/results?project_id={proj}", headers=h, json=body)
    assert r.status_code < 300, r.text
    return r.json()["id"]


def _o(task, outcome, caps=("A1",)):
    return {"task_id": task, "outcome": outcome, "capabilities": list(caps)}


def _counts(cell):
    return {k: cell[k] for k in ("n", "green", "excluded")}


def _snap(proj, ids, invalid=None):
    with SessionLocal() as db:
        return bench_snapshot.build_snapshot(db, proj, ids, invalid=invalid)


def test_an_invalid_task_is_dropped_from_rollups_and_listed_with_its_reason(client, auth):
    proj, h = _env(client, auth)
    run = _post(client, proj, h, "opus", [_o("build-slugify", "check_red"),
                                          _o("build-clamp", "check_green")])
    before = _snap(proj, [run])
    assert _counts(before["rows"][0]["capabilities"]["A1"]) == {"n": 2, "green": 1, "excluded": 0}
    assert before["invalid"] == []
    why = "brief_unstated: the held-out tests check a rule the brief does not state"
    snap = _snap(proj, [run], invalid=[
        {"suite_id": "template", "task_id": "build-slugify", "reason": why},
        {"suite_id": "repo:asc-me/graphban", "task_id": "build-clamp", "reason": "other suite"}])
    assert _counts(snap["rows"][0]["capabilities"]["A1"]) == {"n": 1, "green": 1, "excluded": 0}
    assert snap["invalid"] == [
        {"suite_id": "repo:asc-me/graphban", "task_id": "build-clamp", "reason": "other suite",
         "rows": []},
        {"suite_id": "template", "task_id": "build-slugify", "reason": why, "rows": [run]}]
    # An invalid task is not also flagged: its outcomes are already out.
    assert all(f["task_id"] != "build-slugify" for f in snap["flagged"])
    # Dropping a task leaves the rest of the row and the snapshot as published (GRPH-2648).
    assert snap["snapshot_date"] and snap["rows"][0]["label"] is None
    assert snap["rows"][0]["run_date"] == before["rows"][0]["run_date"]


def test_an_invalid_task_needs_a_reason(client, auth):
    proj, h = _env(client, auth)
    run = _post(client, proj, h, "opus", [_o("t1", "check_red")])
    with pytest.raises(ValueError, match="reason"):
        _snap(proj, [run], invalid=[{"suite_id": "template", "task_id": "t1", "reason": " "}])


def test_a_task_red_for_every_model_in_every_run_is_flagged_not_dropped(client, auth):
    proj, h = _env(client, auth)
    a = _post(client, proj, h, "opus", [_o("hard", "check_red"), _o("fair", "check_green"),
                                        _o("plumb", "harness_error")])
    b = _post(client, proj, h, "sonnet", [_o("hard", "check_red"), _o("fair", "check_red"),
                                          _o("plumb", "check_red")])
    c = _post(client, proj, h, "qwen4-max", [_o("hard", "check_red")])
    snap = _snap(proj, [a, b, c])
    assert snap["flagged"] == [
        {"suite_id": "template", "task_id": "hard", "runs": sorted([a, b, c])},
        # A plumbing failure is not a score: `plumb` was scored only by b, red.
        {"suite_id": "template", "task_id": "plumb", "runs": [b]}]
    # Flagged, not dropped: opus still counts `hard` in its rollup.
    opus = next(r for r in snap["rows"] if r["model"] == "opus")
    assert _counts(opus["capabilities"]["A1"]) == {"n": 2, "green": 1, "excluded": 1}
    assert snap["invalid"] == []
