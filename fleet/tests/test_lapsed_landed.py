"""The probe that reads a moved branch whose work already landed (GRPH-2677).

`heartbeat.merged_landed(repo)` answers `DrainLeases.landed`: True when the branch's PR is
MERGED and the remote head's tree is exactly the merge commit's tree, False when the forge or
git could be read and says otherwise, None when any of it could not be read.

Real git against a local bare remote — the trees are compared by git, not by a stand-in. `gh`
is the recorded fake the propose tests use; every non-`gh` call passes through to the real
binary, so the fetches and tree reads are the production ones.

Sabotage: compare commit SHAS instead of trees and the identical-tree test goes red (a squash
merge is a different commit); answer True without comparing and the unique-work test goes red;
compare whole trees only and the main-moved-before-the-squash test goes red (GRPH-2989).
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import heartbeat
from gbfleet import propose as propose_mod

BRANCH = "gb/wave-9"
URL = "https://github.com/o/r/pull/3463"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          check=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A clone with a bare remote and a recorded origin HEAD, so `default_ref` resolves."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test")
    (root / "README.md").write_text("x\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "first")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], cwd=tmp_path,
                   capture_output=True, check=True)
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "-q", "origin", "main")
    _git(root, "fetch", "--quiet", "origin")
    _git(root, "remote", "set-head", "origin", "-a")
    return root


def _work_and_merge(repo: Path) -> tuple[str, str]:
    """The incident's shape: work on a branch, squash-merged into trunk. Returns the branch
    head the lease holder reported, and the squash commit on trunk."""
    _git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "feature.py").write_text("print(1)\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-qm", "GRPH-1: the work")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", BRANCH)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--squash", BRANCH)
    _git(repo, "commit", "-qm", "GRPH-1: the work (#3463)")
    merge = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    return head, merge


def _move(repo: Path, head: str, *, same_tree: bool) -> str:
    """Move the branch past the reported head, as a host does after the lease lapsed: either
    a byte-identical-tree commit (the CI rerun) or unique work nobody merged."""
    if same_tree:
        tree = _git(repo, "rev-parse", f"{head}^{{tree}}")
        new = _git(repo, "commit-tree", tree, "-p", head, "-m", "rerun CI, identical tree")
        _git(repo, "update-ref", f"refs/heads/{BRANCH}", new)
    else:
        _git(repo, "checkout", "-q", BRANCH)
        (repo / "extra.py").write_text("print(2)\n", encoding="utf-8")
        _git(repo, "add", "extra.py")
        _git(repo, "commit", "-qm", "more work nobody merged")
        new = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", BRANCH)
    return new


class _Gh:
    """`pr list --head … --state all` and `pr view <url>`; git passes through to the real one."""

    def __init__(self, real, *, state="MERGED", merge_oid="", head_oid="",
                 listed=True, list_exit=0):
        self.real, self.state, self.merge_oid = real, state, merge_oid
        self.head_oid, self.listed, self.list_exit = head_oid, listed, list_exit
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kw):
        if not argv or argv[0] != "gh":
            return self.real(argv, **kw)
        self.calls.append(argv)
        verb = " ".join(argv[1:3])
        if verb == "pr list":
            rows = ([{"url": URL, "state": self.state, "number": 3463,
                      "headRefOid": self.head_oid}] if self.listed else [])
            return subprocess.CompletedProcess(argv, self.list_exit, json.dumps(rows),
                                               "" if self.list_exit == 0 else "gh: no credential")
        if verb == "pr view":
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "url": URL, "state": self.state, "number": 3463,
                "mergeCommit": {"oid": self.merge_oid} if self.merge_oid else None}), "")
        raise AssertionError(f"unexpected gh call: {argv}")


@pytest.fixture()
def gh(monkeypatch):
    real = subprocess.run

    def _wire(**kw):
        fake = _Gh(real, **kw)
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        monkeypatch.setattr(propose_mod.subprocess, "run", fake)
        return fake

    return _wire


def test_a_merged_pr_with_an_identical_tree_reads_landed(repo, gh):
    """Acceptance: the lease lapsed, the branch moved, the PR merged with an identical tree —
    the probe says landed, so `acquire` takes the cluster instead of holding it."""
    head, merge = _work_and_merge(repo)
    _move(repo, head, same_tree=True)
    gh(state="MERGED", merge_oid=merge, head_oid=head)
    assert heartbeat.merged_landed(repo)(BRANCH, head) is True


def test_a_merged_pr_but_unique_work_past_it_reads_not_landed(repo, gh):
    """The control: the branch moved to work NO merge carries. The trees differ, so the hold
    stands — a merged PR alone is not enough."""
    head, merge = _work_and_merge(repo)
    _move(repo, head, same_tree=False)
    gh(state="MERGED", merge_oid=merge, head_oid=head)
    assert heartbeat.merged_landed(repo)(BRANCH, head) is False


def test_an_open_pr_reads_not_landed(repo, gh):
    head, merge = _work_and_merge(repo)
    _move(repo, head, same_tree=True)
    gh(state="OPEN", merge_oid="", head_oid=head)
    assert heartbeat.merged_landed(repo)(BRANCH, head) is False


def test_an_unreadable_forge_reads_unknown(repo, gh):
    head, _merge = _work_and_merge(repo)
    _move(repo, head, same_tree=True)
    gh(list_exit=1)
    assert heartbeat.merged_landed(repo)(BRANCH, head) is None


def test_no_pr_for_the_branch_reads_unknown(repo, gh):
    head, _merge = _work_and_merge(repo)
    _move(repo, head, same_tree=True)
    gh(listed=False)
    assert heartbeat.merged_landed(repo)(BRANCH, head) is None


def test_a_merge_commit_this_clone_cannot_read_is_unknown(repo, gh):
    """The forge names a merge commit no fetch brings here: the trees cannot be compared, and
    an unread comparison is not a match."""
    head, _merge = _work_and_merge(repo)
    _move(repo, head, same_tree=True)
    gh(state="MERGED", merge_oid="f" * 40, head_oid=head)
    assert heartbeat.merged_landed(repo)(BRANCH, head) is None


def _main_moves(repo: Path, name: str) -> None:
    """Unrelated work reaches trunk first, as it does on a busy main (GRPH-2989)."""
    _git(repo, "checkout", "-q", "main")
    (repo / name).write_text("other work\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"other work: {name}")
    _git(repo, "push", "-q", "origin", "main")


def _work_then_main_moves_then_merge(repo: Path) -> tuple[str, str]:
    """The GRPH-2989 incident's shape: the branch's head, then an unrelated commit on trunk,
    then the squash. The squash's tree carries that other work; the head's tree does not."""
    _git(repo, "checkout", "-q", "-b", BRANCH)
    (repo / "feature.py").write_text("print(1)\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-qm", "GRPH-1: the work")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", BRANCH)
    _main_moves(repo, "other.py")
    _git(repo, "merge", "--squash", BRANCH)
    _git(repo, "commit", "-qm", "GRPH-1: the work (#3463)")
    merge = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    return head, merge


def test_main_moved_before_the_squash_still_reads_landed(repo, gh):
    """Acceptance (GRPH-2989): main gained an unrelated commit between the branch head and the
    squash. The trees differ by that other work alone, so the head has landed."""
    head, merge = _work_then_main_moves_then_merge(repo)
    assert _git(repo, "rev-parse", f"{head}^{{tree}}") != _git(repo, "rev-parse",
                                                               f"{merge}^{{tree}}")
    gh(state="MERGED", merge_oid=merge, head_oid=head)
    assert heartbeat.merged_landed(repo)(BRANCH, head) is True


def test_main_moved_and_the_branch_gained_work_after_the_squash_reads_not_landed(repo, gh):
    """Acceptance (GRPH-2989): the branch gained a commit after its PR was squash-merged, and
    main moved too. Replaying the head onto the squash's parent does not give the squash's
    tree, so the hold stands."""
    head, merge = _work_then_main_moves_then_merge(repo)
    new = _move(repo, head, same_tree=False)
    _main_moves(repo, "later.py")
    gh(state="MERGED", merge_oid=merge, head_oid=head)
    assert heartbeat.merged_landed(repo)(BRANCH, new) is False


def test_a_head_that_conflicts_with_the_squash_parent_reads_not_landed(repo, gh):
    """The branch moved to a change of a file trunk also changed: the replay conflicts, and a
    conflict is work the merge does not carry."""
    head, merge = _work_then_main_moves_then_merge(repo)
    _git(repo, "checkout", "-q", BRANCH)
    (repo / "other.py").write_text("conflicting\n", encoding="utf-8")
    _git(repo, "add", "other.py")
    _git(repo, "commit", "-qm", "touches what trunk touched")
    _git(repo, "push", "-q", "origin", BRANCH)
    gh(state="MERGED", merge_oid=merge, head_oid=head)
    assert heartbeat.merged_landed(repo)(BRANCH, head) is False
