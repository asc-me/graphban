from __future__ import annotations

import pytest

from gbfleet.bench import score as score_mod
from gbfleet.bench.score import NOT_REPORTED, TaskOutcome, render_reported, score_run


def b(i, outcome, caps=("A1",), **kw):
    return TaskOutcome(f"b{i}", "build", caps, outcome, **kw)


def r(i, outcome, expect, **kw):
    return TaskOutcome(f"r{i}", "review", ("F1", "F2"), outcome, expect=expect, **kw)


def test_every_build_outcome_and_exclusion():
    outs = [b(1, "check_green"), b(2, "check_red"), b(3, "no_branch"), b(4, "timed_out"),
            b(5, "never_registered"), b(6, "harness_error")]
    s = score_run(outs)
    assert (s.n, s.excluded, s.green) == (4, 2, 1)
    assert s.score == 0.25
    assert s.by_outcome["harness_error"] == 1


def test_plumbing_only_run_has_no_score():
    s = score_run([b(1, "never_registered"), b(2, "harness_error")])
    assert (s.n, s.excluded, s.score) == (0, 2, None)


def test_uncovered_leaf_is_not_covered_and_not_in_n():
    s = score_run([b(1, "check_green")], suite_leaves={"A1"})
    nc = {c.leaf: c.suite for c in s.not_covered}
    assert nc["C3"] == "repo" and nc["A3"] == "template"
    assert "A1" not in nc
    assert all(c.key != "A2" for c in s.cells)
    assert s.n == 1


def test_below_floor_leaf_rolls_up_to_family():
    outs = [b(i, "check_green", ("A1",)) for i in range(3)] + [
        b(i + 10, "check_red", ("A3",)) for i in range(3)]
    s = score_run(outs, suite_leaves={"A1", "A3"})
    cells = {c.key: c for c in s.cells}
    assert cells["A1"].below_floor and cells["A1"].n == 3
    fam = cells["A"]
    assert fam.family and fam.n == 6 and not fam.below_floor and fam.value == 0.5


def test_full_cell_not_below_floor():
    s = score_run([b(i, "check_green") for i in range(5)], suite_leaves={"A1"})
    assert not {c.key: c for c in s.cells}["A1"].below_floor
    assert all(not c.family for c in s.cells)


def test_review_signoff_on_planted_defect_is_f2_miss():
    s = score_run([r(1, "sign_off", "bounce"), r(2, "bounce", "bounce")])
    assert (s.f2, s.f2_n) == (0.5, 2)
    assert s.f1 == 1.0


def test_review_bounce_on_clean_counts_against_f1():
    s = score_run([r(1, "bounce", "sign_off"), r(2, "bounce", "bounce")])
    assert (s.f1, s.f1_n) == (0.5, 2)
    assert s.f2 == 1.0


def test_review_plumbing_excluded():
    s = score_run([r(1, "harness_error", "bounce"), r(2, "bounce", "bounce")])
    assert s.excluded == 1 and s.f2_n == 1


def test_missing_tokens_not_reported_never_zero():
    s = score_run([b(1, "check_green"), b(2, "check_red")])
    assert s.tokens is None and s.wall_seconds is None
    assert render_reported(s.tokens) == NOT_REPORTED
    assert render_reported(0) == "0"
    s = score_run([b(1, "check_green", tokens=10), b(2, "check_red")])
    assert s.tokens == 10


def test_bad_outcome_refused():
    with pytest.raises(ValueError):
        score_run([b(1, "bogus")])
    with pytest.raises(ValueError):
        score_run([TaskOutcome("x", "review", ("F1",), "bounce")])
    assert score_mod.FLOOR == 5


def test_leaf_verdicts_score_each_leaf_by_its_own_predicate():
    from gbfleet.bench.score import TaskOutcome, score_run

    rec = TaskOutcome("t", "build", ("A1", "E1"), "check_red",
                      leaves={"A1": ("fail", ""), "E1": ("pass", "")})
    cells = {c.key: c for c in score_run([rec]).cells}
    assert cells["A1"].value == 0.0 and cells["E1"].value == 1.0


def test_excluded_leaf_is_out_of_that_leaf_n():
    from gbfleet.bench.score import TaskOutcome, score_run

    rec = TaskOutcome("t", "build", ("H5",), "check_green", leaves={"H5": ("excluded", "none")})
    assert {c.key: c.n for c in score_run([rec]).cells}["H5"] == 0


def rep(i, outcome, run, caps=("A1",)):
    return TaskOutcome(f"b{i}", "build", caps, outcome, run=run)


def test_repeats_show_passes_runs_and_mixed_tasks():
    s = score_run([rep(1, "check_green", 1), rep(1, "check_red", 2), rep(1, "check_green", 3),
                   rep(2, "check_green", 1), rep(2, "check_green", 2), rep(2, "check_green", 3)])
    assert (s.n, s.runs, s.green, s.mixed) == (2, 6, 5, 1)
    cell = next(c for c in s.cells if c.key == "A1")
    assert (cell.n, cell.runs, cell.passes, cell.mixed) == (2, 6, 5, 1)


def test_three_runs_of_two_tasks_is_not_enough_data():
    s = score_run([rep(i, "check_green", r) for i in (1, 2) for r in (1, 2, 3)])
    cell = next(c for c in s.cells if c.key == "A1")
    assert cell.n == 2 and cell.runs == 6 and cell.below_floor


def test_a_task_of_three_harness_errors_is_out_of_the_score_and_the_floor():
    s = score_run([rep(1, "harness_error", r) for r in (1, 2, 3)]
                  + [rep(i, "check_green", 1) for i in range(2, 7)])
    assert s.excluded == 3 and s.n == 5
    cell = next(c for c in s.cells if c.key == "A1")
    assert cell.n == 5 and not cell.below_floor


def test_one_timed_out_run_counts_as_a_failed_run():
    s = score_run([rep(1, "check_green", 1), rep(1, "timed_out", 2)])
    assert (s.runs, s.green, s.excluded, s.mixed) == (2, 1, 0, 1)


def test_a_record_of_one_run_per_task_scores_as_before():
    s = score_run([b(1, "check_green"), b(2, "check_red")])
    assert (s.n, s.runs, s.green, s.mixed, s.score) == (2, 2, 1, 0, 0.5)


def rr(i, outcome, expect, run):
    return TaskOutcome(f"r{i}", "review", ("F1", "F2"), outcome, expect=expect, run=run)


def test_three_runs_of_two_review_tasks_is_not_enough_data_for_f1_and_f2():
    outs = [rr(i, outcome, "bounce", run)
            for i in (1, 2)
            for run, outcome in ((1, "bounce"), (2, "sign_off"), (3, "bounce"))]
    s = score_run(outs)
    cells = {c.key: c for c in s.cells}
    assert (cells["F1"].n, cells["F1"].below_floor, cells["F1"].mixed) == (2, True, 2)
    assert (cells["F2"].n, cells["F2"].below_floor, cells["F2"].mixed) == (2, True, 2)
    assert (s.f1_n, s.f2_n) == (2, 2)
    assert cells["F2"].runs == 6
