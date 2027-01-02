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


# ---- S2: sent on the normal sync (GRPH-3182) ---------------------------------------------

_CONSOLE = "https://console.example"
_ALL_SCAN_CAPS = ("scan_secrets", "scan_inventory", "scan_config", "scan_branch_protection")


class _FakeConsole:
    """Fakes `httpx.post`. The stack route answers `stack`, a (status, json) or exception, or
    a callable of the header's cloud project; every other route answers 200 `{}`."""

    def __init__(self):
        self.stack = (200, {"ok": True})
        self.sent: list[tuple[str, dict, int]] = []
        self.other: list[str] = []
        self.boxes: list[dict] = []
        self.box = (200, {"record": "box_push", "capabilities": list(_ALL_SCAN_CAPS)})
        self.box_requests: list[tuple[str, dict]] = []  # each box push's url and headers
        self.paths: list[str] = []  # every request, in the order it was made
        # What the token reaches, under the console's own names (not the box's).
        self.projects = [{"id": "c1", "tag": "CC", "name": "Console Core"},
                         {"id": "c2", "tag": "CS", "name": "Console Side"},
                         {"id": "c9", "tag": "CN", "name": "Never Linked"}]
        self.projects_status = 200
        self.config: dict = {}

    def get(self, url, headers=None, timeout=None, **kw):
        import httpx

        req = httpx.Request("GET", url)
        if url.endswith("/api/sync/projects"):
            return httpx.Response(self.projects_status, json={"projects": self.projects}, request=req)
        return httpx.Response(200, json=self.config, request=req)

    def post(self, url, json=None, content=None, headers=None, timeout=None, **kw):
        import httpx

        req = httpx.Request("POST", url)
        self.paths.append(req.url.path)
        if url.endswith("/api/sync/box-push"):
            self.boxes.append(json)
            self.box_requests.append((url, dict(headers or {})))
            if isinstance(self.box, Exception):
                raise self.box
            code, body = self.box
            return httpx.Response(code, json=body, request=req)
        if not url.endswith(pub.STACK_PATH):
            self.other.append(url)
            return httpx.Response(200, json={}, request=req)
        cloud = (headers or {}).get("X-Cloud-Project", "")
        self.sent.append((cloud, _json_loads(content), len(content)))
        answer = self.stack(cloud) if callable(self.stack) else self.stack
        if isinstance(answer, Exception):
            raise answer
        code, body = answer
        return httpx.Response(code, json=body, request=req)


def _json_loads(raw):
    return json.loads(raw.decode("utf-8")) if isinstance(raw, (bytes, bytearray)) else raw


@pytest.fixture()
def console(monkeypatch):
    import httpx

    f = _FakeConsole()
    monkeypatch.setattr(httpx, "post", f.post)
    monkeypatch.setattr(httpx, "get", f.get)
    return f


@pytest.fixture()
def mapped(db):
    """A signed-in deployment with `core` and `side` mapped, each with a posted topology."""
    from app.models import AppTopology, Project, SyncLink, SyncProject
    from app.security import secrets

    db.add(Project(id="side", name="Side", tag="SIDE"))
    db.flush()
    core = db.get(AppTopology, "core")
    db.add(AppTopology(project_id="side", **{
        k: getattr(core, k) for k in (
            "producer_id", "producer_version", "mapped_sha", "mapped_at", "previous_mapped_sha",
            "posted_by", "components", "infrastructure", "external_services", "unresolved",
            "edges")}))
    link = db.get(SyncLink, "instance") or SyncLink(id="instance")
    link.console_url = link.cloud_url = _CONSOLE
    link.token_enc = secrets.encrypt("gb_dep_tokensecretTOKENSECRET")
    db.add(link)
    db.add(SyncProject(local_project_id="core", cloud_project_id="c1"))
    db.add(SyncProject(local_project_id="side", cloud_project_id="c2"))
    db.commit()
    return db


def _sync(db):
    from app.services import code_sync

    return {r["project_id"]: r for r in code_sync.push_mapped(db)}


def test_a_sync_sends_one_report_per_mapped_project_with_its_own_header(mapped, console):
    out = _sync(mapped)
    assert sorted(c for c, _, _ in console.sent) == ["c1", "c2"]
    assert all(_console_validate(body) is None for _, body, _ in console.sent)
    assert out["core"]["stack"]["status"] == "sent"
    assert out["side"]["stack"]["status"] == "sent"
    # After the other per-project pushes in the sync.
    assert console.other and all("/api/sync/code-graph" in u for u in console.other)


def test_a_second_sync_with_nothing_changed_sends_again(mapped, console):
    _sync(mapped)
    _sync(mapped)
    assert [c for c, _, _ in console.sent].count("c1") == 2


@pytest.mark.parametrize("failure,status", [
    ((403, {"reason": "no_grant"}), "refused"),
    ((503, {}), "unknown"),
])
def test_a_failed_stack_push_never_fails_the_rest_of_the_sync(mapped, console, failure, status):
    import httpx

    console.stack = lambda cloud: failure if cloud == "c1" else (200, {})
    out = _sync(mapped)
    assert out["core"]["status"] == "done" and out["side"]["status"] == "done"
    assert out["core"]["stack"]["status"] == status
    assert out["core"]["stack"]["project_id"] == "core" and out["core"]["stack"]["reason"]
    assert out["side"]["stack"]["status"] == "sent"
    console.stack = httpx.ConnectError("down")
    out = _sync(mapped)
    assert out["core"]["stack"]["status"] == "unknown"
    assert "could not reach" in out["core"]["stack"]["reason"]
    console.stack = (200, {})
    assert _sync(mapped)["core"]["stack"]["status"] == "sent"


def test_a_404_is_not_served_and_the_sync_reads_successful(mapped, console):
    console.stack = (404, {"error": "not found"})
    out = _sync(mapped)
    assert {r["status"] for r in out.values()} == {"done"}
    assert out["core"]["stack"] == {"project_id": "core", "status": "not_served"}


def test_a_report_over_one_mib_is_not_sent_and_says_too_large(mapped, console, monkeypatch):
    real = pub.build_report

    def huge(db, project_id, **kw):
        doc = real(db, project_id, **kw)
        doc["health"]["components"][0]["path"] = "x" * pub.MAX_BYTES
        return doc

    monkeypatch.setattr(pub, "build_report", huge)
    out = _sync(mapped)
    assert console.sent == []
    assert out["core"]["stack"]["status"] == "too_large"
    assert out["core"]["stack"]["bytes"] > pub.MAX_BYTES
    assert out["core"]["status"] == "done"


def test_the_switch_is_on_untouched_and_off_sends_nothing(mapped, console):
    from app.models import Project

    assert mapped.get(Project, "core").publish_stack_health is True
    mapped.get(Project, "side").publish_stack_health = False
    mapped.commit()
    out = _sync(mapped)
    assert [c for c, _, _ in console.sent] == ["c1"]
    assert out["side"]["stack"]["status"] == "off"


def test_an_unlinked_box_sends_nothing(db):
    from app.services import box_push

    assert box_push.publish_enabled(db, "core", "stack_health") is False


def test_a_project_with_its_graph_kept_local_still_sends(mapped, console):
    from app.models import PlatformConfig

    cfg = mapped.get(PlatformConfig, "core") or PlatformConfig(project_id="core")
    cfg.sync_graph = False
    mapped.add(cfg)
    mapped.commit()
    out = _sync(mapped)
    assert "c1" in [c for c, _, _ in console.sent]
    assert out["core"]["stack"]["status"] == "sent"


def test_a_sync_key_box_sends_from_the_sync_tail(db, console, monkeypatch):
    from app.models import SyncLink
    from app.security import secrets
    from app.services import code_sync

    link = db.get(SyncLink, "instance") or SyncLink(id="instance")
    link.cloud_url = _CONSOLE
    link.api_key_enc = secrets.encrypt("gb_key")
    link.token_enc = ""
    db.add(link)
    db.commit()
    out = code_sync._sync_tail(db, _CONSOLE, "gb_key", project_id="core")
    assert out["stack"] == [{"project_id": "core", "status": "sent"}]
    assert len(console.sent) == 1 and console.sent[0][0] == ""


def test_the_switch_is_not_in_the_box_push_publishing_object(mapped):
    from app.models import Project
    from app.services import box_push

    assert set(box_push._publishing(mapped.get(Project, "core"))) == {"specs", "item_digests"}


# ---- GRPH-P152 S3 (GRPH-3163): the repository-wide categories ----------------------------

_ALL_CLEAN = {"settings": "complete", "encryption": "complete", "logging": "complete"}
_ZERO = {"crit": 0, "high": 0, "med": 0, "low": 0, "info": 0}


@pytest.fixture(autouse=True)
def _fresh_receipt():
    from app.services import box_push

    box_push.reset_refusal()
    yield
    box_push.reset_refusal()


def _receipt(caps, db):
    """Feed the box a box-push receipt listing `caps`, as `push_box_view` does."""
    from app.services import box_push

    class R:
        def json(self):
            return {"record": "box_push", "capabilities": list(caps)}

    box_push._read_receipt(R(), db)


def _record_repo_categories(db):
    """One record for each new category on the repository root cell, with finding text."""
    _record(db, scanner_id="gitleaks", category="secrets", path=".", result="complete",
            findings=[{"severity": "crit", "summary": "MARKER-SECRET-aws-key",
                       "path": "deploy/MARKER-SECRET-PATH.env", "advisory_id": "MARKER-RULE"}])
    _record(db, scanner_id="syft", category="inventory", path=".", result="tool_missing")
    _record(db, scanner_id="checkov", category="config", path=".", sub_results=_ALL_CLEAN,
            findings=[{"severity": "high", "summary": "MARKER-CONFIG-tls-off",
                       "sub_result": "encryption"}])
    _record(db, scanner_id="branch-protection", category="branch_protection", path=".",
            result="not_applicable")


def _repo(doc):
    return doc["health"].get("repository")


def test_a_box_sends_only_the_category_whose_capability_it_has_seen(db):
    _record_repo_categories(db)
    _receipt(["scan_secrets"], db)
    doc = pub.build_report(db, "core", head_sha="h1")
    repo = _repo(doc)
    assert set(repo) == {"head_sha", "categories"}
    assert set(repo["categories"]) == {"secrets"}
    sec = repo["categories"]["secrets"]
    assert sec == {"state": "has_findings", "scanned_sha": "h1",
                   "scanned_at": sec["scanned_at"], "counts": {**_ZERO, "crit": 1}}
    assert sec["scanned_at"]
    assert "MARKER" not in json.dumps(doc)


def test_a_box_that_has_seen_no_capability_sends_no_repository_and_is_accepted(
        mapped, console):
    _record_repo_categories(mapped)
    _receipt(["box_build"], mapped)  # a receipt, just not one naming any scan category
    out = _sync(mapped)
    assert out["core"]["stack"]["status"] == "sent"
    body = next(b for c, b, _ in console.sent if c == "c1")
    assert "repository" not in body["health"]
    assert _console_validate(body) is None


def test_each_advertised_category_is_sent_as_it_is_and_one_with_no_record_is_omitted(db):
    _record(db, scanner_id="syft", category="inventory", path=".", result="tool_missing")
    _record(db, scanner_id="checkov", category="config", path=".", sub_results=_ALL_CLEAN,
            findings=[{"severity": "high", "summary": "MARKER-CONFIG-tls-off",
                       "sub_result": "encryption"}])
    _record(db, scanner_id="branch-protection", category="branch_protection", path=".",
            result="not_applicable")
    _receipt(["scan_secrets", "scan_inventory", "scan_config", "scan_branch_protection"], db)
    repo = _repo(pub.build_report(db, "core", head_sha="h1"))
    cats = repo["categories"]
    # No secrets record: omitted, never null.
    assert set(cats) == {"inventory", "config", "branch_protection"}
    assert cats["inventory"]["state"] == "tool_missing"
    # Inventory counts are its two totals, never counts by severity (GRPH-3186).
    assert "counts" not in cats["inventory"]
    assert cats["branch_protection"]["state"] == "not_applicable"
    cfg = cats["config"]
    assert set(cfg) == {"scanned_sha", "scanned_at", "sub_results"}
    assert cfg["scanned_sha"] == "h1" and cfg["scanned_at"]
    assert cfg["sub_results"] == {
        "settings": {"state": "clean_at_sha", "counts": _ZERO},
        "encryption": {"state": "has_findings", "counts": {**_ZERO, "high": 1}},
        "logging": {"state": "clean_at_sha", "counts": _ZERO},
    }
    assert repo["head_sha"] == "h1"


def test_an_unread_config_sub_result_is_sent_as_not_read_never_clean(db):
    _record(db, scanner_id="checkov", category="config", path=".",
            sub_results={"settings": "complete"})
    _receipt(["scan_config"], db)
    subs = _repo(pub.build_report(db, "core", head_sha="h1"))["categories"]["config"]["sub_results"]
    assert subs["settings"]["state"] == "clean_at_sha"
    assert subs["encryption"]["state"] == "not_read"
    assert subs["logging"]["state"] == "not_read"


def test_nothing_recorded_for_an_advertised_category_sends_no_repository(db):
    _receipt(["scan_secrets", "scan_inventory", "scan_config", "scan_branch_protection"], db)
    doc = pub.build_report(db, "core", head_sha="h1")
    assert doc is not None and "repository" not in doc["health"]


def test_the_new_categories_appear_only_in_health_repository(db):
    _record(db, scanner_id="pip-audit", category="security", path="backend/pyproject.toml",
            result="complete", findings=[{"severity": "high", "summary": "s"}])
    _record_repo_categories(db)
    without = pub.build_report(db, "core", head_sha="h1")
    _receipt(["scan_secrets", "scan_inventory", "scan_config", "scan_branch_protection"], db)
    with_ = pub.build_report(db, "core", head_sha="h1")
    assert set(_repo(with_)["categories"]) == set(pub.REPOSITORY_CATEGORIES)
    assert with_["health"]["components"] == without["health"]["components"]
    strip = lambda t: {k: v for k, v in t.items() if k != "generated_at"}  # noqa: E731
    assert strip(with_["topology"]) == strip(without["topology"])
    for comp in with_["health"]["components"]:
        assert not set(comp["categories"]) & set(pub.REPOSITORY_CATEGORIES)
    assert "repo" not in {n["id"] for n in with_["topology"]["nodes"]}
    assert _console_validate(with_) is None


def test_a_later_receipt_without_the_capability_stops_sending_it(db):
    _record_repo_categories(db)
    _receipt(["scan_secrets"], db)
    assert "secrets" in _repo(pub.build_report(db, "core", head_sha="h1"))["categories"]
    _receipt([], db)
    assert "repository" not in pub.build_report(db, "core", head_sha="h1")["health"]


# ---- GRPH-P152 S3 (GRPH-3164): the pushed body carries counts, never finding text --------

_LEAK_MARKERS = {
    "summary": "MARKER-LEAK-SUMMARY-3b1d",
    "path": "deploy/MARKER-LEAK-PATH-77aa.env",
    "advisory_id": "MARKER-LEAK-RULE-aws-access-key",
    "link_ref": "MARKER-LEAK-LINK-0f0f",
    "fixed_version": "MARKER-LEAK-FIXED-9c9c",
    "secret": "AKIAMARKERLEAKSECRET42",
    "note": "MARKER-LEAK-NOTE-1e1e",
    "reported_by": "MARKER-LEAK-REPORTER-d4d4",
}


def _finding(severity, **extra):
    m = _LEAK_MARKERS
    return {"severity": severity, "summary": f"{m['summary']} {m['secret']}", "path": m["path"],
            "advisory_id": m["advisory_id"], "link_kind": "url", "link_ref": m["link_ref"],
            "fixed_version": m["fixed_version"], "match": m["secret"], **extra}


def test_the_pushed_body_for_categories_with_findings_has_counts_and_no_finding_text(
        mapped, console):
    m = _LEAK_MARKERS
    common = {"path": ".", "note": m["note"], "reported_by": m["reported_by"]}
    _record(mapped, scanner_id="gitleaks", category="secrets", result="complete",
            findings=[_finding("crit"), _finding("crit"), _finding("high")], **common)
    # A complete inventory record brings its components; the box derives the findings
    # (GRPH-3186). The marker rides in the component's name and licence-less finding.
    _record(mapped, scanner_id="syft", category="inventory", inventory={"components": [
        {"type": "npm", "name": f"{m['summary']}-{m['secret']}", "version": "1",
         "licences": []},
        {"type": "pypi", "name": "ok", "version": "1", "licences": ["MIT"]}]}, **common)
    _record(mapped, scanner_id="checkov", category="config", sub_results=_ALL_CLEAN,
            findings=[_finding("high", sub_result="encryption"),
                      _finding("med", sub_result="logging")], **common)
    _record(mapped, scanner_id="branch-protection", category="branch_protection",
            result="complete", findings=[_finding("med")], **common)
    mapped.commit()
    _receipt(["scan_secrets", "scan_inventory", "scan_config", "scan_branch_protection"], mapped)

    out = _sync(mapped)
    assert out["core"]["stack"]["status"] == "sent"
    body = next(b for c, b, _ in console.sent if c == "c1")
    raw = json.dumps(body)
    for field, marker in m.items():
        assert marker not in raw, f"{field} leaked into the pushed stack report"
    assert "MARKER" not in raw

    cats = body["health"]["repository"]["categories"]
    assert set(cats) == set(pub.REPOSITORY_CATEGORIES)
    assert cats["secrets"] == {"state": "has_findings", "scanned_sha": "h1",
                               "scanned_at": cats["secrets"]["scanned_at"],
                               "counts": {**_ZERO, "crit": 2, "high": 1}}
    # Inventory carries its two totals only, never counts by severity (P152 decision 11).
    assert cats["inventory"]["counts"] == {"components": 2, "no_licence": 1}
    assert cats["branch_protection"]["counts"] == {**_ZERO, "med": 1}
    for cat in ("secrets", "inventory", "branch_protection"):
        assert set(cats[cat]) == set(pub.CATEGORY_FIELDS)
        assert cats[cat]["state"] == "has_findings" and cats[cat]["scanned_at"]
    cfg = cats["config"]
    assert set(cfg) == {"scanned_sha", "scanned_at", "sub_results"}
    subs = cfg["sub_results"]
    # The sync reads the live head, so a clean sub-result recorded at `h1` may read stale.
    assert subs["settings"]["state"] in ("clean_at_sha", "stale")
    assert subs["settings"]["counts"] == _ZERO
    assert subs["encryption"] == {"state": "has_findings", "counts": {**_ZERO, "high": 1}}
    assert subs["logging"] == {"state": "has_findings", "counts": {**_ZERO, "med": 1}}
    # Nothing but states, shas, times and integer counts: no string a finding could ride in.
    allowed_strings = set(pub.REPOSITORY_STATES) | {"h1", None}

    def walk(node, key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, str) and key != "scanned_at":
            assert node in allowed_strings, f"{key}={node!r} is not a state or a sha"
        else:
            assert node is None or isinstance(node, (int, str)), (key, node)

    walk(body["health"]["repository"])
    assert _console_validate(body) is None


# ---- the running sync sends it (GRPH-3193) -------------------------------------------------

def _due(db, minutes=0, state=None):
    from datetime import datetime, timedelta, timezone

    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    return pub.send_due(db, t0 + timedelta(minutes=minutes), state)


def test_the_running_sync_sends_one_report_with_the_projects_header(mapped, console):
    from app.models import Project

    mapped.get(Project, "side").publish_stack_health = False
    mapped.commit()
    out = _due(mapped, state=pub._Sent())
    assert [c for c, _, _ in console.sent] == ["c1"]
    assert [r["status"] for r in out] == ["sent"]
    assert console.other == []  # no code graph, spec or digest


def test_the_box_loop_pass_sends_it_without_a_command(mapped, console, monkeypatch):
    from app import main

    monkeypatch.setattr(pub, "_PROCESS", pub._Sent())
    monkeypatch.setattr(main, "_loop_session", lambda name: mapped)
    monkeypatch.setattr(mapped, "close", lambda: None)
    main._project_sync_flush_pass()
    assert sorted(c for c, _, _ in console.sent) == ["c1", "c2"]
    assert console.other == []


def test_unchanged_sends_nothing_until_an_hour_has_passed(mapped, console):
    st = pub._Sent()
    _due(mapped, 0, st)
    n = len(console.sent)
    _due(mapped, 1, st)
    assert len(console.sent) == n
    _due(mapped, 61, st)
    assert len(console.sent) == 2 * n


def test_a_changed_scan_record_sends_on_the_next_pass(mapped, console):
    st = pub._Sent()
    _due(mapped, 0, st)
    n = len(console.sent)
    _record(mapped, scanner_id="pip-audit", category="security", path="backend/pyproject.toml",
            result="complete", findings=[{"severity": "high", "summary": "x",
                                          "path": "backend/pyproject.toml"}])
    _due(mapped, 5, st)
    assert len(console.sent) > n


def test_a_switch_off_or_an_unlinked_box_sends_nothing(db, mapped, console):
    from app.models import Project, SyncLink

    for pid in ("core", "side"):
        mapped.get(Project, pid).publish_stack_health = False
    mapped.commit()
    assert _due(mapped, state=pub._Sent()) == [] and console.sent == []
    mapped.get(Project, "core").publish_stack_health = True
    mapped.delete(mapped.get(SyncLink, "instance"))
    mapped.commit()
    assert _due(mapped, state=pub._Sent()) == [] and console.sent == []


def test_a_failed_send_is_not_retried_within_five_minutes_or_retry_after(mapped, console, caplog,
                                                                          monkeypatch):
    import httpx

    st = pub._Sent()
    console.stack = lambda cloud: (503, {}) if cloud == "c1" else (200, {})
    with caplog.at_level("WARNING"):
        out = _due(mapped, 0, st)
    assert {r["project_id"]: r["status"] for r in out} == {"core": "unknown", "side": "sent"}
    assert any("core" in m and "not sent" in m for m in caplog.messages)
    n = len(console.sent)
    _due(mapped, 4, st)
    assert len(console.sent) == n
    _due(mapped, 6, st)
    assert [c for c, _, _ in console.sent].count("c1") == 2

    # A Retry-After longer than five minutes is the floor.
    orig = console.post

    def post(url, **kw):
        r = orig(url, **kw)
        if r.status_code == 429:
            r.headers["Retry-After"] = "900"
        return r

    monkeypatch.setattr(httpx, "post", post)
    console.stack = lambda cloud: (429, {})
    st2 = pub._Sent()
    _due(mapped, 0, st2)
    n = len(console.sent)
    _due(mapped, 10, st2)
    assert len(console.sent) == n
    _due(mapped, 16, st2)
    assert len(console.sent) > n


def test_the_running_sync_holds_no_transaction_while_it_posts(mapped, console, monkeypatch):
    """GRPH-2797: the loop's session is never `idle in transaction` during the request, and
    the body sent is the report the digest was taken from (one build per send)."""
    import httpx

    seen, builds = [], []
    orig_post, orig_build = console.post, pub.build_report

    def post(url, **kw):
        seen.append(mapped.in_transaction())
        return orig_post(url, **kw)

    def build(db, pid):
        builds.append(pid)
        return orig_build(db, pid)

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(pub, "build_report", build)
    st = pub._Sent()
    _due(mapped, 0, st)
    assert seen == [False, False]
    assert sorted(builds) == ["core", "side"]
    assert "gb_release_before_request" not in mapped.info  # the flag is put back


# ---- the running sync does not rebuild the report to see whether it changed (GRPH-3195) ----

def _count_builds(monkeypatch):
    builds: list[str] = []
    orig = pub.build_report

    def build(db, pid, **kw):
        builds.append(pid)
        return orig(db, pid, **kw)

    monkeypatch.setattr(pub, "build_report", build)
    return builds


def _new_scan(db):
    _record(db, scanner_id="pip-audit", category="security", path="backend/pyproject.toml",
            result="complete", findings=[{"severity": "high", "summary": "x",
                                          "path": "backend/pyproject.toml"}])


def test_unchanged_passes_build_nothing_and_stay_within_five_queries(mapped, console,
                                                                     monkeypatch):
    from sqlalchemy import event

    st = pub._Sent()
    _due(mapped, 0, st)
    builds = _count_builds(monkeypatch)
    statements: list[str] = []
    engine = mapped.get_bind()

    def count(conn, cursor, statement, *a):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        for i in range(100):
            _due(mapped, 1 + i * 0.01, st)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert builds == []
    assert not any("code_edges" in q or "FROM code_nodes" in q and "count(" not in q.lower()
                   for q in statements)
    # per pass: the link, the mappings and the advertised list once, then at most five per project
    assert len(statements) <= 100 * (3 + 2 * 5)


def test_a_new_scan_record_is_sent_after_five_minutes_and_ten_cause_one_build(
        mapped, console, monkeypatch):
    st = pub._Sent()
    _due(mapped, 0, st)
    n = len(console.sent)
    builds = _count_builds(monkeypatch)
    for _ in range(10):
        _new_scan(mapped)
    _due(mapped, 1, st)  # inside five minutes of the last build: nothing built
    assert builds == [] and len(console.sent) == n
    _due(mapped, 5, st)
    assert builds == ["core"]  # the new record is core's
    assert len(console.sent) > n
    m = len(console.sent)
    _due(mapped, 6, st)
    assert len(console.sent) == m and len(builds) == 1


def test_nothing_changed_builds_and_sends_again_an_hour_after_the_last_send(
        mapped, console, monkeypatch):
    st = pub._Sent()
    _due(mapped, 0, st)
    n = len(console.sent)
    builds = _count_builds(monkeypatch)
    _due(mapped, 59, st)
    assert builds == []
    _due(mapped, 60, st)
    assert sorted(builds) == ["core", "side"]
    assert len(console.sent) == 2 * n


@pytest.mark.parametrize("raw", ["inf", "nan", "-5", "10000000000", "-inf", "x"])
def test_an_unusable_retry_after_leaves_a_wait_of_five_minutes_to_an_hour(
        mapped, console, monkeypatch, raw):
    import httpx

    orig = console.post

    def post(url, **kw):
        r = orig(url, **kw)
        if r.status_code == 429:
            r.headers["Retry-After"] = raw
        return r

    monkeypatch.setattr(httpx, "post", post)
    console.stack = lambda cloud: (429, {}) if cloud == "c1" else (200, {})
    st = pub._Sent()
    out = _due(mapped, 0, st)
    assert {r["project_id"]: r["status"] for r in out} == {"core": "unknown", "side": "sent"}
    from datetime import timedelta

    t0 = st.by_project["core"]["not_before"] - st.by_project["core"]["built_at"]
    assert timedelta(minutes=5) <= t0 <= timedelta(hours=1)


def test_a_report_over_the_limit_is_logged_once_and_not_built_again(
        mapped, console, monkeypatch, caplog):
    monkeypatch.setattr(pub, "MAX_BYTES", 10)
    builds = _count_builds(monkeypatch)
    st = pub._Sent()
    with caplog.at_level("WARNING"):
        _due(mapped, 0, st)
        _due(mapped, 6, st)
        _due(mapped, 7, st)
    big = [m for m in caplog.messages if "over the" in m]
    assert len(big) == 2 and any("core" in m and "bytes" in m for m in big)
    assert sorted(builds) == ["core", "side"]
    assert console.sent == []
    _new_scan(mapped)
    _due(mapped, 8, st)  # a new record for core only
    assert builds.count("core") == 2 and builds.count("side") == 1


# ---- the five-minute limit on builds holds at the hourly resend too (GRPH-3197) ----

def _failing_builds(monkeypatch, how):
    builds: list[str] = []

    def build(db, pid, **kw):
        builds.append(pid)
        if how == "raise":
            raise RuntimeError("boom")
        return None

    monkeypatch.setattr(pub, "build_report", build)
    return builds


@pytest.mark.parametrize("how", ["raise", "none"])
def test_a_build_that_fails_or_finds_nothing_at_the_hourly_resend_runs_once_in_five_minutes(
        mapped, console, monkeypatch, how):
    st = pub._Sent()
    _due(mapped, 0, st)  # a real send; the marker never moves after it
    builds = _failing_builds(monkeypatch, how)
    for i in range(60):  # 60 passes five seconds apart, starting past the hour
        _due(mapped, 61 + i * 5 / 60, st)
    assert sorted(builds) == ["core", "side"]
    _due(mapped, 66, st)  # the first pass after the five minutes
    assert sorted(builds) == ["core", "core", "side", "side"]


def test_a_normal_hourly_resend_builds_and_sends_once(mapped, console, monkeypatch):
    st = pub._Sent()
    _due(mapped, 0, st)
    n = len(console.sent)
    builds = _count_builds(monkeypatch)
    for i in range(60):
        _due(mapped, 60 + i * 5 / 60, st)
    assert sorted(builds) == ["core", "side"]
    assert len(console.sent) == 2 * n


# ---- GRPH-3407: the running sync learns what the console advertises ----------------------

def _key_only(db):
    """An API-key link with no deployment token, as before device sign-in."""
    from app.models import SyncLink
    from app.security import secrets

    link = db.get(SyncLink, "instance")
    link.api_key_enc = secrets.encrypt("gb_key")
    link.token_enc = ""
    db.commit()


@pytest.fixture()
def run_pass(mapped, monkeypatch):
    """`run_pass(minutes)` runs `main._project_sync_flush_pass()`, the running sync's own pass,
    at 12:00 plus `minutes`. Nothing here calls `push_due` or `send_due`: the pass does."""
    from datetime import datetime, timedelta, timezone

    from app import main
    from app.services import box_push

    monkeypatch.setattr(pub, "_PROCESS", pub._Sent())
    monkeypatch.setattr(main, "_loop_session", lambda name: mapped)
    monkeypatch.setattr(mapped, "close", lambda: None)
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)

    def run(minutes):
        now = t0 + timedelta(minutes=minutes)
        monkeypatch.setattr(box_push, "_utcnow", lambda: now)
        monkeypatch.setattr(pub, "_utcnow", lambda: now)
        return main._project_sync_flush_pass()

    return run


def test_a_receipt_read_in_one_session_builds_with_categories_in_another(db):
    from app.db import SessionLocal
    from app.services import box_push

    _record_repo_categories(db)
    _receipt(["scan_secrets", "scan_inventory", "scan_config", "scan_branch_protection"], db)
    box_push.reset_refusal()  # the module's in-memory state is gone
    other = SessionLocal()
    try:
        assert box_push.scan_categories_seen(other) == frozenset(pub.REPOSITORY_CATEGORIES)
        assert "repository" in pub.build_report(other, "core", head_sha="h1")["health"]
    finally:
        other.close()


_BOX_PATH = "/api/sync/box-push"


def test_the_running_sync_pushes_the_box_then_sends_the_repository(mapped, console, run_pass):
    from app.services import box_push

    _record_repo_categories(mapped)
    assert box_push.scan_categories_seen(mapped) == frozenset()  # no manual sync has ever run
    run_pass(0)
    assert len(console.boxes) == 1
    # Both requests, the box push first: its receipt decides what the report carries.
    assert console.paths == [_BOX_PATH, pub.STACK_PATH, pub.STACK_PATH]
    sent = {c: b for c, b, _ in console.sent}
    assert sorted(sent) == ["c1", "c2"]
    assert set(_repo(sent["c1"])["categories"]) == set(pub.REPOSITORY_CATEGORIES)
    assert _repo(sent["c1"])["categories"]["secrets"]["state"] == "has_findings"
    assert _console_validate(sent["c1"]) is None
    assert console.other == []  # no code graph, spec or digest


def test_the_running_sync_makes_at_most_one_box_push_an_hour(mapped, console, run_pass):
    for minutes, pushes in ((0, 1), (1, 1), (30, 1), (59, 1), (60, 2), (61, 2), (119, 2),
                            (120, 3)):
        run_pass(minutes)
        assert len(console.boxes) == pushes, minutes
    assert console.other == []


def _box_answers():
    import httpx

    return {"raises": httpx.ConnectError("down"), "refused": (422, {"failures": ["x"]}),
            "server_error": (500, {})}


@pytest.mark.parametrize("how", ["raises", "refused", "server_error"])
def test_a_failed_or_refused_box_push_still_lets_the_stack_report_go(
        mapped, console, run_pass, how):
    _record_repo_categories(mapped)
    console.box = _box_answers()[how]
    run_pass(0)
    # The push was tried and failed, and the same pass still sent both reports.
    assert console.paths == [_BOX_PATH, pub.STACK_PATH, pub.STACK_PATH]
    assert sorted(c for c, _, _ in console.sent) == ["c1", "c2"]
    assert all("repository" not in b["health"] for _, b, _ in console.sent)  # nothing advertised
    run_pass(30)
    assert len(console.boxes) == 1  # a failed push waits for the hour too


def test_a_box_push_that_fails_after_a_good_one_keeps_the_report_going(
        mapped, console, run_pass):
    import httpx

    _record_repo_categories(mapped)
    run_pass(0)
    n = len(console.sent)
    console.box = httpx.ConnectError("down")
    run_pass(60)  # the hourly push fails; the hourly resend still goes, with what was stored
    assert len(console.boxes) == 2
    resent = {c: b for c, b, _ in console.sent[n:]}
    assert sorted(resent) == ["c1", "c2"]
    assert set(_repo(resent["c1"])["categories"]) == set(pub.REPOSITORY_CATEGORIES)


def test_a_key_links_running_box_push_body_equals_the_manual_one(mapped, console, run_pass):
    from app.models import Project
    from app.services import box_push, code_sync

    _key_only(mapped)
    mapped.get(Project, "side").publish_stack_health = False  # a switch away from its default
    mapped.commit()
    run_pass(0)
    assert len(console.boxes) == 1
    assert set(console.paths) == {_BOX_PATH} and console.other == []
    box_push.reset_refusal()
    code_sync._push_box_on_sync(mapped, _CONSOLE, "gb_key")
    assert len(console.boxes) == 2 and console.boxes[0] == console.boxes[1]
    assert {p["project"] for p in console.boxes[0]["projects"]} >= {"Side"}  # the box's names
    assert console.box_requests[0][1]["X-API-Key"] == "gb_key"


def _secret_project(db):
    from app.models import Project

    db.add(Project(id="secret", name="MARKER-UNLINKED", tag="SECR"))
    db.commit()


def test_a_signed_in_box_pushes_its_linked_projects_only_under_the_consoles_names(
        mapped, console, run_pass):
    _secret_project(mapped)
    run_pass(0)
    [body] = console.boxes
    assert [p["project"] for p in body["projects"]] == ["Console Core", "Console Side"]
    assert "MARKER-UNLINKED" not in json.dumps(body)
    [(url, headers)] = console.box_requests
    assert url == f"{_CONSOLE}{_BOX_PATH}"  # the console the stack report goes to
    assert headers["Authorization"].startswith("Bearer gb_dep_") and "X-API-Key" not in headers


def test_a_signed_in_box_uses_its_token_even_when_a_key_is_stored_too(mapped, console, run_pass):
    from app.models import SyncLink
    from app.security import secrets

    mapped.get(SyncLink, "instance").api_key_enc = secrets.encrypt("gb_key")
    mapped.commit()
    _secret_project(mapped)
    run_pass(0)
    [body] = console.boxes
    assert "MARKER-UNLINKED" not in json.dumps(body)
    assert "X-API-Key" not in console.box_requests[0][1]


def _every_rule_has_a_level(monkeypatch):
    """The test box has no rule library: give it one rule, on and observing."""
    from app.services import box_push, rule_toggles

    rule = rule_toggles.LibraryRule(id="tests_first", stage="review", title="t", summary="s",
                                    enforcement="enforced", enforcer=None, default_on=True)
    monkeypatch.setattr(rule_toggles, "LIBRARY", {rule.id: rule})
    monkeypatch.setattr(rule_toggles, "resolve", lambda db, rid, pid: {"on": {"value": True}})
    monkeypatch.setattr(box_push.rules_svc, "levels_in_force",
                        lambda db, pid: {rule.id: "observe"})


def test_what_a_linked_push_carries_is_exactly_this(mapped, console, run_pass, monkeypatch):
    from app.models import PrimitiveGapCount

    _every_rule_has_a_level(monkeypatch)
    console.config = {"features": ["box_push_counts", "box_push_publication"]}
    console.box = (200, {"capabilities": ["box_build", "rule_level", *_ALL_SCAN_CAPS]})
    mapped.add(PrimitiveGapCount(project_id="core", stage="review", label="MARKER-GAP", count=2))
    mapped.commit()
    run_pass(0)
    run_pass(60)  # the second push follows a receipt that opened `build` and `level`
    body = console.boxes[1]
    assert set(body) == {"record", "projects", "build", "failing"}
    for p in body["projects"]:
        assert set(p) == {"project", "rules", "counts", "publishing"}
        assert set(p["counts"]) == {"items", "open_claims", "active_agents"}
        assert set(p["publishing"]) == {"specs", "item_digests"}
    assert any("level" in r for p in body["projects"] for r in p["rules"])
    assert "MARKER-GAP" not in json.dumps(console.boxes)


def test_a_linked_push_opens_no_other_kind_of_record(mapped, console, run_pass):
    from app.services import box_push

    console.box = (200, {"capabilities": [
        *_ALL_SCAN_CAPS, "triage_facts", "detail_sharing", "assignable_self", "work_summary",
        "work_summary_v2", "proposal_item_id"]})
    run_pass(0)
    assert box_push.scan_categories_seen(mapped) == frozenset(pub.REPOSITORY_CATEGORIES)
    assert box_push.group_capabilities(mapped) == (False, False)
    assert not (box_push.assignable_self_seen() or box_push.work_summary_seen()
                or box_push.proposal_item_seen())


@pytest.mark.parametrize("how", ["unreached", "same_name"])
def test_a_linked_project_the_console_cannot_place_is_left_out(mapped, console, run_pass, how):
    if how == "unreached":
        console.projects = [p for p in console.projects if p["id"] != "c2"]
    else:
        console.projects[2]["name"] = "Console Side"
    run_pass(0)
    assert [[p["project"] for p in b["projects"]] for b in console.boxes] == [["Console Core"]]


@pytest.mark.parametrize("how", ["no_answer", "none_reached"])
def test_without_a_console_name_nothing_is_pushed_and_the_report_still_goes(
        mapped, console, run_pass, how):
    if how == "no_answer":
        console.projects_status = 500
    else:
        console.projects = []
    run_pass(0)
    assert console.boxes == []
    assert sorted(c for c, _, _ in console.sent) == ["c1", "c2"]


def test_naming_the_push_changes_no_project_setting(mapped, console, run_pass):
    from app.models import SyncProject

    for p in console.projects:
        p.update(sync="full", home=False)
    run_pass(0)
    mapped.expire_all()
    row = mapped.get(SyncProject, "core")
    assert (row.console_sync, row.console_home, row.cloud_project_tag) == (None, None, "")


def test_another_sign_in_starts_from_what_its_own_console_accepts(
        mapped, console, run_pass, monkeypatch):
    from app.models import SyncLink
    from app.security import secrets

    _every_rule_has_a_level(monkeypatch)
    console.box = (200, {"capabilities": ["box_build", "rule_level"]})
    run_pass(0)
    link = mapped.get(SyncLink, "instance")
    link.console_url = link.cloud_url = "https://other.example"
    link.token_enc = secrets.encrypt("gb_dep_another")
    mapped.commit()
    run_pass(60)
    assert "build" not in console.boxes[1]  # that console has not said it takes one
    assert not any("level" in r for p in console.boxes[1]["projects"] for r in p["rules"])
    run_pass(120)
    assert "build" in console.boxes[2]
    assert any("level" in r for p in console.boxes[2]["projects"] for r in p["rules"])


def test_a_newly_advertised_category_is_sent_after_the_five_minute_limit(
        mapped, console, run_pass):
    _record_repo_categories(mapped)
    console.box = (200, {"capabilities": []})
    run_pass(0)
    assert all("repository" not in b["health"] for _, b, _ in console.sent)
    n = len(console.sent)
    _receipt(["scan_secrets"], mapped)  # as a manual sync would, between hourly resends
    run_pass(3)
    assert len(console.sent) == n  # inside the five minutes nothing is built or sent
    run_pass(6)
    assert len(console.boxes) == 1  # no new box push: the stored list alone caused the send
    # Only the project whose report changed is sent: `side` has no repository records.
    assert [c for c, _, _ in console.sent[n:]] == ["c1"]
    assert set(_repo(console.sent[n][1])["categories"]) == {"secrets"}
    run_pass(12)
    assert len(console.sent) == n + 1  # sent once, not on every later pass


def test_a_dropped_category_an_unlink_and_a_new_console_stop_it_being_sent(mapped, monkeypatch):
    from app.services import box_push, code_sync, link_device
    from tests.test_sync_capabilities import _approve_poll, _pending_signin

    for change in ("drop", "signin", "unlink", "relink"):
        _record_repo_categories(mapped)
        _receipt(["scan_secrets"], mapped)
        assert box_push.scan_categories_seen(mapped) == {"secrets"}
        if change == "drop":
            _receipt([], mapped)
        elif change == "unlink":
            code_sync.clear_link(mapped)
        elif change == "signin":
            _pending_signin(mapped, "https://new.example")
            _approve_poll(monkeypatch)
            assert link_device.poll(mapped)["status"] == "approved"
            mapped.expire_all()
        else:
            code_sync.set_link(mapped, cloud_url="https://other.example", api_key="k2")
        assert box_push.scan_categories_seen(mapped) == frozenset()
        assert "repository" not in pub.build_report(mapped, "core", head_sha="h1")["health"]


def test_design_labels_are_omitted_until_advertised(db):
    doc = pub.build_report(db, "core", head_sha="h1")
    assert doc is not None and "design" not in doc["health"]


def test_advertised_design_labels_send_unprotected_and_local_counts(db, monkeypatch):
    from app.services import spec_evidence as ev

    monkeypatch.setattr(ev, "labels_sent", lambda _db, _pid: {
        "status": "measured", "labelled": 3, "unprotected": 1, "local": 1,
        "contradicted": 0, "crossings": 3, "unlabelled": 0,
        "stores": 0, "stores_labelled": 0,
        "connection": "LEAK-edge-a",
    })
    doc = pub.build_report(db, "core", head_sha="h1",
                           advertised=frozenset({"design_labels"}))
    labels = doc["health"]["design"]["labels"]
    assert labels["status"] == "measured"
    assert labels["labelled"] == 3 and labels["unprotected"] == 1 and labels["local"] == 1
    assert "connection" not in labels
    assert "LEAK-edge-a" not in json.dumps(doc)
    assert set(labels) == {"status", *ev.LABELS_SENT_COUNTS}


def test_unmeasured_design_labels_send_status_and_no_counts(db, monkeypatch):
    from app.services import spec_evidence as ev

    monkeypatch.setattr(ev, "labels_sent", lambda _db, _pid: {"status": "no_design"})
    doc = pub.build_report(db, "core", head_sha="h1",
                           advertised=frozenset({"design_labels"}))
    assert doc["health"]["design"]["labels"] == {"status": "no_design"}


def test_design_results_follow_their_own_capability_and_carry_no_names(db, monkeypatch):
    from app.services import spec_evidence as ev

    monkeypatch.setattr(ev, "_architecture_diagrams", lambda _db, _pid: ([("SECRET-slug", "b", None)], False))
    monkeypatch.setattr(ev, "labels_sent", lambda _db, _pid: {"status": "no_design"})
    monkeypatch.setattr(ev, "live_specs", lambda _db, _pid: [
        {"slug": "SECRET-slug", "status": "verified", "approver": "SECRET-person",
         "currency": {"status": "changed", "added": ["SECRET-id"], "removed": []}}])
    monkeypatch.setattr(ev, "match", lambda _db, _pid: {
        "status": "measured", "components": {"matched": ["SECRET-id"]},
        "counts": {k: 1 for k in ev.MATCH_SENT_COUNTS}})
    monkeypatch.setattr(ev, "rule_checks", lambda _db, _pid: {
        "rules": [{"rule": "SECRET-rule"}],
        "counts": {"rules": 4, "passing": 1, "failing": 1, "stale": 1, "unchecked": 1}})
    plain = pub.build_report(db, "core", head_sha="h1", advertised=frozenset())
    assert "design" not in plain["health"]
    one = pub.build_report(db, "core", head_sha="h1", advertised=frozenset({"design_rules"}))
    assert set(one["health"]["design"]) == {"rules"}
    assert one["health"]["design"]["rules"]["counts"] == {
        "rules": 4, "passing": 1, "failing": 1, "stale": 1, "unchecked": 1}
    every = pub.build_report(db, "core", head_sha="h1",
                             advertised=frozenset(ev.DESIGN_CAPABILITIES.values()))
    design = every["health"]["design"]
    assert set(design) == {"approval", "currency", "match", "rules", "labels",
                           "security_review"}
    assert design["approval"]["counts"]["verified"] == 1
    assert design["currency"]["counts"]["changed"] == 1
    assert "SECRET" not in json.dumps(every)


def test_design_results_are_no_design_without_a_live_architecture_spec(db):
    from app.services import spec_evidence as ev

    got = ev.design_sent(db, "core", ["approval", "currency", "match", "rules"])
    assert got == {k: {"status": "no_design"} for k in ("approval", "currency", "match", "rules")}


def test_unmeasured_match_is_sent_with_status_and_no_counts(db, monkeypatch):
    from app.services import spec_evidence as ev

    monkeypatch.setattr(ev, "_architecture_diagrams", lambda _db, _pid: ([("s", "b", None)], False))
    monkeypatch.setattr(ev, "match", lambda _db, _pid: {"status": "map_stale", "reason": "x"})
    assert ev.design_sent(db, "core", ["match"]) == {"match": {"status": "map_stale"}}


def test_a_receipt_listing_design_rules_sends_only_that_result(db):
    """A design capability is SEEN when a receipt lists it (GRPH-3463).

    Passing `advertised=` to `build_report` skips `SCAN_CATEGORY_CAPABILITIES`, which is
    the only path from a receipt's `capabilities` to the default advertised set.
    """
    from app.services import spec_evidence as ev

    _receipt(["box_build"], db)
    db.expire_all()
    none = pub.build_report(db, "core", head_sha="h1")
    assert none is not None and "design" not in none["health"]

    _receipt(["design_rules"], db)
    db.expire_all()
    one = pub.build_report(db, "core", head_sha="h1")
    assert one is not None
    assert one["health"]["design"] == ev.design_sent(db, "core", ["rules"])
    assert set(one["health"]["design"]) == {"rules"}


def test_security_review_follows_its_capability_and_carries_no_names(db, monkeypatch):
    from app.services import spec_evidence as ev

    monkeypatch.setattr(ev, "security_review_sent", lambda _db, _pid: {
        "status": "measured",
        "counts": {k: 1 for k in ev.SECURITY_REVIEW_SENT_COUNTS},
        "summary": "SECRET-finding-text",
        "slug": "SECRET-slug",
        "rule": "SECRET-rule",
        "reviewer": "SECRET-person",
    })
    plain = pub.build_report(db, "core", head_sha="h1", advertised=frozenset())
    assert "design" not in plain["health"]
    omitted = pub.build_report(db, "core", head_sha="h1",
                               advertised=frozenset({"design_rules"}))
    assert "security_review" not in omitted["health"]["design"]
    sent = pub.build_report(db, "core", head_sha="h1",
                            advertised=frozenset({"design_security_review"}))
    got = sent["health"]["design"]["security_review"]
    assert set(sent["health"]["design"]) == {"security_review"}
    assert got["status"] == "measured"
    assert set(got["counts"]) == set(ev.SECURITY_REVIEW_SENT_COUNTS)
    assert "SECRET" not in json.dumps(sent)


def test_unreviewed_and_uncomputable_security_review_send_status_and_no_counts(db, monkeypatch):
    from app.services import spec_evidence as ev

    monkeypatch.setattr(ev, "security_review_sent",
                        lambda _db, _pid: {"status": "not reviewed"})
    none = pub.build_report(db, "core", head_sha="h1",
                            advertised=frozenset({"design_security_review"}))
    assert none["health"]["design"]["security_review"] == {"status": "not reviewed"}

    monkeypatch.setattr(ev, "security_review_sent",
                        lambda _db, _pid: {"status": "not_computable"})
    failed = pub.build_report(db, "core", head_sha="h1",
                              advertised=frozenset({"design_security_review"}))
    assert failed["health"]["design"]["security_review"] == {"status": "not_computable"}
    assert "counts" not in failed["health"]["design"]["security_review"]


def test_a_receipt_listing_design_security_review_sends_only_that_result(db):
    from app.services import spec_evidence as ev

    _receipt(["design_security_review"], db)
    db.expire_all()
    one = pub.build_report(db, "core", head_sha="h1")
    assert one is not None
    assert one["health"]["design"] == ev.design_sent(db, "core", ["security_review"])
    assert set(one["health"]["design"]) == {"security_review"}
