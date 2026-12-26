"""GRPH-1458 / GRPH-1471: red review CI names failing tests and leaves a claimable ticket.

Sabotage: drop the `propose._gh(repo, "api", ...)` log fetch in `failed_test_summary` and
`test_review_ci_reopen_note_names_both_failing_tests` fail; set `status=blocked` in `_block_ci_red` and
`test_red_ci_does_not_park_blocked_without_a_ticket` fails.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose, until, until_merge
from gbfleet.until import _block_ci_red, ci_red_blocker, failed_test_summary

HEAD = "abcdef1234567890"
LOG = (
    "2026-11-09T10:00:00.0000000Z \x1b[31mFAILED\x1b[0m tests/x.py::t1 - AssertionError: one\n"
    "2026-11-09T10:00:01.0000000Z FAILED tests/y.py::t2 - ResumeFailed: Committer identity unknown\n"
    "2026-11-09T10:00:02.0000000Z ===== 2 failed, 40 passed in 3.2s =====\n"
)


def _cp(out="", rc=0, err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def _forge(monkeypatch, log: str | None, api_err: str = "HTTP 403"):
    rollup = {"statusCheckRollup": [
        {"name": "ok", "conclusion": "SUCCESS", "detailsUrl": "https://g/runs/1/job/1"},
        {"name": "fleet", "conclusion": "FAILURE", "detailsUrl": "https://g/runs/9/job/77"},
    ]}
    calls = []

    def fake(repo, *args, **kw):
        calls.append(args)
        if args[0] == "pr":
            return _cp(json.dumps(rollup))
        if log is None:
            return _cp(rc=1, err=api_err)
        return _cp(log)

    monkeypatch.setattr(propose, "_gh", fake)
    return calls


class _Planner:
    def __init__(self):
        self.calls = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}


def test_review_ci_reopen_note_names_both_failing_tests(monkeypatch):
    calls = _forge(monkeypatch, LOG)
    planner = _Planner()
    assert _block_ci_red(planner, "GRPH-1", HEAD, "fleet", "", repo=Path("."), branch="gb/x")
    args = planner.calls[0][1]
    assert args["status"] == "next" and args["blocker"] == ""
    note = args["evidence"][0]["detail"]
    assert "tests/x.py::t1 - AssertionError: one" in note
    assert "tests/y.py::t2 - ResumeFailed: Committer identity unknown" in note
    assert "2 failed, 40 passed" in note
    assert "\x1b" not in note
    assert until.REVIEW_CI_RED in note
    assert any(a[:2] == ("api", "repos/{owner}/{repo}/actions/jobs/77/logs") for a in calls)


def test_red_ci_does_not_park_blocked_without_a_ticket(monkeypatch):
    """GRPH-1471: red CI must not leave a free-text blocked row with no fix ticket."""
    _forge(monkeypatch, LOG)
    planner = _Planner()
    assert _block_ci_red(planner, "GRPH-1", HEAD, "fleet", "", repo=Path("."), branch="gb/x")
    args = planner.calls[0][1]
    assert args["status"] != "blocked"
    if args["status"] == "blocked":
        blocker = str(args.get("blocker") or "")
        assert blocker.startswith("GRPH-"), "blocked must point at a linked fix item, not prose"
    assert not any(t == "create_item" for t, _ in planner.calls)


def test_unreadable_log_says_so(monkeypatch):
    _forge(monkeypatch, None)
    out = failed_test_summary(Path("."), "gb/x")
    assert "fleet: log could not be read" in out and "HTTP 403" in out


def test_log_without_failed_lines_is_not_silent(monkeypatch):
    _forge(monkeypatch, "all good\n")
    assert "no pytest FAILED or ERROR lines" in failed_test_summary(Path("."), "gb/x")


# GRPH-1968: the SQLite job's tail when its own `timeout-minutes` killed it at pytest 99%.
TIMEOUT_LOG = (
    "2026-11-30T13:24:01.0000000Z ........................................ [ 99%]\n"
    "2026-11-30T13:24:02.0000000Z ##[error]The job running on runner ubuntu-srv-3 has exceeded "
    "the maximum execution time of 15 minutes.\n"
    "2026-11-30T13:24:02.0000000Z ##[error]The operation was canceled.\n"
    "2026-11-30T13:24:03.0000000Z Terminate orphan process: pid (4242) (python)\n"
)


def test_a_job_killed_by_its_timeout_is_named_a_timeout(monkeypatch):
    """Sabotage: drop the `job_killed` branch in `failed_test_summary` and this reads "no
    pytest FAILED lines found" again — the bounce reason GRPH-1968 was filed about."""
    _forge(monkeypatch, TIMEOUT_LOG)
    out = failed_test_summary(Path("."), "gb/x")
    assert "fleet: timed out" in out and "15-minute timeout-minutes" in out
    assert "no pytest FAILED or ERROR lines" not in out


def test_a_cancel_without_the_bound_still_is_not_read_as_a_test_failure(monkeypatch):
    _forge(monkeypatch, "2026-11-30T13:24:02.0000000Z ##[error]The operation was canceled.\n")
    out = failed_test_summary(Path("."), "gb/x")
    assert "fleet: cancelled before pytest finished" in out
    assert "no pytest FAILED or ERROR lines" not in out


def test_failed_lines_win_over_a_cancel(monkeypatch):
    """A job that failed tests AND was then cancelled names the tests: they are the cause."""
    _forge(monkeypatch, LOG + TIMEOUT_LOG)
    out = failed_test_summary(Path("."), "gb/x")
    assert "tests/x.py::t1" in out and "timed out" not in out


def test_summary_is_capped(monkeypatch):
    log = "".join(f"FAILED tests/a.py::t{i} - {'x' * 400}\n" for i in range(30))
    _forge(monkeypatch, log)
    out = failed_test_summary(Path("."), "gb/x")
    assert len(out.encode()) <= 2048 + 20
    assert out.count("FAILED tests/a.py") <= 10


def test_reopen_note_without_tests_names_the_job():
    assert until.REVIEW_CI_RED in ci_red_blocker(HEAD, "fleet")
    assert "fleet" in ci_red_blocker(HEAD, "fleet") and HEAD[:12] in ci_red_blocker(HEAD, "fleet")
    assert until.ci_red_blocker(HEAD, "fleet", "T").endswith("Failing tests:\nT")


# --- merge.reopen_on_red: the reopened item's next child sees the failing tests -------------

REOPEN = ("merge.reopen_on_red: CI failed suite_green at the signed-off head "
          f"{HEAD[:12]} — failing check: failing jobs: fleet, windows; run: https://g/runs/9")


class _Ledger:
    """A planner whose item store answers get_item_details the way the server does."""

    def __init__(self, item: dict):
        self.item = {"evidence": [], **item}
        self.writes = []

    def call(self, tool, /, **args):
        if tool == "get_item_details":
            return dict(self.item, evidence=list(self.item["evidence"]))
        if tool == "update_item":
            self.writes.append(args)
            self.item["evidence"] += args.get("evidence") or []
            return dict(self.item)
        raise AssertionError(tool)


def _reopened(**extra):
    return _Ledger({"id": "GRPH-9", "status": "next", "branch": "gb/x",
                    "bounce_reason": REOPEN, **extra})


def test_reopen_note_names_both_failing_tests(monkeypatch):
    calls = _forge(monkeypatch, LOG)
    ledger = _reopened()
    note = until.name_red_tests(ledger, Path("."), "GRPH-9", "GRPH-A1")
    assert note is not None
    assert "tests/x.py::t1 - AssertionError: one" in note
    assert "tests/y.py::t2 - ResumeFailed: Committer identity unknown" in note
    assert ledger.writes[0]["agent_id"] == "GRPH-A1"
    assert any(a[:2] == ("api", "repos/{owner}/{repo}/actions/jobs/77/logs") for a in calls)


def test_next_childs_read_carries_the_failing_test_ids(monkeypatch):
    """What the resumed child reads with get_item_details names the node ids, not just jobs."""
    _forge(monkeypatch, LOG)
    ledger = _reopened()
    until.name_red_tests(ledger, Path("."), "GRPH-9")
    child_view = ledger.call("get_item_details", id="GRPH-9")
    text = "\n".join(str(e.get("detail")) for e in child_view["evidence"])
    assert "tests/x.py::t1" in text and "tests/y.py::t2" in text
    assert child_view["bounce_reason"] == REOPEN


def test_reopen_unreadable_log_says_why(monkeypatch):
    _forge(monkeypatch, None, api_err="HTTP 410: logs expired")
    ledger = _reopened()
    note = until.name_red_tests(ledger, Path("."), "GRPH-9")
    assert "log could not be read" in note and "HTTP 410: logs expired" in note


def test_reopen_note_written_once_per_head(monkeypatch):
    _forge(monkeypatch, LOG)
    ledger = _reopened()
    assert until.name_red_tests(ledger, Path("."), "GRPH-9")
    assert until.name_red_tests(ledger, Path("."), "GRPH-9") is None
    assert len(ledger.writes) == 1


# GRPH-3088: the server bounces a head reviewers held for CI from CI's receipt alone.
RED_HOLD = (f"gbfleet CI red: suite_green failed at {HEAD[:12]}, the head reviewers held for CI "
            "(review_wait) — failing: CI failed on gb/x — failing jobs: backend-sqlite; "
            "run: https://g/runs/9")


def test_a_red_hold_bounce_gets_the_failing_tests_once(monkeypatch):
    _forge(monkeypatch, LOG)
    ledger = _reopened(bounce_reason=RED_HOLD)
    note = until.name_red_tests(ledger, Path("."), "GRPH-9")
    assert note and HEAD[:12] in note.splitlines()[0] and "tests/x.py::t1" in note
    assert until.name_red_tests(ledger, Path("."), "GRPH-9") is None
    assert len(ledger.writes) == 1


@pytest.mark.parametrize("reason", [
    RED_HOLD.replace("; run:", "; first failing tests: tests/x.py::t1; run:"),
    f"gbfleet CI red: CI red at {HEAD[:12]} — failing check: fleet",
], ids=["receipt_named_them", "the_drains_own_bounce"])
def test_a_red_bounce_that_already_has_its_tests_is_not_read_again(monkeypatch, reason):
    calls = _forge(monkeypatch, LOG)
    ledger = _reopened(bounce_reason=reason)
    assert until.name_red_tests(ledger, Path("."), "GRPH-9") is None
    assert not ledger.writes and not calls


def test_ordinary_bounce_is_left_alone(monkeypatch):
    calls = _forge(monkeypatch, LOG)
    ledger = _reopened(bounce_reason="needs a test")
    assert until.name_red_tests(ledger, Path("."), "GRPH-9") is None
    assert not ledger.writes and not calls


def test_reopen_without_branch_says_so(monkeypatch):
    _forge(monkeypatch, LOG)
    ledger = _reopened(branch="")
    assert "no branch" in until.name_red_tests(ledger, Path("."), "GRPH-9")


# GRPH-2389: pytest reports a failure in a fixture's setup or teardown (a pytest-timeout hit
# there, a DB error in a fixture) as `ERROR <nodeid> - ...` with an `N error` tally and no
# FAILED line. Shape reproduced on pytest 9.2.0 + xdist 3.8.0 + pytest-timeout.
ERROR_LOG = (
    "2026-12-09T10:00:00.0000000Z ........................................ [ 97%]\n"
    "2026-12-09T10:00:01.0000000Z ERROR    app.db:session.py:88 rollback failed\n"
    "2026-12-09T10:00:02.0000000Z =========================== short test summary info ===\n"
    "2026-12-09T10:00:02.0000000Z \x1b[31mERROR\x1b[0m test_fixture_timeout.py::test_held - "
    "Failed: Timeout (>3.0s) from pytest-timeout.\n"
    "2026-12-09T10:00:02.0000000Z ======================= 41 passed, 1 error in 4.23s ====\n"
    "2026-12-09T10:00:03.0000000Z ##[error]Process completed with exit code 1.\n"
)


def test_an_error_line_names_the_test_and_its_tally():
    """Sabotage: restore the FAILED-only `_FAILED_LINE` / `N failed`-only `_TALLY_LINE` and
    this returns '' — the "no pytest FAILED lines found" GRPH-2032/2033 were built on."""
    out = until._failed_tests_from_log(ERROR_LOG)
    assert out.splitlines() == [
        "ERROR test_fixture_timeout.py::test_held - Failed: Timeout (>3.0s) from pytest-timeout.",
        "41 passed, 1 error in 4.23s",
    ]


def test_an_error_only_log_is_not_read_as_no_test_failed(monkeypatch):
    _forge(monkeypatch, ERROR_LOG)
    out = failed_test_summary(Path("."), "gb/x")
    assert "test_fixture_timeout.py::test_held" in out and "1 error in 4.23s" in out
    assert "no pytest FAILED" not in out


def test_error_and_failed_lines_and_a_quiet_tally_are_all_kept():
    log = ("FAILED tests/a.py::t1 - AssertionError\n"
           "ERROR tests/b.py::t2 - psycopg.OperationalError: server closed the connection\n"
           "ERROR tests/c.py - ImportError while importing test module\n"
           "1 failed, 40 passed, 2 errors in 9.10s\n")
    assert until._failed_tests_from_log(log).splitlines() == [
        "FAILED tests/a.py::t1 - AssertionError",
        "ERROR tests/b.py::t2 - psycopg.OperationalError: server closed the connection",
        "ERROR tests/c.py - ImportError while importing test module",
        "1 failed, 40 passed, 2 errors in 9.10s",
    ]
    assert until._failed_tests_from_log("12 passed, 3 errors in 1.0s\n") == \
        "12 passed, 3 errors in 1.0s"


def test_an_error_log_record_is_not_a_test_outcome():
    """A captured log record or a bare `ERROR:` message names no test and is not kept."""
    log = ("ERROR    app.services.fleet:fleet.py:120 lease lost\n"
           "ERROR: Could not install packages due to an OSError\n"
           "12 passed in 1.0s\n")
    assert until._failed_tests_from_log(log) == ""


def test_an_error_line_is_a_test_outcome_not_a_transport_flake(monkeypatch):
    """A fixture's DB connection reset reads as a transport error, but the ERROR line names
    the test: it is a test outcome, never a rerun."""
    log = ("ERROR tests/b.py::t2 - ConnectionResetError: [Errno 104] Connection reset by peer\n"
           "===== 3 passed, 1 error in 1s =====\n")
    _forge(monkeypatch, log)
    assert until.transport_flake_jobs(Path("."), "gb/x") == []


# GRPH-3177: a shard stopped at its STEP's bound. The shape is the one
# backend/scripts/stackdump_watchdog.sh really prints: each process's whole stack file at every
# dump (so the second repeats the first), the dump handler's own frame on top of the main
# thread, a header glued to a progress line, the xdist controller among the pids, and one
# process that has stopped answering.
_BE = "/home/runner/_work/graphban/graphban/backend"
_SITE = f"{_BE}/.venv/lib/python3.12/site-packages"
_BOTTOM = (f'  File "{_SITE}/xdist/remote.py", line 427 in <module>\n'
           f'  File "{_SITE}/_pytest/main.py", line 333 in wrap_session\n') * 20


def _answer(test: str, line: int, func: str, held: str = "") -> str:
    frame = f'  File "{_BE}/tests/{test}", line {line} in {func}\n'
    other = (f'Thread 0x000000016f42f000 (most recent call first):\n{held}\n' if held else "")
    return (f"Stack (most recent call first):\n{frame}{_BOTTOM}"
            f"--- all threads, taken holding the GIL:\n{other}"
            'Thread 0x000000016e423000 (most recent call first):\n'
            f'  File "{_SITE}/execnet/gateway_base.py", line 534 in read\n\n'
            'Current thread 0x00000002048cd9c0 (most recent call first):\n'
            f'  File "{_BE}/tests/stackdump.py", line 86 in _dump_all_threads\n'
            f'  File "/usr/lib/python3.12/threading.py", line 359 in wait\n{frame}{_BOTTOM}')


_CONTROLLER = ("Stack (most recent call first):\n"
               f'  File "{_SITE}/xdist/dsession.py", line 161 in loop_once\n')
_HELD = f'  File "{_BE}/tests/test_lock.py", line 12 in _hold\n'
_FIRST = _answer("test_lock.py", 40, "test_waits", _HELD)
_GONE = _answer("test_early.py", 9, "test_early")


def _step_timeout_log(progress: str = "..F.", dumps: bool = True) -> str:
    body = "##[group]Run scripts/stackdump_watchdog.sh 540,690 -- pytest\n##[endgroup]\n" \
           f"bringing up nodes...\n{progress}........ [ 80%]\n............ [ 86%]\n"
    if dumps:
        body += (
            "....##[group]stackdump at 540s: running test and every thread's stack\n"
            f"=== pid 10 running: tests/test_other.py::test_last_started\n{_CONTROLLER}"
            f"=== pid 11 running: tests/test_lock.py::test_waits\n{_FIRST}"
            f"=== pid 12 running: tests/test_early.py::test_early\n{_GONE}"
            "##[endgroup]\n........ [ 92%]\n"
            "##[group]stackdump at 690s: running test and every thread's stack\n"
            "pid 12: gone\n"
            f"=== pid 10 running: tests/test_other.py::test_last_started\n{_CONTROLLER * 2}"
            "=== pid 11 running: tests/test_slow.py::test_moved_on\n"
            f"{_FIRST}{_answer('test_slow.py', 77, 'test_moved_on')}"
            f"=== pid 12 running: tests/test_early.py::test_early\n{_GONE}"
            "##[endgroup]\n")
    body += ("............ [ 99%]\n...\n"
             "##[error]The action 'pytest (this shard)' has timed out after 15 minutes.\n"
             "##[group]Run scripts/host_oom.sh\n##[endgroup]\nE\nFFFF [ 12%]\n")
    return "".join(f"2026-12-26T10:00:00.0000000Z {ln}\n" for ln in body.splitlines())


def test_a_step_timeout_names_the_test_each_dumped_thread_was_in(monkeypatch):
    """Sabotage: drop the `_unfinished_run_from_log` call in `failed_test_summary` and the note
    is the bottom of the stack again."""
    _forge(monkeypatch, _step_timeout_log())
    out = failed_test_summary(Path("."), "gb/x")
    assert "fleet: timed out — the step 'pytest (this shard)' hit its 15-minute" in out
    first, second = out.split("stack dump at 690s")
    assert "running tests/test_lock.py::test_waits: " in first
    assert "backend/tests/test_lock.py:12 in _hold; backend/tests/test_lock.py:40 in test_waits" \
        in first
    assert "backend/tests/test_early.py:9 in test_early" in first
    # The later dump repeats the earlier stacks; only its own answer is this dump's.
    second = second.split("failed step:")[0]
    assert "backend/tests/test_slow.py:77 in test_moved_on" in second
    assert "test_lock.py" not in second
    assert "no new stack from pid 12" in second and "test_early" not in second
    # Neither the dump's own handler nor the controller's last-started test is a stalled test.
    digest = out.split("failed step:")[0]
    assert "_dump_all_threads" not in digest and "test_last_started" not in digest


def test_a_step_timeout_says_how_far_the_run_got_and_that_a_test_failed(monkeypatch):
    _forge(monkeypatch, _step_timeout_log())
    out = failed_test_summary(Path("."), "gb/x")
    assert "progress: last at 99%" in out
    assert "stack dump at 540s, progress 86%:" in out
    assert "stack dump at 690s, progress 92%:" in out
    # The next step's letters are not this run's.
    assert "hold 1 F and 0 E, so a test did fail" in out


@pytest.mark.parametrize("progress, says", [
    ("....", "hold no F or E"),
    (".E..", "hold 0 F and 1 E"),
])
def test_a_step_timeout_reads_the_progress_letters(monkeypatch, progress, says):
    _forge(monkeypatch, _step_timeout_log(progress))
    assert says in failed_test_summary(Path("."), "gb/x")


def test_a_letter_on_the_line_a_dump_interrupted_is_counted():
    log = _step_timeout_log("....").replace("....##[group]", "..F.##[group]")
    assert "hold 1 F and 0 E" in until_merge._unfinished_run_from_log(log)


def test_a_dump_with_no_test_frame_and_a_log_with_no_dump_say_so(monkeypatch):
    log = ("....... [  7%]\n::group::stackdump at 540s: x\n"
           f"=== pid 10 running: ?\n{_CONTROLLER}::endgroup::\n"
           "##[error]The action 'pytest' has timed out after 15 minutes.\n")
    _forge(monkeypatch, log)
    assert "the dump holds no test frame" in failed_test_summary(Path("."), "gb/x")
    _forge(monkeypatch, _step_timeout_log(dumps=False))
    assert "no stack dump in the step's output" in failed_test_summary(Path("."), "gb/x")


def test_a_job_timeout_carries_the_same_reading(monkeypatch):
    log = _step_timeout_log().replace(
        "The action 'pytest (this shard)' has timed out after 15 minutes.",
        "The job running on runner x has exceeded the maximum execution time of 30 minutes.")
    _forge(monkeypatch, log)
    out = failed_test_summary(Path("."), "gb/x")
    assert "30-minute timeout-minutes" in out and "no test failed" not in out
    assert "backend/tests/test_slow.py:77 in test_moved_on" in out


def test_a_log_with_pytests_summary_reads_as_before(monkeypatch):
    """The dump and the timeout add nothing once the summary has named the tests."""
    _forge(monkeypatch, _step_timeout_log() + LOG)
    assert failed_test_summary(Path("."), "gb/x") == (
        "fleet:\nFAILED tests/x.py::t1 - AssertionError: one\n"
        "FAILED tests/y.py::t2 - ResumeFailed: Committer identity unknown\n"
        "2 failed, 40 passed in 3.2s")
