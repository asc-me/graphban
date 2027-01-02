"""A head CI already passed is not moved by a merge of the trunk before review (GRPH-3582).

`_merge_behind` merged `origin/main` into a behind branch that shared a file with the missed
commits, right after the head went green, so the pass was lost and every check ran again.
The update now happens in the merge step: `propose.merge(keep_current=True)` treats such a
head as BEHIND, although a forge with no "up to date" rule calls it CLEAN.

Sabotage: make `_keep_green_head` return False at its top and the first test fails, the head
moves. Drop the `keep_current` block in `propose._merge` and the merge-step test fails, the
PR is merged without its result ever being tested.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import gbfleet.propose as propose_mod
from gbfleet.client import Graphban
from gbfleet.spawn import Child
from gbfleet.supervisor import Wave, _reap_exited, propose_branch
from gbfleet.worktree import create

from test_propose_behind import (  # noqa: F401 — `opened` is a fixture
    _CFG, _git, _measured, _on_branch, _remote_repo, _trunk_moves, opened)

BRANCH_EDIT = "BRANCH\nline2\nline3\n"
TRUNK_EDIT = "line1\nline2\nMAIN\n"


def _attested(head: str, passed: bool = True) -> dict:
    return {"kind": "attestation", "commit": head,
            "predicates": [{"name": "suite_green", "passed": passed}]}


def _client(evidence: list, agent: str = "GRPH-A1") -> MagicMock:
    client = MagicMock(spec=Graphban)
    client.allowed = frozenset({"get_item_details", "update_item", "release_item"})

    def call(tool, **kwargs):
        if tool == "get_item_details":
            return {"id": kwargs.get("id"), "claimed_by": agent, "evidence": evidence}
        return {}

    client.call = MagicMock(side_effect=call)
    client.post_observation = MagicMock(return_value={"recorded": True})
    return client


class _Exited:
    pid = 4242

    def poll(self):
        return 0


def test_a_green_behind_clean_branch_keeps_its_head_when_the_child_exits(
        tmp_path, opened, monkeypatch):
    """THE CHECK, on the child-exit path."""
    origin, repo, _ = _remote_repo(tmp_path)
    tree = create(repo, tmp_path / "ws" / "wave-1", "wave", "1")
    (tree.path / "a.txt").write_text(BRANCH_EDIT)
    _git(tree.path, "add", "-A")
    _git(tree.path, *_CFG, "commit", "-qm", "GRPH-1: edit line 1")
    _git(tree.path, "push", "-q", "origin", tree.branch)
    head = _git(tree.path, "rev-parse", "HEAD").strip()
    _trunk_moves(origin, tmp_path, {"a.txt": TRUNK_EDIT}, "edit line 3")
    monkeypatch.setattr(propose_mod, "ci_rollup", lambda *_a: ("green", head, ""))

    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "ws" / "seat.json", process=_Exited(),
                  started_at=time.monotonic() - 30, log_dir=tmp_path / "ws" / "logs",
                  agent_id="GRPH-A1")
    child.held_items = ["GRPH-1"]
    client = _client([_attested(head)])
    wave = Wave()

    _reap_exited(wave, [child], client=client)

    assert _git(origin, "rev-parse", tree.branch).strip() == head, wave.failures
    assert _git(repo, "rev-parse", tree.branch).strip() == head
    assert any(c.args[0] == "update_item" and c.kwargs.get("status") == "review"
               for c in client.call.call_args_list)
    assert opened, (wave.proposed, wave.failures)
    assert "1 behind origin/main, shares a.txt, merges clean" in opened[0]
    posted = [c.kwargs for c in client.post_observation.call_args_list
              if c.kwargs.get("kind") == "merged_trunk"]
    assert len(posted) == 1
    assert propose_mod.kept_green({"evidence": [
        {"kind": "note", "detail": f"gbfleet: `{tree.branch}`: {posted[0]['reason']}"}]})


def _pushed_behind(tmp_path: Path, trunk: dict) -> tuple[Path, Path, str, str]:
    origin, repo, base = _remote_repo(tmp_path)
    _on_branch(repo, {"a.txt": BRANCH_EDIT}, "GRPH-1: edit line 1")
    _git(repo, "push", "-q", "origin", "gb/w-1")
    head = _git(repo, "rev-parse", "gb/w-1").strip()
    _trunk_moves(origin, tmp_path, trunk, "trunk")
    return origin, repo, base, head


@pytest.mark.parametrize("case", ["none", "failed", "other-commit", "not-recorded"])
def test_a_head_that_is_not_known_green_is_still_merged_up(tmp_path, opened, case):
    origin, repo, base, head = _pushed_behind(tmp_path, {"a.txt": TRUNK_EDIT})
    evidence = {"none": [], "failed": [_attested(head, passed=False)],
                "other-commit": [_attested(base)], "not-recorded": [_attested(head)]}[case]
    client = _client(evidence)
    if case == "not-recorded":
        # The merge step would never learn of a head whose note did not land.
        def post(**payload):
            if "kept at its green head" in str(payload.get("reason")):
                raise RuntimeError("refused")
            return {"recorded": True}
        client.post_observation = MagicMock(side_effect=post)

    propose_branch(_measured(repo, base), repo, "gb/w-1", ["GRPH-1"], client=client)

    assert _git(origin, "rev-parse", "gb/w-1").strip() != head


URL = "https://github.com/o/r/pull/7"


def _merge_step(monkeypatch, repo: Path, head: str, *, keep_current: bool):
    pr = {"url": URL, "state": "OPEN", "headRefOid": head, "headRefName": "gb/w-1",
          "baseRefName": "main", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
          "isDraft": False, "isCrossRepository": False, "mergeCommit": {"oid": "f" * 40}}
    calls: list[tuple] = []

    def gh(_repo, *args, **_kw):
        calls.append(args)
        out = "a.txt\n" if args[:2] == ("pr", "diff") else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(propose_mod, "view", lambda *_a: (dict(pr), ""))
    monkeypatch.setattr(propose_mod, "_gh", gh)
    got = propose_mod.merge(repo, "GRPH-1", URL, reviewed=head, green={head},
                            paths=["a.txt"], keep_current=keep_current)
    return got, [c[1] for c in calls if c[0] == "pr" and c[1] in ("merge", "update-branch")]


def test_the_merge_step_updates_a_kept_head_before_it_merges(tmp_path, monkeypatch):
    _, repo, _, head = _pushed_behind(tmp_path, {"a.txt": TRUNK_EDIT})

    got, forge = _merge_step(monkeypatch, repo, head, keep_current=True)

    assert forge == ["update-branch"], got.reason
    assert got.pending and not got.ok


@pytest.mark.parametrize("trunk,keep", [({"a.txt": TRUNK_EDIT}, False),
                                        ({"c.txt": "trunk\n"}, True)])
def test_the_merge_step_merges_when_nothing_is_owed(tmp_path, monkeypatch, trunk, keep):
    """Not a kept head, or the trunk moved only in files this branch does not change."""
    _, repo, _, head = _pushed_behind(tmp_path, trunk)

    got, forge = _merge_step(monkeypatch, repo, head, keep_current=keep)

    assert forge == ["merge"], got.reason
