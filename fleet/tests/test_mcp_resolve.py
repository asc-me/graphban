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
from gbfleet.client import ServerUnreachable, ToolFailed


class FakeGB:
    """Answers `list_projects` and `get_context` from a table; records who was built how.

    `failing` maps a project id to the exception its `get_context` raises instead of
    answering — the server that answers for some projects and not for others."""
    projects: list[dict] = []
    built: list[dict] = []
    failing: dict[str, Exception] = {}

    def __init__(self, base_url, api_key, allowed=None, project_id="", **_kw):
        FakeGB.built.append({"allowed": allowed, "project_id": project_id})
        self.allowed = allowed

    def call(self, tool, /, **arguments):
        assert tool in self.allowed, tool
        if tool == "list_projects":
            return {"results": [{"id": p["id"], "name": p["name"]} for p in FakeGB.projects]}
        if tool == "get_context":
            pid = arguments.get("project_id")
            if pid in FakeGB.failing:
                raise FakeGB.failing[pid]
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
    FakeGB.projects, FakeGB.built, FakeGB.failing = [], [], {}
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


@pytest.mark.parametrize("remote, expected", [
    ("https://github.com/acme/app.git.git", "literal"),
    ("https://github.com/acme/app.git", "plain"),
])
def test_checkout_matches_the_stored_key_without_stripping_a_second_suffix(
    git_repo, fake, remote, expected,
):
    _remote(git_repo, remote)
    fake.projects = [
        {"id": "plain", "name": "Plain", "repo_url": "github.com/acme/app"},
        {"id": "literal", "name": "Literal", "repo_url": "github.com/acme/app.git"},
    ]
    client = fake("", "", allowed={"list_projects", "get_context"})
    assert mcp.resolve_project(client, git_repo)[0] == expected


def test_legacy_mixed_case_suffix_beats_a_competing_directory_name(git_repo, fake):
    _remote(git_repo, "https://github.com/Acme/App.GIT")
    fake.projects = [
        {"id": "intended", "name": "Intended", "repo_url": "github.com/acme/app.git"},
        {"id": "repo", "name": "Repo", "repo_url": "github.com/other/repo"},
    ]
    client = fake("", "", allowed=mcp.RESOLVE_READS)
    assert mcp.resolve_project(client, git_repo) == (
        "intended", "matched the git remote 'github.com/acme/app.git'",
    )

    fake.projects[1]["repo_url"] = "github.com/acme/app"
    with pytest.raises(mcp.Unresolved, match="several projects"):
        mcp.resolve_project(client, git_repo)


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


def test_a_project_that_does_not_answer_is_refused_not_passed_over(git_repo, fake, monkeypatch, capsys):
    """The remote says this checkout is `beta`'s repository, and `beta` is the one project
    whose repository could not be read. The directory is named `repo`, and a project is
    named `repo` too. Passing over `beta` finds no remote match, falls to the name, and
    serves `repo`'s fleet from `beta`'s checkout — a guess, and the wrong one.

    Sabotage: turn `silent.append(...)` in `mcp.resolve_project` into `pass`; this serves
    `repo` and fails."""
    _remote(git_repo, "git@github.com:acme/api.git")
    fake.projects = [{"id": "beta", "name": "Beta", "repo_url": "github.com/acme/api"},
                     {"id": "repo", "name": "Repo", "repo_url": None}]
    fake.failing = {"beta": ToolFailed("get_context", "error", "internal error")}
    monkeypatch.chdir(git_repo)  # the fixture's checkout is named "repo"
    with patch("gbfleet.cli.hold") as held:
        assert cli._serve_stdio(_args()) == 2
        held.assert_not_called()
    err = capsys.readouterr().err
    assert "unable to resolve a project" in err and "--project" in err
    assert "the repository of beta could not be read" in err and "internal error" in err
    assert not [b for b in fake.built if b["allowed"] == cli.SPAWN_READS]


def test_one_remote_match_beside_a_silent_project_is_refused(git_repo, fake):
    """The silent project could be a second match, and two matches are a refusal. The
    answer must not depend on which lookup happened to fail."""
    _remote(git_repo, "https://github.com/acme/api")
    fake.projects = [{"id": "a", "name": "A", "repo_url": "github.com/acme/api"},
                     {"id": "b", "name": "B", "repo_url": "github.com/acme/api"}]
    fake.failing = {"b": ToolFailed("get_context", "error", "internal error")}
    with pytest.raises(mcp.Unresolved) as refused:
        mcp.resolve_project(FakeGB("", "", allowed=mcp.RESOLVE_READS), git_repo)
    assert "the repository of b could not be read" in str(refused.value)
    assert "a matched" in str(refused.value)
    # With every project answering it is the several-matches refusal, and with two
    # already matched a silent third does not change that.
    fake.projects.append({"id": "c", "name": "C", "repo_url": None})
    fake.failing = {"c": ToolFailed("get_context", "error", "internal error")}
    with pytest.raises(mcp.Unresolved, match=r"matches several projects \(a, b\)"):
        mcp.resolve_project(FakeGB("", "", allowed=mcp.RESOLVE_READS), git_repo)


def test_a_checkout_with_no_remote_never_asks_for_a_repository(git_repo, fake):
    """No remote is no signal: nothing is compared, so nothing is read, and a project that
    would not have answered cannot refuse a name match it has no part in."""
    fake.projects = [{"id": "repo", "name": "Repo", "repo_url": None},
                     {"id": "other", "name": "Other", "repo_url": None}]
    fake.failing = {"other": ToolFailed("get_context", "error", "internal error")}
    got = mcp.resolve_project(FakeGB("", "", allowed=mcp.RESOLVE_READS), git_repo)
    assert got == ("repo", "matched the directory name 'repo'")


def test_an_unreachable_server_is_refused_and_nothing_is_served(git_repo, fake, monkeypatch, capsys):
    _remote(git_repo, "git@github.com:acme/api.git")
    fake.projects = [{"id": "repo", "name": "Repo", "repo_url": None}]
    fake.failing = {"repo": ServerUnreachable("no answer", tool="get_context")}
    monkeypatch.chdir(git_repo)
    with patch("gbfleet.cli.hold") as held:
        assert cli._serve_stdio(_args()) == 2
        held.assert_not_called()
    err = capsys.readouterr().err
    assert "could not resolve a project" in err and "no answer" in err and "--project" in err
    assert not [b for b in fake.built if b["allowed"] == cli.SPAWN_READS]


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
    ("https://github.com/Acme/App.GIT", "github.com/acme/app"),
    ("https://github.com/acme/app.git.git", "github.com/acme/app.git"),
    ("not a remote", ""),
])
def test_normalize_remote_matches_gbans_rule(raw, want):
    assert mcp.normalize_remote(raw) == want
