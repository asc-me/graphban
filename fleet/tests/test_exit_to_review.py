"""A child that exits with a committed, CI-green branch leaves its item in review (GRPH-1391).

Sabotage: make `_exit_to_review` ignore the rollup and the red/absent-CI tests fail; drop the
`skip=` at the `_release_held_items` call and the green test sees the item released as well.
"""
from __future__ import annotations

from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gbfleet import supervisor as sup
from gbfleet.client import Graphban
from gbfleet.seat import (
    BOUND_INSTRUCTION, BOUND_ONLY_INSTRUCTION, CI_RECEIPT, INSTRUCTION, Seat, instruction_for,
)


def _child(items):
    return SimpleNamespace(held_items=list(items), agent_id="GRPH-A1", branch="gb/x",
                           base="abc", worktree=Path("/tmp/x"))


def _client(allowed=("update_item", "get_item_details", "release_item")):
    client = MagicMock(spec=Graphban)
    client.allowed = frozenset(allowed)
    client.call = MagicMock(side_effect=lambda tool, **kw: (
        {"claimed_by": "GRPH-A1"} if tool == "get_item_details" else {}))
    return client


def _calls(client, tool):
    return [c.kwargs for c in client.call.call_args_list if c.args[0] == tool]


def _patch(monkeypatch, *, commits=True, green=True):
    monkeypatch.setattr(sup.wt_mod, "commits_beyond_base", lambda *a: commits)
    monkeypatch.setattr(sup, "_branch_head", lambda *a: "deadbeefcafe1234")
    state = "green" if green else "unknown"
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: (state, "deadbeefcafe1234", ""))


def _tree():
    return SimpleNamespace(repo=Path("/tmp/repo"))


def test_committed_ci_green_branch_goes_to_review_not_next(monkeypatch):
    _patch(monkeypatch)
    wave, client, child = sup.Wave(), _client(), _child(["GRPH-1"])
    moved = sup._exit_to_review(wave, child, _tree(), client)
    sup._release_held_items(wave, child, client, skip=moved)
    updates = _calls(client, "update_item")
    assert moved == {"GRPH-1"}
    assert updates[0]["status"] == "review"
    assert "CI green" in updates[0]["evidence"][0]["detail"]
    assert _calls(client, "release_item") == []


def test_red_or_absent_ci_still_releases(monkeypatch):
    _patch(monkeypatch, green=False)
    wave, client, child = sup.Wave(), _client(), _child(["GRPH-1"])
    moved = sup._exit_to_review(wave, child, _tree(), client)
    sup._release_held_items(wave, child, client, skip=moved)
    assert moved == set()
    assert _calls(client, "update_item") == []
    assert [c["id"] for c in _calls(client, "release_item")] == ["GRPH-1"]


def test_no_commits_beyond_base_still_releases(monkeypatch):
    _patch(monkeypatch, commits=False)
    client = _client()
    assert sup._exit_to_review(sup.Wave(), _child(["GRPH-1"]), _tree(), client) == set()
    assert _calls(client, "update_item") == []


def test_brief_says_ci_is_the_full_suite_receipt():
    assert "CI is the full-suite receipt" in CI_RECEIPT
    for tmpl in (INSTRUCTION, BOUND_INSTRUCTION, BOUND_ONLY_INSTRUCTION):
        assert CI_RECEIPT in tmpl


#: Every seat that builds, with the longest its rendered text may be. GRPH-2906: there was no
#: length test before this one. The bounds are the sizes measured when the output paragraph
#: (about 370 characters) was added, rounded up, so that later growth is a decision.
#: GRPH-2903 raised each by 300 for the PREREVIEW paragraph. GRPH-3208 raised each by 100
#: (batch, which carries the paragraph twice, by 200) for naming the declared checks it runs.
#: GRPH-3781 raised each by 100 for the 84-character TMPDIR instruction, once per seat.
_BUILDER_SEATS = {
    "unbound": ({}, 4400),
    "bound": ({"item": "GRPH-1"}, 4800),
    "bound_only": ({"item": "GRPH-1", "bound_only": True}, 4700),
    "batch": ({"item": "GRPH-1",
               "batch": (("GRPH-1", "WORKER-AAAAAA"), ("GRPH-2", "WORKER-BBBBBB"))}, 6900),
}


@pytest.mark.parametrize("kind", sorted(_BUILDER_SEATS))
def test_every_builder_seat_is_told_to_keep_output_small(kind):
    kwargs, bound = _BUILDER_SEATS[kind]
    seat = Seat(code="WORKER-AAAAAA", server_url="u", api_key="k", **kwargs)
    text = instruction_for(seat, Path("/w"), "b")
    for said in ("`-q --tb=short`", "keep only the failure summary", "`tail -n 30`",
                 "rerun only the failing node ids", "`git log` with `-n`", "`git diff --stat`",
                 "by line range"):
        assert said in text, said
    # A Windows path renders one character longer (`'\\\\w'`), so a text exactly at its bound
    # passed here and failed only the windows-fleet job (GRPH-2839).
    longest = max(len(text), len(instruction_for(seat, PureWindowsPath("/w"), "b")))
    assert longest <= bound, longest
