"""A blocker naming only done items is refused, not silently undone (GRPH-2348).

A planner sent status=blocked with a blocker naming a done item. The write went through,
GRPH-1530 cleared the blocker right after the commit, and the call answered 200 with the
item still `next` and nothing saying why. The write is now refused before anything lands.
"""
from __future__ import annotations

import pytest

from app.models import Item
from app.services import items as items_svc
from tests import attest


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _done(db, title="dep"):
    dep = items_svc.create_item(db, project_id="core", title=title)
    attest.complete(db, dep.id)
    db.refresh(dep)
    assert dep.status == "done"
    return dep


@pytest.mark.parametrize("status", ["blocked", None])
def test_a_blocker_naming_only_done_items_is_refused_and_the_row_is_unchanged(db, status):
    a, b = _done(db, "a"), _done(db, "b")
    it = items_svc.create_item(db, project_id="core", title="waits", status="next")
    fields = {"blocker": f"needs {a.key} and {b.key}"}
    if status:
        fields["status"] = status
    with pytest.raises(items_svc.BlockerAlreadySatisfied) as e:
        items_svc.update_item(db, it.id, **fields)
    msg = str(e.value)
    assert a.key in msg and b.key in msg
    assert "already done" in msg and "released at once" in msg
    db.rollback()
    db.refresh(it)
    assert it.status == "next" and (it.blocker or "") == ""
    assert not any("blocker" in (n.get("detail") or "") for n in (it.evidence or []))


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "k", "project_id": "core",
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


def test_the_refusal_is_a_conflict_over_mcp_and_nothing_is_written(client, key, db):
    """The GRPH-2325 call: status=blocked, blocker naming one done item, over MCP."""
    dep = _done(db)
    it = items_svc.create_item(db, project_id="core", title="waits", status="next")
    res = _mcp(client, key, "update_item", {"id": it.id, "status": "blocked",
                                            "blocker": f"needs {dep.key}",
                                            "title": "renamed"})
    assert res.get("isError"), res
    err = res["structuredContent"]["error"]
    assert err["code"] == "conflict"
    assert dep.key in err["message"] and "already done" in err["message"]
    db.expire_all()
    row = db.get(Item, it.id)
    assert row.status == "next" and (row.blocker or "") == "" and row.title == "waits"


def test_a_blocker_naming_an_open_item_alongside_a_done_one_still_blocks(db):
    done = _done(db)
    open_dep = items_svc.create_item(db, project_id="core", title="open")
    it = items_svc.create_item(db, project_id="core", title="waits", status="next")
    out = items_svc.update_item(db, it.id, status="blocked",
                                blocker=f"needs {done.key} and {open_dep.key}")
    assert out.status == "blocked"
    assert open_dep.key in out.blocker


def test_a_blocker_naming_an_open_item_blocks_and_clears_when_it_is_done(db):
    dep = items_svc.create_item(db, project_id="core", title="open")
    it = items_svc.create_item(db, project_id="core", title="waits", status="next")
    out = items_svc.update_item(db, it.id, status="blocked", blocker=f"needs {dep.key}")
    assert out.status == "blocked"
    attest.complete(db, dep.id)
    db.refresh(it)
    assert it.status == "next" and it.blocker == ""
