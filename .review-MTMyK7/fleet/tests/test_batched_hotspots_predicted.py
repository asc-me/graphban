"""GRPH-2452 (GRPH-P125, Batched hotspots part 3). Only a cluster grouped on DECLARED
touchpoints is batched.

`collision_clusters` marks a cluster `predicted: true` when any member declared no touchpoints
and the server inferred its areas. A wrong guess would put unrelated work on one worker, so
such a cluster's items go one at a time: the seed gets its seat, and every other member is
left undelegated for a seat of its own on a later pass.

Every test here asks for a cap above 1 by name (or sets `until_delegate.BATCH_CAP`), because
batching is off at the shipped default and a test at the default would pass with the guard
deleted.

Sabotage, each run against this file:
- In `_delegate_next`, drop the `if mates and row["predicted"]` branch: the five tests
  that are not controls fail (the mate is given a seat on the seed's worker).
- In `_delegate_next`, build the row with `"predicted": False`: the same five fail.
- `_grouped_on_a_guess` returns False: the same five fail.
- In `scheduler.plan`, append `{"items": cluster["items"], "seat_scope": under}` (drop the
  cluster's other fields): the multi-scope test fails.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import until, until_delegate
from gbfleet.scheduler import Scope
from gbfleet.until import _delegate_next

from tests.test_batched_hotspots import _HOTSPOT, _Planner, _item
from tests.test_supervisor import KEY
from tests.test_until import _capturing_factory, _clients


def _pass(planner, delegated: set[str], tmp_path: Path, **kw):
    """One `_delegate_next` call with batching ON (cap 3). Returns the seed and the flags."""
    flags: dict = {}
    seed, _code, _want = _delegate_next(planner, "GRPH-A1", "w", delegated, None,
                                        repo=tmp_path, base="", bound_out=flags,
                                        batch_cap=3, **kw)
    return seed, flags


@pytest.fixture
def events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(until_delegate.observe, "emit",
                        lambda ev, **kw: seen.append((ev, kw)))
    return seen


# ---- the acceptance: a predicted cluster's items go one at a time ----------------------------

def test_a_predicted_cluster_is_not_batched_and_its_items_go_one_at_a_time(
    tmp_path: Path, events,
):
    """A, B and C share a declared file at one tier and reach: a batch of three, were the
    cluster grouped on declared touchpoints. The server marked it `predicted`, so each pass
    delegates ONE item to ONE seat, and three passes seat the three."""
    details = {k: _item(k) for k in ("A", "B", "C")}
    planner = _Planner([{"items": ["A", "B", "C"], "predicted": True}], details)
    delegated: set[str] = set()

    seed, flags = _pass(planner, delegated, tmp_path)
    assert seed == "A"
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags
    assert delegated == {"A"}, "B and C are still offered, each to a seat of its own"
    # Said, not silent: which items were left out, and that the grouping was a guess.
    skipped = [kw for ev, kw in events if ev == "batch_skipped"]
    assert [kw["item"] for kw in skipped] == ["A"]
    assert "predicted" in skipped[0]["detail"] and "B, C not batched" in skipped[0]["detail"]

    seed, flags = _pass(planner, delegated, tmp_path)
    assert seed == "B" and "batch" not in flags
    seed, flags = _pass(planner, delegated, tmp_path)
    assert seed == "C" and "batch" not in flags
    assert [(d["id"], d["seat"]) for d in planner.delegations] == [
        ("A", True), ("B", True), ("C", True)], "one delegation per pass, one seat per item"
    assert delegated == {"A", "B", "C"}


@pytest.mark.parametrize("cluster", [
    {"items": ["A", "B", "C"], "predicted": False},
    # No flag: judged on the items, each of which declares the file they share.
    {"items": ["A", "B", "C"]},
], ids=["declared", "no-flag"])
def test_the_same_cluster_grouped_on_declared_touchpoints_is_batched(
    tmp_path: Path, events, cluster,
):
    """The control. Same items, same cap; only the flag differs."""
    details = {k: _item(k) for k in ("A", "B", "C")}
    planner = _Planner([cluster], details)
    delegated: set[str] = set()
    seed, flags = _pass(planner, delegated, tmp_path)
    assert seed == "A"
    assert [i for i, _ in flags["batch"]] == ["A", "B", "C"]
    assert delegated == {"A", "B", "C"}
    assert not [ev for ev, _ in events if ev == "batch_skipped"]


def test_one_member_that_declares_nothing_keeps_its_declared_mates_apart(tmp_path: Path):
    """The shape the server produces: A and B declare the file they share, GUESS declares
    nothing, so its areas were inferred and the cluster the three land in is `predicted`.
    A and B would pass every per-item check `batch_mates` makes. The cluster's flag is what
    keeps them on separate seats."""
    details = {"A": _item("A"), "B": _item("B"), "GUESS": _item("GUESS", tps=())}
    planner = _Planner([{"items": ["A", "B", "GUESS"], "predicted": True}], details)
    delegated: set[str] = set()
    seed, flags = _pass(planner, delegated, tmp_path)
    assert seed == "A"
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags and delegated == {"A"}


def test_the_flag_is_read_per_cluster(tmp_path: Path):
    """A predicted cluster does not turn batching off for the declared one after it."""
    details = {"A": _item("A", tps=("guess.py",)), "B": _item("B", tps=("guess.py",)),
               "C": _item("C", tps=("sure.py",)), "D": _item("D", tps=("sure.py",))}
    planner = _Planner([{"items": ["A", "B"], "predicted": True},
                        {"items": ["C", "D"], "predicted": False}], details)
    delegated: set[str] = set()
    assert _pass(planner, delegated, tmp_path)[0] == "A"
    assert _pass(planner, delegated, tmp_path)[0] == "B"
    assert delegated == {"A", "B"}
    seed, flags = _pass(planner, delegated, tmp_path)
    assert seed == "C"
    assert flags["batch"] == [("C", "WORKER-C"), ("D", "WORKER-D")]


def test_a_predicted_cluster_is_not_batched_in_a_multi_scope_drain(tmp_path: Path):
    """A multi-scope drain's clusters pass through the scheduler (restricted to the drain's
    scopes, ordered, seated) before a seed is picked. The flag has to survive that."""
    p1 = "GRPH-P1"
    details = {"A": _item("A", prd=p1), "B": _item("B", prd=p1)}
    scopes = [Scope(p1, priority=1)]

    planner = _Planner([{"items": ["A", "B"], "predicted": True}], details)
    delegated: set[str] = set()
    seed, flags = _pass(planner, delegated, tmp_path, scopes=scopes, ours=set())
    assert seed == "A"
    assert [d["id"] for d in planner.delegations] == ["A"]
    assert "batch" not in flags and delegated == {"A"}

    # The control, through the same path: declared, so batched.
    planner = _Planner([{"items": ["A", "B"], "predicted": False}], details)
    delegated = set()
    seed, flags = _pass(planner, delegated, tmp_path, scopes=scopes, ours=set())
    assert seed == "A" and [i for i, _ in flags["batch"]] == ["A", "B"]


# ---- the loop: `until.run` over a predicted cluster, with batching on -------------------------

def _drain(git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch, *, predicted):
    """`until.run` over one cluster of two ready items that share a declared touchpoint,
    with the cluster's `predicted` flag set the way the server sets it."""
    workspace = tmp_path / "ws"
    delegations: list = []
    captured: list = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7", "GRPH-8"]],
        delegations=delegations, bound_seats=True,
        item_details={"GRPH-7": _HOTSPOT, "GRPH-8": _HOTSPOT})
    real = planner.call

    def call(tool, **kw):
        got = real(tool, **kw)
        if tool == "collision_clusters":
            got = {**got, "clusters": [{**c, "predicted": predicted}
                                       for c in got.get("clusters") or []]}
        return got

    monkeypatch.setattr(planner, "call", call)
    result = until.run(
        git_repo, _capturing_factory(scripts, "works_then_exits", captured),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1)
    return result, delegations, captured


def test_the_loop_gives_a_predicted_clusters_seed_a_child_of_its_own(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Batching ON by the constant the drain reads. The child is told about GRPH-7 alone, by
    the one-item instruction, and GRPH-8 was not delegated to it."""
    monkeypatch.setattr(until_delegate, "BATCH_CAP", 2)
    result, delegations, captured = _drain(git_repo, tmp_path, scripts, state, monkeypatch,
                                           predicted=True)
    assert result.spawned == 1, result.detail
    assert [d["id"] for d in delegations] == ["GRPH-7"]
    assert len(captured) == 1
    text = captured[0]
    assert "BOUND to GRPH-7" in text and "WORKER-BOUND1" in text
    assert "BATCH" not in text and "GRPH-8" not in text


def test_the_loop_batches_the_same_cluster_when_it_is_declared(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The control, through the same wrapped planner: `predicted: false` is batched."""
    monkeypatch.setattr(until_delegate, "BATCH_CAP", 2)
    _result, delegations, captured = _drain(git_repo, tmp_path, scripts, state, monkeypatch,
                                            predicted=False)
    assert [d["id"] for d in delegations] == ["GRPH-7", "GRPH-8"]
    assert len(captured) == 1 and "BATCH of 2 items" in captured[0]
