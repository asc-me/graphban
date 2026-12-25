"""GRPH-3029: moving an item from `blocked` to `review` settles its old blocker.

A planner did what a blocker asked and moved the item to `review`. The blocker text stayed,
so the row read as waiting on a person-only step and every reviewer was refused it. The move
now follows the rule of the move to `next` (GRPH-1961): clear it with a note, or refuse.

Sabotage: take `review` out of `LEAVING_BLOCKED_STATUSES`. The first three tests go red.
"""
from __future__ import annotations

from app.services import fleet as fleet_svc
from app.services import items as items_svc
from tests.test_claim_review_not_yet import _ready
from tests.test_delegation import (  # noqa: F401 — fixtures
    _mcp, _ok, _stored, db, key, proj)
from tests.test_pr_unlinked_review import _reviewer

PROSE = "Needs a person: register the domain, then move this to review"


def _block(client, key, db, item, text) -> None:
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "blocked", "blocker": text}))
    row = _stored(db, item)
    assert (row.status, row.blocker) == ("blocked", text)


def test_blocked_to_review_clears_the_blocker_and_a_reviewer_is_handed_the_item(
        client, key, proj, db):
    planner, item = _ready(client, key, db)
    _block(client, key, db, item, PROSE)

    moved = _ok(_mcp(client, key, "update_item",
                     {"id": item, "status": "review", "agent_id": planner}))
    assert moved["status"] == "review"
    # The reply to the move says what it cleared.
    assert f"blocker cleared on leaving blocked: {PROSE}" in [
        e.get("detail") for e in moved["evidence"]]

    row = _stored(db, item)
    assert row.blocker == ""
    assert "review_needs_person" not in items_svc.item_dict(row)
    reviewer = _reviewer(client, key, proj, db, planner, "reviewer")
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer}))
    assert got["claimed"] and got["item"]["id"] == item, got


def test_blocked_to_review_is_refused_while_the_blocker_names_an_open_item(
        client, key, proj, db):
    planner, item = _ready(client, key, db)
    dep = items_svc.create_item(db, project_id=proj, title="the parser it needs")
    text = f"needs {dep.key}"
    _block(client, key, db, item, text)

    got = _mcp(client, key, "update_item",
               {"id": item, "status": "review", "agent_id": planner})
    assert got.get("isError"), got
    err = got["structuredContent"]["error"]
    assert err["code"] == "conflict"
    assert dep.key in err["message"] and 'blocker=""' in err["message"]
    row = _stored(db, item)
    assert (row.status, row.blocker) == ("blocked", text)

    # What the refusal names is what works.
    moved = _ok(_mcp(client, key, "update_item", {
        "id": item, "status": "review", "blocker": "", "agent_id": planner}))
    assert moved["status"] == "review"
    assert "review_needs_person" not in items_svc.item_dict(_stored(db, item))


def test_patch_blocked_to_review_clears_the_blocker(client, auth, db):
    it = items_svc.create_item(db, project_id="core", title="waits", status="blocked")
    items_svc.update_item(db, it.id, blocker=PROSE)
    r = client.patch(f"/api/items/{it.id}", json={"status": "review"}, headers=auth)
    assert r.status_code == 200, r.text
    db.refresh(it)
    assert (it.status, it.blocker) == ("review", "")


def test_a_blocker_set_while_in_review_still_holds_the_review(client, key, proj, db):
    """Sabotage: clear the blocker on any write that ends in `review`. This goes red."""
    planner, item = _ready(client, key, db)
    _ok(_mcp(client, key, "update_item",
             {"id": item, "blocker": PROSE, "agent_id": planner}))
    # A later write that repeats the status is not a move out of `blocked`.
    _ok(_mcp(client, key, "update_item",
             {"id": item, "status": "review", "agent_id": planner}))

    row = _stored(db, item)
    assert (row.status, row.blocker) == ("review", PROSE)
    assert items_svc.item_dict(row)["review_needs_person"].startswith(
        "review_skipped: blocked by a person-only step: Needs a person")
    reviewer = _reviewer(client, key, proj, db, planner, "reviewer")
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer}))
    assert not got["claimed"], got
    assert [(w["item"], w["rule"]) for w in fleet_svc.review_withheld(
        db, agent_id=reviewer, project_id=proj)] == [
        (item, fleet_svc.WITHHELD_NEEDS_PERSON)]
