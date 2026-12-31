"""GRPH-3540: failed reviewers are counted per scope, and a row waits only on a reviewer
whose seat can take it."""
from gbfleet.supervisor import Wave
from gbfleet.until import REVIEWER_FAILS
from gbfleet.until_review import (
    _count_reviewer_exit, _review_waits_on_live, _rows_still_reviewable,
)

SCOPE = {"A-1": "P1", "B-1": "P2", "B-2": "P2"}


def _scope(row):
    return SCOPE[row["id"]]


def test_a_reviewer_that_bounced_its_item_is_not_a_failure():
    fails: dict[str, int] = {}
    # It reviewed in P1 and exited holding nothing while a P2 row is unheld.
    _count_reviewer_exit(fails, "P1", reviewed=True, scope_unheld=False, held=False)
    assert fails.get("P1", 0) == 0
    assert fails.get("P2", 0) == 0
    rows = _rows_still_reviewable([{"id": "B-1"}], fails, _scope, REVIEWER_FAILS)
    assert [r["id"] for r in rows] == ["B-1"]


def test_a_reviewer_that_reviewed_resets_even_with_a_row_unheld_in_its_scope():
    fails = {"P1": 2}
    _count_reviewer_exit(fails, "P1", reviewed=True, scope_unheld=True, held=False)
    assert fails["P1"] == 0


def test_failures_in_one_scope_do_not_stop_another_scope():
    fails: dict[str, int] = {}
    for _ in range(REVIEWER_FAILS):
        _count_reviewer_exit(fails, "P1", reviewed=False, scope_unheld=True, held=False)
    rows = [{"id": "A-1"}, {"id": "B-1"}]
    got = _rows_still_reviewable(rows, fails, _scope, REVIEWER_FAILS)
    assert [r["id"] for r in got] == ["B-1"]


def test_three_real_failures_in_a_scope_end_reviewing_for_that_scope():
    fails: dict[str, int] = {}
    for _ in range(REVIEWER_FAILS):
        _count_reviewer_exit(fails, "P2", reviewed=False, scope_unheld=True, held=False)
    assert fails["P2"] == REVIEWER_FAILS
    assert _rows_still_reviewable([{"id": "B-1"}, {"id": "B-2"}], fails, _scope,
                                  REVIEWER_FAILS) == []


def test_an_exit_with_no_unheld_row_in_its_scope_is_not_a_failure():
    fails: dict[str, int] = {}
    _count_reviewer_exit(fails, "P1", reviewed=False, scope_unheld=False, held=False)
    assert fails.get("P1", 0) == 0


class _P:
    pid = 7


class _C:
    held_items: list = []
    ever_held: list = []
    assigned = None
    process = _P()


def test_a_row_does_not_wait_on_a_reviewer_scoped_to_another_prd():
    child = _C()
    scope_of_child = {id(child): "P1"}
    rows = [{"id": "B-1"}]

    def can_take(c, r):
        return scope_of_child[id(c)] == _scope(r)

    assert _review_waits_on_live(Wave(), rows, [child], review_spawned=[child],
                                 can_take=can_take) == []
    # Same scope: still named, as before.
    got = _review_waits_on_live(Wave(), [{"id": "A-1"}], [child], review_spawned=[child],
                                can_take=can_take)
    assert got == ["A-1: review waits on reviewer pid 7 not yet claimed"]
