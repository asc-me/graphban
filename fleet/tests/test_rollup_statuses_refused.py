"""GRPH-3382: a refused commit-status read leaves the check-runs standing, and says so."""
from __future__ import annotations

import json
import subprocess

import pytest

from gbfleet import github_pulls


def _run_factory(status_answer):
    def run(repo, *argv, timeout=60.0):
        endpoint = argv[-1]  # after `api --include --method GET` and any If-None-Match
        if endpoint.endswith("/check-runs?per_page=100"):
            body = {"check_runs": [{"name": "CI", "status": "completed",
                                    "conclusion": "success", "html_url": "u"}]}
            return subprocess.CompletedProcess(["gh"], 0, json.dumps(body), "")
        if endpoint.endswith("/status?per_page=100"):
            return status_answer
        raise AssertionError(endpoint)
    return run


def _roll(answer, tmp_path):
    github_pulls._reuse.clear()
    return github_pulls._rollup(tmp_path, "abc", _run_factory(answer), 5.0)


@pytest.mark.parametrize("bad_endpoint", ["check-runs", "status"])
def test_missing_rest_lists_do_not_look_like_an_empty_rollup(tmp_path, bad_endpoint):
    def run(repo, *args, timeout):
        endpoint = args[-1].split("?")[0].rsplit("/", 1)[-1]
        name = "check_runs" if endpoint == "check-runs" else "statuses"
        data = {} if endpoint == bad_endpoint else {name: []}
        return subprocess.CompletedProcess([], 0, json.dumps(data), "")

    github_pulls.clear()
    checks, error, _ = github_pulls._rollup(tmp_path, "abc", run, 5.0)
    assert checks is None and error.returncode != 0


def test_a_refused_status_read_keeps_the_check_runs(tmp_path):
    refused = subprocess.CompletedProcess(["gh"], 1, "", "gh: Resource not accessible (HTTP 403)")
    kept, _, unread = _roll(refused, tmp_path)
    assert unread is True
    assert [c["name"] for c in kept] == ["CI"]


def test_a_rate_limited_status_read_still_fails_the_read(tmp_path):
    limited = subprocess.CompletedProcess(
        ["gh"], 1, "", "gh: API rate limit exceeded for user (HTTP 403)")
    kept, _, unread = _roll(limited, tmp_path)
    assert kept is None and unread is False


def test_a_required_status_only_check_stays_missing_from_the_rollup(tmp_path):
    """The name is absent from the rollup. The hold is ci_rollup staying pending:
    test_a_missing_required_status_is_not_merge_ready."""
    refused = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403")
    kept, _, _ = _roll(refused, tmp_path)
    assert "ci/external-status" not in {c.get("name") or c.get("context") for c in kept}
