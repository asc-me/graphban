"""GRPH-2872 (P136 Origin): a repository on cursor.com never reaches `gh`.

The remote names the source of truth. `cursor.com/…` is Origin: with no Origin
installation every forge call fails before `gh`. A GitHub mirror whose remote is
still github.com stays on `gh`.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import propose as propose_mod


def _repo(tmp_path: Path, url: str, *, worktree: bool = False) -> Path:
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "remote", "add", "origin", url], check=True)
    if not worktree:
        return main
    subprocess.run(["git", "-C", str(main), "-c", "user.email=a@b", "-c", "user.name=a",
                    "commit", "-q", "--allow-empty", "-m", "seed"], check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)], check=True)
    return wt


def _record(monkeypatch):
    calls: list[list[str]] = []

    def run(argv, *a, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(propose_mod.subprocess, "run", run)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    return calls


@pytest.mark.parametrize("url", [
    "https://cursor.com/codebase/widget",
    "git@cursor.com:codebase/widget.git",
    "ssh://git@cursor.com:22/codebase/widget",
])
@pytest.mark.parametrize("worktree", [False, True])
def test_an_origin_repository_never_invokes_gh(tmp_path, monkeypatch, url, worktree):
    repo = _repo(tmp_path, url, worktree=worktree)
    calls = _record(monkeypatch)
    done = propose_mod._gh(repo, "pr", "list")
    assert done.returncode != 0
    assert propose_mod.ORIGIN_NO_INSTALLATION in done.stderr
    out = propose_mod.propose(repo, "gb/x", "main", title="t", body="b")
    assert out.skipped and not out.ok
    assert propose_mod.ORIGIN_NO_INSTALLATION in out.reason
    assert not [c for c in calls if c and c[0] == "gh"]


def test_an_origin_repository_is_refused_even_without_gh_installed(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://cursor.com/codebase/widget")
    monkeypatch.setattr(propose_mod, "find", lambda: "")
    out = propose_mod.propose(repo, "gb/x", "main", title="t", body="b")
    assert propose_mod.ORIGIN_NO_INSTALLATION in out.reason


def test_a_github_mirror_stays_on_gh(tmp_path, monkeypatch):
    from gbfleet import github_rate
    monkeypatch.setattr(github_rate, "gate", lambda *a, **kw: None)
    monkeypatch.setattr(github_rate, "note", lambda *a, **kw: None)
    repo = _repo(tmp_path, "https://github.com/acme/widget.git")
    calls = _record(monkeypatch)
    assert propose_mod.origin_refusal(repo) is None
    assert propose_mod.remote_host(repo) == "github.com"
    propose_mod._gh(repo, "pr", "list")
    assert calls and calls[-1][:3] == ["gh", "pr", "list"]


def test_no_repository_is_not_origin(tmp_path):
    assert propose_mod.remote_host(tmp_path) == ""
    assert propose_mod.origin_refusal(tmp_path) is None
