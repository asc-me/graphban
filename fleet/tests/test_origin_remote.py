"""GRPH-2871: a `cursor.com` remote is Cursor Origin — gbfleet never runs `gh` for it."""
from __future__ import annotations

import subprocess

from gbfleet import propose, until_review


def _repo(tmp_path, url: str):
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
    return repo


def _no_gh(monkeypatch):
    calls = []
    real = subprocess.run

    def run(argv, *a, **kw):
        calls.append(list(argv))
        if argv and argv[0] == "gh":
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        return real(argv, *a, **kw)

    monkeypatch.setattr(propose.subprocess, "run", run)
    return calls


def test_a_cursor_remote_never_invokes_gh_and_names_origin(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://cursor.com/codebase/acme/app.git")
    calls = _no_gh(monkeypatch)
    done = propose._gh(repo, "pr", "list", "--json", "number")
    assert [c for c in calls if c and c[0] == "gh"] == []
    assert done.returncode == 1
    assert "hosted on Cursor Origin" in done.stderr
    assert "cursor.com/codebase/acme/app" in done.stderr


def test_a_worktree_of_a_cursor_remote_is_origin_too(tmp_path):
    repo = _repo(tmp_path, "git@cursor.com:codebase/acme/app.git")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"],
                   check=True, env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                                    "PATH": "/usr/bin:/bin"})
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
    assert propose.origin_hosted(wt) == "cursor.com/codebase/acme/app"


def test_a_github_remote_is_not_origin_and_still_reaches_gh(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://github.com/acme/app.git")
    assert propose.origin_hosted(repo) == ""
    calls = _no_gh(monkeypatch)
    propose._gh(repo, "pr", "list")
    assert any(c and c[0] == "gh" for c in calls)


def test_github_rollup_does_not_decide_ci_for_a_cursor_head(tmp_path):
    repo = _repo(tmp_path, "https://cursor.com/codebase/acme/app")
    state, detail = until_review.ledger_ci({"id": "X-1", "evidence": []}, "a" * 40, repo=repo)
    assert state == "waiting"
    assert "Cursor Origin" in detail
    (tmp_path / "g").mkdir()
    plain = _repo(tmp_path / "g", "https://github.com/acme/app")
    assert until_review.ledger_ci({"id": "X-1", "evidence": []}, "a" * 40, repo=plain) == ("", "")
