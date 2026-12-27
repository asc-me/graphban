"""GRPH-3181 (GRPH-P155 S1) — the stack report document: states and counts, no finding text."""
from __future__ import annotations

import json

import pytest

from app.services import scans as scans_svc
from app.services import stack_publish as pub
from tests.scan_topology_fixtures import seed_core_topology


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        seed_core_topology(s)
        yield s
    finally:
        s.close()


# A copy of the console's validation (graphban-control server/src/stack-routes.ts
# `validateStackReport`, read 2026-12-26). Returns the refusal detail, or None when accepted.
_CONSOLE_STATES = {"has_findings", "clean_at_sha", "never_scanned", "stale"}


def _console_validate(body) -> str | None:
    if not isinstance(body, dict):
        return "body must be an object"
    topo, health = body.get("topology"), body.get("health")
    if not isinstance(topo, dict):
        return "topology is required"
    if not isinstance(health, dict):
        return "health is required"
    for field in ("hosts", "nodes", "edges", "empties"):
        if not isinstance(topo.get(field), list):
            return f"topology.{field} must be an array"
    if topo.get("generated_at") is not None and not isinstance(topo["generated_at"], str):
        return "topology.generated_at must be a string or null"
    for node in topo["nodes"]:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str) \
                or not isinstance(node.get("label"), str):
            return "each topology node needs a string id and label"
    for edge in topo["edges"]:
        if not isinstance(edge, dict) or not isinstance(edge.get("from"), str) \
                or not isinstance(edge.get("to"), str):
            return "each topology edge needs string from and to"
    for host in topo["hosts"]:
        if not isinstance(host, dict) or not isinstance(host.get("id"), str):
            return "each topology host needs a string id"
    if not isinstance(health.get("components"), list):
        return "health.components must be an array"
    if health.get("generated_at") is not None and not isinstance(health["generated_at"], str):
        return "health.generated_at must be a string or null"
    for comp in health["components"]:
        if not isinstance(comp, dict) or not isinstance(comp.get("id"), str) \
                or not isinstance(comp.get("path"), str) or not isinstance(comp.get("categories"), dict):
            return "each health component needs id, path and categories"
        for name, cat in comp["categories"].items():
            state = cat.get("state") if isinstance(cat, dict) else None
            if not isinstance(state, str) or state not in _CONSOLE_STATES:
                return f"category {comp['id']}.{name} has state {state}"
            if isinstance(cat, dict) and "findings" in cat and not isinstance(cat["findings"], list):
                return f"findings on {comp['id']}.{name} must be an array"
    return None


def _comp(doc, cid):
    return next(c for c in doc["health"]["components"] if c["id"] == cid)


def _record(db, **kw):
    kw.setdefault("project_id", "core")
    kw.setdefault("scanned_sha", "h1")
    return scans_svc.record_scan(db, **kw)


def test_findings_send_states_and_counts_and_no_finding_text(db):
    markers = {
        "summary": "MARKER-SUMMARY-7f3a",
        "path": "backend/MARKER-PATH-91bc.py",
        "advisory_id": "MARKER-RULE-22de",
        "link_ref": "MARKER-LINK-0a11",
        "note": "MARKER-NOTE-5e5e",
        "reported_by": "MARKER-REPORTER-c0c0",
        "fixed_version": "MARKER-FIXED-4242",
    }
    _record(
        db, scanner_id="pip-audit", category="security", path="backend/pyproject.toml",
        note=markers["note"], reported_by=markers["reported_by"], result="complete",
        findings=[
            {"severity": "high", "summary": markers["summary"], "path": markers["path"],
             "advisory_id": markers["advisory_id"], "link_kind": "url",
             "link_ref": markers["link_ref"], "fixed_version": markers["fixed_version"]},
            {"severity": "critical", "summary": "second", "path": "backend/pyproject.toml"},
            {"severity": "low", "summary": "third", "path": "backend/pyproject.toml"},
        ],
    )
    _record(
        db, scanner_id="radon", category="refactor", path="backend/", result="complete",
        note=markers["note"], reported_by=markers["reported_by"],
        findings=[{"severity": "med", "summary": markers["summary"], "path": markers["path"]}],
    )
    doc = pub.build_report(db, "core", head_sha="h1")
    text = json.dumps(doc)
    for field, marker in markers.items():
        assert marker not in text, f"{field} leaked into the stack report"

    api = _comp(doc, "api")
    sec = api["categories"]["security"]
    assert sec == {
        "state": "has_findings", "scanned_sha": "h1", "scanned_at": sec["scanned_at"],
        "counts": {"crit": 1, "high": 1, "med": 0, "low": 1, "info": 0},
    }
    assert sec["scanned_at"]
    assert api["categories"]["refactor"]["counts"]["med"] == 1
    # A category with no findings carries zero counts.
    assert api["categories"]["stub"] == {
        "state": "never_scanned", "scanned_sha": None, "scanned_at": None,
        "counts": {"crit": 0, "high": 0, "med": 0, "low": 0, "info": 0},
    }
    assert "work" not in api["categories"]
    assert set(api) == {"id", "path", "head_sha", "categories"}
    assert api["path"] == "backend/" and api["head_sha"] == "h1"


def test_a_field_added_to_the_scan_health_is_not_sent(db, monkeypatch):
    real = scans_svc.component_health

    def padded(*a, **kw):
        out = real(*a, **kw)
        out["extra_top"] = "LEAK-TOP"
        for comp in out["components"]:
            comp["extra_comp"] = "LEAK-COMP"
            for cell in comp["categories"].values():
                cell["extra_field"] = "LEAK-CAT"
        return out

    monkeypatch.setattr(scans_svc, "component_health", padded)
    doc = pub.build_report(db, "core", head_sha="h1")
    text = json.dumps(doc)
    assert "LEAK-" not in text
    for comp in doc["health"]["components"]:
        assert set(comp) == set(pub.COMPONENT_FIELDS)
        for cat in comp["categories"].values():
            assert set(cat) == set(pub.CATEGORY_FIELDS)


@pytest.mark.parametrize("result", ["tool_missing", "incomplete", "not_applicable"])
def test_an_unaccepted_producer_result_leaves_the_category_out(db, result):
    _record(db, scanner_id="radon", category="refactor", path="fleet/", findings=[],
            result="complete")
    before = pub.build_report(db, "core", head_sha="h1")
    # The box stores an `incomplete` run only with the findings it did get.
    partial = [{"severity": "low", "summary": "x", "path": "backend/a.py"}]
    _record(db, scanner_id="radon", category="refactor", path="backend/",
            findings=partial if result == "incomplete" else [], result=result)
    after = pub.build_report(db, "core", head_sha="h1")
    assert "refactor" not in _comp(after, "api")["categories"]
    assert _console_validate(after) is None
    for b, a in zip(before["health"]["components"], after["health"]["components"]):
        assert b["id"] == a["id"]
        if b["id"] == "api":
            b = {**b, "categories": {k: v for k, v in b["categories"].items() if k != "refactor"}}
        assert a == b


@pytest.mark.parametrize("state", ["tool_missing", "incomplete", "not_applicable", "not_computable"])
def test_each_unaccepted_state_is_absent_and_changes_nothing_else(db, monkeypatch, state):
    before = pub.build_report(db, "core", head_sha="h1")
    real = scans_svc.component_health

    def forced(*a, **kw):
        out = real(*a, **kw)
        for comp in out["components"]:
            if comp["id"] == "api":
                comp["categories"]["tests"]["state"] = state
        return out

    monkeypatch.setattr(scans_svc, "component_health", forced)
    after = pub.build_report(db, "core", head_sha="h1")
    assert "tests" not in _comp(after, "api")["categories"]
    for b, a in zip(before["health"]["components"], after["health"]["components"]):
        if b["id"] == "api":
            b = {**b, "categories": {k: v for k, v in b["categories"].items() if k != "tests"}}
        assert a == b


def test_coverage_without_a_code_graph_is_left_out(db):
    from app.models import CodeNode

    db.query(CodeNode).filter(CodeNode.project_id == "core").delete()
    db.commit()
    doc = pub.build_report(db, "core", head_sha="h1")
    assert all("coverage" not in c["categories"] for c in doc["health"]["components"])
    assert "__coverage__" not in json.dumps(doc)


def test_clean_directory_and_lockfile_findings_read_has_findings(db):
    _record(db, scanner_id="pip-audit", category="security", path="backend/", findings=[],
            result="complete")
    _record(db, scanner_id="pip-audit", category="security", path="backend/pyproject.toml",
            result="complete",
            findings=[{"severity": "high", "summary": "x", "path": "backend/pyproject.toml"}])
    doc = pub.build_report(db, "core", head_sha="h1")
    sec = _comp(doc, "api")["categories"]["security"]
    assert sec["state"] == "has_findings"
    assert sec["counts"]["high"] == 1
    # The lockfile is folded into its component, not sent as its own entry.
    ids = [c["id"] for c in doc["health"]["components"]]
    assert "api-pyproject" not in ids and "sec:api-pyproject" not in ids
    assert ids == [n["id"] for n in doc["topology"]["nodes"]]


def test_clean_directory_and_incomplete_lockfile_has_no_security_entry(db):
    _record(db, scanner_id="pip-audit", category="security", path="backend/", findings=[],
            result="complete")
    _record(db, scanner_id="pip-audit", category="security", path="backend/pyproject.toml",
            result="incomplete",
            findings=[{"severity": "high", "summary": "x", "path": "backend/pyproject.toml"}])
    doc = pub.build_report(db, "core", head_sha="h1")
    assert "security" not in _comp(doc, "api")["categories"]


def test_no_posted_topology_sends_no_report(db):
    from app.models import AppTopology

    db.query(AppTopology).filter(AppTopology.project_id == "core").delete()
    db.commit()
    assert pub.build_report(db, "core", head_sha="h1") is None


def test_unreadable_topology_sends_no_report(db, monkeypatch):
    from app.services import stack as stack_svc

    monkeypatch.setattr(stack_svc, "_load_app_record", lambda *_a, **_k: (None, True))
    assert pub.build_report(db, "core", head_sha="h1") is None


def test_lockfile_outside_every_component_keeps_its_own_entry(db):
    from app.models import AppTopology

    row = db.get(AppTopology, "core")
    row.components = list(row.components) + [{
        "id": "tools-lock", "dir": "tools/uv.lock", "label": "tools/uv.lock",
        "provenance": {"file": "tools/uv.lock", "rule": "lockfile", "line": 1},
    }]
    db.commit()
    _record(db, scanner_id="pip-audit", category="security", path="tools/uv.lock",
            result="complete",
            findings=[{"severity": "low", "summary": "x", "path": "tools/uv.lock"}])
    doc = pub.build_report(db, "core", head_sha="h1")
    own = _comp(doc, "tools-lock")
    assert own["path"] == "tools/uv.lock"
    assert own["categories"] == {"security": own["categories"]["security"]}
    assert own["categories"]["security"]["state"] == "has_findings"
    node = next(n for n in doc["topology"]["nodes"] if n["id"] == "tools-lock")
    assert node == {"id": "tools-lock", "label": "tools/uv.lock", "kind": "deployable"}


def test_topology_lists_the_components_as_deployables(db):
    doc = pub.build_report(db, "core", head_sha="h1")
    topo = doc["topology"]
    assert topo["hosts"] == [] and topo["edges"] == [] and topo["empties"] == []
    assert {n["id"]: n["label"] for n in topo["nodes"]} == {
        "web": "Web", "api": "API", "fleet": "Fleet", "cli": "CLI",
    }
    assert all(n["kind"] == "deployable" for n in topo["nodes"])


def test_every_accepted_state_passes_the_console_validation(db):
    _record(db, scanner_id="pip-audit", category="security", path="backend/pyproject.toml",
            result="complete",
            findings=[{"severity": "high", "summary": "x", "path": "backend/pyproject.toml"}])
    _record(db, scanner_id="radon", category="refactor", path="backend/", findings=[],
            result="complete")
    _record(db, scanner_id="stubscan", category="stub", path="backend/", findings=[],
            result="complete", scanned_sha="old")
    doc = pub.build_report(db, "core", head_sha="h1")
    seen = {cat["state"] for c in doc["health"]["components"] for cat in c["categories"].values()}
    assert seen == _CONSOLE_STATES
    assert _console_validate(doc) is None
    assert _console_validate(json.loads(json.dumps(doc))) is None
    # The copy is not vacuous: the box's own unaccepted states are refused.
    bad = json.loads(json.dumps(doc))
    bad["health"]["components"][0]["categories"]["security"] = {"state": "incomplete"}
    assert _console_validate(bad) is not None
