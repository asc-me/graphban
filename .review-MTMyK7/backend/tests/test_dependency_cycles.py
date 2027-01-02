"""GRPH-2114: a dependency link that would close a cycle is refused.

GRPH-2107 -> GRPH-2108 (explicit) plus GRPH-2108 -> GRPH-2107 (from blocker text) left
neither item ever ready, and the P109 drain stalled until a planner removed one by hand.
"""
import json

import pytest
from sqlalchemy import select

from app.models import Link


@pytest.fixture
def db():
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _call(client, key, name, args):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args}},
        headers={"X-API-Key": key},
    )
    return r.json()["result"]


def _mcp(client, key, name, args):
    result = _call(client, key, name, args)
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def _key(client, auth):
    return client.post("/api/api-keys", json={"name": "cycles"},
                       headers=auth).json()["plaintext"]


def _items(client, key, *titles):
    return [_mcp(client, key, "create_item", {"title": t})["id"] for t in titles]


def _dep_links(db, a, b):
    return db.scalars(select(Link).where(
        Link.type == "dependency", Link.a == a, Link.b == b)).all()


def test_direct_reverse_dependency_is_refused_and_writes_nothing(client, auth, db):
    key = _key(client, auth)
    x, y = _items(client, key, "license acceptance", "registration")
    _mcp(client, key, "link_items", {"a": x, "b": y, "type": "dependency"})

    result = _call(client, key, "link_items", {"a": y, "b": x, "type": "dependency"})
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert x in text and y in text
    assert "cycle" in text
    assert "plan.dependency_links_are_acyclic" in json.dumps(result)
    assert f"{x} → {y} already exists" in text
    db.expire_all()
    assert _dep_links(db, y, x) == []


def test_transitive_cycle_is_refused(client, auth, db):
    key = _key(client, auth)
    x, y, z = _items(client, key, "x", "y", "z")
    _mcp(client, key, "link_items", {"a": x, "b": y, "type": "dependency"})
    _mcp(client, key, "link_items", {"a": y, "b": z, "type": "dependency"})

    result = _call(client, key, "link_items", {"a": z, "b": x, "type": "dependency"})
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert f"{x} → {y} → {z} already exists" in text
    assert f"dependency {z} → {x} would form a cycle" in text
    db.expire_all()
    assert _dep_links(db, z, x) == []


def test_non_cycle_dependency_still_accepted(client, auth, db):
    key = _key(client, auth)
    x, y, z = _items(client, key, "x", "y", "z")
    _mcp(client, key, "link_items", {"a": x, "b": y, "type": "dependency"})
    _mcp(client, key, "link_items", {"a": y, "b": z, "type": "dependency"})
    # A diamond shortcut is not a cycle.
    _mcp(client, key, "link_items", {"a": x, "b": z, "type": "dependency"})
    db.expire_all()
    assert len(_dep_links(db, x, z)) == 1


def test_non_dependency_link_between_the_same_pair_is_accepted(client, auth, db):
    key = _key(client, auth)
    x, y = _items(client, key, "x", "y")
    _mcp(client, key, "link_items", {"a": x, "b": y, "type": "dependency"})
    out = _mcp(client, key, "link_items", {"a": y, "b": x, "type": "code"})
    assert out["type"] == "code"


def test_blocker_text_naming_a_dependent_writes_no_cycle_and_leaves_a_note(client, auth, db):
    key = _key(client, auth)
    x, y = _items(client, key, "license acceptance", "registration")
    _mcp(client, key, "link_items", {"a": x, "b": y, "type": "dependency"})

    out = _mcp(client, key, "update_item",
               {"id": y, "status": "blocked", "blocker": f"needs {x}"})
    assert out["status"] == "blocked"
    db.expire_all()
    assert _dep_links(db, y, x) == []
    detail = _mcp(client, key, "get_item_details", {"id": y})
    notes = [e.get("detail", "") for e in detail["evidence"] if e.get("kind") == "note"]
    assert any("skipped as a cycle" in n and x in n for n in notes), notes
