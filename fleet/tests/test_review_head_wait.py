"""GRPH-2637: a child that pushed past a judged head keeps its claim until CI reports.

Sabotage: make `_exit_to_review` return empty whenever the rollup is not green. The waiting
test then sees the item released. Drop `seed_awaits_own_ci` from the spawn loop and a
second child is started for a head CI has not reported on; this file's predicate test
still fails if `seed_awaits_own_ci` stops reading the row.
"""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from gbfleet import supervisor as sup
from gbfleet import until as until_mod
from gbfleet.client import Graphban


OLD = "a" * 40
HEAD = "deadbeefcafe1234"


def _child(items):
    return SimpleNamespace(held_items=list(items), agent_id="GRPH-A1", branch="gb/x",
                           base="abc", worktree=Path("/tmp/x"))


def _tree():
    return SimpleNamespace(repo=Path("/tmp/repo"))


def _patch(monkeypatch, *, commits=True, green=False):
    monkeypatch.setattr(sup.wt_mod, "commits_beyond_base", lambda *a: commits)
    monkeypatch.setattr(sup, "_branch_head", lambda *a: HEAD)
    state = "green" if green else "unknown"
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: (state, HEAD, ""))


def _client(row):
    client = MagicMock(spec=Graphban)
    client.allowed = frozenset({"update_item", "get_item_details", "release_item"})
    client.call = MagicMock(side_effect=lambda tool, **kw: row if tool == "get_item_details" else {})
    return client


def _waiting_row(*, reported_at_head=False):
    evidence = [
        {"kind": "attestation", "commit": OLD,
         "predicates": [{"name": "suite_green", "passed": False}]},
        {"kind": "note", "detail": f"gbfleet: committed {HEAD} on `gb/x` by GRPH-A1"},
    ]
    if reported_at_head:
        evidence.append({"kind": "attestation", "commit": HEAD,
                         "predicates": [{"name": "suite_green", "passed": False}]})
    return {"claimed_by": "GRPH-A1", "claimed_at": time.time(), "head_commit": OLD,
            "evidence": evidence}


def _calls(client, tool):
    return [c.kwargs for c in client.call.call_args_list if c.args[0] == tool]


def test_waiting_on_the_pushed_head_skips_release(monkeypatch):
    _patch(monkeypatch, green=False)
    client = _client(_waiting_row())
    child = _child(["GRPH-1"])
    moved = sup._exit_to_review(sup.Wave(), child, _tree(), client)
    sup._release_held_items(sup.Wave(), child, client, skip=moved)
    assert moved == {"GRPH-1"}
    assert _calls(client, "update_item") == []
    assert _calls(client, "release_item") == []


def test_red_at_the_new_head_still_releases(monkeypatch):
    _patch(monkeypatch, green=False)
    client = _client(_waiting_row(reported_at_head=True))
    child = _child(["GRPH-1"])
    moved = sup._exit_to_review(sup.Wave(), child, _tree(), client)
    sup._release_held_items(sup.Wave(), child, client, skip=moved)
    assert moved == set()
    assert _calls(client, "update_item") == []
    assert [c["id"] for c in _calls(client, "release_item")] == ["GRPH-1"]


class _Planner:
    def __init__(self, row):
        self.row = row

    def call(self, tool, **_kw):
        assert tool == "get_item_details"
        return self.row


def test_a_seed_waiting_on_its_own_head_is_not_spawned():
    row = _waiting_row()
    assert until_mod.seed_awaits_own_ci(_Planner(row), "GRPH-1") is True
    assert until_mod.seed_awaits_own_ci(_Planner(_waiting_row(reported_at_head=True)), "GRPH-1") is False
    fresh = {"head_commit": "", "claimed_by": "GRPH-A1", "claimed_at": time.time(),
             "evidence": [
                 {"kind": "note", "detail": f"gbfleet: committed {HEAD} on `gb/x` by GRPH-A1"}]}
    assert until_mod.seed_awaits_own_ci(_Planner(fresh), "GRPH-1") is False
    gone = _waiting_row()
    gone["claimed_by"] = ""
    assert until_mod.seed_awaits_own_ci(_Planner(gone), "GRPH-1") is False
    stale = _waiting_row()
    stale["claimed_at"] = time.time() - 3600
    assert until_mod.seed_awaits_own_ci(_Planner(stale), "GRPH-1") is False
