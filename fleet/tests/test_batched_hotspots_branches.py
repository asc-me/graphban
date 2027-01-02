"""GRPH-2453 (GRPH-P125, Batched hotspots part 4). "PR per item, from main".

One worker builds a batch in one worktree, and every item of it is still delivered alone:

- The cap. The drain's default is the PRD's 3: four overlapping items make one batch of
  three and the fourth is left for the next worker.
- A branch per item, cut from the trunk. `worktree.cut_batch_branches` cuts them when the
  worktree exists, `until_delegate.batch_factory` runs it at launch and writes the child's
  instruction again with each item's branch, and the child registers each item's seat with
  THAT branch. The server points `item.branch` at the branch its claimant registered, and
  the drain opens a review row's PR from that field (`until_merge._pr_opened`): one branch,
  one PR and one review row per item. That the worker's own registrations cannot review
  each other is the server's (`backend/tests/test_batch_seat_claims.py`, GRPH-2495).
- Merging main into the next item's branch. The worker runs `seat.batch_step_commands`
  before it builds each later item. The test here runs those exact commands in a real
  repository with a remote, after the first item's branch has merged.
- A worker that stops on a later item's branch. The supervisor knows it by its first item;
  `worktree.reap_held` reads the checked-out branch, so uncommitted work is salvaged for
  the item whose branch it is on.

Sabotage, each run against this file:
- Set `BATCH_CAP = 4`: the cap test fails (the fourth item rides in the first batch).
- In `cut_batch_branches`, cut from `branch` in place of `trunk`: the cut-from-the-trunk
  test fails (the next item's branch carries the first item's commit).
- Set `BATCH_CAP = 1` ("disable batching"): the cap test, the loop test and the prior-work
  drain test fail, with two in `test_batched_hotspots.py`.
- In `cut_batch_branches`, drop the `worktree_holding` check: the checked-out-elsewhere
  test fails.
- In `_spawn_one`, drop the `batch_factory` line: the loop test fails (no branch is cut
  and the child is told nothing about the trunk).
- In `batch_factory`, drop the `post(...)` call: the factory test fails (no `cut_from`).
- In `batch_factory`, do not write the instruction again: the factory tests and the loop
  tests fail.
- In `BATCH_INSTRUCTION`, register the others "with the same worktree, branch and
  capabilities" again: the factory test and the loop test fail.
- In `batch_step_commands`, drop the merge: the merge test fails.
- In `batch_mates`, drop the `_carries_prior_work` check: the prior-work tests fail.
- In `reap_held`, drop the `batch_item_on` branch: the stopped-on-a-later-branch test and
  the receipt test fail (the salvage on GRPH-2's branch names GRPH-1).
- In `_reap_exited`, nothing is asserted here; `_note_batch_salvage` is tested directly.
- In `_publish_in_review`, drop `and i not in own` from the lead-gate item list: the
  lead's-own-undeclared-file test fails (GRPH-2 is held for the lead's stray file on
  the lead's branch).
- In `_batch_mate_branches`, replace `cut[0] if cut else want` with `want`: the numbered
  cut test fails (GRPH-2 is gated and recorded on `gb/w-1--GRPH-2`, which another
  checkout holds, while its commit is on `gb/w-1--GRPH-2-2`).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose as propose_mod
from gbfleet import until, until_delegate
from gbfleet import worktree as wt_mod
from gbfleet.seat import Seat, batch_branch, batch_step_commands, instruction_for
from gbfleet.until import _delegate_next
from gbfleet.until_delegate import batch_factory, batch_mates
from gbfleet.worktree import Worktree, cut_batch_branches

from tests.test_batched_hotspots import _Planner, _drain, _item


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    assert done.returncode == 0, f"git {' '.join(args)}: {done.stderr}"
    return done.stdout.strip()


def _commit(cwd: Path, name: str, subject: str) -> str:
    (cwd / name).write_text(f"{subject}\n", encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-qm", subject)
    return _git(cwd, "rev-parse", "HEAD")


def _seat(*items: str) -> Seat:
    return Seat(code=f"WORKER-{items[0]}", server_url="http://s", api_key="k", item=items[0],
                batch=tuple((i, f"WORKER-{i}") for i in items))


# ---- the cap ---------------------------------------------------------------------------------

def test_four_overlapping_items_make_one_batch_of_three_and_leave_the_fourth(tmp_path: Path):
    """Acceptance: no batch exceeds the cap. Nothing passes a cap here: 3 is what the drain
    runs with. The fourth item is not delegated by the first pass, and the next pass seats
    it alone, on a worker of its own."""
    assert until_delegate.BATCH_CAP == 3
    details = {k: _item(k) for k in ("A", "B", "C", "D")}
    planner = _Planner([{"items": ["A", "B", "C", "D"]}], details)
    delegated: set[str] = set()

    first: dict = {}
    seed, _code, _want = _delegate_next(planner, "GRPH-A1", "w", delegated, None,
                                        repo=tmp_path, base="", bound_out=first)
    assert seed == "A"
    assert [i for i, _ in first["batch"]] == ["A", "B", "C"]
    assert delegated == {"A", "B", "C"}, "D is left for the next worker"

    second: dict = {}
    seed, code, _want = _delegate_next(planner, "GRPH-A1", "w", delegated, None,
                                       repo=tmp_path, base="", bound_out=second)
    assert (seed, code) == ("D", "WORKER-D")
    assert "batch" not in second, "one item is not a batch"
    assert [d["id"] for d in planner.delegations] == ["A", "B", "C", "D"]
    assert "batch_of" not in planner.delegations[3], "D is a seed, on a seat of its own"


# ---- a branch per item, cut from the trunk ----------------------------------------------------

def test_every_later_item_gets_a_branch_cut_from_the_trunk(git_repo: Path, tmp_path: Path):
    """The first item keeps the worktree's branch. Each later one gets its own, at the
    TRUNK's commit: the worktree's branch already carries the first item's work here (a
    resumed build), and none of it is on the next item's branch."""
    trunk = _git(git_repo, "rev-parse", "main")
    wt = tmp_path / "wt"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/w-1", str(wt))
    mine = _commit(wt, "a.txt", "GRPH-1: the first item's earlier work")

    rows = cut_batch_branches(git_repo, "gb/w-1", "main", ["GRPH-1", "GRPH-2", "GRPH-3"])

    assert [(r.item, r.branch, r.cut) for r in rows] == [
        ("GRPH-1", "gb/w-1", False),
        ("GRPH-2", "gb/w-1--GRPH-2", True),
        ("GRPH-3", "gb/w-1--GRPH-3", True)]
    assert rows[0].base == mine and all(not r.reason for r in rows)
    for row in rows[1:]:
        assert row.base == trunk
        assert _git(git_repo, "rev-parse", row.branch) == trunk
        assert wt_mod.commits_beyond_base(git_repo, row.branch, "main") == 0
        assert not wt_mod.is_ancestor(git_repo, mine, row.branch)
    # The names are the ones a seat renders before any branch exists.
    assert rows[1].branch == batch_branch("gb/w-1", "GRPH-2")
    # The first item's branch did not move, and the worktree is still on it.
    assert _git(git_repo, "rev-parse", "gb/w-1") == mine
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "gb/w-1"


def test_a_branch_already_there_is_kept_and_one_checked_out_elsewhere_is_not_used(
    git_repo: Path, tmp_path: Path,
):
    """Never moved, never forced. An item's branch that exists is its earlier work. One
    another checkout holds cannot be switched to from this worktree, so the next name is
    cut."""
    trunk = _git(git_repo, "rev-parse", "main")
    _git(git_repo, "branch", "gb/w-1")
    earlier = tmp_path / "earlier"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/w-1--GRPH-2", str(earlier))
    kept = _commit(earlier, "b.txt", "GRPH-2: earlier work")
    _git(git_repo, "worktree", "remove", str(earlier))
    held = tmp_path / "held"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/w-1--GRPH-3", str(held))

    rows = cut_batch_branches(git_repo, "gb/w-1", "main", ["GRPH-1", "GRPH-2", "GRPH-3"])

    assert (rows[1].branch, rows[1].cut, rows[1].base) == ("gb/w-1--GRPH-2", False, kept)
    assert _git(git_repo, "rev-parse", "gb/w-1--GRPH-2") == kept, "not moved to the trunk"
    assert (rows[2].branch, rows[2].cut, rows[2].base) == ("gb/w-1--GRPH-3-2", True, trunk)
    assert _git(git_repo, "rev-parse", "gb/w-1--GRPH-3") == trunk, "the held one is untouched"


def test_a_trunk_that_names_no_commit_cuts_nothing_and_says_why(git_repo: Path):
    _git(git_repo, "branch", "gb/w-1")
    rows = cut_batch_branches(git_repo, "gb/w-1", "origin/nope", ["GRPH-1", "GRPH-2"])
    assert rows[1].branch == "gb/w-1--GRPH-2" and not rows[1].cut
    assert "origin/nope names no commit here" in rows[1].reason
    assert not wt_mod.branch_exists(git_repo, "gb/w-1--GRPH-2")
    assert cut_batch_branches(git_repo, "gb/w-1", "main", []) == []


# ---- the launch: branches cut, the instruction names them, the base is recorded ----------------

def _launch(git_repo: Path, linked_worktree: Path, seat: Seat, *, post=None, base="main"):
    """What `_spawn_one` does for one seat: the instruction `_instruction_file` wrote, then
    the wrapped factory. Returns the text the child reads and the rows that were cut."""
    tree = Worktree(path=linked_worktree, branch="gb/wave-a", repo=git_repo,
                    base=_git(git_repo, "rev-parse", "main"))
    path = linked_worktree / ".gbfleet-instruction"
    path.write_text(instruction_for(seat, tree.path, tree.branch), encoding="utf-8")
    inner_calls: list = []

    def inner(seat_, tree_, instruction_file, debug_file=None):
        inner_calls.append((seat_, tree_, Path(instruction_file).read_text(encoding="utf-8")))
        return "the launch"

    rows: list = []
    wrapped = batch_factory(inner, seat, git_repo, base, post=post, cut=rows)
    assert wrapped(seat, tree, path) == "the launch"
    assert len(inner_calls) == 1 and inner_calls[0][:2] == (seat, tree)
    text = path.read_text(encoding="utf-8")
    assert inner_calls[0][2] == text, "the launch is built from the rewritten instruction"
    return text, rows


def test_the_launch_cuts_a_branch_per_item_and_the_child_registers_each_on_its_own(
    git_repo: Path, linked_worktree: Path,
):
    """Acceptance: each item in a batch gets its own branch cut from main. The child is told
    to register each other item's seat with that item's branch, which is what points the
    item's own `branch` at it, and the base of each cut branch is recorded on its item."""
    trunk = _git(git_repo, "rev-parse", "main")
    posts: list[dict] = []
    text, rows = _launch(git_repo, linked_worktree, _seat("A", "B", "C"),
                         post=lambda **kw: posts.append(kw))

    assert [(r.item, r.branch) for r in rows] == [
        ("A", "gb/wave-a"), ("B", "gb/wave-a--B"), ("C", "gb/wave-a--C")]
    for branch in ("gb/wave-a--B", "gb/wave-a--C"):
        assert _git(git_repo, "rev-parse", branch) == trunk
    # One registration per item, each with ITS branch; the first is the worktree's.
    assert text.startswith("Register with `register_agent` using enrolment_code='WORKER-A'")
    assert "and branch='gb/wave-a'." in text.split("\n", 1)[0]
    assert ("B with enrolment_code='WORKER-B' and branch='gb/wave-a--B'; "
            "C with enrolment_code='WORKER-C' and branch='gb/wave-a--C'") in text
    assert "with the same worktree, branch and capabilities" not in text
    # Which branch each item is built on, where it was cut from, and its own PR.
    assert "cut from main, and becomes its own pull request with its own review: " \
           "A on gb/wave-a, B on gb/wave-a--B, C on gb/wave-a--C." in text
    assert "Never commit one item's work on another item's branch" in text
    # The base of every branch cut here is on its item; the first item's is `_start`'s.
    assert posts == [
        {"item_id": "B", "kind": "cut_from", "branch": "gb/wave-a--B", "base": trunk},
        {"item_id": "C", "kind": "cut_from", "branch": "gb/wave-a--C", "base": trunk}]


def test_the_instruction_names_the_branch_that_was_actually_cut(
    git_repo: Path, linked_worktree: Path, tmp_path: Path,
):
    """A name another checkout holds is not the one the child is sent to."""
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/wave-a--B", str(tmp_path / "held"))
    text, rows = _launch(git_repo, linked_worktree, _seat("A", "B"))
    assert rows[1].branch == "gb/wave-a--B-2"
    assert "B with enrolment_code='WORKER-B' and branch='gb/wave-a--B-2'" in text
    assert "A on gb/wave-a, B on gb/wave-a--B-2." in text


def test_a_refused_receipt_does_not_stop_the_launch(git_repo: Path, linked_worktree: Path):
    def refuse(**_kw):
        raise RuntimeError("observations route refused")

    text, rows = _launch(git_repo, linked_worktree, _seat("A", "B"), post=refuse)
    assert rows[1].cut and "branch='gb/wave-a--B'" in text


def test_a_seat_that_is_not_a_batch_gets_the_factory_it_had(git_repo: Path):
    def inner(*_a, **_k):
        return None

    plain = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A")
    assert batch_factory(inner, plain, git_repo, "main") is inner
    only = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A",
                bound_only=True, batch=(("A", "WORKER-A"), ("B", "WORKER-B")))
    assert batch_factory(inner, only, git_repo, "main") is inner


def test_the_loop_cuts_the_branches_and_tells_the_child(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Through `until.run`, at the cap as shipped. Nothing here builds a `Seat` or calls the
    factory: the drain batches the two items, cuts the second its own branch from the base
    and hands the one child an instruction that names it."""
    base = _git(git_repo, "rev-parse", "HEAD")
    result, delegations, captured = _drain(git_repo, tmp_path, scripts, state)
    assert result.spawned == 1, result.detail
    assert [d["id"] for d in delegations] == ["GRPH-7", "GRPH-8"]
    assert len(captured) == 1, "one child for the two items"
    text = captured[0]
    own = re.search(r"branch='([^']+)'", text.split("\n", 1)[0]).group(1)
    mate = re.search(r"GRPH-8 with enrolment_code='WORKER-BOUND2' and branch='([^']+)'", text)
    assert mate, text
    assert mate.group(1) == f"{own}--GRPH-8"
    assert f"GRPH-7 on {own}, GRPH-8 on {own}--GRPH-8." in text
    # Cut from the base the worktree was cut from, and still there after the child is reaped.
    assert _git(git_repo, "rev-parse", mate.group(1)) == base


# ---- a PR per item, and a review row per item -------------------------------------------------

class _Gh:
    """A recorded `gh`: every `pr create` succeeds with a url that names its head."""

    def __init__(self):
        self.created: list[tuple[str, str]] = []

    def __call__(self, repo, *args, timeout=60.0):
        if args[:2] == ("pr", "create"):
            head = args[args.index("--head") + 1]
            title = args[args.index("--title") + 1]
            self.created.append((head, title))
            return subprocess.CompletedProcess(
                [], 0, f"https://github.com/o/r/pull/{len(self.created)}\n", "")
        if args[:2] == ("pr", "list"):
            return subprocess.CompletedProcess([], 0, "[]", "")
        return subprocess.CompletedProcess([], 1, "", "no pull requests found")


class _Ledger:
    def __init__(self):
        self.posts: list[dict] = []

    def post_observation(self, **payload):
        self.posts.append(payload)
        return {"recorded": True}


def test_each_batch_item_in_review_gets_a_pr_of_its_own_from_its_own_branch(monkeypatch):
    """Acceptance: its own PR, and its own review. Three items of one batch reach `review`,
    each carrying the branch its seat was registered with. The drain opens one PR per row,
    from that row's branch and titled for that item alone, links it on that item, and hands
    back three separate review rows: one reviewer and one sign-off each."""
    gh = _Gh()
    monkeypatch.setattr(propose_mod, "_gh", gh)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "title_subject", lambda _r, branch, _b: f"work on {branch}")
    rows = [{"id": "GRPH-1", "branch": "gb/w-1"},
            {"id": "GRPH-2", "branch": "gb/w-1--GRPH-2"},
            {"id": "GRPH-3", "branch": "gb/w-1--GRPH-3"}]
    ledger = _Ledger()

    ready, waiting = until._pr_opened(rows, Path("/tmp/does-not-matter"), "origin/main",
                                      set(), planner=ledger)

    assert [r["id"] for r in ready] == ["GRPH-1", "GRPH-2", "GRPH-3"] and not waiting
    assert [head for head, _ in gh.created] == ["gb/w-1", "gb/w-1--GRPH-2", "gb/w-1--GRPH-3"]
    for (head, title), row in zip(gh.created, rows):
        named = set(re.findall(r"GRPH-\d+", title.replace(head, "")))
        assert named <= {row["id"]}, f"{title!r} names another item of the batch"
    assert [(p["item_id"], p["kind"], p["branch"], p["url"]) for p in ledger.posts] == [
        ("GRPH-1", "pr_opened", "gb/w-1", "https://github.com/o/r/pull/1"),
        ("GRPH-2", "pr_opened", "gb/w-1--GRPH-2", "https://github.com/o/r/pull/2"),
        ("GRPH-3", "pr_opened", "gb/w-1--GRPH-3", "https://github.com/o/r/pull/3")]


# ---- when one merges, the worker merges main into the next item's branch ----------------------

def _with_remote(git_repo: Path, tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", "main")
    _git(git_repo, "fetch", "-q", "origin")
    _git(git_repo, "remote", "set-head", "origin", "main")
    return bare


def test_after_one_item_merges_the_worker_merges_main_into_the_next_items_branch(
    git_repo: Path, tmp_path: Path,
):
    """Acceptance. The worker builds GRPH-1 on the worktree's branch; its PR merges. Before
    it builds GRPH-2 it runs the commands its instruction gives, in the same worktree, and
    GRPH-2's branch then carries the merged work. Before that it carried none of it, and
    GRPH-2's own diff against main stays GRPH-2's alone."""
    _with_remote(git_repo, tmp_path)
    assert until_delegate.batch_trunk(git_repo, "") == "origin/main"
    wt = tmp_path / "wt"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/w-1", str(wt), "origin/main")
    rows = cut_batch_branches(git_repo, "gb/w-1", "origin/main", ["GRPH-1", "GRPH-2"])
    nxt = rows[1].branch

    first = _commit(wt, "hotspot.py", "GRPH-1: the first item")
    assert not wt_mod.is_ancestor(git_repo, first, nxt), "cut from main, not from GRPH-1"
    # GRPH-1's PR merges: the remote's main now carries it. Nothing here fetched it.
    _git(wt, "push", "-q", "origin", "gb/w-1:main")
    assert not wt_mod.is_ancestor(git_repo, first, nxt)

    # The same worker, the same worktree: exactly what the instruction tells it to run.
    steps = batch_step_commands(nxt, "origin/main")
    assert steps == [f"git switch {nxt}", "git fetch", "git merge --no-edit origin/main"]
    for command in steps:
        _git(wt, *command.split()[1:])

    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == nxt
    assert wt_mod.is_ancestor(git_repo, first, nxt), "main, with GRPH-1 in it, is merged in"
    assert (wt / "hotspot.py").read_text(encoding="utf-8") == "GRPH-1: the first item\n"
    assert _git(git_repo, "rev-parse", "gb/w-1") == first, "the first item's branch is untouched"
    _commit(wt, "next.py", "GRPH-2: the next item")
    assert _git(git_repo, "diff", "--name-only", f"origin/main...{nxt}") == "next.py"

    # And the instruction the child reads carries those commands, with the trunk named.
    text = instruction_for(_seat("GRPH-1", "GRPH-2"), wt, "gb/w-1",
                           batch_branches={r.item: r.branch for r in rows},
                           trunk="origin/main")
    told = "; ".join(f"`{c}`" for c in batch_step_commands("<branch>", "origin/main"))
    assert told == "`git switch <branch>`; `git fetch`; `git merge --no-edit origin/main`"
    assert f"run these here, with that item's branch: {told}." in text
    assert "once it has merged into origin/main, merging origin/main brings it to the " \
           "branch you are about to build on" in text
    assert "Run the fetch and the merge once more just before you move that item to review" in text


def test_a_merge_that_conflicts_is_left_for_the_worker_and_nothing_is_forced(
    git_repo: Path, tmp_path: Path,
):
    """Both items edit the hotspot. After the first merges, merging main into the second's
    branch stops on the conflict: the branch keeps its own commit, and the worker, who wrote
    both sides, resolves it. The step is a merge, so nothing already committed is rewritten."""
    _with_remote(git_repo, tmp_path)
    wt = tmp_path / "wt"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/w-1", str(wt), "origin/main")
    nxt = cut_batch_branches(git_repo, "gb/w-1", "origin/main", ["GRPH-1", "GRPH-2"])[1].branch
    _commit(wt, "README.md", "GRPH-1: one edit of the hotspot")
    _git(wt, "switch", "-q", nxt)
    mine = _commit(wt, "README.md", "GRPH-2: another edit of the hotspot")
    _git(wt, "push", "-q", "origin", "gb/w-1:main")

    _git(wt, "fetch", "-q")
    merged = subprocess.run(["git", "merge", "--no-edit", "origin/main"], cwd=str(wt),
                            capture_output=True, text=True)
    assert merged.returncode != 0 and "CONFLICT" in merged.stdout
    assert _git(git_repo, "rev-parse", nxt) == mine, "the branch was not moved"
    assert _git(wt, "diff", "--name-only", "--diff-filter=U") == "README.md"


# ---- an item with a branch of its own is not a mate -------------------------------------------

def test_a_member_with_a_branch_of_its_own_to_continue_from_is_not_a_mate():
    """A mate is built on a new branch cut from the trunk. A bounced item's reviewed work is
    on the branch it recorded, so it keeps a seat of its own, which resumes that branch."""
    bounced = {**_item("B"), "bounce_reason": "the test does not fail", "branch": "gb/w-3"}
    details = {"A": _item("A"), "B": bounced, "C": _item("C")}
    assert batch_mates("A", ["A", "B", "C"], details, None, cap=3) == ["C"]
    # A stale pointer with no bounce is not prior work on its own: that needs the repository.
    stale = {**_item("B"), "branch": "gb/w-3"}
    details = {"A": _item("A"), "B": stale, "C": _item("C")}
    assert batch_mates("A", ["A", "B", "C"], details, None, cap=3) == ["B", "C"]
    assert batch_mates("A", ["A", "B", "C"], details, None, cap=3,
                       prior=lambda row: row.get("branch") == "gb/w-3") == ["C"]


def test_prior_work_is_read_from_the_recorded_branch(git_repo: Path, tmp_path: Path):
    """`_prior_work_check`: commits beyond the base on the item's recorded branch."""
    prior = until_delegate._prior_work_check(git_repo, "main")
    wt = tmp_path / "wt"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/w-3", str(wt))
    row = {**_item("B"), "branch": "gb/w-3"}
    assert prior(row) is False, "a branch at its base carries nothing"
    _commit(wt, "b.txt", "GRPH-2: committed, never moved to review")
    assert prior(row) is True
    assert prior(_item("C")) is False
    assert until_delegate._prior_work_check(None, "main") is None
    assert until_delegate._prior_work_check(git_repo, "") is None

    # Through the drain, which is handed the repository: the three share a file main has.
    here = ("README.md",)
    planner = _Planner([{"items": ["A", "B", "C"]}],
                       {"A": _item("A", tps=here), "B": {**row, "touchpoints": list(here)},
                        "C": _item("C", tps=here)})
    flags: dict = {}
    _delegate_next(planner, "GRPH-A1", "w", set(), None, repo=git_repo, base="main",
                   bound_out=flags)
    assert [i for i, _ in flags["batch"]] == ["A", "C"], "B keeps a seat of its own"


# ---- a batch worker that stops on a later item's branch ---------------------------------------

def _batch_tree(git_repo: Path, tmp_path: Path):
    """A batch worker's worktree: GRPH-1 committed on the worktree's branch, GRPH-2's branch
    cut from main. Returns the `Worktree` the supervisor holds (the FIRST item's branch),
    GRPH-1's commit and GRPH-2's branch."""
    base = _git(git_repo, "rev-parse", "main")
    wt = tmp_path / "wt"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/w-1", str(wt))
    first = _commit(wt, "a.txt", "GRPH-1: the first item")
    nxt = cut_batch_branches(git_repo, "gb/w-1", "main", ["GRPH-1", "GRPH-2"])[1].branch
    return Worktree(path=wt, branch="gb/w-1", repo=git_repo, base=base), first, nxt


def test_a_worker_stopped_on_a_later_items_branch_is_salvaged_for_that_item(
    git_repo: Path, tmp_path: Path,
):
    """The supervisor knows a batch worker by its first registration: its `Worktree` names
    the first item's branch and its held items are the first item's. The worker stops with
    uncommitted work while on GRPH-2's branch. That work is GRPH-2's: the salvage commit
    names GRPH-2 and sits on GRPH-2's branch, and the first item's branch is reported as it
    is, not as a salvage."""
    tree, first, nxt = _batch_tree(git_repo, tmp_path)
    _git(tree.path, "switch", "-q", nxt)
    (tree.path / "b.txt").write_text("half of GRPH-2\n", encoding="utf-8")

    reaped = wt_mod.reap_held(tree, "fake", ["GRPH-1"])

    assert reaped.removed and reaped.disposition is wt_mod.Disposition.CLEAN
    assert reaped.salvage is None, "nothing was salvaged onto the first item's branch"
    assert reaped.siblings == (("GRPH-2", nxt),)
    assert _git(git_repo, "log", "-1", "--format=%s", nxt) == \
        "WIP: salvaged by gbfleet (fake) items=GRPH-2"
    assert _git(git_repo, "show", f"{nxt}:b.txt") == "half of GRPH-2"
    # The first item's branch is its finished commit, untouched, and not a salvage.
    assert _git(git_repo, "rev-parse", "gb/w-1") == first
    assert not wt_mod.is_salvage_subject(_git(git_repo, "log", "-1", "--format=%s", "gb/w-1"))
    # And the next spawn for GRPH-2 finds its work on the branch its item recorded.
    row = {"id": "GRPH-2", "status": "next", "branch": nxt}
    assert wt_mod.prior_branch_of(git_repo, row, "main") == nxt


def test_a_clean_stop_on_a_later_items_branch_salvages_nothing(git_repo: Path, tmp_path: Path):
    tree, first, nxt = _batch_tree(git_repo, tmp_path)
    _git(tree.path, "switch", "-q", nxt)
    reaped = wt_mod.reap_held(tree, "fake", ["GRPH-1"])
    assert reaped.removed and reaped.disposition is wt_mod.Disposition.CLEAN
    assert reaped.salvage is None and reaped.siblings == ()
    assert _git(git_repo, "rev-parse", nxt) == _git(git_repo, "rev-parse", "main")


def test_a_worker_stopped_on_its_first_branch_is_salvaged_as_before(
    git_repo: Path, tmp_path: Path,
):
    tree, _first, nxt = _batch_tree(git_repo, tmp_path)
    (tree.path / "more.txt").write_text("unfinished GRPH-1\n", encoding="utf-8")
    reaped = wt_mod.reap_held(tree, "fake", ["GRPH-1"])
    assert reaped.disposition is wt_mod.Disposition.SALVAGED and reaped.siblings == ()
    assert _git(git_repo, "log", "-1", "--format=%s", "gb/w-1") == \
        "WIP: salvaged by gbfleet (fake) items=GRPH-1"
    assert _git(git_repo, "rev-parse", nxt) == _git(git_repo, "rev-parse", "main")


def test_which_item_a_checked_out_branch_belongs_to():
    assert wt_mod.batch_item_on("gb/w-1", "gb/w-1--GRPH-8") == "GRPH-8"
    assert wt_mod.batch_item_on("gb/w-1", "gb/w-1--GRPH-8-2") == "GRPH-8", "the next free name"
    assert wt_mod.batch_item_on("gb/w-1", "gb/w-1") == ""
    assert wt_mod.batch_item_on("gb/w-1", "gb/w-10--GRPH-8") == "", "another worker's batch"
    assert wt_mod.batch_item_on("gb/w-1", "gb/w-1--scratch") == "", "not an item's branch"
    assert wt_mod.batch_item_on("gb/w-1", "HEAD") == "" and wt_mod.batch_item_on("", "x") == ""


def test_the_later_items_salvage_is_receipted_on_that_item_and_not_the_first(
    git_repo: Path, tmp_path: Path,
):
    """The supervisor's half: the receipt names GRPH-2, its branch and the salvage commit.
    Nothing is recorded on GRPH-1, whose branch carries none of it."""
    from gbfleet import supervisor

    tree, _first, nxt = _batch_tree(git_repo, tmp_path)
    _git(tree.path, "switch", "-q", nxt)
    (tree.path / "b.txt").write_text("half of GRPH-2\n", encoding="utf-8")
    reaped = wt_mod.reap_held(tree, "fake", ["GRPH-1"])
    ledger = _Ledger()
    wave = supervisor.Wave()

    supervisor._note_batch_salvage(wave, ledger, tree, reaped)

    assert ledger.posts == [{"item_id": "GRPH-2", "kind": "salvage", "branch": nxt,
                             "commit": _git(git_repo, "rev-parse", nxt), "reason": None}]
    assert nxt in wave.published, "a push was attempted for that branch"
    # Any other reap has nothing for it to do.
    quiet = _Ledger()
    supervisor._note_batch_salvage(wave, quiet, tree, wt_mod.Reaped(
        disposition=wt_mod.Disposition.CLEAN, branch="gb/w-1"))
    assert quiet.posts == []


# ---- a later item is gated, recorded and proposed on its OWN branch (GRPH-2562) ---------------

class _Live:
    pid = 4242
    returncode = None

    def poll(self):
        return None


class _ReviewLedger(_Ledger):
    """The review queue, each item's declaration, and the observations posted."""

    allowed = frozenset({"search_items", "get_item_details", "get_rule_toggles"})

    def __init__(self, review: list[str], touchpoints: dict[str, list[str]]):
        super().__init__()
        self.review = review
        self.touchpoints = touchpoints
        self.attempts: list[dict] = []

    def call(self, tool, /, **kw):
        if tool == "search_items":
            if kw.get("status") not in (None, "review"):
                return {"results": []}
            return {"results": [{"id": i, "status": "review"} for i in self.review]}
        if tool == "get_item_details":
            return {"id": kw["id"], "evidence": [], "touchpoints": self.touchpoints[kw["id"]]}
        return {}

    def post_attempt(self, **kw):
        self.attempts.append(kw)
        return {"id": "at_1"}

    def branch_of(self, item: str, registered: str) -> str:
        """`item.branch` as the server holds it: the branch the item's seat registered with,
        moved only by an `undeclared_held` or `moved` observation (`fleet.record_observation`)."""
        branch = registered
        for p in self.posts:
            if p["item_id"] == item and p["kind"] in ("undeclared_held", "moved"):
                branch = p["branch"]
        return branch


def test_a_batched_item_is_gated_recorded_and_proposed_on_its_own_branch(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """GRPH-2562, seen on GBC-586 and GRPH-2532. A two-item batch: the lead, GRPH-1, changes
    `lead.py`, which GRPH-2 does not declare; GRPH-2 changes only its own `mate.py`, on its
    own batch branch. Both reach `review` while the worker is still running.

    GRPH-2 is not held for `lead.py`, so its `branch` stays the batch branch it registered
    with; its build outcome at reap names that branch; and the drain opens its PR from it.

    Sabotage: make `_batch_mate_branches` answer `child.branch` for every later item (the
    worktree's branch recorded for every batch item) and this fails: GRPH-2 is held for
    `lead.py` on `gb/w-1`, and its build outcome names `gb/w-1`."""
    from gbfleet import supervisor
    from gbfleet.spawn import Child

    tree, _first, nxt = _batch_tree(git_repo, tmp_path)
    _git(tree.path, "switch", "-q", nxt)
    _commit(tree.path, "mate.py", "GRPH-2: the second item")
    _git(tree.path, "switch", "-q", tree.branch)
    _git(tree.path, "mv", "a.txt", "lead.py")
    _git(tree.path, "commit", "-qm", "GRPH-1: the first item, again")
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Live(),
                  started_at=0.0, log_dir=tmp_path / "logs", seat_id="seat-1",
                  assigned={"item": "GRPH-1", "state": "claimed"},
                  held_items=["GRPH-1", "GRPH-2"])
    child.ever_held = ["GRPH-1", "GRPH-2"]
    child.batch = (("GRPH-1", "d1"), ("GRPH-2", "d2"))
    ledger = _ReviewLedger(["GRPH-1", "GRPH-2"],
                           {"GRPH-1": ["lead.py", "a.txt"], "GRPH-2": ["mate.py"]})
    wave = supervisor.Wave()

    assert supervisor._batch_mate_branches(child, git_repo) == {"GRPH-2": nxt}

    # Both in review while the worker runs: each is gated on its own branch.
    supervisor._publish_in_review(wave, [child], ledger)

    held = [p for p in ledger.posts if p["kind"] == "undeclared_held"]
    assert not held, f"a batch item was held for another item's files: {held}"
    assert wave.touched[nxt] == ["mate.py"]
    assert ledger.branch_of("GRPH-2", nxt) == nxt

    # Reap: the build outcome of the later item names its own branch and its own head.
    reaped = wt_mod.Reaped(disposition=wt_mod.Disposition.CLEAN, branch=tree.branch)
    supervisor._record_build_outcome(
        wave, ledger, tree, ["GRPH-1"], reaped,
        batch=supervisor._batch_mate_branches(child, git_repo))
    outcomes = {p["item_id"]: (p["branch"], p["outcome"], p["commit"])
                for p in ledger.posts if p["kind"] == "build_outcome"}
    assert outcomes == {
        "GRPH-1": (tree.branch, "committed", _git(git_repo, "rev-parse", tree.branch)),
        "GRPH-2": (nxt, "committed", _git(git_repo, "rev-parse", nxt)),
    }, wave.failures

    # And the drain opens GRPH-2's PR from the branch its item records.
    gh = _Gh()
    monkeypatch.setattr(propose_mod, "_gh", gh)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "title_subject", lambda _r, branch, _b: f"work on {branch}")
    rows = [{"id": "GRPH-2", "branch": ledger.branch_of("GRPH-2", nxt)}]
    ready, waiting = until._pr_opened(rows, Path("/tmp/does-not-matter"), "origin/main",
                                      set(), planner=_Ledger())
    assert [r["id"] for r in ready] == ["GRPH-2"] and not waiting
    assert [head for head, _ in gh.created] == [nxt]


def test_a_batched_item_that_changed_an_undeclared_file_is_held_on_its_own_branch(
    git_repo: Path, tmp_path: Path,
):
    """The gate still holds a later item for ITS OWN stray file, and the hold names its own
    branch and only that file."""
    from gbfleet import supervisor
    from gbfleet.spawn import Child

    tree, _first, nxt = _batch_tree(git_repo, tmp_path)
    _git(tree.path, "switch", "-q", nxt)
    _commit(tree.path, "mate.py", "GRPH-2: the second item")
    _commit(tree.path, "stray.py", "GRPH-2: and a stray")
    _git(tree.path, "switch", "-q", tree.branch)
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Live(),
                  started_at=0.0, log_dir=tmp_path / "logs", seat_id="seat-1",
                  assigned={"item": "GRPH-1"}, held_items=["GRPH-2"])
    child.batch = (("GRPH-1", "d1"), ("GRPH-2", "d2"))
    ledger = _ReviewLedger(["GRPH-2"], {"GRPH-1": ["a.txt"], "GRPH-2": ["mate.py"]})
    wave = supervisor.Wave()

    supervisor._publish_in_review(wave, [child], ledger)

    held = [(p["item_id"], p["branch"]) for p in ledger.posts
            if p["kind"] == "undeclared_held"]
    assert held == [("GRPH-2", nxt)]
    assert wave.undeclared[nxt] == ["stray.py"]


def test_a_leads_undeclared_file_holds_only_the_lead(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """GRPH-2562. The lead's branch carries a file neither item declares. The later item's
    own branch changes only `mate.py`, which it declares. Both are in review.

    The lead is held for its stray file, on its own branch. The later item is not: the
    lead gate's item list excludes batch mates (`and i not in own`), so the hold does not
    rewrite GRPH-2's branch to the lead's, and the drain opens GRPH-2's PR from its batch
    branch.

    Sabotage: drop `and i not in own` from the item list in `_publish_in_review`. This
    fails: GRPH-2 is held for `stray-lead.py` on `gb/w-1`, and its PR is opened from there."""
    from gbfleet import supervisor
    from gbfleet.spawn import Child

    tree, _first, nxt = _batch_tree(git_repo, tmp_path)
    _git(tree.path, "switch", "-q", nxt)
    _commit(tree.path, "mate.py", "GRPH-2: the second item")
    _git(tree.path, "switch", "-q", tree.branch)
    _commit(tree.path, "stray-lead.py", "GRPH-1: a file nobody declared")
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Live(),
                  started_at=0.0, log_dir=tmp_path / "logs", seat_id="seat-1",
                  assigned={"item": "GRPH-1", "state": "claimed"},
                  held_items=["GRPH-1", "GRPH-2"])
    child.ever_held = ["GRPH-1", "GRPH-2"]
    child.batch = (("GRPH-1", "d1"), ("GRPH-2", "d2"))
    ledger = _ReviewLedger(["GRPH-1", "GRPH-2"],
                           {"GRPH-1": ["a.txt"], "GRPH-2": ["mate.py"]})
    wave = supervisor.Wave()

    supervisor._publish_in_review(wave, [child], ledger)

    held = [(p["item_id"], p["branch"]) for p in ledger.posts
            if p["kind"] == "undeclared_held"]
    assert held == [("GRPH-1", tree.branch)]
    assert "stray-lead.py" in ledger.posts[0]["reason"]
    assert wave.undeclared[tree.branch] == ["stray-lead.py"]
    assert nxt not in wave.undeclared
    assert wave.touched[nxt] == ["mate.py"]
    assert ledger.branch_of("GRPH-2", nxt) == nxt

    gh = _Gh()
    monkeypatch.setattr(propose_mod, "_gh", gh)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "title_subject", lambda _r, branch, _b: f"work on {branch}")
    rows = [{"id": "GRPH-2", "branch": ledger.branch_of("GRPH-2", nxt)}]
    ready, waiting = until._pr_opened(rows, Path("/tmp/does-not-matter"), "origin/main",
                                      set(), planner=_Ledger())
    assert [r["id"] for r in ready] == ["GRPH-2"] and not waiting
    assert [head for head, _ in gh.created] == [nxt]


def test_a_numbered_cut_is_gated_recorded_and_proposed(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """GRPH-2562. The canonical `gb/w-1--GRPH-2` is checked out in another worktree, so
    `cut_batch_branches` leaves it and cuts `gb/w-1--GRPH-2-2`. The worker commits
    `mate.py` there. The canonical ref still exists.

    The gate measures `-2` and only `mate.py`. The build outcome and the PR name `-2`,
    not the canonical branch another checkout holds and not the lead's branch.

    Sabotage: in `_batch_mate_branches`, replace `cut[0] if cut else want` with `want`.
    This fails: GRPH-2 is recorded on `gb/w-1--GRPH-2` and its PR is opened from there."""
    from gbfleet import supervisor
    from gbfleet.spawn import Child

    tree, _first, canonical = _batch_tree(git_repo, tmp_path)
    _git(git_repo, "worktree", "add", "-q", str(tmp_path / "held"), canonical)
    numbered = cut_batch_branches(
        git_repo, "gb/w-1", "main", ["GRPH-1", "GRPH-2"])[1].branch
    assert numbered == f"{canonical}-2"
    _git(tree.path, "switch", "-q", numbered)
    _commit(tree.path, "mate.py", "GRPH-2: the second item")
    _git(tree.path, "switch", "-q", tree.branch)
    _commit(tree.path, "lead.py", "GRPH-1: a file GRPH-2 does not declare")
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Live(),
                  started_at=0.0, log_dir=tmp_path / "logs", seat_id="seat-1",
                  assigned={"item": "GRPH-1", "state": "claimed"},
                  held_items=["GRPH-1", "GRPH-2"])
    child.ever_held = ["GRPH-1", "GRPH-2"]
    child.batch = (("GRPH-1", "d1"), ("GRPH-2", "d2"))
    ledger = _ReviewLedger(["GRPH-1", "GRPH-2"],
                           {"GRPH-1": ["lead.py", "a.txt"], "GRPH-2": ["mate.py"]})
    wave = supervisor.Wave()

    assert supervisor._batch_mate_branches(child, git_repo) == {"GRPH-2": numbered}

    supervisor._publish_in_review(wave, [child], ledger)

    held = [(p["item_id"], p["branch"]) for p in ledger.posts
            if p["kind"] == "undeclared_held"]
    assert not held, f"a batch item was held for another item's files: {held}"
    assert wave.touched[numbered] == ["mate.py"]
    assert canonical not in wave.touched
    assert ledger.branch_of("GRPH-2", numbered) == numbered

    reaped = wt_mod.Reaped(disposition=wt_mod.Disposition.CLEAN, branch=tree.branch)
    supervisor._record_build_outcome(
        wave, ledger, tree, ["GRPH-1"], reaped,
        batch=supervisor._batch_mate_branches(child, git_repo))
    outcomes = {p["item_id"]: (p["branch"], p["outcome"], p["commit"])
                for p in ledger.posts if p["kind"] == "build_outcome"}
    assert outcomes["GRPH-2"] == (
        numbered, "committed", _git(git_repo, "rev-parse", numbered))

    gh = _Gh()
    monkeypatch.setattr(propose_mod, "_gh", gh)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "title_subject", lambda _r, branch, _b: f"work on {branch}")
    rows = [{"id": "GRPH-2", "branch": ledger.branch_of("GRPH-2", numbered)}]
    ready, waiting = until._pr_opened(rows, Path("/tmp/does-not-matter"), "origin/main",
                                      set(), planner=_Ledger())
    assert [r["id"] for r in ready] == ["GRPH-2"] and not waiting
    assert [head for head, _ in gh.created] == [numbered]


# --- GRPH-3623: a later batch item's rework is pushed -------------------------------------


def _mate_with_a_pr(git_repo: Path, tmp_path: Path, *, running: bool):
    """A batch of two, both branches on the remote, then a rework committed on the second."""
    from gbfleet.adapters import ADAPTERS
    from gbfleet.spawn import Child

    bare = _with_remote(git_repo, tmp_path)
    tree, _first, nxt = _batch_tree(git_repo, tmp_path)
    _commit(tree.path, "lead.py", "GRPH-1: the first item")
    _git(tree.path, "switch", "-q", nxt)
    _commit(tree.path, "mate.py", "GRPH-2: the second item")
    _git(tree.path, "push", "-q", "origin", nxt)
    _commit(tree.path, "mate2.py", "GRPH-2: the rework")
    _git(tree.path, "switch", "-q", tree.branch)

    class _Gone(_Live):
        returncode = 0

        def poll(self):
            return 0

    child = Child(adapter=ADAPTERS["claude"], worktree=tree.path, branch=tree.branch,
                  base=tree.base, seat_path=tmp_path / "seat.json",
                  process=_Live() if running else _Gone(), started_at=0.0,
                  log_dir=tmp_path / "logs", seat_id="seat-1",
                  assigned={"item": "GRPH-1", "state": "claimed"},
                  held_items=["GRPH-1", "GRPH-2"])
    child.ever_held = ["GRPH-1", "GRPH-2"]
    child.batch = (("GRPH-1", "d1"), ("GRPH-2", "d2"))
    ledger = _ReviewLedger(["GRPH-1", "GRPH-2"],
                           {"GRPH-1": ["lead.py", "a.txt"], "GRPH-2": ["mate.py", "mate2.py"]})
    return bare, tree, nxt, child, ledger


def _remote_sha(bare: Path, branch: str) -> str:
    return _git(bare, "rev-parse", f"refs/heads/{branch}")


@pytest.mark.parametrize("running", [False, True], ids=["exited", "still-running"])
def test_a_later_items_rework_is_pushed_with_the_first_items_branch(
    git_repo: Path, tmp_path: Path, running: bool,
):
    """Sabotage: drop the `_push_batch_mate` call and the second branch stays at its first
    build in both cases."""
    from gbfleet import supervisor

    bare, tree, nxt, child, ledger = _mate_with_a_pr(git_repo, tmp_path, running=running)
    rework = _git(git_repo, "rev-parse", nxt)
    lead = _git(git_repo, "rev-parse", tree.branch)
    wave = supervisor.Wave()

    if running:
        supervisor._publish_in_review(wave, [child], ledger)
    else:
        supervisor._reap_exited(wave, [child], ledger)

    assert _remote_sha(bare, nxt) == rework, wave.failures
    assert _remote_sha(bare, tree.branch) == lead, wave.failures


def test_a_diverged_later_branch_is_not_forced_and_the_item_says_why(
    git_repo: Path, tmp_path: Path,
):
    from gbfleet import supervisor

    bare, tree, nxt, child, ledger = _mate_with_a_pr(git_repo, tmp_path, running=True)
    theirs = _git(git_repo, "commit-tree", "-p", "main", "-m", "other", "main^{tree}")
    _git(git_repo, "push", "-q", "-f", "origin", f"{theirs}:refs/heads/{nxt}")
    wave = supervisor.Wave()

    supervisor._publish_in_review(wave, [child], ledger)

    assert _remote_sha(bare, nxt) == theirs
    notes = [p for p in ledger.posts if p["kind"] == "unpushed"]
    assert [(p["item_id"], p["branch"]) for p in notes] == [("GRPH-2", nxt)]
    assert "push refused" in notes[0]["reason"]


@pytest.mark.parametrize("diverged", [False, True], ids=["pushed", "diverged"])
def test_the_drain_pushes_or_names_an_unpushed_review_head(
    git_repo: Path, tmp_path: Path, monkeypatch, diverged: bool,
):
    """GitHub names the old build or a force-pushed sibling. Sabotage: drop the
    `_push_review_head` call and the drain only logs that it waits for CI."""
    from gbfleet import observe, until_merge

    bare, _tree, nxt, _child, ledger = _mate_with_a_pr(git_repo, tmp_path, running=True)
    old = _remote_sha(bare, nxt)
    rework = _git(git_repo, "rev-parse", nxt)
    if diverged:
        theirs = _git(git_repo, "commit-tree", "-p", "main", "-m", "other", "main^{tree}")
        _git(git_repo, "push", "-q", "-f", "origin", f"{theirs}:refs/heads/{nxt}")
    events: dict[str, dict] = {}
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.update({event: kw}))
    monkeypatch.setattr(
        until_merge, "ci_verdict", lambda _r, _b: ("pending", theirs if diverged else old, "")
    )
    monkeypatch.setattr(until_merge, "_release_if_ci_will_not_run", lambda *_a, **_k: False)
    rows = [{"id": "GRPH-2", "branch": nxt, "evidence": []}]

    until_merge._ci_attested(rows, git_repo, set(), base="origin/main", planner=ledger)

    if diverged:
        assert _remote_sha(bare, nxt) == theirs
        assert events["review_head_unpushed"]["commit"] == rework
        assert "review_waits_on_ci" not in events
        (note,) = ledger.posts
        assert (note["item_id"], note["branch"], note["kind"]) == ("GRPH-2", nxt, "unpushed")
        assert "push refused" in note["reason"]
    else:
        assert _remote_sha(bare, nxt) == rework
        assert "review_head_pushed" in events


def test_a_remote_ahead_of_the_local_batch_branch_waits_for_its_own_ci(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """A stale clone has no rework to publish. Sabotage: drop the reverse ancestry
    check and the drain needlessly asks the remote about the local tip."""
    from gbfleet import observe, until_merge, worktree

    bare, _tree, nxt, _child, _ledger = _mate_with_a_pr(git_repo, tmp_path, running=True)
    ahead = _git(git_repo, "commit-tree", "-p", nxt, "-m", "pushed elsewhere", "main^{tree}")
    _git(git_repo, "push", "-q", "origin", f"{ahead}:refs/heads/{nxt}")
    events: dict[str, dict] = {}
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.update({event: kw}))
    monkeypatch.setattr(until_merge, "ci_verdict", lambda _r, _b: ("pending", ahead, ""))
    monkeypatch.setattr(until_merge, "_release_if_ci_will_not_run", lambda *_a, **_k: False)
    monkeypatch.setattr(worktree, "remote_name", lambda *_a: pytest.fail("no push needed"))

    until_merge._ci_attested([{"id": "GRPH-2", "branch": nxt}], git_repo, set(), base="origin/main")

    assert _remote_sha(bare, nxt) == ahead
    assert events["review_waits_on_ci"]["commit"] == ahead
    assert "review_head_unpushed" not in events


def test_a_failed_remote_lookup_names_the_newer_head(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """An origin that cannot be asked is not a wait for CI on the old head.

    Sabotage: `_push_review_head` returns "" when `remote_name.known` is false.
    The bare remote stays at the first build and the only event is
    `review_waits_on_ci` for the old SHA.
    """
    from gbfleet import observe, until_merge

    bare, _tree, nxt, _child, _ledger = _mate_with_a_pr(git_repo, tmp_path, running=True)
    old = _remote_sha(bare, nxt)
    rework = _git(git_repo, "rev-parse", nxt)
    _git(git_repo, "remote", "set-url", "origin", str(tmp_path / "offline"))
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    monkeypatch.setattr(until_merge, "ci_verdict", lambda _r, _b: ("pending", old, ""))
    monkeypatch.setattr(until_merge, "_release_if_ci_will_not_run", lambda *_a, **_k: False)
    rows = [{"id": "GRPH-2", "branch": nxt, "evidence": []}]

    until_merge._ci_attested(rows, git_repo, set(), base="origin/main")

    assert _remote_sha(bare, nxt) == old
    names = [name for name, _kw in events]
    assert "review_waits_on_ci" not in names, events
    reported = [kw for name, kw in events if name == "review_head_unpushed"]
    assert len(reported) == 1, events
    detail = reported[0]["detail"]
    assert reported[0]["commit"] == rework
    assert rework in detail
    assert "offline" in detail


def test_a_missing_remote_names_the_newer_head(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """A clone with no remote cannot publish the rework, and says so.

    Sabotage: `_push_review_head` returns "" when the clone has no remote. The only
    event is `review_waits_on_ci` for the old SHA, and the item records nothing.
    """
    from gbfleet import observe, until_merge

    bare, _tree, nxt, _child, _ledger = _mate_with_a_pr(git_repo, tmp_path, running=True)
    old = _remote_sha(bare, nxt)
    rework = _git(git_repo, "rev-parse", nxt)
    _git(git_repo, "remote", "remove", "origin")
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    monkeypatch.setattr(until_merge, "ci_verdict", lambda _r, _b: ("pending", old, ""))
    monkeypatch.setattr(until_merge, "_release_if_ci_will_not_run", lambda *_a, **_k: False)
    rows = [{"id": "GRPH-2", "branch": nxt, "evidence": []}]
    planner = _Ledger()

    ready, waiting, blocked = until_merge._ci_attested(
        rows, git_repo, set(), planner=planner, base="origin/main")

    assert _remote_sha(bare, nxt) == old
    # Held back, not handed to a reviewer and not bounced.
    assert (ready, waiting, blocked) == ([], rows, [])
    names = [name for name, _kw in events]
    assert "review_waits_on_ci" not in names, events
    reported = [kw for name, kw in events if name == "review_head_unpushed"]
    assert len(reported) == 1, events
    detail = reported[0]["detail"]
    assert reported[0]["commit"] == rework
    assert rework in detail
    assert "no remote" in detail
    notes = [o for o in planner.posts if o.get("kind") == "unpushed"]
    assert len(notes) == 1, planner.posts
    assert "no remote" in notes[0]["reason"]


@pytest.mark.parametrize("own_rework", [True, False], ids=["with-own-rework", "others-only"])
def test_a_branch_carrying_another_items_commit_names_its_own_unpushed_rework(
    git_repo: Path, tmp_path: Path, monkeypatch, own_rework: bool,
):
    """A branch that also carries another item's commit is not pushed. Its own rework
    that the remote lacks is named as unpushed. When every commit the remote lacks is
    the other item's, the head under review is the one on the remote, and CI is waited on.

    Sabotage: `_push_review_head` returns "" whenever the branch carries another item's
    commit. With the item's own rework local, the only event is `review_waits_on_ci`
    for the old SHA.
    """
    from gbfleet import observe, until_merge

    bare, tree, nxt, _child, _ledger = _mate_with_a_pr(git_repo, tmp_path, running=True)
    if not own_rework:
        _git(git_repo, "push", "-q", "origin", nxt)
    on_remote = _remote_sha(bare, nxt)
    _git(tree.path, "switch", "-q", nxt)
    _commit(tree.path, "stray.py", "GRPH-1: a commit for the first item")
    _git(tree.path, "switch", "-q", tree.branch)
    tip = _git(git_repo, "rev-parse", nxt)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    monkeypatch.setattr(until_merge, "ci_verdict", lambda _r, _b: ("pending", on_remote, ""))
    monkeypatch.setattr(until_merge, "_release_if_ci_will_not_run", lambda *_a, **_k: False)
    rows = [{"id": "GRPH-2", "branch": nxt, "evidence": []}]
    planner = _Ledger()

    ready, waiting, blocked = until_merge._ci_attested(
        rows, git_repo, set(), planner=planner, base="origin/main")

    # Another item's commit is never published under this item's branch.
    assert _remote_sha(bare, nxt) == on_remote
    assert (ready, waiting, blocked) == ([], rows, [])
    names = [name for name, _kw in events]
    if not own_rework:
        assert names == ["review_waits_on_ci"], events
        assert events[0][1]["commit"] == on_remote
        assert planner.posts == []
        return
    assert "review_waits_on_ci" not in names, events
    reported = [kw for name, kw in events if name == "review_head_unpushed"]
    assert len(reported) == 1, events
    assert reported[0]["commit"] == tip
    assert tip in reported[0]["detail"] and "GRPH-1" in reported[0]["detail"]
    notes = [o for o in planner.posts if o.get("kind") == "unpushed"]
    assert len(notes) == 1 and "GRPH-1" in notes[0]["reason"], planner.posts
