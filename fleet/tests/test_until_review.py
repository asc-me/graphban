"""GRPH-2260 — a refused build row does not keep a line drain from reviewing.

The box line drain had one ready item the server refused on reach (GRPH-2220) and one
green, unheld review row (GRPH-2258). The refused item still counted toward `need`, the
review branch only spawns at `need <= 0`, and every cycle exited `review-unsigned` with
nothing spawned.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.supervisor import Limits
from gbfleet.until import run
from tests.test_until import KEY, _capture_emit, _clients, _factory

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

    Sabotage: drop `flags.get("refused")` from the `need = 0` hand-over in `run`, so the
    refused row counts toward `need` again. No review seat is minted, nothing spawns,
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

    import pytest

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
