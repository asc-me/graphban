"""GRPH-2499: a review row no seat on this credential may take starts no further reviewer.

GRPH-2408 was built by an agent with no seat on the shared line credential. The drain
started eight reviewers for it in one pass; each redeemed a review-only seat on that same
credential, called `claim_review` once, was refused as not independent of the builder, and
exited. The drain then stopped the item with a no-progress blocker that said "the children
were told: nothing the supervisor could read".

The server now says so on the row (`get_item_details.review_refused`). The drain reads it
before it starts a reviewer, re-reads it after a reviewer exits holding nothing, records
`review_refused: <id>: not independent of <author>` in the pass, and quotes it in the
no-progress blocker.

Sabotage:
- `review_refusal` ignores `review_refused`: a second review-only seat is minted.
- `forget_review_reads` does nothing: the memoised empty read lets a second seat start.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import drain_outcome, until
from gbfleet.supervisor import Limits, Wave
from gbfleet.until import run
from gbfleet.until_notices import _pass_refusals

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

ITEM = "GRPH-2408"
AUTHOR = "GRPH-A54808"
REFUSED = f"not independent of {AUTHOR}"
LINE = f"review_refused: {ITEM}: {REFUSED}"
ROW = {"id": ITEM, "status": "review", "claimed_by": AUTHOR, "built_by": AUTHOR,
       "review_claimed_by": "", "branch": "gb/line-1", "evidence": []}


@pytest.fixture(autouse=True)
def _fresh_repeats():
    until._refusals_said.clear()
    until._stale_holds.clear()
    until._contention.clear()
    yield
    until._refusals_said.clear()
    until._stale_holds.clear()
    until._contention.clear()


class _RefusedAfterAClaim(dict):
    """`item_details` for the fake server: the row reads as reviewable until a review-only
    seat has been minted for it, then carries the server's refusal. That is the first
    reviewer's `claim_review` being refused, as the drain can read it."""

    def __init__(self, minted: list[dict]):
        super().__init__({ITEM: {}})     # non-empty: the fake reads `item_details or {}`
        self.minted = minted

    def get(self, key, default=None):
        if key != ITEM:
            return default
        details = {"status": "review", "review_claimed_by": "", "blocker": "",
                   "built_by": AUTHOR}
        if any(m.get("review_only") for m in self.minted):
            details["review_refused"] = REFUSED
        return details


def test_one_refused_claim_starts_no_second_reviewer_for_that_item(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """THE REGRESSION. One reviewer is started, its claim is refused as not independent,
    and the drain starts no other reviewer for the row. The refusal is a named wait."""
    workspace = tmp_path / "ws"
    minted: list[dict] = []
    planner, supervisor = _clients(
        workspace, review=[dict(ROW)], item_details=_RefusedAfterAClaim(minted),
        minted_args=minted,
    )
    result = run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=4,
        limits=Limits(max_workers=1, max_children=6),
    )
    seats = [m for m in minted if m.get("review_only")]
    assert len(seats) == 1, minted
    assert until.withheld_line(ITEM, LINE) in (result.waits or []), result.waits


def test_a_row_refused_before_any_claim_starts_no_reviewer(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    workspace = tmp_path / "ws"
    minted: list[dict] = []
    details = {ITEM: {"status": "review", "review_claimed_by": "", "blocker": "",
                      "review_refused": REFUSED}}
    planner, supervisor = _clients(workspace, review=[dict(ROW)], item_details=details,
                                   minted_args=minted)
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=6))
    assert not [m for m in minted if m.get("review_only")], minted


def test_review_refusal_names_the_item_and_the_author():
    details = {"id": ITEM, "status": "review", "review_claimed_by": "",
               "review_refused": REFUSED, "brief": {}}
    assert until.review_refusal(details) == LINE
    # Somebody is reviewing it: not this drain's to read.
    assert until.review_refusal({**details, "review_claimed_by": "GRPH-A3"}) == ""
    assert until.review_refusal({**details, "review_refused": ""}) == ""


def test_the_pass_records_the_refusal_once_without_a_second_prefix():
    row = {"id": ITEM, "status": "review", "review_claimed_by": "", "blocker": "",
           "review_refused": REFUSED, "evidence": []}
    said = _pass_refusals(Wave(), {ITEM: row})
    assert said == [LINE], said


def test_the_no_progress_blocker_quotes_the_refusal():
    """Not "nothing the supervisor could read": the server's refusal, by item and author."""
    row = {"id": ITEM, "status": "review", "review_claimed_by": "", "blocker": "",
           "review_refused": REFUSED, "evidence": []}
    refusals = tuple(_pass_refusals(Wave(), {ITEM: row}))
    record: dict = {}
    event = ""
    for _ in range(drain_outcome.NO_PROGRESS_AFTER):
        facts = drain_outcome.PassFacts(
            spawned=1, before={ITEM: "review"}, after={ITEM: "review"}, items=(ITEM,),
            refusals=refusals)
        record, event = drain_outcome.note_pass(record, facts)
    assert event == "stalled"
    reason = drain_outcome.no_progress_reason(record["stall"])
    assert LINE in reason, reason
    assert "nothing the supervisor could read" not in reason


def test_forget_review_reads_clears_the_memo():
    memo = {ITEM: ("", 1.0)}
    until.forget_review_reads(memo)
    assert memo == {}
