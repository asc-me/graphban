"""GRPH-2462: how long a release-file stand-in stays alive when nothing has released it.

`works_until_released`, `talks_until_released` and `silent_until_released` (the `scripts`
fixture) hold a child open until a test writes `release` beside them. They used to end
themselves after 10 s of wall clock. On the Linux CI runner under `pytest -n auto`, five
tests took longer than that to reach the event they release the child on, and each failed
on its ordering assertion ("the other child was still alive") because the child had gone.

These tests run the real stand-in scripts in this process with `time` replaced, so they
start no child and wait for nothing.
"""

from __future__ import annotations

import runpy
import sys
import types
from pathlib import Path

import pytest

from conftest import (  # noqa: E402
    HELD_LOOK,
    HELD_LOOKS,
    HOLD_EXPIRED,
    hold_expired_note,
    pytest_runtest_makereport,
)

STAND_INS = ("works_until_released", "talks_until_released", "silent_until_released")


class _SteppedClock:
    """A `time` module on a host that is hours late for every look.

    Each read of the clock is an hour after the last one, so a stand-in that ends itself at
    a deadline ends on its first look. `sleep` waits for nothing, counts the look, and
    writes `release` on look `release_on` when one is given.
    """

    def __init__(self, here: Path, release_on: int | None = None):
        self.here = here
        self.release_on = release_on
        self.looks = 0
        self.slept: list[float] = []
        self._now = 1_800_000_000.0

    def _read(self) -> float:
        self._now += 3600.0
        return self._now

    time = monotonic = perf_counter = _read

    def sleep(self, seconds: float) -> None:
        self.looks += 1
        self.slept.append(seconds)
        if self.looks == self.release_on:
            (self.here / "release").write_text("", encoding="utf-8")

    def module(self) -> types.ModuleType:
        fake = types.ModuleType("time")
        for name in ("time", "monotonic", "perf_counter", "sleep"):
            setattr(fake, name, getattr(self, name))
        return fake


def _run_stand_in(scripts, name: str, monkeypatch, tmp_path: Path, clock: _SteppedClock):
    work = tmp_path / "worktree"
    work.mkdir()
    monkeypatch.chdir(work)  # `works_until_released` writes `feature.py` where it runs
    monkeypatch.setitem(sys.modules, "time", clock.module())
    runpy.run_path(str(scripts[name]), run_name="__main__")


@pytest.mark.parametrize("name", STAND_INS)
def test_a_held_stand_in_outlives_a_host_that_is_late_for_every_look(
    name, scripts, tmp_path: Path, monkeypatch, capsys,
):
    """The stand-in is still looking on look 500, hours of wall clock after it started, and
    ends on the look that finds `release`.

    Sabotage: put `end = time.time() + 10` and `while time.time() < end and not released`
    back in the stand-ins. Each one ends before its first look and this fails on the count.
    """
    here = scripts[name].parent
    clock = _SteppedClock(here, release_on=500)
    _run_stand_in(scripts, name, monkeypatch, tmp_path, clock)
    capsys.readouterr()  # `talks_until_released` writes a line

    assert clock.looks == 500, f"{name} stopped looking after {clock.looks} looks"
    assert set(clock.slept) == {HELD_LOOK}
    assert not (here / HOLD_EXPIRED).exists(), "a released stand-in said it gave up"
    assert hold_expired_note(tmp_path) is None
    if name == "works_until_released":
        # The exit note other tests read their ordering from is still written, after the hold.
        assert (here / "builder-exited").exists()


@pytest.mark.parametrize("name", STAND_INS)
def test_a_stand_in_nobody_releases_ends_and_says_it_gave_up(
    name, scripts, tmp_path: Path, monkeypatch, capsys,
):
    """A test that never writes `release` cannot hold a child forever: after `HELD_LOOKS`
    looks the stand-in ends, and it leaves `hold-expired` so the red test can say why.

    Sabotage: drop the `else:` branch of `held_until_released`. Nothing is written and this
    fails on the missing file.
    """
    here = scripts[name].parent
    clock = _SteppedClock(here)
    _run_stand_in(scripts, name, monkeypatch, tmp_path, clock)
    capsys.readouterr()

    assert clock.looks == HELD_LOOKS
    assert (here / HOLD_EXPIRED).exists()
    note = hold_expired_note(tmp_path)
    assert note and str(HELD_LOOKS) in note and "never released" in note


def test_the_hold_is_longer_than_any_drain_under_xdist_was_measured_to_take():
    """The hold on an idle host, from the two numbers the stand-ins are built with.

    Not a budget a passing test spends: it is how long an unreleased child lives. The floor
    is the slowest whole drain test seen under 18 xdist workers (53 s, `test_no_progress_drain`,
    recorded on GRPH-2462), so no test that has to get from a launch to its release event
    is cut off by the child the way the 10 s cap cut five of them off in CI.
    """
    assert HELD_LOOKS * HELD_LOOK >= 60.0


class _Outcome:
    def __init__(self, report):
        self._report = report

    def get_result(self):
        return self._report


def _report_for(tmp_path: Path, *, when: str = "call", failed: bool = True):
    """Drive the `pytest_runtest_makereport` wrapper for a test whose tmp_path this is."""
    report = types.SimpleNamespace(when=when, failed=failed, sections=[])
    item = types.SimpleNamespace(funcargs={"tmp_path": tmp_path})
    wrapper = pytest_runtest_makereport(item, call=None)
    next(wrapper)
    with pytest.raises(StopIteration):
        wrapper.send(_Outcome(report))
    return report


def test_a_failed_test_whose_stand_in_gave_up_says_so_in_its_report(tmp_path: Path):
    """The ordering assertions these stand-ins serve read "the child was gone". When the
    child was gone because it ran out of looks, the report carries a `held child` section.

    Sabotage: return before `report.sections.append` in the hook. No section is added.
    """
    (tmp_path / HOLD_EXPIRED).write_text("", encoding="utf-8")

    report = _report_for(tmp_path)
    assert [title for title, _ in report.sections] == ["held child"]
    assert "never released" in report.sections[0][1]

    # Only the failing call phase, and only when a stand-in gave up.
    assert _report_for(tmp_path, failed=False).sections == []
    assert _report_for(tmp_path, when="teardown").sections == []
    (tmp_path / HOLD_EXPIRED).unlink()
    assert _report_for(tmp_path).sections == []
