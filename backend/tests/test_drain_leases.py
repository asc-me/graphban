"""Hosts attached to one drain, and the clusters each leases (GRPH-2411, P122 "Outposts").

Acceptance: "Two hosts attached to one drain never build the same cluster. When one host stops,
its leased work becomes available to the other after lease expiry." What these tests pin:

- a cluster is granted whole to one host; a second host asking for it, or for any cluster that
  shares an item with it, is refused whole and told who holds it — nothing of it is written;
- two sessions asking at the same instant: exactly one is granted;
- a host that stops renewing lapses after the presence timeout (or the drain's own window), and
  the other host then takes the work; a lapsed item with a branch is offered as `lapsed` and
  taken only on `takeover`, and the old holder, back, is refused;
- a moved branch holds the cluster for a person: its open items are blocked, its rows go;
- `declare_host` writes the host's capacity, adapters and seats, renews what it keeps and gives
  back the rest; the drain record carries both, which the Outposts page reads;
- the routes are the key's.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db import SessionLocal
from app.models import Item
from app.services import drains as drains_svc
from app.services import fleet as fleet_svc
from app.services import keys as keys_svc

from tests.test_drains import _add, _mcp, _ok, _prd  # noqa: F401
from tests.test_drains import db, key, planner, proj  # noqa: F401  pytest fixtures

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def host_b(client, key):
    """A second host attached to the same drain on the drain's one supervisor key."""
    got = _ok(_mcp(client, key, "register_agent", {"label": "outpost", "role_hint": "planner"}))
    return got["agent_id"]


def _item(client, auth, proj, title, prd):
    r = client.post("/api/items", json={"title": title, "project_id": proj, "status": "next",
                                        "prd_id": prd, "touchpoints": [f"svc/{title}.py"],
                                        "description": "## Acceptance\n- it works"},
                    headers=auth)
    assert r.status_code in (200, 201), r.text
    body = r.json()
    return body.get("key") or body["id"]


@pytest.fixture()
def drain(client, auth, db, proj, key, planner):
    a = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", a))
    items = [_item(client, auth, proj, f"i{n}", a) for n in range(3)]
    return {"name": "main", "scope": a, "items": items}


def _ask(db, proj, agent, items, *, now, host="", takeover=False, release=False):
    return drains_svc.cluster_lease(db, project_id=proj, agent_id=agent, drain_ref="main",
                                    items=items, host=host, takeover=takeover, release=release,
                                    now=now)


def _keep(db, proj, agent, host, keep, *, now, seats=1, capacity=2, adapters=("claude",)):
    return drains_svc.declare_host(db, project_id=proj, agent_id=agent, drain_ref="main",
                                   host=host, capacity=capacity, adapters=adapters, seats=seats,
                                   keep=keep, now=now)


def test_two_hosts_never_hold_the_same_cluster(db, proj, planner, host_b, drain):
    """Two guards refuse a live foreign lease: the read (`held_by`) and the conditional write
    (`agent_id == caller OR expires_at <= now`). Either alone holds; sabotage both and host B is
    granted A's cluster — the second assertion fails (measured: 5 tests in this file fail)."""
    i0, i1, i2 = drain["items"]
    a = _ask(db, proj, planner, [i0, i1], now=T0, host="box-a")
    assert a["granted"] is True and sorted(a["items"]) == sorted([i0, i1])
    b = _ask(db, proj, host_b, [i0, i1], now=T0 + timedelta(seconds=1), host="box-b")
    assert b["granted"] is False
    assert {h["item"] for h in b["held_by"]} == {i0, i1}
    assert {h["host"] for h in b["held_by"]} == {"box-a"}
    # A cluster that only SHARES an item with A's is refused whole: i2 is not leased to B
    # either, because a cluster is built by one seat on one host.
    c = _ask(db, proj, host_b, [i1, i2], now=T0 + timedelta(seconds=2), host="box-b")
    assert c["granted"] is False and [h["item"] for h in c["held_by"]] == [i1]
    assert _ask(db, proj, host_b, [i2], now=T0 + timedelta(seconds=3), host="box-b")["granted"]
    # The holder asking again renews, it is not refused by its own lease.
    again = _ask(db, proj, planner, [i0, i1], now=T0 + timedelta(seconds=60), host="box-a")
    assert again["granted"] is True
    assert datetime.fromisoformat(again["expires_at"]) > datetime.fromisoformat(a["expires_at"])


def test_two_sessions_asking_at_the_same_instant_grant_one(proj, planner, host_b, drain):
    """Two hosts are two sessions. Each asks for the same cluster at the same `now`; exactly
    one is granted — the UNIQUE item column decides, not a read and then a write."""
    i0, i1, _ = drain["items"]
    s1, s2 = SessionLocal(), SessionLocal()
    try:
        got = [_ask(s1, proj, planner, [i0, i1], now=T0)["granted"],
               _ask(s2, proj, host_b, [i1, i0], now=T0)["granted"]]
    finally:
        s1.close()
        s2.close()
    assert got == [True, False]


def test_a_stopped_hosts_work_is_the_other_hosts_after_the_lease_expires(
        db, proj, planner, host_b, drain):
    """The acceptance's second sentence. Host A leased a cluster and stopped before a seat ran
    on it (no branch): host B is refused until the window passes, then granted. A, back, is
    refused — two hosts never both believe they build it."""
    ttl = drains_svc.lease_seconds_for(drains_svc.get(db, proj, "main"))
    assert ttl == fleet_svc.presence_ttl_seconds() == 150
    i0, i1, _ = drain["items"]
    assert _ask(db, proj, planner, [i0, i1], now=T0, host="box-a")["granted"]
    early = _ask(db, proj, host_b, [i0, i1], now=T0 + timedelta(seconds=ttl - 1), host="box-b")
    assert early["granted"] is False
    took = _ask(db, proj, host_b, [i0, i1], now=T0 + timedelta(seconds=ttl), host="box-b")
    assert took["granted"] is True and took["lapsed"] == []
    back = _ask(db, proj, planner, [i0, i1], now=T0 + timedelta(seconds=ttl + 1), host="box-a")
    assert back["granted"] is False and {h["host"] for h in back["held_by"]} == {"box-b"}


def test_a_drain_may_override_the_lease_window(client, auth, db, proj, planner, host_b, drain):
    put = client.put(f"/api/fleet/drains/main?project_id={proj}", json={"lease_seconds": 600},
                     headers=auth)
    assert put.status_code == 200, put.text
    i0 = drain["items"][0]
    assert _ask(db, proj, planner, [i0], now=T0)["granted"]
    assert not _ask(db, proj, host_b, [i0], now=T0 + timedelta(seconds=300))["granted"]
    assert _ask(db, proj, host_b, [i0], now=T0 + timedelta(seconds=600))["granted"]


def test_a_lapsed_lease_with_a_branch_is_taken_only_after_the_branch_check(
        db, proj, planner, host_b, drain):
    """A seat was building: the holder reported its branch and head, then stopped. Host B is
    told `lapsed` with what to compare, and nothing is written until it sends `takeover`.
    Sabotage: take a lapsed row with a branch without `takeover` and the first ask is granted."""
    i0, i1, _ = drain["items"]
    assert _ask(db, proj, planner, [i0, i1], now=T0, host="box-a")["granted"]
    kept = _keep(db, proj, planner, "box-a",
                 [{"item": i0, "branch": "gb/wave-1", "head": "a" * 40},
                  {"item": i1, "branch": "gb/wave-1", "head": "a" * 40}], now=T0)
    assert kept["renewed"] == sorted([i0, i1]) and kept["released"] == []
    later = T0 + timedelta(seconds=151)
    asked = _ask(db, proj, host_b, [i0, i1], now=later, host="box-b")
    assert asked["granted"] is False and asked["held_by"] == []
    assert {(x["item"], x["branch"], x["head"], x["host"]) for x in asked["lapsed"]} == {
        (i0, "gb/wave-1", "a" * 40, "box-a"), (i1, "gb/wave-1", "a" * 40, "box-a")}
    took = _ask(db, proj, host_b, [i0, i1], now=later, host="box-b", takeover=True)
    assert took["granted"] is True
    # The taken rows are B's now, with A's branch cleared: B's own seat reports its own.
    record = drains_svc.list_drains(db, proj)[0]
    assert {(r["item"], r["host"], r["branch"]) for r in record["leases"]} == {
        (i0, "box-b", None), (i1, "box-b", None)}
    # A, back, renewing what it no longer holds, is told it lost them and extends nothing.
    back = _keep(db, proj, planner, "box-a", [{"item": i0, "branch": "gb/wave-1"}],
                 now=later + timedelta(seconds=1))
    assert back["lost"] == [i0] and back["renewed"] == []


def test_a_moved_branch_holds_the_cluster_for_a_person(db, proj, planner, host_b, drain):
    i0, i1, _ = drain["items"]
    assert _ask(db, proj, planner, [i0, i1], now=T0, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a", [{"item": i0, "branch": "gb/wave-1", "head": "a" * 40},
                                       {"item": i1, "branch": "gb/wave-1", "head": "a" * 40}],
          now=T0)
    # While A's lease is live nobody may hold it for a person: A is still building.
    live = drains_svc.hold_lapsed(db, project_id=proj, agent_id=host_b, drain_ref="main",
                                  items=[i0, i1], reason="moved", now=T0 + timedelta(seconds=5))
    assert live["held"] is False and {h["item"] for h in live["held_by"]} == {i0, i1}
    later = T0 + timedelta(seconds=200)
    held = drains_svc.hold_lapsed(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[i0, i1], now=later,
        reason="box-a's branch gb/wave-1 moved after its cluster lease lapsed")
    assert held["held"] is True and sorted(held["blocked"]) == sorted([i0, i1])
    for k in (i0, i1):
        item = db.get(Item, keys_svc.resolve_item(db, k))
        db.refresh(item)
        assert item.status == "blocked"
        assert item.blocker.startswith("held for a person: box-a's branch gb/wave-1 moved")
    # The lapsed rows are gone: a person clearing the blocker frees the cluster outright.
    assert drains_svc.list_drains(db, proj)[0]["leases"] == []


def test_declare_host_renews_what_it_keeps_and_gives_back_the_rest(
        db, proj, planner, host_b, drain):
    i0, i1, i2 = drain["items"]
    assert _ask(db, proj, planner, [i0], now=T0, host="box-a")["granted"]
    assert _ask(db, proj, planner, [i1, i2], now=T0, host="box-a")["granted"]
    # The seat on i1/i2 is gone: not kept, so given back on this cycle, not after a timeout.
    got = _keep(db, proj, planner, "box-a", [{"item": i0, "branch": "gb/w", "head": "b" * 40}],
                now=T0 + timedelta(seconds=100), seats=1, capacity=3, adapters=["codex", "claude"])
    assert got["renewed"] == [i0] and got["released"] == sorted([i1, i2])
    assert _ask(db, proj, host_b, [i1, i2], now=T0 + timedelta(seconds=101))["granted"]
    # Renewal moved i0's window: B is still refused at T0 + 200 (> 150 after the grant).
    assert not _ask(db, proj, host_b, [i0], now=T0 + timedelta(seconds=200))["granted"]
    record = drains_svc.list_drains(db, proj)[0]
    [host] = record["hosts"]
    assert host["host"] == "box-a" and host["agent_id"] == planner
    assert host["capacity"] == 3 and host["adapters"] == ["claude", "codex"]
    assert host["seats"] == 1


def test_fleet_status_carries_hosts_and_leases(client, db, proj, key, planner, host_b, drain):
    now = datetime.now(timezone.utc)
    i0 = drain["items"][0]
    assert _ask(db, proj, planner, [i0], now=now, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a", [{"item": i0, "branch": "gb/w"}], now=now, seats=1)
    _keep(db, proj, host_b, "box-b", [], now=now, seats=0, capacity=None, adapters=[])
    status = _ok(_mcp(client, key, "fleet_status", {"agent_id": planner, "view": "roster"}))
    [row] = status["drains"]
    assert row["lease_seconds"] == 150 and row["lease_seconds_set"] is None
    hosts = {h["host"]: h for h in row["hosts"]}
    assert hosts["box-a"]["seats"] == 1 and hosts["box-a"]["leased_items"] == 1
    assert hosts["box-a"]["live"] is True
    assert hosts["box-b"]["capacity"] is None and hosts["box-b"]["leased_items"] == 0
    assert [(r["item"], r["host"], r["live"]) for r in row["leases"]] == [(i0, "box-a", True)]


def test_a_host_that_stopped_declaring_reads_not_live(db, proj, planner, drain):
    _keep(db, proj, planner, "box-a", [], now=T0)
    drain_row = drains_svc.get(db, proj, "main")
    [host] = drains_svc.hosts_payload(drain_row, now=T0 + timedelta(seconds=151))
    assert host["live"] is False


def test_the_routes_lease_and_declare_through_the_key(client, proj, key, planner, host_b,
                                                     drain):
    hdr = {"X-API-Key": key}
    i0, i1, _ = drain["items"]
    a = client.post("/api/fleet/cluster-lease",
                    json={"project_id": proj, "agent_id": planner, "drain": "main",
                          "items": [i0, i1], "host": "box-a"}, headers=hdr)
    assert a.status_code == 200, a.text
    assert a.json()["granted"] is True
    b = client.post("/api/fleet/cluster-lease",
                    json={"project_id": proj, "agent_id": host_b, "drain": "main",
                          "items": [i1], "host": "box-b"}, headers=hdr)
    assert b.status_code == 200, b.text
    assert b.json()["granted"] is False and b.json()["held_by"][0]["host"] == "box-a"
    # `release` reaches the service: A gives i1 back and B is granted it.
    gone = client.post("/api/fleet/cluster-lease",
                       json={"project_id": proj, "agent_id": planner, "drain": "main",
                             "items": [i1], "release": True}, headers=hdr)
    assert gone.status_code == 200 and gone.json()["released"] == 1
    took = client.post("/api/fleet/cluster-lease",
                       json={"project_id": proj, "agent_id": host_b, "drain": "main",
                             "items": [i1], "host": "box-b"}, headers=hdr)
    assert took.json()["granted"] is True
    declared = client.post("/api/fleet/drain-host",
                           json={"project_id": proj, "agent_id": planner, "drain": "main",
                                 "host": "box-a", "capacity": 2, "adapters": ["claude"],
                                 "seats": 1, "keep": [{"item": i0, "branch": "gb/w"}]},
                           headers=hdr)
    assert declared.status_code == 200, declared.text
    assert declared.json()["renewed"] == [i0]
    missing = client.post("/api/fleet/cluster-lease",
                          json={"project_id": proj, "agent_id": planner, "drain": "nope",
                                "items": [i0]}, headers=hdr)
    assert missing.status_code == 404
    unknown = client.post("/api/fleet/cluster-lease",
                          json={"project_id": proj, "agent_id": planner, "drain": "main",
                                "items": ["NOPE-404"]}, headers=hdr)
    assert unknown.status_code == 404
    stranger = client.post("/api/fleet/drain-host",
                           json={"project_id": proj, "agent_id": "GRPH-A0", "drain": "main",
                                 "host": "x"}, headers=hdr)
    assert stranger.status_code == 422
