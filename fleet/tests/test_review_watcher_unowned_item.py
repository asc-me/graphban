"""GRPH-3652. An item with no PRD and no line is reviewed even while a drain-covered item is
also in review: its reviewer's seat is limited to that one item by a bound key."""
from __future__ import annotations

from gbfleet import watcher
from gbfleet.client import ObservationRefused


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


def _refusing_cycle(tmp_path, refuse):
    from gbfleet.client import ToolFailed
    plain, logs = [], []

    def mint(row):
        if row["id"] == "GRPH-3550":
            raise refuse or ToolFailed("mint_enrolment", "forbidden", "no PRD or line")
        return f"SEAT-{row['id']}"

    got = watcher.review_cycle(
        _View([_row("GRPH-3550", prd_id=None, line_id=None), _row("GRPH-3461")], []),
        adapter="claude", model="sonnet", directory=tmp_path, mint=mint,
        start=lambda i, c: plain.append(i), start_bound=lambda i, c, k: None,
        seat_key=None, log=logs.append)
    return got, plain, logs


def test_a_refused_seat_skips_that_task_and_the_next_is_reviewed(tmp_path):
    got, plain, logs = _refusing_cycle(tmp_path, None)
    assert got == ["GRPH-3461"] and plain == ["GRPH-3461"]
    assert any("GRPH-3550 skipped: the server refused a seat" in x for x in logs)


def test_an_unreachable_server_still_ends_the_cycle_and_starts_nothing(tmp_path):
    import pytest
    from gbfleet.client import ProtocolError
    plain = []
    with pytest.raises(ProtocolError):
        _refusing_cycle(tmp_path, ProtocolError("unreachable"))
    assert plain == []
