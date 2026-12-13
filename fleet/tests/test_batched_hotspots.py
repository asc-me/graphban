"""GRPH-2451 (GRPH-P125, Batched hotspots part 1). Ready items that share a declared
touchpoint, at the same tier and reach, go to ONE worker's seat.

The drain reads `collision_clusters`, takes the ready members of one colliding cluster and
delegates them all to the seed's seat; the child learns the list from its instruction.

Sabotage, each pinned below:
- In `batch_mates`, drop the `(tier, reach) != key` check: the different-tier and
  different-reach tests fail (the mate is delegated to the seed's seat).
- In `_delegate_next`, drop the `batch_mates` / `_delegate_batch` call: the first test
  fails (one delegation, no `batch` flag).
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.seat import Seat, batch_clause, instruction_for
from gbfleet.until import _delegate_next
from gbfleet.until_delegate import BATCH_CAP, batch_mates


class _Planner:
    def __init__(self, clusters, details, *, bound_only=False, refuse=()):
        self.clusters = clusters
        self.details = details
        self.bound_only = bound_only
        self.refuse = set(refuse)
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
                raise ToolFailed("delegate", "conflict", "held by another planner")
            self.delegations.append(dict(kw))
            if kw.get("seat"):
                return {"enrolment_code": "WORKER-X", "bound_only": self.bound_only}
            return {}
        raise AssertionError(tool)


def _item(item_id, *, tps=("fleet/src/gbfleet/until.py",), tier="frontier", reach="repo",
          status="next"):
    return {"id": item_id, "status": status, "blocker": "", "touchpoints": list(tps),
            "brief": {"lane": {"value": "backend"}, "tier": {"value": tier},
                      "reach": {"value": reach}, "blocked_by": []}}


def _run(tmp_path: Path, details, clusters=None, **kw):
    planner = _Planner(clusters or [{"items": sorted(details)}], details, **kw)
    flags: dict = {}
    delegated: set[str] = set()
    seed, code, want = _delegate_next(planner, "GRPH-A1", "w", delegated, None,
                                      repo=tmp_path, base="", bound_out=flags)
    return seed, code, planner, flags, delegated


def test_two_ready_items_sharing_a_touchpoint_go_to_one_seat(tmp_path: Path):
    """A and B share `until.py`, same tier and reach, one collision cluster: one seat is
    minted (for A) and B is delegated to it without a seat of its own."""
    seed, code, planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")})
    assert (seed, code) == ("A", "WORKER-X")
    assert [(d["id"], d["seat"]) for d in planner.delegations] == [("A", True), ("B", False)]
    assert planner.delegations[1]["tier"] == "frontier"
    assert planner.delegations[1]["wave"] == "w"
    assert flags["batch"] == ["A", "B"]
    assert delegated == {"A", "B"}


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
    _seed, _code, planner, flags, delegated = _run(tmp_path, details)
    assert len(flags["batch"]) == BATCH_CAP == 3
    assert flags["batch"] == ["A", "B", "C"]
    assert delegated == {"A", "B", "C"}


def test_a_member_joined_only_by_transitivity_is_not_a_mate():
    """A-B share x, B-C share y: one cluster, but C is not A's hotspot."""
    details = {"A": _item("A", tps=("x.py",)), "B": _item("B", tps=("x.py", "y.py")),
               "C": _item("C", tps=("y.py",))}
    assert batch_mates("A", ["A", "B", "C"], details, None) == ["B"]


def test_a_bound_only_seat_is_never_batched(tmp_path: Path):
    _seed, _code, planner, flags, _d = _run(
        tmp_path, {"A": _item("A"), "B": _item("B")}, bound_only=True)
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags


def test_a_refused_mate_is_left_for_its_own_seat(tmp_path: Path):
    _seed, _code, planner, flags, delegated = _run(
        tmp_path, {"A": _item("A"), "B": _item("B"), "C": _item("C")}, refuse={"B"})
    assert flags["batch"] == ["A", "C"]
    assert "B" not in delegated


def test_the_instruction_lists_the_batch_in_order(tmp_path: Path):
    seat = Seat(code="WORKER-X", server_url="http://s", api_key="k", item="A",
                batch=("A", "B", "C"))
    text = instruction_for(seat, tmp_path, "gb/w")
    assert "BATCH of 3 items" in text and "A, B, C" in text
    lone = Seat(code="WORKER-X", server_url="http://s", api_key="k", item="A", batch=("A",))
    plain = Seat(code="WORKER-X", server_url="http://s", api_key="k", item="A")
    assert batch_clause(lone) == ""
    assert instruction_for(lone, tmp_path, "gb/w") == instruction_for(plain, tmp_path, "gb/w")
