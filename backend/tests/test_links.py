"""GRPH-2372 (GRPH-P121 "Fixes link"): `link_items` accepts type `fixes`, from the fix to the
item it repairs, and the two 30-day readers count direct `fixes` links only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.models import Item, Project
from app.services import links

T0 = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)


def _mcp(client, key, name, args):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args}},
        headers={"X-API-Key": key},
    )
    return r.json()["result"]


def _key(client, auth):
    return client.post("/api/api-keys", json={"name": "fixer"}, headers=auth).json()["plaintext"]


def test_link_items_accepts_fixes_and_stores_fix_to_target(client, auth):
    key = _key(client, auth)
    target = json.loads(_mcp(client, key, "create_item", {"title": "shipped"})["content"][0]["text"])["id"]
    fix = json.loads(_mcp(client, key, "create_item", {"title": "repair"})["content"][0]["text"])["id"]

    out = _mcp(client, key, "link_items", {"a": fix, "b": target, "type": "fixes"})
    assert not out.get("isError"), out
    # Stored fix -> target: the reversed pair is not the link, the written one is.
    assert json.loads(_mcp(client, key, "unlink_items",
                           {"a": target, "b": fix, "type": "fixes"})["content"][0]["text"])["removed"] == 0
    assert json.loads(_mcp(client, key, "unlink_items",
                           {"a": fix, "b": target, "type": "fixes"})["content"][0]["text"])["removed"] == 1


def test_link_items_schema_advertises_fixes(client, auth):
    key = _key(client, auth)
    tools = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={"X-API-Key": key}).json()["result"]["tools"]
    tool = next(t for t in tools if t["name"] == "link_items")
    assert "fixes" in tool["inputSchema"]["properties"]["type"]["enum"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    s.add(Project(id="fx", name="Fixes", tag="FX"))
    s.commit()
    try:
        yield s
    finally:
        s.close()


_n = 0


def _item(db, *, created=T0, kind="feature"):
    global _n
    _n += 1
    db.add(Item(id=f"fx-{_n}", project_id="fx", number=_n, title="t", kind=kind,
                status="next", created_at=created))
    db.commit()
    return f"fx-{_n}"


def test_an_item_cannot_fix_itself(db):
    a = _item(db)
    with pytest.raises(ValueError):
        links.create_link(db, a=a, b=a, type_="fixes", project_id="fx")


def test_window_runs_from_first_signoff_by_fix_created_time(db):
    target = _item(db)
    before = _item(db, created=T0 - timedelta(hours=1), kind="fix")
    day30 = _item(db, created=T0 + timedelta(days=30), kind="fix")
    day31 = _item(db, created=T0 + timedelta(days=30, seconds=1), kind="fix")
    for f in (before, day30, day31):
        links.create_link(db, a=f, b=target, type_="fixes", project_id="fx")
    # A non-fixes link from a fix never counts.
    loose = _item(db, created=T0 + timedelta(days=1), kind="fix")
    links.create_link(db, a=loose, b=target, type_="semantic", project_id="fx")

    assert links.fixes_after_signoff(db, {target: T0}) == {target: 1}


def test_removed_link_stops_counting_and_readded_counts_once(db):
    target = _item(db)
    fix = _item(db, created=T0 + timedelta(days=2), kind="fix")
    links.create_link(db, a=fix, b=target, type_="fixes", project_id="fx")
    assert links.fixes_after_signoff(db, {target: T0}) == {target: 1}
    links.delete_link(db, a=fix, b=target, type_="fixes")
    assert links.fixes_after_signoff(db, {target: T0}) == {target: 0}
    links.create_link(db, a=fix, b=target, type_="fixes", project_id="fx")
    links.create_link(db, a=fix, b=target, type_="fixes", project_id="fx")
    assert links.fixes_after_signoff(db, {target: T0}) == {target: 1}
