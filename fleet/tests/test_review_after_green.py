"""A reviewer starts only once the ledger has a passing `suite_green` on the head (GRPH-2486).

GitHub's rollup reading green is not the gate a reviewer meets: `sign_off` needs the
ledger's `suite_green` on the head. A row CI attests waits as CI until that lands, gets a
reviewer once it passes, and goes back to its builder when it fails.

Sabotage: make `_ledger_gate` return `(state, head, job)` unchanged (drop the green check)
and `test_no_passing_suite_green_starts_no_reviewer` fails: the row is spawnable.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import until, until_merge
from gbfleet.until import _ci_attested
from gbfleet.until_review import CI_LEDGER_WAIT_READS, ledger_ci

HEAD = "abcdef1234567890"


def _att(preds, commit=HEAD, adapter="ci"):
    return {"kind": "attestation", "commit": commit, "adapter": adapter,
            "predicates": preds}


RUNNING = _att([{"name": "ci_in_progress", "passed": True}])
GREEN = _att([{"name": "suite_green", "passed": True}])
RED = _att([{"name": "suite_green", "passed": False,
             "detail": "failing jobs: fleet-tests; run 42"}])


def _row(*evidence, **extra):
    return {"id": "GRPH-1", "branch": "gb/x", "head_commit": HEAD,
            "evidence": list(evidence), **extra}


def _rollup(monkeypatch, state="green", head=HEAD):
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: (state, head, ""))


def _events(monkeypatch):
    seen = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append((ev, kw)))
    return seen


class _Planner:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}


# --- reading the ledger -------------------------------------------------------------------


def test_ledger_reads_the_head_only():
    assert ledger_ci(_row()) == ("", "")
    assert ledger_ci(_row(RUNNING))[0] == "waiting"
    assert ledger_ci(_row(RUNNING, GREEN))[0] == "green"
    assert ledger_ci(_row(RED)) == ("red", "failing jobs: fleet-tests; run 42")
    assert ledger_ci(_row(RED, GREEN))[0] == "green"  # a green rerun is enough
    # An old head's green does not answer for the new one.
    old_green = _att([{"name": "suite_green", "passed": True}], commit="0123456789abcdef")
    assert ledger_ci(_row(old_green))[0] == "waiting"
    # A reviewer's sign-off receipt is not CI's attestation.
    signoff = _att([{"name": "suite_green", "passed": True}], adapter="fleet.sign_off")
    assert ledger_ci(_row(signoff)) == ("", "")


# --- the three acceptance cases -----------------------------------------------------------


def test_no_passing_suite_green_starts_no_reviewer(monkeypatch):
    """GitHub reads green, the ledger has only `ci_in_progress`: the row waits on CI."""
    _rollup(monkeypatch, "green")
    seen = _events(monkeypatch)
    row = _row(RUNNING)
    assert _ci_attested([row], Path("."), set(), planner=_Planner()) == ([], [row], [])
    assert [e for e, _ in seen] == ["review_waits_on_ci"]
    assert seen[0][1]["commit"] == HEAD


def test_unknown_rollup_with_no_ledger_answer_waits_too(monkeypatch):
    """No checks registered yet (just pushed), but this row is attested by CI: wait."""
    _rollup(monkeypatch, "unknown", head="")
    _events(monkeypatch)
    row = _row(RUNNING)
    assert _ci_attested([row], Path("."), set()) == ([], [row], [])


def test_passing_suite_green_starts_one_reviewer(monkeypatch):
    _rollup(monkeypatch, "green")
    seen = _events(monkeypatch)
    row = _row(RUNNING, GREEN)
    assert _ci_attested([row], Path("."), set(), planner=_Planner()) == ([row], [], [])
    assert seen == []


def test_failing_suite_green_goes_back_to_the_builder(monkeypatch):
    _rollup(monkeypatch, "green")
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *a: "")
    seen = _events(monkeypatch)
    planner = _Planner()
    row = _row(RUNNING, RED, bounce_reason="")
    got = _ci_attested([row], Path("."), set(), planner=planner, agent_id="GRPH-P1")
    assert got == ([], [], [row])  # no reviewer
    (tool, args), = [c for c in planner.calls if c[0] == "bounce"]
    assert args["id"] == "GRPH-1" and "fleet-tests" in args["reason"]
    assert "review_ci_red_bounced" in [e for e, _ in seen]


# --- not wedging --------------------------------------------------------------------------


def test_a_row_with_no_ci_attestation_keeps_the_rollup_rule(monkeypatch):
    _rollup(monkeypatch, "green")
    assert _ci_attested([_row()], Path("."), set()) == ([_row()], [], [])
    _rollup(monkeypatch, "unknown", head="")
    assert _ci_attested([_row()], Path("."), set()) == ([_row()], [], [])


def test_an_attestation_that_never_lands_releases_after_the_bound(monkeypatch):
    _rollup(monkeypatch, "green")
    seen = _events(monkeypatch)
    row = _row(RUNNING)
    logged: set = set()
    for _ in range(CI_LEDGER_WAIT_READS):
        assert _ci_attested([row], Path("."), logged) == ([], [row], [])
    assert _ci_attested([row], Path("."), logged) == ([row], [], [])
    assert [e for e, _ in seen].count("review_ci_unattested") == 1
