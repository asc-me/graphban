"""GRPH-3652. An item with no PRD and no line is reviewed even while a drain-covered item is
also in review: its reviewer's seat is limited to that one item by a bound key."""
from __future__ import annotations

import pytest

from gbfleet import watcher
from gbfleet.client import ObservationRefused, ProtocolError, ToolFailed


class _View:
    def __init__(self, rows, scopes):
        self.rows, self.scopes = rows, set(scopes)

    def reviews(self):
        return self.rows

    def drain_scopes(self):
        return self.scopes


class _Key:
    cannot = ""

    def __init__(self):
        self.asked = []

    def __call__(self, row, code, *, label=""):
        self.asked.append(row["id"])
        return f"KEY-{row['id']}"


def _row(iid, **kw):
    return {"id": iid, "prd_id": "GRPH-P160", "built_by": "A", "builder_vendor": "xai",
            "builder_model": "", **kw}


def _cycle(tmp_path, key):
    plain, bound, logs = [], [], []
    got = watcher.review_cycle(
        _View([_row("GRPH-3461"), _row("GRPH-3550", prd_id=None, line_id=None)],
              ["GRPH-P160"]),
        adapter="claude", model="sonnet", directory=tmp_path,
        mint=lambda row: f"SEAT-{row['id']}", start=lambda i, c: plain.append(i),
        start_bound=lambda i, c, k: bound.append((i, c, k)), seat_key=key, log=logs.append)
    return got, plain, bound, logs


def test_the_unowned_item_is_started_on_a_key_limited_to_it(tmp_path):
    key = _Key()
    got, plain, bound, logs = _cycle(tmp_path, key)
    assert got == ["GRPH-3550"] and plain == []
    assert bound == [("GRPH-3550", "SEAT-GRPH-3550", "KEY-GRPH-3550")]
    assert key.asked == ["GRPH-3550"]  # the key is for it alone, never the drained item
    assert not any("could also claim" in x for x in logs)


def test_the_drained_item_is_still_skipped_with_the_same_reason(tmp_path):
    _got, _plain, bound, logs = _cycle(tmp_path, _Key())
    assert all(b[0] != "GRPH-3461" for b in bound)
    assert any("GRPH-3461 skipped: PRD GRPH-P160 has a live drain, which starts its own "
               "reviewers" in x for x in logs)


def test_no_key_means_the_unowned_item_waits_and_says_why(tmp_path):
    class Refusing(_Key):
        def __call__(self, row, code, *, label=""):
            raise ObservationRefused("nope", status=422)

    got, _plain, bound, logs = _cycle(tmp_path, Refusing())
    assert got == [] and bound == []
    assert any("GRPH-3550 skipped: no key limited to this item" in x for x in logs)


REFUSED = "GRPH-3550 skipped: the server refused a seat"


class _Limited:
    """GRPH-3691. A watcher on a key limited to PRD GRPH-P160. GRPH-3550 has no PRD or line
    and is first in the list; GRPH-3461 is the key's own PRD. `refusal` is what minting a
    seat for GRPH-3550 raises, None once the key may review it. Every cycle records into the
    same lists, which are the ones `review_cycle` is handed."""

    def __init__(self, tmp_path, refusal, alone=False):
        self.tmp_path, self.refusal = tmp_path, refusal
        #: `alone`: GRPH-3550 is the only task in review, so a refused cycle starts nothing.
        self.rows = [_row("GRPH-3550", prd_id=None, line_id=None)]
        self.rows += [] if alone else [_row("GRPH-3461")]
        self.asked, self.started, self.logs = [], [], []

    def mint(self, row):
        self.asked.append(row["id"])
        if row["id"] == "GRPH-3550" and self.refusal is not None:
            raise self.refusal
        return f"SEAT-{row['id']}"

    def cycle(self):
        return watcher.review_cycle(
            _View(self.rows, []),
            adapter="claude", model="sonnet", directory=self.tmp_path, mint=self.mint,
            start=lambda i, c: self.started.append(i),
            start_bound=lambda i, c, k: self.started.append(i),
            seat_key=None, log=self.logs.append)

    def said(self):
        return [x for x in self.logs if REFUSED in x]


def _forbidden(why="a key limited to PRD GRPH-P160 cannot mint a seat outside it"):
    return ToolFailed("mint_enrolment", "forbidden", why)


def test_a_refused_seat_skips_that_task_and_the_next_is_reviewed(tmp_path):
    fleet = _Limited(tmp_path, _forbidden())
    assert fleet.cycle() == ["GRPH-3461"]
    assert fleet.asked == ["GRPH-3550", "GRPH-3461"] and fleet.started == ["GRPH-3461"]
    assert len(fleet.said()) == 1
    assert "a key limited to PRD GRPH-P160 cannot mint a seat outside it" in fleet.said()[0]
    assert any("skipped 1, started 1" in x for x in fleet.logs)


def test_an_unreachable_server_still_ends_the_cycle_and_starts_nothing(tmp_path):
    fleet = _Limited(tmp_path, ProtocolError("unreachable"))
    with pytest.raises(ProtocolError, match="unreachable"):
        fleet.cycle()
    # The lists are the ones the cycle was handed: nothing started, and the task after the
    # failure was never asked for.
    assert fleet.started == [] and fleet.asked == ["GRPH-3550"]
    assert fleet.said() == []


def test_a_refused_task_is_asked_for_again_and_a_changed_key_is_noticed(tmp_path):
    fleet = _Limited(tmp_path, _forbidden())
    assert fleet.cycle() == ["GRPH-3461"]
    assert fleet.cycle() != ["GRPH-3550"]
    assert fleet.asked.count("GRPH-3550") == 2  # no backoff: every cycle asks the server
    fleet.refusal = None  # the key now reaches the task
    assert fleet.cycle() == ["GRPH-3550"]
    assert fleet.asked.count("GRPH-3550") == 3 and fleet.started[-1] == "GRPH-3550"


def test_the_same_refusal_is_logged_once_over_two_cycles(tmp_path):
    fleet = _Limited(tmp_path, _forbidden())
    fleet.cycle()
    fleet.cycle()
    assert fleet.asked.count("GRPH-3550") == 2
    assert len(fleet.said()) == 1  # the second cycle skipped it without repeating the reason
    # Both cycles still count it as skipped on their summary line.
    assert sum("review-ready cycle read 2 review items, skipped" in x
               and "skipped 0" not in x for x in fleet.logs) == 2


def test_a_changed_refusal_is_logged_again(tmp_path):
    fleet = _Limited(tmp_path, _forbidden())
    fleet.cycle()
    fleet.refusal = _forbidden("the key was revoked")
    fleet.cycle()
    fleet.cycle()
    assert len(fleet.said()) == 2 and "the key was revoked" in fleet.said()[1]


def test_refused_twice_then_allowed_alone_in_review_says_the_refusal_once(tmp_path):
    """The reviewer's run: one task with no PRD or line, its seat refused on two cycles and
    given on the third. Nothing else is started, so each refused cycle ends having started
    nothing, and the refusal still has to be remembered from one to the next."""
    fleet = _Limited(tmp_path, _forbidden("no PRD or line"), alone=True)
    assert fleet.cycle() == [] and fleet.cycle() == []
    fleet.refusal = None
    assert fleet.cycle() == ["GRPH-3550"]
    assert fleet.asked == ["GRPH-3550"] * 3 and fleet.started == ["GRPH-3550"]
    assert len(fleet.said()) == 1 and "no PRD or line" in fleet.said()[0]
    assert sum("read 1 review item, skipped 1, started 0" in x for x in fleet.logs) == 2
