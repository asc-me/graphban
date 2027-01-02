"""The final check (GRPH-3475, P165): reuse of earlier verdicts and the close decision.

The reviewer is an agent, so it records the check with a key: POST /prds/{id}/final-check
takes a person or a write key, and `record_spec_review` with `prd_id` is the same write on
the reviewer's seat. Only a person decides a rule that differs or was not verified: a close
whose `closed_by` is not `user:<id>` is refused while such a rule exists, with or without
`rule_decisions`. A check that read another version of the spec never satisfies close.

Sabotage (a): make `spec_checks.is_person` return True; the three agent-close tests fail.
Sabotage (b): in `final_check_state`, fall back to any check of the slug when none matches
the version; `test_a_check_of_another_version_does_not_satisfy_close` fails.
Sabotage (c): put `get_current_user` back on POST /final-check; the key tests fail.
Sabotage (d): drop the `prd_id` branch in `tool_record_spec_review`;
`test_the_reviewers_seat_records_the_final_check` fails.
"""
import pytest

from app.models import CodeNode, SpecFinalCheck
from app.services import prds as prd_svc
from app.services import spec_checks as sc
from app.services import spec_reviews as reviews
from tests.test_documents import (  # noqa: F401
    ACCEPT_COMMIT, BODY, _SPEC_DIAGRAM, _accept, _idea, _save_draft, db, pid)
from tests.test_prd_close import _defer_all, approved  # noqa: F401
from tests.test_spec_review_seat import _bound, _err, _ok, _register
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


# ---- who records the check, and who decides (the second bounce) ---------------------------
DIFFERS = {"rule": RULE, "verdict": "differs", "code_location": CODE, "wrong": "code"}


def _key(client, auth, pid, name="boss", scopes=("read", "write", "gate")):
    r = client.post("/api/api-keys", json={"name": name, "project_id": pid,
                    "scopes": list(scopes)}, headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()["plaintext"]


def test_an_agent_key_records_the_final_check_over_rest(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    key = _key(client, auth, pid, name="reviewer")
    r = client.post(f"/api/prds/{prd.id}/final-check", headers={"X-API-Key": key},
                    json={"commit": COMMIT, "verdicts": [_match()]})
    assert r.status_code == 200, r.text
    assert r.json()["checks"][0]["recorded_by"] == "agent:reviewer"
    shown = client.get(f"/api/prds/{prd.id}/final-check", headers=auth).json()
    assert shown["checks"][0]["recorded_by"] == "agent:reviewer"
    assert shown["missing"] == []


def test_a_read_only_key_cannot_record_the_final_check(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    key = _key(client, auth, pid, name="reader", scopes=("read",))
    r = client.post(f"/api/prds/{prd.id}/final-check", headers={"X-API-Key": key},
                    json={"commit": COMMIT, "verdicts": [_match()]})
    assert r.status_code == 403 and "write access on the project is required" in r.text
    assert db.query(SpecFinalCheck).count() == 0


def test_a_key_for_another_project_is_told_the_prd_does_not_exist(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    other = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    key = _key(client, auth, other, name="elsewhere")
    r = client.post(f"/api/prds/{prd.key}/final-check", headers={"X-API-Key": key},
                    json={"commit": COMMIT, "verdicts": [_match()]})
    # 404, not "needs write": a key that cannot read the project learns nothing about it.
    assert r.status_code == 404 and "no such prd" in r.text, r.text
    assert db.query(SpecFinalCheck).count() == 0


def test_a_key_limited_to_another_prd_cannot_record_the_final_check(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    other = prd_svc.create_prd(db, title="Other", project_id=pid, body=BODY)
    r = client.post("/api/api-keys", headers=auth, json={
        "name": "one-prd", "prd_id": other.id, "scopes": ["read", "write"]})
    assert r.status_code == 201, r.text
    refused = client.post(f"/api/prds/{prd.id}/final-check",
                          headers={"X-API-Key": r.json()["plaintext"]},
                          json={"commit": COMMIT, "verdicts": [_match()]})
    assert refused.status_code == 403 and refused.json()["rule_id"] == "keys.prd_limited"
    assert db.query(SpecFinalCheck).count() == 0


def test_the_reviewers_seat_records_the_final_check(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    boss = _key(client, auth, pid)
    planner = _ok(client, boss, "register_agent",
                  {"label": "planner", "role_hint": "planner"})["agent_id"]
    bound = _bound(client, pid, boss, planner, "auth-flow")
    agent = _register(client, bound)
    out = _ok(client, bound["key"], "record_spec_review", {
        "slug": "auth-flow", "commit": COMMIT, "prd_id": prd.id, "agent_id": agent,
        "verdicts": [{"rule": RULE, "verdict": "not verified", "reason": "no test"}]})
    assert out["checks"][0]["counts"]["not_verified"] == 1
    assert out["checks"][0]["recorded_by"] == f"agent:{agent}"
    db.expire_all()
    assert db.query(SpecFinalCheck).one().prd_id == prd.id
    # Without `prd_id` it is still the design review, which needs its two lists.
    err = _err(client, bound["key"], "record_spec_review", {
        "slug": "auth-flow", "commit": COMMIT, "agent_id": agent})
    assert "sound" in err["message"]


def test_an_agent_cannot_close_a_prd_with_a_rule_that_differs(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[DIFFERS])
    boss = _key(client, auth, pid)
    args = {"prd_id": prd.id, "dispositions": _defer_all(db, prd)}
    for extra in ({}, {"rule_decisions": [{"rule": RULE, "decision": "accept"}]}):
        err = _err(client, boss, "close_prd", {**args, **extra})
        assert "only a person decides" in err["message"] and RULE in err["message"]
    db.refresh(prd)
    assert prd.status == "approved" and prd.close_record is None


def test_the_service_refuses_a_decision_from_anyone_but_a_person(db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[DIFFERS])
    for who in ("agent:boss", "boss", ""):
        with pytest.raises(prd_svc.CloseRefused, match="only a person decides"):
            prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd), closed_by=who,
                              rule_decisions=[{"rule": RULE, "decision": "accept"}])
    # A decision sent where no rule is open is still not an agent's to send.
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[_match()])
    with pytest.raises(prd_svc.CloseRefused, match="only a person decides"):
        prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd), closed_by="agent:boss",
                          rule_decisions=[{"rule": RULE, "decision": "accept"}])


def test_an_agent_still_closes_when_every_rule_matches(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[_match()],
                       recorded_by="agent:reviewer")
    boss = _key(client, auth, pid)
    out = _ok(client, boss, "close_prd",
              {"prd_id": prd.id, "dispositions": _defer_all(db, prd)})
    assert out["closed_by"] == "agent:boss"
    db.refresh(prd)
    assert prd.close_record["final_checks"] == [{
        "slug": "auth-flow", "spec_version": "2.0", "commit": COMMIT,
        "recorded_by": "agent:reviewer", "recorded_by_closer": False}]


def test_the_close_record_says_when_the_closer_recorded_the_check(db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[_match()],
                       recorded_by="user:closer")
    rec = prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd),
                            closed_by="user:closer")
    assert rec["final_checks"][0]["recorded_by_closer"] is True


def test_a_check_of_another_version_does_not_satisfy_close(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[_match()])
    row = db.query(SpecFinalCheck).one()
    assert row.spec_version == "2.0"
    row.spec_version = "1.0"
    db.commit()
    with pytest.raises(prd_svc.CloseRefused,
                       match="auth-flow read version 1.0 and this PRD approved 2.0"):
        prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd), closed_by="user:1")
    shown = client.get(f"/api/prds/{prd.id}/final-check", headers=auth).json()
    assert shown["missing"] == ["auth-flow"]
    assert shown["stale"] == [{"slug": "auth-flow", "version": "2.0",
                               "checked_version": "1.0"}]
    ready = client.get(f"/api/prds/{prd.id}/close-readiness", headers=auth).json()
    assert ready["final_check_missing"] == ["auth-flow"]
    assert ready["final_check_stale"][0]["checked_version"] == "1.0"
    assert ready["unresolved_rules"] == []


def test_close_readiness_names_the_rules_a_person_must_decide(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[DIFFERS])
    ready = client.get(f"/api/prds/{prd.id}/close-readiness", headers=auth).json()
    assert ready["unresolved_rules"] == [
        {"rule": RULE, "verdict": "differs", "slug": "auth-flow"}]
    assert ready["final_check_missing"] == []


def test_a_person_closes_over_rest_with_a_decision_per_rule(client, auth, db, pid):
    prd = _changing_prd(db, pid)
    sc.run_final_check(db, prd=prd, commit=COMMIT, verdicts=[DIFFERS],
                       recorded_by="agent:reviewer")
    body = {"dispositions": _defer_all(db, prd)}
    refused = client.post(f"/api/prds/{prd.id}/close", headers=auth, json=body)
    assert refused.status_code == 409 and RULE in refused.text
    done = client.post(f"/api/prds/{prd.id}/close", headers=auth, json={
        **body, "rule_decisions": [{"rule": RULE, "decision": "fix the code in GRPH-1"}]})
    assert done.status_code == 200, done.text
    decided = done.json()["rule_decisions"][0]
    assert decided["decision"] == "fix the code in GRPH-1"
    assert decided["decided_by"].startswith("user:")
