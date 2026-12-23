"""A server restart during the review read is not the spawn cap (GRPH-2759).

`search_items` answering HTTP 502, or refusing the connection, with no child live
used to exit `cap`. That reason is what the no-progress counter counts as a pass
(GRPH-2428), so a restart read as the run having spent its child slots. The drain
record and the roster already exit `server_unreachable` / `roster_unreadable`
(`test_until_drain_record.py`, `test_until.py`). This pins the review read the
same way: the reason, the detail, and that the counter does not move.

Sabotage: raise `CapError("cap", ...)` again for this branch. The reason assertion
goes red, and a run that already seated a child writes a no-progress count.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.client import ServerUnreachable
from gbfleet.supervisor import Limits
from gbfleet.until import no_progress_path, no_progress_record, run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

_DOWN = "http://ubuntu-srv:8080/api/mcp: HTTP 502"


def _down_on_search(planner, *, after_review_reads: int = 0):
    """`search_items` raises once `after_review_reads` review listings have succeeded.

    Zero fails the first review listing, which is the restart before anything is
    seated. A later failure is a restart after a child has already been seated.
    Other tools keep working, so a status read is not what stops the count.
    """
    real = planner.call
    seen = {"review": 0}

    def call(tool, /, **kwargs):
        if tool == "search_items" and kwargs.get("status") == "review":
            seen["review"] += 1
            if seen["review"] > after_review_reads:
                raise ServerUnreachable(_DOWN, tool="search_items")
        elif tool == "search_items" and after_review_reads == 0:
            raise ServerUnreachable(_DOWN, tool="search_items")
        return real(tool, **kwargs)

    planner.call = call
    return seen


def _run(git_repo, scripts, state, workspace, planner, supervisor, *, child="exits_immediately"):
    sleeps: list[float] = []

    def sleep(_seconds):
        sleeps.append(1)
        if len(sleeps) > 40:
            raise AssertionError("until kept polling an unreachable search_items")

    result = run(
        git_repo, _factory(scripts, child),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=sleep, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=4),
    )
    return result, sleeps


def test_a_search_items_outage_with_nothing_live_is_not_the_spawn_cap(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """The restart shape: `search_items` is unreachable before any child starts.

    Control: `test_max_children_is_the_total_for_the_wave` still exits `cap` once
    spawned equals the cap.

    Sabotage: put `CapError("cap", ...)` back on this branch. `reason` goes red.
    """
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=0)
    _down_on_search(planner)
    result, sleeps = _run(git_repo, scripts, state, workspace, planner, supervisor)
    assert result.spawned == 0 and result.minted == 0
    assert result.reason == "server_unreachable", result.as_json()
    assert result.reason != "cap"
    assert result.exit == 1 and result.ok is False
    assert "search_items" in result.detail
    assert "HTTP 502" in result.detail
    assert "waited for" not in result.detail
    assert sleeps == []
    path = no_progress_path(git_repo, state)
    assert no_progress_record(path) == {}
    assert not path.exists()


def test_a_search_items_outage_after_a_child_exited_is_not_a_no_progress_pass(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Nothing is live, but a child was seated and has exited. Counting this exit
    the way a `cap` is counted writes a no-progress pass for that child.

    Sabotage: exit `cap` again. The record at `no-progress.all.json` gains a count,
    and `reason` is `cap`.
    """
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, workers=0)
    _down_on_search(planner, after_review_reads=1)
    result, _sleeps = _run(git_repo, scripts, state, workspace, planner, supervisor)
    assert result.spawned >= 1, result.as_json()
    assert result.reason == "server_unreachable", result.as_json()
    assert result.reason != "cap"
    assert result.exit == 1 and result.ok is False
    assert "search_items" in result.detail and "HTTP 502" in result.detail
    assert "waited for" not in result.detail
    path = no_progress_path(git_repo, state)
    assert no_progress_record(path) == {}
    assert not path.exists()
