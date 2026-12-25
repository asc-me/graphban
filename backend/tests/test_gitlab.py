"""The GitLab connector is a service account (GRPH-2859, GRPH-P136 "GitLab").

Organised by the claim each group defends:
- the box stores the service account's token encrypted when it is the holder, and no API
  returns it — the page shows its fingerprint and expiry;
- rotation requires the current fingerprint, and a wrong one changes nothing;
- membership is GitLab's answer: a granted project the account is not a member of is
  `unreachable`, learned from GitLab, not a local filter;
- a GitLab token the holder hands out expires within one hour, even when GitLab would allow
  longer, and the box mints it itself without asking the console.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.config import settings
from app.db import SessionLocal
from app.models import GitLabServiceAccount, Installation
from app.services import gitlab
from app.services import installation_sync as sync
from app.services import projects as svc

ROUTE = "/api/settings/installations/{}/gitlab"
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
SA_TOKEN = "glpat-SERVICE_ACCOUNT_TOKEN_MUST_NOT_LEAK_77"
ROTATED = "glpat-ROTATED_SERVICE_ACCOUNT_TOKEN_MUST_NOT_LEAK"
MINTED = "glpat-PROJECT_TOKEN_MUST_NOT_LEAK_19"
MEMBER = "gitlab.com/acme/app"
NOT_MEMBER = "gitlab.com/acme/secret"


class GitLab:
    """GitLab's API as a transport: one service account (id 77) that is a member of
    `members`. Tokens in `tokens` are accepted; `project_expiry` is what GitLab answers for a
    new project access token's `expires_at`."""

    def __init__(self, *, members=("acme/app",), token_expiry="2027-03-01",
                 project_expiry=None, tokens=(SA_TOKEN, ROTATED), users=None):
        self.members, self.token_expiry = set(members), token_expiry
        self.project_expiry = project_expiry
        self.tokens = set(tokens)
        self.users = users or {}
        self.calls: list[tuple[str, str, dict | None]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.raw_path.decode().split("?")[0].removeprefix("/api/v4")
        self.calls.append((request.method, path, body))
        token = request.headers.get("private-token")
        if token not in self.tokens:
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        if path == "/user":
            return httpx.Response(200, json=self.users.get(token, {"id": 77,
                                                                   "username": "svc_graphban"}))
        if path == "/personal_access_tokens/self":
            return httpx.Response(200, json={"id": 1, "expires_at": self.token_expiry})
        if path == "/personal_access_tokens/self/rotate":
            self.tokens.discard(token)
            self.tokens.add(ROTATED)
            return httpx.Response(200, json={"token": ROTATED, "expires_at": "2027-06-01"})
        if path.startswith("/projects/") and "/members/all/" in path:
            project = path.split("/")[2].replace("%2F", "/")
            return (httpx.Response(200, json={"id": 77}) if project in self.members
                    else httpx.Response(404, json={"message": "404 Not found"}))
        if path.startswith("/projects/") and path.endswith("/access_tokens"):
            return httpx.Response(201, json={
                "token": MINTED, "expires_at": self.project_expiry or body["expires_at"]})
        return httpx.Response(404, json={"message": "404 Not found"})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def install(self, monkeypatch) -> "GitLab":
        real = httpx.Client

        def _client(*args, **kwargs):
            kwargs["transport"] = self.transport
            return real(*args, **kwargs)

        monkeypatch.setattr(gitlab.httpx, "Client", _client)
        return self


def _gitlab_install(holder: str = "box") -> str:
    with SessionLocal() as db:
        inst = svc.save_installation(
            db, connector="gitlab", shelf="forge", holder=holder,
            grants=[{"project_id": "p1", "repo_url": MEMBER},
                    {"project_id": "p1", "repo_url": NOT_MEMBER}],
            installation_id="ins_g" + uuid.uuid4().hex[:10])
        db.commit()
        return inst.id


def _stored(iid: str, fake: GitLab) -> None:
    with SessionLocal() as db:
        gitlab.store_token(db, installation_id=iid, group="acme", token=SA_TOKEN,
                           transport=fake.transport)
        db.commit()


# ---- storing the token ---------------------------------------------------------------------

def test_the_route_stores_the_token_encrypted_and_shows_only_its_fingerprint_and_expiry(
        client, auth, monkeypatch):
    monkeypatch.setattr(settings, "secret_encryption_key", "test-secret-for-gitlab")
    iid = _gitlab_install()
    GitLab().install(monkeypatch)
    r = client.post(ROUTE.format(iid), headers=auth, json={"group": "acme", "token": SA_TOKEN})
    assert r.status_code == 200, r.text
    assert SA_TOKEN not in r.text
    row = next(v for v in r.json()["shelves"]["forge"] if v["id"] == iid)
    fp = gitlab.token_fingerprint(SA_TOKEN)
    assert row["key_fingerprint"] == fp
    assert row["gitlab"] == {
        "base_url": "https://gitlab.com", "group": "acme", "account_username": "svc_graphban",
        "token_fingerprint": fp, "token_expires_at": "2027-03-01T00:00:00Z",
        "token_expired": False}
    with SessionLocal() as db:
        stored = db.get(GitLabServiceAccount, iid)
        assert stored.token != SA_TOKEN and SA_TOKEN not in stored.token  # encrypted at rest
        assert stored.account_id == "77"
    # The page reads the same view.
    page = client.get("/api/settings/installations", headers=auth).json()
    assert next(v for v in page["shelves"]["forge"] if v["id"] == iid)["gitlab"][
        "token_expires_at"] == "2027-03-01T00:00:00Z"


def test_a_token_gitlab_refuses_stores_nothing(client, auth, monkeypatch):
    iid = _gitlab_install()
    GitLab(tokens=()).install(monkeypatch)
    r = client.post(ROUTE.format(iid), headers=auth, json={"group": "acme", "token": SA_TOKEN})
    assert r.status_code == 422 and "refused" in r.json()["detail"]
    with SessionLocal() as db:
        assert db.get(GitLabServiceAccount, iid) is None
        assert db.get(Installation, iid).key_fingerprint is None


def test_an_org_held_installation_takes_no_token_on_this_box(client, auth, monkeypatch):
    iid = _gitlab_install(holder="org")
    fake = GitLab().install(monkeypatch)
    r = client.post(ROUTE.format(iid), headers=auth, json={"group": "acme", "token": SA_TOKEN})
    assert r.status_code == 422 and fake.calls == []


# ---- membership is GitLab's answer ---------------------------------------------------------

def test_a_granted_project_the_account_is_not_a_member_of_is_unreachable_from_gitlab():
    iid = _gitlab_install()
    fake = GitLab(members=("acme/app",))
    _stored(iid, fake)
    with SessionLocal() as db:
        reach = {g.repo_url: g.reach for g in db.get(Installation, iid).grants}
    assert reach == {MEMBER: "reachable", NOT_MEMBER: "unreachable"}
    asked = {p for m, p, _ in fake.calls if "/members/all/" in p}
    assert asked == {"/projects/acme%2Fapp/members/all/77",
                     "/projects/acme%2Fsecret/members/all/77"}


def test_gitlab_not_answering_leaves_reach_unknown_not_unreachable():
    def down(request):
        if "/members/" in request.url.path:
            raise httpx.ConnectTimeout("slow")
        return GitLab().handler(request)
    iid = _gitlab_install()
    with SessionLocal() as db:
        gitlab.store_token(db, installation_id=iid, group="acme", token=SA_TOKEN,
                           transport=httpx.MockTransport(down))
        assert {g.reach for g in db.get(Installation, iid).grants} == {"unknown"}


# ---- rotation requires the current fingerprint ---------------------------------------------

def test_rotation_without_the_current_fingerprint_is_refused_and_changes_nothing(
        client, auth, monkeypatch):
    iid = _gitlab_install()
    fake = GitLab()
    _stored(iid, fake)
    fake.install(monkeypatch)
    fake.calls.clear()
    r = client.post(ROUTE.format(iid) + "/rotate", headers=auth,
                    json={"current_fingerprint": "SHA256:NOT:THE:ONE"})
    assert r.status_code == 409, r.text
    assert r.json()["rule_id"] == "installation.gitlab_rotation_needs_fingerprint"
    assert fake.calls == []
    with SessionLocal() as db:
        assert db.get(GitLabServiceAccount, iid).token_fingerprint == gitlab.token_fingerprint(
            SA_TOKEN)


def test_rotation_with_the_current_fingerprint_rotates_at_gitlab_and_stores_the_new_token(
        client, auth, monkeypatch):
    iid = _gitlab_install()
    fake = GitLab()
    _stored(iid, fake)
    fake.install(monkeypatch)
    r = client.post(ROUTE.format(iid) + "/rotate", headers=auth,
                    json={"current_fingerprint": gitlab.token_fingerprint(SA_TOKEN)})
    assert r.status_code == 200, r.text
    assert ROTATED not in r.text and SA_TOKEN not in r.text
    view = next(v for v in r.json()["shelves"]["forge"] if v["id"] == iid)["gitlab"]
    assert view["token_fingerprint"] == gitlab.token_fingerprint(ROTATED)
    assert view["token_expires_at"] == "2027-06-01T00:00:00Z"
    assert ("POST", "/personal_access_tokens/self/rotate", None) in fake.calls


def test_a_pasted_replacement_must_be_the_same_service_account():
    iid = _gitlab_install()
    fake = GitLab(users={ROTATED: {"id": 5, "username": "alice"}})
    _stored(iid, fake)
    with SessionLocal() as db, pytest.raises(gitlab.GitLabError) as e:
        gitlab.rotate(db, installation_id=iid,
                      current_fingerprint=gitlab.token_fingerprint(SA_TOKEN), token=ROTATED,
                      transport=fake.transport)
    assert e.value.code == "gitlab_other_account" and "alice" in e.value.detail


# ---- the token the holder hands out --------------------------------------------------------

def test_a_minted_token_expires_within_one_hour_when_gitlab_would_allow_longer():
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31")  # GitLab would let it live a year
    _stored(iid, fake)
    with SessionLocal() as db:
        minted = gitlab.mint(db, installation_id=iid, repo_url=MEMBER, transport=fake.transport,
                             now=NOW)
    assert minted.token == MINTED
    assert minted.expires_at == NOW + timedelta(hours=1)
    asked = next(b for m, p, b in fake.calls if p.endswith("/access_tokens"))
    assert asked["expires_at"] == "2026-12-26"  # GitLab's earliest: a date, tomorrow
    assert asked["access_level"] == 30


def test_a_gitlab_expiry_inside_the_hour_is_kept():
    iid = _gitlab_install()
    fake = GitLab(project_expiry=(NOW + timedelta(minutes=20)).isoformat())
    _stored(iid, fake)
    with SessionLocal() as db:
        minted = gitlab.mint(db, installation_id=iid, repo_url=MEMBER, transport=fake.transport,
                             now=NOW)
    assert minted.expires_at == NOW + timedelta(minutes=20)


def test_the_box_mints_for_a_box_held_gitlab_installation_without_the_console(monkeypatch):
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31")
    _stored(iid, fake)
    fake.install(monkeypatch)

    def no_console(*a, **k):
        raise AssertionError("the console was asked")
    monkeypatch.setattr(sync, "_send", no_console)
    with SessionLocal() as db:
        out = sync.installation_token(db, installation_id=iid, repo=MEMBER)
        assert out.status == "ok" and out.forge == "gitlab" and out.holder == "box"
        expires = datetime.fromisoformat(out.expires_at.replace("Z", "+00:00"))
        assert expires <= datetime.now(timezone.utc) + timedelta(hours=1, seconds=5)
        refused = sync.installation_token(db, installation_id=iid, repo="gitlab.com/acme/other")
        assert refused.status == "refused" and refused.reason == "repo_not_granted"


def test_the_token_never_appears_in_the_catalog_body():
    iid = _gitlab_install()
    _stored(iid, GitLab())
    with SessionLocal() as db:
        body = json.dumps(sync.catalog_body(db, db.get(Installation, iid)))
    assert SA_TOKEN not in body
