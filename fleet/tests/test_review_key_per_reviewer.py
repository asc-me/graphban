"""GRPH-3503: a drain's reviewer holds its own review-seat key, not the builders' key.

Sabotage: make `_review_keyed` return the seat unchanged and the reviewer launches on the
drain's key; the first test fails.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from gbfleet import until
from gbfleet.client import Graphban, ObservationRefused
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

ITEM = "GRPH-3503"
ROW = {"id": ITEM, "status": "review", "claimed_by": "GRPH-A1", "built_by": "GRPH-A1",
       "review_claimed_by": "", "branch": "gb/line-1", "evidence": []}
SEAT = Seat(code="c", server_url="http://gb.invalid", api_key=KEY, review_only=True)


class _Planner:
    def __init__(self, key="REVIEW-KEY", raises=None):
        self.key, self.raises, self.asked = key, raises, []

    def mint_review_seat_key(self, **kw):
        self.asked.append(kw)
        if self.raises:
            raise self.raises
        return self.key


def test_the_reviewer_gets_a_key_bound_to_its_seat_and_item_that_is_not_the_drains():
    planner = _Planner()
    got = until._review_keyed(SEAT, {"seat_id": "s1"}, planner, {"id": ITEM}, "w")
    assert got.api_key == "REVIEW-KEY" != SEAT.api_key
    assert planner.asked[0]["seat"] == "s1" and planner.asked[0]["item"] == ITEM


def test_a_server_that_cannot_mint_one_leaves_the_seat_on_the_drains_key():
    refused = ObservationRefused("no")
    assert until._review_keyed(SEAT, {"seat_id": "s1"}, _Planner(raises=refused),
                               {"id": ITEM}, "w") == SEAT
    assert until._review_keyed(SEAT, {}, _Planner(), {"id": ITEM}, "w") == SEAT
    assert until._review_keyed(SEAT, {"seat_id": "s1"}, object(), {"id": ITEM}, "w") == SEAT


def test_a_drain_mints_a_review_key_for_the_reviewer_it_starts(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    asked: list[dict] = []

    def mint(self, **kw):
        asked.append(kw)
        return "REVIEW-KEY"

    monkeypatch.setattr(Graphban, "mint_review_seat_key", mint)
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=[dict(ROW)])
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=6))
    assert asked and asked[0]["seat"] == "s1" and asked[0]["item"] == ITEM, asked
    assert replace(SEAT, api_key="REVIEW-KEY").api_key != KEY
