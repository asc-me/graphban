"""A walk clause is never a build item's acceptance (GRPH-2122).

P110's Acceptance ended "Walk item (not build acceptance): one real `gban server install`
… reaches the New project wizard", and decompose put it on the build item "Install
command — First account". No reviewer can walk a live system, and a clause like that
burned ~100 reviewer seats on P95 (GRPH-1830).
"""
from sqlalchemy import select

from app.models import Item, Link
from app.services import prds as prd_svc
from tests.decompose_call import decompose


_WALK = ("Walk item (not build acceptance): one real `gban server install` on a clean "
         "laptop account reaches the install wizard")

_BODY = f"""\
# Installer

## Install command
The install command writes the config file and starts the server.

## First account
The first account form creates the owner account.

## Acceptance
- The install command writes the config file
- {_WALK}
- The first account form creates the owner account
"""


def _prd(client, auth):
    return client.post("/api/prds", json={"title": "Installer", "body": _BODY},
                       headers=auth).json()


def test_a_walk_clause_is_on_no_proposal_or_piece(client, auth):
    prd = _prd(client, auth)
    dry = decompose(client, auth, prd["id"])
    assert dry["walk_clauses"] == [_WALK]
    assert dry["walk_item"] is None
    by = {p["section"]: p for p in dry["proposals"]}
    assert by["Install command"]["acceptance"] == ["The install command writes the config file"]
    assert by["First account"]["acceptance"] == [
        "The first account form creates the owner account"]
    for p in dry["proposals"]:
        assert _WALK not in p["acceptance"]
        assert _WALK not in p["description"]
        for sub in p.get("sub_items") or []:
            assert _WALK not in sub.get("clauses", [])
    assert _WALK not in dry["unassigned_clauses"]


def test_walk_markers():
    assert prd_svc.is_walk_clause("Walk: sign in on prod")
    assert prd_svc.is_walk_clause("**Walk item** (not build acceptance): x")
    assert prd_svc.is_walk_clause("walk item: x")
    assert not prd_svc.is_walk_clause("Walking the tree visits every node")
    assert not prd_svc.is_walk_clause("The walk of the tree visits every node")


def test_create_files_one_blocked_walk_item_depending_on_each_build_item(client, auth):
    from app.db import SessionLocal
    from tests.prd_approve import approve_id

    prd = _prd(client, auth)
    approve_id(prd["id"])
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True)
        assert out["walk_clauses"] == [_WALK]
        walk = db.scalars(select(Item).where(
            Item.prd_id == prd["id"], Item.blocker == "waiting on the owner to walk it")).one()
        assert out["walk_item"] == walk.key
        assert walk.id not in out["created"]
        assert walk.status == "blocked"
        assert walk.blocker == "waiting on the owner to walk it"
        assert f"- {_WALK}" in walk.description
        build = list(out["created"])
        assert len(build) == 2
        for iid in build:
            assert _WALK not in (db.get(Item, iid).description or "")
        deps = {row.b for row in db.scalars(select(Link).where(
            Link.a == walk.id, Link.type == "dependency"))}
        assert deps == set(build)

        # A rerun files no second walk item.
        again = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True)
        assert again["walk_item"] == walk.key
        walks = list(db.scalars(select(Item).where(
            Item.prd_id == prd["id"], Item.blocker == "waiting on the owner to walk it")))
        assert len(walks) == 1
    finally:
        db.close()
