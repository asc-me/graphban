"""An approved CLI pairing ends when the approver's sign-ins are ended."""
from __future__ import annotations

from app.db import SessionLocal
from app.services import password_reset as reset_svc

ALEX = "alex@ascme-labs.com"


def _login(client):
    r = client.post("/api/auth/login", json={"email": ALEX, "password": "graphban"})
    assert r.status_code == 200
    return r.json()


def _approved_pair(client, auth):
    p = client.post("/api/cli/pair").json()
    a = client.post("/api/cli/pair/approve", json={"user_code": p["user_code"]}, headers=auth)
    assert a.status_code == 204, a.text
    return p["device_code"]


def _redeem(client, device_code):
    return client.post("/api/cli/pair/token", json={"device_code": device_code})


def _assert_refused(r):
    assert r.status_code == 400, r.text
    assert "pair again" in r.json()["detail"]


def test_sign_out_everywhere_refuses_an_earlier_approval(client):
    tokens = _login(client)
    auth = {"Authorization": f"Bearer {tokens['access_token']}"}
    device = _approved_pair(client, auth)
    assert client.post("/api/auth/logout", headers=auth).status_code == 204
    _assert_refused(_redeem(client, device))


def test_password_change_refuses_an_earlier_approval(client):
    tokens = _login(client)
    auth = {"Authorization": f"Bearer {tokens['access_token']}"}
    device = _approved_pair(client, auth)
    r = client.post("/api/auth/me/password", headers=auth,
                    json={"current_password": "graphban", "new_password": "another-password-1"})
    assert r.status_code == 200, r.text
    _assert_refused(_redeem(client, device))


def test_password_reset_refuses_an_earlier_approval(client):
    tokens = _login(client)
    auth = {"Authorization": f"Bearer {tokens['access_token']}"}
    device = _approved_pair(client, auth)
    with SessionLocal() as db:
        token = reset_svc.request_reset(db, email=ALEX, base_url="http://test")
    r = client.post("/api/auth/password-reset/confirm",
                    json={"token": token, "new_password": "reset-password-123"})
    assert r.status_code == 200, r.text
    _assert_refused(_redeem(client, device))


def test_an_untouched_approval_still_redeems(client):
    tokens = _login(client)
    auth = {"Authorization": f"Bearer {tokens['access_token']}"}
    device = _approved_pair(client, auth)
    r = _redeem(client, device)
    assert r.status_code == 200 and r.json()["status"] == "approved"
