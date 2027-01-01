"""GRPH-3693: passed CI must not leave a task waiting forever.

Sabotage: drop the `green and not url` branch in `_settle_exited` and the record, open,
and refusal tests fail. Drop the `_record_pr` call in `_open_pr_for_uncovered_head` and
the record and open tests fail on `post_observation`. Drop `_note_handoff_refusal` in
`_hand_exited_to_review` and the last two fail.
"""
from __future__ import annotations

import subprocess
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


def _let_the_opener_run(monkeypatch):
    """Stub the box and forge lookups, leaving the opener and propose intact."""
    monkeypatch.setattr(until_merge, "_forge_remote", lambda _repo: True)
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(wt_mod, "gh_logged_in", lambda _repo: True)
    monkeypatch.setattr(propose, "_existing", lambda repo, branch: ("", ""))
    monkeypatch.setattr(propose, "_existing_any", lambda *args: ({}, ""))
    monkeypatch.setattr(propose, "_listed_checked", lambda *args: ([], ""))
    monkeypatch.setattr(propose, "close_item_prs", MagicMock())


def _review_writes(writes):
    return [kw for _tool, kw in writes if kw.get("status") == "review"]


def test_passed_ci_with_no_recorded_pr_records_the_open_pr_and_moves_to_review(
        monkeypatch, git_repo):
    _let_the_opener_run(monkeypatch)
    already_open = MagicMock(return_value=(URL, ""))
    monkeypatch.setattr(propose, "_existing", already_open)
    create = MagicMock()
    monkeypatch.setattr(propose, "_gh", create)
    planner, writes = _planner(_row())
    exited, _ = _settle(planner, git_repo)
    already_open.assert_called_once_with(git_repo, "gb/x")
    create.assert_not_called()
    planner.post_observation.assert_called_once_with(
        item_id="GRPH-1", kind="pr_opened", branch="gb/x", url=URL)
    review = _review_writes(writes)
    assert len(review) == 1 and review[0]["evidence"][0]["url"] == URL
    assert "GRPH-1" not in exited


@pytest.mark.parametrize("default", ["main", "develop"])
def test_passed_ci_with_no_open_pr_opens_one_and_moves_to_review(monkeypatch, git_repo, default):
    opened = "https://github.com/o/r/pull/88"
    for branch in ("main", "develop"):
        subprocess.run(["git", "update-ref", f"refs/remotes/origin/{branch}", "HEAD"],
                       cwd=git_repo, check=True)
    subprocess.run(["git", "symbolic-ref", "refs/remotes/origin/HEAD",
                    f"refs/remotes/origin/{default}"], cwd=git_repo, check=True)

    def gh(repo, *args):
        assert args[:2] == ("pr", "create")
        assert args[args.index("--head") + 1] == "gb/x"
        assert args[args.index("--base") + 1] == default
        return subprocess.CompletedProcess(args, 0, opened, "")

    _let_the_opener_run(monkeypatch)
    monkeypatch.setattr(propose, "_gh", gh)
    planner, writes = _planner(_row())
    exited, _ = _settle(planner, git_repo)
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
