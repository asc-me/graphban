"""GRPH-3025: clean scans + a failed attestation write is not a branch defect.

Sabotage: make `_take_attestation_failure` return False and
`test_attestation_write_failure_reruns_and_never_bounces` fails — the item is bounced.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gbfleet import propose, until, until_merge

ROW = {"id": "GRPH-1", "branch": "gb/x"}
HEAD = "abcdef1234567890"
LOG = (
    "npm audit clean\n"
    "::error title=scans_clean attestation failed::GRPH-1: scans were clean; the attestation "
    "write to the box answered HTTP 502 after 3 attempts (HTTPError: HTTP Error 502: Bad "
    "Gateway). This is not a scan finding.\n"
)


def _cp(out="", rc=0, err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def _forge(monkeypatch, log):
    rollup = {"statusCheckRollup": [
        {"name": "Security scans", "conclusion": "FAILURE",
         "detailsUrl": "https://github.com/o/r/actions/runs/9/job/77"}]}
    calls = []

    def fake(repo, *args, **kw):
        calls.append(args)
        if args[0] == "pr":
            return _cp(json.dumps(rollup))
        if args[0] == "api":
            return _cp(log)
        return _cp()

    monkeypatch.setattr(propose, "_gh", fake)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", HEAD, "Security scans"))
    monkeypatch.setattr(until.observe, "emit", lambda *a, **k: None)
    return calls


class _Planner:
    def __init__(self):
        self.calls = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}


def test_attestation_write_failure_reruns_and_never_bounces(monkeypatch):
    calls = _forge(monkeypatch, LOG)
    planner = _Planner()
    logged: set = set()
    for _ in range(until_merge.ATTEST_RERUN_LIMIT + 2):
        ready, waiting, blocked = until._ci_attested(
            [ROW], Path("."), logged, planner=planner, agent_id="P")
        assert (ready, waiting, blocked) == ([], [ROW], [])
    assert not [c for c in planner.calls if c[0] == "bounce"]
    reruns = [a for a in calls if a[:2] == ("run", "rerun")]
    assert len(reruns) >= until_merge.ATTEST_RERUN_LIMIT


def test_a_real_failure_with_other_text_still_bounces(monkeypatch):
    _forge(monkeypatch, "::error title=scans_clean failed::bandit found 2 issues\n")
    planner = _Planner()
    _, _, blocked = until._ci_attested([ROW], Path("."), set(), planner=planner, agent_id="P")
    assert blocked == [ROW]
