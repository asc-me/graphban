"""GRPH-2451 (GRPH-P125, Batched hotspots part 1). Ready items that share a declared
touchpoint, at the same tier and reach, go to ONE worker.

The drain reads `collision_clusters`, takes the ready members of one colliding cluster and
gives each a bound seat; all the seats ride on the one worker's `Seat`, and its instruction
has the child redeem every one of them. The server half of that claim (a second bound seat
redeemed while the first item is held) is pinned in
`backend/tests/test_batch_seat_claims.py`, against the real claim rule.

Batching is OFF at the default cap (`BATCH_CAP == 1`) until each batch item has its own
branch and PR (GRPH-2453); every batching test here asks for a cap by name.

Sabotage, each run against this file:
- In `batch_mates`, drop the `(tier, reach) != key` check: the different-tier and
  different-reach tests fail (the mate is given a seat on the seed's worker).
- In `_delegate_next`, drop the `batch_mates` call ("disable batching"): the two-item
  test, the cap test and the refused-mate test fail.
- In `_delegate_batch`, delegate the mate with `seat=False` (the bounced hand-off, which
  gave the worker nothing to claim it through): the same three fail.
- Set `BATCH_CAP = 3`: `test_the_default_delegates_one_item_per_seat` fails, and the
  transitivity test's default-cap line with it.
- In `instruction_for`, select `BOUND_INSTRUCTION` for a batch seat: the two batch
  instruction tests fail.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.seat import BOUND_INSTRUCTION, Seat, batch_of, instruction_for
from gbfleet.until import _delegate_next
from gbfleet.until_delegate import BATCH_CAP, batch_mates


class _Planner:
    def __init__(self, clusters, details, *, bound_only=False, refuse=(), seatless=()):
        self.clusters = clusters
        self.details = details
        self.bound_only = bound_only
        self.refuse = set(refuse)
        self.seatless = set(seatless)
        self.delegations: list[dict] = []

    def call(self, tool, **kw):
        if tool == "collision_clusters":
            return {"clusters": self.clusters}
        if tool == "get_item_details":
            return dict(self.details[kw["id"]])
        if tool == "related_work":
            return {"results": []}
        if tool == "delegate":
            if kw["id"] in self.refuse:
                from gbfleet.client import ToolFailed
                raise ToolFailed("delegate", "conflict", "areas are reserved by GRPH-A9")
            self.delegations.append(dict(kw))
            if kw.get("seat") and kw["id"] not in self.seatless:
                return {"enrolment_code": f"WORKER-{kw['id']}", "bound_only": self.bound_only}
            return {}
        raise AssertionError(tool)


def _item(item_id, *, tps=("fleet/src/gbfleet/until.py",), tier="frontier", reach="repo",
          status="next"):
    return {"id": item_id, "status": status, "blocker": "", "touchpoints": list(tps),
            "brief": {"lane": {"value": "backend"}, "tier": {"value": tier},
                      "reach": {"value": reach}, "blocked_by": []}}


def _run(tmp_path: Path, details, clusters=None, cap: int | None = 3, **kw):
    """One `_delegate_next` call. `cap=None` leaves the drain's default in force."""
    planner = _Planner(clusters or [{"items": sorted(details)}], details, **kw)
    flags: dict = {}
    delegated: set[str] = set()
    extra = {} if cap is None else {"batch_cap": cap}
    seed, code, _want = _delegate_next(planner, "GRPH-A1", "w", delegated, None,
                                       repo=tmp_path, base="", bound_out=flags, **extra)
    return seed, code, planner, flags, delegated


# ---- the drain's half ------------------------------------------------------------------------

def test_two_ready_items_sharing_a_touchpoint_go_to_one_worker(tmp_path: Path):
    """A and B share `until.py`, same tier and reach, one collision cluster. Each gets a
    bound seat, both ride on ONE `Seat`, and so on one child."""
    seed, code, planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")})
    assert (seed, code) == ("A", "WORKER-A")
    assert [(d["id"], d["seat"]) for d in planner.delegations] == [("A", True), ("B", True)]
    mate = planner.delegations[1]
    assert (mate["tier"], mate["wave"], mate["agent_id"]) == ("frontier", "w", "GRPH-A1")
    assert flags["batch"] == [("A", "WORKER-A"), ("B", "WORKER-B")]
    assert delegated == {"A", "B"}, "the loop does not mint B a worker of its own"

    # What `until._loop` builds from those flags: one seat, whose child claims both.
    seat = Seat(code=code, server_url="http://s", api_key="k", item=seed,
                batch=tuple(tuple(pair) for pair in flags["batch"]))
    assert batch_of(seat) == [("A", "WORKER-A"), ("B", "WORKER-B")]


def test_the_default_delegates_one_item_per_seat(tmp_path: Path):
    """Batching is off until a batch item has its own branch and PR (GRPH-2453). At the
    drain's default cap, two items that would batch get one delegation and no batch."""
    assert BATCH_CAP == 1
    seed, code, planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")}, cap=None)
    assert (seed, code) == ("A", "WORKER-A")
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags
    assert delegated == {"A"}, "B is still offered to its own seat on a later pass"


def test_different_tiers_are_not_batched(tmp_path: Path):
    seed, _code, planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B", tier="cheap")})
    assert seed == "A"
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags
    assert delegated == {"A"}


def test_different_reach_is_not_batched(tmp_path: Path):
    seed, _code, planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B", reach="deployment")})
    assert seed == "A"
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags
    assert delegated == {"A"}


def test_the_cap_bounds_the_batch(tmp_path: Path):
    details = {k: _item(k) for k in ("A", "B", "C", "D", "E")}
    _seed, _code, _planner, flags, delegated = _run(tmp_path, details, cap=3)
    assert [i for i, _ in flags["batch"]] == ["A", "B", "C"]
    assert delegated == {"A", "B", "C"}


def test_a_member_joined_only_by_transitivity_is_not_a_mate():
    """A-B share x, B-C share y: one cluster, but C is not A's hotspot."""
    details = {"A": _item("A", tps=("x.py",)), "B": _item("B", tps=("x.py", "y.py")),
               "C": _item("C", tps=("y.py",))}
    assert batch_mates("A", ["A", "B", "C"], details, None, cap=3) == ["B"]
    assert batch_mates("A", ["A", "B", "C"], details, None) == [], "off at the default cap"


def test_a_bound_only_seat_is_never_batched(tmp_path: Path):
    _seed, _code, planner, flags, _d = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")}, bound_only=True)
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags


def test_a_refused_mate_is_left_for_its_own_seat(tmp_path: Path):
    """The server refuses a bound seat whose areas somebody else holds. That mate is not in
    the batch and not marked delegated; the one after it still is."""
    _seed, _code, _planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B"), "C": _item("C")}, refuse={"B"})
    assert flags["batch"] == [("A", "WORKER-A"), ("C", "WORKER-C")]
    assert "B" not in delegated


def test_a_mate_the_server_gave_no_seat_is_not_in_the_batch(tmp_path: Path):
    """No seat is no claim: the worker has nothing to redeem for it, so listing it would
    mark an item delegated that nobody can take."""
    _seed, _code, _planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")}, seatless={"B"})
    assert "batch" not in flags
    assert delegated == {"A"}


# ---- the child's half: one instruction for the whole seat ------------------------------------

def _batch_seat(**kw):
    return Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A",
                batch=(("A", "WORKER-A"), ("B", "WORKER-B"), ("C", "WORKER-C")), **kw)


def test_the_instruction_hands_every_item_through_its_own_seat(tmp_path: Path):
    text = instruction_for(_batch_seat(), tmp_path, "gb/w")
    assert "BATCH of 3 items" in text and "in this order: A, B, C." in text
    # The first item through the register sentence every seat has; the others by code.
    assert text.startswith("Register with `register_agent` using enrolment_code='WORKER-A'")
    assert "B with enrolment_code='WORKER-B'; C with enrolment_code='WORKER-C'" in text
    # The extra registrations are the same process, and say so.
    assert "parent_agent_id set to your FIRST agent id" in text
    assert "On this first registration do NOT set parent_agent_id" in text
    # Redeemed up front (a seat lasts 30 minutes), and every lease kept alive.
    assert "Before you build anything, register once more for each other item" in text
    assert "heartbeat every item you hold" in text


def test_the_batch_instruction_does_not_contradict_itself(tmp_path: Path):
    """The bounce: a bound paragraph saying "do NOT call claim_next" with a batch paragraph
    after it saying "call claim_next". One text, one rule, and no route the server refuses."""
    text = instruction_for(_batch_seat(), tmp_path, "gb/w", subagents=1)
    assert text.count("claim_next") == 1
    assert "Do NOT call claim_cluster or claim_next" in text
    assert "release_item" not in text
    assert "This seat is BOUND to" not in text, "the single-item paragraph is not also there"
    assert text.count("call claim_review") == 1
    assert "When the last one is in review, call claim_review with your FIRST agent id" in text
    # With a subagent cap, the two paragraphs agree on who declares a parent.
    assert "You still do not set parent_agent_id yourself" not in text
    assert "set parent_agent_id only on the extra registrations of your batch" in text


def test_the_declaration_still_rides_the_register_sentence(tmp_path: Path):
    seat = _batch_seat(declare={"vendor": "anthropic", "model": "m", "tier": "frontier"})
    text = instruction_for(seat, tmp_path, "gb/w")
    head = text.split("\n", 1)[0]
    assert "enrolment_code='WORKER-A'" in head and '"vendor": "anthropic"' in head
    assert text.count('"vendor": "anthropic"') == 1


def test_a_seat_that_is_not_a_batch_keeps_its_instruction(tmp_path: Path):
    plain = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A")
    expected = BOUND_INSTRUCTION.format(code="WORKER-A", worktree=str(tmp_path),
                                        branch="gb/w", item="A")
    assert instruction_for(plain, tmp_path, "gb/w") == expected
    lone = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A",
                batch=(("A", "WORKER-A"),))
    assert instruction_for(lone, tmp_path, "gb/w") == expected
    # A list the seat's own item and code do not head is not this seat's batch.
    stray = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A",
                 batch=(("B", "WORKER-B"), ("A", "WORKER-A")))
    assert batch_of(stray) == [] and instruction_for(stray, tmp_path, "gb/w") == expected
    # Bound-only exits when its item leaves in_progress; the server refuses it more work.
    only = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A",
                bound_only=True, batch=(("A", "WORKER-A"), ("B", "WORKER-B")))
    assert batch_of(only) == [] and "BATCH" not in instruction_for(only, tmp_path, "gb/w")
    for subagents in (None, 0, 2):
        with_cap = instruction_for(plain, tmp_path, "gb/w", subagents=subagents)
        assert "extra registrations" not in with_cap
