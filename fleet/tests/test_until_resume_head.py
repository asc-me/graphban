"""GRPH-1352 — resume the item's latest pushed head; generated files do not block a PR.

GRPH-2031 — a clean holder of the branch is released, and a blocked resume gives up its seat.

GRPH-2066 — an unreaped build tree whose only leftover is its seat file is released
while the item is unheld.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet.supervisor import (
    Limits, Wave, _note_touchpoints, _reclaim_idle_worktree, is_generated, latest_head,
)
from gbfleet.until import run
from gbfleet.worktree import Orphan, porcelain_lists_worktree
from tests.test_until import (
    KEY, _HELD, _capture_emit, _clients, _clone_with_held_branch, _factory,
)

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _wave_heads(repo: Path, wave: str = "w") -> set[str]:
    """Local `gb/<wave>-*` heads. A fresh cut after GRPH-2595 is not `gb/<wave>-1`."""
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/gb/{wave}-*")
    return {line.strip() for line in out.splitlines() if line.strip()}


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("1")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "base")
    return repo


def test_an_item_with_work_on_two_branches_resumes_from_the_later(tmp_path):
    """Sabotage: return `orphan` unchanged from latest_head and this fails."""
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "gb/p-38")
    (repo / "b").write_text("2")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "WIP: salvaged by gbfleet GRPH-1")
    salvage = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "gb/p-40")
    (repo / "c").write_text("3")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "more work")
    _git(repo, "checkout", "-q", "main")
    orphan = Orphan(branch="gb/p-38", commit=salvage, subject="s", salvaged=True,
                    item_keys=("GRPH-1",))
    assert latest_head(repo, orphan, {"branch": "gb/p-40"}).branch == "gb/p-40"


def test_an_unrelated_recorded_branch_does_not_replace_the_salvage(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "gb/p-38")
    (repo / "b").write_text("2")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "salvage")
    salvage = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "gb/other")
    orphan = Orphan(branch="gb/p-38", commit=salvage, subject="s", salvaged=True)
    assert latest_head(repo, orphan, {"branch": "gb/other"}) is orphan


class _Child:
    def __init__(self, branch, held):
        self.branch, self.held_items = branch, held


def test_generated_files_do_not_block_a_proposal_but_other_files_do():
    wave = Wave()
    wave.declared["GRPH-1"] = ["fleet/src"]
    wave.touched["gb/w-1"] = ["fleet/src/x.py", "AGENTS.md", ".claude/agents/README.md",
                              "backend/tests/shard_weights.json"]
    _note_touchpoints(wave, _Child("gb/w-1", ["GRPH-1"]), None)
    assert wave.undeclared == {}
    wave.touched["gb/w-2"] = ["fleet/src/x.py", "AGENTS.md", "web/src/App.tsx"]
    _note_touchpoints(wave, _Child("gb/w-2", ["GRPH-1"]), None)
    assert wave.undeclared == {"gb/w-2": ["web/src/App.tsx"]}


def test_gen_subagents_outputs_are_proposed_with_a_log_event(monkeypatch):
    from gbfleet import observe
    events = []
    monkeypatch.setattr(observe, "emit", lambda kind, **kw: events.append((kind, kw)))
    wave = Wave()
    wave.declared["GRPH-1"] = ["fleet/src"]
    wave.touched["gb/w-1"] = ["fleet/src/x.py", "AGENTS.md", ".claude/agents/gb-verifier.md",
                              ".codex/agents/gb-verifier.toml", ".cursor/rules/graphban.mdc"]
    _note_touchpoints(wave, _Child("gb/w-1", ["GRPH-1"]), None)
    assert wave.undeclared == {}
    assert any(k == "generated_files_allowed" for k, _ in events)


def test_generated_set_covers_everything_gen_subagents_writes():
    """Sabotage: revert to the 5-entry list and this fails."""
    import importlib.util
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("gen_subagents", root / "scripts" / "gen_subagents.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    missed = [f for f in mod.render_files() if not is_generated(f)]
    assert missed == []
    assert not is_generated("web/src/App.tsx")


# ---- GRPH-2031: a clean holder of a local-only branch; a blocked resume's seat ----------

def _commit_local_only(stale: Path) -> str:
    """One more commit on `gb/line-104`, in the holder, never pushed. Returns its sha."""
    (stale / "local.py").write_text("round-2\n")
    _git(stale, "add", "-A")
    _git(stale, *_CFG, "commit", "-qm", "round 2, not pushed")
    return _git(stale, "rev-parse", "HEAD")


def test_a_clean_holder_with_a_local_only_commit_is_released_and_resumed(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-2031. The holder is clean, no live child is in it, and its HEAD is a commit
    the remote has never seen. Resume releases the checkout and starts on the item's own
    branch the same cycle. The local commit is still on the branch; nothing was forced.

    Sabotage: require the holder's HEAD to be the remote tip again (the GRPH-1785
    guard). The holder is refused, the child never starts, and the run ends
    `spawn_failed` with `resume_blocked`.
    """
    repo, stale = _clone_with_held_branch(tmp_path, dirty=False)
    local = _commit_local_only(stale)
    workspace = tmp_path / "ws"
    events = _capture_emit(monkeypatch)
    planner, supervisor = _clients(
        workspace, clusters=1, workers=0, bound_seats=True,
        cluster_items=[["GRPH-1690"]], item_rows=[dict(_HELD)],
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1), base_branch="main",
    )
    assert result.spawned == 1, result.as_json()
    assert result.wave.spawned[0].branch == "gb/line-104"
    assert not any(name == "resume_blocked" for name, _ in events)
    # The commit only the holder had is kept on the branch.
    _git(repo, "merge-base", "--is-ancestor", local, "gb/line-104")
    assert _git(repo, "show", "gb/line-104:local.py") == "round-2"
    listed = _git(repo, "worktree", "list", "--porcelain")
    assert not porcelain_lists_worktree(listed, stale)


@pytest.mark.parametrize("why", ["dirty", "seat_file", "live_child"])
def test_a_dirty_or_occupied_holder_of_a_local_only_branch_is_kept(tmp_path: Path, why):
    """GRPH-2031 leaves GRPH-1785 alone: a dirty holder, or one a live child runs in,
    is never removed, pushed or not.

    `seat_file` is a child's gitignored credential: git calls that tree clean, and
    `git worktree remove` would take it. Only `is_dirty` keeps it.

    Sabotage: drop the `is_dirty` check (seat_file) or the `_live_child_owns` check
    (live_child) in `_reclaim_idle_worktree`. With the remote-tip guard gone, nothing
    else refuses, and the checkout is removed.
    """
    from types import SimpleNamespace

    repo, stale = _clone_with_held_branch(tmp_path, dirty=False)
    _commit_local_only(stale)
    children = []
    if why == "dirty":
        (stale / "dirty.txt").write_text("unsaved\n")
    elif why == "seat_file":
        (repo / ".git" / "info" / "exclude").write_text(".gbfleet-instruction\n")
        (stale / ".gbfleet-instruction").write_text("WORKER-LIVE\n")
        assert _git(stale, "status", "--porcelain") == ""
    else:
        children = [SimpleNamespace(running=True, worktree=stale)]
    assert _reclaim_idle_worktree(repo, "gb/line-104", stale, children) is False
    assert stale.exists()
    assert porcelain_lists_worktree(_git(repo, "worktree", "list", "--porcelain"), stale)


_REVIEW = {"id": "GRPH-9", "status": "review", "claimed_by": "GRPH-A1",
           "review_claimed_by": ""}


def test_a_blocked_resume_gives_its_seat_to_an_unreviewed_item(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-2031. GRPH-1690's resume is blocked (its holder is dirty), and GRPH-9 is in
    review with nobody on it. The same run mints a review-only seat and starts a reviewer;
    the blocked item does not keep every seat.

    Sabotage: drop the `need = 0` hand-over in `run`'s cooled branch. No review seat is
    minted, and the run ends `spawn_failed` with nothing spawned.
    """
    repo, _stale = _clone_with_held_branch(tmp_path, dirty=True)
    workspace = tmp_path / "ws"
    events = _capture_emit(monkeypatch)
    mints: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, workers=0, bound_seats=True,
        cluster_items=[["GRPH-1690"]], item_rows=[dict(_HELD)],
        review=[dict(_REVIEW)], minted_args=mints,
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=2), base_branch="main",
    )
    assert any(name == "resume_blocked" for name, _ in events), events
    assert any(m.get("review_only") is True for m in mints), (mints, result.as_json())
    assert result.spawned >= 1, result.as_json()
    assert all(c.branch != "gb/line-104" for c in result.wave.spawned)


def test_a_spawn_failed_exit_names_the_blocked_resume_and_its_holder(
    tmp_path: Path, scripts, state: Path,
):
    """GRPH-2031. The run's result line said only "spawn_failed". It names the item,
    the branch and the checkout that holds it.

    Sabotage: drop the `wave.spawn_failed.append(blocked_line)` in the ResumeBlocked
    handler. The detail is the bare "spawn_failed" again.
    """
    repo, stale = _clone_with_held_branch(tmp_path, dirty=True)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, clusters=1, workers=0, bound_seats=True,
        cluster_items=[["GRPH-1690"]], item_rows=[dict(_HELD)],
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1), base_branch="main",
    )
    assert result.reason == "spawn_failed", result.as_json()
    assert "GRPH-1690" in result.detail and "resume_blocked" in result.detail, result.detail
    assert "gb/line-104" in result.detail
    assert stale.name in result.detail, result.detail
    assert any("GRPH-1690" in line for line in result.as_json()["spawn_failed"])


# ---- GRPH-2048: an earlier resume's `<wave>-<slot>-resume` checkout is still there ----


def _leftover_resume(git_repo: Path, workspace: Path) -> tuple[str, Path]:
    """Salvage `gb/wave-1` for GRPH-1; `gb/wave-7` builds on it and is still checked out
    at `ws/wave-7-resume`, where an earlier resume left it. Returns (branch, leftover)."""
    from gbfleet.worktree import create, reap, salvage_message

    workspace.mkdir(exist_ok=True)
    dead = create(git_repo, workspace / "dead", "wave", "1")
    (dead.path / "wip.py").write_text("keep-me\n")
    reap(dead, message=salvage_message("fake", ["GRPH-1"]))
    _git(git_repo, "branch", "gb/wave-7", dead.branch)
    leftover = workspace / "wave-7-resume"
    _git(git_repo, "worktree", "add", "-q", str(leftover), "gb/wave-7")
    return "gb/wave-7", leftover


def _start_twice(git_repo, workspace, scripts, rows):
    from gbfleet.supervisor import _start
    from tests.test_supervisor import _factory as sup_factory, _seats, _server

    wave = Wave()
    started: list = []
    client = _server(workspace, items=[{"id": k, **v} for k, v in rows.items()])
    try:
        for _cycle in range(2):
            started += list(_start(
                wave, _seats(1), sup_factory(scripts, "works_then_exits"),
                git_repo, workspace, "wave", client, Limits(max_workers=1),
                occupied={c.branch for c in started}, items=rows,
            ))
            if wave.resumed:
                break
    finally:
        for child in started:
            if child.process.poll() is None:
                child.process.terminate()
    return wave, started


_ROWS = {"GRPH-1": {"status": "next", "claimed_by": "", "branch": "gb/wave-7"}}


def test_a_clean_leftover_resume_worktree_is_resumed_on_the_first_cycle(
    git_repo: Path, tmp_path: Path, scripts, monkeypatch,
):
    """GRPH-2048. `worktree add ws/wave-7-resume gb/wave-7` used to fail "already exists"
    every cycle. A clean, idle leftover of the same branch is taken back and the resume
    starts there the first time.

    Sabotage: return "" from `_free_resume_path` without removing the leftover. git
    refuses the add, `wave.resumed` is empty and a RESUME MISS is recorded.
    """
    workspace = tmp_path / "ws"
    branch, leftover = _leftover_resume(git_repo, workspace)
    events = _capture_emit(monkeypatch)
    wave, started = _start_twice(git_repo, workspace, scripts, dict(_ROWS))
    assert wave.resumed == [branch], (wave.resume_misses, wave.failures)
    assert wave.resume_misses == []
    assert started[0].branch == branch
    assert Path(started[0].worktree).resolve() == leftover.resolve()
    assert (leftover / "wip.py").read_text() == "keep-me\n"
    assert any(name == "resume_reclaimed" for name, _ in events), events


@pytest.mark.parametrize("why", ["dirty", "other_branch", "not_tip"])
def test_a_dirty_or_foreign_leftover_is_reported_once_with_what_is_in_it(
    git_repo: Path, tmp_path: Path, scripts, monkeypatch, why,
):
    """GRPH-2048. A leftover that is dirty, on another branch, or whose HEAD is not the
    branch tip is left alone. The miss names the path and what is there, and two cycles
    report it once — not a `worktree add` failure per cycle.

    `not_tip` (GRPH-2063): a registered, clean, childless leftover of the branch whose
    HEAD `holds_branch_tip` does not match the local tip. A symbolic HEAD on the branch
    resolves to that tip in any static git state, so the arm guards a moving ref (a
    commit landing between the checks); the check is stubbed false for this one path,
    and every other path still asks git.

    Sabotage: append to `wave.resume_misses` unconditionally in `_resume_miss_once`; the
    second cycle records it again. Drop the `_free_resume_path` call; the miss is git's
    bare "already exists". Rewrite the `holds_branch_tip` guard in `_free_resume_path`
    to `if False and ...` (not_tip); the clean leftover is removed and resumed.
    """
    workspace = tmp_path / "ws"
    branch, leftover = _leftover_resume(git_repo, workspace)
    if why == "dirty":
        (leftover / "unsaved.py").write_text("x\n")
        expect = "unsaved.py"
    elif why == "other_branch":
        _git(leftover, "checkout", "-q", "-b", "gb/elsewhere")
        expect = "gb/elsewhere"
    else:
        from gbfleet import worktree as wt_mod

        real = wt_mod.holds_branch_tip
        asked: list[Path] = []

        def not_the_tip(repo, br, path):
            if Path(path).resolve() == leftover.resolve():
                asked.append(Path(path))
                return False
            return real(repo, br, path)

        monkeypatch.setattr(wt_mod, "holds_branch_tip", not_the_tip)
        assert _git(leftover, "status", "--porcelain") == ""
        assert _git(leftover, "symbolic-ref", "--short", "HEAD") == branch
        expect = "whose HEAD is not the branch tip"
    events = _capture_emit(monkeypatch)
    from gbfleet.supervisor import _start
    from tests.test_supervisor import _factory as sup_factory, _seats, _server

    wave = Wave()
    started: list = []
    client = _server(workspace)
    try:
        for _cycle in range(2):
            started += list(_start(
                wave, _seats(1), sup_factory(scripts, "works_then_exits"),
                git_repo, workspace, "wave", client, Limits(max_workers=1),
                occupied={c.branch for c in started}, items=dict(_ROWS),
            ))
    finally:
        for child in started:
            if child.process.poll() is None:
                child.process.terminate()
    assert wave.resumed == []
    assert len(wave.resume_misses) == 1, wave.resume_misses
    miss = wave.resume_misses[0]
    assert str(leftover) in miss and expect in miss, miss
    assert "already exists" not in miss, miss
    assert sum(1 for name, _ in events if name == "resume_miss") == 1, events
    assert leftover.exists()
    assert porcelain_lists_worktree(_git(git_repo, "worktree", "list", "--porcelain"), leftover)
    if why == "dirty":
        assert (leftover / "unsaved.py").exists()
    if why == "not_tip":
        assert asked, "the not-tip arm was never reached"
        assert (leftover / "wip.py").read_text() == "keep-me\n"


# ---- GRPH-2066: a bounced item's build worktree left with only its seat file ----------


_BASE_CONFLICT = dict(
    _HELD, bounce_reason="conflicts with the base in files the forge did not name",
)
_READY = {"id": "GRPH-2", "status": "next", "claimed_by": "", "branch": "",
          "touchpoints": ["web/src/x.ts"]}


def _orphaned_build_tree(tmp_path: Path) -> tuple[Path, Path]:
    """GRPH-2066's shape. `gb/line-104` is pushed, HEAD equals `origin/gb/line-104`, git
    calls the tree clean, and no child of this run is in it. The child that built it ran
    under an earlier `until` that exited with it still running, so nothing reaped it: its
    gitignored seat file is still there."""
    repo, stale = _clone_with_held_branch(tmp_path, dirty=False)
    (repo / ".git" / "info" / "exclude").write_text(".gbfleet-instruction\n")
    (stale / ".gbfleet-instruction").write_text("WORKER-DEAD\n")
    assert _git(stale, "status", "--porcelain") == ""
    assert _git(stale, "rev-parse", "HEAD") == _git(repo, "rev-parse", "origin/gb/line-104")
    return repo, stale


def test_an_unreaped_build_tree_holding_a_base_conflict_bounce_is_resumed(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-2066. GRPH-1690 was bounced for a base conflict. Its build worktree is clean
    to git, matches the remote, has no live child, and still carries the dead builder's
    seat file. The item is unclaimed, so nobody can be working in it: the seat file is
    removed with the checkout and the resume starts on `gb/line-104` this cycle.

    Sabotage: drop the `unheld` hand-over in `_start` (pass False). The seat file reads
    as dirt, the holder is kept, and the run ends `spawn_failed` with `resume_blocked`.
    """
    repo, stale = _orphaned_build_tree(tmp_path)
    workspace = tmp_path / "ws"
    events = _capture_emit(monkeypatch)
    planner, supervisor = _clients(
        workspace, clusters=1, workers=0, bound_seats=True,
        cluster_items=[["GRPH-1690"]], item_rows=[dict(_BASE_CONFLICT)],
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1), base_branch="main",
    )
    assert not any(name == "resume_blocked" for name, _ in events), result.as_json()
    assert result.spawned == 1, result.as_json()
    assert result.wave.spawned[0].branch == "gb/line-104"
    assert any(name == "resume_reclaimed" for name, _ in events), events
    assert not porcelain_lists_worktree(_git(repo, "worktree", "list", "--porcelain"), stale)
    assert _git(repo, "show", "gb/line-104:kept.py") == "round-1"


@pytest.mark.parametrize("row", [
    {"claimed_by": "GRPH-A9", "status": "in_progress"},
    {"claimed_by": "", "status": "in_progress"},
    {"claimed_by": "GRPH-A9", "status": "next"},
])
def test_a_seat_file_holder_of_a_claimed_item_is_kept(tmp_path: Path, row):
    """GRPH-2066 does not loosen GRPH-2031: while the item is held, or its row says so,
    a seat file may be a live child's credential and the checkout stays.

    Sabotage: treat a seat-file-only holder as reclaimable whatever the row says. The
    checkout is removed under a child that may still be running in it.
    """
    from gbfleet.supervisor import _item_unheld

    repo, stale = _orphaned_build_tree(tmp_path)
    unheld = _item_unheld(dict(_BASE_CONFLICT, **row))
    assert unheld is False
    assert _reclaim_idle_worktree(repo, "gb/line-104", stale, [], unheld=unheld) is False
    assert (stale / ".gbfleet-instruction").exists()


def test_a_seat_file_holder_with_uncommitted_work_is_kept_even_when_unheld(tmp_path: Path):
    """GRPH-2066. Only the seat file is forgiven: a change git sees still keeps the tree.

    Sabotage: drop the `porcelain` check in `_reclaim_idle_worktree`. Only git's own
    refusal is left, the seat file is deleted before it, and the test fails.
    """
    repo, stale = _orphaned_build_tree(tmp_path)
    (stale / "unsaved.py").write_text("x\n")
    assert _reclaim_idle_worktree(repo, "gb/line-104", stale, [], unheld=True) is False
    assert (stale / "unsaved.py").exists()
    assert (stale / ".gbfleet-instruction").exists()


def test_a_blocked_resume_does_not_take_every_seat_from_a_ready_item(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-2066. Same fixture, holder dirty, so GRPH-1690's resume stays blocked. GRPH-2
    is ready in another cluster. The run starts GRPH-2 in the same run; it does not mint
    seat after seat for the blocked item until `spawn_failed`.

    Sabotage: drop `cooled.add(seed)` in `run`'s ResumeBlocked handler. Every pick is
    GRPH-1690 again, GRPH-2 never gets a seat, and the run spins until the timeout.
    """
    repo, stale = _orphaned_build_tree(tmp_path)
    (stale / "dirty.txt").write_text("unsaved\n")
    workspace = tmp_path / "ws"
    events = _capture_emit(monkeypatch)
    mints: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=2, workers=0, bound_seats=True,
        cluster_items=[["GRPH-1690"], ["GRPH-2"]],
        item_rows=[dict(_BASE_CONFLICT), dict(_READY)], minted_args=mints,
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=2), base_branch="main",
    )
    blocked = [f for name, f in events if name == "resume_blocked"]
    assert blocked, events
    assert any(name == "delegated" and f.get("item") == "GRPH-2" for name, f in events), (
        events, result.as_json())
    assert result.spawned >= 1, result.as_json()
    assert all(c.branch != "gb/line-104" for c in result.wave.spawned)
    assert stale.exists()


# ---- GRPH-2563: a rework after sign-off continues on the branch that has the PR ---------

_SIGNED_OFF_REWORK = {
    "status": "next", "claimed_by": "", "branch": "gb/w-3",
    "bounce_reason": "head moved past the sign-off: signed off at A, the PR is now at B",
}


def _signed_off_then_reworked(git_repo: Path) -> tuple[str, str]:
    """`gb/w-3` carries A (signed off) and then B (the rework). Returns (A, B)."""
    _git(git_repo, "checkout", "-q", "-b", "gb/w-3")
    (git_repo / "built.py").write_text("A\n")
    _git(git_repo, "add", "-A")
    _git(git_repo, *_CFG, "commit", "-qm", "GRPH-9: build")
    signed = _git(git_repo, "rev-parse", "HEAD")
    (git_repo / "built.py").write_text("B\n")
    _git(git_repo, *_CFG, "commit", "-qam", "GRPH-9: rework")
    head = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "main")
    return signed, head


def _spawn_rework(git_repo, workspace, scripts, monkeypatch, children, occupied, row=None):
    from gbfleet import until_delegate
    from gbfleet.seat import Seat
    from tests.test_supervisor import _factory as sup_factory, _server

    rows = {"GRPH-9": dict(_SIGNED_OFF_REWORK if row is None else row)}
    monkeypatch.setattr(until_delegate, "item_status", lambda _planner: rows)
    client = _server(workspace, items=[{"id": k, **v} for k, v in rows.items()])
    seat = Seat(code="WORKER-7F3K", server_url="http://gb.invalid", api_key=KEY,
                item="GRPH-9")
    wave = Wave()
    try:
        until_delegate._spawn_one(
            wave, children, occupied, lambda: None, seat,
            sup_factory(scripts, "works_then_exits"), git_repo, workspace, "w", client,
            Limits(max_workers=1), client, False, base="main",
        )
    finally:
        for child in children:
            proc = getattr(child, "process", None)
            if proc is not None and proc.poll() is None:
                proc.terminate()
    return wave


def test_one_run_builds_an_item_then_reworks_it_on_the_same_branch(
    git_repo: Path, tmp_path: Path, scripts, monkeypatch,
):
    """GRPH-2563, as it happened: both spawns are the drain's own `_spawn_one`, sharing the
    run's `occupied` and `children`. Nothing here puts the branch in `occupied` by hand.

    The first spawn cuts one branch and its child builds A there. The child exits, the run
    drops it from `children` (as `until.run` does every cycle) and its worktree is reaped.
    The item is signed off at A, the head moves to B, and it is sent back. The second spawn
    of the same run starts the rework on that same branch at B. No second branch is cut.

    Sabotage: drop `release_own_branch` from `_spawn_one` and drop the `bounced in taken`
    guard in `_start`. The rework is cut onto a fresh branch at the base, and this fails.
    """
    workspace = tmp_path / "ws"
    children: list = []
    occupied: set[str] = set()
    first = {"status": "next", "claimed_by": "", "branch": ""}
    _spawn_rework(git_repo, workspace, scripts, monkeypatch, children, occupied, row=first)
    (builder,) = children
    cut = builder.branch
    assert cut.startswith("gb/w-")
    assert occupied == {cut}, "the run records the builder's branch as taken"

    # The builder's work is committed as A and it exits. A second commit moves the head to B.
    builder.process.wait(timeout=30)
    tree = Path(builder.worktree)
    (tree / "built.py").write_text("A\n")
    _git(tree, "add", "built.py")
    _git(tree, *_CFG, "commit", "-qm", "GRPH-9: build")
    (tree / "built.py").write_text("B\n")
    _git(tree, *_CFG, "commit", "-qam", "GRPH-9: rework")
    head = _git(tree, "rev-parse", "HEAD")
    # What the run does with a child that exited: reaped, and dropped from `children`.
    _git(git_repo, "worktree", "remove", "--force", str(tree))
    children[:] = [c for c in children if c.running]
    assert children == [] and occupied == {cut}, "still taken, with nobody on it"

    sent_back = {**_SIGNED_OFF_REWORK, "branch": cut}
    wave = _spawn_rework(git_repo, workspace, scripts, monkeypatch, children, occupied,
                         row=sent_back)

    assert [c.branch for c in children] == [cut], (wave.failures, wave.resume_blocked)
    assert wave.resumed == [cut]
    assert _git(Path(children[0].worktree), "rev-parse", "HEAD") == head
    assert _wave_heads(git_repo) == {cut}, "a fresh branch was cut"


def test_a_rework_after_sign_off_continues_on_the_branch_with_the_pr(
    git_repo: Path, tmp_path: Path, scripts, monkeypatch,
):
    """GRPH-2563. GRPH-9 was built on `gb/w-3` by a child that has since exited, signed off
    at A, and sent back when its head moved to B. The drain's `occupied` still names
    `gb/w-3` from that first child. The rework child starts on `gb/w-3` at B — the branch
    the PR follows — and no fresh `gb/w-N` is cut.

    Sabotage: drop `release_own_branch` from `_spawn_one` and drop the `bounced in taken`
    guard in `_start`. The rework is cut onto a fresh `gb/w-1` with no PR, and this fails.
    """
    _signed, head = _signed_off_then_reworked(git_repo)
    workspace = tmp_path / "ws"
    children: list = [_Gone("gb/w-3")]
    occupied = {"gb/w-3"}
    wave = _spawn_rework(git_repo, workspace, scripts, monkeypatch, children, occupied)

    started = [c for c in children if not isinstance(c, _Gone)]
    assert [c.branch for c in started] == ["gb/w-3"], (wave.failures, wave.resume_blocked)
    assert wave.resumed == ["gb/w-3"]
    _git(git_repo, "merge-base", "--is-ancestor", head, "gb/w-3")
    assert _wave_heads(git_repo) == {"gb/w-3"}, "a fresh branch was cut"


def test_a_rework_whose_branch_a_running_child_holds_waits_and_cuts_nothing(
    git_repo: Path, tmp_path: Path, scripts, monkeypatch,
):
    """GRPH-2563. The item's branch is still taken by a running child of this wave. The
    rework is refused (`ResumeBlocked`), never put on a fresh branch with no PR.

    Sabotage: drop the `bounced in taken` guard in `_start`. A fresh `gb/w-1` is cut.
    """
    from gbfleet.supervisor import ResumeBlocked

    _signed_off_then_reworked(git_repo)
    workspace = tmp_path / "ws"
    children: list = [_Gone("gb/w-3", running=True)]
    with pytest.raises(ResumeBlocked):
        _spawn_rework(git_repo, workspace, scripts, monkeypatch, children, {"gb/w-3"})
    assert len(children) == 1
    assert _wave_heads(git_repo) == {"gb/w-3"}, "a fresh branch was cut"


class _Gone:
    """The child that built the item: exited (or still running), its branch in `occupied`."""

    def __init__(self, branch: str, running: bool = False) -> None:
        self.branch, self.running = branch, running


def test_release_own_branch_frees_only_the_items_branch_and_only_when_nobody_runs_on_it():
    from gbfleet.until_delegate import release_own_branch

    rows = {"GRPH-9": {"branch": "gb/w-3"}, "GRPH-8": {"branch": "gb/w-2"}}
    occupied = {"gb/w-2", "gb/w-3"}
    assert release_own_branch(occupied, [_Gone("gb/w-3", running=True)], "GRPH-9", rows) == ""
    assert occupied == {"gb/w-2", "gb/w-3"}
    assert release_own_branch(occupied, [_Gone("gb/w-3")], "GRPH-9", rows) == "gb/w-3"
    assert occupied == {"gb/w-2"}
    assert release_own_branch(occupied, [], None, rows) == ""
    assert release_own_branch(occupied, [], "GRPH-7", rows) == ""
    assert occupied == {"gb/w-2"}
