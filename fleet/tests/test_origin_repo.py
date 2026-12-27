"""A checkout whose remote is on cursor.com is Origin: gbfleet never runs gh for it (GRPH-2873).

P136 Origin. tests/test_origin_no_gh.py (GRPH-2872) covers the three remote spellings, a
worktree, `propose` and a github.com mirror. These add: an Origin call runs no subprocess at
all (no rate gate, no login probe, no `git`), a host that only ends in cursor.com is not
Origin, and a checkout with no remote is not Origin.
"""
from __future__ import annotations

import subprocess

import pytest

from gbfleet import propose


def _repo(tmp_path, url=None):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    if url:
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
    return repo


@pytest.mark.parametrize("url", [
    "https://cursor.com/codebase/app.git",
    "git@cursor.com:codebase/app",
])
def test_an_origin_remote_fails_before_any_subprocess_naming_why(tmp_path, monkeypatch, url):
    repo = _repo(tmp_path, url)
    ran = []
    monkeypatch.setattr(propose.subprocess, "run", lambda *a, **k: ran.append(a) or None)
    done = propose._gh(repo, "pr", "list")
    assert ran == []  # no gh, no rate gate, no login probe, no git
    assert done.returncode == 1
    assert propose.ORIGIN_NO_INSTALLATION in done.stderr and "cursor.com" in done.stderr


@pytest.mark.parametrize("url", [
    "git@github.com:acme/app",
    "https://notcursor.com/acme/app",
])
def test_a_non_origin_remote_still_reaches_gh(tmp_path, monkeypatch, url):
    repo = _repo(tmp_path, url)
    assert propose.origin_refusal(repo) is None
    ran = []

    def run(argv, **kwargs):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(propose.subprocess, "run", run)
    from gbfleet import github_rate
    monkeypatch.setattr(github_rate, "gate", lambda *a, **k: None)
    monkeypatch.setattr(github_rate, "note", lambda *a, **k: None)
    propose._gh(repo, "pr", "list")
    assert ["gh", "pr", "list"] in ran


def test_a_checkout_with_no_remote_is_not_origin(tmp_path):
    assert propose.origin_refusal(_repo(tmp_path)) is None
