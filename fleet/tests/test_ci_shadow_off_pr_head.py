"""GRPH-2953: the fleet-only shadow job leaves the fleet's reading of a PR head unchanged.

`.github/workflows/ci.yml` runs an advisory job, `fleet-shadow`, that compares a cheaper
test selection with the full suites. It starts after the suites it is compared with. The
fleet reads a pull request head through `propose.ci_rollup` (review start, `ci_green`) and
`propose._checks_still_running` (merge), and neither has a notion of an advisory job. So the
job runs on trunk pushes only: on a pull request its `if` is false and the forge reports the
check SKIPPED as soon as the suites finish. `backend/tests/test_ci_shape.py` pins that
condition in the workflow; this file pins what the fleet reads for it.

Sabotage: take `SKIPPED` out of `propose._PASSING` and
`test_a_skipped_shadow_reads_exactly_as_no_shadow_job` fails. Give `ci_rollup` a list of
advisory names to ignore and `test_any_other_shadow_state_would_change_the_reading` fails,
which is the signal that the trunk-only condition is no longer the only thing keeping the
experiment off a head's verdict and both files can be revisited together.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
SHADOW = "Fleet-only shadow selection (advisory)"
HEAD = "abcdef1234567890"


def _check(name: str, status: str, conclusion: str = "") -> dict:
    return {"__typename": "CheckRun", "name": name, "workflowName": "CI", "status": status,
            "conclusion": conclusion, "detailsUrl": "https://github.com/o/r/actions/runs/1/job/2"}


# A fleet-touching PR head after its suites and its gate passed.
GREEN = [_check("What changed", "COMPLETED", "SUCCESS"),
         _check("Fleet supervisor tests", "COMPLETED", "SUCCESS"),
         _check("Frontend tests + typecheck + build", "COMPLETED", "SKIPPED"),
         _check("CI", "COMPLETED", "SUCCESS")]
# The same head while the gate is still posting: what a merge attempt sees as BLOCKED.
GATE_RUNNING = GREEN[:-1] + [_check("CI", "IN_PROGRESS")]


def _reading(monkeypatch, rollup: list[dict]) -> tuple:
    """Everything the fleet derives from one head's rollup: verdict, green, still-running."""
    def fake(repo, *args, **kw):
        if args[:2] == ("pr", "view"):
            body = json.dumps({"headRefOid": HEAD, "baseRefName": "main",
                               "statusCheckRollup": rollup})
            return subprocess.CompletedProcess(args, 0, body, "")
        return subprocess.CompletedProcess(args, 0, "[]", "")

    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose, "_gh", fake)
    return (propose.ci_rollup(Path("."), "gb/x"), propose.ci_green(Path("."), "gb/x", HEAD),
            propose._checks_still_running({"statusCheckRollup": rollup}))


def test_the_workflow_still_names_the_job_this_file_reads():
    """A rename would leave every case below asserting about a check that no longer exists."""
    assert f"    name: {SHADOW}\n" in WORKFLOW.read_text(encoding="utf-8")


@pytest.mark.parametrize("without", [GREEN, GATE_RUNNING], ids=["green", "gate-running"])
def test_a_skipped_shadow_reads_exactly_as_no_shadow_job(monkeypatch, without):
    """On a pull request the job's `if` is false, so SKIPPED is the only state it has there."""
    expected = _reading(monkeypatch, without)
    assert _reading(monkeypatch, [*without, _check(SHADOW, "COMPLETED", "SKIPPED")]) == expected
    if without is GREEN:
        assert expected == (("green", HEAD, ""), True, False)


@pytest.mark.parametrize("status, conclusion, state", [
    ("QUEUED", "", "pending"),
    ("IN_PROGRESS", "", "pending"),
    ("COMPLETED", "FAILURE", "red"),
    ("COMPLETED", "TIMED_OUT", "red"),
    ("COMPLETED", "CANCELLED", "red"),
])
def test_any_other_shadow_state_would_change_the_reading(monkeypatch, status, conclusion, state):
    """Why the job may never run on a pull request head: the rollup counts every Actions job.

    Queued or running holds review and merge behind the experiment; failed, timed out or
    cancelled returns the item for it. None of these can occur while the job is trunk-only.
    """
    (got, head, job), green, _ = _reading(monkeypatch, [*GREEN, _check(SHADOW, status, conclusion)])
    assert (got, head, green) == (state, HEAD, False)
    if state == "red":
        assert job == SHADOW
