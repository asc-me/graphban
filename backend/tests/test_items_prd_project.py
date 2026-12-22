"""A shared stored PRD id belongs to the caller's project when that project holds it.

``prds`` is keyed by ``(project_id, id)``. Legacy console ids such as ``PRD-2`` exist
in more than one project. The owner check used to ``db.scalar`` the first row with
that id, so ``collision_clusters``, ``search_items`` and ``create_item`` scoped to
the second project were told the PRD belonged to whichever project came back first
(GRPH-2741).

Sabotage: in ``_stored_prd_id``, replace the block that returns the row this project
holds with the old lookup, and keep the assignment that sets ``resolved`` from this
project's row when the global resolve is empty:

    owner = db.scalar(select(Prd.project_id).where(Prd.id == resolved))
    if owner and owner != project_id:
        raise ValueError(...)

The three calls below go red. The other project's row is inserted first, and seeded
core already holds ``PRD-2``, so the single row the scalar returns is not this project.
"""
from __future__ import annotations

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Item, Prd


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


def _err(res) -> dict:
    assert res.get("isError"), res
    return res["structuredContent"]["error"]


def _project(client, auth, name, tag) -> str:
    r = client.post("/api/projects", json={"name": name, "tag": tag}, headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _key(client, auth, project_id) -> str:
    r = client.post("/api/api-keys", json={
        "name": "k", "scopes": ["read", "write"], "project_id": project_id,
    }, headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()["plaintext"]


def _console_prd(db, project_id, title) -> None:
    db.add(Prd(
        id="PRD-2", number=2, project_id=project_id, title=title,
        status="draft", version="v0.1", body="", linked=[],
    ))
    db.commit()


def _db():
    return SessionLocal()


def test_a_shared_prd_id_is_the_callers_when_that_project_holds_it(client, auth):
    """``PRD-2`` in two projects. The other row is inserted first.

    ``collision_clusters``, ``search_items`` and ``create_item`` scoped to the second
    project with ``prd_id`` ``PRD-2`` all succeed, and the same three succeed with that
    project's display key — the spelling a ``--prd PRD-2`` drain sends after
    ``get_prd`` resolves it.
    """
    other = _project(client, auth, "Other Ledger", "OTHR")
    second = _project(client, auth, "This Ledger", "MINE")
    db = _db()
    try:
        _console_prd(db, other, "Other copy")
        _console_prd(db, second, "This copy")
        mine = db.get(Prd, (second, "PRD-2"))
        assert mine is not None and mine.key == "MINE-P2"
    finally:
        db.close()

    key = _key(client, auth, second)
    created = _ok(_mcp(client, key, "create_item", {
        "title": "on our PRD-2", "status": "next", "prd_id": "PRD-2",
    }))
    # A shared stored id does not render: LedgerSession.get refuses the guess, so the
    # reply falls back to the frozen id. Either spelling is this project's row. The
    # other project's key is the failure.
    assert created["prd_id"] in ("MINE-P2", "PRD-2"), created
    assert created["project_id"] == second
    item_key = created["id"]

    db = _db()
    try:
        stored = db.scalar(select(Item.prd_id).where(Item.project_id == second,
                                                      Item.title == "on our PRD-2"))
        assert stored == "PRD-2", stored
    finally:
        db.close()

    found = _ok(_mcp(client, key, "search_items", {"prd_id": "PRD-2"}))
    assert item_key in [row["id"] for row in found["results"]], found
    clusters = _ok(_mcp(client, key, "collision_clusters", {"prd_id": "PRD-2"}))
    members = [i for c in clusters["clusters"] for i in c["items"]]
    assert item_key in members, clusters

    for spelling in ("PRD-2", "MINE-P2"):
        again = _ok(_mcp(client, key, "search_items", {"prd_id": spelling}))
        assert item_key in [row["id"] for row in again["results"]], spelling
        again_clusters = _ok(_mcp(client, key, "collision_clusters", {"prd_id": spelling}))
        again_members = [i for c in again_clusters["clusters"] for i in c["items"]]
        assert item_key in again_members, spelling
    second_item = _ok(_mcp(client, key, "create_item", {
        "title": "display key", "status": "next", "prd_id": "MINE-P2",
    }))
    assert second_item["prd_id"] in ("MINE-P2", "PRD-2"), second_item
    assert second_item["project_id"] == second
    db = _db()
    try:
        stored = db.scalar(select(Item.prd_id).where(Item.project_id == second,
                                                      Item.title == "display key"))
        assert stored == "PRD-2", stored
    finally:
        db.close()


def test_a_shared_prd_id_the_caller_does_not_hold_is_still_refused(client, auth):
    """The other half. ``PRD-2`` in two projects, neither of them the caller.

    A global resolve of that id is empty — two rows, so it is not a guess — and
    storing the string as given would freeze a cross-project reference. The three
    calls refuse.
    """
    other = _project(client, auth, "First Copy", "FRST")
    second = _project(client, auth, "Second Copy", "SCND")
    lone = _project(client, auth, "No Copy", "LONE")
    db = _db()
    try:
        _console_prd(db, other, "First")
        _console_prd(db, second, "Second")
    finally:
        db.close()

    key = _key(client, auth, lone)
    for name, args in (
        ("collision_clusters", {"prd_id": "PRD-2"}),
        ("search_items", {"prd_id": "PRD-2"}),
        ("create_item", {"title": "borrowed", "status": "next", "prd_id": "PRD-2"}),
    ):
        err = _err(_mcp(client, key, name, args))
        assert err["code"] == "validation", err
        assert "belongs to project" in err["message"], err
        assert repr(lone) in err["message"], err
