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
  naming the moved branch holds only the item that owns it (GRPH-2677, GRPH-3452);
- `declare_host` writes the host's capacity, adapters and seats, renews what it keeps and gives
  back the rest; the drain record carries both, which the Outposts page reads;
- the routes are the key's.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from app.db import SessionLocal
from app.models import Item
from app.models.drain import DrainLease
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


@pytest.fixture()
def host_c(client, key):
    """A third host: the dead host's own machine, back under a new agent id."""
    got = _ok(_mcp(client, key, "register_agent", {"label": "restart", "role_hint": "planner"}))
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


def _keep(db, proj, agent, host, keep, *, now, seats=1, capacity=2, adapters=("claude",),
          host_id=None, host_proof=None):
    return drains_svc.declare_host(db, project_id=proj, agent_id=agent, drain_ref="main",
                                   host=host, capacity=capacity, adapters=adapters, seats=seats,
                                   keep=keep, host_id=host_id, host_proof=host_proof, now=now)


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
    # GRPH-2955. Both drains see one live owner and the SAME exact tip and
    # deadline, whether they read the roster or lost a lease race.
    now = T0 + timedelta(seconds=1)
    refused = _ask(db, proj, host_b, [i0, i1], now=now, host="box-b")
    roster = drains_svc.leases_payload(drains_svc.get(db, proj, "main"), now=now)
    assert not refused["granted"]
    assert sorted(refused["held_by"], key=lambda h: h["item"]) == sorted(
        roster, key=lambda h: h["item"])
    assert {h["item"] for h in roster} == {i0, i1}
    for holder in roster:
        assert holder["agent_id"] == planner and holder["live"] is True
        assert holder["branch"] == "gb/wave-1" and holder["head"] == "a" * 40
        assert datetime.fromisoformat(holder["expires_at"]) > now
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


def test_a_lapsed_lease_names_the_commits_gbfleet_recorded_on_its_item(
        db, proj, planner, host_b, drain):
    """GRPH-2990: a lapsed row carries the commits gbfleet recorded on the item that owns the
    branch, so the host can tell the item's own child's push from a stranger's. An item with
    no such note carries none, and a note that is not gbfleet's is not a recorded commit.

    Sabotage: return [] from `_known_commits` and the recorded tip is not offered."""
    i0, i1, i2 = drain["items"]
    item = db.get(Item, keys_svc.resolve_item(db, i0))
    item.evidence = [
        {"kind": "note", "detail": f"gbfleet: committed {'b' * 40} on `gb/wave-1`"},
        {"kind": "note", "detail": f"gbfleet: committed {'c' * 9} on `gb/wave-1`"},
        {"kind": "note", "detail": f"gbfleet: committed {'a' * 40} on `gb/old`"},
        {"kind": "note", "detail": f"pushed {'d' * 40} by hand"}]
    sibling = db.get(Item, keys_svc.resolve_item(db, i1))
    sibling.evidence = [{"kind": "note", "detail": f"gbfleet: committed {'e' * 40} on `gb/wave-2`"}]
    foreign = db.get(Item, keys_svc.resolve_item(db, i2))
    foreign.evidence = [{"kind": "note", "detail": f"gbfleet: committed {'f' * 40} on `gb/wave-1`"}]
    drains_svc.ensure(db, proj, "other")
    db.commit()
    assert drains_svc.cluster_lease(db, project_id=proj, agent_id=planner, drain_ref="other",
                                    items=[i2], host="box-a", now=T0)["granted"]
    drains_svc.declare_host(db, project_id=proj, agent_id=planner, drain_ref="other",
                            host="box-a", capacity=2, adapters=["claude"], seats=1,
                            keep=[{"item": i2, "branch": "gb/wave-1", "head": "a" * 40}], now=T0)
    assert _ask(db, proj, planner, [i0, i1], now=T0, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a", [{"item": i0, "branch": "gb/wave-1", "head": "a" * 40},
                                       {"item": i1, "branch": "gb/wave-1", "head": "a" * 40}],
          now=T0)
    asked = _ask(db, proj, host_b, [i0, i1], now=T0 + timedelta(seconds=151), host="box-b")
    assert asked["granted"] is False
    known = {x["item"]: x["known_commits"] for x in asked["lapsed"]}
    # Only the owner in this drain supplies tips: not i1's other branch, not another drain's
    # same-named one. i1's row carries the stamp, but the branch is i0's work, so i1 is not
    # offered as lapsed at all (GRPH-3452).
    assert known == {i0: ["b" * 40, "c" * 9]}


def _seat_shared_branch(db, proj, planner, i0, i1, *, now):
    assert _ask(db, proj, planner, [i0, i1], now=now, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a",
          [{"item": i0, "branch": "gb/wave-1", "head": "a" * 40},
           {"item": i1, "branch": "gb/wave-1", "head": "a" * 40}], now=now)


def test_a_cluster_only_item_is_not_held_over_its_seated_siblings_branch(
        db, proj, planner, host_b, drain):
    """GRPH-3452: a cluster of two with a seat on one, and the lease rows of both name the
    seated child's branch, as an older `keep` wrote them. The lease lapses and the branch
    moves to a commit recorded on the seated item. Only the seated item is offered as
    lapsed, with that commit; a new agent takes the cluster over and neither item is
    blocked. An unrecorded tip holds only the seated item — the one whose evidence names
    the branch — and the other item stays free to take.

    Sabotage: read ownership from the lease row in `cluster_lease` and i1 is offered as
    lapsed with no known commit. Select every lease row with the shared branch in
    `hold_lapsed` and the unrecorded tip blocks both items."""
    i0, i1, _ = drain["items"]
    item = db.get(Item, keys_svc.resolve_item(db, i0))
    item.evidence = [{"kind": "note", "detail": f"gbfleet: committed {'b' * 40} on `gb/wave-1`"}]
    db.commit()
    _seat_shared_branch(db, proj, planner, i0, i1, now=T0)
    later = T0 + timedelta(seconds=151)
    asked = _ask(db, proj, host_b, [i0, i1], now=later, host="box-b")
    assert asked["granted"] is False
    assert {x["item"]: x["known_commits"] for x in asked["lapsed"]} == {i0: ["b" * 40]}
    # The recorded tip: takeover, not a hold. The item that was only in the cluster is granted.
    took = _ask(db, proj, host_b, [i0, i1], now=later, host="box-b", takeover=True)
    assert took["granted"] is True and sorted(took["items"]) == sorted([i0, i1])
    for key in (i0, i1):
        row = db.get(Item, keys_svc.resolve_item(db, key))
        db.refresh(row)
        assert row.status == "next" and not row.blocker
    # Seat the same shared branch again, and hold it for a tip nobody recorded.
    assert _ask(db, proj, host_b, [i0, i1], now=later, release=True)["released"] == 2
    _seat_shared_branch(db, proj, planner, i0, i1, now=later)
    held_at = later + timedelta(seconds=151)
    held = drains_svc.hold_lapsed(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[i0, i1],
        branch="gb/wave-1", now=held_at,
        reason="box-a's branch gb/wave-1 moved after its cluster lease lapsed")
    assert held["held"] is True and held["blocked"] == [i0]
    owner = db.get(Item, keys_svc.resolve_item(db, i0))
    db.refresh(owner)
    assert owner.status == "blocked"
    assert owner.blocker.startswith("held for a person: box-a's branch gb/wave-1 moved")
    passenger = db.get(Item, keys_svc.resolve_item(db, i1))
    db.refresh(passenger)
    assert passenger.status == "next" and not passenger.blocker
    assert [(r["item"], r["branch"], r["live"])
            for r in drains_svc.list_drains(db, proj)[0]["leases"]] == [
                (i1, None, False)]
    # The owner no longer has a lease row and the sibling has no branch of its own.
    again = drains_svc.hold_lapsed(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[i1],
        branch="gb/wave-1", now=held_at, reason="moved")
    assert again["held"] is False and again["blocked"] == []
    assert _ask(db, proj, host_b, [i1], now=held_at, host="box-b")["granted"]


def _leases(db, proj):
    return {r["item"]: r["branch"] for r in drains_svc.list_drains(db, proj)[0]["leases"]}


def _free(db, key):
    item = db.get(Item, keys_svc.resolve_item(db, key))
    db.refresh(item)
    return item.status == "next" and not item.blocker


def test_the_owner_taken_over_first_leaves_the_other_item_free_for_a_new_agent(
        db, proj, planner, host_b, host_c, drain):
    """GRPH-3452, the incident's own order. Host A seats i0 with i1 in its cluster and
    lapses; both rows name i0's branch. Host B takes i0 over alone, from its recorded tip.
    Only then does a third agent ask for i1 alone. The seat's row is B's by now, so nothing
    about "the lapsed holder's rows" names the owner any more. i1 is granted without a
    branch check, and a hold naming the branch holds nothing.

    Sabotage: drop `_retire_sibling_stamps` from the takeover and i1's row still names
    gb/wave-1. Key `_branch_owners` on the lapsed holder as well and i1 is offered as lapsed
    with no known commit, and the hold blocks it. The next test pins the lookup by itself."""
    i0, i1, _ = drain["items"]
    item = db.get(Item, keys_svc.resolve_item(db, i0))
    item.evidence = [{"kind": "note", "detail": f"gbfleet: committed {'b' * 40} on `gb/wave-1`"}]
    db.commit()
    _seat_shared_branch(db, proj, planner, i0, i1, now=T0)
    later = T0 + timedelta(seconds=151)
    assert _ask(db, proj, host_b, [i0], now=later, host="box-b", takeover=True)["granted"]
    # The dead seat's stamp went from the row of the item that does not own the branch.
    assert _leases(db, proj) == {i0: None, i1: None}
    held = drains_svc.hold_lapsed(db, project_id=proj, agent_id=host_c, drain_ref="main",
                                  items=[i1], branch="gb/wave-1", now=later, reason="moved")
    assert held["held"] is False and held["blocked"] == []
    asked = _ask(db, proj, host_c, [i1], now=later, host="box-c")
    assert asked["granted"] is True and asked["lapsed"] == []
    assert _free(db, i0) and _free(db, i1)


def test_a_stamp_left_on_a_sibling_resolves_to_the_owner_whoever_holds_it_now(
        db, proj, planner, host_b, host_c, drain):
    """GRPH-3452: a row taken over before the stamps were retired. i1's lapsed row still
    names i0's branch under the dead holder, and i0's row is another agent's — first with
    no branch, then renewed with it, then released with only the item's own `branch` left
    to say whose it is. Each time the owner is found across the drain: i1 is not offered as
    lapsed, a hold naming the branch says `unowned` and blocks nothing, and i1 is granted.

    Sabotage: key `_branch_owners` on the lapsed holder's agent id and every step offers
    i1 as lapsed with no known commit; the hold then blocks it."""
    i0, i1, _ = drain["items"]
    item = db.get(Item, keys_svc.resolve_item(db, i0))
    item.evidence = [{"kind": "note", "detail": f"gbfleet: committed {'b' * 40} on `gb/wave-1`"}]
    db.commit()
    later = T0 + timedelta(seconds=151)

    def stale():
        """i1 lapsed under the dead holder with i0's branch on its row; i0 is host B's."""
        _ask(db, proj, host_b, [i0, i1], now=later, release=True)
        _ask(db, proj, host_c, [i0, i1], now=later, release=True)
        db.execute(DrainLease.__table__.delete())
        db.commit()
        _seat_shared_branch(db, proj, planner, i0, i1, now=T0)
        assert _ask(db, proj, host_b, [i0], now=later, host="box-b", takeover=True)["granted"]
        db.execute(update(DrainLease).where(DrainLease.item_key == i1)
                   .values(branch="gb/wave-1", head="a" * 40))
        db.commit()
        assert _leases(db, proj) == {i0: None, i1: "gb/wave-1"}

    def sibling_is_free():
        held = drains_svc.hold_lapsed(db, project_id=proj, agent_id=host_c, drain_ref="main",
                                      items=[i1], branch="gb/wave-1", now=later,
                                      reason="moved")
        assert held["held"] is False and held["blocked"] == [] and held["unowned"] is True
        asked = _ask(db, proj, host_c, [i1], now=later, host="box-c")
        assert asked["granted"] is True and asked["lapsed"] == []
        assert _free(db, i0) and _free(db, i1)

    # The owner's row is host B's and names no branch yet.
    stale()
    sibling_is_free()
    # Host B's own seat on i0 renewed the row with the branch.
    stale()
    _keep(db, proj, host_b, "box-b", [{"item": i0, "branch": "gb/wave-1", "head": "b" * 40}],
          now=later)
    sibling_is_free()
    # Host B gave i0 back. The open item's own branch still says whose work it is.
    stale()
    item = db.get(Item, keys_svc.resolve_item(db, i0))
    item.evidence, item.branch = [], "gb/wave-1"
    db.commit()
    assert _ask(db, proj, host_b, [i0], now=later, release=True)["released"] == 1
    sibling_is_free()


def test_taking_the_other_item_first_leaves_the_owners_branch_check_in_place(
        db, proj, planner, host_b, host_c, drain):
    """GRPH-3452: the item that was only in the cluster is taken first. The owner's lapsed
    row keeps its branch and is still offered as lapsed with its recorded commits, so its
    takeover is still gated on the branch check; a third item's stamp goes.

    Sabotage: retire every stamp of the seat on a takeover and i0 is granted unchecked."""
    i0, i1, i2 = drain["items"]
    item = db.get(Item, keys_svc.resolve_item(db, i0))
    item.evidence = [{"kind": "note", "detail": f"gbfleet: committed {'b' * 40} on `gb/wave-1`"}]
    db.commit()
    assert _ask(db, proj, planner, [i0, i1, i2], now=T0, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a",
          [{"item": k, "branch": "gb/wave-1", "head": "a" * 40} for k in (i0, i1, i2)], now=T0)
    later = T0 + timedelta(seconds=151)
    assert _ask(db, proj, host_c, [i1], now=later, host="box-c")["granted"] is True
    assert _leases(db, proj) == {i0: "gb/wave-1", i1: None, i2: None}
    asked = _ask(db, proj, host_b, [i0], now=later, host="box-b")
    assert asked["granted"] is False
    assert [(x["item"], x["known_commits"]) for x in asked["lapsed"]] == [(i0, ["b" * 40])]
    # A tip nobody recorded still holds the owner, and only the owner.
    held = drains_svc.hold_lapsed(db, project_id=proj, agent_id=host_b, drain_ref="main",
                                  items=[i0, i2], branch="gb/wave-1", now=later,
                                  reason="box-a's branch gb/wave-1 moved")
    assert held["held"] is True and held["blocked"] == [i0]
    assert _free(db, i1) and _free(db, i2)


def test_a_stamp_nothing_in_the_drain_owns_still_holds_its_item(
        db, proj, planner, host_b, drain):
    """GRPH-3452: no item of the drain records the branch as its work — the only item that
    names it is done, and a line reuses branch names. The row naming the moved branch is
    then all there is to go on, and its item is held for a person as before (GRPH-2677).

    Sabotage: count a done item's `branch` in `_branch_owners` and i1 is granted unchecked."""
    i0, i1, _ = drain["items"]
    done = db.get(Item, keys_svc.resolve_item(db, i0))
    done.branch, done.status = "gb/wave-1", "done"
    db.commit()
    assert _ask(db, proj, planner, [i1], now=T0, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a", [{"item": i1, "branch": "gb/wave-1", "head": "a" * 40}],
          now=T0)
    later = T0 + timedelta(seconds=151)
    asked = _ask(db, proj, host_b, [i1], now=later, host="box-b")
    assert asked["granted"] is False
    assert [(x["item"], x["known_commits"]) for x in asked["lapsed"]] == [(i1, [])]
    held = drains_svc.hold_lapsed(db, project_id=proj, agent_id=host_b, drain_ref="main",
                                  items=[i1], branch="gb/wave-1", now=later,
                                  reason="box-a's branch gb/wave-1 moved")
    assert held["held"] is True and held["blocked"] == [i1]


def test_an_unrecorded_tip_holds_only_the_item_whose_own_branch_moved(
        db, proj, planner, host_b, drain):
    """GRPH-3452: the tip is on nobody's evidence. The seated item's own branch is the one
    that moved; the other item's branch is its own, and keep stamped the seated branch onto
    both lease rows. Only the seated item is blocked.

    Sabotage: select every row with the shared branch in `hold_lapsed` and both are blocked."""
    i0, i1, _ = drain["items"]
    owner = db.get(Item, keys_svc.resolve_item(db, i0))
    owner.branch = "gb/wave-1"
    other = db.get(Item, keys_svc.resolve_item(db, i1))
    other.branch = "gb/wave-2"
    db.commit()
    _seat_shared_branch(db, proj, planner, i0, i1, now=T0)
    later = T0 + timedelta(seconds=151)
    alone = drains_svc.hold_lapsed(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[i1],
        branch="gb/wave-1", now=later, reason="moved")
    assert alone["held"] is False and alone["blocked"] == [] and alone["unowned"] is True
    held = drains_svc.hold_lapsed(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[i0, i1],
        branch="gb/wave-1", now=later,
        reason="box-a's branch gb/wave-1 moved after its cluster lease lapsed")
    assert held["held"] is True and held["blocked"] == [i0]
    again = drains_svc.hold_lapsed(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[i1],
        branch="gb/wave-1", now=later, reason="moved")
    assert again["held"] is False and again["blocked"] == []
    owner = db.get(Item, keys_svc.resolve_item(db, i0))
    db.refresh(owner)
    assert owner.status == "blocked" and owner.blocker.startswith("held for a person:")
    other = db.get(Item, keys_svc.resolve_item(db, i1))
    db.refresh(other)
    assert other.status == "next" and not other.blocker
    assert [(r["item"], r["branch"]) for r in drains_svc.list_drains(db, proj)[0]["leases"]] == [
        (i1, None)]


def test_a_lapsed_lease_names_the_heads_of_every_gbfleet_head_note(
        db, proj, planner, host_b, drain):
    """GRPH-3059: every head note for the branch counts, including a build outcome
    and a merge. The cut base and a merge on a different branch must never count."""
    i0, _, _ = drain["items"]
    item = db.get(Item, keys_svc.resolve_item(db, i0))
    item.evidence = [
        {"kind": "note", "detail": f"gbfleet: branch cut from {'e' * 40} (`gb/wave-1`)"},
        {"kind": "note", "detail": "gbfleet: build outcome: committed — `gb/wave-1`; "
                                   f"gbfleet: head is {'b' * 40}"},
        {"kind": "note", "detail": f"gbfleet: build outcome: stranded — `gb/wave-1` `{'c' * 40}`"},
        {"kind": "note", "detail": f"gbfleet: `gb/old`: merged main; gbfleet: head is {'f' * 40}"},
        {"kind": "note", "detail": f"merged main; gbfleet: head is {'d' * 40}"}]
    db.commit()
    assert _ask(db, proj, planner, [i0], now=T0, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a", [{"item": i0, "branch": "gb/wave-1", "head": "a" * 40}],
          now=T0)
    asked = _ask(db, proj, host_b, [i0], now=T0 + timedelta(seconds=151), host="box-b")
    assert sorted(asked["lapsed"][0]["known_commits"]) == ["b" * 40, "c" * 40, "d" * 40]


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


def test_a_moved_branch_holds_only_the_item_that_owns_it(db, proj, planner, host_b, drain):
    """GRPH-2677: the hold names the moved branch, and only the item whose lapsed lease names
    it is blocked — the rest of the cluster does not own that branch's work. The other item
    keeps its status and its row, and is taken over normally afterwards.

    Sabotage: ignore `branch` in `hold_lapsed` and both items are blocked."""
    i0, i1, _ = drain["items"]
    assert _ask(db, proj, planner, [i0, i1], now=T0, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a",
          [{"item": i0, "branch": "gb/wave-1", "head": "a" * 40},
           {"item": i1, "branch": "gb/wave-2", "head": "c" * 40}], now=T0)
    # While the owner's lease is live, even a hold naming its branch is refused.
    live = drains_svc.hold_lapsed(db, project_id=proj, agent_id=host_b, drain_ref="main",
                                  items=[i0, i1], branch="gb/wave-1",
                                  now=T0 + timedelta(seconds=5), reason="moved")
    assert live["held"] is False and {h["item"] for h in live["held_by"]} == {i0}
    later = T0 + timedelta(seconds=200)
    held = drains_svc.hold_lapsed(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[i0, i1],
        branch="gb/wave-1", now=later,
        reason="box-a's branch gb/wave-1 moved after its cluster lease lapsed")
    assert held["held"] is True and held["blocked"] == [i0]
    item0 = db.get(Item, keys_svc.resolve_item(db, i0))
    db.refresh(item0)
    assert item0.status == "blocked"
    assert item0.blocker.startswith("held for a person: box-a's branch gb/wave-1 moved")
    item1 = db.get(Item, keys_svc.resolve_item(db, i1))
    db.refresh(item1)
    assert item1.status == "next" and not item1.blocker
    # i1's lapsed row stays: its own branch check still gates the takeover.
    record = drains_svc.list_drains(db, proj)[0]
    assert [(r["item"], r["branch"], r["live"]) for r in record["leases"]] == [
        (i1, "gb/wave-2", False)]
    took = _ask(db, proj, host_b, [i1], now=later, host="box-b", takeover=True)
    assert took["granted"] is True


def test_a_hold_naming_a_branch_no_lease_names_holds_nothing(db, proj, planner, host_b, drain):
    """No row names the moved branch: nothing owns it, so nothing is held and no row goes."""
    i0, i1, _ = drain["items"]
    assert _ask(db, proj, planner, [i0, i1], now=T0, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a", [{"item": i0, "branch": "gb/wave-1", "head": "a" * 40}],
          now=T0)
    later = T0 + timedelta(seconds=200)
    held = drains_svc.hold_lapsed(db, project_id=proj, agent_id=host_b, drain_ref="main",
                                  items=[i0, i1], branch="gb/none", now=later, reason="moved")
    assert held["held"] is False and held["blocked"] == [] and held["held_by"] == []
    for k in (i0, i1):
        item = db.get(Item, keys_svc.resolve_item(db, k))
        db.refresh(item)
        assert item.status == "next" and not item.blocker
    assert [(r["item"], r["branch"]) for r in drains_svc.list_drains(db, proj)[0]["leases"]] == [
        (i0, "gb/wave-1")]


def test_the_route_holds_only_the_owner_of_the_named_branch(
        client, db, proj, key, planner, host_b, drain):
    """The wire carries `branch` through to the service: a hold posted over REST blocks only
    the owner. Sabotage: drop `branch=body.branch` from the route and both items are blocked."""
    hdr = {"X-API-Key": key}
    i0, i1, _ = drain["items"]
    assert _ask(db, proj, planner, [i0, i1], now=T0, host="box-a")["granted"]
    _keep(db, proj, planner, "box-a",
          [{"item": i0, "branch": "gb/wave-1", "head": "a" * 40},
           {"item": i1, "branch": "gb/wave-2", "head": "c" * 40}], now=T0)
    held = client.post("/api/fleet/cluster-lease",
                       json={"project_id": proj, "agent_id": host_b, "drain": "main",
                             "items": [i0, i1], "hold": True, "branch": "gb/wave-1",
                             "reason": "box-a's branch gb/wave-1 moved"}, headers=hdr)
    assert held.status_code == 200, held.text
    assert held.json()["held"] is True and held.json()["blocked"] == [i0]
    item1 = db.get(Item, keys_svc.resolve_item(db, i1))
    db.refresh(item1)
    assert item1.status == "next" and not item1.blocker


def test_the_route_holds_only_the_owner_when_the_cluster_shares_the_branch(
        client, db, proj, key, planner, host_b, drain):
    """The wire carries `branch` into the shared-branch hold (GRPH-3452). Both lease rows
    name gb/wave-1; only the item whose evidence names it is blocked.

    Sabotage: drop `branch=body.branch` from the route and both items are blocked."""
    hdr = {"X-API-Key": key}
    i0, i1, _ = drain["items"]
    item = db.get(Item, keys_svc.resolve_item(db, i0))
    item.evidence = [{"kind": "note", "detail": f"gbfleet: committed {'b' * 40} on `gb/wave-1`"}]
    db.commit()
    _seat_shared_branch(db, proj, planner, i0, i1, now=T0)
    sibling = client.post("/api/fleet/cluster-lease",
                          json={"project_id": proj, "agent_id": host_b, "drain": "main",
                                "items": [i1], "hold": True, "branch": "gb/wave-1",
                                "reason": "box-a's branch gb/wave-1 moved"}, headers=hdr)
    assert sibling.status_code == 200, sibling.text
    assert sibling.json()["held"] is False and sibling.json()["unowned"] is True
    held = client.post("/api/fleet/cluster-lease",
                       json={"project_id": proj, "agent_id": host_b, "drain": "main",
                             "items": [i0, i1], "hold": True, "branch": "gb/wave-1",
                             "reason": "box-a's branch gb/wave-1 moved"}, headers=hdr)
    assert held.status_code == 200, held.text
    assert held.json()["held"] is True and held.json()["blocked"] == [i0]
    item1 = db.get(Item, keys_svc.resolve_item(db, i1))
    db.refresh(item1)
    assert item1.status == "next" and not item1.blocker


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
    # No id was declared. Null is that fact, not a lookup that failed.
    assert host["host_id"] is None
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


# ---- GRPH-2596: the host id --------------------------------------------------------------------

HID_A = "a" * 16
HID_B = "b" * 16


def _hosts(db, proj, now):
    return drains_svc.hosts_payload(drains_svc.get(db, proj, "main"), now=now)


def test_a_live_host_keeps_its_id_and_the_other_is_refused(db, proj, planner, host_b, drain):
    """The first declarer keeps the id. The second, while that row is live, is refused and
    nothing of the first host is rewritten.

    Sabotage: skip the live-other-agent return in `declare_host` and this host is accepted,
    overwriting the holder's agent — the `accepted is False` assertion fails."""
    first = _keep(db, proj, planner, "box-a", [], now=T0, capacity=4, host_id=HID_A)
    assert first["accepted"] is True and first["host_id"] == HID_A
    second = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=10),
                   host_id=HID_A)
    assert second["accepted"] is False
    assert second["reason"] == f"host id {HID_A} is already declared by a live host"
    assert second["renewed"] == [] and second["released"] == []
    [host] = _hosts(db, proj, T0 + timedelta(seconds=10))
    assert host["agent_id"] == planner and host["host_id"] == HID_A
    assert host["capacity"] == 4 and host["host"] == "box-a"


def test_the_same_agent_redeclares_its_id_and_a_lapsed_row_can_be_taken(
        db, proj, planner, host_b, drain):
    assert _keep(db, proj, planner, "box-a", [], now=T0, host_id=HID_A)["accepted"]
    # The holder declaring again is never a collision, and it moves the window.
    again = _keep(db, proj, planner, "box-a", [], now=T0 + timedelta(seconds=20),
                  host_id=HID_A, capacity=3)
    assert again["accepted"] is True
    # Still inside the window measured from the redeclaration: the other agent is refused.
    refused = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=169),
                    host_id=HID_A)
    assert refused["accepted"] is False
    # The window is `seen + lease > now`. 150s after the redeclaration the row is not live.
    took = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=170),
                 host_id=HID_A, capacity=1)
    assert took["accepted"] is True and took["host_id"] == HID_A
    [host] = _hosts(db, proj, T0 + timedelta(seconds=170))
    assert host["agent_id"] == host_b and host["host"] == "box-b"


def test_two_hosts_with_the_same_hostname_and_different_ids_both_exist(
        db, proj, planner, host_b, drain):
    assert _keep(db, proj, planner, "shared", [], now=T0, host_id=HID_A)["accepted"]
    assert _keep(db, proj, host_b, "shared", [], now=T0, host_id=HID_B)["accepted"]
    hosts = _hosts(db, proj, T0)
    assert {(h["host"], h["host_id"], h["agent_id"]) for h in hosts} == {
        ("shared", HID_A, planner), ("shared", HID_B, host_b)}


def test_a_host_id_that_is_not_hex_is_refused_and_stores_nothing(db, proj, planner, drain):
    with pytest.raises(drains_svc.DrainRefused, match="64 bits"):
        _keep(db, proj, planner, "box-a", [], now=T0, host_id="short")
    with pytest.raises(drains_svc.DrainRefused, match="64 bits"):
        _keep(db, proj, planner, "box-a", [], now=T0, host_id="zzzzzzzzzzzzzzzz")
    assert _hosts(db, proj, T0) == []
    # Omitted id is the older client: accepted, and the payload says none was declared.
    got = _keep(db, proj, planner, "box-a", [], now=T0)
    assert got["accepted"] is True and got["host_id"] is None
    [host] = _hosts(db, proj, T0)
    assert host["host_id"] is None


def test_a_lost_insert_is_refused_without_raising(db, proj, planner, host_b, drain, monkeypatch):
    """The unique column is the race backstop. The read is told the id is free, the insert
    loses, and the caller gets the same refusal the live check returns — not an exception.
    The first host's agent is unchanged."""
    assert _keep(db, proj, planner, "box-a", [], now=T0, host_id=HID_A)["accepted"]
    monkeypatch.setattr(drains_svc, "_host_id_row", lambda *a, **k: None)
    second = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=1),
                   host_id=HID_A)
    assert second["accepted"] is False
    assert second["reason"] == f"host id {HID_A} is already declared by a live host"
    [host] = _hosts(db, proj, T0 + timedelta(seconds=1))
    assert host["agent_id"] == planner and host["host_id"] == HID_A


def test_the_route_passes_host_id_and_refuses_a_live_collision(
        client, auth, db, proj, key, planner, host_b, drain):
    """Caller sabotage: drop `host_id` on the route's `declare_host` call and both posts
    are accepted, because the service never sees the id. This assertion is the route."""
    hdr = {"X-API-Key": key}
    a = client.post("/api/fleet/drain-host",
                    json={"project_id": proj, "agent_id": planner, "drain": "main",
                          "host": "box-a", "host_id": HID_A, "seats": 0}, headers=hdr)
    assert a.status_code == 200, a.text
    assert a.json()["accepted"] is True and a.json()["host_id"] == HID_A
    b = client.post("/api/fleet/drain-host",
                    json={"project_id": proj, "agent_id": host_b, "drain": "main",
                          "host": "box-b", "host_id": HID_A, "seats": 0}, headers=hdr)
    assert b.status_code == 200, b.text
    body = b.json()
    assert body["accepted"] is False
    assert body["reason"] == f"host id {HID_A} is already declared by a live host"
    bad = client.post("/api/fleet/drain-host",
                      json={"project_id": proj, "agent_id": host_b, "drain": "main",
                            "host": "box-b", "host_id": "nope"}, headers=hdr)
    assert bad.status_code == 422
    listed = client.get(f"/api/fleet/drains?project_id={proj}", headers=auth)
    assert listed.status_code == 200, listed.text
    hosts = listed.json()["drains"][0]["hosts"]
    assert [(h["host"], h["host_id"]) for h in hosts] == [("box-a", HID_A)]
    assert "host_proof" not in hosts[0]


def test_a_new_agent_with_the_saved_proof_keeps_a_live_id(db, proj, planner, host_b, drain):
    """A restart registers a new agent while the old row is still inside the lease window.
    The proof the accepted declaration returned is what says this is the same machine, so
    the saved id is not refused and the holder is the new agent.

    Sabotage: skip the `host_proof` match in `declare_host` and this restart is refused —
    `accepted is True` fails, which is the bounce."""
    first = _keep(db, proj, planner, "box-a", [], now=T0, host_id=HID_A)
    assert first["accepted"] is True
    proof = first["host_proof"]
    assert isinstance(proof, str) and len(proof) == 32 and proof != HID_A
    restarted = _keep(db, proj, host_b, "box-a", [], now=T0 + timedelta(seconds=10),
                      host_id=HID_A, host_proof=proof)
    assert restarted["accepted"] is True
    assert restarted["host_id"] == HID_A
    assert restarted["host_proof"] and restarted["host_proof"] != proof
    [host] = _hosts(db, proj, T0 + timedelta(seconds=10))
    assert host["agent_id"] == host_b and host["host_id"] == HID_A and host["host"] == "box-a"
    # The old proof is not a way in for anyone else, and the restarted agent declaring
    # again is still accepted: a host whose id was accepted is not refused for it later.
    stranger = _keep(db, proj, "GRPH-A9", "box-c", [], now=T0 + timedelta(seconds=20),
                     host_id=HID_A, host_proof=proof)
    assert stranger["accepted"] is False
    assert "host_proof" not in stranger
    again = _keep(db, proj, host_b, "box-a", [], now=T0 + timedelta(seconds=30),
                  host_id=HID_A, host_proof=restarted["host_proof"])
    assert again["accepted"] is True and again["host_id"] == HID_A
    [host] = _hosts(db, proj, T0 + timedelta(seconds=30))
    assert host["agent_id"] == host_b


def test_a_stale_copied_proof_is_refused_while_the_holder_is_live(
        db, proj, planner, host_b, drain):
    """The holder declares again, which rotates the secret. A clone still holding the
    previous file is refused and the holder's agent is unchanged.

    Sabotage: accept any proof in the live-other-agent branch and this clone is
    accepted — `accepted is False` fails."""
    first = _keep(db, proj, planner, "box-a", [], now=T0, host_id=HID_A)
    again = _keep(db, proj, planner, "box-a", [], now=T0 + timedelta(seconds=10),
                  host_id=HID_A, host_proof=first["host_proof"])
    assert again["accepted"] is True and again["host_proof"] != first["host_proof"]
    clone = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=20),
                  host_id=HID_A, host_proof=first["host_proof"])
    assert clone["accepted"] is False
    assert clone["reason"] == f"host id {HID_A} is already declared by a live host"
    [host] = _hosts(db, proj, T0 + timedelta(seconds=20))
    assert host["agent_id"] == planner and host["host_id"] == HID_A and host["capacity"] == 2


def test_a_clone_with_the_current_proof_loses_the_id_once_the_holder_declares(
        db, proj, planner, host_b, drain):
    """Both are running and the clone copied the current secret, so its first declaration
    is the restart case and is accepted. The holder still has that secret and takes the
    id back; the clone's next declaration, with the secret the takeover returned, is
    refused. The holder's leases are untouched because the refusal writes nothing.

    Sabotage: drop the prior-agent branch and the holder's declaration is refused —
    `back['accepted'] is True` fails, and the clone keeps the id."""
    i0 = drain["items"][0]
    assert _ask(db, proj, planner, [i0], now=T0, host="box-a")["granted"] is True
    first = _keep(db, proj, planner, "box-a", [{"item": i0}], now=T0, host_id=HID_A)
    assert first["renewed"] == [i0]
    proof = first["host_proof"]
    clone = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=10),
                  host_id=HID_A, host_proof=proof)
    assert clone["accepted"] is True and clone["host_proof"] != proof
    back = _keep(db, proj, planner, "box-a", [{"item": i0}], now=T0 + timedelta(seconds=20),
                 host_id=HID_A, host_proof=proof)
    assert back["accepted"] is True and back["host_proof"] != proof
    assert back["renewed"] == [i0]
    refused = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=30),
                    host_id=HID_A, host_proof=clone["host_proof"])
    assert refused["accepted"] is False
    assert refused["renewed"] == [] and refused["released"] == []
    [host] = _hosts(db, proj, T0 + timedelta(seconds=30))
    assert host["agent_id"] == planner and host["host_id"] == HID_A
    assert host["leased_items"] == 1


def test_a_clone_that_declares_twice_before_the_holder_still_loses_the_id(
        db, proj, planner, host_b, drain):
    """The clone's second declaration is a same-agent renewal. That renewal must not
    drop the displaced agent's reclaim: two posts in a row are what `DrainLeases.keep`
    does whenever its rows change, so the hosts do not alternate.

    Sabotage: clear prior_* on that renewal and the holder's declaration at T0+20s is
    refused — `back['accepted'] is True` fails, and the clone keeps the id."""
    i0 = drain["items"][0]
    assert _ask(db, proj, planner, [i0], now=T0, host="box-a")["granted"] is True
    first = _keep(db, proj, planner, "box-a", [{"item": i0}], now=T0, host_id=HID_A)
    proof = first["host_proof"]
    clone = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=5),
                  host_id=HID_A, host_proof=proof)
    assert clone["accepted"] is True and clone["host_proof"] != proof
    again = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=8),
                  host_id=HID_A, host_proof=clone["host_proof"])
    assert again["accepted"] is True and again["host_proof"] != clone["host_proof"]
    back = _keep(db, proj, planner, "box-a", [{"item": i0}], now=T0 + timedelta(seconds=20),
                 host_id=HID_A, host_proof=proof)
    assert back["accepted"] is True and back["host_proof"] != proof
    assert back["renewed"] == [i0]
    refused = _keep(db, proj, host_b, "box-b", [], now=T0 + timedelta(seconds=30),
                    host_id=HID_A, host_proof=again["host_proof"])
    assert refused["accepted"] is False
    assert refused["reason"] == f"host id {HID_A} is already declared by a live host"
    assert refused["renewed"] == [] and refused["released"] == []
    [host] = _hosts(db, proj, T0 + timedelta(seconds=30))
    assert host["agent_id"] == planner and host["host_id"] == HID_A
    assert host["leased_items"] == 1


def test_a_displaced_agent_cannot_reclaim_once_its_window_has_passed(
        db, proj, planner, host_b, drain):
    """The reclaim lasts prior_seen_at plus the lease window (150s from T0), not until
    the new holder next renews, and not for the new holder's own window. At T0+150s the
    displaced agent is no longer live and the restart keeps the id.

    Sabotage: reclaim on a matching prior_proof with no window check and this declaration
    is accepted — `late['accepted'] is False` fails."""
    first = _keep(db, proj, planner, "box-a", [], now=T0, host_id=HID_A)
    proof = first["host_proof"]
    took = _keep(db, proj, host_b, "box-a", [], now=T0 + timedelta(seconds=5),
                 host_id=HID_A, host_proof=proof)
    assert took["accepted"] is True
    renewed = _keep(db, proj, host_b, "box-a", [], now=T0 + timedelta(seconds=8),
                    host_id=HID_A, host_proof=took["host_proof"])
    assert renewed["accepted"] is True
    # The new holder's row is still live (seen at T0+8s, window 150s). The displaced
    # agent's window, measured from T0, is not.
    late = _keep(db, proj, planner, "box-a", [], now=T0 + timedelta(seconds=150),
                 host_id=HID_A, host_proof=proof)
    assert late["accepted"] is False
    assert late["reason"] == f"host id {HID_A} is already declared by a live host"
    assert "host_proof" not in late
    [host] = _hosts(db, proj, T0 + timedelta(seconds=150))
    assert host["agent_id"] == host_b and host["host_id"] == HID_A and host["host"] == "box-a"


def test_the_route_keeps_the_holders_reclaim_after_the_clone_declares_twice(
        client, auth, db, proj, key, planner, host_b, drain):
    """The HTTP call is the surface a host actually hits. Two posts from the clone,
    then the original with the proof it saved, then the clone again.

    Caller sabotage: drop `host_proof` on the route's `declare_host` call and the
    clone's first post is refused — `b.json()['accepted'] is True` fails."""
    hdr = {"X-API-Key": key}
    a = client.post("/api/fleet/drain-host",
                    json={"project_id": proj, "agent_id": planner, "drain": "main",
                          "host": "box-a", "host_id": HID_A, "seats": 0}, headers=hdr)
    assert a.status_code == 200, a.text
    proof = a.json()["host_proof"]
    b = client.post("/api/fleet/drain-host",
                    json={"project_id": proj, "agent_id": host_b, "drain": "main",
                          "host": "box-b", "host_id": HID_A, "host_proof": proof, "seats": 0},
                    headers=hdr)
    assert b.status_code == 200, b.text
    assert b.json()["accepted"] is True and b.json()["host_proof"] != proof
    b2 = client.post("/api/fleet/drain-host",
                     json={"project_id": proj, "agent_id": host_b, "drain": "main",
                           "host": "box-b", "host_id": HID_A,
                           "host_proof": b.json()["host_proof"], "seats": 0},
                     headers=hdr)
    assert b2.status_code == 200, b2.text
    assert b2.json()["accepted"] is True
    back = client.post("/api/fleet/drain-host",
                       json={"project_id": proj, "agent_id": planner, "drain": "main",
                             "host": "box-a", "host_id": HID_A, "host_proof": proof, "seats": 0},
                       headers=hdr)
    assert back.status_code == 200, back.text
    assert back.json()["accepted"] is True and back.json()["host_id"] == HID_A
    assert back.json()["host_proof"] != proof
    refused = client.post("/api/fleet/drain-host",
                          json={"project_id": proj, "agent_id": host_b, "drain": "main",
                                "host": "box-b", "host_id": HID_A,
                                "host_proof": b2.json()["host_proof"], "seats": 0},
                          headers=hdr)
    assert refused.status_code == 200, refused.text
    body = refused.json()
    assert body["accepted"] is False
    assert body["reason"] == f"host id {HID_A} is already declared by a live host"
    assert "host_proof" not in body
    listed = client.get(f"/api/fleet/drains?project_id={proj}", headers=auth)
    hosts = listed.json()["drains"][0]["hosts"]
    assert [(h["host"], h["host_id"], h["agent_id"]) for h in hosts] == [
        ("box-a", HID_A, planner)]
    assert "host_proof" not in hosts[0]


def test_the_route_passes_host_proof_and_a_restart_keeps_the_id(
        client, auth, db, proj, key, planner, host_b, drain):
    """Caller sabotage: drop `host_proof` on the route's `declare_host` call and the
    restart is refused, because the service never sees the secret."""
    hdr = {"X-API-Key": key}
    a = client.post("/api/fleet/drain-host",
                    json={"project_id": proj, "agent_id": planner, "drain": "main",
                          "host": "box-a", "host_id": HID_A, "seats": 0}, headers=hdr)
    assert a.status_code == 200, a.text
    proof = a.json()["host_proof"]
    b = client.post("/api/fleet/drain-host",
                    json={"project_id": proj, "agent_id": host_b, "drain": "main",
                          "host": "box-a", "host_id": HID_A, "host_proof": proof, "seats": 0},
                    headers=hdr)
    assert b.status_code == 200, b.text
    assert b.json()["accepted"] is True and b.json()["host_id"] == HID_A
    assert b.json()["host_proof"] != proof
    bad = client.post("/api/fleet/drain-host",
                      json={"project_id": proj, "agent_id": planner, "drain": "main",
                            "host": "box-a", "host_id": HID_A, "host_proof": "nope"},
                      headers=hdr)
    assert bad.status_code == 422
    listed = client.get(f"/api/fleet/drains?project_id={proj}", headers=auth)
    hosts = listed.json()["drains"][0]["hosts"]
    assert [(h["host"], h["host_id"], h["agent_id"]) for h in hosts] == [
        ("box-a", HID_A, host_b)]
    assert "host_proof" not in hosts[0]
