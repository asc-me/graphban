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
    _set(db, page["id"], branch="gb/settings-page")  # the page's work is on its branch

    text = _refused(client, key, page["id"], fix["id"])
    assert "web/src/views/Settings.tsx" in text and "exist only on" in text
    assert _dep_links(db, page["id"], fix["id"]) == []


def test_dependency_on_the_item_that_creates_a_file_no_branch_has_is_accepted(
        client, auth, db):
    """GRPH-2458: GRPH-2446 → GRPH-2455 was refused because the split's new files were in no
    code map; neither item had a branch, so the blocker is the one that creates them."""
    key = _key(client, auth)
    edit = _item(client, key, "edit the review loop",
                 ["fleet/src/gbfleet/until_review.py", "fleet/src/gbfleet/until.py"])
    split = _item(client, key, "split until.py",
                  ["fleet/src/gbfleet/until.py", "fleet/src/gbfleet/until_review.py"])
    _code_node(db, edit["project_id"], "fleet/src/gbfleet/until.py")  # until_review.py is not

    out = _mcp(client, key, "link_items", {"a": edit["id"], "b": split["id"],
                                           "type": "dependency"})
    assert out["type"] == "dependency" and "unverified" not in out, out
    assert len(_dep_links(db, edit["id"], split["id"])) == 1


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


# ---- coverage draws its deadlocks from the items it already loaded -----------------------
# The first build read `items` a second time on prd_coverage, which test_prd_denominator
# forbids on the call that renders a PRD page. These hold the loaded path to the same answer
# as the joined read fleet_status uses.

def _items_reads(db, fn):
    from sqlalchemy import event

    from app.db import engine
    seen: list[str] = []
    hook = lambda c, cur, stmt, *a: seen.append(stmt)  # noqa: E731
    event.listen(engine, "before_cursor_execute", hook)
    try:
        out = fn()
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return out, [q for q in seen if "FROM items" in q]


def _link(db, a, b):
    """A dependency row written directly: `link_items` would refuse one onto a review item."""
    from app.services import keys
    ia = db.get(Item, keys.resolve_item(db, a) or a)
    ib = db.get(Item, keys.resolve_item(db, b) or b)
    db.add(Link(project_id=ia.project_id, a=ia.id, b=ib.id, type="dependency", reason=""))
    db.commit()


def test_coverage_reports_deadlocks_at_either_end_without_a_second_read_of_items(
        client, auth, db):
    from app.models import Prd
    from app.services import items as items_svc
    from app.services import keys
    from app.services import prds as prd_svc

    key = _key(client, auth)
    prd = _mcp(client, key, "create_prd", {"title": "Settings"})
    prd_id = keys.resolve_prd(db, prd["id"])
    on_prd_review = _item(client, key, "settings page")["id"]
    loose_fix = _item(client, key, "settings follow-up")["id"]
    loose_review = _item(client, key, "another page")["id"]
    on_prd_blocker = _item(client, key, "shared client")["id"]
    bystander_a = _item(client, key, "unrelated page")["id"]
    bystander_b = _item(client, key, "unrelated fix")["id"]
    _link(db, on_prd_review, loose_fix)       # the dependent is on the PRD
    _link(db, loose_review, on_prd_blocker)   # only the blocker is on the PRD
    _link(db, bystander_a, bystander_b)       # neither end is: not this PRD's deadlock
    _set(db, on_prd_review, status="review", prd_id=prd_id)
    _set(db, on_prd_blocker, status="blocked", prd_id=prd_id)
    for k in (loose_review, bystander_a):
        _set(db, k, status="review")

    row = db.get(Prd, prd_id)
    db.expire_all()
    cov, reads = _items_reads(db, lambda: prd_svc.coverage(db, row))
    assert len(reads) <= 1, f"{len(reads)} reads of items: {reads}"
    assert sorted((d["dependent"], d["blocker"]) for d in cov["deadlocks"]) == sorted([
        (on_prd_review, loose_fix), (loose_review, on_prd_blocker)])
    # The same rows the joined read gives, in the same order.
    assert cov["deadlocks"] == items_svc.dependency_deadlocks(db, prd_id=prd_id)


def test_coverage_names_a_blocker_in_another_project(client, auth, db):
    from app.models import Prd
    from app.services import keys
    from app.services import prds as prd_svc

    key = _key(client, auth)
    prd = _mcp(client, key, "create_prd", {"title": "Settings"})
    prd_id = keys.resolve_prd(db, prd["id"])
    page = _item(client, key, "settings page")["id"]
    other = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    far = client.post("/api/items", json={"title": "far fix", "project_id": other},
                      headers=auth).json()
    _link(db, page, far["id"])
    _set(db, page, status="review", prd_id=prd_id)

    cov = prd_svc.coverage(db, db.get(Prd, prd_id))
    assert [(d["dependent"], d["blocker"]) for d in cov["deadlocks"]] == [
        (page, db.get(Item, far["id"]).key)]


def _linked(client, key, a, b):
    out = _mcp(client, key, "link_items", {"a": a, "b": b, "type": "dependency"})
    assert out["type"] == "dependency", out
    return out


def test_a_shared_directory_with_files_on_the_base_does_not_refuse(client, auth, db):
    """GRPH-2973: GRPH-2866 → GRPH-2865 was refused because both declared
    `backend/alembic/versions/`, a directory that equals no file path in the code map."""
    key = _key(client, auth)
    dep = _item(client, key, "migration a", ["backend/alembic/versions/"])
    pre = _item(client, key, "migration b", ["backend/alembic/versions/"])
    _code_node(db, dep["project_id"], "backend/alembic/versions/0001_init.py")
    _set(db, dep["id"], branch="gb/migration-a")

    _linked(client, key, dep["id"], pre["id"])
    assert len(_dep_links(db, dep["id"], pre["id"])) == 1


def test_a_shared_symbol_whose_file_is_on_the_base_does_not_refuse(client, auth, db):
    key = _key(client, auth)
    tp = "backend/app/services/items.py::_branch_only_paths"
    dep = _item(client, key, "fix the check", [tp])
    pre = _item(client, key, "earlier fix", [tp])
    _code_node(db, dep["project_id"], "backend/app/services/items.py")
    _set(db, dep["id"], branch="gb/fix-the-check")

    _linked(client, key, dep["id"], pre["id"])
    assert len(_dep_links(db, dep["id"], pre["id"])) == 1


def test_a_shared_directory_with_nothing_on_the_base_is_still_refused(client, auth, db):
    key = _key(client, auth)
    dep = _item(client, key, "new package", ["fleet/src/gbfleet/newpkg/", "fleet/README.md"])
    pre = _item(client, key, "package follow-up", ["fleet/src/gbfleet/newpkg/"])
    _code_node(db, dep["project_id"], "fleet/README.md")
    _code_node(db, dep["project_id"], "fleet/src/gbfleet/newpkg_other.py")  # a sibling, not under it
    _set(db, dep["id"], branch="gb/new-package")

    text = _refused(client, key, dep["id"], pre["id"])
    assert "fleet/src/gbfleet/newpkg/" in text and "exist only on" in text
    assert _dep_links(db, dep["id"], pre["id"]) == []


def test_a_shared_symbol_whose_file_is_not_on_the_base_is_still_refused(client, auth, db):
    key = _key(client, auth)
    tp = "web/src/views/Settings.tsx::SettingsPage"
    dep = _item(client, key, "settings page", [tp, "web/src/lib/api.ts"])
    pre = _item(client, key, "settings follow-up", [tp])
    _code_node(db, dep["project_id"], "web/src/lib/api.ts")
    _set(db, dep["id"], branch="gb/settings-page")

    text = _refused(client, key, dep["id"], pre["id"])
    assert tp in text and "exist only on" in text
