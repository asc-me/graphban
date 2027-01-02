"""The drain holds a reviewer spawn until CI has finished at the head (GRPH-1392).

Sabotage: make `_ci_attested` return `(rows, [], [])` and the pending tests fail; drop the
`if ci_waiting:` branch in `_loop` and the loop-level pending test ends `review-unsigned`
before CI turns green.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gbfleet import propose, until
from gbfleet import until_merge
from gbfleet.client import NotPermitted
from gbfleet.supervisor import Limits
from gbfleet.until import _ci_attested, run
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

ROW = {"id": "GRPH-1", "branch": "gb/x"}
HEAD = "abcdef1234567890"


def _verdict(monkeypatch, state, head=HEAD, job=""):
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: (state, head, job))


def _events(monkeypatch):
    seen = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append((ev, kw)))
    return seen


class _Planner:
    def __init__(self, refuse: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.refuse = refuse

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        if self.refuse:
            raise NotPermitted("update_item refused")
        return {}


# --- the split --------------------------------------------------------------------------


def test_pending_ci_holds_the_spawn_and_logs_the_commit(monkeypatch):
    _verdict(monkeypatch, "pending")
    seen = _events(monkeypatch)
    logged: set = set()
    assert _ci_attested([ROW], Path("."), logged) == ([], [ROW], [])
    assert _ci_attested([ROW], Path("."), logged) == ([], [ROW], [])
    assert [e for e, _ in seen] == ["review_waits_on_ci"]  # once per head
    assert seen[0][1]["commit"] == HEAD


def test_a_rate_limited_gh_on_the_host_does_not_reach_the_split(monkeypatch):
    """GRPH-2831: the PR read behind a pending row is pinned in `conftest.py`, so a spent
    GitHub budget on the runner adds no `wait` event here. Sabotage: drop
    `no_asking_the_real_forge_about_a_pr` and this fails on the `gh` call and the event."""
    asked = []

    def spent(argv, *a, **k):
        asked.append(argv)
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="GraphQL: API rate limit already exceeded for user ID 1.")

    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose.subprocess, "run", spent)
    _verdict(monkeypatch, "pending")
    seen = _events(monkeypatch)
    assert _ci_attested([ROW], Path("."), set()) == ([], [ROW], [])
    # A local `git` read of the branch tip (GRPH-3623) spends no GitHub budget.
    assert [argv for argv in asked if argv[0] != "git"] == []
    assert [e for e, _ in seen] == ["review_waits_on_ci"]


def test_green_ci_spawns(monkeypatch):
    _verdict(monkeypatch, "green")
    seen = _events(monkeypatch)
    assert _ci_attested([ROW], Path("."), set()) == ([ROW], [], [])
    assert seen == []


def test_red_ci_bounces_the_item_to_its_author(monkeypatch):
    _verdict(monkeypatch, "red", job="fleet-tests")
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *a: "FAILED tests/test_x.py::test_y")
    seen = _events(monkeypatch)
    planner = _Planner()
    got = _ci_attested([ROW], Path("."), set(), planner=planner, agent_id="GRPH-P1")
    assert got == ([], [], [ROW])  # not spawnable
    assert "review_ci_red_bounced" in [e for e, _ in seen]
    assert not any(args.get("status") == "blocked" for _, args in planner.calls)
    (tool, args), = [c for c in planner.calls if c[0] == "bounce"]
    assert args["id"] == "GRPH-1" and args["agent_id"] == "GRPH-P1"
    assert "fleet-tests" in args["reason"] and "test_y" in args["reason"]
    assert args["reason"].startswith(until.CI_RED_BOUNCE)


def test_a_second_red_head_reopens_claimable(monkeypatch):
    """A later red head is not bounced again and is not parked blocked.

    GRPH-1471: `status=blocked` with a prose blocker is not claimable, so the drain
    exits idle and the item sits until a person moves it. Reopen to `next` instead.
    """
    _verdict(monkeypatch, "red", job="fleet-tests")
    _events(monkeypatch)
    planner = _Planner()
    row = {**ROW, "bounce_reason": f"{until.CI_RED_BOUNCE} CI red at old"}
    got = _ci_attested([row], Path("."), set(), planner=planner, agent_id="GRPH-P1")
    assert got == ([], [], [row])
    assert not any(tool == "bounce" for tool, _ in planner.calls)
    # One write; the read is the head's rerun record (GRPH-3209).
    (tool, args), = [c for c in planner.calls if c[0] != "get_item_details"]
    assert tool == "update_item" and args["status"] == "next" and args["blocker"] == ""
    note = args["evidence"][0]["detail"]
    assert "fleet-tests" in note and HEAD[:12] in note


def test_a_refused_bounce_falls_back_to_a_reviewer(monkeypatch):
    _verdict(monkeypatch, "red", job="fleet-tests")
    seen = _events(monkeypatch)
    got = _ci_attested([{**ROW, "bounce_reason": ""}], Path("."), set(),
                       planner=_Planner(refuse=True))
    assert got == ([{**ROW, "bounce_reason": ""}], [], [])
    assert "review_ci_red_unrecorded" in [e for e, _ in seen]


def test_unknown_ci_does_not_wedge_the_queue(monkeypatch):
    _verdict(monkeypatch, "unknown", head="")
    assert _ci_attested([ROW], Path("."), set()) == ([ROW], [], [])


# --- reading the rollup -------------------------------------------------------------------


def _gh_answers(monkeypatch, payload: dict):
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose, "_gh", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout=json.dumps(payload), stderr=""))


def test_a_pr_with_no_checks_is_unknown_not_pending(monkeypatch):
    _gh_answers(monkeypatch, {"headRefOid": HEAD, "statusCheckRollup": []})
    assert propose.ci_rollup(Path("."), "gb/x")[0] == "unknown"
    assert propose.ci_green(Path("."), "gb/x", HEAD) is False  # still fails closed


def test_the_rollup_reads_pending_green_and_red(monkeypatch):
    _gh_answers(monkeypatch, {"headRefOid": HEAD, "statusCheckRollup": [
        {"name": "a", "conclusion": "SUCCESS"}, {"name": "b", "status": "IN_PROGRESS"}]})
    assert propose.ci_rollup(Path("."), "gb/x") == ("pending", HEAD, "")
    _gh_answers(monkeypatch, {"headRefOid": HEAD, "statusCheckRollup": [
        {"name": "a", "conclusion": "SUCCESS"}, {"context": "lint", "state": "SKIPPED"}]})
    assert propose.ci_rollup(Path("."), "gb/x") == ("green", HEAD, "")
    assert propose.ci_green(Path("."), "gb/x", HEAD) is True
    assert propose.ci_green(Path("."), "gb/x", "other") is False
    _gh_answers(monkeypatch, {"headRefOid": HEAD, "statusCheckRollup": [
        {"name": "a", "conclusion": "SUCCESS"}, {"name": "fleet-tests", "conclusion": "FAILURE"}]})
    assert propose.ci_rollup(Path("."), "gb/x") == ("red", HEAD, "fleet-tests")


# --- the loop -----------------------------------------------------------------------------

REVIEW = [{"id": "GRPH-9", "status": "review", "branch": "gb/p-9",
           "claimed_by": "GRPH-A1", "review_claimed_by": ""}]


def test_the_loop_polls_through_pending_ci_then_spawns_on_green(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The motivating case: the only item left, CI still running after a bounce fix, nothing
    live. Before the fix the drain ended `review-unsigned` without waiting."""
    order: list[str] = []
    answers = iter(["pending"] * 4)

    def verdict(*_a):
        state_ = next(answers, "green")
        order.append(f"ci:{state_}")
        return state_, HEAD, ""

    monkeypatch.setattr(until_merge, "ci_verdict", verdict)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=REVIEW,
                                   on_mint=lambda role: order.append("mint"))
    sleeps: list = []
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=sleeps.append, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    first_mint = order.index("mint")
    assert order[:first_mint] == ["ci:pending"] * 4 + ["ci:green"], order
    assert len(sleeps) >= 4  # it waited, rather than exiting
    # The spawned children never sign, so the run still ends unsigned — after spawning.
    assert result.reason == "review-unsigned"
    assert result.spawned >= 1


def test_the_loop_bounces_a_red_row_and_spawns_no_reviewer(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", HEAD, "fleet-tests"))
    workspace = tmp_path / "ws"
    roles: list[str] = []
    calls: list[str] = []
    planner, supervisor = _clients(workspace, review=REVIEW, minted_roles=roles, calls=calls)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert roles == []
    assert "bounce" in calls
    assert result.spawned == 0
    assert result.reason != "review-unsigned"
