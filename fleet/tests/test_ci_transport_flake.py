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

GRPH-3213: the builder-blocked path takes the same rerun. Sabotage: drop the rerun calls in
`_apply_builder_ci_blockers` and `test_a_builder_blocked_killed_or_flaked_head_...` fails.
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


STAMP = "2026-12-26T09:14:02.1234567Z "
STEP_STOPPED = (f"{STAMP}....... [ 71%]\n{STAMP}##[error]The action 'Backend tests' has timed out "
                "after 15 minutes.\n")
CANCELED = f"{STAMP}....... [ 99%]\n{STAMP}##[error]The operation was canceled.\n"
#: The `ci` gate job is red whenever a job it needs is (ci.yml, `gate_result`).
GATE = (f"{STAMP}job results: success skipped failure\n"
        f"{STAMP}a required job reported 'failure'\n"
        f"{STAMP}##[error]Process completed with exit code 1.\n")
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
        monkeypatch.setattr(propose, "_gh", self.gh)
        monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", HEAD, "job"))
        monkeypatch.setattr(until.observe, "emit", lambda name, **k: self.events.append(name))

    def gh(self, repo, *args, **kw):
        names = list(self.jobs)
        if args[0] == "pr":
            return _cp(json.dumps({"statusCheckRollup": [
                {"name": n, "workflowName": "CI", "conclusion": self.jobs[n][0],
                 "detailsUrl": f"https://github.com/o/r/actions/runs/9/job/{i}"}
                for i, n in enumerate(names)]}))
        if args[0] == "api":
            name = names[int(args[1].split("/")[-2])]
            return _cp(rc=1, err="HTTP 404") if name in self.unreadable else _cp(self.jobs[name][1])
        name = names[int(args[-1])]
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
    assert read() == BOUNCED
    assert box.reruns == ["tests"]
    assert "already rerun once at this head (CI/tests)" in box.bounces[0]


@pytest.mark.parametrize("second", [FLAKE, REAL, LINT])
def test_any_red_after_the_rerun_is_bounced_and_says_so(monkeypatch, second):
    box = _Box(monkeypatch, tests=STEP_STOPPED)
    read = box.drain()
    read()
    box.jobs["tests"][1] = second
    assert read() == BOUNCED
    assert box.reruns == ["tests"]
    assert "already rerun once" in box.bounces[0]


def test_a_restarted_drain_does_not_rerun_the_head_again(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    box.drain()()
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
    box = _Box(monkeypatch, tests=FLAKE)
    read = box.drain()
    read()
    box.jobs["tests"][1] = STEP_STOPPED
    assert read() == BOUNCED
    assert box.reruns == ["tests"]
    assert "already rerun once" in box.bounces[0]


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
                                  {"tests": CANCELED, "CI": GATE}, {"tests": FLAKE}])
def test_a_builder_blocked_killed_or_flaked_head_is_rerun_not_reopened(monkeypatch, logs):
    box = _Box(monkeypatch, **logs)
    assert _builder_drain(box)() == (True, False)
    assert box.reruns == ["tests"]
    assert not _reopens(box)


@pytest.mark.parametrize("logs", [{"tests": STEP_STOPPED, "CI": GATE}, {"tests": FLAKE}])
def test_a_builder_blocked_head_red_again_after_its_rerun_is_reopened(monkeypatch, logs):
    box = _Box(monkeypatch, **logs)
    read = _builder_drain(box)
    read()
    assert read() == (False, True)
    assert box.reruns == ["tests"]
    assert len(_reopens(box)) == 1


def test_a_builder_blocked_head_red_again_after_a_restart_is_reopened(monkeypatch):
    box = _Box(monkeypatch, tests=STEP_STOPPED, CI=GATE)
    _builder_drain(box)()
    assert _builder_drain(box)() == (False, True)
    assert box.reruns == ["tests"]
    assert "already rerun once" in _reopens(box)[0]["detail"]


def test_a_builder_blocked_head_naming_a_test_is_reopened_at_once(monkeypatch):
    box = _Box(monkeypatch, tests=REAL, CI=GATE)
    assert _builder_drain(box)() == (False, True)
    assert not box.reruns
    assert len(_reopens(box)) == 1
