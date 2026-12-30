"""Sign-in, registration and password reset do the same work for known and unknown accounts."""
from __future__ import annotations

import logging

from app.routers import auth as auth_router
from app.services import password_reset as reset_svc

REG = {"accept_license": True, "name": "Same Work", "handle": "samework",
       "email": "same.work@example.com", "password": "correct horse battery"}


def _count_checks(monkeypatch):
    calls = []
    real = auth_router.verify_password
    monkeypatch.setattr(auth_router, "verify_password",
                        lambda p, h: calls.append(h) or real(p, h))
    return calls


def test_login_does_one_hash_check_known_or_unknown(client, monkeypatch):
    assert client.post("/api/auth/register", json=REG).status_code == 201
    calls = _count_checks(monkeypatch)
    r1 = client.post("/api/auth/login", json={"email": REG["email"], "password": "wrong"})
    r2 = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong"})
    assert r1.status_code == r2.status_code == 401
    assert r1.json() == r2.json()
    assert len(calls) == 2  # one each


def test_registration_is_rate_limited_per_ip(client):
    from app.config import settings
    limit = settings.login_rate_per_min * 3
    codes = [client.post("/api/auth/register",
                         json={**REG, "accept_license": False}).status_code
             for _ in range(limit + 1)]
    assert 429 not in codes[:limit]
    assert codes[-1] == 429


def test_reset_request_sends_mail_after_returning(client, monkeypatch):
    client.post("/api/auth/register", json=REG)
    order = []
    monkeypatch.setattr(reset_svc, "send_email", lambda *a, **k: order.append("mail") or True)
    for email in (REG["email"], "nobody@example.com"):
        r = client.post("/api/auth/password-reset", json={"email": email})
        assert r.status_code == 202
    # background tasks run after the response; the mail is sent only for the known account
    assert order == ["mail"]


def test_reset_mail_failure_is_logged_without_the_link(monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("smtp down")
    monkeypatch.setattr(reset_svc, "send_email", boom)
    with caplog.at_level(logging.ERROR, logger="graphban.password_reset"):
        reset_svc.deliver_reset_mail("a@example.com", "s", "https://x/reset-password?token=SECRET")
    assert caplog.records and "SECRET" not in caplog.text
