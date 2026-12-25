"""GRPH-3025: clean scans + a failed attestation write is not a branch defect.

Sabotage: make `_take_attestation_failure` return False and
`test_attestation_write_failure_reruns_and_never_bounces` fails — the item is bounced.

GRPH-3027: a rerun GitHub refused reran nothing, so it is not one of the head's reruns.
Sabotage: have `_rerun_jobs` take every job whatever gh answered and the five
`refused` tests below fail — three refusals use up the reruns and the job is never rerun.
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


#: What `gh run rerun --job` prints, exit 1, while the job's run is still in progress.
ALREADY_RUNNING = "run 9 cannot be rerun; This workflow is already running"
FLAKE = "ConnectionResetError: [Errno 104] Connection reset by peer\n"


class _GitHub:
    """A PR whose Security scans job is red.

    `running` puts another job of the same run in progress, which is when `ci_rollup` already
    reads red. `refusal` is what `gh run rerun` answers with exit 1; "" takes the rerun.
    """

    def __init__(self, log):
        self.log, self.running, self.refusal = log, False, ""
        self.calls: list = []
        self.events: list = []

    def gh(self, repo, *args, **kw):
        self.calls.append(args)
        if args[0] == "pr":
            rollup = [{"name": "Security scans", "conclusion": "FAILURE",
                       "detailsUrl": "https://github.com/o/r/actions/runs/9/job/77"},
                      {"name": "Backend tests", "detailsUrl":
                       "https://github.com/o/r/actions/runs/9/job/78",
                       **({"status": "IN_PROGRESS", "conclusion": ""} if self.running else
                          {"status": "COMPLETED", "conclusion": "SUCCESS"})}]
            return _cp(json.dumps({"statusCheckRollup": rollup}))
        if args[0] == "api":
            return _cp(self.log)
        if args[:2] == ("run", "rerun") and self.refusal:
            return _cp(rc=1, err=self.refusal)
        return _cp()

    def reruns(self) -> int:
        return len([a for a in self.calls if a[:2] == ("run", "rerun")])

    def said(self, event: str) -> list[str]:
        return [detail for name, detail in self.events if name == event]


def _github(monkeypatch, log) -> _GitHub:
    hub = _GitHub(log)
    monkeypatch.setattr(propose, "_gh", hub.gh)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", HEAD, "Security scans"))
    monkeypatch.setattr(until.observe, "emit",
                        lambda name, **k: hub.events.append((name, k.get("detail", ""))))
    return hub


def _forge(monkeypatch, log):
    return _github(monkeypatch, log).calls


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


def test_a_refused_rerun_is_not_counted_and_a_later_pass_asks_again(monkeypatch):
    hub = _github(monkeypatch, _log(scans_passed=True))
    planner, logged = _Planner(), set()
    hub.refusal = "HTTP 503: Service Unavailable"
    for _ in range(until_merge.RERUN_REFUSED_LIMIT - 1):
        assert _read(planner, logged) == ([], [ROW], [])
    assert not hub.said("review_ci_attestation_rerun")
    [refused] = hub.said("review_ci_attestation_rerun_refused")
    assert "HTTP 503: Service Unavailable" in refused and "Not counted as a rerun" in refused
    hub.refusal = ""
    for _ in range(until_merge.ATTEST_RERUN_LIMIT + 2):
        assert _read(planner, logged) == ([], [ROW], [])
    # Every one of the head's reruns was a rerun GitHub took.
    took = hub.said("review_ci_attestation_rerun")
    assert [d.rsplit("(", 1)[1] for d in took] == ["1/3)", "2/3)", "3/3)"]
    assert hub.reruns() == until_merge.RERUN_REFUSED_LIMIT - 1 + until_merge.ATTEST_RERUN_LIMIT
    assert "after 3 reruns" in hub.said("review_ci_attestation_held")[0]


def test_a_job_refused_while_its_run_is_in_progress_is_rerun_once_the_run_has_finished(
        monkeypatch):
    """The probe in GRPH-3027: Security scans red, Backend tests of the same run still going."""
    hub = _github(monkeypatch, _log(scans_passed=True))
    planner, logged = _Planner(), set()
    hub.running, hub.refusal = True, ALREADY_RUNNING
    passes = until_merge.ATTEST_RERUN_LIMIT + until_merge.RERUN_REFUSED_LIMIT + 2
    for _ in range(passes):
        assert _read(planner, logged) == ([], [ROW], [])
    assert hub.reruns() == passes  # asked every pass, refused every pass
    assert not hub.said("review_ci_attestation_rerun")
    assert not hub.said("review_ci_attestation_held")
    [refused] = hub.said("review_ci_attestation_rerun_refused")
    assert ALREADY_RUNNING in refused and "still in progress" in refused
    hub.running, hub.refusal = False, ""
    assert _read(planner, logged) == ([], [ROW], [])
    assert hub.calls[-1] == ("run", "rerun", "--job", "77")
    [took] = hub.said("review_ci_attestation_rerun")
    assert took.endswith("rerun 77 (1/3)")
    assert [tool for tool, _ in planner.calls] == ["update_item"]  # the note; never a bounce


def test_reruns_refused_with_every_job_finished_end_in_a_hold_that_says_so(monkeypatch):
    hub = _github(monkeypatch, _log(scans_passed=True))
    planner, logged = _Planner(), set()
    hub.refusal = "HTTP 403: Resource not accessible by integration"
    for _ in range(until_merge.RERUN_REFUSED_LIMIT + 3):
        assert _read(planner, logged) == ([], [ROW], [])
    assert hub.reruns() == until_merge.RERUN_REFUSED_LIMIT  # then GitHub is not asked again
    assert not hub.said("review_ci_attestation_rerun")
    [held] = hub.said("review_ci_attestation_held")
    assert "GitHub refused its rerun 3 times" in held and "not bounced" in held
    assert "bounce" not in [tool for tool, _ in planner.calls]


def test_a_refused_transport_flake_rerun_does_not_use_up_the_one_rerun(monkeypatch):
    hub = _github(monkeypatch, FLAKE)
    planner, logged = _Planner(), set()
    hub.running, hub.refusal = True, ALREADY_RUNNING
    for _ in range(until_merge.RERUN_REFUSED_LIMIT + 2):
        assert _read(planner, logged) == ([], [ROW], [])
    assert not hub.said("review_ci_flake_rerun")
    assert ALREADY_RUNNING in hub.said("review_ci_flake_rerun_refused")[0]
    hub.running = False  # the run has finished; one more refusal, then GitHub takes it
    assert _read(planner, logged) == ([], [ROW], [])
    hub.refusal = ""
    assert _read(planner, logged) == ([], [ROW], [])
    assert len(hub.said("review_ci_flake_rerun")) == 1
    assert "bounce" not in [tool for tool, _ in planner.calls]
    asked = hub.reruns()
    # GRPH-1501 as before: the one rerun is spent, a second red at this head goes back.
    assert _read(planner, logged) == ([], [], [ROW])
    assert hub.reruns() == asked
    assert "bounce" in [tool for tool, _ in planner.calls]


def test_a_transport_flake_nobody_can_rerun_is_bounced_not_held_forever(monkeypatch):
    hub = _github(monkeypatch, FLAKE)
    planner, logged = _Planner(), set()
    hub.refusal = "HTTP 403: Resource not accessible by integration"
    for _ in range(until_merge.RERUN_REFUSED_LIMIT - 1):
        assert _read(planner, logged) == ([], [ROW], [])
    assert _read(planner, logged) == ([], [], [ROW])
    assert "bounce" in [tool for tool, _ in planner.calls]
    assert hub.reruns() == until_merge.RERUN_REFUSED_LIMIT
    assert "not asked again" in hub.said("review_ci_flake_rerun_refused")[-1]
    assert not hub.said("review_ci_flake_rerun")


# GRPH-3028. Two transport-flake jobs in one run: GitHub takes the first rerun and refuses the
# second while the run is in progress. A taken rerun opens a new run attempt, and that attempt
# lists EVERY job under a new id (rerun or carried), as GitHub does.
# Sabotage: key the pending marker by job id again and the held-under-a-new-id read bounces.
FLAKE = "Connection reset by peer\n"


class _Run:
    """One Actions run of jobs `a` and `b`; each taken rerun is a new attempt with new ids."""

    def __init__(self, refuse_while_running=True):
        self.attempt = 1
        self.running: set = set()          # job names in progress in this attempt
        self.red = {"a", "b"}              # job names that read FAILURE
        self.refuse_while_running = refuse_while_running

    def id(self, name):
        return f"{self.attempt}{'ab'.index(name) + 1}"

    def name(self, job_id):
        assert job_id[:-1] == str(self.attempt), f"rerun asked by a stale id {job_id}"
        return "ab"[int(job_id[-1]) - 1]

    def rollup(self):
        rows = []
        for n in "ab":
            verdict = ("IN_PROGRESS" if n in self.running
                       else "FAILURE" if n in self.red else "SUCCESS")
            row = {"name": f"job {n}", "workflowName": "CI", "detailsUrl":
                   f"https://github.com/o/r/actions/runs/9/job/{self.id(n)}"}
            row["status" if verdict == "IN_PROGRESS" else "conclusion"] = verdict
            rows.append(row)
        return rows

    def rerun(self, job_id):
        if self.running and self.refuse_while_running:
            return _cp(rc=1, err="This workflow is already running\n")
        name = self.name(job_id)
        self.attempt += 1
        self.running.add(name)
        return _cp()

    def finish(self, *, red=()):
        for n in self.running:
            self.red.discard(n)
        self.red |= set(red)
        self.running.clear()


def _two_job_forge(monkeypatch, run, events):
    calls = []

    def fake(repo, *args, **kw):
        calls.append(args)
        if args[0] == "pr":
            return _cp(json.dumps({"statusCheckRollup": run.rollup()}))
        if args[0] == "api":
            return _cp(FLAKE)
        if args[:2] == ("run", "rerun"):
            return run.rerun(args[-1])
        return _cp()

    monkeypatch.setattr(propose, "_gh", fake)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", HEAD, "job"))
    monkeypatch.setattr(until.observe, "emit", lambda name, **k: events.append((name, k)))
    return calls


def _reruns(calls):
    return [a[-1] for a in calls if a[:2] == ("run", "rerun")]


def _first_pass(monkeypatch):
    events: list = []
    run = _Run()
    calls = _two_job_forge(monkeypatch, run, events)
    logged: set = set()
    assert _read(_Planner(), logged) == ([], [ROW], [])
    assert _reruns(calls) == ["11", "12"]          # a taken, b refused
    refused = next(k for n, k in events if n == "review_ci_flake_rerun_refused")
    assert "This workflow is already running" in refused["detail"]
    return run, calls, events, logged


def test_a_refused_flake_job_under_a_new_id_is_held_then_rerun_by_that_id(monkeypatch):
    run, calls, events, logged = _first_pass(monkeypatch)
    # Attempt 2: a is running as 21, b carried as 22 and still FAILURE. Held, not bounced.
    assert _read(_Planner(), logged) == ([], [ROW], [])
    assert "review_ci_red_bounced" not in [e[0] for e in events]
    # a passed; the run finished. b is rerun once, by the id the rollup shows now.
    run.finish()
    assert _read(_Planner(), logged) == ([], [ROW], [])
    assert _reruns(calls)[-1] == "22"
    n = len(_reruns(calls))
    # b is red again under attempt 3's id: its one rerun was taken, so it is a real red.
    run.finish(red="b")
    assert _read(_Planner(), logged)[1] == []
    assert len(_reruns(calls)) == n


def test_a_taken_flake_job_red_again_under_a_new_id_is_bounced(monkeypatch):
    run, calls, events, logged = _first_pass(monkeypatch)
    run.finish(red="a")                            # a failed again in attempt 2, as 21
    n = len(_reruns(calls))
    assert _read(_Planner(), logged)[1] == []
    assert len(_reruns(calls)) == n


def test_a_taken_job_red_again_bounces_while_the_other_is_still_pending(monkeypatch):
    run, calls, events, logged = _first_pass(monkeypatch)
    run.running.clear()
    run.red = {"a", "b"}                           # a red again, b never rerun
    n = len(_reruns(calls))
    assert _read(_Planner(), logged)[1] == []
    assert len(_reruns(calls)) == n
