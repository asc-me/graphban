"""A finished drain cycle is a record promote can read (GRPH-2627).

A declaration says a host is serving. A cycle says a pass ended, which versions it ran,
and whether it stalled. `governed` is true because this looked: an empty list is nothing
recorded, not a clean pass.

Caller sabotage lives on the route. Post `stalled: true` and `stalled: false` and read
both back. Hardcoding `stalled=False` in `post_drain_cycle`, or dropping the argument,
fails the true row.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services import drains as drains_svc

from tests.test_drains import _add, _ok, _prd
from tests.test_drains import db, key, planner, proj  # noqa: F401  pytest fixtures

T0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def drain(client, auth, db, proj, key, planner):
    scope = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", scope))
    return "main"


def _record(db, proj, **kw):
    body = dict(drain_ref="main", host="box-a", stalled=False, channel="beta",
                fleet_version="0.18.76rc1", box_version="2026.12.49", cli_version="",
                now=T0)
    body.update(kw)
    return drains_svc.record_cycle(db, project_id=proj, **body)


def test_a_project_with_no_cycles_was_still_read(db, proj):
    got = drains_svc.list_cycles(db, proj)
    assert got == {"governed": True, "cycles": [], "project_id": proj}


def test_a_cycle_keeps_the_stall_the_channel_and_the_versions(db, proj, drain):
    clean = _record(db, proj, stalled=False, channel="beta", host="box-a")
    stalled = _record(db, proj, stalled=True, channel="stable", host="box-b",
                      box_version="2026.12.48", now=T0.replace(minute=5))
    unset = _record(db, proj, stalled=False, channel="", host="box-c",
                    fleet_version="", box_version="", now=T0.replace(minute=10))
    assert clean["stalled"] is False and clean["channel"] == "beta"
    assert clean["fleet_version"] == "0.18.76rc1" and clean["box_version"] == "2026.12.49"
    assert stalled["stalled"] is True and stalled["channel"] == "stable"
    assert unset["channel"] == "" and unset["box_version"] == ""
    listed = drains_svc.list_cycles(db, proj)
    assert listed["governed"] is True
    rows = {(row["host"], row["stalled"], row["channel"]) for row in listed["cycles"]}
    assert rows == {("box-a", False, "beta"), ("box-b", True, "stable"), ("box-c", False, "")}


def test_a_missing_stall_is_refused_and_stores_nothing(db, proj, drain):
    with pytest.raises(drains_svc.DrainRefused, match="stalled must be true or false"):
        _record(db, proj, stalled=None)
    with pytest.raises(drains_svc.DrainRefused, match="stalled must be true or false"):
        _record(db, proj, stalled="false")
    assert drains_svc.list_cycles(db, proj)["cycles"] == []


def test_a_channel_the_box_did_not_set_to_beta_or_stable_is_refused(db, proj, drain):
    with pytest.raises(drains_svc.DrainRefused, match="channel must be beta, stable, or empty"):
        _record(db, proj, channel="canary")
    assert drains_svc.list_cycles(db, proj)["cycles"] == []
    # The words the host might send are folded. "Beta" is beta, not a third channel.
    got = _record(db, proj, channel="Beta")
    assert got["channel"] == "beta"


def test_a_cycle_names_its_host_and_its_drain(db, proj, drain):
    with pytest.raises(drains_svc.DrainRefused, match="name the host"):
        _record(db, proj, host="  ")
    with pytest.raises(drains_svc.DrainNotFound):
        _record(db, proj, drain_ref="missing")
    assert drains_svc.list_cycles(db, proj)["cycles"] == []


def test_the_route_records_both_stalls_and_the_channel_it_was_given(
        client, proj, key, planner, drain):
    """Caller sabotage: `post_drain_cycle` has to pass `stalled` and `channel` through.

    Hardcoding `stalled=False` makes the true post come back false. Dropping `channel`
    stores empty for a beta post.
    """
    hdr = {"X-API-Key": key}
    common = {"project_id": proj, "agent_id": planner, "drain": "main",
              "fleet_version": "0.18.76rc1", "box_version": "2026.12.49", "cli_version": ""}
    clean = client.post("/api/fleet/drain-cycle", headers=hdr, json={
        **common, "host": "box-a", "stalled": False, "channel": "beta"})
    assert clean.status_code == 200, clean.text
    assert clean.json()["stalled"] is False and clean.json()["channel"] == "beta"
    assert clean.json()["box_version"] == "2026.12.49"
    stalled = client.post("/api/fleet/drain-cycle", headers=hdr, json={
        **common, "host": "box-b", "stalled": True, "channel": "stable"})
    assert stalled.status_code == 200, stalled.text
    assert stalled.json()["stalled"] is True and stalled.json()["channel"] == "stable"
    missing = client.post("/api/fleet/drain-cycle", headers=hdr, json={
        **common, "host": "box-c", "channel": "beta"})
    assert missing.status_code == 422
    listed = client.get("/api/fleet/drain-cycles", params={"project_id": proj}, headers=hdr)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["governed"] is True
    rows = {(row["host"], row["stalled"], row["channel"]) for row in body["cycles"]}
    assert ("box-a", False, "beta") in rows
    assert ("box-b", True, "stable") in rows
