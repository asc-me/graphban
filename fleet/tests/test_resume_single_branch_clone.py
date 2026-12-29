"""GRPH-3329 — a drain in a single-branch clone resumes a branch another machine pushed.

The clone's only refspec is `+refs/heads/main:refs/remotes/origin/main`. A bare
`git fetch origin <branch>` there writes FETCH_HEAD and no tracking ref, so the resume
read the branch as deleted, and the drain said it was "held by an unknown checkout"
while burning a seat per pass. The resume tests before this file used full clones,
where the fetch also updates the tracking ref, so nothing surfaced it.

Sabotage arms (each reddens the test named):
- revert `_ensure_local_branch`'s fetch to the bare `git fetch <remote> <branch>`:
  the single-branch resume test ends `spawn_failed` again.
- drop the fetch returncode check (every failure reads as a missing branch): the
  failed-fetch test reads "gone locally and not on the remote" again.
- hardcode "an unknown checkout" back into `run`'s ResumeBlocked line: the reason
  assertions go red.
- revert `resolve_base` / `refresh_ref` to the bare fetch: their single-branch tests
  read the non-default base as missing / stale.
- swallow every `ResumeFailed` in `prior_resume` (return no branch on a fetch
  failure too): the released-item test starts a child on `gb/wave-*`.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import worktree as wt
from gbfleet.supervisor import Limits
from gbfleet.until import run
from tests.test_supervisor import KEY, _factory
from tests.test_until import _capture_emit, _clients

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]
LINE = "GRPH-L1"
ITEM = "GRPH-1690"
BRANCH = "gb/line-104"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _single_branch_clone(tmp_path: Path, *, branches: tuple[str, ...] = (BRANCH,)) -> Path:
    """A `git clone --single-branch` of a remote that carries main and `branches`.

    The branches are pushed from a seed repo — another machine's work. The clone's
    configured refspec covers main only, which is the shape the drain on ms-s1-ubt had.
    """
    bare = tmp_path / "remote.git"
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()

    def g(*args: str, cwd: Path = seed) -> None:
        subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t.t")
    g("config", "user.name", "t")
    g("config", "core.autocrlf", "false")
    g("remote", "add", "origin", str(bare))
    (seed / "README.md").write_text("x\n")
    g("add", "-A")
    g("commit", "-qm", "first")
    g("push", "-q", "-u", "origin", "main")
    for branch in branches:
        g("checkout", "-q", "-b", branch)
        (seed / "kept.py").write_text("round-1\n")
        g("add", "-A")
        g("commit", "-qm", "round 1")
        g("push", "-q", "-u", "origin", branch)
        g("checkout", "-q", "main")
    clone = tmp_path / "drain"
    subprocess.run(
        ["git", "clone", "--quiet", "--single-branch", "--branch", "main",
         str(bare), str(clone)], check=True, capture_output=True, text=True)
    # resume_bounced runs `git merge`, which needs the repo's own identity.
    _git(clone, "config", "user.email", "test@example.invalid")
    _git(clone, "config", "user.name", "Test")
    _git(clone, "config", "core.autocrlf", "false")
    assert _git(clone, "config", "--get-all", "remote.origin.fetch") == (
        "+refs/heads/main:refs/remotes/origin/main")
    return clone


def _row(branch: str = BRANCH, **extra) -> dict:
    return {"id": ITEM, "status": "next", "claimed_by": "", "branch": branch,
            "bounce_reason": "tests failed",
            "touchpoints": ["fleet/src/gbfleet/worktree.py"], **extra}


def _run(repo: Path, tmp_path: Path, scripts, state: Path, *, row: dict | None = None,
         empty_ticks: int = 1, delegations: list | None = None,
         line: bool = False):
    workspace = tmp_path / "ws"
    rows = [row if row is not None else _row()]
    kw: dict = {}
    if line:
        rows = [dict(rows[0], line_id=LINE, description="## Acceptance\n- ok\n")]
        kw = dict(maintenance_line={"id": LINE, "key": LINE}, backlog=rows)
    planner, supervisor = _clients(
        workspace, clusters=1, workers=0, bound_seats=True,
        cluster_items=[[ITEM]], item_rows=rows,
        delegations=delegations, **kw,
    )
    return run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None,
        empty_ticks=empty_ticks, limits=Limits(max_workers=1, max_children=1),
        base_branch="main", **({"line": ""} if line else {}),
    )


def _fail_fetch(monkeypatch, branch: str, *, timeout: bool = False) -> None:
    """Make the fetch of `branch` fail (or time out); every other git call is real."""
    real = wt._bounded_git

    def wrapped(args, cwd):
        if args[:2] == ["git", "fetch"] and any(branch in a for a in args):
            if timeout:
                return subprocess.CompletedProcess(
                    args, 124, "", f"timed out after {wt.GIT_NETWORK_TIMEOUT:g}s")
            return subprocess.CompletedProcess(
                args, 128, "",
                "fatal: unable to access 'http://gb.invalid/': Could not resolve host")
        return real(args, cwd)

    monkeypatch.setattr(wt, "_bounded_git", wrapped)


def test_a_single_branch_clone_resumes_a_branch_only_the_remote_has(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """The acceptance walk: the branch exists on the remote and not locally, and the
    clone's refspec covers main only. The child starts on it at the remote's tip, and
    the configured refspec is left unchanged. Fails on the pre-fix code: the fetch
    writes FETCH_HEAD only and the resume reads the branch as deleted.
    """
    repo = _single_branch_clone(tmp_path)
    bare = tmp_path / "remote.git"
    tip = _git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state)
    assert result.spawned == 1, result.as_json()
    child = result.wave.spawned[0]
    assert child.branch == BRANCH, [c.branch for c in result.wave.spawned]
    assert result.wave.resumed == [BRANCH]
    # The tracking ref the fetch wrote is the remote's tip, and the local branch
    # carries it (a salvage commit may sit on top after the child exits).
    assert _git(repo, "rev-parse", f"refs/remotes/origin/{BRANCH}") == tip
    _git(repo, "merge-base", "--is-ancestor", tip, BRANCH)
    assert _git(repo, "show", f"{BRANCH}:kept.py") == "round-1"
    assert _git(repo, "config", "--get-all", "remote.origin.fetch") == (
        "+refs/heads/main:refs/remotes/origin/main")
    assert not any(name == "resume_blocked" for name, _ in events), events
    assert not any(name == "resume_miss" for name, _ in events), events


def test_a_branch_really_missing_from_the_remote_says_so(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """A branch the remote does not carry keeps the honest "gone" sentence — and no
    surface calls that "held by an unknown checkout"."""
    repo = _single_branch_clone(tmp_path)
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, row=_row("gb/gone"))
    assert result.spawned == 0, result.as_json()
    assert result.reason == "spawn_failed", result.as_json()
    assert "gb/gone" in result.detail
    assert "gone locally and not on the remote" in result.detail
    assert "unknown checkout" not in result.detail
    assert all("unknown checkout" not in line for line in result.as_json()["spawn_failed"])
    blocked = [f for name, f in events if name == "resume_blocked"]
    assert blocked and all("gone locally and not on the remote" in f["detail"]
                           for f in blocked), events


@pytest.mark.parametrize("failure", ["refused", "timeout"])
def test_a_failed_fetch_says_it_failed_not_that_the_branch_is_gone(
        tmp_path: Path, scripts, state: Path, monkeypatch, failure):
    """A fetch that could not reach the remote (or timed out) is reported as that.
    The branch is ON the remote; calling it gone is the defect's second lie."""
    repo = _single_branch_clone(tmp_path)
    _fail_fetch(monkeypatch, BRANCH, timeout=(failure == "timeout"))
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state)
    assert result.spawned == 0, result.as_json()
    assert result.reason == "spawn_failed", result.as_json()
    assert "could not be fetched" in result.detail
    if failure == "timeout":
        assert "timed out" in result.detail
    assert "gone locally and not on the remote" not in result.detail
    assert "unknown checkout" not in result.detail
    assert all("unknown checkout" not in line for line in result.as_json()["spawn_failed"])
    blocked = [f for name, f in events if name == "resume_blocked"]
    assert blocked and all("could not be fetched" in f["detail"] for f in blocked), events


def test_the_left_item_event_carries_the_fetch_reason(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """`ready_item_left` on a --line cycle says WHY the item was left: the fetch
    reason, not "no reason given" and not "an unknown checkout"."""
    repo = _single_branch_clone(tmp_path)
    _fail_fetch(monkeypatch, BRANCH)
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, line=True)
    assert result.reason == "spawn_failed", result.detail
    left = [f for name, f in events if name == "ready_item_left" and f.get("item") == ITEM]
    assert left, events
    assert all("could not be fetched" in f["detail"] for f in left), left
    assert all("unknown checkout" not in f["detail"] for f in left), left
    assert all("no reason given" not in f["detail"] for f in left), left


def test_a_fetch_failure_is_retried_next_pass_with_one_seat_per_pass(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """The item stays claimable: a later pass tries it again, and each pass mints at
    most one seat for it (cooling), not one per pick. Two passes, two seats, two
    resume_blocked events — then the run ends spawn_failed rather than spinning."""
    repo = _single_branch_clone(tmp_path)
    _fail_fetch(monkeypatch, BRANCH)
    events = _capture_emit(monkeypatch)
    delegations: list[dict] = []
    result = _run(repo, tmp_path, scripts, state, empty_ticks=2,
                  delegations=delegations)
    assert result.reason == "spawn_failed", result.as_json()
    blocked = [f for name, f in events if name == "resume_blocked" and f.get("item") == ITEM]
    assert len(blocked) == 2, events
    # A bound seat is minted by the delegate call itself: one open per pass, each
    # withdrawn on the block, never a second seat within the same pass.
    opened = [d for d in delegations if d.get("id") == ITEM and d.get("seat")
              and not d.get("withdraw")]
    withdrew = [d for d in delegations if d.get("id") == ITEM and d.get("withdraw")]
    assert len(opened) == 2 and len(withdrew) == 2, delegations


def test_a_released_items_fetch_failure_is_not_a_fresh_cut(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """A released item has no bounce, so resume goes through `prior_resume`.

    That used to catch the fetch failure and return no branch, and `_start` cut
    `gb/wave-*` from main while `gb/line-104` still held the prior commit on the
    remote. The failure is `resume_blocked` — the same words as a bounced item —
    and `ready_item_left` carries them. No child starts.
    """
    repo = _single_branch_clone(tmp_path)
    _fail_fetch(monkeypatch, BRANCH, timeout=True)
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, row=_row(bounce_reason=""),
                  line=True)
    assert result.spawned == 0, result.as_json()
    assert result.reason == "spawn_failed", result.as_json()
    assert "could not be fetched" in result.detail
    assert "timed out" in result.detail
    assert "gone locally and not on the remote" not in result.detail
    assert "unknown checkout" not in result.detail
    assert all("unknown checkout" not in line for line in result.as_json()["spawn_failed"])
    assert _git(repo, "branch", "--list", "gb/wave-*") == ""
    blocked = [f for name, f in events if name == "resume_blocked"]
    assert blocked and all("could not be fetched" in f["detail"] for f in blocked), events
    left = [f for name, f in events if name == "ready_item_left" and f.get("item") == ITEM]
    assert left, events
    assert all("could not be fetched" in f["detail"] for f in left), left
    assert all("unknown checkout" not in f["detail"] for f in left), left


def test_a_released_items_fetch_failure_is_retried_next_pass_with_one_seat(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """Cooling still holds for a released item: a later pass tries the fetch again,
    one seat per pass, and neither pass cuts a fresh branch."""
    repo = _single_branch_clone(tmp_path)
    _fail_fetch(monkeypatch, BRANCH, timeout=True)
    events = _capture_emit(monkeypatch)
    delegations: list[dict] = []
    result = _run(repo, tmp_path, scripts, state, row=_row(bounce_reason=""),
                  empty_ticks=2, delegations=delegations)
    assert result.spawned == 0, result.as_json()
    assert result.reason == "spawn_failed", result.as_json()
    blocked = [f for name, f in events if name == "resume_blocked" and f.get("item") == ITEM]
    assert len(blocked) == 2, events
    opened = [d for d in delegations if d.get("id") == ITEM and d.get("seat")
              and not d.get("withdraw")]
    withdrew = [d for d in delegations if d.get("id") == ITEM and d.get("withdraw")]
    assert len(opened) == 2 and len(withdrew) == 2, delegations
    assert _git(repo, "branch", "--list", "gb/wave-*") == ""


def test_a_released_item_whose_branch_is_gone_still_starts_fresh(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """No prior work is still the first spawn. A recorded name the remote does not
    have is absent, not a failed fetch, and the child starts on a new `gb/wave-*`
    branch. Blocking here would refuse every first attempt that named a branch
    nobody pushed.
    """
    repo = _single_branch_clone(tmp_path)
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state,
                  row=_row("gb/never-pushed", bounce_reason=""))
    assert result.spawned == 1, result.as_json()
    assert result.ok is True, result.as_json()
    child = result.wave.spawned[0]
    assert child.branch.startswith("gb/wave-"), child.branch
    assert child.branch != "gb/never-pushed"
    assert result.wave.resumed == []
    assert not any(name == "resume_blocked" for name, _ in events), events


# ---- the same defect in the other fetch-by-name-then-read-tracking-ref sites ----------


def test_resolve_base_finds_a_non_default_base_in_a_single_branch_clone(tmp_path: Path):
    """`--base stable` in a single-branch clone: the bare-name fetch writes FETCH_HEAD
    only and the tracking-ref probe read the base as missing. The explicit refspec
    resolves it without touching the configured refspec."""
    repo = _single_branch_clone(tmp_path, branches=("stable",))
    assert wt.resolve_base(repo, "origin", "stable") == "origin/stable"
    assert _git(repo, "rev-parse", "--verify", "refs/remotes/origin/stable")
    assert _git(repo, "config", "--get-all", "remote.origin.fetch") == (
        "+refs/heads/main:refs/remotes/origin/main")


def test_refresh_ref_moves_a_non_default_base_in_a_single_branch_clone(tmp_path: Path):
    """A non-default base that moved on the remote: the bare-name fetch returns 0 but
    leaves the tracking ref stale (or absent), so "behind" measures against nothing.
    The explicit refspec moves it to the remote's new tip."""
    repo = _single_branch_clone(tmp_path, branches=("stable",))
    seed = tmp_path / "seed"
    _git(seed, "checkout", "-q", "stable")
    (seed / "moved.py").write_text("new\n")
    _git(seed, "add", "-A")
    _git(seed, *_CFG, "commit", "-qm", "stable moved")
    _git(seed, "push", "-q", "origin", "stable")
    tip = _git(seed, "rev-parse", "stable")
    assert wt.refresh_ref(repo, "origin", "origin/stable") is True
    assert _git(repo, "rev-parse", "refs/remotes/origin/stable") == tip
