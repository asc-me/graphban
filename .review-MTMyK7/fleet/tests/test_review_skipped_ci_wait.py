"""GRPH-2423: a review_skipped hold built only of CI waits is not a person's, and a hold
names a head.

On P122 GRPH-2410 and GRPH-2399 were parked "needs a person: review_skipped: 2 reviewers
said NOT YET" when both NOT YETs said review passed and sign_off was only refused by the PR
cooldown with no suite_green yet. Later their heads moved, and the drain still reported the
old heads' holds.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import until_merge, watcher
from gbfleet.supervisor import Limits
from gbfleet.until import (needs_person_line, review_held_for_ci, review_needs_person, run)

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

OLD = "be3eedde" + "0" * 32
NEW = "133af757" + "1" * 32
CI_WAIT = ("Review passed. Sign-off refused only by PR CI cooldown (no suite_green yet). "
           "Sign it off once suite_green is attested.")
CHANGE = "Acceptance clause 2 is not met: the stall notice test is missing."


def _note(reviewer: str, reason: str, head: str = OLD) -> dict:
    return {"kind": "note", "detail": (f"NOT YET ({reviewer}): {reason} [on head {head}, "
                                       f"revision abcdef012345, acceptance 0123456789abcdef]")}


def _why(head: str = OLD, last: str = CI_WAIT) -> str:
    return (f"review_skipped: 2 reviewers (GRPH-A1, GRPH-A2) said NOT YET on head {head[:12]} "
            f"and its acceptance has not changed since: {last}. Released when the head "
            f"changes, the description is edited, CI attests a passed suite_green on that "
            f"head, or a person writes a `review requeued` note")


def _row(*reasons: str, head: str = OLD, why: str | None = None) -> dict:
    return {"id": "GRPH-2410", "status": "review", "claimed_by": "GRPH-A0",
            "review_claimed_by": "", "branch": "gb/x", "head_commit": head,
            # A CI-wait hold is a pull request whose suite has not landed. A row
            # with no PR is a different wait (GRPH-2776); these fixtures have one.
            "pr": "https://github.com/o/r/pull/2410",
            "evidence": [_note(f"GRPH-A{i + 1}", r) for i, r in enumerate(reasons)],
            "review_needs_person": why if why is not None else _why(last=reasons[-1])}


# -- the classifier -----------------------------------------------------------------------

def test_two_ci_wait_not_yets_are_not_a_person_hold():
    """Sabotage: make `ci_wait_only` return False. Both count and the row is a person's."""
    row = _row(CI_WAIT, CI_WAIT)
    assert watcher.review_hold(row)[0] == "ci"
    assert review_needs_person(row) == ""
    assert review_held_for_ci(row)
    assert watcher.person_act(row) == ""


def test_one_ci_wait_and_one_change_ask_is_under_the_limit():
    row = _row(CHANGE, CI_WAIT)
    assert watcher.review_hold(row)[0] == "ci"
    assert review_needs_person(row) == ""


def test_two_change_asks_on_an_unchanged_head_still_hold_for_a_person():
    """Today's rule: two reviewers asking for a change on the same head and acceptance."""
    row = _row(CHANGE, "The red CI run fails test_status; fix it.")
    assert watcher.review_hold(row)[0] == "person"
    assert review_needs_person(row) == row["review_needs_person"]
    assert not review_held_for_ci(row)
    assert watcher.person_act(row).startswith("GRPH-2410: review_skipped")


def test_a_red_ci_not_yet_asks_for_a_change():
    assert not watcher.ci_wait_only("suite_green failed on the head: test_x fails")
    assert watcher.ci_wait_only("CI has not reported suite_green yet")
    assert watcher.ci_wait_only("Sign-off refused: pr_cooldown, CI not attested yet")


def test_a_blocker_is_a_person_hold_whatever_the_notes_say():
    row = dict(_row(CI_WAIT, CI_WAIT), blocker="Needs a person: live check",
               review_needs_person="review_skipped: blocked by a person-only step: x")
    assert watcher.review_hold(row)[0] == "person"


def test_a_hold_with_no_readable_notes_stays_the_servers_word():
    row = dict(_row(CI_WAIT, CI_WAIT), evidence=[])
    assert watcher.review_hold(row)[0] == "person"


def test_the_hold_on_an_old_head_is_not_reported_after_the_head_moves():
    """Sabotage: drop the head comparison in `review_hold`. The new head reads as held."""
    row = _row(CHANGE, CHANGE, head=NEW, why=_why(head=OLD, last=CHANGE))
    assert watcher.review_hold(row)[0] == "stale"
    assert review_needs_person(row) == ""
    assert watcher.person_act(row) == ""


def test_a_head_read_from_ci_when_no_head_commit_is_reported():
    row = dict(_row(CHANGE, CHANGE, why=_why(head=OLD, last=CHANGE)), head_commit="")
    row["evidence"].append({"kind": "attestation", "adapter": "github-actions",
                            "commit": NEW, "predicates": [{"name": "suite_green",
                                                           "passed": True}]})
    assert watcher.review_hold(row)[0] == "stale"


# -- CI has answered: the hold is not a CI wait whatever the notes mention -----------------

#: Change asks that mention CI and use none of `_ASKS_CHANGE`'s words (the GRPH-2423 bounce).
GREEN_ASKS = (
    "suite_green is attested; acceptance clause 2 is not implemented in until.py",
    "CI is green (suite_green) but the stall notice path has no test",
    "suite_green passed, yet the new head still reports the old hold in status",
)


def _suite(passed: bool = True, commit: str = OLD, **extra) -> dict:
    return {"kind": "attestation", "adapter": "github-actions", "commit": commit,
            "predicates": [{"name": "suite_green", "passed": passed}], **extra}


def _started(commit: str = OLD) -> dict:
    return {"kind": "attestation", "adapter": "github-actions", "commit": commit,
            "predicates": [{"name": "ci_in_progress", "passed": True}]}


def _green_then(*reasons: str) -> dict:
    """NOT YETs recorded AFTER a passing suite_green on the head: the server keeps the hold."""
    row = _row(*reasons)
    row["evidence"].insert(0, _suite())
    return row


def test_change_asks_that_mention_suite_green_on_a_green_head_hold_for_a_person():
    """Sabotage: drop the `green or red_since` check in `review_hold`. Each pair reads `ci`:
    a hold "until suite_green lands" on a head that is already green, which nothing clears."""
    for first in GREEN_ASKS:
        for second in GREEN_ASKS:
            row = _green_then(first, second)
            assert watcher.review_hold(row)[0] == "person", (first, second)
            assert review_needs_person(row) == row["review_needs_person"]
            assert not review_held_for_ci(row)
            assert watcher.person_act(row).startswith("GRPH-2410: review_skipped")


def test_ci_wait_notes_on_a_green_head_are_a_persons_too():
    """The reviewers wrote after the green, so no later green releases it server-side."""
    assert watcher.review_hold(_green_then(CI_WAIT, CI_WAIT))[0] == "person"


def test_a_green_that_covers_the_head_by_its_range_counts():
    row = _row(*GREEN_ASKS[:2])
    row["evidence"].insert(0, _suite(commit=NEW, range=[NEW, OLD]))
    assert watcher.review_hold(row)[0] == "person"


def test_a_green_on_another_commit_or_a_run_that_only_started_is_no_answer():
    row = _row(CI_WAIT, CI_WAIT)
    row["evidence"][:0] = [_suite(commit=NEW), _started()]
    row["evidence"].append(_started())
    assert watcher.review_hold(row)[0] == "ci"


def test_a_red_run_after_the_ci_wait_notes_is_cis_answer():
    """CI said no on the held head: waiting on it releases nothing."""
    row = _row(CI_WAIT, CI_WAIT)
    row["evidence"].append(_suite(passed=False))
    assert watcher.review_hold(row)[0] == "person"
    mixed = _row(CI_WAIT, CI_WAIT)
    mixed["evidence"].append({"kind": "attestation", "commit": OLD, "predicates": [
        {"name": "suite_green", "passed": True}, {"name": "suite_green", "passed": False}]})
    assert watcher.review_hold(mixed)[0] == "person"  # a failing predicate wins the receipt


def test_a_red_run_the_reviewers_already_knew_of_leaves_a_ci_wait():
    """Red, then two reviewers waiting on the rerun: CI has not answered since."""
    row = _row(CI_WAIT, CI_WAIT)
    row["evidence"].insert(0, _suite(passed=False))
    assert watcher.review_hold(row)[0] == "ci"


# -- the stuck watcher (`gbfleet service status`, the stall notice) ------------------------

def _judged(row: dict) -> dict:
    return watcher._judge("drain-p122", "GRPH-P122", [row], [row], set())


def test_the_stuck_watcher_reports_two_change_asks_as_a_persons():
    row = _judged(_row(CHANGE, CHANGE))
    assert row["reason"] == watcher.REASON_PERSON
    assert "GRPH-2410" in row["person_act"] and OLD[:12] in row["person_act"]


def test_the_stuck_watcher_reports_a_hold_on_a_green_head_as_a_persons():
    row = _judged(_green_then(*GREEN_ASKS[:2]))
    assert row["reason"] == watcher.REASON_PERSON
    assert "GRPH-2410" in row["person_act"]


def test_the_stuck_watcher_does_not_report_a_ci_wait_hold_as_a_persons():
    """Sabotage: make `needs_person` return every hold. It reads `needs-person` again."""
    row = _judged(_row(CI_WAIT, CI_WAIT))
    assert row["reason"] == watcher.REASON_IDLE  # withheld from review, so not unclaimed
    assert "person_act" not in row


def test_the_stuck_watcher_does_not_report_an_old_heads_hold_after_the_head_moves():
    """Sabotage: filter `_judge`'s reviews on the raw `review_needs_person`. The new head's
    row stops being an unclaimed review."""
    row = _judged(_row(CHANGE, CHANGE, head=NEW, why=_why(head=OLD, last=CHANGE)))
    assert row["reason"] == watcher.REASON_REVIEW  # the new head is reviewable work
    assert row["detail"] == "GRPH-2410"
    assert "person_act" not in row and OLD[:12] not in str(row)


# -- CI's answer was a killed job: it waits on the drain's one rerun (GRPH-3211) ----------

KILLED = "failing jobs: backend; timed out: backend timed out after 40m — not a test failure"


def _red_on(detail: str, **extra) -> dict:
    return _suite(False, **extra) | {"predicates": [
        {"name": "suite_green", "passed": False, "detail": detail}]}


def _killed_row(*reasons: str, detail: str = KILLED) -> dict:
    row = _row(*reasons)
    row["evidence"].append(_red_on(detail))
    return row


@pytest.mark.parametrize("asks", [(CI_WAIT, CI_WAIT), (CHANGE, CHANGE)])
def test_a_killed_red_after_the_notes_waits_on_the_rerun(asks):
    row = _killed_row(*asks)
    assert watcher.review_hold(row)[0] == "rerun"
    assert review_needs_person(row) == "" and not review_held_for_ci(row)
    assert _judged(row)["reason"] == watcher.REASON_REVIEW  # with no drain on it, it is stuck
    assert watcher.review_hold(dict(row, blocker="a person"))[0] == "person"


@pytest.mark.parametrize("real", ["first failing tests: tests/x.py::t",
                                  "no failing test named: web: exit code 1"])
def test_a_killed_job_beside_a_real_failure_is_not_a_rerun(real):
    row = _killed_row(CI_WAIT, CI_WAIT, detail=f"{KILLED}; {real}")
    assert watcher.review_hold(row)[0] == "person"


def test_the_newest_answer_decides_whether_it_waits_on_a_rerun():
    row = _killed_row(CI_WAIT, CI_WAIT)
    row["evidence"].append(_red_on("first failing tests: tests/x.py::t"))
    assert watcher.review_hold(row)[0] == "person"


@pytest.mark.parametrize("verdict", ["red", "external", "unknown", "green"])
def test_the_drain_reads_a_killed_hold_and_starts_no_reviewer(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch, verdict,
):
    """Sabotage: drop `review_held_for_rerun` from the filter in `until`: the gate never reads
    the row. Drop the `held` split in `_ci_attested`: a reviewer is started for it."""
    read: list[str] = []

    def gate(*a):
        read.append(verdict)
        if len(read) > 3:
            rows.clear()
        return verdict, OLD, "backend"

    monkeypatch.setattr(until_merge, "ci_verdict", gate)
    monkeypatch.setattr(until_merge, "_return_or_block_ci_red", lambda *a, **k: False)
    rows = [_killed_row(CHANGE, CHANGE)]
    result, roles = _go(git_repo, tmp_path, scripts, state, rows)
    assert read and roles == []
    assert result.reason != "review-needs-person"


# -- the drain ----------------------------------------------------------------------------

def _go(git_repo, tmp_path, scripts, state, review, sleep=lambda _: None):
    workspace = tmp_path / "ws"
    roles: list[str] = []
    planner, supervisor = _clients(workspace, review=review, minted_roles=roles)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=sleep, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    return result, roles


def test_a_ci_wait_hold_does_not_end_the_drain_needing_a_person(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Sabotage: count `ci` holds in `needs_person`. It exits `review-needs-person`."""
    result, roles = _go(git_repo, tmp_path, scripts, state, [_row(CI_WAIT, CI_WAIT)])
    assert roles == []  # still withheld from claim_review: no seat for it
    assert result.reason == "idle-with-waits"
    assert not any(w.startswith("review-needs-person") for w in result.wave.review_waits)
    assert any("GRPH-2410: review_waits_on_ci" in w and OLD[:12] in w for w in result.waits)


def test_a_hold_on_a_green_head_ends_the_drain_needing_a_person(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Sabotage: drop the `green or red_since` check in `review_hold`. The drain ends
    `idle-with-waits` on a CI wait that cannot end, and no person is told."""
    held = _green_then(*GREEN_ASKS[:2])
    result, roles = _go(git_repo, tmp_path, scripts, state, [held])
    assert roles == []  # withheld from claim_review: no seat for it
    assert result.reason == "review-needs-person"
    assert needs_person_line(held) in result.wave.review_waits
    assert not any("review_waits_on_ci" in w for w in result.waits)


def test_once_suite_green_releases_it_the_row_gets_a_reviewer(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """The server drops `review_needs_person` on a green head; the next poll spawns one."""
    rows = [_row(CI_WAIT, CI_WAIT)]

    def green(_):
        rows[0].pop("review_needs_person", None)

    result, roles = _go(git_repo, tmp_path, scripts, state, rows, sleep=green)
    assert "worker" in roles  # a review seat was minted for the released row
    assert not any("review_waits_on_ci" in w for w in result.wave.review_waits)


def test_a_needs_person_line_from_an_old_head_is_dropped_when_the_head_moves(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Sabotage: drop the `wave.review_waits` prune. The old head's line is still reported."""
    held = _row(CHANGE, CHANGE, why=_why(head=OLD, last=CHANGE))
    old_line = needs_person_line(held)
    rows = [held]
    ticks = {"n": 0}

    def move(_):
        ticks["n"] += 1
        if ticks["n"] == 1:
            # The builder merged base in: a new head, and the server releases the old hold.
            rows[0] = dict(held, head_commit=NEW)
            rows[0].pop("review_needs_person")

    result, _ = _go(git_repo, tmp_path, scripts, state, rows, sleep=move)
    assert result.reason != "review-needs-person"
    assert old_line not in result.wave.review_waits
    assert "review_waits" not in result.as_json() or old_line not in result.as_json()[
        "review_waits"]
