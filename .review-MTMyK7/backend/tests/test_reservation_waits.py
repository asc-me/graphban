"""GRPH-2612. The drain record stores what each host measured, and the Fleet payload merges it.

Null is not measured. A bad post does not fail the host declaration and does not wipe a
summary already stored. One host does not erase the other's waits.

Sabotage: stop putting `reservation_waits` on `payload` (or stop merging `by_host`) and
the list/route tests fail. Dropping the field in the drain-host route fails the route test.
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.services import drains as drains_svc

from tests.test_drains import _add, _ok, _prd  # noqa: F401
from tests.test_drains import db, key, planner, proj  # noqa: F401

T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
PATH = "fleet/src/gbfleet/until.py:run"


def _drain(client, auth, db, proj, key, planner):
    prd = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", prd))
    return "main"


def _summary(item, seconds, path=PATH, *, holder="GRPH-A2", seated=True):
    return {
        "measured": True,
        "total_seconds": seconds,
        "items": [{
            "item": item, "seconds": seconds, "holder": holder,
            "reserved": path, "seated": seated,
        }],
        "paths": [{"path": path, "waits": 1, "seconds": seconds}],
    }


def test_a_new_drain_is_not_measured(client, auth, db, proj, key, planner):
    _drain(client, auth, db, proj, key, planner)
    [row] = drains_svc.list_drains(db, proj)
    assert row["reservation_waits"] == {
        "measured": False, "total_seconds": None, "items": [], "paths": [],
    }


def test_two_hosts_merge_and_a_later_post_without_the_field_does_not_clear(
        client, auth, db, proj, key, planner):
    _drain(client, auth, db, proj, key, planner)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=0, reservation_waits=_summary("GRPH-1", 4), now=T0)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-b",
        seats=0, reservation_waits=_summary("GRPH-2", 6, holder="GRPH-A3"), now=T0)
    [row] = drains_svc.list_drains(db, proj)
    got = row["reservation_waits"]
    assert got["measured"] is True and got["total_seconds"] == 10
    assert {item["item"] for item in got["items"]} == {"GRPH-1", "GRPH-2"}
    [path] = got["paths"]
    assert path == {"path": PATH, "waits": 2, "seconds": 10}
    # The reserved string is stored whole, colon and all.
    assert PATH in {item["reserved"] for item in got["items"]}

    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=1, now=T0)
    [again] = drains_svc.list_drains(db, proj)
    assert again["reservation_waits"]["total_seconds"] == 10
    assert {item["item"] for item in again["reservation_waits"]["items"]} == {"GRPH-1", "GRPH-2"}


def test_a_bad_summary_does_not_fail_the_post_or_wipe_what_was_stored(
        client, auth, db, proj, key, planner):
    _drain(client, auth, db, proj, key, planner)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=0, reservation_waits=_summary("GRPH-1", 4), now=T0)
    bad = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        seats=1, reservation_waits="nope", now=T0)
    assert "left the stored waits" in bad["reservation_waits_unrecorded"]
    [row] = drains_svc.list_drains(db, proj)
    assert row["reservation_waits"]["items"][0]["item"] == "GRPH-1"
    assert row["reservation_waits"]["total_seconds"] == 4


def test_the_route_stores_the_summary_and_a_bad_body_still_renews(
        client, auth, db, proj, key, planner):
    """CALL. The route is what `post_drain_host` hits. Dropping the field fails this."""
    _drain(client, auth, db, proj, key, planner)
    hdr = {"X-API-Key": key}
    posted = client.post("/api/fleet/drain-host", json={
        "project_id": proj, "agent_id": planner, "drain": "main", "host": "box-a",
        "capacity": 2, "adapters": ["claude"], "seats": 1, "keep": [],
        "reservation_waits": _summary("GRPH-9", 12.5),
    }, headers=hdr)
    assert posted.status_code == 200, posted.text
    [row] = drains_svc.list_drains(db, proj)
    got = row["reservation_waits"]
    assert got["measured"] is True and got["total_seconds"] == 12.5
    assert got["items"][0]["item"] == "GRPH-9"
    assert got["items"][0]["reserved"] == PATH
    assert got["paths"][0]["path"] == PATH

    bad = client.post("/api/fleet/drain-host", json={
        "project_id": proj, "agent_id": planner, "drain": "main", "host": "box-a",
        "seats": 1, "keep": [], "reservation_waits": "nope",
    }, headers=hdr)
    assert bad.status_code == 200, bad.text
    assert "left the stored waits" in bad.json()["reservation_waits_unrecorded"]
    [still] = drains_svc.list_drains(db, proj)
    assert still["reservation_waits"]["items"][0]["item"] == "GRPH-9"
    assert still["reservation_waits"]["total_seconds"] == 12.5
