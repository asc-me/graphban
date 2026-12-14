"""GRPH-2471: a red frontend job's bounce note names its vitest and tsc failures.

Sabotage: drop `_VITEST_FAIL` matching in `_vitest_and_tsc_from_log` and
`test_vitest_fail_names_file_test_and_assertion` fails; drop `_TSC_ERROR` and
`test_tsc_error_names_file_line_and_code` fails.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gbfleet import propose, until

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
