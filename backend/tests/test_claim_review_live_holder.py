"""GRPH-2564 — a second reviewer took the review claim from one still working.

Seen on graphban-control (drain gbc-p30, GBC-595/584/587): the review hold lapsed 600 seconds
after it was first taken, whatever the holder's heartbeat. A careful review of a large diff
runs longer than that, so the item went back to the queue while its reviewer was still
reading; `until`'s next spawn took it, and the first reviewer's `sign_off` was refused after
it had done the whole review. GBC-587 went through at least three reviewers that way.

A hold now lapses when its holder stops heartbeating (GRPH-395/991), and in any case at the
ceiling (`review_hold_ceiling_seconds`) so a loop that never decides still lets go (GRPH-771).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services import fleet as fleet_svc
from app.services.items import DEFAULT_LEASE_SECONDS


def _mcp(client, key, name, args=None):
    r = client.post("/api/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args or {}}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Live reviewer"},
                       headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "fleet", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _agent(client, key, label) -> str:
    return _ok(_mcp(client, key, "register_agent",
                    {"branch": "gb/test", "label": label, "role_hint": "worker",
                     "capabilities": {"instance": label}}))["agent_id"]


def _item_in_review(client, key, proj, builder) -> str:
    # Effort 1: above the adversarial threshold a sign-off needs sabotage receipts, a
    # different gate from the one under test.
    made = _ok(_mcp(client, key, "create_item",
                    {"project_id": proj, "title": "a large diff", "effort": 1}))
    for status in ("in_progress", "review"):
        _ok(_mcp(client, key, "update_item",
                 {"project_id": proj, "id": made["id"], "status": status,
                  "agent_id": builder}))
    from app.db import SessionLocal
    from app.models import Item
    s = SessionLocal()
    try:
        s.get(Item, made["id"]).github_url = "https://github.com/o/r/pull/1"
        s.commit()
    finally:
        s.close()
    return made["id"]


def _age_hold(db, item_id: str, seconds: int) -> None:
    from app.models import Item
    db.expire_all()
    db.get(Item, item_id).review_claimed_at = (datetime.now(timezone.utc)
                                               - timedelta(seconds=seconds))
    db.commit()


def test_a_heartbeating_reviewer_keeps_its_claim_past_the_lease_and_signs_off(
        client, key, proj, db):
    """THE ACCEPTANCE TEST. A claims and heartbeats past 600s; B's `claim_review` does not get
    the item; A's `sign_off` passes.

    Sabotage: drop the liveness branch in `review_claim_lapse` (lapse on the lease whatever
    the holder's presence) and B takes the item and A's sign_off is refused."""
    from app.models import Item

    builder = _agent(client, key, "builder")
    a = _agent(client, key, "reviewer A")
    b = _agent(client, key, "reviewer B")
    item_id = _item_in_review(client, key, proj, builder)
    assert _ok(_mcp(client, key, "claim_review",
                    {"project_id": proj, "agent_id": a}))["claimed"]

    # Eleven minutes into a careful read — and still heartbeating.
    _age_hold(db, item_id, DEFAULT_LEASE_SECONDS + 60)
    _ok(_mcp(client, key, "heartbeat", {"agent_id": a}))

    got = _ok(_mcp(client, key, "claim_review", {"project_id": proj, "agent_id": b}))
    assert not got.get("claimed"), f"a live reviewer's item was handed on: {got}"
    db.expire_all()
    assert db.get(Item, item_id).review_claimed_by == a

    _ok(_mcp(client, key, "sign_off", {"project_id": proj, "id": item_id, "agent_id": a}))
    db.expire_all()
    row = db.get(Item, item_id)
    assert row.status == "done" and row.reviewed_by == a


def test_a_reviewer_that_stopped_heartbeating_still_loses_the_item(client, key, proj, db):
    """The other half (GRPH-395): a dead reviewer must not strand the item for the ceiling."""
    from app.models import Agent

    builder = _agent(client, key, "builder")
    dead = _agent(client, key, "the one that died")
    other = _agent(client, key, "somebody else")
    _item_in_review(client, key, proj, builder)
    _ok(_mcp(client, key, "claim_review", {"project_id": proj, "agent_id": dead}))

    db.get(Agent, dead).last_seen_at = (datetime.now(timezone.utc)
                                        - timedelta(seconds=fleet_svc.presence_ttl_seconds() + 30))
    db.commit()

    assert _ok(_mcp(client, key, "claim_review",
                    {"project_id": proj, "agent_id": other}))["claimed"]


def test_even_a_live_holder_lets_go_at_the_ceiling(client, key, proj, db):
    """GRPH-771 kept: a loop that polls and never decides is live by presence, so the ceiling
    is what returns the item. Sabotage: drop the ceiling check and the loop owns it forever."""
    builder = _agent(client, key, "builder")
    loop = _agent(client, key, "the loop")
    other = _agent(client, key, "somebody else")
    item_id = _item_in_review(client, key, proj, builder)
    _ok(_mcp(client, key, "claim_review", {"project_id": proj, "agent_id": loop}))

    _age_hold(db, item_id, fleet_svc.review_hold_ceiling_seconds() + 30)
    _ok(_mcp(client, key, "heartbeat", {"agent_id": loop}))

    from app.models import Item
    db.expire_all()
    assert fleet_svc.review_claim_lapse(db.get(Item, item_id)) == "age"
    assert _ok(_mcp(client, key, "claim_review",
                    {"project_id": proj, "agent_id": other}))["claimed"]


def test_the_ceiling_is_stated_and_longer_than_the_lease():
    assert fleet_svc.review_hold_ceiling_seconds() == 3600
    assert fleet_svc.review_hold_ceiling_seconds(100) == 600


def test_lapses_in_counts_to_the_ceiling_for_a_live_holder(client, key, proj, db):
    """The read a drain waits on must not say "lapses in 0s" about a hold that is still live —
    that is the sentence that sends the next reviewer in."""
    from app.models import Item

    builder = _agent(client, key, "builder")
    a = _agent(client, key, "reviewer A")
    item_id = _item_in_review(client, key, proj, builder)
    _ok(_mcp(client, key, "claim_review", {"project_id": proj, "agent_id": a}))
    _age_hold(db, item_id, DEFAULT_LEASE_SECONDS + 60)
    _ok(_mcp(client, key, "heartbeat", {"agent_id": a}))

    db.expire_all()
    hold = fleet_svc.review_hold_read(db.get(Item, item_id))
    assert hold["holder"] == a
    want = fleet_svc.review_hold_ceiling_seconds() - DEFAULT_LEASE_SECONDS - 60
    assert abs(hold["lapses_in"] - want) < 5


def test_a_holder_with_no_presence_is_still_left_to_the_lease(client, key, proj, db):
    """A human or bare credential has no heartbeat to keep the hold live; the lease decides."""
    from app.models import Item

    builder = _agent(client, key, "builder")
    item_id = _item_in_review(client, key, proj, builder)
    row = db.get(Item, item_id)
    row.review_claimed_by = "a-human-or-a-key"
    db.commit()
    _age_hold(db, item_id, DEFAULT_LEASE_SECONDS + 30)
    db.expire_all()
    assert fleet_svc.review_claim_lapse(db.get(Item, item_id)) == "age"
