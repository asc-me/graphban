"""GRPH-2888: a resumed branch is measured from the trunk it holds, before and after the child
merges the trunk itself.

**What went wrong.** GRPH-2886 was bounced as conflicting with origin/main. `resume_bounced`
left the merge to the child and recorded the new trunk commit as the base. The gate ran while
the child was still working, on a branch that did not contain that base, and read every file
the trunk had changed as this branch's. At reap the branch measured clean, but the earlier
finding was still on the wave, so the PR was refused and the item bounced for 13 files it
never touched.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from gbfleet import supervisor as sup
from gbfleet import touchpoints as tp
from gbfleet import worktree as wt
from gbfleet.cli import main
from gbfleet.spawn import Child
from gbfleet.supervisor import Limits, Wave, watch_tick

from tests.test_propose_on_push import (
    ITEM, PR_URL, _Dead, _Live, _propose_ok, _server,
)

OWN = ["mine.py", "shared.md"]


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          check=check).stdout.strip()


def _commit(cwd: Path, msg: str, **files: str) -> str:
    for name, text in files.items():
        (cwd / name.replace("__", ".")).write_text(text, encoding="utf-8")
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-qm", msg)
    return _git(cwd, "rev-parse", "HEAD")


def _child_merges(tree) -> None:
    """What the resumed child is told to do: merge the trunk, resolve, commit, push."""
    _git(tree.path, "merge", "-q", "origin/main", check=False)
    _commit(tree.path, f"{ITEM}: merge origin/main", shared__md="trunk and mine\n")
    _git(tree.path, "push", "-q", "origin", tree.branch)


@pytest.fixture
def resumed(git_repo: Path, tmp_path: Path):
    """Cut, commit, trunk moves with a conflicting file and one of its own, resume."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(git_repo, "remote", "add", "origin", str(bare))
    _commit(git_repo, "a shared file", shared__md="start\n")
    _git(git_repo, "push", "-q", "origin", "main")
    _git(git_repo, "remote", "set-head", "origin", "main")

    first = wt.create(git_repo, tmp_path / "first", wave="w", agent_id="1")
    _commit(first.path, f"{ITEM}: the work", shared__md="mine\n", mine__py="x = 1\n")
    _git(first.path, "push", "-q", "origin", first.branch)
    _git(git_repo, "worktree", "remove", "--force", str(first.path))

    _commit(git_repo, "trunk moves", shared__md="trunk\n", trunk_only__py="y = 1\n")
    _git(git_repo, "push", "-q", "origin", "main")

    tree = wt.resume_bounced(git_repo, tmp_path / "again", first.branch, base="origin/main")
    assert tree.behind_conflicts == ["shared.md"], "the resume must leave the merge to the child"
    assert not wt.is_ancestor(git_repo, tree.base, tree.branch)
    return tree


def _child(tree, tmp_path: Path) -> Child:
    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    return Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                 seat_path=tmp_path / "seat.json", process=_Live(),
                 started_at=time.monotonic(), log_dir=logs, seat_id="seat-1",
                 held_items=[ITEM])


def test_trunk_files_are_not_the_branchs_before_the_child_merges(resumed):
    assert tp.measure(resumed) == OWN


def test_trunk_files_are_not_the_branchs_after_the_child_merges(resumed):
    _child_merges(resumed)
    assert tp.measure(resumed) == OWN
    assert tp.own_base(resumed) == _git(resumed.repo, "rev-parse", "origin/main")


def test_a_base_that_is_the_branchs_own_earlier_head_does_not_count_trunk(resumed):
    """A salvage resume (`worktree.resume`) records the branch's head as its base."""
    from dataclasses import replace

    own_head = _git(resumed.repo, "rev-parse", resumed.branch)
    _child_merges(resumed)
    assert tp.measure(replace(resumed, base=own_head)) == OWN


def test_a_base_ahead_of_trunk_still_leaves_its_own_commits_out(git_repo: Path, tmp_path: Path,
                                                               resumed):
    """A branch cut from an integration branch answers for its own files, not integration's."""
    _git(git_repo, "checkout", "-qb", "integration")
    _commit(git_repo, "integration work", integration__py="z = 1\n")
    tree = wt.create(git_repo, tmp_path / "slice", wave="s", agent_id="1", base="integration")
    _commit(tree.path, "slice", slice__py="s = 1\n")
    assert tp.measure(tree) == ["slice.py"]


@pytest.mark.parametrize("merged", [False, True])
def test_the_gate_and_check_touchpoints_agree_on_the_same_head(resumed, capsys, merged):
    if merged:
        _child_merges(resumed)
    assert tp.measure(resumed) == tp.measure_checkout(str(resumed.path)) == OWN
    assert main(["check-touchpoints", "--path", str(resumed.path), "--item", ITEM,
                 "--declared", *OWN]) == 0, capsys.readouterr()


def test_the_supervisor_proposes_the_branch_once_the_child_has_merged(
    resumed, tmp_path, monkeypatch
):
    """The whole path: gated at the push before the merge, then reaped after it."""
    child = _child(resumed, tmp_path)
    client = _server(touchpoints=OWN)
    opened = _propose_ok(monkeypatch)
    wave = Wave()

    assert sup._undeclared_before_push_propose(wave, child, resumed.repo, client) is False
    assert wave.undeclared == {}

    _child_merges(resumed)
    child.process = _Dead()
    watch_tick(wave, [child], Limits(), client, debug=False)

    assert wave.touched[child.branch] == OWN
    assert wave.undeclared == {}
    assert opened and wave.proposed[child.branch].url == PR_URL, wave.failures


def test_a_finding_about_an_earlier_head_does_not_outlive_it(resumed, tmp_path, monkeypatch):
    """A stray pushed and then removed while the child ran is not held at reap."""
    child = _child(resumed, tmp_path)
    client = _server(touchpoints=OWN)
    opened = _propose_ok(monkeypatch)
    wave = Wave()
    _child_merges(resumed)
    _commit(resumed.path, "a stray", stray__py="s = 1\n")
    assert sup._undeclared_before_push_propose(wave, child, resumed.repo, client) is True
    assert wave.undeclared == {child.branch: ["stray.py"]}

    _git(resumed.path, "rm", "-q", "stray.py")
    _git(resumed.path, "commit", "-qm", "drop the stray")
    child.process = _Dead()
    watch_tick(wave, [child], Limits(), client, debug=False)

    assert wave.undeclared == {}
    assert opened, wave.failures


def test_a_hold_says_which_base_it_measured_from(resumed, tmp_path, monkeypatch):
    child = _child(resumed, tmp_path)
    client = _server(touchpoints=OWN)
    posts: list[dict] = []
    monkeypatch.setattr(sup, "_observe",
                        lambda wave, client, item, what, **payload: posts.append(payload))
    wave = Wave()
    _child_merges(resumed)
    _commit(resumed.path, "a stray", stray__py="s = 1\n")
    trunk = _git(resumed.repo, "rev-parse", "origin/main")

    assert sup._held_for_undeclared(wave, child, resumed.repo, [ITEM], client) is True

    said = f"stray.py (measured from {trunk[:12]})"
    held = [p["reason"] for p in posts if p.get("kind") == "undeclared_held"]
    assert held and said in held[0]
    assert said in sup._refuse_proposal(wave, child.branch)
