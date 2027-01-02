"""A planner's reach acknowledgement lives on the item (GRPH-2727).

The drain-wide `acknowledge_reach` flag waives every item, and a per-delegation flag
dies with that one delegation, so `until --on prd-approved` re-refused the same prose
every cycle. The acknowledgement is recorded on the item, attributed, and honoured by
every later delegation. Editing the description clears it, because the judgement was
about the text as it stood. `reach=deploy` stays a person's declaration and no
acknowledgement gets past it.

Sabotage: in `_refuse_by_reach`, ignore `item.reach_ack` (return None / raise whenever
signals fire, as if the item carried no acknowledgement).
`test_a_recorded_acknowledgement_lets_a_later_delegation_through` goes red: the
delegation is refused and `reach_ack_by` is absent. Dropping `drain_outcome` from the
`get_prd` reply turns `test_get_prd_reports_the_live_drain_notice` red — a notice the
server posted and the watcher cannot see is the absence that reads as "start another
drain".
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import Alert, Delegation


SIGNAL = "Run `railway variables set X=1`."
SIGNAL_AGAIN = (
    "Set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET on Vercel production and redeploy."
)
ORDINARY = (
    "get_item_details dropped shared fields. Build it on items_svc.item_dict and add a "
    "ratchet test that fails when a field is added to one and not the other."
)
REASON = "The prose quotes an incident. The work is a repository change."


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
    return client.post("/api/projects", json={"name": "Reach ack"}, headers=auth).json()["id"]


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


@pytest.fixture()
def planner(client, auth, key, proj):
    code = client.post("/api/fleet/seats",
                       json={"project_id": proj, "roles": ["planner"], "wave": "w"},
                       headers=auth).json()["seats"][0]["code"]
    return _ok(_mcp(client, key, "register_agent",
                    {"label": "planner", "enrolment_code": code}))["agent_id"]


def _worker(client, auth, key, proj) -> str:
    code = client.post("/api/fleet/seats",
                       json={"project_id": proj, "roles": ["worker"], "wave": "w"},
                       headers=auth).json()["seats"][0]["code"]
    return _ok(_mcp(client, key, "register_agent",
                    {"label": "worker", "enrolment_code": code}))["agent_id"]


def _item(client, key, title, description, **extra) -> str:
    return _ok(_mcp(client, key, "create_item", {
        "title": title, "status": "next", "description": description,
        "touchpoints": ["backend/app/services/x.py"], **extra}))["id"]


def _ack(client, key, planner, item, reason=REASON):
    return _ok(_mcp(client, key, "update_item",
                    {"id": item, "ack_reach": reason, "agent_id": planner}))


def _delegate(client, key, planner, item, **extra):
    return _mcp(client, key, "delegate", {
        "id": item, "lane": "backend", "tier": "cheap", "agent_id": planner,
        "seat": True, **extra})


def _prd(client, auth, proj) -> str:
    r = client.post("/api/prds", json={"title": "Queued", "body": "# Q\n", "project_id": proj},
                    headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _notice(client, key, prd, outcome, items=(("GRPH-1", "bound_seat_refused (reach)"),)):
    r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                    json={"prd": prd, "outcome": outcome,
                          "open_items": [{"item": i, "reason": why} for i, why in items]})
    assert r.status_code == 200, r.text
    return r.json()


def _live(db, kind="drain_reach_refused"):
    db.expire_all()
    return db.query(Alert).filter(Alert.kind == kind, Alert.cleared_at.is_(None)).all()


def test_a_recorded_acknowledgement_lets_a_later_delegation_through(
        client, auth, key, db, proj, planner):
    """The drain types neither acknowledge_reach nor a drain-wide flag. The delegation
    records whose item acknowledgement it used.

    Sabotage: ignore item.reach_ack inside _refuse_by_reach. This delegation is refused
    and the reply has no reach_ack_by.
    """
    item = _item(client, key, "quote a platform command", SIGNAL)
    _ack(client, key, planner, item)

    shown = _ok(_mcp(client, key, "get_item_details", {"id": item}))
    assert shown["reach_ack"]["by"] == planner
    assert shown["reach_ack"]["reason"] == REASON
    assert shown["reach_ack"]["at"]

    reply = _ok(_delegate(client, key, planner, item))
    assert reply["reach_ack_by"] == planner
    assert "acknowledge_reach" not in reply

    db.expire_all()
    row = db.scalars(select(Delegation)).one()
    assert row.reach_ack_by == planner
    assert row.reach_acknowledged is not True


def test_an_acknowledgement_on_prose_that_does_not_trip_is_not_what_let_it_through(
        client, auth, key, db, proj, planner):
    """A leftover ack on ordinary text must not be recorded as the reason the
    delegation passed. The ack did not let anything through."""
    item = _item(client, key, "ordinary", ORDINARY)
    _ack(client, key, planner, item)

    reply = _ok(_delegate(client, key, planner, item))
    assert "reach_ack_by" not in reply
    db.expire_all()
    row = db.scalars(select(Delegation)).one()
    assert not row.reach_ack_by


def test_editing_the_description_clears_the_acknowledgement(
        client, auth, key, db, proj, planner):
    """Changed text is judged again. The next delegation, with no acknowledge_reach,
    is refused."""
    item = _item(client, key, "quote a platform command", SIGNAL)
    _ack(client, key, planner, item)
    _ok(_mcp(client, key, "update_item", {
        "id": item, "description": SIGNAL_AGAIN, "agent_id": planner}))

    shown = _ok(_mcp(client, key, "get_item_details", {"id": item}))
    assert "reach_ack" not in shown

    e = _err(_delegate(client, key, planner, item))
    assert "acknowledge_reach=true" in e["message"]
    assert "TWITCH_CLIENT_ID" in e["message"]
    db.expire_all()
    assert db.scalars(select(Delegation)).all() == []


def test_deploy_is_still_refused_with_an_acknowledgement(
        client, auth, key, db, proj, planner):
    """A person's reach=deploy is not overridden by an item ack or by acknowledge_reach."""
    item = _item(client, key, "rotate the prod key", SIGNAL)
    _ack(client, key, planner, item)
    r = client.patch(f"/api/items/{item}", json={"reach": "deploy"}, headers=auth)
    assert r.status_code == 200, r.text

    for extra in ({}, {"acknowledge_reach": True}):
        e = _err(_delegate(client, key, planner, item, **extra))
        assert "reach=deploy" in e["message"]
    db.expire_all()
    assert db.scalars(select(Delegation)).all() == []


def test_a_worker_cannot_acknowledge_its_own_item(client, auth, key, db, proj, planner):
    item = _item(client, key, "quote a platform command", SIGNAL)
    worker = _worker(client, auth, key, proj)

    e = _err(_mcp(client, key, "update_item",
                  {"id": item, "ack_reach": REASON, "agent_id": worker}))
    assert e["code"] == "unauthorized"
    assert e["rule_id"] == "reach.item_ack_planner_only"

    shown = _ok(_mcp(client, key, "get_item_details", {"id": item}))
    assert "reach_ack" not in shown


def test_an_acknowledgement_without_a_reason_is_validation(
        client, auth, key, proj, planner):
    item = _item(client, key, "quote a platform command", SIGNAL)
    e = _err(_mcp(client, key, "update_item",
                  {"id": item, "ack_reach": "   ", "agent_id": planner}))
    assert e["code"] == "validation"
    assert "reason" in e["message"]
    shown = _ok(_mcp(client, key, "get_item_details", {"id": item}))
    assert "reach_ack" not in shown


def test_get_prd_reports_the_live_drain_notice(client, auth, key, db, proj, planner):
    """The watcher reads get_prd.drain_outcome. Posting the notice and omitting the
    field would leave the key absent, which an older server uses to mean "did not say"
    and a current one must not: null is "looked, nothing stands".

    Sabotage: drop drain_outcome from the get_prd return. The key assertion fails.
    """
    prd = _prd(client, auth, proj)
    quiet = _ok(_mcp(client, key, "get_prd", {"prd_id": prd}))
    assert "drain_outcome" in quiet and quiet["drain_outcome"] is None

    item = _item(client, key, "quote a platform command", SIGNAL, prd_id=prd)
    posted = _notice(client, key, prd, "reach_refused", [(item, "bound_seat_refused (reach)")])
    assert posted["changed"] is True
    [row] = _live(db)
    assert row.kind == "drain_reach_refused"
    assert item in row.body
    assert "ack_reach" in row.body and "deploy" in row.body

    seen = _ok(_mcp(client, key, "get_prd", {"prd_id": prd}))
    assert seen["drain_outcome"] == "reach_refused"

    _notice(client, key, prd, "working", [])
    cleared = _ok(_mcp(client, key, "get_prd", {"prd_id": prd}))
    assert cleared["drain_outcome"] is None
    assert _live(db) == []


def test_an_acknowledgement_clears_the_prds_reach_notice(
        client, auth, key, db, proj, planner):
    prd = _prd(client, auth, proj)
    item = _item(client, key, "quote a platform command", SIGNAL, prd_id=prd)
    _notice(client, key, prd, "reach_refused", [(item, "bound_seat_refused (reach)")])

    _ack(client, key, planner, item)
    assert _ok(_mcp(client, key, "get_prd", {"prd_id": prd}))["drain_outcome"] is None


def test_editing_the_description_clears_the_prds_reach_notice(
        client, auth, key, db, proj, planner):
    """No acknowledgement yet: the planner edits the text the drain refused. The
    notice was about that text, and the watcher will not start a drain while it
    stands, so the edit clears it. The next run re-posts if the new text still trips."""
    prd = _prd(client, auth, proj)
    item = _item(client, key, "quote a platform command", SIGNAL, prd_id=prd)
    _notice(client, key, prd, "reach_refused", [(item, "bound_seat_refused (reach)")])

    _ok(_mcp(client, key, "update_item",
             {"id": item, "description": ORDINARY, "agent_id": planner}))
    assert _ok(_mcp(client, key, "get_prd", {"prd_id": prd}))["drain_outcome"] is None


@pytest.mark.parametrize("change", ["acknowledge", "edit"])
def test_a_running_drains_stale_refusal_does_not_bring_the_notice_back(
        client, auth, key, db, proj, planner, change):
    """A shared drain outlives the write that cleared the notice and still carries the old
    refusal. Taking its post at its word would leave the PRD skipped for good.

    Sabotage: make `_reach_notice_is_stale` return False. drain_outcome is reach_refused.
    """
    prd = _prd(client, auth, proj)
    item = _item(client, key, "quote a platform command", SIGNAL, prd_id=prd)
    stale = [(item, "bound_seat_refused (reach)")]
    _notice(client, key, prd, "reach_refused", stale)
    if change == "acknowledge":
        _ack(client, key, planner, item)
    else:
        _ok(_mcp(client, key, "update_item",
                 {"id": item, "description": ORDINARY, "agent_id": planner}))

    _notice(client, key, prd, "reach_refused", stale)
    assert _ok(_mcp(client, key, "get_prd", {"prd_id": prd}))["drain_outcome"] is None
    assert _live(db) == []


def _outcome(client, key, prd):
    return _ok(_mcp(client, key, "get_prd", {"prd_id": prd}))["drain_outcome"]


def _refused_prd(client, auth, key, proj) -> tuple[str, str]:
    """A PRD whose one item is reach-refused, with the notice its drain posted on exit."""
    prd = _prd(client, auth, proj)
    item = _item(client, key, "quote a platform command", SIGNAL, prd_id=prd)
    _notice(client, key, prd, "reach_refused", [(item, "bound_seat_refused (reach)")])
    return prd, item


def _set_done(db, ref):
    """Straight to `done` on the row: how the item got there is not what is under test."""
    from app.models import Item
    from app.services import keys

    row = db.get(Item, keys.resolve_item(db, ref) or ref)
    row.status = "done"
    db.commit()


def _file_into(client, key, db, planner, prd, refused):
    _item(client, key, "ordinary work", ORDINARY, prd_id=prd)


def _move_into(client, key, db, planner, prd, refused):
    loose = _item(client, key, "ordinary work", ORDINARY)
    _ok(_mcp(client, key, "update_item", {"id": loose, "prd_id": prd, "agent_id": planner}))


def _reopen(client, key, db, planner, prd, refused):
    # The PRD's other item was done when the drain exited, so the notice was true then.
    done = _item(client, key, "ordinary work", ORDINARY, prd_id=prd)
    _set_done(db, done)
    assert _outcome(client, key, prd) == "reach_refused"
    _ok(_mcp(client, key, "update_item", {"id": done, "status": "next", "agent_id": planner}))


@pytest.mark.parametrize("gain", [_file_into, _move_into, _reopen],
                         ids=["filed", "moved_in", "reopened"])
def test_buildable_work_joining_the_prd_ends_the_reach_refused_outcome(
        client, auth, key, db, proj, planner, gain):
    """The notice is posted once, by a drain that then exits, and the watcher starts no
    drain for a PRD that reads `reach_refused`. Work that joins the PRD afterwards would
    never be built, and "only reach-refused items remain" would be false. The outcome is
    read against the items as they stand, so no write path has to clear the notice.

    Sabotage: make `_only_reach_refused_work_remains` return True. All three stay
    `reach_refused`.
    """
    prd, refused = _refused_prd(client, auth, key, proj)
    assert _outcome(client, key, prd) == "reach_refused"

    gain(client, key, db, planner, prd, refused)
    assert _outcome(client, key, prd) is None


@pytest.mark.parametrize("sibling", [
    {"description": SIGNAL_AGAIN},
    {"description": ORDINARY, "tags": ["walk"]},
    {"description": ORDINARY, "tags": ["planner-only"]},
    {"description": ORDINARY, "tags": ["wait:decision"]},
], ids=["refused_too", "walk", "planner_only", "parked_on_a_person"])
def test_work_no_drain_would_build_leaves_the_reach_refused_outcome(
        client, auth, key, db, proj, planner, sibling):
    """The other side of the rule above. A second refused item, a walk, a planner-only
    item and an item parked on a person's wait are not work a drain would take, so the
    PRD still waits on the acknowledgement and the watcher keeps skipping it.

    Sabotage: drop the tag filter in `_only_reach_refused_work_remains`. The walk,
    planner-only and parked cases read None.
    """
    prd, refused = _refused_prd(client, auth, key, proj)
    _item(client, key, "a sibling", **sibling, prd_id=prd)
    assert _outcome(client, key, prd) == "reach_refused"


def test_a_reach_notice_with_no_open_build_item_is_not_the_outcome(
        client, auth, key, db, proj, planner):
    """Empty is not this state. A PRD whose refused item is gone is not waiting on an
    acknowledgement, whatever alert row still stands."""
    prd, refused = _refused_prd(client, auth, key, proj)
    _set_done(db, refused)
    assert _live(db) != []
    assert _outcome(client, key, prd) is None
