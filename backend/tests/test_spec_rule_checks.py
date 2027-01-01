"""GRPH-3462 (GRPH-P160 S5): rules with a check."""
from __future__ import annotations

from app.services import scans as scans_svc
from app.services import spec_evidence as ev
from app.services import stack as stack_svc
from tests.test_documents import (  # noqa: F401 — fixtures and builders shared with that module
    _accept, _idea, db, pid)
from tests.test_spec_match import _map

DIAGRAM = "%% type: architecture\nflowchart LR\nweb[Web]\n"


def _spec(db, pid, rules):
    body = "## Design\n```mermaid\n" + DIAGRAM + "\n```\nbuilt\n\n## Rules\n" + rules
    _idea(db, pid, body, by="user:u1")
    _accept(db, pid, by="user:u2", slug="auth-flow")


def _one(db, pid):
    return ev.rule_checks(db, pid)["rules"][0]


def test_only_passes_then_fails_when_another_component_connects(db, pid, monkeypatch):
    _spec(db, pid, "- Only the API reads the database. [check: stack only api > db]\n")
    _map(monkeypatch)
    assert _one(db, pid)["status"] == "passing"
    _map(monkeypatch, edges=(("app:web", "app:api", "http"), ("app:api", "infra:db", "sql"),
                             ("app:web", "infra:db", "sql")))
    got = _one(db, pid)
    assert got["status"] == "failing" and "app:web" in got["reason"]


def test_no_fails_when_connected(db, pid, monkeypatch):
    _spec(db, pid, "- Web never reaches db. [check: stack no web > db]\n")
    _map(monkeypatch)
    assert _one(db, pid)["status"] == "passing"
    _map(monkeypatch, edges=(("app:web", "infra:db", "sql"),))
    assert _one(db, pid)["status"] == "failing"


def test_stale_map_is_stale_never_passing(db, pid, monkeypatch):
    _spec(db, pid, "- x [check: stack only api > db]\n")
    _map(monkeypatch, freshness="stale")
    assert _one(db, pid)["status"] == "stale"
    _map(monkeypatch, freshness="unmapped")
    assert _one(db, pid)["status"] == "stale"


def test_no_check_and_unreadable_check_are_unchecked(db, pid, monkeypatch):
    _spec(db, pid, "- plain rule\n- bad [check: wat]\n- worse [check: stack only api]\n")
    _map(monkeypatch)
    got = ev.rule_checks(db, pid)
    assert [r["status"] for r in got["rules"]] == ["unchecked"] * 3
    assert got["counts"]["unchecked"] == 3


def test_rule_check_needs_enforce(db, pid, monkeypatch):
    from app.services import rules as rules_svc
    _spec(db, pid, "- r [check: rule review.x]\n")
    for level, want in (("enforce", "passing"), ("observe", "failing")):
        monkeypatch.setattr(rules_svc, "levels_in_force", lambda *_a, l=level: {"review.x": l})
        got = _one(db, pid)
        assert got["status"] == want
    assert "at observe, not enforced" in got["reason"]
    monkeypatch.setattr(rules_svc, "levels_in_force", lambda *_a: {})
    assert _one(db, pid)["status"] == "failing"


def test_scan_never_run_is_stale(db, pid, monkeypatch):
    _spec(db, pid, "- No secret is committed. [check: scan secrets]\n")
    assert _one(db, pid)["status"] == "stale"


def test_scan_behind_head_with_findings_is_stale(db, pid, monkeypatch):
    """S5 / D5: a scan behind the head is stale, even when the old run had findings."""
    _spec(db, pid, "- No secret is committed. [check: scan secrets]\n")
    monkeypatch.setattr(stack_svc, "project_head_sha", lambda *_a, **_k: "headhead")
    scans_svc.record_scan(
        db, project_id=pid, scanner_id="gitleaks", path=".", scanned_sha="oldoldold",
        findings=[{"severity": "high", "summary": "leaked key", "path": ".env"}],
        result="complete",
    )
    got = _one(db, pid)
    assert got["status"] == "stale"
    assert got["status"] != "failing"


def test_scan_at_head_with_findings_is_failing(db, pid, monkeypatch):
    _spec(db, pid, "- No secret is committed. [check: scan secrets]\n")
    monkeypatch.setattr(stack_svc, "project_head_sha", lambda *_a, **_k: "headhead")
    scans_svc.record_scan(
        db, project_id=pid, scanner_id="gitleaks", path=".", scanned_sha="headhead",
        findings=[{"severity": "high", "summary": "leaked key", "path": ".env"}],
        result="complete",
    )
    assert _one(db, pid)["status"] == "failing"
