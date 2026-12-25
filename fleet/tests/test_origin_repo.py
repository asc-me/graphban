"""A checkout whose remote is on cursor.com is Origin: gbfleet never runs gh for it (GRPH-2873).

P136 Origin: a person who sets `repo_url` to `cursor.com` has named Origin as the source of
truth. Whether it is also a GitHub mirror is not decided; with no Origin installation the call
fails before `gh`, naming why.
"""
from __future__ import annotations

import subprocess

import pytest

from gbfleet import propose


@pytest.fixture(autouse=True)
def _fresh_cache():
    propose._origin_remotes.clear()
    yield
    propose._origin_remotes.clear()


def _repo(tmp_path, url):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
    return repo


@pytest.mark.parametrize("url", [
    "https://cursor.com/codebase/app.git",
    "git@cursor.com:codebase/app",
    "ssh://git@cursor.com:22/codebase/app",
    "https://git.cursor.com/codebase/app",
])
def test_an_origin_remote_fails_before_gh_naming_why(tmp_path, monkeypatch, url):
    repo = _repo(tmp_path, url)
    ran = []
    monkeypatch.setattr(propose.subprocess, "run", lambda *a, **k: ran.append(a) or None)
    done = propose._gh(repo, "pr", "list")
    assert ran == []  # no gh, no rate gate, no login probe
    assert done.returncode == 1
    assert done.stderr == propose.ORIGIN_NO_INSTALLATION
    assert "Origin" in done.stderr and "cursor.com" in done.stderr


def test_a_worktree_of_an_origin_repository_is_origin_too(tmp_path):
    repo = _repo(tmp_path, "https://cursor.com/codebase/app")
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
    assert propose.origin_refusal(wt) == propose.ORIGIN_NO_INSTALLATION


@pytest.mark.parametrize("url", [
    "https://github.com/acme/app.git",
    "git@github.com:acme/app",
    "https://notcursor.com/acme/app",
])
def test_a_github_remote_still_reaches_gh(tmp_path, monkeypatch, url):
    repo = _repo(tmp_path, url)
    assert propose.origin_refusal(repo) == ""
    ran = []

    def run(argv, **kwargs):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(propose.subprocess, "run", run)
    from gbfleet import github_rate
    monkeypatch.setattr(github_rate, "gate", lambda *a, **k: None)
    propose._gh(repo, "pr", "list")
    assert ["gh", "pr", "list"] in ran


def test_no_remote_is_not_origin(tmp_path):
    repo = tmp_path / "bare"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert propose.origin_refusal(repo) == ""
    assert propose.origin_refusal(tmp_path / "missing") == ""
