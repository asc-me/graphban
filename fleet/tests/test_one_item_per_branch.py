"""A worker's second claim does not ride on the first item's branch (GRPH-1407).

Wave p59h: a bound child committed GRPH-1359, moved it to review, claimed GRPH-1399 and
committed on the same branch. The PR opened under GRPH-1399 carried both items' files.

Sabotage: restore `held_items` in `_propose` and the first test fails; drop the
`foreign_commits` check in `propose_branch` and the second fails.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import propose as propose_mod
from gbfleet import worktree as wt_mod
from gbfleet.supervisor import Wave, _propose, propose_branch
from gbfleet.worktree import Worktree


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                          text=True).stdout


def _commit(repo: Path, path: str, subject: str) -> str:
    (repo / path).write_text(subject + "\n", encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", subject)
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def forge(git_repo, tmp_path, monkeypatch):
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", "main:main")
    _git(git_repo, "fetch", "-q", "origin")
    opened: list[tuple[str, str]] = []
    monkeypatch.setattr(wt_mod, "default_ref", lambda repo, remote: "origin/main")

    def propose(repo, branch, base, *, title, body):
        opened.append((branch, title))
        return propose_mod.Proposed(branch=branch, url=f"https://x/pull/{len(opened)}", ok=True)

    monkeypatch.setattr(propose_mod, "propose", propose)
    return git_repo, opened


class _Ledger:
    def call(self, tool, **kw):
        return {}

    def post_observation(self, **kw):
        return {"recorded": True}


def test_a_child_that_claimed_a_second_item_ends_on_one_branch_per_item(forge):
    repo, opened = forge
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    _commit(repo, "a.py", "GRPH-1359: first")
    _commit(repo, "b.py", "GRPH-1399: second")
    _git(repo, "checkout", "-q", "main")
    # The roster's last reading holds only the second item; the first went to review.
    child = SimpleNamespace(assigned={"item": "GRPH-1359"}, ever_held=["GRPH-1359", "GRPH-1399"],
                            held_items=["GRPH-1399"])
    wave = Wave()
    tree = Worktree(path=repo, branch="gb/w-1", repo=repo, base="origin/main")
    _propose(wave, tree, client=_Ledger(), child=child)

    assert [b for b, _ in opened] == ["gb/w-1--GRPH-1359", "gb/w-1--GRPH-1399"], wave.failures
    assert _git(repo, "diff", "--name-only", "main", "gb/w-1--GRPH-1359").split() == ["a.py"]
    assert _git(repo, "diff", "--name-only", "main", "gb/w-1--GRPH-1399").split() == ["b.py"]


def test_propose_refuses_a_branch_with_another_items_commit_and_names_both(forge):
    repo, opened = forge
    _git(repo, "checkout", "-q", "-b", "gb/w-2")
    first = _commit(repo, "a.py", "GRPH-1359: first")
    _commit(repo, "b.py", "GRPH-1399: second")
    _git(repo, "checkout", "-q", "main")
    wave = Wave()
    propose_branch(wave, repo, "gb/w-2", ["GRPH-1399"], client=_Ledger())

    assert opened == []
    reason = wave.unproposed["gb/w-2"]
    assert "GRPH-1399" in reason and "GRPH-1359" in reason and first[:12] in reason
