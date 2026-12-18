"""GRPH-2606: an old gh that does not know `--allow-escape-sequences` still names failing tests.

The box runs Ubuntu's gh 2.46, which answers `gh api ... --allow-escape-sequences` with
"unknown flag" (the flag arrived in v2.97.0). `read_job_log` then reads the log again without
the flag; that gh prints the escapes raw and `_ANSI` strips them before the FAILED-line parse.

Sabotage: drop the retry in `until_merge.read_job_log` and
`test_old_gh_bounce_note_names_the_failed_test` fails: the note says the log could not be read
(gh api: unknown flag) and does not name tests/x.py::test_y.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gbfleet import propose, until
from gbfleet import until_merge

HEAD = "abcdef1234567890"
UNKNOWN_FLAG = (
    "unknown flag: --allow-escape-sequences\n\n"
    "Usage:  gh api <endpoint> [flags]\n"
)
LOG = (
    "2026-12-17T10:00:00.0000000Z \x1b[31mFAILED\x1b[0m tests/x.py::test_y"
    " - \x1b[1;31mNameError\x1b[0m\n"
    "\x1b[32m===== 1 failed, 3 passed in 1.2s =====\x1b[0m\n"
)
ROW = {"id": "GRPH-2606", "branch": "gb/x", "bounce_reason": ""}


def _cp(out="", rc=0, err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def _forge(monkeypatch, *, old_gh: bool):
    rollup = {"statusCheckRollup": [
        {"name": "fleet", "conclusion": "FAILURE", "detailsUrl": "https://g/runs/9/job/77"},
    ]}
    calls = []

    def fake(repo, *args, **kw):
        calls.append(args)
        if args and args[0] == "pr":
            return _cp(json.dumps(rollup))
        if old_gh and "--allow-escape-sequences" in args:
            return _cp(rc=1, err=UNKNOWN_FLAG)
        return _cp(LOG)

    monkeypatch.setattr(propose, "_gh", fake)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", HEAD, "fleet"))
    monkeypatch.setattr(until.observe, "emit", lambda *a, **k: None)
    return calls


class _Planner:
    def __init__(self):
        self.calls = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}


def _note(monkeypatch, *, old_gh: bool):
    calls = _forge(monkeypatch, old_gh=old_gh)
    planner = _Planner()
    ready, waiting, blocked = until._ci_attested(
        [ROW], Path("."), set(), planner=planner, agent_id="GRPH-A1")
    assert (ready, waiting, blocked) == ([], [], [ROW])
    note = next(args["reason"] for tool, args in planner.calls if tool == "bounce")
    log_calls = [a for a in calls if a and a[0] == "api" and "/logs" in str(a[1])]
    return note, log_calls


def test_old_gh_bounce_note_names_the_failed_test(monkeypatch):
    note, log_calls = _note(monkeypatch, old_gh=True)
    assert "tests/x.py::test_y" in note
    assert "NameError" in note
    assert "\x1b" not in note
    assert "could not be read" not in note
    assert "unknown flag" not in note
    # Each of the two reads (transport-flake check, failing-test summary) tries the flag,
    # is refused, and reads again without it.
    assert [("--allow-escape-sequences" in a) for a in log_calls] == [True, False, True, False]


def test_current_gh_call_is_unchanged(monkeypatch):
    note, log_calls = _note(monkeypatch, old_gh=False)
    assert "tests/x.py::test_y" in note
    assert log_calls == [
        ("api", "repos/{owner}/{repo}/actions/jobs/77/logs", "--allow-escape-sequences"),
    ] * 2


def test_another_gh_error_is_not_retried(monkeypatch):
    def fake(repo, *args, **kw):
        fake.calls.append(args)
        return _cp(rc=1, err="HTTP 404: Not Found")
    fake.calls = []
    monkeypatch.setattr(propose, "_gh", fake)
    got = until_merge.read_job_log(Path("."), "77")
    assert got.returncode == 1 and len(fake.calls) == 1
