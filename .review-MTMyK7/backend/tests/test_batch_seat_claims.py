"""GRPH-2451 (GRPH-P125, Batched hotspots): the claim a batch worker takes its items through.

`gbfleet until` may hand several ready items that share files to ONE worker. The worker
needs a claim the server accepts for a NAMED second item while it still holds the first.
`claim_next` is not that claim: it refuses a caller that holds an item (GRPH-504), and
moving an item to review does not let go of it. A bounced build told the child to use it.

The claim that works is the one the first item arrived through: a seat bound to the item.
The drain delegates each item of the batch with `seat=true`, every mate with
`batch_of=<the seed's delegation>`, and the one worker registers once per seat. It is the
same process, and since GRPH-2495 the server reads that off the seats: no registration
declares a parent. This file pins the server half of that, through the MCP surface a child
uses. `fleet/src/gbfleet/seat.py::BATCH_INSTRUCTION` is the sentence that relies on it, and
`fleet/tests/test_batched_hotspots.py` pins the drain half.
"""
from __future__ import annotations

import pytest

from app.models import Agent, Item
from app.services import fleet as fleet_svc


def _mcp(client, key, name, args=None):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    ).json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "BatchSeats"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "batch-seats", "project_id": proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


#: The file both items declare. One collision cluster, and each seat's areas overlap the
#: other's: the shape a batch exists for.
SHARED = ["fleet/src/gbfleet/until.py"]


def _planner(client, key, name="planner"):
    return _ok(_mcp(client, key, "register_agent",
                    {"branch": f"gb/{name}", "label": name,
                     "capabilities": {"instance": name}}))["agent_id"]


def _batch(client, key, *, batched=True, planner=None):
    """What the drain does for a batch of two: a bound seat per item, minted back to back,
    before any child exists; the second names the first's delegation as `batch_of`.
    `batched=False` mints the same two seats as two unrelated delegations. Returns
    `(first item, its code, second item, its code)`."""
    planner = planner or _planner(client, key)
    out = []
    seed_delegation = None
    for title in ("first", "second"):
        item = _ok(_mcp(client, key, "create_item",
                        {"title": title, "status": "next", "touchpoints": SHARED}))["id"]
        args = {"id": item, "lane": "backend", "tier": "cheap", "agent_id": planner,
                "seat": True, "wave": "w"}
        if batched and seed_delegation:
            args["batch_of"] = seed_delegation
        seat = _ok(_mcp(client, key, "delegate", args))
        seed_delegation = seed_delegation or seat["delegation_id"]
        out += [item, seat["enrolment_code"]]
    return tuple(out)


def _register(client, key, code, **extra):
    return _ok(_mcp(client, key, "register_agent",
                    {"branch": "gb/child", "label": "child", "worktree": "/tmp/child",
                     "enrolment_code": code, **extra}))


def _to_review(client, key, db, item, agent):
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": agent}))
    # GRPH-1730 withholds a review row with no PR. The column releases that gate.
    db.expire_all()
    db.get(Item, item).github_url = "https://github.com/o/r/pull/1"
    db.commit()


@pytest.mark.parametrize("first_status", ["in_progress", "review"])
def test_one_worker_claims_the_second_item_through_its_own_seat(client, key, db, first_status):
    """The hand-off itself. The worker holds the first item (still building it, or with it
    in review) and its registration on the second item's seat is answered `claimed`.

    Sabotage: make `claim_item` answer None for a caller whose declared parent holds a live
    claim (the GRPH-504 rule widened to the call tree) — both cases fail on
    `assigned.state`."""
    first, first_code, second, second_code = _batch(client, key)
    one = _register(client, key, first_code)
    assert one["assigned"] == {"item": first, "state": "claimed", "reason": None,
                               "held_by": None}
    if first_status == "review":
        _to_review(client, key, db, first, one["agent_id"])

    two = _register(client, key, second_code)

    assert two["assigned"]["state"] == "claimed", two["assigned"]
    assert two["assigned"]["item"] == second
    assert two["agent_id"] != one["agent_id"], "a registration is always a new agent row"
    db.expire_all()
    held = db.get(Item, second)
    assert (held.status, held.claimed_by) == ("in_progress", two["agent_id"])
    assert db.get(Item, first).claimed_by == one["agent_id"], "and the first is still held"


def test_claim_next_is_not_that_claim(client, key, db):
    """Why the batch does not go through `claim_next`: with the first item in review the
    worker still holds it, and the server says so. The bounced build's instruction sent the
    child here."""
    first, first_code, second, _second_code = _batch(client, key)
    one = _register(client, key, first_code)
    _to_review(client, key, db, first, one["agent_id"])

    res = _mcp(client, key, "claim_next", {"agent_id": one["agent_id"]})

    assert res.get("isError"), res
    assert f"you already hold {first}" in str(res), res
    db.expire_all()
    assert db.get(Item, second).claimed_by is None


def _outside_reviewer(client, key, name="p2"):
    """An agent on a seat of its own, outside any batch: a different process."""
    planner = _planner(client, key, name)
    seat = _ok(_mcp(client, key, "mint_enrolment",
                    {"agent_id": planner, "role": "worker", "wave": "w"}))
    return _register(client, key, seat["enrolment_code"])["agent_id"]


def test_the_workers_registrations_are_not_handed_each_others_work(client, key, db):
    """One process, two agent rows: neither may review the other's item, and NEITHER
    declares a parent (GRPH-2495). The server minted the second seat into the first's batch,
    and `independent` reads that off the seats. `claim_review` hands neither the other's
    item, and `sign_off` refuses it.

    Sabotage: drop the `same_batch` check from `fleet.independent` — the first assertion
    fails, because the worker's first registration is handed its own second item."""
    first, first_code, second, second_code = _batch(client, key)
    one = _register(client, key, first_code)
    two = _register(client, key, second_code)
    _to_review(client, key, db, first, one["agent_id"])
    _to_review(client, key, db, second, two["agent_id"])
    db.expire_all()
    assert db.get(Agent, one["agent_id"]).parent_agent_id is None
    assert db.get(Agent, two["agent_id"]).parent_agent_id is None

    for agent in (one["agent_id"], two["agent_id"]):
        got = _ok(_mcp(client, key, "claim_review", {"agent_id": agent}))
        assert got["claimed"] is False, f"{agent} was handed its own batch's work: {got}"
    assert not fleet_svc.independent(db.get(Agent, one["agent_id"]),
                                     db.get(Agent, two["agent_id"]))
    for agent, item in ((one["agent_id"], second), (two["agent_id"], first)):
        res = _mcp(client, key, "sign_off", {"id": item, "agent_id": agent})
        assert res.get("isError"), f"{agent} signed off its own batch's {item}: {res}"
        db.expire_all()
        assert db.get(Item, item).status == "review"


def test_a_reviewer_outside_the_batch_is_handed_its_items(client, key, db):
    """The refusal above is about the batch, not an empty queue: a seat outside it is
    handed the batch's work."""
    first, first_code, second, second_code = _batch(client, key)
    one = _register(client, key, first_code)
    two = _register(client, key, second_code)
    _to_review(client, key, db, first, one["agent_id"])
    _to_review(client, key, db, second, two["agent_id"])

    reviewer = _outside_reviewer(client, key)
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer}))
    assert got["claimed"] is True and got["item"]["id"] in (first, second), got


def test_two_seats_of_one_planner_that_are_not_a_batch_stay_independent(client, key, db):
    """Two bound seats minted by ONE planner, without `batch_of`, are two workers: each is
    handed the other's item, as every wave relies on."""
    first, first_code, second, second_code = _batch(client, key, batched=False)
    one = _register(client, key, first_code)
    two = _register(client, key, second_code)
    _to_review(client, key, db, first, one["agent_id"])
    _to_review(client, key, db, second, two["agent_id"])

    db.expire_all()
    assert fleet_svc.independent(db.get(Agent, one["agent_id"]),
                                 db.get(Agent, two["agent_id"]))
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": one["agent_id"]}))
    assert got["claimed"] is True and got["item"]["id"] == second, got


def test_batch_of_must_name_a_seated_delegation_of_the_callers(client, key, db):
    """`batch_of` is refused before anything is written when it names somebody else's
    delegation, or is asked without a seat."""
    planner = _planner(client, key)
    other = _planner(client, key, "other")
    seed = _ok(_mcp(client, key, "create_item",
                    {"title": "seed", "status": "next", "touchpoints": SHARED}))["id"]
    seed_dlg = _ok(_mcp(client, key, "delegate",
                        {"id": seed, "lane": "backend", "tier": "cheap", "agent_id": planner,
                         "seat": True, "wave": "w"}))["delegation_id"]
    mate = _ok(_mcp(client, key, "create_item",
                    {"title": "mate", "status": "next", "touchpoints": SHARED}))["id"]
    base = {"id": mate, "lane": "backend", "tier": "cheap", "wave": "w"}

    res = _mcp(client, key, "delegate", {**base, "agent_id": other, "seat": True,
                                         "batch_of": seed_dlg})
    assert res.get("isError") and "not a delegation of yours" in str(res), res
    res = _mcp(client, key, "delegate", {**base, "agent_id": planner, "batch_of": seed_dlg})
    assert res.get("isError") and "needs a seat" in str(res), res
    res = _mcp(client, key, "delegate", {**base, "agent_id": planner, "seat": True,
                                         "batch_of": "dlg_nope"})
    assert res.get("isError"), res
    from app.models import Delegation
    db.expire_all()
    assert db.query(Delegation).filter(Delegation.item_id == mate).count() == 0


def test_a_reissued_seat_stays_in_its_batch(client, key, db):
    """A crashed worker's seats come back through reissue. A mate's replacement keeps its
    batch, and a seed's replacement joins the batch the old seed headed."""
    from app.models import Enrolment
    from app.services.fleet import reissue_enrolment

    first, first_code, second, second_code = _batch(client, key)
    db.expire_all()
    seed_seat = db.query(Enrolment).filter(Enrolment.item_id == first).one()
    mate_seat = db.query(Enrolment).filter(Enrolment.item_id == second).one()
    assert (seed_seat.batch_of, mate_seat.batch_of) == (None, seed_seat.id)

    new_mate, _ = reissue_enrolment(db, enrolment_id=mate_seat.id)
    new_seed, _ = reissue_enrolment(db, enrolment_id=seed_seat.id)
    assert new_mate.batch_of == seed_seat.id
    assert new_seed.batch_of == seed_seat.id
    lone, _ = reissue_enrolment(db, enrolment_id=new_mate.id)
    assert lone.batch_of == seed_seat.id
