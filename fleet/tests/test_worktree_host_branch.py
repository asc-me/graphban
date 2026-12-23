"""Newly cut branches carry the host id. A resume keeps the branch the item already has.

GRPH-2595. Two machines on one wave name must not cut the same branch. The id is the one
GRPH-2596 saved, not the hostname. An older `gb/<wave>-<slot>` name, and a name cut on
another host, is what a resume or a rework continues on.
"""
from __future__ import annotations

import inspect
import subprocess
from pathlib import Path

from gbfleet import host_id
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits, Wave, _start
from gbfleet.worktree import (
    branch_name, is_wave_slot, prune_wave_branches, qualify_host,
)

HOST_A = "aaaaaaaaaaaaaaaa"
HOST_B = "bbbbbbbbbbbbbbbb"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
    )
    return done.stdout


def _cut(repo: Path, workspace: Path, host: str, *, monkeypatch, wave_name: str = "w",
         items: dict | None = None, item: str = "") -> list:
    """One `_start`, with the launch recorded instead of run. Returns the trees it cut."""
    from gbfleet import supervisor as sup

    launched: list = []

    def fake_start_one(tree, *args, **kwargs):
        launched.append(tree)

    monkeypatch.setattr(sup, "start_one", fake_start_one)
    seat = Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k",
                item=item or None)
    list(_start(
        Wave(), [seat], lambda *a, **k: None, repo, workspace, wave_name, None,
        Limits(max_workers=1), items=items or {}, base="main", host=host,
    ))
    return launched


def test_two_hosts_with_one_wave_name_never_cut_the_same_branch(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """Acceptance: slots cut on two host ids with one wave name all differ.

    Sabotage: drop `host` from `branch_name` inside `_start`. Both hosts cut `gb/w-1`
    and `gb/w-2`, and the names are no longer disjoint.
    """
    names: dict[str, list[str]] = {}
    for host in (HOST_A, HOST_B):
        got = []
        for _n in (1, 2):
            # Each call starts its own launch list and cuts one seat. The second
            # call advances the slot because the first branch already exists.
            trees = _cut(git_repo, tmp_path / host, host, monkeypatch=monkeypatch)
            assert len(trees) == 1, trees
            got.append(trees[0].branch)
        names[host] = got
    flat = names[HOST_A] + names[HOST_B]
    assert len(set(flat)) == 4
    # GRPH-2776. `_start` qualifies the host with this clone's id before the cut,
    # so the name is not `branch_name(wave, slot, host)` alone. Two clones of one
    # host then cannot both cut `gb/w-<host>-1`.
    host_a = qualify_host(git_repo, HOST_A)
    host_b = qualify_host(git_repo, HOST_B)
    assert names[HOST_A] == [branch_name("w", "1", host_a), branch_name("w", "2", host_a)]
    assert names[HOST_B] == [branch_name("w", "1", host_b), branch_name("w", "2", host_b)]
    assert set(names[HOST_A]).isdisjoint(names[HOST_B])
    assert host_a != HOST_A and host_b != HOST_B


def test_a_resume_and_a_rework_keep_the_branch_the_item_already_has(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """An old `gb/<wave>-<slot>` name and another host's name are continued, not recut.

    Sabotage: ignore `bounce_branch_of` / `prior_branch_of` in `_start` and fall through
    to a fresh cut. The tree's branch becomes `gb/w-<this host>-1`.
    """
    legacy = "gb/w-7"
    _git(git_repo, "branch", legacy, "main")
    foreign = branch_name("w", "3", HOST_B)
    _git(git_repo, "checkout", "-q", "-b", foreign)
    (git_repo / "built.py").write_text("kept\n", encoding="utf-8")
    _git(git_repo, "add", "built.py")
    _git(git_repo, "commit", "-qm", "GRPH-9: the other host's work")
    _git(git_repo, "checkout", "-q", "main")

    resumed = _cut(
        git_repo, tmp_path / "resume", HOST_A, monkeypatch=monkeypatch, item="GRPH-9",
        items={"GRPH-9": {"status": "next", "claimed_by": "", "branch": legacy,
                          "bounce_reason": "tests failed"}},
    )
    assert [t.branch for t in resumed] == [legacy]

    reworked = _cut(
        git_repo, tmp_path / "rework", HOST_A, monkeypatch=monkeypatch, item="GRPH-9",
        items={"GRPH-9": {"status": "next", "claimed_by": "", "branch": foreign}},
    )
    assert [t.branch for t in reworked] == [foreign]
    fresh = {
        branch_name("w", "1", HOST_A),
        branch_name("w", "1", qualify_host(git_repo, HOST_A)),
    }
    assert fresh.isdisjoint({t.branch for t in resumed + reworked})


def test_the_drain_cuts_a_new_slot_with_the_saved_host_id(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """`_spawn_one` is the call. A correct `branch_name` that the drain never passes
    a host to still cuts `gb/w-1`.

    Sabotage: pass `host=""` from `_spawn_one`. The tree is `gb/w-1`.
    """
    from gbfleet import service, supervisor as sup
    from gbfleet import until_delegate

    host_id.save(service.CONFIG_DIR, HOST_A)
    monkeypatch.setattr(until_delegate, "item_status", lambda planner: {})
    launched: list = []
    monkeypatch.setattr(sup, "start_one", lambda tree, *a, **k: launched.append(tree))
    from gbfleet.until_delegate import _spawn_one

    _spawn_one(
        Wave(), [], set(), lambda: None,
        Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k"),
        lambda *a, **k: None, git_repo, tmp_path / "ws", "w", None,
        Limits(max_workers=1), None, False, base="main",
    )
    qualified = qualify_host(git_repo, HOST_A)
    assert qualified != HOST_A
    assert [t.branch for t in launched] == [branch_name("w", "1", qualified)]


def test_up_mcp_spawn_and_bench_pass_the_saved_host():
    """The other cut sites. `up`, mcp `spawn` and a bench run call with the saved id.

    Sabotage: delete `host=saved_host_id()` from any of the three. That assertion fails.
    """
    from gbfleet import cli, mcp

    assert "host=saved_host_id()" in inspect.getsource(cli.main)
    assert "host=sup.saved_host_id()" in inspect.getsource(cli._bench_run)
    src = inspect.getsource(mcp.call_tool)
    assert "host=saved_host_id()" in src
    assert "_tree_for(fleet.repo, fleet.workspace, wave, slot, base=fleet.base.ref" in src


def test_prune_sees_a_host_qualified_slot_and_not_another_waves_name(git_repo: Path):
    """`wave_branches` is what prune walks. A host slot that the filter drops is kept
    forever; a short name that the filter accepts deletes another wave's branch.

    Sabotage: require the suffix to be all digits again. The host slot is not removed,
    and this fails.
    """
    name = branch_name("line", "4", HOST_A)
    _git(git_repo, "branch", name, "main")
    _git(git_repo, "branch", "gb/line-foo-1", "main")
    assert is_wave_slot(name, "line")
    assert not is_wave_slot("gb/line-foo-1", "line")
    pruned = prune_wave_branches(git_repo, "line", "main", prs=[])
    assert name in pruned.removed
    assert "gb/line-foo-1" not in pruned.removed
    assert "gb/line-foo-1" not in pruned.kept
