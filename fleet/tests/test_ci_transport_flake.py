"""GRPH-1501: a CI check killed by a transport error is rerun once, never bounced.

Sabotage: make `transport_flake_jobs` return [] and `test_transport_error_log_is_rerun_not_bounced`
fails; drop the `review_held` guard in `_return_or_block_ci_red` and the held-claim test fails;
drop the `_signed_off_commit` check in `_merge_behind` and the signed-off test fails.

GRPH-3209: a job stopped before it could fail a test is rerun once per head too.
Sabotage: make `killed_red_jobs` return {} and `test_a_killed_job_is_rerun_not_bounced` fails;
drop `rerun=killed_rerun` from the bounce and `test_red_again_after_the_rerun_...` fails; drop the
`_failed_tests_from_log` read in `_was_killed` and the named-test tests fail; have
`_killed_rerun_record` skip the item's notes and the restart test fails; drop the `returncode`
check in `killed_red_jobs` and the unread-log test fails.

GRPH-3212: drop `skip=` in `transport_flake_jobs` and the suite-beside-the-gate tests fail; list a
skipped job instead of leaving it out and the gate-alone test fails.

GRPH-3213: the builder-blocked path takes the same rerun. Sabotage: drop the rerun calls in
`_apply_builder_ci_blockers` and `test_a_builder_blocked_killed_or_flaked_head_...` fails.

GRPH-3333: "red again" is only the rerun's own attempt, finished. Sabotage: drop the
job id comparison in `_recorded_rerun_still_open` and the old-attempt and unreadable-log tests
fail. Drop the ` jobs {...}` suffix from `_note_killed_rerun` and the restarted-drain wait test
fails. Make the wait unconditional and `test_the_reruns_own_attempt_killed_again_bounces` fails.
Check running jobs only when no killed job was found and the running-sibling test fails.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose, supervisor as sup, until
from gbfleet import until_merge
from gbfleet.client import ServerUnreachable, ToolFailed
from gbfleet.until import _ci_attested

ROW = {"id": "GRPH-1", "branch": "gb/x"}
HEAD = "abcdef1234567890"
FLAKE = "ConnectionResetError: [Errno 104] Connection reset by peer\n"
REAL = "FAILED tests/x.py::t1 - AssertionError\n===== 1 failed, 3 passed in 1s =====\n"


def _cp(out="", rc=0, err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def _forge(monkeypatch, log):
    rollup = {"statusCheckRollup": [
        {"name": "Security scans", "conclusion": "FAILURE", "detailsUrl": "https://g/runs/9/job/77"}]}
    calls = []

    def fake(repo, *args, **kw):
        calls.append(args)
        return _cp(json.dumps(rollup)) if args[0] == "pr" else _cp(log)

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


def test_transport_error_log_is_rerun_not_bounced(monkeypatch):
    calls = _forge(monkeypatch, FLAKE)
    planner, logged = _Planner(), set()
    got = _ci_attested([ROW], Path("."), logged, planner=planner, agent_id="P")
    assert got == ([], [ROW], [])
    assert not [c for c in planner.calls if c[0] == "bounce"]
    assert ("run", "rerun", "--job", "77") in calls


def test_a_second_red_at_the_same_head_bounces(monkeypatch):
    _forge(monkeypatch, FLAKE)
    planner, logged = _Planner(), set()
    _ci_attested([ROW], Path("."), logged, planner=planner, agent_id="P")
    got = _ci_attested([ROW], Path("."), logged, planner=planner, agent_id="P")
    assert got == ([], [], [ROW])
    assert [c for c in planner.calls if c[0] == "bounce"]


def test_a_real_test_failure_still_bounces(monkeypatch):
    calls = _forge(monkeypatch, REAL)
    planner = _Planner()
    got = _ci_attested([ROW], Path("."), set(), planner=planner, agent_id="P")
    assert got == ([], [], [ROW])
    assert [c for c in planner.calls if c[0] == "bounce"]
    assert not any(c[:2] == ("run", "rerun") for c in calls)


def test_a_held_review_claim_blocks_the_rework(monkeypatch):
    _forge(monkeypatch, REAL)
    planner = _Planner()
    held = {**ROW, "review_claimed_by": "GRPH-A1"}
    assert until._return_or_block_ci_red(planner, held, HEAD, "job", "P") is False
    assert planner.calls == []


def test_a_signed_off_item_does_not_take_the_base_merge(monkeypatch, tmp_path):
    wave = sup.Wave()
    wave.behind_merge["gb/x"] = (2, "main", ["a.py"])

    class C:
        def call(self, tool, /, **a):
            return {"evidence": [{"kind": "attestation", "adapter": "fleet.sign_off",
                                  "commit": "219565d5aaaa"}]}

    monkeypatch.setattr(sup.wt_mod, "merge_ref_into",
                        lambda *a: (_ for _ in ()).throw(AssertionError("merged after sign-off")))
    sup._merge_behind(wave, tmp_path, "gb/x", "main", ["GRPH-1"], client=C())
    assert "signed off at 219565d5aaaa"[:20] in wave.behind_clean["gb/x"]


# GRPH-3212. The aggregate `CI` gate job is red whenever a suite job is. Its log is the step's
# script, echoed by the runner, then the line that script printed.
GATE = ("2026-12-27T10:00:00.0000000Z ##[group]Run results='failure success'\n"
        "2026-12-27T10:00:00.0000000Z     *) echo \"a required job reported '$r'\"; exit 1 ;;\n"
        "2026-12-27T10:00:00.0000000Z ##[endgroup]\n"
        "2026-12-27T10:00:01.0000000Z job results: failure success\n"
        "2026-12-27T10:00:01.0000000Z a required job reported 'failure'\n"
        "2026-12-27T10:00:01.0000000Z ##[error]Process completed with exit code 1.\n")


def _forge_jobs(monkeypatch, *jobs):
    """Red jobs as (name, log); job ids count from 1 in the order given."""
    calls = _forge(monkeypatch, "")
    rollup = {"statusCheckRollup": [
        {"name": name, "workflowName": "ci", "conclusion": "FAILURE",
         "detailsUrl": f"https://g/runs/9/job/{n}"} for n, (name, _) in enumerate(jobs, 1)]}

    def fake(repo, *args, **kw):
        calls.append(args)
        if args[0] == "pr":
            return _cp(json.dumps(rollup))
        if args[0] == "api":
            return _cp(jobs[int(args[1].split("/")[-2]) - 1][1])
        return _cp()

    monkeypatch.setattr(propose, "_gh", fake)
    return calls


def _reruns(calls):
    return [c[-1] for c in calls if c[:2] == ("run", "rerun")]


@pytest.mark.parametrize("gate_first", [False, True])
def test_a_suite_transport_error_beside_the_red_gate_is_rerun_once(monkeypatch, gate_first):
    jobs = [("backend-sqlite", FLAKE), ("CI", GATE)]
    calls = _forge_jobs(monkeypatch, *(jobs[::-1] if gate_first else jobs))
    planner, logged = _Planner(), set()
    got = _ci_attested([ROW], Path("."), logged, planner=planner, agent_id="P")
    assert got == ([], [ROW], [])
    assert not [c for c in planner.calls if c[0] == "bounce"]
    # The suite job only: GitHub reruns the gate with the job it needs.
    suite = "2" if gate_first else "1"
    assert _reruns(calls) == [suite]
    # Red again at the same head: no second rerun, and it goes back.
    got = _ci_attested([ROW], Path("."), logged, planner=planner, agent_id="P")
    assert got == ([], [], [ROW])
    assert _reruns(calls) == [suite]
    assert [c for c in planner.calls if c[0] == "bounce"]


@pytest.mark.parametrize("jobs", [
    [("CI", GATE)],
    [("CI", GATE), ("backend-sqlite", REAL)],
    [("CI", GATE), ("frontend", "error TS2322: not assignable\n")],
    [("CI", GATE), ("backend-sqlite", FLAKE), ("frontend", "error TS2322: not assignable\n")],
    [("CI", GATE), ("backend-sqlite", FLAKE), ("fleet", REAL)],
    # The gate's words in a red job's log do not hide the test it names.
    [("CI", GATE), ("backend-sqlite", FLAKE), ("fleet", GATE + REAL)],
    # The script echoed without its output is not the gate's report.
    [("CI", GATE.replace("a required job reported 'failure'", "")), ("backend-sqlite", FLAKE)],
], ids=["alone", "failed-test", "no-test-named", "flake-and-no-test-named",
        "flake-and-failed-test", "gate-words-and-failed-test", "script-echo-only"])
def test_the_red_gate_is_bounced_alone_or_beside_a_real_failure(monkeypatch, jobs):
    calls = _forge_jobs(monkeypatch, *jobs)
    planner = _Planner()
    got = _ci_attested([ROW], Path("."), set(), planner=planner, agent_id="P")
    assert got == ([], [], [ROW])
    assert [c for c in planner.calls if c[0] == "bounce"]
    assert _reruns(calls) == []


def test_the_gate_line_is_the_one_ci_prints():
    """The words live in ci.yml; a reworded gate step would silently stop being recognised."""
    ci = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
    [line] = [ln for ln in ci.read_text(encoding="utf-8").splitlines()
              if "a required job reported" in ln]
    said = line.split('echo "')[1].split('"')[0]
    assert not until_merge._GATE_LINE.search(line)
    for verdict in ("failure", "cancelled"):
        assert until_merge._GATE_LINE.search(said.replace("$r", verdict))


STAMP = "2026-12-26T09:14:02.1234567Z "
STEP_STOPPED = (f"{STAMP}....... [ 71%]\n{STAMP}##[error]The action 'Backend tests' has timed out "
                "after 15 minutes.\n")
CANCELED = f"{STAMP}....... [ 99%]\n{STAMP}##[error]The operation was canceled.\n"
LINT = f"{STAMP}bandit: 2 issues\n{STAMP}##[error]Process completed with exit code 1.\n"


class _Box:
    """The server and GitHub, which both outlive a drain: each `drain()` starts empty."""

    def __init__(self, monkeypatch, **logs):
        self.evidence: list = []
        self.bounces: list = []
        self.reruns: list = []
        self.events: list = []
        self.refuse: set = set()
        self.unreadable: set = set()
        self.down: dict = {}
        self.jobs = {name: ["FAILURE", log] for name, log in logs.items()}
        # Job ids are stable within an attempt; a rerun GitHub took opens a new attempt
        # that lists every job under a fresh id (GRPH-3028, GRPH-3333).
        self.job_ids = {n: str(i) for i, n in enumerate(self.jobs)}
        self._next_id = len(self.jobs)
        monkeypatch.setattr(propose, "_gh", self.gh)
        monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", HEAD, "job"))
        monkeypatch.setattr(until.observe, "emit", lambda name, **k: self.events.append(name))

    def new_attempt(self):
        for n in self.jobs:
            self.job_ids[n] = str(self._next_id)
            self._next_id += 1

    def gh(self, repo, *args, **kw):
        by_id = {v: k for k, v in self.job_ids.items()}
        if args[0] == "pr":
            return _cp(json.dumps({"statusCheckRollup": [
                {"name": n, "workflowName": "CI", "conclusion": self.jobs[n][0],
                 "detailsUrl": f"https://github.com/o/r/actions/runs/9/job/{self.job_ids[n]}"}
                for n in self.jobs]}))
        if args[0] == "api":
            name = by_id[args[1].split("/")[-2]]
            return _cp(rc=1, err="HTTP 404") if name in self.unreadable else _cp(self.jobs[name][1])
        name = by_id[args[-1]]
        if name in self.refuse:
            return _cp(rc=1, err="This workflow is already running")
        self.reruns.append(name)
        return _cp()

    def call(self, tool, /, **args):
        if tool in self.down:
            raise self.down[tool]
        if tool == "get_item_details":
            return {"evidence": self.evidence, "bounce_reason": ""}
        if tool == "update_item":
            self.evidence += [e for e in args["evidence"] if e not in self.evidence]
        if tool == "bounce":
            self.bounces.append(args["reason"])
        return {}

    def drain(self):
        logged: set = set()
        return lambda: _ci_attested([ROW], Path("."), logged, planner=self, agent_id="P")


WAITS, BOUNCED = ([], [ROW], []), ([], [], [ROW])


@pytest.mark.parametrize("log", [STEP_STOPPED, CANCELED])
def test_a_killed_job_is_rerun_not_bounced(monkeypatch, log):
    box = _Box(monkeypatch, tests=log, CI=GATE)
    assert box.drain()() == WAITS
    assert box.reruns == ["tests"]  # GitHub reruns the gate after the job it needs
    assert not box.bounces


def test_red_again_after_the_rerun_is_bounced_and_says_so(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    read = box.drain()
    read()
    box.new_attempt()  # the rerun's own attempt finished, still red
    assert read() == BOUNCED
    assert box.reruns == ["tests"]
    assert "already rerun once at this head (CI/tests)" in box.bounces[0]


@pytest.mark.parametrize("second", [FLAKE, REAL, LINT])
def test_any_red_after_the_rerun_is_bounced_and_says_so(monkeypatch, second):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    read = box.drain()
    read()
    box.new_attempt()
    box.jobs["tests"][1] = second
    assert read() == BOUNCED
    assert box.reruns == ["tests"]
    assert "already rerun once" in box.bounces[0]


def test_a_restarted_drain_does_not_rerun_the_head_again(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    box.drain()()
    box.new_attempt()  # the rerun's own attempt finished red before the restart read it
    assert box.drain()() == BOUNCED
    assert box.reruns == ["tests"]
    assert "already rerun once" in box.bounces[0]


def test_a_new_head_gets_its_own_rerun(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED)
    box.drain()()
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", "f" * 40, "job"))
    assert box.drain()() == WAITS
    assert box.reruns == ["tests", "tests"]


@pytest.mark.parametrize("other", [
    REAL,  # another job named a failed test
    LINT,  # another job failed a step by itself
])
def test_a_real_failure_beside_a_killed_job_is_bounced_at_once(monkeypatch, other):
    box = _Box(monkeypatch, tests=STEP_STOPPED, other=other, CI=GATE)
    assert box.drain()() == BOUNCED
    assert not box.reruns
    assert "already rerun" not in box.bounces[0]


@pytest.mark.parametrize("log", [REAL + STEP_STOPPED, LINT + CANCELED])
def test_a_job_that_failed_before_it_was_stopped_is_bounced_at_once(monkeypatch, log):
    box = _Box(monkeypatch, tests=log)
    assert box.drain()() == BOUNCED
    assert not box.reruns


def test_a_gate_red_alone_is_not_a_killed_job(monkeypatch):
    box = _Box(monkeypatch, CI=GATE)
    assert box.drain()() == BOUNCED
    assert not box.reruns


@pytest.mark.parametrize("verdict", ["TIMED_OUT", "CANCELLED"])
def test_a_log_that_could_not_be_read_is_not_a_killed_job(monkeypatch, verdict):
    """GitHub's conclusion alone does not say that no test had failed."""
    box = _Box(monkeypatch, tests=STEP_STOPPED)
    box.jobs["tests"][0] = verdict
    box.unreadable = {"tests"}
    assert box.drain()() == BOUNCED
    box.unreadable, box.jobs["tests"][1] = set(), ""
    assert box.drain()() == BOUNCED
    assert not box.reruns


def test_a_running_job_is_waited_for_before_the_rerun(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, slow="")
    box.jobs["slow"][0] = ""
    read = box.drain()
    assert read() == WAITS and read() == WAITS
    assert not box.reruns and box.events.count("review_ci_killed_waits") == 1
    box.jobs["slow"] = ["FAILURE", REAL]
    assert read() == BOUNCED
    assert not box.reruns


def test_a_refused_rerun_is_not_counted_even_after_a_restart(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED)
    box.refuse = {"tests"}
    assert box.drain()() == WAITS
    box.refuse = set()
    read = box.drain()
    assert read() == WAITS
    assert box.reruns == ["tests"]
    box.new_attempt()  # the rerun's own attempt finished red
    assert read() == BOUNCED


def test_a_rerun_refused_every_time_is_bounced_and_not_called_a_rerun(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED)
    box.refuse = {"tests"}
    read = box.drain()
    got = [read() for _ in range(until_merge.RERUN_REFUSED_LIMIT)]
    assert got == [WAITS, WAITS, BOUNCED]
    assert "already rerun" not in box.bounces[0]


def test_a_job_refused_beside_a_taken_one_still_gets_its_rerun(monkeypatch):
    box = _Box(monkeypatch, one=STEP_STOPPED, two=CANCELED, CI=GATE)
    box.refuse = {"two"}
    box.drain()()
    box.refuse = set()
    box.jobs["one"][0] = "SUCCESS"
    read = box.drain()
    assert read() == WAITS
    assert box.reruns == ["one", "two"]
    box.new_attempt()  # two's rerun finished red under a new job id
    assert read() == BOUNCED


def test_no_rerun_when_the_record_cannot_be_read_or_written(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED)
    for tool in ("get_item_details", "update_item"):
        box.down = {tool: ServerUnreachable("down")}
        assert box.drain()() == WAITS
    box.down = {"update_item": ToolFailed("update_item", "error", "no")}
    assert box.drain()() == BOUNCED
    assert not box.reruns


def test_the_transport_rerun_of_a_head_is_its_one_rerun(monkeypatch):
    box = _Box(monkeypatch, tests=FLAKE, CI=GATE)
    read = box.drain()
    read()
    box.jobs["tests"][1] = STEP_STOPPED
    assert read() == BOUNCED
    assert box.reruns == ["tests"]
    assert "already rerun once" in box.bounces[0]


# GRPH-3333: "red again" is only the rerun's OWN attempt, finished. While the check list
# still shows the job id the rerun asked for, that is the old attempt and the head waits —
# including across a drain restart, which reads the job ids back off the item's record.
def test_the_old_attempt_still_listed_after_the_rerun_waits(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    read = box.drain()
    assert read() == WAITS
    # The rerun was accepted but GitHub still lists the old attempt's killed job.
    assert read() == WAITS and read() == WAITS
    assert box.reruns == ["tests"]
    assert not box.bounces
    assert box.events.count("review_ci_killed_waits") == 1


def test_the_reruns_own_attempt_killed_again_bounces(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    read = box.drain()
    read()
    box.new_attempt()  # the rerun's attempt finished, killed again under a new job id
    assert read() == BOUNCED
    assert box.reruns == ["tests"]
    assert len(box.bounces) == 1
    assert "already rerun once" in box.bounces[0]


def test_the_reruns_own_attempt_red_bounces_once_with_its_log(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    read = box.drain()
    read()
    box.new_attempt()
    box.jobs["tests"][1] = REAL  # the rerun's attempt named a failing test
    assert read() == BOUNCED
    assert box.reruns == ["tests"]
    assert len(box.bounces) == 1
    assert "already rerun once" in box.bounces[0]
    assert "tests/x.py::t1" in box.bounces[0]


def test_the_reruns_attempt_green_keeps_the_item_in_review(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    assert box.drain()() == WAITS
    assert box.reruns == ["tests"]
    box.new_attempt()
    for n in box.jobs:
        box.jobs[n][0] = "SUCCESS"
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("green", HEAD, ""))
    monkeypatch.setattr(until_merge, "_tip", lambda *a: HEAD)
    green_row = {**ROW, "evidence": [{"kind": "attestation", "adapter": "fleet.ci",
                                      "commit": HEAD,
                                      "predicates": [{"name": "suite_green", "passed": True}]}]}
    got = until_merge._ci_attested([green_row], Path("."), set(), planner=box, agent_id="P")
    assert got == ([green_row], [], [])  # spawnable: a reviewer can be started
    assert not box.bounces


def test_a_restarted_drain_waits_while_the_old_attempt_is_still_listed(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    box.drain()()  # records the rerun, with its job ids, on the item
    read = box.drain()  # restarted between the rerun and its result
    assert read() == WAITS
    assert box.reruns == ["tests"]
    assert not box.bounces
    box.new_attempt()  # the rerun's own attempt finished red
    assert read() == BOUNCED
    assert "already rerun once" in box.bounces[0]


def test_a_pre_fix_record_without_job_ids_still_bounces_not_wedges(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    # A record written before GRPH-3333 names the checks but no job ids. It must still
    # parse, and with no ids to compare the head takes the old bounce, not an endless wait.
    box.evidence.append({"kind": "note", "detail":
                         f'gbfleet: killed CI job rerun 1 asked at {HEAD}: ["CI/tests"]\n'
                         "The job was stopped before it finished and its log names no failed test."})
    assert box.drain()() == BOUNCED
    assert box.reruns == []  # the head already had its one rerun; no second is asked


def _real_rollup(monkeypatch, **logs):
    """`_Box` with `ci_verdict` restored to `propose.ci_rollup`, the path a drain actually reads.

    The box's own stub always says red. The bounce is the real rollup: a 404 or a running
    rerun beside a still-red gate, with `headRefOid` set so the rollup names this head.
    """
    box = _Box(monkeypatch, **logs)
    monkeypatch.setattr(until_merge, "ci_verdict", propose.ci_rollup)
    monkeypatch.setattr(propose, "find", lambda: "gh")
    inner = box.gh

    def gh(repo, *args, **kw):
        done = inner(repo, *args, **kw)
        if args and args[0] == "pr" and done.returncode == 0:
            data = json.loads(done.stdout or "{}")
            data["headRefOid"] = HEAD
            data["baseRefName"] = "main"
            return _cp(json.dumps(data))
        return done

    monkeypatch.setattr(propose, "_gh", gh)
    return box


def test_an_unreadable_log_on_the_recorded_job_waits(monkeypatch):
    """The old attempt's id is still listed, and its log 404s. That is not a second red."""
    box = _real_rollup(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    read = box.drain()
    assert read() == WAITS
    box.unreadable = {"tests"}
    assert read() == WAITS
    assert not box.bounces
    assert box.reruns == ["tests"]
    assert box.drain()() == WAITS  # a restarted drain reads the same ids off the item
    assert not box.bounces


def test_an_unreadable_old_job_waits_beside_a_readable_old_job(monkeypatch):
    box = _real_rollup(monkeypatch, one=STEP_STOPPED, two=STEP_STOPPED, CI=GATE)
    read = box.drain()
    assert read() == WAITS
    box.unreadable = {"one"}
    assert read() == WAITS
    assert box.drain()() == WAITS
    assert not box.bounces
    assert box.reruns == ["one", "two"]

    box.new_attempt()
    box.unreadable.clear()
    box.jobs["one"][1] = REAL
    assert read() == BOUNCED
    assert len(box.bounces) == 1
    assert "tests/x.py::t1" in box.bounces[0]


def test_a_killed_rerun_waits_for_its_running_sibling(monkeypatch):
    box = _real_rollup(monkeypatch, one=STEP_STOPPED, two=STEP_STOPPED, CI=GATE)
    read = box.drain()
    assert read() == WAITS
    box.new_attempt()
    box.jobs["two"][0] = ""
    assert read() == WAITS
    assert box.drain()() == WAITS
    assert not box.bounces
    assert box.reruns == ["one", "two"]

    box.jobs["two"][0] = "SUCCESS"
    assert read() == BOUNCED
    assert len(box.bounces) == 1
    assert "head is red again" in box.bounces[0]


def test_a_running_rerun_waits_while_the_old_gate_is_red(monkeypatch):
    """The rerun's job is in progress under a new id; the gate from the attempt it replaced is
    still red. Wait. When that attempt then finishes red, go back once with its log."""
    box = _real_rollup(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    read = box.drain()
    assert read() == WAITS
    box.job_ids["tests"] = "77"
    box.jobs["tests"][0] = ""
    assert read() == WAITS
    assert not box.bounces
    assert box.reruns == ["tests"]
    box.jobs["tests"] = ["FAILURE", REAL]
    assert read() == BOUNCED
    assert len(box.bounces) == 1
    assert "already rerun once" in box.bounces[0]
    assert "head is red again" in box.bounces[0]
    assert "tests/x.py::t1" in box.bounces[0]


# GRPH-3213: an item its builder blocked on missing local CI takes the same one rerun.
BLOCKED_ROW = {"id": "GRPH-1", "branch": "gb/x", "built_by": "GRPH-A1",
               "blocker": "needs CI on Postgres"}


def _builder_drain(box):
    logged: set = set()

    def read():
        waits, pending, reopened = until_merge._apply_builder_ci_blockers(
            box, [BLOCKED_ROW], Path("."), ["GRPH-1"], logged, agent_id="P")
        return pending, reopened
    return read


def _reopens(box):
    return [e for e in box.evidence if "killed CI job rerun" not in e["detail"]]


@pytest.mark.parametrize("logs", [{"tests": STEP_STOPPED, "CI": GATE},
                                  {"tests": CANCELED, "CI": GATE}, {"tests": FLAKE},
                                  {"tests": FLAKE, "CI": GATE}])
def test_a_builder_blocked_killed_or_flaked_head_is_rerun_not_reopened(monkeypatch, logs):
    box = _Box(monkeypatch, **logs)
    assert _builder_drain(box)() == (True, False)
    assert box.reruns == ["tests"]
    assert not _reopens(box)


@pytest.mark.parametrize("logs", [{"tests": STEP_STOPPED, "CI": GATE}, {"tests": FLAKE},
                                  {"tests": FLAKE, "CI": GATE}])
def test_a_builder_blocked_head_red_again_after_its_rerun_is_reopened(monkeypatch, logs):
    box = _Box(monkeypatch, **logs)
    read = _builder_drain(box)
    read()
    box.new_attempt()  # the rerun's own attempt finished red
    assert read() == (False, True)
    assert box.reruns == ["tests"]
    assert len(_reopens(box)) == 1


def test_a_builder_blocked_head_red_again_after_a_restart_is_reopened(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    _builder_drain(box)()
    box.new_attempt()  # the rerun's own attempt finished red before the restart read it
    assert _builder_drain(box)() == (False, True)
    assert box.reruns == ["tests"]
    assert "already rerun once" in _reopens(box)[0]["detail"]


def test_a_builder_blocked_head_naming_a_test_is_reopened_at_once(monkeypatch):
    box = _Box(monkeypatch, tests=REAL, CI=GATE)
    assert _builder_drain(box)() == (False, True)
    assert not box.reruns
    assert len(_reopens(box)) == 1
