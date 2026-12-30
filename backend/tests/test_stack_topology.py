"""GRPH-1034 — derived Stack topology aggregator.

Absence must not read as clean: empty fleet, unwired providers, and missing
schema revision are named. MCP is a surface on api, not its own box. pgvector
is an extension inside db when present.
"""
from __future__ import annotations

import json

import pytest

from app.mcp_server import LIVE_TOOL_COUNT
from app.services import stack as stack_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def test_stack_endpoint_returns_derived_topology(client, auth):
    r = client.get("/api/platform/stack?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()

    assert "nodes" in body and "edges" in body and "hosts" in body
    assert "empties" in body and "catalog" in body and "identity" in body

    by_id = {n["id"]: n for n in body["nodes"]}
    assert "api" in by_id and "web" in by_id and "db" in by_id
    assert "fleet" in by_id and "cli" in by_id

    api = by_id["api"]
    assert api["liveness"] == "reachable"
    assert api["scope"] == "instance"
    assert "MCP" in api["surfaces"]
    assert "REST" in api["surfaces"]
    # MCP must NOT be its own box.
    assert "mcp" not in by_id

    assert any(e["from"] == "web" and e["to"] == "api" for e in body["edges"])
    assert any(e["from"] == "api" and e["to"] == "db" for e in body["edges"])

    assert body["identity"]["mcp_tools"] == LIVE_TOOL_COUNT
    assert body["catalog"]["providers_total"] >= 1
    assert isinstance(body["catalog"]["unwired_count"], int)


def test_alembic_head_accessor_does_not_raise(db):
    # On SQLite create_all there is usually no alembic_version — None is absence.
    head = stack_svc.alembic_head(db)
    assert head is None or isinstance(head, str)


def test_topology_names_empty_fleet_when_nobody_is_online(client, auth, monkeypatch):
    def empty_roster(*_a, **_k):
        return {"agents": [], "online": 0, "total": 0, "posture": "single-agent"}

    monkeypatch.setattr("app.services.fleet.fleet_status", empty_roster)
    r = client.get("/api/platform/stack?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    fleet = next(n for n in body["nodes"] if n["id"] == "fleet")
    assert fleet["liveness"] == "not_configured"
    assert any(e["id"] == "fleet" for e in body["empties"])
    assert any("no fleet" in e["message"] for e in body["empties"])


def test_pgvector_is_extension_not_peer_box(client, auth):
    r = client.get("/api/platform/stack?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    by_id = {n["id"]: n for n in body["nodes"]}
    assert "pgvector" not in by_id
    assert "db" in by_id
    assert isinstance(by_id["db"]["extensions"], list)


def test_stack_refuses_unreadable_project(client, auth, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "hosted_mode", True)
    r = client.get("/api/platform/stack?project_id=does-not-exist-zz", headers=auth)
    assert r.status_code in (403, 404)


def test_liveness_never_defaults_missing_web_sha_to_reachable(db, monkeypatch):
    monkeypatch.setattr(stack_svc, "_web_bundle_sha", lambda: None)
    monkeypatch.setattr(
        "app.services.fleet.fleet_status",
        lambda *_a, **_k: {"agents": [], "online": 0, "total": 0, "posture": "single-agent"},
    )
    body = stack_svc.topology(db, "core")
    web = next(n for n in body["nodes"] if n["id"] == "web")
    assert web["liveness"] == "unknown"


# ── Ownership is relative to the project (the map called Graphban "ours" everywhere) ──

def _roster(agents):
    online = sum(1 for a in agents if a.get("state") != "offline")
    return {"agents": agents, "online": online, "total": len(agents), "posture": "fleet"}


def _clear_code_map(db, project_id="core"):
    from app.models import CodeNode

    db.query(CodeNode).filter(CodeNode.project_id == project_id).delete()
    db.commit()


def _describe(db, *paths, project_id="core"):
    from app.services import code_graph

    for p in paths:
        code_graph.upsert_node(db, project_id=project_id, path=p, kind="file")
    db.commit()


GRAPHBAN_BOXES = ("api", "web", "fleet", "gbagent", "cli")


def test_without_a_code_map_no_graphban_box_is_code_we_write(db, monkeypatch):
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    body = stack_svc.topology(db, "core")
    by_id = {n["id"]: n for n in body["nodes"]}
    for nid in GRAPHBAN_BOXES:
        assert by_id[nid]["ring"] == stack_svc.RING_INFRA, nid
        source = next(f for f in by_id[nid]["facts"] if f["key"] == "source")
        assert "unknown" in source["value"], nid
    assert any(e["id"] == "own_code" for e in body["empties"])


def _source_fact(body, nid):
    node = next(n for n in body["nodes"] if n["id"] == nid)
    return next(f for f in node["facts"] if f["key"] == "source")["value"]


def test_one_described_marker_makes_every_graphban_box_code_we_write(db, monkeypatch):
    # The code map is partial. gbagent used to draw as "a tool this project runs" on
    # Graphban's own project because no gbagent file had been described, while fleet —
    # same package — drew as ours. Every box ships from one repository, so one marker is
    # evidence for all of them.
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    _describe(db, "fleet/src/gbfleet/until.py")
    body = stack_svc.topology(db, "core")
    rings = {n["id"]: n["ring"] for n in body["nodes"]}
    for nid in GRAPHBAN_BOXES:
        assert rings[nid] == stack_svc.RING_CODE, nid
    assert body["graphban_source"] == stack_svc.OWNED
    assert not any(e["id"] == "own_code" for e in body["empties"])


def test_an_inferred_box_says_which_marker_made_it_ours(db, monkeypatch):
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    _describe(db, "fleet/src/gbfleet/until.py", "cli/src/gban/cli.py::main")
    body = stack_svc.topology(db, "core")
    # A direct hit names its own marker.
    assert _source_fact(body, "cli") == (
        "graphban-cli — this project writes it (cli/src/gban is in its code map)"
    )
    # An inferred one names the marker that matched elsewhere, and that its own is absent.
    gbagent = _source_fact(body, "gbagent")
    assert "this project writes it" in gbagent
    assert "(fleet/src/gbfleet)" in gbagent
    assert "none of gbagent's own files (fleet/src/gbagent) are described yet" in gbagent
    assert "tool this project runs" not in gbagent
    assert "none of" in _source_fact(body, "api")


def test_graphbans_own_project_draws_no_package_dir_beside_an_inferred_box(db, monkeypatch):
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    # Only api's marker is described; fleet/ and cli/ are owned by inference, so their
    # manifests are Graphban's packages, not app boxes of their own.
    _describe(db, "backend/app/mcp_server.py", "fleet/pyproject.toml", "cli/pyproject.toml")
    assert _own(stack_svc.topology(db, "core")) == {}


def test_a_generic_fastapi_vite_layout_does_not_claim_graphban(db, monkeypatch):
    # backend/app and web/src are everybody's layout; only Graphban-specific markers count.
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    _describe(db, "backend/app/main.py", "web/src/App.tsx", "fleet/README.md",
              "backend/app/mcp_server_utils.py")
    body = stack_svc.topology(db, "core")
    for n in body["nodes"]:
        if n["id"] in GRAPHBAN_BOXES:
            assert n["ring"] == stack_svc.RING_INFRA, n["id"]


def test_gbfleet_gbagent_and_gban_are_separate_boxes(db, monkeypatch):
    agents = [
        {"id": "a1", "state": "working", "capabilities": {"vendor": "gbagent", "host": "mac"}},
        {"id": "a2", "state": "idle", "capabilities": {"vendor": "anthropic", "host": "mac"}},
        {"id": "a3", "state": "offline", "capabilities": {"vendor": "gbagent", "host": "mac"}},
    ]
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster(agents))
    _clear_code_map(db)
    _describe(db, "fleet/src/gbagent/cli.py")
    body = stack_svc.topology(db, "core")
    by_id = {n["id"]: n for n in body["nodes"]}
    assert by_id["fleet"]["label"] == "gbfleet"
    assert by_id["cli"]["label"] == "gban"
    assert by_id["gbagent"]["label"] == "gbagent"
    assert by_id["gbagent"]["liveness"] == "reachable"
    assert by_id["gbagent"]["ring"] == stack_svc.RING_CODE
    # Vendor CLIs count only non-gbagent children and are never anyone's code.
    vendor = by_id["vendor_agents"]
    assert vendor["ring"] == stack_svc.RING_INFRA
    assert next(f for f in vendor["facts"] if f["key"] == "online")["value"] == "1"
    assert any(e["from"] == "fleet" and e["to"] == "gbagent" for e in body["edges"])
    assert any(e["from"] == "gbagent" and e["to"] == "api" for e in body["edges"])


def test_an_idle_gbagent_is_unknown_not_unreachable(db, monkeypatch):
    agents = [{"id": "a2", "state": "idle", "capabilities": {"vendor": "anthropic"}}]
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster(agents))
    body = stack_svc.topology(db, "core")
    gbagent = next(n for n in body["nodes"] if n["id"] == "gbagent")
    assert gbagent["liveness"] == "unknown"


# ── Outpost hosts use the badge's rule, not a second parsing (GRPH-3355) ─────

def _fleet_key(db):
    from sqlalchemy import select

    from app.models import ApiKey, User

    owner = db.scalars(select(User)).first()
    row = ApiKey(id="k_stack_outposts", user_id=owner.id, project_id=None,
                 name="stack-outposts", prefix="gb_sk_stk1", hashed_key="x",
                 scopes=["read", "write"], roles=[])
    db.add(row)
    db.commit()
    return row


def _fleet_agent(db, key, *, label, worktree="", host=None):
    from app.services import fleet as fleet_svc

    caps = {"vendor": "anthropic"}
    if host is not None:
        caps["host"] = host
    a = fleet_svc.register_agent(db, project_id="core", api_key=key, label=label,
                                 capabilities=caps, worktree=worktree)
    db.commit()
    return a


def _outpost_fact(body):
    fleet = next(n for n in body["nodes"] if n["id"] == "fleet")
    return next(f for f in fleet["facts"] if f["key"] == "outpost_hosts")["value"]


def test_worktree_labels_count_one_unspecified_outpost_like_the_badge(db):
    from app.services import projects as proj_svc

    key = _fleet_key(db)
    _fleet_agent(db, key, label="qwen4-max @ line-86 GRPH-3344", worktree="/tmp/line-86")
    _fleet_agent(db, key, label="opus @ wave-1", worktree="/tmp/wave-1")
    body = stack_svc.topology(db, "core")
    badge = proj_svc.badge_counts(db, "core")["outposts"]
    assert _outpost_fact(body) == "1"
    assert badge == 1
    assert int(_outpost_fact(body)) == badge
    fleet = next(n for n in body["nodes"] if n["id"] == "fleet")
    assert fleet["outposts"] == [{"host": "(unspecified)", "online": 2, "agents": 2}]


def test_outpost_hosts_equals_the_outposts_badge_for_the_same_agents(db):
    from app.services import projects as proj_svc

    key = _fleet_key(db)
    _fleet_agent(db, key, label="qwen4-max @ line-86 GRPH-3344", worktree="/tmp/line-86")
    _fleet_agent(db, key, label="opus @ wave-1", worktree="/tmp/wave-1")
    # A recorded host wins, and the documented `host:worktree` label keeps its host:
    # the equality must not hold by folding every agent into one bucket.
    _fleet_agent(db, key, label="opus @ mac:wt-2", worktree="/tmp/wt-2", host="box-9")
    _fleet_agent(db, key, label="opus-5 @ macbook", worktree="/tmp/elsewhere")
    body = stack_svc.topology(db, "core")
    badge = proj_svc.badge_counts(db, "core")["outposts"]
    assert int(_outpost_fact(body)) == badge == 3


def test_every_source_marker_exists_in_this_repo():
    # A rename that strands a marker would quietly turn Graphban's own project into
    # "a tool it runs". Each marker must still name a real path in the checkout.
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for node_id, src in stack_svc.GRAPHBAN_SOURCES.items():
        for marker in src["markers"]:
            assert (root / marker).exists(), f"{node_id}: {marker} is not in the repo"


# ── The project's own deployables come from its code map's deploy files ──

def _own(body):
    return {n["id"]: n for n in body["nodes"] if n["host"] == stack_svc.HOST_PROJECT}


def test_a_projects_dockerfiles_and_manifests_draw_its_own_deployables(db, monkeypatch):
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    _describe(db, "frontend/package.json", "frontend/src/main.tsx",
              "server/Dockerfile", "server/pyproject.toml", "docker-compose.yml")
    body = stack_svc.topology(db, "core")
    own = _own(body)
    assert set(own) == {"app:frontend", "app:server"}
    server = own["app:server"]
    assert server["ring"] == stack_svc.RING_CODE
    assert server["scope"] == "project"
    assert server["liveness"] == "unknown"
    facts = {f["key"]: f["value"] for f in server["facts"]}
    assert facts["packaging"] == "container image"
    assert "file:server/Dockerfile" in facts and "file:server/pyproject.toml" in facts
    assert {f["key"]: f["value"] for f in own["app:frontend"]["facts"]}["packaging"] == "package"
    assert any(h["id"] == stack_svc.HOST_PROJECT and set(h["nodes"]) == set(own)
               for h in body["hosts"])
    assert not any(e["id"] == "own_code" for e in body["empties"])
    # Graphban's boxes are still the tools this project runs.
    assert {n["id"]: n["ring"] for n in body["nodes"]}["api"] == stack_svc.RING_INFRA


def test_fixtures_examples_and_node_modules_are_not_deployables(db, monkeypatch):
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    _describe(db, "app/package.json", "tests/fixtures/demo/package.json",
              "examples/basic/Dockerfile", "app/node_modules/left-pad/package.json",
              "docs/site/package.json", "app/package.json::scripts")
    assert set(_own(stack_svc.topology(db, "core"))) == {"app:app"}


def test_a_workspace_root_manifest_is_dropped_when_packages_sit_below_it(db, monkeypatch):
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    _describe(db, "package.json", "packages/api/package.json", "packages/ui/package.json")
    assert set(_own(stack_svc.topology(db, "core"))) == {"app:packages/api", "app:packages/ui"}
    _clear_code_map(db)
    _describe(db, "package.json", "src/index.ts")
    root = _own(stack_svc.topology(db, "core"))
    assert set(root) == {"app:."}
    assert root["app:."]["title"].endswith("(repo root)")


def test_graphbans_own_project_does_not_draw_backend_beside_api(db, monkeypatch):
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    _describe(db, "backend/Dockerfile", "backend/pyproject.toml", "backend/app/mcp_server.py",
              "web/Dockerfile", "web/package.json", "web/src/lib/graph/layout.ts",
              "docker-compose.yml")
    body = stack_svc.topology(db, "core")
    assert _own(body) == {}
    rings = {n["id"]: n["ring"] for n in body["nodes"]}
    assert rings["api"] == rings["web"] == stack_svc.RING_CODE


def test_own_deployables_get_their_own_health_component(db, monkeypatch):
    from app.models import AppTopology
    from app.services import scans as scans_svc

    _clear_code_map(db)
    _describe(db, "frontend/package.json", "package.json")
    # Scan cells come from the posted app topology, not the code map (GRPH-1124).
    row = db.get(AppTopology, "core")
    if row is None:
        row = AppTopology(
            project_id="core", mapped_sha="h1", components=[], infrastructure=[],
            external_services=[], unresolved=[], edges=[],
        )
        db.add(row)
    row.components = [{
        "id": "frontend",
        "dir": "frontend",
        "label": "Frontend",
        "provenance": {"file": "frontend/package.json", "rule": "name", "line": 1},
    }]
    row.mapped_sha = "h1"
    db.commit()
    comps = {c["id"]: c for c in scans_svc.component_health(db, "core", head_sha="h1")["components"]}
    assert comps["frontend"]["path"] == "frontend/"
    assert not any(c["path"] == "" or c["id"] == "app:." for c in comps.values())
    assert "web" not in comps and "api" not in comps


def test_each_box_names_its_plane_and_the_map_says_who_writes_graphban(db, monkeypatch):
    # GRPH-1099: the client collapses Graphban into one box on a project that does not
    # write it, so the payload must say which boxes are the instance and which the app.
    monkeypatch.setattr("app.services.fleet.fleet_status", lambda *_a, **_k: _roster([]))
    _clear_code_map(db)
    _describe(db, "frontend/package.json")
    body = stack_svc.topology(db, "core")
    assert body["graphban_source"] == stack_svc.NOT_OWNED
    planes = {n["id"]: n["plane"] for n in body["nodes"]}
    assert planes["app:frontend"] == stack_svc.PLANE_APP
    for gid in ("api", "web", "db", "fleet", "gbagent", "cli"):
        assert planes[gid] == stack_svc.PLANE_GRAPHBAN, gid

    _clear_code_map(db)
    _describe(db, "backend/app/mcp_server.py")
    assert stack_svc.topology(db, "core")["graphban_source"] == stack_svc.OWNED

    _clear_code_map(db)
    # No code map at all: nobody looked. Not "owned", and not a confident "not_owned".
    assert stack_svc.topology(db, "core")["graphban_source"] == stack_svc.OWNERSHIP_UNKNOWN


# ── Export (GRPH-3277) ───────────────────────────────────────────────────────

_EXPORT_SHA = "c" * 40
_EXPORT_PROV = {"file": "compose.yml", "rule": "services.api", "line": 12}


def _export_key(client, auth):
    return client.post("/api/api-keys", json={"name": "stack-export"}, headers=auth).json()["plaintext"]


def _post_export_map(client, key, sha=_EXPORT_SHA):
    body = {
        "project_id": "core",
        "producer_id": "gban",
        "producer_version": "0.4.0",
        "mapped_sha": sha,
        "components": [{
            "id": "api", "dir": "backend", "label": "API",
            "provenance": dict(_EXPORT_PROV),
        }],
        "infrastructure": [{
            "id": "db", "label": "Postgres", "kind": "database",
            "provenance": {"file": "compose.yml", "rule": "services.db", "line": 30},
        }],
        "external": [{
            "id": "stripe", "label": "Stripe",
            "provenance": {"file": "backend/app/config.py", "rule": "stripe_client", "line": 4},
        }],
        "edges": [
            {
                "from": "api", "to": "db", "protocol": "psycopg", "label": "SQL",
                "provenance": {"file": "compose.yml", "rule": "services.api.depends_on", "line": 18},
            },
            {
                "from": "api", "to": "stripe", "protocol": "HTTPS", "label": "charges",
                "provenance": {"file": "backend/app/config.py", "rule": "stripe_client", "line": 9},
            },
        ],
    }
    r = client.post("/api/platform/stack/app", json=body, headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return body


def test_export_counts_match_the_topology(client, auth, monkeypatch):
    from app.services import stack as stack_svc

    monkeypatch.setattr(stack_svc, "project_head_sha", lambda db, project_id: _EXPORT_SHA)
    key = _export_key(client, auth)
    _post_export_map(client, key)
    topo = client.get("/api/platform/stack?project_id=core", headers=auth).json()
    md = client.get("/api/platform/stack/export?project_id=core&format=markdown", headers=auth)
    assert md.status_code == 200, md.text
    text = md.text
    assert "```mermaid" in text
    node_lines = [ln for ln in text.splitlines() if ln.strip().startswith("n_") and '["' in ln]
    edge_lines = [ln for ln in text.splitlines() if "-->" in ln]
    assert len(node_lines) == len(topo["nodes"])
    assert len(edge_lines) == len(topo["edges"])

    js = client.get("/api/platform/stack/export?project_id=core&format=json", headers=auth)
    assert js.status_code == 200, js.text
    doc = js.json()
    assert len(doc["boxes"]) == len(topo["nodes"])
    assert len(doc["connections"]) == len(topo["edges"])
    assert all("provenance" in box for box in doc["boxes"])
    assert all("provenance" in edge for edge in doc["connections"])
    posted = next(b for b in doc["boxes"] if b["id"] == "app:backend")
    assert posted["provenance"]["file"] == "compose.yml"


def test_export_names_one_commit(client, auth, monkeypatch):
    from app.services import stack as stack_svc

    monkeypatch.setattr(stack_svc, "project_head_sha", lambda db, project_id: _EXPORT_SHA)
    key = _export_key(client, auth)
    _post_export_map(client, key)
    # The live map does put the sha on each posted box, and the api and web
    # boxes carry the sha of their own build. The export must not copy either.
    topo = client.get("/api/platform/stack?project_id=core", headers=auth).json()
    live_keys = {f["key"] for n in topo["nodes"] for f in n["facts"]}
    assert {"mapped_sha", "git_sha", "bundle_sha"} <= live_keys
    doc = client.get("/api/platform/stack/export?project_id=core&format=json", headers=auth).json()
    assert doc["commit"] == _EXPORT_SHA
    assert _EXPORT_SHA not in json.dumps(doc["boxes"] + doc["connections"])
    # Once in the whole document: a current map's head is the same commit.
    assert json.dumps(doc).count(_EXPORT_SHA) == 1
    exported_keys = {f["key"] for b in doc["boxes"] for f in b["facts"]}
    assert not exported_keys & {"mapped_sha", "git_sha", "bundle_sha", "commit"}
    text = client.get("/api/platform/stack/export?project_id=core&format=markdown", headers=auth).text
    assert text.count(_EXPORT_SHA) == 1
    assert f"Commit: {_EXPORT_SHA}" in text.split("```mermaid")[0]


def test_a_stale_export_names_the_head_it_is_behind_once(client, auth, monkeypatch):
    from app.services import stack as stack_svc

    head = "d" * 40
    monkeypatch.setattr(stack_svc, "project_head_sha", lambda db, project_id: head)
    key = _export_key(client, auth)
    _post_export_map(client, key)
    doc = client.get("/api/platform/stack/export?project_id=core&format=json", headers=auth).json()
    assert doc["freshness"] == "stale"
    assert doc["commit"] == _EXPORT_SHA
    assert doc["mapping"]["head_sha"] == head
    assert "mapped_sha" not in doc["mapping"]
    dumped = json.dumps(doc["boxes"] + doc["connections"])
    assert _EXPORT_SHA not in dumped and head not in dumped


def test_export_withholds_settings_and_platform_configuration(client, auth, db, monkeypatch):
    """Values the server read from its environment, or that only a signed-in
    person can read on the platform page, are not in a file a project-read key
    can download. The fact stays, by key and source, marked withheld."""
    from app.config import settings
    from app.services import platform as platform_svc
    from app.services import stack as stack_svc

    planted = {
        "smtp_host": "smtp.planted-relay.example",
        "smtp_from": "Planted <planted-sender@example.com>",
        "account": "planted-drive@example.com",
        "folder": "planted-drive-folder",
        "local_base_url": "http://planted-ollama.internal:11434",
        "local_model": "planted-local-model",
        "base_url": "https://planted-gateway.internal/v1",
    }
    monkeypatch.setattr(settings, "smtp_host", planted["smtp_host"])
    monkeypatch.setattr(settings, "smtp_from", planted["smtp_from"])
    cfg = platform_svc.get_config(db, "core")
    cfg.gdrive_connected = True
    cfg.gdrive_account = planted["account"]
    cfg.gdrive_folder = planted["folder"]
    cfg.active_chat_provider = ""
    cfg.llm_mode = "local"
    cfg.local_base_url = planted["local_base_url"]
    cfg.local_model = planted["local_model"]
    db.commit()
    key = _export_key(client, auth)

    def exports():
        js = client.get("/api/platform/stack/export?project_id=core&format=json",
                        headers={"X-API-Key": key})
        md = client.get("/api/platform/stack/export?project_id=core&format=markdown",
                        headers={"X-API-Key": key})
        assert js.status_code == 200 and md.status_code == 200, (js.text, md.text)
        return js.json(), js.text + md.text

    def live_values():
        topo = client.get("/api/platform/stack?project_id=core", headers=auth).json()
        return {f["value"] for n in topo["nodes"] for f in n["facts"]}

    # No credential row: the legacy box carries the local endpoint.
    monkeypatch.setattr(platform_svc, "list_credentials", lambda db, scope="": [])
    live = live_values()
    seen = {k for k in planted if planted[k] in live}
    doc, text = exports()
    # One wired credential: its box carries the credential's endpoint.
    monkeypatch.setattr(platform_svc, "list_credentials", lambda db, scope="": [{
        "id": "c1", "kind": "openai", "label": "Gateway", "model": "gpt-planted",
        "base_url": planted["base_url"], "state": "valid", "serves": "chat",
    }])
    live = live_values()
    seen |= {k for k in planted if planted[k] in live}
    doc2, text2 = exports()

    # The live map shows every planted value, so the export had them to leak.
    assert seen == set(planted)
    for name, value in planted.items():
        assert value not in text + text2, name
    facts = {(b["id"], f["key"]): f for d in (doc, doc2) for b in d["boxes"] for f in b["facts"]}
    for box, fact_key in (("email", "smtp_host"), ("email", "smtp_from"),
                          ("gdrive", "account"), ("ai:legacy:ollama", "local_base_url"),
                          ("ai:c1", "base_url"), ("api", "embed_provider")):
        fact = facts[(box, fact_key)]
        assert fact["withheld"] is True and "value" not in fact, (box, fact_key)
        assert fact["provenance"]
    # A fact from an open source keeps its value.
    assert facts[("api", "service")]["value"] == "graphban-api"
    assert "withheld" not in facts[("api", "service")]


def test_every_fact_source_is_open_or_named_as_withheld():
    """A new `_fact(...)` source is withheld until somebody lists it. This pins
    the list against the sources `topology()` writes, so a source that was
    renamed does not silently lose its values, and names what is withheld."""
    import ast
    import inspect

    from app.services import stack as stack_svc

    tree = ast.parse(inspect.getsource(stack_svc))
    written: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_fact" and len(node.args) > 2:
            arg = node.args[2]
            arms = [arg.body, arg.orelse] if isinstance(arg, ast.IfExp) else [arg]
            written |= {a.value for a in arms if isinstance(a, ast.Constant)}
        if isinstance(node, ast.Dict):
            pairs = {k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
            if "key" in pairs and isinstance(pairs.get("provenance"), ast.Constant):
                written.add(pairs["provenance"].value)
    withheld = written - stack_svc._EXPORT_OPEN_SOURCES
    assert withheld == {
        "settings.embed_provider", "settings.embed_provider != stub",
        "settings.smtp_host", "settings.smtp_from",
        "GET /api/platform", "GET /api/platform/credentials",
        "/version.txt",
    }
    assert stack_svc._EXPORT_OPEN_SOURCES <= written


def test_unmapped_export_says_so_in_its_first_lines(client, auth):
    text = client.get("/api/platform/stack/export?project_id=core&format=markdown", headers=auth).text
    first = "\n".join(text.splitlines()[:6]).lower()
    assert "unmapped" in first
    doc = client.get("/api/platform/stack/export?project_id=core&format=json", headers=auth).json()
    assert doc["commit"] is None
    assert doc["freshness"] == "unmapped"
    assert any("unmapped" in g.lower() for g in doc["gaps"])


def test_export_strips_a_secret_like_value(db, monkeypatch):
    from app.services import stack as stack_svc

    real = stack_svc.topology

    def leaky(session, project_id, **kw):
        body = real(session, project_id, **kw)
        body["nodes"][0]["facts"].append({
            "key": "note",
            "value": "sk-live-abcdefghijklmnopqrstuvwxyz",
            # An open source, so the value reaches the scrub at all.
            "provenance": "model",
        })
        return body

    monkeypatch.setattr(stack_svc, "topology", leaky)
    doc = stack_svc.export_map(db, "core")
    dumped = str(doc)
    assert "sk-live-abcdefghijklmnopqrstuvwxyz" not in dumped
    assert stack_svc._REDACTED in dumped
    md = stack_svc.export_markdown(doc)
    assert "sk-live-abcdefghijklmnopqrstuvwxyz" not in md


def test_export_accepts_a_project_read_key(client, auth):
    key = _export_key(client, auth)
    r = client.get("/api/platform/stack/export?project_id=core&format=json",
                   headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    assert "boxes" in r.json()


def test_export_refuses_an_unknown_format(client, auth):
    r = client.get("/api/platform/stack/export?project_id=core&format=pdf", headers=auth)
    assert r.status_code == 422


def test_a_person_can_save_a_stack_snapshot(client, auth):
    r = client.post("/api/platform/stack/snapshot?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["slug"] == "stack" and body["spec_version"] == "1.0"
    again = client.post("/api/platform/stack/snapshot?project_id=core", headers=auth)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == body["id"]


def test_a_write_key_can_save_a_stack_snapshot(client, auth):
    key = _export_key(client, auth)
    r = client.post("/api/platform/stack/snapshot?project_id=core",
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    assert r.json()["slug"] == "stack" and r.json()["spec_version"] == "1.0"


def test_a_read_only_caller_cannot_save_a_stack_snapshot(client, auth):
    minted = client.post("/api/api-keys", json={"name": "stack-snap-ro", "scopes": ["read"]},
                         headers=auth)
    assert minted.status_code == 201, minted.text
    r = client.post("/api/platform/stack/snapshot?project_id=core",
                    headers={"X-API-Key": minted.json()["plaintext"]})
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "stack.snapshot_needs_write"
