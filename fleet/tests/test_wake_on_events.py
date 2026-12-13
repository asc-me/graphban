"""GRPH-2444: the drain waits on events, not only a timer.

A drain with an item waiting on CI wakes within 60s of a CI-finished event for that branch
while its poll interval is 300s; with no event source (or an event dropped) it falls back
to the poll interval and says so; and a cycle that ends with work in flight does not exit
for the service to restart it.

The last section drives `until.run` through the real `_loop` with a review row held only
on CI (GRPH-2423): that row is the CI wait the loop really exits on.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import events as ev
from gbfleet import until
from gbfleet.supervisor import Limits
from gbfleet.until_notices import Report

from tests.test_review_skipped_ci_wait import CHANGE, CI_WAIT, _row
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients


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


def test_a_source_that_comes_back_mid_wait_is_listened_to_again(caplog):
    """`gh` fails for the first reads of a wait and then answers: the CI event still wakes
    the wait, instead of the whole interval being slept out."""
    caplog.set_level(logging.INFO, logger="gbfleet")
    clock = FakeClock()
    ci = ScriptedCI(clock, "gb/wave-1", 70.0)

    def read(branch):
        if clock() < 30:
            raise ev.SourceUnreachable("gh: rate limited")
        return ci(branch)

    wake = ev.Waker(ev.GitHubSource(None, read_branch=read, available=lambda: True),
                    sleep=clock.sleep, clock=clock).wait(
        ev.Interest(branches={"gb/wave-1"}), 300.0)
    assert wake.by == "event" and 70.0 <= wake.waited <= 130.0
    assert _events(caplog).count("wake_fallback") == 1
    assert "wake_source_back" in _events(caplog)


def test_a_sleep_that_does_not_move_the_clock_still_ends_the_wait():
    """A wait is bounded by what it slept, not only by the clock it was handed."""
    reads = []

    class Quiet:
        def read(self, interest):
            reads.append(1)
            return []

    wake = ev.Waker(Quiet(), sleep=lambda s: None, clock=lambda: 0.0).wait(
        ev.Interest(branches={"b"}), 300.0)
    assert wake.by == "poll" and wake.waited == pytest.approx(300.0)
    assert len(reads) == 21  # one per 15s slice, and the first


def test_the_ledger_source_sees_a_review_hold_released():
    """The server releases a CI-held row when `suite_green` lands; its status stays
    `review`. The release is the change the drain waits on."""
    row = {"status": "review", "review_needs_person": "review_skipped: ..."}

    class Client:
        def call(self, tool, **kw):
            assert tool == "get_item_details" and kw == {"id": "GRPH-7"}
            return dict(row)

    source = ev.LedgerSource.for_client(Client())
    interest = ev.Interest(items={"GRPH-7"})
    assert source.read(interest) == []           # the first read only records it
    assert source.read(interest) == []           # still held: nothing changed
    row.pop("review_needs_person")
    assert source.read(interest) == [ev.Event(ev.ITEM_STATUS, "GRPH-7",
                                              "review, held -> review")]


# --- the cycle hold: a drain with work in flight does not exit between cycles ----------


class FakeChild:
    def __init__(self, branch: str, held: list[str] | None = None) -> None:
        self.branch = branch
        self.running = True
        self.held_items = list(held or [])


def _report(reason="idle", waits=None, exit=0):
    return Report(ok=exit == 0, reason=reason, exit=exit, waits=list(waits or []))


def _hold(cycle, *, children=(), progress=None, source=None, clock=None, on_hold=None):
    clock = clock or FakeClock()
    return until.hold_cycles(
        cycle, children=list(children),
        progress=progress if progress is not None else {}, interval=300.0,
        waker=ev.Waker(source, sleep=clock.sleep, clock=clock), on_hold=on_hold)


def test_a_live_child_holds_the_drain_across_cycles():
    child = FakeChild("gb/wave-1", held=["GRPH-1"])
    cycles: list[int] = []
    held: list[str] = []

    def cycle():
        cycles.append(1)
        if len(cycles) == 3:
            child.running = False  # the child finishes during the third cycle
        return _report("review-unsigned", exit=1)

    result = until.hold_cycles(
        cycle, children=[child], progress={},
        interval=300.0, waker=ev.Waker(None, sleep=lambda s: None),
        on_hold=lambda r: held.append(r.reason))
    assert len(cycles) == 3
    assert held == ["review-unsigned", "review-unsigned"]
    assert result.reason == "review-unsigned"


def test_a_ci_held_row_holds_the_drain_and_the_ci_event_wakes_it():
    """The row the loop left held for CI, poll interval 300s: the next cycle starts within
    60s of CI finishing on its branch, in the same process."""
    clock = FakeClock()
    progress: dict = {}
    started: list[float] = []

    def cycle():
        started.append(clock())
        held = clock() < 50
        progress["ci_held"] = [{"item": "GRPH-7", "branch": "gb/wave-7"}] if held else []
        return _report("idle-with-waits" if held else "idle")

    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/wave-7", 50.0),
                             available=lambda: True)
    result = _hold(cycle, progress=progress, source=source, clock=clock)
    assert len(started) == 2
    assert 50.0 <= started[1] <= 110.0
    assert result.reason == "idle"


def test_the_real_ci_held_wait_line_is_in_flight():
    """The bounce on 0006ab4a: in-flight was read from the wording of a wait line, and the
    line the loop really exits on (`ci_held_line`) did not match. It is read from the
    loop's rows now, so the wording cannot decide it either way."""
    row = _row(CI_WAIT, CI_WAIT)
    assert until.review_held_for_ci(row)
    progress = {"ci_held": [{"item": row["id"], "branch": row["branch"]}]}
    assert until.in_flight([], progress) == ["review held for CI: GRPH-2410"]
    got = until.cycle_interest([], progress)
    assert got.items == {"GRPH-2410"} and got.branches == {"gb/x"}
    # A wait line alone — on CI or on a person — holds nothing.
    assert until.in_flight([], {}) == []


def test_nothing_in_flight_exits_after_one_cycle():
    n = []

    def cycle():
        n.append(1)
        return _report("idle-with-waits", waits=["GRPH-4: waits on a person"])

    _hold(cycle)
    assert n == [1]


def test_in_flight_names_what_holds_it():
    child = FakeChild("b")
    progress = {"ci_held": [{"item": "GRPH-3", "branch": "gb/w"}]}
    assert until.in_flight([child], progress) == [
        "1 live child(ren)", "review held for CI: GRPH-3"]
    child.running = False
    assert until.in_flight([child], {"ci_held": []}) == []


def test_cycle_interest_listens_for_live_children_and_held_rows():
    live = FakeChild("gb/live", held=["GRPH-1"])
    live.assigned = {"item": "GRPH-2"}
    gone = FakeChild("gb/gone", held=["GRPH-9"])
    gone.running = False
    got = until.cycle_interest(
        [live, gone], {"ci_held": [{"item": "GRPH-5", "branch": "gb/wave-5"}]})
    assert got.branches == {"gb/live", "gb/wave-5"}
    assert got.items == {"GRPH-1", "GRPH-2", "GRPH-5"}


@pytest.mark.parametrize("reason, code", [("config", 2), ("handoff-failed", 1),
                                          (until.outcome_mod.ADAPTER_DEAD, 1)])
def test_an_exit_no_wait_can_change_is_not_held(reason, code):
    n = []

    def cycle():
        n.append(1)
        return _report(reason, exit=code)

    result = _hold(cycle, children=[FakeChild("b", held=["GRPH-1"])])
    assert n == [1] and result.reason == reason


def test_a_held_cycle_owes_its_backoff_before_the_next_one(caplog):
    """GRPH-2426 inside a hold. `on_hold` answers what the next cycle owes (the fruitless
    backoff): the CI event at t=30 does not start a cycle before the 120s are up, and it is
    not lost either — the cycle starts then, not at the 300s poll."""
    caplog.set_level(logging.INFO, logger="gbfleet")
    clock = FakeClock()
    progress = {"ci_held": [{"item": "GRPH-7", "branch": "gb/wave-7"}]}
    started: list[float] = []

    def cycle():
        started.append(clock())
        if len(started) == 2:
            progress["ci_held"] = []
        return _report("idle-with-waits")

    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/wave-7", 30.0),
                             available=lambda: True)
    _hold(cycle, progress=progress, source=source, clock=clock, on_hold=lambda r: 120.0)
    assert started == [0.0, pytest.approx(120.0)]
    assert "fruitless_backoff" in _events(caplog) and "wake" in _events(caplog)


def test_a_backoff_longer_than_the_poll_interval_is_waited_out():
    clock = FakeClock()
    wake = ev.Waker(None, sleep=clock.sleep, clock=clock).wait(
        ev.Interest(branches={"b"}), 300.0, at_least=600.0)
    assert wake.waited == pytest.approx(600.0)


def _wave(**kw):
    base = dict(spawned=[], touched={}, merged={}, spend={}, delegate_refused=[],
                spawn_failed=[], review_waits=[])
    return SimpleNamespace(**{**base, **kw})


def test_a_pass_mark_counts_only_what_the_wave_gained_since():
    """One cycle is one pass (GRPH-2426, GRPH-2428): the wave is cumulative over the
    process, so a later cycle is counted from what the wave held when it began."""
    ok, red = SimpleNamespace(ok=True), SimpleNamespace(ok=False)
    wave = _wave(spawned=["a"], touched={"gb/1": ["x.py"], "gb/2": []},
                 merged={"GRPH-1": ok, "GRPH-2": red}, spend={"a": {"tokens_in": 5}},
                 delegate_refused=[{"item": "GRPH-1"}], spawn_failed=["old"],
                 review_waits=["GRPH-9: waits"])
    # An empty mark is the start of the process: the whole wave, as before the hold existed.
    whole = until.PassMark().since(wave)
    assert whole.spawned == ["a"] and whole.touched == {"gb/1": ["x.py"]}
    assert set(whole.merged) == {"GRPH-1", "GRPH-2"} and whole.spawn_failed == ["old"]

    mark = until.PassMark(wave)
    quiet = mark.since(wave)
    assert quiet.spawned == [] and quiet.touched == {} and quiet.spend == {}
    assert not any(got.ok for got in quiet.merged.values())
    assert quiet.delegate_refused == [] and quiet.spawn_failed == []
    assert quiet.review_waits == ["GRPH-9: waits"]  # the waits in force, not a history

    wave.spawned.append("b")
    wave.touched["gb/1"] = ["x.py", "y.py"]   # a child that outlived its cycle committed
    wave.touched["gb/3"] = ["z.py"]
    wave.merged["GRPH-2"] = ok                # the red merge of the last pass landed
    wave.spend["b"] = {"tokens_in": 7}
    wave.delegate_refused.append({"item": "GRPH-3"})
    wave.spawn_failed.append("new")
    got = mark.since(wave)
    assert got.spawned == ["b"]
    assert got.touched == {"gb/1": ["x.py", "y.py"], "gb/3": ["z.py"]}
    assert set(got.merged) == {"GRPH-2"} and set(got.spend) == {"b"}
    assert got.delegate_refused == [{"item": "GRPH-3"}] and got.spawn_failed == ["new"]


# --- through `until.run` and the real `_loop` --------------------------------------------


_REAL_LOOP = until._loop


def _run(monkeypatch, git_repo, tmp_path, scripts, state, rows, *, clock, sleep, source,
         **kw):
    """`until.run` on a fake server, recording when each cycle (`_loop`) starts."""
    workspace = tmp_path / "ws"
    roles: list[str] = []
    planner, supervisor = _clients(workspace, review=rows, minted_roles=roles)
    started: list[float] = []

    def loop(*a, **k):
        started.append(clock())
        return _REAL_LOOP(*a, **k)

    monkeypatch.setattr(until, "_loop", loop)
    result = until.run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=sleep, clock=clock, empty_ticks=3,
        limits=Limits(max_workers=1), events=source, **kw)
    return result, roles, started


def _logged(capsys) -> list[str]:
    """Event names the run wrote: `observe` prints one JSON object per event once `run`
    has configured it."""
    import json
    names = []
    for line in capsys.readouterr().out.splitlines():
        try:
            names.append(str(json.loads(line).get("event")))
        except (ValueError, AttributeError):
            continue
    return names


def _ci_finishes(clock: FakeClock, rows: list[dict], at: float):
    """A `sleep` that moves the clock; once CI has finished the server releases the hold."""
    def sleep(s: float) -> None:
        clock.sleep(s)
        if clock() >= at:
            rows[0].pop("review_needs_person", None)
    return sleep


def test_run_does_not_exit_on_a_ci_held_row_and_wakes_on_the_ci_event(
    monkeypatch, git_repo: Path, tmp_path: Path, scripts, state: Path, capsys,
):
    """Acceptance 1 and 3, on the call. A review row held only on CI, poll interval 300s:
    the cycle ends `idle-with-waits` on it, the process does not return, and the next cycle
    starts within 60s of the CI-finished event and staffs the released row.

    Sabotage: in `run`, call `_cycle()` in place of `hold_cycles(...)`. One cycle runs and
    this fails."""
    clock = FakeClock()
    rows = [_row(CI_WAIT, CI_WAIT)]
    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/x", 40.0),
                             available=lambda: True)
    result, roles, started = _run(
        monkeypatch, git_repo, tmp_path, scripts, state, rows, clock=clock,
        sleep=_ci_finishes(clock, rows, 40.0), source=source, cycle_wait=300.0)
    assert len(started) == 2, started          # held: a second cycle, in this process
    assert started[0] == 0.0
    assert 40.0 <= started[1] <= 100.0         # within 60s of the event, not at 300s
    assert "worker" in roles                   # the released row got its reviewer
    logged = _logged(capsys)
    assert "cycle_hold" in logged and "wake" in logged and "wake_fallback" not in logged
    assert not any("review_waits_on_ci" in w for w in result.wave.review_waits)


def test_run_with_no_event_source_falls_back_to_the_poll_interval_and_says_so(
    monkeypatch, git_repo: Path, tmp_path: Path, scripts, state: Path, capsys,
):
    """Acceptance 2, on the call: `gh` is not installed, so nothing can report CI. The next
    cycle starts when the 300s interval is up, and the log says it fell back."""
    clock = FakeClock()
    rows = [_row(CI_WAIT, CI_WAIT)]
    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/x", 40.0),
                             available=lambda: False)
    result, roles, started = _run(
        monkeypatch, git_repo, tmp_path, scripts, state, rows, clock=clock,
        sleep=_ci_finishes(clock, rows, 40.0), source=source, cycle_wait=300.0)
    assert started == [0.0, pytest.approx(300.0)]
    logged = _logged(capsys)
    assert logged.count("wake_fallback") == 1 and "wake" not in logged
    assert "worker" in roles


def test_run_as_an_installed_service_holds_and_a_one_off_until_does_not(
    monkeypatch, git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """The interval is the service's `--every`; a one-off `until` (no service, no
    `cycle_wait`) runs one cycle and exits `idle-with-waits`, as before."""
    clock = FakeClock()
    rows = [_row(CI_WAIT, CI_WAIT)]
    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/x", 40.0),
                             available=lambda: True)
    result, _, started = _run(
        monkeypatch, git_repo, tmp_path / "a", scripts, state, rows, clock=clock,
        sleep=clock.sleep, source=source)
    assert len(started) == 1 and result.reason == "idle-with-waits"

    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "drain")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "300")
    result, roles, again = _run(
        monkeypatch, git_repo, tmp_path / "b", scripts, state, rows, clock=clock,
        sleep=_ci_finishes(clock, rows, clock() + 40.0), source=source)
    assert len(again) == 2 and "worker" in roles


def test_run_does_not_hold_a_row_that_waits_on_a_person(
    monkeypatch, git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """A hold only a person can end is not work in flight: the drain exits and tells them."""
    clock = FakeClock()
    rows = [_row(CHANGE, CHANGE)]
    result, _, started = _run(
        monkeypatch, git_repo, tmp_path, scripts, state, rows, clock=clock,
        sleep=clock.sleep, source=None, cycle_wait=300.0)
    assert len(started) == 1
    assert result.reason == "review-needs-person"


def test_run_counts_each_held_cycle_as_a_pass(
    monkeypatch, git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """The bounce's third point. GRPH-2426 and GRPH-2428 count passes, and a process that
    holds runs more than one: the held cycle is counted when it is held, from what the wave
    gained in it, and the cycle after it counts only its own child."""
    clock = FakeClock()
    rows = [_row(CI_WAIT, CI_WAIT)]
    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/x", 40.0),
                             available=lambda: True)
    passes: list[tuple[float, int]] = []
    counted: list[tuple[int, list[str]]] = []
    real_count = until._count_pass

    def record_pass(path, *, spawned, claimed):
        passes.append((clock(), spawned))
        return 0

    def count_pass(planner, wave, path, record, progress, **kw):
        counted.append((len(wave.spawned), sorted(progress.get("items") or {})))
        return real_count(planner, wave, path, record, progress, **kw)

    monkeypatch.setattr(until, "record_pass", record_pass)
    monkeypatch.setattr(until, "_count_pass", count_pass)
    result, _, started = _run(
        monkeypatch, git_repo, tmp_path, scripts, state, rows, clock=clock,
        sleep=_ci_finishes(clock, rows, 40.0), source=source, cycle_wait=300.0)
    assert len(started) == 2
    # The held cycle spawned nothing and is counted before the wait; the second cycle
    # started the reviewers for the released row, and they are what it is counted with.
    assert result.spawned >= 1
    assert [n for _, n in passes] == [0, result.spawned]
    assert passes[0][0] < started[1] <= passes[1][0]
    assert [n for n, _ in counted] == [0, result.spawned]
    assert counted[0][1] == [] and counted[1][1] == ["GRPH-2410"]


def test_run_makes_the_next_cycle_wait_out_a_fruitless_backoff(
    monkeypatch, git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """A held cycle that left a fruitless count (GRPH-2426) is not followed by another the
    moment CI answers: the 120s backoff is waited out first, as a new process would."""
    clock = FakeClock()
    rows = [_row(CI_WAIT, CI_WAIT)]
    source = ev.GitHubSource(None, read_branch=ScriptedCI(clock, "gb/x", 40.0),
                             available=lambda: True)
    asked: list[int] = []

    def fruitless_passes(path):
        asked.append(1)
        return 0 if len(asked) == 1 else 2  # none at the start; two after the held cycle

    monkeypatch.setattr(until, "fruitless_passes", fruitless_passes)
    _, _, started = _run(
        monkeypatch, git_repo, tmp_path, scripts, state, rows, clock=clock,
        sleep=_ci_finishes(clock, rows, 40.0), source=source, cycle_wait=300.0)
    assert started == [0.0, pytest.approx(until.fruitless_backoff(2))]
    assert until.fruitless_backoff(2) == 120.0


def test_run_does_not_exit_while_a_child_it_started_is_still_running(
    monkeypatch, git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Acceptance 3, the live child, on the call: `run` hands the hold the same children
    the loop fills, so a cycle that leaves one running is followed by another in this
    process, and the first cycle that finds it finished ends the run."""
    clock = FakeClock()
    child = FakeChild("gb/live", held=["GRPH-1"])
    cycles: list[float] = []

    def loop(wave, children, *a, **k):
        cycles.append(clock())
        if len(cycles) == 1:
            children.append(child)
        elif len(cycles) == 3:
            child.running = False
        return Report(ok=False, reason="review-unsigned", exit=1)

    monkeypatch.setattr(until, "_loop", loop)
    monkeypatch.setattr(until.adopt_mod, "persist", lambda path, children: None)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=[])
    result = until.run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=clock.sleep, clock=clock,
        limits=Limits(max_workers=1), cycle_wait=300.0,
        events=ev.LedgerSource(lambda item: "in_progress"))
    # Nothing changes on the item the child holds: each wait is the 300s poll.
    assert cycles == [0.0, pytest.approx(300.0), pytest.approx(600.0)]
    assert result.reason == "review-unsigned"
