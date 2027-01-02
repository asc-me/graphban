"""GRPH-3775: a ticket whose branch disagrees with its pull request is corrected or stuck.

A review row that names a branch which is not on the remote used to log
`review_branch_mismatch` and start no reviewer, leaving the item in review silently.
The drain now corrects the ticket to the open drain PR's branch when the recorded one
does not exist, leaves an existing branch alone and writes the disagreement and remedy
on the ticket, refuses a branch named after a rework folder whose checkout is on another
branch, and counts a review left without a reviewer as stuck with the reason.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import propose as propose_mod
from gbfleet import until as until_mod
from gbfleet import until_merge
from gbfleet import worktree as wt_mod
from gbfleet.supervisor import Limits
from gbfleet.until import _ci_attested
from tests.test_until import KEY, _clients, _factory

PR_URL = "https://github.com/o/r/pull/900"


class _Planner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.posts: list[dict] = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}

    def post_observation(self, **payload):
        self.posts.append(payload)
        return {"recorded": True}


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=check)
    return (done.stdout or "").strip()


def _repo(tmp_path: Path, *, remote: bool = False) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    if remote:
        bare = tmp_path / "remote.git"
        bare.mkdir()
        _git(bare, "init", "--bare", "-q")
        _git(repo, "remote", "add", "origin", str(bare))
        _git(repo, "push", "-q", "-u", "origin", "main")
    return repo


def _branch(repo: Path, name: str, parent: str = "main", *, push: bool = False) -> str:
    _git(repo, "checkout", "-q", "-B", name, parent)
    (repo / f"{name.replace('/', '_')}.txt").write_text(name + "\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", name)
    sha = _git(repo, "rev-parse", "HEAD")
    if push:
        _git(repo, "push", "-q", "-u", "origin", name)
    _git(repo, "checkout", "-q", "main")
    return sha


def _pr_row(branch: str, pr_branch: str, url: str = PR_URL, **extra) -> dict:
    row = {
        "id": "GRPH-3775",
        "status": "review",
        "branch": branch,
        "pr": url,
        "evidence": [{
            "kind": "url", "url": url,
            "detail": f"draft PR opened by gbfleet for {pr_branch}",
        }],
    }
    row.update(extra)
    return row


def _wire_pr(monkeypatch, pr_branch: str, head: str, *, state: str = "OPEN") -> None:
    monkeypatch.setattr(propose_mod, "view", lambda *_a, **_k: ({
        "state": state,
        "headRefName": pr_branch,
        "headRefOid": head,
        "title": "GRPH-3775: a review never starts",
        "body": f"Opened by `gbfleet` after reaping `{pr_branch}`.\n\nItems: GRPH-3775\n",
    }, ""))


@pytest.mark.parametrize("local_only", [False, True])
def test_missing_ticket_branch_is_corrected_from_its_open_drain_pr(
    tmp_path, monkeypatch, local_only,
):
    """Acceptance 1: the branch is not on the remote, an open drain PR is; correct and review.

    Sabotage: make reconcile return before `_correct_review_branch`; the row stays on the
    missing branch and is not ready for a reviewer.
    """
    repo = _repo(tmp_path, remote=True)
    ticket = "gb/old" if local_only else "gb/watch-prd-approved-shared-9-bounce"
    real = "gb/new" if local_only else "gb/watch-prd-approved-shared-a0065d-9"
    if local_only:
        _branch(repo, ticket)
    sha = _branch(repo, real, push=True)
    row = _pr_row(ticket, real)
    _wire_pr(monkeypatch, real, sha)
    planner = _Planner()
    asked: list[str] = []
    monkeypatch.setattr(until_merge, "ci_verdict",
                        lambda _repo, branch: (asked.append(branch) or ("green", sha, "")))
    events: list[tuple] = []
    monkeypatch.setattr(until_merge.observe, "emit",
                        lambda ev, **kw: events.append((ev, kw)))

    ready, waiting, blocked = _ci_attested(
        [row], repo, set(), planner=planner, agent_id="GRPH-P1")

    assert ready == [row] and waiting == [] and blocked == []
    assert row["branch"] == real
    assert asked == [real]
    assert not until_merge.ci_unattestable(row)
    updates = [args for tool, args in planner.calls if tool == "update_item"]
    assert updates and updates[0]["branch"] == real
    assert "is not on the remote" in updates[0]["evidence"][0]["detail"]
    assert any(ev == "review_branch_corrected" for ev, _ in events)


@pytest.mark.parametrize("remote", [False, True])
def test_existing_ticket_branch_that_differs_is_left_and_the_ticket_says_what_to_do(
    tmp_path, monkeypatch, remote,
):
    """Acceptance 2: the branch exists and differs; nothing changes, the ticket says why.

    Sabotage: skip `_note_branch_mismatch_on_ticket`; the ticket carries no remedy and the
    row is not counted as stuck.
    """
    repo = _repo(tmp_path, remote=remote)
    ticket = "gb/ticket-branch"
    other = "gb/pr-branch"
    ticket_sha = _branch(repo, ticket, push=remote)
    other_sha = _branch(repo, other, push=remote)
    row = _pr_row(ticket, other)
    _wire_pr(monkeypatch, other, other_sha)
    planner = _Planner()
    monkeypatch.setattr(until_merge, "ci_verdict",
                        lambda _repo, branch: ("green", ticket_sha, ""))
    monkeypatch.setattr(until_merge.observe, "emit", lambda *_a, **_k: None)

    _ci_attested([row], repo, set(), planner=planner, agent_id="GRPH-P1")

    assert row["branch"] == ticket
    updates = [args for tool, args in planner.calls if tool == "update_item"]
    assert updates and "branch" not in updates[0]
    note = updates[0]["evidence"][0]["detail"]
    assert ticket in note and other in note
    assert "Point the ticket at" in note and "move the pull request back" in note
    assert until_merge.ci_unattestable(row)
    stuck = until_merge.ci_stuck_detail(row)
    assert "review branch mismatch" in stuck
    assert ticket in stuck and other in stuck


def test_rework_folder_branch_is_not_accepted_from_a_worktree_on_another_branch(
    tmp_path, monkeypatch,
):
    """Acceptance 3: `gb/<wave>-<slot>-bounce` is a folder, not the branch it is checked out on.

    Sabotage: drop `worktree_folder_branch` from reconcile; the folder-named branch is
    accepted even though the `-bounce` checkout is on `gb/wave-host-9`.
    """
    repo = _repo(tmp_path)
    real = "gb/wave-host-9"
    bounce_folder = tmp_path / "wave-9-bounce"
    _git(repo, "worktree", "add", "-q", "-b", real, str(bounce_folder), "main")
    # The bogus folder-named branch even exists as a ref, which makes the old existence
    # test accept it. The child's worktree is on `real`, so the folder name is refused.
    _git(repo, "branch", "gb/wave-9-bounce", "main")
    sha = _git(repo, "rev-parse", real)

    assert wt_mod.worktree_folder_branch(repo, "gb/wave-9-bounce") == real
    assert wt_mod.worktree_folder_branch(repo, real) == ""

    row = _pr_row("gb/wave-9-bounce", real)
    _wire_pr(monkeypatch, real, sha)
    planner = _Planner()
    monkeypatch.setattr(until_merge, "ci_verdict",
                        lambda _repo, branch: ("green", sha, ""))
    monkeypatch.setattr(until_merge.observe, "emit", lambda *_a, **_k: None)

    ready, waiting, blocked = _ci_attested(
        [row], repo, set(), planner=planner, agent_id="GRPH-P1")

    assert ready == [row] and waiting == [] and blocked == []
    assert row["branch"] == real
    updates = [args for tool, args in planner.calls if tool == "update_item"]
    assert updates and updates[0]["branch"] == real
    assert "worktree folder" in updates[0]["evidence"][0]["detail"]


def test_a_review_left_without_a_reviewer_is_counted_stuck_with_the_reason(
    tmp_path, monkeypatch,
):
    """Acceptance 4: a missing branch with no drain PR is stuck, naming the reason.

    Sabotage: return the row as ready instead of waiting; a reviewer is spawned for a
    branch nobody can read and the drain reports unsigned instead of citing the reason.
    """
    repo = _repo(tmp_path, remote=True)
    row = {"id": "GRPH-3775", "status": "review", "branch": "gb/never-existed"}
    planner = _Planner()
    monkeypatch.setattr(until_merge.observe, "emit", lambda *_a, **_k: None)

    ready, waiting, blocked = _ci_attested(
        [row], repo, set(), planner=planner, agent_id="GRPH-P1")

    assert ready == [] and waiting == [row] and blocked == []
    updates = [args for tool, args in planner.calls if tool == "update_item"]
    assert updates
    note = updates[0]["evidence"][0]["detail"]
    assert "is not on the remote" in note and "no reviewer can read it" in note
    assert until_merge.ci_unattestable(row)
    assert "review branch mismatch" in until_merge.ci_stuck_detail(row)
    assert "gb/never-existed" in until_merge.ci_stuck_detail(row)


def test_a_checkout_that_was_not_asked_is_unknown_not_missing(tmp_path, monkeypatch):
    """A directory that is not a checkout, and a checkout with no remote, are not missing.

    Sabotage: report either as missing. `_ci_attested` then writes a mismatch note and
    skips the CI split, which is the red the fleet suite hit on a local `git_repo`.
    """
    assert until_merge._branch_exists_on_remote_or_local(tmp_path, "gb/absent") == "unknown"
    repo = _repo(tmp_path)
    assert until_merge._branch_exists_on_remote_or_local(repo, "gb/absent") == "unknown"
    assert wt_mod.worktree_folder_branch(tmp_path, "gb/absent") == ""

    row = {"id": "GRPH-1", "branch": "gb/x", "status": "review"}
    planner = _Planner()
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *_a: ("green", "a" * 40, ""))
    monkeypatch.setattr(until_merge.observe, "emit", lambda *_a, **_k: None)
    ready, waiting, blocked = _ci_attested(
        [row], repo, set(), planner=planner, agent_id="GRPH-P1")
    assert ready == [row] and waiting == [] and blocked == []
    assert planner.calls == []


def test_a_late_push_reopens_review_under_the_same_branch_name(tmp_path, monkeypatch):
    repo = _repo(tmp_path, remote=True)
    row = {"id": "GRPH-3775", "status": "review", "branch": "gb/later"}
    planner = _Planner()
    logged = set()
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *_: ("green", "a" * 40, ""))

    assert _ci_attested([row], repo, logged, planner=planner) == ([], [row], [])
    assert until_merge.ci_unattestable(row)
    evidence = list(row["evidence"])
    _git(repo, "push", "-q", "origin", "main:refs/heads/gb/later")

    assert _ci_attested([row], repo, logged, planner=planner) == ([row], [], [])
    assert not until_merge.ci_unattestable(row)
    assert row["evidence"] == evidence

    # The same note becomes relevant again if the branch disappears.
    _git(repo, "push", "-q", "origin", "--delete", "gb/later")
    assert _ci_attested([row], repo, logged, planner=planner) == ([], [row], [])
    assert until_merge.ci_unattestable(row)


@pytest.mark.parametrize("head_kind", ["same", "descendant", "remote-only"])
def test_review_resumes_when_the_pr_matches_or_descends_from_the_ticket(
    tmp_path, monkeypatch, head_kind,
):
    repo = _repo(tmp_path, remote=head_kind == "remote-only")
    ticket = "gb/ticket"
    ticket_sha = _branch(repo, ticket, push=head_kind == "remote-only")
    other = "gb/other"
    row = _pr_row(ticket, other)
    _wire_pr(monkeypatch, other, _branch(repo, other))
    planner = _Planner()
    asked = []

    def verdict(_, branch):
        asked.append(branch)
        return "green", _git(repo, "rev-parse", wt_mod.branch_ref(repo, branch)), ""

    monkeypatch.setattr(until_merge, "ci_verdict", verdict)
    _ci_attested([row], repo, set(), planner=planner)
    assert until_merge.ci_unattestable(row)
    evidence = list(row["evidence"])

    branch = ticket if head_kind == "same" else "gb/descendant"
    head = ticket_sha if branch == ticket else _branch(repo, branch, ticket)
    if head_kind == "remote-only":
        _git(repo, "branch", "-D", ticket)
    _wire_pr(monkeypatch, branch, head)
    assert _ci_attested([row], repo, set(), planner=planner) == ([row], [], [])
    assert asked[-1] == branch
    assert not until_merge.ci_unattestable(row)
    assert row["branch"] == ticket
    assert row["evidence"] == evidence


def test_a_fresh_drain_rechecks_a_stuck_note_before_filtering_reviewers(
    tmp_path, monkeypatch, scripts, state,
):
    repo = _repo(tmp_path, remote=True)
    row = {"id": "GRPH-3775", "status": "review", "branch": "gb/later",
           "claimed_by": "GRPH-A1", "review_claimed_by": ""}
    assert _ci_attested([row], repo, set(), planner=_Planner()) == ([], [row], [])
    sha = _branch(repo, row["branch"], push=True)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *_: ("green", sha, ""))
    workspace = tmp_path / "ws"
    roles = []
    planner, supervisor = _clients(workspace, review=[row], minted_roles=roles)
    result = until_mod.run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert roles, result.detail
