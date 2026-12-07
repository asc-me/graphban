"""GRPH-2108: account registration, BOX side — the outbox and its sender.

The intake's own contract is `test_registration_intake.py`. Here: which accounts get a row,
what is in it, what goes on the wire (exactly the six contract fields), and what a 2xx, a
retryable answer and a refusal each do to the row.
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models import RegistrationIntake, RegistrationOutbox, SyncLink, User
from app.security import license as license_svc
from app.services import registration as reg

PW = "c0rrect-horse-battery"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _body(**over):
    body = {"name": "Lee Ray", "email": "lee@example.com", "handle": "leeray",
            "password": PW, "accept_license": True}
    body.update(over)
    return body


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _rows(db, **where):
    db.expire_all()
    q = select(RegistrationOutbox).order_by(RegistrationOutbox.created_at, RegistrationOutbox.id)
    for k, v in where.items():
        q = q.where(getattr(RegistrationOutbox, k) == v)
    return list(db.scalars(q).all())


class FakeIntake:
    """An httpx transport standing in for the Ascme Labs intake. Records every request."""

    def __init__(self, *answers):
        self.answers = list(answers) or [202]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, json={"accepted": 200 <= answer < 300})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))

    def bodies(self):
        import json
        return [json.loads(r.content) for r in self.requests]


# ---- who gets a row --------------------------------------------------------------------

def test_signup_writes_one_pending_registration_row(client, db):
    r = client.post("/api/auth/register", json=_body())
    assert r.status_code == 201, r.text
    rows = _rows(db)
    assert len(rows) == 1
    row = rows[0]
    user = db.scalar(select(User).where(User.email == "lee@example.com"))
    assert row.user_id == user.id
    assert row.event == "registration"
    assert row.status == "pending"
    assert (row.name, row.email) == ("Lee Ray", "lee@example.com")
    assert row.date == datetime.now(timezone.utc).date().isoformat()
    assert row.license_version == license_svc.CURRENT_VERSION
    assert row.product_updates is False
    assert row.deployment_id and row.deployment_id == reg.deployment_id(db)


def test_seeded_and_server_made_accounts_have_no_row(client, db):
    """The demo seed is loaded by the app's lifespan; none of it is registered."""
    assert db.scalar(select(User).limit(1)) is not None
    assert _rows(db) == []


def test_demo_seed_account_is_not_registered_on_accepting(client, db):
    r = client.post("/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban"})
    auth = _bearer(r.json()["access_token"])
    assert client.post("/api/auth/me/license", headers=auth).status_code == 200
    assert _rows(db) == []


def test_operator_account_is_registered_at_its_first_acceptance(_clean_database, monkeypatch):
    """`start.sh` / `graphban init` make the operator with nothing accepted and no row; the
    first interactive acceptance registers it, and a second acceptance does not again."""
    from fastapi.testclient import TestClient

    from app import bootstrap
    from app.db import SessionLocal
    from app.main import app

    monkeypatch.setattr(settings, "seed_on_start", False)
    s = SessionLocal()
    try:
        out = bootstrap.provision(s, project_name="Ops", email="op@example.com",
                                  name="Opal Operator", password=PW)
        assert out["provisioned"] is True
        op = s.scalar(select(User).where(User.email == "op@example.com"))
        assert op.license_version_accepted is None
        assert _rows(s) == []

        with TestClient(app) as c:  # lifespan sees users, so it seeds nothing
            r = c.post("/api/auth/login", json={"email": "op@example.com", "password": PW})
            auth = _bearer(r.json()["access_token"])
            assert c.post("/api/auth/me/license", headers=auth).status_code == 200
            rows = _rows(s)
            assert [(x.event, x.email, x.name, x.license_version) for x in rows] == [
                ("registration", "op@example.com", "Opal Operator", license_svc.CURRENT_VERSION)]
            assert c.post("/api/auth/me/license", headers=auth).status_code == 200
            assert len(_rows(s)) == 1
    finally:
        s.close()


def test_refused_signup_writes_no_row(client, db):
    assert client.post("/api/auth/register", json=_body(accept_license=False)).status_code == 422
    assert _rows(db) == []


def test_opt_in_is_its_own_event_after_the_registration(client, db):
    client.post("/api/auth/register", json=_body())
    user = db.scalar(select(User).where(User.email == "lee@example.com"))
    db.query(RegistrationOutbox).delete()
    db.commit()
    rows = reg.enqueue_registration(db, user, product_updates=True, now=NOW)
    db.commit()
    assert [r.event for r in rows] == ["registration", "updates_opt_in"]
    assert [r.event for r in _rows(db)] == ["registration", "updates_opt_in"]
    assert all(r.product_updates for r in rows)


# ---- deployment identity -----------------------------------------------------------------

def test_deployment_id_is_minted_once_and_stable(client, db):
    assert db.get(SyncLink, "instance") is None or not db.get(SyncLink, "instance").instance_id
    first = reg.deployment_id(db)
    db.commit()
    assert first
    assert reg.deployment_id(db) == first
    client.post("/api/auth/register", json=_body())
    client.post("/api/auth/register", json=_body(email="kim@example.com", handle="kim"))
    assert {r.deployment_id for r in _rows(db)} == {first}


def test_deployment_id_reuses_the_linked_console_identity(client, db):
    db.add(SyncLink(id="instance", deployment_id="dep_console_42"))
    db.commit()
    assert reg.deployment_id(db) == "dep_console_42"
    db.commit()
    # Re-linking later must not split this box's registrations across two ids.
    db.get(SyncLink, "instance").deployment_id = "dep_console_99"
    db.commit()
    assert reg.deployment_id(db) == "dep_console_42"


# ---- the sender --------------------------------------------------------------------------

def test_sent_body_is_exactly_the_contract_and_2xx_marks_sent(client, db):
    client.post("/api/auth/register", json=_body())
    intake = FakeIntake(202)
    out = reg.send_due(db, now=NOW, client=intake.client())
    assert out == {"sent": 1, "retrying": 0, "failed": 0}
    assert len(intake.requests) == 1
    req = intake.requests[0]
    assert str(req.url) == settings.registration_intake_url
    assert req.method == "POST"
    body = intake.bodies()[0]
    assert set(body) == {"event", "deployment_id", "email", "name", "date", "license_version"}
    row = _rows(db)[0]
    assert body == {"event": "registration", "deployment_id": row.deployment_id,
                    "email": "lee@example.com", "name": "Lee Ray", "date": row.date,
                    "license_version": license_svc.CURRENT_VERSION}
    assert row.status == "sent"
    assert row.sent_at is not None and row.attempts == 1
    # A sent row is never posted again.
    assert reg.send_due(db, now=NOW, client=intake.client())["sent"] == 0
    assert len(intake.requests) == 1


def test_no_credential_travels_with_the_post(client, db):
    """D6: the box holds the intake URL and nothing else — no Google or Resend secret in its
    config, and the outbound request carries no credential header."""
    names = " ".join(type(settings).model_fields).lower()
    for word in ("google", "resend", "sheet"):
        assert word not in names
    client.post("/api/auth/register", json=_body())
    intake = FakeIntake(202)
    reg.send_due(db, now=NOW, client=intake.client())
    headers = {k.lower() for k in intake.requests[0].headers}
    assert not headers & {"authorization", "x-api-key", "cookie"}


def test_unreachable_intake_keeps_the_row_pending_with_the_error(client, db):
    client.post("/api/auth/register", json=_body())
    intake = FakeIntake(httpx.ConnectError("no route to host"), 202)
    out = reg.send_due(db, now=NOW, client=intake.client())
    assert out == {"sent": 0, "retrying": 1, "failed": 0}
    row = _rows(db)[0]
    assert row.status == "pending"
    assert "ConnectError" in row.last_error
    nxt = reg._aware(row.next_attempt_at)
    assert nxt > NOW
    # Not due yet: nothing is posted.
    assert reg.send_due(db, now=NOW + timedelta(seconds=1), client=intake.client())["sent"] == 0
    assert len(intake.requests) == 1
    # Due: the intake is back and the row goes.
    assert reg.send_due(db, now=nxt, client=intake.client())["sent"] == 1
    assert _rows(db)[0].status == "sent"


@pytest.mark.parametrize("code", [429, 500, 503])
def test_429_and_5xx_are_retried(client, db, code):
    client.post("/api/auth/register", json=_body())
    out = reg.send_due(db, now=NOW, client=FakeIntake(code).client())
    assert out["retrying"] == 1
    row = _rows(db)[0]
    assert row.status == "pending" and f"HTTP {code}" in row.last_error


def test_other_4xx_marks_failed_and_is_not_resent(client, db):
    client.post("/api/auth/register", json=_body())
    intake = FakeIntake(422)
    assert reg.send_due(db, now=NOW, client=intake.client())["failed"] == 1
    row = _rows(db)[0]
    assert row.status == "failed" and "HTTP 422" in row.last_error
    reg.send_due(db, now=NOW + timedelta(days=2), client=intake.client())
    assert len(intake.requests) == 1


def test_backoff_doubles_and_caps_at_a_day():
    assert reg._backoff(1) == timedelta(minutes=1)
    assert reg._backoff(2) == timedelta(minutes=2)
    assert reg._backoff(30) == timedelta(days=1)


def test_opt_in_waits_behind_an_unsent_registration(client, db):
    client.post("/api/auth/register", json=_body())
    user = db.scalar(select(User).where(User.email == "lee@example.com"))
    db.query(RegistrationOutbox).delete()
    db.commit()
    reg.enqueue_registration(db, user, product_updates=True, now=NOW)
    db.commit()
    intake = FakeIntake(503)
    reg.send_due(db, now=NOW, client=intake.client())
    assert [b["event"] for b in intake.bodies()] == ["registration"]
    intake.answers = [202]
    reg.send_due(db, now=NOW + timedelta(days=1), client=intake.client())
    assert [b["event"] for b in intake.bodies()] == ["registration", "registration", "updates_opt_in"]
    assert {r.status for r in _rows(db)} == {"sent"}


# ---- box → intake, end to end ------------------------------------------------------------

def test_box_post_reaches_the_intake_and_a_retry_makes_one_list_row(client, db):
    """The sender's real body against the real intake route: one list row, and a re-post of
    the same row (the box never saw the first 202) is accepted without a second."""
    from app.services import registration_intake as intake_svc

    def forward(request: httpx.Request) -> httpx.Response:
        r = client.post("/api/public/registrations", content=request.content,
                        headers={"content-type": "application/json"})
        return httpx.Response(r.status_code, content=r.content)

    via_app = httpx.Client(transport=httpx.MockTransport(forward))
    client.post("/api/auth/register", json=_body())
    assert reg.send_due(db, now=NOW, client=via_app)["sent"] == 1
    row = _rows(db)[0]
    row.status, row.sent_at = "pending", None  # the box lost the first answer
    db.commit()
    assert reg.send_due(db, now=NOW, client=via_app)["sent"] == 1
    year = int(row.date[:4])
    listed = intake_svc.registrations_for_year(db, year)
    assert [(x.email, x.name, x.deployment_id) for x in listed] == [
        ("lee@example.com", "Lee Ray", row.deployment_id)]
    assert db.scalar(select(RegistrationIntake).where(
        RegistrationIntake.event != "registration")) is None
