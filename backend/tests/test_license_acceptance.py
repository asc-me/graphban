"""GRPH-2107: license acceptance at sign-up, invite sign-up, and after sign-in."""
import hashlib
from pathlib import Path

import pytest

from app.security import license as license_svc

SEED_PW = "graphban"
REPO_LICENSE = Path(__file__).resolve().parents[2] / "LICENSE.md"


def _body(**over):
    body = {"name": "Lee Ray", "email": "lee@example.com", "handle": "leeray",
            "password": "c0rrect-horse-battery"}
    body.update(over)
    return body


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _login(client, email, password=SEED_PW):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return _bearer(r.json()["access_token"])


# ---- the shipped text and its version --------------------------------------------------

def test_shipped_copy_is_the_repo_license():
    """The backend image has no repo root, so it ships a copy. The copy must not drift."""
    assert license_svc.LICENSE_PATH.read_bytes() == REPO_LICENSE.read_bytes()


def test_version_is_bumped_when_the_text_changes():
    """Edit LICENSE.md and this fails until CURRENT_VERSION and LICENSE_SHA256 are bumped."""
    assert hashlib.sha256(REPO_LICENSE.read_bytes()).hexdigest() == license_svc.LICENSE_SHA256
    assert license_svc.text_sha256() == license_svc.LICENSE_SHA256


def test_license_text_is_public(client):
    r = client.get("/api/auth/license")
    assert r.status_code == 200
    assert "Functional Source License" in r.text
    assert r.headers["x-license-version"] == license_svc.CURRENT_VERSION


# ---- sign-up ------------------------------------------------------------------------

@pytest.mark.parametrize("extra", [{}, {"accept_license": False}])
def test_register_without_the_box_is_422(client, extra):
    r = client.post("/api/auth/register", json=_body(**extra))
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["field"] == "accept_license"
    assert r.json()["detail"]["code"] == "license_required"
    # No account was made: the same details register fine once the box is ticked.
    assert client.post("/api/auth/register", json=_body(accept_license=True)).status_code == 201


def test_register_with_the_box_records_version_and_time(client):
    r = client.post("/api/auth/register", json=_body(accept_license=True))
    assert r.status_code == 201, r.text
    me = client.get("/api/auth/me", headers=_bearer(r.json()["access_token"])).json()
    assert me["license_version_accepted"] == license_svc.CURRENT_VERSION
    assert me["license_accepted_at"]
    assert me["license_current"] is True
    assert me["license_version_current"] == license_svc.CURRENT_VERSION


def test_invite_signup_without_the_box_is_422(client, monkeypatch):
    """The invite-accept form registers with the token; the box is enforced there too."""
    from app.config import settings
    from app.services.email import outbox

    monkeypatch.setattr(settings, "hosted_mode", True)
    alex = _login(client, "alex@ascme-labs.com")
    org = client.post("/api/orgs", json={"name": "Acme"}, headers=alex).json()
    outbox.clear()
    client.post(f"/api/orgs/{org['id']}/invites", json={"email": "lee@example.com"}, headers=alex)
    token = outbox[0].text.rsplit("/invite/", 1)[1].split()[0]
    outbox.clear()

    r = client.post("/api/auth/register", json=_body(invite_token=token))
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "license_required"
    r = client.post("/api/auth/register", json=_body(invite_token=token, accept_license=True))
    assert r.status_code == 201, r.text
    me = client.get("/api/auth/me", headers=_bearer(r.json()["access_token"])).json()
    assert me["license_current"] is True


# ---- existing accounts ---------------------------------------------------------------

def test_existing_account_without_acceptance_is_not_current(client):
    """The seeded demo account predates acceptance: nothing on record, so not current."""
    me = client.get("/api/auth/me", headers=_login(client, "alex@ascme-labs.com")).json()
    assert me["license_version_accepted"] is None
    assert me["license_current"] is False


def test_older_version_is_not_current_and_accepting_records_current(client):
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import User

    auth = _login(client, "alex@ascme-labs.com")
    db = SessionLocal()
    try:
        user = db.scalar(select(User).where(User.email == "alex@ascme-labs.com"))
        user.license_version_accepted = "FSL-1.1-Apache-2.0/2000-01-01"
        db.commit()
    finally:
        db.close()
    assert client.get("/api/auth/me", headers=auth).json()["license_current"] is False

    r = client.post("/api/auth/me/license", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["license_current"] is True
    assert r.json()["license_version_accepted"] == license_svc.CURRENT_VERSION
    assert r.json()["license_accepted_at"]
    assert client.get("/api/auth/me", headers=auth).json()["license_current"] is True


def test_accepting_needs_a_person_session(client):
    assert client.post("/api/auth/me/license").status_code == 401
