"""GRPH-3350 — a tag named like an item's branch must not answer the branch's reads.

Git resolves a short name to a TAG before a branch of the same name. GRPH-3339 fixed the
resume, spawn and push of such a branch (worktree.py, warm.py); every other `git ... <branch>`
still read the tag. The drain counted a pass in which the child committed as no progress
(`wave.touched` came back empty because `touchpoints.measure` diffed against the tag), and
three such passes stopped it spawning for the item. `latest_head` asked `is_ancestor` against
the tag, and `handed_compare_ref` compared a tag named `origin/<branch>` instead of the
tracking ref.

Each test below uses real git and a tag that shares the branch's name. Sabotage arms (each
reddens the test named):
- revert `touchpoints.measure`/`own_base` to the bare `tree.branch`:
  `test_a_commit_on_a_branch_with_a_same_named_tag_is_counted` sees `touched == []` and a
  `no_progress` event again.
- revert `supervisor.latest_head` to `is_ancestor(repo, orphan.commit, branch)`:
  `test_latest_head_takes_the_recorded_branch_holding_the_salvage_not_the_tag` keeps the
  salvage branch instead of moving to the recorded one.
- revert `worktree.handed_compare_ref` to the short `<remote>/<branch>`:
  `test_handed_compare_ref_reads_the_tracking_ref_not_a_same_named_tag` reads the tag's commit
  and zero commits beyond base.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import worktree as wt
from gbfleet.supervisor import latest_head
from gbfleet.worktree import Orphan

from tests.test_resume_single_branch_clone import (
    BRANCH, _git, _row, _run, _single_branch_clone,
)
from tests.test_until import _capture_emit


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)],
                   check=True, capture_output=True)
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    return repo


def _commit(repo: Path, name: str, text: str, msg: str) -> str:
    (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_a_commit_on_a_branch_with_a_same_named_tag_is_counted(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """The acceptance walk: a tag named exactly as the child's branch sits at main, the
    child resumes the branch and its work is committed there. The pass is a commit — no
    `no_progress` event — and `wave.touched` lists the file the branch changed, not the
    empty diff the tag would give."""
    repo = _single_branch_clone(tmp_path)
    main = _git(repo, "rev-parse", "refs/remotes/origin/main")
    _git(repo, "tag", BRANCH, main)
    # The short name really does read the tag, so the defect is reachable here.
    assert _git(repo, "rev-parse", BRANCH) == main
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, row=_row())
    assert result.spawned == 1, result.as_json()
    child = result.wave.spawned[0]
    assert child.branch == BRANCH, [c.branch for c in result.wave.spawned]
    assert result.wave.resumed == [BRANCH], result.wave.resumed
    assert "feature.py" in result.wave.touched.get(BRANCH, []), result.wave.touched
    assert not any(name == "no_progress" for name, _ in events), events
    assert result.no_progress["count"] == 0, result.no_progress


def test_latest_head_takes_the_recorded_branch_holding_the_salvage_not_the_tag(
        tmp_path: Path):
    """`latest_head` moves the orphan to the item's recorded branch when that branch holds
    the salvage commit. A tag of the same name at the root does not hold it, so the bare
    name would answer `is_ancestor` with the tag and leave the orphan on the salvage."""
    repo = _make_repo(tmp_path)
    root = _commit(repo, "a.txt", "a\n", "root")
    _git(repo, "checkout", "-qb", "gb/salvage")
    salvage = _commit(repo, "s.txt", "s\n", "WIP: salvaged by gbfleet (GRPH-9)")
    _git(repo, "checkout", "-qb", "gb/line-104")
    _commit(repo, "b.txt", "b\n", "build")
    _git(repo, "tag", "gb/line-104", root)
    _git(repo, "checkout", "-q", "main")
    assert _git(repo, "rev-parse", "gb/line-104") == root  # short name reads the tag
    orphan = Orphan(branch="gb/salvage", commit=salvage,
                    subject="WIP: salvaged by gbfleet (GRPH-9)", salvaged=True)
    got = latest_head(repo, orphan, {"branch": "gb/line-104"})
    assert got.branch == "gb/line-104", got
    assert got.commit == salvage


def test_handed_compare_ref_reads_the_tracking_ref_not_a_same_named_tag(tmp_path: Path):
    """A handed-off branch is compared at `<remote>/<branch>`. A tag named exactly that,
    at main, would answer the short name with main's commit and read the other host's work
    as zero commits beyond base. The returned ref must be the tracking ref's commit."""
    repo = _single_branch_clone(tmp_path)
    bare = tmp_path / "remote.git"
    tip = _git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    main = _git(bare, "rev-parse", "refs/heads/main")
    assert tip != main
    _git(repo, "tag", f"origin/{BRANCH}", main)
    ref, why = wt.handed_compare_ref(repo, BRANCH)
    assert ref, why
    assert wt._commit_sha(repo, ref) == tip, (ref, wt._commit_sha(repo, ref), tip)
    assert wt.commits_beyond_base(repo, ref, "main") > 0
