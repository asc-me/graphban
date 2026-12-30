"""The org's own GitHub App (GRPH-2631, PRD-134 "The org's GitHub App").

Organised by the claim each group defends, because the acceptance list is a list of claims and
each one needs a test that FAILS when the behaviour is removed:

- the manifest flow: the box prepares it, GitHub creates the App in the operator's org, and the
  id and key land on the box;
- the key: encrypted at rest, fingerprint on the page, the PEM nowhere in any response;
- the permissions: exactly the five, in the manifest that is SENT, not only in the constant;
- the callback's state: the only authentication a browser redirect carries, single-use;
- reach: `not_installed` is GitHub saying no, `unknown` is not having asked, and a project with
  no repository is neither;
- the gate: a logged-in operator on a self-host box, and hosted refuses every route.

The caller is sabotaged as well as the callee: a route that drops `default_permissions`, a view
that stops reading the reach snapshot, and a panel query that never consults GitHub all pass a
test written only against the service function.
"""
from __future__ import annotations

from urllib.parse import unquote

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import settings
from app.models import GitHubApp, Project
from app.security import secrets
from app.services import github_app

BASE = "/api/settings/github-app"
ORG = "acme"
APP_ID = "998877"


@pytest.fixture()
def db(client):
    """A session of its own, opened after the app's lifespan has seeded."""
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(scope="module")
def pem() -> str:
    """A real RSA key: the fingerprint and the App JWT both need one that can actually sign."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


@pytest.fixture()
def encrypted(monkeypatch):
    monkeypatch.setattr(settings, "secret_encryption_key", "test-secret-for-github-app")


def _resp(status: int, payload):
    return httpx.Response(status, json=payload)


def _conversion(pem: str, *, app_id: str = APP_ID, owner: str = ORG):
    """What GitHub's `app-manifests/{code}/conversions` answers with."""
    return {
        "id": int(app_id), "slug": "graphban-drains", "name": "Graphban drains",
        "owner": {"login": owner, "type": "Organization"},
        "html_url": f"https://github.com/organizations/{owner}/settings/apps/graphban-drains",
        "pem": pem, "client_id": "Iv1.abc", "client_secret": "shh",
        "permissions": dict(github_app.PERMISSIONS),
    }


def _project(db, pid: str, tag: str, repo: str | None) -> str:
    if db.get(Project, pid) is None:
        db.add(Project(id=pid, name=pid.upper(), tag=tag, repo_url=repo))
        db.commit()
    return pid


def _start(client, auth, *, org: str = ORG, name: str = "Graphban drains"):
    r = client.post(f"{BASE}/manifest", json={"org": org, "name": name}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _connect(client, auth, db, monkeypatch, pem: str, *, owner: str = ORG) -> dict:
    """Run the whole flow: prepare, then the callback GitHub would redirect the browser to."""
    started = _start(client, auth, org=owner)
    monkeypatch.setattr(github_app.httpx, "post",
                        lambda url, **kw: _resp(201, _conversion(pem, owner=owner)))
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": started["state"]},
                    follow_redirects=False)
    assert cb.status_code == 302, cb.text
    assert "app=connected" in cb.headers["location"]
    db.expire_all()
    return started


def _by_id(view: dict, pid: str) -> dict:
    row = next((p for p in view["projects"] if p["project_id"] == pid), None)
    assert row is not None, f"{pid} is missing from the reach list: {view['projects']}"
    return row


# ── the manifest flow ────────────────────────────────────────────────────────────────────────


def test_the_manifest_goes_to_the_operators_own_org(client, auth):
    out = _start(client, auth, org="acme")
    assert out["url"] == (f"https://github.com/organizations/acme/settings/apps/new"
                          f"?state={out['state']}")


def test_an_app_can_be_created_under_a_personal_account(client, auth):
    """GRPH-3051: an outside builder creates the App that posts review verdicts under their
    own account. No organization is named; GitHub creates it under whoever is signed in, and
    the App stays private. Sabotage: always build the organizations URL, and this fails."""
    r = client.post(f"{BASE}/manifest", json={"name": "My reviewer", "account": "user"},
                    headers=auth)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["url"] == f"https://github.com/settings/apps/new?state={out['state']}"
    assert out["account"] == "user"
    assert out["manifest"]["public"] is False
    assert out["manifest"]["default_permissions"]["pull_requests"] == "write"


def test_an_organization_app_still_needs_the_organization(client, auth):
    r = client.post(f"{BASE}/manifest", json={"name": "x", "org": ""}, headers=auth)
    assert r.status_code == 422 and "personal account" in r.text
    r = client.post(f"{BASE}/manifest", json={"name": "x", "account": "team"}, headers=auth)
    assert r.status_code == 422


def test_the_manifest_asks_for_no_webhook(client, auth):
    """Nothing here needs one: the box reads CI by polling, and a box behind NAT has no
    inbound route GitHub could reach. Sabotage: add `hook_attributes` and this fails."""
    body = _start(client, auth)["manifest"]
    assert "hook_attributes" not in body
    assert not body.get("default_events")


def test_the_manifest_carries_exactly_the_six_permissions(client, auth):
    """THE CALL, not the constant. A route that builds its own manifest without
    `default_permissions` would leave GitHub creating an App with none."""
    body = _start(client, auth)["manifest"]
    assert body["default_permissions"] == {
        "contents": "write", "pull_requests": "write", "checks": "read",
        "actions": "read", "statuses": "read", "metadata": "read",
    }
    assert github_app.PERMISSIONS == body["default_permissions"]
    assert body["default_permissions"]["statuses"] == "read"  # GRPH-3382


def test_the_callback_stores_the_app_id_and_the_key_on_the_box(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    row = db.get(GitHubApp, github_app.SINGLETON_ID)
    assert row.app_id == APP_ID
    assert row.owner == ORG
    assert row.slug == "graphban-drains"
    assert secrets.decrypt(row.private_key) == pem


def test_the_conversion_is_asked_for_the_code_github_sent(client, auth, db, monkeypatch, pem):
    """The code is single-use and names the flow; exchanging a different one would connect
    somebody else's App."""
    seen: list[str] = []
    started = _start(client, auth)

    def post(url, **kw):
        seen.append(url)
        return _resp(201, _conversion(pem))

    monkeypatch.setattr(github_app.httpx, "post", post)
    client.get(f"{BASE}/callback", params={"code": "THE-CODE", "state": started["state"]},
               follow_redirects=False)
    assert seen == [f"https://api.github.com/app-manifests/THE-CODE/conversions"]


def test_a_github_refusal_connects_nothing(client, auth, db, monkeypatch, pem):
    started = _start(client, auth)
    monkeypatch.setattr(github_app.httpx, "post", lambda url, **kw: _resp(404, {}))
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": started["state"]},
                    follow_redirects=False)
    assert cb.status_code == 302
    assert "app=refused" in cb.headers["location"]
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID).app_id == ""


def test_github_being_unreachable_is_a_refusal_with_a_reason(client, auth, db, monkeypatch, pem):
    started = _start(client, auth)

    def down(url, **kw):
        raise httpx.ConnectError("no route to host", request=httpx.Request("POST", url))

    monkeypatch.setattr(github_app.httpx, "post", down)
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": started["state"]},
                    follow_redirects=False)
    assert cb.status_code == 302
    assert "app=refused" in cb.headers["location"]
    assert "could not reach GitHub" in unquote(cb.headers["location"])
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID).app_id == ""


def test_an_answer_with_no_key_is_not_a_connection(client, auth, db, monkeypatch, pem):
    """Half an App is not an App: an id without a key can never sign, and the page would
    otherwise say "connected" about something that cannot act."""
    started = _start(client, auth)
    body = _conversion(pem)
    body["pem"] = ""
    monkeypatch.setattr(github_app.httpx, "post", lambda url, **kw: _resp(201, body))
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": started["state"]},
                    follow_redirects=False)
    assert "app=refused" in cb.headers["location"]
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID).app_id == ""


def test_the_flow_needs_an_org_and_a_name(client, auth):
    assert client.post(f"{BASE}/manifest", json={"org": "", "name": "x"},
                       headers=auth).status_code == 422
    assert client.post(f"{BASE}/manifest", json={"org": ORG, "name": " "},
                       headers=auth).status_code == 422


# ── the callback's state is its only authentication ──────────────────────────────────────────


def test_the_callback_needs_no_bearer_token(client, auth, db, monkeypatch, pem):
    """It is a top-level redirect from github.com. Requiring the panel's Authorization header
    here would make the flow unreachable in a browser — which is the only place it runs."""
    started = _start(client, auth)
    monkeypatch.setattr(github_app.httpx, "post", lambda url, **kw: _resp(201, _conversion(pem)))
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": started["state"]},
                    follow_redirects=False)
    assert cb.status_code == 302
    assert "app=connected" in cb.headers["location"]


def test_a_wrong_state_is_refused(client, auth, db, monkeypatch, pem):
    _start(client, auth)
    monkeypatch.setattr(github_app.httpx, "post", lambda url, **kw: _resp(201, _conversion(pem)))
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": "not-the-state"},
                    follow_redirects=False)
    assert "app=refused" in cb.headers["location"]
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID).app_id == ""


def test_an_empty_state_is_refused(client, auth, db, monkeypatch, pem):
    _start(client, auth)
    monkeypatch.setattr(github_app.httpx, "post", lambda url, **kw: _resp(201, _conversion(pem)))
    cb = client.get(f"{BASE}/callback", params={"code": "CODE"}, follow_redirects=False)
    assert "app=refused" in cb.headers["location"]
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID).app_id == ""


def test_the_state_is_single_use(client, auth, db, monkeypatch, pem):
    """A replayed callback must not overwrite a connected App with a second conversion."""
    started = _connect(client, auth, db, monkeypatch, pem)
    calls: list[str] = []

    def post(url, **kw):
        calls.append(url)
        return _resp(201, _conversion(pem, app_id="111222"))

    monkeypatch.setattr(github_app.httpx, "post", post)
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": started["state"]},
                    follow_redirects=False)
    assert "app=refused" in cb.headers["location"]
    assert calls == []
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID).app_id == APP_ID


def test_an_expired_flow_is_refused(client, auth, db, monkeypatch, pem):
    from datetime import timedelta

    from app.models import utcnow

    started = _start(client, auth)
    row = db.get(GitHubApp, github_app.SINGLETON_ID)
    row.manifest_expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    monkeypatch.setattr(github_app.httpx, "post", lambda url, **kw: _resp(201, _conversion(pem)))
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": started["state"]},
                    follow_redirects=False)
    assert "app=refused" in cb.headers["location"]
    assert "expired" in cb.headers["location"]
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID).app_id == ""


def test_a_callback_with_no_flow_in_progress_is_refused(client, db, monkeypatch, pem):
    monkeypatch.setattr(github_app.httpx, "post", lambda url, **kw: _resp(201, _conversion(pem)))
    cb = client.get(f"{BASE}/callback", params={"code": "CODE", "state": "anything"},
                    follow_redirects=False)
    assert "app=refused" in cb.headers["location"]


def test_the_connection_is_attributed_to_who_started_it(client, auth, db, monkeypatch, pem):
    """The callback carries no bearer token, so without the stored starter the audit row would
    name nobody — and "no one did this" is the reading an empty actor gives."""
    from sqlalchemy import select

    from app.models import Event

    _connect(client, auth, db, monkeypatch, pem)
    event = db.scalars(select(Event).where(Event.action == "github_app_connected")
                       .order_by(Event.id.desc()).limit(1)).first()
    assert event is not None
    assert event.actor_type == "user"
    assert event.actor_id, "the connection is attributed to nobody"


# ── the key ──────────────────────────────────────────────────────────────────────────────────


def test_the_key_is_encrypted_at_rest(client, auth, db, monkeypatch, pem, encrypted):
    _connect(client, auth, db, monkeypatch, pem)
    row = db.get(GitHubApp, github_app.SINGLETON_ID)
    assert row.private_key.startswith("enc::")
    assert pem not in row.private_key
    assert "BEGIN RSA PRIVATE KEY" not in row.private_key
    assert secrets.decrypt(row.private_key) == pem


def test_no_response_carries_the_key(client, auth, db, monkeypatch, pem, encrypted):
    """Every route that answers about the App, checked for the PEM and for its ciphertext."""
    _connect(client, auth, db, monkeypatch, pem)
    row = db.get(GitHubApp, github_app.SINGLETON_ID)
    bodies = [
        client.get(BASE, headers=auth).text,
        client.post(f"{BASE}/manifest", json={"org": ORG, "name": "n"}, headers=auth).text,
        client.post(f"{BASE}/key", json={"private_key": pem}, headers=auth).text,
        client.post(f"{BASE}/reach", headers=auth).text,
    ]
    for body in bodies:
        assert pem not in body
        assert row.private_key not in body
        assert "BEGIN RSA PRIVATE KEY" not in body


def test_the_page_shows_the_fingerprint(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    view = client.get(BASE, headers=auth).json()
    assert view["state"] == "connected"
    assert view["app"]["key_fingerprint"] == github_app.fingerprint(pem)
    assert view["app"]["key_fingerprint"].startswith("SHA256:")
    assert view["app"]["key_set"] is True


def test_the_fingerprint_is_the_keys_own(client, pem):
    """Not a hash of the PEM text: GitHub shows the fingerprint of the public key, so a person
    comparing the box's copy against their org's must be comparing the same thing."""
    import hashlib

    key = serialization.load_pem_private_key(pem.encode(), password=None)
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    want = "SHA256:" + ":".join(hashlib.sha256(der).hexdigest().upper()[i:i + 2]
                                for i in range(0, 64, 2))
    assert github_app.fingerprint(pem) == want


def test_rotation_replaces_the_key_and_keeps_the_app(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_pem = other.private_bytes(serialization.Encoding.PEM,
                                    serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode()
    r = client.post(f"{BASE}/key", json={"private_key": other_pem}, headers=auth)
    assert r.status_code == 200, r.text
    db.expire_all()
    row = db.get(GitHubApp, github_app.SINGLETON_ID)
    assert row.app_id == APP_ID
    assert secrets.decrypt(row.private_key) == other_pem
    assert row.key_fingerprint == github_app.fingerprint(other_pem)
    assert row.key_fingerprint != github_app.fingerprint(pem)


def test_rotation_refuses_a_blob_that_is_not_a_private_key(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    before = db.get(GitHubApp, github_app.SINGLETON_ID).private_key
    r = client.post(f"{BASE}/key", json={"private_key": "-----BEGIN NOTHING-----\nxx\n"},
                    headers=auth)
    assert r.status_code == 422
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID).private_key == before


def test_rotation_with_no_app_connected_is_refused(client, auth):
    r = client.post(f"{BASE}/key", json={"private_key": "whatever"}, headers=auth)
    assert r.status_code == 422
    assert "no GitHub App is connected" in r.json()["detail"]


def test_a_rotated_encryption_key_does_not_read_as_a_working_app(client, auth, db, monkeypatch,
                                                                  pem, encrypted):
    """The ciphertext no longer opens. The reach check must say so rather than report every
    repository unreachable, and the fingerprint still names the key that was stored."""
    _connect(client, auth, db, monkeypatch, pem)
    monkeypatch.setattr(settings, "secret_encryption_key", "a-different-secret")
    r = client.post(f"{BASE}/reach", headers=auth)
    assert r.status_code == 200
    out = r.json()
    assert out["reach_problem"]
    assert "could not be read" in out["reach_problem"]
    assert out["app"]["key_fingerprint"] == github_app.fingerprint(pem)


def test_disconnect_forgets_the_key(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    r = client.delete(BASE, headers=auth)
    assert r.status_code == 200
    assert r.json()["state"] == "not_connected"
    db.expire_all()
    assert db.get(GitHubApp, github_app.SINGLETON_ID) is None


# ── reach: each project's repository, and whether the App reaches it ─────────────────────────


def test_the_page_lists_each_projects_repository(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    _project(db, "p_reach_b", "RCHB", "github.com/acme/web")
    view = client.get(BASE, headers=auth).json()
    assert _by_id(view, "p_reach_a")["repository"] == "acme/app"
    assert _by_id(view, "p_reach_b")["repository"] == "acme/web"


def test_an_installed_repository_is_reachable_with_its_installation(client, auth, db, monkeypatch,
                                                                     pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(200, {"id": 4242}))
    out = client.post(f"{BASE}/reach", headers=auth).json()
    row = _by_id(out, "p_reach_a")
    assert row["state"] == "reachable"
    assert row["installation_id"] == "4242"


def test_an_app_connected_before_statuses_was_asked_for_is_named_with_what_to_approve(
        client, auth, db, monkeypatch, pem):
    """GRPH-3382: the installation's own permissions say what it lacks; the page says what to
    approve. An installation that holds everything names nothing."""
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    old = {k: v for k, v in github_app.PERMISSIONS.items() if k != "statuses"}
    monkeypatch.setattr(github_app.httpx, "get",
                        lambda url, **kw: _resp(200, {"id": 4242, "permissions": old}))
    row = _by_id(client.post(f"{BASE}/reach", headers=auth).json(), "p_reach_a")
    assert row["state"] == "reachable"
    assert row["missing_permissions"] == ["statuses"]
    assert "Commit statuses: Read" in row["detail"]
    monkeypatch.setattr(
        github_app.httpx, "get",
        lambda url, **kw: _resp(200, {"id": 4242, "permissions": dict(github_app.PERMISSIONS)}))
    row = _by_id(client.post(f"{BASE}/reach", headers=auth).json(), "p_reach_a")
    assert row["missing_permissions"] == [] and row["detail"] == ""


def test_the_answer_survives_the_read_that_follows(client, auth, db, monkeypatch, pem):
    """THE CALL. `check_reach` writing a snapshot the view never reads would leave the page
    showing "not checked yet" for a repository GitHub just said yes about."""
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(200, {"id": 4242}))
    client.post(f"{BASE}/reach", headers=auth)
    monkeypatch.setattr(github_app.httpx, "get",
                        lambda url, **kw: pytest.fail("the page view must not call GitHub"))
    row = _by_id(client.get(BASE, headers=auth).json(), "p_reach_a")
    assert row["state"] == "reachable"
    assert row["installation_id"] == "4242"


def test_a_repository_the_app_is_not_installed_on_says_so(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(404, {}))
    out = client.post(f"{BASE}/reach", headers=auth).json()
    row = _by_id(out, "p_reach_a")
    assert row["state"] == "not_installed"
    assert row["installation_id"] == ""


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_a_failed_ask_is_unknown_not_unreachable(client, auth, db, monkeypatch, pem, status):
    """"The App cannot reach it" and "we could not find out" lead a person to different acts:
    install the App, or fix the key / wait for the reset. They must not share an answer."""
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(status, {}))
    out = client.post(f"{BASE}/reach", headers=auth).json()
    row = _by_id(out, "p_reach_a")
    assert row["state"] == "unknown"
    assert row["detail"]
    assert row["state"] != "not_installed"


def test_github_being_unreachable_is_unknown(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")

    def down(url, **kw):
        raise httpx.ConnectError("no route to host", request=httpx.Request("GET", url))

    monkeypatch.setattr(github_app.httpx, "get", down)
    out = client.post(f"{BASE}/reach", headers=auth).json()
    row = _by_id(out, "p_reach_a")
    assert row["state"] == "unknown"
    assert "could not reach GitHub" in row["detail"]


def test_a_200_with_no_installation_is_unknown(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(200, {}))
    assert _by_id(client.post(f"{BASE}/reach", headers=auth).json(),
                  "p_reach_a")["state"] == "unknown"


def test_a_project_with_no_repository_is_not_unreachable(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_none", "RCHN", None)
    monkeypatch.setattr(github_app.httpx, "get",
                        lambda url, **kw: pytest.fail("there is nothing to ask about"))
    out = client.post(f"{BASE}/reach", headers=auth).json()
    row = _by_id(out, "p_reach_none")
    assert row["state"] == "no_repository"
    assert row["repository"] == ""


def test_a_repository_on_another_forge_is_not_github(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_gl", "RCHG", "gitlab.com/acme/app")
    monkeypatch.setattr(github_app.httpx, "get",
                        lambda url, **kw: pytest.fail("a GitHub App cannot reach GitLab"))
    out = client.post(f"{BASE}/reach", headers=auth).json()
    assert _by_id(out, "p_reach_gl")["state"] == "not_github"


def test_never_checked_is_unknown_and_not_a_clean_sheet(client, auth, db, monkeypatch, pem):
    """The absence rule: a box that has asked nothing must not read as "the App reaches
    everything", nor as "the App reaches nothing"."""
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    view = client.get(BASE, headers=auth).json()
    assert view["reach_checked_at"] is None
    row = _by_id(view, "p_reach_a")
    assert row["state"] == "unknown"
    assert row["detail"] == "not checked yet"


def test_two_projects_on_one_repository_cost_one_call(client, auth, db, monkeypatch, pem):
    """The App's allowance is the thing this PRD exists to protect."""
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    _project(db, "p_reach_b", "RCHB", "github.com/acme/app")
    seen: list[str] = []

    def get(url, **kw):
        seen.append(url)
        return _resp(200, {"id": 7})

    monkeypatch.setattr(github_app.httpx, "get", get)
    out = client.post(f"{BASE}/reach", headers=auth).json()
    assert seen == ["https://api.github.com/repos/acme/app/installation"]
    assert _by_id(out, "p_reach_a")["state"] == "reachable"
    assert _by_id(out, "p_reach_b")["state"] == "reachable"


def test_the_check_asks_as_the_app(client, auth, db, monkeypatch, pem):
    """The app-level route needs the App's own JWT. Sending the person's token, or nothing,
    would answer about a different identity than the one the page names."""
    import jwt as pyjwt

    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    seen: list[dict] = []

    def get(url, **kw):
        seen.append(kw.get("headers") or {})
        return _resp(200, {"id": 7})

    monkeypatch.setattr(github_app.httpx, "get", get)
    client.post(f"{BASE}/reach", headers=auth)
    assert seen, "the reach check never asked GitHub"
    token = seen[0]["Authorization"].split(" ", 1)[1]
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert claims["iss"] == APP_ID
    assert claims["exp"] - claims["iat"] <= 660


def test_reach_with_no_app_connected_is_refused(client, auth, db, monkeypatch):
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    monkeypatch.setattr(github_app.httpx, "get",
                        lambda url, **kw: pytest.fail("there is no App to ask as"))
    r = client.post(f"{BASE}/reach", headers=auth)
    assert r.status_code == 409
    assert "no GitHub App is connected" in r.json()["detail"]
    assert r.json()["rule_id"] == "github_app.reach_needs_app"


def test_a_new_app_does_not_inherit_the_old_apps_reach(client, auth, db, monkeypatch, pem):
    """Reach belongs to an installation of a particular App. A second App reaches nothing
    until it is installed, and the old answers would say otherwise."""
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_reach_a", "RCHA", "github.com/acme/app")
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(200, {"id": 7}))
    client.post(f"{BASE}/reach", headers=auth)
    assert _by_id(client.get(BASE, headers=auth).json(), "p_reach_a")["state"] == "reachable"

    _connect(client, auth, db, monkeypatch, pem, owner="other-org")
    row = _by_id(client.get(BASE, headers=auth).json(), "p_reach_a")
    assert row["state"] == "unknown"
    assert row["detail"] == "not checked yet"


# ── the gate ─────────────────────────────────────────────────────────────────────────────────


def test_every_route_needs_a_logged_in_operator(client):
    assert client.get(BASE).status_code == 401
    assert client.post(f"{BASE}/manifest", json={"org": ORG, "name": "n"}).status_code == 401
    assert client.post(f"{BASE}/key", json={"private_key": "x"}).status_code == 401
    assert client.post(f"{BASE}/reach").status_code == 401
    assert client.delete(BASE).status_code == 401


def test_an_api_key_is_not_an_operator(client, db):
    """These are "This box" facts with no project to check a membership against, so the gate is
    the logged-in user — the same one log export and update-check use."""
    from sqlalchemy import select

    from app.models import User
    from app.security.apikey import generate_api_key

    user = db.scalars(select(User).limit(1)).first()
    _row, raw = generate_api_key(db, user.id, "ghapp", ["read", "write"])
    r = client.get(BASE, headers={"X-API-Key": raw})
    assert r.status_code == 401


@pytest.mark.parametrize("method,path", [
    ("GET", ""), ("POST", "/manifest"), ("POST", "/key"), ("POST", "/reach"), ("DELETE", ""),
])
def test_hosted_refuses_every_route(client, auth, monkeypatch, method, path):
    monkeypatch.setattr(settings, "hosted_mode", True)
    r = client.request(method, f"{BASE}{path}", headers=auth,
                       json={"org": ORG, "name": "n", "private_key": "x"})
    assert r.status_code == 403


def test_hosted_refuses_the_callback_too(client, monkeypatch):
    monkeypatch.setattr(settings, "hosted_mode", True)
    r = client.get(f"{BASE}/callback", params={"code": "c", "state": "s"},
                   follow_redirects=False)
    assert r.status_code == 403
    assert r.json()["rule_id"] == "github_app.hosted_operator"


def test_a_box_with_no_app_says_not_connected(client, auth):
    """Not an empty reach list, which would read as "nothing to see here"."""
    view = client.get(BASE, headers=auth).json()
    assert view["state"] == "not_connected"
    assert view["app"] is None
    assert view["permissions"] == github_app.PERMISSIONS


# ── the installation record (GRPH-2856, GRPH-P136 "GitHub") ──────────────────────────────────
#
# The App is seated on the one installation record every connector shares. The claim: its
# connector is `github`, its shelf is `forge`, and its grants are the repositories the App
# installation reaches — read from the record itself, not from the panel's reach list.


def _seat(db):
    from app.models import Installation

    db.expire_all()
    rows = [i for i in db.query(Installation).all() if i.connector == "github"]
    assert len(rows) <= 1, f"the App is seated once, not {len(rows)} times"
    return rows[0] if rows else None


def _granted(seat) -> dict:
    return {(g.project_id, g.repo_url): g.reach for g in seat.grants}


def test_connecting_the_app_seats_it_as_github_on_the_forge_shelf(client, auth, db, monkeypatch,
                                                                  pem):
    """Sabotage: drop `seat_installation` from the callback and there is no record."""
    _connect(client, auth, db, monkeypatch, pem)
    seat = _seat(db)
    assert seat is not None, "connecting the App seated nothing on the installation record"
    assert seat.connector == "github"
    assert seat.shelf == "forge"
    assert seat.holder == "box"
    assert seat.account_label == ORG
    assert seat.key_fingerprint == github_app.fingerprint(pem)
    assert sorted(seat.permissions) == sorted(github_app.PERMISSIONS)
    # Reach was never asked, so nothing is granted yet: an unchecked repository is not reached.
    assert seat.grants == []


def test_the_grants_are_the_repositories_the_installation_reaches(client, auth, db, monkeypatch,
                                                                  pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_seat_in", "STIN", "github.com/acme/seat-in")
    _project(db, "p_seat_out", "STOT", "github.com/acme/seat-out")
    _project(db, "p_seat_gl", "STGL", "gitlab.com/acme/seat-gl")
    _project(db, "p_seat_none", "STNO", None)

    def answer(url, **kw):
        return _resp(200, {"id": 77}) if url.endswith("/acme/seat-in/installation") \
            else _resp(404, {"message": "Not Found"})

    monkeypatch.setattr(github_app.httpx, "get", answer)
    out = client.post(f"{BASE}/reach", headers=auth).json()
    granted = _granted(_seat(db))
    assert ("p_seat_in", "github.com/acme/seat-in") in granted
    assert granted[("p_seat_in", "github.com/acme/seat-in")] == "reachable"
    for pid in ("p_seat_out", "p_seat_gl", "p_seat_none"):
        assert not any(p == pid for p, _ in granted), f"{pid} is not reached but was granted"
    # The panel names the same record.
    assert out["installation"]["connector"] == "github"
    assert out["installation"]["shelf"] == "forge"
    assert {g["project_id"] for g in out["installation"]["grants"]} >= {"p_seat_in"}


def test_a_repository_github_stops_reaching_loses_its_grant(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_seat_in", "STIN", "github.com/acme/seat-in")
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(200, {"id": 77}))
    client.post(f"{BASE}/reach", headers=auth)
    assert ("p_seat_in", "github.com/acme/seat-in") in _granted(_seat(db))
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(404, {}))
    client.post(f"{BASE}/reach", headers=auth)
    assert ("p_seat_in", "github.com/acme/seat-in") not in _granted(_seat(db))


def test_a_failed_ask_keeps_the_grant_as_unknown(client, auth, db, monkeypatch, pem):
    """`unknown` is not GitHub saying no: the grant stays, and does not claim `reachable`."""
    _connect(client, auth, db, monkeypatch, pem)
    _project(db, "p_seat_in", "STIN", "github.com/acme/seat-in")
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(200, {"id": 77}))
    client.post(f"{BASE}/reach", headers=auth)
    monkeypatch.setattr(github_app.httpx, "get", lambda url, **kw: _resp(502, {}))
    client.post(f"{BASE}/reach", headers=auth)
    assert _granted(_seat(db))[("p_seat_in", "github.com/acme/seat-in")] == "unknown"


def test_reconnecting_and_rotating_keep_one_seat(client, auth, db, monkeypatch, pem):
    """Not a second App, not a second record: the seat is updated in place."""
    _connect(client, auth, db, monkeypatch, pem)
    first = _seat(db).id
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    r = client.post(f"{BASE}/key", json={"private_key": other}, headers=auth)
    assert r.status_code == 200, r.text
    seat = _seat(db)
    assert seat.id == first
    assert seat.key_fingerprint == github_app.fingerprint(other)
    _connect(client, auth, db, monkeypatch, pem)
    assert _seat(db).id == first


def test_disconnecting_the_app_takes_its_seat(client, auth, db, monkeypatch, pem):
    _connect(client, auth, db, monkeypatch, pem)
    assert _seat(db) is not None
    assert client.delete(BASE, headers=auth).status_code == 200
    assert _seat(db) is None
