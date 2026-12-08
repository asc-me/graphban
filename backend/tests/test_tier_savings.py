"""GRPH-P117 "Savings measure" — the REST figures (GRPH-2313).

Routed attempts (`tier_source = decider`) against held-out ones (`tier_source = holdout`), same
project and window. Attempt rows are seeded straight into `attempt_telemetry`: what is under
test is the rollup and the route, not how a delegation derives its row.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from itertools import count

import pytest

from app.models import AttemptTelemetry, Item
from app.services import harness as harness_svc

_n = count(1)


@pytest.fixture()
def project(client, auth):
    return client.post("/api/projects", json={"name": f"Sav{uuid.uuid4().hex[:6]}"},
                       headers=auth).json()["id"]


def _attempt(s, project_id, *, source, tier, outcome, wall=None, tokens=None, band="M",
             item=None, days_ago=1):
    """One finished attempt. `item=None` makes a fresh item (a first delegation)."""
    if item is None:
        num = next(_n)
        item = Item(id=f"sv{uuid.uuid4().hex[:10]}", project_id=project_id, number=num,
                    title=f"t{num}", status="review")
        s.add(item)
        s.flush()
    s.add(AttemptTelemetry(
        id=f"at_{uuid.uuid4().hex[:12]}", project_id=project_id, item_id=item.id,
        tier_source=source, tier_requested=tier, outcome=outcome, size_band=band,
        wall_seconds=wall, tokens_in=tokens, tokens_out=0 if tokens is not None else None,
        derived_at=datetime.now(timezone.utc) - timedelta(days=days_ago)))
    s.flush()
    return item


def _seed(project_id, *, routed=20, holdout=20):
    """`routed` decider attempts: half cheap and signed off, half frontier and signed off.
    `holdout` held-out (cheap) attempts: a quarter fail; each failure's item then signs off
    on a frontier retry, so its bounced tokens and wall land in the holdout's numerator."""
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        for i in range(routed):
            tier = "cheap" if i % 2 == 0 else "frontier"
            _attempt(s, project_id, source="decider", tier=tier, outcome="signed_off",
                     wall=100, tokens=1000, band="S" if i % 2 == 0 else "L")
        for i in range(holdout):
            if i % 4 == 0:
                item = _attempt(s, project_id, source="holdout", tier="cheap",
                                outcome="bounced", wall=100, tokens=1000)
                _attempt(s, project_id, source=None, tier="frontier", outcome="signed_off",
                         wall=200, tokens=2000, item=item)
            else:
                _attempt(s, project_id, source="holdout", tier="cheap", outcome="signed_off",
                         wall=100, tokens=1000)
        # Outside the window, and an attempt nobody routed: neither is counted.
        _attempt(s, project_id, source="decider", tier="cheap", outcome="bounced",
                 wall=9999, tokens=9999, days_ago=400)
        _attempt(s, project_id, source=None, tier="cheap", outcome="bounced", wall=9999)
        s.commit()
    finally:
        s.close()


def test_both_groups_figures_with_routed_and_holdout_on_record(client, auth, project):
    _seed(project)
    r = client.get(f"/api/harness/savings?project_id={project}", headers=auth)
    assert r.status_code == 200, r.text
    out = r.json()
    routed, hold = out["routed"], out["holdout"]

    assert (routed["n"], hold["n"]) == (20, 20)
    assert routed["sign_off_rate"] == 1.0
    assert hold["sign_off_rate"] == 0.75
    assert routed["signed_off_items"] == hold["signed_off_items"] == 20
    assert routed["wall_seconds_per_sign_off"] == 100.0
    assert routed["tokens_per_sign_off"] == 1000.0
    # 20 holdout attempts at 100 s / 1000 tok, plus 5 frontier retries at 200 s / 2000 tok,
    # over 20 signed-off items: the bounced attempts are in the numerator (PRD-41 D16).
    assert hold["wall_seconds_per_sign_off"] == 150.0
    assert hold["tokens_per_sign_off"] == 1500.0
    assert routed["size_bands"] == {"S": 10, "M": 0, "L": 10}
    assert hold["size_bands"] == {"S": 0, "M": 20, "L": 0}

    # 10 frontier-routed items x the holdout's 25% cheap failure rate / 75% sign-off rate.
    assert out["frontier_routed"] == 10
    assert out["cheap_failures_avoided"] == 2.5
    assert out["cheap_sign_offs_forgone"] == 7.5
    assert out["estimate"] is True
    assert out["saved_per_sign_off"] == {"wall_seconds": 50.0, "tokens": 500.0}
    assert out["floor"] == harness_svc.SAVINGS_FLOOR == 20
    assert out["below_floor"] is False
    assert routed["below_floor"] is False and hold["below_floor"] is False


def test_below_the_floor_in_either_group_still_returns_figures_flagged(client, auth, project):
    _seed(project, routed=20, holdout=19)
    out = client.get(f"/api/harness/savings?project_id={project}", headers=auth).json()
    assert out["below_floor"] is True
    assert out["holdout"]["below_floor"] is True and out["routed"]["below_floor"] is False
    # Figures come back with their n, never withheld and never zeroed.
    assert out["holdout"]["n"] == 19
    assert out["cheap_failures_avoided"] is not None
    assert out["saved_per_sign_off"]["wall_seconds"] is not None


def test_no_holdout_has_no_fallback_baseline(client, auth, project):
    _seed(project, routed=25, holdout=0)
    out = client.get(f"/api/harness/savings?project_id={project}", headers=auth).json()
    assert out["below_floor"] is True
    assert out["holdout"]["n"] == 0 and out["holdout"]["sign_off_rate"] is None
    assert out["cheap_failures_avoided"] is None and out["cheap_sign_offs_forgone"] is None
    assert out["saved_per_sign_off"] == {"wall_seconds": None, "tokens": None}
    assert out["routed"]["n"] == 25


def test_unreported_tokens_are_not_a_zero(client, auth, project):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        _attempt(s, project, source="decider", tier="cheap", outcome="signed_off", wall=60)
        s.commit()
    finally:
        s.close()
    routed = client.get(f"/api/harness/savings?project_id={project}",
                        headers=auth).json()["routed"]
    assert routed["wall_seconds_per_sign_off"] == 60.0
    assert routed["tokens_per_sign_off"] is None and routed["tokens_reported"] == 0


def test_the_route_refuses_a_bad_window_and_an_unreachable_project(client, auth, project):
    r = client.get(f"/api/harness/savings?project_id={project}&window_days=0", headers=auth)
    assert r.status_code == 422
    assert client.get("/api/harness/savings?project_id=nope",
                      headers=auth).status_code in (403, 404)
