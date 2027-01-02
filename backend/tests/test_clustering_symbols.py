"""GRPH-2813: each MCP tool's handling is its own function, so two items that change two
tools do not reserve each other through `mcp_server.py`."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app import mcp_server
from app.db import SessionLocal
from app.services import code_graph, collision
from app.services import items as items_svc

MCP = "backend/app/mcp_server.py"
TREE = ast.parse(Path(mcp_server.__file__).read_text(encoding="utf-8"))
FUNCTIONS = {n.name: n for n in TREE.body if isinstance(n, ast.FunctionDef)}


@pytest.fixture
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _project(client, auth, db, name: str) -> str:
    """A project whose code map holds what `gban codemap` sends: the file and its public names."""
    pid = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    code_graph.describe_code(
        db, project_id=pid, prune=False, nodes=[{"path": MCP, "kind": "file"}],
        edges=[{"src": MCP, "dst": f"{MCP}::{fn}", "type": "owns"}
               for fn in FUNCTIONS if not fn.startswith("_")])
    return pid


def _clusters(db, pid: str, *areas: str) -> set[frozenset[str]]:
    items = [items_svc.create_item(db, title=f"change {a}", project_id=pid, status="next",
                                   touchpoints=[a]) for a in areas]
    got = collision.collision_clusters(db, items, pid)
    names = {ref: a for it, a in zip(items, areas) for ref in (it.id, it.key)}
    return {frozenset(names[i] for i in c["items"]) for c in got}


def test_two_tools_are_two_clusters(client, auth, db):
    pid = _project(client, auth, db, "TwoTools")
    grill, link = f"{MCP}::tool_answer_grill", f"{MCP}::tool_request_prd_link"
    assert _clusters(db, pid, grill, link) == {frozenset([grill]), frozenset([link])}


def test_a_name_the_map_cannot_place_is_still_the_whole_file(client, auth, db):
    """`_touching`-style private names are recorded now. The map does not send them, so the
    server must keep reading one as its file."""
    pid = _project(client, auth, db, "Unplaced")
    private, link = f"{MCP}::_link_caller", f"{MCP}::tool_request_prd_link"
    assert _clusters(db, pid, private, link) == {frozenset([private, link])}


def test_every_tool_has_a_public_handler_of_its_own():
    names = {t["name"] for t in [*mcp_server.TOOLS, *mcp_server.NEGOTIATION_TOOLS]}
    assert set(mcp_server.TOOL_HANDLERS) == names
    for name, handler in mcp_server.TOOL_HANDLERS.items():
        assert handler.__name__ == f"tool_{name}"
        assert handler.__name__ in FUNCTIONS


def test_the_dispatcher_names_no_tool():
    """A branch for one tool inside `_call_tool` puts that tool's changes back in a function
    every other tool shares."""
    names = {t["name"] for t in mcp_server.TOOLS}
    named = {n.value for n in ast.walk(FUNCTIONS["_call_tool"])
             if isinstance(n, ast.Constant) and n.value in names}
    assert named == set()
