"""GRPH-2117 — a restarted drain is not refused by its own previous run's open delegation.

A service drain registers a new supervisor agent on every restart. The run that delegated an
item and the run that comes back to it are different ids on the same worktree, and D14 let
only the row's own delegator withdraw it. The restarted drain was refused by itself and
stalled until the lease ran out.

Sabotage: drop the `_predecessor_on_worktree` clause from `delegate`'s D14 branch and
`test_a_restarted_supervisor_on_the_same_worktree_withdraws_its_predecessors_row` fails with
the old "already has an open delegation" refusal. Make the helper ignore presence, worktree
or the claimed child and the matching refusal test fails.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from app.models import Agent, Delegation
from app.services import delegation as dsvc
from app.services import fleet as fleet_svc
from app.services import items as items_svc

WT = "/tmp/gbfleet/drain-wt"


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


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Restart"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "shared", "project_id": proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _supervisor(client, key, label, worktree=WT, **kw) -> str:
    return _ok(_mcp(client, key, "register_agent", {
        "branch": "gb/drain", "label": label, "worktree": worktree, **kw}))["agent_id"]


def _item(client, key) -> str:
    return _ok(_mcp(client, key, "create_item", {
        "title": "delegate me", "status": "next",
        "touchpoints": ["backend/app/x.py"]}))["id"]


def _delegate(client, key, item_id, who, **kw):
    return _mcp(client, key, "delegate", {"id": item_id, "lane": "backend", "tier": "cheap",
                                          "agent_id": who, **kw})


def _offline(db, agent_id: str) -> None:
    a = db.get(Agent, agent_id)
    a.last_seen_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.commit()


def _row(db, delegation_id: str) -> Delegation:
    db.expire_all()
    return db.get(Delegation, delegation_id)


def test_a_restarted_supervisor_on_the_same_worktree_withdraws_its_predecessors_row(
        client, key, db):
    item = _item(client, key)
    a = _supervisor(client, key, "drain-run-1")
    first = _ok(_delegate(client, key, item, a))
    _offline(db, a)
    b = _supervisor(client, key, "drain-run-2")
    assert b != a
    second = _ok(_delegate(client, key, item, b))
    assert second["withdrew"] == first["delegation_id"]
    old = _row(db, first["delegation_id"])
    assert old.closed_reason == "withdrawn"
    assert dsvc.state(old) == "closed"
    new = _row(db, second["delegation_id"])
    assert new.delegated_by == b and dsvc.state(new) == "open"


def test_a_live_predecessor_on_the_same_worktree_is_still_refused(client, key, db):
    item = _item(client, key)
    a = _supervisor(client, key, "drain-run-1")
    first = _ok(_delegate(client, key, item, a))
    b = _supervisor(client, key, "drain-run-2")
    e = _err(_delegate(client, key, item, b))
    assert e["code"] == "conflict"
    assert "already has an open delegation" in e["message"]
    assert first["delegation_id"] in e["message"]
    assert dsvc.state(_row(db, first["delegation_id"])) == "open"


def test_an_offline_predecessor_on_another_worktree_is_still_refused(client, key, db):
    item = _item(client, key)
    a = _supervisor(client, key, "elsewhere", worktree="/tmp/gbfleet/other-wt")
    first = _ok(_delegate(client, key, item, a))
    _offline(db, a)
    b = _supervisor(client, key, "drain-run-2")
    e = _err(_delegate(client, key, item, b))
    assert e["code"] == "conflict"
    assert "already has an open delegation" in e["message"]
    assert dsvc.state(_row(db, first["delegation_id"])) == "open"


def test_a_row_a_child_has_claimed_is_still_refused(client, key, proj, db):
    item = _item(client, key)
    a = _supervisor(client, key, "drain-run-1")
    first = _ok(_delegate(client, key, item, a))
    _, code = fleet_svc.issue_enrolment(db, project_id=proj, role="worker", minted_by=a)
    child = _ok(_mcp(client, key, "register_agent", {
        "branch": "gb/child", "label": "child", "enrolment_code": code}))["agent_id"]
    assert items_svc.claim_item(db, item, child) is not None
    row = _row(db, first["delegation_id"])
    assert row.agent_id == child
    _offline(db, a)
    b = _supervisor(client, key, "drain-run-2")
    e = _err(_delegate(client, key, item, b))
    assert e["code"] == "conflict"
    row = _row(db, first["delegation_id"])
    assert row.agent_id == child and not row.closed_reason
    # The rule itself never adopts a claimed row, whatever the item's status says.
    assert not dsvc._predecessor_on_worktree(
        db, agent=db.get(Agent, b), row=row,
        lease_seconds=items_svc.DEFAULT_LEASE_SECONDS, now=datetime.now(timezone.utc))
