"""GRPH-2110: registration delivery failure modes (P109 "Failure modes").

The sender's per-code behaviour (429/5xx retried, other 4xx failed, backoff cap) is pinned in
`test_registration.py`. Here: sign-up never touches the network, a down intake leaves the row
pending and VISIBLE in Settings → This box with the error, the row goes once the intake is
back, and a refused row shows as failed with its reason — on self-host and on hosted alike.
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models import RegistrationOutbox
from app.services import registration as reg

PW = "c0rrect-horse-battery"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
SEED_EMAIL = "alex@ascme-labs.com"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _signup(client, email="lee@example.com", handle="leeray"):
    r = client.post("/api/auth/register", json={
        "name": "Lee Ray", "email": email, "handle": handle, "password": PW,
        "accept_license": True})
    assert r.status_code == 201, r.text
    return r


def _login(client, email=SEED_EMAIL, password="graphban"):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _client_answering(*answers):
    answers = list(answers)
    calls: list[httpx.Request] = []

    def handle(request):
        calls.append(request)
        a = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(a, Exception):
            raise a
        return httpx.Response(a, text="nope" if a >= 400 else "ok")

    return httpx.Client(transport=httpx.MockTransport(handle)), calls


def _rows(db):
    db.expire_all()
    return list(db.scalars(select(RegistrationOutbox).order_by(RegistrationOutbox.id)).all())


def test_signup_never_touches_the_network(client, db, monkeypatch):
    """Sign-up is never blocked or slowed by the intake: the registration module makes no HTTP
    call and no send pass runs inside the request — the row is only queued."""
    import types

    def boom(*a, **k):
        raise AssertionError("sign-up must not call the intake")

    monkeypatch.setattr(reg, "send_due", boom)
    monkeypatch.setattr(reg, "httpx", types.SimpleNamespace(Client=boom, post=boom))
    monkeypatch.setattr(settings, "registration_intake_url", "http://10.255.255.1/unroutable")
    _signup(client)
    assert [r.status for r in _rows(db)] == ["pending"]


def test_unreachable_intake_shows_pending_with_error_then_sends(client, db):
    """The item's acceptance, end to end through the Settings surface."""
    _signup(client)
    auth = _login(client)

    s = client.get("/api/settings/registration", headers=auth)
    assert s.status_code == 200, s.text
    assert s.json()["pending"] == 1 and s.json()["last_error"] == ""

    down, _ = _client_answering(httpx.ConnectError("no route to host"))
    assert reg.send_due(db, now=NOW, client=down)["retrying"] == 1

    body = client.get("/api/settings/registration", headers=auth).json()
    assert body["pending"] == 1
    assert "ConnectError" in body["last_error"]
    assert body["last_error_attempts"] == 1
    assert body["next_attempt_at"] is not None
    assert body["failed"] == [] and body["failed_count"] == 0

    up, calls = _client_answering(202)
    nxt = reg._aware(_rows(db)[0].next_attempt_at)
    assert reg.send_due(db, now=nxt, client=up)["sent"] == 1
    assert len(calls) == 1

    body = client.get("/api/settings/registration", headers=auth).json()
    assert body["pending"] == 0 and body["sent"] == 1 and body["last_error"] == ""


def test_retry_backoff_is_capped_at_a_day(client, db):
    _signup(client)
    down, _ = _client_answering(httpx.ConnectError("offline"))
    t = NOW
    for _ in range(20):
        reg.send_due(db, now=t, client=down)
        row = _rows(db)[0]
        nxt = reg._aware(row.next_attempt_at)
        assert nxt - t <= timedelta(days=1)
        t = nxt
    assert row.status == "pending" and row.attempts == 20


def test_refused_row_is_failed_with_reason_in_settings(client, db):
    _signup(client)
    bad, calls = _client_answering(422)
    assert reg.send_due(db, now=NOW, client=bad)["failed"] == 1
    body = client.get("/api/settings/registration", headers=_login(client)).json()
    assert body["pending"] == 0 and body["failed_count"] == 1
    [f] = body["failed"]
    assert f["event"] == "registration" and "HTTP 422" in f["reason"]
    # The account's email does not travel to this surface.
    assert "lee@example.com" not in str(body)
    reg.send_due(db, now=NOW + timedelta(days=3), client=bad)
    assert len(calls) == 1


def test_settings_route_needs_a_login(client):
    assert client.get("/api/settings/registration").status_code == 401


def test_hosted_uses_the_same_outbox_and_shows_it_to_the_operator_only(client, db, monkeypatch):
    monkeypatch.setattr(settings, "hosted_mode", True)
    monkeypatch.setattr(settings, "platform_admin_emails", SEED_EMAIL)
    monkeypatch.setattr(settings, "signup_mode", "open")
    _signup(client)
    down, _ = _client_answering(503)
    assert reg.send_due(db, now=NOW, client=down)["retrying"] == 1

    op = _login(client)
    assert client.get("/api/settings/registration", headers=op).status_code == 403
    body = client.get("/api/admin/registration", headers=op).json()
    assert body["pending"] == 1 and "HTTP 503" in body["last_error"]

    tenant = _login(client, "lee@example.com", PW)
    assert client.get("/api/admin/registration", headers=tenant).status_code == 404
