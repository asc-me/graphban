"""One view of a drain's hosts (GRPH-2600).

`fleet_status.drains[]` is the caller every surface reads: the Fleet page, and
`gbfleet drain status`. These tests go through that call. A helper that returned
the fields while `fleet_status` dropped them would still be green here — the
assertions read `status["drains"]`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models import Agent
from app.services import drains as drains_svc
from app.services import fleet as fleet_svc

from tests.test_drains import _mcp, _ok  # noqa: F401
from tests.test_drain_leases import drain, host_b  # noqa: F401
from tests.test_drains import db, key, planner, proj  # noqa: F401


def _status(client, key, planner):
    return _ok(_mcp(client, key, "fleet_status", {"agent_id": planner, "view": "roster"}))


def _declare(db, proj, agent, host, *, capabilities=None, scopes=None, keep=(), seats=1, now=None):
    kwargs = {}
    if capabilities is not None:
        kwargs["capabilities"] = capabilities
    return drains_svc.declare_host(
        db, project_id=proj, agent_id=agent, drain_ref="main", host=host,
        capacity=2, adapters=["claude"], seats=seats, keep=keep, scopes=scopes,
        now=now, **kwargs)


def test_fleet_status_lists_each_host_and_whether_the_record_can_merge(
        client, db, proj, key, planner, host_b, drain):
    """The record, not the host row, carries capable_merger. A live host without
    gh does not clear it; one live host that declares gh does."""
    scope = drain["scope"]
    item = drain["items"][0]
    drains_svc.update_settings(db, project_id=proj, ref="main",
                               settings={"merge": True, "allows": ["psql"]})
    now = datetime.now(timezone.utc)
    assert drains_svc.cluster_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main", items=[item],
        host="box-a", now=now)["granted"]
    _declare(db, proj, planner, "box-a", capabilities=["push"],
             keep=[{"item": item, "branch": "gb/w"}], now=now)
    _declare(db, proj, host_b, "box-b", capabilities=["gh", "psql"],
             scopes=[scope], now=now, seats=0)
    held = drains_svc.merger_lease(db, project_id=proj, agent_id=host_b, drain_ref="main",
                                   now=now)
    assert held["held"] is True

    [row] = _status(client, key, planner)["drains"]
    assert row["capable_merger"] is True
    hosts = {h["host"]: h for h in row["hosts"]}
    box_a, box_b = hosts["box-a"], hosts["box-b"]
    assert box_a["serves"] == "all"
    assert box_a["capabilities"] == ["push"] and box_a["capabilities_known"] is True
    assert box_a["missing"] == ["psql", "gh"]
    assert box_a["leases"] == [item] and box_a["leased_items"] == 1
    assert box_a["holds_merger"] is False and box_a["live"] is True
    assert box_a["seats"] == 1 and box_a["seen_at"]
    assert box_b["serves"] == [scope]
    assert box_b["capabilities"] == ["gh", "psql"]
    assert box_b["missing"] == []
    assert box_b["holds_merger"] is True and box_b["leases"] == []
    # The same object the page reads. A second builder of the dict would drift.
    assert fleet_svc.fleet_status(db, proj, roster_only=True)["drains"] == [row]


def test_no_live_host_declaring_gh_is_not_a_capable_merger(
        client, db, proj, key, planner, drain):
    """A dead host that still lists gh, and a live host whose capabilities were
    never measured, are both 'no capable merger'. NULL is not has-gh."""
    past = datetime.now(timezone.utc) - timedelta(seconds=400)
    _declare(db, proj, planner, "box-old", capabilities=["gh"], now=past, seats=0)
    [row] = _status(client, key, planner)["drains"]
    assert row["capable_merger"] is False
    [host] = row["hosts"]
    assert host["live"] is False and host["holds_merger"] is False
    assert host["capabilities"] == ["gh"]

    fresh = _ok(_mcp(client, key, "register_agent",
                     {"label": "unread", "role_hint": "planner"}))["agent_id"]
    _declare(db, proj, fresh, "box-unread", seats=0)
    [row] = _status(client, key, planner)["drains"]
    assert row["capable_merger"] is False
    unread = next(h for h in row["hosts"] if h["host"] == "box-unread")
    assert unread["capabilities"] == [] and unread["capabilities_known"] is False
    assert unread["missing"] is None and unread["live"] is True
    assert unread["serves"] == "all"


def test_a_run_draining_a_scope_without_a_host_row_is_unjoined(
        client, db, proj, key, planner, drain):
    """After join-instead-of-duplicate, a `{prd}` registration with no host row
    is an older gbfleet. A `{drain}` registration has joined. A host row wins
    over the scope. A run last seen outside the lease window is not listed,
    and an empty list is the look that found none of those."""
    scope = drain["scope"]
    _declare(db, proj, planner, "box-a", capabilities=["gh"], seats=0)
    old = _ok(_mcp(client, key, "register_agent", {
        "label": "old-until", "role_hint": "planner",
        "capabilities": {"host": "old-box", "scope": {"prd": scope}},
    }))["agent_id"]
    joined = _ok(_mcp(client, key, "register_agent", {
        "label": "joined-until", "role_hint": "planner",
        "capabilities": {"host": "joined-box", "scope": {"drain": "main"}, "gbfleet": "0.18.77"},
    }))["agent_id"]
    other = _ok(_mcp(client, key, "register_agent", {
        "label": "other-prd", "role_hint": "planner",
        "capabilities": {"host": "other-box", "scope": {"prd": "NOPE-P9"}, "gbfleet": "0.18.77"},
    }))["agent_id"]
    stale = _ok(_mcp(client, key, "register_agent", {
        "label": "stale-until", "role_hint": "planner",
        "capabilities": {"host": "stale-box", "scope": {"prd": scope}, "gbfleet": "0.0.1"},
    }))["agent_id"]
    # The host's own registration also names the scope. It has a host row, so it
    # is not an unjoined run.
    row = db.get(Agent, planner)
    row.capabilities = {"host": "box-a", "scope": {"prd": scope}, "gbfleet": "0.18.77"}
    gone = db.get(Agent, stale)
    gone.last_seen_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db.commit()

    [record] = _status(client, key, planner)["drains"]
    assert record["unjoined"] == [{
        "host": "old-box", "agent_id": old, "version": "unknown",
        "scope": scope, "seen_at": record["unjoined"][0]["seen_at"],
    }]
    assert record["unjoined"][0]["seen_at"]
    listed = {u["agent_id"] for u in record["unjoined"]}
    assert joined not in listed and other not in listed and planner not in listed
    assert stale not in listed
