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

_SHARD = "Backend tests (SQLite) (2/3)"
_STEP = "pytest (this shard)"
# What `gh run view --job <id> --log | grep ...` leaves: tab-prefixed, two dumps.
_WATCHDOG_LOG = "".join(f"{_SHARD}\t{_STEP}\t2026-11-30T13:18:0{i}.0Z {line}\n" for i, line in
                        enumerate([
    "##[group]stackdump at 540s: running test and every thread's stack, per pytest process",
    "=== pid 4101 running: backend/tests/test_fleet.py::test_wave_drains[postgres]",
    "=== pid 4102 running: ?",
    "##[group]stackdump at 690s: running test and every thread's stack, per pytest process",
    "=== pid 4101 running: backend/tests/test_fleet.py::test_wave_drains[postgres]",
    "=== pid 4102 running: backend/tests/test_items.py::test_claim",
]))


def test_the_receipt_names_the_tests_the_watchdog_saw_running():
    """Sabotage: make `watchdog_running` return {} and the node ids vanish from the receipt —
    the seat is back to "killed by its timeout" with no test to look at."""
    killed = attest_ci.killed_jobs(json.dumps(_KILLED), _TIMEOUT_LOG, _WATCHDOG_LOG)
    [entry] = killed
    assert entry.endswith(
        " — running when the stack-dump watchdog fired: "
        "backend/tests/test_fleet.py::test_wave_drains[postgres], "
        "backend/tests/test_items.py::test_claim")
    detail = attest_ci.failed_attestation(commit=HEAD, branch="gb/x", jobs=["backend-sqlite"],
                                          tests=[], killed=killed)["predicates"][0]["detail"]
    assert "backend/tests/test_fleet.py::test_wave_drains[postgres]" in detail
    assert "backend/tests/test_items.py::test_claim" in detail
    assert "Thread 0x" not in detail and "?" not in detail


def test_a_killed_job_the_watchdog_never_fired_in_says_so():
    killed = attest_ci.killed_jobs(json.dumps(_KILLED), _TIMEOUT_LOG, "")
    assert killed[0].endswith(" — the stack-dump watchdog did not fire (no `=== pid N "
                              "running:` line in its log)")
    other = f"Backend tests (SQLite) (3/3)\t{_STEP}\t2026-11-30T13:18:00Z === pid 9 running: a::b\n"
    assert "did not fire" in attest_ci.killed_jobs(json.dumps(_KILLED), "", other)[0]


def test_a_watchdog_that_fired_between_tests_is_not_called_silent():
    log = f"{_SHARD}\t{_STEP}\tT ##[group]stackdump at 540s: x\n{_SHARD}\t{_STEP}\tT === pid 1 running: ?\n"
    assert attest_ci.killed_jobs(json.dumps(_KILLED), "", log)[0].endswith(
        " — the stack-dump watchdog fired with no test running")


def test_an_unprefixed_watchdog_block_is_read_as_the_killed_jobs_own():
    """The script's raw output, pasted without gh's `job\\tstep\\t` prefix."""
    block = ("::group::stackdump at 540s: running test and every thread's stack\n"
             "=== pid 77 running: backend/tests/test_a.py::test_b\n"
             "Thread 0x0001 (most recent call first):\n  File \"x.py\", line 1 in f\n"
             "::endgroup::\n")
    assert attest_ci.watchdog_running(block) == {"": ["backend/tests/test_a.py::test_b"]}
    assert attest_ci.killed_jobs(json.dumps(_KILLED), "", block)[0].endswith(
        "fired: backend/tests/test_a.py::test_b")


def test_mode_failed_carries_the_watchdog_node_ids_to_the_ledger(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(attest_ci, "_call", lambda url, key, args, **kw: sent.append(args))
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "k")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps(_KILLED))
    wd = tmp_path / "watchdog.log"
    wd.write_text(_WATCHDOG_LOG)
    assert attest_ci.main(["--commit", HEAD, "--branch", "gb/x", "--mode", "failed",
                           "--jobs-file", str(jobs), "--watchdog-log", str(wd),
                           "--text", "GRPH-1 fix"]) == 0
    detail = sent[0]["evidence"][0]["predicates"][0]["detail"]
    assert "test_fleet.py::test_wave_drains[postgres]" in detail


def test_the_failure_step_reads_the_killed_jobs_logs_for_the_watchdog():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["ci"]["steps"]
    run = next(s for s in steps if "--mode failed" in (s.get("run") or ""))["run"]
    assert "gh run view --job" in run and "running: " in run
    assert "--watchdog-log watchdog.log" in run
