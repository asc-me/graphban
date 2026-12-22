"""GitHub installation tokens on the drain host (GRPH-2632, P134 "Tokens for drain hosts").

The host asks the box, caches the grant, overlays `GH_TOKEN` on every `gh` call and
rewrites a matching github.com remote for pushes. A box with no App, or a repository
the App cannot reach, falls back to the person's login and the start line says why.

Sabotage, each run against this file:
- Drop `github_token.bind` from `until.run`: the wiring test fails.
- Drop `github_token.start_line` from `until.run`: the start-line wiring test fails.
- Drop `env=github_token.env()` from `propose._gh`: the overlay CALL test sees no GH_TOKEN.
- Drop `github_token.overlay_env` from `worktree.git_env`: the push rewrite test fails.
- Make `start_line` say the person's login when a grant is in use: the App identity test fails.
"""
from __future__ import annotations

import inspect
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gbfleet import github_token, propose, worktree as wt_mod
from gbfleet.client import ObservationRefused

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
TOKEN = "ghs_installation_token_for_test"
EXPIRES = NOW + timedelta(hours=1)


class FakeBox:
    """A drain credential's ask, answered locally and recorded."""

    def __init__(self, *, refuse: ObservationRefused | None = None, reply: dict | None = None):
        self.asks: list[dict] = []
        self.refuse = refuse
        self.reply = reply if reply is not None else {
            "token": TOKEN,
            "expires_at": EXPIRES.isoformat().replace("+00:00", "Z"),
            "repository": "acme/widgets",
            "kind": "app",
            "identity": "graphban-drains[bot]",
        }

    def post_github_token(self, **kw):
        self.asks.append(kw)
        if self.refuse is not None:
            raise self.refuse
        return dict(self.reply)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    github_token.reset()
    monkeypatch.setattr(github_token, "wall_now", lambda: NOW)
    yield
    github_token.reset()


def _bind(client, **kw):
    github_token.bind(
        client, agent_id=kw.get("agent_id", "GRPH-A1"),
        drain=kw.get("drain", "main"), scope=kw.get("scope", ""),
        host=kw.get("host", "box-a"), host_id=kw.get("host_id"),
    )


# ---- grant, cache, refresh -----------------------------------------------------------------


def test_a_bound_host_asks_once_and_overlays_gh_token():
    box = FakeBox()
    _bind(box)
    env = github_token.env()
    assert env is not None and env["GH_TOKEN"] == TOKEN
    assert github_token.identity() == "graphban-drains[bot]"
    assert github_token.kind() == "app"
    github_token.env()
    assert len(box.asks) == 1, "a live grant is reused, not re-asked on every call"
    assert box.asks[0]["drain"] == "main" and box.asks[0]["host"] == "box-a"


def test_a_grant_inside_the_refresh_margin_is_asked_again():
    box = FakeBox()
    _bind(box)
    assert github_token.current() is not None
    later = EXPIRES - timedelta(minutes=4)
    github_token._token.current(later)
    assert len(box.asks) == 2, "a grant inside the five-minute margin must be refreshed"


def test_no_app_falls_back_and_the_start_line_says_so():
    box = FakeBox(refuse=ObservationRefused(
        "refused", status=422,
        body=json.dumps({"detail": "no GitHub App is connected to this box — connect one in Settings → GitHub"})))
    _bind(box)
    assert github_token.env() is None
    assert github_token.kind() == "person"
    line = github_token.start_line()
    assert "person's gh login" in line
    assert "no GitHub App is connected" in line


def test_an_unasked_fallback_is_not_a_box_that_said_no():
    github_token.reset()
    line = github_token.start_line()
    assert "person's gh login" in line
    assert "no box connection" in line
    assert github_token._token.asked is False


def test_the_app_start_line_names_the_app_identity():
    _bind(FakeBox())
    line = github_token.start_line()
    assert "graphban-drains[bot]" in line
    assert "App installation token" in line
    assert "acme/widgets" in line


def test_a_client_that_cannot_ask_falls_back_without_raising():
    class Mute:
        pass

    _bind(Mute())
    assert github_token.env() is None
    assert "cannot ask" in github_token.start_line()


# ---- CALL: propose._gh and worktree.git_env ------------------------------------------------


def test_propose_gh_overlays_the_app_token(monkeypatch, tmp_path: Path):
    """CALL. Dropping `env=github_token.env()` from `_gh` leaves the person's login."""
    _bind(FakeBox())
    seen: dict = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(propose.subprocess, "run", fake_run)
    propose._gh(tmp_path, "pr", "list")
    assert seen["argv"][:2] == ["gh", "pr"]
    assert seen["env"] is not None and seen["env"]["GH_TOKEN"] == TOKEN


def test_git_env_rewrites_the_matching_github_remote(monkeypatch, tmp_path: Path):
    """CALL. A token for acme/widgets rewrites that remote over https; another repo is left."""
    _bind(FakeBox())
    monkeypatch.setattr(github_token._token, "_remote_url",
                        lambda cwd: "git@github.com:acme/widgets.git")
    env = wt_mod.git_env(tmp_path)
    assert env is not None
    count = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    keys = [env.get(f"GIT_CONFIG_KEY_{i}") for i in range(count)]
    values = [env.get(f"GIT_CONFIG_VALUE_{i}") for i in range(count)]
    assert any(k and k.startswith("url.https://x-access-token:") and k.endswith(".insteadOf")
               for k in keys)
    assert "git@github.com:acme/widgets.git" in values
    assert TOKEN in "".join(k or "" for k in keys)


def test_git_env_does_not_rewrite_a_different_repository(monkeypatch, tmp_path: Path):
    _bind(FakeBox())
    monkeypatch.setattr(github_token._token, "_remote_url",
                        lambda cwd: "git@github.com:acme/other.git")
    env = wt_mod.git_env(tmp_path)
    blob = json.dumps(env or {})
    assert TOKEN not in blob


# ---- wiring --------------------------------------------------------------------------------


def _code(fn) -> str:
    return "\n".join(ln for ln in inspect.getsource(fn).splitlines()
                     if not ln.strip().startswith("#"))


def test_until_run_binds_the_token_and_prints_the_start_line():
    from gbfleet import until as until_mod

    src = _code(until_mod.run)
    assert "github_token.bind(" in src
    assert "github_token.start_line(" in src
    bind_at = src.index("github_token.bind(")
    push_at = src.index("push_preflight(")
    assert bind_at < push_at, "the token must be bound before the push probe"


def test_propose_gh_source_overlays_the_token():
    src = _code(propose._gh)
    assert "github_token.env()" in src


def test_git_env_source_overlays_the_token():
    src = _code(wt_mod.git_env)
    assert "github_token.overlay_env(" in src
