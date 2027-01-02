"""The final check (GRPH-3475, P165): reuse of earlier verdicts and the close decision."""
import pytest

from app.services import prds as prd_svc
from app.services import spec_checks as sc
from tests.test_prd_close import _defer_all, approved, db  # noqa: F401  (fixtures)

PRIOR = {"can delete": {"verdict": "matches", "test": "t::del", "cited_code_hash": "c1",
                        "test_hash": "t1", "deps_hash": "d1"}}
NOW = {"can delete": {"cited_code_hash": "c1", "test_hash": "t1", "deps_hash": "d1"}}


def _plan(prior=PRIOR, now=NOW, passes=True, rules=("can delete",)):
    return sc.plan_final_check(list(rules), prior, now, lambda t: passes)["plan"]


def test_an_unchanged_verdict_with_a_passing_test_is_reused():
    assert _plan()[0]["action"] == "reuse"


@pytest.mark.parametrize("key", ["cited_code_hash", "test_hash", "deps_hash"])
def test_each_change_makes_the_rule_checked_again(key):
    now = {"can delete": {**NOW["can delete"], key: "changed"}}
    assert _plan(now=now)[0]["action"] == "check again"


def test_a_failing_test_makes_the_rule_checked_again():
    assert _plan(passes=False)[0]["action"] == "check again"


def test_a_verdict_by_reading_is_never_reused():
    prior = {"can delete": {**PRIOR["can delete"], "test": None}}
    assert _plan(prior=prior)[0]["action"] == "check again"


def test_a_rule_with_no_earlier_verdict_is_checked():
    out = sc.plan_final_check(["a", "b"], PRIOR, NOW, lambda t: True)
    assert [p["rule"] for p in out["plan"]] == ["a", "b"]
    assert out["checked_again"] == 2


V = [{"rule": "r1", "verdict": "differs", "code_location": "a.py", "wrong": "code"},
     {"rule": "r2", "verdict": "not verified", "reason": "no test"},
     {"rule": "r3", "verdict": "matches", "code_location": "b.py", "test": "t"}]


def test_closing_names_a_rule_that_differs_or_is_not_verified(db, approved):  # noqa: F811
    with pytest.raises(prd_svc.CloseRefused) as e:
        prd_svc.close_prd(db, approved, dispositions=_defer_all(db, approved),
                          closed_by="user:1", final_verdicts=V)
    assert "r1" in str(e.value) and "r2" in str(e.value) and "r3" not in str(e.value)


def test_the_persons_decision_is_recorded(db, approved):  # noqa: F811
    dec = [{"rule": "r1", "decision": "fix the code", "decided_by": "user:1"},
           {"rule": "r2", "decision": "accepted for now", "decided_by": "user:1"}]
    rec = prd_svc.close_prd(db, approved, dispositions=_defer_all(db, approved),
                            closed_by="user:1", final_verdicts=V, rule_decisions=dec)
    assert [d["rule"] for d in rec["rule_decisions"]] == ["r1", "r2"]
    assert rec["rule_decisions"][0]["decision"] == "fix the code"
