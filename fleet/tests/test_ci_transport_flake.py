"""GRPH-1501: a CI check killed by a transport error is rerun once, never bounced.

Sabotage: make `transport_flake_jobs` return [] and `test_transport_error_log_is_rerun_not_bounced`
fails; drop the `review_held` guard in `_return_or_block_ci_red` and the held-claim test fails;
drop the `_signed_off_commit` check in `_merge_behind` and the signed-off test fails.
GRPH-3212: drop `skip=` in `transport_flake_jobs` and the suite-beside-the-gate tests fail; list a
skipped job instead of leaving it out and the gate-alone test fails.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose, supervisor as sup, until
from gbfleet import until_merge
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
    assert not until_merge._GATE_REPORTS_RED.search(line)
    for verdict in ("failure", "cancelled"):
        assert until_merge._GATE_REPORTS_RED.search(said.replace("$r", verdict))
