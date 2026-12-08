"""GRPH-2354 — the worktree rule for `gban clean`."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from gban import clean_worktrees as cw


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-b", "main")
    git(r, "config", "user.email", "t@t")
    git(r, "config", "user.name", "t")
    (r / "f").write_text("1")
    git(r, "add", "f")
    git(r, "commit", "-m", "one")
    return r


def add(repo, name, *extra):
    p = repo.parent / name
    git(repo, "worktree", "add", *extra, str(p))
    return p


def kw(**o):
    return dict(base_ref="main", **o)


def test_dirty_worktree_never_removed(repo):
    p = add(repo, "wt", "--detach")
    (p / "new").write_text("x")
    v = cw.remove(repo, str(p), **kw())
    assert not v.removable and "uncommitted" in v.reason
    assert p.exists()


def test_clean_detached_on_base_removed_with_git(repo):
    p = add(repo, "wt", "--detach")
    v = cw.remove(repo, str(p), **kw())
    assert v.removable and not p.exists()
    assert str(p) not in git(repo, "worktree", "list")


def test_detached_off_base_kept(repo):
    p = add(repo, "wt", "--detach")
    (p / "f").write_text("2")
    git(p, "commit", "-am", "two")
    v = cw.remove(repo, str(p), **kw())
    assert not v.removable and p.exists()


def test_checked_out_branch_kept_when_branch_rule_says_no(repo):
    p = add(repo, "wt", "-b", "gb/x")
    v = cw.remove(repo, str(p), **kw(branch_removable=lambda b: False))
    assert not v.removable and p.exists()
    assert "gb/x" in git(repo, "branch", "--list")


def test_branch_rule_yes_removes_worktree_not_branch(repo):
    p = add(repo, "wt", "-b", "gb/x")
    v = cw.remove(repo, str(p), **kw(branch_removable=lambda b: True))
    assert v.removable and not p.exists()


def test_no_branch_rule_fails_closed(repo):
    p = add(repo, "wt", "-b", "gb/x")
    assert not cw.remove(repo, str(p), **kw()).removable


def test_branch_rule_error_fails_closed(repo):
    p = add(repo, "wt", "-b", "gb/x")

    def boom(b):
        raise RuntimeError("gh down")

    v = cw.remove(repo, str(p), **kw(branch_removable=boom))
    assert not v.removable and "gh down" in v.reason


def test_locked_kept(repo):
    p = add(repo, "wt", "--detach")
    git(repo, "worktree", "lock", str(p))
    v = cw.remove(repo, str(p), **kw())
    assert not v.removable and v.reason == "locked"


def test_live_child_kept(repo):
    p = add(repo, "wt", "--detach")
    v = cw.remove(repo, str(p), **kw(live_paths=[str(p)]))
    assert not v.removable and "live child" in v.reason


def test_scratchpad_root_and_under_kept(repo, tmp_path):
    root = tmp_path / "claude-501" / "proj" / "sess" / "scratchpad"
    root.mkdir(parents=True)
    git(repo, "worktree", "add", "--detach", str(root))  # at the root itself
    under = root / "inner"
    git(repo, "worktree", "add", "--detach", str(under))
    for p in (root, under):
        v = cw.remove(repo, str(p), **kw(extra_roots=[str(tmp_path / "claude-*/**/scratchpad")]))
        assert not v.removable and v.reason == "in an agent scratchpad"


def test_configured_root_protects_and_unlisted_does_not(repo, tmp_path):
    p = add(repo, "wt", "--detach")
    assert cw.remove(repo, str(p), **kw(extra_roots=[str(tmp_path / "wt")])).reason == "in an agent scratchpad"
    assert cw.remove(repo, str(p), **kw(extra_roots=[str(tmp_path / "other")])).removable


def test_invalid_glob_stops_before_removal(repo):
    p = add(repo, "wt", "--detach")
    with pytest.raises(cw.InvalidScratchpadRoot) as e:
        cw.scan(repo, **kw(extra_roots=["/tmp/[bad"]))
    assert "/tmp/[bad" in str(e.value)
    with pytest.raises(cw.InvalidScratchpadRoot):
        cw.remove(repo, str(p), **kw(extra_roots=["/tmp/[bad"]))
    assert p.exists()


def test_main_worktree_and_unregistered_kept(repo, tmp_path):
    assert not cw.remove(repo, str(repo), **kw()).removable
    assert cw.remove(repo, str(tmp_path / "nope"), **kw()).reason == "no longer a registered worktree"


def test_recheck_just_before_removal_sees_change(repo):
    p = add(repo, "wt", "--detach")
    assert cw.scan(repo, **kw())[1].removable
    (p / "late").write_text("x")  # dirtied after the scan
    assert not cw.remove(repo, str(p), **kw()).removable and p.exists()


def test_unreadable_base_fails_closed(repo):
    p = add(repo, "wt", "--detach")
    v = cw.remove(repo, str(p), base_ref="origin/nope")
    assert not v.removable and "cannot decide" in v.reason
