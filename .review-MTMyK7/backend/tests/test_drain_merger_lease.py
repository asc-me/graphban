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
- a scope whose drain lives in a SIBLING project (one repo split across projects) is elected
  on that same drain, never told "merge as before"; a scope the caller has no standing for
  reads as a key that names nothing;
- the route is the key's: another project is 404, another key's agent is 422.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db import SessionLocal
from app.models import Project
from app.services import drains as drains_svc
from app.services import fleet as fleet_svc

from tests.test_drains import _mcp, _ok, _other_project, _prd, _add  # noqa: F401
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


def _lease(db, proj, agent, *, now, drain="main", scope="", release=False,
           allowed_project_ids=None):
    """Ask for the lease. A grant or a renewal declares `gh` first (GRPH-2598).

    The host name is the agent id, so two agents never share one `drain_hosts` row.
    An explicit release does not declare: giving the lease back is not merging.
    A scope the server does not know is left to `merger_lease`, which raises.
    """
    if not release:
        try:
            drains_svc.declare_host(
                db, project_id=proj, agent_id=agent,
                drain_ref=drain if str(drain or "").strip() else "",
                scope_ref="" if str(drain or "").strip() else scope,
                host=agent, capabilities=["gh"], renew_leases=False,
                update_offer=False, now=now, allowed_project_ids=allowed_project_ids)
        except drains_svc.DrainNotFound:
            pass
    return drains_svc.merger_lease(db, project_id=proj, agent_id=agent, drain_ref=drain,
                                   scope_ref=scope, release=release, now=now,
                                   allowed_project_ids=allowed_project_ids)


def _http_gh(client, headers, *, agent, drain="", scope="", project_id=None):
    """POST the declaration the route's grant now requires. Distinct host per agent."""
    body = {"agent_id": agent, "host": agent, "capabilities": ["gh"],
            "renew_leases": False, "update_offer": False}
    if project_id:
        body["project_id"] = project_id
    if drain:
        body["drain"] = drain
    if scope:
        body["scope"] = scope
    got = client.post("/api/fleet/drain-host", json=body, headers=headers)
    assert got.status_code == 200, got.text
    return got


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
    assert got["in_drain"] is False


# ---- a drain that holds a sibling project's PRD (the GRPH-2398 bounce) -----------------------
#
# A drain accepts a PRD from another project on the same repo. A `--prd` Merger on that PRD
# asks as ITS project, and the drain lives in the other one. Filtering the drain by the
# caller's project answered `drain: null, held: true` to every such host, so three hosts were
# each told they may merge one drain's PRs and nothing was elected.

@pytest.fixture()
def shared(client, auth, db, proj, key, planner):
    """Drain `main` in `proj` holding its own PRD and one from a sibling project on the same
    repo, and a host registered on the sibling project's own key."""
    db.get(Project, proj).repo_url = "github.com/acme/app"
    db.commit()
    other = _other_project(client, auth, db, "github.com/acme/app")
    own = _prd(client, auth, db, proj, "alpha")
    sibling = _prd(client, auth, db, other, "sibling")
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=own)
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=sibling)
    minted = client.post("/api/api-keys", json={
        "name": "sibling supervisor", "project_id": other, "expires_in_days": None,
        "tool_tiers": ["fleet", "prd"], "origin": "gban_setup"}, headers=auth)
    other_key = minted.json()["plaintext"]
    host = _ok(_mcp(client, other_key, "register_agent",
                    {"label": "sibling", "role_hint": "planner"}))["agent_id"]
    return {"other": other, "sibling": sibling, "own": own, "key": other_key, "host": host}


def test_a_scope_in_a_sibling_projects_drain_is_elected_on_that_drain(
        db, proj, planner, host_b, shared):
    """Sabotage: put back `if drain.project_id != project_id: drain = None` in the scope
    lookup and all three hosts are told `held: true` at the same instant."""
    other, sibling = shared["other"], shared["sibling"]
    a = _lease(db, other, shared["host"], now=T0, drain="", scope=sibling)
    # Elected (in_drain), and not described: the drain is a project this caller may not write.
    assert a["held"] is True and a["in_drain"] is True
    assert a["drain"] is None and a["drain_id"] is None and "another project" in a["reason"]
    # A second host on the same scope, the same instant: refused. Not "merge as before".
    b = _lease(db, other, host_b, now=T0, drain="", scope=sibling)
    assert b["held"] is False and b["in_drain"] is True and b["holder"] is None
    # The drain's own project, naming the drain: the SAME lease, so it is refused too, and it
    # is told who holds it — the record is its own to read.
    c = _lease(db, proj, planner, now=T0)
    assert c["held"] is False and c["drain"] == "main" and c["holder"] == shared["host"]
    # And through the drain's own scope: one drain, one merger, whichever scope is asked on.
    d = _lease(db, proj, planner, now=T0, drain="", scope=shared["own"])
    assert d["held"] is False and d["holder"] == shared["host"]
    # The lease is the drain's: fleet_status in the drain's project names the sibling's host.
    [row] = drains_svc.list_drains(db, proj)
    assert row["merger"]["agent_id"] == shared["host"]
    # It lapses and is released like any other: the drain's own host takes over on the clock.
    ttl = drains_svc.merger_lease_seconds()
    took = _lease(db, proj, planner, now=T0 + timedelta(seconds=ttl))
    assert took["held"] is True
    back = _lease(db, other, shared["host"], now=T0 + timedelta(seconds=ttl + 1), drain="",
                  scope=sibling)
    assert back["held"] is False and back["in_drain"] is True


def test_a_caller_that_writes_both_projects_is_told_the_drain(db, proj, planner, shared):
    drains_svc.declare_host(
        db, project_id=shared["other"], agent_id=shared["host"], host=shared["host"],
        scope_ref=shared["sibling"], capabilities=["gh"], renew_leases=False,
        update_offer=False, now=T0, allowed_project_ids=[shared["other"], proj])
    got = drains_svc.merger_lease(db, project_id=shared["other"], agent_id=shared["host"],
                                  scope_ref=shared["sibling"], now=T0,
                                  allowed_project_ids=[shared["other"], proj])
    assert got["held"] is True and got["drain"] == "main" and got["in_drain"] is True


def test_the_drains_project_elects_through_a_sibling_scope(db, proj, planner, host_b, shared):
    """The drain's own host asks by the sibling's PRD: the drain is its own, so it is elected
    and described even though the PRD is another project's."""
    a = _lease(db, proj, planner, now=T0, drain="", scope=shared["sibling"])
    assert a["held"] is True and a["drain"] == "main"
    b = _lease(db, proj, host_b, now=T0, drain="", scope=shared["sibling"])
    assert b["held"] is False and b["holder"] == planner


def test_a_scope_the_caller_has_no_standing_for_is_not_found_not_waved_through(
        client, auth, db, proj, planner, shared):
    """`held: true, drain: null` is only for a scope that is in no drain at all. A key that
    names nothing, and a PRD of a project the caller may not write that sits in a drain the
    caller may not write either, read the same: not found — which a Merger reads as a lease it
    does not hold, never as "merge as before"."""
    third = _other_project(client, auth, db, None)
    with pytest.raises(drains_svc.DrainNotFound) as unknown:
        _lease(db, third, planner, now=T0, drain="", scope="NOPE-P404")
    with pytest.raises(drains_svc.DrainNotFound) as foreign:
        _lease(db, third, planner, now=T0, drain="", scope=shared["sibling"])
    # One sentence for both, in the caller's own words: it does not say which keys exist.
    assert str(unknown.value).replace("NOPE-P404", "X") == \
        str(foreign.value).replace(shared["sibling"], "X")
    # A foreign PRD in no drain at all is the same answer, not "in no drain".
    stray = _prd(client, auth, db, shared["other"], "stray")
    with pytest.raises(drains_svc.DrainNotFound):
        _lease(db, third, planner, now=T0, drain="", scope=stray)
    # Nothing was elected by any of the three.
    [row] = drains_svc.list_drains(db, proj)
    assert row["merger"]["agent_id"] is None


def test_the_route_elects_a_sibling_projects_scope_through_its_own_key(
        client, auth, db, proj, key, planner, shared):
    """The Merger's path for the bounce's case: project B's key and agent, B's PRD, the drain
    in project A. Sabotage: discard a drain that is not the caller's project's in the scope
    lookup and the first ask answers `in_drain: false`, and the drain's own host is then
    granted too."""
    theirs = {"X-API-Key": shared["key"]}
    # The sibling key cannot name the drain. It declares by the scope it serves.
    _http_gh(client, theirs, agent=shared["host"], scope=shared["sibling"])
    _http_gh(client, {"X-API-Key": key}, agent=planner, drain="main", project_id=proj)
    a = client.post("/api/fleet/merger-lease",
                    json={"agent_id": shared["host"], "scope": shared["sibling"]},
                    headers=theirs)
    assert a.status_code == 200, a.text
    assert a.json()["held"] is True and a.json()["in_drain"] is True
    assert a.json()["drain"] is None and a.json()["drain_id"] is None
    # The drain's own host, on the drain's key: one lease, already held.
    b = client.post("/api/fleet/merger-lease",
                    json={"project_id": proj, "agent_id": planner, "drain": "main"},
                    headers={"X-API-Key": key})
    assert b.status_code == 200, b.text
    assert b.json()["held"] is False and b.json()["holder"] == shared["host"]
    # The sibling's key cannot name the drain itself — that is the other project's — nor ask
    # on that project's own PRD: both are not found.
    named = client.post("/api/fleet/merger-lease",
                        json={"agent_id": shared["host"], "drain": "main"}, headers=theirs)
    assert named.status_code == 404, named.text
    own = client.post("/api/fleet/merger-lease",
                      json={"agent_id": shared["host"], "scope": shared["own"]}, headers=theirs)
    assert own.status_code == 404, own.text
    nothing = client.post("/api/fleet/merger-lease",
                          json={"agent_id": shared["host"], "scope": "NOPE-P404"},
                          headers=theirs)
    assert nothing.status_code == 404, nothing.text
    # Its release gives the lease back, and the drain's own host then holds it.
    gone = client.post("/api/fleet/merger-lease",
                       json={"agent_id": shared["host"], "scope": shared["sibling"],
                             "release": True}, headers=theirs)
    assert gone.json()["released"] is True and gone.json()["held"] is False
    took = client.post("/api/fleet/merger-lease",
                       json={"project_id": proj, "agent_id": planner, "drain": "main"},
                       headers={"X-API-Key": key})
    assert took.json()["held"] is True


def test_fleet_status_names_the_merger(client, db, proj, key, planner, drain):
    _lease(db, proj, planner, now=datetime.now(timezone.utc))
    status = _ok(_mcp(client, key, "fleet_status", {"agent_id": planner, "view": "roster"}))
    [row] = status["drains"]
    assert row["merger"]["agent_id"] == planner and row["merger"]["live"] is True


def test_the_route_elects_through_the_key(client, auth, proj, key, planner, host_b, drain):
    """The Merger's path: two hosts on the drain's key, through REST."""
    hdr = {"X-API-Key": key}
    _http_gh(client, hdr, agent=planner, drain="main", project_id=proj)
    _http_gh(client, hdr, agent=host_b, drain="main", project_id=proj)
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


def test_a_key_that_writes_both_projects_is_told_the_drain_through_the_route(
        client, auth, db, proj, shared):
    """One account-wide key asking as the SIBLING project: its standing is every project it
    may write, so the drain is named. Sabotage: drop `allowed_project_ids` from the route and
    the reply is the undescribed one (`drain: null`)."""
    wide = client.post("/api/api-keys", json={"name": "wide", "expires_in_days": None,
                                              "tool_tiers": ["fleet", "prd"]}, headers=auth)
    assert wide.status_code == 201, wide.text
    wide = wide.json()["plaintext"]
    host = _ok(_mcp(client, wide, "register_agent",
                    {"label": "w", "role_hint": "planner",
                     "project_id": shared["other"]}))["agent_id"]
    _http_gh(client, {"X-API-Key": wide}, agent=host, scope=shared["sibling"],
             project_id=shared["other"])
    got = client.post("/api/fleet/merger-lease",
                      json={"project_id": shared["other"], "agent_id": host,
                            "scope": shared["sibling"]}, headers={"X-API-Key": wide})
    assert got.status_code == 200, got.text
    assert got.json()["held"] is True and got.json()["drain"] == "main"
    assert got.json()["in_drain"] is True
