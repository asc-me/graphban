"""A hold that lifts on fresh origin/main must not hand the child a stale slot (GRPH-2778).

The dependency check can see a merged PR while the clone's origin/main is still the
commit from wave start, and a local slot with no commits of its own is still at that
commit. The child used to start there, find none of the dependency, and block. That
block was counted as a failed attempt.

Sabotage: in `fast_forward_slot`, drop the `update-ref` and check the branch out at
its old tip (or, in `_start`, `git worktree add` the existing slot instead of calling
`fast_forward_slot`). The child's HEAD stays the old base and the tests below fail.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import observe
from gbfleet import seat
from gbfleet import until_delegate
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits, Wave, _start


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
    ).stdout.strip()


def _world(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Clone whose origin/main is stale, a slot at that stale tip, and the fresh sha.

    The fresh commit is on the bare origin only. This clone has not fetched it.
    """
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    _git(seed, "config", "user.email", "t@t.t")
    _git(seed, "config", "user.name", "t")
    (seed / "README.md").write_text("old\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "old base")
    old = _git(seed, "rev-parse", "HEAD")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "origin", "main")
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "branch", "gb/wave-1", "HEAD")
    (seed / "dep.txt").write_text("the dependency\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "dependency lands on main")
    fresh = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-q", "origin", "main")
    assert _git(repo, "rev-parse", "origin/main") == old
    assert _git(repo, "rev-parse", "gb/wave-1") == old
    assert fresh != old
    return repo, old, fresh, "dep.txt"


@pytest.fixture
def launched(monkeypatch):
    found: list = []

    def fake_start_one(tree, *args, **kwargs):
        found.append(tree)

    monkeypatch.setattr("gbfleet.supervisor.start_one", fake_start_one)
    return found


def _run(repo: Path, workspace: Path) -> None:
    list(_start(
        Wave(), [Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k")],
        lambda *a, **k: None, repo, workspace, "wave", None, Limits(max_workers=1),
        base="origin/main",
    ))


def test_an_empty_slot_is_cut_from_the_origin_main_the_cycle_fetches(
    tmp_path: Path, launched,
):
    """Slot at the old base, origin/main ahead on the remote and not fetched yet.

    The child's worktree HEAD is that fresh origin/main, on the slot that was stale.
    """
    repo, old, fresh, dep = _world(tmp_path)
    _run(repo, tmp_path / "ws")
    assert launched, "no child was cut"
    tree = launched[0]
    head = _git(tree.path, "rev-parse", "HEAD")
    assert head == fresh
    assert head != old
    assert (tree.path / dep).read_text(encoding="utf-8") == "the dependency\n"
    assert tree.branch == "gb/wave-1"
    assert _git(repo, "rev-parse", "gb/wave-1") == fresh


def test_a_hold_lifted_delegation_contains_the_commit_the_hold_checked(
    tmp_path: Path, launched, monkeypatch,
):
    """hold_lifted fetches the base it names, then the cut is that same commit.

    The dependency's PR is MERGED. Before the recheck, this clone has never seen
    the commit. After hold_lifted, origin/main is that commit, and the child's
    branch contains it.
    """
    repo, old, fresh, dep = _world(tmp_path)
    dep_row = {
        "id": "DEP", "title": "the dependency", "status": "done",
        "link_types": ["dependency"],
        "evidence": [{"kind": "attestation", "commit": fresh},
                     {"kind": "url", "url": "https://github.com/o/r/pull/3632"}],
    }

    class Server:
        def __init__(self):
            self.details = {
                "SIB": {"id": "SIB", "status": "blocked",
                        "blocker": "waiting on #3632 (DEP) to merge [gbfleet dependency hold]"},
            }

        def call(self, tool, **kw):
            if tool == "get_item_details":
                return dict(self.details.get(kw["id"], {"id": kw["id"], "status": "done"}))
            if tool == "related_work":
                return {"results": [dep_row] if kw["id"] == "SIB" else []}
            if tool == "update_item":
                self.details.setdefault(kw["id"], {}).update(kw)
                return {}
            raise AssertionError(tool)

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda name, **kw: events.append((name, kw)))
    held = {"SIB": ["DEP"]}
    delegated: set[str] = {"SIB"}
    until_delegate._recheck_holds(Server(), held, delegated, repo, "origin/main")

    assert _git(repo, "rev-parse", "origin/main") == fresh, (
        "the hold lifted against a tracking ref that does not contain the dependency"
    )
    assert [kw["item"] for name, kw in events if name == "hold_lifted"] == ["SIB"]
    assert "SIB" not in held

    _run(repo, tmp_path / "ws")
    tree = launched[0]
    assert _git(tree.path, "rev-parse", "HEAD") == fresh
    assert (tree.path / dep).is_file()
    assert _git(repo, "merge-base", "--is-ancestor", fresh, tree.branch) == ""


def test_a_slot_with_its_own_commits_is_not_reset(tmp_path: Path, launched):
    """Unique work on a slot is not a stale base. The child is cut elsewhere."""
    repo, _old, fresh, dep = _world(tmp_path)
    _git(repo, "fetch", "-q", "origin", "main")
    _git(repo, "checkout", "-q", "-B", "gb/wave-1", "HEAD")
    (repo / "own.txt").write_text("mine\n", encoding="utf-8")
    _git(repo, "add", "own.txt")
    _git(repo, "commit", "-qm", "slot's own work")
    own = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")

    _run(repo, tmp_path / "ws")
    tree = launched[0]
    assert tree.branch != "gb/wave-1"
    assert _git(repo, "rev-parse", "gb/wave-1") == own
    assert _git(tree.path, "rev-parse", "HEAD") == fresh
    assert (tree.path / dep).is_file()
    assert not (tree.path / "own.txt").exists()


def test_the_brief_allows_merging_origin_main_into_the_items_own_branch():
    assert "Merging origin/main into this item's own branch is allowed" in seat.DEPENDENCY
    assert "never code to copy in" in seat.DEPENDENCY
    assert "cherry-pick" in seat.DEPENDENCY
    for tmpl in (seat.INSTRUCTION, seat.BOUND_INSTRUCTION, seat.BOUND_ONLY_INSTRUCTION):
        assert seat.DEPENDENCY in tmpl
