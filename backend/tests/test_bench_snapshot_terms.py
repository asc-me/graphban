"""Publish snapshot, remainder (GRPH-P135, GRPH-2651): a vendor with no recorded terms
approval is withheld; each task is pinned to its suite id and version, base sha and brief."""
from app.db import SessionLocal
from app.services import bench_snapshot

TERMS = "https://www.anthropic.com/legal/commercial-terms"


def _env(client, auth):
    proj = client.post("/api/projects", json={"name": "TermsSrc"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "t", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    return proj, {"X-API-Key": key}


def _post(client, proj, h, **over):
    body = {"vendor": "claude", "model": "opus", "binary_version": "2.1.37",
            "suite_id": "template", "suite_version": "0.4.0",
            "outcomes": [{"task_id": "t1", "outcome": "check_green", "capabilities": ["B3"]}],
            **over}
    r = client.post(f"/api/bench/results?project_id={proj}", headers=h, json=body)
    assert r.status_code < 300, r.text
    return r.json()


def _terms(client, auth, proj, vendor, url=TERMS):
    return client.post(f"/api/bench/vendor-terms?project_id={proj}", headers=auth,
                       json={"vendor": vendor, "terms_url": url})


def _snap(proj, ids):
    with SessionLocal() as db:
        return bench_snapshot.build_snapshot(db, proj, ids)


def test_an_unapproved_vendor_is_withheld_and_an_approved_one_published(client, auth):
    proj, h = _env(client, auth)
    assert _terms(client, auth, proj, "claude").status_code == 200
    approved = _post(client, proj, h)
    unapproved = _post(client, proj, h, vendor="codex", model="gpt-6")
    snap = _snap(proj, [approved["id"], unapproved["id"]])
    assert [r["id"] for r in snap["rows"]] == [approved["id"]]
    assert snap["withheld"] == [{"vendor": "openai", "rows": [unapproved["id"]]}]
    assert unapproved["id"] not in {i for s in snap["suites"] for i in s["rows"]}
    assert snap["missing"] == []
    assert snap["vendor_terms"] == [{"vendor": "anthropic", "terms_url": TERMS}]


def test_with_no_approval_every_row_is_withheld(client, auth):
    proj, h = _env(client, auth)
    run = _post(client, proj, h)
    snap = _snap(proj, [run["id"]])
    assert snap["rows"] == [] and snap["suites"] == []
    assert snap["withheld"] == [{"vendor": "anthropic", "rows": [run["id"]]}]


def test_terms_are_recorded_by_a_person_with_a_link(client, auth):
    proj, h = _env(client, auth)
    # An API key cannot record approval: a person does.
    r = client.post(f"/api/bench/vendor-terms?project_id={proj}", headers=h,
                    json={"vendor": "claude", "terms_url": TERMS})
    assert r.status_code == 401
    assert _terms(client, auth, proj, "claude", url="").status_code == 422
    assert _terms(client, auth, proj, "claude", url="not a link").status_code == 422
    assert _terms(client, auth, proj, "", url=TERMS).status_code == 422
    r = _terms(client, auth, proj, "claude")
    assert r.status_code == 200 and r.json()["vendor"] == "anthropic"
    listed = client.get(f"/api/bench/vendor-terms?project_id={proj}", headers=h).json()
    assert [(t["vendor"], t["terms_url"]) for t in listed["vendor_terms"]] == [
        ("anthropic", TERMS)]


def test_a_repo_suite_row_pins_each_tasks_suite_version_base_sha_and_brief(client, auth):
    proj, h = _env(client, auth)
    _terms(client, auth, proj, "claude")
    suite = client.post(f"/api/bench/suite/adopt?project_id={proj}", headers=h, json={
        "expected_version": 0,
        "tasks": [{"id": "build-slugify", "kind": "build", "base_sha": "a" * 40,
                   "title": "Slugify titles",
                   "description": "Lowercase, hyphenate, strip punctuation.",
                   "capabilities": ["B3"], "quick": True,
                   "check": {"command": "pytest", "tests": ["tests/test_slug.py"]}}]})
    assert suite.status_code == 200, suite.text
    run = _post(client, proj, h, suite_id="repo:asc-me/graphban", suite_version="7",
                outcomes=[{"task_id": "build-slugify", "outcome": "check_green",
                           "capabilities": ["B3"]},
                          {"task_id": "gone-task", "outcome": "check_red",
                           "capabilities": ["B3"]}])
    (row,) = _snap(proj, [run["id"]])["rows"]
    assert row["manifest_version"] == suite.json()["version"]
    assert row["tasks"] == [
        {"task_id": "build-slugify", "suite_id": "repo:asc-me/graphban", "suite_version": "7",
         "base_sha": "a" * 40, "title": "Slugify titles",
         "brief": "Lowercase, hyphenate, strip punctuation."},
        # Not in the manifest: pinned null, never guessed.
        {"task_id": "gone-task", "suite_id": "repo:asc-me/graphban", "suite_version": "7",
         "base_sha": None, "title": None, "brief": None}]


def test_a_brief_naming_a_route_is_kept_and_one_naming_a_machine_path_is_scrubbed(client, auth):
    """The publish scrub (GRPH-2650) reads a pinned brief as prose: a route or repo path stays,
    a path on the machine that ran the bench does not."""
    proj, h = _env(client, auth)
    _terms(client, auth, proj, "claude")
    tasks = [{"id": tid, "kind": "build", "base_sha": "b" * 40, "title": tid, "description": d,
              "capabilities": ["B3"], "quick": True,
              "check": {"command": "pytest", "tests": ["tests/test_x.py"]}}
             for tid, d in (("route", "POST /api/bench/snapshot returns tests/test_x.py rows."),
                            ("leak", "Copy /Users/someone/work/notes.md into the repo."))]
    assert client.post(f"/api/bench/suite/adopt?project_id={proj}", headers=h, json={
        "expected_version": 0, "tasks": tasks}).status_code == 200
    run = _post(client, proj, h, suite_id="repo:asc-me/graphban", suite_version="1",
                outcomes=[{"task_id": t, "outcome": "check_green", "capabilities": ["B3"]}
                          for t in ("route", "leak")])
    snap = _snap(proj, [run["id"]])
    pins = {t["task_id"]: t for t in snap["rows"][0]["tasks"]}
    assert pins["route"]["brief"] == "POST /api/bench/snapshot returns tests/test_x.py rows."
    assert pins["leak"]["brief"] is None
    assert {"row": run["id"], "field": "tasks[1].brief"} in snap["redacted"]
    assert "/Users/" not in str(snap)
