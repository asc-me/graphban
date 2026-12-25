"""A FAILED CI run is recorded as a failure, not left looking like silence (GRPH-1410).

PRs #1389, #1399 and #1404 had CI red on their heads, but CI only attested on a pass. Every
reviewer's sign_off was refused with "no CI run has reported suite_green for it yet", read it
as "CI pending", and waited. A missing pass and a recorded failure looked the same.
"""
from __future__ import annotations

import json
import pathlib
import sys
from datetime import timedelta

import pytest
import yaml

from app.models import utcnow
from app.services import items as items_svc

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "scripts"))
import attest_ci  # noqa: E402

WORKFLOW = pathlib.Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
HEAD = "a" * 40
PR = {"kind": "url", "url": "https://github.com/asc-me/graphban/pull/999", "detail": "PR #999"}


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def cooldown(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 60, raising=False)


def _refusal(db, evidence) -> str:
    item = items_svc.create_item(db, project_id="core", title="Built it")
    items_svc.update_item(db, item.id, evidence=[PR, *evidence])
    item.pr_linked_at = utcnow() - timedelta(seconds=3600)
    db.commit()
    with pytest.raises(items_svc.PRCINotGreen) as exc:
        items_svc.refuse_if_pr_cooling_down(db, item, [], commit=HEAD)
    return str(exc.value)


# ---- the attester -------------------------------------------------------------------

def test_a_failed_run_builds_a_failed_suite_green_receipt_naming_jobs_and_tests():
    log = ("FAILED backend/tests/test_sharding.py::test_every_test_file_has_a_weight - boom\n"
           "FAILED backend/tests/test_sharding.py::test_every_test_file_has_a_weight - boom\n"
           "ERROR backend/tests/test_x.py::test_y\n")
    needs = json.dumps({"backend": {"result": "failure"}, "web": {"result": "success"},
                        "docs": {"result": "skipped"}})
    r = attest_ci.failed_attestation(
        commit=HEAD, branch="gb/x", jobs=attest_ci.failing_jobs(needs),
        tests=attest_ci.failing_tests(log))
    [pred] = r["predicates"]
    assert pred["name"] == "suite_green" and pred["passed"] is False
    assert "backend" in pred["detail"] and "web" not in pred["detail"]
    assert pred["detail"].count("test_every_test_file_has_a_weight") == 1
    assert "test_x.py::test_y" in pred["detail"]


def test_malformed_needs_json_still_records_a_failure():
    assert attest_ci.failing_jobs("not json") == []
    r = attest_ci.failed_attestation(commit=HEAD, branch="b", jobs=[], tests=[])
    assert r["predicates"][0]["passed"] is False


def test_mode_failed_posts_the_failed_receipt(monkeypatch):
    sent = []
    monkeypatch.setattr(attest_ci, "_call", lambda url, key, args, **kw: sent.append(args))
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    # The branch lookup would resolve gb.invalid for real; it is the unreachable server (GRPH-2387).
    monkeypatch.setattr(attest_ci, "_search_items", lambda *a, **k: [])
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "k")
    rc = attest_ci.main(["--commit", HEAD, "--branch", "gb/x", "--mode", "failed",
                         "--needs-json", json.dumps({"backend": {"result": "failure"}}),
                         "--text", "GRPH-1 fix"])
    assert rc == 0
    [call] = sent
    assert call["id"] == "GRPH-1"
    assert call["evidence"][0]["predicates"][0]["passed"] is False


# ---- a job killed by its timeout is a timeout, not a missing test (GRPH-1968) ----------

_KILLED = {"jobs": [
    {"name": "Backend tests (SQLite) (2/3)", "conclusion": "failure",
     "startedAt": "2026-11-30T13:09:00Z", "completedAt": "2026-11-30T13:24:12Z",
     "steps": [{"name": "Set up job", "conclusion": "success"},
               {"name": "pytest (this shard)", "conclusion": "cancelled"},
               {"name": "Post Run actions/checkout@v4", "conclusion": "skipped"}]},
    {"name": "Backend tests (SQLite) (1/3)", "conclusion": "failure",
     "startedAt": "2026-11-30T13:09:00Z", "completedAt": "2026-11-30T13:13:00Z",
     "steps": [{"name": "pytest (this shard)", "conclusion": "failure"}]},
    {"name": "Frontend", "conclusion": "success", "steps": []},
]}
_TIMEOUT_LOG = ("##[error]The job running on runner ubuntu-srv-3 has exceeded the maximum "
                "execution time of 15 minutes.\n##[error]The operation was canceled.\n")


def test_a_timed_out_job_is_named_a_timeout_in_the_receipt():
    """Sabotage: return [] from `killed_jobs` and the receipt names the job and no cause,
    which is what gbfleet turned into "no pytest FAILED lines found"."""
    killed = attest_ci.killed_jobs(json.dumps(_KILLED), _TIMEOUT_LOG)
    assert killed == ["Backend tests (SQLite) (2/3) timed out in step 'pytest (this shard)' "
                      "after 15.2 min — killed by its 15-minute timeout-minutes, not a test "
                      "failure"]
    r = attest_ci.failed_attestation(commit=HEAD, branch="gb/x", jobs=["backend-sqlite"],
                                     tests=[], killed=killed)
    assert "timed out: Backend tests (SQLite) (2/3)" in r["predicates"][0]["detail"]


def test_a_job_that_failed_a_test_is_not_called_a_timeout():
    killed = attest_ci.killed_jobs(json.dumps({"jobs": [_KILLED["jobs"][1]]}), "")
    assert killed == []


def test_unreadable_jobs_json_names_nothing():
    assert attest_ci.killed_jobs("not json") == []
    assert attest_ci.killed_jobs('{"jobs": "x"}') == []


def test_mode_failed_writes_the_timeout_to_the_run_summary(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(attest_ci, "_call", lambda url, key, args, **kw: sent.append(args))
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    # The branch lookup would resolve gb.invalid for real; it is the unreachable server (GRPH-2387).
    monkeypatch.setattr(attest_ci, "_search_items", lambda *a, **k: [])
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "k")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps(_KILLED))
    log = tmp_path / "failed.log"
    log.write_text(_TIMEOUT_LOG)
    rc = attest_ci.main(["--commit", HEAD, "--branch", "gb/x", "--mode", "failed",
                         "--needs-json", json.dumps({"backend-sqlite": {"result": "failure"}}),
                         "--log-file", str(log), "--jobs-file", str(jobs),
                         "--text", "GRPH-1 fix"])
    assert rc == 0
    assert "timed out" in sent[0]["evidence"][0]["predicates"][0]["detail"]
    assert "Backend tests (SQLite) (2/3) timed out" in summary.read_text()


def test_the_failure_step_reads_the_jobs_it_names_timeouts_from():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["ci"]["steps"]
    run = next(s for s in steps if "--mode failed" in (s.get("run") or ""))["run"]
    assert "--json jobs > jobs.json" in run and "--jobs-file jobs.json" in run


def test_the_failure_step_runs_only_when_ci_failed():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["ci"]["steps"]
    step = next(s for s in steps if "--mode failed" in (s.get("run") or ""))
    assert "steps.gate_result.outcome == 'failure'" in step.get("if", ""), \
        "the failed-run step must key on the result check, not on any step failing"
    assert any(s.get("id") == "gate_result" for s in steps)


def _timeout(*a, **kw):
    raise TimeoutError("timed out")


def test_a_ledger_timeout_in_post_head_exits_zero_and_attests_no_failure(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(attest_ci, "LEDGER_BACKOFF", 0)
    monkeypatch.setattr(attest_ci, "call_tool", lambda *a, **kw: (sent.append(a), _timeout())[1])
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    # The branch lookup would resolve gb.invalid for real; it is the unreachable server (GRPH-2387).
    monkeypatch.setattr(attest_ci, "_search_items", lambda *a, **k: [])
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "k")
    monkeypatch.setattr(attest_ci.time, "sleep", lambda s: None)
    rc = attest_ci.main(["--commit", HEAD, "--branch", "gb/x", "--mode", "head",
                         "--text", "GRPH-1 fix"])
    out = capsys.readouterr().out
    assert rc == 0
    assert len(sent) == attest_ci.LEDGER_ATTEMPTS  # retried
    assert "::warning" in out and "::error" not in out
    assert all(a[3].get("evidence") is None for a in sent)  # no failure receipt written


def test_a_client_error_is_not_transient_and_still_fails(monkeypatch):
    import urllib.error
    err = urllib.error.HTTPError("u", 401, "no", {}, None)
    assert not attest_ci.is_transient(err)
    assert attest_ci.is_transient(urllib.error.HTTPError("u", 503, "x", {}, None))


# ---- the server's refusal -----------------------------------------------------------

def test_a_failed_head_refusal_says_ci_failed_names_it_and_says_bounce(db, cooldown):
    red = {"kind": "attestation", "adapter": "github-actions", "commit": HEAD,
           "predicates": [{"name": "suite_green", "passed": False,
                           "detail": "CI failed — failing jobs: backend; first failing "
                                     "tests: tests/t.py::test_a"}]}
    msg = _refusal(db, [red])
    assert "CI failed at " + HEAD[:12] in msg
    assert "tests/t.py::test_a" in msg
    assert "bounce" in msg.lower()
    assert "has not reported" not in msg


def test_no_attestation_at_all_still_reads_as_not_reported(db, cooldown):
    msg = _refusal(db, [])
    assert "no CI run has reported suite_green" in msg
    assert "CI failed at" not in msg
    assert "BOUNCE" not in msg


# ---- GRPH-1409: an item sharing the PR's branch is attested too -----------------------

def test_items_recorded_on_the_head_branch_are_found_even_when_the_pr_names_another():
    rows = {"review": [{"id": "GRPH-1359", "branch": "gb/p59h-1"},
                       {"id": "GRPH-5", "branch": "gb/other"}],
            "done": [{"id": "GRPH-1399", "branch": "gb/p59h-1"}]}

    def search(url, key, status, **_):
        return rows.get(status, [])

    assert attest_ci.items_on_branch("u", "k", "gb/p59h-1", search=search) == [
        "GRPH-1359", "GRPH-1399"]
    assert attest_ci.items_on_branch("u", "k", "", search=search) == []


# ---- GRPH-1416: a run still in progress is a wait, not a dead end ---------------------

def _started(commit=HEAD, ref="https://ci/runs/42/attempts/1"):
    return {"kind": "attestation", "adapter": "github-actions", "commit": commit,
            "run_ref": ref, "predicates": [{"name": "ci_in_progress", "passed": True,
                                            "detail": "CI run started"}]}


def _refusal_exc(db, evidence):
    item = items_svc.create_item(db, project_id="core", title="Built it")
    items_svc.update_item(db, item.id, evidence=[PR, *evidence])
    item.pr_linked_at = utcnow() - timedelta(seconds=3600)
    db.commit()
    with pytest.raises(items_svc.PRCooldown) as exc:
        items_svc.refuse_if_pr_cooling_down(db, item, [], commit=HEAD)
    return exc.value


def test_past_cooldown_with_a_run_in_progress_names_the_run_and_is_not_a_dead_end(db, cooldown):
    exc = _refusal_exc(db, [_started()])
    msg = str(exc)
    assert not isinstance(exc, items_svc.PRCINotGreen)
    assert "waiting on CI run https://ci/runs/42/attempts/1, in progress" in msg
    assert "cooldown over" not in msg and "Waiting will not change" not in msg


def test_a_finished_run_is_not_reported_as_in_progress(db, cooldown):
    red = {"kind": "attestation", "adapter": "github-actions", "commit": HEAD,
           "predicates": [{"name": "suite_green", "passed": False, "detail": "CI failed"}]}
    green_other = {"kind": "attestation", "adapter": "github-actions", "commit": HEAD,
                   "predicates": [{"name": "suite_green", "passed": False, "detail": "x"}]}
    assert items_svc.ci_run_in_progress([_started(), red], [HEAD]) is None
    assert items_svc.ci_run_in_progress([_started(), green_other, _started(ref="r2")],
                                        [HEAD]) is not None
    assert items_svc.ci_run_in_progress([_started(commit="f" * 40)], [HEAD]) is None


def test_no_started_marker_keeps_the_silent_ci_wording(db, cooldown):
    msg = _refusal(db, [])
    assert "cooldown is over" in msg and "in progress" not in msg


def test_a_started_marker_is_not_a_verdict():
    """Bounce on GRPH-1416: the marker's predicate is `passed: True`, so it read as a valid
    attestation — a running (or since red) CI run opened the completion gate."""
    red = {"kind": "attestation", "adapter": "github-actions", "commit": HEAD,
           "predicates": [{"name": "suite_green", "passed": False, "detail": "CI failed"}]}
    assert not items_svc.has_valid_attestation([_started()], commit=HEAD)
    assert not items_svc.has_valid_attestation([_started(), red], commit=HEAD)
    assert items_svc.attested_predicates([_started()], commit=HEAD) == set()
    assert items_svc.attestation_receipts([_started(), red]) == [red]


def test_started_then_red_at_head_is_refused_as_failing(db, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 0, raising=False)
    red = {"kind": "attestation", "adapter": "github-actions", "commit": HEAD,
           "predicates": [{"name": "suite_green", "passed": False, "detail": "CI failed"}]}
    item = items_svc.create_item(db, project_id="core", title="Built it")
    items_svc.update_item(db, item.id, evidence=[_started(), red])
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done", head_commit=HEAD)
    assert "suite_green as failing" in str(exc.value)
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done")
    assert "suite_green as failing" in str(exc.value)


def test_a_started_marker_alone_does_not_open_the_gate(db, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 0, raising=False)
    item = items_svc.create_item(db, project_id="core", title="Built it")
    items_svc.update_item(db, item.id, evidence=[_started()])
    with pytest.raises(items_svc.MissingAttestation) as exc:
        items_svc.update_item(db, item.id, status="done", head_commit=HEAD)
    assert "nothing has attested it" in str(exc.value)


# ---- the watchdog's "running" lines reach the receipt (GRPH-2388) -----------------------

_SHARD_ID = "7001"
#: `gh run view <id> --json jobs` carries each job's `databaseId`; the log is asked for by it.
_KILLED_IDS = {"jobs": [dict(_KILLED["jobs"][0], databaseId=7001),
                        dict(_KILLED["jobs"][1], databaseId=7002),
                        dict(_KILLED["jobs"][2], databaseId=7003)]}


def _job_log(*lines: str) -> str:
    """A job's log file as the REST endpoint serves it: BOM, a timestamp on every line."""
    return "﻿" + "".join(f"2026-11-30T13:18:{i % 60:02d}.1234567Z {line}\n"
                              for i, line in enumerate(lines))


_DUMPED = _job_log(
    "........................................ [ 94%]",
    "##[group]stackdump at 540s: running test and every thread's stack, per pytest process",
    "=== pid 4101 running: tests/test_fleet.py::test_wave_drains[postgres]",
    "Thread 0x00007f0001 (most recent call first):",
    '  File "/w/backend/app/db.py", line 88 in checkout',
    "=== pid 4102 running: ?",
    "##[endgroup]",
    "##[group]stackdump at 690s: running test and every thread's stack, per pytest process",
    "=== pid 4101 running: tests/test_fleet.py::test_wave_drains[postgres]",
    "=== pid 4102 running: tests/test_items.py::test_claim",
    "##[endgroup]",
    "##[error]The job running on runner ubuntu-srv-3 has exceeded the maximum execution "
    "time of 15 minutes.",
)
_QUIET = _job_log("........................................ [ 12%]",
                  "##[error]The operation was canceled.")
_NOT_KNOWN = "so whether the stack-dump watchdog fired is not known"


def _killed(job_logs) -> str:
    [entry] = attest_ci.killed_jobs(json.dumps(_KILLED_IDS), "", job_logs)
    return entry


def test_the_receipt_names_the_tests_the_watchdog_saw_running():
    """Sabotage: make `watchdog_running` return None and the node ids vanish from the receipt
    — the seat is back to "killed by its timeout" with no test to look at."""
    entry = _killed({_SHARD_ID: (_DUMPED, "")})
    assert entry.endswith(" — running when the stack-dump watchdog fired: "
                          "tests/test_fleet.py::test_wave_drains[postgres], "
                          "tests/test_items.py::test_claim")
    # The job's own log names its bound, with nothing in --log-failed's output.
    assert "killed by its 15-minute timeout-minutes" in entry
    detail = attest_ci.failed_attestation(commit=HEAD, branch="gb/x", jobs=["backend-sqlite"],
                                          tests=[], killed=[entry])["predicates"][0]["detail"]
    assert "tests/test_fleet.py::test_wave_drains[postgres]" in detail
    assert "tests/test_items.py::test_claim" in detail
    assert "Thread 0x" not in detail and "checkout" not in detail and "?" not in detail


def test_a_log_that_was_read_and_has_no_dump_says_the_watchdog_did_not_fire():
    entry = _killed({_SHARD_ID: (_QUIET, "")})
    assert entry.endswith(" — the stack-dump watchdog did not fire (its job log was read and "
                          "has no dump)")
    assert _NOT_KNOWN not in entry


def test_a_job_log_that_could_not_be_read_is_not_called_a_silent_watchdog():
    """The bounce on 7cda3e1c: an unread log read "the stack-dump watchdog did not fire",
    which tells a seat the shard died before the first dump. Sabotage: let a `None` log fall
    through to `watchdog_running("")` and this and the two tests below fail."""
    entry = _killed({_SHARD_ID: (None, "`gh api` exited 1: HTTP 404: Not Found")})
    assert entry.endswith(" — its job log could not be read (`gh api` exited 1: HTTP 404: "
                          f"Not Found), {_NOT_KNOWN}")
    assert "did not fire" not in entry


def test_a_killed_job_whose_log_was_never_asked_for_is_not_called_silent_either():
    # Selected by nothing: the fetch map has other jobs in it, or none at all.
    for job_logs in ({}, {"7002": (_DUMPED, "")}):
        entry = _killed(job_logs)
        assert f"could not be read (it was not asked for), {_NOT_KNOWN}" in entry
        assert "did not fire" not in entry and "test_wave_drains" not in entry
    # The job list gave the killed job no id to ask by.
    no_id = attest_ci.killed_jobs(json.dumps(_KILLED), "", {_SHARD_ID: (_DUMPED, "")})[0]
    assert f"could not be read (the run's job list gave no job id), {_NOT_KNOWN}" in no_id
    assert "did not fire" not in no_id


def test_a_caller_that_asked_for_no_job_log_gets_the_entry_it_always_got():
    assert "watchdog" not in attest_ci.killed_jobs(json.dumps(_KILLED_IDS), _TIMEOUT_LOG)[0]


def test_a_watchdog_that_fired_between_tests_is_not_called_silent():
    log = _job_log("##[group]stackdump at 540s: x", "=== pid 1 running: ?", "##[endgroup]")
    assert _killed({_SHARD_ID: (log, "")}).endswith(
        " — the stack-dump watchdog fired with no test running")
    # As the script prints it, before the runner rewrites the group marker.
    assert attest_ci.watchdog_running("::group::stackdump at 540s: x\n") == []


def test_watchdog_words_quoted_inside_other_output_are_not_read_as_a_running_test():
    """This file's own fixtures, printed in an assertion diff by a shard that then wedged."""
    log = _job_log("E     - === pid 4101 running: tests/test_a.py::test_quoted",
                   "    '=== pid 4101 running: tests/test_a.py::test_quoted',",
                   "E   AssertionError: ##[group]stackdump at 540s: x")
    assert attest_ci.watchdog_running(log) is None
    coloured = _job_log("\x1b[31m=== pid 9 running: tests/test_a.py::test_b\x1b[0m")
    assert attest_ci.watchdog_running(coloured) == ["tests/test_a.py::test_b"]


# ---- reading a job's own log -----------------------------------------------------------

class _Gh:
    """Stands in for `subprocess.run`: answers in order, records what was asked."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        code, out, err = answer
        return attest_ci.subprocess.CompletedProcess(cmd, code, out, err)


def _read(gh, job="7001", repo="asc-me/graphban"):
    return attest_ci.job_log(repo, job, run=gh, sleep=lambda s: None)


def test_a_job_log_is_asked_for_by_job_id_from_the_rest_endpoint():
    gh = _Gh((0, _DUMPED, ""))
    assert _read(gh) == (_DUMPED, "")
    assert gh.calls == [["gh", "api", "repos/asc-me/graphban/actions/jobs/7001/logs",
                         "--allow-escape-sequences"]]


def test_a_refused_job_log_is_retried_and_then_reported_with_what_gh_said():
    gh = _Gh((1, "", "gh: Not Found (HTTP 404)\n"), (1, "", "gh: Not Found (HTTP 404)\n"))
    assert _read(gh) == (None, "`gh api` exited 1: gh: Not Found (HTTP 404)")
    assert len(gh.calls) == attest_ci.GH_LOG_ATTEMPTS
    # A second answer that works is the log.
    assert _read(_Gh((1, "", "HTTP 502"), (0, _QUIET, ""))) == (_QUIET, "")


def test_every_way_a_job_log_goes_unread_names_itself():
    T = attest_ci.subprocess.TimeoutExpired(["gh"], 45)
    assert _read(_Gh(FileNotFoundError("gh")))[1] == "`gh` is not installed on the runner"
    assert _read(_Gh(T, T)) == (None, "`gh api` gave no answer in 45s")
    # Exit 0 and nothing in it is not a log that was read.
    assert _read(_Gh((0, " \n", ""), (0, "", ""))) == (None, "the job log came back empty")
    assert _read(_Gh(), job="") == (None, "the run's job list gave no job id")
    assert _read(_Gh(), job="7001; rm -rf /")[0] is None
    assert _read(_Gh(), repo="") == (None, "no repository was named to read it from")


def test_a_gh_that_does_not_know_the_escape_flag_is_asked_without_it():
    gh = _Gh((1, "", "unknown flag: --allow-escape-sequences\n"), (0, _DUMPED, ""))
    assert _read(gh) == (_DUMPED, "")
    assert gh.calls[1] == ["gh", "api", "repos/asc-me/graphban/actions/jobs/7001/logs"]


def test_every_red_job_is_read_once_killed_first_and_within_the_budget():
    asked = []

    def fetch(repo, jid):
        asked.append((repo, jid))
        return ("log", "")

    jobs = {"jobs": [_KILLED_IDS["jobs"][1], _KILLED_IDS["jobs"][2], _KILLED_IDS["jobs"][0],
                     {"name": "no id", "conclusion": "cancelled"}]}
    got = attest_ci.red_job_logs(json.dumps(jobs), "o/r", fetch=fetch)
    # The green job is not read; the killed shard is read before the one that failed a test.
    assert asked == [("o/r", "7001"), ("o/r", "7002")] and set(got) == {"7001", "7002"}
    assert attest_ci.red_job_logs("not json", "o/r", fetch=fetch) == {}

    ticks = iter([0.0, 1.0, 500.0])
    late = attest_ci.red_job_logs(json.dumps(jobs), "o/r", fetch=fetch,
                                  clock=lambda: next(ticks), budget=180.0)
    assert late["7001"] == ("log", "")
    assert late["7002"][0] is None and "ran out" in late["7002"][1]


# ---- end to end through `main` ---------------------------------------------------------

def _run_failed(monkeypatch, tmp_path, *extra, fetch=None):
    sent, asked = [], []
    monkeypatch.setattr(attest_ci, "_call", lambda url, key, args, **kw: sent.append(args))
    monkeypatch.setattr(attest_ci, "_search_items", lambda *a, **k: [])
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "k")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    def job_log(repo, jid, **kw):
        asked.append((repo, jid))
        return fetch(jid)

    monkeypatch.setattr(attest_ci, "job_log", job_log)
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps(_KILLED_IDS))
    assert attest_ci.main(["--commit", HEAD, "--branch", "gb/x", "--mode", "failed",
                           "--jobs-file", str(jobs), "--text", "GRPH-1 fix", *extra]) == 0
    return sent[0]["evidence"][0]["predicates"][0]["detail"], asked


def test_mode_failed_carries_the_watchdog_node_ids_to_the_ledger(monkeypatch, tmp_path):
    failed_shard = _job_log(
        "\x1b[31mFAILED\x1b[0m tests/test_sharding.py::test_weights - AssertionError: boom",
        "1 failed, 40 passed in 200.1s")
    detail, asked = _run_failed(
        monkeypatch, tmp_path, "--repo", "asc-me/graphban",
        fetch=lambda jid: ({"7001": _DUMPED, "7002": failed_shard}[jid], ""))
    assert asked == [("asc-me/graphban", "7001"), ("asc-me/graphban", "7002")]
    assert "running when the stack-dump watchdog fired: " \
           "tests/test_fleet.py::test_wave_drains[postgres], tests/test_items.py::test_claim" \
           in detail
    # The step's own run is still in progress, so `--log-failed` gave nothing: the failing
    # test is named from the failed job's own log, timestamp and colour stripped.
    assert "first failing tests: tests/test_sharding.py::test_weights" in detail


def test_mode_failed_says_a_job_log_was_not_read_in_the_receipt_and_the_run(
        monkeypatch, tmp_path, capsys):
    detail, _ = _run_failed(monkeypatch, tmp_path, "--repo", "asc-me/graphban",
                            fetch=lambda jid: (None, "`gh api` exited 1: HTTP 403"))
    assert f"its job log could not be read (`gh api` exited 1: HTTP 403), {_NOT_KNOWN}" in detail
    assert "did not fire" not in detail
    assert ("::warning title=Job log not read::Backend tests (SQLite) (2/3): "
            "`gh api` exited 1: HTTP 403") in capsys.readouterr().out


def test_mode_failed_without_a_repo_reads_no_job_log_and_claims_nothing(monkeypatch, tmp_path):
    detail, asked = _run_failed(monkeypatch, tmp_path, fetch=lambda jid: (_DUMPED, ""))
    assert asked == [] and "watchdog" not in detail and "timed out" in detail


def test_the_failure_step_has_the_script_read_each_red_jobs_own_log():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["ci"]["steps"]
    step = next(s for s in steps if "--mode failed" in (s.get("run") or ""))
    assert '--repo "$GITHUB_REPOSITORY"' in step["run"]
    assert "--jobs-file jobs.json" in step["run"]
    # `gh api` reads the job log with the run's own token.
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    # The shell no longer selects jobs or greps their logs: one selection, in the script,
    # so the jobs it fetched and the jobs it reports cannot differ.
    assert "watchdog.log" not in step["run"] and "jq " not in step["run"]


# ---- the receipt carries each test's error text and the total (GRPH-2918) --------------
#
# Run 51633753188 posted five test ids and no error: a fleet seat cannot run `gh`, so it
# could not class the red. The receipt is all such a reader has.

_SEVEN_RED = "\n".join([
    "FAILED backend/tests/test_a.py::test_one - OSError: [Errno 28] No space left on device",
    "FAILED backend/tests/test_a.py::test_two - AssertionError: assert 1 == 2",
    "ERROR backend/tests/test_b.py::test_three",
    "FAILED backend/tests/test_b.py::test_four - " + "x" * 500,
    "FAILED backend/tests/test_c.py::test_five - KeyError: 'k'",
    "FAILED backend/tests/test_c.py::test_six - ValueError: six",
    "FAILED backend/tests/test_c.py::test_seven - ValueError: seven",
    "FAILED backend/tests/test_a.py::test_one - OSError: [Errno 28] No space left on device",
    "=========== 6 failed, 1 error, 40 passed in 12.30s ===========",
]) + "\n"


def test_the_report_keeps_each_tests_error_line_bounded_and_counts_every_failure():
    named, total = attest_ci.failing_test_report(_SEVEN_RED)
    assert total == 7
    assert [t for t, _ in named] == [
        "backend/tests/test_a.py::test_one", "backend/tests/test_a.py::test_two",
        "backend/tests/test_b.py::test_three", "backend/tests/test_b.py::test_four",
        "backend/tests/test_c.py::test_five"]
    msgs = dict(named)
    assert msgs["backend/tests/test_a.py::test_one"] == \
        "OSError: [Errno 28] No space left on device"
    assert msgs["backend/tests/test_b.py::test_three"] == ""
    long = msgs["backend/tests/test_b.py::test_four"]
    assert len(long) == attest_ci.MAX_MESSAGE and long.endswith("…")
    # The id-only reader is unchanged.
    assert attest_ci.failing_tests(_SEVEN_RED) == [t for t, _ in named]


def test_mode_failed_receipt_carries_messages_total_and_absent_message(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(attest_ci, "_call", lambda url, key, args, **kw: sent.append(args))
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "k")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    monkeypatch.setattr(attest_ci, "_search_items", lambda *a, **k: [])
    log = tmp_path / "ci.log"
    log.write_text(_SEVEN_RED)
    assert attest_ci.main(["--commit", HEAD, "--branch", "gb/x", "--mode", "failed",
                           "--log-file", str(log), "--text", "GRPH-1 fix"]) == 0
    detail = sent[0]["evidence"][0]["predicates"][0]["detail"]
    assert "backend/tests/test_a.py::test_one — OSError: [Errno 28] No space left on device" \
        in detail
    assert "backend/tests/test_a.py::test_two — AssertionError: assert 1 == 2" in detail
    assert f"backend/tests/test_b.py::test_three — {attest_ci.NO_MESSAGE}" in detail
    assert "x" * attest_ci.MAX_MESSAGE not in detail
    assert "7 tests failed in total, 5 named" in detail
    assert "test_six" not in detail


def test_no_total_is_claimed_when_every_failure_is_named():
    named, total = attest_ci.failing_test_report(
        "FAILED t.py::test_a - boom\nFAILED t.py::test_b\n")
    r = attest_ci.failed_attestation(commit=HEAD, branch="b", jobs=[],
                                     tests=[t for t, _ in named], errors=dict(named),
                                     total=total)
    detail = r["predicates"][0]["detail"]
    assert "in total" not in detail
    assert f"errors: t.py::test_a — boom | t.py::test_b — {attest_ci.NO_MESSAGE}" in detail


def test_readers_still_find_the_test_ids_after_the_unchanged_prefix(db, cooldown):
    """The backend bounce reason carries the receipt's detail verbatim, and a reader splitting
    `first failing tests: <id>, <id>` up to the next `; ` still gets exactly the ids."""
    named, total = attest_ci.failing_test_report(_SEVEN_RED)
    r = attest_ci.failed_attestation(commit=HEAD, branch="gb/x", jobs=["backend"],
                                     tests=[t for t, _ in named], errors=dict(named),
                                     total=total)
    detail = r["predicates"][0]["detail"]
    ids = detail.split("first failing tests: ", 1)[1].split("; ", 1)[0].split(", ")
    assert ids == [t for t, _ in named]
    refusal = _refusal(db, [r])
    assert "first failing tests: " + ", ".join(ids) in refusal
    assert "OSError: [Errno 28] No space left on device" in refusal
    assert "7 tests failed in total, 5 named" in refusal


# ---- a red job with no test to name says why (GRPH-3088) --------------------------------
#
# Run 51852527978 posted `failing jobs: backend-sqlite` and nothing more. The reason was only
# in the run's annotations, which a fleet seat cannot open.

_ONE_RED = {"jobs": [{"name": "Backend tests (SQLite) (2/3)", "databaseId": 7002,
                      "conclusion": "failure",
                      "steps": [{"name": "Set up job", "conclusion": "success"},
                                {"name": "pytest (this shard)", "conclusion": "failure"},
                                {"name": "Host OOM kills during this job",
                                 "conclusion": "success"}]}]}


def _red_receipt(monkeypatch, tmp_path, jobs, answer) -> str:
    monkeypatch.setattr(sys.modules[__name__], "_KILLED_IDS", jobs)
    detail, _ = _run_failed(monkeypatch, tmp_path, "--repo", "asc-me/graphban",
                            "--needs-json", '{"backend-sqlite": {"result": "failure"}}',
                            fetch=lambda jid: answer)
    assert "failing jobs: backend-sqlite; " in detail
    return detail


def test_a_failed_job_whose_log_was_not_read_says_so_in_the_receipt(monkeypatch, tmp_path):
    """Sabotage: drop `unnamed=unnamed` from `main`. The receipt is the job name alone."""
    detail = _red_receipt(monkeypatch, tmp_path, _ONE_RED,
                          (None, "`gh api` exited 1: HTTP 403"))
    assert ("no failing test named: Backend tests (SQLite) (2/3) failed in step 'pytest (this "
            "shard)' — its job log could not be read (`gh api` exited 1: HTTP 403)") in detail
    assert "was read" not in detail


def test_a_failed_job_whose_log_has_no_failed_line_quotes_the_runners_error(
        monkeypatch, tmp_path):
    log = _job_log("bringing up nodes...", "INTERNALERROR> worker 'gw2' crashed; giving up",
                   "##[error]Process completed with exit code 3.", "Post job cleanup.")
    detail = _red_receipt(monkeypatch, tmp_path, _ONE_RED, (log, ""))
    assert "its job log was read and has no pytest FAILED or ERROR line" in detail
    assert "Process completed with exit code 3." in detail
    # `; ` separates the receipt's parts, so a quoted line may not carry one.
    assert "INTERNALERROR> worker 'gw2' crashed, giving up" in detail
    assert "could not be read" not in detail


def test_a_job_list_that_could_not_be_read_says_no_log_was_asked_for(monkeypatch, tmp_path):
    detail = _red_receipt(monkeypatch, tmp_path, {}, ("unused", ""))
    assert "no failing test named: the run's job list could not be read" in detail


def test_a_job_whose_test_is_named_gives_no_reason(monkeypatch, tmp_path):
    detail = _red_receipt(monkeypatch, tmp_path, _ONE_RED,
                          (_job_log("FAILED tests/t.py::test_a - boom"), ""))
    assert "first failing tests: tests/t.py::test_a" in detail
    assert attest_ci.UNNAMED_PREFIX not in detail


def test_only_the_job_without_a_name_gives_a_reason_and_killed_jobs_keep_their_own():
    jobs = {"jobs": [
        {"name": "a", "databaseId": 1, "conclusion": "failure"},
        {"name": "b", "databaseId": 2, "conclusion": "failure"},
        {"name": "c", "databaseId": 3, "conclusion": "cancelled"},
        {"name": "d", "conclusion": "failure"}]}
    got = attest_ci.unnamed_failures(json.dumps(jobs), {
        "1": ("FAILED t.py::test_a - boom\n", ""), "2": ("quiet\n", ""), "3": ("cut\n", "")})
    assert [g.split(" — ")[0] for g in got] == ["b", "d"]
    assert "the log has no ##[error] line" in got[0]
    assert "the run's job list gave no job id" in got[1]
    many = {"jobs": [{"name": f"j{i}", "databaseId": i, "conclusion": "failure"}
                     for i in range(1, 9)]}
    got = attest_ci.unnamed_failures(json.dumps(many), {})
    assert len(got) == attest_ci.MAX_UNNAMED + 1 and got[-1].startswith("3 more red jobs")


def test_the_server_knows_the_words_the_receipt_uses():
    """The bounce of a held head checks for these words before it says CI gave no reason."""
    from app.services import fleet as fleet_svc
    assert attest_ci.UNNAMED_PREFIX in fleet_svc.CI_RED_CAUSE_MARKS
    detail = attest_ci.failed_attestation(
        commit=HEAD, branch="b", jobs=["j"], tests=["t.py::a"],
        killed=["k"])["predicates"][0]["detail"]
    assert all(m in detail for m in fleet_svc.CI_RED_CAUSE_MARKS
               if m != attest_ci.UNNAMED_PREFIX)
