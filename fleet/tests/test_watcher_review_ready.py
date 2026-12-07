"""`gbfleet until --on review-ready` (GRPH-P115 D1)."""
from __future__ import annotations

import os

from gbfleet import watcher


class FakeView:
    def __init__(self, rows, scopes=()):
        self.rows, self.scopes = rows, set(scopes)

    def reviews(self):
        return self.rows

    def drain_scopes(self):
        return self.scopes


def _row(iid="GRPH-1", **kw):
    return {"id": iid, "prd_id": "GRPH-P1", "built_by": "A", "builder_adapter": "grok",
            "builder_model": "", **kw}


def _run(view, tmp_path, minted, started, logs, adapter="claude", model="sonnet"):
    def mint(row):
        minted.append(row["id"])
        return "CODE"

    def start(item, code):
        started.append((item, code))
        (tmp_path / f"review-{item}.pid").write_text(str(os.getpid()))

    return watcher.review_cycle(view, adapter=adapter, model=model, directory=tmp_path,
                                mint=mint, start=start, log=logs.append)


def test_one_review_item_mints_one_seat_and_spawns_one_child(tmp_path):
    minted, started, logs = [], [], []
    assert _run(FakeView([_row()]), tmp_path, minted, started, logs) == ["GRPH-1"]
    assert minted == ["GRPH-1"] and started == [("GRPH-1", "CODE")]
    assert _run(FakeView([_row()]), tmp_path, minted, started, logs) == []
    assert len(minted) == 1


def test_live_drain_for_the_prd_is_skipped_and_logged(tmp_path):
    minted, started, logs = [], [], []
    assert _run(FakeView([_row()], scopes={"GRPH-P1"}), tmp_path, minted, started, logs) == []
    assert minted == [] and any("has a live drain" in line for line in logs)


def test_item_built_by_own_adapter_and_model_is_skipped_and_logged(tmp_path):
    minted, started, logs = [], [], []
    row = _row(builder_adapter="claude", builder_model="sonnet")
    assert _run(FakeView([row]), tmp_path, minted, started, logs) == []
    assert minted == [] and any("own adapter and model" in line for line in logs)


def test_held_item_is_skipped_and_longest_in_review_goes_first(tmp_path):
    minted, started, logs = [], [], []
    rows = [_row("B", in_review_since=20), _row("A", in_review_since=10),
            _row("H", review_claimed_by="X")]
    assert _run(FakeView(rows), tmp_path, minted, started, logs) == ["A"]
    assert any("H skipped: a reviewer holds it" in line for line in logs)
