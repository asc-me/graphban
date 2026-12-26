"""The drain host's ask for an installation token (GRPH-2632).

`Graphban.post_github_token` is the host half of `POST /api/fleet/github-token`. The
grant, cache and overlay live in `test_github_token.py`; this file pins the client
call the drain actually makes.
"""
from __future__ import annotations

import json

import httpx
import pytest

from gbfleet.client import GITHUB_TOKEN_PATH, Graphban, ObservationRefused


def _server(handler) -> Graphban:
    return Graphban(base_url="http://box", api_key="k",
                    transport=httpx.MockTransport(handler))


def test_post_github_token_posts_the_drain_credential_ask():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        seen["key"] = request.headers.get("X-API-Key")
        return httpx.Response(200, json={
            "token": "ghs_x", "expires_at": "2026-12-22T16:00:00Z",
            "repository": "acme/widgets", "kind": "app",
            "identity": "graphban-drains[bot]"})

    client = _server(handler)
    got = client.post_github_token(agent_id="GRPH-A1", drain="main", host="box-a",
                                   host_id="a" * 16)
    assert seen["path"] == GITHUB_TOKEN_PATH
    assert seen["key"] == "k"
    assert seen["body"]["agent_id"] == "GRPH-A1"
    assert seen["body"]["drain"] == "main"
    assert seen["body"]["host"] == "box-a"
    assert got["token"] == "ghs_x" and got["identity"] == "graphban-drains[bot]"


def test_a_422_from_the_box_is_observation_refused_with_the_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "no GitHub App is connected to this box"})

    client = _server(handler)
    with pytest.raises(ObservationRefused) as caught:
        client.post_github_token(agent_id="GRPH-A1", drain="main", host="box-a")
    assert caught.value.status == 422
    assert "no GitHub App is connected" in (caught.value.body or "")


# ---- GRPH-2875: the start line names the connector and the holder ---------------------------
#
# Sabotage: drop `holder {grant.holder ...}` from `github_token.TokenGrant`'s start line, or
# `connector gitlab, holder {holder}` from `gitlab_remote`'s, and the org tests below fail.

from datetime import datetime, timedelta, timezone  # noqa: E402

from gbfleet import github_token, gitlab_remote  # noqa: E402

_NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
_EXPIRES = (_NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z")


class _Box:
    def __init__(self, reply: dict):
        self.reply = reply

    def post_github_token(self, **kw):
        return dict(self.reply)

    def post_gitlab_token(self, **kw):
        return dict(self.reply)


@pytest.fixture
def _clock(monkeypatch):
    github_token.reset()
    gitlab_remote.reset()
    monkeypatch.setattr(github_token, "wall_now", lambda: _NOW)
    monkeypatch.setattr(gitlab_remote, "wall_now", lambda: _NOW)
    yield
    github_token.reset()
    gitlab_remote.reset()


def _ask(mod, reply):
    mod.bind(_Box(reply), agent_id="GRPH-A1", drain="main", host="box-a")
    return mod.start_line()


def test_a_drain_that_used_an_org_github_token_names_the_org_as_the_holder(_clock):
    """Acceptance: the start line of a drain that used an org token names the org."""
    line = _ask(github_token, {
        "token": "ghs_org", "expires_at": _EXPIRES, "repository": "acme/widgets",
        "kind": "app", "connector": "github", "holder": "org",
        "identity": "the GitHub App installation on acme (held by the org)"})
    assert "connector github" in line
    assert "holder the org" in line
    assert "acme/widgets" in line


def test_a_box_minted_github_token_names_the_box_as_the_holder(_clock):
    line = _ask(github_token, {
        "token": "ghs_box", "expires_at": _EXPIRES, "repository": "acme/widgets",
        "kind": "app", "holder": "box", "identity": "graphban-drains[bot]"})
    assert "holder the box" in line and "holder the org" not in line
    assert "connector github" in line, "an older box that omits `connector` is still GitHub"


def test_a_drain_that_used_an_org_gitlab_token_names_the_org_as_the_holder(_clock):
    line = _ask(gitlab_remote, {
        "token": "glpat_org", "expires_at": _EXPIRES, "repository": "acme/widgets",
        "base_url": "https://gitlab.com", "kind": "gitlab", "connector": "gitlab",
        "holder": "org", "identity": "the GitLab service account on acme (held by the org)"})
    assert "connector gitlab" in line
    assert "holder the org" in line


# ---- GRPH-2878, P136 "Drains and CI": the drain's pull request opens on the holder's token ----

_BOX_TOKEN = "ghs_the_holders_installation_token"


def test_the_drains_pull_request_opens_with_the_holders_token(_clock, monkeypatch, tmp_path):
    """Acceptance: the drain's pull-request path asks the holder for its token and the PR
    opens on it. This host has no gh login of its own — like GitHub, the fake `gh` answers
    only a process that carries the holder's token — so dropping the token call from that
    path (`github_token.env()` in `propose._gh`, or `github_token.bind` before it) leaves the
    pull request unopened and this test red."""
    import subprocess

    from gbfleet import propose

    github_token.bind(_Box({
        "token": _BOX_TOKEN, "expires_at": _EXPIRES, "repository": "acme/widgets",
        "kind": "app", "connector": "github", "holder": "org",
        "identity": "the GitHub App installation on acme (held by the org)"}),
        agent_id="GRPH-A1", drain="main", host="box-a")
    url = "https://github.com/acme/widgets/pull/42"
    created: list[list[str]] = []

    def fake_run(argv, **kw):
        argv = list(argv)
        if argv[:1] != ["gh"]:
            return subprocess.CompletedProcess(argv, 1, "", "")
        env = kw.get("env") or {}
        if env.get("GH_TOKEN") != _BOX_TOKEN:
            return subprocess.CompletedProcess(
                argv, 4, "", "To get started with GitHub CLI, please run:  gh auth login\n")
        if argv[1:3] == ["pr", "create"]:
            created.append(argv)
            return subprocess.CompletedProcess(argv, 0, url + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    out = propose.propose(tmp_path, "gb/feature", "origin/main", title="t", body="b")

    assert out.ok and out.url == url, out.reason
    assert len(created) == 1
