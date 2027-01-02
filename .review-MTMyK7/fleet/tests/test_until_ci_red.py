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


# ---- GRPH-3226: a cancelled run a newer run replaced ---------------------------------------
#
# Sabotage: make `github_pulls._rollup` return `out` instead of what `_deciding_checks` kept;
# the pending, green and red tests below fail, each naming the cancelled run's jobs.

OLD_RUN, NEW_RUN = 52211669397, 52211670444
SHADOW = "Fleet-only shadow selection (advisory)"
#: The first run as GitHub left it: matrix names unexpanded, and its gate job a `failure`.
CANCELLED_JOBS = [
    (SHADOW, "cancelled"),
    ("Backend tests (SQLite) (${{ matrix.shard }}/3)", "cancelled"),
    ("Backend tests (Postgres) (${{ matrix.shard }}/4)", "cancelled"),
    ("CI", "failure"),
]


def _wf_run(run_id: int, number: int, conclusion: str | None, workflow: int = 7) -> dict:
    return {"id": run_id, "run_number": number, "workflow_id": workflow, "name": "CI",
            "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
            "html_url": f"https://github.com/o/r/actions/runs/{run_id}"}


def _jobs(run_id: int, jobs) -> list[dict]:
    """Check runs of one run from (name, conclusion) or (name, conclusion, started, ended),
    the times as seconds into 02:44 UTC."""
    out = []
    for n, (name, conclusion, *times) in enumerate(jobs):
        job = {"name": name, "status": "completed" if conclusion else "in_progress",
               "conclusion": conclusion, "app": {"slug": "github-actions"},
               "details_url": f"https://github.com/o/r/actions/runs/{run_id}/job/{run_id}{n}"}
        for key, at in zip(("started_at", "completed_at"), times):
            job[key] = f"2026-12-28T02:{44 + at // 60}:{at % 60:02d}Z"
        out.append(job)
    return out


def _rest(monkeypatch, checks: list[dict], wf_runs, log: str = PYTEST_LOG) -> list[str]:
    """Answer the REST reads of one open PR. `wf_runs` may be a failed read's stderr.
    Returns the endpoints asked."""
    from gbfleet import github_pulls
    github_pulls.clear()
    pull = {"number": 4145, "state": "open", "html_url": "https://github.com/o/r/pull/4145",
            "mergeable": True, "mergeable_state": "blocked",
            "head": {"ref": "gb/x", "sha": HEAD}, "base": {"ref": "main"}}
    asked: list[str] = []

    def gh(repo, *args, **kw):
        endpoint = next((a for a in args if a.startswith("repos/")), "")
        asked.append(endpoint)
        path = endpoint.partition("?")[0]
        if path.endswith("/logs"):
            if str(OLD_RUN) in path:
                return subprocess.CompletedProcess([], 1, "", "gh: HTTP 404")
            return subprocess.CompletedProcess([], 0, log, "")
        if path.endswith("/actions/runs"):
            assert f"head_sha={HEAD}" in endpoint
            if isinstance(wf_runs, str):
                return subprocess.CompletedProcess([], 1, "", wf_runs)
            answer: object = {"workflow_runs": wf_runs}
        elif path.endswith("/check-runs"):
            answer = {"check_runs": checks}
        elif path.endswith("/status"):
            answer = {"statuses": []}
        elif path.endswith("/pulls"):
            answer = [pull]
        elif "/pulls/" in path:
            answer = pull
        elif "/commits/" in path:
            answer = {"commit": {"committer": {"date": "2026-12-28T02:44:00Z"}}}
        else:
            return subprocess.CompletedProcess([], 1, "", f"unexpected {args}")
        return subprocess.CompletedProcess([], 0, json.dumps(answer), "")

    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose, "_gh", gh)
    return asked


def _gate(monkeypatch) -> tuple[list, list, list, _Planner]:
    """The review gate's split of one row, and the planner it wrote through."""
    # The suite pins `ci_verdict` to unknown so no test shells out. This is the reading.
    monkeypatch.setattr(until_merge, "ci_verdict", propose.ci_rollup)
    monkeypatch.setattr(until_merge, "review_ci_branch", lambda repo, row, logged: ("gb/x", ""))
    monkeypatch.setattr(until_merge, "_ledger_gate",
                        lambda row, item, state, head, job, logged, **kw: (state, head, job))
    planner = _Planner()
    ready, waiting, blocked = until_merge._ci_attested(
        [{"id": "GRPH-3225"}], Path("."), set(), planner=planner, agent_id="P")
    return ready, waiting, blocked, planner


def _names_read(branch: str = "gb/x") -> list[list[str]]:
    """The check names each reader is handed: merge check, head state, bounce text."""
    pr, err = propose.view(Path("."), branch)
    assert err == ""
    bounce = json.loads(propose._pr_view(Path("."), branch, "statusCheckRollup").stdout)
    return [[c["name"] for c in rows] for rows in (
        pr["statusCheckRollup"], propose.pr_head_state(Path("."), branch).runs,
        bounce["statusCheckRollup"])]


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"],
                         ids=["run cancelled", "gate job made the run a failure"])
@pytest.mark.parametrize("new_jobs", [
    [],
    [("What changed", "success")],
    [("What changed", "success"), ("Backend tests (SQLite) (1/3)", None)],
], ids=["no job registered", "only a finished job registered", "a job running"])
def test_a_replaced_cancelled_run_waits_for_the_newer_one(monkeypatch, new_jobs, old_conclusion):
    _rest(monkeypatch, _jobs(OLD_RUN, CANCELLED_JOBS) + _jobs(NEW_RUN, new_jobs),
          [_wf_run(NEW_RUN, 902, None), _wf_run(OLD_RUN, 901, old_conclusion)])
    assert propose.ci_rollup(Path("."), "gb/x") == ("pending", HEAD, "")
    pr, _err = propose.view(Path("."), "gb/x")
    assert propose._checks_still_running(pr)
    ready, waiting, blocked, planner = _gate(monkeypatch)
    assert ([r["id"] for r in waiting], ready, blocked) == (["GRPH-3225"], [], [])
    assert "bounce" not in [tool for tool, _ in planner.calls]
    for names in _names_read():
        assert names and not {n for n, _ in CANCELLED_JOBS[:3]} & set(names)


def _waits_for_the_newer_run(monkeypatch, gone: set[str]) -> None:
    """Pending to every reader, held by the review gate, and none of `gone` handed on."""
    assert propose.ci_rollup(Path("."), "gb/x") == ("pending", HEAD, "")
    ready, waiting, blocked, planner = _gate(monkeypatch)
    assert ([r["id"] for r in waiting], ready, blocked) == (["GRPH-3225"], [], [])
    assert "bounce" not in [tool for tool, _ in planner.calls]
    for names in _names_read():
        assert names and not gone & set(names)


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("gate_status", ["queued", "in_progress"])
@pytest.mark.parametrize("new_jobs", [[], [("What changed", None)]],
                         ids=["no job registered", "a job running"])
def test_a_cancelled_run_whose_gate_job_has_not_ended_waits_too(monkeypatch, new_jobs,
                                                               gate_status):
    """The gate job runs after the cancel (`if: always()`), so the run is not `completed`
    yet while its other jobs already read cancelled. Sabotage: put the `completed` test back
    at the top of `_was_cancelled`; all four fail red on the shadow job."""
    old = _jobs(OLD_RUN, CANCELLED_JOBS[:3] + [("CI", None)])
    old[-1]["status"] = gate_status
    _rest(monkeypatch, old + _jobs(NEW_RUN, new_jobs),
          [_wf_run(NEW_RUN, 902, None), _wf_run(OLD_RUN, 901, None)])
    _waits_for_the_newer_run(monkeypatch, {n for n, _ in CANCELLED_JOBS[:3]})


#: A run cancelled after its matrix was expanded: no job name tells it from a failed run.
EXPANDED = [("What changed", "success", 0, 5),
            ("Backend tests (SQLite) (1/3)", "cancelled", 6, 20),
            ("Backend tests (SQLite) (2/3)", "cancelled", 6, 21)]


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("gate, old_conclusion", [
    (("CI", None), None),
    (("CI", "failure", 21, 30), "failure"),
    (("CI", "failure", 21, 30), "cancelled"),
], ids=["gate not ended", "gate made the run a failure", "run cancelled"])
def test_a_run_cancelled_after_its_matrix_expanded_waits_too(monkeypatch, gate, old_conclusion):
    """Cancelled jobs, and nothing failed before them: the gate started once they had ended.
    Sabotage: make `_was_cancelled` return False when a job failed; the second case is red."""
    _rest(monkeypatch, _jobs(OLD_RUN, EXPANDED + [gate]) + _jobs(NEW_RUN, [("What changed", None)]),
          [_wf_run(NEW_RUN, 902, None), _wf_run(OLD_RUN, 901, old_conclusion)])
    _waits_for_the_newer_run(monkeypatch, {n for n, *_ in EXPANDED[1:]} | {"CI"})


@pytest.mark.rest_pr_reads
def test_a_replaced_cancelled_run_is_green_when_the_newer_one_passes(monkeypatch):
    new = [("What changed", "success"), (SHADOW, "skipped"),
           ("Backend tests (SQLite) (1/3)", "success"), ("CI", "success")]
    _rest(monkeypatch, _jobs(OLD_RUN, CANCELLED_JOBS) + _jobs(NEW_RUN, new),
          [_wf_run(NEW_RUN, 902, "success"), _wf_run(OLD_RUN, 901, "cancelled")])
    assert propose.ci_rollup(Path("."), "gb/x") == ("green", HEAD, "")
    assert propose.ci_green(Path("."), "gb/x", HEAD)
    ready, _waiting, _blocked, _planner = _gate(monkeypatch)
    assert [r["id"] for r in ready] == ["GRPH-3225"]
    assert _names_read() == [[n for n, _ in new]] * 3


@pytest.mark.rest_pr_reads
def test_a_replaced_cancelled_run_is_red_when_the_newer_one_fails(monkeypatch):
    new = [("What changed", "success"), ("Backend tests (SQLite) (1/3)", "failure"),
           ("CI", "failure")]
    _rest(monkeypatch, _jobs(OLD_RUN, CANCELLED_JOBS) + _jobs(NEW_RUN, new),
          [_wf_run(NEW_RUN, 902, "failure"), _wf_run(OLD_RUN, 901, "cancelled")])
    assert propose.ci_rollup(Path("."), "gb/x") == ("red", HEAD, "Backend tests (SQLite) (1/3)")
    _ready, _waiting, blocked, planner = _gate(monkeypatch)
    assert [r["id"] for r in blocked] == ["GRPH-3225"]
    (reason,) = [args["reason"] for tool, args in planner.calls if tool == "bounce"]
    assert "FAILED tests/x.py::t1" in reason
    assert "could not be read" not in reason and "matrix.shard" not in reason
    assert SHADOW not in reason
    assert _names_read() == [[n for n, _ in new]] * 3


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("others", [
    [],
    [_wf_run(NEW_RUN, 902, None, workflow=8)],
    [_wf_run(OLD_RUN - 1, 900, "success")],
], ids=["the only run", "newer run of another workflow", "older run of this workflow"])
def test_a_cancelled_run_nothing_replaced_is_still_red(monkeypatch, others):
    _rest(monkeypatch, _jobs(OLD_RUN, CANCELLED_JOBS),
          [_wf_run(OLD_RUN, 901, "cancelled"), *others])
    assert propose.ci_rollup(Path("."), "gb/x") == ("red", HEAD, SHADOW)
    assert _names_read() == [[n for n, _ in CANCELLED_JOBS]] * 3


@pytest.mark.rest_pr_reads
def test_a_failed_run_that_was_not_cancelled_is_still_red(monkeypatch):
    """Fail-fast cancels a failed shard's siblings. Their names are expanded: not a cancel."""
    failed = [("Backend tests (SQLite) (1/3)", "failure"),
              ("Backend tests (SQLite) (2/3)", "cancelled"), ("CI", "failure")]
    _rest(monkeypatch, _jobs(OLD_RUN, failed) + _jobs(NEW_RUN, [("What changed", None)]),
          [_wf_run(NEW_RUN, 902, None), _wf_run(OLD_RUN, 901, "failure")])
    assert propose.ci_rollup(Path("."), "gb/x") == ("red", HEAD, "Backend tests (SQLite) (1/3)")


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("gate, old_conclusion", [
    (("CI", None), None),
    (("CI", "failure", 21, 30), "failure"),
], ids=["gate not ended", "gate ended"])
@pytest.mark.parametrize("shard", [
    ("Backend tests (SQLite) (1/3)", "failure", 6, 19),
    ("Backend tests (SQLite) (1/3)", "failure"),
    ("Backend tests (SQLite) (1/3)", "timed_out", 6, 19),
], ids=["failed before the cancel", "no start time", "timed out before the cancel"])
def test_a_run_whose_job_failed_before_its_siblings_were_cancelled_is_still_red(
        monkeypatch, shard, gate, old_conclusion):
    """Fail-fast, read with the same times the cancelled run above carries. Sabotage: make
    `_was_cancelled` return True for any run holding a cancelled job; every case is pending."""
    failed = [EXPANDED[0], shard, EXPANDED[2], gate]
    _rest(monkeypatch, _jobs(OLD_RUN, failed) + _jobs(NEW_RUN, [("What changed", None)]),
          [_wf_run(NEW_RUN, 902, None), _wf_run(OLD_RUN, 901, old_conclusion)])
    assert propose.ci_rollup(Path("."), "gb/x") == ("red", HEAD, "Backend tests (SQLite) (1/3)")
    _ready, _waiting, blocked, _planner = _gate(monkeypatch)
    assert [r["id"] for r in blocked] == ["GRPH-3225"]


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("said, state", [
    ("gh: Resource not accessible by personal access token (HTTP 403)", "red"),
    ("gh: API rate limit exceeded for user ID 1. (HTTP 403)", "unknown"),
    ("gh: Bad Gateway (HTTP 502)", "unknown"),
], ids=["not permitted", "rate limited", "forge fault"])
def test_a_run_listing_that_failed_does_not_guess(monkeypatch, said, state):
    """Refused for good: the checks stand as they are. Failed for now: read again next cycle."""
    _rest(monkeypatch, _jobs(OLD_RUN, CANCELLED_JOBS), said)
    assert propose.ci_rollup(Path("."), "gb/x")[0] == state


@pytest.mark.rest_pr_reads
def test_a_head_with_nothing_red_does_not_list_runs(monkeypatch):
    asked = _rest(monkeypatch, _jobs(NEW_RUN, [("CI", "success"), ("Docs", None)]), [])
    assert propose.ci_rollup(Path("."), "gb/x")[0] == "pending"
    assert asked and not [e for e in asked if "/actions/runs?" in e]


# ---- GRPH-3230: a real failure is not hidden by a cancel and a newer run that ran nothing ----

REAL_FAILURE_THEN_CANCEL = [("Unit", "failure", 1, 5), ("Lint", "cancelled", 1, 9)]
ALL_SKIPPED = [("Unit", "skipped"), ("Lint", "skipped")]


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("old", [REAL_FAILURE_THEN_CANCEL, [("Lint", "cancelled", 1, 9)]],
                         ids=["a job failed before the cancel", "nothing failed"])
@pytest.mark.parametrize("newer", ["success", "skipped"])
def test_a_newer_run_that_skipped_every_job_never_stands_in_for_a_cancelled_run(
        monkeypatch, old, newer):
    _rest(monkeypatch, _jobs(OLD_RUN, old) + _jobs(NEW_RUN, ALL_SKIPPED),
          [_wf_run(NEW_RUN, 902, newer), _wf_run(OLD_RUN, 901, "cancelled")])
    state, head, _name = propose.ci_rollup(Path("."), "gb/x")
    assert (state, head) == ("red", HEAD)
    assert not propose.ci_green(Path("."), "gb/x", HEAD)
    _ready, _waiting, blocked, _planner = _gate(monkeypatch)
    assert [r["id"] for r in blocked] == ["GRPH-3225"]


@pytest.mark.rest_pr_reads
def test_a_failure_before_a_cancel_is_not_replaced_by_a_newer_run_that_passed(monkeypatch):
    _rest(monkeypatch, _jobs(OLD_RUN, REAL_FAILURE_THEN_CANCEL)
          + _jobs(NEW_RUN, [("Unit", "success")]),
          [_wf_run(NEW_RUN, 902, "success"), _wf_run(OLD_RUN, 901, "cancelled")])
    assert propose.ci_rollup(Path("."), "gb/x")[0] == "red"


@pytest.mark.rest_pr_reads
def test_a_cancelled_run_with_no_failure_is_replaced_by_a_newer_run_that_passed(monkeypatch):
    _rest(monkeypatch, _jobs(OLD_RUN, [("Lint", "cancelled", 1, 9)])
          + _jobs(NEW_RUN, [("Unit", "success"), ("Lint", "skipped")]),
          [_wf_run(NEW_RUN, 902, "success"), _wf_run(OLD_RUN, 901, "cancelled")])
    assert propose.ci_rollup(Path("."), "gb/x") == ("green", HEAD, "")


@pytest.mark.rest_pr_reads
def test_a_cancelled_run_with_nothing_failed_waits_while_the_newer_run_runs(monkeypatch):
    _rest(monkeypatch, _jobs(OLD_RUN, [("Lint", "cancelled", 1, 9)]) + _jobs(NEW_RUN, [("Unit", None)]),
          [_wf_run(NEW_RUN, 902, None), _wf_run(OLD_RUN, 901, "cancelled")])
    assert propose.ci_rollup(Path("."), "gb/x") == ("pending", HEAD, "")


# ---- GRPH-3232: a failure is placed by its time before any job's name is read ----------------
#
# Sabotage: put the `${{` test back at the top of `_was_cancelled`; the timed cases are green.

#: The run of the incident, as (name, conclusion, started, ended), times in seconds after
#: 02:44:00. All 15 cancelled jobs ended at :20 with no runner, some "started" a second later
#: (which ones was not recorded). The names are ci.yml's, its 15 jobs besides the gate.
INCIDENT = [
    ("What changed", "cancelled", 20, 20),
    ("Refusal ratchet", "cancelled", 21, 20),
    ("Backend tests (SQLite) (${{ matrix.shard }}/3)", "cancelled", 21, 20),
    ("Backend every-tool ratchet (SQLite shards merged)", "cancelled", 21, 20),
    ("Backend tests (Postgres + pgvector) (${{ matrix.shard }}/3)", "cancelled", 21, 20),
    ("Backend wheel installs (non-editable)", "cancelled", 21, 20),
    ("Frontend tests + typecheck + build", "cancelled", 21, 20),
    ("Fleet supervisor tests", "cancelled", 21, 20),
    ("gbagent project instructions", "cancelled", 21, 20),
    ("CLI tests", "cancelled", 21, 20),
    ("Fleet tests (Windows) (${{ matrix.shard }}/3)", "cancelled", 21, 20),
    ("CLI tests (Windows)", "cancelled", 21, 20),
    ("Windows shards cover the whole fleet suite", "cancelled", 21, 20),
    ("Fleet-only shadow selection (advisory)", "cancelled", 21, 20),
    ("Security scans", "cancelled", 20, 20),
    ("CI", "failure", 21, 128),
]
#: What the newer run rightly skipped: seven jobs by path filter, and the push-only shadow job.
PATH_SKIPPED = ["Frontend tests + typecheck + build", "Fleet supervisor tests",
                "gbagent project instructions", "CLI tests",
                "Fleet tests (Windows) (${{ matrix.shard }}/3)", "CLI tests (Windows)",
                "Windows shards cover the whole fleet suite",
                "Fleet-only shadow selection (advisory)"]
INCIDENT_RERUN = ["What changed", "Refusal ratchet", "Backend tests (SQLite) (1/3)",
                  "Backend tests (Postgres + pgvector) (1/3)", "Security scans", "CI"]

MATRIX = "Backend (${{ matrix.shard }}/3)"
#: A real failure and a matrix that never expanded. None of these may read as green.
UNIT_FAILED = {
    "before the cancel": [("Unit", "failure", 1, 5), ("Lint", "cancelled", 1, 9),
                          (MATRIX, "cancelled", 10, 9)],
    "before, with a gate after": [("Unit", "failure", 1, 5), (MATRIX, "cancelled", 10, 9),
                                  ("CI", "failure", 10, 12)],
    "running when the cancel came": [("Unit", "failure", 1, 11), (MATRIX, "cancelled", 10, 9)],
    "no times": [("Unit", "failure"), (MATRIX, "cancelled")],
    "no times, with a gate": [("Unit", "failure"), (MATRIX, "cancelled"), ("CI", "failure")],
    "cancel not timed": [("Unit", "failure", 1, 5), (MATRIX, "cancelled")],
    "failure not timed": [("Unit", "failure"), (MATRIX, "cancelled", 10, 9)],
}


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("shape", list(UNIT_FAILED))
def test_a_real_failure_beside_an_unexpanded_matrix_job_is_not_green(
        monkeypatch, shape, old_conclusion):
    _rest(monkeypatch, _jobs(OLD_RUN, UNIT_FAILED[shape])
          + _jobs(NEW_RUN, [("Unit", "skipped"), ("Lint", "success"), ("CI", "success")]),
          [_wf_run(NEW_RUN, 902, "success"), _wf_run(OLD_RUN, 901, old_conclusion)])
    assert propose.ci_rollup(Path("."), "gb/x") == ("red", HEAD, "Unit")
    assert not propose.ci_green(Path("."), "gb/x", HEAD)
    ready, _waiting, blocked, _planner = _gate(monkeypatch)
    assert (ready, [r["id"] for r in blocked]) == ([], ["GRPH-3225"])


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("newer", ["success", None], ids=["passed", "going"])
def test_the_incident_waits_for_the_newer_run_and_is_green_when_it_passes(
        monkeypatch, newer, old_conclusion):
    new = ([(n, "skipped") for n in PATH_SKIPPED] + [(n, "success") for n in INCIDENT_RERUN[:-1]]
           + [("CI", newer)])
    _rest(monkeypatch, _jobs(OLD_RUN, INCIDENT) + _jobs(NEW_RUN, new),
          [_wf_run(NEW_RUN, 902, newer), _wf_run(OLD_RUN, 901, old_conclusion)])
    if newer is None:
        _waits_for_the_newer_run(monkeypatch, {INCIDENT[2][0], INCIDENT[4][0]})
        return
    assert propose.ci_rollup(Path("."), "gb/x") == ("green", HEAD, "")
    assert propose.ci_green(Path("."), "gb/x", HEAD)
    ready, _waiting, _blocked, _planner = _gate(monkeypatch)
    assert [r["id"] for r in ready] == ["GRPH-3225"]


# ---- GRPH-3234: a job the gate does not wait for still stopping when the gate fails ----------
#
# Sabotage: put `max(ended)` back for `min(ended)` in `_was_cancelled`; the slow-stop cases
# read red.

#: Cancelled at :10. The gate waits for Unit and Lint, which stopped then; Security scans is
#: not in its `needs` and took until :40 to stop, after the gate had started and failed.
SLOW_STOP = [("Unit", "cancelled", 1, 10), ("Lint", "cancelled", 1, 10),
             ("Security scans", "cancelled", 1, 40), ("CI", "failure", 12, 15)]
#: The same slow stop beside a job that really failed. None of these may read as green.
FAILED_BESIDE_SLOW_STOP = {
    "before the cancel": [("Unit", "failure", 1, 5), *SLOW_STOP[1:]],
    "running when the cancel came": [("Unit", "failure", 1, 12), *SLOW_STOP[1:]],
    "ended after the slow stop": [("Unit", "failure", 1, 45), *SLOW_STOP[1:]],
}


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("newer", ["success", None], ids=["passed", "going"])
def test_a_gate_that_failed_before_a_slow_job_stopped_waits_and_is_green_when_newer_passes(
        monkeypatch, newer, old_conclusion):
    _rest(monkeypatch, _jobs(OLD_RUN, SLOW_STOP)
          + _jobs(NEW_RUN, [("Unit", "success"), ("Lint", "success"),
                            ("Security scans", "success"), ("CI", newer)]),
          [_wf_run(NEW_RUN, 902, newer), _wf_run(OLD_RUN, 901, old_conclusion)])
    if newer is None:
        _waits_for_the_newer_run(monkeypatch, set())
        return
    assert propose.ci_rollup(Path("."), "gb/x") == ("green", HEAD, "")
    assert propose.ci_green(Path("."), "gb/x", HEAD)
    ready, _waiting, _blocked, _planner = _gate(monkeypatch)
    assert [r["id"] for r in ready] == ["GRPH-3225"]


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("shape", list(FAILED_BESIDE_SLOW_STOP))
def test_a_real_failure_beside_a_slow_stopping_job_is_not_green(
        monkeypatch, shape, old_conclusion):
    _rest(monkeypatch, _jobs(OLD_RUN, FAILED_BESIDE_SLOW_STOP[shape])
          + _jobs(NEW_RUN, [("Unit", "success"), ("Lint", "success"),
                            ("Security scans", "success"), ("CI", "success")]),
          [_wf_run(NEW_RUN, 902, "success"), _wf_run(OLD_RUN, 901, old_conclusion)])
    assert propose.ci_rollup(Path("."), "gb/x") == ("red", HEAD, "Unit")
    assert not propose.ci_green(Path("."), "gb/x", HEAD)
    ready, _waiting, blocked, _planner = _gate(monkeypatch)
    assert (ready, [r["id"] for r in blocked]) == ([], ["GRPH-3225"])


# ---- GRPH-3236: a real failure that began after another job was cancelled --------------------
#
# Sabotage: drop the `<= ran` test in `_newer_ran`; the skipped and never-listed cases are green.

#: `lint` is stopped by its own time limit, which GitHub records as `cancelled`; `integration`
#: starts after that and really fails. By time alone it reads as the gate of a cancelled run.
FAILED_AFTER_A_CANCEL = {
    "alone": [("lint", "cancelled", 1, 10), ("integration", "failure", 12, 30)],
    "with a gate": [("lint", "cancelled", 1, 10), ("integration", "failure", 12, 30),
                    ("CI", "failure", 31, 33)],
}


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("shape", list(FAILED_AFTER_A_CANCEL))
@pytest.mark.parametrize("unrun", [[("integration", "skipped")], []],
                         ids=["skipped", "never listed"])
def test_a_failure_after_a_cancel_stands_when_the_newer_run_did_not_run_that_job(
        monkeypatch, unrun, shape, old_conclusion):
    _rest(monkeypatch, _jobs(OLD_RUN, FAILED_AFTER_A_CANCEL[shape])
          + _jobs(NEW_RUN, [("lint", "success"), ("CI", "success"), *unrun]),
          [_wf_run(NEW_RUN, 902, "success"), _wf_run(OLD_RUN, 901, old_conclusion)])
    assert propose.ci_rollup(Path("."), "gb/x")[:2] == ("red", HEAD)
    assert not propose.ci_green(Path("."), "gb/x", HEAD)
    assert all("integration" in names for names in _names_read())
    ready, _waiting, blocked, _planner = _gate(monkeypatch)
    assert (ready, [r["id"] for r in blocked]) == ([], ["GRPH-3225"])


@pytest.mark.rest_pr_reads
@pytest.mark.parametrize("old_conclusion", ["cancelled", "failure"])
@pytest.mark.parametrize("shape", list(FAILED_AFTER_A_CANCEL))
@pytest.mark.parametrize("newer", ["success", None], ids=["passed", "going"])
def test_a_failure_after_a_cancel_waits_for_the_newer_run_and_is_green_when_it_ran_that_job(
        monkeypatch, newer, shape, old_conclusion):
    """While it goes on, the failed job is not listed yet: the head is pending, not red."""
    new = ([("lint", "success"), ("integration", "success"), ("CI", "success")] if newer
           else [("lint", None)])
    _rest(monkeypatch, _jobs(OLD_RUN, FAILED_AFTER_A_CANCEL[shape]) + _jobs(NEW_RUN, new),
          [_wf_run(NEW_RUN, 902, newer), _wf_run(OLD_RUN, 901, old_conclusion)])
    if newer is None:
        _waits_for_the_newer_run(monkeypatch, {"integration"})
        return
    assert propose.ci_rollup(Path("."), "gb/x") == ("green", HEAD, "")
    assert propose.ci_green(Path("."), "gb/x", HEAD)
    ready, _waiting, _blocked, _planner = _gate(monkeypatch)
    assert [r["id"] for r in ready] == ["GRPH-3225"]
