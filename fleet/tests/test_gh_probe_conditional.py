"""GRPH-3409: the "can gh read PRs" probe sends If-None-Match and a 304 is free.

Sabotage: drop the `-H If-None-Match` argv, or key the stored ETag without the login,
and the tests below fail.
"""
from __future__ import annotations

import subprocess

import pytest

from gbfleet import github_budget, github_etags, github_rate, worktree as wt

URL = "repos/{owner}/{repo}/pulls?per_page=1"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    github_budget.reset()
    monkeypatch.setattr(github_etags, "root", lambda: tmp_path / "reads")
    monkeypatch.setattr(github_etags, "_remote", lambda _r: "git@github.com:o/r.git")
    monkeypatch.setattr(wt, "remote_for", lambda _r: "origin")
    monkeypatch.setenv("GH_TOKEN", "token-one")
    monkeypatch.setattr(github_rate, "gate", lambda *a, **k: None)
    yield
    github_budget.reset()


def _run(monkeypatch, replies):
    calls: list[list[str]] = []

    def run(argv, **_kw):
        calls.append(list(argv))
        return replies.pop(0)

    monkeypatch.setattr(wt.subprocess, "run", run)
    return calls


def _ok(etag='"abc"'):
    return subprocess.CompletedProcess(["gh"], 0, f'HTTP/2.0 200 OK\r\nEtag: {etag}\r\n\r\n[]', "")


def _304():
    return subprocess.CompletedProcess(["gh"], 1, "HTTP/2.0 304 Not Modified\r\n\r\n", "gh: HTTP 304")


def test_second_probe_sends_if_none_match_and_is_free(monkeypatch, tmp_path):
    calls = _run(monkeypatch, [_ok(), _304()])
    assert wt.gh_can_read_prs(tmp_path) is True
    assert "If-None-Match" not in " ".join(calls[0])
    github_budget.begin_cycle()
    assert wt.gh_can_read_prs(tmp_path) is True
    assert ["-H", 'If-None-Match: "abc"'] == calls[1][3:5]
    assert github_budget._free == 1


def test_other_answers_are_unchanged_with_a_stored_etag(monkeypatch, tmp_path):
    for done, want in [
        (subprocess.CompletedProcess(["gh"], 1, "", "gh auth login"), False),
        (subprocess.CompletedProcess(["gh"], 1, "", "HTTP 401: Bad credentials"), None),
        (subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403: Forbidden"), False),
        (subprocess.CompletedProcess(["gh"], 1, "", "HTTP 404: Not Found"), False),
        (subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403: API rate limit exceeded"), None),
    ]:
        github_etags.save(tmp_path, "probe:pulls", {"etag": '"abc"'})
        _run(monkeypatch, [done])
        assert wt.gh_can_read_prs(tmp_path) is want, done.stderr
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert wt.gh_can_read_prs(tmp_path) is None


def test_no_credential_asks_nothing(monkeypatch, tmp_path):
    from gbfleet import github_token
    monkeypatch.setattr(github_token, "gh_refusal", lambda: "no token")
    calls = _run(monkeypatch, [])
    assert wt.gh_can_read_prs(tmp_path) is False and calls == []


def test_a_stored_etag_is_not_used_after_the_login_changes(monkeypatch, tmp_path):
    _run(monkeypatch, [_ok()])
    assert wt.gh_can_read_prs(tmp_path) is True
    monkeypatch.setenv("GH_TOKEN", "token-two")
    calls = _run(monkeypatch, [_ok('"zzz"')])
    assert wt.gh_can_read_prs(tmp_path) is True
    assert "If-None-Match" not in " ".join(calls[0])
