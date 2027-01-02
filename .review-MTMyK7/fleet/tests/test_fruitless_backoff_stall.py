"""GRPH-2666: waiting out the fruitless backoff is not a stall.

Seen on the grph-p135 drain: `fruitless-passes.json` held `{"count": 5}`, so every new `until`
slept `fruitless_backoff(5)` = 600 s before seating anything. The watchdog (`stall_after`
600 s, last action `start`) counted that sleep, so the pass exited `stall` with nothing
spawned. A stall exit never counts the pass, so the record was never reset, and the restarted
process slept and stalled again, forever.

Sabotage (each fails the first test): drop `watchdog_mod.current.progress("fruitless_backoff")`
after the backoff sleep in `run`, so the sleep counts toward the stall timer — the pass exits
`stall` and delegates nothing.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gbfleet import until
from gbfleet.supervisor import Limits
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

STALL_AFTER = 600.0
COUNT = 5


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    real = until.observe.emit

    def emit(name, **f):
        seen.append((name, f))
        return real(name, **f)

    monkeypatch.setattr(until.observe, "emit", emit)
    return seen


def _persist(git_repo: Path, state: Path, count: int) -> Path:
    path = until.fruitless_path(git_repo, state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"count": count}))
    return path


def _run(git_repo, tmp_path, scripts, state, planner, supervisor):
    clock = _Clock()
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        # The fake clock moves with every sleep, so the backoff really is `delay` seconds
        # of the watchdog's time.
        slept.append(seconds)
        clock.now += seconds

    result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                 api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                 workspace=tmp_path / "ws", poll=0, sleep=sleep, empty_ticks=1,
                 stall_after=STALL_AFTER, clock=clock,
                 limits=Limits(max_workers=1, max_children=1))
    return result, slept


def test_a_backoff_as_long_as_the_stall_timer_does_not_exit_stall_and_seats_work(
    git_repo: Path, tmp_path: Path, scripts, state: Path, events,
):
    """THE REGRESSION. A persisted count whose backoff is at least `stall_after`: the pass
    waits it out, says it is resuming, does not exit `stall`, and delegates the ready item."""
    assert until.fruitless_backoff(COUNT) >= STALL_AFTER
    _persist(git_repo, state, COUNT)
    delegations: list[dict] = []
    planner, supervisor = _clients(tmp_path / "ws", clusters=1, cluster_items=[["GRPH-7"]],
                                   delegations=delegations, drop_delegated=True)
    result, slept = _run(git_repo, tmp_path, scripts, state, planner, supervisor)
    assert until.fruitless_backoff(COUNT) in slept, slept
    assert result.reason != "stall", result.detail
    assert [d["id"] for d in delegations] == ["GRPH-7"], delegations
    names = [n for n, _ in events]
    assert "stall" not in names
    # The log says the wait ended, after it began, so the process does not read as hung.
    assert names.index("fruitless_backoff") < names.index("fruitless_backoff_done"), names
    done = [f["detail"] for n, f in events if n == "fruitless_backoff_done"]
    assert done and "resuming" in done[0], done


def test_a_pass_that_waited_and_found_nothing_ready_exits_idle_and_resets_the_count(
    git_repo: Path, tmp_path: Path, scripts, state: Path, events,
):
    """Nothing ready after the wait: the pass exits idle, not stall, and the fruitless count
    is not raised (a pass that spawned nothing resets it)."""
    path = _persist(git_repo, state, COUNT)
    planner, supervisor = _clients(tmp_path / "ws")
    result, slept = _run(git_repo, tmp_path, scripts, state, planner, supervisor)
    assert until.fruitless_backoff(COUNT) in slept, slept
    assert result.reason == "idle", (result.reason, result.detail)
    assert result.spawned == 0
    assert until.fruitless_passes(path) == 0
    assert "stall" not in [n for n, _ in events]
