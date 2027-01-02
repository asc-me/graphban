"""The server holds the harness bridge token a same-host `gban` reported (GRPH-2084).

A person picks a local harness in one click instead of copying `token` out of
`~/.graphban/harness.json`: the token rides on the machine report, is kept encrypted only from
a same-host report, never comes back out of a read, and keeps the credentials built from it
current when the bridge is reinstalled.
"""
import pytest

from app.config import settings
from app.db import SessionLocal
from app.models import Credential, Machine, Project
from app.security import secrets

TOKEN = "gbh_first-bridge-token-0123456789"
NEW_TOKEN = "gbh_reinstalled-bridge-token-9876"


def _h(name="claude", state="available"):
    return {"name": name, "installed": True, "version": "1.0", "state": state, "detail": ""}


def _report(client, auth, token=TOKEN, harnesses=None, machine_id="m-1"):
    body = {"machine_id": machine_id, "label": "host", "project": "core",
            "lines": [{"status": "PASS", "name": "server", "detail": "ok"}],
            "harnesses": harnesses if harnesses is not None else [_h()]}
    if token is not None:
        body["bridge_token"] = token
    r = client.post("/api/machines/report", json=body, headers=auth)
    assert r.status_code == 200, r.text
    return r


@pytest.fixture()
def encrypted(monkeypatch):
    monkeypatch.setattr(settings, "secret_encryption_key", "grph-2084-test-key")


@pytest.fixture()
def no_probe(monkeypatch):
    """Creating a harness credential probes the bridge over the network; this suite is about
    the token, not the bridge's answer."""
    from app.services import platform as platform_svc

    monkeypatch.setattr(platform_svc, "_probe_state", lambda *a, **k: "pending_validation")


def _same_host(monkeypatch, value=True):
    from app.services import machines as svc

    monkeypatch.setattr(svc, "is_same_host", lambda request: value)


def _stored(machine_id="m-1") -> str:
    db = SessionLocal()
    try:
        m = db.query(Machine).filter(Machine.machine_id == machine_id).one()
        return m.bridge_token
    finally:
        db.close()


def _use(client, auth, name="claude", project="core"):
    return client.post(f"/api/machines/harnesses/{name}/use?project_id={project}", headers=auth)


def test_a_same_host_token_is_stored_encrypted(client, auth, monkeypatch, encrypted):
    _same_host(monkeypatch)
    _report(client, auth)
    stored = _stored()
    assert stored and stored != TOKEN and TOKEN not in stored
    assert secrets.decrypt(stored) == TOKEN


def test_a_token_from_another_machine_is_discarded(client, auth, monkeypatch, encrypted):
    _same_host(monkeypatch, False)
    _report(client, auth)
    assert _stored() == ""


def test_no_read_returns_the_token(client, auth, monkeypatch, encrypted, no_probe):
    _same_host(monkeypatch)
    report = _report(client, auth)
    assert _use(client, auth).status_code == 200
    bodies = {
        "report": report.text,
        "machines": client.get("/api/machines", headers=auth).text,
        "harness offer": client.get("/api/machines/harnesses", headers=auth).text,
        "credentials": client.get("/api/platform/credentials?project_id=core", headers=auth).text,
    }
    for what, body in bodies.items():
        assert TOKEN not in body, what
        assert "bridge_token" not in body, what
    offer = client.get("/api/machines/harnesses", headers=auth).json()
    assert offer[0]["token_held"] is True


def test_use_creates_the_credential_from_the_held_token_and_points_the_project(
        client, auth, monkeypatch, encrypted, no_probe):
    _same_host(monkeypatch)
    _report(client, auth)
    r = _use(client, auth)
    assert r.status_code == 200, r.text
    cred_id = r.json()["credential_id"]
    db = SessionLocal()
    try:
        cred = db.get(Credential, cred_id)
        assert cred.kind == "local_harness" and cred.model == "claude"
        assert secrets.decrypt(cred.api_key) == TOKEN and cred.api_key != TOKEN
        assert db.get(Project, "core").credential_id == cred_id
    finally:
        db.close()
    # A second click reuses the credential rather than piling up rows.
    assert _use(client, auth).json()["credential_id"] == cred_id


def test_use_is_refused_when_the_harness_is_not_available(client, auth, monkeypatch, no_probe):
    _same_host(monkeypatch)
    _report(client, auth, harnesses=[_h(state="not_signed_in")])
    assert _use(client, auth).status_code == 422
    # Also when a credential built from the token already exists: reuse is gated the same way.
    _report(client, auth)
    assert _use(client, auth).status_code == 200
    _report(client, auth, harnesses=[_h(state="bridge_not_running")])
    r = _use(client, auth)
    assert r.status_code == 422, r.text


def test_use_is_refused_when_no_token_is_held(client, auth, monkeypatch, no_probe):
    _same_host(monkeypatch)
    _report(client, auth, token=None)  # an older gban that does not send it
    assert client.get("/api/machines/harnesses", headers=auth).json()[0]["token_held"] is False
    r = _use(client, auth)
    assert r.status_code == 422, r.text
    assert "no bridge token" in r.json()["detail"]


def test_use_is_refused_for_another_users_project(client, auth, monkeypatch, no_probe):
    _same_host(monkeypatch)
    _report(client, auth)
    other = client.post("/api/auth/register", json={"accept_license": True,
        "name": "Other Person", "handle": "otherp", "email": "other@example.com",
        "password": "correct horse battery"})
    assert other.status_code == 201, other.text
    other_h = {"Authorization": f"Bearer {other.json()['access_token']}"}
    theirs = client.post("/api/projects", json={"name": "Theirs"}, headers=other_h)
    assert theirs.status_code in (200, 201), theirs.text
    r = _use(client, auth, project=theirs.json()["id"])
    assert r.status_code in (403, 404), r.text
    db = SessionLocal()
    try:
        assert db.get(Project, theirs.json()["id"]).credential_id is None
    finally:
        db.close()


def test_a_reinstalled_bridge_updates_the_token_and_the_credential(
        client, auth, monkeypatch, encrypted, no_probe):
    _same_host(monkeypatch)
    _report(client, auth)
    cred_id = _use(client, auth).json()["credential_id"]
    _report(client, auth, token=NEW_TOKEN)
    assert secrets.decrypt(_stored()) == NEW_TOKEN
    db = SessionLocal()
    try:
        assert secrets.decrypt(db.get(Credential, cred_id).api_key) == NEW_TOKEN
    finally:
        db.close()
    # And the one click still finds that same credential under the new token.
    assert _use(client, auth).json()["credential_id"] == cred_id
