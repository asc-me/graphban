"""GRPH-1035 — code-health scans + Stack overlay honesty."""
from __future__ import annotations

import pytest

from app.mcp_server import LIVE_TOOL_COUNT, TOOLS
from app.services import scans as scans_svc
from tests.scan_topology_fixtures import seed_core_topology


@pytest.fixture(autouse=True)
def _seed_core_topology(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        seed_core_topology(s)
    finally:
        s.close()


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _api(db, head_sha="h1"):
    return next(c for c in scans_svc.component_health(db, "core", head_sha=head_sha)["components"]
                if c["id"] == "api")


def _api_sec(db, head_sha="h1"):
    return next(
        c for c in scans_svc.component_health(db, "core", head_sha=head_sha)["components"]
        if c["path"] == "backend/pyproject.toml"
    )


def _web(db, head_sha="h1"):
    return next(c for c in scans_svc.component_health(db, "core", head_sha=head_sha)["components"]
                if c["id"] == "web")


def _web_sec(db, head_sha="h1"):
    return next(
        c for c in scans_svc.component_health(db, "core", head_sha=head_sha)["components"]
        if c["path"] == "web/package-lock.json"
    )


def test_record_scan_tools_are_in_the_manifest():
    names = {t["name"] for t in TOOLS}
    assert "record_scan" in names
    assert "scan_status" in names
    assert "scans_due" in names
    assert LIVE_TOOL_COUNT == len(TOOLS)


def test_empty_findings_is_clean_at_sha_not_never_scanned(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="pip-audit", scanner_version="2.7.3",
        path="backend/pyproject.toml", scanned_sha="abc1234", findings=[], result="complete", reported_by="GRPH-A1",
    )
    st = scans_svc.scan_status(db, "core", path="backend/pyproject.toml", head_sha="abc1234")
    assert st["scans"], "a recorded clean scan must appear"
    row = st["scans"][0]
    assert row["state"] == "clean_at_sha"
    assert row["findings"] == []
    assert row["scanned_sha"] == "abc1234"


def test_absence_is_never_scanned_not_clean(db):
    health = scans_svc.component_health(db, "core", head_sha="abc1234")
    web_sec = next(c for c in health["components"] if c["path"] == "web/package-lock.json")
    # Security has no producer yet → never_scanned. Must not roll up to CLEAN
    # unless every category is clean (coverage/work may be clean_at_sha derived).
    assert web_sec["categories"]["security"]["state"] == "never_scanned"
    assert web_sec["rollup"]["state"] != "clean_at_sha"
    assert web_sec["rollup"]["label"] in ("NOT SCANNED", "STALE", "FINDINGS")


def test_findings_and_stale_are_distinct(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="bandit", path="backend/pyproject.toml",
        scanned_sha="oldsha01",
        findings=[{"severity": "high", "summary": "assert used", "path": "backend/app/x.py"}],
    )
    # Against a moved head → still has_findings (findings remain visible).
    st = scans_svc.scan_status(db, "core", path="backend/pyproject.toml", head_sha="newsha02")
    assert st["scans"][0]["state"] == "has_findings"
    assert len(st["scans"][0]["findings"]) == 1

    # Clean at old sha, head moved → stale.
    scans_svc.record_scan(
        db, project_id="core", scanner_id="bandit", path="backend/pyproject.toml",
        scanned_sha="oldsha01", findings=[], result="complete",
    )
    st2 = scans_svc.scan_status(db, "core", path="backend/pyproject.toml", head_sha="newsha02")
    assert st2["scans"][0]["state"] == "stale"


def test_record_scan_requires_scanned_sha(db):
    with pytest.raises(ValueError, match="scanned_sha"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id="pip-audit",
            path="backend/", scanned_sha="", findings=[], result="complete",
        )


def test_stack_health_endpoint(client, auth):
    r = client.get("/api/platform/stack/health?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scored"] is False
    ids = {c["id"] for c in body["components"]}
    assert {"web", "api", "fleet", "cli"} <= ids
    api = next(c for c in body["components"] if c["id"] == "api")
    assert set(api["categories"]) >= {"work", "deadcode"}
    assert body["mapping"]["state"] in ("mapped", "stale", "freshness_unknown")


def _mcp(client, headers, name, arguments, call_id=1):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
              "params": {"name": name, "arguments": arguments}},
        headers=headers,
    )


def test_mcp_record_scan_round_trip(client, auth):
    key = client.post("/api/api-keys", json={"name": "scan-e2e"}, headers=auth).json()["plaintext"]
    headers = {"X-API-Key": key}
    r = _mcp(client, headers, "record_scan", {
        "scanner_id": "pip-audit",
        "scanner_version": "2.7.3",
        "path": "web/package-lock.json",
        "scanned_sha": "deadbeef",
        "findings": [
            {"severity": "med", "summary": "lodash advisory", "path": "web/package.json"},
        ],
        "project_id": "core",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" not in body, body
    sc = body["result"]["structuredContent"]
    assert sc["findings_recorded"] == 1
    assert sc["clean"] is False

    st = _mcp(client, headers, "scan_status", {
        "path": "web/package-lock.json", "head_sha": "deadbeef", "project_id": "core",
    }, call_id=2)
    assert st.status_code == 200, st.text
    path_payload = st.json()["result"]["structuredContent"]
    assert path_payload["project_id"] == "core"
    assert path_payload["scans"] and path_payload["scans"][0]["state"] == "has_findings"

    # Overlay shape (no path) — exercises components/scored/generated_at for schema probe.
    overlay = _mcp(client, headers, "scan_status", {
        "head_sha": "deadbeef", "project_id": "core",
    }, call_id=3)
    assert overlay.status_code == 200, overlay.text
    ov = overlay.json()["result"]["structuredContent"]
    assert ov["scored"] is False
    assert "generated_at" in ov
    assert {"web", "api", "fleet", "cli"} <= {c["id"] for c in ov["components"]}

    due = _mcp(client, headers, "scans_due", {
        "head_sha": "deadbeef", "project_id": "core",
    }, call_id=4)
    assert due.status_code == 200, due.text
    due_body = due.json()["result"]["structuredContent"]
    assert "due" in due_body and "due_count" in due_body


def test_sabotage_caller_dropping_scanned_sha_is_refused(db):
    """Sabotage the CALL: omit scanned_sha — suite must fail if we stop requiring it."""
    with pytest.raises(ValueError):
        scans_svc.record_scan(
            db, project_id="core", scanner_id="pip-audit",
            path="backend/", scanned_sha="   ", findings=[], result="complete",
        )


def test_nested_clean_scan_does_not_hide_parent_findings(db):
    """Same scanner, parent HIGH then nested clean → component still has_findings.

    Collapse-to-latest-per-scanner made the nested clean erase the parent finding.
    """
    sha = "abc1234"
    scans_svc.record_scan(
        db, project_id="core", scanner_id="vulture", path="backend/",
        scanned_sha=sha,
        findings=[{"severity": "high", "summary": "assert used", "path": "backend/app/x.py"}],
    )
    scans_svc.record_scan(
        db, project_id="core", scanner_id="vulture",
        path="backend/app/routers/platform.py",
        scanned_sha=sha, findings=[], result="complete",
    )
    api = _api(db, head_sha=sha)
    assert api["categories"]["deadcode"]["state"] == "has_findings"
    assert any(
        f.get("severity") == "high" for f in api["categories"]["deadcode"]["findings"]
    )
    assert api["rollup"]["state"] == "has_findings"


def test_mixed_coverage_revisions_are_stale_not_clean(db):
    """Partly-stale graph under a prefix must read stale, not clean_at_sha."""
    from app.services import code_graph as code_svc

    code_svc.describe_code(
        db, project_id="core", revision="oldsha01",
        nodes=[{"path": "backend/app/a.py", "kind": "module", "summary": "a"}],
    )
    code_svc.describe_code(
        db, project_id="core", revision="newsha02",
        nodes=[{"path": "backend/app/b.py", "kind": "module", "summary": "b"}],
    )
    cat = scans_svc._coverage_category(db, "core", "backend/", head_sha="newsha02")
    assert cat["state"] == "stale", cat


def test_norm_path_keeps_dotfile_directory_prefix():
    """lstrip('./') ate the leading '.' of '.github/...'; removeprefix must not."""
    assert scans_svc._norm_path(".github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert scans_svc._norm_path("./backend/app") == "backend/app"
    assert scans_svc._norm_path("backend/") == "backend/"


def test_nested_only_clean_is_not_component_clean(db):
    """A clean scan on one nested file must not mark the whole component clean_at_sha.

    Bounce: bandit clean on backend/app/routers/platform.py at head made api security
    read clean_at_sha. Scanning one file says nothing about the rest of backend/.
    """
    sha = "headsha1"
    scans_svc.record_scan(
        db, project_id="core", scanner_id="vulture",
        path="backend/app/routers/platform.py",
        scanned_sha=sha, findings=[], result="complete",
    )
    api = _api(db, head_sha=sha)
    assert api["categories"]["deadcode"]["state"] != "clean_at_sha", api["categories"]["deadcode"]
    assert api["categories"]["deadcode"]["state"] == "stale"
    assert api["rollup"]["state"] != "clean_at_sha"


def test_root_clean_at_head_is_clean_at_sha(db):
    """A clean scan that covers the component root at head may read clean_at_sha."""
    sha = "headsha2"
    scans_svc.record_scan(
        db, project_id="core", scanner_id="vulture",
        path="backend/", scanned_sha=sha, findings=[], result="complete",
    )
    api = _api(db, head_sha=sha)
    assert api["categories"]["deadcode"]["state"] == "clean_at_sha"


def test_summary_less_finding_is_refused_and_writes_nothing(db):
    """A finding without summary must raise — never drop it and count the scan clean.

    Bounce: record_scan silently skipped non-dict / empty-summary entries, then
    stored clean=true. A bandit adapter that keys on issue_text painted api green.
    """
    from app.models import CodeScan

    with pytest.raises(ValueError, match=r"findings\[0\].*summary"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id="bandit", path="backend/pyproject.toml",
            scanned_sha="head1234",
            findings=[{"severity": "high", "issue_text": "B602 subprocess shell=True"}],
        )
    assert db.query(CodeScan).filter(CodeScan.project_id == "core").count() == 0

    with pytest.raises(ValueError, match=r"findings\[1\].*object"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id="bandit", path="backend/pyproject.toml",
            scanned_sha="head1234",
            findings=[
                {"severity": "high", "summary": "real finding"},
                "B105 hardcoded password",
            ],
        )
    assert db.query(CodeScan).filter(CodeScan.project_id == "core").count() == 0

    # After a refused write the path is still never_scanned — not clean.
    sec = _api_sec(db, head_sha="head1234")
    assert sec["categories"]["security"]["state"] == "never_scanned"
    assert sec["rollup"]["state"] != "clean_at_sha"


def test_touches_component_requires_path_boundary():
    """Bare startswith matched 'backendish' to backend/ and 'w' to web/."""
    assert scans_svc._touches_component("backend/app/x.py", "backend/") is True
    assert scans_svc._touches_component("backend", "backend/") is True
    assert scans_svc._touches_component("backendish/x", "backend/") is False
    assert scans_svc._touches_component("w", "web/") is False
    assert scans_svc._touches_component("web/", "web/") is True


# --- GRPH-1044: provenance from the caller, and the overlay's write path -----------------


def test_mcp_record_scan_key_only_call_stamps_the_credential(client, auth):
    """A key-only call must not store reported_by="" — that reads as nobody reported it."""
    key = client.post("/api/api-keys", json={"name": "scan-prov"}, headers=auth).json()["plaintext"]
    r = _mcp(client, {"X-API-Key": key}, "record_scan", {
        "scanner_id": "bandit", "path": "backend/", "scanned_sha": "f00d",
        "findings": [], "result": "complete", "project_id": "core",
    })
    sc = r.json()["result"]["structuredContent"]
    assert sc["reported_by"] == "key:scan-prov"


def test_mcp_record_scan_with_agent_id_stamps_the_agent(client, auth):
    key = client.post("/api/api-keys", json={"name": "scan-prov2"}, headers=auth).json()["plaintext"]
    r = _mcp(client, {"X-API-Key": key}, "record_scan", {
        "scanner_id": "bandit", "path": "backend/", "scanned_sha": "f00d",
        "findings": [], "result": "complete", "project_id": "core", "agent_id": "GRPH-A9",
    })
    assert r.json()["result"]["structuredContent"]["reported_by"] == "GRPH-A9"


@pytest.fixture()
def fleet_scan_key(client, auth):
    return client.post(
        "/api/api-keys", json={"name": "scan-fleet", "scopes": ["read", "write"]},
        headers=auth,
    ).json()["plaintext"]


def _live_worker_on_key(client, key):
    r = _mcp(client, {"X-API-Key": key}, "register_agent", {"label": "w", "role_hint": "worker"})
    sc = r.json()["result"]["structuredContent"]
    assert sc["active_role"] == "worker"
    return sc["agent_id"]


def test_mcp_record_scan_key_only_on_a_live_fleet_credential(client, fleet_scan_key):
    """THE CALL. Sabotage: drop the unidentified bypass for record_scan — this fails."""
    _live_worker_on_key(client, fleet_scan_key)
    r = _mcp(client, {"X-API-Key": fleet_scan_key}, "record_scan", {
        "scanner_id": "bandit", "path": "backend/", "scanned_sha": "f00d",
        "findings": [], "result": "complete", "project_id": "core",
    })
    assert r.status_code == 200, r.text
    sc = r.json()["result"]["structuredContent"]
    assert "error" not in sc, sc
    assert sc["reported_by"] == "key:scan-fleet"


def test_mcp_record_scan_refuses_a_registered_planner(client, fleet_scan_key):
    _live_worker_on_key(client, fleet_scan_key)
    pr = _mcp(client, {"X-API-Key": fleet_scan_key}, "register_agent",
              {"label": "p", "role_hint": "planner"})
    agent_id = pr.json()["result"]["structuredContent"]["agent_id"]
    r = _mcp(client, {"X-API-Key": fleet_scan_key}, "record_scan", {
        "scanner_id": "bandit", "path": "backend/", "scanned_sha": "f00d",
        "findings": [], "result": "complete", "project_id": "core", "agent_id": agent_id,
    })
    err = r.json()["result"]["structuredContent"]["error"]
    assert err["code"] == "unauthorized", err
    assert "planners do not record scans" in err["message"]
    assert "planner" in err["message"]


def test_mcp_record_scan_allows_a_registered_worker(client, fleet_scan_key):
    agent_id = _live_worker_on_key(client, fleet_scan_key)
    r = _mcp(client, {"X-API-Key": fleet_scan_key}, "record_scan", {
        "scanner_id": "bandit", "path": "backend/", "scanned_sha": "f00d",
        "findings": [], "result": "complete", "project_id": "core", "agent_id": agent_id,
    })
    assert r.status_code == 200, r.text
    sc = r.json()["result"]["structuredContent"]
    assert "error" not in sc, sc
    assert sc["reported_by"] == agent_id


def test_findings_carry_a_filed_key_and_filing_marks_them(db):
    from app.services import items as items_svc

    scans_svc.record_scan(
        db, project_id="core", scanner_id="pip-audit", path="backend/pyproject.toml", scanned_sha="h1",
        findings=[{"severity": "high", "summary": "multipart DoS", "path": "backend/pyproject.toml"}],
    )
    f = _api_sec(db)["categories"]["security"]["findings"][0]
    assert f["filed_key"].startswith(scans_svc.FILED_TAG_PREFIX)
    assert f["filed_item"] is None  # not filed is an explicit None, never a missing field

    # Same finding re-reported → same key (a re-scan must not re-offer filed work).
    scans_svc.record_scan(
        db, project_id="core", scanner_id="pip-audit", path="backend/pyproject.toml", scanned_sha="h1",
        findings=[{"severity": "high", "summary": "multipart DoS", "path": "backend/pyproject.toml"}],
    )
    assert _api_sec(db)["categories"]["security"]["findings"][0]["filed_key"] == f["filed_key"]

    it = items_svc.create_item(db, project_id="core", title="Defrag", tags=["defrag", f["filed_key"]])
    f2 = _api_sec(db)["categories"]["security"]["findings"][0]
    assert f2["filed_item"] == it.key


def test_open_work_findings_offer_no_defrag(db):
    from app.services import items as items_svc

    items_svc.create_item(db, project_id="core", title="wip", touchpoints=["backend/app/x.py"])
    work = _api(db)["categories"]["work"]
    assert work["findings"], "fixture should produce an in-flight finding"
    assert all("filed_key" not in f for f in work["findings"])
    assert work["cta"] is None


def test_stale_and_never_scanned_cells_offer_a_cta(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="radon", path="backend/", scanned_sha="old", findings=[], result="complete",
    )
    cats = _api(db)["categories"]
    assert cats["refactor"]["state"] == "stale"
    assert cats["refactor"]["cta"]["kind"] == "rerun"
    assert cats["stub"]["state"] == "never_scanned"
    assert cats["stub"]["cta"]["kind"] == "add_scanner"
    # A rerun offer is per stale revision: going stale again later is a new offer.
    first = cats["refactor"]["cta"]["filed_key"]
    scans_svc.record_scan(
        db, project_id="core", scanner_id="radon", path="backend/", scanned_sha="older", findings=[], result="complete",
    )
    assert _api(db)["categories"]["refactor"]["cta"]["filed_key"] != first
    # Clean at head offers nothing.
    scans_svc.record_scan(
        db, project_id="core", scanner_id="radon", path="backend/", scanned_sha="h1", findings=[], result="complete",
    )
    assert _api(db)["categories"]["refactor"]["cta"] is None


# ── GRPH-1061 · tests category ──────────────────────────────────────────────

def _tests_scan(db, *, sha="h1", path="backend/", findings=None, counts=None, scanner="pytest",
                result="complete", **kw):
    return scans_svc.record_scan(
        db, project_id="core", scanner_id=scanner, path=path, scanned_sha=sha,
        findings=findings or [], tests=counts, result=result, **kw,
    )


def test_pytest_without_a_category_is_stored_as_tests(db):
    for sid in ("pytest", "vitest", "jest", "junit"):
        out = _tests_scan(db, scanner=sid, counts={"passed": 3, "failed": 0, "skipped": 0})
        assert out["category"] == "tests", sid
    assert "tests" in scans_svc.CATEGORIES
    assert scans_svc.CATEGORY_LABELS["tests"] == "Tests"


def test_a_suite_that_ran_and_passed_at_head_is_clean(db):
    out = _tests_scan(db, counts={"passed": 412, "failed": 0, "skipped": 3})
    assert out["clean"] is True
    assert out["tests"] == {"passed": 412, "failed": 0, "skipped": 3}
    cell = _api(db)["categories"]["tests"]
    assert cell["state"] == "clean_at_sha"
    # Skips are reported, not folded silently into the passes.
    assert "412 passed · 0 failed · 3 skipped" in cell["note"]


def test_a_suite_that_executed_zero_tests_is_not_clean(db):
    out = _tests_scan(db, counts={"passed": 0, "failed": 0, "skipped": 0})
    assert out["clean"] is False
    cell = _api(db)["categories"]["tests"]
    assert cell["state"] == "has_findings"
    assert "0 tests executed" in cell["findings"][0]["summary"]
    assert cell["findings"][0]["severity"] == "high"


def test_an_all_skipped_run_executed_nothing_and_is_not_clean(db):
    _tests_scan(db, counts={"passed": 0, "failed": 0, "skipped": 9})
    cell = _api(db)["categories"]["tests"]
    assert cell["state"] == "has_findings"
    assert "9 skipped" in cell["findings"][0]["summary"]


def test_no_tests_result_at_head_is_never_scanned_or_stale(db):
    assert _api(db)["categories"]["tests"]["state"] == "never_scanned"
    assert _api(db)["rollup"]["state"] != "clean_at_sha"
    _tests_scan(db, sha="old", counts={"passed": 5, "failed": 0, "skipped": 0})
    assert _api(db)["categories"]["tests"]["state"] == "stale"
    due = scans_svc.scans_due(db, "core", head_sha="h1")["due"]
    assert {"component": "api", "category": "tests"} in [
        {"component": d["component"], "category": d["category"]} for d in due
    ]


# ── GRPH-1060 · dead-code category ──────────────────────────────────────────


@pytest.mark.parametrize("scanner", ["vulture", "knip", "ts-prune"])
def test_dead_code_scanners_infer_the_deadcode_category(db, scanner):
    row = scans_svc.record_scan(
        db, project_id="core", scanner_id=scanner, path="backend/", scanned_sha="h1",
        findings=[{"severity": "low", "summary": "unused function poll_once",
                   "path": "backend/app/sync/legacy.py"}],
    )
    assert row["category"] == "deadcode"
    dead = _api(db)["categories"]["deadcode"]
    assert dead["label"] == "Dead code · unused"
    assert dead["state"] == "has_findings"
    # It landed in deadcode only — not the security default.
    assert _api_sec(db)["categories"]["security"]["state"] == "never_scanned"


def test_dead_code_absence_is_never_scanned_and_blocks_a_clean_rollup(db):
    # Every other scanned category clean at head; dead code never run.
    for sid in ("pip-audit", "radon", "stubscan"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id=sid, path="backend/", scanned_sha="h1", findings=[], result="complete",
        )
    api = _api(db)
    assert api["categories"]["deadcode"]["state"] == "never_scanned"
    assert api["categories"]["deadcode"]["cta"]["kind"] == "add_scanner"
    assert api["rollup"]["state"] != "clean_at_sha"


def test_dead_code_clean_at_head_vs_older_sha(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="vulture", path="backend/", scanned_sha="h1", findings=[], result="complete",
    )
    assert _api(db)["categories"]["deadcode"]["state"] == "clean_at_sha"
    scans_svc.record_scan(
        db, project_id="core", scanner_id="vulture", path="backend/", scanned_sha="old", findings=[], result="complete",
    )
    assert _api(db)["categories"]["deadcode"]["state"] == "stale"
    due = scans_svc.scans_due(db, "core", head_sha="h1")["due"]
    assert {"component": "api", "category": "deadcode"} in [
        {"component": d["component"], "category": d["category"]} for d in due
    ]


def test_a_tests_scan_without_counts_is_refused_and_writes_nothing(db):
    with pytest.raises(ValueError, match="passed, failed, skipped"):
        _tests_scan(db, counts=None)
    with pytest.raises(ValueError, match="tests.skipped"):
        _tests_scan(db, counts={"passed": 3, "failed": 0})
    with pytest.raises(ValueError, match="tests.passed"):
        _tests_scan(db, counts={"passed": -1, "failed": 0, "skipped": 0})
    assert _api(db)["categories"]["tests"]["state"] == "never_scanned"


def test_fewer_findings_than_failures_is_refused(db):
    with pytest.raises(ValueError, match="every failing test must be a finding"):
        _tests_scan(db, counts={"passed": 10, "failed": 2, "skipped": 0}, findings=[
            {"summary": "tests/test_a.py::test_one", "path": "backend/tests/test_a.py"},
        ])
    assert _api(db)["categories"]["tests"]["state"] == "never_scanned"


def test_counts_on_a_non_tests_scan_are_refused(db):
    with pytest.raises(ValueError, match="only for the tests category"):
        _tests_scan(db, scanner="bandit", counts={"passed": 1, "failed": 0, "skipped": 0})


def test_each_failing_test_is_a_finding_with_its_id_and_file_filed_once(db):
    fails = [
        {"summary": "tests/test_a.py::test_one", "path": "backend/tests/test_a.py"},
        {"summary": "tests/test_b.py::test_two", "path": "backend/tests/test_b.py"},
    ]
    _tests_scan(db, counts={"passed": 10, "failed": 2, "skipped": 0}, findings=fails)
    cell = _api(db)["categories"]["tests"]
    assert cell["state"] == "has_findings"
    got = [(f["summary"], f["path"], f["severity"]) for f in cell["findings"]]
    assert got == [
        ("tests/test_a.py::test_one", "backend/tests/test_a.py", "high"),
        ("tests/test_b.py::test_two", "backend/tests/test_b.py", "high"),
    ]
    keys = [f["filed_key"] for f in cell["findings"]]
    assert len(set(keys)) == 2
    # Re-running the same failing suite offers the same Defrag keys — filed once.
    _tests_scan(db, counts={"passed": 10, "failed": 2, "skipped": 0}, findings=fails)
    assert [f["filed_key"] for f in _api(db)["categories"]["tests"]["findings"]] == keys


def test_mcp_and_rest_carry_tests_counts(client, auth):
    key = client.post("/api/api-keys", json={"name": "tests-cat"}, headers=auth).json()["plaintext"]
    headers = {"X-API-Key": key}
    r = _mcp(client, headers, "record_scan", {
        "scanner_id": "vitest", "path": "web/", "scanned_sha": "abc",
        "tests": {"passed": 0, "failed": 0, "skipped": 0}, "project_id": "core",
    })
    sc = r.json()["result"]["structuredContent"]
    assert sc["category"] == "tests" and sc["clean"] is False
    assert sc["tests"] == {"passed": 0, "failed": 0, "skipped": 0}

    rest = client.post("/api/platform/stack/scans", headers=headers, json={
        "project_id": "core", "scanner_id": "pytest", "path": "backend/", "scanned_sha": "abc",
        "tests": {"passed": 4, "failed": 0, "skipped": 1}, "result": "complete",
    })
    assert rest.status_code == 200, rest.text
    assert rest.json()["tests"] == {"passed": 4, "failed": 0, "skipped": 1}
    bad = client.post("/api/platform/stack/scans", headers=headers, json={
        "project_id": "core", "scanner_id": "pytest", "path": "backend/", "scanned_sha": "abc",
    })
    assert bad.status_code == 422, bad.text


def test_dead_code_nested_clean_does_not_roll_up_clean(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="vulture", path="backend/app/sync/",
        scanned_sha="h1", findings=[], result="complete",
    )
    assert _api(db)["categories"]["deadcode"]["state"] != "clean_at_sha"


def test_dead_code_finding_files_once(db):
    from app.services import items as items_svc

    scans_svc.record_scan(
        db, project_id="core", scanner_id="knip", path="backend/", scanned_sha="h1",
        findings=[{"severity": "low", "summary": "unused export foo", "path": "backend/x.py"}],
    )
    f = _api(db)["categories"]["deadcode"]["findings"][0]
    assert f["filed_item"] is None
    it = items_svc.create_item(
        db, project_id="core", title="Defrag backend/x.py: unused export foo",
        tags=["defrag", "tech-debt", f["filed_key"]],
    )
    assert _api(db)["categories"]["deadcode"]["findings"][0]["filed_item"] == it.key


# ── GRPH-1108 · an unknown scanner with no category is refused, never defaulted ──




def test_unknown_scanner_without_category_is_refused_and_stores_nothing(db):
    with pytest.raises(ValueError) as e:
        scans_svc.record_scan(
            db, project_id="core", scanner_id="coderabbit", path="web/package-lock.json",
            scanned_sha="h1", findings=[], result="complete",
        )
    msg = str(e.value)
    # A repair hint: the valid categories and the known security scanners.
    for cat in scans_svc.CATEGORIES:
        assert cat in msg
    for sid in ("pip-audit", "bandit", "semgrep", "npm-audit"):
        assert sid in msg
    # One empty unknown row at head must not paint security clean_at_sha.
    assert _web_sec(db)["categories"]["security"]["state"] == "never_scanned"
    assert scans_svc.scan_status(db, "core", path="web/package-lock.json", head_sha="h1")["scans"] == []


def test_unknown_scanner_with_an_explicit_category_is_stored_as_given(db):
    row = scans_svc.record_scan(
        db, project_id="core", scanner_id="coderabbit", path="web/",
        scanned_sha="h1", findings=[], result="complete", category="refactor",
    )
    assert row["category"] == "refactor"
    assert _web_sec(db)["categories"]["security"]["state"] == "never_scanned"


def test_a_known_security_scanner_is_still_inferred_as_security(db):
    row = scans_svc.record_scan(
        db, project_id="core", scanner_id="pip-audit", path="web/package-lock.json",
        scanned_sha="h1", findings=[], result="complete",
    )
    assert row["category"] == "security"


def test_mcp_record_scan_refuses_an_unknown_scanner_without_category(client, auth):
    key = client.post("/api/api-keys", json={"name": "scan-unknown"}, headers=auth).json()["plaintext"]
    headers = {"X-API-Key": key}
    r = _mcp(client, headers, "record_scan", {
        "scanner_id": "coderabbit", "path": "web/package-lock.json", "scanned_sha": "h1",
        "findings": [], "project_id": "core",
    })
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["isError"] is True
    err = result["structuredContent"]["error"]
    assert err["code"] == "validation"
    assert "security" in err["message"] and "pip-audit" in err["message"]

    h = client.get("/api/platform/stack/health?project_id=core&head_sha=h1", headers=auth).json()
    web_sec = next(c for c in h["components"] if c["path"] == "web/package-lock.json")
    assert web_sec["categories"]["security"]["state"] == "never_scanned"


# ── GRPH-1125 · producer result states ───────────────────────────────────────


def test_empty_findings_without_result_is_refused_and_prior_row_stays(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="semgrep", path="web/", scanned_sha="h1",
        findings=[{"severity": "high", "summary": "rule hit", "path": "web/x.ts"}],
    )
    with pytest.raises(ValueError, match="result is required when findings is empty"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id="semgrep", path="web/", scanned_sha="h2",
            findings=[],
        )
    st = scans_svc.scan_status(db, "core", path="web/", scanner_id="semgrep", head_sha="h1")
    assert st["scans"][0]["state"] == "has_findings"


def test_tool_missing_is_not_never_scanned_and_stays_due(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="semgrep", path="web/package-lock.json", scanned_sha="h1",
        findings=[], result="tool_missing",
    )
    cell = _web_sec(db, head_sha="h1")["categories"]["security"]
    assert cell["state"] == "tool_missing"
    due = scans_svc.scans_due(db, "core", head_sha="h1")["due"]
    assert {"component": "sec:web-lock", "category": "security"} in [
        {"component": d["component"], "category": d["category"]} for d in due
    ]


def test_not_applicable_stops_scans_due(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="pip-audit", path="web/package-lock.json", scanned_sha="h1",
        findings=[], result="not_applicable",
    )
    cell = _web_sec(db, head_sha="h1")["categories"]["security"]
    assert cell["state"] == "not_applicable"
    due = scans_svc.scans_due(db, "core", head_sha="h1")["due"]
    assert not any(d["component"] == "sec:web-lock" and d["category"] == "security" for d in due)


def test_incomplete_with_findings_is_not_clean(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="knip", path="web/", scanned_sha="h1",
        findings=[{"severity": "low", "summary": "unused export", "path": "web/x.ts"}],
        result="incomplete",
    )
    cell = _web(db, head_sha="h1")["categories"]["deadcode"]
    assert cell["state"] == "incomplete"
    assert cell["findings"]


def test_tool_missing_at_old_sha_is_stale(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="trivy", path="web/package-lock.json", scanned_sha="old",
        findings=[], result="tool_missing",
    )
    cell = _web_sec(db, head_sha="h1")["categories"]["security"]
    assert cell["state"] == "stale"


def test_coverage_without_code_graph_is_not_computable_once(db):
    from datetime import datetime, timezone

    from app.models import AppTopology, CodeNode

    db.query(CodeNode).filter(CodeNode.project_id == "core").delete()
    db.query(AppTopology).filter(AppTopology.project_id == "core").delete()
    db.add(AppTopology(
        project_id="core", mapped_sha="s1", mapped_at=datetime.now(timezone.utc),
        components=[
            {"id": d, "dir": d, "label": d,
             "provenance": {"file": f"{d}/index.ts", "rule": "main", "line": 1}}
            for d in ("src", "apps/desk")
        ],
    ))
    db.commit()
    comps = scans_svc.component_health(db, "core", head_sha="h1")["components"]
    cov = [c["categories"]["coverage"] for c in comps if "coverage" in c["categories"]]
    assert [c["state"] for c in cov] == ["not_computable"]
    assert cov[0]["result"] is None


def test_mcp_empty_findings_without_result_is_validation_error(client, auth):
    key = client.post("/api/api-keys", json={"name": "scan-result"}, headers=auth).json()["plaintext"]
    headers = {"X-API-Key": key}
    r = _mcp(client, headers, "record_scan", {
        "scanner_id": "pip-audit", "path": "web/", "scanned_sha": "h1",
        "findings": [], "project_id": "core",
    })
    err = r.json()["result"]
    assert err["isError"] is True
    assert err["structuredContent"]["error"]["code"] == "validation"
    assert "complete" in err["structuredContent"]["error"]["message"]


# ── GRPH-1126 · first-time due ───────────────────────────────────────────────


def test_has_findings_at_head_is_not_due(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="npm-audit", category="security",
        path="web/package-lock.json", scanned_sha="h1",
        findings=[{"severity": "high", "summary": "advisory", "path": "web/package-lock.json"}],
        result="complete",
    )
    assert _web_sec(db)["categories"]["security"]["state"] == "has_findings"
    due = scans_svc.scans_due(db, "core", head_sha="h1")["due"]
    assert not any(d["path"] == "web/package-lock.json" for d in due)
    assert any(d["path"] == "backend/pyproject.toml" for d in due)


def test_incomplete_stays_due(db):
    scans_svc.record_scan(
        db, project_id="core", scanner_id="knip", path="web/", scanned_sha="h1",
        findings=[{"severity": "low", "summary": "unused export", "path": "web/x.ts"}],
        result="incomplete",
    )
    due = scans_svc.scans_due(db, "core", head_sha="h1")["due"]
    assert any(d["component"] == "web" and d["category"] == "deadcode" for d in due)


_SOURCE_DIRS = ("web/", "backend/", "fleet/", "cli/")
_MANIFESTS = (("pip-audit", "backend/pyproject.toml"), ("npm-audit", "web/package-lock.json"))


def _report_every_topology_cell(db, *, findings, head_sha="h1"):
    """One complete report on every scanner cell the seeded topology names.

    Security sits on the manifest cells; refactor/stub/deadcode/tests on the source dirs.
    """
    counts = {"passed": 1, "failed": 1 if findings else 0, "skipped": 0}
    for sid, path in _MANIFESTS:
        scans_svc.record_scan(
            db, project_id="core", scanner_id=sid, category="security", path=path,
            scanned_sha=head_sha, result="complete",
            findings=[{"severity": "crit", "summary": "bad", "path": path}] if findings else [],
        )
    for prefix in _SOURCE_DIRS:
        # Directory cells carry security too (GRPH-1837): rows at the directory path.
        scans_svc.record_scan(
            db, project_id="core", scanner_id="pip-audit", category="security", path=prefix,
            scanned_sha=head_sha, result="complete",
            findings=[{"severity": "crit", "summary": "bad", "path": prefix}] if findings else [],
        )
        for sid in ("radon", "stubscan", "vulture", "pytest"):
            kw = {"tests": counts} if sid == "pytest" else {}
            scans_svc.record_scan(
                db, project_id="core", scanner_id=sid, path=prefix, scanned_sha=head_sha,
                findings=(
                    [{"severity": "crit", "summary": "bad", "path": f"{prefix}m.py"}]
                    if findings else []
                ),
                result="complete", **kw,
            )
    # The compliance categories' repo cell (GRPH-3159) at ".".
    for sid in ("gitleaks", "branch-protection"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id=sid, path=".", scanned_sha=head_sha,
            findings=[{"severity": "crit", "summary": "bad", "path": "."}] if findings else [],
            result="complete",
        )
    # A complete inventory record derives its findings from its inventory (GRPH-3186): one
    # component with no licence is one finding.
    scans_svc.record_scan(
        db, project_id="core", scanner_id="syft", path=".", scanned_sha=head_sha,
        inventory={"components": [
            {"type": "pypi", "name": "bad", "version": "1",
             "licences": [] if findings else ["MIT"]},
        ]},
    )
    scans_svc.record_scan(
        db, project_id="core", scanner_id="checkov", path=".", scanned_sha=head_sha,
        findings=(
            [{"severity": "crit", "summary": "bad", "path": ".", "sub_result": "encryption"}]
            if findings else []
        ),
        sub_results={"settings": "complete", "encryption": "complete", "logging": "complete"},
    )


def _describe_every_source_dir(db, revision="h1"):
    """Make coverage computable: code-graph nodes under each source dir at head."""
    from app.services import code_graph as code_svc

    code_svc.describe_code(
        db, project_id="core", revision=revision,
        nodes=[{"path": f"{prefix}m.py", "kind": "module", "summary": "m"} for prefix in _SOURCE_DIRS],
    )


def test_first_time_cells_are_due_in_every_scanner_category(db):
    """Stub, dead code, refactor and tests are due before any report exists."""
    out = scans_svc.scans_due(db, "core", head_sha="h1")
    pairs = {(d["path"], d["category"]) for d in out["due"]}
    for prefix in _SOURCE_DIRS:
        for cat in ("refactor", "stub", "deadcode", "tests"):
            assert (prefix, cat) in pairs, (prefix, cat)
    for _, path in _MANIFESTS:
        assert (path, "security") in pairs
    assert all(d["state"] == "never_scanned" for d in out["due"])
    # No graph → one not_computable coverage cell, never a demand to scan a phantom path.
    assert not any(d["category"] == "coverage" for d in out["due"])
    assert out["empty_reason"] is None


def test_no_graph_project_empty_due_is_coverage_not_computable(db):
    _report_every_topology_cell(db, findings=False)
    out = scans_svc.scans_due(db, "core", head_sha="h1")
    assert out["due_count"] == 0, out["due"]
    assert out["empty_reason"] == "coverage_not_computable"


def test_unmapped_project_empty_due_is_unmapped(db):
    from app.models import Project

    pid = "unmapped-due-p58"
    if not db.get(Project, pid):
        db.add(Project(id=pid, name="Unmapped due", tag="UMDP"))
        db.commit()
    out = scans_svc.scans_due(db, pid, head_sha="h1")
    assert out["due_count"] == 0
    assert out["empty_reason"] == "unmapped"


def test_findings_everywhere_empty_due_is_has_findings_not_all_clean(db):
    """Bounce: has_findings cells fell through to all_clean_or_not_applicable."""
    _describe_every_source_dir(db)
    _report_every_topology_cell(db, findings=True)
    out = scans_svc.scans_due(db, "core", head_sha="h1")
    assert out["due_count"] == 0, out["due"]
    assert out["empty_reason"] == "has_findings"


def test_all_clean_with_computable_coverage_is_all_clean(db):
    _describe_every_source_dir(db)
    _report_every_topology_cell(db, findings=False)
    health = scans_svc.component_health(db, "core", head_sha="h1")
    cov = [c["categories"]["coverage"]["state"] for c in health["components"]
           if "coverage" in c["categories"]]
    assert cov and "not_computable" not in cov, cov
    out = scans_svc.scans_due(db, "core", head_sha="h1")
    assert out["due_count"] == 0, out["due"]
    assert out["empty_reason"] == "all_clean_or_not_applicable"


# --- GRPH-1846: a scanner that no longer applies is retired, not held at its last row ---

_SEC = "backend/pyproject.toml"


def _rec(db, scanner, sha, result, findings=None):
    scans_svc.record_scan(
        db, project_id="core", scanner_id=scanner, path=_SEC, scanned_sha=sha,
        findings=findings or [], result=result,
    )


def _incomplete_pip_audit(db):
    _rec(db, "pip-audit", "shaA", "incomplete",
         [{"severity": "info", "summary": "pip-audit did not finish"}])


def test_retired_scanner_no_longer_decides_the_cell(db):
    _incomplete_pip_audit(db)
    assert _api_sec(db, "shaA")["categories"]["security"]["state"] == "incomplete"
    _rec(db, "bandit", "shaB", "complete")
    _rec(db, "pip-audit", "shaB", "retired")
    assert _api_sec(db, "shaB")["categories"]["security"]["state"] == "clean_at_sha"
    rows = scans_svc.scan_status(db, "core", path=_SEC, head_sha="shaB")["scans"]
    pip = [r for r in rows if r["scanner_id"] == "pip-audit"]
    assert len(pip) == 2 and not any(r["current"] for r in pip)  # history stays


def test_a_cell_of_only_retired_scanners_is_never_scanned_not_clean(db):
    _incomplete_pip_audit(db)
    _rec(db, "pip-audit", "shaB", "retired")
    assert _api_sec(db, "shaB")["categories"]["security"]["state"] == "never_scanned"


def test_a_later_row_un_retires_the_scanner(db):
    _incomplete_pip_audit(db)
    _rec(db, "pip-audit", "shaB", "retired")
    _rec(db, "pip-audit", "shaC", "incomplete",
         [{"severity": "info", "summary": "pip-audit did not finish"}])
    assert _api_sec(db, "shaC")["categories"]["security"]["state"] == "incomplete"


@pytest.mark.parametrize("result", ["tool_missing", "incomplete"])
def test_a_failed_scanner_is_not_retired(db, result):
    findings = [{"severity": "info", "summary": "x"}] if result == "incomplete" else None
    _rec(db, "pip-audit", "shaA", result, findings)
    assert _api_sec(db, "shaA")["categories"]["security"]["state"] == result


def test_retired_with_findings_is_refused(db):
    with pytest.raises(ValueError):
        _rec(db, "pip-audit", "shaA", "retired", [{"severity": "info", "summary": "x"}])


# --- GRPH-1851: retirement is only for gban scan's own scanners ---

def test_retired_for_a_foreign_scanner_is_refused_and_names_it(db):
    with pytest.raises(ValueError, match="stubscan"):
        _rec(db, "stubscan", "shaA", "retired")


def test_foreign_retired_row_is_ignored_on_read(db):
    _rec(db, "stubscan", "shaA", "complete")
    row = scans_svc.CodeScan(
        id="cs_foreign00001", project_id="core", category="stub", scanner_id="stubscan",
        scanner_version="", path=_SEC, scanned_sha="shaB",
        scanned_at=scans_svc._utcnow(), reported_by="", note="", result="retired",
    )
    db.add(row)
    db.commit()
    rows = scans_svc.scan_status(db, "core", path=_SEC, head_sha="shaB")["scans"]
    cur = [r for r in rows if r["scanner_id"] == "stubscan" and r["current"]]
    assert len(cur) == 1 and cur[0]["scanned_sha"] == "shaA" and cur[0]["state"] == "stale"


@pytest.mark.parametrize("head", ["shaB", "shaZ", ""])
def test_retired_row_state_is_never_clean(db, head):
    _incomplete_pip_audit(db)
    _rec(db, "pip-audit", "shaB", "retired")
    rows = scans_svc.scan_status(db, "core", path=_SEC, head_sha=head)["scans"]
    retired = [r for r in rows if r["result"] == "retired"]
    assert retired and all(r["state"] == "not_applicable" for r in retired)


# --- GRPH-3196: the graph and the items are read once per call, not once per component ---

def _component(cid: str) -> dict:
    return {"id": cid, "dir": cid, "label": cid,
            "provenance": {"file": "compose.yml", "rule": "test", "line": 1}}


def _overlay_project(db, pid: str, components: int) -> None:
    """`components` directories c0.. with fresh and retired nodes, edges, refs, open work,
    a filed item, a merge seen on the default branch, and scans at an old commit."""
    from datetime import datetime, timedelta, timezone

    from app.models import AppTopology, CodeEdge, CodeNode, CodeRef, Item, Project

    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    db.add(Project(id=pid, name=pid, tag=pid.upper()))
    db.flush()
    dirs = [f"c{i}" for i in range(components)]
    for d in dirs:
        for name, fresh in (("a.py", True), ("old.py", False)):
            db.add(CodeNode(
                id=f"cn_{pid}_{d}_{name}", project_id=pid, path=f"{d}/{name}", kind="file",
                content_hash="sha256:1", fresh=fresh, revision="head1" if fresh else "head0",
                producer="gban-codemap/1", updated_at=t0))
        db.add(CodeEdge(project_id=pid, src=f"{d}/a.py", dst="c0/a.py", type="imports"))
    db.add(AppTopology(
        project_id=pid, mapped_sha="head1", mapped_at=t0, components=[_component(d) for d in dirs]))
    stub_key = scans_svc.filed_key("c0", "stub", "c0/a.py", "TODO left in")
    for n, fields in enumerate([
        {"status": "next", "touchpoints": ["c0/*", "gone/x.py"]},
        {"status": "review", "touchpoints": ["c1/old.py", "gone/x.py"]},
        {"status": "done", "touchpoints": ["c1/a.py"], "tags": [stub_key]},
        {"status": "done", "evidence": [
            {"kind": "attestation", "branch": "main", "commit": "head2"}]},
        {"status": "in_progress", "touchpoints": ["c1/missing.py"]},
    ], start=1):
        db.add(Item(id=f"{pid}-i{n}", project_id=pid, number=n, title=f"t{n}", sort_order=n,
                    updated_at=t0 + timedelta(minutes=n), **fields))
    db.add(CodeRef(project_id=pid, ref_type="item", ref_id=f"{pid.upper()}-1",
                   path="c1/a.py", relation="fixes"))
    db.add(CodeRef(project_id=pid, ref_type="item", ref_id=f"{pid.upper()}-3",
                   path="c0/a.py", relation="fixes"))
    db.commit()
    for d in dirs:
        scans_svc.record_scan(db, project_id=pid, scanner_id="ruff", category="refactor",
                              path=f"{d}/", scanned_sha="head0", findings=[], result="complete")
    scans_svc.record_scan(
        db, project_id=pid, scanner_id="stubscan", category="stub", path="c0/",
        scanned_sha="head1", result="complete",
        findings=[{"severity": "low", "summary": "TODO left in", "path": "c0/a.py"}])


@pytest.fixture()
def statements(db):
    from sqlalchemy import event

    from app.db import engine

    seen: list[str] = []

    def hook(conn, cursor, statement, *_):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", hook)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", hook)


def _reads(statements: list[str], table: str) -> list[str]:
    import re

    return [s for s in statements for _ in re.finditer(rf"\b(?:FROM|JOIN) {table}\b", s)]


def test_the_overlay_reads_what_each_component_says(db):
    """Every answer that is derived from the shared reads, written out: these values are what
    the per-component reads gave before GRPH-3196."""
    _overlay_project(db, "ova", 2)
    doc = scans_svc.component_health(db, "ova")
    assert doc["head_sha"] == "head1"
    head = doc["mapping"]["head"]
    assert doc["mapping"]["state"] == "stale"
    assert (head["state"], head["commit"], head["commit_source"], head["commit_item"]) == (
        "behind", "head2", "ci_attestation", "OVA-4")
    cells = {c["id"]: c for c in doc["components"]}
    assert list(cells) == ["c0", "c1", "cov:c0", "cov:c1", "repo"]

    def said(cid, cat):
        cell = cells[cid]["categories"][cat]
        return cell["state"], [
            (f["severity"], f["summary"], f["path"], f["link_ref"]) for f in cell["findings"]]

    assert said("cov:c0", "coverage") == ("has_findings", [
        ("med", "OVA-1: open work still claims stale paths c0/old.py", "c0/old.py", "OVA-1")])
    assert said("cov:c1", "coverage") == ("has_findings", [
        ("med", "OVA-2: open work still claims stale paths c1/old.py", "c1/old.py", "OVA-2"),
        ("low", "Touchpoint 'c1/missing.py' resolves to no described node (items: OVA-5)",
         "c1/missing.py", "OVA-5")])
    assert said("c0", "work") == ("has_findings", [
        ("low", "In flight: OVA-1 (next) touches c0/*", "c0/*", "OVA-1")])
    assert said("c1", "work") == ("has_findings", [
        ("high", "Defect (fixes): OVA-1 [next]", "c1/a.py", "OVA-1"),
        ("low", "In flight: OVA-2 (review) touches c1/old.py", "c1/old.py", "OVA-2"),
        ("low", "In flight: OVA-5 (in_progress) touches c1/missing.py", "c1/missing.py", "OVA-5")])
    assert said("c0", "refactor") == ("stale", [])
    stub = cells["c0"]["categories"]["stub"]
    assert [f["filed_item"] for f in stub["findings"]] == ["OVA-3"]


def test_the_query_count_does_not_grow_with_the_components(db, statements):
    counts = {}
    for pid, n in (("ovb", 2), ("ovc", 10)):
        _overlay_project(db, pid, n)
        db.expire_all()
        statements.clear()
        doc = scans_svc.component_health(db, pid)
        assert len(doc["components"]) == 2 * n + 1
        counts[n] = len(statements)
    assert counts[2] == counts[10], counts


@pytest.mark.parametrize("head_sha", ["", "head1"])
def test_nodes_edges_and_items_are_each_read_at_most_once(db, statements, head_sha):
    _overlay_project(db, "ovd", 3)
    db.expire_all()
    statements.clear()
    scans_svc.component_health(db, "ovd", head_sha=head_sha)
    assert len(_reads(statements, "code_nodes")) == 1
    assert len(_reads(statements, "items")) == 1
    assert len(_reads(statements, "code_edges")) <= 1
    # Only what is used: no node text or vector, no item body.
    nodes, items = _reads(statements, "code_nodes")[0], _reads(statements, "items")[0]
    assert "summary" not in nodes and "embedding" not in nodes
    assert "description" not in items


def test_only_the_newest_done_items_carry_evidence(db, monkeypatch):
    from app.services import stack as stack_svc

    _overlay_project(db, "ove", 2)
    monkeypatch.setattr(stack_svc, "KNOWN_COMMIT_ITEMS", 1)
    rows = {i.key: i for i in scans_svc._overlay_items(db, "ove")}
    assert list(rows) == [f"OVE-{n}" for n in range(1, 6)]
    assert rows["OVE-4"].recency == 1 and rows["OVE-4"].evidence[0]["commit"] == "head2"
    assert all(rows[k].recency is None and rows[k].evidence is None for k in rows if k != "OVE-4")


def test_the_area_index_answers_as_area_matches_does():
    from app.services.code_graph import AreaIndex, area_matches

    paths = ["a/b.py", "a/b.py::f", "a", "a/c/d.py", "ab/c.py", "/x/y.py", " a/pad.py ", "",
             "a//e.py", "b.md", "a/[z].py", "a/c/d.py::g::h"]
    areas = ["a", "a/", "a/b.py", "a/b.py::f", "a/*", "*.md", "a/c", "a/c/", "/", "", "  a/c ",
             "a/?.py", "a/[bz].py", "a/[z].py", "b", "*", "nope/**", "a//", "a/pad.py", "*::f"]
    index = AreaIndex(paths)
    for area in areas:
        assert index.matching(area) == {p for p in paths if area_matches(area, p)}, area
