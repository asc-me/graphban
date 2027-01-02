"""A PRD-limited key is an allowlist of tools and drain routes (GRPH-3422).

Every tool that writes is on the allowed list or the refused list; a new one on neither fails
here. Refusals sit next to a control showing the key's own PRD still works.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app import mcp_server
from app.models import Item
from app.security import authz
from tests.test_api_key_prd_scope import (  # noqa: F401  (fixtures)
    _agent, _err, _item, _mcp, _mint, _ok, db, drain, mine, other_proj, owner_key, proj, theirs,
)


def test_every_writing_tool_is_allowed_or_refused():
    writes = {t["name"] for t in mcp_server.TOOLS} - set(mcp_server._READ_ONLY)
    both = authz.PRD_KEY_ALLOWED_WRITES & authz.PRD_KEY_REFUSED_WRITES
    assert not both, f"on both lists: {sorted(both)}"
    unlisted = writes - authz.PRD_KEY_ALLOWED_WRITES - authz.PRD_KEY_REFUSED_WRITES
    assert not unlisted, f"a writing tool on neither PRD-key list: {sorted(unlisted)}"


@pytest.mark.parametrize("tool", [
    "create_project", "create_prd", "create_line", "close_prd",
    "request_review", "post_comment",
])
def test_a_refused_tool_is_refused_by_name(client, drain, tool):
    err = _err(_mcp(client, drain["plaintext"], tool, {"name": "x", "title": "x"}))
    assert tool in err["message"]


def test_it_edits_only_its_own_prd(client, drain, mine, theirs):
    key = drain["plaintext"]
    assert "update_prd" in authz.PRD_KEY_ALLOWED_WRITES
    err = _err(_mcp(client, key, "update_prd", {"prd_id": theirs["id"], "title": "taken"}))
    assert "limited to PRD" in err["message"]
    res = _mcp(client, key, "update_prd", {"prd_id": mine["id"], "title": "renamed"})
    assert "limited to PRD" not in str(res)


def test_its_own_work_still_goes_through(client, drain, mine):
    key = drain["plaintext"]
    agent = _agent(client, key, "w")
    item = _item(client, key, "mine", ["a.py"], prd_id=mine["id"])
    assert item
    _ok(_mcp(client, key, "heartbeat", {"agent_id": agent}))


def _wait(client, key, title, prd_id):
    return _ok(_mcp(client, key, "create_item", {
        "title": title, "prd_id": prd_id, "issue": "the drain needs a choice",
        "question": "which store?", "options": ["redis", "postgres"],
    }))["id"]


def test_a_prd_key_cannot_answer_another_prds_wait(client, drain, mine, theirs, owner_key):
    """Clause 1 and clause 4: another PRD's wait is refused; its own wait still answers."""
    key = drain["plaintext"]
    agent = _agent(client, key, "w")
    outside = _wait(client, owner_key, "other PRD's wait", theirs["id"])
    inside = _wait(client, owner_key, "the drain's wait", mine["id"])
    source = {"kind": "session", "quote": "the user said redis"}

    err = _err(_mcp(client, key, "answer_wait", {
        "wait": outside, "answer": "redis", "agent_id": agent, "source": source}))
    assert err.get("rule_id") == authz.PRD_KEY_RULE, err
    assert "limited to PRD" in err["message"]
    assert outside in err["message"]

    out = _ok(_mcp(client, key, "answer_wait", {
        "wait": inside, "answer": "redis", "agent_id": agent, "source": source}))
    assert out["wait"] == inside


def test_a_prd_key_cannot_extract_lessons_from_another_prds_item(
        client, drain, mine, theirs, owner_key):
    outside = _item(client, owner_key, "other PRD's work", ["ops/deploy.sh"], prd_id=theirs["id"])
    inside = _item(client, owner_key, "the drain's work", ["svc/a.py"], prd_id=mine["id"])
    err = _err(_mcp(client, drain["plaintext"], "extract_lessons", {"id": outside}))
    assert err.get("rule_id") == authz.PRD_KEY_RULE, err
    assert "limited to PRD" in err["message"]
    res = _mcp(client, drain["plaintext"], "extract_lessons", {"id": inside})
    if res.get("isError"):
        assert res["structuredContent"]["error"].get("rule_id") != authz.PRD_KEY_RULE, res
    else:
        _ok(res)


def test_drain_routes_refuse_another_prd(client, auth, drain, mine, theirs):
    key = {"X-API-Key": drain["plaintext"]}
    agent = _agent(client, drain["plaintext"], "w")
    body = {"agent_id": agent, "host": "h", "scope": theirs["key"] if "key" in theirs
            else theirs["id"]}
    for path in ("/api/fleet/github-token", "/api/fleet/gitlab-token"):
        r = client.post(path, json=body, headers=key)
        assert r.status_code == 403, (path, r.text)
    r = client.post("/api/fleet/merger-lease", json={"agent_id": agent, "scope": theirs["id"]},
                    headers=key)
    assert r.status_code == 403, r.text
    r = client.post("/api/fleet/drain-host", json={"agent_id": agent, "host": "h"}, headers=key)
    assert r.status_code == 403, r.text
    # control: its own PRD is not refused by the PRD limit
    r = client.post("/api/fleet/merger-lease", json={"agent_id": agent, "scope": mine["id"]},
                    headers=key)
    assert r.status_code != 403, r.text


# ---- the drain routes read and write only the drain holding the key's PRD ---------------------

@pytest.fixture()
def two_drains(client, auth, db, proj):
    """Two approved PRDs in one project, each on its own drain, and a key limited to the first."""
    from tests import test_drains as td

    planner_key = client.post(
        "/api/api-keys",
        json={"name": "supervisor", "project_id": proj, "expires_in_days": None,
              "tool_tiers": ["fleet", "prd"], "origin": "gban_setup"},
        headers=auth).json()["plaintext"]
    planner = _ok(_mcp(client, planner_key, "register_agent",
                       {"label": "p", "role_hint": "planner"}))["agent_id"]
    own = td._prd(client, auth, db, proj, "own")
    other = td._prd(client, auth, db, proj, "other")
    _ok(td._add(client, planner_key, planner, "own", own))
    _ok(td._add(client, planner_key, planner, "other", other))
    minted = _mint(client, auth, prd_id=own)
    assert minted.status_code == 201, minted.text
    limited = minted.json()["plaintext"]
    return {"proj": proj, "own": own, "other": other, "limited": limited, "planner": planner,
            "planner_key": planner_key,
            "limited_hdr": {"X-API-Key": limited}, "planner_hdr": {"X-API-Key": planner_key},
            "agent": _agent(client, limited, "w")}


def _cycle(db, proj, drain_name, host):
    from app.services import drains as drains_svc

    return drains_svc.record_cycle(db, project_id=proj, drain_ref=drain_name, host=host,
                                   stalled=False, fleet_version="1.0.0")


def _refused(r):
    assert r.status_code == 403, r.text
    assert "limited to PRD" in r.text, r.text


def test_drain_cycles_are_read_for_its_own_drain_only(client, db, two_drains):
    d = two_drains
    _cycle(db, d["proj"], "own", "host-own")
    _cycle(db, d["proj"], "other", "host-other")
    params = {"project_id": d["proj"]}
    got = client.get("/api/fleet/drain-cycles", params=params, headers=d["limited_hdr"])
    assert got.status_code == 200, got.text
    assert [(c["drain"], c["host"]) for c in got.json()["cycles"]] == [("own", "host-own")]
    assert got.json()["scoped_to_prd"]
    # control: an unlimited key of the same project reads both drains, and is not marked scoped
    whole = client.get("/api/fleet/drain-cycles", params=params, headers=d["planner_hdr"])
    assert sorted(c["drain"] for c in whole.json()["cycles"]) == ["other", "own"]
    assert "scoped_to_prd" not in whole.json()


def test_drain_cycles_are_empty_for_a_key_whose_prd_is_on_no_drain(
        client, auth, db, drain, two_drains):
    """`drain` is limited to a PRD no drain holds: it reads none of the project's cycles."""
    _cycle(db, two_drains["proj"], "other", "host-other")
    got = client.get("/api/fleet/drain-cycles", params={"project_id": two_drains["proj"]},
                     headers={"X-API-Key": drain["plaintext"]})
    assert got.status_code == 200, got.text
    assert got.json()["cycles"] == []


def test_drain_routes_refuse_another_drain_by_name(client, db, two_drains):
    d = two_drains
    hdr, agent = d["limited_hdr"], d["agent"]
    for path, extra in (("/api/fleet/drain-host", {"host": "h"}),
                        ("/api/fleet/github-token", {"host": "h"}),
                        ("/api/fleet/gitlab-token", {"host": "h"}),
                        ("/api/fleet/merger-lease", {}),
                        ("/api/fleet/cluster-lease", {"items": []}),
                        ("/api/fleet/drain-cycle", {"host": "h", "stalled": False})):
        _refused(client.post(path, json={"agent_id": agent, "drain": "other", **extra},
                             headers=hdr))
    # control: the drain holding its PRD is reached by name
    own = client.post("/api/fleet/drain-cycle", headers=hdr, json={
        "agent_id": agent, "drain": "own", "host": "h", "stalled": False})
    assert own.status_code == 200, own.text
    host = client.post("/api/fleet/drain-host", headers=hdr,
                       json={"agent_id": agent, "drain": "own", "host": "h"})
    assert host.status_code == 200, host.text


def test_a_drain_notice_is_posted_for_its_own_prd_and_drain_only(client, db, two_drains):
    d = two_drains
    hdr = d["limited_hdr"]

    def post(**body):
        return client.post("/api/fleet/drain-notices", json=body, headers=hdr)

    _refused(post(prd=d["other"], outcome="stalled"))
    _refused(post(prd=d["own"], outcome="stalled", drain="other"))
    _refused(post(outcome="rate_limit", drain="other", text="waiting on GitHub"))
    _refused(post(outcome="capability", drain="other", condition="gh"))
    # Nothing was written for the other PRD or drain.
    from app.models import Alert
    from app.services import hold_reasons

    assert db.query(Alert).count() == 0
    assert hold_reasons.for_project(db, d["proj"]) == []
    # control: its own PRD's notice lands, with and without its own drain named
    for extra in ({}, {"drain": "own"}):
        ok = post(prd=d["own"], outcome="working", held=[], **extra)
        assert ok.status_code == 200, ok.text
    ok = post(outcome="rate_limit", drain="own", text="waiting on GitHub")
    assert ok.status_code == 200, ok.text


def test_a_prd_key_posts_no_line_notice(client, auth, db, two_drains):
    d = two_drains
    line = client.post(f"/api/projects/{d['proj']}/line", json={"title": "Maintenance"},
                       headers=auth)
    assert line.status_code in (200, 201), line.text
    body = {"line": line.json()["id"], "outcome": "working", "drain": "own", "held": []}
    _refused(client.post("/api/fleet/drain-notices", json=body, headers=d["limited_hdr"]))
    # control: an unlimited key posts the same notice
    ok = client.post("/api/fleet/drain-notices", json=body, headers=d["planner_hdr"])
    assert ok.status_code == 200, ok.text



def _leases(db):
    from app.models.drain import DrainLease

    db.expire_all()
    return sorted(db.scalars(select(DrainLease.item_key)).all())


def test_a_cluster_lease_takes_its_own_prds_items_only(client, db, two_drains):
    d = two_drains
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    inside = _item(client, d["planner_key"], "inside", ["y.py"], prd_id=d["own"])
    base = {"drain": "own", "agent_id": d["agent"], "host": "h"}

    def lease(**body):
        return client.post("/api/fleet/cluster-lease", json={**base, **body},
                           headers=d["limited_hdr"])

    _refused(lease(items=[outside]))
    # Refused whole: its own item beside a foreign one is not leased either.
    _refused(lease(items=[inside, outside]))
    _refused(lease(items=[outside], takeover=True))
    _refused(lease(items=[outside], release=True))
    _refused(lease(items=[outside], hold=True, reason="its branch moved"))
    # Naming another PRD as the scope it seats is refused too.
    _refused(lease(items=[inside], scopes=[d["other"]]))
    assert _leases(db) == []
    from app.services import keys as keys_svc

    db.expire_all()
    assert db.get(Item, keys_svc.resolve_item(db, outside)).status == "next"
    # control: its own PRD's item is leased, with and without its own scope named
    got = lease(items=[inside])
    assert got.status_code == 200 and got.json()["granted"] is True, got.text
    got = lease(items=[inside], scopes=[d["own"]])
    assert got.status_code == 200 and got.json()["granted"] is True, got.text
    assert _leases(db) == [inside]


def test_a_host_declaration_keeps_no_foreign_lease_and_seats_no_foreign_scope(
        client, db, two_drains):
    d = two_drains
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    base = {"drain": "own", "agent_id": d["agent"], "host": "h"}
    _refused(client.post("/api/fleet/drain-host", json={**base, "scopes": [d["other"]]},
                         headers=d["limited_hdr"]))
    _refused(client.post("/api/fleet/drain-host", headers=d["limited_hdr"], json={
        **base, "keep": [{"item": outside, "branch": "b", "head": "a" * 40}]}))
    waits = {"measured": True, "items": [{"item": outside, "seconds": 5}]}
    _refused(client.post("/api/fleet/drain-host", headers=d["limited_hdr"],
                         json={**base, "reservation_waits": waits}))
    from app.models.drain import Drain, DrainHost

    db.expire_all()
    assert _leases(db) == []
    assert db.query(DrainHost).count() == 0
    assert all(not row.reservation_waits for row in db.query(Drain).all())
    # control: its own PRD's item is reported as waiting, and a bad shape is still not a refusal
    inside = _item(client, d["planner_key"], "inside", ["y.py"], prd_id=d["own"])
    waits["items"] = [{"item": inside, "seconds": 5}]
    for sent in (waits, "not a summary"):
        got = client.post("/api/fleet/drain-host", headers=d["limited_hdr"],
                          json={**base, "reservation_waits": sent})
        assert got.status_code == 200, got.text
    db.expire_all()
    stored = db.query(Drain).filter(Drain.name == "own").one().reservation_waits
    assert inside in str(stored) and outside not in str(stored), stored
    # control: its own scope is declared
    own = client.post("/api/fleet/drain-host", json={**base, "scopes": [d["own"]]},
                      headers=d["limited_hdr"])
    assert own.status_code == 200, own.text


def _seat_row(db, proj, eid, **fields):
    from datetime import datetime, timedelta, timezone

    from app.models import Enrolment

    row = Enrolment(id=eid, project_id=proj, code_hash=eid, role="worker",
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1), **fields)
    db.add(row)
    db.commit()
    return row.id


def _stored_prd(db, ref):
    from app.services import keys as keys_svc

    return keys_svc.resolve_prd(db, ref)


def test_an_attempt_is_recorded_for_its_own_prds_seats_only(client, db, two_drains):
    from app.services import keys as keys_svc

    d = two_drains
    inside = _item(client, d["planner_key"], "inside", ["y.py"], prd_id=d["own"])
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    theirs_seat = _seat_row(db, d["proj"], "enr-other", prd_id=_stored_prd(db, d["other"]))
    theirs_item_seat = _seat_row(db, d["proj"], "enr-other-item",
                                 item_id=keys_svc.resolve_item(db, outside))
    unscoped = _seat_row(db, d["proj"], "enr-unscoped")
    mine_seat = _seat_row(db, d["proj"], "enr-own", prd_id=_stored_prd(db, d["own"]))
    mine_item_seat = _seat_row(db, d["proj"], "enr-own-item",
                               item_id=keys_svc.resolve_item(db, inside))

    def post(seat, hdr):
        return client.post("/api/fleet/attempts", headers=hdr,
                           json={"enrolment_id": seat, "binary_version": "1.0"})

    for seat in (theirs_seat, theirs_item_seat, unscoped):
        got = post(seat, d["limited_hdr"])
        assert got.status_code == 404, (seat, got.text)
    from app.models import AttemptTelemetry

    assert db.query(AttemptTelemetry).count() == 0
    # control: its own PRD's seats are recorded, and an unlimited key records the other PRD's
    for seat in (mine_seat, mine_item_seat):
        got = post(seat, d["limited_hdr"])
        assert got.status_code in (200, 202), (seat, got.text)
    got = post(theirs_seat, d["planner_hdr"])
    assert got.status_code in (200, 202), got.text


def test_the_qwen_gaps_listed_are_its_own_prds_seats(client, db, two_drains):
    from datetime import datetime, timedelta, timezone

    from app.models import AttemptTelemetry

    d = two_drains
    now = datetime.now(timezone.utc)
    for eid, prd in (("enr-own", d["own"]), ("enr-other", d["other"])):
        _seat_row(db, d["proj"], eid, prd_id=_stored_prd(db, prd))
        db.add(AttemptTelemetry(id=f"at-{eid}", project_id=d["proj"], enrolment_id=eid,
                                adapter_launched="qwen-code", reported_at=now,
                                wall_seconds=10))
    db.commit()
    params = {"since": (now - timedelta(days=1)).isoformat()}

    def listed(hdr):
        got = client.get("/api/fleet/qwen-unreported", params=params, headers=hdr)
        assert got.status_code == 200, got.text
        return sorted(r["enrolment_id"] for r in got.json()["attempts"])

    assert listed(d["limited_hdr"]) == ["enr-own"]
    # control: an unlimited key of the project lists both
    assert listed(d["planner_hdr"]) == ["enr-other", "enr-own"]


def test_an_observation_about_another_prds_item_is_refused(client, db, two_drains):
    d = two_drains
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    inside = _item(client, d["planner_key"], "inside", ["y.py"], prd_id=d["own"])

    def post(item):
        return client.post("/api/fleet/observations", headers=d["limited_hdr"], json={
            "item_id": item, "kind": "base", "branch": "b", "base": "a" * 40})

    # A supervisor key is answered as for a missing item (GRPH-3570).
    got = post(outside)
    assert got.status_code == 404, got.text
    assert got.json() == {"detail": "no such item"}
    # control: its own PRD's item is not refused by the PRD limit
    assert "limited to PRD" not in post(inside).text


def test_a_prd_key_writes_no_watcher_record(client, db, two_drains):
    """A watcher cannot run on one PRD's drain, so its records are not that drain's to write,
    whichever PRD the notice names."""
    from app.models import Alert, Enrolment

    d = two_drains
    proj = d["proj"]
    notices = [
        {"outcome": "watcher_started", "watcher": "w", "condition": d["other"]},
        {"outcome": "watcher_started", "watcher": "w", "condition": d["own"]},
        {"outcome": "watcher_idle", "watcher": "w", "condition": d["other"]},
        {"outcome": "watcher_stuck", "watcher": "w", "condition": d["other"]},
        {"outcome": "cap", "watcher": "w", "condition": "cap:10", "text": "at its cap"},
        {"outcome": "refused", "watcher": "w", "prd": d["other"], "text": "refused"},
    ]
    for body in notices:
        _refused(client.post("/api/fleet/drain-notices", json=body, headers=d["limited_hdr"]))
    _refused(client.post("/api/fleet/watchers/report", headers=d["limited_hdr"],
                         json={"watcher": "w", "event": "stuck", "every": 60}))
    unstick = {"project_id": proj, "drain": "unit-a", "reason": "idle"}
    for action, extra in (("state", {}), ("clear", {}), ("mint", {"agent_id": d["agent"]}),
                          ("alert", {"prd": d["other"]}), ("alert", {"prd": d["own"]})):
        _refused(client.post("/api/fleet/unstick", json={**unstick, "action": action, **extra},
                             headers=d["limited_hdr"]))
    db.expire_all()
    assert db.query(Alert).count() == 0
    assert db.query(Enrolment).count() == 0
    # control: an unlimited key of the same project posts the notice, the report and the alert
    ok = client.post("/api/fleet/drain-notices", json=notices[0], headers=d["planner_hdr"])
    assert ok.status_code == 200, ok.text
    ok = client.post("/api/fleet/watchers/report", headers=d["planner_hdr"],
                     json={"watcher": "w", "event": "stuck", "every": 60})
    assert ok.status_code == 200, ok.text
    ok = client.post("/api/fleet/unstick", headers=d["planner_hdr"],
                     json={**unstick, "action": "alert", "prd": d["other"]})
    assert ok.status_code == 200, ok.text


def test_a_drain_notice_names_only_its_own_prds_items(client, db, two_drains):
    from app.models import Alert
    from app.services import hold_reasons

    d = two_drains
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    inside = _item(client, d["planner_key"], "inside", ["y.py"], prd_id=d["own"])

    def post(**body):
        return client.post("/api/fleet/drain-notices", json=body, headers=d["limited_hdr"])

    own = {"prd": d["own"], "drain": "own"}
    _refused(post(**own, outcome="working", held=[{"item": outside, "detail": "foreign"}]))
    # Refused whole: its own item beside a foreign one is not stored either.
    _refused(post(**own, outcome="working",
                  held=[{"item": inside}, {"item": outside}]))
    _refused(post(**own, outcome="stalled", open_items=[{"item": outside, "reason": "r"}]))
    _refused(post(prd=d["own"], outcome="stalled", open_items=[{"item": outside}]))
    _refused(post(outcome="capability", drain="own", condition="gh",
                  open_items=[{"item": outside}]))
    db.expire_all()
    assert hold_reasons.for_project(db, d["proj"]) == []
    assert db.query(Alert).count() == 0
    # control: its own PRD's items are stored as held, as open and as waiting on a capability
    ok = post(**own, outcome="working", held=[{"item": inside, "detail": "busy"}])
    assert ok.status_code == 200, ok.text
    stored = hold_reasons.for_project(db, d["proj"])
    assert [h["item"] for h in stored[0]["items"]] == [inside], stored
    ok = post(**own, outcome="stalled", open_items=[{"item": inside, "reason": "r"}])
    assert ok.status_code == 200, ok.text
    ok = post(outcome="capability", drain="own", condition="gh", open_items=[{"item": inside}])
    assert ok.status_code == 200 and ok.json()["items"] == [inside], ok.text


def _person_seat(client, auth, db, proj, **fields):
    """A seat a person issued from the box, so no agent minted it; `fields` set on its row."""
    from app.models import Enrolment

    got = client.post("/api/fleet/seats", json={"project_id": proj, "roles": ["worker"]},
                      headers=auth)
    assert got.status_code == 201, got.text
    seat = got.json()["seats"][0]
    row = db.get(Enrolment, seat["id"])
    for name, value in fields.items():
        setattr(row, name, value)
    db.commit()
    return seat["id"], seat["code"]


def test_registration_only_redeems_seats_inside_the_keys_prd(client, auth, db, two_drains):
    from app.models import Agent, Enrolment
    from app.services import keys as keys_svc

    d = two_drains
    own = _stored_prd(db, d["own"])
    other = _stored_prd(db, d["other"])
    inside = _item(client, d["planner_key"], "inside", ["y.py"], prd_id=d["own"])
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    own_item = keys_svc.resolve_item(db, inside)
    other_item = keys_svc.resolve_item(db, outside)
    agents = set(db.scalars(select(Agent.id)))

    foreign = _person_seat(client, auth, db, d["proj"], prd_id=other)
    refused = [
        foreign,
        _person_seat(client, auth, db, d["proj"], item_id=other_item),
        _person_seat(client, auth, db, d["proj"]),
        _person_seat(client, auth, db, d["proj"], prd_id=own, item_id=other_item),
        _person_seat(client, auth, db, d["proj"], prd_id=other, item_id=own_item),
    ]
    for seat_id, code in refused:
        result = _mcp(client, d["limited"], "register_agent", {"enrolment_code": code})
        db.expire_all()
        seat = db.get(Enrolment, seat_id)
        assert seat.consumed_at is None and seat.consumed_by is None
        assert set(db.scalars(select(Agent.id))) == agents
        for item_id in (own_item, other_item):
            assert db.get(Item, item_id).status == "next"
        err = _err(result)
        assert err["rule_id"] == "keys.prd_limited"
        assert "register_agent" in err["message"] and code not in err["message"]

    # The same code still works for an unlimited key.
    _ok(_mcp(client, d["planner_key"], "register_agent", {"enrolment_code": foreign[1]}))
    for fields in ({"prd_id": own}, {"item_id": own_item}):
        seat_id, code = _person_seat(client, auth, db, d["proj"], **fields)
        result = _ok(_mcp(client, d["limited"], "register_agent", {"enrolment_code": code}))
        db.expire_all()
        seat = db.get(Enrolment, seat_id)
        assert seat.consumed_at is not None and seat.consumed_by == result["agent_id"]
    assert result["assigned"]["state"] == "claimed"
    assert db.get(Item, own_item).claimed_by == result["agent_id"]


def _launched(db, seat_id):
    from app.models import Enrolment

    db.expire_all()
    return db.get(Enrolment, seat_id).launched


def test_a_seat_launch_is_recorded_for_its_own_prds_seats_only(client, auth, db, two_drains):
    from app.services import keys as keys_svc

    d = two_drains
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    foreign = [
        _person_seat(client, auth, db, d["proj"], prd_id=_stored_prd(db, d["other"])),
        _person_seat(client, auth, db, d["proj"], item_id=keys_svc.resolve_item(db, outside)),
        _person_seat(client, auth, db, d["proj"]),  # minted for no PRD at all
    ]

    def launch(code, hdr):
        return client.post("/api/fleet/seat-launches", headers=hdr,
                           json={"enrolment_code": code, "model": "other", "host": "h"})

    for seat_id, code in foreign:
        got = launch(code, d["limited_hdr"])
        assert got.status_code == 404, got.text
        # the same answer an unknown code gets
        assert got.json() == launch("WORKER-NOSUCH", d["limited_hdr"]).json()
        assert _launched(db, seat_id) is None
    # control: its own PRD's seat is recorded, and an unlimited key records the other PRD's
    seat_id, code = _person_seat(client, auth, db, d["proj"],
                                 prd_id=_stored_prd(db, d["own"]))
    got = launch(code, d["limited_hdr"])
    assert got.status_code == 200, got.text
    assert _launched(db, seat_id) == {"model": "other", "host": "h"}
    got = launch(foreign[0][1], d["planner_hdr"])
    assert got.status_code == 200, got.text
