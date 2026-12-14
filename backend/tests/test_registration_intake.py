"""GRPH-2108: the Ascme Labs registration intake, `POST /api/public/registrations`.

Contract: `{event, deployment_id, email, name, date, license_version}`; 202 on accept,
idempotent on (deployment_id, email, event, date); 4xx naming the field on a malformed body;
429 per deployment_id when over its rate.
"""
import pytest
from sqlalchemy import func, select

from app.models import RegistrationIntake
from app.services import registration_intake as intake_svc

URL = "/api/public/registrations"


def _event(**over):
    body = {"event": "registration", "deployment_id": "dep_1", "email": "lee@example.com",
            "name": "Lee Ray", "date": "2026-12-01",
            "license_version": "FSL-1.1-Apache-2.0/2026-07-21"}
    body.update(over)
    return body


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _count(db):
    db.expire_all()
    return db.scalar(select(func.count()).select_from(RegistrationIntake))


def test_accepts_with_202_and_stores_the_row(client, db):
    r = client.post(URL, json=_event())
    assert r.status_code == 202, r.text
    assert r.json() == {"accepted": True, "duplicate": False}
    row = db.scalar(select(RegistrationIntake))
    assert (row.event, row.deployment_id, row.email, row.name, row.date, row.license_version) == (
        "registration", "dep_1", "lee@example.com", "Lee Ray", "2026-12-01",
        "FSL-1.1-Apache-2.0/2026-07-21")
    assert row.forwarded_at is None


def test_a_retry_is_accepted_and_makes_one_list_row(client, db):
    assert client.post(URL, json=_event()).status_code == 202
    r = client.post(URL, json=_event(email="LEE@example.com"))  # same address, other case
    assert r.status_code == 202
    assert r.json()["duplicate"] is True
    assert _count(db) == 1
    assert [x.email for x in intake_svc.registrations_for_year(db, 2026)] == ["lee@example.com"]
    assert intake_svc.registrations_for_year(db, 2025) == []


def test_opt_in_is_a_separate_event_not_a_list_row(client, db):
    assert client.post(URL, json=_event()).status_code == 202
    assert client.post(URL, json=_event(event="updates_opt_in")).status_code == 202
    assert _count(db) == 2
    assert len(intake_svc.registrations_for_year(db, 2026)) == 1


def test_other_deployments_and_years_are_their_own_rows(client, db):
    client.post(URL, json=_event())
    client.post(URL, json=_event(deployment_id="dep_2"))
    client.post(URL, json=_event(date="2027-01-02"))
    assert _count(db) == 3
    assert len(intake_svc.registrations_for_year(db, 2026)) == 2
    assert len(intake_svc.registrations_for_year(db, 2027)) == 1


@pytest.mark.parametrize("over,field", [
    ({"product_updates": True}, "product_updates"),   # no field beyond the contract
    ({"password": "x"}, "password"),
    ({"event": "signup"}, "event"),
    ({"deployment_id": ""}, "deployment_id"),
    ({"email": "not-an-address"}, "email"),
    ({"date": "01/12/2026"}, "date"),
    ({"date": "2026-13-01"}, "date"),
    ({"name": 7}, "name"),
])
def test_malformed_body_is_422_naming_the_field(client, db, over, field):
    r = client.post(URL, json=_event(**over))
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["field"] == field
    assert _count(db) == 0


def test_missing_field_is_422(client, db):
    body = _event()
    del body["license_version"]
    r = client.post(URL, json=body)
    assert r.status_code == 422
    assert r.json()["detail"]["field"] == "license_version"


def test_non_object_body_is_4xx(client, db):
    assert client.post(URL, json=["registration"]).status_code == 422
    assert _count(db) == 0


def test_rate_limited_per_deployment_with_429(client, db, monkeypatch):
    monkeypatch.setattr(intake_svc, "RATE_PER_DEPLOYMENT", 2)
    for i in range(2):
        assert client.post(URL, json=_event(email=f"p{i}@example.com")).status_code == 202
    r = client.post(URL, json=_event(email="p9@example.com"))
    assert r.status_code == 429
    # Another deployment is not held behind this one's limit.
    assert client.post(URL, json=_event(deployment_id="dep_2")).status_code == 202
    assert _count(db) == 3


def _latest_opt_event(db, deployment_id="dep_1", email="lee@example.com"):
    db.expire_all()
    row = db.scalars(select(RegistrationIntake).where(
        RegistrationIntake.deployment_id == deployment_id,
        RegistrationIntake.email == email,
        RegistrationIntake.event.in_(intake_svc.OPT_EVENTS))
        .order_by(RegistrationIntake.received_at.desc(), RegistrationIntake.id.desc())).first()
    return row.event if row else None


def test_on_off_on_in_one_day_leaves_the_intake_opted_in(client, db):
    """GRPH-2116: the second same-day opt-in, sent after an opt-out, is a reversal, not a
    retry; the intake's latest opt state must follow it. Still one row per key."""
    client.post(URL, json=_event())
    assert client.post(URL, json=_event(event="updates_opt_in")).json()["duplicate"] is False
    assert client.post(URL, json=_event(event="updates_opt_out")).json()["duplicate"] is False
    assert _latest_opt_event(db) == "updates_opt_out"
    # Mark everything forwarded, so the reversal must reopen its row for forwarding.
    for r in db.scalars(select(RegistrationIntake)).all():
        r.forwarded_at = r.received_at
    db.commit()

    r = client.post(URL, json=_event(event="updates_opt_in"))
    assert r.status_code == 202
    assert r.json()["duplicate"] is False
    assert _latest_opt_event(db) == "updates_opt_in"
    opt_in = db.scalar(select(RegistrationIntake).where(
        RegistrationIntake.event == "updates_opt_in"))
    assert opt_in.forwarded_at is None
    assert _count(db) == 3

    # A true retry of that post changes nothing and makes no row.
    r = client.post(URL, json=_event(event="updates_opt_in"))
    assert r.json()["duplicate"] is True
    assert _count(db) == 3
    assert _latest_opt_event(db) == "updates_opt_in"

    # And off again flips it back, still on the same rows.
    assert client.post(URL, json=_event(event="updates_opt_out")).json()["duplicate"] is False
    assert _latest_opt_event(db) == "updates_opt_out"
    assert _count(db) == 3


def test_a_retried_opt_out_is_still_a_retry(client, db):
    client.post(URL, json=_event(event="updates_opt_in"))
    client.post(URL, json=_event(event="updates_opt_out"))
    assert client.post(URL, json=_event(event="updates_opt_out")).json()["duplicate"] is True
    assert _count(db) == 2
    assert _latest_opt_event(db) == "updates_opt_out"
