"""GRPH-2427: a dependency that can never clear is refused when written and flagged when it
stops being sound.

GBC-405 (in review) was linked as blocked by GBC-485, a fix found during its review that
edits a file existing only on GBC-405's branch. Neither could move for seven hours.
"""
import json
import uuid

import pytest
from sqlalchemy import select

from app.models import CodeNode, Item, Link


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
    return client.post("/api/api-keys", json={"name": "deadlock"},
                       headers=auth).json()["plaintext"]


def _item(client, key, title, touchpoints=None):
    args = {"title": title}
    if touchpoints:
        args["touchpoints"] = touchpoints
    return _mcp(client, key, "create_item", args)


def _set(db, key, **fields):
    from app.services import keys
    item = db.get(Item, keys.resolve_item(db, key) or key)
    for k, v in fields.items():
        setattr(item, k, v)
    db.commit()
    return item


def _dep_links(db, a, b):
    from app.services import keys
    a, b = keys.resolve_item(db, a) or a, keys.resolve_item(db, b) or b
    db.expire_all()
    return db.scalars(select(Link).where(
        Link.type == "dependency", Link.a == a, Link.b == b)).all()


def _refused(client, key, a, b):
    result = _call(client, key, "link_items", {"a": a, "b": b, "type": "dependency"})
    assert result.get("isError") is True, result
    return result["content"][0]["text"]


def _code_node(db, project_id, path):
    db.add(CodeNode(id="cn_" + uuid.uuid4().hex[:12], project_id=project_id, path=path))
    db.commit()


def test_dependency_onto_an_item_already_in_review_is_refused(client, auth, db):
    key = _key(client, auth)
    page = _item(client, key, "settings page")["id"]
    fix = _item(client, key, "settings page follow-up")["id"]
    _set(db, page, status="review")

    text = _refused(client, key, page, fix)
    assert page in text and fix in text
    assert "already `review`" in text and "can never clear" in text
    assert _dep_links(db, page, fix) == []


def test_dependency_on_a_fix_found_during_the_dependent_is_refused(client, auth, db):
    key = _key(client, auth)
    page = _item(client, key, "settings page")["id"]
    fix = _item(client, key, "settings page follow-up")["id"]
    from app.services import keys
    db.add(Link(project_id=_set(db, page).project_id, a=keys.resolve_item(db, fix),
                b=keys.resolve_item(db, page), type="found_during", reason="found during"))
    db.commit()

    text = _refused(client, key, page, fix)
    assert f"{fix} was filed found_during {page}" in text
    assert _dep_links(db, page, fix) == []


def test_dependency_on_a_blocker_touching_a_file_only_the_dependent_creates_is_refused(
        client, auth, db):
    key = _key(client, auth)
    page = _item(client, key, "settings page",
                 ["web/src/views/Settings.tsx", "web/src/lib/api.ts"])
    fix = _item(client, key, "settings follow-up", ["web/src/views/Settings.tsx"])
    _code_node(db, page["project_id"], "web/src/lib/api.ts")  # on the base; Settings.tsx is not

    text = _refused(client, key, page["id"], fix["id"])
    assert "web/src/views/Settings.tsx" in text and "exist only on" in text
    assert _dep_links(db, page["id"], fix["id"]) == []


def test_sound_dependencies_are_still_accepted(client, auth, db):
    key = _key(client, auth)
    page = _item(client, key, "settings page", ["web/src/lib/api.ts"])
    other = _item(client, key, "api client", ["web/src/lib/api.ts"])
    _code_node(db, page["project_id"], "web/src/lib/api.ts")  # shared file exists on base
    out = _mcp(client, key, "link_items", {"a": page["id"], "b": other["id"],
                                           "type": "dependency"})
    assert out["type"] == "dependency" and "unverified" not in out
    assert len(_dep_links(db, page["id"], other["id"])) == 1


def test_no_code_map_says_the_branch_check_did_not_run(client, auth, db):
    key = _key(client, auth)
    a = _item(client, key, "a", ["new_file.py"])["id"]
    b = _item(client, key, "b", ["new_file.py"])["id"]
    out = _mcp(client, key, "link_items", {"a": a, "b": b, "type": "dependency"})
    assert any("no code map" in u for u in out["unverified"]), out


def test_a_link_that_stops_being_sound_is_flagged_as_a_deadlock(client, auth, db):
    key = _key(client, auth)
    page = _item(client, key, "settings page")
    fix = _item(client, key, "settings follow-up")
    prd = _mcp(client, key, "create_prd", {"title": "Settings"})
    _mcp(client, key, "link_items", {"a": page["id"], "b": fix["id"], "type": "dependency"})
    from app.services import keys
    _set(db, page["id"], status="review", prd_id=keys.resolve_prd(db, prd["id"]))
    _set(db, fix["id"], status="next")

    # The blocker moves to backlog: nobody can take it, and the review item waits on it.
    _mcp(client, key, "update_item", {"id": fix["id"], "status": "backlog"})

    detail = _mcp(client, key, "get_item_details", {"id": page["id"]})
    notes = [e.get("detail", "") for e in detail["evidence"] if e.get("kind") == "note"]
    assert any(n.startswith("deadlock:") and fix["id"] in n and page["id"] in n
               for n in notes), notes

    roster = _mcp(client, key, "fleet_status", {"project_id": page["project_id"]})
    pairs = [(d["dependent"], d["blocker"]) for d in roster["deadlocks"]]
    assert (page["id"], fix["id"]) in pairs

    cov = _mcp(client, key, "prd_coverage", {"prd_id": prd["id"]})
    assert [(d["dependent"], d["blocker"]) for d in cov["deadlocks"]] == [
        (page["id"], fix["id"])]


def test_no_deadlock_when_the_blocker_is_held(client, auth, db):
    key = _key(client, auth)
    page = _item(client, key, "settings page")
    fix = _item(client, key, "settings follow-up")
    _mcp(client, key, "link_items", {"a": page["id"], "b": fix["id"], "type": "dependency"})
    _set(db, page["id"], status="review")
    _set(db, fix["id"], status="in_progress", claimed_by="someone")
    roster = _mcp(client, key, "fleet_status", {"project_id": page["project_id"]})
    assert roster["deadlocks"] == []
