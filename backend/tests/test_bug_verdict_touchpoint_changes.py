"""GRPH-3585: touchpoint changes made outside a save of the bug still reach its verdicts.

1. An observation that widens a `bug` item's touchpoints updates its review verdicts in the
   same operation (`fleet.record_observation`). Sabotage: drop the `on_bug_updated` call
   after the `changed_symbols` union and `test_a_widening_observation_updates_the_verdict`
   fails (the check stays `confirmed`).
2. A change to a reviewed item's touchpoints is picked up by the existing nightly
   `harness.check_reviews`, which recomputes every check against open bugs. No per-save work.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models import HarnessReviewCheck, Item
from app.services import harness as hsvc
from app.services import items as items_svc
from app.services import keys as keys_svc
from tests.test_fleet_observations import _bind, _post, _project

PATH = "backend/app/services/thing.py"


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _check(db, proj, item_id):
    row = HarnessReviewCheck(
        id=f"hrc_{uuid.uuid4().hex[:12]}", project_id=proj, delegation_id=uuid.uuid4().hex,
        item_id=item_id, reviewer_agent_id="r", verdict="signed_off", kind="confirmed",
        verdict_at=datetime.now(timezone.utc) - timedelta(days=1))
    db.add(row)
    db.commit()
    return row.id


def _state(db, check_id):
    db.expire_all()
    row = db.get(HarnessReviewCheck, check_id)
    return row.kind, row.unconfirmed


def test_a_widening_observation_updates_the_verdict(client, auth, db):
    proj, hand, planner = _project(client, auth)
    reviewed = items_svc.create_item(db, title="reviewed", project_id=proj, touchpoints=[PATH])
    check_id = _check(db, proj, reviewed.id)
    db.commit()
    bug = items_svc.create_item(db, title="a bug", description=f"caused by {reviewed.id}",
                                project_id=proj, status="next",
                                tags=["bug"], touchpoints=["backend/elsewhere.py"])
    bug_key = bug.key
    assert _state(db, check_id) == ("confirmed", False)
    _bind(db, proj, bug_key, wave="wave-1")
    got = _post(client, planner, item_id=bug_key, kind="changed_symbols", branch="gb/o",
                reason=f"{PATH}\n")
    assert got.status_code == 200, got.text
    assert _state(db, check_id) == ("miss", True)


def test_a_reviewed_items_touchpoint_change_is_picked_up_by_the_recompute(db, client, auth):
    proj = client.post("/api/projects", json={"name": "TP"}, headers=auth).json()["id"]
    reviewed = items_svc.create_item(db, title="reviewed", project_id=proj,
                                     touchpoints=["backend/elsewhere.py"])
    check_id = _check(db, proj, reviewed.id)
    items_svc.create_item(db, title="a bug", description=f"caused by {reviewed.id}",
                          project_id=proj, status="next",
                          tags=["bug"], touchpoints=[PATH])
    db.commit()
    assert _state(db, check_id) == ("confirmed", False)
    row = db.get(Item, keys_svc.resolve_item(db, reviewed.id) or reviewed.id)
    row.touchpoints = [PATH]
    db.commit()
    hsvc.check_reviews(db, proj)
    db.commit()
    assert _state(db, check_id) == ("miss", True)
