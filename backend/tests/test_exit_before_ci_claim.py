"""GRPH-3581: an exited builder's item is not claimable, or requeued, while CI is out.

The fleet half is `fleet/tests/test_exit_before_ci.py`.

Sabotage: drop the `ci_wait_open` line in `_is_claimable` or in `requeue_offline_items` and
the first test fails. Put the deadline check ahead of the passing flag in `ci_wait_open` and
the green-across-the-deadline test fails on both paths. Drop the holder comparison there and
the one-claim test fails.
"""
from __future__ import annotations

import time
from datetime import timedelta

from app.models import Agent, utcnow
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from tests.test_review_head_commit import NEW, _ci, _hold, db  # noqa: F401


def _note(until: int) -> dict:
    return {"kind": "note", "detail": f"{items_svc.CI_WAIT_MARKER}{NEW} until {until}, "
                                      "held by GRPH-A3581; its child exited"}


def _exited(db, evidence):
    """An offline holder whose lease lapsed long ago: CI is taking longer than it."""
    item = _hold(db, evidence, who="GRPH-A3581")
    db.add(Agent(id="GRPH-A3581", project_id="core", number=993581, label="gone",
                 last_seen_at=utcnow() - timedelta(days=1), state="working"))
    item.claimed_at = utcnow() - timedelta(seconds=items_svc.DEFAULT_LEASE_SECONDS * 3)
    db.commit()
    return item


def _cutoff():
    return utcnow() - timedelta(seconds=items_svc.DEFAULT_LEASE_SECONDS)


def test_the_wait_outlives_the_lease(db):
    item = _exited(db, [_note(int(time.time()) + 3600)])

    assert items_svc._is_claimable(item, _cutoff()) is False
    assert fleet_svc.requeue_offline_items(db, project_id="core") == []
    db.refresh(item)
    assert item.status == "in_progress" and item.claimed_by == "GRPH-A3581"


def test_a_green_head_keeps_its_hold_across_the_deadline(db):
    """The drain was down across the deadline and CI passed meanwhile. The first sweep after
    that must not offer finished, green work to a second builder: the limit is for a head
    CI never reports. Both paths, the claim and the sweep."""
    item = _exited(db, [_note(int(time.time()) - 1), _ci(NEW, passed=True)])

    assert items_svc.ci_wait_open(item) is True
    assert items_svc.ci_wait_end_reason(item) == ""
    assert items_svc._is_claimable(item, _cutoff()) is False
    assert fleet_svc.requeue_offline_items(db, project_id="core") == []
    db.refresh(item)
    assert item.status == "in_progress" and item.claimed_by == "GRPH-A3581"
    assert not (item.bounce_reason or "") and _handbacks(item) == []


def test_a_green_wait_is_one_claims_and_does_not_pin_a_later_builder(db):
    """Green holds with no deadline, so it must not outlive the claim it was written for.

    A second builder that lapses on an item whose old head once passed is requeued as any
    lapsed claim is, with no CI sentence: its lapse is not that wait's ending."""
    green = [_note(int(time.time()) + 3600), _ci(NEW, passed=True)]
    other = _hold(db, green, who="GRPH-A2")
    assert items_svc.ci_wait_open(other) is False
    assert items_svc.ci_wait_end_reason(other) == ""

    # The same agent again, after the item went to review and came back, or was handed back.
    # `review_sequence` is the server's own stamp on a review transition; `update_item`
    # drops it from a client's evidence, so the row is written as the server writes it.
    bounced = {"kind": "note", "detail": "GRPH-R1 requested changes.", "review_sequence": 2,
               "review_invalidated": True}
    handback = {"kind": "note", "detail": "RELEASED (GRPH-A3581): starting over"}
    for after in (bounced, handback):
        again = _then(db, _hold(db, green, who="GRPH-A3581"), after)
        assert items_svc.ci_wait_open(again) is False, after

    item = _then(db, _exited(db, green), bounced)
    assert items_svc._is_claimable(item, _cutoff()) is True
    assert fleet_svc.requeue_offline_items(db, project_id="core") == [item.id]
    db.refresh(item)
    assert item.status == "next" and not (item.bounce_reason or "")


def _then(db, item, row: dict):
    item.evidence = [*(item.evidence or []), row]
    db.commit()
    db.refresh(item)
    return item


def _handbacks(item) -> list[str]:
    return [str(e.get("detail") or "") for e in (item.evidence or [])
            if isinstance(e, dict) and str(e.get("detail") or "").startswith("RELEASED")]


def test_red_ci_or_the_limit_ends_the_wait(db):
    later = int(time.time()) + 3600
    assert items_svc.ci_wait_open(
        _hold(db, [_note(later), _ci(NEW, passed=True)], who="GRPH-A3581"))
    assert not items_svc.ci_wait_open(
        _hold(db, [_note(later), _ci(NEW, passed=False)], who="GRPH-A3581"))

    item = _exited(db, [_note(int(time.time()) - 1)])
    assert items_svc._is_claimable(item, _cutoff()) is True
    assert fleet_svc.requeue_offline_items(db, project_id="core") == [item.id]
    db.refresh(item)
    assert item.status == "next"
    assert "passed its limit" in (item.bounce_reason or "")
    assert any("passed its limit" in note for note in _handbacks(item))


def test_sweep_first_red_names_the_failing_job(db):
    """fleet_status requeues before the drain settles. The job stays on the item."""
    red = _ci(NEW, passed=False)
    red["predicates"][0]["detail"] = "failed: postgres shard 2"
    item = _exited(db, [_note(int(time.time()) + 3600), red])
    assert items_svc.ci_wait_open(item) is False

    assert fleet_svc.requeue_offline_items(db, project_id="core") == [item.id]
    db.refresh(item)

    assert item.status == "next"
    assert "postgres shard 2" in (item.bounce_reason or "")
    assert any("postgres shard 2" in note for note in _handbacks(item))


def test_a_drain_release_keeps_the_same_red_reason(db):
    """The drain settles the child while the claim is still held. Same sentence."""
    red = _ci(NEW, passed=False)
    red["predicates"][0]["detail"] = "failed: postgres shard 2"
    item = _exited(db, [_note(int(time.time()) + 3600), red])
    reason = items_svc.ci_wait_end_reason(item)
    assert "postgres shard 2" in reason

    released = items_svc.release_item(db, item.id, "GRPH-A3581", reason=reason)
    assert released is not None and released.status == "next"
    assert released.bounce_reason == reason
    assert any(reason in note for note in _handbacks(released))
