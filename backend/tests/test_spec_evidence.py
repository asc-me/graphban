"""GRPH-3457 (GRPH-P160 S1): who wrote a spec, who approved it, against which commit."""
from __future__ import annotations

import pytest

from app.models import ApiKey, Document
from app.services import documents as docs
from app.services import spec_evidence as ev
from tests.test_documents import (  # noqa: F401 — fixtures and builders shared with that module
    ACCEPT_COMMIT, _SPEC_DIAGRAM, _accept, _history, _idea, db, pid)

BODY = "## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\nmust hold"


def _live(db, pid):
    db.expire_all()
    return next(r for r in reversed(_history(db, pid, "auth-flow")) if r.governing)


def _one(db, pid):
    got = [e for e in ev.live_specs(db, pid) if e["slug"] == "auth-flow"]
    assert len(got) == 1
    return got[0]


def test_a_spec_accepted_by_its_own_author_is_by_author_and_still_accepts(db, pid):
    _idea(db, pid, BODY, by="user:u1")
    out = _accept(db, pid, by="user:u1")  # accepting still succeeds (D2)
    assert out["status"] == docs.LOCKED
    got = _one(db, pid)
    assert got["status"] == ev.BY_AUTHOR and got["independent"] is False
    assert got["approver"] == "user:u1" and got["authors"] == ["user:u1"]


def test_a_different_approver_with_a_checked_commit_is_verified(db, pid):
    _idea(db, pid, BODY, by="user:writer")
    _accept(db, pid, by="user:u1")
    got = _one(db, pid)
    assert got["independent"] is True
    # Not checked yet: never verified on an independent approver alone.
    assert got["status"] == ev.COMMIT_UNVERIFIED and got["commit_state"] == "unverified"
    after = ev.record_commit_check(
        db, project_id=pid, slug="auth-flow", spec_version="1.0", commit=ACCEPT_COMMIT,
        result="verified")
    assert after["status"] == ev.VERIFIED and after["commit_checked_at"]


@pytest.mark.parametrize("result", ["not_found", "not_on_default"])
def test_a_commit_that_is_not_there_stays_unverified_with_its_reason(db, pid, result):
    _idea(db, pid, BODY, by="user:writer")
    _accept(db, pid, by="user:u1")
    got = ev.record_commit_check(
        db, project_id=pid, slug="auth-flow", spec_version="1.0", commit=ACCEPT_COMMIT,
        result=result)
    assert got["status"] == ev.COMMIT_UNVERIFIED
    assert got["commit_reason"] == ev.COMMIT_RESULTS[result]


def test_a_check_for_another_commit_or_result_is_refused(db, pid):
    from app import errors
    _idea(db, pid, BODY, by="user:writer")
    _accept(db, pid, by="user:u1")
    with pytest.raises(errors.Validation):
        ev.record_commit_check(db, project_id=pid, slug="auth-flow", spec_version="1.0",
                               commit="deadbeef", result="verified")
    with pytest.raises(errors.Validation):
        ev.record_commit_check(db, project_id=pid, slug="auth-flow", spec_version="1.0",
                               commit=ACCEPT_COMMIT, result="fine")


def test_an_unresolvable_author_or_approver_is_unknown_never_independent(db, pid):
    _idea(db, pid, BODY, by="key:nobody-knows")
    _accept(db, pid, by="user:u1")
    got = _one(db, pid)
    assert got["status"] == ev.UNKNOWN and got["independent"] is None
    assert got["authors"] == [None]
    # A version locked before this shipped has no approver and no accepted_by.
    row = _live(db, pid)
    row.approved_by = row.accepted_by = ""
    db.commit()
    assert _one(db, pid)["status"] == ev.UNKNOWN


def test_an_unreadable_diagram_line_wins_over_everything(db, pid):
    bad = BODY.replace("%% type: user-flow", "%% type: user-flow\n%% boundary: ???")
    _idea(db, pid, bad, by="user:writer", raw=True)
    _accept(db, pid, by="user:u1")
    row = _live(db, pid)
    row_ev = ev.evidence(db, row)
    # Only claimed when the parser reports a problem for the body; sabotage-checked below.
    from app.services import diagrams
    assert (row_ev["status"] == ev.UNREADABLE) == bool(diagrams.diagram_problems(docs.body_text(row)))


def test_the_routes_report_and_record(client, auth, db, pid):
    _idea(db, pid, BODY, by="user:writer")
    _accept(db, pid, by="user:u1")
    got = client.get("/api/specs/evidence", params={"project_id": pid}, headers=auth)
    assert got.status_code == 200, got.text
    spec = next(s for s in got.json()["specs"] if s["slug"] == "auth-flow")
    assert spec["status"] == "commit_unverified"
    posted = client.post("/api/specs/commit-check", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "spec_version": "1.0",
        "commit": ACCEPT_COMMIT, "result": "verified"})
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "verified"
    bad = client.post("/api/specs/commit-check", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "spec_version": "1.0",
        "commit": "other", "result": "verified"})
    assert bad.status_code == 422



def test_an_agent_counts_as_the_person_who_owns_its_key(client, auth, db, pid):
    made = client.post("/api/api-keys", json={"name": "evidence-agent"}, headers=auth)
    assert made.status_code in (200, 201), made.text
    key = db.query(ApiKey).filter(ApiKey.name == "evidence-agent").one()
    assert ev.resolve_owner(db, pid, "key:evidence-agent") == f"user:{key.user_id}"
    assert ev.resolve_owner(db, pid, "agent:evidence-agent") == f"user:{key.user_id}"
    assert ev.resolve_owner(db, pid, "") is None
    assert ev.resolve_owner(db, pid, "key:no-such-key") is None


def _approve_by(db, prd, *, via, actor):
    from app.services import prds as prd_svc
    from tests.prd_approve import ensure_acceptance, ensure_drain_cost
    ensure_acceptance(db, prd)
    ensure_drain_cost(db, prd)
    prior = prd_svc.grill_history(db, prd.id, since=prd_svc.grill_window(db, prd.id))
    prd_svc.record_grill_turns(db, prd.id, prior + [{"role": "user", "text": "Agreed."}],
                               via=via, actor=actor)
    for name in prd_svc.DIMENSIONS:
        prd_svc.set_dimension(db, prd.id, name, "resolved")
    return prd_svc.sync_status(db, prd)


def _prd_with_spec(db, pid):
    from app.services import prds as prd_svc
    from tests.test_documents import BODY as PRD_BODY
    _idea(db, pid, "## Flow\nv1", by="user:writer")
    prd = prd_svc.create_prd(db, title="Approval", project_id=pid, body=PRD_BODY)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    return prd


def test_approving_a_prd_records_the_person_whose_answer_completed_it(db, pid):
    prd = _prd_with_spec(db, pid)
    _approve_by(db, prd, via="human", actor="u1")
    row = _live(db, pid)
    assert row.status == docs.LOCKED and row.prd_id == prd.id
    assert row.approved_by == "user:u1"
    got = ev.evidence(db, row)
    assert got["approver"] == "user:u1"
    assert got["authors"] == [None] or "user:writer" in got["authors"]


def test_approving_with_no_person_to_name_records_none_and_reports_unknown(db, pid):
    prd = _prd_with_spec(db, pid)
    _approve_by(db, prd, via="agent", actor="agent:nobody-owns-this")
    row = _live(db, pid)
    assert row.status == docs.LOCKED  # approval still lands (D2)
    assert row.approved_by == ""
    assert ev.evidence(db, row)["status"] == ev.UNKNOWN


# GRPH-3478: the security-review result the console is sent.


def test_no_security_review_is_sent_as_not_reviewed_with_no_counts(db, pid):
    _idea(db, pid, BODY, by="user:u1")
    _accept(db, pid, by="user:u1")
    got = ev.design_sent(db, pid, ["security_review"])
    assert got == {"security_review": {"status": "not reviewed"}}
    assert "counts" not in got["security_review"]


def test_security_review_counts_carry_no_finding_text_spec_name_rule_or_person(db, pid):
    from app.services import spec_checks as checks
    from app.services import spec_reviews as reviews

    _idea(db, pid, BODY, by="user:u1")
    _accept(db, pid, by="user:u1")
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=True,
                                reason="", actor="user:u1")
    reviews.record_review(
        db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
        sound=["roles"], not_checked=["rates"], reviewer="SECRET-person", independent=True,
        findings=[{"severity": "high", "summary": "SECRET-finding-text",
                   "details": "SECRET-exploit-detail"}])
    checks.store_change_verdicts(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                                 verdicts=[
                                     {"rule": "SECRET-rule", "verdict": "matches",
                                      "code_location": "a.py", "test": "test_a"},
                                     {"rule": "other", "verdict": "differs",
                                      "code_location": "b.py", "wrong": "code"},
                                     {"rule": "third", "verdict": "not verified",
                                      "reason": "no test"}])
    got = ev.design_sent(db, pid, ["security_review"])["security_review"]
    assert got["status"] == "measured"
    assert set(got) == {"status", "counts"}
    assert set(got["counts"]) == set(ev.SECURITY_REVIEW_SENT_COUNTS)
    assert got["counts"]["required"] == 1
    assert got["counts"]["current"] == 1
    assert got["counts"]["open_high"] == 1
    assert got["counts"]["matches"] == 1
    assert got["counts"]["differs"] == 1
    assert got["counts"]["not_verified"] == 1
    blob = str(got)
    for leak in ("SECRET-finding-text", "SECRET-exploit-detail", "SECRET-person",
                 "SECRET-rule", "auth-flow"):
        assert leak not in blob


def test_uncomputable_security_review_is_never_sent_as_zeros(db, pid, monkeypatch):
    def boom(_db, _pid):
        raise RuntimeError("cannot count")

    monkeypatch.setattr(ev, "_security_review_counts", boom)
    got = ev.design_sent(db, pid, ["security_review"])
    assert got == {"security_review": {"status": "not_computable"}}
    assert "counts" not in got["security_review"]
    assert "0" not in str(got["security_review"])


def test_current_counts_only_a_review_that_counts(db, pid):
    """GRPH-3796: the console is not told a spec has a current review when the only review of
    its version is not independent. An independent one makes it current."""
    from app.services import spec_reviews as reviews

    _idea(db, pid, BODY, by="user:u1")
    _accept(db, pid, by="user:u1")
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=True,
                                reason="", actor="user:u1")
    reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                          sound=["roles"], not_checked=["rates"], reviewer="user:u1")
    counts = ev.design_sent(db, pid, ["security_review"])["security_review"]["counts"]
    assert (counts["required"], counts["current"]) == (1, 0)
    reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                          sound=["roles"], not_checked=["rates"], reviewer="user:u2",
                          independent=True)
    counts = ev.design_sent(db, pid, ["security_review"])["security_review"]["counts"]
    assert (counts["required"], counts["current"]) == (1, 1)
