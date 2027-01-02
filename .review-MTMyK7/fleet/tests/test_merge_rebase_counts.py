"""The drain log's per-merge rebase counts (GRPH-2844, P143 "Telemetry").

Each merge gets one `merge_rebases` line: siblings rebased, clean, conflicted, and resolved
by a child. It is logged again when a count changes, across runs of the drain, and a merge
whose siblings were not read says so instead of counting 0.

Sabotage: drop the `merge_counts.landed` call in `until._loop` -> the landing loop test
fails; drop `merge_counts.resolved` -> the resolved loop test fails; pass `read=True`
always -> the unread test fails; keep the record in memory only -> the restart test fails.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gbfleet import drain_outcome as do
from gbfleet import until_review as ur
from tests.test_recheck_hunks import _conflicted, _head_note, _resolve
from tests.test_sibling_rebase import (
    BASE, _edit, _loop_box, _merge_to_main, _merged, _Planner, _row, _run_loop, _setup, _sibling,
)


@pytest.fixture()
def log(monkeypatch):
    lines: list[dict] = []
    emit = ur.observe.emit

    def keep(event, **fields):
        if event == "merge_rebases":
            lines.append(fields)
        return emit(event, **fields)

    monkeypatch.setattr(ur.observe, "emit", keep)
    return lines


def _counts(line: dict) -> tuple:
    return tuple(line[k] for k in ("rebased", "clean", "conflicted", "resolved"))


def _two_siblings(tmp_path):
    """One sibling that replays clean and one that conflicts, and the merge."""
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/clean", "shared.txt", _edit({18: "sibling change\n"}))
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({5: "sibling five\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({5: "merged five\n"}))
    rows = [_row("CLN-1", "gb/clean"), _row("SIB-1", "gb/sib")]
    return repo, old, sha, rows


def test_a_merge_logs_rebased_clean_conflicted_and_resolved(tmp_path, log):
    repo, _, sha, rows = _two_siblings(tmp_path)
    state, counts = ur.RebaseState(), ur.MergeRebases()

    got = ur.rebase_siblings(_Planner(), repo, BASE, _merged(sha), rows=rows, state=state)
    counts.landed(_merged(sha), got, state)

    (line,) = log
    assert line["merged"] == "MRG-1" and line["complete"] is True
    assert _counts(line) == (2, 1, 1, 0)
    assert line["detail"] == ("MRG-1 merged: 2 sibling(s) rebased, 1 clean, 1 conflicted, "
                              "0 resolved by a child")
    # The next pass sees the same merge again and has nothing new to say.
    counts.landed(_merged(sha), ur.rebase_siblings(
        _Planner(), repo, BASE, _merged(sha), rows=rows, state=state), state)
    assert len(log) == 1


def test_a_conflict_a_child_resolved_is_counted_by_a_later_run(tmp_path, log):
    repo, old, sha, rows = _two_siblings(tmp_path)
    path, state = tmp_path / "state" / "merge-rebases.json", ur.RebaseState()
    got = ur.rebase_siblings(_Planner(), repo, BASE, _merged(sha), rows=rows, state=state)
    ur.MergeRebases(path).landed(_merged(sha), got, state)

    later = ur.MergeRebases(path)
    # Back in review at the head that conflicted: nothing was resolved.
    later.resolved(repo, [_row(evidence=[_head_note(old)])], {})
    assert len(log) == 1
    head = _resolve(repo, "gb/sib", "shared.txt", _edit({5: "both fives\n"}))
    later.resolved(repo, [_row(evidence=[_head_note(head)])], {})
    ur.MergeRebases(path).resolved(repo, [_row(evidence=[_head_note(head)])], {})

    assert [_counts(line) for line in log] == [(2, 1, 1, 0), (2, 1, 1, 1)]


def test_a_conflicted_sibling_that_merged_counts_as_resolved(tmp_path, log):
    repo, _, sha, rows = _two_siblings(tmp_path)
    state, counts = ur.RebaseState(), ur.MergeRebases()
    got = ur.rebase_siblings(_Planner(), repo, BASE, _merged(sha), rows=rows, state=state)
    counts.landed(_merged(sha), got, state)

    both = {**_merged(sha), **_merged("f" * 40, "SIB-1")}
    counts.landed(both, [], state)

    mine = [line for line in log if line["merged"] == "MRG-1"]
    assert [_counts(line) for line in mine] == [(2, 1, 1, 0), (2, 1, 1, 1)]


def test_a_merge_whose_siblings_were_not_read_is_not_counted_as_zero(tmp_path, log):
    _, repo = _setup(tmp_path)
    counts = ur.MergeRebases()

    counts.landed({"MRG-1": SimpleNamespace(ok=True, commit="")}, [], ur.RebaseState())
    counts.landed({"MRG-2": SimpleNamespace(ok=False, commit="")}, [], ur.RebaseState())

    (line,) = log
    assert _counts(line) == (None, None, None, None) and line["complete"] is False
    assert "not known" in line["detail"]


def test_a_merge_with_no_sibling_is_a_measured_zero(tmp_path, log):
    _, repo = _setup(tmp_path)
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    state, counts = ur.RebaseState(), ur.MergeRebases()

    got = ur.rebase_siblings(_Planner(), repo, BASE, _merged(sha), rows=[], state=state)
    counts.landed(_merged(sha), got, state)

    (line,) = log
    assert _counts(line) == (0, 0, 0, 0) and line["complete"] is True


def test_a_sibling_left_alone_is_named_and_a_failed_one_is_counted_once_it_replays():
    def got(item, outcome):
        return SimpleNamespace(item=item, outcome=outcome, old="a" * 40)

    record = do.note_rebases({}, "MRG-1", "c", [got("A-1", "live"), got("B-1", "failed")],
                             read=True)
    first = do.rebase_counts(record["merges"]["MRG-1"])
    assert first["rebased"] == 0 and first["not_rebased"] == {"A-1": "live", "B-1": "failed"}
    assert "not rebased: A-1 (live), B-1 (failed)" in do.rebase_counts_line("MRG-1", first)

    record = do.note_rebases(record, "MRG-1", "c", [got("B-1", "clean")], read=True)
    record = do.note_rebases(record, "MRG-1", "c", [got("B-1", "moved")], read=False)
    again = do.rebase_counts(record["merges"]["MRG-1"])
    assert (again["clean"], again["not_rebased"]) == (1, {"A-1": "live"})


def test_an_open_conflict_outlives_the_trim():
    old = {"MRG-0": {"commit": "c", "read": True,
                     "siblings": {"S-1": {"outcome": "conflict"}}}}
    settled = {f"M-{i}": {"commit": "c", "read": True, "siblings": {}}
               for i in range(do.REBASE_MERGES_KEPT + 5)}

    kept = do.trim_rebases({"merges": {**old, **settled}})["merges"]

    assert "MRG-0" in kept and "M-0" not in kept and len(kept) == do.REBASE_MERGES_KEPT + 1


# ---- the wiring: `until._loop` ----------------------------------------------------------------

def test_the_drain_loop_logs_the_counts_when_a_merge_lands(
        tmp_path, scripts, state, monkeypatch, log):
    _run_loop(tmp_path, scripts, state, monkeypatch)

    (line,) = [entry for entry in log if entry["merged"] == "MRG-1"]
    assert _counts(line) == (1, 1, 0, 0)
    saved = json.loads((state / "merge-rebases.L1.json").read_text())
    assert saved["merges"]["MRG-1"]["siblings"]["SIB-1"]["outcome"] == "clean"


def test_the_drain_loop_logs_a_conflict_that_came_back_resolved(
        tmp_path, scripts, state, monkeypatch, log):
    """The conflict was logged by an earlier run; this one finds the row back in review."""
    from gbfleet import supervisor as sup
    from gbfleet import until as until_mod
    from tests.test_supervisor import KEY, _factory

    repo, old, head, handoff = _conflicted(tmp_path)
    sha = ur._sha(repo, "origin/main")
    record = do.note_rebases({}, "MRG-1", sha, [SimpleNamespace(
        item="SIB-1", outcome="conflict", old=old)], read=True)
    state.mkdir(parents=True, exist_ok=True)
    (state / "merge-rebases.L1.json").write_text(json.dumps(do.unlogged_rebases(record)[0]))
    items = {"SIB-1": dict(_row(evidence=[_head_note(head)]), line_id="L1",
                           touchpoints=["shared.txt"], pr=None)}
    planner, supervisor = _loop_box(items, [])
    monkeypatch.setattr(sup.Merger, "tick", lambda self, wave, **kw: False)
    monkeypatch.setattr(until_mod, "record_repo", lambda *a, **k: "")
    monkeypatch.setattr(until_mod, "foreign_record", lambda *a, **k: None)
    monkeypatch.setattr("gbfleet.worktree.gh_can_read_prs", lambda *a, **k: True)
    polls = {"n": 0}

    class _Seen(Exception):
        """The row waits on a PR this box cannot open, so the loop does not end by itself."""

    def sleep(_):
        polls["n"] += 1
        if log or polls["n"] > 10:
            raise _Seen

    with pytest.raises(_Seen):
        until_mod.run(
            repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key=KEY,
            server="http://gb.invalid", adapter="fake", state=state,
            workspace=tmp_path / "ws", poll=0, sleep=sleep, empty_ticks=3,
            limits=sup.Limits(max_workers=1, max_children=3), merge=True, line="L1",
            base_branch="main",
        )

    assert [_counts(line) for line in log] == [(1, 0, 1, 1)]
