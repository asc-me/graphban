"""GRPH-2469: a review hold whose NOT YETs only waited on CI is not "needs a person", and
the drain notice is not `stalled` on its account.

On the P124 drain GRPH-2442 (head 82ad812bc42f) was in review. Two reviewers wrote NOT YET
before CI finished: "sign_off refused only for missing suite_green at this head (CI not
reported). Ready to sign once CI is green". The word "missing" read as a change ask, so the
hold counted as a person's: `until` exited `review-needs-person` and the notice went out
`stalled` with "needs a person". Nothing needed a person.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import drain_outcome as outcome
from gbfleet import watcher
from gbfleet.until import (
    Wave,
    ci_held_line,
    needs_person_line,
    notify_outcome,
    review_held_for_ci,
    review_needs_person,
)
from tests.test_review_skipped_ci_wait import CHANGE, OLD, _go, _note, _suite, _why
from tests.test_until_notify import FakeServer

#: The P124 wording, both reviewers.
MISSING = ("diff meets all bullets + acceptance; sign_off refused only for missing "
           "suite_green at this head (CI not reported). Ready to sign once CI is green.")
MISSING_2 = ("All acceptance met. Cannot sign: suite_green is still missing on this head, "
             "the Windows CI job is pending.")


def _row(*reasons: str, evidence: list[dict] | None = None) -> dict:
    return {"id": "GRPH-2442", "status": "review", "claimed_by": "GRPH-A0",
            "review_claimed_by": "", "branch": "gb/x", "head_commit": OLD, "tags": [],
            "pr": "https://github.com/o/r/pull/2442",
            "evidence": [_note(f"GRPH-A{i + 1}", r) for i, r in enumerate(reasons)]
            + list(evidence or []),
            "review_needs_person": _why(last=reasons[-1])}


def test_two_missing_suite_green_not_yets_end_the_drain_waiting_on_ci(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Sabotage: make `review_hold` return "person" for this case (or drop `_CI_ABSENT`).
    The drain exits `review-needs-person` and this fails."""
    held = _row(MISSING, MISSING_2)
    result, roles = _go(git_repo, tmp_path, scripts, state, [held])
    assert roles == []  # still withheld from claim_review: no seat for it
    assert result.reason != "review-needs-person"
    assert result.reason == "idle-with-waits"
    assert not any(w.startswith(outcome.NEEDS_PERSON) for w in result.wave.review_waits)
    assert ci_held_line(held) in result.wave.review_waits


def test_the_classifier_reads_missing_suite_green_as_a_ci_wait():
    held = _row(MISSING, MISSING_2)
    assert watcher.ci_wait_only(MISSING) and watcher.ci_wait_only(MISSING_2)
    assert watcher.review_hold(held)[0] == "ci"
    assert review_needs_person(held) == ""
    assert review_held_for_ci(held)
    assert watcher.person_act(held) == ""


def test_a_missing_test_is_still_a_change_ask():
    assert not watcher.ci_wait_only(CHANGE + " No suite_green yet either.")
    assert not watcher.ci_wait_only("missing suite_green; and CI failed on windows")
    assert not watcher.ci_wait_only("The sabotage receipt is missing; no suite_green yet")


def test_two_change_asks_still_hold_for_a_person():
    held = _row(CHANGE, "The sabotage test is missing; no suite_green yet")
    assert watcher.review_hold(held)[0] == "person"
    assert review_needs_person(held) == held["review_needs_person"]


def test_ci_wait_notes_standing_after_a_green_or_red_suite_green_are_a_persons():
    for passed in (True, False):
        held = _row(MISSING, MISSING_2, evidence=[_suite(passed)])
        assert watcher.review_hold(held)[0] == "person", passed
        assert review_needs_person(held)


# -- the drain notice ---------------------------------------------------------------------

def _notice(items: list[dict], review_waits: list[str], reason: str = "idle-with-waits"):
    server, hooks = FakeServer(), []
    # A review row nobody holds: a live builder or reviewer lease is `working` already.
    server.items = [dict(r, claimed_by="") for r in items]
    wave = Wave()
    wave.review_waits.extend(review_waits)
    notify_outcome(server, wave, reason, "GRPH-P124", on_notice=hooks.append)
    return server, hooks


def test_a_ci_held_review_item_is_not_a_stalled_notice_and_names_the_ci_wait():
    """Sabotage: drop the `on_ci` check in `classify`. The notice goes out `stalled`."""
    held = _row(MISSING, MISSING_2)
    server, hooks = _notice([held, {"id": "GRPH-1", "status": "done", "tags": []}],
                            [ci_held_line(held)])
    assert server.notices == [] and hooks == []  # `working`: nothing to tell a person
    found = outcome.classify("idle-with-waits", [outcome.OpenItem("GRPH-2442", "review")],
                             review_waits=[ci_held_line(held)])
    assert found.state == outcome.WORKING
    assert found.reasons["GRPH-2442"].startswith(outcome.CI_WAIT)
    assert OLD[:12] in found.reasons["GRPH-2442"]
    assert "needs a person" not in found.reasons["GRPH-2442"]


def test_a_ci_held_review_item_is_not_unfinished_so_the_prd_drain_is_not_stuck():
    held = _row(MISSING, MISSING_2)
    items = [outcome.OpenItem("GRPH-2442", "review")]
    assert outcome.unfinished(items, review_waits=[ci_held_line(held)]) == {}
    assert outcome.unfinished(items, review_waits=[]) == {
        "GRPH-2442": "in review, no live reviewer"}


def test_a_stall_elsewhere_names_the_ci_wait_for_the_held_item():
    held = _row(MISSING, MISSING_2)
    _, hooks = _notice(
        [held, {"id": "GRPH-9", "status": "blocked", "tags": [], "blocker": "needs a key"}],
        [ci_held_line(held)])
    assert len(hooks) == 1 and hooks[0]["outcome"] == outcome.STALLED
    why = {o["item"]: o["reason"] for o in hooks[0]["open"]}
    assert why["GRPH-2442"].startswith(outcome.CI_WAIT)
    assert why["GRPH-9"] == "not ready: blocked: needs a key"


def test_a_persons_hold_is_still_stalled_and_says_so():
    held = _row(CHANGE, "The sabotage test is missing; no suite_green yet")
    _, hooks = _notice([held], [needs_person_line(held)], reason="review-needs-person")
    assert len(hooks) == 1 and hooks[0]["outcome"] == outcome.STALLED
    assert hooks[0]["open"][0]["reason"].startswith("needs a person: review_skipped")
