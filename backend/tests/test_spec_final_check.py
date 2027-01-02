"""The final check (GRPH-3475, P165): reuse of earlier verdicts and the close decision."""
import pytest

from app.models import CodeNode, SpecFinalCheck
from app.services import prds as prd_svc
from app.services import spec_checks as sc
from app.services import spec_reviews as reviews
from tests.test_documents import (  # noqa: F401
    ACCEPT_COMMIT, BODY, _SPEC_DIAGRAM, _accept, _idea, _save_draft, db, pid)
from tests.test_prd_close import _defer_all, approved  # noqa: F401
from tests.prd_approve import approve

PRIOR = {"can delete": {"verdict": "matches", "test": "t::del", "cited_code_hash": "c1",
                        "test_hash": "t1", "deps_hash": "d1"}}
NOW = {"can delete": {"cited_code_hash": "c1", "test_hash": "t1", "deps_hash": "d1"}}

RULE = "only an admin can delete, enforced in `backend/app/auth/roles.py`"
SPEC = ("## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\n- " + RULE + "\n")
COMMIT = ACCEPT_COMMIT
CODE = "backend/app/auth/roles.py"
TEST = "backend/tests/test_roles.py"
LOCK = "web/pnpm-lock.yaml"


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


def test_a_prd_that_changes_no_reviewed_spec_still_closes(db, approved):  # noqa: F811
    rec = prd_svc.close_prd(db, approved, dispositions=_defer_all(db, approved),
                            closed_by="user:1")
    assert rec["closed_by"] == "user:1"


def _node(db, pid, path, digest, commit=COMMIT):
    db.add(CodeNode(id=f"cn-{path.replace('/', '-')}", project_id=pid, path=path,
                    kind="file", content_hash=digest, revision=commit))
    db.commit()


def _changing_prd(db, pid):
    _idea(db, pid, SPEC, by="user:writer")
    _accept(db, pid)
    reviews.record_review(db, project_id=pid, slug="auth-flow", commit=COMMIT,
                          sound=["roles"], not_checked=["rates"])
    prd = prd_svc.create_prd(db, title="Change auth", project_id=pid, body=BODY)
    _save_draft(db, pid, prd, "## Flow\nchanged\n\n## Rules\n- " + RULE, base="1.0")
    approve(db, prd)
    db.refresh(prd)
    assert prd.status == "approved"
    return prd


def _match(rule=RULE):
    return {"rule": rule, "verdict": "matches", "code_location": CODE, "test": TEST}


def test_run_final_check_loads_rules_from_the_approved_spec_and_stores_them(db, pid):
    prd = _changing_prd(db, pid)
    out = sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[_match()],
                             recorded_by="user:1")
    check = out["checks"][0]
    assert check["slug"] == "auth-flow"
    assert [v["rule"] for v in check["verdicts"]] == [RULE]
    assert check["counts"]["matches"] == 1
    assert check["named"]["matches"] == [RULE]
    stored = db.get(SpecFinalCheck, check["id"])
    assert stored is not None and stored.prd_id == prd.id


def test_every_approved_rule_needs_a_verdict(db, pid):
    prd = _changing_prd(db, pid)
    with pytest.raises(Exception, match="every rule needs a verdict"):
        sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[])


def test_an_earlier_match_is_reused_only_when_hashes_and_the_test_still_hold(db, pid):
    prd = _changing_prd(db, pid)
    for path, digest in ((CODE, "c1"), (TEST, "t1"), (LOCK, "d1")):
        _node(db, pid, path, digest)
    sc.store_change_verdicts(db, project_id=pid, slug="auth-flow", commit=COMMIT,
                             verdicts=[_match()], spec_version="2.0")
    reused = sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[],
                                tests_passed={TEST: True})
    assert reused["checks"][0]["plan"][0]["action"] == "reuse"

    node = db.get(CodeNode, f"cn-{CODE.replace('/', '-')}")
    node.content_hash = "c2"
    db.commit()
    with pytest.raises(Exception, match="every rule needs a verdict"):
        sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[],
                           tests_passed={TEST: True})
    again = sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[_match()],
                               tests_passed={TEST: True})
    assert again["checks"][0]["plan"][0]["action"] == "check again"


def test_a_failing_rerun_is_not_reused_even_when_hashes_hold(db, pid):
    prd = _changing_prd(db, pid)
    for path, digest in ((CODE, "c1"), (TEST, "t1"), (LOCK, "d1")):
        _node(db, pid, path, digest)
    sc.store_change_verdicts(db, project_id=pid, slug="auth-flow", commit=COMMIT,
                             verdicts=[_match()], spec_version="2.0")
    with pytest.raises(Exception, match="every rule needs a verdict"):
        sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[],
                           tests_passed={TEST: False})
    again = sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[_match()],
                               tests_passed={TEST: False})
    assert again["checks"][0]["plan"][0]["action"] == "check again"


def test_closing_without_a_stored_final_check_is_refused(db, pid):
    prd = _changing_prd(db, pid)
    with pytest.raises(prd_svc.CloseRefused, match="no final check"):
        prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd), closed_by="user:1")


def test_closing_names_a_rule_that_differs_or_is_not_verified(db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[{
        "rule": RULE, "verdict": "differs", "code_location": CODE, "wrong": "code"}])
    with pytest.raises(prd_svc.CloseRefused) as e:
        prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd), closed_by="user:1")
    assert RULE in str(e.value)


def test_the_persons_decision_is_recorded_as_the_closer(db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[{
        "rule": RULE, "verdict": "not verified", "reason": "no test"}])
    rec = prd_svc.close_prd(
        db, prd, dispositions=_defer_all(db, prd), closed_by="user:closer",
        rule_decisions=[{"rule": RULE, "decision": "accepted for now",
                         "decided_by": "someone-else"}])
    assert rec["rule_decisions"][0]["decision"] == "accepted for now"
    assert rec["rule_decisions"][0]["decided_by"] == "user:closer"


def test_close_reads_the_store_and_ignores_a_client_verdict_list(db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[{
        "rule": RULE, "verdict": "differs", "code_location": CODE, "wrong": "code"}])
    with pytest.raises(TypeError):
        prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd), closed_by="user:1",
                          final_verdicts=V)
    with pytest.raises(prd_svc.CloseRefused, match=RULE):
        prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd), closed_by="user:1")


def test_the_prd_and_the_spec_show_the_stored_counts(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[{
        "rule": RULE, "verdict": "not verified", "reason": "no test"}])
    shown = client.get(f"/api/prds/{prd.id}/final-check", headers=auth).json()
    assert shown["checks"][0]["counts"]["not_verified"] == 1
    assert shown["checks"][0]["named"]["not_verified"] == [RULE]
    assert shown["missing"] == []
    review = client.get("/api/specs/auth-flow/security-review", headers=auth,
                        params={"project_id": pid}).json()
    assert review["final_check"]["named"]["not_verified"] == [RULE]


def test_the_prd_names_a_missing_final_check(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    shown = client.get(f"/api/prds/{prd.id}/final-check", headers=auth).json()
    assert shown["checks"] == []
    assert shown["missing"] == ["auth-flow"]
