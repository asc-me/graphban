"""GRPH-2597: pruning keeps a branch another host's live lease names.

The lease list is the drain record's, every host and every scope. A lapsed lease
protects nothing. The caller is `_prune_wave_slots`: it is what the cycle passes
the record's leases into. Dropping `leased=` there deletes the branch.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import until as until_mod
from gbfleet import worktree as wt_mod
from gbfleet.supervisor import Wave


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True,
    ).stdout.strip()


def _slot(repo: Path, name: str) -> None:
    """A local slot branch whose tip is trunk: the old rules would delete it."""
    _git(repo, "branch", name, "main")


def _leases() -> list[dict]:
    """Two live leases on two hosts, and one lapsed lease. No scope filter applies."""
    return [
        {"live": True, "branch": "gb/line-1", "host": "mac", "item": "GRPH-1"},
        # A host serving a different scope of the same record.
        {"live": True, "branch": "gb/line-2", "host": "box", "item": "GRPH-9"},
        {"live": False, "branch": "gb/line-3", "host": "box", "item": "GRPH-3"},
        {"live": True, "branch": "", "host": "mac", "item": "GRPH-4"},
        {"live": True, "host": "mac", "item": "GRPH-5"},
    ]


def test_a_live_lease_keeps_the_branch_a_lapsed_one_does_not(git_repo: Path):
    """Sabotage: stop forwarding `leased` in `_prune_wave_slots`. gb/line-1 and
    gb/line-2 are deleted with gb/line-3, and this fails."""
    _slot(git_repo, "gb/line-1")
    _slot(git_repo, "gb/line-2")
    _slot(git_repo, "gb/line-3")
    wave = Wave()

    pruned = until_mod._prune_wave_slots(
        wave, git_repo, "line", "main", {}, prs=lambda _repo: [], leases=_leases())

    assert pruned is not None
    assert pruned.removed == ["gb/line-3"]
    assert pruned.kept == {
        "gb/line-1": wt_mod.KEPT_LEASE,
        "gb/line-2": wt_mod.KEPT_LEASE,
    }
    local = set(_git(git_repo, "for-each-ref", "--format=%(refname:short)",
                      "refs/heads/gb/").split())
    assert local == {"gb/line-1", "gb/line-2"}


def test_live_lease_branches_ignores_host_scope_and_a_lapsed_row():
    assert wt_mod.live_lease_branches(_leases()) == {"gb/line-1", "gb/line-2"}
    assert wt_mod.live_lease_branches(None) == set()
    assert wt_mod.live_lease_branches([{"live": True, "branch": "  gb/line-8  "}]) == {
        "gb/line-8"}


def test_the_cycle_passes_the_records_leases_unfiltered():
    """The loop hands the record's lease list through. Filtering it to this host,
    or dropping the argument, and the call no longer names `drain.leases`."""
    import inspect

    src = inspect.getsource(until_mod._loop)
    assert "leases=drain.leases if drain is not None else None" in src
