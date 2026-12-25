"""GRPH-3025: clean scans + a failed attestation write is not a branch defect.

Sabotage: make `_take_attestation_failure` return False and
`test_attestation_write_failure_reruns_and_never_bounces` fails — the item is bounced.
"""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

from gbfleet import propose, until, until_merge
from gbfleet.client import ServerUnreachable

ROW = {"id": "GRPH-1", "branch": "gb/x"}
HEAD = "abcdef1234567890"
#: The Actions job log's form: the `::error title=...::` command is rendered as `##[error]` and
#: its title is not in the log. The message is the step's own, so a rewording there fails here.
STAMP = "2026-12-25T09:14:02.1234567Z "


def _log(*, scans_passed: bool) -> str:
    exc = urllib.error.HTTPError("https://box", 502, "Bad Gateway", None, None)
    message = _scan_ci()._attest_error("GRPH-1", exc, scans_passed=scans_passed)
    return (f"{STAMP}pip-audit fleet/ done\n{STAMP}##[error]{message}\n"
            f"{STAMP}##[error]Process completed with exit code 1.\n")


def _scan_ci():
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        return importlib.import_module("scan_ci")
    finally:
        sys.path.remove(str(scripts))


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


def _read(planner, logged):
    return until._ci_attested([ROW], Path("."), logged, planner=planner, agent_id="P")


def test_the_log_is_the_line_actions_printed():
    """The line quoted in GRPH-2942's bounce note, from PR 3863's Security scans job."""
    assert ("##[error]GRPH-1: scans were clean; the attestation write to the box answered HTTP "
            "502 after 3 attempts (HTTPError: HTTP Error 502: Bad Gateway). This is not a scan "
            "finding.") in _log(scans_passed=True)


def test_attestation_write_failure_reruns_and_never_bounces(monkeypatch):
    calls = _forge(monkeypatch, _log(scans_passed=True))
    planner = _Planner()
    logged: set = set()
    for _ in range(until_merge.ATTEST_RERUN_LIMIT + 2):
        assert _read(planner, logged) == ([], [ROW], [])
    reruns = [a for a in calls if a[:2] == ("run", "rerun")]
    assert len(reruns) == until_merge.ATTEST_RERUN_LIMIT
    # The only write is one note per head, and it leaves status and blocker alone.
    [(tool, args)] = planner.calls
    assert tool == "update_item" and set(args) == {"id", "agent_id", "evidence"}
    [note] = args["evidence"]
    assert note["kind"] == "note" and HEAD[:12] in note["detail"]
    assert "attestation-write failure, not a scan finding" in note["detail"]


def test_a_refused_note_is_written_on_the_next_read(monkeypatch):
    _forge(monkeypatch, _log(scans_passed=True))

    class Refuses(_Planner):
        def call(self, tool, /, **args):
            super().call(tool, **args)
            if len(self.calls) == 1:
                raise ServerUnreachable("HTTP 502")
            return {}

    planner = Refuses()
    logged: set = set()
    for _ in range(3):
        assert _read(planner, logged) == ([], [ROW], [])
    assert [tool for tool, _ in planner.calls] == ["update_item"] * 2


def test_a_failed_write_after_a_finding_is_not_read_as_clean(monkeypatch):
    """The step says "not a scan finding" here too, and exits before it names the finding.

    Sabotage: drop `scans were clean;` from `_ATTEST_WRITE_FAILURE` and this is held forever.
    """
    log = _log(scans_passed=False)
    assert "This is not a scan finding" in log
    _forge(monkeypatch, log)
    planner = _Planner()
    logged: set = set()
    _read(planner, logged)  # GRPH-1501: one rerun for the transport error
    assert _read(planner, logged)[2] == [ROW]
    assert "bounce" in [tool for tool, _ in planner.calls]
    assert "attestation-write failure" not in json.dumps(planner.calls)


def test_a_real_failure_with_other_text_still_bounces(monkeypatch):
    _forge(monkeypatch, "::error title=scans_clean failed::bandit found 2 issues\n")
    planner = _Planner()
    _, _, blocked = until._ci_attested([ROW], Path("."), set(), planner=planner, agent_id="P")
    assert blocked == [ROW]


# GRPH-3028. Two transport-flake jobs in one run: GitHub takes the first rerun and refuses the
# second while the run is in progress.
# Sabotage: drop the pending marker in `_rerun_transport_flake` and the second read bounces.
FLAKE = "Connection reset by peer\n"


def _two_job_forge(monkeypatch, *, refuse_while_running, events):
    state = {"running": False, "red": ["77", "78"]}
    calls = []

    def fake(repo, *args, **kw):
        calls.append(args)
        if args[0] == "pr":
            rollup = [{"name": f"j{j}", "conclusion": "FAILURE",
                       "detailsUrl": f"https://github.com/o/r/actions/runs/9/job/{j}"}
                      for j in state["red"]]
            return _cp(json.dumps({"statusCheckRollup": rollup}))
        if args[0] == "api":
            return _cp(FLAKE)
        if args[:2] == ("run", "rerun"):
            if state["running"] and refuse_while_running:
                return _cp(rc=1, err="This workflow is already running\n")
            state["running"] = True
            return _cp()
        return _cp()

    monkeypatch.setattr(propose, "_gh", fake)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", HEAD, "j77"))
    monkeypatch.setattr(until.observe, "emit", lambda name, **k: events.append((name, k)))
    return state, calls


def test_a_refused_second_flake_rerun_waits_then_reruns(monkeypatch):
    events: list = []
    state, calls = _two_job_forge(monkeypatch, refuse_while_running=True, events=events)
    planner = _Planner()
    logged: set = set()
    assert _read(planner, logged) == ([], [ROW], [])
    assert [e[0] for e in events].count("review_ci_flake_rerun_refused") == 1
    refused = next(k for n, k in events if n == "review_ci_flake_rerun_refused")
    assert "This workflow is already running" in refused["detail"]
    # Job 77 is running again; 78 still reads red. Not bounced.
    state["red"] = ["78"]
    assert _read(planner, logged) == ([], [ROW], [])
    assert "review_ci_red_bounced" not in [e[0] for e in events]
    # The run finished; GitHub takes 78 now.
    state["running"] = False
    assert _read(planner, logged) == ([], [ROW], [])
    assert [a for a in calls if a[:2] == ("run", "rerun")][-1][-1] == "78"
    # 77 taken and red again at the same head is a real red: not rerun, falls to the bounce.
    state["red"] = ["77"]
    assert _read(planner, logged)[1] == []
