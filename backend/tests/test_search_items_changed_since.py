"""GRPH-3509. `search_items` `changed_since` answers with only what moved since the marker.

Sabotage: compare `updated_at` instead of versions in `items.changes_since` and the lapsed
lease and linked status cases fail; drop the `reset` reasons and the unknown marker returns
nothing and fails.
"""
from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Item, utcnow
from app.services import items as items_svc
from app.services import links as links_svc
from tests.test_cycle_item_reads import _key, _ok, _project

OPEN = ["next", "backlog", "blocked", "in_progress", "review"]


@pytest.fixture
def board(client, auth):
    """`(ask, ids, project, key)`: three open items and a changed_since call."""
    proj = _project(client, auth, "Deltas")
    key = _key(client, auth, proj, fleet=True)
    with SessionLocal() as db:
        ids = [items_svc.create_item(db, title=f"t{i}", project_id=proj, status="next").id
               for i in range(3)]

    def ask(marker="", **extra):
        return _ok(client, key, "search_items", {
            "changed_since": marker, "statuses": OPEN, "fields": "full", **extra})

    return ask, ids, proj, key


def _key_of(stored):
    with SessionLocal() as db:
        return db.get(Item, stored).key


def _finish(db, stored):
    """`done` without the attestation gate: what moved is what is under test."""
    db.get(Item, stored).status = "done"
    db.commit()


def _ids(reply):
    return [r["id"] for r in reply["results"]]


def test_the_first_call_returns_the_scope_and_the_second_nothing(board, monkeypatch):
    ask, ids, _, _ = board
    first = ask()
    assert first["reset"] == "first" and len(first["results"]) == 3 and first["total"] == 3
    assert all(r["version"] for r in first["results"]) and len(first["order"]) == 3

    from app import mcp_server
    rendered = []
    real = mcp_server._item_dict
    monkeypatch.setattr(mcp_server, "_item_dict", lambda i: rendered.append(i) or real(i))
    second = ask(first["marker"])
    assert second["results"] == [] and second["removed"] == [] and rendered == []
    assert "reset" not in second and "order" not in second and second["total"] == 3


def test_an_edit_a_new_item_and_one_that_left_are_each_reported(board):
    ask, ids, proj, _ = board
    marker = ask()["marker"]
    with SessionLocal() as db:
        items_svc.update_item(db, ids[0], title="edited")
        new = items_svc.create_item(db, title="new", project_id=proj, status="backlog").id
        _finish(db, ids[1])
    got = ask(marker)
    assert set(_ids(got)) == {_key_of(ids[0]), _key_of(new)}
    assert got["removed"] == [_key_of(ids[1])]
    assert _key_of(new) in got["order"] and _key_of(ids[1]) not in got["order"]


def test_a_lease_that_lapses_is_reported_with_nothing_written(board, monkeypatch):
    ask, ids, _, _ = board
    with SessionLocal() as db:
        item = db.get(Item, ids[0])
        item.status, item.claimed_by, item.claimed_at = "in_progress", "somebody", utcnow()
        db.commit()
        stamp = item.updated_at
    marker = ask()["marker"]
    assert ask(marker)["results"] == []
    later = utcnow() + timedelta(days=1)
    monkeypatch.setattr(items_svc, "utcnow", lambda: later)
    assert _ids(ask(marker)) == [_key_of(ids[0])]
    with SessionLocal() as db:
        assert db.get(Item, ids[0]).updated_at == stamp


def test_a_linked_items_status_change_is_reported(board):
    ask, ids, _, _ = board
    with SessionLocal() as db:
        links_svc.create_link(db, a=ids[0], b=ids[1], type_="semantic")
    marker = ask()["marker"]
    with SessionLocal() as db:
        _finish(db, ids[1])
    got = ask(marker)
    assert _ids(got) == [_key_of(ids[0])] and got["removed"] == [_key_of(ids[1])]


def test_a_marker_that_cannot_be_used_returns_everything_and_says_so(board, monkeypatch):
    ask, _, _, _ = board
    marker = ask()["marker"]
    for bad, reason, extra in (("not-a-marker", "unknown", {}), (marker, "scope", {"tags": ["x"]})):
        got = ask(bad, **extra)
        assert got["reset"] == reason
        assert len(got["results"]) == (0 if extra else 3)
    later = items_svc.time.time() + items_svc.MARKER_TTL_S + 60
    monkeypatch.setattr(items_svc.time, "time", lambda: later)
    got = ask(marker)
    assert got["reset"] == "expired" and len(got["results"]) == 3


def test_a_watched_done_item_is_reported_and_another_projects_is_not(board, client, auth):
    ask, ids, proj, _ = board
    elsewhere = _project(client, auth, "Elsewhere")
    with SessionLocal() as db:
        _finish(db, ids[2])
        hidden = items_svc.create_item(db, title="secret", project_id=elsewhere).id
    watch = [_key_of(ids[2]), _key_of(hidden), "NOPE-1"]
    got = ask(watch=watch)
    assert set(_ids(got)) == {_key_of(i) for i in ids}
    assert ask(got["marker"], watch=watch)["results"] == []
    with SessionLocal() as db:
        items_svc.update_item(db, ids[2], title="reworded")
    assert _ids(ask(got["marker"], watch=watch)) == [_key_of(ids[2])]


def test_an_edit_past_the_match_cap_is_reported(board):
    """The whole scope, including one row past the ordinary 10_000 cap, and an edit to
    that row. A cap that still says has_more=false returns the first 10_000, then an
    empty answer for the edit (GRPH-3509)."""
    from sqlalchemy import func, select

    from app import tagging
    from app.mcp_server import _SEARCH_MATCH_CAP
    from app.models import Item, Project

    ask, ids, proj, _ = board
    extra = _SEARCH_MATCH_CAP + 1 - len(ids)
    with SessionLocal() as db:
        project = db.get(Project, proj)
        start = (db.scalar(select(func.max(Item.number)).where(Item.project_id == proj)) or 0) + 1
        order = (db.scalar(select(func.max(Item.sort_order))) or 0) + 1
        db.add_all([
            Item(id=tagging.render(project.tag, "item", n), number=n, project_id=proj,
                 title=f"past-{n}", status="next", sort_order=order + (n - start))
            for n in range(start, start + extra)
        ])
        db.commit()
    first = ask(fields="lean")
    assert first["has_more"] is False and first["total"] == _SEARCH_MATCH_CAP + 1
    assert len(first["results"]) == first["total"] and len(first["order"]) == first["total"]
    boundary, beyond = first["order"][_SEARCH_MATCH_CAP - 1], first["order"][_SEARCH_MATCH_CAP]
    assert boundary in _ids(first) and beyond in _ids(first)
    with SessionLocal() as db:
        # `order` is rendered keys. At issue the stored id is that key.
        item = db.get(Item, beyond)
        assert item is not None and item.key == beyond
        items_svc.update_item(db, item.id, title="edited past the cap")
    second = ask(first["marker"], fields="lean")
    assert beyond in _ids(second) and boundary not in _ids(second)
    assert second["has_more"] is False and second["total"] == _SEARCH_MATCH_CAP + 1


def test_a_key_of_another_project_cannot_read_the_scope(board, client, auth):
    ask, _, proj, _ = board
    other = _key(client, auth, _project(client, auth, "Outsider"), fleet=True)
    got = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "search_items",
                   "arguments": {"changed_since": "", "project_id": proj}}},
        headers={"X-API-Key": other}).json()["result"]
    assert got["isError"], got
