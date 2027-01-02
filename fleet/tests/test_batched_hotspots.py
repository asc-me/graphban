"""GRPH-2451 (GRPH-P125, Batched hotspots part 1). Ready items that share a declared
touchpoint, at the same tier and reach, go to ONE worker.

The drain reads `collision_clusters`, takes the ready members of one colliding cluster and
gives each a bound seat; all the seats ride on the one worker's `Seat`, and its instruction
has the child redeem every one of them. The server half of that claim (a second bound seat
redeemed while the first item is held) is pinned in
`backend/tests/test_batch_seat_claims.py`, against the real claim rule.

The default cap is the PRD's 3 (`BATCH_CAP`) since GRPH-2453 gave each batch item its own
branch and PR (`test_batched_hotspots_branches.py`); 1 turns batching off. The
`_delegate_next` tests ask for a cap by name or take the default; the loop tests set
`until_delegate.BATCH_CAP`, the one constant the drain reads, and run `until.run`.

Sabotage, each run against this file:
- In `batch_mates`, drop the `(tier, reach) != key` check: the different-tier and
  different-reach tests fail (the mate is given a seat on the seed's worker).
- In `_delegate_next`, drop the `batch_mates` call ("disable batching"): the two-item
  test, the cap test and the refused-mate test fail.
- In `_delegate_batch`, delegate the mate with `seat=False` (the bounced hand-off, which
  gave the worker nothing to claim it through): the same three fail.
- Set `BATCH_CAP = 1` ("disable batching"): `test_the_default_cap_batches_and_one_turns_it_off`
  fails, and the transitivity test's default-cap line with it.
- In `instruction_for`, select `BOUND_INSTRUCTION` for a batch seat: the two batch
  instruction tests fail.
- In `until._loop`, build the worker's `Seat` with `batch=()`:
  `test_the_loop_puts_the_batch_on_one_childs_seat` fails (the child is told about the
  seed alone while the mate is already marked delegated).
- Bind the cap when `_delegate_next` is defined again (`batch_cap: int = BATCH_CAP`): the
  same loop test fails, because setting the constant no longer reaches the drain.
- In `batch_mates`, drop the `scope` check: the multi-scope test fails (an item of another
  PRD is given a seat under the seed's scope).
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import until, until_delegate
from gbfleet.scheduler import Scope
from gbfleet.seat import TMPDIR_NOTE
from gbfleet.seat import BOUND_INSTRUCTION, Seat, batch_of, instruction_for
from gbfleet.until import _delegate_next
from gbfleet.until_delegate import batch_mates

from tests.test_supervisor import KEY
from tests.test_until import _capturing_factory, _clients


class _Planner:
    def __init__(self, clusters, details, *, bound_only=False, refuse=(), seatless=(),
                 no_delegation_id=False):
        self.no_delegation_id = no_delegation_id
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
        if tool == "search_items":
            # The multi-scope drain's owner map: every item, with the PRD it is on.
            return {"results": [{"id": k, "prd_id": v.get("prd_id")}
                                for k, v in self.details.items()
                                if v.get("status") == kw.get("status")]}
        if tool == "delegate":
            if kw["id"] in self.refuse:
                from gbfleet.client import ToolFailed
                raise ToolFailed("delegate", "conflict", "areas are reserved by GRPH-A9")
            self.delegations.append(dict(kw))
            reply = {} if self.no_delegation_id else {"delegation_id": f"dlg_{kw['id']}"}
            if kw.get("seat") and kw["id"] not in self.seatless:
                return {**reply, "enrolment_code": f"WORKER-{kw['id']}",
                        "bound_only": self.bound_only}
            return reply
        raise AssertionError(tool)


def _item(item_id, *, tps=("fleet/src/gbfleet/until.py",), tier="frontier", reach="repo",
          status="next", prd=None):
    return {"id": item_id, "status": status, "blocker": "", "touchpoints": list(tps),
            "prd_id": prd,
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
    # GRPH-2495. The mate's seat is minted into the seed's batch; the seed's is not.
    assert mate["batch_of"] == "dlg_A"
    assert "batch_of" not in planner.delegations[0]
    assert flags["batch"] == [("A", "WORKER-A"), ("B", "WORKER-B")]
    assert delegated == {"A", "B"}, "the loop does not mint B a worker of its own"

    # What `until._loop` builds from those flags: one seat, whose child claims both.
    seat = Seat(code=code, server_url="http://s", api_key="k", item=seed,
                batch=tuple(tuple(pair) for pair in flags["batch"]))
    assert batch_of(seat) == [("A", "WORKER-A"), ("B", "WORKER-B")]


def test_the_default_cap_batches_and_one_turns_it_off(tmp_path: Path, monkeypatch):
    """The drain's default cap is the PRD's 3 (GRPH-2453): with nothing passed, two items
    that share a file go to one worker. A cap of 1 is batching off: one delegation, no
    batch, and the second item is still offered to a seat of its own."""
    assert until_delegate.BATCH_CAP == 3
    seed, code, planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")}, cap=None)
    assert (seed, code) == ("A", "WORKER-A")
    assert [d["id"] for d in planner.delegations] == ["A", "B"]
    assert flags["batch"] == [("A", "WORKER-A"), ("B", "WORKER-B")]

    monkeypatch.setattr(until_delegate, "BATCH_CAP", 1)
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
    assert batch_mates("A", ["A", "B", "C"], details, None) == ["B"], "the default cap is 3"
    assert batch_mates("A", ["A", "B", "C"], details, None, cap=1) == [], "1 is off"


def test_a_bound_only_seat_is_never_batched(tmp_path: Path):
    _seed, _code, planner, flags, _d = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")}, bound_only=True)
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags


def test_every_mate_is_minted_into_the_seeds_batch(tmp_path: Path):
    """GRPH-2495. Each mate's `delegate` names the seed's delegation as `batch_of`, which is
    what the server reads to hold the worker's registrations to one process."""
    _seed, _code, planner, flags, _delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B"), "C": _item("C")}, cap=3)
    assert [(d["id"], d.get("batch_of")) for d in planner.delegations] == [
        ("A", None), ("B", "dlg_A"), ("C", "dlg_A")]
    assert len(flags["batch"]) == 3


def test_no_seed_delegation_id_means_no_batch(tmp_path: Path):
    """A seed reply without a delegation id leaves nothing to name: the mates are not
    batched (absence is restrictive), and are offered to their own seats later."""
    seed, _code, planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")}, no_delegation_id=True)
    assert seed == "A" and [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags and delegated == {"A"}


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


# ---- a multi-scope drain: a mate is on the scope its seat is minted under ---------------------

P1, P2 = "GRPH-P1", "GRPH-P2"


def test_a_member_of_another_scope_is_not_batched_in_a_multi_scope_drain(tmp_path: Path):
    """A multi-scope drain reads the divvy project-wide, so one cluster can hold items of two
    PRDs. A mate's seat is minted with the seed's `scope`; B is on another PRD, so it keeps
    its own seat. C, on the seed's PRD, is still batched."""
    details = {"A": _item("A", prd=P1), "B": _item("B", prd=P2), "C": _item("C", prd=P1)}
    planner = _Planner([{"items": ["A", "B", "C"]}], details)
    flags: dict = {}
    delegated: set[str] = set()
    seed, _code, _want = _delegate_next(
        planner, "GRPH-A1", "w", delegated, None, repo=tmp_path, base="", bound_out=flags,
        scopes=[Scope(P1, priority=1), Scope(P2, priority=2)], ours=set(), batch_cap=3)
    assert seed == "A"
    assert [(d["id"], d["scope"]) for d in planner.delegations] == [("A", P1), ("C", P1)]
    assert flags["batch"] == [("A", "WORKER-A"), ("C", "WORKER-C")]
    assert delegated == {"A", "C"}, "B is offered to a seat of its own scope on a later pass"


def test_scope_is_the_items_prd_or_line_and_unknown_is_not_a_mate():
    details = {"A": _item("A", prd=P1), "B": _item("B", prd=P1), "C": _item("C"),
               "L": {**_item("L"), "line_id": "GRPH-L1"}}
    ranked = ["A", "B", "C", "L"]
    assert batch_mates("A", ranked, details, None, cap=4, scope=P1) == ["B"]
    assert batch_mates("A", ranked, details, None, cap=4, scope="GRPH-L1") == ["L"]
    # A one-scope or unscoped wave names no scope: every seat carries the wave's own.
    assert batch_mates("A", ranked, details, None, cap=4) == ["B", "C", "L"]


# ---- the loop: `until.run` puts the batch on ONE child's seat ---------------------------------

#: Both items declare the one file the test repository has, at one tier and reach.
_HOTSPOT = {"touchpoints": ["README.md"],
            "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap", "basis": "none"},
                      "reach": {"value": "repo"}, "text": "Item seed"}}


def _drain(git_repo: Path, tmp_path: Path, scripts, state: Path):
    """`until.run` over one cluster of two ready items that share a declared touchpoint.
    Returns the report, the delegations the server saw and each child's instruction."""
    workspace = tmp_path / "ws"
    delegations: list = []
    captured: list = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7", "GRPH-8"]],
        delegations=delegations, bound_seats=True,
        item_details={"GRPH-7": _HOTSPOT, "GRPH-8": _HOTSPOT})
    result = until.run(
        git_repo, _capturing_factory(scripts, "works_then_exits", captured),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1)
    return result, delegations, captured


def test_the_loop_puts_the_batch_on_one_childs_seat(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Acceptance 1, through the loop. The cap is the constant; nothing here passes
    `batch_cap` or builds a `Seat`. Two delegations, ONE child, and the instruction that
    child reads names both items and both seats."""
    monkeypatch.setattr(until_delegate, "BATCH_CAP", 2)
    result, delegations, captured = _drain(git_repo, tmp_path, scripts, state)
    assert result.spawned == 1, result.detail
    assert [(d["id"], d["seat"]) for d in delegations] == [("GRPH-7", True), ("GRPH-8", True)]
    assert len(captured) == 1, "one child for the two items"
    text = captured[0]
    assert "BATCH of 2 items" in text and "in this order: GRPH-7, GRPH-8." in text
    assert text.startswith("Register with `register_agent` using enrolment_code='WORKER-BOUND1'")
    assert "GRPH-8 with enrolment_code='WORKER-BOUND2'" in text
    assert "This seat is BOUND to" not in text, "not the one-item instruction"


def test_the_loop_with_batching_off_spawns_a_child_for_the_seed_alone(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The same drain with the cap at 1: one delegation, and a child that is told about
    GRPH-7 only. GRPH-8 was not delegated, so a later pass seats it on its own."""
    monkeypatch.setattr(until_delegate, "BATCH_CAP", 1)
    result, delegations, captured = _drain(git_repo, tmp_path, scripts, state)
    assert result.spawned == 1, result.detail
    assert [d["id"] for d in delegations] == ["GRPH-7"]
    assert len(captured) == 1
    text = captured[0]
    assert "BOUND to GRPH-7" in text and "WORKER-BOUND1" in text
    assert "BATCH" not in text and "GRPH-8" not in text


# ---- the child's half: one instruction for the whole seat ------------------------------------

def _batch_seat(**kw):
    return Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A",
                batch=(("A", "WORKER-A"), ("B", "WORKER-B"), ("C", "WORKER-C")), **kw)


def test_the_instruction_hands_every_item_through_its_own_seat(tmp_path: Path):
    text = instruction_for(_batch_seat(), tmp_path, "gb/w")
    assert "BATCH of 3 items" in text and "in this order: A, B, C." in text
    # The first item through the register sentence every seat has; the others by code.
    assert text.startswith("Register with `register_agent` using enrolment_code='WORKER-A'")
    # GRPH-2453. Each of the others registers with ITS OWN branch, not the worktree's.
    assert ("B with enrolment_code='WORKER-B' and branch='gb/w--B'; "
            "C with enrolment_code='WORKER-C' and branch='gb/w--C'") in text
    assert "with the same worktree and capabilities and with THAT ITEM'S OWN branch" in text
    # The extra registrations are the same process, and say so.
    # GRPH-2495. None of them declares a parent: the server knows the seats are one batch.
    assert "parent_agent_id set to" not in text
    assert "Do NOT set parent_agent_id on any registration" in text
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
    # With a subagent cap, the two paragraphs agree: nobody declares a parent.
    assert "You still do not set parent_agent_id yourself" in text
    assert "set parent_agent_id only on" not in text


def test_the_declaration_still_rides_the_register_sentence(tmp_path: Path):
    seat = _batch_seat(declare={"vendor": "anthropic", "model": "m", "tier": "frontier"})
    text = instruction_for(seat, tmp_path, "gb/w")
    head = text.split("\n", 1)[0]
    assert "enrolment_code='WORKER-A'" in head and '"vendor": "anthropic"' in head
    assert text.count('"vendor": "anthropic"') == 1


def test_a_seat_that_is_not_a_batch_keeps_its_instruction(tmp_path: Path):
    plain = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A")
    expected = BOUND_INSTRUCTION.format(code="WORKER-A", worktree=str(tmp_path),
                                        branch="gb/w", item="A") + TMPDIR_NOTE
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
