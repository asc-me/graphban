"""A drain held by a GitHub rate limit carries one notice, cleared after the reset.

GRPH-2633 (P134 "Seeing the GitHub budget"). The notice names the wait, a second post of
the same text does not add a row, empty text clears it, and no item status is written.

Sabotage: drop the empty-text clear in `post_rate_limit_notice` and the clear test still
has a live row. Drop the `rate_limit` dispatch in the drain-notices route and the post 422s.
"""
from __future__ import annotations

from app.models import Alert, Item
from app.services import keys as keys_svc

from tests.test_drain_leases import _item
from tests.test_drain_leases import drain  # noqa: F401  pytest fixture
from tests.test_drains import db, key, planner, proj  # noqa: F401  pytest fixtures

WAIT = ("waiting on GitHub's GraphQL limit for octocat until 2030-01-01T00:00:00+00:00")


def _post(client, key, text, drain_name="main"):
    return client.post(
        "/api/fleet/drain-notices",
        headers={"X-API-Key": key},
        json={"outcome": "rate_limit", "drain": drain_name, "text": text})


def test_the_rate_limit_notice_is_one_row_and_does_not_move_the_item(
        client, auth, db, proj, key, planner, drain):
    item_key = _item(client, auth, proj, "stays-done", drain["scope"])
    item = db.get(Item, keys_svc.resolve_item(db, item_key))
    item.status = "done"
    db.commit()

    first = _post(client, key, WAIT)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["posted"] is True
    assert body["text"] == WAIT
    db.expire_all()
    live = db.query(Alert).filter(
        Alert.kind == "drain_rate_limited", Alert.cleared_at.is_(None)).all()
    assert len(live) == 1
    assert live[0].item_id == "ratelimit:main"
    assert "octocat" in live[0].body
    db.refresh(item)
    assert item.status == "done"

    again = _post(client, key, WAIT)
    assert again.status_code == 200, again.text
    assert again.json()["posted"] is False
    db.expire_all()
    assert db.query(Alert).filter(
        Alert.kind == "drain_rate_limited", Alert.cleared_at.is_(None)).count() == 1

    cleared = _post(client, key, "")
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["cleared"] == 1
    db.expire_all()
    assert db.query(Alert).filter(
        Alert.kind == "drain_rate_limited", Alert.cleared_at.is_(None)).count() == 0
    db.refresh(item)
    assert item.status == "done"


def test_a_changed_wait_updates_the_live_row(client, auth, db, proj, key, planner, drain):
    assert _post(client, key, WAIT).json()["posted"] is True
    changed = WAIT.replace("GraphQL", "REST")
    assert _post(client, key, changed).json()["posted"] is True
    db.expire_all()
    live = db.query(Alert).filter(
        Alert.kind == "drain_rate_limited", Alert.cleared_at.is_(None)).all()
    assert len(live) == 1
    assert "REST" in live[0].body


def test_a_rate_limit_notice_without_a_drain_is_refused(client, auth, db, proj, key, planner):
    got = _post(client, key, WAIT, drain_name="")
    assert got.status_code == 422
