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
#
# A bounce is not evidence and evidence rows carry no time, so the hold note itself says
# which bounce reason was standing when it was written (`warm.hold_mark`). Only a hold note
# naming the reason that STILL stands is newer than the last bounce.
#
# Sabotage: make `_hold_since_bounce` return the newest hold note whatever it names and
# `test_an_old_hold_then_a_newer_bounce_keeps_the_bounce_reason` and
# `test_a_hold_note_naming_no_bounce_keeps_the_bounce_reason` fail. Make it return "" and
# `test_a_respawn_after_a_hold_names_the_hold_not_the_old_bounce` and
# `test_the_hold_the_gate_writes_is_the_hold_the_respawn_reads` fail.

OLD_BOUNCE = ("gbfleet CI red: gbfleet.review_ci_red: CI red at d045b17ccf70 — failing "
              "check: suite_green. not_yet_unchanged")
HOLD = until_merge.ci_red_reopen_note("04079fc9b123aaaa", "suite_green", "tests/t.py::a",
                                      standing=OLD_BOUNCE)
#: The same hold as `_block_ci_red` wrote it before GRPH-2920, and still writes it for a
#: builder blocked on a missing local engine: it names no bounce.
UNMARKED_HOLD = until_merge.ci_red_reopen_note("04079fc9b123aaaa", "suite_green")
REVIEWER_BOUNCE = "Fix X: the retry path drops item_id."


def _details(reason: str, outcomes: list, *notes: str) -> dict:
    return {"bounce_reason": reason,
            "evidence": [{"kind": "note", "detail": n} for n in notes],
            "brief": {"previous": {"outcome": outcomes[-1], "bounce_reason": ""},
                      "attempts": [{"outcome": o} for o in outcomes],
                      "session": None}}


def _is_the_bounce(rework, reason: str) -> None:
    assert rework is not None and rework.bounced is True and rework.reason == reason
    assert f"It was sent back with this reason:\n{reason}" in warm.fresh_notes(rework)
    turn = warm.resume_turn(rework, worktree="/w", branch="gb/x", instruction="REGISTER")
    assert f"The bounce. The item was sent back with this reason:\n{reason}" in turn
    assert "The hold." not in turn and "not a bounce" not in turn.replace(reason, "")


def test_a_respawn_after_a_hold_names_the_hold_not_the_old_bounce():
    """The incident's last step. The held attempt's outcome is whatever the ledger had when
    the drain read it: `released` when the reap came after the hold, nothing when the hold
    came after the reap. Neither decides it; the hold note does."""
    for outcome in ("released", None):
        rework = warm.read("GRPH-1", _details(
            OLD_BOUNCE, ["bounced", outcome], "built at 04079fc9b", HOLD))
        assert rework is not None and rework.bounced is False
        assert rework.reason.startswith("This turn follows a hold, not a bounce")
        assert HOLD in rework.reason and "04079fc9b123" in rework.reason
        assert rework.reason.index(HOLD) < rework.reason.rindex(OLD_BOUNCE)
        assert "It is history, not this turn's reason" in rework.reason
        fresh = warm.fresh_notes(rework)
        assert "sent back with this reason" not in fresh
        turn = warm.resume_turn(rework, worktree="/w", branch="gb/x", instruction="REGISTER")
        assert "The bounce." not in turn and "The hold." in turn


def test_a_respawn_after_a_bounce_keeps_the_bounce_reason():
    _is_the_bounce(warm.read("GRPH-1", _details(OLD_BOUNCE, ["bounced"])), OLD_BOUNCE)


def test_bounced_then_released_with_no_hold_note_keeps_the_bounce_reason():
    """The reviewer's case: attempt 1 bounced, attempt 2 lost its lease and answered
    nothing. Attempt 3 is told the bounce, not that the bounce is history. The same for an
    attempt that ended `blocked` or on a stale base."""
    for outcome in ("released", "blocked", "stale_base"):
        rework = warm.read("GRPH-1", _details(
            REVIEWER_BOUNCE, ["bounced", outcome],
            "attempt 2: lease lost, nothing committed"))
        _is_the_bounce(rework, REVIEWER_BOUNCE)
        assert "history" not in warm.fresh_notes(rework)


def test_an_old_hold_then_a_newer_bounce_keeps_the_bounce_reason():
    """A CI bounce, a hold after it, then a reviewer's bounce, then an attempt that was
    released: the hold note is still on the item, but it names the OLDER bounce, so the
    reviewer's bounce is what this turn answers."""
    rework = warm.read("GRPH-1", _details(
        REVIEWER_BOUNCE, ["bounced", "released", "bounced", "released"],
        "built at 04079fc9b", HOLD, "built at 0a1b2c3d4", "attempt 4: lease lost"))
    _is_the_bounce(rework, REVIEWER_BOUNCE)


def test_a_hold_note_naming_no_bounce_keeps_the_bounce_reason():
    """A hold note that does not say which bounce it followed proves nothing about the
    order, so nothing is called history on its word."""
    rework = warm.read("GRPH-1", _details(
        REVIEWER_BOUNCE, ["bounced", "released"], UNMARKED_HOLD))
    _is_the_bounce(rework, REVIEWER_BOUNCE)


def test_a_later_unmarked_hold_after_a_marked_one_is_the_hold_shown():
    """Once a hold is known to follow the standing bounce, the newest hold note is the one
    that sent the item back last."""
    later = until_merge.ci_red_reopen_note("5e6f7a8b9c0daaaa", "fleet-tests")
    rework = warm.read("GRPH-1", _details(OLD_BOUNCE, ["bounced", "released", "blocked"],
                                          HOLD, later))
    assert rework is not None and rework.bounced is False
    assert later in rework.reason and "5e6f7a8b9c0d" in rework.reason


def test_the_hold_the_gate_writes_is_the_hold_the_respawn_reads(git_repo: Path, monkeypatch):
    """Both halves through the real writer: a second red, on the head under review, of an
    item whose CI bounce is standing is reopened with a note, and the next spawn's rework
    reads that note as the hold and names its head."""
    _old, new = _branch(git_repo)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", new, "fleet-tests"))
    _quiet(monkeypatch)
    planner = _Planner()
    row = {**_row(new), "bounce_reason": OLD_BOUNCE}
    assert _ci_attested([row], git_repo, set(), planner=planner) == ([], [], [row])
    # The gate also reads the item, for the head's rerun record (GRPH-3209). One write.
    (tool, args), = [c for c in planner.calls if c[0] != "get_item_details"]
    assert tool == "update_item" and args["status"] == "next"
    note = args["evidence"][0]["detail"]
    rework = warm.read("GRPH-1", _details(OLD_BOUNCE, ["bounced", None], note))
    assert rework is not None and rework.bounced is False
    assert new[:12] in rework.reason and rework.reason.index(note) < rework.reason.rindex(
        OLD_BOUNCE)
    # A reviewer's bounce after that hold replaces the reason: the note is then the older.
    after = warm.read("GRPH-1", _details(REVIEWER_BOUNCE, ["bounced", "released", "bounced"],
                                         note))
    _is_the_bounce(after, REVIEWER_BOUNCE)
