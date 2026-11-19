"""A PR create that hits the GitHub rate limit is retried, not forgotten (GRPH-1730)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import propose as propose_mod
from gbfleet import until

REPO = Path("/tmp")
LIMIT = "GraphQL: API rate limit already exceeded for user ID 1"


def _cp(code, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


def _fake_gh(monkeypatch, *, graphql_fails=1, rest_ok=True):
    calls = []

    def gh(repo, *args, **kw):
        calls.append(args)
        if args[:2] == ("pr", "create"):
            graphql_fails_left = graphql_fails - sum(1 for c in calls if c[:2] == ("pr", "create")) + 1
            if graphql_fails_left > 0:
                return _cp(1, err=LIMIT)
            return _cp(0, out="https://github.com/o/r/pull/9\n")
        if args[0] == "api":
            return _cp(0, out="https://github.com/o/r/pull/10\n") if rest_ok else _cp(1, err=LIMIT)
        return _cp(1, err="no pull requests found")

    monkeypatch.setattr(propose_mod, "_gh", gh)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "existing_any", lambda *a: None)
    monkeypatch.setattr(propose_mod, "existing", lambda *a: "")
    monkeypatch.setattr(propose_mod, "close_item_prs", lambda *a, **k: ())
    return calls


def _go():
    return propose_mod.propose(REPO, "gb/x", "origin/main", title="t", body="b")


def test_rate_limited_create_falls_back_to_rest(monkeypatch):
    calls = _fake_gh(monkeypatch, graphql_fails=1)
    got = _go()
    assert got.ok and got.url.endswith("/pull/10")
    assert any(c[0] == "api" and "repos/{owner}/{repo}/pulls" in c for c in calls)


def test_non_transient_failure_does_not_use_rest(monkeypatch):
    calls = _fake_gh(monkeypatch)
    monkeypatch.setattr(propose_mod, "_gh", lambda repo, *a, **k: (
        calls.append(a) or _cp(1, err="a pull request already exists")))
    got = _go()
    assert not got.ok and not any(c[0] == "api" for c in calls)


def test_failed_create_is_retried_on_a_later_cycle(monkeypatch):
    _fake_gh(monkeypatch, rest_ok=False)
    assert not _go().ok  # both GraphQL and REST limited: reported, not raised
    _fake_gh(monkeypatch, rest_ok=True)
    assert _go().ok  # the next cycle opens it


def test_review_row_without_pr_gets_pr_before_reviewer(monkeypatch):
    _fake_gh(monkeypatch)
    monkeypatch.setattr(propose_mod, "view", lambda repo, sel: (None, "no PR"))
    monkeypatch.setattr(propose_mod, "title_subject", lambda *a: "subj")
    row = {"id": "GRPH-1", "branch": "gb/x"}
    ready, waiting = until._pr_opened([row], REPO, "origin/main", set())
    assert ready == [row] and not waiting


def test_row_whose_only_refusal_is_pr_missing_waits_not_spawns(monkeypatch):
    _fake_gh(monkeypatch, rest_ok=False)
    monkeypatch.setattr(propose_mod, "view", lambda repo, sel: (None, "no PR"))
    monkeypatch.setattr(propose_mod, "title_subject", lambda *a: "subj")
    row = {"id": "GRPH-1", "branch": "gb/x"}
    ready, waiting = until._pr_opened([row], REPO, "origin/main", set())
    assert waiting == [row] and not ready


def test_row_with_a_pr_is_untouched(monkeypatch):
    calls = _fake_gh(monkeypatch)
    monkeypatch.setattr(propose_mod, "view", lambda repo, sel: ({"url": "u"}, ""))
    row = {"id": "GRPH-1", "branch": "gb/x"}
    ready, waiting = until._pr_opened([row], REPO, "origin/main", set())
    assert ready == [row] and not waiting and not calls
