"""`GET /platform/credentials/scope-default` (GRPH-2119).

The New project wizard and Quick start pick a model before the project exists, so they cannot
read the scope default through a project. This read hands back the CALLER's own scope default
— never one the caller names — reduced to id/kind/label/model/state, and never the key.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import Credential, DeploymentConfig, Organization, OrgMembership, User
from app.security import secrets

URL = "/api/platform/credentials/scope-default"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _cred(db, cid, *, org_id=None, state="valid", label="Team Claude", model="claude-x"):
    db.add(Credential(id=cid, kind="anthropic", org_id=org_id, model=model, label=label,
                      api_key=secrets.encrypt("sk-live-secret"), state=state))
    db.commit()


def _default(db, scope: str, cid: str | None):
    row = db.get(DeploymentConfig, scope)
    if row is None:
        row = DeploymentConfig(scope=scope)
        db.add(row)
    row.default_credential_id = cid
    db.commit()


def _org(db, org_id: str, user_email: str | None = None):
    db.add(Organization(id=org_id, name=org_id))
    db.commit()
    if user_email:
        uid = db.scalar(select(User.id).where(User.email == user_email))
        assert uid, user_email
        db.add(OrgMembership(org_id=org_id, user_id=uid, role="owner", handle="me"))
        db.commit()


def _me(client, auth) -> str:
    """The `auth` fixture's account (conftest logs in as the seeded owner)."""
    return "alex@ascme-labs.com"


def test_returns_the_deployment_default_without_the_key(client, auth, db):
    _cred(db, "cred_team")
    _default(db, "", "cred_team")

    r = client.get(URL, headers=auth)

    assert r.status_code == 200
    body = r.json()
    assert body["default"] == {"id": "cred_team", "kind": "anthropic", "label": "Team Claude",
                               "model": "claude-x", "state": "valid"}
    assert "api_key" not in body["default"]
    assert "sk-live" not in r.text


def test_null_when_no_default_is_set(client, auth, db):
    _cred(db, "cred_unused")

    r = client.get(URL, headers=auth)

    assert r.status_code == 200
    assert r.json() == {"default": None}


def test_an_unreachable_default_is_still_returned_with_its_state(client, auth, db):
    """Resolution returns an unreachable default, so the read must not hide it."""
    _cred(db, "cred_down", state="unreachable")
    _default(db, "", "cred_down")

    assert client.get(URL, headers=auth).json()["default"]["state"] == "unreachable"


def test_requires_a_session(client):
    assert client.get(URL).status_code in (401, 403)


def test_hosted_reads_only_the_callers_org(client, auth, db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "hosted_mode", True)
    me = _me(client, auth)
    _org(db, "org_mine", me)
    _org(db, "org_other")
    _cred(db, "cred_mine", org_id="org_mine", label="Mine")
    _cred(db, "cred_other", org_id="org_other", label="Theirs")
    _default(db, "org_mine", "cred_mine")
    _default(db, "org_other", "cred_other")
    _cred(db, "cred_platform", label="Platform")
    _default(db, "", "cred_platform")

    body = client.get(URL, headers=auth).json()
    assert body["default"]["id"] == "cred_mine"

    # A scope named by the caller is ignored, never honoured.
    named = client.get(URL, params={"scope": "org_other", "org_id": "org_other",
                                    "project_id": "x"}, headers=auth).json()
    assert named["default"]["id"] == "cred_mine"


def test_hosted_other_orgs_default_is_unreadable_when_mine_has_none(client, auth, db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "hosted_mode", True)
    _org(db, "org_mine", _me(client, auth))
    _org(db, "org_other")
    _cred(db, "cred_other", org_id="org_other")
    _default(db, "org_other", "cred_other")

    assert client.get(URL, headers=auth).json() == {"default": None}


def test_hosted_caller_in_no_org_gets_null_not_the_platform_default(client, auth, db, monkeypatch):
    from app.config import settings

    _cred(db, "cred_platform")
    _default(db, "", "cred_platform")
    monkeypatch.setattr(settings, "hosted_mode", True)

    assert client.get(URL, headers=auth).json() == {"default": None}
