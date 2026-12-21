"""GRPH-2688: `gbfleet mcp` with no --repo/--project resolves both from the directory.

The global harness entry (Grok, Codex) names neither, so one entry serves every adopted
repository at once. The project is the one whose repository the checkout around cwd is —
remote first, then the directory name — and a directory that resolves to none, or to several,
is refused exactly as `gban setup` refuses it: exit 2, named, never guessed.
"""
from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from gbfleet import cli, mcp


class FakeGB:
    """Answers `list_projects` and `get_context` from a table; records who was built how."""
    projects: list[dict] = []
    built: list[dict] = []

    def __init__(self, base_url, api_key, allowed=None, project_id="", **_kw):
        FakeGB.built.append({"allowed": allowed, "project_id": project_id})
        self.allowed = allowed

    def call(self, tool, /, **arguments):
        assert tool in self.allowed, tool
        if tool == "list_projects":
            return {"results": [{"id": p["id"], "name": p["name"]} for p in FakeGB.projects]}
        if tool == "get_context":
            pid = arguments.get("project_id")
            row = next(p for p in FakeGB.projects if p["id"] == pid)
            return {"project_id": pid, "repo_url": row.get("repo_url")}
        raise AssertionError(tool)

    def close(self):
        pass


def _args(**overrides) -> argparse.Namespace:
    base = dict(repo="", server="http://gb.invalid", project="", workspace=None, tier=[],
                matrix="", max_workers=4, child_wall_clock=3600.0, mcp_server=[], allow=[],
                deny=[])
    base.update(overrides)
    return argparse.Namespace(**base)


def _remote(repo: Path, url: str) -> None:
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)


@pytest.fixture()
def fake(monkeypatch):
    FakeGB.projects, FakeGB.built = [], []
    monkeypatch.setattr(cli, "Graphban", FakeGB)
    monkeypatch.setenv(cli.API_KEY_ENV, "gb_sk_test_key")
    return FakeGB


def _serve_until_hold(args) -> int | None:
    """Run `_serve_stdio` up to the repository lock, which is past resolution."""
    with patch("gbfleet.cli.hold") as held:
        held.side_effect = RuntimeError("stop here")
        try:
            return cli._serve_stdio(args)
        except RuntimeError as exc:
            assert "stop here" in str(exc)
            return None


def test_no_repo_no_project_resolves_both_from_cwd_by_remote(git_repo, fake, monkeypatch, capsys):
    """THE ACCEPTANCE. Standing in project B's checkout with no flags, the served client is
    scoped to B — although A is listed first and the directory is named neither.

    Sabotage: drop the resolution in `_serve_stdio` (serve with `project_id=args.project`)
    and the serving client is built with project "" — this fails."""
    _remote(git_repo, "git@github.com:acme/api.git")
    fake.projects = [{"id": "alpha", "name": "Alpha", "repo_url": "github.com/acme/web"},
                     {"id": "beta", "name": "Beta", "repo_url": "https://github.com/acme/api"}]
    monkeypatch.chdir(git_repo)
    assert _serve_until_hold(_args()) is None
    serving = [b for b in fake.built if b["allowed"] == cli.SPAWN_READS]
    assert serving and serving[-1]["project_id"] == "beta"
    err = capsys.readouterr().err
    assert "project beta" in err and "from this directory" in err


def test_the_directory_name_resolves_when_no_remote_matches(git_repo, fake, monkeypatch):
    fake.projects = [{"id": "repo", "name": "Repo", "repo_url": None},
                     {"id": "other", "name": "Other", "repo_url": None}]
    monkeypatch.chdir(git_repo)  # the fixture's checkout is named "repo"
    assert _serve_until_hold(_args()) is None
    assert [b for b in fake.built if b["allowed"] == cli.SPAWN_READS][-1]["project_id"] == "repo"


def test_an_unresolved_directory_is_refused_and_nothing_is_served(git_repo, fake, monkeypatch, capsys):
    fake.projects = [{"id": "alpha", "name": "Alpha", "repo_url": "github.com/acme/web"}]
    monkeypatch.chdir(git_repo)
    with patch("gbfleet.cli.hold") as held:
        assert cli._serve_stdio(_args()) == 2
        held.assert_not_called()
    err = capsys.readouterr().err
    assert "unable to resolve a project" in err and "alpha" in err and "--project" in err
    assert not [b for b in fake.built if b["allowed"] == cli.SPAWN_READS]


def test_several_matches_are_refused_not_guessed(git_repo, fake, monkeypatch, capsys):
    _remote(git_repo, "https://github.com/acme/api")
    fake.projects = [{"id": "a", "name": "A", "repo_url": "github.com/acme/api"},
                     {"id": "b", "name": "B", "repo_url": "github.com/acme/api"}]
    monkeypatch.chdir(git_repo)
    assert cli._serve_stdio(_args()) == 2
    assert "matches several projects (a, b)" in capsys.readouterr().err


def test_a_named_project_is_used_as_given_and_nothing_is_resolved(git_repo, fake, monkeypatch):
    monkeypatch.chdir(git_repo)
    assert _serve_until_hold(_args(project="named")) is None
    assert all(b["allowed"] != mcp.RESOLVE_READS for b in fake.built)
    assert fake.built[-1]["project_id"] == "named"


def test_resolution_reads_do_not_widen_the_serving_client():
    """PRD-22 §4: the two resolution reads live on a client of their own."""
    assert "list_projects" not in cli.SPAWN_READS
    assert mcp.RESOLVE_READS == frozenset({"list_projects", "get_context"})


@pytest.mark.parametrize("raw,want", [
    ("git@github.com:Acme/API.git", "github.com/acme/api"),
    ("https://user:tok@github.com:443/acme/api/", "github.com/acme/api"),
    ("ssh://git@host/acme/api.git", "host/acme/api"),
    ("not a remote", ""),
])
def test_normalize_remote_matches_gbans_rule(raw, want):
    assert mcp.normalize_remote(raw) == want
