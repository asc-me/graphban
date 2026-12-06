"""GRPH-2261: every child a pass spawns is reaped and proposed, or named unreaped.

Seen on line drain GBC-L1: a pass reported `"spawned": 7`, reaped six, and exited
`review-unsigned`. The seventh child (GBC-414, on `gb/gbc-l1-5`, a worktree an earlier
item's child had used) committed and pushed, moved its item to review, and exited
between the pass's reap of `finished` and its read of `live`. It was neither, so the
exit left with it unreaped: no reap line, no PR, and nothing in the summary said so.

`reap_stragglers` walks `wave.spawned` on every exit and reaps what has exited; the
summary's `unreaped` names any child still without a reap.

Sabotage: make `reap_stragglers` skip the reused-worktree child
(`gone = [c for c in gone if c.branch != REUSED]`) and the first test fails: that branch
has no reap and no publish, and `unreaped` names it.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

import gbfleet.supervisor as sup
from gbfleet.spawn import Child
from gbfleet.supervisor import Wave, _reap_all, reap_stragglers, unreaped
from gbfleet.until import Report
from gbfleet.worktree import create

REUSED = "gb/wave-5"


class _Proc:
    def __init__(self, pid: int, code: int | None = 0):
        self.pid = pid
        self.returncode = code

    def poll(self):
        return self.returncode


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _commit(path: Path, name: str, text: str) -> None:
    (path / name).write_text(text, encoding="utf-8")
    _git(path, "add", name)
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"add {name}")


def _child(tree, workspace: Path, pid: int, item: str, code: int | None = 0) -> Child:
    child = Child(
        adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
        seat_path=workspace / f"seat-{pid}.json", process=_Proc(pid, code),
        started_at=time.monotonic() - 30, log_dir=workspace / "logs" / str(pid),
        agent_id=f"GRPH-A{pid}",
    )
    child.held_items = [item]
    return child


@pytest.fixture
def published(monkeypatch) -> list[str]:
    """Each branch the reap handed to `_publish`, which pushes and proposes the PR."""
    seen: list[str] = []

    def fake_publish(wave, tree, **_kw):
        seen.append(tree.branch)
        return tree.branch

    monkeypatch.setattr(sup, "_publish", fake_publish)
    return seen


def _pass(git_repo: Path, workspace: Path):
    """Two children: one into a fresh worktree, one into a worktree an earlier item used."""
    workspace.mkdir(parents=True, exist_ok=True)
    reused = create(git_repo, workspace / "wave-5", "wave", "5")
    # The earlier item's child left this checkout and branch behind (`branch_prune`
    # kept it as `worktree`). The new item's child is started in the same tree.
    _commit(reused.path, "earlier.py", "earlier = 1\n")
    fresh = create(git_repo, workspace / "wave-6", "wave", "6")
    _commit(fresh.path, "fresh.py", "fresh = 1\n")
    _commit(reused.path, "later.py", "later = 1\n")
    a = _child(fresh, workspace, 6606, "GBC-417")
    b = _child(reused, workspace, 6605, "GBC-414")
    assert b.branch == REUSED
    wave = Wave()
    wave.spawned.extend([b, a])
    return wave, a, b


def test_a_child_exiting_after_the_passs_reap_is_reaped_and_proposed_on_exit(
    git_repo: Path, tmp_path: Path, published: list[str],
):
    """The pass reaped what it saw finished (the fresh child). The reused-worktree child
    exited after that and before `live` was read; the exit's sweep reaps it."""
    wave, fresh, reused = _pass(git_repo, tmp_path / "ws")
    _reap_all(wave, [fresh])
    assert unreaped(wave) == {REUSED: "exited (code 0) and was never reaped; "
                                      "its branch was not proposed"}

    swept = reap_stragglers(wave, sup_client(), None)

    assert swept == [reused]
    assert sorted(r.branch for r in wave.reaped) == ["gb/wave-5", "gb/wave-6"]
    assert sorted(published) == ["gb/wave-5", "gb/wave-6"]
    assert unreaped(wave) == {}
    payload = Report(ok=False, reason="review-unsigned", exit=1,
                     spawned=len(wave.spawned), wave=wave).as_json()
    assert payload["spawned"] == 2
    assert payload["unreaped"] == {}


def test_a_child_left_without_a_reap_is_named_in_the_summary(
    git_repo: Path, tmp_path: Path, published: list[str],
):
    """`spawned` exceeding the reaps never ends silently: the missing one is named."""
    wave, fresh, reused = _pass(git_repo, tmp_path / "ws")
    _reap_all(wave, [fresh])

    payload = Report(ok=False, reason="review-unsigned", exit=1,
                     spawned=len(wave.spawned), wave=wave).as_json()

    assert payload["spawned"] == 2
    assert len(wave.reaped) == 1
    assert list(payload["unreaped"]) == [REUSED]
    assert "never reaped" in payload["unreaped"][REUSED]


def test_a_running_child_is_not_reaped_but_is_named(
    git_repo: Path, tmp_path: Path, published: list[str],
):
    """A child still running at exit (it holds an item; its lease is the work) is left
    alone by the sweep, and the summary says it was still running."""
    wave, fresh, reused = _pass(git_repo, tmp_path / "ws")
    reused.process.returncode = None
    _reap_all(wave, [fresh])

    assert reap_stragglers(wave, sup_client(), None) == []

    assert not reused.reaped
    assert published == ["gb/wave-6"]
    assert unreaped(wave) == {REUSED: "still running (pid 6605) when this run exited"}


def sup_client():
    """A supervisor client: `_report_exits` posts the attempt row on it."""
    from unittest.mock import MagicMock

    from gbfleet.client import Graphban

    client = MagicMock(spec=Graphban)
    client.allowed = frozenset({"fleet_status", "propose_allocation"})
    client.call = MagicMock(return_value={})
    return client
