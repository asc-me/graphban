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

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import gbfleet.supervisor as sup
from gbfleet import hostos
from gbfleet.seat import Seat
from gbfleet.spawn import Child, LaunchFailed
from gbfleet.supervisor import Wave, _reap_all, reap_stragglers, unreaped
from gbfleet.until import Report
from gbfleet.worktree import create

posix_only = pytest.mark.skipif(hostos.WINDOWS, reason="the cwd sweep is POSIX; Windows skips it")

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


def test_one_childs_reap_raising_does_not_strand_the_next(
    git_repo: Path, tmp_path: Path, published: list[str], monkeypatch
):
    """GRPH-3298: `_reap_all` had no guard, so one child's reap raising ended the loop
    and stranded every later child's work. The failure is reported and the next child
    is still reaped and proposed, the same guard `_reap_exited` already has.

    Sabotage: drop the try/except around `reap_held` in `_reap_all` and this raises.
    """
    wave, fresh, reused = _pass(git_repo, tmp_path / "ws")
    real = sup.wt_mod.reap_held
    calls: list[str] = []

    def flaky(tree, *args, **kwargs):
        calls.append(tree.branch)
        if len(calls) == 1:
            raise RuntimeError("the reap blew up")
        return real(tree, *args, **kwargs)

    monkeypatch.setattr(sup.wt_mod, "reap_held", flaky)
    _reap_all(wave, [fresh, reused])

    assert any("reap failed" in f and fresh.branch in f for f in wave.failures), wave.failures
    assert [r.branch for r in wave.reaped] == [reused.branch]
    assert published == [reused.branch]


@posix_only
def test_failed_launch_reaps_its_tree_without_signalling_a_live_siblings_helper(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """The second seat fails before registration while the first has a helper in its tree.

    Nothing ever ran in the failed seat's tree, so no child marker is recorded for it
    and the sweep can prove nothing: it signals nothing at all (GRPH-3294). The helper
    and the cwd-only 'leak' are both left running — the live sibling's helper because
    it belongs to the live child, the leak because no marker proves it is the ended
    child's.
    """
    workspace = tmp_path / "ws"
    wave = Wave()
    live, helper, leak = 6601, 6602, 6603
    signalled = []

    def launch(tree, *args, on_spawned, **kwargs):
        if not wave.spawned:
            on_spawned(_child(tree, workspace, live, "GRPH-LIVE", code=None))
            return

        # Only the helper belongs to the first seat. Both processes work in the
        # second tree, so cwd alone would select both for termination.
        monkeypatch.setattr(hostos, "own_live_pids", lambda: [live, helper, leak])
        monkeypatch.setattr(hostos, "process_parents", lambda: {helper: live, leak: 1})
        monkeypatch.setattr(hostos, "process_cwds", lambda pids: {
            live: str(wave.spawned[0].worktree), helper: str(tree.path), leak: str(tree.path),
        })
        monkeypatch.setattr(hostos, "end_pid", signalled.append)
        monkeypatch.setattr(hostos, "pid_is_alive", lambda pid: pid not in signalled)
        raise LaunchFailed("second seat failed")

    monkeypatch.setattr(sup, "start_one", launch)
    seats = [
        Seat(code=f"WORKER-{slot}", server_url="http://gb.invalid", api_key="k")
        for slot in (1, 2)
    ]
    sup._start(wave, seats, lambda *a, **kw: None, git_repo, workspace, "wave",
               sup_client(), sup.Limits(max_workers=2), base="main")

    assert len(wave.spawned) == 1 and wave.spawned[0].running
    assert len(wave.reaped) == 1 and wave.reaped[0].removed
    assert signalled == []


@posix_only
def test_straggler_reap_does_not_kill_a_live_siblings_helper(
    git_repo: Path, tmp_path: Path, published: list[str],
):
    """`reap_stragglers` reaps only exited children. That list used to be the whole
    keep set, so it was empty, and the sweep SIGKILLed a live sibling's helper
    solely because the helper's cwd was inside the tree being removed.

    The helper is a real process the live child started and is waiting on. A leak
    in the same tree that the live child did not start is still stopped.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    wt_a = create(git_repo, workspace / "a", "wave", "a")
    wt_b = create(git_repo, workspace / "b", "wave", "b")
    report = tmp_path / "helper-exit"
    marker = tmp_path / "helper.pid"
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import os, subprocess, sys\n"
         "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
         "    cwd=sys.argv[1], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
         "with open(sys.argv[2] + '.tmp', 'w') as handle:\n"
         "    handle.write(str(helper.pid))\n"
         "os.replace(sys.argv[2] + '.tmp', sys.argv[2])\n"
         "rc = helper.wait()\n"
         "with open(sys.argv[3], 'w') as handle:\n"
         "    handle.write(str(rc))\n",
         str(wt_a.path), str(marker), str(report)],
        cwd=str(wt_b.path), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **hostos.spawn_kwargs(),
    )
    # The leak carries the exited child's marker (GRPH-3294): the proof the sweep
    # stops it on. The live sibling's helper carries no such marker and is left running.
    dead_marker = "exited-childs-marker"
    leak = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        cwd=str(wt_a.path), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, hostos.CHILD_MARKER_ENV: dead_marker},
        **hostos.spawn_kwargs(),
    )
    try:
        deadline = time.monotonic() + 20
        while not marker.exists():
            if time.monotonic() > deadline or child.poll() is not None:
                pytest.fail("the live sibling never started its helper")
            time.sleep(0.05)
        helper = int(marker.read_text().strip())
        cwds = hostos.process_cwds([child.pid, helper])
        assert Path(cwds[child.pid]).resolve() == wt_b.path.resolve()
        assert Path(cwds[helper]).resolve() == wt_a.path.resolve()

        exited = _child(wt_a, workspace, 6601, "GRPH-DEAD")
        exited.marker = dead_marker
        live = _child(wt_b, workspace, child.pid, "GRPH-LIVE", code=None)
        wave = Wave()
        wave.spawned.extend([exited, live])
        reap_stragglers(wave, sup_client(), None)

        reported = report.read_text() if report.exists() else "still waiting"
        assert hostos.pid_is_alive(helper) and not hostos.pid_is_zombie(helper), (
            f"a live sibling's helper was killed during straggler reap ({reported})"
        )
        assert child.poll() is None, f"the live parent exited {child.poll()} ({reported})"
        assert reported == "still waiting"
        assert not (hostos.pid_is_alive(leak.pid) and not hostos.pid_is_zombie(leak.pid)), (
            "a leak that belongs to no live child was left running"
        )
        assert published == [wt_a.branch]
        assert not live.reaped
    finally:
        for pid in (child.pid, leak.pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        if marker.exists():
            try:
                os.kill(int(marker.read_text().strip()), 9)
            except (OSError, ValueError):
                pass
        child.wait(timeout=5)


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


# --- the drain itself --------------------------------------------------------------


def test_a_drain_pass_whose_child_exits_between_its_reap_and_live_read_proposes_it(
    git_repo: Path, tmp_path: Path, scripts, state: Path, published: list[str], monkeypatch,
):
    """The bounce's ask: drive `until.run` itself, not the helper.

    The child does its work and exits. The drain is made to see that exit at the one
    point the incident did: after the pass's `finished` read (so the pass does not reap
    it) and before its `live` read (so the pass reads the board as quiet). The exit's
    window is pinned with a lie on `Child.running`: hidden through `watch_tick`, which
    would otherwise reap it, shown as running once more for `finished`, then real.
    `spend.over` is the one call between `watch_tick` and `finished`, so it arms the lie.

    The pass then exits `idle` through `_leave`. The child is reaped there and its branch
    proposed, and Report JSON `unreaped` is empty.

    Sabotage: remove the `reap_stragglers(...)` call from `_leave` in until.py. The run
    still exits `idle`, nothing is published, and `unreaped` names the child's branch.
    """
    from gbfleet import spend as spend_mod
    from gbfleet.supervisor import Limits
    from gbfleet.until import run
    from tests.test_until import KEY, _clients, _factory

    real_running = Child.running.fget
    phase: dict[int, str] = {}  # id(child) -> "hidden" | "armed" | "real"
    seen: list[Child] = []

    def running(self) -> bool:
        if id(self) not in phase:
            phase[id(self)] = "hidden"
            seen.append(self)
        state_ = phase[id(self)]
        if state_ == "real":
            return real_running(self)
        if state_ == "armed":
            # The pass's `finished` read: still running. Every read after it is the truth.
            phase[id(self)] = "real"
            return True
        return True  # hidden: the exit is not seen yet

    real_over = spend_mod.over

    def over(*args, **kwargs):
        for child in seen:
            if phase[id(child)] == "hidden" and real_running(child) is False:
                phase[id(child)] = "armed"
        return real_over(*args, **kwargs)

    monkeypatch.setattr(Child, "running", property(running))
    monkeypatch.setattr(spend_mod, "over", over)

    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, workers=0)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1),
    )
    payload = result.as_json()

    assert result.spawned == 1, payload
    # The lie ran its course: the pass did read the child running at `finished`.
    assert [phase[id(c)] for c in seen] == ["real"], phase
    assert result.reason == "idle", payload
    child = result.wave.spawned[0]
    assert child.reaped, payload
    assert [r.branch for r in result.wave.reaped] == [child.branch]
    assert published == [child.branch]
    assert payload["unreaped"] == {}
