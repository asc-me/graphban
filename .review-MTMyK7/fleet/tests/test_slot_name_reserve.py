"""GRPH-2479: two drains in separate clones never share a `gb/<wave>-N` name.

The GRPH-P125 and GRPH-P126 drains ran in separate clones of one repository and both cut
`gb/wave-216` about two minutes apart. The taken-name check (GRPH-1088) was an `ls-remote`
at the cut, and a branch only reaches the remote at its first push, so both reads said
"free". P126 pushed first. GRPH-2455's committed work could then not be pushed without
force, and the item sat blocked for a person for hours.

Two halves, both against one real bare remote and real git:

* The name is claimed on the remote before the cut (`refs/gbfleet/slots/<branch>`,
  created only if absent), so the second clone's cut is refused and takes the next slot.
  The claim is dropped when the branch itself is on the remote, or when the tree ends
  with nothing built.
* A push the remote refuses because the name carries another item's commits goes out
  under a free name, and the item's branch is pointed there (`kind="moved"`).

Sabotage, each run against this file (what failed is in the item's evidence):

(a) drop `reserve_remote_name(...)` from `worktree.create`: both clones take `gb/line-1`.
(b) skip the remote-heads read that follows the claim: a name another clone published
    and released is cut again.
(c) drop `release_remote_name` from `push_branch`: the claim outlives the push.
(d) drop it from `reap`: a tree that built nothing holds its name for good.
(e) make `supervisor._move_if_rejected` return `pushed` unchanged: nothing is published
    under the moved name and no `moved` observation is posted.
(f) drop the `pushed.rejected` branch from `until._publish_if_local_only`: the same, in
    the drain.
(g) drop the `remote_holds` early return from `move_to_free_name`: a branch the remote
    is merely ahead of is moved.
(h) claim with the base commit itself instead of `_claim_commit`: the second clone's
    push is "up to date", no lease is consulted, and both hold the name.
(i) in `until._publish_if_local_only`, read "the name is on the remote" as "pushed".
(j) drop the lease from `release_remote_name`: it deletes a claim another clone wrote.
(k) in `release_unused_name`, drop the `tip != cut` check: a resumed branch with
    unpushed work gives its name away at the reap.
(l) make `_abandoned_claim` return "": an old claim is never taken over.
(m) make it return the sha whatever its age: a live claim is taken from its holder.
(n) replace the takeover's `--force-with-lease=<ref>:<old>` with `--force`: two clones
    taking over one old claim both get it.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from gbfleet import supervisor as sup
from gbfleet import until as until_mod
from gbfleet import worktree as wt
from gbfleet.seat import Seat
from gbfleet.spawn import Child
from gbfleet.supervisor import Limits, Wave, _start

ITEM, OTHER = "GRPH-2455", "GRPH-2463"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def _commit(tree: Path, path: str, subject: str) -> str:
    (tree / path).write_text(subject + "\n", encoding="utf-8")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", subject)
    return _git(tree, "rev-parse", "HEAD")


def _remote_refs(bare: Path, prefix: str = "refs/") -> dict[str, str]:
    out = _git(bare, "for-each-ref", "--format=%(refname) %(objectname)", prefix)
    return dict(line.split() for line in out.splitlines())


def _clone(origin: Path, path: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(origin), str(path)], check=True,
                   capture_output=True)
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test")
    return path


class World:
    def __init__(self, origin: Path, a: Path, b: Path, tmp: Path):
        self.origin, self.a, self.b, self.tmp = origin, a, b, tmp
        self.main = _git(a, "rev-parse", "main")


@pytest.fixture
def world(git_repo: Path, tmp_path: Path) -> World:
    """One bare remote and two separate clones of it: two drains on two machines."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _git(git_repo, "remote", "add", "origin", str(origin))
    _git(git_repo, "push", "-q", "origin", "main:main")
    return World(origin, _clone(origin, tmp_path / "clone-a"),
                 _clone(origin, tmp_path / "clone-b"), tmp_path)


@pytest.fixture
def no_launch(monkeypatch):
    """`_start` up to the launch, with the launch recorded instead of run."""
    launched: list = []
    monkeypatch.setattr(sup, "start_one", lambda tree, *a, **k: launched.append(tree))
    return launched


def _run_start(repo: Path, workspace: Path, wave: Wave) -> None:
    list(_start(
        wave, [Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k")],
        lambda *a, **k: None, repo, workspace, "line", None, Limits(max_workers=1),
        base="main",
    ))


# ---- the name is claimed on the remote before the cut ---------------------------------

def test_two_clones_cutting_at_once_take_different_names(world, no_launch, monkeypatch):
    """The incident's interleaving, through the real slot loop of both supervisors.

    Clone B has got as far as its cut of `gb/line-1` when clone A cuts — the moment at
    which, before this, both had read the remote and both had been told "free".
    """
    real = wt.reserve_remote_name
    wave_a, wave_b = Wave(), Wave()
    raced: list[str] = []

    def racing(repo, branch, sha):
        if Path(repo) == world.b and not raced:
            raced.append(branch)
            _run_start(world.a, world.tmp / "ws-a", wave_a)
        return real(repo, branch, sha)

    monkeypatch.setattr(wt, "reserve_remote_name", racing)
    _run_start(world.b, world.tmp / "ws-b", wave_b)

    assert raced == ["gb/line-1"]
    assert not wave_a.failures and not wave_b.failures, (wave_a.failures, wave_b.failures)
    cut = {Path(t.repo).name: t.branch for t in no_launch}
    assert cut == {"clone-a": "gb/line-1", "clone-b": "gb/line-2"}
    assert len(wave_b.remote_taken) == 1 and "gb/line-1" in wave_b.remote_taken[0]
    # Both names are held on the remote, and neither is a branch a reviewer could mistake
    # for published work.
    refs = _remote_refs(world.origin)
    assert set(refs) == {"refs/heads/main", "refs/gbfleet/slots/gb/line-1",
                         "refs/gbfleet/slots/gb/line-2"}


def test_a_claim_is_not_a_branch_on_the_remote(world):
    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    assert wt.remote_name(world.a, tree.branch).exists is False
    [(ref, claim)] = _remote_refs(world.origin, "refs/gbfleet/").items()
    assert ref == "refs/gbfleet/slots/gb/line-1"
    # The claim is a commit of its own on the base, never the base: two clones pushing
    # the SAME sha to one ref are both told "up to date", and both believe they hold it.
    assert claim != world.main
    assert _git(world.origin, "rev-parse", f"{claim}^") == world.main
    assert _git(world.origin, "rev-parse", f"{claim}^{{tree}}") == _git(
        world.origin, "rev-parse", "main^{tree}")
    with pytest.raises(wt.RemoteBranchTaken, match="claimed on origin by another clone"):
        wt.create(world.b, world.tmp / "kid-b", wave="line", agent_id="1")
    assert not wt.branch_exists(world.b, "gb/line-1")
    assert not (world.tmp / "kid-b").exists()


def test_the_claim_is_dropped_once_the_branch_itself_is_on_the_remote(world):
    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")
    tip = _commit(tree.path, "a.py", f"{ITEM}: the work")

    pushed = wt.push_branch(world.a, tree.branch, tree.base)

    assert pushed.ok, pushed.reason
    assert _remote_refs(world.origin, "refs/gbfleet/") == {}
    assert _remote_refs(world.origin, "refs/heads/gb/") == {"refs/heads/gb/line-1": tip}


def test_a_name_published_and_released_by_another_clone_is_still_refused(world):
    """The claim is taken BEFORE the heads are read. A holder drops its claim only after
    its branch is on the remote, so whoever gets the claim next sees that branch."""
    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")
    _commit(tree.path, "a.py", f"{OTHER}: the other drain's work")
    assert wt.push_branch(world.a, tree.branch, tree.base).ok

    with pytest.raises(wt.RemoteBranchTaken, match="exists on origin"):
        wt.create(world.b, world.tmp / "kid-b", wave="line", agent_id="1")

    # B's own claim did not outlive the refusal: the name is A's branch, not B's slot.
    assert _remote_refs(world.origin, "refs/gbfleet/") == {}
    assert not wt.branch_exists(world.b, "gb/line-1")


def test_a_tree_that_built_nothing_gives_its_name_back(world):
    """A reviewer's tree, or a child that never started. Without this every one of them
    would hold a slot name on the remote for good."""
    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    reaped = wt.reap(tree)

    assert reaped.removed, reaped.reason
    assert _remote_refs(world.origin, "refs/gbfleet/") == {}


def test_a_reaped_tree_with_unpushed_work_keeps_its_name(world):
    """Committed and not yet published is exactly the window the claim is for."""
    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")
    tip = _commit(tree.path, "a.py", f"{ITEM}: the work")

    assert wt.reap(tree).removed
    assert list(_remote_refs(world.origin, "refs/gbfleet/")) == ["refs/gbfleet/slots/gb/line-1"]
    with pytest.raises(wt.RemoteBranchTaken):
        wt.create(world.b, world.tmp / "kid-b", wave="line", agent_id="1")

    # A later child resumes the branch and adds nothing. Its worktree's `base` is the
    # branch's own tip (`resume`), so "nothing beyond the base" is true and says nothing:
    # the work is still unpushed, and the name is still held.
    _git(world.a, "worktree", "add", "-q", str(world.tmp / "again"), "gb/line-1")
    resumed = wt.Worktree(path=world.tmp / "again", branch="gb/line-1", repo=world.a, base=tip)
    assert wt.reap(resumed).removed
    assert list(_remote_refs(world.origin, "refs/gbfleet/")) == ["refs/gbfleet/slots/gb/line-1"]


def test_giving_a_name_back_never_drops_somebody_elses_claim(world):
    """The release is a compare-and-swap on the claim THIS clone wrote. A clone with no
    claim does nothing, and one whose claim was replaced leaves the new one alone."""
    wt.reserve_remote_name(world.b, "gb/line-1", world.main)
    theirs = _remote_refs(world.origin, "refs/gbfleet/")

    assert wt.release_remote_name(world.a, "gb/line-1") is False
    assert _remote_refs(world.origin, "refs/gbfleet/") == theirs

    # A stale record in clone A of a claim it once held under the same name.
    _git(world.a, "update-ref", "refs/gbfleet/slots/gb/line-1", world.main)
    assert wt.release_remote_name(world.a, "gb/line-1") is False
    assert _remote_refs(world.origin, "refs/gbfleet/") == theirs
    assert wt.release_remote_name(world.b, "gb/line-1") is True
    assert _remote_refs(world.origin, "refs/gbfleet/") == {}


def _claimed_long_ago(world: World, monkeypatch, age: float) -> str:
    """Clone A claims `gb/line-1` `age` seconds ago and is then gone. Returns the claim."""
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{int(time.time() - age)} +0000")
    wt.reserve_remote_name(world.a, "gb/line-1", world.main)
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    return _remote_refs(world.origin, "refs/gbfleet/")["refs/gbfleet/slots/gb/line-1"]


def test_a_claim_nobody_dropped_is_taken_over_once_it_is_old(world, monkeypatch):
    """A clone deleted with unpushed work, or a supervisor killed before the reap, leaves
    a claim only it could drop. Without an end to it each one costs a slot name for good."""
    old = _claimed_long_ago(world, monkeypatch, wt.SLOT_CLAIM_TTL + 3600)

    tree = wt.create(world.b, world.tmp / "kid-b", wave="line", agent_id="1")

    assert tree.branch == "gb/line-1"
    [(ref, claim)] = _remote_refs(world.origin, "refs/gbfleet/").items()
    assert ref == "refs/gbfleet/slots/gb/line-1" and claim != old
    # The clone that was only slow, not gone: its record is spent and it drops nothing.
    assert wt.release_remote_name(world.a, "gb/line-1") is False
    assert _remote_refs(world.origin, "refs/gbfleet/") == {ref: claim}


def test_two_clones_taking_over_one_old_claim_do_not_both_get_it(world, monkeypatch):
    """The takeover is a compare-and-swap on the claim that was READ as abandoned. Clone B
    reads it; another supervisor replaces it first; B's swap is then refused."""
    _claimed_long_ago(world, monkeypatch, wt.SLOT_CLAIM_TTL + 3600)
    real = wt._abandoned_claim
    raced: list[str] = []

    def racing(repo, remote, branch):
        old = real(repo, remote, branch)
        if Path(repo) == world.b and not raced:
            raced.append(old)
            wt.reserve_remote_name(world.a, branch, world.main)
        return old

    monkeypatch.setattr(wt, "_abandoned_claim", racing)
    with pytest.raises(wt.RemoteBranchTaken):
        wt.create(world.b, world.tmp / "kid-b", wave="line", agent_id="1")

    assert raced and raced[0]
    [(_ref, claim)] = _remote_refs(world.origin, "refs/gbfleet/").items()
    assert claim == _git(world.a, "rev-parse", "refs/gbfleet/slots/gb/line-1")
    assert not wt.branch_exists(world.b, "gb/line-1")


def test_a_claim_inside_its_time_is_not_taken_over(world, monkeypatch):
    old = _claimed_long_ago(world, monkeypatch, wt.SLOT_CLAIM_TTL - 3600)

    with pytest.raises(wt.RemoteBranchTaken):
        wt.create(world.b, world.tmp / "kid-b", wave="line", agent_id="1")

    assert _remote_refs(world.origin, "refs/gbfleet/") == {"refs/gbfleet/slots/gb/line-1": old}


def test_a_claim_that_could_not_be_asked_stops_the_cut(world):
    """Unknown is not free. A remote that cannot be reached raises `GitError`, which the
    slot loop does not treat as "take the next name"."""
    _git(world.a, "remote", "set-url", "origin", str(world.tmp / "nowhere.git"))

    with pytest.raises(wt.GitError) as refused:
        wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    assert not isinstance(refused.value, wt.BranchExists)
    assert "could not ask origin to claim gb/line-1" in str(refused.value)
    assert not wt.branch_exists(world.a, "gb/line-1")


def test_a_repository_with_no_remote_cuts_as_before(git_repo: Path, tmp_path: Path):
    tree = wt.create(git_repo, tmp_path / "kid", wave="line", agent_id="1")
    assert tree.branch == "gb/line-1" and tree.path.exists()


# ---- a push the remote refuses goes out under a free name ------------------------------

def _taken_by_another_item(world: World) -> tuple[wt.Worktree, str, str]:
    """`(tree, tip, theirs)`: clone A's committed `gb/w-a1`, and the same NAME on the remote
    carrying another item's commit — what the incident left behind."""
    tree = wt.create(world.a, world.tmp / "kid", wave="w", agent_id="A1")
    tip = _commit(tree.path, "ours.py", f"{ITEM}: the split")
    _git(world.b, "checkout", "-q", "-b", "gb/w-a1", "main")
    theirs = _commit(world.b, "theirs.py", f"{OTHER}: the other drain's item")
    _git(world.b, "push", "-q", "origin", "gb/w-a1:gb/w-a1")
    return tree, tip, theirs


class _Live:
    pid = 4242
    returncode = None

    def poll(self):
        return None


class _Ledger:
    """Answers the review queue and item reads, and records what the supervisor posts."""

    allowed = frozenset({"search_items", "get_item_details", "fleet_status",
                         "propose_allocation"})

    def __init__(self):
        self.review: list[str] = []
        self.attempts: list[dict] = []
        self.observations: list[dict] = []

    def call(self, tool, /, **kw):
        if tool == "search_items":
            if kw.get("status") not in (None, "review"):
                return {"results": []}
            return {"results": [{"id": i, "status": "review"} for i in self.review]}
        if tool == "get_item_details":
            return {"id": kw.get("id"), "evidence": [], "branch": ""}
        return {}

    def post_attempt(self, **kw):
        self.attempts.append(kw)
        return {"id": "at_1"}

    def post_observation(self, **kw):
        self.observations.append(kw)
        return {"recorded": True}


MOVED = f"gb/w-a1--{ITEM}--moved"


def test_real_git_calls_both_refusals_a_rejection(world):
    """`push_rejected` reads git's own words. These are the two it must recognise: a
    non-fast-forward push, and a must-not-exist lease that found the ref."""
    tree, _tip, theirs = _taken_by_another_item(world)

    pushed = wt.push_branch(world.a, tree.branch, tree.base)
    assert not pushed.ok and pushed.rejected, pushed.reason
    assert _remote_refs(world.origin)["refs/heads/gb/w-a1"] == theirs

    ok, err = wt._create_remote_ref(world.a, "origin", "refs/heads/gb/w-a1", world.main)
    assert not ok and wt.push_rejected(err), err
    assert not wt.push_rejected("fatal: unable to access 'https://x/': Could not resolve host")


def test_a_review_branch_the_remote_refuses_is_published_under_a_free_name(world):
    """The supervisor's publish-on-review, the call that left GRPH-2455 for a person."""
    tree, tip, theirs = _taken_by_another_item(world)
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=world.tmp / "seat.json", process=_Live(),
                  started_at=time.monotonic(), log_dir=world.tmp / "logs",
                  seat_id="seat-1", assigned={"item": ITEM, "state": "claimed"},
                  held_items=[ITEM])
    child.ever_held = [ITEM]
    ledger = _Ledger()
    ledger.review = [ITEM]
    wave = Wave()

    sup._publish_in_review(wave, [child], ledger)

    heads = _remote_refs(world.origin, "refs/heads/gb/")
    assert heads == {"refs/heads/gb/w-a1": theirs, f"refs/heads/{MOVED}": tip}, wave.failures
    assert wave.moved == {"gb/w-a1": MOVED}
    assert wave.published[MOVED].ok
    assert tree.branch not in wave.review_unreadable
    [moved] = [o for o in ledger.observations if o.get("kind") == "moved"]
    assert moved["item_id"] == ITEM and moved["branch"] == MOVED and moved["commit"] == tip
    assert "gb/w-a1" in moved["reason"] and "non-fast-forward" in moved["reason"]


def test_a_push_that_failed_for_another_reason_is_not_moved(world):
    """Only a refusal says who owns the name. A dead network does not, and moving the work
    on an unknown would put it under two names for nothing."""
    tree, _tip, _theirs = _taken_by_another_item(world)
    ledger, wave = _Ledger(), Wave()
    failed = wt.Pushed(branch=tree.branch, remote="origin",
                       reason="push refused: could not resolve host")

    got = sup._move_if_rejected(wave, ledger, world.a, tree.branch, ITEM, failed)

    assert got is failed and wave.moved == {} and ledger.observations == []
    assert f"refs/heads/{MOVED}" not in _remote_refs(world.origin)


def test_the_drain_publishes_a_refused_review_branch_under_a_free_name(world):
    """`until`'s own publish, on an item in review whose branch another item owns on the
    remote. Before this it read "the name is on the remote" as "pushed", and the PR it
    then proposed was the other item's ref."""
    tree, tip, theirs = _taken_by_another_item(world)
    planner, logged, moved = _Ledger(), set(), {}

    why = until_mod._publish_if_local_only(world.a, tree.branch, tree.base, ITEM, planner,
                                           logged, moved)

    assert why == ""
    assert moved == {ITEM: MOVED}
    heads = _remote_refs(world.origin, "refs/heads/gb/")
    assert heads == {"refs/heads/gb/w-a1": theirs, f"refs/heads/{MOVED}": tip}
    [note] = planner.observations
    assert (note["kind"], note["branch"], note["commit"]) == ("moved", MOVED, tip)

    # The next poll: same name, no second note, nothing new on the remote.
    again: dict = {}
    assert until_mod._publish_if_local_only(world.a, tree.branch, tree.base, ITEM, planner,
                                            logged, again) == ""
    assert again == {ITEM: MOVED}
    assert len(planner.observations) == 1
    assert _remote_refs(world.origin, "refs/heads/gb/") == heads


def test_a_branch_the_remote_is_only_ahead_of_is_not_moved(world):
    """The remote carries this tip and more — the same branch, pushed further from
    another checkout. That is this item's branch, not somebody else's."""
    tree = wt.create(world.a, world.tmp / "kid", wave="w", agent_id="A1")
    _commit(tree.path, "ours.py", f"{ITEM}: the split")
    assert wt.push_branch(world.a, tree.branch, tree.base).ok
    _git(world.b, "fetch", "-q", "origin", "gb/w-a1")
    _git(world.b, "checkout", "-q", "-b", "gb/w-a1", "FETCH_HEAD")
    ahead = _commit(world.b, "more.py", f"{ITEM}: one more")
    _git(world.b, "push", "-q", "origin", "gb/w-a1:gb/w-a1")

    got = wt.move_to_free_name(world.a, tree.branch, ITEM)

    assert got.ok and got.branch == tree.branch and not got.moved_from
    assert _remote_refs(world.origin, "refs/heads/gb/") == {"refs/heads/gb/w-a1": ahead}


def test_a_moved_name_that_is_taken_too_grows_the_tip_sha(world):
    """Never forced onto somebody else's ref, whatever it is called."""
    tree, tip, _theirs = _taken_by_another_item(world)
    _git(world.b, "push", "-q", "origin", f"gb/w-a1:refs/heads/{MOVED}")

    got = wt.move_to_free_name(world.a, tree.branch, ITEM)

    assert got.ok and got.branch == f"{MOVED}-{tip[:8]}" and got.moved_from == tree.branch
    assert _remote_refs(world.origin)[f"refs/heads/{got.branch}"] == tip


# ---- GRPH-2491: an ssh connection that is never answered is asked again ----------------

_BANNER = ("kex_exchange_identification: read: Operation timed out\r\n"
           "banner exchange: Connection to 140.82.112.4 port 22: Operation timed out")


@pytest.fixture
def no_pause(monkeypatch):
    pauses: list[float] = []
    monkeypatch.setattr(wt, "_pause", pauses.append)
    return pauses


def test_a_remote_read_that_times_out_twice_is_asked_again_and_cuts(world, no_pause,
                                                                    monkeypatch):
    """Sabotage: return `remote_name` once in `_read_remote_name` (no retry) — the first
    banner-exchange answer raises `GitError` and nothing is cut."""
    real = wt.remote_name
    calls: list[str] = []

    def flaky(repo, branch):
        calls.append(branch)
        if len(calls) <= 2:
            return wt.RemoteName(known=False, exists=False, remote="origin", reason=_BANNER)
        return real(repo, branch)

    monkeypatch.setattr(wt, "remote_name", flaky)

    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    assert tree.branch == "gb/line-1" and tree.path.exists()
    assert len(calls) == 3
    assert len(no_pause) == 2 and no_pause[0] < no_pause[1]


def test_a_remote_read_that_never_answers_gives_up_after_three_retries(world, no_pause,
                                                                       monkeypatch):
    calls: list[str] = []

    def down(repo, branch):
        calls.append(branch)
        return wt.RemoteName(known=False, exists=False, remote="origin", reason=_BANNER)

    monkeypatch.setattr(wt, "remote_name", down)

    with pytest.raises(wt.GitError) as refused:
        wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    assert "could not ask origin whether gb/line-1 already exists" in str(refused.value)
    assert len(calls) == 4 and len(no_pause) == 3
    assert not wt.branch_exists(world.a, "gb/line-1")
    # The claim made for the cut is given back.
    assert _remote_refs(world.origin, "refs/gbfleet/") == {}


def test_a_read_refused_for_another_reason_is_not_asked_again(world, no_pause, monkeypatch):
    calls: list[str] = []

    def denied(repo, branch):
        calls.append(branch)
        return wt.RemoteName(known=False, exists=False, remote="origin",
                             reason="git@github.com: Permission denied (publickey).")

    monkeypatch.setattr(wt, "remote_name", denied)

    with pytest.raises(wt.GitError):
        wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")
    assert len(calls) == 1 and no_pause == []


def test_a_claim_that_times_out_is_made_again(world, no_pause, monkeypatch):
    real = wt._create_remote_ref
    calls: list[str] = []

    def flaky(repo, remote, ref, sha):
        calls.append(ref)
        if len(calls) == 1:
            return False, _BANNER.replace("\r\n", " ")
        return real(repo, remote, ref, sha)

    monkeypatch.setattr(wt, "_create_remote_ref", flaky)

    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    assert tree.branch == "gb/line-1"
    assert len(calls) == 2 and len(no_pause) == 1
    assert "refs/gbfleet/slots/gb/line-1" in _remote_refs(world.origin, "refs/gbfleet/")


_RESET = "Connection reset by 140.82.112.4 port 22 fatal: the remote end hung up"


def _claim_lands_unanswered(monkeypatch, times: int) -> list[str]:
    """The first `times` claim pushes reach the remote and are answered `Connection reset`."""
    real = wt._create_remote_ref
    calls: list[str] = []

    def dropped(repo, remote, ref, sha):
        calls.append(sha)
        answer = real(repo, remote, ref, sha)
        return (False, _RESET) if len(calls) <= times else answer

    monkeypatch.setattr(wt, "_create_remote_ref", dropped)
    return calls


def test_a_claim_that_landed_before_the_connection_dropped_is_held_on_the_retry(
        world, no_pause, monkeypatch):
    """The push reached the remote, the answer did not. The retry pushes the same claim
    commit, the remote already has it, and the name is this clone's.

    Sabotage: write a fresh `_claim_commit` for each attempt — the retry is refused by
    this clone's own claim and `create` raises `RemoteBranchTaken`."""
    calls = _claim_lands_unanswered(monkeypatch, times=1)

    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    assert tree.branch == "gb/line-1" and tree.path.exists()
    assert len(calls) == 2 and calls[0] == calls[1] and len(no_pause) == 1
    ref = "refs/gbfleet/slots/gb/line-1"
    assert _remote_refs(world.origin, "refs/gbfleet/") == {ref: calls[0]}
    assert _git(world.a, "rev-parse", ref) == calls[0]


def test_a_claim_never_answered_that_landed_anyway_is_dropped(world, no_pause, monkeypatch):
    """Every attempt is answered `Connection reset`, and the first one landed. The cut is
    refused, and the claim is not left on the remote for `SLOT_CLAIM_TTL`.

    Sabotage: drop the `update-ref` on a connection failure in `reserve_remote_name` —
    this clone has no record of the claim, drops nothing, and the remote keeps it."""
    calls = _claim_lands_unanswered(monkeypatch, times=99)

    with pytest.raises(wt.GitError) as refused:
        wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    assert not isinstance(refused.value, wt.BranchExists)
    assert len(calls) == 4 and len(no_pause) == 3
    assert _remote_refs(world.origin, "refs/gbfleet/") == {}
    assert not wt.branch_exists(world.a, "gb/line-1")


def test_this_clones_own_leftover_claim_does_not_refuse_its_next_cut(world, no_pause):
    """A claim of this clone's that is still on the remote and still recorded here (its
    cut and its release both went unanswered) is dropped before the name is claimed again.

    Sabotage: drop the leftover release at the top of `reserve_remote_name` — the new
    claim is refused by the old one and `create` raises `RemoteBranchTaken`."""
    wt.reserve_remote_name(world.a, "gb/line-1", world.main)
    left = _remote_refs(world.origin, "refs/gbfleet/")["refs/gbfleet/slots/gb/line-1"]

    tree = wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")

    assert tree.branch == "gb/line-1"
    now = _remote_refs(world.origin, "refs/gbfleet/")["refs/gbfleet/slots/gb/line-1"]
    assert now != left and now == _git(world.a, "rev-parse", "refs/gbfleet/slots/gb/line-1")


def test_a_rejected_claim_is_not_retried_and_raises_as_before(world, no_pause):
    """Clone B claims first; clone A's claim is `[rejected]`, raised at once as
    `RemoteBranchTaken`, with no pause and no second push."""
    wt.reserve_remote_name(world.b, "gb/line-1", world.main)

    with pytest.raises(wt.RemoteBranchTaken):
        wt.create(world.a, world.tmp / "kid", wave="line", agent_id="1")
    assert no_pause == []


def test_connection_failed_tells_a_timeout_from_a_refusal():
    assert wt.connection_failed(_BANNER)
    assert wt.connection_failed("ssh: connect to host github.com port 22: Connection timed out")
    assert wt.connection_failed("Connection reset by 140.82.112.4 port 22")
    assert not wt.connection_failed(" ! [rejected] x -> x (stale info)")
    assert not wt.connection_failed("! [remote rejected] already exists")
    assert not wt.connection_failed("Permission denied (publickey).")
    assert not wt.connection_failed("")


# ---- GRPH-2491: the supervisor's git calls share one ssh connection --------------------

#: A shared connection is a unix-domain socket; Windows keeps git's own connections.
posix_only = pytest.mark.skipif(os.name == "nt", reason="no ssh ControlMaster on Windows")


@pytest.fixture
def ssh_world(git_repo: Path, monkeypatch):
    """A checkout whose remote is ssh, and a control directory short enough for a socket
    (pytest's own tmp_path is too deep for one on macOS). `ssh` on PATH is the real one,
    reading `<control>/../config` in place of the config of whoever runs the tests."""
    wt._ssh_command_cache.clear()
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    root = Path(tempfile.mkdtemp(prefix="gbssh-", dir=None if os.name == "nt" else "/tmp"))
    control = root / "ssh"
    monkeypatch.setattr(wt, "SSH_CONTROL_DIR", control)
    real = shutil.which("ssh")
    if os.name != "nt":
        if not real:
            pytest.skip("no OpenSSH client: these tests ask the real `ssh -G`")
        (root / "config").write_text("")
        (root / "bin").mkdir()
        wrapper = root / "bin" / "ssh"
        wrapper.write_text(f'#!/bin/sh\nexec "{real}" -F "{root}/config" "$@"\n')
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}")
    _git(git_repo, "remote", "add", "origin", "git@github.com:example/repo.git")
    yield git_repo, control
    wt._ssh_command_cache.clear()
    shutil.rmtree(root, ignore_errors=True)


def test_a_windows_supervisor_keeps_gits_own_connections(ssh_world, monkeypatch):
    """GRPH-2491 bounce. Win32-OpenSSH has no ControlMaster and Git for Windows' ssh fails
    or hangs on one, so an ssh remote gets no `GIT_SSH_COMMAND` there.

    Sabotage: drop the `hostos.WINDOWS` guard in `shared_ssh_command` — the environment
    carries the ControlMaster options."""
    repo, control = ssh_world
    monkeypatch.setattr(wt.hostos, "WINDOWS", True)

    assert wt.shared_ssh_command(repo) is None
    assert wt.git_env(repo) is None
    base = {"GIT_TERMINAL_PROMPT": "0"}
    assert wt.git_env(repo, base) == {"GIT_TERMINAL_PROMPT": "0"}
    assert not control.exists()


def _control_path(repo: Path, *destination: str) -> str:
    """The socket ssh itself says it would use for a git call in `repo`."""
    command = shlex.split(wt.git_env(repo)["GIT_SSH_COMMAND"])
    out = subprocess.run([*command, "-G", *destination], check=True, capture_output=True,
                         text=True, stdin=subprocess.DEVNULL).stdout
    return next(line.split(" ", 1)[1] for line in out.splitlines()
                if line.startswith("controlpath "))


def _clone_of(root: Path, name: str, url: str) -> Path:
    repo = root / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", url)
    return repo


@posix_only
@pytest.mark.parametrize("second_key", ["two", "one"])
def test_two_host_aliases_of_one_host_do_not_share_a_connection(ssh_world, second_key):
    """GRPH-3106. Two repositories on github.com, a deploy key each, through two aliases:
    `%C` is the same for both, and the first drain to connect chose the key for both.

    Sabotage: `ControlPath=<dir>/%C` as before — one path for both clones."""
    _, control = ssh_world
    root = control.parent
    (root / "config").write_text(
        f"Host github.com\n  IdentityFile {root}/one\n"
        f"Host github-control\n  HostName github.com\n  IdentityFile {root}/{second_key}\n")
    a = _clone_of(root, "a", "git@github.com:example/one.git")
    b = _clone_of(root, "b", "git@github-control:example/two.git")

    assert _control_path(a, "git@github.com") != _control_path(b, "git@github-control")


@posix_only
def test_one_alias_with_another_identity_file_is_another_connection(ssh_world):
    """Sabotage: fingerprint the alias alone — the path outlives the change of key."""
    repo, control = ssh_world
    config = control.parent / "config"
    config.write_text("Host github.com\n  IdentityFile /keys/one\n")
    before = _control_path(repo, "git@github.com")
    config.write_text("Host github.com\n  IdentityFile /keys/two\n")
    wt._ssh_command_cache.clear()

    assert _control_path(repo, "git@github.com") != before


@posix_only
def test_two_clones_with_one_alias_share_a_connection(ssh_world):
    """The point of GRPH-2491, across clones and however the URL is spelled.

    Sabotage: put the clone's path in the fingerprint — every clone is on its own."""
    repo, control = ssh_world
    again = _clone_of(control.parent, "again", "git@github.com:example/repo.git")
    spelled = _clone_of(control.parent, "spelled", "ssh://git@github.com/example/repo.git")

    path = _control_path(repo, "git@github.com")
    assert _control_path(again, "git@github.com") == path
    assert _control_path(spelled, "git@github.com") == path


@posix_only
def test_a_clone_that_pushes_with_another_key_shares_nothing(ssh_world):
    """One `GIT_SSH_COMMAND` serves the fetch and the push URL, so it cannot give them two
    sockets. A second remote on the same alias, or on another host, changes nothing.

    Sabotage: drop the loop over the clone's other remotes — the push rides the fetch's
    key."""
    repo, control = ssh_world
    (control.parent / "config").write_text(
        "Host github-push\n  HostName github.com\n  IdentityFile /keys/push\n")
    alone = wt.shared_ssh_command(repo)
    assert alone
    _git(repo, "remote", "add", "fork", "git@github.com:someone/repo.git")
    _git(repo, "remote", "add", "mirror", "git@gitlab.com:example/repo.git")
    wt._ssh_command_cache.clear()
    assert wt.shared_ssh_command(repo) == alone

    _git(repo, "remote", "set-url", "--push", "origin", "git@github-push:example/repo.git")
    wt._ssh_command_cache.clear()
    assert wt.shared_ssh_command(repo) is None


@posix_only
def test_an_ssh_that_cannot_resolve_the_remote_shares_nothing(ssh_world):
    """Not knowing the key is not "the same key"."""
    repo, control = ssh_world
    (control.parent / "config").write_text("NoSuchOption yes\n")
    assert wt.shared_ssh_command(repo) is None


@pytest.mark.parametrize("url, expected", [
    ("git@github.com:o/r.git", ("git@github.com", "")),
    ("alias:o/r.git", ("alias", "")),
    ("ssh://git@h.example/o/r.git", ("git@h.example", "")),
    ("ssh://git@h.example:2222/o/r.git", ("git@h.example", "2222")),
    ("ssh://git@[::1]:2222/o/r.git", ("git@::1", "2222")),
    ("git@[::1]:o/r.git", ("git@::1", "")),
    ("[git@h.example:2222]:o/r.git", ("git@h.example", "2222")),
    ("[::1]:o/r.git", ("::1", "")),
    ("ssh://-oProxyCommand=x/o", None),
    ("-oProxyCommand=x:o", None),
    ("ssh:///o/r.git", None),
])
def test_the_destination_is_the_one_git_gives_ssh(url, expected):
    assert wt._ssh_destination(url) == expected


@posix_only
def test_a_control_directory_too_deep_for_a_socket_is_not_used(ssh_world, monkeypatch):
    """ssh binds the master socket at `<dir>/<5>-<40-char %C>.<16 random chars>`, and a
    unix socket path holds 103 bytes: 39 for the directory, no more.

    Sabotage: leave the fingerprint out of `_SOCKET_NAME_ROOM` — the 40-byte directory gets
    a ControlPath ssh then refuses as too long."""
    repo, control = ssh_world
    fits = control.parent / ("s" * (39 - len(str(control.parent)) - 1))
    deep = control.parent / ("s" * (40 - len(str(control.parent)) - 1))
    assert len(str(fits)) == 39 and len(str(deep)) == 40

    monkeypatch.setattr(wt, "SSH_CONTROL_DIR", deep)
    assert wt.git_env(repo) is None and not deep.exists()

    wt._ssh_command_cache.clear()
    monkeypatch.setattr(wt, "SSH_CONTROL_DIR", fits)
    path = _control_path(repo, "git@github.com")
    assert path.startswith(f"{fits}/") and len(path) + len(".") + 16 == 103


@posix_only
def test_an_ssh_remote_gets_a_shared_control_master(ssh_world):
    repo, control = ssh_world
    env = wt.git_env(repo)
    assert env is not None
    command = env["GIT_SSH_COMMAND"]
    assert "ControlMaster=auto" in command and "ControlPersist=" in command
    assert re.search(rf"ControlPath={re.escape(str(control))}/[a-z2-7]{{5}}-%C$", command)
    assert control.is_dir()


def test_a_user_set_git_ssh_command_is_left_untouched(ssh_world, monkeypatch):
    repo, _ = ssh_world
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/mine")
    assert wt.git_env(repo) is None
    assert wt.git_env(repo, {"GIT_SSH_COMMAND": "ssh -i ~/.ssh/mine"}) == {
        "GIT_SSH_COMMAND": "ssh -i ~/.ssh/mine"}


def test_a_user_set_core_ssh_command_is_left_untouched(ssh_world):
    repo, _ = ssh_world
    _git(repo, "config", "core.sshCommand", "ssh -i ~/.ssh/mine")
    assert wt.git_env(repo) is None


def test_a_local_or_https_remote_gets_nothing(git_repo: Path, tmp_path: Path, monkeypatch):
    wt._ssh_command_cache.clear()
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    _git(git_repo, "remote", "add", "origin", "https://github.com/example/repo.git")
    assert wt.git_env(git_repo) is None
    assert not wt._ssh_url(str(tmp_path / "origin.git"))
    assert not wt._ssh_url("C:\\repos\\origin.git")
    assert wt._ssh_url("ssh://git@github.com/example/repo.git")
    wt._ssh_command_cache.clear()


# ---- GRPH-2496: a cut reads the taken names once, not once per name -------------------
#
# The remote's `gb/w-*` heads are written AFTER the clones are made, so the clones carry no
# remote-tracking copies of them: the only way the cut can learn they are taken is the one
# `ls-remote` the cut makes.
#
# Sabotage, each run against this file (what failed is in the item's evidence):
#
# (o) drop the pre-read (`taken_wave_names` returns nothing without asking): the cut asks
#     about gb/w-1 .. gb/w-50 one at a time, 100+ remote calls, and the count test fails.
# (p) drop `reserve_remote_name` from `worktree.create`: a name another clone claims mid-cut
#     is cut anyway, and the race test takes gb/w-51 instead of moving on to gb/w-52.
# (q) report a failed pre-read as `read=True`: the caller is told the names were read.
#     The fallback test's `read` assertion fails.

def _heads(origin: Path, first: int, last: int, sha: str) -> None:
    for n in range(first, last + 1):
        _git(origin, "update-ref", f"refs/heads/gb/w-{n}", sha)


def _cut(repo: Path, workspace: Path, wave_name: str) -> Wave:
    wave = Wave()
    list(_start(
        wave, [Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k")],
        lambda *a, **k: None, repo, workspace, wave_name, None, Limits(max_workers=1),
        base="main",
    ))
    return wave


@pytest.fixture
def remote_calls(monkeypatch) -> list[list[str]]:
    """Every git call that talks to the remote, by argv (ls-remote, push, fetch)."""
    calls: list[list[str]] = []
    real = wt._bounded_git

    def counting(cmd, *args, **kwargs):
        if len(cmd) > 1 and cmd[1] in ("ls-remote", "push", "fetch") and "--get-url" not in cmd:
            calls.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt, "_bounded_git", counting)
    return calls


def test_a_cut_walks_taken_names_with_one_remote_read(world, no_launch, remote_calls):
    _heads(world.origin, 1, 50, world.main)

    wave = _cut(world.a, world.tmp / "ws-a", "w")

    assert not wave.failures, wave.failures
    assert [t.branch for t in no_launch] == ["gb/w-51"]
    pre_read = [c for c in remote_calls if c[1] == "ls-remote" and c[-1] == "refs/heads/gb/w-*"]
    per_name = [c for c in remote_calls if c[1] == "ls-remote" and c[-1] == "refs/heads/gb/w-51"]
    claims = [c for c in remote_calls if c[1] == "push"]
    assert len(pre_read) == 1, remote_calls
    # GRPH-2498: the fresh pre-read (heads and claims) stands in for the per-name read.
    assert len(claims) == 1 and len(per_name) == 0, remote_calls
    # The whole cut: the one read and the one claim. Not one call per taken name.
    assert len(remote_calls) == 2, remote_calls


def test_a_name_another_clone_claims_mid_cut_is_refused_and_the_walk_moves_on(
    world, no_launch, monkeypatch,
):
    """Clone B claims gb/w-51 after clone A's read said it was free and before A's claim.
    `worktree.create`'s claim is the arbiter: A is refused at the name and takes gb/w-52."""
    _heads(world.origin, 1, 50, world.main)
    real = wt.reserve_remote_name
    raced: list[str] = []

    def racing(repo, branch, sha):
        if Path(repo) == world.a and branch == "gb/w-51" and not raced:
            raced.append(branch)
            real(world.b, branch, sha)
        return real(repo, branch, sha)

    monkeypatch.setattr(wt, "reserve_remote_name", racing)

    wave = _cut(world.a, world.tmp / "ws-a", "w")

    assert raced == ["gb/w-51"]
    assert not wave.failures, wave.failures
    assert [t.branch for t in no_launch] == ["gb/w-52"]
    assert "refs/gbfleet/slots/gb/w-51" in _remote_refs(world.origin, "refs/gbfleet/")


def test_a_failed_pre_read_asks_each_name_and_says_it_did_not_read(
    world, no_launch, monkeypatch,
):
    """The one read fails: the cut falls back to asking each name, as it did before, and
    the answer says the names were NOT read. A failed read is never "nothing is taken"."""
    _heads(world.origin, 1, 50, world.main)
    real = wt._bounded_git
    per_name: list[str] = []

    def failing(cmd, *args, **kwargs):
        if cmd[1:2] == ["ls-remote"] and cmd[-1] == "refs/heads/gb/w-*":
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: timed out")
        if cmd[1:2] == ["ls-remote"] and cmd[-1].startswith("refs/heads/gb/w-"):
            per_name.append(cmd[-1])
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt, "_bounded_git", failing)

    assert wt.taken_wave_names(world.a, "w").read is False

    wave = _cut(world.a, world.tmp / "ws-a", "w")

    assert not wave.failures, wave.failures
    assert [t.branch for t in no_launch] == ["gb/w-51"]
    assert sorted(per_name) == sorted(f"refs/heads/gb/w-{n}" for n in range(1, 52))


def test_a_head_deleted_on_the_remote_is_not_skipped_by_a_stale_tracking_ref(
    world, no_launch,
):
    """The remote's heads are fetched into this clone's tracking refs, then deleted on the
    remote. gbfleet never prunes tracking refs, so they stay. A successful read is the whole
    answer: the deleted names are free, and the cut reuses gb/w-1 as the per-name check
    always did. Sabotage: put `tracking |` back into the success branch of
    `taken_wave_names` and this fails."""
    _heads(world.origin, 1, 50, world.main)
    _git(world.a, "fetch", "-q", "origin")
    assert "refs/remotes/origin/gb/w-1" in _git(world.a, "for-each-ref", "--format=%(refname)")
    for n in range(1, 51):
        _git(world.origin, "update-ref", "-d", f"refs/heads/gb/w-{n}")

    named = wt.taken_wave_names(world.a, "w")
    assert named.read is True
    assert named.heads == {} and not named.names

    wave = _cut(world.a, world.tmp / "ws-a", "w")

    assert not wave.failures, wave.failures
    assert [t.branch for t in no_launch] == ["gb/w-1"]
    assert wave.remote_taken == []
