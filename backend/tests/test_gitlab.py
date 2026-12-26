"""The GitLab connector is a service account (GRPH-2859, GRPH-P136 "GitLab").

Organised by the claim each group defends:
- the box stores the service account's token encrypted when it is the holder, and no API
  returns it — the page shows its fingerprint and expiry;
- rotation requires the current fingerprint, and a wrong one changes nothing;
- membership is GitLab's answer: a granted project the account is not a member of is
  `unreachable`, learned from GitLab, not a local filter;
- a GitLab token the holder hands out expires within one hour, even when GitLab would allow
  longer, and the box mints it itself without asking the console. GitLab only takes a date,
  so the holder revokes the token at GitLab itself: the tests assert the revoke call and
  that the token is gone at GitLab, not only the `expires_at` the caller was told.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app import main
from app.config import settings
from app.db import SessionLocal
from app.models import GitLabMintedToken, GitLabServiceAccount, Installation
from app.security import secrets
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
    new project access token's `expires_at`.

    `live` is the project access tokens that still work at GitLab, by GitLab's id: a mint
    adds one and only `DELETE …/access_tokens/:id` takes it away. `mint_id=False` answers a
    mint without the id. `revoke_answer` replaces the answer to a revocation, and the token
    then stays live."""

    def __init__(self, *, members=("acme/app",), token_expiry="2027-03-01",
                 project_expiry=None, tokens=(SA_TOKEN, ROTATED), users=None, mint_id=True):
        self.members, self.token_expiry = set(members), token_expiry
        self.project_expiry = project_expiry
        self.tokens = set(tokens)
        self.users = users or {}
        self.mint_id = mint_id
        self.live: dict[str, str] = {}
        self.revoke_answer: httpx.Response | None = None
        self.calls: list[tuple[str, str, dict | None]] = []

    def revocations(self) -> list[str]:
        """The path of every revocation GitLab was sent."""
        return [p for m, p, _ in self.calls if m == "DELETE"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.raw_path.decode().split("?")[0].removeprefix("/api/v4")
        self.calls.append((request.method, path, body))
        token = request.headers.get("private-token")
        if token not in self.tokens:
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        if path == "/user":
            return httpx.Response(200, json=self.users.get(
                token, {"id": 77, "username": "svc_graphban", "bot": True}))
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
            if path.split("/")[2].replace("%2F", "/") not in self.members:
                return httpx.Response(404, json={"message": "404 Project Not Found"})
            token_id = 500 + len([c for c in self.calls if c[0] == "POST"
                                  and c[1].endswith("/access_tokens")])
            self.live[str(token_id)] = f"{MINTED}_{token_id}"
            answer = {"token": self.live[str(token_id)],
                      "expires_at": self.project_expiry or body["expires_at"]}
            if self.mint_id:
                answer["id"] = token_id
            return httpx.Response(201, json=answer)
        if request.method == "DELETE" and "/access_tokens/" in path:
            if self.revoke_answer is not None:
                return self.revoke_answer
            if self.live.pop(path.rsplit("/", 1)[1], None) is None:
                return httpx.Response(404, json={
                    "message": "404 Project Access Token Not Found"})
            return httpx.Response(204)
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
    assert row["account_label"] == "acme"  # the top-level group (GRPH-2863)
    assert [(p["repo_url"], p["reach"]) for p in row["gitlab"].pop("projects")] == [
        (MEMBER, "reachable"), (NOT_MEMBER, "unreachable")]
    assert row["gitlab"] == {
        "base_url": "https://gitlab.com", "group": "acme", "account_username": "svc_graphban",
        "token_fingerprint": fp, "token_expires_at": "2027-03-01T00:00:00Z",
        "token_expired": False, "minted_tokens_outstanding": 0,
        "minted_revocations_failed": 0}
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


# ---- only a service account's token (GRPH-2860) --------------------------------------------

@pytest.mark.parametrize("user, named", [
    ({"id": 91, "username": "group_123_bot_4ffca233d8298ea1", "bot": True},
     "a group access token"),
    ({"id": 92, "username": "alex", "bot": False}, "personal access token (PAT)"),
    ({"id": 93, "username": "project_9_bot_ab12", "bot": True}, "a project access token"),
])
def test_a_group_access_token_or_a_pat_is_refused_naming_the_kind_and_stores_nothing(
        client, auth, monkeypatch, user, named):
    iid = _gitlab_install()
    fake = GitLab(users={SA_TOKEN: user}).install(monkeypatch)
    r = client.post(ROUTE.format(iid), headers=auth, json={"group": "acme", "token": SA_TOKEN})
    assert r.status_code == 422, r.text
    assert named in r.json()["detail"] and user["username"] in r.json()["detail"]
    assert r.json()["rule_id"] == "installation.gitlab_service_account_only"
    assert SA_TOKEN not in r.text
    # Refused on GitLab's account answer: no membership check, no token lookup.
    assert [p for _, p, _ in fake.calls] == ["/user"]
    with SessionLocal() as db:
        assert db.get(GitLabServiceAccount, iid) is None
        assert db.get(Installation, iid).key_fingerprint is None


def test_a_service_account_with_a_chosen_username_is_accepted():
    assert gitlab.token_kind({"username": "graphban-ci", "bot": True}) == gitlab.SERVICE_ACCOUNT
    assert gitlab.token_kind({"username": "service_account_group_345_60", "bot": True}) == \
        gitlab.SERVICE_ACCOUNT
    # An answer that does not say whether the account is a bot decides nothing.
    assert gitlab.token_kind({"username": "svc"}) == gitlab.UNKNOWN_KIND


def test_a_pasted_rotation_to_a_pat_is_refused_and_changes_nothing():
    iid = _gitlab_install()
    fake = GitLab(users={ROTATED: {"id": 77, "username": "svc_graphban", "bot": False}})
    _stored(iid, fake)
    with SessionLocal() as db:
        fp = db.get(GitLabServiceAccount, iid).token_fingerprint
        with pytest.raises(gitlab.GitLabError) as e:
            gitlab.rotate(db, installation_id=iid, current_fingerprint=fp, token=ROTATED,
                          transport=fake.transport)
        assert e.value.code == gitlab.NOT_SERVICE_ACCOUNT and "PAT" in e.value.detail
        db.rollback()
        assert db.get(GitLabServiceAccount, iid).token_fingerprint == fp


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
    fake = GitLab(users={ROTATED: {"id": 5, "username": "alice_svc", "bot": True}})
    _stored(iid, fake)
    with SessionLocal() as db, pytest.raises(gitlab.GitLabError) as e:
        gitlab.rotate(db, installation_id=iid,
                      current_fingerprint=gitlab.token_fingerprint(SA_TOKEN), token=ROTATED,
                      transport=fake.transport)
    assert e.value.code == "gitlab_other_account" and "alice_svc" in e.value.detail


# ---- the token the holder hands out --------------------------------------------------------

WINDOW = gitlab.TOKEN_MAX_TTL - gitlab.REVOKE_SLACK  # what a caller is told: 55 minutes
REVOKE_PATH = "/projects/acme%2Fapp/access_tokens/{}"


def _mint(iid: str, fake: GitLab, now: datetime) -> gitlab.GitLabToken:
    with SessionLocal() as db:
        return gitlab.mint(db, installation_id=iid, repo_url=MEMBER, transport=fake.transport,
                           now=now)


def _sweep(fake: GitLab, now: datetime, iid: str | None = None) -> dict:
    with SessionLocal() as db:
        return gitlab.revoke_due(db, installation_id=iid, now=now, transport=fake.transport)


def _utc(value: datetime) -> datetime:
    """A stored timestamp as UTC: SQLite hands it back naive, Postgres aware."""
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None
            else value.astimezone(timezone.utc))


def _ledger(iid: str) -> list[GitLabMintedToken]:
    with SessionLocal() as db:
        return list(db.query(GitLabMintedToken).filter_by(installation_id=iid)
                    .order_by(GitLabMintedToken.id))


def test_a_minted_token_expires_within_one_hour_when_gitlab_would_allow_longer():
    """THE CAP. GitLab would let the token live a year. The caller is told 55 minutes, and
    the credential itself is revoked at GitLab when that passes: inside the hour it no
    longer works there, whatever date GitLab holds for it."""
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31")
    _stored(iid, fake)
    minted = _mint(iid, fake, NOW)
    assert minted.token == f"{MINTED}_501"
    assert minted.expires_at == NOW + WINDOW
    assert minted.expires_at < NOW + timedelta(hours=1)
    asked = next(b for m, p, b in fake.calls if p.endswith("/access_tokens"))
    assert asked["expires_at"] == "2026-12-26"  # GitLab's earliest: a date, tomorrow
    assert asked["access_level"] == 30
    # What the revocation is made from was committed by the mint: GitLab's id, not the token.
    (row,) = _ledger(iid)
    assert (row.gitlab_token_id, row.repo_path) == ("501", "acme/app")
    assert _utc(row.revoke_at) == minted.expires_at
    assert MINTED not in json.dumps([str(getattr(row, c.name)) for c in row.__table__.columns])

    # Inside the window the token is left alone.
    assert _sweep(fake, NOW + WINDOW - timedelta(seconds=1)) == {
        "revoked": 0, "lapsed": 0, "failed": 0}
    assert fake.revocations() == [] and "501" in fake.live

    # The window is over: GitLab is told to revoke it, and it is gone there within the hour.
    swept_at = NOW + WINDOW + timedelta(seconds=30)
    assert swept_at < NOW + gitlab.TOKEN_MAX_TTL
    assert _sweep(fake, swept_at) == {"revoked": 1, "lapsed": 0, "failed": 0}
    assert fake.revocations() == [REVOKE_PATH.format(501)]
    assert fake.live == {}
    assert _ledger(iid) == []
    # Nothing is left to revoke, so a later pass sends GitLab nothing.
    _sweep(fake, swept_at + timedelta(hours=1))
    assert fake.revocations() == [REVOKE_PATH.format(501)]


def test_a_gitlab_expiry_inside_the_hour_is_kept():
    iid = _gitlab_install()
    fake = GitLab(project_expiry=(NOW + timedelta(minutes=20)).isoformat())
    _stored(iid, fake)
    assert _mint(iid, fake, NOW).expires_at == NOW + timedelta(minutes=20)
    # GitLab ended it on its own, so there is nothing to revoke and the row goes without a call.
    assert _sweep(fake, NOW + timedelta(minutes=21)) == {"revoked": 0, "lapsed": 1, "failed": 0}
    assert fake.revocations() == [] and _ledger(iid) == []


def test_a_token_gitlab_gives_no_id_for_is_not_handed_out():
    """Without GitLab's id the holder could not revoke the token within the hour."""
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31", mint_id=False)
    _stored(iid, fake)
    with pytest.raises(gitlab.GitLabError) as e:
        _mint(iid, fake, NOW)
    assert e.value.code == "gitlab_error" and "not handed out" in e.value.detail
    assert MINTED not in e.value.detail and _ledger(iid) == []


def test_the_next_mint_revokes_what_is_past_its_window_so_tokens_do_not_pile_up():
    """With the timer off, a mint still revokes this installation's earlier tokens."""
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31")
    _stored(iid, fake)
    _mint(iid, fake, NOW)
    _mint(iid, fake, NOW + timedelta(minutes=10))  # the first is inside its window: kept
    assert sorted(fake.live) == ["501", "502"] and fake.revocations() == []
    _mint(iid, fake, NOW + WINDOW + timedelta(minutes=11))
    assert fake.revocations() == [REVOKE_PATH.format(501), REVOKE_PATH.format(502)]
    assert sorted(fake.live) == ["503"]
    assert [r.gitlab_token_id for r in _ledger(iid)] == ["503"]


def test_a_revocation_gitlab_did_not_accept_keeps_its_row_is_shown_and_is_tried_again():
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31")
    _stored(iid, fake)
    _mint(iid, fake, NOW)
    due = NOW + WINDOW
    fake.revoke_answer = httpx.Response(503)
    assert _sweep(fake, due) == {"revoked": 0, "lapsed": 0, "failed": 1}
    (row,) = _ledger(iid)
    assert (row.attempts, row.last_error) == (1, gitlab.UNREACHABLE)
    assert _utc(row.retry_at) == due + timedelta(minutes=1)
    assert "501" in fake.live  # still live at GitLab, and the page says so
    with SessionLocal() as db:
        view = gitlab.account_view(db, iid, now=due)
    assert (view["minted_tokens_outstanding"], view["minted_revocations_failed"]) == (1, 1)

    # Before `retry_at` GitLab is not asked again.
    _sweep(fake, due + timedelta(seconds=30))
    assert len(fake.revocations()) == 1
    # GitLab is back: the retry revokes it and the page is clean again.
    fake.revoke_answer = None
    assert _sweep(fake, due + timedelta(minutes=1)) == {"revoked": 1, "lapsed": 0, "failed": 0}
    assert fake.live == {} and _ledger(iid) == []
    with SessionLocal() as db:
        view = gitlab.account_view(db, iid, now=due)
    assert (view["minted_tokens_outstanding"], view["minted_revocations_failed"]) == (0, 0)


@pytest.mark.parametrize("answer, error", [
    (httpx.Response(404, json={"message": "404 Project Not Found"}),
     "gitlab_project_not_visible"),
    (httpx.Response(400, json={"message": "400 Bad request"}), "gitlab_answered_400"),
    (httpx.Response(403, json={"message": "403 Forbidden"}), "gitlab_answered_403"),
])
def test_an_answer_that_does_not_say_the_token_is_gone_is_not_a_revocation(answer, error):
    """A 404 that names the project says the service account no longer sees the project.
    The token is still live there, so its row stays."""
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31")
    _stored(iid, fake)
    _mint(iid, fake, NOW)
    fake.revoke_answer = answer
    assert _sweep(fake, NOW + WINDOW)["failed"] == 1
    (row,) = _ledger(iid)
    assert (row.attempts, row.last_error) == (1, error)


def test_a_token_gitlab_no_longer_has_is_done():
    """Revoked by hand at GitLab in the meantime: GitLab answers 404 for the token."""
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31")
    _stored(iid, fake)
    _mint(iid, fake, NOW)
    fake.live.clear()
    assert _sweep(fake, NOW + WINDOW) == {"revoked": 1, "lapsed": 0, "failed": 0}
    assert _ledger(iid) == []


def test_a_token_whose_row_could_not_be_written_is_revoked_at_once_and_not_handed_out(
        monkeypatch):
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2027-12-31")
    _stored(iid, fake)
    with SessionLocal() as db:
        real_commit = db.commit

        def failing_commit():
            if any(isinstance(o, GitLabMintedToken) for o in db.new):
                raise OperationalError("INSERT", {}, Exception("disk full"))
            real_commit()
        monkeypatch.setattr(db, "commit", failing_commit)
        with pytest.raises(gitlab.GitLabError) as e:
            gitlab.mint(db, installation_id=iid, repo_url=MEMBER, transport=fake.transport,
                        now=NOW)
    assert e.value.code == "gitlab_mint_not_recorded" and MINTED not in e.value.detail
    assert fake.revocations() == [REVOKE_PATH.format(501)]
    assert fake.live == {} and _ledger(iid) == []


def test_the_leaders_sweep_timer_revokes_at_gitlab(monkeypatch):
    """THE CALL. `revoke_due` is reached from the timer the leader runs, not only from a
    test: the sweep pass revokes a token whose window ended."""
    iid = _gitlab_install()
    fake = GitLab(project_expiry="2099-12-31")
    _stored(iid, fake)
    _mint(iid, fake, datetime.now(timezone.utc) - gitlab.TOKEN_MAX_TTL)
    fake.install(monkeypatch)
    main._question_sweep_pass()
    assert fake.revocations() == [REVOKE_PATH.format(501)]
    assert fake.live == {} and _ledger(iid) == []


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
        assert expires <= datetime.now(timezone.utc) + WINDOW + timedelta(seconds=5)
        refused = sync.installation_token(db, installation_id=iid, repo="gitlab.com/acme/other")
        assert refused.status == "refused" and refused.reason == "repo_not_granted"
    # The token it handed out is on record for revocation, in another session too.
    assert [r.gitlab_token_id for r in _ledger(iid)] == ["501"]


def test_the_token_never_appears_in_the_catalog_body():
    iid = _gitlab_install()
    _stored(iid, GitLab())
    with SessionLocal() as db:
        body = json.dumps(sync.catalog_body(db, db.get(Installation, iid)))
    assert SA_TOKEN not in body


# ---- the box-held consent form (GRPH-2861) -------------------------------------------------

CONSENT = "/api/settings/installations/gitlab"


def _gitlab_rows() -> set[str]:
    with SessionLocal() as db:
        return {i.id for i in db.query(Installation).filter(Installation.connector == "gitlab")}


def test_the_consent_saves_a_box_held_installation_on_the_named_projects(
        client, auth, monkeypatch):
    monkeypatch.setattr(settings, "secret_encryption_key", "test-secret-for-gitlab")
    fake = GitLab().install(monkeypatch)
    r = client.post(CONSENT, headers=auth, json={
        "group": "acme", "token": SA_TOKEN,
        "projects": [{"project_id": "p1", "repo_url": "acme/app"}]})
    assert r.status_code == 200, r.text
    assert SA_TOKEN not in r.text
    row = next(v for v in r.json()["shelves"]["forge"]
               if v["connector"] == "gitlab" and v.get("gitlab"))
    assert row["holder"] == "box"
    assert row["gitlab"]["group"] == "acme"
    assert row["gitlab"]["token_fingerprint"] == gitlab.token_fingerprint(SA_TOKEN)
    assert ("GET", "/projects/acme%2Fapp/members/all/77", None) in fake.calls
    with SessionLocal() as db:
        inst = db.get(Installation, row["id"])
        assert [(g.project_id, g.repo_url, g.reach) for g in inst.grants] == [
            ("p1", MEMBER, "reachable")]


def test_the_consent_saves_nothing_when_the_account_is_not_a_member_and_names_the_project(
        client, auth, monkeypatch):
    before = _gitlab_rows()
    GitLab().install(monkeypatch)
    r = client.post(CONSENT, headers=auth, json={
        "group": "acme", "token": SA_TOKEN,
        "projects": [{"project_id": "p1", "repo_url": "acme/app"},
                     {"project_id": "p1", "repo_url": "gitlab.com/acme/secret"}]})
    assert r.status_code == 422, r.text
    assert r.json()["rule_id"] == "installation.gitlab_consent_membership"
    assert NOT_MEMBER in r.json()["detail"] and MEMBER + "'" not in r.json()["detail"]
    assert SA_TOKEN not in r.text
    assert _gitlab_rows() == before
    with SessionLocal() as db:
        assert db.query(GitLabServiceAccount).filter(
            GitLabServiceAccount.installation_id.notin_(before or [""])).count() == 0


@pytest.mark.parametrize("missing", ["group", "projects", "token"])
def test_the_consent_refuses_a_missing_field_naming_it_and_asks_gitlab_nothing(
        client, auth, monkeypatch, missing):
    before = _gitlab_rows()
    fake = GitLab().install(monkeypatch)
    body = {"group": "acme", "token": SA_TOKEN,
            "projects": [{"project_id": "p1", "repo_url": "acme/app"}]}
    body.pop(missing) if missing != "projects" else body.update(projects=[])
    r = client.post(CONSENT, headers=auth, json=body)
    assert r.status_code == 422, r.text
    assert r.json()["rule_id"] == "installation.gitlab_consent_complete"
    assert missing in r.json()["detail"]
    assert SA_TOKEN not in r.text
    assert fake.calls == [] and _gitlab_rows() == before


def test_the_consent_names_every_missing_field_without_echoing_a_token(client, auth, monkeypatch):
    fake = GitLab().install(monkeypatch)
    r = client.post(CONSENT, headers=auth, json={"token": SA_TOKEN})
    assert r.status_code == 422
    assert "group and projects" in r.json()["detail"] and SA_TOKEN not in r.text
    assert fake.calls == []


def test_the_consent_has_no_token_format_check_gitlabs_answer_decides(client, auth, monkeypatch):
    odd = "not-a-glpat-shaped-token"
    GitLab(tokens=(odd,)).install(monkeypatch)
    r = client.post(CONSENT, headers=auth, json={
        "group": "acme", "token": odd, "projects": [{"project_id": "p1", "repo_url": "acme/app"}]})
    assert r.status_code == 200, r.text


def test_the_consent_refuses_a_group_access_token_before_any_membership_check(
        client, auth, monkeypatch):
    before = _gitlab_rows()
    fake = GitLab(users={SA_TOKEN: {"id": 91, "username": "group_1_bot_x", "bot": True}}
                  ).install(monkeypatch)
    r = client.post(CONSENT, headers=auth, json={
        "group": "acme", "token": SA_TOKEN,
        "projects": [{"project_id": "p1", "repo_url": "acme/app"}]})
    assert r.status_code == 422
    assert r.json()["rule_id"] == "installation.gitlab_service_account_only"
    assert [p for _, p, _ in fake.calls] == ["/user"] and _gitlab_rows() == before


def test_the_consent_refuses_a_project_outside_the_group_or_on_another_host(
        client, auth, monkeypatch):
    fake = GitLab().install(monkeypatch)
    for repo in ("other/app", "github.com/acme/app"):
        r = client.post(CONSENT, headers=auth, json={
            "group": "acme", "token": SA_TOKEN,
            "projects": [{"project_id": "p1", "repo_url": repo}]})
        assert r.status_code == 422 and repo in r.json()["detail"], r.text
    assert fake.calls == []


# ---- the holder's token for drains and ci_pull (GRPH-2862) ----------------------------------

def _org_answers(monkeypatch, status: int, body: dict) -> list[tuple[str, str, dict | None]]:
    """The console's token call, answered locally. Returns what was sent."""
    sent: list[tuple[str, str, dict | None]] = []

    def fake_send(db, method, path, *, params=None, json_body=None, transport=None):
        sent.append((method, path, json_body))
        return httpx.Response(status, json=body), ""
    monkeypatch.setattr(sync, "_send", fake_send)
    return sent


def _kept_copy(iid: str) -> None:
    """A service-account token stored on this box for an installation the org holds: the
    copy a box kept after the org became the holder."""
    with SessionLocal() as db:
        db.add(GitLabServiceAccount(
            installation_id=iid, base_url=gitlab.DEFAULT_BASE_URL, group_path="acme",
            account_id="77", account_username="svc_graphban",
            token=secrets.encrypt(SA_TOKEN),
            token_fingerprint=gitlab.token_fingerprint(SA_TOKEN)))
        db.commit()


def test_an_org_mint_answering_token_unavailable_is_not_replaced_with_the_stored_token(
        monkeypatch):
    """Acceptance: the org cannot mint. The box does not mint with the service-account token
    it still has a copy of: the org's refusal is the answer, and GitLab is never called."""
    monkeypatch.setattr(settings, "secret_encryption_key", "test-secret-for-gitlab")
    iid = _gitlab_install(holder="org")
    _kept_copy(iid)
    fake = GitLab().install(monkeypatch)
    sent = _org_answers(monkeypatch, 409, {"detail": "gitlab_token_unavailable",
                                           "holder": "org"})
    with SessionLocal() as db:
        out = sync.forge_token(db, installation_id=iid, repo=MEMBER)
    assert out.status == "refused" and out.reason == "gitlab_token_unavailable"
    assert out.token is None and out.holder == "org"
    assert [p for _, p, _ in sent] == [f"{sync.PATH}/{iid}/token"]
    assert fake.calls == []  # GitLab was not asked with the stored token
    assert _ledger(iid) == []


def test_two_calls_for_one_repository_inside_expires_at_make_one_token_call_to_the_org(
        monkeypatch):
    """Acceptance: the box caches the org's project access token until `expires_at`."""
    monkeypatch.setattr(settings, "secret_encryption_key", "test-secret-for-gitlab")
    iid = _gitlab_install(holder="org")
    expires = (datetime.now(timezone.utc) + timedelta(minutes=50)).isoformat()
    sent = _org_answers(monkeypatch, 200, {"token": MINTED, "expires_at": expires,
                                           "forge": "gitlab"})
    with SessionLocal() as db:
        first = sync.forge_token(db, installation_id=iid, repo=MEMBER)
        second = sync.forge_token(db, installation_id=iid, repo=MEMBER)
        later = sync.forge_token(db, installation_id=iid, repo=MEMBER,
                                 now=datetime.now(timezone.utc) + timedelta(minutes=51))
    assert first.token == second.token == MINTED and second.cached
    assert len(sent) == 2 and later.status == "ok" and not later.cached


def test_a_box_held_installation_whose_token_was_removed_names_this_box_and_asks_no_one(
        monkeypatch):
    iid = _gitlab_install(holder="box")

    def no_console(*a, **k):
        raise AssertionError("the console was asked")
    monkeypatch.setattr(sync, "_send", no_console)
    fake = GitLab().install(monkeypatch)
    with SessionLocal() as db:
        out = sync.forge_token(db, installation_id=iid, repo=MEMBER)
        inst = db.get(Installation, iid)
        assert gitlab.holder_words(db, inst) == "this box"
    assert out.status == "refused" and out.reason == "gitlab_token_missing"
    assert out.holder == "box" and fake.calls == []


def test_gitlab_hosts_are_gitlab_com_and_every_host_named_on_an_installation():
    with SessionLocal() as db:
        inst = svc.save_installation(
            db, connector="gitlab", shelf="forge", holder="org",
            grants=[{"project_id": "p1", "repo_url": "git.example.org/team/svc"}],
            installation_id="ins_g" + uuid.uuid4().hex[:10])
        db.commit()
        assert gitlab.is_gitlab_repo(db, "gitlab.com/acme/app")
        assert gitlab.is_gitlab_repo(db, "git.example.org/team/sub/svc")
        assert not gitlab.is_gitlab_repo(db, "github.com/acme/app")
        assert gitlab.installation_for(db, "p1", "git.example.org/team/svc").id == inst.id


def test_a_pipeline_job_maps_to_a_check_run_judge_reads():
    assert gitlab._job_as_check({"name": "t", "status": "success"})["conclusion"] == "success"
    assert gitlab._job_as_check({"name": "t", "status": "failed"})["conclusion"] == "failure"
    assert gitlab._job_as_check({"name": "t", "status": "failed",
                                 "allow_failure": True})["conclusion"] == "neutral"
    running = gitlab._job_as_check({"name": "t", "status": "running"})
    assert running["status"] == "in_progress" and running["conclusion"] == ""


# ---- reach is per granted project; the label is the group (GRPH-2863) ----------------------

def test_the_account_label_is_the_top_level_group_and_reach_is_per_project_with_a_reason():
    iid = _gitlab_install()
    fake = GitLab(members=("acme/app",))
    _stored(iid, fake)
    with SessionLocal() as db:
        assert db.get(Installation, iid).account_label == "acme"
        view = {p["repo_url"]: p for p in gitlab.account_view(db, iid)["projects"]}
    assert view[MEMBER]["reach"] == "reachable" and view[MEMBER]["reason"] is None
    assert view[NOT_MEMBER]["reach"] == "unreachable"
    assert "not a member of " + NOT_MEMBER in view[NOT_MEMBER]["reason"]


def test_a_granted_project_the_service_account_cannot_see_is_unreachable_and_mints_nothing(
        monkeypatch):
    """Acceptance: a granted project the service account cannot see is `unreachable`."""
    iid = _gitlab_install()
    fake = GitLab(members=("acme/app",))
    _stored(iid, fake)
    fake.install(monkeypatch)
    fake.calls.clear()
    with SessionLocal() as db:
        out = sync.installation_token(db, installation_id=iid, repo=NOT_MEMBER)
    assert out.status == "refused" and out.reason == gitlab.PROJECT_UNREACHABLE
    assert "not a member of " + NOT_MEMBER in out.detail
    # The stored `unreachable` grant is asked again, and nothing is minted on it.
    assert [p for m, p, _ in fake.calls] == ["/projects/acme%2Fsecret/members/all/77"]
    assert _ledger(iid) == []


def test_a_mint_gitlab_refuses_is_checked_with_membership_and_stored_unreachable():
    iid = _gitlab_install()
    fake = GitLab(members=("acme/app", "acme/secret"))
    _stored(iid, fake)
    fake.members.discard("acme/secret")  # removed from the project in GitLab since consent
    with SessionLocal() as db:
        with pytest.raises(gitlab.GitLabError) as e:
            gitlab.mint(db, installation_id=iid, repo_url=NOT_MEMBER, transport=fake.transport)
    assert e.value.code == gitlab.PROJECT_UNREACHABLE
    with SessionLocal() as db:
        reach = {g.repo_url: g.reach for g in db.get(Installation, iid).grants}
    assert reach[NOT_MEMBER] == "unreachable"
    # Added back in GitLab: the next mint asks again and mints.
    fake.members.add("acme/secret")
    with SessionLocal() as db:
        gitlab.mint(db, installation_id=iid, repo_url=NOT_MEMBER, transport=fake.transport)
        assert {g.repo_url: g.reach for g in db.get(Installation, iid).grants}[NOT_MEMBER] \
            == "reachable"
