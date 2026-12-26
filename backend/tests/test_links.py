"""GRPH-2372 (GRPH-P121 "Fixes link"): `link_items` accepts type `fixes`, from the fix to the
item it repairs, and the two 30-day readers count direct `fixes` links only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.models import CodeNode, Item, Link, Project
from app.services import keys, links
from tests import attest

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


# ---- a fix found during an item, as that item's dependency (GRPH-3176) -------------------
# GRPH-3175 was a trunk test that turned GRPH-3169's CI red. Filed `found_during` it, the fix
# could not be made its dependency, though nothing about it needed GRPH-3169's branch.

TRUNK_TEST = "backend/tests/test_mcp_output_schema.py"
FINDER_FILE = "backend/app/services/prds.py"
BRANCH_FILE = "backend/app/services/new_module.py"


def _json(client, key, name, args):
    out = _mcp(client, key, name, args)
    assert not out.get("isError"), out
    return json.loads(out["content"][0]["text"])


def _found_during(client, db, key, *, finder, fix, mapped=(TRUNK_TEST, FINDER_FILE)):
    """A finder with work on its branch, and a fix filed through `create_item` during it."""
    a = _json(client, key, "create_item", {"title": "finder", "touchpoints": finder})
    row = db.get(Item, keys.resolve_item(db, a["id"]))
    row.branch = "gb/finder"
    for n, path in enumerate(mapped):
        db.add(CodeNode(id=f"cn_3176_{n}", project_id=row.project_id, path=path))
    db.commit()
    line = _json(client, key, "create_line", {})["id"]
    args = {"title": "order-dependent test", "kind": "fix", "line_id": line,
            "description": "## Acceptance\n- the test passes in any order",
            "found_during": a["id"], "touchpoints": fix or [TRUNK_TEST]}
    b = _json(client, key, "create_item", args)
    assert b["found_during"] == a["id"]
    if not fix:  # filing requires one; a row from before that rule may have none
        db.get(Item, keys.resolve_item(db, b["id"])).touchpoints = []
        db.commit()
    return a["id"], b["id"]


def _dependencies(db, a, b):
    db.expire_all()
    return db.query(Link).filter_by(
        type="dependency", a=keys.resolve_item(db, a), b=keys.resolve_item(db, b)).count()


def test_a_trunk_fix_found_during_an_item_can_be_its_dependency_and_clears_it(client, auth, db):
    key = _key(client, auth)
    a, b = _found_during(client, db, key, finder=[FINDER_FILE, BRANCH_FILE], fix=[TRUNK_TEST])

    out = _json(client, key, "link_items", {"a": a, "b": b, "type": "dependency"})
    assert out["type"] == "dependency" and "unverified" not in out, out
    assert _dependencies(db, a, b) == 1

    _json(client, key, "update_item", {"id": a, "status": "blocked",
                                       "blocker": f"CI is red on trunk until {b} lands"})
    assert _json(client, key, "get_item_details", {"id": a})["status"] == "blocked"
    attest.complete(db, keys.resolve_item(db, b))
    after = _json(client, key, "get_item_details", {"id": a})
    assert (after["status"], after["blocker"]) == ("next", "")
    assert any(e.get("detail") == f"blocker cleared: {b} done" for e in after["evidence"])


@pytest.mark.parametrize("finder, fix", [
    pytest.param([FINDER_FILE, BRANCH_FILE], [BRANCH_FILE], id="branch-only-file"),
    pytest.param([FINDER_FILE], [BRANCH_FILE], id="branch-only-file-undeclared"),
    pytest.param([FINDER_FILE], [TRUNK_TEST, BRANCH_FILE], id="one-of-two-not-on-base"),
    pytest.param([FINDER_FILE], [FINDER_FILE], id="finder-declares-it"),
    pytest.param(["backend/app/"], [FINDER_FILE], id="finder-declares-its-directory"),
    pytest.param(["backend/tests/*"], [TRUNK_TEST], id="finder-declares-a-glob-over-it"),
    pytest.param([FINDER_FILE], ["backend/tests/*.py"], id="glob"),
    pytest.param([FINDER_FILE], None, id="no-touchpoints"),
])
def test_a_fix_found_during_an_item_is_refused_unless_shown_to_be_on_trunk(
        client, auth, db, finder, fix):
    key = _key(client, auth)
    a, b = _found_during(client, db, key, finder=finder, fix=fix)
    out = _mcp(client, key, "link_items", {"a": a, "b": b, "type": "dependency"})
    assert out.get("isError") is True, out
    text = out["content"][0]["text"]
    assert (f"a dependency {a} → {b} can never clear: {b} was filed found_during {a}, so its "
            f"work builds on {a}'s unlanded branch") in text
    assert _dependencies(db, a, b) == 0


def test_a_fix_found_during_an_item_is_refused_when_there_is_no_code_map(client, auth, db):
    key = _key(client, auth)
    a, b = _found_during(client, db, key, finder=[FINDER_FILE], fix=[TRUNK_TEST], mapped=())
    out = _mcp(client, key, "link_items", {"a": a, "b": b, "type": "dependency"})
    assert out.get("isError") is True, out
    assert _dependencies(db, a, b) == 0
