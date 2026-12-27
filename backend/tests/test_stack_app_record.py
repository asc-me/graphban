"""GRPH-1098 — one current app-topology record per project.

A producer that holds the repo posts the map. The server folds it into
GET /api/platform/stack. A refused post names every bad path and writes nothing,
so the previous record cannot be blanked by a bad payload. Staleness is the
sha against the same head scans use; a missing head is never current.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


SHA = "a" * 40
SHA2 = "b" * 40
_BACKEND = Path(__file__).resolve().parents[1]
_PROV = {"file": "compose.yml", "rule": "services.api", "line": 12}


def _key(client, auth, name="app-topology"):
    return client.post("/api/api-keys", json={"name": name}, headers=auth).json()["plaintext"]


def _head(monkeypatch, sha, railway=""):
    """Pin the project's head (its code-graph revision; see test_stack_project_head.py)."""
    from app.services import stack as stack_svc

    monkeypatch.setattr(stack_svc, "project_head_sha", lambda db, project_id: None if sha in ("", "unknown") else sha)


def _body(**over):
    body = {
        "project_id": "core",
        "producer_id": "gban",
        "producer_version": "0.4.0",
        "mapped_sha": SHA,
        "components": [{
            "id": "api",
            "dir": "backend",
            "label": "API",
            "env": "DATABASE_URL",
            "provenance": dict(_PROV),
        }],
        "infrastructure": [{
            "id": "db",
            "label": "Postgres",
            "kind": "database",
            "provenance": {"file": "compose.yml", "rule": "services.db", "line": 30},
        }],
        "external": [{
            "id": "stripe",
            "label": "Stripe",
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
    body.update(over)
    return body


def _post(client, key, body):
    return client.post(
        "/api/platform/stack/app", json=body, headers={"X-API-Key": key},
    )


def _get(client, auth):
    r = client.get("/api/platform/stack?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def test_a_valid_post_replaces_the_record_and_shows_in_get(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    r = _post(client, key, _body())
    assert r.status_code == 200, r.text
    posted = r.json()
    assert posted["mapped_sha"] == SHA
    assert posted["previous_mapped_sha"] == ""
    assert posted["posted_by"].startswith("key:")
    assert posted["producer_id"] == "gban"
    assert posted["components"][0]["provenance"]["file"] == "compose.yml"
    assert posted["components"][0]["env"] == "DATABASE_URL"
    assert "postgres://" not in r.text

    body = _get(client, auth)
    assert body["mapping"]["state"] == "mapped"
    assert body["mapping"]["mapped_sha"] == SHA
    assert body["mapping"]["head_sha"] == SHA
    assert body["mapping"]["previous_mapped_sha"] == ""
    assert body["mapping"]["producer_id"] == "gban"
    assert body["mapping"]["producer_version"] == "0.4.0"
    assert body["mapping"]["posted_by"].startswith("key:")
    assert body["app"]["mapped_sha"] == SHA
    assert body["app"]["external"][0]["id"] == "stripe"

    node = next(n for n in body["nodes"] if n["id"] == "app:backend")
    assert node["kind"] == "deployable"
    assert node["ring"] == 1
    assert node["host"] == "project_app"
    assert node["liveness"] == "unknown"
    assert node["provenance"] == _PROV
    facts = {f["key"]: f["value"] for f in node["facts"]}
    assert facts["producer"] == "gban"
    assert facts["mapped_sha"] == SHA
    assert facts["env"] == "DATABASE_URL"
    assert facts["dir"] == "backend"

    edge = next(e for e in body["edges"] if e["from"] == "app:backend" and e["to"] == "infra:db")
    assert edge["protocol"] == "psycopg"
    assert edge["provenance"]["rule"] == "services.api.depends_on"
    infra = next(n for n in body["nodes"] if n["id"] == "infra:db")
    assert infra["kind"] == "infra"
    assert infra["ring"] == 2
    assert infra["host"] == "app_infra"
    ext = next(n for n in body["nodes"] if n["id"] == "ext:stripe")
    assert ext["kind"] == "external"
    assert ext["ring"] == 3


def test_a_second_post_replaces_and_keeps_the_previous_sha(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    assert _post(client, key, _body()).status_code == 200
    second = _body(
        mapped_sha=SHA2,
        components=[{
            "id": "web", "dir": "web", "label": "Web",
            "provenance": {"file": "compose.yml", "rule": "services.web"},
        }],
        infrastructure=[], external=[], edges=[],
    )
    r = _post(client, key, second)
    assert r.status_code == 200, r.text
    assert r.json()["previous_mapped_sha"] == SHA
    assert r.json()["mapped_sha"] == SHA2

    body = _get(client, auth)
    ids = {n["id"] for n in body["nodes"]}
    assert "app:web" in ids
    assert "app:backend" not in ids
    assert "infra:db" not in ids
    assert body["mapping"]["state"] == "stale"
    assert body["mapping"]["mapped_sha"] == SHA2
    assert body["mapping"]["head_sha"] == SHA
    assert body["mapping"]["previous_mapped_sha"] == SHA
    assert body["app"]["components"][0]["dir"] == "web"


def test_missing_provenance_is_422_and_the_previous_record_stays(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    assert _post(client, key, _body()).status_code == 200

    bad = _body(mapped_sha=SHA2)
    bad["components"] = [
        bad["components"][0],
        {"id": "worker", "dir": "worker", "label": "worker"},
    ]
    bad["edges"] = list(bad["edges"]) + [
        {"from": "api", "to": "db", "protocol": "psycopg", "label": "again",
         "provenance": {"file": "compose.yml", "rule": "services.api.depends_on"}},
        {"from": "api", "to": "stripe", "protocol": "HTTPS", "label": ""},
    ]
    r = _post(client, key, bad)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert isinstance(detail, list)
    assert {"path": "components[1].provenance", "reason": "missing"} in detail
    assert {"path": "edges[3].provenance", "reason": "missing"} in detail

    body = _get(client, auth)
    assert body["mapping"]["mapped_sha"] == SHA
    assert body["mapping"]["state"] == "mapped"
    assert body["app"]["components"][0]["dir"] == "backend"
    assert any(n["id"] == "app:backend" for n in body["nodes"])
    assert not any(n["id"] == "app:worker" for n in body["nodes"])


def test_an_edge_keeps_every_provenance_and_a_documented_state(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    body = _body()
    body["edges"][0]["state"] = "documented"
    body["edges"][0]["provenances"] = [
        {"file": "compose.yml", "rule": "services.api.depends_on", "line": 18},
        {"file": ".env.example", "rule": "env.template", "line": 4},
    ]
    r = _post(client, key, body)
    assert r.status_code == 200, r.text
    stored = r.json()["edges"][0]
    assert stored["state"] == "documented"
    assert [item["file"] for item in stored["provenances"]] == ["compose.yml", ".env.example"]

    got = _get(client, auth)
    edge = next(e for e in got["edges"] if e["to"] == "infra:db")
    assert edge["state"] == "documented"
    assert [item["file"] for item in edge["provenances"]] == ["compose.yml", ".env.example"]

    refused = _body(mapped_sha=SHA2)
    refused["edges"][0]["state"] = "guessed"
    bad = _post(client, key, refused)
    assert bad.status_code == 422, bad.text
    assert {"path": "edges[0].state", "reason": "must be set or documented"} in bad.json()["detail"]
    assert _get(client, auth)["mapping"]["mapped_sha"] == SHA


def test_a_dangling_edge_writes_nothing(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    bad = _body()
    bad["edges"] = list(bad["edges"]) + [{
        "from": "api", "to": "redis", "protocol": "RESP", "label": "cache",
        "provenance": {"file": "compose.yml", "rule": "services.redis"},
    }]
    r = _post(client, key, bad)
    assert r.status_code == 422, r.text
    reasons = r.json()["detail"]
    assert any(
        e["path"] == "edges[2].to" and "unresolved" in e["reason"] for e in reasons
    )
    body = _get(client, auth)
    assert body["mapping"]["state"] == "unmapped"
    assert body["mapping"]["mapped_sha"] is None
    assert body["app"] is None


def test_an_explicit_unresolved_node_is_allowed(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    body = _body()
    body["unresolved"] = [{
        "id": "redis", "label": "Redis",
        "provenance": {"file": "compose.yml", "rule": "services.redis", "line": 40},
    }]
    body["edges"] = list(body["edges"]) + [{
        "from": "api", "to": "redis", "protocol": "RESP", "label": "cache",
        "provenance": {"file": "compose.yml", "rule": "services.redis"},
    }]
    r = _post(client, key, body)
    assert r.status_code == 200, r.text
    got = _get(client, auth)
    node = next(n for n in got["nodes"] if n["id"] == "unresolved:redis")
    assert node["kind"] == "unresolved"
    assert node["provenance"]["file"] == "compose.yml"
    assert any(
        e["from"] == "app:backend" and e["to"] == "unresolved:redis" for e in got["edges"]
    )


def test_an_env_value_is_refused_and_a_variable_name_is_kept(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    assert _post(client, key, _body()).status_code == 200

    bad = _body(mapped_sha=SHA2)
    bad["components"][0]["label"] = "postgres://app:s3cret@db/app"
    r = _post(client, key, bad)
    assert r.status_code == 422, r.text
    assert "s3cret" not in r.text
    assert any(e["reason"] == "env values are never stored, only variable names" for e in r.json()["detail"])

    got = _get(client, auth)
    assert got["mapping"]["mapped_sha"] == SHA
    assert "s3cret" not in str(got)
    assert got["app"]["components"][0]["env"] == "DATABASE_URL"
    assert got["app"]["components"][0]["label"] == "API"


def test_unknown_is_not_a_commit_sha(client, auth):
    key = _key(client, auth)
    r = _post(client, key, _body(mapped_sha="unknown"))
    assert r.status_code == 422, r.text
    assert {"path": "mapped_sha", "reason": "unknown is not a commit"} in r.json()["detail"]
    assert _get(client, auth)["mapping"]["state"] == "unmapped"


def test_an_empty_map_is_refused(client, auth):
    key = _key(client, auth)
    r = _post(client, key, _body(components=[], infrastructure=[], external=[], edges=[]))
    assert r.status_code == 422, r.text
    assert {"path": "nodes", "reason": "missing"} in r.json()["detail"]


def test_a_duplicate_component_dir_is_refused(client, auth):
    key = _key(client, auth)
    body = _body()
    body["components"] = list(body["components"]) + [{
        "id": "api2", "dir": "backend/",
        "provenance": {"file": "compose.yml", "rule": "services.api"},
    }]
    r = _post(client, key, body)
    assert r.status_code == 422, r.text
    assert any(e["path"] == "components[1].dir" and "duplicate" in e["reason"] for e in r.json()["detail"])


def test_no_key_is_401(client):
    r = client.post("/api/platform/stack/app", json=_body())
    assert r.status_code == 401, r.text


def test_a_non_member_key_cannot_write_403(client, auth):
    reg = client.post("/api/auth/register", json={"accept_license": True,
        "name": "Sam Rivers", "email": "sam-topology@example.com", "handle": "samtopo",
        "password": "pw123456",
    })
    assert reg.status_code == 201, reg.text
    other = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    other_key = client.post(
        "/api/api-keys", json={"name": "outsider"}, headers=other).json()["plaintext"]
    r = _post(client, other_key, _body())
    assert r.status_code == 403, r.text


def test_no_record_is_unmapped_even_when_the_head_is_known(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    body = _get(client, auth)
    assert body["mapping"]["state"] == "unmapped"
    assert body["mapping"]["mapped_sha"] is None
    assert body["mapping"]["head_sha"] == SHA
    assert body["app"] is None


def test_a_record_with_no_head_is_freshness_unknown(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    assert _post(client, key, _body()).status_code == 200
    _head(monkeypatch, "unknown")
    from app.config import settings

    monkeypatch.setattr(settings, "git_sha", "unknown")
    monkeypatch.setattr(settings, "railway_git_commit_sha", "")
    body = _get(client, auth)
    assert body["identity"]["api_git_sha"] == "unknown"
    assert body["mapping"]["state"] == "freshness_unknown"
    assert body["mapping"]["head_sha"] is None
    assert body["mapping"]["mapped_sha"] == SHA
    assert body["mapping"]["state"] != "mapped"


def test_a_different_head_is_stale_with_both_shas(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    assert _post(client, key, _body()).status_code == 200
    _head(monkeypatch, "c" * 40)
    body = _get(client, auth)
    assert body["mapping"]["state"] == "stale"
    assert body["mapping"]["mapped_sha"] == SHA
    assert body["mapping"]["head_sha"] == "c" * 40


def test_a_record_replaces_code_map_deployables(client, auth, db, monkeypatch):
    from app.models import CodeNode
    from app.services import code_graph

    _head(monkeypatch, SHA)
    db.query(CodeNode).filter(CodeNode.project_id == "core").delete()
    db.commit()
    code_graph.upsert_node(db, project_id="core", path="frontend/package.json", kind="file")
    db.commit()

    before = _get(client, auth)
    assert any(n["id"] == "app:frontend" for n in before["nodes"])
    assert before["mapping"]["state"] == "unmapped"
    assert any(
        h["id"] == "project_app" and "from the code map" in h["label"] for h in before["hosts"]
    )

    key = _key(client, auth)
    assert _post(client, key, _body()).status_code == 200
    after = _get(client, auth)
    ids = {n["id"] for n in after["nodes"]}
    assert "app:frontend" not in ids
    assert "app:backend" in ids
    assert any(
        h["id"] == "project_app" and "app topology record" in h["label"] for h in after["hosts"]
    )
    assert not any(e["id"] == "own_code" for e in after["empties"])


def test_an_unreadable_record_is_freshness_unknown_not_unmapped(db, monkeypatch):
    from app.models import AppTopology
    from app.services import stack as stack_svc

    real_get = db.get

    def get(model, ident, **kwargs):
        if model is AppTopology:
            raise RuntimeError("app topology unreadable")
        return real_get(model, ident, **kwargs)

    monkeypatch.setattr(db, "get", get)
    monkeypatch.setattr(
        "app.services.fleet.fleet_status",
        lambda *_a, **_k: {"agents": [], "online": 0, "total": 0, "posture": "single-agent"},
    )
    _head(monkeypatch, SHA)
    body = stack_svc.topology(db, "core")
    assert body["mapping"]["state"] == "freshness_unknown"
    assert body["app"] is None
    assert body["mapping"]["head_sha"] == SHA
    assert body["mapping"]["mapped_sha"] is None


def _migration():
    path = _BACKEND / "alembic" / "versions" / "0140_app_topology.py"
    spec = importlib.util.spec_from_file_location("migration_0140", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_alembic_stays_single_head_with_0140_in_the_chain():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(_BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND / "alembic"))
    cfg.set_main_option("path_separator", "os")
    script = ScriptDirectory.from_config(cfg)
    # 0199 (GRPH-1576, sync_link.deployment_id) on
    # 0198 (GRPH-1562, sync_project.cloud_project_tag) on
    # 0197 (GRPH-1528, push_subscriptions) on
    # 0196 (GRPH-1527, alerts) on
    # 0195 (GRPH-1526, prds.created_by) on
    # 0194 (GRPH-1517, sync_link deployment link + sync_project) on
    # 0193 (GRPH-1495, documents.item_id) on
    # 0192 (GRPH-1480, org utilization reports) on
    # 0191 (GRPH-1442, machines) on
    # 0190 (GRPH-1428, gitops_merge_method) on
    # 0189 (GRPH-1366, cli_pairs device-code sign-in) on
    # 0188 (GRPH-1365, projects.repo_url) on
    # 0187 (GRPH-1358, item kind) on
    # 0186 (GRPH-1360, setup decisions + users.onboarding) on
    # 0185 (GRPH-1343, installed plan grants) on
    # 0184 (GRPH-1354, design screen brief) on
    # 0183 (GRPH-1326, org rule suggestion dismissals) on
    # 0182 (installed rule packs) on
    # 0181 (GRPH-1320, sync storage config) on
    # 0180 (GRPH-1305, design finding canvas check) on
    # 0179 (GRPH-1306, design canvas members) on
    # 0178 (GRPH-1297, rule decision sync) on
    # 0177 (GRPH-1310, api_keys.origin) on
    # 0176 (GRPH-1302, auto-update timezone_set) on
    # 0175 (GRPH-1299, auto-update config) on
    # 0174 (GRPH-1286, platform observation rollups) on
    # 0173 (GRPH-1265, platform rule rollups) on
    # 0172 (GRPH-1280, design review loop) on 0171 (GRPH-1279, design sets) on 0170 (GRPH-1277, document chunk retrieval) on 0169 (GRPH-1276, document blob mime and size) on
    # 0168 (GRPH-1255, fleet profile ladder) on
    # 0167 (GRPH-1262, rule toggles) on
    # 0166 (GRPH-1275, documents + document_chunks) on
    # 0165 (GRPH-1261, observations ledger) on
    # 0164 (GRPH-1250, routing decisions) on
    # 0163 (GRPH-1249, entitlement headroom ledger) on
    # 0162 (GRPH-1248, capacity-routing entitlements) on
    # 0161 (GRPH-1242, memory shard keep judge verdict) on 0160 on 0159 on
    # 0158 (GRPH-1214, memory human review classes) on
    # 0157 (GRPH-1213, memory shard cited code hashes) on
    # 0156 (GRPH-1213, memory flag on code change) on
    # 0155 (GRPH-1212, memory candidate expiry days) on 0154 (GRPH-1181, memory shard class) on
    # 0153 (GRPH-1180, memory shard kept_at) on 0152 (GRPH-1160, rule suggestion dismissals)
    # on 0151 (GRPH-1175, memory shard retired_at) on
    # 0150 (GRPH-1140, PRD-request links) on 0149 (GRPH-1139, request comment submitter)
    # on 0148 (GRPH-1138, collision decisions) on 0147 (GRPH-1136, request triage actions)
    # on 0146 (GRPH-1137, decision waits) on 0145 (GRPH-1134, item done_at)
    # on 0144 (GRPH-1133, per-user UI preferences) on 0143
    # (GRPH-1127, scan finding grain); linear through 0140.
    # GRPH-3208: the head is DERIVED from the versions directory, so a new migration
    # does not edit this test. One head, the newest numbered file, every revision on
    # the one before it: two branches that both add the next number fail here.
    newest = max(p.name[:4] for p in (_BACKEND / "alembic" / "versions").glob("[0-9][0-9][0-9][0-9]_*.py"))
    assert script.get_heads() == [newest]
    for rev in script.walk_revisions():
        if rev.down_revision is not None:
            assert rev.down_revision == f"{int(rev.revision) - 1:04d}", rev.revision
    assert script.get_revision("0335").down_revision == "0334"  # GRPH-3186, scan_inventory
    assert script.get_revision("0334").down_revision == "0333"  # GRPH-2727, item reach acknowledgement
    assert script.get_revision("0333").down_revision == "0332"  # GRPH-3185, secrets_scan_state
    assert script.get_revision("0332").down_revision == "0331"  # GRPH-3182, publish_stack_health
    assert script.get_revision("0331").down_revision == "0330"  # GRPH-3159, scan sub-results
    assert script.get_revision("0329").down_revision == "0328"  # GRPH-3149, sync_state project
    assert script.get_revision("0326").down_revision == "0325"  # GRPH-3109, arbiter keys
    assert script.get_revision("0328").down_revision == "0327"  # GRPH-3111, ruling outcome
    assert script.get_revision("0325").down_revision == "0324"  # GRPH-3117, enrolments.launched
    assert script.get_revision("0324").down_revision == "0323"  # GRPH-3107, rulings
    assert script.get_revision("0323").down_revision == "0322"  # GRPH-3101, session host
    assert script.get_revision("0322").down_revision == "0321"  # GRPH-3052, project no-CI
    assert script.get_revision("0321").down_revision == "0320"  # GRPH-3087, review-seat keys
    assert script.get_revision("0320").down_revision == "0319"  # GRPH-3069, oauth clients
    assert script.get_revision("0319").down_revision == "0318"  # GRPH-3068, mcp_signin
    assert script.get_revision("0318").down_revision == "0317"  # GRPH-3007, stored citations
    assert script.get_revision("0317").down_revision == "0316"  # GRPH-2859, gitlab_service_accounts
    assert script.get_revision("0316").down_revision == "0315"  # GRPH-2981, attempt step timings
    assert script.get_revision("0315").down_revision == "0314"  # GRPH-3017, sync_state.object_hash
    assert script.get_revision("0314").down_revision == "0313"  # GRPH-2979, flow_ci_jobs
    assert script.get_revision("0313").down_revision == "0312"  # GRPH-2935, drain held sets
    assert script.get_revision("0312").down_revision == "0311"  # GRPH-2852, publish conflict
    assert script.get_revision("0311").down_revision == "0310"  # GRPH-2870, installation tokens
    assert script.get_revision("0310").down_revision == "0309"  # GRPH-2976, flow_stages
    assert script.get_revision("0309").down_revision == "0308"  # GRPH-2840, block pieces
    assert script.get_revision("0308").down_revision == "0307"  # GRPH-2864, origin_app_keys
    assert script.get_revision("0307").down_revision == "0306"  # GRPH-2914, prds.filed_from
    assert script.get_revision("0306").down_revision == "0305"  # GRPH-2846, installations catalog
    assert script.get_revision("0305").down_revision == "0304"  # GRPH-2845, installations
    assert script.get_revision("0304").down_revision == "0303"  # GRPH-2786, failure class
    assert script.get_revision("0302").down_revision == "0301"  # GRPH-2726, watcher opt-in org default
    assert script.get_revision("0301").down_revision == "0300"  # GRPH-2722, key adoption
    assert script.get_revision("0300").down_revision == "0299"  # GRPH-2720, key owners
    assert script.get_revision("0299").down_revision == "0298"  # GRPH-2719, sign-in sessions
    assert script.get_revision("0298").down_revision == "0297"  # GRPH-2715, attempt token source
    assert script.get_revision("0297").down_revision == "0296"  # GRPH-2632, drain installation tokens
    assert script.get_revision("0296").down_revision == "0295"  # GRPH-2656, archive posted bench scratch
    assert script.get_revision("0295").down_revision == "0294"  # GRPH-2689, project repositories
    assert script.get_revision("0294").down_revision == "0293"  # GRPH-2690, item repo
    assert script.get_revision("0293").down_revision == "0292"  # GRPH-2633, drain GitHub rate limits
    assert script.get_revision("0292").down_revision == "0291"  # GRPH-2631, the org's GitHub App
    assert script.get_revision("0291").down_revision == "0290"  # GRPH-2622, item backport
    assert script.get_revision("0290").down_revision == "0289"  # GRPH-2651, bench vendor terms
    assert script.get_revision("0289").down_revision == "0288"  # GRPH-2537, per-project spec ids
    assert script.get_revision("0288").down_revision == "0287"  # GRPH-2662, attempt served model
    assert script.get_revision("0287").down_revision == "0286"  # GRPH-2646, bench baseline provenance
    assert script.get_revision("0286").down_revision == "0285"  # GRPH-2627, drain cycles
    assert script.get_revision("0285").down_revision == "0284"  # GRPH-2598, drain host capabilities
    assert script.get_revision("0284").down_revision == "0283"  # GRPH-2624, box release channel
    assert script.get_revision("0283").down_revision == "0282"  # GRPH-2594, drain host scopes
    assert script.get_revision("0282").down_revision == "0281"  # GRPH-2612, drain reservation waits
    assert script.get_revision("0281").down_revision == "0280"  # GRPH-2596, displaced host seen
    assert script.get_revision("0280").down_revision == "0279"  # GRPH-2596, drain host proof
    assert script.get_revision("0279").down_revision == "0278"  # GRPH-2596, drain host id
    assert script.get_revision("0278").down_revision == "0277"  # GRPH-2580, item contract stamp
    assert script.get_revision("0277").down_revision == "0276"  # GRPH-2577, item filed_from
    assert script.get_revision("0276").down_revision == "0275"  # GRPH-2576, project link removal
    assert script.get_revision("0274").down_revision == "0273"  # GRPH-2532, not on console
    assert script.get_revision("0273").down_revision == "0272"  # GRPH-2531, spec held_hash
    assert script.get_revision("0272").down_revision == "0271"  # GRPH-2495, seat batch_of
    assert script.get_revision("0271").down_revision == "0270"  # GRPH-2447, attempt resume
    assert script.get_revision("0268").down_revision == "0267"  # GRPH-2400, drain scope spend cap
    assert script.get_revision("0269").down_revision == "0268"  # GRPH-2411, drain host leases
    assert script.get_revision("0267").down_revision == "0266"  # GRPH-2398, merger lease
    assert script.get_revision("0266").down_revision == "0265"  # GRPH-2406, watcher opt-in on approval
    assert script.get_revision("0265").down_revision == "0264"  # GRPH-2407, correction cites
    assert script.get_revision("0264").down_revision == "0263"  # GRPH-2394, drains
    assert script.get_revision("0263").down_revision == "0262"  # GRPH-2377, decompose_jobs
    assert script.get_revision("0262").down_revision == "0261"  # GRPH-2368, custom rule risk mark
    assert script.get_revision("0261").down_revision == "0260"  # GRPH-2369, bounce kind
    assert script.get_revision("0260").down_revision == "0259"  # GRPH-2342, project established_at
    assert script.get_revision("0259").down_revision == "0258"  # GRPH-2304, savings contribution
    assert script.get_revision("0257").down_revision == "0256"  # GRPH-2291, PRD watcher merge choice
    assert script.get_revision("0256").down_revision == "0255"  # GRPH-2287, PRD watcher opt-in
    assert script.get_revision("0255").down_revision == "0254"  # GRPH-2279, harness model inventory
    assert script.get_revision("0254").down_revision == "0253"  # GRPH-1764, publish rule pull
    assert script.get_revision("0253").down_revision == "0252"  # GRPH-1765, publish last result
    assert script.get_revision("0252").down_revision == "0251"  # GRPH-2256, suite task quick
    assert script.get_revision("0250").down_revision == "0249"  # GRPH-2214, runs
    assert script.get_revision("0249").down_revision == "0248"  # GRPH-2184, grill round
    assert script.get_revision("0248").down_revision == "0247"  # GRPH-2171, app topology coverage
    assert script.get_revision("0246").down_revision == "0245"  # GRPH-2107, license acceptance
    assert script.get_revision("0243").down_revision == "0242"  # GRPH-2084, machine bridge token
    assert script.get_revision("0241").down_revision == "0240"  # GRPH-2016, tier basis
    assert script.get_revision("0240").down_revision == "0239"  # GRPH-2022, decider answers
    assert script.get_revision("0237").down_revision == "0236"  # GRPH-1990, PRD link suggestions
    assert script.get_revision("0235").down_revision == "0234"  # GRPH-1978, console choice
    assert script.get_revision("0234").down_revision == "0233"  # GRPH-1973, key PRD limit
    assert script.get_revision("0233").down_revision == "0232"  # GRPH-1961, blocker status
    assert script.get_revision("0232").down_revision == "0231"  # GRPH-1955, project archive
    assert script.get_revision("0231").down_revision == "0230"  # GRPH-1951, import runs
    assert script.get_revision("0230").down_revision == "0229"  # GRPH-1913, drain alerts
    assert script.get_revision("0229").down_revision == "0228"  # GRPH-1857, bench suites
    assert script.get_revision("0227").down_revision == "0226"  # GRPH-1822, CI pull notes
    assert script.get_revision("0226").down_revision == "0225"  # GRPH-1845, producer marker on code nodes
    assert script.get_revision("0225").down_revision == "0224"  # GRPH-1808, org dismissal of a rule proposal
    assert script.get_revision("0224").down_revision == "0223"  # GRPH-1762, publish credential
    assert script.get_revision("0223").down_revision == "0222"  # GRPH-1798, default fix line
    assert script.get_revision("0222").down_revision == "0221"  # GRPH-1787, org-scoped handles
    assert script.get_revision("0221").down_revision == "0220"  # GRPH-1746, project tile fill
    assert script.get_revision("0220").down_revision == "0219"  # GRPH-1777, rule observations
    assert script.get_revision("0219").down_revision == "0218"  # GRPH-1780, rule guidance
    assert script.get_revision("0218").down_revision == "0217"  # GRPH-1775, rule proposals
    assert script.get_revision("0217").down_revision == "0216"  # GRPH-1774, custom rules
    assert script.get_revision("0216").down_revision == "0215"  # GRPH-1738, sync pending purge
    assert script.get_revision("0215").down_revision == "0214"  # GRPH-1761, publish destination
    assert script.get_revision("0214").down_revision == "0213"  # GRPH-1692, external design artifact
    assert script.get_revision("0213").down_revision == "0212"  # GRPH-1768, manifest bigint
    assert script.get_revision("0212").down_revision == "0211"  # GRPH-1737, proposal receipts
    assert script.get_revision("0211").down_revision == "0210"  # GRPH-1733, sync outbox
    assert script.get_revision("0210").down_revision == "0209"  # GRPH-1677, remote specs
    assert script.get_revision("0209").down_revision == "0208"  # GRPH-1712, routing candidates
    assert script.get_revision("0208").down_revision == "0207"  # GRPH-1685, seat line_id
    assert script.get_revision("0207").down_revision == "0206"  # GRPH-1683, item severity
    assert script.get_revision("0206").down_revision == "0205"  # GRPH-1681, maintenance line
    assert script.get_revision("0205").down_revision == "0204"  # GRPH-1676, spec publish
    assert script.get_revision("0204").down_revision == "0203"  # GRPH-1674, publish to org
    assert script.get_revision("0203").down_revision == "0202"  # GRPH-1671, item resolution
    assert script.get_revision("0202").down_revision == "0201"  # GRPH-1637, tls_custom
    assert script.get_revision("0201").down_revision == "0200"  # GRPH-1634, tls_authority
    assert script.get_revision("0200").down_revision == "0199"  # GRPH-1582, vapid_keys
    assert script.get_revision("0199").down_revision == "0198"
    assert script.get_revision("0198").down_revision == "0197"
    assert script.get_revision("0197").down_revision == "0196"
    assert script.get_revision("0195").down_revision == "0194"
    assert script.get_revision("0194").down_revision == "0193"
    assert script.get_revision("0193").down_revision == "0192"
    assert script.get_revision("0192").down_revision == "0191"
    assert script.get_revision("0191").down_revision == "0190"
    assert script.get_revision("0190").down_revision == "0189"
    assert script.get_revision("0189").down_revision == "0188"
    assert script.get_revision("0188").down_revision == "0187"
    assert script.get_revision("0186").down_revision == "0185"
    assert script.get_revision("0185").down_revision == "0184"
    assert script.get_revision("0184").down_revision == "0183"
    assert script.get_revision("0182").down_revision == "0181"
    assert script.get_revision("0181").down_revision == "0180"
    assert script.get_revision("0180").down_revision == "0179"
    assert script.get_revision("0179").down_revision == "0178"
    assert script.get_revision("0178").down_revision == "0177"
    assert script.get_revision("0177").down_revision == "0176"
    assert script.get_revision("0176").down_revision == "0175"
    assert script.get_revision("0175").down_revision == "0174"
    assert script.get_revision("0174").down_revision == "0173"
    assert script.get_revision("0173").down_revision == "0172"
    assert script.get_revision("0172").down_revision == "0171"
    assert script.get_revision("0171").down_revision == "0170"
    assert script.get_revision("0170").down_revision == "0169"
    assert script.get_revision("0169").down_revision == "0168"
    assert script.get_revision("0168").down_revision == "0167"
    assert script.get_revision("0167").down_revision == "0166"
    assert script.get_revision("0166").down_revision == "0165"
    assert script.get_revision("0165").down_revision == "0164"
    assert script.get_revision("0164").down_revision == "0163"
    assert script.get_revision("0162").down_revision == "0161"
    assert script.get_revision("0163").down_revision == "0162"
    assert script.get_revision("0161").down_revision == "0160"
    assert script.get_revision("0160").down_revision == "0159"
    assert script.get_revision("0159").down_revision == "0158"
    assert script.get_revision("0157").down_revision == "0156"
    assert script.get_revision("0156").down_revision == "0155"
    assert script.get_revision("0155").down_revision == "0154"
    assert script.get_revision("0154").down_revision == "0153"
    assert script.get_revision("0153").down_revision == "0152"
    assert script.get_revision("0152").down_revision == "0151"
    assert script.get_revision("0151").down_revision == "0150"
    assert script.get_revision("0150").down_revision == "0149"
    assert script.get_revision("0149").down_revision == "0148"
    assert script.get_revision("0148").down_revision == "0147"
    assert script.get_revision("0147").down_revision == "0146"
    assert script.get_revision("0146").down_revision == "0145"
    assert script.get_revision("0145").down_revision == "0144"
    assert script.get_revision("0144").down_revision == "0143"
    assert script.get_revision("0143").down_revision == "0142"
    assert script.get_revision("0142").down_revision == "0141"
    assert script.get_revision("0141").down_revision == "0140"
    rev = script.get_revision("0140")
    assert rev.down_revision == "0139"


def test_migration_0140_upgrades_and_downgrades_cleanly():
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine, inspect, text

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE projects (id VARCHAR NOT NULL PRIMARY KEY)"))
    mod = _migration()

    def run(fn):
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                fn()

    run(mod.upgrade)
    assert "app_topologies" in inspect(engine).get_table_names()
    run(mod.downgrade)
    assert "app_topologies" not in inspect(engine).get_table_names()
    run(mod.upgrade)
    assert "app_topologies" in inspect(engine).get_table_names()


def test_record_boxes_are_the_app_plane_even_on_the_external_host(client, auth, monkeypatch):
    # GRPH-1099: `ext:stripe` shares the external host with Graphban's providers; the
    # collapsed map must still keep it outside the "Built with Graphban" box.
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    assert _post(client, key, _body()).status_code == 200
    planes = {n["id"]: n["plane"] for n in _get(client, auth)["nodes"]}
    assert planes["app:backend"] == planes["infra:db"] == planes["ext:stripe"] == "app"
    assert planes["api"] == planes["db"] == "graphban"


# ---- coverage (GRPH-2171) ----------------------------------------------------------------------

_COVERAGE = {
    "files_read": ["compose.yml", "web/package.json"],
    "produced_nothing": ["web/package.json"],
    "unread": [{"path": "infra/main.tf", "reason": "Terraform: not parsed"}],
    "commented_template_keys_skipped": 2,
    "sources_scanned": 40,
    "raw_http_calls_mapped": 1,
}


def test_a_post_with_coverage_stores_it_and_get_returns_it(client, auth, monkeypatch):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    r = _post(client, key, _body(coverage=_COVERAGE))
    assert r.status_code == 200, r.text
    assert r.json()["coverage"] == _COVERAGE
    assert _get(client, auth)["app"]["coverage"] == _COVERAGE
    # A later post with no coverage is "not reported", never the old coverage or "complete".
    r = _post(client, key, _body(mapped_sha=SHA2))
    assert r.status_code == 200, r.text
    assert r.json()["coverage"] is None
    assert _get(client, auth)["app"]["coverage"] is None


@pytest.mark.parametrize("coverage, path", [
    ("all of it", "coverage"),
    ({**_COVERAGE, "extra": 1}, "coverage.extra"),
    ({**_COVERAGE, "files_read": "compose.yml"}, "coverage.files_read"),
    ({**_COVERAGE, "unread": [{"path": "x.tf"}, "y.tf"]}, "coverage.unread[1]"),
    ({**_COVERAGE, "unread": [{"path": "a.tf", "reason": "r", "why": "?"}]},
     "coverage.unread[0].why"),
    ({**_COVERAGE, "sources_scanned": -1}, "coverage.sources_scanned"),
    ({**_COVERAGE, "sources_scanned": True}, "coverage.sources_scanned"),
    ({**_COVERAGE, "unread": [{"path": "https://x.example/a", "reason": "r"}]},
     "coverage.unread[0].path"),
])
def test_a_malformed_coverage_is_422_and_writes_nothing(client, auth, monkeypatch, coverage, path):
    _head(monkeypatch, SHA)
    key = _key(client, auth)
    assert _post(client, key, _body(coverage=_COVERAGE)).status_code == 200
    r = _post(client, key, _body(mapped_sha=SHA2, coverage=coverage))
    assert r.status_code == 422, r.text
    assert path in [e["path"] for e in r.json()["detail"]]
    app = _get(client, auth)["app"]
    assert app["mapped_sha"] == SHA
    assert app["coverage"] == _COVERAGE


def test_the_coverage_migration_adds_and_drops_the_column():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text

    path = _BACKEND / "alembic" / "versions" / "0248_app_topology_coverage.py"
    spec = importlib.util.spec_from_file_location("m0248", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE app_topologies (project_id VARCHAR PRIMARY KEY)"))

    def run(fn):
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                fn()

    def columns():
        return {c["name"] for c in inspect(engine).get_columns("app_topologies")}

    run(mod.upgrade)
    assert "coverage" in columns()
    run(mod.downgrade)
    assert "coverage" not in columns()
