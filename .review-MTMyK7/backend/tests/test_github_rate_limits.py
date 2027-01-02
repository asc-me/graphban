"""GRPH-2633. The drain record stores the last GitHub rate-limit event per identity.

Null is "no host has reported", not "no limit was hit". A bad post does not fail the host
declaration and does not wipe a budget already stored. One host does not erase the other's.
The newest event per identity wins, and every host that reported it is named.

Sabotage: stop putting `github_rate_limits` on `payload` (or stop merging `by_host`) and the
list/route tests fail. Dropping the field in the drain-host route fails the route test.
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.services import drains as drains_svc

from tests.test_drains import _add, _ok, _prd  # noqa: F401
from tests.test_drains import db, key, planner, proj  # noqa: F401

T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
FUTURE = "2030-01-01T00:00:00+00:00"
PAST = "2020-01-01T00:00:00+00:00"


def _drain(client, auth, db, proj, key, planner):
    prd = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", prd))
    return "main"


def _budget(identity="octocat", limit="graphql", *, reset_at=FUTURE, seen_at=None,
            remaining=0, kind="person", measured=True):
    return {
        "measured": measured,
        "identities": {
            identity: {
                "kind": kind, "limit": limit, "reset_at": reset_at,
                "remaining": remaining,
                "seen_at": seen_at or T0.isoformat(),
            },
        },
    }


def test_a_new_drain_has_no_reported_budget(client, auth, db, proj, key, planner):
    _drain(client, auth, db, proj, key, planner)
    [row] = drains_svc.list_drains(db, proj)
    assert row["github_rate_limits"] == {"measured": False, "identities": []}


def test_two_hosts_reporting_one_identity_merge_and_names_both(
        client, auth, db, proj, key, planner):
    _drain(client, auth, db, proj, key, planner)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=0, github_rate_limits=_budget(seen_at=T0.isoformat()), now=T0)
    later = T0.replace(minute=30).isoformat()
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-b",
        seats=0, github_rate_limits=_budget(reset_at=FUTURE, seen_at=later, remaining=5),
        now=T0)
    [row] = drains_svc.list_drains(db, proj)
    got = row["github_rate_limits"]
    assert got["measured"] is True
    [ev] = got["identities"]
    assert ev["identity"] == "octocat" and ev["limit"] == "graphql"
    assert ev["kind"] == "person" and ev["remaining"] == 5
    assert ev["seen_at"] == later  # the newest event per identity wins
    assert ev["hosts"] == ["box-a", "box-b"]
    assert ev["active"] is True  # reset is in the future

    # A later post without the field does not clear the stored budget.
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=1, now=T0)
    [again] = drains_svc.list_drains(db, proj)
    assert again["github_rate_limits"]["identities"][0]["identity"] == "octocat"


def test_a_reset_that_has_passed_is_not_active(client, auth, db, proj, key, planner):
    _drain(client, auth, db, proj, key, planner)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=0, github_rate_limits=_budget(reset_at=PAST), now=T0)
    [row] = drains_svc.list_drains(db, proj)
    assert row["github_rate_limits"]["identities"][0]["active"] is False


def test_an_unreadable_reset_stays_held(client, auth, db, proj, key, planner):
    """A reset that cannot be placed on a clock is not 'free now' — the quiet reading."""
    _drain(client, auth, db, proj, key, planner)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=0, github_rate_limits=_budget(reset_at=None), now=T0)
    [row] = drains_svc.list_drains(db, proj)
    assert row["github_rate_limits"]["identities"][0]["active"] is True


def test_an_event_that_cannot_name_its_limit_is_not_stored(
        client, auth, db, proj, key, planner):
    _drain(client, auth, db, proj, key, planner)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=0, github_rate_limits=_budget(limit="unknown"), now=T0)
    [row] = drains_svc.list_drains(db, proj)
    assert row["github_rate_limits"] == {"measured": True, "identities": []}


def test_a_bad_summary_does_not_fail_the_post_or_wipe_what_was_stored(
        client, auth, db, proj, key, planner):
    _drain(client, auth, db, proj, key, planner)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=0, github_rate_limits=_budget(), now=T0)
    bad = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=1, github_rate_limits="nope", now=T0)
    assert "left the stored budget" in bad["github_rate_limits_unrecorded"]
    [row] = drains_svc.list_drains(db, proj)
    assert row["github_rate_limits"]["identities"][0]["identity"] == "octocat"


def test_the_route_stores_the_budget_and_a_bad_body_still_renews(
        client, auth, db, proj, key, planner):
    """CALL. The route is what `post_drain_host` hits. Dropping the field fails this."""
    _drain(client, auth, db, proj, key, planner)
    hdr = {"X-API-Key": key}
    posted = client.post("/api/fleet/drain-host", json={
        "project_id": proj, "agent_id": planner, "drain": "main", "host": "box-a",
        "capacity": 2, "adapters": ["claude"], "seats": 1, "keep": [],
        "github_rate_limits": _budget(identity="octocat", remaining=3),
    }, headers=hdr)
    assert posted.status_code == 200, posted.text
    [row] = drains_svc.list_drains(db, proj)
    got = row["github_rate_limits"]
    assert got["measured"] is True
    assert got["identities"][0]["identity"] == "octocat"
    assert got["identities"][0]["remaining"] == 3

    bad = client.post("/api/fleet/drain-host", json={
        "project_id": proj, "agent_id": planner, "drain": "main", "host": "box-a",
        "seats": 1, "keep": [], "github_rate_limits": "nope",
    }, headers=hdr)
    assert bad.status_code == 200, bad.text
    assert "left the stored budget" in bad.json()["github_rate_limits_unrecorded"]
    [still] = drains_svc.list_drains(db, proj)
    assert still["github_rate_limits"]["identities"][0]["identity"] == "octocat"


def test_payload_picks_the_newest_event_per_identity_across_hosts():
    stored = {"by_host": {
        "box-a": {"measured": True, "identities": {
            "octocat": {"kind": "person", "limit": "graphql", "reset_at": FUTURE,
                        "remaining": 0, "seen_at": "2026-12-17T12:00:00+00:00"}}},
        "box-b": {"measured": True, "identities": {
            "octocat": {"kind": "person", "limit": "rest", "reset_at": FUTURE,
                        "remaining": 9, "seen_at": "2026-12-17T12:30:00+00:00"}}},
    }}
    got = drains_svc.github_rate_limits_payload(stored, now=T0)
    [ev] = got["identities"]
    assert ev["limit"] == "rest" and ev["remaining"] == 9
    assert ev["hosts"] == ["box-a", "box-b"]


def test_payload_absent_column_is_not_measured():
    assert drains_svc.github_rate_limits_payload(None) == {
        "measured": False, "identities": []}
    assert drains_svc.github_rate_limits_payload({"by_host": {}}) == {
        "measured": False, "identities": []}
