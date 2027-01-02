"""Connected repositories (GRPH-2692): a setup / adopt report names the checkout it wired, and
the project page lists per repository the machines that reported it."""


def _report(client, auth, machine_id="m-1", label="laptop", project="core", repo=None):
    body = {"machine_id": machine_id, "label": label, "project": project,
            "lines": [{"status": "PASS", "name": "server"}]}
    if repo is not None:
        body["repo"] = repo
    return client.post("/api/machines/report", json=body, headers=auth)


def _set_repos(client, auth, repos, project="core"):
    r = client.patch(f"/api/projects/{project}", json={"repos": repos}, headers=auth)
    assert r.status_code == 200, r.text


def _repos(client, auth, project="core"):
    r = client.get(f"/api/machines/repos?project_id={project}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_an_adopt_report_stores_and_returns_the_repo_path_and_normalized_remote(client, auth):
    r = _report(client, auth, repo={"path": "/work/api", "remote": "git@github.com:Acme/API.git"})
    assert r.status_code == 200, r.text
    entry = r.json()["projects"]["core"]["repos"]["github.com/acme/api"]
    assert entry["path"] == "/work/api" and entry["remote"] == "github.com/acme/api" and entry["at"]
    listed = client.get("/api/machines", headers=auth).json()[0]["projects"]["core"]["repos"]
    assert list(listed) == ["github.com/acme/api"]


def test_a_doctor_report_without_a_repo_keeps_the_repos_already_recorded(client, auth):
    _report(client, auth, repo={"path": "/work/api", "remote": "github.com/acme/api"})
    r = _report(client, auth)  # `gban doctor`: no repo
    assert list(r.json()["projects"]["core"]["repos"]) == ["github.com/acme/api"]


def test_a_second_repo_on_the_same_machine_adds_rather_than_replaces(client, auth):
    _report(client, auth, repo={"path": "/work/api", "remote": "github.com/acme/api"})
    r = _report(client, auth, repo={"path": "/work/web", "remote": "github.com/acme/web"})
    assert sorted(r.json()["projects"]["core"]["repos"]) == ["github.com/acme/api", "github.com/acme/web"]


def test_project_repos_lists_machines_per_repo_and_not_connected_with_the_command(client, auth):
    _set_repos(client, auth, ["github.com/acme/api", "github.com/acme/web"])
    _report(client, auth, machine_id="m-1", label="laptop",
            repo={"path": "/work/api", "remote": "https://github.com/acme/api.git"})
    _report(client, auth, machine_id="m-2", label="desk",
            repo={"path": "/src/api", "remote": "github.com/acme/api"})
    got = _repos(client, auth)
    assert got["command"] == "gban adopt --project core"
    api, web = got["repos"]
    assert api["repo"] == "github.com/acme/api" and api["listed"] and api["connected"]
    assert api["command"] == ""
    assert sorted((m["machine"], m["path"]) for m in api["machines"]) == [
        ("desk", "/src/api"), ("laptop", "/work/api")]
    assert api["machines"][0]["at"] >= api["machines"][1]["at"]  # freshest first
    assert web == {"repo": "github.com/acme/web", "listed": True, "connected": False,
                   "machines": [], "command": "gban adopt --project core"}


def test_a_reported_repo_not_on_the_list_still_shows_unlisted(client, auth):
    _set_repos(client, auth, ["github.com/acme/api"])
    _report(client, auth, repo={"path": "/work/other", "remote": "github.com/acme/other"})
    _report(client, auth, machine_id="m-2", repo={"path": "/work/scratch", "remote": ""})
    rows = _repos(client, auth)["repos"]
    assert [(r["repo"], r["listed"], r["connected"]) for r in rows] == [
        ("github.com/acme/api", True, False), ("github.com/acme/other", False, True),
        ("", False, True)]
    assert rows[2]["machines"][0]["path"] == "/work/scratch"


def test_a_report_for_another_project_does_not_connect_this_one(client, auth):
    _set_repos(client, auth, ["github.com/acme/api"])
    _report(client, auth, project="", repo={"path": "/work/api", "remote": "github.com/acme/api"})
    assert _repos(client, auth)["repos"][0]["connected"] is False


def test_project_repos_refuses_a_project_you_cannot_read(client, auth):
    r = client.get("/api/machines/repos?project_id=no-such-project", headers=auth)
    assert r.status_code in (403, 404)
