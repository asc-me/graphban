"""GRPH-3535: a capacity exit reports utilization with this drain's wave name."""
from __future__ import annotations

from pathlib import Path

from gbfleet.supervisor import Limits, Wave
from gbfleet.until import run
from gbfleet.until_delegate import _report_capacity_utilization

from tests.test_capacity_failover import _limited
from tests.test_supervisor import KEY
from tests.test_until import _clients


class _Planner:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool, **kwargs):
        self.calls.append((tool, kwargs))
        return {}


def test_the_capacity_report_names_the_wave():
    """Sabotage: drop `wave=` from either report_utilization call and this fails."""
    planner = _Planner()
    wave = Wave()
    wave.planner_agent_id = "GRPH-P1"
    wave.deferred_to_reset = ["GRPH-9"]
    _report_capacity_utilization(planner, wave, "w-own")
    assert [(tool, args["kind"], args["wave"]) for tool, args in planner.calls] == [
        ("report_utilization", "wave_ended_capacity", "w-own"),
        ("report_utilization", "item_deferred_reset", "w-own"),
    ]
    assert all(args["agent_id"] == "GRPH-P1" for _, args in planner.calls)


def test_a_capacity_exit_passes_the_drain_wave_name(
    git_repo: Path, tmp_path: Path, state: Path, monkeypatch,
):
    """Sabotage: call `_report_capacity_utilization` without the drain's wave name."""
    seen: list[str] = []

    def capture(planner, wave, wave_name):
        seen.append(wave_name)

    monkeypatch.setattr("gbfleet.until._report_capacity_utilization", capture)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, cluster_items=[["GRPH-7"]])
    result = run(
        git_repo, _limited, planner, supervisor, api_key=KEY, server="http://gb.invalid",
        adapter="fake", state=state, workspace=workspace, poll=0, sleep=lambda _: None,
        empty_ticks=1, limits=Limits(max_workers=1), wave_name="w-own",
    )
    assert result.reason == "capacity"
    assert seen == ["w-own"]
