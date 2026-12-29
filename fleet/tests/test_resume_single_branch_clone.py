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

import shlex
import subprocess
from pathlib import Path

import pytest

from gbfleet import mcp, warm
from gbfleet import worktree as wt
from gbfleet.mcp import Fleet
from gbfleet.supervisor import Limits, WaveBase
from gbfleet.until import run
from gbfleet.until_delegate import _prior_work_check
from tests.test_supervisor import KEY, _factory, _server
from tests.test_until import _capture_emit, _clients

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]
LINE = "GRPH-L1"
ITEM = "GRPH-1690"
BRANCH = "gb/line-104"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _single_branch_clone(tmp_path: Path, *, branches: tuple[str, ...] = (BRANCH,),
                         single_branch: bool = True) -> Path:
    """A `git clone --single-branch` of a remote that carries main and `branches`.

    The branches are pushed from a seed repo — another machine's work. The clone's
    configured refspec covers main only, which is the shape the drain on ms-s1-ubt had.
    `single_branch=False` gives a full clone, whose refspec covers every head — the
    shape where `git remote prune` alone clears a conflicting tracking ref.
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
    clone_args = ["git", "clone", "--quiet", "--branch", "main"]
    if single_branch:
        clone_args.append("--single-branch")
    subprocess.run([*clone_args, str(bare), str(clone)],
                   check=True, capture_output=True, text=True)
    # resume_bounced runs `git merge`, which needs the repo's own identity.
    _git(clone, "config", "user.email", "test@example.invalid")
    _git(clone, "config", "user.name", "Test")
    _git(clone, "config", "core.autocrlf", "false")
    expected = ("+refs/heads/main:refs/remotes/origin/main" if single_branch
                else "+refs/heads/*:refs/remotes/origin/*")
    assert _git(clone, "config", "--get-all", "remote.origin.fetch") == expected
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


# ---- GRPH-3339: errors that never clear, and a local branch behind the remote ---------


def _unreachable_remote(repo: Path, tmp_path: Path) -> None:
    """Point origin at a path that is not a repository: a real fetch failure, no mock."""
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "no-such-remote.git"))


def _ref_absent(repo: Path, ref: str) -> bool:
    probe = subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref],
                           cwd=repo, capture_output=True, text=True)
    return probe.returncode != 0


def _ssh_banner_remote(repo: Path, bare: Path, monkeypatch) -> None:
    """An SSH remote whose host prints a long banner before every git command.

    The banner is real stderr from a real `git fetch`: the wrapper prints it, then execs
    the upload-pack/receive-pack git asked for against the bare repo. The fatal line ends
    up past 200 characters, which is where the pre-fix match stopped reading.
    """
    line = "#" * 104
    script = bare.parent / "banner-ssh.sh"
    script.write_text(
        "#!/bin/sh\n"
        + f'printf "%s\\n" "{line}" >&2\n' * 3
        + 'cd "$(dirname "$0")" || exit 1\n'
        + 'exec "${2%% *}" ' + shlex.quote(bare.name) + "\n", encoding="utf-8")
    # Keep the Windows drive and backslashes out of the SSH URL. Git's shell needs
    # a quoted, forward-slash script path and the simple variant passes host, command.
    _git(repo, "remote", "set-url", "origin", f"git@localhost:{bare.name}")
    monkeypatch.setenv("GIT_SSH_COMMAND", f"sh {shlex.quote(script.as_posix())}")
    monkeypatch.setenv("GIT_SSH_VARIANT", "simple")


@pytest.mark.parametrize("bad", ["gb/has space", "https://github.com/o/r/pull/123"])
def test_an_invalid_recorded_branch_name_ends_in_a_fresh_cut(
        tmp_path: Path, scripts, state: Path, monkeypatch, bad):
    """A recorded name that is not a valid ref can never be fetched. Retrying it every
    pass is the defect; it ends in a fresh cut, and the refusal is permanent (not a
    fetch failure), naming what to fix. Sabotage: classify it `fetch_failed=True` and
    the item is `spawn_failed` on every pass instead of starting."""
    repo = _single_branch_clone(tmp_path)
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, row=_row(bad, bounce_reason=""))
    assert result.spawned == 1, result.as_json()
    child = result.wave.spawned[0]
    assert child.branch.startswith("gb/wave-"), child.branch
    assert child.branch != bad
    assert result.wave.resumed == []
    assert not any(name == "resume_blocked" for name, _ in events), events
    with pytest.raises(wt.ResumeFailed) as exc:
        wt._ensure_local_branch(repo, bad)
    assert exc.value.fetch_failed is False
    assert "not a valid git branch name" in str(exc.value)


@pytest.mark.parametrize("local_present", [False, True])
@pytest.mark.parametrize("single_branch", [True, False])
def test_a_stale_tracking_ref_conflict_is_cleared_and_the_branch_resumed(
        tmp_path: Path, scripts, state: Path, monkeypatch, single_branch, local_present):
    """A tracking ref at a parent path (`origin/gb`) blocks the fetch of `gb/x`. It never
    clears by itself, so the item was refused every pass. The stale ref is removed and
    the fetch retried — in a full clone by `git remote prune`, in a single-branch clone
    (whose refspec prune does not cover) by name — and the branch resumes at the remote's
    tip. With a local branch behind, skipping the retry can also make the released item
    look like it has no prior work and start a fresh branch."""
    if single_branch:
        # The clone never fetched gb/x, so the stale parent ref can sit beside nothing.
        repo = _single_branch_clone(tmp_path, branches=("gb/x",))
    else:
        # A full clone that fetched `gb` long ago; the remote then swapped gb for gb/x,
        # leaving origin/gb stale and origin/gb/x absent. prune covers it here.
        repo = _single_branch_clone(tmp_path, branches=("gb",), single_branch=False)
        seed = tmp_path / "seed"
        _git(seed, "push", "-q", "origin", "--delete", "gb")
        _git(seed, "branch", "-D", "gb")
        _git(seed, "checkout", "-q", "-b", "gb/x")
        (seed / "kept.py").write_text("round-1\n")
        _git(seed, "add", "-A")
        _git(seed, *_CFG, "commit", "-qm", "round 1")
        _git(seed, "push", "-q", "-u", "origin", "gb/x")
        _git(seed, "checkout", "-q", "main")
    if local_present:
        _git(repo, "branch", "gb/x", "origin/main")
    if single_branch:
        _git(repo, "update-ref", "refs/remotes/origin/gb", "origin/main")
    tip = _git(tmp_path / "remote.git", "rev-parse", "refs/heads/gb/x")
    assert not _ref_absent(repo, "refs/remotes/origin/gb")
    assert _ref_absent(repo, "refs/remotes/origin/gb/x")
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, row=_row("gb/x", bounce_reason=""))
    assert result.spawned == 1, result.as_json()
    child = result.wave.spawned[0]
    assert child.branch == "gb/x", [c.branch for c in result.wave.spawned]
    assert result.wave.resumed == ["gb/x"]
    _git(repo, "merge-base", "--is-ancestor", tip, "refs/heads/gb/x")
    assert _git(repo, "show", "gb/x:kept.py") == "round-1"
    assert _ref_absent(repo, "refs/remotes/origin/gb")
    assert not any(name == "resume_blocked" for name, _ in events), events


def test_an_invalid_recorded_branch_name_on_a_bounce_is_a_named_hold(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """A bounced item whose recorded name is not a valid ref cannot resume it. The bounce
    ends in a named hold saying what to fix — not a temporary refusal repeated every pass,
    and not a silent fresh cut that drops the bounce. Sabotage: classify the invalid name
    `fetch_failed=True` and the hold reads as a fetch failure instead of naming the fix."""
    repo = _single_branch_clone(tmp_path)
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state,
                  row=_row("gb/has space", bounce_reason="tests failed"))
    assert result.spawned == 0, result.as_json()
    assert result.reason == "spawn_failed", result.as_json()
    assert "not a valid git branch name" in result.detail
    assert "could not be fetched" not in result.detail
    blocked = [f for name, f in events if name == "resume_blocked"]
    assert blocked and all("not a valid git branch name" in f["detail"]
                           for f in blocked), events


def test_a_deleted_branch_behind_a_long_ssh_banner_is_gone_not_a_failed_fetch(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """An SSH host's banner pushes `couldn't find remote ref` past the 200 characters the
    pre-fix match read, so a deleted branch read as a temporary fetch failure and the
    item was refused every pass. The whole stderr is matched: the branch is gone, and a
    released item starts fresh. Sabotage: truncate before matching and this ends
    `spawn_failed`."""
    repo = _single_branch_clone(tmp_path)
    bare = tmp_path / "remote.git"
    _ssh_banner_remote(repo, bare, monkeypatch)
    fetch = wt._fetch_branch(repo, "origin", "gb/gone")
    assert fetch.returncode != 0
    assert fetch.stderr.index("couldn't find remote ref") > 200
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, row=_row("gb/gone", bounce_reason=""))
    assert result.spawned == 1, result.as_json()
    child = result.wave.spawned[0]
    assert child.branch.startswith("gb/wave-"), child.branch
    assert result.wave.resumed == []
    assert not any(name == "resume_blocked" for name, _ in events), events


def test_an_unreachable_remote_is_temporary_and_creates_no_branch(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """A remote that cannot be reached is still a temporary fetch failure: the item is
    left claimable, no branch is created, and nothing is cut from the base over work the
    remote may still hold. Only the branch's fetch fails; the base fetch is real git."""
    repo = _single_branch_clone(tmp_path)
    _fail_fetch(monkeypatch, BRANCH)
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, row=_row(bounce_reason="tests failed"))
    assert result.spawned == 0, result.as_json()
    assert result.reason == "spawn_failed", result.as_json()
    assert "could not be fetched" in result.detail
    assert "gone locally and not on the remote" not in result.detail
    assert _ref_absent(repo, f"refs/heads/{BRANCH}")
    assert _git(repo, "branch", "--list", "gb/wave-*") == ""
    blocked = [f for name, f in events if name == "resume_blocked"]
    assert blocked and all("could not be fetched" in f["detail"] for f in blocked), events


def test_a_local_branch_behind_the_remote_is_moved_forward_before_the_agent_starts(
        tmp_path: Path, scripts, state: Path, monkeypatch):
    """The local branch sits at the base while the remote has a commit on top. The resume
    used the local branch as it was, starting the agent on old work. It is fast-forwarded
    to the remote's tip first, so the child starts on the round-1 commit. Sabotage: return
    early when the local branch exists and kept.py is absent from the resumed branch."""
    repo = _single_branch_clone(tmp_path)
    bare = tmp_path / "remote.git"
    tip = _git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    _git(repo, "branch", BRANCH, "origin/main")  # local one commit behind the remote
    assert _git(repo, "rev-parse", BRANCH) != tip
    events = _capture_emit(monkeypatch)
    result = _run(repo, tmp_path, scripts, state, row=_row(bounce_reason="tests failed"))
    assert result.spawned == 1, result.as_json()
    child = result.wave.spawned[0]
    assert child.branch == BRANCH, [c.branch for c in result.wave.spawned]
    assert result.wave.resumed == [BRANCH]
    _git(repo, "merge-base", "--is-ancestor", tip, BRANCH)
    assert _git(repo, "show", f"{BRANCH}:kept.py") == "round-1"
    assert not any(name == "resume_blocked" for name, _ in events), events


@pytest.mark.parametrize("shape", ["ahead", "diverged", "diverged_same_name_tag"])
def test_a_local_branch_with_commits_the_remote_lacks_is_never_reset(
        tmp_path: Path, shape):
    """A local branch ahead of, or diverged from, the remote is never moved: its own
    commits are not the remote's to overwrite. `diverged_same_name_tag` is the same
    divergence plus a tag named exactly as the branch, pointing at main: the short
    name resolves the tag, so an ancestor check on it sees main and fast-forwards
    the branch onto the remote, dropping the local commit. The assertion reads
    `refs/heads/`, because `rev-parse <branch>` returns the tag. Sabotage: resolve
    the short name, or fast-forward whenever the tips differ, and the local commit
    is lost."""
    repo = _single_branch_clone(tmp_path)
    bare = tmp_path / "remote.git"
    remote_tip = _git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    _git(repo, "fetch", "--quiet", "origin",
         f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
    _git(repo, "branch", BRANCH, f"origin/{BRANCH}")
    _git(repo, "checkout", "-q", BRANCH)
    (repo / "local.py").write_text("local work\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "local commit")
    local_tip = _git(repo, "rev-parse", "HEAD")
    if shape != "ahead":
        # The remote moves too, so neither tip contains the other.
        seed = tmp_path / "seed"
        _git(seed, "checkout", "-q", BRANCH)
        (seed / "remote.py").write_text("remote work\n")
        _git(seed, "add", "-A")
        _git(seed, *_CFG, "commit", "-qm", "remote commit")
        _git(seed, "push", "-q", "origin", BRANCH)
    _git(repo, "checkout", "-q", "main")
    if shape == "diverged_same_name_tag":
        # After the checkout, so the branch name was unambiguous while committing.
        _git(repo, "tag", BRANCH, "main")
    wt._ensure_local_branch(repo, BRANCH)
    head = f"refs/heads/{BRANCH}"
    assert _git(repo, "rev-parse", head) == local_tip
    assert _git(repo, "show", f"{head}:local.py") == "local work"
    if shape == "ahead":
        assert _git(repo, "rev-parse", f"refs/remotes/origin/{BRANCH}") == remote_tip


def test_a_same_name_tag_does_not_stop_a_fast_forward(tmp_path: Path):
    """The branch is strictly behind the remote, and a tag of the same name points
    at main, not at the branch. Resolving the short name reads that tag, the
    compare-and-swap then expects main, and the branch is left behind. Sabotage:
    pass the short name to `_commit_sha` and `refs/heads` stays at the old tip."""
    repo = _single_branch_clone(tmp_path)
    bare = tmp_path / "remote.git"
    _git(repo, "fetch", "--quiet", "origin",
         f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
    _git(repo, "branch", BRANCH, f"origin/{BRANCH}")
    seed = tmp_path / "seed"
    _git(seed, "checkout", "-q", BRANCH)
    (seed / "further.py").write_text("further\n")
    _git(seed, "add", "-A")
    _git(seed, *_CFG, "commit", "-qm", "remote moves")
    _git(seed, "push", "-q", "origin", BRANCH)
    tip = _git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    _git(repo, "tag", BRANCH, "main")
    wt._ensure_local_branch(repo, BRANCH)
    assert _git(repo, "rev-parse", f"refs/heads/{BRANCH}") == tip
    assert _git(repo, "show", f"refs/heads/{BRANCH}:further.py") == "further"


def test_a_tag_named_like_the_remote_ref_still_fast_forwards(
        tmp_path: Path):
    """A tag named `origin/<branch>` makes `git branch -f <branch> origin/<branch>`
    fail with an ambiguous object name, so a local branch strictly behind stayed
    behind or the resume raised. The update names the verified tip sha. Sabotage:
    pass the short remote ref as the destination and this raises, or the branch
    stays at main."""
    repo = _single_branch_clone(tmp_path)
    bare = tmp_path / "remote.git"
    tip = _git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    _git(repo, "branch", BRANCH, "origin/main")
    _git(repo, "tag", f"origin/{BRANCH}", "main")
    wt._ensure_local_branch(repo, BRANCH)
    assert _git(repo, "rev-parse", f"refs/heads/{BRANCH}") == tip
    assert _git(repo, "show", f"refs/heads/{BRANCH}:kept.py") == "round-1"


def test_a_fast_forward_does_not_clobber_a_sha_it_did_not_check(tmp_path, monkeypatch):
    """The update is a compare-and-swap on the sha the ancestor check read. When that
    sha is no longer the branch — a commit landed after the read — the branch stays.
    Sabotage: drop the old-value argument of `update-ref` and the local commit is
    replaced by the remote tip."""
    repo = _single_branch_clone(tmp_path)
    _git(repo, "branch", BRANCH, "origin/main")
    _git(repo, "checkout", "-q", BRANCH)
    _git(repo, *_CFG, "commit", "--allow-empty", "-qm", "local only")
    local_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    stale = _git(repo, "rev-parse", "refs/heads/main")
    real = wt._commit_sha

    def lied(repo_arg, ref):
        if ref == f"refs/heads/{BRANCH}":
            return stale
        return real(repo_arg, ref)

    monkeypatch.setattr(wt, "_commit_sha", lied)
    wt._ensure_local_branch(repo, BRANCH)
    assert _git(repo, "rev-parse", f"refs/heads/{BRANCH}") == local_tip


@pytest.mark.parametrize("local_present", [False, True])
def test_a_failed_fetch_does_not_use_a_stale_tracking_ref(tmp_path: Path, local_present):
    """The fetch return-code check, with a stale tracking ref present. A failed fetch must
    not read the leftover tracking ref as the remote's answer: with no local branch it
    raises a temporary failure and creates nothing; with one behind the stale ref it
    leaves the local branch where it is. Sabotage: drop `proc.returncode == 0` and the
    stale ref is used — a branch appears, or the local branch jumps to the stale tip."""
    repo = _single_branch_clone(tmp_path)
    bare = tmp_path / "remote.git"
    stale = _git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    _git(repo, "update-ref", f"refs/remotes/origin/{BRANCH}", stale)
    if local_present:
        _git(repo, "branch", BRANCH, "origin/main")
    before = _git(repo, "rev-parse", BRANCH) if local_present else ""
    _unreachable_remote(repo, tmp_path)
    if local_present:
        wt._ensure_local_branch(repo, BRANCH)
        assert _git(repo, "rev-parse", BRANCH) == before
    else:
        with pytest.raises(wt.ResumeFailed) as exc:
            wt._ensure_local_branch(repo, BRANCH)
        assert exc.value.fetch_failed is True
        assert _ref_absent(repo, f"refs/heads/{BRANCH}")


def test_prior_work_check_treats_a_failed_fetch_as_prior_work(tmp_path: Path):
    """`until_delegate._prior_work_check`: a fetch that failed is not "no prior work" —
    the branch may carry commits on the remote, so the item is not batched onto a mate
    cut from the trunk. Sabotage: drop the `ResumeFailed` handler and the exception
    escapes (or the item reads as having no prior work)."""
    repo = _single_branch_clone(tmp_path)
    _unreachable_remote(repo, tmp_path)
    prior = _prior_work_check(repo, "main")
    assert prior is not None
    assert prior(_row()) is True
    assert prior(_row(branch="")) is False
    assert _prior_work_check(None, "main") is None
    assert _prior_work_check(repo, "") is None


def test_seat_rows_keeps_the_recorded_branch_when_the_fetch_failed(tmp_path: Path):
    """`warm.seat_rows`: a fetch that failed leaves the recorded branch in the row so
    `_start` refuses it, rather than swapping in an earlier readable head. An earlier
    head that IS readable is present, so a handler that fell through would take it.
    Sabotage: drop `ResumeFailed` from the except tuple and the exception escapes."""
    repo = _single_branch_clone(tmp_path)
    _git(repo, "checkout", "-q", "-b", "gb/earlier", "main")
    (repo / "earlier.py").write_text("earlier\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "earlier work")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _unreachable_remote(repo, tmp_path)
    row = {"status": "next", "claimed_by": "", "branch": BRANCH,
           "bounce_reason": "tests failed", "touchpoints": []}
    rework = warm.Rework(item=ITEM, reason="tests failed", row=dict(row),
                         heads=(("gb/earlier", sha),))
    rows = warm.seat_rows(repo, "main", {ITEM: dict(row)}, rework)
    assert rows[ITEM]["branch"] == BRANCH


def test_mcp_spawn_refuses_a_fetch_failure_instead_of_cutting_from_the_base(
        tmp_path: Path, scripts, monkeypatch):
    """`mcp.spawn`: a released item whose branch fetch failed is a tool error naming the
    branch, not a fresh cut from the base over work the remote may hold. Sabotage:
    swallow the `ResumeFailed` and a `gb/wave-*` child starts instead."""
    repo = _single_branch_clone(tmp_path)
    _fail_fetch(monkeypatch, BRANCH)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    fleet = Fleet(
        repo=repo, workspace=workspace,
        client=_server(workspace, items=[_row(bounce_reason="")]),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_then_waits", adapter=name),
        base=WaveBase(ref="main", source="flag", note="test base"),
    )
    reply = mcp.handle(fleet, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "spawn", "arguments": {
            "adapter": "fake", "enrolment_code": "WORKER-1", "item": ITEM}},
    })
    result = reply["result"]
    assert result["isError"] is True, result
    msg = result["content"][0]["text"]
    assert ITEM in msg and BRANCH in msg
    assert "could not be resumed" in msg
    assert "could not be fetched" in msg
    assert fleet.children == []
    assert _git(repo, "branch", "--list", "gb/wave-*") == ""
