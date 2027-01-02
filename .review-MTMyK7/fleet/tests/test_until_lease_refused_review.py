"""GRPH-2994 — a cluster whose lease this host was not granted does not starve review.

`_delegate_next` records a refused cluster lease as `flags["lease_refused"]` and seats
nothing. The item stays ready, so `_wanted_workers` keeps counting its cluster and `need`
stays above zero. The review branch only spawns at `need <= 0`, and the rule that hands a
stuck build's seat to a review did not test `lease_refused`: a drain exited
`review-unsigned` every pass with `spawned 0` over green review rows.

GRPH-3207 replaced that list of reasons with one rule: a pass that read its ready work and
could start none of it hands the seat over, whether or not the loop has a name for why.

Sabotage: drop the `need = 0` hand-over in `_loop`. No review seat is minted and the first
test fails.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import until as until_mod
from gbfleet import until_delegate
from gbfleet.supervisor import Limits
from gbfleet.until import run
from tests.test_until import KEY, _capture_emit, _clients, _factory, _repo_with_remote

_REVIEW = {"id": "GRPH-2868", "status": "review", "claimed_by": "GRPH-A1",
           "review_claimed_by": "", "evidence": [{"kind": "test", "engine": "suite_green"}]}
_READY = {"GRPH-2852": {
    "id": "GRPH-2852", "status": "next", "touchpoints": ["README.md"],
    "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap"},
              "blocked_by": [], "text": "a ready build"},
}}


class _Leases:
    """A host's cluster leases: granted or refused for every cluster, nothing unread."""

    def __init__(self, granted: bool):
        self.granted = granted
        self.unread = ""
        self.asked: list[str] = []

    def acquire(self, seed: str, items: list[str]) -> bool:
        self.asked.append(seed)
        return self.granted


def _with_leases(monkeypatch, leases: _Leases, *, unnamed: bool = False,
                 unread: bool = False) -> None:
    real = until_mod._delegate_next

    def delegate(*args, **kwargs):
        kwargs["leases"] = leases
        got = real(*args, **kwargs)
        if unnamed:
            # A skip the loop has no name for.
            (kwargs.get("bound_out") or {}).pop("lease_refused", None)
        if unread:
            # What `_delegate_next` hands back when its own read of the clusters failed.
            kwargs["bound_out"].clear()
        return got

    monkeypatch.setattr(until_mod, "_delegate_next", delegate)


def _run(tmp_path: Path, scripts, state: Path, monkeypatch, *, granted: bool,
         unnamed: bool = False, unread: bool = False):
    repo = _repo_with_remote(tmp_path)
    (repo / "README.md").exists() or (repo / "README.md").write_text("x\n")
    workspace = tmp_path / "ws"
    monkeypatch.setattr(until_delegate, "_outside", {})
    monkeypatch.setattr(until_delegate, "_no_file", {})
    events = _capture_emit(monkeypatch)
    leases = _Leases(granted)
    _with_leases(monkeypatch, leases, unnamed=unnamed, unread=unread)
    delegations: list[dict] = []
    mints: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-2852"]],
        item_details={k: dict(v) for k, v in _READY.items()},
        review=[dict(_REVIEW)],
        delegations=delegations, minted_args=mints,
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1),
        base_branch="main",
    )
    return result, events, leases, delegations, mints


def test_a_refused_cluster_lease_gives_its_seat_to_an_unheld_review_row(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The only ready build's cluster lease is refused to this host, and GRPH-2868 waits
    in review, green and unheld. The same run mints a review-only seat and spawns a
    reviewer; the refused item is never delegated."""
    result, _events, leases, delegations, mints = _run(
        tmp_path, scripts, state, monkeypatch, granted=False)
    payload = result.as_json()
    assert leases.asked, "the cluster lease was never asked for"
    assert delegations == [], delegations
    review_mints = [m for m in mints if m.get("review_only") is True]
    assert review_mints, (mints, payload)
    assert all(m.get("review_only") is True for m in mints), mints
    assert result.spawned >= 1, payload


def test_a_granted_cluster_lease_is_delegated_before_a_reviewer_starts(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The lease is granted: the build is delegated and its worker seat minted first;
    the review row does not take the build's seat."""
    result, _events, leases, delegations, mints = _run(
        tmp_path, scripts, state, monkeypatch, granted=True)
    payload = result.as_json()
    assert "GRPH-2852" in leases.asked, leases.asked
    assert [d.get("id") for d in delegations][:1] == ["GRPH-2852"], delegations
    assert mints, payload
    assert mints[0].get("review_only") is not True, mints


def test_a_skip_the_loop_has_no_name_for_still_starts_the_review(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-3207. A pass skips its only build for a reason no flag names. The review of the
    green, unheld GRPH-2868 starts anyway, and the pass says why it went first."""
    result, events, _leases, delegations, mints = _run(
        tmp_path, scripts, state, monkeypatch, granted=False, unnamed=True)
    assert delegations == [], delegations
    assert mints and all(m.get("review_only") is True for m in mints), mints
    assert result.spawned >= 1, result.as_json()
    said = [kw["detail"] for name, kw in events if name == "review_before_build"]
    assert said and "GRPH-2868" in said[0] and "1 build seat(s) wanted" in said[0], events


def test_a_pass_that_could_not_read_its_ready_work_names_the_review_it_passed_over(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The delegation pass could not read the clusters, so it does not know that nothing can
    start: `need` stays 1 and no reviewer starts. The pass emits `review_passed_over`
    naming the row and why, once per change, not once per poll."""
    result, events, _leases, delegations, mints = _run(
        tmp_path, scripts, state, monkeypatch, granted=False, unread=True)
    assert delegations == [] and mints == [], (delegations, mints)
    assert result.spawned == 0, result.as_json()
    over = [kw for name, kw in events if name == "review_passed_over"]
    assert over, events
    assert {kw["item"] for kw in over} == {"GRPH-2868"}, over
    assert "no reviewer started" in over[0]["detail"]
    assert "1 build seat(s) still wanted" in over[0]["detail"]
    keys = [(kw["item"], kw["detail"]) for kw in over]
    assert len(keys) == len(set(keys)), over


def test_review_passed_over_is_said_once_per_change(monkeypatch):
    """The same rows for the same reason are said once; a new reason is said again."""
    events = _capture_emit(monkeypatch)
    rows = [dict(_REVIEW)]
    said = until_mod._say_review_passed_over(rows, need=1, review_busy=False, gate=None,
                                             said=None)
    again = until_mod._say_review_passed_over(rows, need=1, review_busy=False, gate=None,
                                              said=said)
    assert again == said
    until_mod._say_review_passed_over(rows, need=0, review_busy=False, gate="no memory room",
                                      said=again)
    details = [kw["detail"] for name, kw in events if name == "review_passed_over"]
    assert len(details) == 2, details
    assert details[1].endswith("no memory room"), details
