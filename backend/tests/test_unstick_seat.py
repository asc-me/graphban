"""GRPH-2286: the server records one unstick seat per stuck drain and reason (P115 D1)."""
from datetime import datetime, timedelta, timezone

import pytest

from app.services import fleet


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Unstick"}, headers=auth).json()["id"]


@pytest.fixture(autouse=True)
def _planner(monkeypatch):
    monkeypatch.setattr(fleet, "eligible_roles", lambda api_key: ("planner", "worker"))


def _mint(db, proj, drain="GRPH-P1", reason="idle"):
    return fleet.mint_unstick_seat(db, minter_id="w", project_id=proj, api_key=None,
                                   drain=drain, reason=reason)


def test_seat_is_recorded_against_drain_and_reason(db, proj):
    row, _ = _mint(db, proj)
    assert row.wave == "unstick:GRPH-P1:idle"
    assert fleet.unstick_attempt(db, proj, "GRPH-P1", "idle")["id"] == row.id
    assert fleet.unstick_attempt(db, proj, "GRPH-P1", "stuck") is None


def test_a_recorded_attempt_mints_no_second_seat(db, proj):
    assert _mint(db, proj) is not None
    assert _mint(db, proj) is None
    assert _mint(db, proj, reason="review-unclaimed") is not None


def test_seat_expired_as_never_registered_is_not_an_attempt(db, proj):
    row, _ = _mint(db, proj)
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert fleet.unstick_attempt(db, proj, "GRPH-P1", "idle") is None
    assert _mint(db, proj) is not None


def test_a_consumed_seat_stays_an_attempt_past_expiry(db, proj):
    row, _ = _mint(db, proj)
    row.consumed_at = datetime.now(timezone.utc)
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert fleet.unstick_attempt(db, proj, "GRPH-P1", "idle") is not None
    assert _mint(db, proj) is None
