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
    return {"sub_results": ALL_CLEAN} if cat == "config" else {"result": "complete"}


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
