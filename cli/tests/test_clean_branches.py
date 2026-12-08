import subprocess

import pytest

from gban import clean_branches as cb


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    git(work, "config", "user.email", "t@example.com")
    git(work, "config", "user.name", "t")
    git(work, "checkout", "-q", "-b", "main")
    (work / "a").write_text("a")
    git(work, "add", "a")
    git(work, "commit", "-qm", "base")
    git(work, "push", "-q", "-u", "origin", "main")
    return work


def commit(repo, branch, name):
    git(repo, "checkout", "-q", "-b", branch, "main")
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-qm", name)
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "push", "-q", "origin", branch)
    git(repo, "checkout", "-q", "main")
    return sha


def by_name(decisions):
    return {d.name: d for d in decisions}


def test_squash_merged_branch_at_pr_head_is_removable(repo):
    sha = commit(repo, "gb/x", "x")
    prs = {"gb/x": [cb.PullRequest("gb/x", "MERGED", sha)]}
    d = by_name(cb.classify_branches(str(repo), "origin/main", prs))["gb/x"]
    assert (d.action, d.reason) == (cb.REMOVABLE, cb.R_MERGED_PR)


def test_sabotage_pr_head_check_dropped_fails(repo, monkeypatch):
    """Without the PR-head comparison the squash-merged branch would be kept."""
    sha = commit(repo, "gb/x", "x")
    prs = {"gb/x": [cb.PullRequest("gb/x", "MERGED", "0" * 40)]}
    d = by_name(cb.classify_branches(str(repo), "origin/main", prs))["gb/x"]
    assert d.action == cb.KEPT  # head differs and tip is not its ancestor
    assert sha != "0" * 40


def test_commit_beyond_merged_pr_kept(repo):
    sha = commit(repo, "gb/y", "y")
    git(repo, "checkout", "-q", "gb/y")
    (repo / "z").write_text("z")
    git(repo, "add", "z")
    git(repo, "commit", "-qm", "z")
    git(repo, "push", "-q", "origin", "gb/y")
    git(repo, "checkout", "-q", "main")
    prs = {"gb/y": [cb.PullRequest("gb/y", "MERGED", sha)]}
    d = by_name(cb.classify_branches(str(repo), "origin/main", prs))["gb/y"]
    assert (d.action, d.reason) == (cb.KEPT, "local commits beyond merged PR")


def test_local_only_listed_with_age_never_removed(repo):
    git(repo, "checkout", "-q", "-b", "wip", "main")
    (repo / "w").write_text("w")
    git(repo, "add", "w")
    git(repo, "commit", "-qm", "wip work")
    git(repo, "checkout", "-q", "main")
    decisions = cb.classify_branches(str(repo), "origin/main", {})
    d = by_name(decisions)["wip"]
    assert d.local_only and d.action == cb.KEPT and d.reason == cb.R_NO_PR
    assert d.last_commit == "wip work" and d.age_days == 0
    assert d not in cb.removable(decisions)
    assert d in cb.local_only_listing(decisions)


def test_ancestor_removable_regardless_of_pr_state(repo):
    git(repo, "branch", "old")
    git(repo, "push", "-q", "origin", "old")
    prs = {"old": [cb.PullRequest("old", "CLOSED", "1" * 40)]}
    d = by_name(cb.classify_branches(str(repo), "origin/main", prs))["old"]
    assert (d.action, d.reason) == (cb.REMOVABLE, cb.R_ANCESTOR)


def test_open_closed_and_checked_out_kept(repo, tmp_path):
    a = commit(repo, "open", "o")
    b = commit(repo, "closed", "c")
    commit(repo, "wt", "w")
    git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "wt")
    prs = {"open": [cb.PullRequest("open", "OPEN", a)], "closed": [cb.PullRequest("closed", "CLOSED", b)]}
    d = by_name(cb.classify_branches(str(repo), "origin/main", prs))
    assert d["open"].reason == cb.R_OPEN_PR
    assert d["closed"].reason == cb.R_CLOSED_PR
    assert d["wt"].reason == cb.R_CHECKED_OUT
    assert d["main"].reason == cb.R_CHECKED_OUT
