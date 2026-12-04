"""The code map's pin, read and moved without the map (GRPH-2177).

The hourly refresh read `get_code_map limit:0` (every node and edge) to learn one sha, and
re-posted every node to move it. `/api/agent/code/map/pin` answers the sha and the nodes a diff
touches; `describe_code(advance_from=...)` moves every unchanged node in one call.
"""
from __future__ import annotations

import json

import pytest

from app.services import code_graph as code_svc

SHA_A = "a" * 40
SHA_B = "b" * 40
PROD = "gban-codemap/test"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _describe(db, nodes, revision=SHA_A, **kw):
    return code_svc.describe_code(db, project_id="core", nodes=nodes, revision=revision,
                                  producer=PROD, **kw)


def _file(path, h="sha256:1", **kw):
    return {"path": path, "kind": "file", "content_hash": h, **kw}


def test_pin_judges_live_nodes_only(db):
    _describe(db, [_file("a.py"), _file("b.py")])
    # A directory (no hash), a symbol and a stale node at other revisions do not un-pin it.
    code_svc.describe_code(db, project_id="core", nodes=[{"path": "pkg", "kind": "module"}])
    code_svc.describe_code(db, project_id="core", revision=SHA_B,
                           nodes=[_file("a.py::f"), _file("gone.py")])
    code_svc.describe_code(db, project_id="core", stale=["gone.py"], revision=SHA_B)
    pin = code_svc.map_pin(db, "core", paths=["a.py", "nope.py"])
    assert pin["revision"] == SHA_A
    assert pin["live_nodes"] == 2
    assert [n["path"] for n in pin["nodes"]] == ["a.py"]


def test_pin_is_null_for_a_mixed_or_empty_map(db):
    assert code_svc.map_pin(db, "core")["live_nodes"] == 0
    _describe(db, [_file("a.py")])
    _describe(db, [_file("b.py")], revision=SHA_B)
    pin = code_svc.map_pin(db, "core")
    assert pin["revision"] is None and pin["revisions"]["distinct"] == 2


def test_advance_moves_every_unchanged_node_in_one_call(db):
    _describe(db, [_file("a.py"), _file("b.py"), {"path": "pkg", "kind": "module"},
                   _file("a.py::f")])
    out = _describe(db, [_file("b.py", "sha256:2")], revision=SHA_B, advance_from=SHA_A)
    assert out["advanced"] == 1  # a.py; b.py was in the batch, pkg and a.py::f are not live
    assert code_svc.map_pin(db, "core")["revision"] == SHA_B


def test_advance_without_producer_or_revision_is_refused_and_writes_nothing(db):
    _describe(db, [_file("a.py")])
    with pytest.raises(ValueError):
        code_svc.describe_code(db, project_id="core", revision=SHA_B, advance_from=SHA_A,
                               nodes=[_file("b.py")])
    with pytest.raises(ValueError):
        code_svc.describe_code(db, project_id="core", producer=PROD, advance_from=SHA_A)
    pin = code_svc.map_pin(db, "core", paths=["b.py"])
    assert pin["revision"] == SHA_A and pin["nodes"] == []


def test_describe_without_advance_reports_no_advanced(db):
    assert "advanced" not in _describe(db, [_file("a.py")])


def _key(client, auth):
    return client.post("/api/api-keys", json={"name": "map", "project_id": "core"},
                       headers=auth).json()["plaintext"]


def test_rest_pin_with_an_agent_key_and_mcp_advance(client, auth, db):
    key = _key(client, auth)
    _describe(db, [_file("a.py"), _file("b.py")])
    r = client.post("/api/agent/code/map/pin", json={"paths": ["b.py"]},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == SHA_A and [n["path"] for n in r.json()["nodes"]] == ["b.py"]
    reply = client.post("/api/mcp", headers={"X-API-Key": key}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "describe_code", "arguments": {
            "revision": SHA_B, "producer": PROD, "advance_from": SHA_A}}}).json()["result"]
    assert json.loads(reply["content"][0]["text"])["advanced"] == 2
    assert client.post("/api/agent/code/map/pin", json={},
                       headers={"X-API-Key": key}).json()["revision"] == SHA_B
    assert client.post("/api/agent/code/map/pin", json={}).status_code == 401
    too_many = {"paths": [f"p{i}" for i in range(code_svc.PIN_PATHS_MAX + 1)]}
    assert client.post("/api/agent/code/map/pin", json=too_many,
                       headers={"X-API-Key": key}).status_code == 422
