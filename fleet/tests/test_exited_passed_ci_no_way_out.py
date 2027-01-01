"""GRPH-3693: passed CI must not leave a task waiting forever.

Sabotage: drop the `green and not url` branch in `_settle_exited` and the record, open,
and refusal tests fail. Drop the `_record_pr` call in `_open_pr_for_uncovered_head` and
the record and open tests fail on `post_observation`. Drop `_note_handoff_refusal` in
`_hand_exited_to_review` and the last two fail.
"""
from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import gbfleet.supervisor as sup
from gbfleet import propose, until_merge, until_review
from gbfleet import worktree as wt_mod
from gbfleet.client import Graphban, ToolFailed
from gbfleet.supervisor import Wave

HEAD = "deadbeefcafe1234"
URL = "https://github.com/o/r/pull/77"
SEEN = {"child": "fake pid 1", "branch": "gb/x"}


def _row(**over) -> dict:
    note = {"kind": "note", "detail": f"{sup.CI_WAIT_MARKER}{HEAD} until {int(time.time()) + 600}, "
                                      "held by GRPH-A1; its child exited"}
    att = {"kind": "attestation", "commit": HEAD,
           "predicates": [{"name": "suite_green", "passed": True, "detail": ""}]}
    return {"id": "GRPH-1", "status": "in_progress", "claimed_by": "GRPH-A1", "branch": "gb/x",
            "evidence": [note, att], **over}


def _planner(row: dict, refuse=None):
    writes: list = []
    planner = MagicMock(spec=Graphban)

    def call(tool, **kw):
        if tool == "get_item_details":
            return row
        writes.append((tool, kw))
        if refuse and kw.get("status") == "review":
            raise ToolFailed("update_item", "refused", refuse)
        return {}

    planner.call = MagicMock(side_effect=call)
    return planner, writes


def _settle(planner, repo: Path | None = None):
    exited = {"GRPH-1": dict(SEEN)}
    lines, _ = until_merge._settle_exited(
        planner, exited, Wave(), repo or Path("/tmp/r"), "GRPH-P")
    return exited, lines


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(until_merge, "_tip", lambda *a: HEAD)
    until_review._HANDOFF_REFUSALS.clear()
    until_merge._PR_FOR_PASSED_LOGGED.clear()


def _opener(monkeypatch, url):
    def fake(repo, row, branch, head, base, planner, logged):
        if url:
            until_merge._stamp_link(row, branch, url)
        return bool(url)
    monkeypatch.setattr(until_merge, "_open_pr_for_uncovered_head", fake)


def _let_the_opener_run(monkeypatch, propose_impl):
    """Stub the box and the forge. `_open_pr_for_uncovered_head` itself still runs."""
    monkeypatch.setattr(until_merge, "_forge_remote", lambda _repo: True)
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(wt_mod, "gh_logged_in", lambda _repo: True)
    monkeypatch.setattr(propose, "propose", propose_impl)


def _review_writes(writes):
    return [kw for _tool, kw in writes if kw.get("status") == "review"]


def test_passed_ci_with_no_recorded_pr_records_the_open_pr_and_moves_to_review(
        monkeypatch, git_repo):
    def already_open(repo, branch, base, *, title, body, head="", items=(), tasks=()):
        already_open.seen.append((branch, head))
        return propose.Proposed(branch=branch, url=URL, skipped=True,
                                reason="already proposed")

    already_open.seen = []
    _let_the_opener_run(monkeypatch, already_open)
    planner, writes = _planner(_row())
    exited, _ = _settle(planner, git_repo)
    assert already_open.seen == [("gb/x", HEAD)]
    planner.post_observation.assert_called_once_with(
        item_id="GRPH-1", kind="pr_opened", branch="gb/x", url=URL)
    review = _review_writes(writes)
    assert len(review) == 1 and review[0]["evidence"][0]["url"] == URL
    assert "GRPH-1" not in exited


def test_passed_ci_with_no_open_pr_opens_one_and_moves_to_review(monkeypatch, git_repo):
    opened = "https://github.com/o/r/pull/88"

    def open_new(repo, branch, base, *, title, body, head="", items=(), tasks=()):
        open_new.seen.append((branch, head, tuple(items)))
        return propose.Proposed(branch=branch, url=opened, ok=True)

    open_new.seen = []
    _let_the_opener_run(monkeypatch, open_new)
    planner, writes = _planner(_row())
    exited, _ = _settle(planner, git_repo)
    assert open_new.seen == [("gb/x", HEAD, ("GRPH-1",))]
    planner.post_observation.assert_called_once_with(
        item_id="GRPH-1", kind="pr_opened", branch="gb/x", url=opened)
    review = _review_writes(writes)
    assert len(review) == 1 and review[0]["evidence"][0]["url"] == opened
    assert "GRPH-1" not in exited


def test_passed_ci_with_no_pr_anywhere_still_waits_when_none_can_be_opened(monkeypatch):
    _opener(monkeypatch, "")
    planner, writes = _planner(_row())
    exited, lines = _settle(planner)
    assert not writes and "GRPH-1" in exited and "waits on CI" in lines[0]


def test_a_refusal_is_written_on_the_task_and_an_hours_repeat_goes_to_a_person(monkeypatch):
    _opener(monkeypatch, URL)
    planner, writes = _planner(_row(), refuse="needs a reviewer note")
    now = [1000.0]
    monkeypatch.setattr(until_review.time, "time", lambda: now[0])
    _settle(planner)
    notes = [kw for t, kw in writes if not kw.get("status")]
    assert "needs a reviewer note" in notes[0]["evidence"][0]["detail"]
    now[0] += 3599
    _settle(planner)
    assert not [kw for t, kw in writes if kw.get("status") == "blocked"]
    now[0] += 2
    _settle(planner)
    blocked = [kw for t, kw in writes if kw.get("status") == "blocked"]
    assert len(blocked) == 1 and "needs a reviewer note" in blocked[0]["blocker"]


def test_one_refusal_that_clears_ends_in_review_with_nobody_asked(monkeypatch):
    _opener(monkeypatch, URL)
    planner, writes = _planner(_row(), refuse="not yet")
    _settle(planner)
    planner2, writes2 = _planner(_row())
    _settle(planner2)
    assert [kw["status"] for t, kw in writes2 if kw.get("status")] == ["review"]
    assert not [kw for t, kw in writes + writes2 if kw.get("status") == "blocked"]
    assert "GRPH-1" not in until_review._HANDOFF_REFUSALS
