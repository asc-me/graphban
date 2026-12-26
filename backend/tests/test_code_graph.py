"""Code-structure graph: agent describes the codebase over MCP, then it's queryable."""
from tests.annotations import effective
import json


def _mcp(client, key, name, args):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args}},
        headers={"X-API-Key": key},
    )
    return json.loads(r.json()["result"]["content"][0]["text"])


def _key(client, auth):
    return client.post(
        # `codegraph` tier (GRPH-571): `describe_code`/`link_code`/`unlink_code` are opt-in,
        # since indexing the graph is not something an agent does mid-change. The READS are
        # core and these tests exercise both.
        "/api/api-keys",
        json={"name": "code-agent", "project_id": "core", "tool_tiers": ["codegraph"]},
        headers=auth
    ).json()["plaintext"]


ITEMS_NODE = {
    "path": "backend/app/services/items.py",
    # A source file is a `file`. These fixtures said `module` — the same drift GRPH-382 found
    # 119 times on the live graph — and the server now corrects it and says so.
    "kind": "file",
    "name": "items service",
    "lang": "python",
    "summary": "Owns tracker item CRUD, status transitions, and agent claiming/leasing.",
    "content_hash": "sha-aaa",
}
MEM_NODE = {
    "path": "backend/app/services/memory.py",
    "kind": "file",
    "name": "memory service",
    "lang": "python",
    "summary": "Semantic memory shards: embed on write, pgvector cosine search with a SQLite fallback.",
    "content_hash": "sha-bbb",
}


def test_describe_then_map_and_neighbors(client, auth):
    key = _key(client, auth)

    res = _mcp(client, key, "describe_code", {
        "nodes": [ITEMS_NODE, MEM_NODE],
        "edges": [{"src": ITEMS_NODE["path"], "dst": MEM_NODE["path"], "type": "imports"}],
    })
    assert res["nodes_upserted"] == 2
    assert res["edges_upserted"] == 1

    cmap = _mcp(client, key, "get_code_map", {})
    assert cmap["node_count"] == 2 and cmap["edge_count"] == 1
    assert {n["path"] for n in cmap["nodes"]} == {ITEMS_NODE["path"], MEM_NODE["path"]}
    assert all(n["fresh"] for n in cmap["nodes"])

    # Outgoing from items.py -> memory.py; incoming on memory.py from items.py.
    out = _mcp(client, key, "code_neighbors", {"path": ITEMS_NODE["path"]})
    assert out["node"]["kind"] == "file"
    assert {"dst": MEM_NODE["path"], "type": "imports"} in out["outgoing"]
    inc = _mcp(client, key, "code_neighbors", {"path": MEM_NODE["path"]})
    assert {"src": ITEMS_NODE["path"], "type": "imports"} in inc["incoming"]


def test_neighbors_intersects_item_touchpoints(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [ITEMS_NODE]})
    # A work item that touches the same path should surface under the code node.
    item = _mcp(client, key, "create_item", {
        "title": "Fix claim lease race", "touchpoints": [ITEMS_NODE["path"]],
    })
    nb = _mcp(client, key, "code_neighbors", {"path": ITEMS_NODE["path"]})
    assert any(t["id"] == item["id"] for t in nb["items_touching"])


def test_neighbors_on_undescribed_path_still_shows_inbound(client, auth):
    key = _key(client, auth)
    # Only items.py is described, but it imports an as-yet-undescribed config module.
    _mcp(client, key, "describe_code", {
        "nodes": [ITEMS_NODE],
        "edges": [{"src": ITEMS_NODE["path"], "dst": "backend/app/config.py", "type": "imports"}],
    })
    nb = _mcp(client, key, "code_neighbors", {"path": "backend/app/config.py"})
    assert nb["node"] is None  # never described
    assert {"src": ITEMS_NODE["path"], "type": "imports"} in nb["incoming"]


def test_search_code_ranks_by_summary(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [ITEMS_NODE, MEM_NODE]})
    hits = _mcp(client, key, "search_code", {"query": "pgvector cosine semantic search", "top_k": 2})
    assert hits["returned"] >= 1
    # The memory node's summary is the semantic match; it should rank first.
    assert hits["results"][0]["path"] == MEM_NODE["path"]


def test_redescribe_is_idempotent_by_path(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [ITEMS_NODE]})
    updated = {**ITEMS_NODE, "summary": "Now also emits code links on touchpoint change.", "content_hash": "sha-ccc"}
    _mcp(client, key, "describe_code", {"nodes": [updated]})
    cmap = _mcp(client, key, "get_code_map", {})
    paths = [n["path"] for n in cmap["nodes"]]
    assert paths.count(ITEMS_NODE["path"]) == 1  # upsert, not duplicate
    node = next(n for n in cmap["nodes"] if n["path"] == ITEMS_NODE["path"])
    assert node["content_hash"] == "sha-ccc"
    assert "code links" in node["summary"]


def test_prune_marks_absent_nodes_stale(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [ITEMS_NODE, MEM_NODE]})
    # Re-describe only items.py with prune -> memory.py wasn't seen, so it goes stale.
    res = _mcp(client, key, "describe_code", {"nodes": [ITEMS_NODE], "prune": True})
    assert res["marked_stale"] == 1
    cmap = _mcp(client, key, "get_code_map", {})
    fresh_by_path = {n["path"]: n["fresh"] for n in cmap["nodes"]}
    assert fresh_by_path[ITEMS_NODE["path"]] is True
    assert fresh_by_path[MEM_NODE["path"]] is False


def test_code_agent_answers_grounded_in_graph(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {
        "nodes": [ITEMS_NODE, MEM_NODE],
        "edges": [{"src": ITEMS_NODE["path"], "dst": MEM_NODE["path"], "type": "imports"}],
    })
    r = client.post(
        "/api/agent/code",
        json={"message": "what does the memory service do and what uses it?", "project_id": "core"},
        headers=auth,
    )
    assert r.status_code == 200
    data = r.json()
    # The answer is grounded in the retrieved code nodes...
    assert any(h["node"]["path"] == MEM_NODE["path"] for h in data["nodes"])
    # ...and the stub echoes the context, which carries the real dependency edge.
    assert ("depends on" in data["reply"]) or ("is used by" in data["reply"])
    assert MEM_NODE["path"] in data["reply"]


def test_code_agent_admits_when_area_undescribed(client, auth):
    # A fresh project with nothing described — the agent must not invent code.
    client.post("/api/projects", json={"name": "Bare"}, headers=auth)
    r = client.post(
        "/api/agent/code",
        json={"message": "what depends on the router?", "project_id": "bare"},
        headers=auth,
    )
    assert r.status_code == 200
    data = r.json()
    assert data["nodes"] == []
    assert "described yet" in data["reply"]


def test_code_map_endpoint(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {
        "nodes": [ITEMS_NODE, MEM_NODE],
        "edges": [{"src": ITEMS_NODE["path"], "dst": MEM_NODE["path"], "type": "imports"}],
    })
    r = client.get("/api/agent/code/map?project_id=core", headers=auth)
    assert r.status_code == 200
    data = r.json()
    assert data["node_count"] == 2 and data["edge_count"] == 1
    assert {n["path"] for n in data["nodes"]} == {ITEMS_NODE["path"], MEM_NODE["path"]}
    assert {"src": ITEMS_NODE["path"], "dst": MEM_NODE["path"], "type": "imports"} in data["edges"]


def test_code_neighbors_endpoint(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {
        "nodes": [ITEMS_NODE, MEM_NODE],
        "edges": [{"src": ITEMS_NODE["path"], "dst": MEM_NODE["path"], "type": "imports"}],
    })
    item = _mcp(client, key, "create_item", {
        "title": "Tune the embedder", "touchpoints": [MEM_NODE["path"]],
    })
    r = client.get(f"/api/agent/code/neighbors?path={MEM_NODE['path']}&project_id=core", headers=auth)
    assert r.status_code == 200
    nb = r.json()
    assert nb["node"]["path"] == MEM_NODE["path"]
    assert {"src": ITEMS_NODE["path"], "type": "imports"} in nb["incoming"]
    assert any(t["id"] == item["id"] for t in nb["items_touching"])


def test_code_map_requires_auth(client):
    assert client.get("/api/agent/code/map").status_code == 401


def test_code_agent_requires_auth(client):
    r = client.post("/api/agent/code", json={"message": "hi"})
    assert r.status_code == 401


def test_code_agent_stream_emits_nodes_then_deltas(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [MEM_NODE]})
    r = client.post(
        "/api/agent/code/stream",
        json={"message": "semantic search over shards", "project_id": "core"},
        headers=auth,
    )
    assert r.status_code == 200
    body = r.text
    assert "event: nodes" in body
    assert "event: delta" in body
    assert "event: done" in body
    assert MEM_NODE["path"] in body


def test_link_item_and_request_to_code_both_ways(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [MEM_NODE]})
    r1 = _mcp(client, key, "link_code", {"ref_id": "AL-12", "path": MEM_NODE["path"], "relation": "implements"})
    assert r1["ref_type"] == "item" and r1["relation"] == "implements"
    r2 = _mcp(client, key, "link_code", {"ref_id": "R-35", "path": MEM_NODE["path"], "relation": "fixes"})
    assert r2["ref_type"] == "request"

    # Code side: code_neighbors surfaces the explicit linked work.
    nb = _mcp(client, key, "code_neighbors", {"path": MEM_NODE["path"]})
    assert any(x["id"] == "AL-12" and x["relation"] == "implements" for x in nb["linked_items"])
    assert any(x["id"] == "R-35" and x["relation"] == "fixes" for x in nb["linked_requests"])

    # Work side (REST reverse): the item's linked code, with the described node attached.
    rows = client.get("/api/agent/code/for?ref_id=AL-12&project_id=core", headers=auth).json()
    hit = next(r for r in rows if r["path"] == MEM_NODE["path"])
    assert hit["relation"] == "implements" and hit["node"]["kind"] == "file"


def test_link_code_is_idempotent(client, auth):
    key = _key(client, auth)
    a = _mcp(client, key, "link_code", {"ref_id": "AL-12", "path": "backend/app/x.py", "relation": "affects"})
    b = _mcp(client, key, "link_code", {"ref_id": "AL-12", "path": "backend/app/x.py", "relation": "affects"})
    assert a["id"] == b["id"]  # same row, not a duplicate


def test_link_code_links_undescribed_path(client, auth):
    # The bridge works before the code is described (dangling target).
    key = _key(client, auth)
    _mcp(client, key, "link_code", {"ref_id": "AL-12", "path": "backend/app/not_yet.py"})
    rows = client.get("/api/agent/code/for?ref_id=AL-12&project_id=core", headers=auth).json()
    hit = next(r for r in rows if r["path"] == "backend/app/not_yet.py")
    assert hit["relation"] == "affects" and hit["node"] is None


def test_unlink_code(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "link_code", {"ref_id": "AL-12", "path": "backend/app/y.py", "relation": "affects"})
    res = _mcp(client, key, "unlink_code", {"ref_id": "AL-12", "path": "backend/app/y.py"})
    assert res["removed"] == 1
    rows = client.get("/api/agent/code/for?ref_id=AL-12&project_id=core", headers=auth).json()
    assert not any(r["path"] == "backend/app/y.py" for r in rows)


def test_link_code_unknown_ref_errors(client, auth):
    key = _key(client, auth)
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "link_code", "arguments": {"ref_id": "AL-9999", "path": "backend/app/z.py"}}},
        headers={"X-API-Key": key},
    )
    result = r.json()["result"]
    assert result.get("isError") is True
    assert result["structuredContent"]["error"]["code"] == "not_found"


def test_code_link_rest_endpoints(client, auth):
    _mcp(client, _key(client, auth), "describe_code", {"nodes": [ITEMS_NODE]})
    created = client.post(
        "/api/agent/code/link",
        json={"ref_id": "AL-08", "path": ITEMS_NODE["path"], "relation": "affects"},
        headers=auth,
    )
    assert created.status_code == 201
    assert created.json()["ref_type"] == "item"
    # unknown ref → 404 (existence-hiding not-found, AL-47)
    bad = client.post("/api/agent/code/link", json={"ref_id": "AL-9999", "path": ITEMS_NODE["path"]}, headers=auth)
    assert bad.status_code == 404
    # unlink via REST
    gone = client.post("/api/agent/code/unlink", json={"ref_id": "AL-08", "path": ITEMS_NODE["path"]}, headers=auth)
    assert gone.json()["removed"] == 1


def test_code_chat_grounds_in_linked_work(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [MEM_NODE]})
    _mcp(client, key, "link_code", {"ref_id": "R-35", "path": MEM_NODE["path"], "relation": "fixes"})
    r = client.post(
        "/api/agent/code",
        json={"message": "what work is open on the memory service?", "project_id": "core"},
        headers=auth,
    )
    # The stub echoes the grounded context, which now carries the linked request.
    assert "R-35" in r.json()["reply"]


def test_code_tools_are_scoped_and_read_only_flags(client, auth):
    key = _key(client, auth)
    tl = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                     headers={"X-API-Key": key})
    by = {t["name"]: t for t in tl.json()["result"]["tools"]}
    assert effective(by["describe_code"])["readOnlyHint"] is False
    assert effective(by["describe_code"])["idempotentHint"] is True
    for ro in ("get_code_map", "code_neighbors", "search_code"):
        assert effective(by[ro])["readOnlyHint"] is True
    # project scoping is injected onto the input schema
    assert "project_id" in by["describe_code"]["inputSchema"]["properties"]


def test_omitted_summary_and_name_keep_stored_values(client, auth, monkeypatch):
    from app.services import code_graph as cg
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [ITEMS_NODE]})
    calls = []
    real = cg.safe_embed
    monkeypatch.setattr(cg, "safe_embed", lambda t: (calls.append(t), real(t))[1])
    _mcp(client, key, "describe_code", {"nodes": [{"path": ITEMS_NODE["path"], "content_hash": "sha-new"}]})
    node = next(n for n in _mcp(client, key, "get_code_map", {})["nodes"] if n["path"] == ITEMS_NODE["path"])
    assert node["summary"] == ITEMS_NODE["summary"]
    assert node["name"] == ITEMS_NODE["name"]
    assert node["content_hash"] == "sha-new"
    assert calls == []


def test_explicit_empty_summary_clears(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [ITEMS_NODE]})
    _mcp(client, key, "describe_code", {"nodes": [{"path": ITEMS_NODE["path"], "summary": ""}]})
    node = next(n for n in _mcp(client, key, "get_code_map", {})["nodes"] if n["path"] == ITEMS_NODE["path"])
    assert node["summary"] == ""


def test_stale_list_marks_only_named_paths(client, auth):
    key = _key(client, auth)
    _mcp(client, key, "describe_code", {"nodes": [ITEMS_NODE, MEM_NODE]})
    res = _mcp(client, key, "describe_code", {"nodes": [], "stale": [MEM_NODE["path"]]})
    assert res["marked_stale"] == 1
    fresh = {n["path"]: n["fresh"] for n in _mcp(client, key, "get_code_map", {})["nodes"]}
    assert fresh[MEM_NODE["path"]] is False
    assert fresh[ITEMS_NODE["path"]] is True


# ── GRPH-2173: import edges are replaced, not only added ─────────────────────

def _edge_set(project_id="core"):
    from app.db import SessionLocal
    from app.services import code_graph as cg
    s = SessionLocal()
    try:
        return {(e.src, e.dst, e.type) for e in cg.list_edges(s, project_id)}
    finally:
        s.close()


def _describe(**kw):
    from app.db import SessionLocal
    from app.services import code_graph as cg
    s = SessionLocal()
    try:
        return cg.describe_code(s, project_id="core", **kw)
    finally:
        s.close()


A, B, C = "pkg/a.py", "pkg/b.py", "pkg/c.py"


def test_redescribing_a_changed_file_replaces_its_import_edges(client, auth):
    _describe(nodes=[{"path": A, "content_hash": "h1"}],
              edges=[{"src": A, "dst": B}, {"src": A, "dst": C}], revision="r1")
    assert {(A, B, "imports"), (A, C, "imports")} <= _edge_set()
    # a no longer imports b; c stays.
    _describe(nodes=[{"path": A, "content_hash": "h2"}],
              edges=[{"src": A, "dst": C}], revision="r2")
    edges = _edge_set()
    assert (A, B, "imports") not in edges
    assert (A, C, "imports") in edges
    # a now imports nothing.
    _describe(nodes=[{"path": A, "content_hash": "h3"}], revision="r3")
    assert not {e for e in _edge_set() if e[0] == A}


def test_the_code_map_replaces_a_changed_files_symbol_calls_and_references(client, auth):
    """GRPH-3141: `calls` and `references` between names are read off the file by `gban code
    map`, so one the file no longer makes goes when the file changes. A file-to-file edge is
    a hand-made claim, and a batch without the producer marker removes neither."""
    fn, field = f"{A}::handler", f"{B}::Settings.url"
    old = [{"src": A, "dst": fn, "type": "owns"},
           {"src": fn, "dst": f"{B}::gone", "type": "calls"},
           {"src": fn, "dst": f"{B}::kept", "type": "calls"},
           {"src": A, "dst": field, "type": "references"},
           {"src": A, "dst": B, "type": "calls"},
           {"src": A, "dst": C, "type": "references"},
           {"src": f"{C}::other", "dst": f"{B}::gone", "type": "calls"}]
    by_hand = {(A, B, "calls"), (A, C, "references"), (f"{C}::other", f"{B}::gone", "calls")}
    _describe(nodes=[{"path": A, "content_hash": "h1"}], edges=old, revision="r1")
    _describe(nodes=[{"path": A, "content_hash": "h2"}], edges=old[:1], revision="r2")
    assert (fn, f"{B}::gone", "calls") in _edge_set()

    prod = "gban-codemap/1"
    _describe(nodes=[{"path": A, "content_hash": "h3"}], edges=[old[0], old[2]],
              revision="r3", producer=prod)
    assert {e for e in _edge_set() if e[2] in ("calls", "references")} == {
        *by_hand, (fn, f"{B}::kept", "calls")}
    _describe(stale=[A], revision="r4", producer=prod)
    assert {e for e in _edge_set() if e[2] in ("calls", "references")} == by_hand


def test_a_mention_is_placed_on_a_file_and_never_on_a_name_in_it():
    """GRPH-3141: the code map's edges to `config.py::Settings.url` are not files."""
    from app.services.prds import _definition_of_mention
    reader = "app/feedback_reader.py"
    depends = {reader: {"app/feedback.py::Feedback.url", "app/feedback.py"}}
    assert _definition_of_mention("feedback_url", [reader], depends) == ("app/feedback.py", reader)
    assert _definition_of_mention("feedback_url", [reader],
                                  {reader: {"app/feedback.py::Feedback.url"}}) is None


def test_a_changed_file_replaces_its_symbol_list_but_not_hand_made_owns_edges(client, auth):
    """GRPH-2514: `owns` edges `file -> file::name` are the producer's symbol list, derived
    from content like imports. A renamed function leaves the list; an `owns` edge to another
    file is a hand-made claim and stays."""
    _describe(nodes=[{"path": A, "content_hash": "h1"}],
              edges=[{"src": A, "dst": f"{A}::old_name", "type": "owns"},
                     {"src": A, "dst": f"{A}::kept", "type": "owns"},
                     {"src": A, "dst": B, "type": "owns"}], revision="r1")
    _describe(nodes=[{"path": A, "content_hash": "h2"}],
              edges=[{"src": A, "dst": f"{A}::kept", "type": "owns"},
                     {"src": A, "dst": f"{A}::new_name", "type": "owns"}], revision="r2")
    edges = {e for e in _edge_set() if e[0] == A}
    assert edges == {(A, f"{A}::kept", "owns"), (A, f"{A}::new_name", "owns"),
                     (A, B, "owns")}, edges


def test_an_unchanged_restamp_keeps_import_edges(client, auth):
    """The incremental map restamps every unchanged file at the new revision with no edges.
    Those files' imports did not change, so they must survive."""
    _describe(nodes=[{"path": A, "content_hash": "h1"}], edges=[{"src": A, "dst": B}], revision="r1")
    _describe(nodes=[{"path": A, "content_hash": "h1"}], revision="r2")
    assert (A, B, "imports") in _edge_set()


def test_edges_posted_after_their_nodes_survive(client, auth):
    """The map producer posts node batches, then edge batches. The edge batch names no node,
    so it must not replace anything a previous edge chunk wrote."""
    _describe(nodes=[{"path": A, "content_hash": "h1"}], revision="r1", producer="gban-codemap/1")
    _describe(edges=[{"src": A, "dst": B}], revision="r1", producer="gban-codemap/1")
    _describe(edges=[{"src": A, "dst": C}], revision="r1", producer="gban-codemap/1")
    assert {(A, B, "imports"), (A, C, "imports")} <= _edge_set()


def test_marking_a_node_stale_removes_its_import_edges(client, auth):
    _describe(nodes=[{"path": A, "content_hash": "h1"}, {"path": B, "content_hash": "h1"}],
              edges=[{"src": A, "dst": B}, {"src": B, "dst": C}], revision="r1")
    res = _describe(stale=[A], revision="r2")
    assert res["stale_paths"] == [A]
    edges = _edge_set()
    assert (A, B, "imports") not in edges
    assert (B, C, "imports") in edges


def test_sync_remove_and_prune_remove_import_edges(client, auth):
    from app.db import SessionLocal
    from app.services import code_graph as cg
    _describe(nodes=[{"path": A, "content_hash": "h1"}, {"path": B, "content_hash": "h1"},
                     {"path": C, "content_hash": "h1"}],
              edges=[{"src": A, "dst": C}, {"src": B, "dst": C}, {"src": C, "dst": A}])
    s = SessionLocal()
    try:
        assert cg.mark_paths_stale(s, "core", [A]) == 1
        s.commit()
    finally:
        s.close()
    assert (A, C, "imports") not in _edge_set()
    # prune: only C is in the batch, so B goes stale and loses its import.
    _describe(nodes=[{"path": C, "content_hash": "h1"}], prune=True)
    edges = _edge_set()
    assert (B, C, "imports") not in edges
    assert (C, A, "imports") in edges


def test_prune_with_an_explicit_stale_list_marks_both(client, auth):
    """`prune` used to overwrite the `stale` argument with the pruned rows."""
    _describe(nodes=[{"path": A}, {"path": B}, {"path": C}])
    res = _describe(nodes=[{"path": A}, {"path": B}], prune=True, stale=[B])
    assert res["stale_paths"] == sorted([B, C])


def test_non_import_edges_are_never_removed(client, auth):
    _describe(nodes=[{"path": A, "content_hash": "h1"}],
              edges=[{"src": A, "dst": B, "type": "imports"},
                     {"src": A, "dst": B, "type": "references"},
                     {"src": A, "dst": C, "type": "tested_by"}], revision="r1")
    _describe(nodes=[{"path": A, "content_hash": "h2"}], revision="r2")
    edges = _edge_set()
    assert (A, B, "imports") not in edges
    assert {(A, B, "references"), (A, C, "tested_by")} <= edges
    _describe(stale=[A], revision="r3")
    assert {(A, B, "references"), (A, C, "tested_by")} <= _edge_set()
