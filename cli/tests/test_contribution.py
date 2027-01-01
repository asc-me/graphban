"""`gban setup` and `gban contribution`: where a checkout's finished work goes (GRPH-3558)."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

import pytest

from gban import cli as cli_mod, config, contribution, setup as setup_mod
from gban.client import Refused
from gban.doctor import FAIL, PASS, UNKNOWN, _line

URL = "http://gb.invalid"
REPO = "github.com/me/app"
TARGET = "github.com/upstream/app"


def _git_repo(path, remote="git@github.com:me/app.git"):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


class Gh:
    """A fake `gh` runner: repo fork info, branch names, per-branch search counts, compare."""

    def __init__(self, *, fork=True, parent="upstream/app", default="main",
                 branches=None, counts=None, compare=None, fail_compare=False,
                 fail_repos=False):
        self.fork, self.parent, self.default = fork, parent, default
        self.branches = branches if branches is not None else ["main", "release"]
        self.counts = counts if counts is not None else {"main": 2, "release": 196}
        self.compare = compare if compare is not None else {
            "ahead_by": 3, "behind_by": 2, "status": "diverged"}
        self.fail_compare, self.fail_repos = fail_compare, fail_repos
        self.queries: list[str] = []

    def __call__(self, argv, **kwargs):
        if not argv or argv[0] != "gh":
            raise AssertionError(f"unexpected external command: {argv}")
        args = argv[1:]
        if args[:2] == ["api", "repos/me/app"]:
            if self.fail_repos:
                return subprocess.CompletedProcess(argv, 1, "", "gh: not logged in")
            body = {"fork": self.fork}
            if self.fork:
                body["parent"] = {"full_name": self.parent, "default_branch": self.default}
            return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
        if args[:2] == ["api", "--paginate"] and "branches" in args[2]:
            return subprocess.CompletedProcess(argv, 0, "\n".join(self.branches) + "\n", "")
        if len(args) >= 2 and args[0] == "api" and args[1].startswith("repos/") \
                and "compare/" in args[1]:
            if self.fail_compare:
                return subprocess.CompletedProcess(argv, 1, "", "gh: compare refused")
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.compare), "")
        if args[:2] == ["api", f"repos/{self.parent}"]:
            return subprocess.CompletedProcess(argv, 0, self.default + "\n", "")
        if "search/issues" in args:
            query = next(a[2:] for a in args if a.startswith("q="))
            self.queries.append(query)
            branch = query.split("base:", 1)[1].split()[0]
            count = self.counts.get(branch, 0)
            return subprocess.CompletedProcess(argv, 0, f"{count}\n", "")
        raise AssertionError(f"unexpected gh call: {argv}")


class Client:
    """Records calls; serves the contribution routes and the project listing."""

    def __init__(self, setting=None, *, refuse_put=None):
        self.calls = []
        self.setting = setting
        self.refuse_put = refuse_put

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and path == "/api/projects":
            return [{"id": "core", "name": "Core", "tag": "CORE"}]
        if method == "GET" and path.startswith("/api/projects/core/contributions"):
            setting = self.setting or {
                "repo": REPO, "method": "own", "target_repo": None, "target_branch": None,
                "auto_merge": False, "never_sent_paths": [], "target_state": "unknown",
                "target_checked_at": None,
            }
            return {"contributions": [setting]}
        if method == "PUT" and path == "/api/projects/core/contributions":
            if self.refuse_put is not None:
                raise self.refuse_put
            self.setting = {
                **body,
                "target_state": "unknown",
                "target_checked_at": None,
            }
            return self.setting
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    return tmp_path / "gbanhome"


@pytest.fixture()
def fork_repo(tmp_path):
    return _git_repo(tmp_path / "fork")


def _patch_gh(monkeypatch, fake):
    """Route `gh` to `fake`; every other subprocess (git, ...) still runs for real."""
    real_run = subprocess.run

    def run(argv, *a, **kwargs):
        if argv and argv[0] == "gh":
            return fake(argv, **kwargs)
        return real_run(argv, *a, **kwargs)

    monkeypatch.setattr(contribution.subprocess, "run", run)


# ---- asking GitHub about origin and branches ---------------------------------------------------

def test_a_fork_names_the_original_and_the_busiest_non_default_branch(fork_repo, monkeypatch):
    fake = Gh()
    _patch_gh(monkeypatch, fake)
    fork = contribution.detect_fork(fork_repo)
    assert fork is not None
    assert fork.origin == REPO
    assert fork.parent == TARGET
    assert fork.default_branch == "main"

    counts = contribution.branch_merge_counts(
        TARGET, default_branch="main",
        now=datetime(2027, 1, 1, tzinfo=timezone.utc), runner=fake,
    )
    suggested = contribution.pick_suggested(counts)
    assert suggested.name == "release"
    assert suggested.merged == 196
    assert {b.name: b.merged for b in counts} == {"main": 2, "release": 196}
    assert "not the default branch (main)" in contribution.suggestion_note(suggested, "main")
    assert fake.queries and all("merged:>=2026-12-02" in q for q in fake.queries)


def test_a_repository_that_is_not_a_fork_returns_none(fork_repo, monkeypatch):
    _patch_gh(monkeypatch, Gh(fork=False))
    assert contribution.detect_fork(fork_repo) is None


# ---- `gban setup` without a terminal stores nothing and prints the command ----------------------

def test_setup_without_a_terminal_stores_no_setting_and_prints_the_command(
        fork_repo, monkeypatch, home, capsys):
    _patch_gh(monkeypatch, Gh())
    monkeypatch.chdir(fork_repo)
    config.save_settings(url=URL, project="core")
    config.save_session("refresh-token", user="alex@example.com")
    client = Client()
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": client)
    monkeypatch.setattr(setup_mod, "run", lambda *a, **k: (
        [_line("config", PASS, "written", "x")], 0, {}))
    monkeypatch.setattr(setup_mod, "harness_step", lambda *a, **k: [])
    monkeypatch.setattr(contribution, "terminal", lambda: False)

    code = cli_mod.main(["--server", URL, "--project", "core", "setup",
                         "--no-install", "--no-report", "--no-permissions"])

    assert code == 0
    said = capsys.readouterr().out
    assert TARGET in said, "setup must name the original repository"
    assert "release" in said and "196" in said
    assert "not the default branch" in said
    assert f"gban --server {URL} --project core contribution set fork" in said
    assert "--target github.com/upstream/app" in said and "--branch release" in said
    puts = [c for c in client.calls if c[0] == "PUT"]
    assert puts == [], "without a terminal setup changes no contribution setting"


def test_setup_on_a_terminal_offers_fork_follow_own_and_stores_the_suggested_branch(
        fork_repo, monkeypatch, home, capsys):
    _patch_gh(monkeypatch, Gh())
    client = Client()
    answers = iter(["fork", ""])  # accept the suggested branch
    lines = setup_mod.contribution_step(
        client, "core", fork_repo, url=URL, interactive=True,
        ask=lambda _prompt: next(answers))

    assert len(lines) == 1 and lines[0]["status"] == PASS, lines
    assert "stored fork" in lines[0]["detail"]
    assert "github.com/upstream/app" in lines[0]["detail"]
    assert "release" in lines[0]["detail"]
    prompts = capsys.readouterr().err
    assert "fork / follow / own" in prompts
    assert "main  2" in prompts and "release  196  (suggested)" in prompts
    assert "Suggested: release (not the default branch (main))" in prompts
    put = next(c for c in client.calls if c[0] == "PUT")
    assert put[1] == "/api/projects/core/contributions"
    assert put[2] == {
        "repo": REPO,
        "method": "fork",
        "target_repo": TARGET,
        "target_branch": "release",
        "auto_merge": False,
        "never_sent_paths": [],
    }


def test_setup_reports_a_refused_setting_as_a_failed_check_not_a_traceback(
        fork_repo, monkeypatch, home):
    _patch_gh(monkeypatch, Gh())
    client = Client(refuse_put=Refused(
        403, "changing a contribution setting requires the project owner or an admin",
        "a signed-in owner or admin can change it"))
    answers = iter(["own"])
    lines = setup_mod.contribution_step(
        client, "core", fork_repo, url=URL, interactive=True,
        ask=lambda _prompt: next(answers))

    assert len(lines) == 1 and lines[0]["status"] == FAIL
    assert "project owner or an admin" in lines[0]["detail"]
    put = next(c for c in client.calls if c[0] == "PUT")
    assert put[2]["method"] == "own" and put[2]["target_repo"] is None


@pytest.mark.parametrize("cancel_at", ["method", "branch"])
def test_setup_cancel_at_either_prompt_stores_nothing(
        fork_repo, monkeypatch, home, cancel_at):
    """Ctrl-C or EOF at a prompt is "cancel", not an empty answer taking the defaults."""
    _patch_gh(monkeypatch, Gh())
    client = Client()

    def ask(prompt):
        if cancel_at == "method" or "How does" not in prompt:
            raise KeyboardInterrupt
        return "fork"

    lines = setup_mod.contribution_step(
        client, "core", fork_repo, url=URL, interactive=True, ask=ask)

    assert len(lines) == 1 and lines[0]["status"] == UNKNOWN
    assert "nothing stored" in lines[0]["detail"]
    assert [c for c in client.calls if c[0] == "PUT"] == []


# ---- `gban contribution show` and `set` ---------------------------------------------------------

def test_show_prints_the_setting_and_how_far_apart_the_two_are(monkeypatch, tmp_path, home):
    setting = {
        "repo": REPO, "method": "fork", "target_repo": TARGET,
        "target_branch": "release", "auto_merge": False,
        "never_sent_paths": [], "target_state": "readable",
        "target_checked_at": "2027-01-01T00:00:00+00:00",
    }
    client = Client(setting)
    monkeypatch.setattr(contribution, "local_branch", lambda *a, **k: "work")
    payload, human = contribution.show(client, "core", REPO, cwd=tmp_path,
                                       runner=Gh())
    assert payload["setting"]["method"] == "fork"
    assert payload["divergence"] == {
        "state": "compared", "branch": "work", "target_branch": "release",
        "ahead_by": 3, "behind_by": 2, "status": "diverged",
    }
    text = str(human.details)
    assert "2 commits behind and 3 ahead" in text
    assert client.calls[0][0] == "GET"
    assert "/api/projects/core/contributions?repo=github.com%2Fme%2Fapp" == client.calls[0][1]


def test_show_reports_an_unreadable_comparison_as_unknown_never_zero(
        monkeypatch, tmp_path, home):
    setting = {
        "repo": REPO, "method": "fork", "target_repo": TARGET,
        "target_branch": "release", "auto_merge": False,
        "never_sent_paths": [], "target_state": "unknown",
        "target_checked_at": None,
    }
    client = Client(setting)
    monkeypatch.setattr(contribution, "local_branch", lambda *a, **k: "work")
    payload, human = contribution.show(client, "core", REPO, cwd=tmp_path,
                                       runner=Gh(fail_compare=True))
    assert payload["divergence"]["state"] == "unknown"
    text = str(human.details)
    assert "unknown —" in text
    assert "0 commits behind" not in text


def test_contribution_set_runs_through_the_verb_as_a_signed_in_person(
        fork_repo, monkeypatch, home, capsys):
    client = Client()
    seen_acts = []

    def authenticated(url, act=""):
        seen_acts.append(act)
        return client

    monkeypatch.chdir(fork_repo)
    monkeypatch.setattr(cli_mod, "authenticated", authenticated)

    code = cli_mod.main([
        "--server", URL, "--project", "core", "contribution", "set", "fork",
        "--target", "upstream/app", "--branch", "release",
        "--auto-merge", "--never-sent", "vendor/", "--json",
    ])

    assert code == 0
    assert "contribution set" in seen_acts
    body = next(c[2] for c in client.calls if c[0] == "PUT")
    assert body == {
        "repo": REPO,
        "method": "fork",
        "target_repo": TARGET,
        "target_branch": "release",
        "auto_merge": True,
        "never_sent_paths": ["vendor/"],
    }
    out = json.loads(capsys.readouterr().out)
    assert out["method"] == "fork" and out["target_branch"] == "release"


def test_contribution_show_runs_through_the_verb(fork_repo, monkeypatch, home, capsys):
    setting = {
        "repo": REPO, "method": "own", "target_repo": None, "target_branch": None,
        "auto_merge": False, "never_sent_paths": [], "target_state": "unknown",
        "target_checked_at": None,
    }
    client = Client(setting)
    monkeypatch.chdir(fork_repo)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": client)

    code = cli_mod.main(["--server", URL, "--project", "core", "contribution", "show"])

    assert code == 0
    said = capsys.readouterr().out
    assert "Contribution for github.com/me/app: own" in said
    assert "own" in said
    assert any(c[0] == "GET" and "/contributions?" in c[1] for c in client.calls)


def test_set_refuses_a_targeted_method_with_no_target_before_any_http(home):
    client = Client()
    with pytest.raises(ValueError, match="needs --target"):
        contribution.set_setting(client, "core", REPO, method="follow")
    assert client.calls == []
