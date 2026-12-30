"""Installation tokens for drain hosts (GRPH-2632, PRD-134 "Tokens for drain hosts").

Organised by the acceptance claims, each with a test that FAILS when the behaviour is removed:

- a host on a valid drain credential gets a token scoped to its drain's repository, valid at
  most one hour, and the box records the host, the credential and the time of the grant;
- no credential, no App, or a repository the App does not reach is refused, and the refusal
  says WHICH — `not_installed` (GitHub said no) is never the answer a failure to ask gives;
- the token is encrypted at rest, returned to the asking host only, and on no read surface;
- revoking the credential revokes every outstanding token on GitHub at once (owner decision
  2026-12-17) — through the routes a person actually uses, not only the service function;
- a revoke GitHub would not confirm leaves the token UNREVOKED with the problem named.

The caller is sabotaged as well as the callee: the mint body must carry the repository scoping
and the App's permissions, and `fleet_status` must not leak the token into the hosts view.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select

from app.config import settings
from app.models import ApiKey, GitHubApp, Project
from app.models.drain import DrainToken
from app.security import secrets
from app.services import drains as drains_svc
from app.services import github_app

from tests.test_drains import _add, _mcp, _ok, _prd  # noqa: F401
from tests.test_drains import db, key, planner, proj  # noqa: F401  pytest fixtures

APP_ID = "998877"
TOKEN = "ghs_installation_token_for_test"
REPO = "github.com/acme/widgets"


@pytest.fixture(scope="module")
def pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


@pytest.fixture()
def encrypted(monkeypatch):
    monkeypatch.setattr(settings, "secret_encryption_key", "test-secret-for-drain-tokens")


@pytest.fixture()
def app_row(db, pem, encrypted):
    """A connected App: an id AND a key, the connection `github_app.connected` reads."""
    row = GitHubApp(id=github_app.SINGLETON_ID, app_id=APP_ID, slug="graphban-drains",
                    name="Graphban drains", owner="acme",
                    private_key=secrets.encrypt(pem),
                    key_fingerprint=github_app.fingerprint(pem))
    db.add(row)
    db.commit()
    return row


@pytest.fixture()
def repo_drain(client, auth, db, proj, key, planner):
    """A drain pinned to a GitHub repository, with one approved scope."""
    project = db.get(Project, proj)
    project.repo_url = REPO
    db.commit()
    a = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", a))
    return {"name": "main", "scope": a}


class FakeGitHub:
    """The three GitHub calls this feature makes, answered locally and recorded."""

    def __init__(self, monkeypatch, *, installation=200, mint=201, revoke=204,
                 expires_in=timedelta(hours=1)):
        self.calls: list[tuple[str, str, dict]] = []
        self.installation = installation
        self.mint = mint
        self.revoke = revoke
        self.expires_in = expires_in
        monkeypatch.setattr(httpx, "get", self._get)
        monkeypatch.setattr(httpx, "post", self._post)
        monkeypatch.setattr(httpx, "delete", self._delete)

    def _get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        if url.endswith("/repos/acme/widgets/installation"):
            if self.installation == 200:
                return httpx.Response(200, json={"id": 555})
            return httpx.Response(self.installation, json={"message": "no"})
        raise AssertionError(f"unexpected GET {url}")

    def _post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if url.endswith("/app/installations/555/access_tokens"):
            if self.mint in (200, 201):
                expires = datetime.now(timezone.utc) + self.expires_in
                return httpx.Response(self.mint, json={
                    "token": TOKEN, "expires_at": expires.isoformat().replace("+00:00", "Z")})
            return httpx.Response(self.mint, json={"message": "no"})
        raise AssertionError(f"unexpected POST {url}")

    def _delete(self, url, **kw):
        self.calls.append(("DELETE", url, kw))
        if url.endswith("/installation/token"):
            return httpx.Response(self.revoke)
        raise AssertionError(f"unexpected DELETE {url}")

    def mint_body(self) -> dict:
        posts = [kw for method, url, kw in self.calls
                 if method == "POST" and url.endswith("/access_tokens")]
        assert posts, f"no mint call was made: {self.calls}"
        return posts[-1].get("json") or {}

    def revoke_auth(self) -> list[str]:
        return [kw.get("headers", {}).get("Authorization", "")
                for method, url, kw in self.calls if method == "DELETE"]


def _grant(client, key, planner, *, drain="main", host="box-a", host_id=None, scope=""):
    body = {"agent_id": planner, "drain": drain, "scope": scope, "host": host}
    if host_id:
        body["host_id"] = host_id
    return client.post("/api/fleet/github-token", json=body, headers={"X-API-Key": key})


def _key_row(db, proj) -> ApiKey:
    """The fixture's supervisor key: the OLDEST on the project, so a later minted or
    rotated key never stands in for it."""
    return db.scalars(select(ApiKey).where(ApiKey.project_id == proj)
                      .order_by(ApiKey.created_at)).first()


def _tokens(db) -> list[DrainToken]:
    return list(db.scalars(select(DrainToken)).all())


# ── the grant ────────────────────────────────────────────────────────────────────────────────


def test_a_drain_host_gets_a_repo_scoped_token_valid_at_most_an_hour(
        client, db, proj, key, planner, app_row, repo_drain, monkeypatch):
    gh = FakeGitHub(monkeypatch)
    before = datetime.now(timezone.utc)
    r = _grant(client, key, planner, host="box-a", host_id="a" * 16)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["token"] == TOKEN
    assert out["repository"] == "acme/widgets"
    assert out["kind"] == "app" and out["identity"] == "graphban-drains[bot]"
    assert out["connector"] == "github" and out["holder"] == "box"
    expires = datetime.fromisoformat(out["expires_at"])
    assert expires <= before + timedelta(hours=1) + timedelta(seconds=5)

    [row] = _tokens(db)
    assert row.host == "box-a" and row.host_id == "a" * 16
    assert row.repository == "acme/widgets" and row.installation_id == "555"
    assert row.api_key_id == _key_row(db, proj).id
    assert row.agent_id == planner
    assert row.granted_at is not None and row.revoked_at is None


def test_the_mint_asks_for_one_repository_and_the_apps_permissions(
        client, key, planner, app_row, repo_drain, monkeypatch):
    """THE CALL, not the constant: a mint body without `repositories` would hand the host a
    token for every repository the installation reaches, and one without `permissions` would
    let GitHub default wider than the App asked for."""
    gh = FakeGitHub(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    body = gh.mint_body()
    assert body["repositories"] == ["widgets"]
    assert body["permissions"] == github_app.PERMISSIONS


def test_the_mint_asks_for_commit_statuses_read(
        client, key, planner, app_row, repo_drain, monkeypatch):
    """GRPH-3382: a private repo refuses the status route without it."""
    gh = FakeGitHub(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    assert gh.mint_body()["permissions"]["statuses"] == "read"


def test_an_installation_without_statuses_still_gets_a_token(
        client, key, planner, app_row, repo_drain, monkeypatch):
    """GRPH-3382: GitHub answers 422 to a mint that asks for a permission the installation
    lacks; the mint asks again without it rather than failing the whole token."""
    gh = FakeGitHub(monkeypatch)
    real = gh._post
    def post(url, **kw):
        if "statuses" in (kw.get("json") or {}).get("permissions", {}):
            gh.calls.append(("POST", url, kw))
            return httpx.Response(422, json={"message": "permissions not granted"})
        return real(url, **kw)
    monkeypatch.setattr(httpx, "post", post)
    r = _grant(client, key, planner)
    assert r.status_code == 200, r.text
    assert "statuses" not in gh.mint_body()["permissions"]
    assert gh.mint_body()["permissions"]["checks"] == "read"


def test_a_longer_github_expiry_is_capped_at_one_hour(
        client, db, key, planner, app_row, repo_drain, monkeypatch):
    gh = FakeGitHub(monkeypatch, expires_in=timedelta(hours=2))
    before = datetime.now(timezone.utc)
    r = _grant(client, key, planner)
    assert r.status_code == 200, r.text
    expires = datetime.fromisoformat(r.json()["expires_at"])
    assert expires <= before + timedelta(hours=1) + timedelta(seconds=5)
    [row] = _tokens(db)
    assert row.expires_at.replace(tzinfo=timezone.utc) <= before + timedelta(hours=1, seconds=5)


def test_no_credential_is_refused(client, planner, app_row, repo_drain, monkeypatch):
    FakeGitHub(monkeypatch)
    r = client.post("/api/fleet/github-token",
                    json={"agent_id": planner, "drain": "main", "host": "box-a"})
    assert r.status_code in (401, 403), r.text


def test_no_app_connected_is_refused_and_says_so(client, db, key, planner, repo_drain,
                                                 monkeypatch):
    FakeGitHub(monkeypatch)
    r = _grant(client, key, planner)
    assert r.status_code == 422, r.text
    assert "no GitHub App is connected" in r.json()["detail"]
    # GRPH-2874: no holder at all is the one refusal the host may fall back on, and it says so.
    assert r.json()["holder"] is None
    assert _tokens(db) == []


def test_a_repository_the_app_does_not_reach_is_refused_and_says_so(
        client, db, key, planner, app_row, repo_drain, monkeypatch):
    FakeGitHub(monkeypatch, installation=404)
    r = _grant(client, key, planner)
    assert r.status_code == 422, r.text
    assert "not installed" in r.json()["detail"] and "acme/widgets" in r.json()["detail"]
    # GRPH-2874: this box holds the App, so the host does not run gh as the person.
    assert r.json()["holder"] == "box"
    assert _tokens(db) == []


def test_a_failure_to_ask_is_not_not_installed(client, key, planner, app_row, repo_drain,
                                               monkeypatch):
    """`unknown` is GitHub not answering; reading it as `not_installed` would tell the
    operator to install an App that may already be there."""
    FakeGitHub(monkeypatch, installation=500)
    r = _grant(client, key, planner)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert "could not ask" in detail and "not installed" not in detail
    assert r.json()["holder"] == "box"


def test_a_drain_with_no_repository_is_refused(client, auth, db, proj, key, planner,
                                               app_row, monkeypatch):
    FakeGitHub(monkeypatch)
    a = _prd(client, auth, db, proj, "beta")
    _ok(_add(client, key, planner, "norepo", a))
    r = _grant(client, key, planner, drain="norepo")
    assert r.status_code == 422, r.text
    assert "no repository" in r.json()["detail"]


def test_an_agent_on_another_credential_is_refused(client, auth, db, proj, key, planner,
                                                   app_row, repo_drain, monkeypatch):
    FakeGitHub(monkeypatch)
    other = client.post("/api/api-keys", json={"name": "other", "project_id": proj},
                        headers=auth).json()["plaintext"]
    r = _grant(client, other, planner)
    assert r.status_code == 422, r.text


def test_the_scope_form_finds_the_drain(client, key, planner, app_row, repo_drain,
                                        monkeypatch):
    FakeGitHub(monkeypatch)
    r = _grant(client, key, planner, drain="", scope=repo_drain["scope"])
    assert r.status_code == 200, r.text


# ── encryption at rest, and no read surface shows the token ─────────────────────────────────


def test_the_token_is_stored_encrypted_and_never_shown_on_the_record(
        client, db, key, planner, app_row, repo_drain, monkeypatch):
    FakeGitHub(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    [row] = _tokens(db)
    assert row.token != TOKEN
    assert row.token.startswith("enc::")
    assert secrets.decrypt(row.token) == TOKEN
    # The hosts view and the drain record are read surfaces; neither may carry the token.
    status = _ok(_mcp(client, key, "fleet_status", {"agent_id": planner}))
    assert TOKEN not in json.dumps(status)


def test_without_an_encryption_key_the_store_is_the_box_default(
        client, db, key, planner, repo_drain, monkeypatch, pem):
    """`secrets.encrypt` is a no-op without SECRET_ENCRYPTION_KEY — the same trusted
    single-tenant default every other box secret uses. The grant still works."""
    monkeypatch.setattr(settings, "secret_encryption_key", "")
    db.add(GitHubApp(id=github_app.SINGLETON_ID, app_id=APP_ID, slug="graphban-drains",
                     name="Graphban drains", owner="acme", private_key=pem,
                     key_fingerprint=github_app.fingerprint(pem)))
    db.commit()
    FakeGitHub(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    [row] = _tokens(db)
    assert secrets.decrypt(row.token) == TOKEN


# ── revoke with the credential (owner decision 2026-12-17) ──────────────────────────────────


def test_revoking_the_credential_revokes_its_outstanding_tokens_on_github(
        client, auth, db, proj, key, planner, app_row, repo_drain, monkeypatch):
    gh = FakeGitHub(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    key_id = _key_row(db, proj).id
    r = client.delete(f"/api/api-keys/{key_id}", headers=auth)
    assert r.status_code == 204, r.text
    assert gh.revoke_auth() == [f"token {TOKEN}"]
    db.expire_all()
    [row] = _tokens(db)
    assert row.revoked_at is not None and row.revoke_problem == ""


def test_rotating_the_credential_revokes_the_old_keys_tokens(
        client, auth, db, proj, key, planner, app_row, repo_drain, monkeypatch):
    gh = FakeGitHub(monkeypatch)
    # The fixture's supervisor key was minted by `gban setup`, which the rotate rule
    # refuses to rotate (rerun the command instead). A key minted through the API is
    # the rotatable kind, so the grant is made on one of those.
    minted = client.post("/api/api-keys", json={"name": "drain", "project_id": proj},
                         headers=auth).json()
    agent = _ok(_mcp(client, minted["plaintext"], "register_agent",
                     {"label": "drain host", "role_hint": "planner"}))["agent_id"]
    assert _grant(client, minted["plaintext"], agent).status_code == 200
    r = client.post(f"/api/api-keys/{minted['id']}/rotate", json={}, headers=auth)
    assert r.status_code == 201, r.text
    assert gh.revoke_auth() == [f"token {TOKEN}"]
    db.expire_all()
    [row] = _tokens(db)
    assert row.revoked_at is not None


def test_ending_a_wave_revokes_the_wave_keys_tokens(
        client, auth, db, proj, app_row, repo_drain, monkeypatch):
    gh = FakeGitHub(monkeypatch)
    wave_key = client.post("/api/fleet/keys",
                           json={"project_id": proj, "role": "planner", "wave": "w1"},
                           headers=auth).json()["plaintext"]
    agent = _ok(_mcp(client, wave_key, "register_agent",
                     {"label": "wave drain", "role_hint": "planner"}))["agent_id"]
    assert _grant(client, wave_key, agent).status_code == 200
    r = client.post("/api/fleet/end-wave", json={"project_id": proj, "wave": "w1"},
                    headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["github_tokens_revoked"] == 1
    assert gh.revoke_auth() == [f"token {TOKEN}"]


def test_an_expired_token_is_not_revoked_and_is_swept(
        client, auth, db, proj, key, planner, app_row, repo_drain, monkeypatch):
    gh = FakeGitHub(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    [row] = _tokens(db)
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    key_id = _key_row(db, proj).id
    assert client.delete(f"/api/api-keys/{key_id}", headers=auth).status_code == 204
    assert gh.revoke_auth() == []
    assert _tokens(db) == []


def test_a_revoke_github_refuses_leaves_the_token_unrevoked_with_the_problem(
        client, auth, db, proj, key, planner, app_row, repo_drain, monkeypatch):
    """A failed revoke must not read as a dead token: the row stays unrevoked, the problem
    is named, and the credential's revocation still stands."""
    FakeGitHub(monkeypatch, revoke=500)
    assert _grant(client, key, planner).status_code == 200
    key_id = _key_row(db, proj).id
    assert client.delete(f"/api/api-keys/{key_id}", headers=auth).status_code == 204
    db.expire_all()
    assert db.get(ApiKey, key_id).revoked is True
    [row] = _tokens(db)
    assert row.revoked_at is None and "500" in row.revoke_problem


def test_a_second_revocation_does_not_revoke_twice(
        client, auth, db, proj, key, planner, app_row, repo_drain, monkeypatch):
    gh = FakeGitHub(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    key_id = _key_row(db, proj).id
    assert client.delete(f"/api/api-keys/{key_id}", headers=auth).status_code == 204
    assert client.delete(f"/api/api-keys/{key_id}", headers=auth).status_code == 204
    assert gh.revoke_auth() == [f"token {TOKEN}"]


def test_the_sweep_only_touches_the_revoked_credentials_tokens(
        client, auth, db, proj, key, planner, app_row, repo_drain, monkeypatch):
    """Another credential's outstanding token is not this revocation's to kill."""
    gh = FakeGitHub(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    other = client.post("/api/api-keys", json={"name": "other", "project_id": proj},
                        headers=auth).json()
    agent = _ok(_mcp(client, other["plaintext"], "register_agent",
                     {"label": "other drain", "role_hint": "planner"}))["agent_id"]
    assert _grant(client, other["plaintext"], agent).status_code == 200
    assert client.delete(f"/api/api-keys/{_key_row(db, proj).id}",
                         headers=auth).status_code == 204
    db.expire_all()
    rows = {r.api_key_id: r for r in _tokens(db)}
    assert rows[_key_row(db, proj).id].revoked_at is not None
    assert rows[other["id"]].revoked_at is None
    assert gh.revoke_auth() == [f"token {TOKEN}"]


# ── a box that does not hold the key pulls the token (GRPH-2857, GRPH-P136 "GitHub") ────────
#
# Acceptance: "A drain on a box that holds the App, or that can pull a token, does not call
# `gh` with a person's login." The box half is here: with no App key on this box, the drain
# host is still handed the installation's token, so its `gh` calls carry it. The host half —
# every `gh` call the supervisor makes carries that token — is
# fleet/tests/test_github_token.py. A 422 here is the one answer that puts a host back on
# the person's login, so the pullable case must not be one.

ORG_TOKEN = "ghs_token_the_org_minted"


def _org_installation(db, proj, *, repo=REPO, holder="org", ins_id="ins_gh_org"):
    from app.models import Installation, InstallationGrant
    from app.services.registration import deployment_id
    inst = Installation(id=ins_id, shelf="forge", connector="github", holder=holder,
                        account_label="acme",
                        holder_deployment_id=deployment_id(db) if holder == "box" else None)
    db.add(inst)
    db.flush()
    db.add(InstallationGrant(installation_id=ins_id, project_id=proj, repo_url=repo))
    db.commit()
    return inst


def _holder(monkeypatch, *, result=None, life=timedelta(hours=1)):
    """The console's token route, answered locally. `forge_token`'s cache runs for real."""
    from app.services import installation_sync
    asks: list[tuple[str, str]] = []

    def fake(db, *, installation_id, repo, transport=None):
        asks.append((installation_id, repo))
        if result is not None:
            return result
        expires = datetime.now(timezone.utc) + life
        return installation_sync.TokenResult(
            status="ok", token=f"{ORG_TOKEN}_{len(asks)}", forge="github",
            expires_at=expires.isoformat().replace("+00:00", "Z"))

    monkeypatch.setattr(installation_sync, "installation_token", fake)
    return asks


def test_a_box_that_can_pull_a_token_hands_the_drain_host_one_without_holding_the_app(
        client, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    """No App key on this box, and the org holds it: the host gets the pulled token, not a
    refusal that would leave its `gh` calls on a person's login. No App call is made."""
    gh = FakeGitHub(monkeypatch)
    _org_installation(db, proj)
    asks = _holder(monkeypatch)
    before = datetime.now(timezone.utc)
    r = _grant(client, key, planner, host="box-b")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["token"] == f"{ORG_TOKEN}_1"
    assert out["kind"] == "app" and out["holder"] == "org"
    assert out["repository"] == "acme/widgets"
    assert "held by the org" in out["identity"]
    # GRPH-2875: the drain's start line names the connector and the holder from this answer.
    assert out["connector"] == "github"
    assert datetime.fromisoformat(out["expires_at"]) <= before + timedelta(hours=1, seconds=5)
    assert asks == [("ins_gh_org", REPO)]
    assert gh.calls == [], "the key is not here, so this box signs nothing and asks GitHub nothing"
    [row] = _tokens(db)
    assert row.host == "box-b" and row.installation_id == "ins_gh_org"
    assert row.repository == "acme/widgets" and row.token != out["token"]


def test_two_hosts_inside_one_expiry_window_make_one_ask_of_the_holder(
        client, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    FakeGitHub(monkeypatch)
    _org_installation(db, proj)
    asks = _holder(monkeypatch)
    first = _grant(client, key, planner, host="box-a").json()
    second = _grant(client, key, planner, host="box-b").json()
    assert first["token"] == second["token"] == f"{ORG_TOKEN}_1"
    assert len(asks) == 1


def test_a_cached_token_about_to_expire_is_replaced_not_handed_to_the_host(
        client, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    """The host re-asks inside its five-minute margin. A cache that answered the same dying
    token would be asked on every `gh` call until it expired."""
    FakeGitHub(monkeypatch)
    _org_installation(db, proj)
    asks = _holder(monkeypatch, life=timedelta(minutes=4))
    assert _grant(client, key, planner).json()["token"] == f"{ORG_TOKEN}_1"
    assert _grant(client, key, planner).json()["token"] == f"{ORG_TOKEN}_2"
    assert len(asks) == 2


def test_a_holder_that_gives_no_token_is_refused_and_named(
        client, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    from app.services import installation_sync
    FakeGitHub(monkeypatch)
    _org_installation(db, proj)
    _holder(monkeypatch, result=installation_sync.TokenResult(
        status="refused", reason="repo_not_granted"))
    r = _grant(client, key, planner)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert "no token from the holder (the org) for acme/widgets" in detail
    assert "repo_not_granted" in detail
    assert r.json()["holder"] == "the org"
    assert _tokens(db) == []


def test_a_holder_that_cannot_be_reached_is_named_with_its_last_error(
        client, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    """GRPH-2876: the org answers 403 (or does not answer). The host is told the holder and
    the last error, with `holder` set — so it does not fall back to the person's `gh` login —
    and no App call or `GITHUB_TOKEN` stands in for the holder."""
    from app.config import settings
    from app.services import installation_sync
    monkeypatch.setattr(settings, "github_token", "ghp_box_wide", raising=False)
    gh = FakeGitHub(monkeypatch)
    _org_installation(db, proj)
    asks = _holder(monkeypatch, result=installation_sync.TokenResult(
        status="unknown", reason="the console answered 403"))
    r = _grant(client, key, planner)
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["holder"] == "the org"
    assert "no token from the holder (the org) for acme/widgets" in body["detail"]
    assert "the console answered 403" in body["detail"]
    assert "ghp_box_wide" not in r.text
    assert asks == [("ins_gh_org", REPO)]
    assert gh.calls == []
    assert _tokens(db) == []


def test_this_box_named_as_the_holder_without_its_key_says_so(
        client, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    FakeGitHub(monkeypatch)
    _org_installation(db, proj, holder="box")
    asks = _holder(monkeypatch)
    r = _grant(client, key, planner)
    assert r.status_code == 422, r.text
    assert "the holder for acme/widgets is this box" in r.json()["detail"]
    assert r.json()["holder"] == "box"
    assert asks == [], "this box is the holder: the console is not asked for its own key"


def test_an_installation_on_another_repository_is_not_this_drains_holder(
        client, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    FakeGitHub(monkeypatch)
    _org_installation(db, proj, repo="github.com/acme/other")
    asks = _holder(monkeypatch)
    r = _grant(client, key, planner)
    assert r.status_code == 422, r.text
    assert "no GitHub App is connected" in r.json()["detail"]
    assert r.json()["holder"] is None
    assert asks == []


def test_revoking_the_credential_drops_the_boxs_cached_copy_of_a_pulled_token(
        client, auth, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    """The pulled token is also the box's cached one. Revoked on GitHub, it must not be the
    token the next caller is handed."""
    from app.models import InstallationToken
    gh = FakeGitHub(monkeypatch)
    _org_installation(db, proj)
    asks = _holder(monkeypatch)
    assert _grant(client, key, planner).status_code == 200
    assert len(db.scalars(select(InstallationToken)).all()) == 1
    r = client.delete(f"/api/api-keys/{_key_row(db, proj).id}", headers=auth)
    assert r.status_code == 204, r.text
    assert gh.revoke_auth() == [f"token {ORG_TOKEN}_1"]
    db.expire_all()
    assert db.scalars(select(InstallationToken)).all() == []
    assert len(asks) == 1


# ---- GitLab: the holder's token for a drain host (GRPH-2862) ----------------------------
#
# `gbfleet` opens, updates and merges a merge request with this token. The host half is
# fleet/tests/test_gitlab_remote.py.

LAB_REPO = "gitlab.com/acme/widgets"
LAB_TOKEN = "glpat-project-token-the-org-minted"


@pytest.fixture()
def lab_drain(client, auth, db, proj, key, planner):
    project = db.get(Project, proj)
    project.repo_url = LAB_REPO
    db.commit()
    a = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", a))
    return {"name": "main", "scope": a}


def _lab_installation(db, proj, *, holder="org", ins_id="ins_lab_org"):
    from app.models import Installation, InstallationGrant
    db.add(Installation(id=ins_id, shelf="forge", connector="gitlab", holder=holder,
                        account_label="acme"))
    db.flush()
    db.add(InstallationGrant(installation_id=ins_id, project_id=proj, repo_url=LAB_REPO))
    db.commit()


def _lab_grant(client, key, planner, *, host="box-a"):
    return client.post("/api/fleet/gitlab-token",
                       json={"agent_id": planner, "drain": "main", "host": host},
                       headers={"X-API-Key": key})


def _console(monkeypatch, status, body):
    from app.services import installation_sync
    sent = []

    def fake_send(db, method, path, *, params=None, json_body=None, transport=None):
        sent.append((method, path, json_body))
        return httpx.Response(status, json=body), ""
    monkeypatch.setattr(installation_sync, "_send", fake_send)
    return sent


def test_a_gitlab_drain_host_gets_the_orgs_project_token_and_two_calls_make_one_ask(
        client, db, proj, key, planner, encrypted, lab_drain, monkeypatch):
    """Acceptance: two drain calls for one repository inside one `expires_at` window make
    one token call to the org."""
    gh = FakeGitHub(monkeypatch)
    _lab_installation(db, proj)
    expires = datetime.now(timezone.utc) + timedelta(minutes=55)
    sent = _console(monkeypatch, 200, {"token": LAB_TOKEN, "forge": "gitlab",
                                       "expires_at": expires.isoformat()})
    first = _lab_grant(client, key, planner, host="box-a")
    second = _lab_grant(client, key, planner, host="box-b")
    assert first.status_code == 200, first.text
    a, b = first.json(), second.json()
    assert a["token"] == b["token"] == LAB_TOKEN
    assert a["kind"] == "gitlab" and a["holder"] == "org" and a["connector"] == "gitlab"
    assert a["repository"] == "acme/widgets" and a["base_url"] == "https://gitlab.com"
    assert "held by the org" in a["identity"]
    assert datetime.fromisoformat(a["expires_at"]) <= expires + timedelta(seconds=1)
    assert [(m, p) for m, p, _ in sent] == [("POST", "/api/sync/installations/ins_lab_org/token")]
    assert sent[0][2] == {"repo": LAB_REPO}
    assert gh.calls == []


def test_an_org_answering_gitlab_token_unavailable_is_named_and_no_stored_token_is_handed_out(
        client, db, proj, key, planner, encrypted, lab_drain, monkeypatch):
    """Acceptance: the org cannot mint. The drain names that detail; the box does not hand
    out the service-account token it kept a copy of."""
    from app.models import GitLabServiceAccount
    from app.services import gitlab
    _lab_installation(db, proj)
    db.add(GitLabServiceAccount(
        installation_id="ins_lab_org", base_url="https://gitlab.com", group_path="acme",
        account_id="77", account_username="svc", token=secrets.encrypt("glpat-SA-COPY"),
        token_fingerprint=gitlab.token_fingerprint("glpat-SA-COPY")))
    db.commit()

    def no_gitlab(*a, **k):
        raise AssertionError("GitLab was called with the stored service-account token")
    monkeypatch.setattr(gitlab, "mint", no_gitlab)
    _console(monkeypatch, 409, {"detail": "gitlab_token_unavailable", "holder": "org"})
    r = _lab_grant(client, key, planner)
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert "gitlab_token_unavailable" in detail and "holder (the org)" in detail
    assert "glpat-SA-COPY" not in r.text


def test_a_gitlab_drain_with_no_installation_is_refused_and_gh_is_not_offered(
        client, db, proj, key, planner, encrypted, lab_drain, monkeypatch):
    sent = _console(monkeypatch, 200, {})
    r = _lab_grant(client, key, planner)
    assert r.status_code == 422
    assert "no GitLab installation is granted on gitlab.com/acme/widgets" in r.json()["detail"]
    assert sent == []


def test_a_github_drain_is_not_a_gitlab_repository(
        client, db, proj, key, planner, encrypted, repo_drain, monkeypatch):
    r = _lab_grant(client, key, planner)
    assert r.status_code == 422 and "is not on a GitLab host" in r.json()["detail"]
