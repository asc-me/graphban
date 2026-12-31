"""GRPH-3581: a builder that exits before CI answers does not get a second builder.

The server half (the claim outlives the lease) is `backend/tests/test_exit_before_ci_claim.py`.

Sabotage: drop the `_wait_for_ci` call in `_exit_to_review` — the reap releases the item and
the first test fails. Drop `_adopt_ci_waits` in `_loop` — a restarted drain never moves the
green item to review.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import gbfleet.supervisor as sup
from gbfleet import until_merge
from gbfleet.client import Graphban
from gbfleet.until import run

from tests.test_merge_after_sign_off import _server
from tests.test_supervisor import _factory

HEAD = "deadbeefcafe1234"
MIGRATION = "backend/alembic/versions/x.py"
URL = "https://github.com/o/r/pull/4418"


def _note(head: str, until: int, holder: str = "GRPH-A1") -> dict:
    return {"kind": "note", "detail": f"{sup.CI_WAIT_MARKER}{head} until {until}, held by "
                                      f"{holder}; its child exited"}


def _ci(commit: str, passed: bool, detail: str = "") -> dict:
    return {"kind": "attestation", "commit": commit,
            "predicates": [{"name": "suite_green", "passed": passed, "detail": detail}]}


def _reap(monkeypatch, row: dict, *, salvaged: bool = False):
    monkeypatch.setattr(sup.wt_mod, "commits_beyond_base", lambda *a: True)
    monkeypatch.setattr(sup, "_branch_head", lambda *a: HEAD)
    monkeypatch.setattr(sup.propose_mod, "ci_green", lambda *a: False)
    monkeypatch.setattr(sup, "block_unfinished", lambda *a: "")
    client = MagicMock(spec=Graphban)
    client.allowed = frozenset({"update_item", "get_item_details", "release_item"})
    client.call = MagicMock(side_effect=lambda tool, **kw: (
        row if tool == "get_item_details" else {}))
    child = SimpleNamespace(held_items=["GRPH-1"], agent_id="GRPH-A1", branch="gb/x",
                            base="abc", worktree=Path("/tmp/x"))
    wave = sup.Wave()
    skip = sup._exit_to_review(wave, child, SimpleNamespace(repo=Path("/tmp/r")), client,
                               salvaged=salvaged)
    sup._release_held_items(wave, child, client, skip=skip)
    return {t: [c.kwargs for c in client.call.call_args_list if c.args[0] == t]
            for t in ("update_item", "release_item")}


def _row(**over) -> dict:
    return {"id": "GRPH-1", "status": "in_progress", "claimed_by": "GRPH-A1",
            "touchpoints": [MIGRATION], "evidence": [], **over}


def test_a_builder_that_exits_before_ci_keeps_its_item_and_says_so_once(monkeypatch):
    seen: list = []
    monkeypatch.setattr(sup.observe, "emit", lambda event, **kw: seen.append((event, kw)))

    calls = _reap(monkeypatch, _row())

    assert calls["release_item"] == []
    note = calls["update_item"][0]["evidence"][0]["detail"]
    wait = sup.ci_wait({"evidence": [{"kind": "note", "detail": note}]})
    assert wait["head"] == HEAD and wait["holder"] == "GRPH-A1"
    assert wait["until"] > time.time() + sup.CI_WAIT_LIMIT_S - 60
    waits = [kw for event, kw in seen if event == "ci_wait"]
    assert [(w["item"], w["commit"]) for w in waits] == [("GRPH-1", HEAD)]


def test_no_ci_to_wait_for_or_unfinished_work_is_released_as_before(monkeypatch):
    assert _reap(monkeypatch, _row(touchpoints=["a.py"]))["release_item"]
    assert _reap(monkeypatch, _row(), salvaged=True)["release_item"]


def test_the_wait_follows_a_later_push_but_not_the_cut_from_base():
    row = {"evidence": [{"kind": "note", "detail": "gbfleet: branch cut from 1111111 (`x`)"},
                        _note("aaaaaaa", 5),
                        {"kind": "note", "detail": "gbfleet: head is bbbbbbb"},
                        {"kind": "note", "detail": "gbfleet: head is 1111111"}]}
    assert sup.ci_wait(row)["head"] == "bbbbbbb"


def _settle(row: dict, monkeypatch, tip: str = HEAD):
    monkeypatch.setattr(until_merge, "_tip", lambda *a: tip)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("none", "", ""))
    calls: list = []
    planner = MagicMock(spec=Graphban)
    planner.call = MagicMock(side_effect=lambda tool, **kw: (
        calls.append((tool, kw)) or (row if tool == "get_item_details" else {})))
    exited = {"GRPH-1": {"child": "c", "branch": "gb/x"}}
    lines, pending = until_merge._settle_exited(planner, exited, sup.Wave(), Path("/tmp/r"),
                                                "GRPH-P1")
    return exited, lines, pending, [c for c in calls if c[0] != "get_item_details"]


def test_red_ci_offers_the_item_again_with_the_failing_jobs(monkeypatch):
    row = _row(evidence=[_note(HEAD, int(time.time()) + 600),
                         _ci(HEAD, False, "failed: postgres shard 2")])
    exited, _, _, writes = _settle(row, monkeypatch)
    assert exited == {}
    tool, args = writes[0]
    assert tool == "release_item" and args["agent_id"] == "GRPH-A1"
    assert "postgres shard 2" in args["reason"]


def test_sweep_first_red_is_still_named(monkeypatch):
    """The claim is already `next` when the drain settles. The job is still written."""
    row = _row(status="next", claimed_by=None, bounce_reason="",
               evidence=[_note(HEAD, int(time.time()) + 600),
                         _ci(HEAD, False, "failed: postgres shard 2")])
    exited, lines, _, writes = _settle(row, monkeypatch)
    assert exited == {}
    assert writes and writes[0][0] == "update_item"
    assert "postgres shard 2" in writes[0][1]["evidence"][0]["detail"]
    assert "postgres shard 2" in lines[0]


def test_sweep_first_timeout_is_still_named(monkeypatch):
    row = _row(status="next", claimed_by=None, bounce_reason="",
               evidence=[_note(HEAD, int(time.time()) - 1)])
    exited, lines, _, writes = _settle(row, monkeypatch)
    assert exited == {} and writes and writes[0][0] == "update_item"
    detail = writes[0][1]["evidence"][0]["detail"]
    assert "passed its limit" in detail and "waiting on CI" in detail
    assert "passed its limit" in lines[0]


def test_sweep_first_keeps_a_reason_already_recorded(monkeypatch):
    row = _row(status="next", claimed_by=None,
               bounce_reason="gbfleet: CI red: suite_green failed at deadbeefcafe: "
                             "failed: postgres shard 2",
               evidence=[_note(HEAD, int(time.time()) + 600),
                         _ci(HEAD, False, "failed: postgres shard 2")])
    exited, _, _, writes = _settle(row, monkeypatch)
    assert exited == {} and writes == []


def test_a_row_already_in_review_is_not_offered_again(monkeypatch):
    row = _row(status="review", evidence=[_note(HEAD, int(time.time()) + 600),
                                          _ci(HEAD, False, "failed: postgres shard 2")])
    exited, _, _, writes = _settle(row, monkeypatch)
    assert exited == {} and writes == []


def test_a_head_ci_never_reports_is_named_and_offered_after_the_limit(monkeypatch):
    open_row = _row(evidence=[_note(HEAD, int(time.time()) + 600)])
    exited, lines, pending, writes = _settle(open_row, monkeypatch)
    assert exited and pending and writes == [] and "waits on CI" in lines[0]

    over = _row(evidence=[_note(HEAD, int(time.time()) - 1)])
    exited, lines, _, writes = _settle(over, monkeypatch)
    assert exited == {} and writes[0][0] == "release_item"
    assert "waiting on CI" in lines[0]


def test_a_restarted_drain_waits_then_moves_the_green_item_without_a_second_builder(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    subprocess.run(["git", "branch", "gb/line-407"], cwd=git_repo, check=True)
    head = subprocess.run(["git", "rev-parse", "gb/line-407"], cwd=git_repo, check=True,
                          capture_output=True, text=True).stdout.strip()
    items = {"GRPH-1": _row(branch="gb/line-407", evidence=[
        {"kind": "url", "url": URL, "detail": "draft PR"},
        _note(head, int(time.time()) + 3600)])}
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("none", "", ""))
    polls = {"n": 0}

    def sleep(_poll):
        polls["n"] += 1
        assert polls["n"] < 50, "the drain never settled the green item"
        if polls["n"] == 3:  # CI answers long after the builder is gone
            items["GRPH-1"]["evidence"].append(_ci(head, True))

    calls: list = []
    workspace = tmp_path / "ws"
    planner, supervisor = _server(workspace, items=items, calls=calls)
    # The shared mock lists no `in_progress` rows; answer that one read from the ledger.
    real = planner.call
    monkeypatch.setattr(planner, "call", lambda tool, **kw: (
        {"results": [r for r in items.values() if r["status"] == "in_progress"]}
        if tool == "search_items" and kw.get("status") == "in_progress" else real(tool, **kw)))

    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key="k",
        server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
        poll=0, sleep=sleep, empty_ticks=1)

    assert polls["n"] >= 3, "it did not wait for CI"
    moved = [a for t, a in calls if t == "update_item" and a.get("status") == "review"]
    assert moved and head[:12] in moved[0]["evidence"][0]["detail"]
    assert not [t for t, _ in calls if t in ("delegate", "release_item")]
