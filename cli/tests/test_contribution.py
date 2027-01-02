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
    """A fake `gh` runner: fork info, one paged GraphQL merge search, compare, branch lookup."""

    def __init__(self, *, fork=True, parent="upstream/app", default="main",
                 origin_default="main", branches=None, counts=None, compare=None,
                 fail_compare=False, fail_repos=False, pr_bases=None, issue_count=None):
        self.fork, self.parent, self.default = fork, parent, default
        self.origin_default = origin_default
        self.branches = branches if branches is not None else ["main", "release"]
        self.counts = counts if counts is not None else {"main": 2, "release": 196}
        self.compare = compare if compare is not None else {
            "ahead_by": 3, "behind_by": 2, "status": "diverged"}
        self.fail_compare, self.fail_repos = fail_compare, fail_repos
        self.pr_bases = pr_bases
        self.issue_count = issue_count
        self.queries: list[str] = []
        self.graphql_calls = 0
        self.rest_searches = 0
        self.branch_lists = 0
        self.branch_lookups: list[str] = []
        self.compares: list[str] = []

    def _bases(self) -> list[str]:
        if self.pr_bases is not None:
            return list(self.pr_bases)
        bases: list[str] = []
        for name, count in self.counts.items():
            bases.extend([name] * int(count))
        return bases

    def _graphql(self, argv, args):
        self.graphql_calls += 1
        fields = {}
        for index, arg in enumerate(args):
            if arg == "-f" and index + 1 < len(args) and "=" in args[index + 1]:
                key, _, value = args[index + 1].partition("=")
                fields[key] = value
        self.queries.append(fields.get("q", ""))
        cursor = int(fields["cursor"]) if fields.get("cursor") else 0
        bases = self._bases()
        total = self.issue_count if self.issue_count is not None else len(bases)
        available = bases[:contribution.SEARCH_CAP]
        page = available[cursor:cursor + contribution.SEARCH_PAGE]
        next_off = cursor + len(page)
        has_next = next_off < len(available) and next_off < total and next_off < contribution.SEARCH_CAP
        query = fields["query"]
        nodes = []
        for name in page:
            node = {}
            if "baseRefName" in query:
                node["baseRefName"] = name
            if "baseRef { name }" in query:
                node["baseRef"] = {"name": name} if name in self.branches else None
            nodes.append(node)
        body = {"data": {"search": {
            "issueCount": total,
            "pageInfo": {
                "hasNextPage": has_next,
                "endCursor": str(next_off) if has_next else None,
            },
            "nodes": nodes,
        }}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")

    def __call__(self, argv, **kwargs):
        from urllib.parse import unquote

        if not argv or argv[0] != "gh":
            raise AssertionError(f"unexpected external command: {argv}")
        args = argv[1:]
        if args[:2] == ["api", "graphql"]:
            return self._graphql(argv, args)
        if len(args) >= 2 and args[0] == "api" and args[1].startswith("repos/") \
                and "compare/" in args[1]:
            self.compares.append(args[1])
            if self.fail_compare:
                return subprocess.CompletedProcess(argv, 1, "", "gh: compare refused")
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.compare), "")
        if args[:2] == ["api", "--paginate"] and len(args) > 2 and "branches" in args[2]:
            self.branch_lists += 1
            return subprocess.CompletedProcess(argv, 0, "\n".join(self.branches) + "\n", "")
        branch_arg = next((a for a in args if a.startswith("repos/") and "/branches/" in a), "")
        if branch_arg:
            name = unquote(branch_arg.split("/branches/", 1)[1])
            self.branch_lookups.append(name)
            if name in self.branches:
                return subprocess.CompletedProcess(argv, 0, name + "\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")
        if "--jq" in args and ".default_branch" in args:
            if any(a == "repos/me/app" or a.startswith("repos/me/app/") for a in args):
                return subprocess.CompletedProcess(argv, 0, self.origin_default + "\n", "")
            return subprocess.CompletedProcess(argv, 0, self.default + "\n", "")
        if args[:2] == ["api", "repos/me/app"]:
            if self.fail_repos:
                return subprocess.CompletedProcess(argv, 1, "", "gh: not logged in")
            body = {"fork": self.fork}
            if self.fork:
                body["parent"] = {"full_name": self.parent, "default_branch": self.default}
            return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
        if args[:2] == ["api", f"repos/{self.parent}"]:
            return subprocess.CompletedProcess(argv, 0, self.default + "\n", "")
        if "search/issues" in args:
            self.rest_searches += 1
            query = next(a[2:] for a in args if a.startswith("q="))
            self.queries.append(query)
            branch = query.split("base:", 1)[1].split()[0]
            count = self.counts.get(branch, 0)
            return subprocess.CompletedProcess(argv, 0, f"{count}\n", "")
        raise AssertionError(f"unexpected gh call: {argv}")


def _plain_own(row: dict) -> bool:
    """A stored `own` with nothing else set looks like the row `?repo=` invents."""
    return (
        row.get("method") == "own"
        and not row.get("target_repo")
        and not row.get("target_branch")
        and not row.get("auto_merge")
        and not (row.get("never_sent_paths") or [])
    )


def _default_own() -> dict:
    return {
        "repo": REPO, "method": "own", "target_repo": None, "target_branch": None,
        "auto_merge": False, "never_sent_paths": [], "target_state": "unknown",
        "target_checked_at": None,
    }


class Client:
    """Records calls; serves the contribution routes, gitops, and the project listing.

    `GET` without `?repo=` returns only a stored row. `?repo=` returns that row, except a
    plain stored `own` is indistinguishable from no row — the same shape the server gives
    both. `gitops_base` is the project's integration branch; None is unset.
    """

    def __init__(self, setting=None, *, refuse_put=None, gitops_base=None):
        self.calls = []
        self.setting = setting
        self.refuse_put = refuse_put
        self.gitops_base = gitops_base

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and path == "/api/projects":
            return [{"id": "core", "name": "Core", "tag": "CORE"}]
        if method == "GET" and path == "/api/projects/core/gitops":
            return {"project_id": "core", "fields": {"base_branch": {
                "value": self.gitops_base,
                "source": "project" if self.gitops_base else "unmeasured",
            }}}
        if method == "GET" and path.startswith("/api/projects/core/contributions"):
            if "?" in path and "repo=" in path:
                row = self.setting
                if row is None or _plain_own(row):
                    row = _default_own()
                return {"contributions": [row]}
            if self.setting is None:
                return {"contributions": []}
            return {"contributions": [self.setting]}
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

    census = contribution.branch_merge_counts(
        TARGET, default_branch="main",
        now=datetime(2027, 1, 1, tzinfo=timezone.utc), runner=fake,
    )
    counts = census.counts
    suggested = contribution.pick_suggested(counts)
    assert suggested.name == "release"
    assert suggested.merged == 196
    assert {b.name: b.merged for b in counts} == {"main": 2, "release": 196}
    assert census.capped is False
    assert fake.rest_searches == 0
    assert fake.graphql_calls == 2  # 198 merged PRs, 100 a page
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
        "auto_merge": True,
        "never_sent_paths": [],
    }


@pytest.mark.parametrize("interactive", [True, False])
def test_setup_skips_a_deleted_busiest_base(fork_repo, monkeypatch, home, capsys, interactive):
    fake = Gh(branches=["main"], counts={"main": 1}, pr_bases=["retired", "retired", "main"])
    _patch_gh(monkeypatch, fake)
    client = Client()
    answers = iter(["", ""] if interactive else [])
    lines = setup_mod.contribution_step(
        client, "core", fork_repo, url=URL, interactive=interactive,
        ask=lambda _prompt: next(answers))

    puts = [call[2] for call in client.calls if call[0] == "PUT"]
    if interactive:
        assert lines[0]["status"] == PASS
        assert [put["target_branch"] for put in puts] == ["main"]
        assert "retired" not in capsys.readouterr().err
    else:
        assert lines[0]["status"] == UNKNOWN
        assert not puts
        assert "--branch main" in lines[0]["detail"]
    assert "retired" not in lines[0]["detail"]
    assert fake.graphql_calls == 1
    assert not fake.branch_lookups


def test_setup_without_git_on_path_reports_unknown_and_does_not_crash(tmp_path, monkeypatch):
    """No git binary is not "this is not a fork", and it must not traceback out of setup."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    lines = contribution.setup_step(Client(), "core", tmp_path, interactive=False)
    assert len(lines) == 1 and lines[0]["status"] == UNKNOWN
    assert "could not read origin" in lines[0]["detail"]
    assert lines[0]["status"] != FAIL


def test_show_and_set_without_git_on_path_refuse_in_a_sentence(
        tmp_path, monkeypatch, home, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": Client())
    show = cli_mod.main(["--server", URL, "--project", "core", "contribution", "show"])
    shown = capsys.readouterr()
    assert show != 0
    assert "could not read origin" in shown.err
    assert "Traceback" not in shown.err and "Traceback" not in shown.out
    sett = cli_mod.main([
        "--server", URL, "--project", "core", "contribution", "set", "own"])
    setting = capsys.readouterr()
    assert sett != 0
    assert "could not read origin" in setting.err
    assert "Traceback" not in setting.err and "Traceback" not in setting.out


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
    client = Client(setting, gitops_base="develop")
    monkeypatch.setattr(contribution, "local_branch", lambda *a, **k: "feature/x")
    fake = Gh()
    payload, human = contribution.show(client, "core", REPO, cwd=tmp_path, runner=fake)
    assert payload["setting"]["method"] == "fork"
    assert payload["divergence"] == {
        "state": "compared", "branch": "develop", "target_branch": "release",
        "ahead_by": 3, "behind_by": 2, "status": "diverged",
        "branch_source": "gitops",
    }
    text = str(human.details)
    assert "2 commits behind and 3 ahead" in text
    assert "integration branch develop" in text
    assert "gitops base branch" in text
    assert fake.compares and "develop" in fake.compares[0] and "feature/x" not in fake.compares[0]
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
    client = Client(setting, gitops_base="develop")
    monkeypatch.setattr(contribution, "local_branch", lambda *a, **k: "feature/x")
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


def test_set_refuses_a_targeted_method_with_no_target_before_any_put(home):
    """No stored target: follow is refused. The list is read first; nothing is written."""
    client = Client()
    with pytest.raises(ValueError, match="needs --target"):
        contribution.set_setting(client, "core", REPO, method="follow")
    assert [c for c in client.calls if c[0] == "PUT"] == []
    assert any(c[0] == "GET" and "?" not in c[1] for c in client.calls)


def _stored(**overrides):
    row = {
        "repo": REPO, "method": "fork", "target_repo": TARGET, "target_branch": "release",
        "auto_merge": True, "never_sent_paths": ["secrets/"], "target_state": "unknown",
        "target_checked_at": None,
    }
    row.update(overrides)
    return row


# ---- one search for every branch, not one search per branch ------------------------------------

def test_two_hundred_branches_are_one_search_not_one_per_branch():
    """200 branches, 25 of them with merges: one search page, 20 listed, default kept at 0."""
    branches = [f"b{i:03d}" for i in range(199)] + ["main"]
    counts = {f"b{i:03d}": (50 if i == 0 else 1) for i in range(25)}
    fake = Gh(branches=branches, counts=counts, default="main")
    census = contribution.branch_merge_counts(
        TARGET, default_branch="main",
        now=datetime(2027, 1, 1, tzinfo=timezone.utc), runner=fake,
    )
    assert fake.graphql_calls == 1
    assert fake.rest_searches == 0
    assert fake.branch_lists == 0
    assert not fake.branch_lookups
    assert census.capped is False
    assert len(census.counts) == 21
    assert census.counts[0].name == "b000" and census.counts[0].merged == 50
    assert any(branch.name == "main" and branch.merged == 0 for branch in census.counts)
    listed = {branch.name for branch in census.counts}
    assert len(listed & set(branches)) == 21


def test_over_a_thousand_merged_prs_says_the_cap():
    fake = Gh(pr_bases=["release"] * 1000, issue_count=1500, default="main",
              counts={"release": 1})
    census = contribution.branch_merge_counts(
        TARGET, default_branch="main",
        now=datetime(2027, 1, 1, tzinfo=timezone.utc), runner=fake,
    )
    assert census.capped is True
    assert fake.graphql_calls == 10
    assert contribution.cap_sentence(census) == "counts cover only the most recent 1000"
    assert next(branch.merged for branch in census.counts if branch.name == "release") == 1000
    assert any(branch.name == "main" and branch.merged == 0 for branch in census.counts)


def test_setup_says_when_merged_prs_pass_a_thousand(fork_repo, monkeypatch, home):
    fake = Gh(pr_bases=["release"] * 1000, issue_count=1500, default="main",
              counts={"release": 1}, branches=["main", "release"])
    _patch_gh(monkeypatch, fake)
    lines = setup_mod.contribution_step(
        Client(), "core", fork_repo, url=URL, interactive=False)
    assert lines[0]["status"] == UNKNOWN
    assert "counts cover only the most recent 1000" in lines[0]["detail"]
    assert fake.graphql_calls == 10
    assert fake.rest_searches == 0


def test_a_typed_branch_not_listed_is_accepted_when_it_exists(
        fork_repo, monkeypatch, home, capsys):
    fake = Gh(branches=["main", "release", "ancient"], counts={"main": 1, "release": 5})
    _patch_gh(monkeypatch, fake)
    client = Client()
    answers = iter(["fork", "ancient"])
    lines = setup_mod.contribution_step(
        client, "core", fork_repo, url=URL, interactive=True,
        ask=lambda _prompt: next(answers))
    assert lines[0]["status"] == PASS, lines
    put = next(c for c in client.calls if c[0] == "PUT")
    assert put[2]["target_branch"] == "ancient"
    assert "ancient" in fake.branch_lookups


def test_a_typed_branch_that_does_not_exist_is_refused(
        fork_repo, monkeypatch, home, capsys):
    fake = Gh(counts={"main": 1, "release": 5})
    _patch_gh(monkeypatch, fake)
    client = Client()
    answers = iter(["fork", "nope", "release"])
    lines = setup_mod.contribution_step(
        client, "core", fork_repo, url=URL, interactive=True,
        ask=lambda _prompt: next(answers))
    assert lines[0]["status"] == PASS, lines
    put = next(c for c in client.calls if c[0] == "PUT")
    assert put[2]["target_branch"] == "release"
    assert "not a branch" in capsys.readouterr().err


# ---- setup does not overwrite a stored setting -------------------------------------------------

@pytest.mark.parametrize("interactive", [True, False])
@pytest.mark.parametrize("method", ["fork", "own"])
def test_setup_with_a_stored_setting_asks_nothing_and_writes_nothing(
        fork_repo, monkeypatch, home, method, interactive):
    if method == "own":
        setting = _stored(method="own", target_repo=None, target_branch=None,
                          auto_merge=False, never_sent_paths=[])
    else:
        setting = _stored(method="fork", target_branch="main")
    fake = Gh()
    _patch_gh(monkeypatch, fake)
    client = Client(setting)

    def ask(_prompt):
        raise AssertionError("setup asked even though a setting is stored")

    lines = setup_mod.contribution_step(
        client, "core", fork_repo, url=URL, interactive=interactive, ask=ask)
    assert len(lines) == 1 and lines[0]["status"] == PASS, lines
    assert "gban contribution set" in lines[0]["detail"]
    assert "nothing was stored" not in lines[0]["detail"]
    assert [c for c in client.calls if c[0] == "PUT"] == []
    assert fake.graphql_calls == 0 and fake.rest_searches == 0
    gets = [c[1] for c in client.calls if c[0] == "GET"]
    assert any("?" not in path for path in gets)
    assert not any("repo=" in path for path in gets)


# ---- set keeps what it was not given -----------------------------------------------------------

@pytest.mark.parametrize("method", ["fork", "follow", "shared"])
def test_set_from_own_defaults_to_automatic_updates_and_keeps_an_opt_out(home, method):
    client = Client(_stored(method="own", target_repo=None, target_branch=None,
                            auto_merge=False, never_sent_paths=[]))
    target = None if method == "shared" else TARGET
    saved, human = contribution.set_setting(client, "core", REPO, method=method, target_repo=target)
    assert saved["auto_merge"] is True
    assert "auto merge off" not in str(human.details)

    contribution.set_setting(client, "core", REPO, method=method, auto_merge=False)
    saved, human = contribution.set_setting(client, "core", REPO, method=method)
    assert saved["auto_merge"] is False
    assert "auto merge off" in str(human.details)


def test_set_without_flags_keeps_auto_merge_and_never_sent_paths(home):
    client = Client(_stored())
    _saved, human = contribution.set_setting(
        client, "core", REPO, method="fork")
    body = next(c[2] for c in client.calls if c[0] == "PUT")
    assert body["auto_merge"] is True
    assert body["never_sent_paths"] == ["secrets/"]
    assert body["target_repo"] == TARGET
    assert body["target_branch"] == "release"
    kept = next(detail.value for detail in human.details if detail.label == "Kept")
    assert "auto merge on" in kept
    assert "never-sent paths (secrets/)" in kept


def test_set_changed_target_without_branch_drops_the_old_branch(home):
    client = Client(_stored())
    contribution.set_setting(
        client, "core", REPO, method="fork", target_repo="other/app")
    body = next(c[2] for c in client.calls if c[0] == "PUT")
    assert body["target_repo"] == "github.com/other/app"
    assert body["target_branch"] is None
    assert body["auto_merge"] is True
    assert body["never_sent_paths"] == ["secrets/"]


def test_set_no_auto_merge_and_clear_never_sent(fork_repo, monkeypatch, home, capsys):
    client = Client(_stored())
    monkeypatch.chdir(fork_repo)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": client)
    code = cli_mod.main([
        "--server", URL, "--project", "core", "contribution", "set", "fork",
        "--no-auto-merge", "--clear-never-sent",
    ])
    assert code == 0
    body = next(c[2] for c in client.calls if c[0] == "PUT")
    assert body["auto_merge"] is False
    assert body["never_sent_paths"] == []
    assert body["target_branch"] == "release"
    said = capsys.readouterr().out
    assert "Kept" in said


def test_set_refuses_never_sent_and_clear_together(fork_repo, monkeypatch, home, capsys):
    client = Client(_stored())
    monkeypatch.chdir(fork_repo)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": client)
    code = cli_mod.main([
        "--server", URL, "--project", "core", "contribution", "set", "fork",
        "--never-sent", "vendor/", "--clear-never-sent",
    ])
    assert code != 0
    assert [c for c in client.calls if c[0] == "PUT"] == []
    captured = capsys.readouterr()
    assert "not both" in captured.out + captured.err


# ---- show compares the integration branch, including shared ------------------------------------

def test_show_on_a_feature_branch_compares_the_integration_branch(
        monkeypatch, tmp_path, home):
    client = Client(_stored(), gitops_base="develop")
    monkeypatch.setattr(contribution, "local_branch", lambda *a, **k: "feature/x")
    fake = Gh()
    payload, human = contribution.show(client, "core", REPO, cwd=tmp_path, runner=fake)
    assert payload["divergence"]["branch"] == "develop"
    assert payload["divergence"]["branch_source"] == "gitops"
    assert "feature/x" not in (fake.compares[0] if fake.compares else "")
    assert "integration branch develop" in str(human.details)


def test_show_uses_the_repository_default_when_gitops_is_unset(monkeypatch, tmp_path, home):
    client = Client(_stored(), gitops_base=None)
    monkeypatch.setattr(contribution, "local_branch", lambda *a, **k: "feature/x")
    fake = Gh(origin_default="trunk")
    payload, human = contribution.show(client, "core", REPO, cwd=tmp_path, runner=fake)
    assert payload["divergence"]["branch"] == "trunk"
    assert payload["divergence"]["branch_source"] == "default"
    text = str(human.details)
    assert "integration branch trunk" in text
    assert "repository default branch" in text
    assert fake.compares and "feature/x" not in fake.compares[0]


def test_shared_with_a_target_branch_is_compared(monkeypatch, tmp_path, home):
    setting = _stored(method="shared", target_repo=REPO, target_branch="release")
    client = Client(setting, gitops_base="develop")
    monkeypatch.setattr(contribution, "local_branch", lambda *a, **k: "feature/x")
    fake = Gh()
    payload, human = contribution.show(client, "core", REPO, cwd=tmp_path, runner=fake)
    assert payload["divergence"]["state"] == "compared"
    assert payload["divergence"]["branch"] == "develop"
    assert payload["divergence"]["target_branch"] == "release"
    text = str(human.details)
    assert "nothing to compare" not in text
    assert "integration branch develop" in text
    assert fake.compares and "develop" in fake.compares[0] and "feature/x" not in fake.compares[0]


# ---- show includes the watcher's last look at the target (GRPH-3720) ---------------------------

def test_show_prints_behind_conflict_and_when_the_watcher_looked(monkeypatch, tmp_path, home):
    setting = _stored(last_look={
        "target_repo": TARGET, "target_branch": "release",
        "looked_at": "2027-01-01T12:00:00+00:00", "failed": False,
        "behind": 3007, "conflict": True, "conflict_count": 3,
        "target_commit": "abc123", "reason": "",
    })
    client = Client(setting, gitops_base="develop")
    fake = Gh()
    payload, human = contribution.show(client, "core", REPO, cwd=tmp_path, runner=fake)
    assert payload["setting"]["last_look"]["behind"] == 3007
    details = {detail.label: detail.value for detail in human.details}
    assert details["Last look"] == (
        "3007 commits behind, update would conflict in 3 files; "
        "looked at 2027-01-01T12:00:00+00:00"
    )


def test_show_prints_a_failed_look_with_time_and_never_as_zero_behind(
        monkeypatch, tmp_path, home):
    setting = _stored(last_look={
        "target_repo": TARGET, "target_branch": "release",
        "looked_at": "2027-01-01T12:30:00+00:00", "failed": True,
        "behind": None, "conflict": None, "conflict_count": None,
        "target_commit": "", "reason": "target fetch failed",
    })
    client = Client(setting, gitops_base="develop")
    payload, human = contribution.show(client, "core", REPO, cwd=tmp_path, runner=Gh())
    details = {detail.label: detail.value for detail in human.details}
    text = details["Last look"]
    assert "failed at 2027-01-01T12:30:00+00:00" in text
    assert "target fetch failed" in text
    assert "0 commits behind" not in text


def test_show_says_when_nobody_has_looked_at_the_target(monkeypatch, tmp_path, home):
    client = Client(_stored(last_look=None), gitops_base="develop")
    _payload, human = contribution.show(client, "core", REPO, cwd=tmp_path, runner=Gh())
    details = {detail.label: detail.value for detail in human.details}
    assert details["Last look"] == "no look at the target yet"
    assert "0 commits behind" not in details["Last look"]
