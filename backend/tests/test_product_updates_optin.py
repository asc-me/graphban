"""GRPH-2109: the product-updates opt-in (P109 "Product updates").

Sign-up and invite sign-up carry an unchecked box: ticked queues `updates_opt_in` after the
registration, unticked queues nothing. The profile changes it later through the same outbox:
opting in queues `updates_opt_in` (audience add), opting out `updates_opt_out` (audience
remove). The `registration` row stays either way.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import RegistrationOutbox, User
from app.services import orgs as orgs_svc
from app.services import registration as reg

PW = "c0rrect-horse-battery"


def _body(**over):
    body = {"name": "Lee Ray", "email": "lee@example.com", "handle": "leeray",
            "password": PW, "accept_license": True}
    body.update(over)
    return body


def _auth(r):
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _events(db, email="lee@example.com"):
    db.expire_all()
    return [(r.event, r.status) for r in db.scalars(
        select(RegistrationOutbox).where(RegistrationOutbox.email == email)
        .order_by(RegistrationOutbox.created_at, RegistrationOutbox.id)).all()]


def _send_all(db):
    """Mark every pending row sent, as a 2xx from the intake would."""
    for r in db.scalars(select(RegistrationOutbox).where(RegistrationOutbox.status == "pending")):
        r.status = "sent"
    db.commit()


# ---- sign-up -----------------------------------------------------------------------------

def test_signup_ticked_queues_an_audience_add(client, db):
    r = client.post("/api/auth/register", json=_body(product_updates=True))
    assert r.status_code == 201, r.text
    assert _events(db) == [("registration", "pending"), ("updates_opt_in", "pending")]
    me = client.get("/api/auth/me", headers=_auth(r)).json()
    assert me["product_updates"] is True


@pytest.mark.parametrize("over", [{}, {"product_updates": False}])
def test_signup_unticked_or_omitted_queues_no_audience_add(client, db, over):
    r = client.post("/api/auth/register", json=_body(**over))
    assert r.status_code == 201, r.text
    assert _events(db) == [("registration", "pending")]
    assert client.get("/api/auth/me", headers=_auth(r)).json()["product_updates"] is False


def test_invite_signup_carries_the_box(client, db, monkeypatch):
    """The invite-accept form posts to the same route with its token."""
    from app.config import settings

    monkeypatch.setattr(settings, "signup_mode", "invite_only")
    s = db
    s.add(User(id="u_inviter", name="Ivy", email="ivy@example.com", handle="ivy",
               initials="IV", password_hash="x"))
    s.commit()
    monkeypatch.setattr(orgs_svc, "_validate_pending", lambda inv: inv)
    monkeypatch.setattr(orgs_svc, "invite_by_token",
                        lambda _db, _t: type("I", (), {"email": "lee@example.com", "kind": "org"})())
    monkeypatch.setattr(orgs_svc, "accept_invite", lambda *a, **k: None)
    r = client.post("/api/auth/register", json=_body(invite_token="t0k", product_updates=True))
    assert r.status_code == 201, r.text
    assert _events(db) == [("registration", "pending"), ("updates_opt_in", "pending")]


# ---- profile toggle ----------------------------------------------------------------------

def test_profile_opt_in_then_out_queues_add_then_remove(client, db):
    auth = _auth(client.post("/api/auth/register", json=_body()))
    _send_all(db)
    r = client.patch("/api/auth/me", json={"product_updates": True}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["product_updates"] is True
    assert _events(db)[-1] == ("updates_opt_in", "pending")
    _send_all(db)
    r = client.patch("/api/auth/me", json={"product_updates": False}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["product_updates"] is False
    assert _events(db) == [("registration", "sent"), ("updates_opt_in", "sent"),
                           ("updates_opt_out", "pending")]


def test_unchanged_toggle_writes_nothing(client, db):
    auth = _auth(client.post("/api/auth/register", json=_body(product_updates=True)))
    before = _events(db)
    assert client.patch("/api/auth/me", json={"product_updates": True}, headers=auth).status_code == 200
    assert _events(db) == before


def test_opt_out_keeps_the_registration_row(client, db):
    auth = _auth(client.post("/api/auth/register", json=_body(product_updates=True)))
    _send_all(db)
    client.patch("/api/auth/me", json={"product_updates": False}, headers=auth)
    assert ("registration", "sent") in _events(db)


def test_reversing_an_unsent_toggle_cancels_it(client, db):
    """On then off before the sender runs: the audience is told nothing."""
    auth = _auth(client.post("/api/auth/register", json=_body()))
    _send_all(db)
    client.patch("/api/auth/me", json={"product_updates": True}, headers=auth)
    r = client.patch("/api/auth/me", json={"product_updates": False}, headers=auth)
    assert r.json()["product_updates"] is False
    assert _events(db) == [("registration", "sent")]


def test_reversing_the_signup_opt_in_before_it_is_sent(client, db):
    auth = _auth(client.post("/api/auth/register", json=_body(product_updates=True)))
    r = client.patch("/api/auth/me", json={"product_updates": False}, headers=auth)
    assert r.json()["product_updates"] is False
    assert _events(db) == [("registration", "pending")]
    r = client.patch("/api/auth/me", json={"product_updates": True}, headers=auth)
    assert r.json()["product_updates"] is True
    assert _events(db) == [("registration", "pending"), ("updates_opt_in", "pending")]


def test_toggle_rows_carry_the_wire_contract(client, db):
    auth = _auth(client.post("/api/auth/register", json=_body()))
    client.patch("/api/auth/me", json={"product_updates": True}, headers=auth)
    db.expire_all()
    row = db.scalar(select(RegistrationOutbox).where(RegistrationOutbox.event == "updates_opt_in"))
    body = reg.wire_body(row)
    assert set(body) == set(reg.WIRE_FIELDS)
    assert (body["email"], body["name"]) == ("lee@example.com", "Lee Ray")
    assert body["deployment_id"] == reg.deployment_id(db)


def test_registration_goes_before_a_toggle_queued_while_it_is_pending(client, db):
    import httpx

    auth = _auth(client.post("/api/auth/register", json=_body()))
    client.patch("/api/auth/me", json={"product_updates": True}, headers=auth)
    seen = []

    def intake(req):
        import json
        seen.append(json.loads(req.content)["event"])
        return httpx.Response(202)

    later = datetime.now(timezone.utc) + timedelta(minutes=1)
    reg.send_due(db, now=later, client=httpx.Client(transport=httpx.MockTransport(intake)))
    assert seen == ["registration", "updates_opt_in"]


def test_null_is_refused_field_level(client, db):
    auth = _auth(client.post("/api/auth/register", json=_body()))
    r = client.patch("/api/auth/me", json={"product_updates": None}, headers=auth)
    assert r.status_code == 422
    assert r.json()["detail"] == {"field": "product_updates", "code": "product_updates_invalid"}


def test_demo_seed_account_cannot_opt_in(client, db):
    r = client.post("/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban"})
    auth = _auth(r)
    client.post("/api/auth/me/license", headers=auth)
    r = client.patch("/api/auth/me", json={"product_updates": True, "name": "Renamed"}, headers=auth)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "product_updates_unavailable"
    db.expire_all()
    assert db.scalar(select(RegistrationOutbox)) is None
    # All or nothing: the name in the same request did not stick either.
    assert db.scalar(select(User.name).where(User.email == "alex@ascme-labs.com")) != "Renamed"


def test_unregistered_account_that_accepted_is_registered_on_opt_in(client, db):
    auth = _auth(client.post("/api/auth/register", json=_body()))
    db.query(RegistrationOutbox).delete()
    db.commit()
    r = client.patch("/api/auth/me", json={"product_updates": True}, headers=auth)
    assert r.status_code == 200, r.text
    assert _events(db) == [("registration", "pending"), ("updates_opt_in", "pending")]


def test_unregistered_account_without_license_is_refused(client, db):
    auth = _auth(client.post("/api/auth/register", json=_body()))
    db.query(RegistrationOutbox).delete()
    u = db.scalar(select(User).where(User.email == "lee@example.com"))
    u.license_version_accepted = None
    db.commit()
    r = client.patch("/api/auth/me", json={"product_updates": True}, headers=auth)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "license_required"
    assert _events(db) == []
