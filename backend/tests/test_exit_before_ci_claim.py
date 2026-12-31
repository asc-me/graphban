"""GRPH-3581: an exited builder's item is not claimable, or requeued, while CI is out.

The fleet half is `fleet/tests/test_exit_before_ci.py`.

Sabotage: drop the `ci_wait_open` line in `_is_claimable` or in `requeue_offline_items` and
the first test fails.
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


def _handbacks(item) -> list[str]:
    return [str(e.get("detail") or "") for e in (item.evidence or [])
            if isinstance(e, dict) and str(e.get("detail") or "").startswith("RELEASED")]


def test_red_ci_or_the_limit_ends_the_wait(db):
    later = int(time.time()) + 3600
    assert items_svc.ci_wait_open(_hold(db, [_note(later), _ci(NEW, passed=True)]))
    assert not items_svc.ci_wait_open(_hold(db, [_note(later), _ci(NEW, passed=False)]))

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
