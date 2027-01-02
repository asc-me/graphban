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

GRPH-3384, at the foot of the file: stop sending `If-None-Match` (drop the two `-H` lines,
in `github_pulls._get` and `github_budget._argv`) and the charged-call counts fail.
Skip `_conditional_body` or `_usable_listing` and a stored body of '{' or a listing
limit of "oops" errors or stays conditional instead of a full read. Drop the `_usable_rows`
check in `_usable_listing` and a stored row of `1` raises AttributeError in the page-1
shortcut. Drop the hash comparison in `github_etags.load` and an edited file is answered
from on a 304. Search the answer's body for "HTTP 304" in `github_budget._not_modified`
and a PR titled "Fix HTTP 304 handling" keeps its old head, in a read, a listing and a merge.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from gbfleet import events as events_mod
from gbfleet import (github_budget, github_etags, github_pulls, github_rate, propose,
                     until_merge)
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
    missing = _pull(7)
    missing["head"]["repo"] = None
    assert github_pulls.shaped(missing)["isCrossRepository"] is None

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


# -- GRPH-3384: conditional reads, kept across runs --------------------------------------


class EtagGh(FakeGh):
    """A `gh api --include` that answers 304 to a matching `If-None-Match`. `charged` lists
    the endpoints it answered in full."""

    def __init__(self, numbers):
        super().__init__(numbers)
        self.charged: list[str] = []
        self.free: list[str] = []
        self.pulls: dict[int, dict] = {}
        self.conclusion = "success"

    def pull(self, n: int) -> dict:
        return self.pulls.setdefault(n, {**_pull(n, detail=True),
                                         "base": {"ref": "main", "repo": {
                                             "full_name": "o/r",
                                             "temp_clone_token": "SECRET-IN-BODY"}}})

    def answer(self, endpoint: str):
        parts = endpoint.partition("?")[0].split("/")
        if len(parts) == 5 and parts[3] == "pulls":
            return self.pull(int(parts[4]))
        if parts[-1] == "runs":
            return {"workflow_runs": []}
        if parts[-1] == "check-runs":
            got = super().answer(endpoint)
            got["check_runs"][0]["conclusion"] = self.conclusion
            return got
        return super().answer(endpoint)

    def __call__(self, argv, *args, **kw):
        argv = [str(a) for a in argv]
        if argv[:2] != ["gh", "api"]:
            return super().__call__(argv, *args, **kw)
        self.calls.append(argv)
        endpoint = argv[-1]
        body = json.dumps(self.answer(endpoint))
        etag = f'W/"{hashlib.sha256(body.encode()).hexdigest()}"'
        if f"If-None-Match: {etag}" in argv:
            self.free.append(endpoint)
            return subprocess.CompletedProcess(
                argv, 1, f"HTTP/2.0 304 Not Modified\r\nEtag: {etag}\r\n\r\n", "gh: HTTP 304")
        self.charged.append(endpoint)
        return subprocess.CompletedProcess(
            argv, 0, f"HTTP/2.0 200 OK\r\nEtag: {etag}\r\n\r\n{body}", "")


def _checkout(path: Path, url: str = "https://github.com/o/r.git") -> Path:
    path.mkdir(exist_ok=True)
    REAL_RUN(["git", "init", "-q"], cwd=path, check=True)
    REAL_RUN(["git", "remote", "add", "origin", url], cwd=path, check=True)
    return path


def _read(repo: Path, n: int) -> dict:
    done = propose._pr_view(repo, str(n), "state,headRefOid,mergeStateStatus,"
                                          "statusCheckRollup,commits")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _new_process():
    """What a restarted drain holds: nothing in memory."""
    github_budget.reset()


def test_unchanged_prs_are_not_charged_again_over_three_passes(monkeypatch, tmp_path: Path):
    repo = _checkout(tmp_path / "a")
    gh = EtagGh(range(1, 21))
    monkeypatch.setattr(subprocess, "run", gh)
    seen = []
    charged = []
    for _ in range(3):
        github_budget.begin_cycle()
        gh.charged.clear()
        seen.append([_read(repo, n) for n in range(1, 21)])
        charged.append(list(gh.charged))
    assert len(charged[0]) == 20 * 4
    assert charged[1] == [] and charged[2] == [], charged[1:]
    assert seen[0] == seen[1] == seen[2]


#: A 200 whose body says this near its start was taken for a 304 (bounce at f668fca84232).
SAYS_304 = "Fix HTTP 304 handling"


@pytest.mark.parametrize("change", ["head", "head_titled_304", "checks", "merge_state"])
def test_a_change_is_seen_on_the_next_read(monkeypatch, tmp_path: Path, change):
    repo = _checkout(tmp_path / "a")
    gh = EtagGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    before = _read(repo, 7)
    if change.startswith("head"):
        gh.pull(7)["head"]["sha"] = _sha(8)
        if change == "head_titled_304":
            gh.pull(7)["title"] = SAYS_304
    elif change == "checks":
        gh.conclusion = "failure"
    else:
        gh.pull(7)["mergeable_state"] = "dirty"
    github_budget.begin_cycle()
    after = _read(repo, 7)
    assert after != before
    assert {"head": after["headRefOid"] == _sha(8),
            "head_titled_304": after["headRefOid"] == _sha(8),
            "checks": after["statusCheckRollup"][0]["conclusion"] == "FAILURE",
            "merge_state": after["mergeStateStatus"] == "DIRTY"}[change]


def test_a_second_drain_of_the_repository_reads_the_first_ones_answers(
        monkeypatch, tmp_path: Path):
    first, second = _checkout(tmp_path / "a"), _checkout(tmp_path / "b")
    gh = EtagGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    want = _read(first, 7)
    _new_process()
    github_rate._budget.identity = "octocat"
    gh.charged.clear()
    assert _read(second, 7) == want
    assert gh.charged == []


@pytest.mark.parametrize("other", ["login", "repository"])
def test_another_identity_or_repository_is_not_offered_the_answers(
        monkeypatch, tmp_path: Path, other):
    first = _checkout(tmp_path / "a")
    second = first if other == "login" else _checkout(
        tmp_path / "b", "https://github.com/o/elsewhere.git")
    gh = EtagGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    _read(first, 7)
    _new_process()
    github_rate._budget.identity = "someone-else" if other == "login" else "octocat"
    gh.calls.clear()
    _read(second, 7)
    assert gh.calls and not any("If-None-Match" in a for c in gh.calls for a in c), gh.calls


def _edit_store(change, *, reseal: bool = True) -> int:
    """Change every stored entry with `change(entry, endpoint)`; the number of files.

    `reseal` writes the file's hash again, as another gbfleet version storing that entry
    would, so the reader's own checks of the entry are what is tested. Without it the file
    no longer matches its hash."""
    files = list(github_etags.root().glob("*/*.json"))
    for path in files:
        record = json.loads(path.read_text())
        change(record["entry"], record["endpoint"])
        if reseal:
            record = github_etags._record(record["endpoint"], record["entry"])
        path.write_text(json.dumps(record))
    return len(files)


@pytest.mark.parametrize("damage", ["garbage", "wrong_shape", "gone", "unwritable",
                                    "cut_short", "too_large"])
def test_a_damaged_or_missing_store_is_a_full_read(monkeypatch, tmp_path: Path, damage):
    repo = _checkout(tmp_path / "a")
    gh = EtagGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    if damage == "unwritable":
        blocker = tmp_path / "file"
        blocker.write_text("x")
        monkeypatch.setattr(github_etags, "root", lambda: blocker / "under")
    want = _read(repo, 7)
    for path in list(github_etags.root().glob("*/*.json")):
        if damage == "gone":
            path.unlink()
        elif damage == "cut_short":
            path.write_bytes(path.read_bytes()[:-20])
        elif damage != "too_large":
            path.write_text("{" if damage == "garbage" else '{"entry": [1]}')
    if damage == "too_large":
        monkeypatch.setattr(github_etags, "MAX_ENTRY_BYTES", 64)
    _new_process()
    github_rate._budget.identity = "octocat"
    gh.charged.clear()
    assert _read(repo, 7) == want
    assert len(gh.charged) == 4


def _another_pull(entry: dict, endpoint: str) -> None:
    if endpoint.endswith("/pulls/7"):
        entry["body"] = json.dumps({**json.loads(entry["body"]), "number": 8})
    else:
        entry["body"] = "{}"


_BODY_DAMAGE = {
    "cut_short": lambda entry, _endpoint: entry.update(body="{"),
    "empty_object": lambda entry, _endpoint: entry.update(body="{}"),
    "list_of_numbers": lambda entry, _endpoint: entry.update(body="[1]"),
    "null": lambda entry, _endpoint: entry.update(body="null"),
    "not_text": lambda entry, _endpoint: entry.update(body=[1]),
    "nested_too_deep": lambda entry, _endpoint: entry.update(body="[" * 100_000),
    "another_pull": _another_pull,
    "etag_is_a_number": lambda entry, _endpoint: entry.update(etag=7),
    "etag_has_a_newline": lambda entry, _endpoint: entry.update(
        etag=entry["etag"] + "\nX-Other: 1"),
}


@pytest.mark.parametrize("damage", sorted(_BODY_DAMAGE))
def test_a_stored_body_that_is_not_the_payload_is_a_full_read(
        monkeypatch, tmp_path: Path, damage):
    """The file is whole and matches its hash; what it holds is not that endpoint's answer.
    That must not be sent conditionally: a 304 would answer with '{' (or `{}`, or pull 8
    under `pulls/7`) and the read would fail or be wrong instead of asking."""
    repo = _checkout(tmp_path / "a")
    gh = EtagGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    want = _read(repo, 7)
    assert _edit_store(_BODY_DAMAGE[damage]) == 4
    _new_process()
    github_rate._budget.identity = "octocat"
    gh.charged.clear()
    gh.calls.clear()
    assert _read(repo, 7) == want
    assert len(gh.charged) == 4
    assert not any("If-None-Match" in arg for call in gh.calls for arg in call)


def test_a_stored_answer_edited_in_place_is_not_used(monkeypatch, tmp_path: Path):
    """The checks' stored answer is changed to one that is still a check-runs answer. Its
    file no longer matches its hash, so it is read in full; the other three are free."""
    repo = _checkout(tmp_path / "a")
    gh = EtagGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    want = _read(repo, 7)

    def fail_the_check(entry: dict, endpoint: str) -> None:
        if "check-runs" in endpoint:
            assert "success" in entry["body"]
            entry["body"] = entry["body"].replace("success", "failure")

    assert _edit_store(fail_the_check, reseal=False) == 4
    _new_process()
    github_rate._budget.identity = "octocat"
    gh.charged.clear()
    assert _read(repo, 7) == want
    assert len(gh.charged) == 1 and "check-runs" in gh.charged[0], gh.charged


def test_the_store_holds_no_token_and_only_its_owner_reads_it(monkeypatch, tmp_path: Path):
    repo = _checkout(tmp_path / "a")
    monkeypatch.setenv("GH_TOKEN", "ghs_SECRET-IN-ENV")
    monkeypatch.setattr(subprocess, "run", EtagGh([7]))
    _read(repo, 7)
    base = github_etags.root()
    files = list(base.glob("*/*"))
    assert len(files) == 4, files
    assert not any("SECRET" in f.read_text() for f in files)
    if os.name != "nt":
        for path in [base, *base.glob("*"), *files]:
            assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, path


def test_the_store_stays_within_its_size_limit(monkeypatch, tmp_path: Path):
    repo = _checkout(tmp_path / "a")
    monkeypatch.setattr(subprocess, "run", EtagGh(range(1, 21)))
    monkeypatch.setattr(github_etags, "PRUNE_EVERY", 1)
    monkeypatch.setattr(github_etags, "MAX_BYTES", 4000)
    for n in range(1, 21):
        _read(repo, n)
    kept = sum(f.stat().st_size for f in github_etags.root().glob("*/*"))
    assert 0 < kept <= 4000, kept


class ListingGh:
    """`GET /pulls` in pages of 100, newest-updated first, with ETags."""

    def __init__(self, count: int):
        self.rows = {n: {**_pull(n), "updated_at": f"2026-01-01T{n:08d}Z"}
                     for n in range(1, count + 1)}
        self.charged: list[int] = []

    def touch(self, n: int, stamp: int, **change):
        self.rows[n] = {**self.rows[n], **change, "updated_at": f"2026-02-01T{stamp:08d}Z"}

    def __call__(self, argv, timeout=120.0):
        query = argv[-1].partition("?")[2]
        args = dict(part.split("=", 1) for part in query.split("&"))
        rows = sorted((r for r in self.rows.values()
                       if args["state"] == "all" or r["state"] == args["state"]),
                      key=lambda r: r["updated_at"], reverse=True)
        page = int(args["page"])
        body = json.dumps(rows[(page - 1) * 100:page * 100])
        etag = f'"{hashlib.sha256(body.encode()).hexdigest()}"'
        if f"If-None-Match: {etag}" in argv:
            return subprocess.CompletedProcess(argv, 1, "HTTP/2.0 304 Not Modified\n\n",
                                               "gh: HTTP 304")
        self.charged.append(page)
        link = '\nLink: <x>; rel="next"' if page * 100 < len(rows) else ""
        return subprocess.CompletedProcess(
            argv, 0, f"HTTP/2.0 200 OK\nEtag: {etag}{link}\n\n{body}", "")


def _listing(repo: Path, gh: ListingGh, kind: str) -> list[dict]:
    rows, line = github_budget.listing(repo, kind, "number,title,state", 800, run=gh)
    assert rows is not None and line == ""
    return rows


_BAD_PAGE = {"etag": '"x"', "more": True, "full": True, "rows": [1]}

_LISTING_DAMAGE = {
    # GRPH-3384 bounce at 8f158f081: `[1, {...}]` raised AttributeError in the shortcut.
    "row_is_a_number": lambda entry: entry["rows"].insert(0, 1),
    "row_is_null": lambda entry: entry["rows"].insert(0, None),
    "row_is_text": lambda entry: entry["rows"].insert(0, "x"),
    "row_is_a_list": lambda entry: entry["rows"].insert(0, [{"number": 1}]),
    "number_is_a_list": lambda entry: entry["rows"][0].update(number=[1]),
    "number_is_text": lambda entry: entry["rows"][0].update(number="1"),
    "number_is_missing": lambda entry: entry["rows"][0].pop("number"),
    "title_is_a_list": lambda entry: entry["rows"][0].update(title=[1]),
    "rows_is_an_object": lambda entry: entry.update(rows={"0": entry["rows"][0]}),
    # `limit: "oops"` used to raise ValueError in `listing` before GitHub was asked.
    "limit_is_text": lambda entry: entry.update(limit="oops"),
    "limit_is_infinite": lambda entry: entry.update(limit=float("inf")),
    "limit_is_a_list": lambda entry: entry.update(limit=[800]),
    "etag_is_a_list": lambda entry: entry.update(etag=[1]),
    "etag_has_a_newline": lambda entry: entry.update(etag=entry["etag"] + "\nX-Other: 1"),
    "seen_is_text": lambda entry: entry.update(seen="x"),
    "seen_stamp_is_a_list": lambda entry: entry["seen"].update({"1": [1]}),
    "pages_is_text": lambda entry: entry.update(pages="x"),
    "page_is_a_number": lambda entry: entry.update(pages={"2": 1}),
    "page_row_is_a_number": lambda entry: entry.update(pages={"2": dict(_BAD_PAGE)}),
}


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("damage", sorted(_LISTING_DAMAGE))
def test_a_stored_listing_that_is_not_one_is_a_full_read(tmp_path: Path, damage, changed):
    """The file matches its hash; a field the walk reads is not what `listing` wrote.
    With nothing changed a 304 would answer from it; with one PR changed the page-1
    shortcut would lay page 1 over it. Either way every page is asked in full."""
    repo = _checkout(tmp_path / "a")
    gh = ListingGh(800)
    assert len(_listing(repo, gh, "all")) == 800
    assert _edit_store(lambda entry, _endpoint: _LISTING_DAMAGE[damage](entry)) == 1
    _new_process()
    github_rate._budget.identity = "octocat"
    gh.charged.clear()
    if changed:
        gh.touch(1, 1, title="changed")
    rows = _listing(repo, gh, "all")
    assert gh.charged == list(range(1, 9))
    assert sorted(r["number"] for r in rows) == list(range(1, 801))
    assert (rows[0]["title"] == "changed") is changed


def test_a_stored_listing_edited_in_place_is_not_used(tmp_path: Path):
    """A row's title is changed and the row is still a row. The file no longer matches
    its hash, so nothing is sent conditionally and the title is GitHub's."""
    repo = _checkout(tmp_path / "a")
    gh = ListingGh(800)
    want = _listing(repo, gh, "all")
    assert _edit_store(lambda entry, _endpoint: entry["rows"][0].update(title="edited"),
                       reseal=False) == 1
    _new_process()
    github_rate._budget.identity = "octocat"
    gh.charged.clear()
    assert _listing(repo, gh, "all") == want
    assert gh.charged == list(range(1, 9))


def test_a_stored_page_that_is_not_one_is_a_full_read(tmp_path: Path):
    """The open listing keeps its later pages. A stored page 2 holding `1` is damage."""
    repo = _checkout(tmp_path / "a")
    gh = ListingGh(250)
    want = _listing(repo, gh, "open")
    assert _edit_store(lambda entry, _endpoint: entry["pages"]["2"]["rows"].insert(0, 1)) == 1
    _new_process()
    github_rate._budget.identity = "octocat"
    gh.charged.clear()
    assert _listing(repo, gh, "open") == want
    assert gh.charged == [1, 2, 3]


@pytest.mark.parametrize("restart", [False, True])
def test_one_changed_pr_of_800_charges_one_page(monkeypatch, tmp_path: Path, restart):
    repo = _checkout(tmp_path / "a")
    gh = ListingGh(800)
    assert len(_listing(repo, gh, "all")) == 800
    assert gh.charged == list(range(1, 9))
    if restart:
        _new_process()
        github_rate._budget.identity = "octocat"
    gh.charged.clear()
    gh.touch(1, 1, title="changed")  # the oldest, on page 8
    rows = _listing(repo, gh, "all")
    assert gh.charged == [1]
    assert rows[0]["title"] == "changed" and len(rows) == 800
    assert sorted(r["number"] for r in rows) == list(range(1, 801))


@pytest.mark.parametrize("envelope", [True, False])
def test_a_changed_listing_that_says_304_is_not_a_304(tmp_path: Path, envelope):
    """The first row of a fresh page 1 is titled "Fix HTTP 304 handling". That is a 200,
    with the `--include` envelope or as bare JSON: the new rows are the answer."""
    repo = _checkout(tmp_path / "a")
    gh = ListingGh(5)

    def run(argv, timeout=120.0):
        done = gh(argv, timeout=timeout)
        if envelope or done.returncode != 0:
            return done
        return subprocess.CompletedProcess(argv, 0, done.stdout.split("\n\n", 1)[1], "")

    def titles():
        rows, line = github_budget.listing(repo, "all", "number,title", 5, run=run)
        assert rows is not None and line == ""
        return {r["number"]: r["title"] for r in rows}

    assert titles()[1] == "GRPH-1: work"
    gh.touch(1, 1, title=SAYS_304)
    assert titles()[1] == SAYS_304


@pytest.mark.parametrize("status, returncode, stderr, want", [
    (304, 1, "gh: HTTP 304", True),
    (304, 1, "", True),
    (0, 1, "gh: HTTP 304", True),     # no envelope to read: gh's own line
    (200, 0, "", False),
    (200, 0, "gh: HTTP 304", False),  # the status line that was parsed decides
    (200, 1, "gh: HTTP 304", False),
    (0, 0, "", False),                # bare JSON, whatever it says
    (0, 0, "gh: HTTP 304", False),
    (0, 1, "gh: Not Found (HTTP 404)", False),
    (0, 1, "gh: HTTP 3040", False),
])
def test_a_304_is_the_status_github_gave(status, returncode, stderr, want):
    done = subprocess.CompletedProcess(["gh"], returncode, json.dumps([{"title": SAYS_304}]),
                                       stderr)
    assert github_budget._not_modified(status, done) is want


def test_more_changes_than_a_page_holds_are_read_in_full(tmp_path: Path):
    repo = _checkout(tmp_path / "a")
    gh = ListingGh(300)
    _listing(repo, gh, "all")
    for n in range(1, 151):
        gh.touch(n, n, title="changed")
    gh.charged.clear()
    rows = _listing(repo, gh, "all")
    assert gh.charged == [1, 2, 3]
    assert sum(r["title"] == "changed" for r in rows) == 150


def test_an_open_pr_closed_on_a_later_page_leaves_the_listing(tmp_path: Path):
    repo = _checkout(tmp_path / "a")
    gh = ListingGh(250)
    _listing(repo, gh, "open")
    gh.charged.clear()
    _listing(repo, gh, "open")
    assert gh.charged == [1]  # page 1 is asked plainly; pages 2 and 3 are 304
    gh.rows[1] = {**gh.rows[1], "state": "closed"}
    assert 1 not in {r["number"] for r in _listing(repo, gh, "open")}


@pytest.mark.parametrize("title", ["", SAYS_304])
def test_a_merge_asks_github_for_the_head_right_before_it(monkeypatch, tmp_path: Path, title):
    repo = _checkout(tmp_path / "a")
    gh = EtagGh([7])
    monkeypatch.setattr(subprocess, "run", gh)
    assert propose.view(repo, "7")[0]["headRefOid"] == _sha(7)
    gh.pull(7)["head"]["sha"] = "8" * 40  # pushed within the reuse window
    if title:
        gh.pull(7)["title"] = title
    got = propose.merge(repo, "GRPH-7", "7", reviewed=_sha(7), green={_sha(7)})
    assert not got.ok and "8" * 12 in got.reason, got.reason
    assert not any(c[1:3] == ["pr", "merge"] for c in gh.calls)


def test_the_cycle_log_separates_charged_calls_from_free_ones(monkeypatch, tmp_path: Path):
    from gbfleet import observe
    repo = _checkout(tmp_path / "a")
    monkeypatch.setattr(subprocess, "run", EtagGh([7]))
    _read(repo, 7)
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda kind, **kw: seen.append((kind, kw)))
    with github_budget.meter(repo):
        _read(repo, 7)
        propose._gh(repo, "api", "repos/{owner}/{repo}/pulls/9")
    [fields] = [f for k, f in seen if k == "cycle"]
    assert (fields["calls_free"], fields["calls_charged"]) == (4, 1)
