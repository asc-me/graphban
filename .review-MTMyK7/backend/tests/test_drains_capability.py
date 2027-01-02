"""A host without push seats nothing, and a record with no gh host carries one notice.

GRPH-2599. An explicit capability list without `push` refuses the cluster lease
and says so on the declaration. NULL still grants. The capability notice names
`gh` and the waiting items, a second post of the same text does not add a row,
an empty list clears it, and the item's status is not written.

Sabotage: drop the `push` check in `cluster_lease` and the refuse test grants.
Drop the empty-list clear in `post_capability_notice` and the clear test still
has a live row. Drop `_note_lacks_push` on the renew return and the renewing
declaration no longer carries a reason.
"""
from __future__ import annotations

from datetime import timedelta

from app.models import Alert, Item
from app.services import drains as drains_svc
from app.services import keys as keys_svc

from tests.test_drain_leases import T0, _item
from tests.test_drain_leases import drain  # noqa: F401  pytest fixture
from tests.test_drains import db, key, planner, proj  # noqa: F401  pytest fixtures


def test_an_explicit_list_without_push_seats_nothing(db, proj, planner, drain):
    """The declaration says so, and the lease is refused. NULL still grants."""
    item = drain["items"][0]
    declared = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        capabilities=["gh"], renew_leases=False, update_offer=False, now=T0)
    assert declared["reason"] == drains_svc.SEATING_LACKS_PUSH
    refused = drains_svc.cluster_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main", items=[item],
        host=planner, now=T0 + timedelta(seconds=1))
    assert refused["granted"] is False
    assert refused["reason"] == drains_svc.LACKS_PUSH
    assert drains_svc.list_drains(db, proj)[0]["leases"] == []

    granted = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        capabilities=["gh", "push"], renew_leases=False, update_offer=False,
        now=T0 + timedelta(seconds=2))
    assert "reason" not in granted
    took = drains_svc.cluster_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main", items=[item],
        host=planner, now=T0 + timedelta(seconds=3))
    assert took["granted"] is True


def test_a_renewing_declaration_without_push_still_says_so(db, proj, planner, drain):
    """The default cycle renews leases, and that return says the list lacks push.

    The stamp path (`renew_leases=False`) is a different return. Dropping the note
    on the renew return leaves this green if only the stamp path is asserted.
    """
    declared = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        capabilities=["gh"], now=T0)
    assert declared["accepted"] is True
    assert declared["reason"] == drains_svc.SEATING_LACKS_PUSH


def test_a_null_capability_list_still_grants_a_cluster(db, proj, planner, drain):
    declared = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        renew_leases=False, update_offer=False, now=T0)
    assert "reason" not in declared
    took = drains_svc.cluster_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main",
        items=[drain["items"][0]], host=planner, now=T0 + timedelta(seconds=1))
    assert took["granted"] is True


def _post(client, key, items):
    return client.post(
        "/api/fleet/drain-notices",
        headers={"X-API-Key": key},
        json={"outcome": "capability", "drain": "main", "condition": "gh",
              "open_items": [{"item": i, "reason": "waiting on gh"} for i in items]})


def test_the_capability_notice_names_gh_and_does_not_move_the_item(
        client, auth, db, proj, key, planner, drain):
    """One row. The same text again does not add one. Empty items clear it.

    The sentence the route returns is what a person reads.
    """
    item_key = _item(client, auth, proj, "stays-done", drain["scope"])
    item = db.get(Item, keys_svc.resolve_item(db, item_key))
    item.status = "done"
    db.commit()

    first = _post(client, key, [item_key])
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["posted"] is True
    assert "gh" in body["text"] and item_key in body["text"]
    assert "No host of drain main declares gh" in body["text"]
    db.expire_all()
    live = db.query(Alert).filter(
        Alert.kind == "drain_capability", Alert.cleared_at.is_(None)).all()
    assert len(live) == 1
    assert live[0].item_id == "capability:main:gh"
    db.refresh(item)
    assert item.status == "done"

    again = _post(client, key, [item_key])
    assert again.status_code == 200, again.text
    assert again.json()["posted"] is False
    db.expire_all()
    assert db.query(Alert).filter(
        Alert.kind == "drain_capability", Alert.cleared_at.is_(None)).count() == 1

    cleared = _post(client, key, [])
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["cleared"] == 1
    assert "no longer waits on gh" in cleared.json()["text"]
    db.expire_all()
    assert db.query(Alert).filter(
        Alert.kind == "drain_capability", Alert.cleared_at.is_(None)).count() == 0
    db.refresh(item)
    assert item.status == "done"
