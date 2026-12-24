"""An item's PRD reference is owned by the row the key names (GRPH-2723).

Stored PRD ids are unique per PROJECT, not per box (GRPH-2537): core's seeded ``PRD-2``
and two projects' own console-allocated ``PRD-2`` are three rows. ``_stored_prd_id``
resolved the key to the stored id and then read ``project_id`` off an unordered scalar
over every row holding that id — so a project's own display key was refused as another
project's PRD whenever the scalar happened to land on core's copy. GRPH-2718 scoped the
delegate/drain/get_prd lookups; this is the item-reference path.

The load-bearing pair: the owner's own key must FREEZE the shared id (a refusal would
also "fix" the bug by breaking every shared-id reference), and a foreign key must stay
refused even when the caller holds its own copy of the same stored id — a check scoped
to the caller's project alone would find that copy and accept the foreign key.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select


@pytest.fixture()
def shared(client, auth):
    """Core's seeded PRD-2 plus two projects each holding their own PRD-2.

    B is seeded before A so the old unordered scalar lands on core's copy first
    (SQLite rowid order) — the exact refusal the bug produced, reproducible.
    """
    from app.db import SessionLocal
    from app.models import Prd

    a = client.post("/api/projects", json={"name": "Shared Alpha"}, headers=auth).json()["id"]
    b = client.post("/api/projects", json={"name": "Shared Beta"}, headers=auth).json()["id"]
    db = SessionLocal()
    try:
        # Controls: without core's copy the id is not shared, and without ambiguity
        # "excluded" and "never existed" are the same observation.
        assert db.get(Prd, ("core", "PRD-2")) is not None, "the seed lost core's PRD-2"
        for pid in (b, a):
            db.add(Prd(id="PRD-2", number=2, project_id=pid, title=f"spec of {pid}",
                       status="draft", version="v0.1", body="## D1\n\nwork", linked=[]))
        db.commit()
        rendered = {pid: db.get(Prd, (pid, "PRD-2")).key for pid in (a, b)}
        assert db.get(Prd, "PRD-2") is None, "the stored id is not shared; nothing to prove"
        assert rendered[a] != "PRD-2" and rendered[b] != "PRD-2"
        return {"a": a, "b": b, "a_key": rendered[a], "b_key": rendered[b]}
    finally:
        db.close()


def _stored_prd_id_of(item_id: str) -> str | None:
    from app.db import SessionLocal
    from app.models import Item

    db = SessionLocal()
    try:
        return db.scalar(select(Item.prd_id).where(Item.id == item_id))
    finally:
        db.close()


def test_the_owners_key_freezes_the_shared_stored_id(client, auth, shared):
    """Acceptance 1: create_item in A with A's display key stores PRD-2 and does not
    raise, even though core and B hold the same stored id."""
    r = client.post("/api/items", headers=auth,
                    json={"title": "mine", "project_id": shared["a"],
                          "prd_id": shared["a_key"]})
    assert r.status_code == 201, r.text
    assert _stored_prd_id_of(r.json()["id"]) == "PRD-2", (
        "the live key must freeze to the stored id, not be written through as given")


def test_a_foreign_key_is_refused_even_when_the_caller_holds_the_same_id(client, auth, shared):
    """Acceptance 2: B holds its own PRD-2, but A's key names A's row. Ownership comes
    from the row the key names — a check scoped to the caller's project would find B's
    copy and accept the foreign key."""
    r = client.post("/api/items", headers=auth,
                    json={"title": "borrowed", "project_id": shared["b"],
                          "prd_id": shared["a_key"]})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert "belongs to project" in detail
    assert shared["a"] in detail, f"the refusal must name the key's owner: {detail}"


def test_update_item_refuses_the_foreign_key_and_accepts_the_own(client, auth, shared):
    """The second door (update freezes prd_id too), with its positive control: a gate
    that refused every shared-id reference would pass the refusal half alone."""
    mine = client.post("/api/items", headers=auth,
                       json={"title": "clean", "project_id": shared["b"]})
    assert mine.status_code == 201, mine.text
    item_id = mine.json()["id"]

    r = client.patch(f"/api/items/{item_id}", headers=auth,
                     json={"prd_id": shared["a_key"]})
    assert r.status_code == 422, r.text
    assert "belongs to project" in r.json()["detail"]

    ok = client.patch(f"/api/items/{item_id}", headers=auth,
                      json={"prd_id": shared["b_key"]})
    assert ok.status_code == 200, ok.text
    assert _stored_prd_id_of(item_id) == "PRD-2"


def test_a_bare_shared_id_is_stored_as_given_in_a_project_that_holds_it(client, auth, shared):
    """Acceptance 3: a bare stored id shared by three rows is not assigned by picking an
    arbitrary project_id. It names nothing unique, so it degrades to store-as-given —
    which is a valid reference in each project that holds it, and must not raise."""
    for pid in (shared["a"], shared["b"]):
        r = client.post("/api/items", headers=auth,
                        json={"title": f"bare in {pid}", "project_id": pid,
                              "prd_id": "PRD-2"})
        assert r.status_code == 201, r.text
        assert _stored_prd_id_of(r.json()["id"]) == "PRD-2"


def test_a_legacy_key_to_a_shared_id_resolves_within_the_callers_project(client, auth, shared):
    """The one path with no row to read an owner from: the legacy map resolves a key
    whose stored id is shared. The caller's own project is not a guess (get_prd's rule,
    GRPH-2674); a project holding no copy is still refused as cross-project."""
    from app.db import SessionLocal
    from app.models import LegacyEntityKey

    c = client.post("/api/projects", json={"name": "Shared Gamma"}, headers=auth).json()["id"]
    db = SessionLocal()
    try:
        db.add(LegacyEntityKey(old_key="PRD-90", entity_type="prd", entity_id="PRD-2",
                               project_id=shared["a"]))
        db.commit()
    finally:
        db.close()

    mine = client.post("/api/items", headers=auth,
                       json={"title": "legacy mine", "project_id": shared["a"],
                             "prd_id": "PRD-90"})
    assert mine.status_code == 201, mine.text
    assert _stored_prd_id_of(mine.json()["id"]) == "PRD-2"

    theirs = client.post("/api/items", headers=auth,
                         json={"title": "legacy borrowed", "project_id": c,
                               "prd_id": "PRD-90"})
    assert theirs.status_code == 422, theirs.text
    assert "belongs to project" in theirs.json()["detail"]
