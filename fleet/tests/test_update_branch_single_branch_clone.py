"""GRPH-3331: `_update_branch` must read a PR's base at the remote's tip, even when the
clone is single-branch and the base is not the default branch.

The fetch used the bare branch name and the conflict prediction then read
`origin/<base_ref>`. In a clone whose only refspec is main's, a bare-name fetch of a
non-default base (a backport PR's `stable`) lands in FETCH_HEAD only: the tracking ref
stays stale or absent, and `rebase_conflicts` answers against the wrong commit — here,
a real file conflict reads as "no conflicts" and the item is skipped instead of bounced
naming the files. The fetch now carries an explicit destination refspec, which updates
the tracking ref without touching the clone's configured refspec.

Sabotage: in `_update_branch`, put back the bare-name fetch
(`["git", "fetch", "origin", base_ref]`). Both tests fail: the stale ref keeps pointing
at the old base and the absent ref is never created, so `conflicts` is empty and the
result is `skipped`.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import gbfleet.propose as propose

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]
_REFSPEC = "+refs/heads/main:refs/remotes/origin/main"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if done.returncode != 0:
        raise AssertionError(f"git {args} failed: {done.stderr}")
    return done.stdout


def _single_branch_clone(tmp_path: Path) -> tuple[Path, Path, str]:
    """A bare origin with `main` and `stable`, and a clone whose only refspec is main's.

    The PR head branch changes shared.txt one way and is pushed; `stable` starts at the
    same base commit. Returns (origin, clone, head sha).
    """
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True)
    (seed / "shared.txt").write_text("base\n")
    _git(seed, "add", "-A")
    _git(seed, *_CFG, "commit", "-qm", "base")
    _git(seed, "push", "-q", "origin", "main")
    _git(seed, "push", "-q", "origin", "HEAD:refs/heads/stable")

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--no-local", "--single-branch", "--branch", "main",
         str(origin), str(clone)],
        check=True,
    )
    assert _git(clone, "config", "--get-all", "remote.origin.fetch").splitlines() == [_REFSPEC]
    _git(clone, "checkout", "-q", "-b", "gb/w-1")
    (clone / "shared.txt").write_text("branch change\n")
    _git(clone, "add", "-A")
    _git(clone, *_CFG, "commit", "-qm", "GRPH-1: branch edit")
    head = _git(clone, "rev-parse", "HEAD").strip()
    _git(clone, "push", "-q", "origin", "HEAD:refs/heads/gb/w-1")
    return origin, clone, head


def _stable_moves(origin: Path, tmp_path: Path) -> str:
    """One commit on the remote's `stable`, conflicting with the PR head's edit."""
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
    _git(other, "checkout", "-q", "stable")
    (other / "shared.txt").write_text("stable change\n")
    _git(other, "add", "-A")
    _git(other, *_CFG, "commit", "-qm", "stable edit")
    _git(other, "push", "-q", "origin", "stable")
    return _git(other, "rev-parse", "HEAD").strip()


@pytest.fixture
def forge_refuses(monkeypatch):
    """`gh pr update-branch` fails without naming a conflict, so only git's own
    merge-tree answer against the fetched base can report the conflicting files."""
    def fake(repo, *args, timeout=60.0):
        return subprocess.CompletedProcess(["gh", *args], 1, "",
                                           "could not update the branch\n")
    monkeypatch.setattr(propose, "_gh", fake)


def _update(clone: Path, head: str) -> propose.Merged:
    return propose._update_branch(clone, "GRPH-1", "1", "https://example.test/pull/1",
                                  "stable", head, [])


def test_a_stale_base_ref_is_refreshed_to_the_remote_tip(tmp_path, forge_refuses):
    """THE CHECK. An earlier fetch left `origin/stable` at the old base; the remote has
    since moved it onto a commit that conflicts with the PR head. The conflict prediction
    must read the new tip and bounce naming the file, not skip against the stale base."""
    origin, clone, head = _single_branch_clone(tmp_path)
    _git(clone, "fetch", "-q", "origin", "+refs/heads/stable:refs/remotes/origin/stable")
    stale = _git(clone, "rev-parse", "origin/stable").strip()
    tip = _stable_moves(origin, tmp_path)
    assert stale != tip

    done = _update(clone, head)

    assert done.conflicts == ("shared.txt",)
    assert not done.skipped
    assert "rebase onto the base conflicts" in done.reason
    assert _git(clone, "rev-parse", "origin/stable").strip() == tip
    assert _git(clone, "config", "--get-all", "remote.origin.fetch").splitlines() == [_REFSPEC]


def test_an_absent_base_ref_is_created_by_the_fetch(tmp_path, forge_refuses):
    """The clone never fetched `stable` at all, so the tracking ref does not exist. The
    fetch must create it at the remote's tip; today merge-tree cannot even read the base
    and the real conflict is reported as a skip."""
    origin, clone, head = _single_branch_clone(tmp_path)
    tip = _stable_moves(origin, tmp_path)
    probe = subprocess.run(["git", "rev-parse", "--verify", "-q", "origin/stable"],
                           cwd=clone, capture_output=True, text=True)
    assert probe.returncode != 0, "the single-branch clone already had origin/stable"

    done = _update(clone, head)

    assert done.conflicts == ("shared.txt",)
    assert not done.skipped
    assert "rebase onto the base conflicts" in done.reason
    assert _git(clone, "rev-parse", "origin/stable").strip() == tip
    assert _git(clone, "config", "--get-all", "remote.origin.fetch").splitlines() == [_REFSPEC]
