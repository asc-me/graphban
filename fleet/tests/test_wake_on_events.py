"""GRPH-2444: the drain waits on events, not only a timer.

A drain with an item waiting on CI wakes within 60s of a CI-finished event for that branch
while its poll interval is 300s; with no event source (or an event dropped) it falls back
to the poll interval and says so; and a cycle that ends with work in flight does not exit
for the service to restart it.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from gbfleet import events as ev
from gbfleet import until
from gbfleet.until_notices import Report


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(0.0, s)


class ScriptedCI:
    """`read_branch` for GitHubSource: CI on `branch` is pending until `finish_at`."""

    def __init__(self, clock: FakeClock, branch: str, finish_at: float) -> None:
        self.clock, self.branch, self.finish_at = clock, branch, finish_at

    def __call__(self, branch: str) -> tuple[str, str]:
        if branch == self.branch and self.clock() >= self.finish_at:
            return "green", "OPEN@abc"
        return "pending", "OPEN@abc"


def _events(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def test_ci_finished_wakes_within_60s_with_a_300s_poll(caplog):
    caplog.set_level(logging.INFO, logger="gbfleet")
    clock = FakeClock()
    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/wave-1", 40.0),
                             available=lambda: True)
    waker = ev.Waker(source, sleep=clock.sleep, clock=clock)
    wake = waker.wait(ev.Interest(branches={"gb/wave-1"}), 300.0)
    assert wake.by == "event"
    assert wake.event == ev.Event(ev.CI_FINISHED, "gb/wave-1", "CI green")
    # Finished at t=40; woken within 60s of it and far short of the 300s poll.
    assert 40.0 <= wake.waited <= 100.0
    assert "wake" in _events(caplog)


def test_an_event_for_another_branch_does_not_wake():
    clock = FakeClock()
    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/other", 10.0),
                             available=lambda: True)
    wake = ev.Waker(source, sleep=clock.sleep, clock=clock).wait(
        ev.Interest(branches={"gb/wave-1"}), 300.0)
    assert wake.by == "poll"
    assert wake.waited == pytest.approx(300.0)


def test_item_status_change_wakes():
    clock = FakeClock()
    status = {"GRPH-1": "review"}
    source = ev.LedgerSource(lambda item: status[item])

    def sleep(s):
        clock.sleep(s)
        if clock() >= 20:
            status["GRPH-1"] = "done"

    wake = ev.Waker(source, sleep=sleep, clock=clock).wait(
        ev.Interest(items={"GRPH-1"}), 300.0)
    assert wake.by == "event" and wake.event.kind == ev.ITEM_STATUS
    assert wake.waited <= 60.0


def test_no_source_reachable_falls_back_to_the_poll_interval_and_logs_it(caplog):
    caplog.set_level(logging.INFO, logger="gbfleet")
    clock = FakeClock()
    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/wave-1", 0.0),
                             available=lambda: False)  # no gh on this box
    waker = ev.Waker(source, sleep=clock.sleep, clock=clock)
    wake = waker.wait(ev.Interest(branches={"gb/wave-1"}), 300.0)
    assert wake.by == "fallback"
    assert wake.waited == pytest.approx(300.0)
    assert "unreachable" in wake.note
    assert _events(caplog).count("wake_fallback") == 1
    # Said once per change, not once per wait.
    waker.wait(ev.Interest(branches={"gb/wave-1"}), 300.0)
    assert _events(caplog).count("wake_fallback") == 1


def test_every_source_unreachable_is_unreachable_one_is_not():
    def down(_):
        raise ev.SourceUnreachable("server down")

    ledger_down = ev.LedgerSource(lambda item: (_ for _ in ()).throw(RuntimeError("503")))
    gh_down = ev.GitHubSource(None, read_branch=down, available=lambda: False)
    both = ev.Sources([gh_down, ledger_down])
    with pytest.raises(ev.SourceUnreachable):
        both.read(ev.Interest(branches={"b"}, items={"GRPH-1"}))
    one = ev.Sources([gh_down, ev.LedgerSource(lambda item: "review")])
    assert one.read(ev.Interest(branches={"b"}, items={"GRPH-1"})) == []


def test_no_source_configured_falls_back(caplog):
    caplog.set_level(logging.INFO, logger="gbfleet")
    clock = FakeClock()
    wake = ev.Waker(None, sleep=clock.sleep, clock=clock).wait(
        ev.Interest(branches={"b"}), 300.0)
    assert wake.by == "fallback" and wake.waited == pytest.approx(300.0)
    assert "wake_fallback" in _events(caplog)


def test_a_dropped_event_falls_back_to_the_next_poll():
    """CI finished while nobody was looking: the change is never seen as an event, so the
    wait ends on the interval and the next cycle reads the state as it always did."""
    clock = FakeClock()
    ci = ScriptedCI(clock, "gb/wave-1", 0.0)  # already green on the first read
    wake = ev.Waker(ev.GitHubSource(None, read_branch=ci, available=lambda: True),
                    sleep=clock.sleep, clock=clock).wait(
        ev.Interest(branches={"gb/wave-1"}), 300.0)
    assert wake.by == "poll"
    assert wake.waited == pytest.approx(300.0)


# --- the cycle hold: a drain with work in flight does not exit between cycles ----------


class FakeChild:
    def __init__(self, branch: str) -> None:
        self.branch = branch
        self.running = True


def _report(reason="idle", waits=None):
    return Report(ok=True, reason=reason, exit=0, waits=list(waits or []))


def test_a_live_child_holds_the_drain_across_cycles():
    child = FakeChild("gb/wave-1")
    wave = SimpleNamespace(merge_pending=[])
    cycles: list[int] = []

    def cycle():
        cycles.append(1)
        if len(cycles) == 3:
            child.running = False  # the child finishes during the third cycle
        return _report("idle")

    clock = FakeClock()
    waker = ev.Waker(None, sleep=clock.sleep, clock=clock)
    result = until.hold_cycles(cycle, children=[child], wave=wave, interval=300.0,
                               waker=waker, interest_of=lambda r: ev.Interest())
    assert len(cycles) == 3
    assert result.reason == "idle"


def test_a_pending_ci_run_holds_the_drain_and_the_event_wakes_it():
    """An item waiting on CI, poll interval 300s: the next cycle starts within 60s of CI
    finishing on its branch, in the same process."""
    clock = FakeClock()
    wave = SimpleNamespace(merge_pending=[])
    started: list[float] = []

    def cycle():
        started.append(clock())
        if clock() < 50:
            return _report("idle-with-waits", waits=["GRPH-7: review waits on CI"])
        return _report("idle")

    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/wave-7", 50.0),
                             available=lambda: True)
    waker = ev.Waker(source, sleep=clock.sleep, clock=clock)
    result = until.hold_cycles(
        cycle, children=[], wave=wave, interval=300.0, waker=waker,
        interest_of=lambda r: ev.Interest(branches={"gb/wave-7"},
                                          items=ev.items_named(r.waits)))
    assert len(started) == 2
    assert 50.0 <= started[1] <= 110.0
    assert result.reason == "idle"


def test_a_merge_pending_cycle_does_not_exit():
    wave = SimpleNamespace(merge_pending=["GRPH-9: waits on CI before merge"])
    n = []

    def cycle():
        n.append(1)
        if len(n) == 2:
            wave.merge_pending = []
            return _report("idle")
        return _report("merge-pending")

    clock = FakeClock()
    until.hold_cycles(cycle, children=[], wave=wave, interval=300.0,
                      waker=ev.Waker(None, sleep=clock.sleep, clock=clock),
                      interest_of=lambda r: ev.Interest())
    assert len(n) == 2


def test_nothing_in_flight_exits_after_one_cycle():
    n = []

    def cycle():
        n.append(1)
        return _report("idle")

    until.hold_cycles(cycle, children=[], wave=SimpleNamespace(merge_pending=[]),
                      interval=300.0, waker=ev.Waker(None),
                      interest_of=lambda r: ev.Interest())
    assert n == [1]


def test_in_flight_names_what_holds_it():
    child = FakeChild("b")
    wave = SimpleNamespace(merge_pending=["GRPH-2: x"])
    why = until.in_flight([child], wave, _report(waits=["GRPH-3: review waits on CI"]))
    assert why == ["1 live child(ren)", "1 merge(s) pending", "CI pending"]
    child.running = False
    assert until.in_flight([child], SimpleNamespace(merge_pending=[]),
                           _report(waits=["GRPH-4: waits on a person"])) == []


def test_cycle_interest_reads_branches_of_waited_items():
    class Planner:
        def call(self, tool, **kw):
            assert tool == "get_item_details"
            return {"GRPH-5": {"branch": "gb/wave-5"}}.get(kw["id"], {})

    wave = SimpleNamespace(merge_pending=[])
    got = until.cycle_interest(Planner(), [FakeChild("gb/live")], wave,
                               _report(waits=["GRPH-5: review waits on CI"]))
    assert got.branches == {"gb/live", "gb/wave-5"}
    assert got.items == {"GRPH-5"}
