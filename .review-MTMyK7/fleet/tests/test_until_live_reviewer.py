"""GRPH-2564: `until` does not spawn a reviewer for a row a live child of its own is reviewing.

Seen on drain gbc-p30: each pass spawned a new review-only child while the previous reviewer
was still reading, because the server's hold had lapsed at 600s and the row read as unheld.
The new child took the claim, and the first one's sign_off was refused after a whole review.
`review_items` is the roster's CURRENT reading and drops a lapsed hold, so the rows a live
child has held are remembered for as long as it runs.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from gbfleet import until as until_mod
from gbfleet.supervisor import Limits
from gbfleet.until import _unreviewed_rows, run

from tests.test_until import KEY, _clients, _factory


class _Proc:
    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


def _child(aid: str, *reviewing: str, exited: bool = False):
    return SimpleNamespace(agent_id=aid, review_items=list(reviewing), held_items=[],
                           process=_Proc(0 if exited else None))


def _row(rid: str, holder: str = "") -> dict:
    return {"id": rid, "status": "review", "review_claimed_by": holder}


def test_a_row_a_live_child_is_reviewing_gets_no_second_reviewer():
    seen: dict = {}
    reviewer = _child("A1", "GRPH-9")
    got = _unreviewed_rows([_row("GRPH-9"), _row("GRPH-10")], [reviewer], seen)
    assert [r["id"] for r in got] == ["GRPH-10"]


def test_the_row_stays_ours_after_the_roster_stops_listing_the_hold():
    """THE DEFECT. The server lapsed the hold, the roster dropped it, the row read unheld —
    and the child was still reading. Sabotage: drop the remembered set (use only the current
    `review_items`) and GRPH-9 is offered to a second reviewer here."""
    seen: dict = {}
    reviewer = _child("A1", "GRPH-9")
    _unreviewed_rows([_row("GRPH-9")], [reviewer], seen)
    reviewer.review_items = []  # the roster's next reading: the lapsed hold is gone
    assert _unreviewed_rows([_row("GRPH-9")], [reviewer], seen) == []


def test_a_child_that_exited_lets_its_rows_go():
    """A dead reviewer must not strand its rows for the rest of the run."""
    seen: dict = {}
    reviewer = _child("A1", "GRPH-9")
    _unreviewed_rows([_row("GRPH-9")], [reviewer], seen)
    reviewer.process = _Proc(0)
    reviewer.review_items = []
    assert [r["id"] for r in _unreviewed_rows([_row("GRPH-9")], [reviewer], seen)] == ["GRPH-9"]
    assert _unreviewed_rows([_row("GRPH-9")], [], seen) == [_row("GRPH-9")]
    assert seen == {}


def test_a_server_hold_still_keeps_a_row_out():
    assert _unreviewed_rows([_row("GRPH-9", holder="GRPH-A7")], [], {}) == []


def test_the_review_spawn_reads_unreviewed_rows(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch
):
    """The wiring: the review branch of `run` decides which rows can spawn a reviewer through
    `_unreviewed_rows`, with the live children. Sabotage: go back to `not review_held(r)`
    there and this spy is never called with a row."""
    calls: list[int] = []
    real = until_mod._unreviewed_rows

    def spy(rows, live, seen):
        calls.append(len(rows))
        return real(rows, live, seen)

    monkeypatch.setattr(until_mod, "_unreviewed_rows", spy)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace,
        review=[{"id": "GRPH-9", "status": "review", "claimed_by": "GRPH-A1",
                 "review_claimed_by": ""}],
    )
    run(
        git_repo, _factory(scripts, "works_then_waits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert any(n >= 1 for n in calls), "the review spawn never consulted _unreviewed_rows"
