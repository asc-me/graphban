"""A red on the remote head is not charged to a newer, unpushed review tip (GRPH-2920).

The incident (GRPH-2907): CI failed at d045b17cc and the item was bounced. gbfleet merged
origin/main before the respawn (local 04079fc9b), the builder changed nothing and moved the
item to review at 04079fc9b without pushing. The review gate read the remote head, still
d045b17cc, saw its red, and sent the item back again before the reworked head was pushed.
The respawn after that hold then carried the ORIGINAL bounce reason as this turn's reason.

Sabotage: make `_unpushed_tip_past` return "" (charge the old head's verdict to the item)
and `test_github_red_on_the_old_head_waits_for_the_unpushed_tip` and
`test_ledger_red_on_the_old_head_waits_for_the_unpushed_tip` fail: the row is bounced.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import until, until_merge, warm
from gbfleet.until import _ci_attested


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


def _commit(repo: Path, name: str, msg: str) -> str:
    (repo / name).write_text(msg + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _att(preds, commit, adapter="ci"):
    return {"kind": "attestation", "commit": commit, "adapter": adapter,
            "predicates": preds}


class _Planner:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}


def _quiet(monkeypatch):
    seen = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append((ev, kw)))
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *a: "")
    monkeypatch.setattr(until_merge, "_rerun_transport_flake", lambda *a: False)
    return seen


def _branch(repo: Path) -> tuple[str, str]:
    _git(repo, "checkout", "-qb", "gb/x")
    old = _commit(repo, "first.py", "the head CI failed at, on the remote")
    new = _commit(repo, "merge.py", "origin/main merged before the respawn; unpushed")
    return old, new


def _row(old: str, *evidence):
    return {"id": "GRPH-1", "branch": "gb/x", "head_commit": old,
            "evidence": list(evidence)}


def test_github_red_on_the_old_head_waits_for_the_unpushed_tip(git_repo: Path, monkeypatch):
    old, new = _branch(git_repo)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", old, "fleet-tests"))
    seen = _quiet(monkeypatch)
    planner = _Planner()
    row = _row(old)
    logged: set = set()
    assert _ci_attested([row], git_repo, logged, planner=planner) == ([], [row], [])
    assert planner.calls == []  # neither bounced nor reopened
    (event, kw), = seen
    assert event == "review_waits_on_ci" and kw["commit"] == new
    assert old[:12] in kw["detail"] and "not charged" in kw["detail"]
    for _ in range(5):
        assert _ci_attested([row], git_repo, logged, planner=planner) == ([], [row], [])
    assert len(seen) == 1 and planner.calls == []


def test_ledger_red_on_the_old_head_waits_for_the_unpushed_tip(git_repo: Path, monkeypatch):
    old, new = _branch(git_repo)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("green", old, ""))
    seen = _quiet(monkeypatch)
    planner = _Planner()
    red = _att([{"name": "suite_green", "passed": False,
                 "detail": "failing jobs: fleet-tests; run 51633753188"}], commit=old)
    row = _row(old, red)
    assert _ci_attested([row], git_repo, set(), planner=planner) == ([], [row], [])
    assert planner.calls == []
    assert seen[0][0] == "review_waits_on_ci" and seen[0][1]["commit"] == new


def test_red_on_the_head_under_review_still_sends_it_back(git_repo: Path, monkeypatch):
    """Once the tip is pushed and CI is red on IT, the item goes back to its builder."""
    _old, new = _branch(git_repo)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", new, "fleet-tests"))
    _quiet(monkeypatch)
    planner = _Planner()
    row = _row(new)
    assert _ci_attested([row], git_repo, set(), planner=planner) == ([], [], [row])
    assert [tool for tool, _ in planner.calls][-1] == "bounce"


def test_a_local_branch_behind_the_red_head_is_charged(git_repo: Path, monkeypatch):
    """GitHub ahead of this clone is pushed work: its red is the item's."""
    _git(git_repo, "checkout", "-qb", "gb/x")
    _commit(git_repo, "first.py", "local")
    _git(git_repo, "checkout", "-qb", "pushed")
    pushed = _commit(git_repo, "fix.py", "pushed from another clone")
    _git(git_repo, "checkout", "-q", "gb/x")
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", pushed, "fleet-tests"))
    _quiet(monkeypatch)
    planner = _Planner()
    row = _row(pushed)
    assert _ci_attested([row], git_repo, set(), planner=planner) == ([], [], [row])


# --- the respawn after a hold is not presented as the old bounce ------------------------

OLD_BOUNCE = ("gbfleet CI red: gbfleet.review_ci_red: CI red at d045b17ccf70 — failing "
              "check: suite_green. not_yet_unchanged")
HOLD = ("gbfleet.review_ci_red: CI red at 04079fc9b123 — failing check: suite_green. "
        "gbfleet held review until the branch is green; fix on the branch, then move "
        "back to review.")


def _details(outcome: str, *notes: str) -> dict:
    return {"bounce_reason": OLD_BOUNCE,
            "evidence": [{"kind": "note", "detail": n} for n in notes],
            "brief": {"previous": {"outcome": outcome, "bounce_reason": ""},
                      "attempts": [{"outcome": "bounced"}, {"outcome": outcome}],
                      "session": None}}


def test_a_respawn_after_a_hold_names_the_hold_not_the_old_bounce():
    rework = warm.read("GRPH-1", _details("released", "built at 04079fc9b", HOLD))
    assert rework is not None and rework.bounced is False
    assert rework.reason.startswith("This turn follows a hold, not a bounce")
    assert HOLD in rework.reason and "04079fc9b123" in rework.reason
    assert rework.reason.index(HOLD) < rework.reason.index(OLD_BOUNCE)
    fresh = warm.fresh_notes(rework)
    assert "sent back with this reason" not in fresh
    turn = warm.resume_turn(rework, worktree="/w", branch="gb/x", instruction="REGISTER")
    assert "The bounce." not in turn and "The hold." in turn


def test_a_respawn_after_a_bounce_keeps_the_bounce_reason():
    details = _details("bounced")
    details["brief"]["previous"]["bounce_reason"] = OLD_BOUNCE
    rework = warm.read("GRPH-1", details)
    assert rework is not None and rework.bounced is True and rework.reason == OLD_BOUNCE
    assert f"It was sent back with this reason:\n{OLD_BOUNCE}" in warm.fresh_notes(rework)
