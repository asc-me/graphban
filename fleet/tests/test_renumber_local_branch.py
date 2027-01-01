"""The local branch follows a migration renumber push (GRPH-3571).

Sabotage: drop the `_follow` call -> the follows and resumed tests fail; drop the old value
from its `update-ref` -> the own-commits test fails; drop the `_checkout_of` check -> the
worktree test fails.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import migration_renumber as renumber
from gbfleet import worktree as wt_mod

from tests.test_migration_renumber import _git, _remote_sha, _second_pr

_BRANCH = "gb/w-1"


def _renumber(repo: Path, head: str) -> str:
    got = renumber.renumber_for_merge(repo, "origin/main", head, _BRANCH)
    assert got.action == "pushed", got.reason
    assert _remote_sha(repo) == got.sha
    return got.sha


def _local(repo: Path) -> str:
    return _git(repo, "rev-parse", f"refs/heads/{_BRANCH}")


def test_a_local_branch_at_the_old_head_follows_the_push(tmp_path):
    repo, reviewed = _second_pr(tmp_path)
    assert _local(repo) == reviewed

    sha = _renumber(repo, reviewed)

    assert _local(repo) == sha


def test_rework_after_a_bounce_is_pushed_to_the_same_branch(tmp_path):
    repo, reviewed = _second_pr(tmp_path)
    sha = _renumber(repo, reviewed)

    # `resume_bounced` merges in its own git call, so the identity must live in the repo config
    # (a CI runner has no global one).
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    tree = tmp_path / "bounced"
    resumed = wt_mod.resume_bounced(repo, tree, _BRANCH, "origin/main")
    assert resumed.branch == _BRANCH
    (tree / "rework.txt").write_text("fixed\n")
    _git(tree, "add", "rework.txt")
    _git(tree, "commit", "-qm", "rework")
    _git(tree, "push", "-q", "origin", _BRANCH)

    _git(tree, "merge-base", "--is-ancestor", sha, _remote_sha(repo))
    assert "--moved" not in _git(repo, "ls-remote", "--heads", "origin")


def test_a_local_branch_with_its_own_commits_is_left(tmp_path):
    repo, reviewed = _second_pr(tmp_path)
    _git(repo, "checkout", "-q", _BRANCH)
    (repo / "unpushed.txt").write_text("mine\n")
    _git(repo, "add", "unpushed.txt")
    _git(repo, "commit", "-qm", "unpushed")
    own = _local(repo)
    _git(repo, "checkout", "-q", "main")

    _renumber(repo, reviewed)

    assert _local(repo) == own


def test_a_local_branch_checked_out_in_a_worktree_is_not_moved(tmp_path):
    repo, reviewed = _second_pr(tmp_path)
    tree = tmp_path / "live"
    _git(repo, "worktree", "add", "-q", str(tree), _BRANCH)

    _renumber(repo, reviewed)

    assert _local(repo) == reviewed
    assert _git(tree, "status", "--porcelain") == ""
