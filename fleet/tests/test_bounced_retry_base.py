"""GRPH-2904: a bounced retry starts from the bounced branch merged with the trunk as it is now.

GRPH-2886 was sent back after GRPH-2887 had merged a change to the same docs row. These go
through the drain's own `_spawn_one`, with the trunk moved on the remote by another clone, so
this clone's `origin/main` is stale until the drain fetches it.

Sabotage, each against this file:

(a) `_start` drops `base = _fetched_base(repo, base)`: the retry is merged with the stale
    `origin/main`, and every test that moves the trunk through the drain fails.
(b) `resume_bounced` drops both the conflict return before `git merge` and the `clashed`
    return after it: both conflict tests fail. (Dropping only the first changes nothing:
    the merge then finds the same files.)
(c) `resume_bounced` drops only the `clashed` return: the merge-tree test fails.
(d) `bounce_branch_of` drops its `starts_over` test: the retry resumes `gb/w-3`.
(e) `_start` drops `mark_restarted`: the second retry throws the restarted work away.
(f) `_start` puts `while True` back for `while not restart`: the salvage is resumed.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import until_delegate
from gbfleet import worktree as wt
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits, Wave
from tests.test_supervisor import KEY, _factory, _server

ITEM = "GRPH-9"
BRANCH = "gb/w-3"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _commit(cwd: Path, msg: str, files: dict[str, str]) -> str:
    for name, text in files.items():
        (cwd / name).write_text(text, encoding="utf-8")
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-qm", msg)
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def bounced(git_repo: Path, tmp_path: Path):
    """`gb/w-3` holds the bounced build; `move(files)` moves the trunk on the remote only."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(git_repo, "remote", "add", "origin", str(bare))
    _commit(git_repo, "a shared file", {"shared.md": "start\n"})
    _git(git_repo, "push", "-q", "origin", "main")
    _git(git_repo, "remote", "set-head", "origin", "main")
    _git(git_repo, "checkout", "-q", "-b", BRANCH)
    head = _commit(git_repo, f"{ITEM}: build", {"shared.md": "mine\n", "built.py": "x = 1\n"})
    _git(git_repo, "push", "-q", "origin", BRANCH)
    _git(git_repo, "checkout", "-q", "main")

    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(bare), str(other))
    _git(other, "config", "user.email", "o@example.invalid")
    _git(other, "config", "user.name", "Other")

    def move(files: dict[str, str]) -> str:
        sha = _commit(other, "the trunk moves", files)
        _git(other, "push", "-q", "origin", "main")
        assert _git(git_repo, "rev-parse", "origin/main") != sha, "this clone must be stale"
        return sha

    return git_repo, head, move


@pytest.fixture
def respawn(tmp_path: Path, scripts, monkeypatch):
    """One re-delegation of `ITEM` through the drain. Returns (child, wave)."""
    workspace = tmp_path / "ws"
    children: list = []
    occupied: set[str] = set()

    def spawn(repo: Path, reason: str, branch: str = BRANCH):
        rows = {ITEM: {"status": "next", "claimed_by": "", "branch": branch,
                       "bounce_reason": reason}}
        monkeypatch.setattr(until_delegate, "item_status", lambda _planner: rows)
        client = _server(workspace, items=[{"id": k, **v} for k, v in rows.items()])
        wave = Wave()
        children[:] = [c for c in children if c.running]
        until_delegate._spawn_one(
            wave, children, occupied, lambda: None,
            Seat(code="WORKER-7F3K", server_url="http://gb.invalid", api_key=KEY, item=ITEM),
            _factory(scripts, "works_then_exits"), repo, workspace, "w", client,
            Limits(max_workers=1), client, False, base="origin/main",
        )
        (child,) = wave.spawned
        child.process.wait(timeout=30)
        return child, wave

    return spawn


def _brief(child) -> str:
    return (Path(child.worktree) / ".gbfleet-instruction").read_text(encoding="utf-8")


def _contains(repo: Path, commit: str, ref: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", commit, ref],
                          cwd=repo, capture_output=True).returncode == 0


def test_a_retry_starts_on_the_bounced_branch_merged_with_the_fetched_trunk(bounced, respawn):
    repo, head, move = bounced
    trunk = move({"later.py": "y = 1\n"})
    child, wave = respawn(repo, "tests failed")
    tree = Path(child.worktree)
    assert child.branch == BRANCH and wave.resumed == [BRANCH]
    assert _contains(tree, trunk, "HEAD"), "the retry does not hold the new trunk commit"
    assert _contains(tree, head, "HEAD"), "the bounced work is gone"
    assert "merging it conflicts" not in _brief(child)


def test_a_retry_that_conflicts_stays_at_the_bounced_head_and_the_brief_names_the_files(
    bounced, respawn,
):
    repo, head, move = bounced
    trunk = move({"shared.md": "theirs\n", "later.py": "y = 1\n"})
    child, _wave = respawn(repo, "conflicts with the base")
    tree = Path(child.worktree)
    assert _git(repo, "rev-parse", "origin/main") == trunk
    assert _git(tree, "rev-parse", "HEAD") == head
    assert _git(tree, "diff", "--name-only", "HEAD") == ""
    assert not Path(_git(tree, "rev-parse", "--path-format=absolute", "--git-path",
                         "MERGE_HEAD")).exists()
    text = _brief(child)
    assert "conflicts in: shared.md." in text
    assert "Before anything else run `git merge origin/main`" in text


def test_a_conflict_only_the_merge_finds_is_named_the_same_way(
    bounced, tmp_path: Path, monkeypatch,
):
    """merge-tree cannot be asked (an old git): the merge finds the clash, and is undone."""
    repo, head, move = bounced
    move({"shared.md": "theirs\n"})
    _git(repo, "fetch", "-q", "origin", "main")
    monkeypatch.setattr(wt, "conflicted_paths", lambda *a: None)
    tree = wt.resume_bounced(repo, tmp_path / "again", BRANCH, base="origin/main")
    assert tree.behind_conflicts == ["shared.md"] and tree.behind_ref == "origin/main"
    assert tree.merged_ref == ""
    assert _git(tree.path, "rev-parse", "HEAD") == head
    assert _git(tree.path, "status", "--porcelain") == ""


def test_a_start_over_bounce_is_cut_fresh_from_the_trunk(bounced, respawn):
    repo, head, move = bounced
    trunk = move({"later.py": "y = 1\n"})
    child, wave = respawn(repo, "Wrong approach. Start over from main.")
    assert child.branch != BRANCH and wave.resumed == []
    assert _git(Path(child.worktree), "rev-parse", "HEAD") == trunk
    assert _git(repo, "rev-parse", BRANCH) == head, "the old branch is left as it was"


def test_a_start_over_bounce_does_not_resume_a_salvage_of_the_old_attempt(bounced, respawn):
    repo, _head, move = bounced
    _git(repo, "checkout", "-q", BRANCH)
    _commit(repo, wt.salvage_message("fake", [ITEM]), {"half.py": "z = 1\n"})
    _git(repo, "checkout", "-q", "main")
    trunk = move({"later.py": "y = 1\n"})
    child, wave = respawn(repo, "start over")
    assert wave.resumed == []
    assert _git(Path(child.worktree), "rev-parse", "HEAD") == trunk


def test_a_restarted_branch_is_continued_while_the_same_reason_still_stands(bounced, respawn):
    """`bounce_reason` outlives the restart. A child that dies on the fresh branch leaves
    work there, and the next one continues it; a new "start over" drops it again."""
    repo, _head, _move = bounced
    first, _ = respawn(repo, "start over")
    tree = Path(first.worktree)
    _git(tree, "add", "feature.py")
    _git(tree, "commit", "-qm", f"{ITEM}: the restart")
    kept = _git(tree, "rev-parse", "HEAD")
    _git(repo, "worktree", "remove", "--force", str(tree))

    second, wave = respawn(repo, "start over", first.branch)
    assert second.branch == first.branch and wave.resumed == [first.branch]
    assert _contains(Path(second.worktree), kept, "HEAD")
    _git(repo, "worktree", "remove", "--force", str(second.worktree))

    third, wave = respawn(repo, "still wrong: start over again", first.branch)
    assert third.branch != first.branch and wave.resumed == []


def test_a_start_over_item_keeps_a_seat_of_its_own():
    """A batch mate's branch is cut without the restart mark, so it is not batched."""
    row = {"branch": BRANCH, "bounce_reason": "start over"}
    assert until_delegate._carries_prior_work(row)
    assert not until_delegate._carries_prior_work({"branch": BRANCH, "bounce_reason": ""})
