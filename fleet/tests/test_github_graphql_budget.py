"""PR status reads leave the shared GraphQL allowance alone (GRPH-2828).

On 2026-12-24 at 05:20Z the owner's GraphQL allowance (5,000 an hour, shared by every drain
on every host acting as that login) ran out. The Mac drain's capability probe read nothing,
so it declared no `gh` and lost the merger lease; the other drain's merge died on
`pr view: GraphQL: API rate limit already exceeded`; two signed-off, CI-green items sat
unmerged for half an hour. REST `core` had 4,604 of 5,000 left at the same moment.

What these tests pin:
- A drain cycle over five items in review — the capability probe, then for each item the
  lookups `until` makes (find the branch's PR, `view` by URL and by branch, the CI rollup,
  the head state, the event source's state read, the transport-flake check) — makes no
  GraphQL call. Every read is `gh api repos/{owner}/{repo}/...`.
- A read is reused within the cycle: the same PR read twice runs `gh` once; a new cycle
  or a write in between asks again.
- The cycle log names the remaining GraphQL and REST budget when either is below 20% left:
  written at 19%, not at 21%.
- The REST shapes map onto what `gh pr view --json` printed: an Actions check run is an
  Actions job, a third-party one is not, a merged PR is MERGED with its merge commit,
  REST mergeability reads as GraphQL's.

Sabotage: route `propose._pr_view` back to `_gh(repo, "pr", "view", ...)`; the cycle test
fails naming the GraphQL argv. Drop the `_reuse[key] = ...` store in `github_pulls._get`;
the reuse test fails at two calls. Compare against 15% instead of `LOW_SHARE`, or drop the
emit in `meter`; the 19% test fails.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import events as events_mod
from gbfleet import github_budget, github_pulls, github_rate, propose, until_merge
from gbfleet import worktree as wt_mod

pytestmark = pytest.mark.rest_pr_reads

REAL_RUN = subprocess.run


def _sha(n: int) -> str:
    return f"{n:040x}"


def _pull(n: int, *, state: str = "open", merged: bool = False, draft: bool = False,
          mergeable=True, mergeable_state: str = "clean", detail: bool = False) -> dict:
    row = {
        "number": n,
        "html_url": f"https://github.com/o/r/pull/{n}",
        "title": f"GRPH-{n}: work",
        "body": f"Items: GRPH-{n}",
        "state": "closed" if merged else state,
        "draft": draft,
        "merged_at": "2026-12-24T05:00:00Z" if merged else None,
        "merge_commit_sha": _sha(9000 + n),
        "updated_at": "2026-12-24T05:10:00Z",
        "created_at": "2026-12-24T04:00:00Z",
        "head": {"ref": f"gb/item-{n}", "sha": _sha(n),
                 "repo": {"full_name": "o/r"}},
        "base": {"ref": "main", "repo": {"full_name": "o/r"}},
    }
    if detail:
        row["mergeable"] = mergeable
        row["mergeable_state"] = mergeable_state
        row["merged"] = merged
    return row


class FakeGh:
    """A `gh` that answers the REST endpoints and records every argv. A `gh pr ...` or
    `gh api graphql` read is answered too — the assertion, not a crash, is what fails."""

    def __init__(self, numbers, *, checks=None):
        self.numbers = list(numbers)
        self.calls: list[list[str]] = []
        self.checks = checks

    def __call__(self, argv, *args, **kw):
        argv = [str(a) for a in argv]
        if not argv or argv[0] != "gh":
            return REAL_RUN(argv, *args, **kw)
        self.calls.append(argv)
        rest = argv[1:]
        if rest[:1] == ["pr"]:
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        if rest[:1] != ["api"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        endpoint = next(a for a in rest[1:] if a.startswith("repos/") or a == "rate_limit")
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.answer(endpoint)), "")

    def answer(self, endpoint: str):
        path, _, query = endpoint.partition("?")
        parts = path.split("/")
        if path == "repos/{owner}/{repo}/pulls":
            if "head=" in query:
                branch = query.split("head={owner}:", 1)[1].split("&", 1)[0]
                branch = branch.replace("%2F", "/")
                return [_pull(n) for n in self.numbers if f"gb/item-{n}" == branch]
            return [_pull(self.numbers[0])][:1]
        if len(parts) == 5 and parts[3] == "pulls":
            return _pull(int(parts[4]), detail=True)
        if parts[3:4] == ["commits"] and parts[-1] == "check-runs":
            return self.checks if self.checks is not None else {"check_runs": [{
                "name": "CI", "status": "completed", "conclusion": "success",
                "details_url": "https://github.com/o/r/actions/runs/1/job/2",
                "app": {"slug": "github-actions"},
            }]}
        if parts[3:4] == ["commits"] and parts[-1] == "status":
            return {"statuses": []}
        if parts[3:4] == ["commits"]:
            return {"sha": parts[4], "commit": {"committer": {"date": "2026-12-24T05:00:00Z"}}}
        raise AssertionError(f"unexpected endpoint {endpoint}")

    def graphql(self) -> list[list[str]]:
        return [c for c in self.calls if propose._call_limit(tuple(c[1:])) == "graphql"]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    github_budget.reset()
    github_rate.reset()
    github_rate._budget.identity = "octocat"
    monkeypatch.setattr(github_budget, "snapshot", lambda _repo: None)
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(wt_mod, "remote_for", lambda _repo: "origin")
    yield
    github_budget.reset()
    github_rate.reset()


def test_a_cycle_over_five_items_in_review_makes_no_graphql_read(monkeypatch, tmp_path: Path):
    numbers = [101, 102, 103, 104, 105]
    gh = FakeGh(numbers)
    monkeypatch.setattr(subprocess, "run", gh)
    source = events_mod.GitHubSource(tmp_path, available=lambda: True)

    with github_budget.meter(tmp_path):
        assert wt_mod.gh_can_read_prs(tmp_path) is True
        for n in numbers:
            branch = f"gb/item-{n}"
            found = propose.existing_any(tmp_path, branch)
            assert found["number"] == n and found["state"] == "OPEN"
            pr, err = propose.view(tmp_path, found["url"])
            assert err == "" and pr["headRefOid"] == _sha(n)
            assert pr["isDraft"] is False and pr["mergeable"] == "MERGEABLE"
            assert pr["mergeStateStatus"] == "CLEAN"
            by_branch, err = propose.view(tmp_path, branch)
            assert err == "" and by_branch["number"] == n
            ci, head, _failing = propose.ci_rollup(tmp_path, branch)
            assert (ci, head) == ("green", _sha(n))
            state = propose.pr_head_state(tmp_path, branch)
            assert state.readable and state.mergeable == "MERGEABLE" and state.runs
            assert state.pushed_at is not None
            assert source._gh_read(branch) == ("green", f"OPEN@{_sha(n)}")
            assert until_merge.transport_flake_jobs(tmp_path, branch) == []

    assert gh.calls, "the fake gh was never asked: this test proved nothing"
    assert gh.graphql() == [], gh.graphql()
    assert all(c[1] == "api" for c in gh.calls), gh.calls
    # Reused within the cycle: one lookup, one detail, one check-run list, one status and
    # one commit per PR, plus the probe — not one set per caller.
    assert len(gh.calls) == 1 + 5 * 5, gh.calls


def test_the_same_pr_read_twice_in_a_cycle_runs_gh_once(monkeypatch, tmp_path: Path):
    gh = FakeGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    github_budget.begin_cycle()
    first = propose._pr_view(tmp_path, "7", "state,headRefOid")
    second = propose._pr_view(tmp_path, "7", "state,headRefOid")
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == {"state": "OPEN", "headRefOid": _sha(7)}
    assert len(gh.calls) == 1, gh.calls

    # A new cycle asks again.
    github_budget.begin_cycle()
    propose._pr_view(tmp_path, "7", "state,headRefOid")
    assert len(gh.calls) == 2, gh.calls

    # A write in between asks again: the PR it changed must not read stale.
    propose._gh(tmp_path, "pr", "ready", "7")
    propose._pr_view(tmp_path, "7", "state,headRefOid")
    assert [c[1] for c in gh.calls] == ["api", "api", "pr", "api"], gh.calls


def test_a_spent_graphql_allowance_no_longer_costs_the_host_its_gh_declaration(
        monkeypatch, tmp_path: Path):
    """The incident: a GraphQL hold made the probe read nothing, and the host lost `gh`."""
    gh = FakeGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    github_rate.note(subprocess.CompletedProcess(
        ["gh"], 1, "", "GraphQL: API rate limit already exceeded for user ID 1\n"
                       "X-RateLimit-Reset: 4102444800"))
    assert github_rate.active(), "the GraphQL hold was not recorded"
    assert wt_mod.gh_can_read_prs(tmp_path) is True
    pr, err = propose.view(tmp_path, "7")
    assert err == "" and pr["number"] == 7
    assert gh.graphql() == []


def test_a_rest_rate_limit_is_not_no_pr(monkeypatch, tmp_path: Path):
    """REST's limit sentence differs from GraphQL's. It must still read as the limit."""
    def limited(argv, *a, **kw):
        if argv and argv[0] == "gh":
            return subprocess.CompletedProcess(
                argv, 1, "", "gh: API rate limit exceeded for user ID 1. (HTTP 403)")
        return REAL_RUN(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "run", limited)
    pr, err = propose.view(tmp_path, "gb/item-7")
    assert pr is None and propose.is_rate_limit_hold(err), err
    assert propose._existing_any(tmp_path, "gb/item-8")[1], "a REST limit read as no PR"


def _emitted(monkeypatch, remaining: int) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []
    from gbfleet import observe
    monkeypatch.setattr(observe, "emit", lambda kind, **kw: seen.append((kind, kw)))
    snap = {"graphql": {"limit": 5000, "used": 5000 - remaining, "remaining": remaining},
            "rest": {"limit": 5000, "used": 396, "remaining": 4604}}
    monkeypatch.setattr(github_budget, "snapshot", lambda _repo: snap)
    with github_budget.meter(Path(".")):
        pass
    return [(k, f) for k, f in seen if k == "github_budget_low"]


def test_the_budget_line_is_written_at_19_percent_left(monkeypatch):
    [(_, fields)] = _emitted(monkeypatch, 950)
    assert fields["low"] == ["graphql"]
    assert fields["graphql_remaining"] == 950 and fields["graphql_limit"] == 5000
    assert fields["rest_remaining"] == 4604 and fields["rest_limit"] == 5000
    assert "graphql 950/5000" in fields["detail"] and "rest 4604/5000" in fields["detail"]


def test_the_budget_line_is_not_written_at_21_percent_left(monkeypatch):
    assert _emitted(monkeypatch, 1050) == []


def test_an_unread_budget_is_not_low():
    assert github_budget.low_fields(None) is None


def test_rest_shapes_read_as_gh_pr_view_printed_them():
    merged = github_pulls.shaped(_pull(5, merged=True, detail=True, mergeable=None,
                                       mergeable_state="unknown"))
    assert merged["state"] == "MERGED"
    assert merged["mergeCommit"] == {"oid": _sha(9005)}
    assert merged["mergeable"] == "UNKNOWN" and merged["mergeStateStatus"] == "UNKNOWN"
    dirty = github_pulls.shaped(_pull(6, detail=True, mergeable=False, mergeable_state="dirty"))
    assert dirty["mergeable"] == "CONFLICTING" and dirty["mergeStateStatus"] == "DIRTY"
    assert dirty["mergeCommit"] is None and dirty["isCrossRepository"] is False

    actions = github_pulls._check_run({
        "name": "CI", "status": "in_progress", "conclusion": None,
        "details_url": "https://github.com/o/r/actions/runs/1/job/2",
        "app": {"slug": "github-actions"}})
    assert propose.is_actions_job(actions)
    assert propose._check_verdict(actions) in propose._RUNNING
    outside = github_pulls._check_run({
        "name": "codecov", "status": "completed", "conclusion": "failure",
        "details_url": "https://codecov.io/x", "app": {"slug": "codecov"}})
    assert not propose.is_actions_job(outside)
    status = github_pulls._status({"context": "ci/x", "state": "pending",
                                   "target_url": "https://ci.example/1"})
    assert not propose.is_actions_job(status) and propose._check_verdict(status) == "PENDING"


def test_a_branch_with_only_a_closed_pr_is_no_open_pr(monkeypatch, tmp_path: Path):
    """`gh pr view <branch>` answered the OPEN PR; the REST read says gh's own miss so
    `propose.view` falls back to the any-state lookup as before."""
    def run(argv, *a, **kw):
        if argv and argv[0] == "gh":
            row = _pull(9, state="closed")
            return subprocess.CompletedProcess(argv, 0, json.dumps([row]), "")
        return REAL_RUN(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    done = propose._pr_view(tmp_path, "gb/item-9", "url")
    assert done.returncode == 1 and "no open pull request found" in done.stderr


@pytest.mark.parametrize("args,write", [
    (("pr", "view", "1"), False),
    (("pr", "merge", "1", "--squash"), True),
    (("pr", "ready", "1"), True),
    (("api", "repos/{owner}/{repo}/pulls/1"), False),
    (("api", "-X", "PATCH", "repos/{owner}/{repo}/pulls/1"), True),
    (("api", "repos/{owner}/{repo}/pulls", "-f", "title=x"), True),
    (("api", "--method", "GET", "repos/{owner}/{repo}/pulls", "-f", "state=open"), False),
])
def test_writes_drop_reused_reads(args, write):
    assert github_pulls.is_write(args) is write


def test_teardown_lists_open_prs_over_rest(monkeypatch, tmp_path: Path):
    from gbfleet import teardown

    seen: list[list[str]] = []

    def run(argv, *a, **kw):
        seen.append(list(argv))
        lines = ['{"headRefName":"gb/w-1","url":"https://github.com/o/r/pull/1"}',
                 '{"headRefName":"gb/w-2","url":"https://github.com/o/r/pull/2"}']
        return subprocess.CompletedProcess(argv, 0, "\n".join(lines) + "\n", "")

    monkeypatch.setattr(teardown.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(teardown.subprocess, "run", run)
    got = teardown.gh_open_prs(tmp_path)
    assert [row["headRefName"] for row in got] == ["gb/w-1", "gb/w-2"]
    [argv] = seen
    assert argv[:2] == ["gh", "api"] and propose._call_limit(tuple(argv[1:])) == "rest"
