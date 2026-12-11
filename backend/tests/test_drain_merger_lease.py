"""The drain's one merger (GRPH-2398, PRD GRPH-P122 "Merge and review").

"Only one host merges a drain's PRs at a time." The merger is elected by a server lease: each
host's Merger asks `POST /api/fleet/merger-lease` before it lands a PR, and one conditional
UPDATE decides. What these tests pin:

- one host is granted the lease; a second host asking while it is live is refused and told who
  holds it; the holder renews by asking again;
- when the holder stops renewing (it died), the lease lapses on the presence timeout and the
  next host to ask takes merging over — and the old holder, back, is then refused;
- a release hands it over at once;
- a Merger started on a scope finds its drain through the scope; a scope in no drain has no
  drain-wide merger to elect and is told to merge as before;
- the route is the key's: another project is 404, another key's agent is 422.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db import SessionLocal
from app.services import drains as drains_svc
from app.services import fleet as fleet_svc

from tests.test_drains import _mcp, _ok, _prd, _add  # noqa: F401  (fixtures below reuse them)
from tests.test_drains import db, key, planner, proj  # noqa: F401  pytest fixtures

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def host_b(client, key):
    """A second host attached to the same drain on the drain's one supervisor key."""
    got = _ok(_mcp(client, key, "register_agent", {"label": "outpost", "role_hint": "planner"}))
    return got["agent_id"]


@pytest.fixture()
def drain(client, auth, db, proj, key, planner):
    a = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", a))
    return {"name": "main", "scope": a}


def _lease(db, proj, agent, *, now, drain="main", scope="", release=False):
    return drains_svc.merger_lease(db, project_id=proj, agent_id=agent, drain_ref=drain,
                                   scope_ref=scope, release=release, now=now)


def test_one_host_holds_the_lease_and_the_other_is_told_who(db, proj, planner, host_b, drain):
    """Sabotage: drop the `merger_agent_id == agent_id`-or-lapsed condition from the UPDATE
    and the second host is granted the lease too — the second assertion fails."""
    a = _lease(db, proj, planner, now=T0)
    assert a["held"] is True and a["holder"] is None and a["drain"] == "main"
    b = _lease(db, proj, host_b, now=T0 + timedelta(seconds=1))
    assert b["held"] is False and b["holder"] == planner
    # The holder renews by asking again, and the window moves with it.
    again = _lease(db, proj, planner, now=T0 + timedelta(seconds=100))
    assert again["held"] is True
    assert datetime.fromisoformat(again["expires_at"]) > datetime.fromisoformat(a["expires_at"])
    assert _lease(db, proj, host_b, now=T0 + timedelta(seconds=200))["held"] is False


def test_a_dead_holder_lapses_and_another_host_takes_merging_over(
        db, proj, planner, host_b, drain):
    ttl = drains_svc.merger_lease_seconds()
    assert ttl == fleet_svc.presence_ttl_seconds()
    assert _lease(db, proj, planner, now=T0)["held"] is True
    assert _lease(db, proj, host_b, now=T0 + timedelta(seconds=ttl - 1))["held"] is False
    took = _lease(db, proj, host_b, now=T0 + timedelta(seconds=ttl))
    assert took["held"] is True
    # The old holder comes back after its lease lapsed: it is refused, not re-elected, so two
    # hosts never both believe they merge.
    back = _lease(db, proj, planner, now=T0 + timedelta(seconds=ttl + 1))
    assert back["held"] is False and back["holder"] == host_b


def test_a_release_hands_the_lease_over_at_once(db, proj, planner, host_b, drain):
    assert _lease(db, proj, planner, now=T0)["held"] is True
    # Only the holder's release clears it. A host that does not hold the lease is told its
    # release gave nothing back and who still merges, never `released: true`. Sabotage:
    # answer `released` from the request instead of the write and this assertion fails.
    not_mine = _lease(db, proj, host_b, now=T0, release=True)
    assert not_mine["held"] is False and not_mine["released"] is False
    assert not_mine["holder"] == planner
    assert _lease(db, proj, host_b, now=T0)["held"] is False
    gone = _lease(db, proj, planner, now=T0, release=True)
    assert gone["held"] is False and gone["holder"] is None and gone["released"] is True
    assert _lease(db, proj, host_b, now=T0 + timedelta(seconds=1))["held"] is True


def test_two_sessions_asking_at_the_same_instant_elect_one(proj, planner, host_b, drain):
    """Two hosts are two sessions. Each asks at the same `now` with nobody holding; exactly one
    is granted, because the grant is one conditional UPDATE, not a read and then a write."""
    s1, s2 = SessionLocal(), SessionLocal()
    try:
        got = [_lease(s1, proj, planner, now=T0)["held"],
               _lease(s2, proj, host_b, now=T0)["held"]]
    finally:
        s1.close()
        s2.close()
    assert got == [True, False]


def test_a_merger_finds_its_drain_through_its_scope(client, auth, db, proj, planner, drain):
    got = _lease(db, proj, planner, now=T0, drain="", scope=drain["scope"])
    assert got["drain"] == "main" and got["held"] is True


def test_a_scope_in_no_drain_merges_as_before(client, auth, db, proj, planner):
    lone = _prd(client, auth, db, proj, "lone")
    got = _lease(db, proj, planner, now=T0, drain="", scope=lone)
    assert got["drain"] is None and got["held"] is True and "in no drain" in got["reason"]


def test_fleet_status_names_the_merger(client, db, proj, key, planner, drain):
    _lease(db, proj, planner, now=datetime.now(timezone.utc))
    status = _ok(_mcp(client, key, "fleet_status", {"agent_id": planner, "view": "roster"}))
    [row] = status["drains"]
    assert row["merger"]["agent_id"] == planner and row["merger"]["live"] is True


def test_the_route_elects_through_the_key(client, auth, proj, key, planner, host_b, drain):
    """The Merger's path: two hosts on the drain's key, through REST."""
    hdr = {"X-API-Key": key}
    a = client.post("/api/fleet/merger-lease",
                    json={"project_id": proj, "agent_id": planner, "drain": "main"}, headers=hdr)
    assert a.status_code == 200, a.text
    assert a.json()["held"] is True
    b = client.post("/api/fleet/merger-lease",
                    json={"project_id": proj, "agent_id": host_b, "scope": drain["scope"]},
                    headers=hdr)
    assert b.status_code == 200, b.text
    assert b.json()["held"] is False and b.json()["holder"] == planner

    # `release` reaches the service through the route: the holder gives the lease back and
    # the other host holds it on its next ask. Sabotage: drop `release=body.release` from the
    # route and the release renews instead, so `released` is false and host B stays refused.
    gone = client.post("/api/fleet/merger-lease",
                       json={"project_id": proj, "agent_id": planner, "drain": "main",
                             "release": True}, headers=hdr)
    assert gone.status_code == 200, gone.text
    assert gone.json()["released"] is True and gone.json()["held"] is False
    took = client.post("/api/fleet/merger-lease",
                       json={"project_id": proj, "agent_id": host_b, "drain": "main"},
                       headers=hdr)
    assert took.json()["held"] is True

    unnamed = client.post("/api/fleet/merger-lease",
                          json={"project_id": proj, "agent_id": planner}, headers=hdr)
    assert unnamed.status_code == 422
    missing = client.post("/api/fleet/merger-lease",
                          json={"project_id": proj, "agent_id": planner, "drain": "nope"},
                          headers=hdr)
    assert missing.status_code == 404


def test_another_projects_key_and_another_keys_agent_are_refused(
        client, auth, proj, key, planner, drain):
    other = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    minted = client.post("/api/api-keys", json={
        "name": "other", "project_id": other, "expires_in_days": None,
        "tool_tiers": ["fleet", "prd"], "origin": "gban_setup"}, headers=auth)
    other_key = minted.json()["plaintext"]
    hdr = {"X-API-Key": other_key}
    # A project the key cannot write reads as one that does not exist.
    r = client.post("/api/fleet/merger-lease",
                    json={"project_id": proj, "agent_id": planner, "drain": "main"}, headers=hdr)
    assert r.status_code == 404, r.text
    # This key's project, but an agent registered on another key: not its name to hold.
    r = client.post("/api/fleet/merger-lease",
                    json={"project_id": other, "agent_id": planner, "drain": "main"},
                    headers=hdr)
    assert r.status_code == 422, r.text
