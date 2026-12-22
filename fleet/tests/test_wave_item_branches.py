"""GRPH-2644 — a wave item on a per-item branch is recorded and gated on ITS OWN branch.

A wave seats several items on per-item branches (`gb/wave-N` for the first, `gb/wave-N--GRPH-B`
for a later one). The supervisor knows a batch worker by its FIRST item, so its `Worktree` and
its reap name the first item's branch. GRPH-2562 made the RUNNING gate (`_publish_in_review`)
and the build outcome at reap use each later item's own branch. The reap itself still judged the
later item on the first item's branch: the lead's touchpoint gate unioned the later item's
declaration, the lead's proposal could carry it (and so hold it, withhold it, or merge main into
it) on the lead's branch, and nothing gated the later item on its own branch once the worker had
exited. One item was judged by another item's files, its `branch` was rewritten to the lead's,
and its own PR was never the one reviewed.

The reap now mirrors the running gate: a later item is kept out of the lead's gate and proposal,
and is gated on its own branch (`_gate_reaped_mates`).

Sabotage, each run against this file:
- In `_batch_mate_branches`, answer `child.branch` for every later item (record the wave's shared
  branch for B): the gate test fails — B is held on `gb/w-1` for A's files, and its build outcome
  and PR name `gb/w-1`.
- In `_reap_exited` (or `_reap_all`), drop the `_gate_reaped_mates` call: the gate test fails —
  B's own branch is never measured at reap (`wave.touched[nxt]` absent).
- In `_note_touchpoints`, drop the `if i not in _batch_mates(child)` filter: the lead's gate
  unions B's declaration, so `only-b.py` (on the lead's branch, declared only by B) drops out
  of `wave.undeclared` and the gate test's exact list fails.
- In `_proposal_items`, drop the mate filter on `held`: a lead whose commits name no item
  proposes — and holds — B on the lead's branch.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import propose as propose_mod
from gbfleet import supervisor, until
from gbfleet.spawn import Child
from gbfleet import worktree as wt_mod

from tests.test_batched_hotspots_branches import (
    _batch_tree, _git, _commit, _with_remote, _ReviewLedger, _Gh, _Ledger,
)


class _Dead:
    """A child that has exited: what the reap runs on."""

    pid = 4242
    returncode = 0

    def poll(self):
        return 0


def _wave_child(tree, tmp_path, *, batch=True):
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Dead(),
                  started_at=0.0, log_dir=tmp_path / "logs", seat_id="seat-1",
                  agent_id="GRPH-A1",
                  assigned={"item": "GRPH-1", "state": "claimed"},
                  held_items=["GRPH-1", "GRPH-2"])
    child.ever_held = ["GRPH-1", "GRPH-2"]
    if batch:
        child.batch = (("GRPH-1", "d1"), ("GRPH-2", "d2"))
    return child


def _two_item_wave(git_repo: Path, tmp_path: Path, *, batch=True):
    """A on the lead `gb/w-1`, B on `gb/w-1--GRPH-2`. A changes files B does not declare (and a
    stray nobody declares); B changes only `mate.py`, which it declares, on its own branch. Both
    are in review. Returns the tree, B's branch, the dead child and the ledger."""
    _with_remote(git_repo, tmp_path)
    tree, _first, nxt = _batch_tree(git_repo, tmp_path)
    _git(tree.path, "switch", "-q", nxt)
    _commit(tree.path, "mate.py", "GRPH-2: the second item")
    _git(tree.path, "switch", "-q", tree.branch)
    _commit(tree.path, "lead.py", "GRPH-1: the first item")
    _commit(tree.path, "stray-lead.py", "GRPH-1: a file nobody declared")
    # On the lead's branch, declared only by B. The lead's gate must not union B's declaration,
    # or this file reads as covered and the lead is proposed with a file it does not own.
    _commit(tree.path, "only-b.py", "a file only the later item declared")
    child = _wave_child(tree, tmp_path, batch=batch)
    ledger = _ReviewLedger(["GRPH-1", "GRPH-2"],
                           {"GRPH-1": ["a.txt", "lead.py"], "GRPH-2": ["mate.py", "only-b.py"]})
    return tree, nxt, child, ledger


@pytest.mark.parametrize("reaper", ["exited", "all"])
def test_a_wave_item_on_its_own_branch_is_recorded_and_gated_there(
    git_repo: Path, tmp_path: Path, monkeypatch, reaper: str,
):
    """Acceptance. The reap records B on `gb/w-1--GRPH-2` and its head, gates B on that branch
    (so A's files, which B does not declare, do not hold B), and leaves B's `branch` the one it
    registered with — so the drain opens B's PR from its own branch, not the lead's.

    Sabotage: make `_batch_mate_branches` answer `child.branch` for B. This fails: B is gated on
    `gb/w-1`, held there for A's files, and its build outcome and PR name `gb/w-1`."""
    tree, nxt, child, ledger = _two_item_wave(git_repo, tmp_path)
    wave = supervisor.Wave()

    assert supervisor._batch_mate_branches(child, git_repo) == {"GRPH-2": nxt}
    reaper_fn = supervisor._reap_exited if reaper == "exited" else supervisor._reap_all
    reaper_fn(wave, [child], client=ledger)

    # B's own branch is measured at reap — the gate read B's diff, not the lead's.
    assert wave.touched.get(nxt) == ["mate.py"], wave.touched
    # B is not held for A's files: no hold or withholding names B on the lead's branch.
    held = [(p["item_id"], p["branch"]) for p in ledger.posts
            if p["kind"] in ("undeclared_held", "withheld")]
    assert ("GRPH-2", tree.branch) not in held, held
    assert not any(item == "GRPH-2" for item, _branch in held), held
    # The lead is still held for its own stray file, on its own branch — and for only-b.py,
    # which B declares and the lead does not. Unioning B's declaration would hide only-b.py.
    assert ("GRPH-1", tree.branch) in held
    assert wave.undeclared[tree.branch] == ["only-b.py", "stray-lead.py"]
    # B's build outcome names its own branch and its own head.
    outcomes = {p["item_id"]: (p["branch"], p["outcome"], p["commit"])
                for p in ledger.posts if p["kind"] == "build_outcome"}
    assert outcomes["GRPH-2"] == (
        nxt, "committed", _git(git_repo, "rev-parse", nxt)), wave.failures
    # B's `branch` stays the one it registered with; nothing rewrote it to the lead's.
    assert ledger.branch_of("GRPH-2", nxt) == nxt

    # And the drain opens B's PR from the branch its item records.
    gh = _Gh()
    monkeypatch.setattr(propose_mod, "_gh", gh)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "title_subject", lambda _r, branch, _b: f"work on {branch}")
    rows = [{"id": "GRPH-2", "branch": ledger.branch_of("GRPH-2", nxt)}]
    ready, waiting = until._pr_opened(rows, Path("/tmp/does-not-matter"), "origin/main",
                                      set(), planner=_Ledger())
    assert [r["id"] for r in ready] == ["GRPH-2"] and not waiting
    assert [head for head, _ in gh.created] == [nxt]


def test_a_lead_whose_commits_name_no_item_does_not_hold_a_mate_on_the_lead(
    git_repo: Path, tmp_path: Path,
):
    """The proposal's fallback (`held_items`) must not carry a mate onto the lead's branch.
    Here no commit on the lead names the lead item, so `_proposal_items` falls back to what the
    child held. B is on its own branch and must stay out: only the lead is held for the stray."""
    _with_remote(git_repo, tmp_path)
    base = _git(git_repo, "rev-parse", "main")
    wt = tmp_path / "wt"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/w-1", str(wt))
    nxt = wt_mod.item_branch("gb/w-1", "GRPH-2")
    _git(git_repo, "branch", nxt, "main")
    _git(wt, "switch", "-q", nxt)
    _commit(wt, "mate.py", "GRPH-2: the second item")
    _git(wt, "switch", "-q", "gb/w-1")
    # No commit on the lead names an item, so the proposal falls back to what the child held.
    _commit(wt, "lead.py", "the first item")
    _commit(wt, "stray-lead.py", "a stray")
    tree = wt_mod.Worktree(path=wt, branch="gb/w-1", repo=git_repo, base=base)
    child = _wave_child(tree, tmp_path)
    ledger = _ReviewLedger(["GRPH-1", "GRPH-2"],
                           {"GRPH-1": ["lead.py"], "GRPH-2": ["mate.py"]})
    wave = supervisor.Wave()

    supervisor._reap_exited(wave, [child], client=ledger)

    held = [(p["item_id"], p["branch"]) for p in ledger.posts
            if p["kind"] in ("undeclared_held", "withheld")]
    assert ("GRPH-2", tree.branch) not in held, held
    assert not any(item == "GRPH-2" for item, _branch in held), held
    assert ledger.branch_of("GRPH-2", nxt) == nxt
    outcomes = {p["item_id"]: p["branch"] for p in ledger.posts
                if p["kind"] == "build_outcome"}
    assert outcomes["GRPH-2"] == nxt, wave.failures


def test_a_mates_own_stray_file_is_held_on_its_own_branch_at_reap(
    git_repo: Path, tmp_path: Path,
):
    """The reap gate still holds a later item for ITS OWN stray file, on its own branch — the
    worker exited before the running gate could, so the reap is the gate that catches it."""
    tree, nxt, child, ledger = _two_item_wave(git_repo, tmp_path)
    # B leaves a stray of its own on its branch (committed before the worker exited).
    _git(tree.path, "switch", "-q", nxt)
    _commit(tree.path, "stray-mate.py", "GRPH-2: and a stray of its own")
    _git(tree.path, "switch", "-q", tree.branch)
    wave = supervisor.Wave()

    supervisor._reap_exited(wave, [child], client=ledger)

    held = [(p["item_id"], p["branch"]) for p in ledger.posts
            if p["kind"] == "undeclared_held"]
    assert ("GRPH-2", nxt) in held, held
    assert wave.undeclared[nxt] == ["stray-mate.py"]
    assert ledger.branch_of("GRPH-2", nxt) == nxt, "held on its own branch, not the lead's"
