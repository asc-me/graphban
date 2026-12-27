"""GRPH-2260 — a refused build row does not keep a line drain from reviewing.

The box line drain had one ready item the server refused on reach (GRPH-2220) and one
green, unheld review row (GRPH-2258). The refused item still counted toward `need`, the
review branch only spawns at `need <= 0`, and every cycle exited `review-unsigned` with
nothing spawned.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import until as until_mod
from gbfleet import until_delegate
from gbfleet.supervisor import Limits
from gbfleet.until import run
from tests.test_until import KEY, _capture_emit, _clients, _factory, _repo_with_remote

_REACH = (
    "GRPH-7 is declared `reach=repo`, and reads like work on a deployed system:\n"
    "  · rotate the credential   [platform-command: a hosted secret]\n"
    "If this work really is confined to the worktree, pass `acknowledge_reach=true`"
)
_REVIEW = {"id": "GRPH-9", "status": "review", "claimed_by": "GRPH-A1",
           "review_claimed_by": "", "evidence": [{"kind": "test", "engine": "suite_green"}]}


def test_a_reach_refused_build_row_gives_its_seat_to_an_unheld_review_row(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-2260. The only buildable row is refused for reach and GRPH-9 waits in review
    with nobody on it. The same poll mints a review-only seat and spawns a reviewer; it
    does not exit `review-unsigned` with nothing spawned.

    Sabotage: drop the `need = 0` hand-over in `_loop`, so the refused row counts toward
    `need` again. No review seat is minted, nothing spawns,
    and the run exits `review-unsigned`.
    """
    workspace = tmp_path / "ws"
    events = _capture_emit(monkeypatch)
    mints: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]],
        bound_seats=True, bound_refused=_REACH,
        review=[dict(_REVIEW)], minted_args=mints,
    )
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1),
    )
    payload = result.as_json()
    assert any(name == "bound_seat_refused" for name, _ in events), events
    review_mints = [m for m in mints if m.get("review_only") is True]
    # The fake child exits without claiming, so a later poll may mint another reviewer;
    # what matters is that the first poll spawned one instead of exiting.
    assert review_mints, (mints, payload)
    assert result.spawned >= 1, payload
    # Nothing was minted for the refused build row.
    assert all(m.get("review_only") is True for m in mints), mints


def _drain(git_repo, tmp_path, scripts, state, monkeypatch, *, review, limits=None,
           sleep=lambda _: None, empty_ticks=1, script="works_then_exits", seats=None,
           **clients):
    """One `run` over ready GRPH-7 and `review`. Returns the report, the events, and the
    seats asked for in order: `review` for a review-only mint, else the delegated item."""
    events = _capture_emit(monkeypatch)
    seats = [] if seats is None else seats

    class _Mints(list):
        def append(self, args):
            seats.append("review" if args.get("review_only") is True else "unbound")

    class _Delegations(list):
        def append(self, args):
            super().append(args)
            if args.get("withdraw"):
                return
            seats.append(str(args.get("id")))

    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]], bound_seats=True,
        review=review, minted_args=_Mints(), delegations=_Delegations(), **clients)
    result = run(
        git_repo, _factory(scripts, script),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=sleep, empty_ticks=empty_ticks,
        limits=limits or Limits(max_workers=1, max_children=4), base_branch="main",
    )
    return result, events, seats


def test_a_reserved_item_lets_a_review_start_and_is_built_when_the_reservation_ends(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-3207. GRPH-7 is reserved for its author on the first pass and GRPH-9 waits in
    review, green and unheld. That pass starts a reviewer and says why it went first; the
    reservation ends and GRPH-7 is offered again and built.

    Sabotage: `continue` out of the pass on `pinned_until`. The first seat is GRPH-7's.
    """
    result, events, seats = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, review=[dict(_REVIEW)],
        pinned_ticks=1, sticky_clusters=True)
    assert seats[0] == "review", (seats, result.as_json())
    assert "GRPH-7" in seats, (seats, result.as_json())
    names = [name for name, _ in events]
    assert names.count("delegate_pinned") == 1, names
    said = [kw["detail"] for name, kw in events if name == "review_before_build"]
    assert said and "GRPH-9" in said[0], events


def test_a_reservation_outlasts_failed_reviewers_and_never_exits(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-3207. Every reviewer exits holding nothing while GRPH-7 stays reserved. After
    `REVIEWER_FAILS` of them the drain starts no more and waits, and does not exit; GRPH-7
    is built when the reservation ends.

    Sabotage: drop the `review_fails` test from `_no_reviewer_while_waiting`, or the
    `build_waits` wait before the unsigned exit. The run ends and GRPH-7 is never seated.
    """
    result, events, seats = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, review=[dict(_REVIEW)],
        limits=Limits(max_workers=1, max_children=20), pinned_ticks=40,
        sticky_clusters=True)
    before = seats[:seats.index("GRPH-7")] if "GRPH-7" in seats else None
    assert before == ["review"] * until_mod.REVIEWER_FAILS, (seats, result.as_json())
    over = [kw["detail"] for name, kw in events if name == "review_passed_over"]
    assert any("reviewers exited holding nothing" in d for d in over), over


def test_a_drain_with_no_free_seat_starts_no_reviewer_for_a_reserved_item(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-3207. The child cap is spent and GRPH-7 is reserved: no review seat is minted,
    the row is named with the cap, and the drain waits out the reservation.

    Sabotage: drop `_cap_children` from `_no_reviewer_while_waiting`. A review seat is
    minted and the run ends `cap` on the first pass, with the reservation still open.
    """
    result, events, seats = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, review=[dict(_REVIEW)],
        limits=Limits(max_workers=1, max_children=0), pinned_ticks=3,
        sticky_clusters=True)
    assert "review" not in seats, (seats, result.as_json())
    assert [name for name, _ in events].count("delegate_pinned") == 3, events
    over = [kw["detail"] for name, kw in events if name == "review_passed_over"]
    assert any("max_children 0" in d for d in over), over


def test_a_live_child_that_fills_the_host_keeps_a_reviewer_out_during_a_reservation(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-3207. A reserved item does not get a reviewer past the memory gate. The first
    reviewer runs until the gate has refused twice; a worker slot is free and GRPH-9 is
    still unheld, and no second review seat is minted in that time.

    Sabotage: drop the `_no_room` stop and `_room_refusal` from the review branch. A second
    review seat is minted while the first child runs.
    """
    release = scripts["works_until_released"].parent / "release"
    seats_when_refused: list[int] = []

    def gate(_wave, _room, live_n):
        if not live_n:
            return None
        seats_when_refused.append(len(seen))
        if len(seats_when_refused) == 2:
            release.write_text("", encoding="utf-8")
        return "no memory room for another child"

    monkeypatch.setattr(until_mod, "_room_refusal", gate)
    # Without this the first reviewer, which has not claimed, is what keeps a second out.
    monkeypatch.setattr(until_mod, "_review_busy", lambda *_a: False)
    seen: list[str] = []
    _drain(git_repo, tmp_path, scripts, state, monkeypatch, review=[dict(_REVIEW)],
           limits=Limits(max_workers=3, max_children=20), pinned_ticks=40,
           sticky_clusters=True, script="works_until_released", seats=seen)
    assert seen[0] == "review", seen
    assert seats_when_refused[:2] == [1, 1], (seats_when_refused, seen)


def _hold_model(monkeypatch):
    real = until_mod._delegate_next

    def delegate(*args, **kwargs):
        kwargs["model_hold"] = lambda *_a: "its only model is usage-limited"
        return real(*args, **kwargs)

    monkeypatch.setattr(until_mod, "_delegate_next", delegate)


def _hold_session(monkeypatch):
    monkeypatch.setattr(until_delegate, "_session_holder", lambda *_a: object())


def _hold_dependency(monkeypatch):
    monkeypatch.setattr(until_delegate.deps, "check",
                        lambda *_a: ([{"id": "GRPH-3", "commit": "abc1234"}], []))


@pytest.mark.parametrize("hold, event", [
    (_hold_model, "model_limited_hold"),
    (_hold_session, "redelegate_skipped_live_session"),
    (_hold_dependency, "delegate_held"),
])
def test_a_held_item_lets_a_review_start(
    tmp_path: Path, scripts, state: Path, monkeypatch, hold, event,
):
    """GRPH-3207. GRPH-7 is ready and held for a model limit, a live session or a
    dependency. None of them has a flag the loop reads; the review still starts.

    Sabotage: hand the seat over only for the reasons the old list named. No seat is
    minted and the run exits `review-unsigned`.
    """
    hold(monkeypatch)
    # With a remote, so the children are cut from a named base: dependencies are checked
    # against it.
    result, events, seats = _drain(
        _repo_with_remote(tmp_path), tmp_path, scripts, state, monkeypatch, review=[dict(_REVIEW)])
    assert event in [name for name, _ in events], events
    assert seats and set(seats) == {"review"}, (seats, result.as_json())
    assert result.spawned >= 1, result.as_json()


def test_an_item_refused_on_an_earlier_pass_lets_a_later_review_start(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-3207. GRPH-7 is refused on the first pass, when nothing is in review. GRPH-9
    enters review after that. The later pass skips GRPH-7 without a flag and still starts
    the reviewer.

    Sabotage: as above; the later pass sets no flag, so nothing is minted.
    """
    review: list[dict] = []

    def sleep(_seconds):
        if not review:
            review.append(dict(_REVIEW))

    result, events, seats = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, review=review, sleep=sleep,
        empty_ticks=5, bound_refused=_REACH)
    assert [name for name, _ in events].count("bound_seat_refused") == 1, events
    assert seats and set(seats) == {"review"}, (seats, result.as_json())


def test_an_item_waiting_for_its_own_ci_lets_a_review_start(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-3207. GRPH-7's seat is withdrawn while its pushed head has no CI verdict. It is
    a wait like a reservation: the reviewer starts, and GRPH-7 is built once CI answers.

    Sabotage: `continue` out of the pass on the CI hold. Two GRPH-7 seats come first.
    """
    left = [2]

    def awaits(*_a, **_k):
        left[0] -= 1
        return left[0] >= 0

    monkeypatch.setattr(until_mod, "seed_awaits_own_ci", awaits)
    result, events, seats = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, review=[dict(_REVIEW)],
        sticky_clusters=True)
    assert "own_ci_hold" in [name for name, _ in events], events
    assert seats[:2] == ["GRPH-7", "review"], (seats, result.as_json())
    assert seats.count("GRPH-7") >= 3, (seats, result.as_json())


def test_a_startable_item_still_goes_before_a_review(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-3207. Nothing holds GRPH-7, so its builder is seated before any reviewer and no
    pass says a review went first.

    Sabotage: zero `need` before the delegation pass. The first seat is a review seat.
    """
    result, events, seats = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, review=[dict(_REVIEW)])
    assert seats[0] == "GRPH-7", (seats, result.as_json())
    first = next(kw for name, kw in events if name == "delegated")
    assert first["item"] == "GRPH-7"


class _ExitedProc:
    """A reviewer's process that has already exited: `poll` returns its code."""
    pid = 67771

    def __init__(self, code=0):
        self.code = code

    def poll(self):
        return self.code


class _Reviewer:
    def __init__(self, process):
        self.held_items: list = []
        self.review_items: list = []
        self.ever_held: list = []
        self.assigned = None
        self.process = process


def test_an_exited_unclaimed_reviewer_does_not_hold_the_review_rows():
    """GRPH-2494. A review spawn of ours whose process has exited (poll returns a code)
    without claiming is not named in `review_waits_on_live_child`, and does not keep the
    review branch from offering the row a reviewer again.

    Sabotage: drop the `_exited` poll from `_review_waits_on_live` and `_review_busy`, and
    the dead pid is named and the row waits on it.
    """
    from gbfleet.supervisor import Wave
    from gbfleet.until import _review_busy, _review_waits_on_live

    events = []
    import gbfleet.observe as observe
    original = observe.emit
    observe.emit = lambda name, **kw: events.append((name, kw))
    try:
        dead = _Reviewer(_ExitedProc(0))
        rows = [{"id": "GRPH-2408"}, {"id": "GRPH-2484"}]
        assert _review_waits_on_live(Wave(), rows, [dead], review_spawned=[dead]) == []
        assert not [e for e in events if e[0] == "review_waits_on_live_child"]
        assert _review_busy([dead], [dead]) is False

        class _Running(_ExitedProc):
            def poll(self):
                return None

        alive = _Reviewer(_Running())
        got = _review_waits_on_live(Wave(), rows[:1], [dead, alive], review_spawned=[dead, alive])
        assert got == ["GRPH-2408: review waits on reviewer pid 67771 not yet claimed"]
        assert _review_busy([dead, alive], [dead, alive]) is True
    finally:
        observe.emit = original


def test_an_adopted_child_whose_pid_is_a_zombie_has_exited(monkeypatch):
    """GRPH-2494. A drain cycle re-adopts the children its previous cycle spawned in the
    same process. `kill(pid, 0)` succeeds on a zombie, so `AttachedProcess.poll` read the
    exited reviewer as running for as long as the drain lived. Our own exited child is
    reaped with `waitpid`; another parent's zombie is read with `ps`.

    Sabotage: drop `_reap` (or `_is_zombie`) from `AttachedProcess.poll`, and the zombie
    polls as running.
    """
    import os
    import subprocess
    import sys
    import time

    from gbfleet import spawn as spawn_mod
    from gbfleet.hostos import pid_is_zombie
    from gbfleet.spawn import AttachedProcess

    if os.name == "nt":
        pytest.skip("POSIX zombies")

    # Our own child, exited and not reaped: a zombie whose Popen we have lost.
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    deadline = time.monotonic() + 10
    while not pid_is_zombie(proc.pid):
        assert time.monotonic() < deadline, "child never became a zombie"
        time.sleep(0.05)
    adopted = AttachedProcess(proc.pid, None)
    assert adopted.poll() == 3
    assert not pid_is_zombie(proc.pid)  # reaped, not just reported
    proc.poll()  # ECHILD now; settles the Popen without a warning

    # Another parent's zombie: waitpid cannot see it, `ps` can.
    def _not_ours(pid, flags):
        raise ChildProcessError
    monkeypatch.setattr(spawn_mod.os, "waitpid", _not_ours)
    monkeypatch.setattr(spawn_mod, "pid_is_alive", lambda pid: True)
    monkeypatch.setattr(spawn_mod, "pid_is_zombie", lambda pid: pid == 4242)
    monkeypatch.setattr(spawn_mod, "process_start_token", lambda pid: None)
    assert AttachedProcess(4242, None).poll() == 0
    assert AttachedProcess(4243, None).poll() is None
