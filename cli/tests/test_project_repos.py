"""GRPH-2689: a project owns several repositories; a checkout of any of them resolves to it.
The `gban adopt --project P` half lives in test_adopt.py, next to the fixture it needs."""
from __future__ import annotations

from pathlib import Path

import subprocess

from gban import setup as setup_mod


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


class _Listing:
    def __init__(self, rows):
        self.rows = rows

    def call(self, method, path, body=None):
        assert (method, path) == ("GET", "/api/projects"), (method, path)
        return self.rows


def _checkout(tmp_path: Path, name: str, remote: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", remote)
    return repo


def test_resolve_project_matches_the_second_listed_repository(tmp_path):
    """Sabotage: match only `repo_url` (the first entry) in `resolve_project` and the `api`
    checkout of a web+api project resolves to nothing — this fails."""
    repo = _checkout(tmp_path, "api-checkout", "git@github.com:Acme/API.git")
    client = _Listing([
        {"id": "other", "name": "Other", "repo_url": "github.com/acme/else",
         "repos": ["github.com/acme/else"]},
        {"id": "shop", "name": "Shop", "repo_url": "github.com/acme/web",
         "repos": ["github.com/acme/web", "github.com/acme/api"]},
    ])
    project, how = setup_mod.resolve_project(client, repo)
    assert project == "shop"
    assert "github.com/acme/api" in how


def test_an_older_server_without_the_list_still_matches_repo_url(tmp_path):
    repo = _checkout(tmp_path, "x", "https://github.com/acme/web")
    client = _Listing([{"id": "shop", "name": "Shop", "repo_url": "github.com/acme/web"}])
    assert setup_mod.resolve_project(client, repo)[0] == "shop"


def test_project_repos_puts_repo_url_first_and_dedupes():
    assert setup_mod.project_repos({"repo_url": "a/b/c", "repos": ["a/b/d", "a/b/c"]}) \
        == ["a/b/d", "a/b/c"]
    assert setup_mod.project_repos({"repo_url": "a/b/c"}) == ["a/b/c"]
    assert setup_mod.project_repos({"repo_url": None, "repos": None}) == []
