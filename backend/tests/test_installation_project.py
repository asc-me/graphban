"""GRPH-2851 (GRPH-P136 "The installation"): an installation replaces the per-project
account-and-repo connection.

- A project whose only GitHub data is `github_connected` / `github_account` / `github_repo`
  shows no GitHub installation, and nothing that reads "is GitHub connected" treats it so.
- Jira, Trello and Slack are not installable here, and the shelf still accepts `destination`.
"""
import pytest

from app.db import SessionLocal
from app.services import platform as platform_svc
from app.services import projects as projects_svc

PID = "core"


@pytest.fixture()
def db(client):
    s = SessionLocal()
    yield s
    s.close()


def _legacy_only(db, project_id=PID):
    cfg = platform_svc.get_config(db, project_id)
    cfg.github_connected, cfg.github_account, cfg.github_repo = True, "acme", "acme/app"
    cfg.github_scope = "repo · read/write"
    db.commit()


def _project_rows(client, auth, project_id=PID):
    r = client.get(f"/api/platform/installations?project_id={project_id}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["installations"]


def test_account_string_only_project_shows_no_github_installation(client, auth, db):
    _legacy_only(db)
    assert _project_rows(client, auth) == []
    assert projects_svc.project_installations(db, PID, connector="github") == []
    assert projects_svc.project_repo_slug(db, PID, "github") is None
    # The issue mirror does not claim a connection the project does not have.
    r = client.post(f"/api/platform/github/create-issue?project_id={PID}",
                    json={"title": "x", "body": "y", "type": "bug"}, headers=auth).json()
    assert "acme/app" not in r["detail"]
    assert "No GitHub installation" in r["detail"]


def test_a_granted_github_installation_is_listed_on_its_project_only(client, auth, db):
    _legacy_only(db)
    inst = projects_svc.save_installation(
        db, connector="github", shelf="forge", account_label="acme",
        grants=[{"project_id": PID, "repo_url": "https://github.com/Acme/Rocket.git"}])
    db.commit()
    rows = _project_rows(client, auth)
    assert [r["id"] for r in rows] == [inst.id]
    assert rows[0]["connector"] == "github" and rows[0]["shelf"] == "forge"
    # repo_url stays the name of the repository — the grant's, not the old account string.
    assert projects_svc.project_repo_slug(db, PID, "github") == "acme/rocket"
    r = client.post(f"/api/platform/github/create-issue?project_id={PID}",
                    json={"title": "x", "body": "y", "type": "bug"}, headers=auth).json()
    assert r["detail"] == "Would open an issue in acme/rocket"
    other = projects_svc.project_installations(db, "some-other-project")
    assert other == []


def test_the_old_connect_routes_are_gone(client, auth):
    for path in ("/api/platform/github/connect", "/api/platform/github/disconnect"):
        r = client.post(path, json={"account": "acme", "repo": "acme/app"}, headers=auth)
        assert r.status_code in (404, 405), (path, r.status_code)
    assert not hasattr(platform_svc, "connect_github")
    assert not hasattr(platform_svc, "disconnect_github")


@pytest.mark.parametrize("connector", ["jira", "trello", "slack"])
def test_jira_trello_slack_are_not_installed(client, auth, db, connector):
    r = client.post("/api/settings/installations",
                    json={"connector": connector, "shelf": "destination"}, headers=auth)
    assert r.status_code == 422 and connector in r.text
    page = client.get("/api/settings/installations", headers=auth).json()
    listed = [i["connector"] for rows in page["shelves"].values() for i in rows]
    listed += [i["connector"] for i in page["other"]]
    assert connector not in listed


def test_the_shelf_still_accepts_destination(client, auth):
    r = client.post("/api/settings/installations",
                    json={"connector": "linear", "shelf": "destination"}, headers=auth)
    assert r.status_code == 200, r.text
    page = r.json()
    assert "destination" in page["shelves"]
    assert [i["connector"] for i in page["shelves"]["destination"]] == ["linear"]


def test_project_installations_needs_read_access(client, auth):
    r = client.get("/api/platform/installations?project_id=no-such-project", headers=auth)
    assert r.status_code in (403, 404)
