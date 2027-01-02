"""GRPH-3474: verdicts on the rules a change affects."""
import pytest

from app import errors
from app.services import spec_checks as sc


def test_matches_needs_location_and_test_is_by_reading_without():
    with pytest.raises(errors.Validation):
        sc.judge_verdicts([{"rule": "r", "verdict": "matches", "test": "t"}])
    out = sc.judge_verdicts([
        {"rule": "a", "verdict": "matches", "code_location": "x.py:1"},
        {"rule": "b", "verdict": "matches", "code_location": "x.py:2", "test": "test_b"}])
    assert [r["label"] for r in out["verdicts"]] == ["matches by reading", "matches"]
    assert out["counts"]["matches"] == 2 and out["counts"]["matches_by_reading"] == 1


def test_not_verified_is_never_counted_as_matching():
    out = sc.judge_verdicts([
        {"rule": "a", "verdict": "not verified", "reason": "no test runs it"},
        {"rule": "b", "verdict": "matches", "code_location": "x.py:2", "test": "t"}])
    assert out["counts"]["matches"] == 1 and out["counts"]["not_verified"] == 1
    with pytest.raises(errors.Validation):
        sc.judge_verdicts([{"rule": "a", "verdict": "not verified"}])


def test_differs_names_code_and_which_is_wrong():
    with pytest.raises(errors.Validation):
        sc.judge_verdicts([{"rule": "a", "verdict": "differs", "code_location": "x.py"}])
    out = sc.judge_verdicts([{"rule": "a", "verdict": "differs", "code_location": "x.py",
                              "wrong": "spec"}])
    assert out["counts"]["differs"] == 1 and out["verdicts"][0]["wrong"] == "spec"
