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


def _task(tid, brief, sha="c" * 40):
    return {"id": tid, "kind": "build", "base_sha": sha, "title": tid, "description": brief,
            "capabilities": ["B3"], "quick": True,
            "check": {"command": "pytest", "tests": ["tests/test_x.py"]}}


def _adopt(client, proj, h, version, *tasks):
    r = client.post(f"/api/bench/suite/adopt?project_id={proj}", headers=h,
                    json={"expected_version": version, "tasks": list(tasks)})
    assert r.status_code == 200, r.text
    return r.json()["version"]


def test_the_suite_ids_gbfleet_posts_read_the_manifest(client, auth):
    """`gbfleet bench run --suite repo` posts suite `repo` at `repo@<version>`, and
    `--suite all` posts `all`: both pin a repo task from the manifest. On `all`, a task the
    manifest does not hold (a template task) pins null."""
    proj, h = _env(client, auth)
    _terms(client, auth, proj, "claude")
    v = _adopt(client, proj, h, 0, _task("fix-parser", "Parse an empty header as no header."))
    green = [{"task_id": "fix-parser", "outcome": "check_green", "capabilities": ["B3"]}]
    repo = _post(client, proj, h, suite_id="repo", suite_version=f"repo@{v}", outcomes=green)
    both = _post(client, proj, h, suite_id="all", suite_version=f"template@1.0.4+repo@{v}",
                 outcomes=green + [{"task_id": "build-clamp", "outcome": "check_green",
                                    "capabilities": ["B3"]}])
    rows = {r["id"]: r for r in _snap(proj, [repo["id"], both["id"]])["rows"]}
    pin = {"task_id": "fix-parser", "base_sha": "c" * 40, "title": "fix-parser",
           "brief": "Parse an empty header as no header."}
    assert rows[repo["id"]]["manifest_version"] == v
    assert rows[repo["id"]]["tasks"] == [
        {**pin, "suite_id": "repo", "suite_version": f"repo@{v}"}]
    assert rows[both["id"]]["tasks"] == [
        {**pin, "suite_id": "all", "suite_version": f"template@1.0.4+repo@{v}"},
        {"task_id": "build-clamp", "suite_id": "all",
         "suite_version": f"template@1.0.4+repo@{v}",
         "base_sha": None, "title": None, "brief": None}]


def test_a_template_row_never_reads_a_repo_task_of_the_same_id(client, auth):
    proj, h = _env(client, auth)
    _terms(client, auth, proj, "claude")
    _adopt(client, proj, h, 0, _task("t1", "A repo task that shares a template task's id."))
    run = _post(client, proj, h)
    (row,) = _snap(proj, [run["id"]])["rows"]
    assert row["manifest_version"] is None
    assert row["tasks"] == [{"task_id": "t1", "suite_id": "template", "suite_version": "0.4.0",
                             "base_sha": None, "title": None, "brief": None}]


def test_a_task_adopted_again_after_the_run_is_not_pinned_to_its_new_brief(client, auth):
    """The manifest keeps only the current task: a brief rewritten after a run is not the
    brief that run was given, so the older row pins null and the newer row pins it."""
    proj, h = _env(client, auth)
    _terms(client, auth, proj, "claude")
    v1 = _adopt(client, proj, h, 0, _task("fix-parser", "The first brief."),
                _task("kept", "Unchanged."))
    outcomes = [{"task_id": t, "outcome": "check_green", "capabilities": ["B3"]}
                for t in ("fix-parser", "kept")]
    old = _post(client, proj, h, suite_id="repo", suite_version=f"repo@{v1}", outcomes=outcomes)
    v2 = _adopt(client, proj, h, v1, _task("fix-parser", "A rewritten brief.", sha="d" * 40))
    new = _post(client, proj, h, suite_id="repo", suite_version=f"repo@{v2}", outcomes=outcomes)
    snap = _snap(proj, [old["id"], new["id"]])
    rows = {r["id"]: {t["task_id"]: t for t in r["tasks"]} for r in snap["rows"]}
    assert rows[old["id"]]["fix-parser"]["brief"] is None
    assert rows[old["id"]]["fix-parser"]["base_sha"] is None
    assert rows[old["id"]]["kept"]["brief"] == "Unchanged."
    assert rows[new["id"]]["fix-parser"]["brief"] == "A rewritten brief."
    assert rows[new["id"]]["fix-parser"]["base_sha"] == "d" * 40
    assert "The first brief." not in str(snap)
    assert {r["manifest_version"] for r in snap["rows"]} == {v2}
