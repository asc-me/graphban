"""GRPH-3159 (P152 S1) — the four compliance scan categories and the `config` sub-results.

Pinned from the caller's side: the service write, its REST ingest, and the repo cell a
reader sees. Expected values are literals, not the service's own constants, so a renamed
category or a widened default fails here.
"""
from __future__ import annotations

import pytest

from app.services import scans as scans_svc
from tests.scan_topology_fixtures import seed_core_topology

NEW_CATEGORIES = ("secrets", "inventory", "config", "branch_protection")
# One known scanner id per category; each must infer its category with no `category`.
KNOWN_SCANNER = {
    "secrets": "gitleaks",
    "inventory": "syft",
    "config": "checkov",
    "branch_protection": "branch-protection",
}
ALL_CLEAN = {"settings": "complete", "encryption": "complete", "logging": "complete"}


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


def _repo_cell(db, head_sha="h1"):
    comps = scans_svc.component_health(db, "core", head_sha=head_sha)["components"]
    return next(c for c in comps if c["id"] == "repo")


def _clean_kwargs(cat: str) -> dict:
    if cat == "config":
        return {"sub_results": ALL_CLEAN}
    if cat == "inventory":
        # A complete inventory record brings its inventory (GRPH-3186); all licensed is clean.
        return {"inventory": {"components": [
            {"type": "pypi", "name": "x", "version": "1", "licences": ["MIT"]}]}}
    return {"result": "complete"}


# ── A record for each new category is accepted (explicit category, and inferred) ──────────

@pytest.mark.parametrize("cat", NEW_CATEGORIES)
def test_each_new_category_is_accepted_with_an_explicit_category(db, cat):
    out = scans_svc.record_scan(
        db, project_id="core", scanner_id=f"my-own-{cat}-tool", category=cat,
        path=".", scanned_sha="h1", findings=[], **_clean_kwargs(cat),
    )
    assert out["category"] == cat
    assert out["result"] == "complete"
    assert out["clean"] is True
    assert _repo_cell(db)["categories"][cat]["state"] == "clean_at_sha"


@pytest.mark.parametrize("cat", NEW_CATEGORIES)
def test_each_new_category_is_inferred_from_a_known_scanner_id(db, cat):
    out = scans_svc.record_scan(
        db, project_id="core", scanner_id=KNOWN_SCANNER[cat],
        path=".", scanned_sha="h1", findings=[], **_clean_kwargs(cat),
    )
    assert out["category"] == cat
    assert _repo_cell(db)["categories"][cat]["state"] == "clean_at_sha"


def test_the_rest_ingest_accepts_a_config_record_with_sub_results(client, auth):
    key = client.post("/api/api-keys", json={"name": "cfg"}, headers=auth).json()["plaintext"]
    r = client.post("/api/platform/stack/scans", json={
        "project_id": "core", "scanner_id": "checkov", "path": ".", "scanned_sha": "h1",
        "findings": [{"severity": "high", "summary": "TLS off", "sub_result": "encryption"}],
        "sub_results": ALL_CLEAN,
    }, headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    assert r.json()["category"] == "config"
    assert r.json()["sub_results"]["encryption"]["state"] == "has_findings"


# ── A config record with findings in encryption only ──────────────────────────────────────

def test_config_findings_in_encryption_only_read_findings_there_and_clean_elsewhere(db):
    out = scans_svc.record_scan(
        db, project_id="core", scanner_id="checkov", path=".", scanned_sha="h1",
        findings=[
            {"severity": "high", "summary": "listener TLS disabled", "sub_result": "encryption"},
            {"severity": "low", "summary": "storage encryption not declared",
             "sub_result": "encryption"},
        ],
        sub_results=ALL_CLEAN,
    )
    for subs in (out["sub_results"], _repo_cell(db)["categories"]["config"]["sub_results"]):
        assert subs["encryption"]["state"] == "has_findings"
        assert subs["encryption"]["findings"] == 2
        assert subs["encryption"]["counts"]["high"] == 1
        assert subs["encryption"]["counts"]["low"] == 1
        assert subs["settings"]["state"] == "clean_at_sha"
        assert subs["settings"]["findings"] == 0
        assert subs["logging"]["state"] == "clean_at_sha"
        assert subs["logging"]["findings"] == 0
    assert _repo_cell(db)["categories"]["config"]["state"] == "has_findings"


def test_a_config_sub_result_not_read_is_never_clean(db):
    out = scans_svc.record_scan(
        db, project_id="core", scanner_id="checkov", path=".", scanned_sha="h1",
        findings=[], sub_results={"settings": "complete"},
    )
    assert out["clean"] is False
    assert out["result"] == "incomplete"
    cell = _repo_cell(db)["categories"]["config"]
    assert cell["state"] == "incomplete"
    assert cell["sub_results"]["settings"]["state"] == "clean_at_sha"
    assert cell["sub_results"]["encryption"]["state"] == "not_read"
    assert cell["sub_results"]["logging"]["state"] == "not_read"


def test_a_config_record_claiming_complete_without_its_sub_results_is_refused(db):
    with pytest.raises(ValueError, match="not read is never clean"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id="checkov", path=".", scanned_sha="h1",
            findings=[], result="complete",
        )


def test_config_with_no_recognised_file_is_not_applicable_in_all_three(db):
    out = scans_svc.record_scan(
        db, project_id="core", scanner_id="checkov", path=".", scanned_sha="h1",
        findings=[], result="not_applicable",
    )
    assert out["clean"] is False
    cell = _repo_cell(db)["categories"]["config"]
    assert cell["state"] == "not_applicable"
    assert {k: v["state"] for k, v in cell["sub_results"].items()} == {
        "settings": "not_applicable", "encryption": "not_applicable",
        "logging": "not_applicable",
    }


def test_a_config_finding_must_name_its_sub_result(db):
    with pytest.raises(ValueError, match="sub_result"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id="checkov", path=".", scanned_sha="h1",
            findings=[{"severity": "high", "summary": "TLS off"}], sub_results=ALL_CLEAN,
        )


# ── A record from an unknown scanner id with no category is refused ───────────────────────

def test_an_unknown_scanner_with_no_category_is_refused_and_nothing_is_stored(db):
    from app.models import CodeScan

    before = db.query(CodeScan).count()
    with pytest.raises(ValueError, match="category is required"):
        scans_svc.record_scan(
            db, project_id="core", scanner_id="my-secret-sniffer", path=".",
            scanned_sha="h1", findings=[], result="complete",
        )
    assert db.query(CodeScan).count() == before
    assert _repo_cell(db)["categories"]["secrets"]["state"] == "never_scanned"


# ── scans_due names the repo cell for the new categories ──────────────────────────────────

def _due_repo(db, cat, head_sha="h1"):
    out = scans_svc.scans_due(db, "core", head_sha=head_sha)
    return [d for d in out["due"]
            if d["category"] == cat and d["component"] == "repo" and d["path"] == "."]


@pytest.mark.parametrize("cat", NEW_CATEGORIES)
def test_scans_due_names_a_never_scanned_new_category(db, cat):
    due = _due_repo(db, cat)
    assert [d["state"] for d in due] == ["never_scanned"]


@pytest.mark.parametrize("cat", NEW_CATEGORIES)
def test_scans_due_names_a_stale_new_category(db, cat):
    scans_svc.record_scan(
        db, project_id="core", scanner_id=f"my-own-{cat}-tool", category=cat,
        path=".", scanned_sha="h0", findings=[], **_clean_kwargs(cat),
    )
    due = _due_repo(db, cat, head_sha="h1")
    assert [d["state"] for d in due] == ["stale"]
    assert due[0]["scanned_sha"] == "h0"


@pytest.mark.parametrize("cat", NEW_CATEGORIES)
def test_scans_due_does_not_name_a_not_applicable_new_category(db, cat):
    scans_svc.record_scan(
        db, project_id="core", scanner_id=f"my-own-{cat}-tool", category=cat,
        path=".", scanned_sha="h1", findings=[], result="not_applicable",
    )
    assert _due_repo(db, cat, head_sha="h1") == []


# ── A complete secrets record carries its scan state (GRPH-3185, P152 S2) ─────────────────

STATE = {"tool": "gitleaks", "version": "8.21.2", "rules_hash": "r1", "last_commit": "h1"}


def _mcp(client, headers, name, arguments, call_id=1):
    r = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": call_id, "method": "tools/call",
        "params": {"name": name, "arguments": {**arguments, "project_id": "core"}},
    }, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_secrets_scan_state_round_trips_through_record_scan_and_scan_status(client, auth):
    key = client.post("/api/api-keys", json={"name": "sec"}, headers=auth).json()["plaintext"]
    headers = {"X-API-Key": key}
    out = _mcp(client, headers, "record_scan", {
        "scanner_id": "gitleaks", "path": ".", "scanned_sha": "h1", "result": "complete",
        "findings": [], "scan_state": STATE,
    })
    assert "error" not in out, out
    st = _mcp(client, headers, "scan_status", {"path": ".", "scanner_id": "gitleaks",
                                               "head_sha": "h1"}, call_id=2)
    row = st["result"]["structuredContent"]["scans"][0]
    assert row["scan_state"] == STATE
    assert row["state"] == "clean_at_sha"


def test_a_secrets_row_with_no_state_reads_none(db):
    scans_svc.record_scan(db, project_id="core", scanner_id="gitleaks", path=".",
                          scanned_sha="h1", result="complete")
    row = scans_svc.scan_status(db, "core", path=".", head_sha="h1")["scans"][0]
    assert row["scan_state"] is None


def test_the_rest_ingest_stores_a_secrets_scan_state(client, auth, db):
    key = client.post("/api/api-keys", json={"name": "sec2"}, headers=auth).json()["plaintext"]
    r = client.post("/api/platform/stack/scans", json={
        "project_id": "core", "scanner_id": "gitleaks", "path": ".", "scanned_sha": "h1",
        "result": "complete", "scan_state": STATE,
    }, headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    row = scans_svc.scan_status(db, "core", path=".", head_sha="h1")["scans"][0]
    assert row["scan_state"] == STATE


@pytest.mark.parametrize("kwargs, words", [
    ({"scanner_id": "branch-protection", "result": "complete"}, "only for the secrets category"),
    ({"scanner_id": "gitleaks", "result": "tool_missing"}, "only for a complete secrets run"),
    ({"scanner_id": "gitleaks", "result": "complete",
      "scan_state": {**STATE, "last_commit": "older"}}, "must be the scanned_sha"),
    ({"scanner_id": "gitleaks", "result": "complete",
      "scan_state": {**STATE, "rules_hash": ""}}, "rules_hash is empty"),
    ({"scanner_id": "gitleaks", "result": "complete",
      "scan_state": {"tool": "gitleaks"}}, "naming exactly"),
])
def test_a_scan_state_that_does_not_describe_a_complete_secrets_run_is_refused(db, kwargs, words):
    kwargs = {"scan_state": STATE, **kwargs}
    with pytest.raises(ValueError, match=words):
        scans_svc.record_scan(db, project_id="core", path=".", scanned_sha="h1", **kwargs)
    assert scans_svc.scan_status(db, "core", path=".", head_sha="h1")["scans"] == []


# ── GRPH-3187 (P152 S2): the config scanner's record says how many files it read ──────────

def test_the_config_scanners_record_for_no_recognised_file_stores_zero_files_read(client, auth):
    key = client.post("/api/api-keys", json={"name": "cfg0"}, headers=auth).json()["plaintext"]
    headers = {"X-API-Key": key}
    # The payload `gban scan` sends when checkov recognised no file (cli/src/gban/scan_config.py).
    out = _mcp(client, headers, "record_scan", {
        "scanner_id": "checkov", "path": ".", "scanned_sha": "h1", "category": "config",
        "result": "not_applicable", "findings": [], "note": "0 file(s) read",
        "sub_results": {"settings": "not_applicable", "encryption": "not_applicable",
                        "logging": "not_applicable", "files_read": 0},
    })
    assert "error" not in out, out
    st = _mcp(client, headers, "scan_status", {"path": ".", "scanner_id": "checkov",
                                               "head_sha": "h1"}, call_id=2)
    row = st["result"]["structuredContent"]["scans"][0]
    assert row["files_read"] == 0 and row["result"] == "not_applicable"
    assert {k: v["state"] for k, v in row["sub_results"].items()} == {
        "settings": "not_applicable", "encryption": "not_applicable",
        "logging": "not_applicable"}


def test_a_config_record_with_findings_keeps_its_files_read_on_the_cell(db):
    out = scans_svc.record_scan(
        db, project_id="core", scanner_id="checkov", path=".", scanned_sha="h1",
        findings=[{"severity": "low", "summary": "CKV_T_2 not declared: storage encryption",
                   "sub_result": "encryption", "path": "infra/bucket.tf"}],
        sub_results={"settings": "complete", "encryption": "complete",
                     "logging": "not_applicable", "files_read": 3},
    )
    assert out["files_read"] == 3 and out["result"] == "complete"
    cell = _repo_cell(db)["categories"]["config"]
    assert cell["files_read"] == 3
    assert set(cell["sub_results"]) == {"settings", "encryption", "logging"}
    assert cell["sub_results"]["encryption"]["state"] == "has_findings"
    assert cell["sub_results"]["logging"]["state"] == "not_applicable"


def test_a_config_record_that_does_not_say_reads_files_read_none_not_zero(db):
    scans_svc.record_scan(db, project_id="core", scanner_id="checkov", path=".",
                          scanned_sha="h1", sub_results=ALL_CLEAN)
    row = scans_svc.scan_status(db, "core", path=".", head_sha="h1")["scans"][0]
    assert row["files_read"] is None
    assert _repo_cell(db)["categories"]["config"]["files_read"] is None


@pytest.mark.parametrize("bad", [-1, True, "3", 1.5])
def test_a_files_read_that_is_not_a_count_is_refused_and_nothing_is_stored(db, bad):
    with pytest.raises(ValueError, match="files_read"):
        scans_svc.record_scan(db, project_id="core", scanner_id="checkov", path=".",
                              scanned_sha="h1", sub_results={**ALL_CLEAN, "files_read": bad})
    assert scans_svc.scan_status(db, "core", path=".", head_sha="h1")["scans"] == []
