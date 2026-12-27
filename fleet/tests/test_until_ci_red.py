"""GRPH-2471: a red frontend job's bounce note names its vitest and tsc failures.

Sabotage: drop `_VITEST_FAIL` matching in `_vitest_and_tsc_from_log` and
`test_vitest_fail_names_file_test_and_assertion` fails; drop `_TSC_ERROR` and
`test_tsc_error_names_file_line_and_code` fails.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose, tiers, until, until_merge

# The "Frontend tests + typecheck + build" job log from gb/wave-224 at 1fbc9077, ANSI included.
VITEST_LOG = (
    "2026-12-13T09:12:01.0000000Z \x1b[31m\u23af\u23af\u23af\u23af Failed Tests 1 \u23af\u23af\u23af\u23af\x1b[39m\n"
    "2026-12-13T09:12:01.0000000Z \n"
    "2026-12-13T09:12:01.0000000Z \x1b[41m\x1b[1m FAIL \x1b[22m\x1b[49m "
    "src/__tests__/type-scale-consumers.test.ts\x1b[2m > \x1b[22mthe type scale has consumers"
    "\x1b[2m > \x1b[22mno component sets a roled size as an arbitrary value\n"
    "2026-12-13T09:12:01.0000000Z \x1b[31m\x1b[1mAssertionError\x1b[22m: expected [ "
    "'text-[11px] in 1 file(s)' ] to deeply equal []\x1b[39m\n"
    "2026-12-13T09:12:01.0000000Z \n"
    "2026-12-13T09:12:01.0000000Z \x1b[32m- Expected\x1b[39m\n"
    "2026-12-13T09:12:02.0000000Z \x1b[2m      Tests \x1b[22m \x1b[1m\x1b[31m1 failed\x1b[39m"
    "\x1b[22m\x1b[2m | \x1b[22m\x1b[1m\x1b[32m412 passed\x1b[39m\x1b[22m\x1b[90m (413)\x1b[39m\n"
    "2026-12-13T09:12:02.0000000Z ##[error]Process completed with exit code 1.\n"
)

TSC_LOG = (
    "2026-12-13T09:10:00.0000000Z > tsc --noEmit\n"
    "2026-12-13T09:10:04.0000000Z src/views/Harness.tsx(41,7): error TS2322: "
    "Type 'string' is not assignable to type 'number'.\n"
    "2026-12-13T09:10:04.0000000Z \x1b[96msrc/api.ts\x1b[0m:\x1b[93m12\x1b[0m:\x1b[93m3\x1b[0m - "
    "\x1b[91merror\x1b[0m\x1b[90m TS2304: \x1b[0mCannot find name 'foo'.\n"
)

PYTEST_LOG = (
    "2026-11-09T10:00:00.0000000Z \x1b[31mFAILED\x1b[0m tests/x.py::t1 - AssertionError: one\n"
    "2026-11-09T10:00:01.0000000Z ERROR tests/y.py::t2 - TimeoutError\n"
    "2026-11-09T10:00:02.0000000Z ===== 1 failed, 1 error, 40 passed in 3.2s =====\n"
)


def _forge(monkeypatch, log: str):
    rollup = {"statusCheckRollup": [
        {"name": "Frontend tests + typecheck + build", "conclusion": "FAILURE",
         "detailsUrl": "https://g/runs/9/job/77"},
    ]}

    def fake(repo, *args, **kw):
        if args[0] == "pr":
            return subprocess.CompletedProcess([], 0, json.dumps(rollup), "")
        return subprocess.CompletedProcess([], 0, log, "")

    monkeypatch.setattr(propose, "_gh", fake)


def test_vitest_fail_names_file_test_and_assertion(monkeypatch):
    _forge(monkeypatch, VITEST_LOG)
    out = until.failed_test_summary(Path("."), "gb/wave-224")
    assert "src/__tests__/type-scale-consumers.test.ts" in out
    assert "no component sets a roled size as an arbitrary value" in out
    assert ("AssertionError: expected [ 'text-[11px] in 1 file(s)' ] to deeply equal []"
            in out)
    assert "vitest: 1 failed | 412 passed (413)" in out
    assert "\x1b" not in out
    assert "no pytest FAILED or ERROR lines" not in out


def test_vitest_fail_line_carries_its_own_assertion():
    out = until._failed_tests_from_log(VITEST_LOG).splitlines()
    assert out[0] == (
        "FAIL src/__tests__/type-scale-consumers.test.ts > the type scale has consumers > "
        "no component sets a roled size as an arbitrary value - AssertionError: expected "
        "[ 'text-[11px] in 1 file(s)' ] to deeply equal []")


def test_tsc_error_names_file_line_and_code(monkeypatch):
    _forge(monkeypatch, TSC_LOG)
    out = until.failed_test_summary(Path("."), "gb/x")
    assert ("src/views/Harness.tsx:41 error TS2322: Type 'string' is not assignable to type "
            "'number'.") in out
    assert "src/api.ts:12 error TS2304: Cannot find name 'foo'." in out
    assert "no pytest FAILED or ERROR lines" not in out


def test_pytest_reading_is_unchanged():
    assert until._failed_tests_from_log(PYTEST_LOG).splitlines() == [
        "FAILED tests/x.py::t1 - AssertionError: one",
        "ERROR tests/y.py::t2 - TimeoutError",
        "1 failed, 1 error, 40 passed in 3.2s",
    ]


def test_fallback_names_the_formats_it_looked_for(monkeypatch):
    _forge(monkeypatch, "2026-12-13T09:10:00.0000000Z build ok\n##[error]exit code 2\n")
    out = until.failed_test_summary(Path("."), "gb/x")
    assert "no pytest FAILED or ERROR lines found" in out
    assert "vitest FAIL" in out and "tsc `error TS`" in out


# ---- GRPH-3210: the mark the server counts towards the next tier up ------------------------

HEAD = "abcdef0123456789abcdef0123456789abcdef01"
MARK = "[gbfleet red head abcdef012345 names a failing test]"
STAMP = "2026-11-09T10:00:00.0000000Z "
KILLED = STAMP + "##[error]The operation was canceled.\n"
STEP_LIMIT = STAMP + "##[error]The action 'Run tests' has timed out after 20 minutes.\n"


class _Planner:
    def __init__(self):
        self.calls = []

    def call(self, tool, **args):
        self.calls.append((tool, args))
        return {}


def _returned(monkeypatch, log: str, bounce_reason: str = "") -> str:
    """The text `_return_or_block_ci_red` wrote for a red head whose job log is `log`."""
    _forge(monkeypatch, log)
    planner = _Planner()
    row = {"id": "GRPH-1", "bounce_reason": bounce_reason}
    assert until_merge._return_or_block_ci_red(planner, row, HEAD, "suite", "P",
                                               repo=Path("."), branch="gb/x")
    (tool, args), = planner.calls
    assert tool == ("update_item" if bounce_reason else "bounce")
    return args["evidence"][0]["detail"] if bounce_reason else args["reason"]


@pytest.mark.parametrize("standing", ["", f"{until_merge.CI_RED_BOUNCE} CI red at old"],
                         ids=["first red bounces", "second red reopens"])
@pytest.mark.parametrize("log", [PYTEST_LOG, VITEST_LOG], ids=["pytest", "vitest"])
def test_a_red_that_names_a_failing_test_marks_its_head(monkeypatch, standing, log):
    assert MARK in _returned(monkeypatch, log, standing).split("\n", 1)[0]


@pytest.mark.parametrize("standing", ["", f"{until_merge.CI_RED_BOUNCE} CI red at old"],
                         ids=["first red bounces", "second red reopens"])
@pytest.mark.parametrize("log", [
    KILLED, PYTEST_LOG + KILLED, PYTEST_LOG + STEP_LIMIT, TSC_LOG,
    STAMP + "===== 1 failed, 40 passed in 3.2s =====\n", STAMP + "scan refused\n",
], ids=["killed", "killed after a failure", "step time limit", "tsc", "tally only", "no test"])
def test_a_red_that_names_no_failing_test_is_not_marked(monkeypatch, standing, log):
    assert "gbfleet red head" not in _returned(monkeypatch, log, standing)


def test_a_third_party_check_names_no_test(monkeypatch):
    """A required check that is not one of the repo's jobs has no job log to read."""
    rollup = {"statusCheckRollup": [{"context": "Preview", "state": "FAILURE",
                                     "targetUrl": "https://vendor.example/deploy/1"}]}
    monkeypatch.setattr(propose, "_gh", lambda repo, *a, **k: subprocess.CompletedProcess(
        [], 0, json.dumps(rollup), ""))
    named: list[str] = []
    until.failed_test_summary(Path("."), "gb/x", named)
    assert named == []


def test_the_server_reads_the_mark_this_writes():
    """The two sides share no code, so the server's own pattern is read from its source."""
    source = (Path(__file__).resolve().parents[2] / "backend" / "app" / "services"
              / "delegation.py").read_text(encoding="utf-8")
    pattern = re.search(r'^RED_HEAD_MARK = re\.compile\(r"(.+)"\)$', source, re.M).group(1)
    note = until_merge.ci_red_reopen_note(HEAD, "suite", "T", named=True)
    assert re.findall(pattern, note.split("\n", 1)[0]) == [HEAD[:12]]
    prefix = re.search(r'^RED_HOLD_NOTE = "(.+)"$', source, re.M).group(1)
    assert note.startswith(prefix)


@pytest.mark.parametrize("request_, lanes, want", [
    ("cheap", None, ("cheap", "request")),
    (None, tiers.LaneTiers(lanes={"backend": "cheap"}), ("cheap", "lane_preference backend=cheap")),
    (None, None, ("frontier", "red_ci")),
], ids=["--request", "lane preference", "nothing pinned"])
def test_a_tier_pinned_on_the_drain_outranks_the_red_ci_raise(request_, lanes, want):
    brief = {"tier": {"value": "frontier", "basis": "red_ci", "red_heads": ["a", "b"]}}
    assert tiers.choose_tier(brief, "backend", request_, lanes) == want
