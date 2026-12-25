"""GRPH-2862 (P136 GitLab): gbfleet opens, updates and merges with the holder's token.

A repository whose remote is on GitLab never reaches `gh`. The merge request is opened,
updated and merged through GitLab's API with the token the box hands out on the drain
credential; a missing token names the holder (the box's refusal does) and nothing is tried
in its place.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gbfleet import gitlab_remote
from gbfleet import propose as propose_mod
from gbfleet.client import ObservationRefused

TOKEN = "glpat-project-token-MUST-NOT-LEAK"
HEAD = "a" * 40


def _repo(tmp_path: Path, url: str) -> Path:
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "remote", "add", "origin", url], check=True)
    return main


class _Box:
    """The box's `/api/fleet/gitlab-token`: a grant, or a 422 refusal naming the holder."""

    def __init__(self, *, refusal: str = "", repository: str = "acme/widget",
                 base_url: str = "https://gitlab.com"):
        self.refusal, self.repository, self.base_url = refusal, repository, base_url
        self.asks = 0

    def post_gitlab_token(self, **kw):
        self.asks += 1
        if self.refusal:
            raise ObservationRefused("refused", status=422,
                                     body=json.dumps({"detail": self.refusal}))
        return {"token": TOKEN, "repository": self.repository, "base_url": self.base_url,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=55)).isoformat(),
                "identity": "the GitLab service account on acme (held by the org)",
                "holder": "org", "kind": "gitlab"}


class _GitLab:
    """GitLab behind `glab api`, recorded. `open_mr` is the open MR for the branch. Every
    `subprocess.run` is served here: a `glab` argv is answered, any other one (a `gh` call)
    is recorded in `other` and answered empty."""

    def __init__(self, *, open_mr: dict | None = None, mr_sha: str = HEAD):
        self.open_mr, self.mr_sha = open_mr, mr_sha
        self.calls: list[tuple] = []
        self.other: list[list[str]] = []

    def run(self, argv, *a, input=None, env=None, **kw):
        argv = list(argv)
        if not argv or argv[0] != "/usr/bin/glab":
            self.other.append(argv)
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        method = argv[argv.index("--method") + 1]
        host = argv[argv.index("--hostname") + 1]
        path = argv[argv.index("--method") + 2]
        params = dict(argv[i + 1].split("=", 1) for i, x in enumerate(argv) if x == "--raw-field")
        body = json.loads(input) if input else None
        token = (env or {}).get("GITLAB_TOKEN")
        self.calls.append((method, path, params, body, token, host))

        def answer(obj, code=0):
            return subprocess.CompletedProcess(argv, code, json.dumps(obj), "")
        if token != TOKEN:
            return subprocess.CompletedProcess(argv, 1, "", "glab: 401 Unauthorized")
        base = "projects/acme%2Fwidget/merge_requests"
        if method == "GET" and path == base:
            return answer([self.open_mr] if self.open_mr else [])
        if method == "POST" and path == base:
            return answer({"iid": 3, "web_url": "https://gitlab.com/mr/3"})
        if method == "PUT" and path == f"{base}/3":
            return answer({"iid": 3})
        if method == "PUT" and path == f"{base}/3/merge":
            return answer({"state": "merged", "merge_commit_sha": "c" * 40})
        return subprocess.CompletedProcess(argv, 1, "", "glab: 404 Not Found")

    def gh(self) -> list[list[str]]:
        return [c for c in self.other if c and c[0] == "gh"]

    def install(self, monkeypatch) -> "_GitLab":
        monkeypatch.setattr(subprocess, "run", self.run)
        monkeypatch.setattr(gitlab_remote, "find", lambda: "/usr/bin/glab")
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        return self


def _no_gh(monkeypatch):
    calls: list[list[str]] = []

    def run(argv, *a, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "[]", "")
    monkeypatch.setattr(propose_mod.subprocess, "run", run)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    return calls


def _bind(box):
    gitlab_remote.bind(box, agent_id="GRPH-A1", drain="main", host="box-a")


@pytest.mark.parametrize("url", ["https://gitlab.com/acme/widget.git",
                                 "git@gitlab.com:acme/widget.git"])
def test_a_gitlab_repository_never_invokes_gh(tmp_path, monkeypatch, url):
    repo = _repo(tmp_path, url)
    calls = _no_gh(monkeypatch)
    done = propose_mod._gh(repo, "pr", "list")
    assert done.returncode != 0 and gitlab_remote.GITLAB_REMOTE in done.stderr
    assert not [c for c in calls if c and c[0] == "gh"]


def test_propose_opens_a_draft_merge_request_with_the_holders_token(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    box = _Box()
    _bind(box)
    lab = _GitLab().install(monkeypatch)
    out = propose_mod.propose(repo, "gb/x", "main", title="GRPH-1: t", body="b")
    assert out.ok and out.url == "https://gitlab.com/mr/3", out.reason
    [lookup, create] = lab.calls
    assert lookup[0] == "GET" and lookup[2]["source_branch"] == "gb/x"
    assert create[0] == "POST" and create[3]["source_branch"] == "gb/x"
    assert create[3]["target_branch"] == "main" and create[3]["title"] == "Draft: GRPH-1: t"
    assert {c[4] for c in lab.calls} == {TOKEN} and {c[5] for c in lab.calls} == {"gitlab.com"}
    assert not lab.gh()


def test_propose_updates_the_open_merge_request_instead_of_opening_another(
        tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    _bind(_Box())
    lab = _GitLab(open_mr={"iid": 3, "title": "Draft: old", "web_url": "u"}).install(monkeypatch)
    out = propose_mod.propose(repo, "gb/x", "main", title="new", body="b2")
    assert out.ok
    assert [c[0] for c in lab.calls] == ["GET", "PUT"]
    assert lab.calls[1][3] == {"title": "Draft: new", "description": "b2",
                               "target_branch": "main"}


def test_a_missing_token_names_the_holder_and_does_not_try_gh(tmp_path, monkeypatch):
    """Acceptance (host half): no token from the holder — the refusal is the box's, naming
    the holder and why; no GitLab call, no `gh` call."""
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    _bind(_Box(refusal="no GitLab token from the holder (the org) for gitlab.com/acme/widget: "
                       "gitlab_token_unavailable"))
    lab = _GitLab().install(monkeypatch)
    out = propose_mod.propose(repo, "gb/x", "main", title="t", body="b")
    assert out.skipped and not out.ok
    assert gitlab_remote.TOKEN_MISSING in out.reason
    assert "holder (the org)" in out.reason and "gitlab_token_unavailable" in out.reason
    assert "gh was not tried" in out.reason
    assert lab.calls == [] and not lab.gh()


def test_merge_is_pinned_to_the_reviewed_head_with_suite_green(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    _bind(_Box())
    lab = _GitLab(open_mr={"iid": 3, "sha": HEAD, "state": "opened", "title": "Draft: t",
                           "web_url": "u"}).install(monkeypatch)
    out = propose_mod.merge(repo, "GRPH-1", "gb/x", reviewed=HEAD, green={HEAD},
                            branch="gb/x")
    assert out.ok and out.commit == "c" * 40, out.reason
    merge_call = [c for c in lab.calls if c[1].endswith("/merge")][0]
    assert merge_call[3]["sha"] == HEAD and merge_call[3]["squash"] is True
    assert not lab.gh()


def test_merge_refuses_a_head_that_is_not_the_reviewed_commit(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    _bind(_Box())
    lab = _GitLab(open_mr={"iid": 3, "sha": "b" * 40, "state": "opened",
                           "web_url": "u"}).install(monkeypatch)
    out = propose_mod.merge(repo, "GRPH-1", "gb/x", reviewed=HEAD, green={HEAD},
                            branch="gb/x")
    assert not out.ok and "is not the reviewed commit" in out.reason
    assert not [c for c in lab.calls if c[1].endswith("/merge")]


def test_merge_refuses_a_head_without_suite_green(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    _no_gh(monkeypatch)
    _bind(_Box())
    lab = _GitLab(open_mr={"iid": 3, "sha": HEAD, "state": "opened",
                           "web_url": "u"}).install(monkeypatch)
    out = propose_mod.merge(repo, "GRPH-1", "gb/x", reviewed=HEAD, green=set(),
                            branch="gb/x")
    assert not out.ok and "no suite_green" in out.reason
    assert not [c for c in lab.calls if c[1].endswith("/merge")]


def test_the_grant_is_asked_once_inside_its_expiry(tmp_path):
    box = _Box()
    _bind(box)
    assert gitlab_remote.current() is not None
    assert gitlab_remote.current() is not None
    assert box.asks == 1


def test_a_push_rewrites_only_the_granted_project_with_the_token(tmp_path):
    repo = _repo(tmp_path, "git@gitlab.com:acme/widget.git")
    _bind(_Box())
    env = gitlab_remote.overlay_env({}, repo)
    assert env["GIT_CONFIG_KEY_0"] == (
        f"url.https://oauth2:{TOKEN}@gitlab.com/acme/widget.git.insteadOf")
    assert env["GIT_CONFIG_VALUE_0"] == "git@gitlab.com:acme/widget.git"
    other = _repo(tmp_path / "o", "git@gitlab.com:acme/other.git")
    assert gitlab_remote.overlay_env({}, other) == {}


def test_a_self_hosted_host_the_box_named_is_gitlab(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://git.acme.dev/acme/widget.git")
    assert gitlab_remote.remote(repo) is None  # not known yet: GitHub's rules apply
    _bind(_Box(base_url="https://git.acme.dev"))
    gitlab_remote.current()
    assert gitlab_remote.remote(repo) == ("git.acme.dev", "acme/widget")
    monkeypatch.setenv(gitlab_remote.HOSTS_ENV, "code.example.org")
    assert gitlab_remote.remote(_repo(tmp_path / "e", "https://code.example.org/a/b")) == (
        "code.example.org", "a/b")


def test_a_github_repository_stays_on_gh(tmp_path, monkeypatch):
    from gbfleet import github_rate
    monkeypatch.setattr(github_rate, "gate", lambda *a, **kw: None)
    monkeypatch.setattr(github_rate, "note", lambda *a, **kw: None)
    repo = _repo(tmp_path, "https://github.com/acme/widget.git")
    calls = _no_gh(monkeypatch)
    assert gitlab_remote.refusal(repo) is None
    propose_mod._gh(repo, "pr", "list")
    assert calls and calls[-1][:3] == ["gh", "pr", "list"]


def test_the_token_is_never_in_the_grants_repr():
    box = _Box()
    _bind(box)
    assert TOKEN not in repr(gitlab_remote.current())


def test_no_glab_names_it_and_does_not_fall_back_to_gh(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "https://gitlab.com/acme/widget.git")
    lab = _GitLab().install(monkeypatch)
    monkeypatch.setattr(gitlab_remote, "find", lambda: "")
    _bind(_Box())
    out = propose_mod.propose(repo, "gb/x", "main", title="t", body="b")
    assert not out.ok and "glab" in out.reason and "gh was not tried" in out.reason
    assert lab.calls == [] and not lab.gh()
