"""Outside items and the drains, gbfleet's half (GRPH-3050, GRPH-P149).

An item `request_review` filed for a pull request built somewhere else carries the
`outside-review` tag. Whatever the drain's merge setting, gbfleet never rebases its branch,
pushes to it, marks its pull request ready or merges it, and a `--prd`, `--line` or
`--drain` cycle makes the same server calls with one in review as without one: the marker
is read from rows the cycle already holds. The server's half is
backend/tests/test_outside_review_drains.py.

Sabotage anchor: make `until_review.outside_item` return False and every test here fails.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import until_review as ur
from gbfleet.supervisor import Merger, Wave
from gbfleet.until_record import _split_by_prd

from tests.test_merge_after_sign_off import _done_item, _Ledger
from tests.test_sibling_rebase import BASE, _edit, _merge_to_main, _merged, _remote_tip, \
    _row, _setup, _sibling, _Planner

REPO = Path("/tmp/does-not-matter")


def _outside_done(item_id: str = "OUT-1") -> dict:
    row = _done_item(item_id)
    row.update(prd_id=None, tags=["outside-review"], pr="https://github.com/o/r/pull/9",
               branch=None)
    return row


def _own_done(item_id: str = "G-1") -> dict:
    row = _done_item(item_id)
    row.update(prd_id="P1", tags=["prd"], pr="https://github.com/o/r/pull/1")
    return row


def _merger(items: dict, **scope) -> tuple[Merger, _Ledger, list[str]]:
    ledger = _Ledger(items)
    merger = Merger(REPO, ledger, enabled=True, agent_id="drain-1", **scope)
    attempted: list[str] = []

    def attempt(wave, item_id, release=""):
        attempted.append(item_id)
        return None
    merger._attempt = attempt  # type: ignore[method-assign]
    merger._release = lambda: ""  # type: ignore[method-assign]
    return merger, ledger, attempted


def test_the_marker_is_read_from_the_row():
    assert ur.outside_item({"tags": ["outside-review"]})
    assert not ur.outside_item({"tags": ["prd"]}) and not ur.outside_item(None)


def test_a_drain_with_merging_on_never_merges_or_readies_an_outside_item():
    merger, _, attempted = _merger({"OUT-1": _outside_done()})
    merger.tick(Wave())
    merger.tick(Wave())
    assert attempted == []
    assert "OUT-1" not in merger.watching


def test_an_outside_item_handed_to_the_merger_is_not_merged(monkeypatch):
    """Even named directly (a hold, a restart), `_attempt` reads the marker and stops."""
    from gbfleet import propose as propose_mod

    def never(*a, **kw):
        raise AssertionError("an outside item reached propose.merge")
    monkeypatch.setattr(propose_mod, "merge", never)
    merger = Merger(REPO, _Ledger({"OUT-1": _outside_done()}), enabled=True, agent_id="d")
    merger.watching["OUT-1"] = ""
    assert merger._attempt(Wave(), "OUT-1") is None
    assert "OUT-1" not in merger.watching


def test_a_merge_landing_does_not_rebase_or_push_an_outside_sibling(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/out", "shared.txt", _edit({18: "outside change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    row = _row(item="OUT-1", branch="gb/out")
    row["tags"] = ["outside-review"]
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[row])

    assert got == []
    assert _remote_tip(repo, "gb/out") == old
    assert planner.calls == []


def test_a_merger_cycle_makes_the_same_calls_with_an_outside_item_as_without():
    calls = []
    for items in ({"G-1": _own_done()},
                  {"G-1": _own_done(), "OUT-1": _outside_done()}):
        merger, ledger, attempted = _merger(items, prd_id="P1")
        merger.tick(Wave())
        merger.tick(Wave())
        assert attempted == ["G-1"] * len(attempted) and attempted
        calls.append([tool for tool, _ in ledger.calls])
    assert calls[0] == calls[1]


def test_a_scoped_review_split_leaves_outside_items_to_the_review_watcher():
    own = {"id": "G-2", "status": "review", "prd_id": "P1", "tags": ["prd"]}
    outside = {"id": "OUT-2", "status": "review", "prd_id": "P1", "tags": ["outside-review"]}
    for prd, line in (("P1", None), (None, "L1")):
        inside, beyond = _split_by_prd([own, outside], prd, line)
        assert outside not in inside and outside in beyond
    assert _split_by_prd([own, outside], "P1")[0] == [own]
    # The review watcher (no scope) takes every row, the outside one included.
    assert _split_by_prd([own, outside], None) == ([own, outside], [])
