"""GRPH-3476 (P165): advise first, then block.

At advise nothing is refused with a critical finding or a verdict of differs open. At
enforce approval and sign-off are held, an open medium finding holds neither, and accepting
the risk releases them. A reviewer that did not run is never a pass.

Sabotage: make `review_level` always return "advise"; the enforce tests fail. Make
`approval_holds` count every severity; the medium test fails.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app import errors
from app.services import spec_checks as sc
from app.services import spec_reviews as reviews
from tests.test_documents import (  # noqa: F401
    ACCEPT_COMMIT, _SPEC_DIAGRAM, _accept, _idea, db, pid)

SPEC = ("## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\n- only an admin can delete\n")
SOON = datetime.now(timezone.utc) + timedelta(days=30)


def _review(db, pid, severity):
    reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                          sound=["roles"], not_checked=["rates"],
                          findings=[{"severity": severity, "summary": "delete is open"}])


def _level(db, pid, level):
    reviews.set_review_level(db, project_id=pid, level=level, actor="user:u1", role="owner")


def test_default_is_advise_and_advise_refuses_nothing(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _review(db, pid, "critical")
    assert reviews.review_level(db, pid) == "advise"
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    assert _accept(db, pid)["status"]


def test_enforce_holds_approval_on_critical_and_accepting_the_risk_releases_it(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _review(db, pid, "critical")
    _level(db, pid, "enforce")
    with pytest.raises(errors.Refused) as e:
        _accept(db, pid)
    assert "held at enforce" in str(e.value.detail)
    fid = reviews.security_review(db, project_id=pid, slug="auth-flow")["findings"][0]["id"]
    reviews.set_finding_state(db, project_id=pid, slug="auth-flow", finding_id=fid,
                              state="accepted", actor="user:u1", role="owner",
                              reason="known", until=SOON)
    assert _accept(db, pid)["status"]


def test_enforce_is_not_held_by_a_medium_finding(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _review(db, pid, "medium")
    _level(db, pid, "enforce")
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    assert _accept(db, pid)["status"]


def test_enforce_holds_when_the_required_review_was_not_made(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=True,
                                actor="user:u1")
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []  # advise
    _level(db, pid, "enforce")
    holds = reviews.approval_holds(db, project_id=pid, slug="auth-flow")
    assert holds and "not reviewed" in holds[0]


DIFFERS = {"rule": "r1", "verdict": "differs", "code_location": "a.py", "wrong": "code"}
FULL = ACCEPT_COMMIT
SHORT = FULL[:12]


def _store_differs(db, pid, commit):
    sc.store_change_verdicts(db, project_id=pid, slug="auth-flow", commit=commit, verdicts=[
        DIFFERS, {"rule": "r2", "verdict": "not verified", "reason": "no test"}])


def _in_review(db, pid, *, head=""):
    from app.services import items as items_svc

    it = items_svc.create_item(db, project_id=pid, title="a slice", effort=1)
    items_svc.update_item(db, item_id=it.id, status="review")
    if head:
        it.head_commit = head
        db.commit()
        db.refresh(it)
    return it


def _held(exc):
    return isinstance(exc, errors.Refused) and exc.rule_id == "spec_review.signoff_held"


def test_signoff_is_held_by_differs_at_enforce_and_released_by_accepting(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _store_differs(db, pid, "c1")
    assert reviews.signoff_holds(db, project_id=pid, commit="c1") == []  # advise
    _level(db, pid, "enforce")
    assert len(reviews.signoff_holds(db, project_id=pid, commit="c1")) == 1
    assert reviews.signoff_holds(db, project_id=pid, commit="other") == []
    with pytest.raises(reviews.NotPermitted):
        reviews.accept_verdict_risk(db, project_id=pid, slug="auth-flow", rule="r1",
                                    reason="x", until=SOON, actor="user:u1", role="member")
    with pytest.raises(reviews.NotPermitted):
        reviews.accept_verdict_risk(db, project_id=pid, slug="auth-flow", rule="r1",
                                    reason="x", until=SOON, actor="agent:a", role="owner")
    reviews.accept_verdict_risk(db, project_id=pid, slug="auth-flow", rule="r1",
                                reason="spec is wrong", until=SOON, actor="user:u1",
                                role="admin")
    assert reviews.signoff_holds(db, project_id=pid, commit="c1") == []


def test_signoff_holds_match_an_abbreviated_commit(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _store_differs(db, pid, FULL)
    _level(db, pid, "enforce")
    assert len(reviews.signoff_holds(db, project_id=pid, commit=SHORT)) == 1
    assert len(reviews.signoff_holds(db, project_id=pid, commit=FULL)) == 1
    assert reviews.signoff_holds(db, project_id=pid, commit=None)


def test_fleet_sign_off_is_held_by_differs_at_enforce(db, pid):  # noqa: F811
    """The hold is on the call, not only on `signoff_holds`. Omitting `commit` or
    naming a 12-character SHA still refuses; accepting the risk releases it."""
    from app.services import fleet as fleet_svc

    _idea(db, pid, SPEC)
    _store_differs(db, pid, FULL)
    _level(db, pid, "enforce")
    it = _in_review(db, pid, head=FULL)

    with pytest.raises(errors.Refused) as omitted:
        fleet_svc.sign_off(db, item_id=it.id, agent_id="GRPH-REVIEWER")
    assert omitted.value.rule_id == "spec_review.signoff_held"

    with pytest.raises(errors.Refused) as abbreviated:
        fleet_svc.sign_off(db, item_id=it.id, agent_id="GRPH-REVIEWER", commit=SHORT)
    assert abbreviated.value.rule_id == "spec_review.signoff_held"

    with pytest.raises(errors.Refused) as full:
        fleet_svc.sign_off(db, item_id=it.id, agent_id="GRPH-REVIEWER", commit=FULL)
    assert full.value.rule_id == "spec_review.signoff_held"

    reviews.accept_verdict_risk(db, project_id=pid, slug="auth-flow", rule="r1",
                                reason="spec is wrong", until=SOON, actor="user:u1",
                                role="admin")
    try:
        fleet_svc.sign_off(db, item_id=it.id, agent_id="GRPH-REVIEWER", commit=FULL)
    except Exception as exc:
        assert not _held(exc), exc


def test_ratings_are_counted_and_only_a_person_rates(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _review(db, pid, "high")
    fid = reviews.security_review(db, project_id=pid, slug="auth-flow")["findings"][0]["id"]
    with pytest.raises(reviews.NotPermitted):
        reviews.rate_finding(db, project_id=pid, slug="auth-flow", finding_id=fid,
                             rating="right", actor="agent:a")
    reviews.rate_finding(db, project_id=pid, slug="auth-flow", finding_id=fid,
                         rating="wrong", actor="user:u1")
    assert reviews.level_view(db, pid)["ratings"]["wrong"] == 1
    with pytest.raises(errors.Validation):
        reviews.set_review_level(db, project_id=pid, level="loud", actor="user:u1", role="owner")
    with pytest.raises(reviews.NotPermitted):
        reviews.set_review_level(db, project_id=pid, level="off", actor="user:u1", role="member")


def test_a_reviewer_that_did_not_run_is_not_reviewed_at_advise_and_holds_at_enforce(db, pid):  # noqa: F811
    """Failed, timed out or no model: no review is stored, and that is never a pass."""
    _idea(db, pid, SPEC)
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=True,
                                actor="user:u1")
    section = reviews.security_review(db, project_id=pid, slug="auth-flow")
    assert section["status"] == "Not reviewed"
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []  # advise
    _level(db, pid, "enforce")
    holds = reviews.approval_holds(db, project_id=pid, slug="auth-flow")
    assert holds and "not reviewed" in holds[0] and "failed" in holds[0]
    with pytest.raises(errors.Refused) as held:
        reviews.require_approval_clear(db, project_id=pid, slug="auth-flow")
    assert held.value.rule_id == "spec_review.approval_held"


def test_only_the_newest_verdict_for_a_rule_at_the_commit_holds(db, pid):  # noqa: F811
    from app.models import SpecChangeVerdict

    _idea(db, pid, SPEC)
    _store_differs(db, pid, FULL)
    _level(db, pid, "enforce")
    assert len(reviews.signoff_holds(db, project_id=pid, commit=FULL)) == 1
    old = db.query(SpecChangeVerdict).filter_by(project_id=pid).one()
    old.created_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.add(SpecChangeVerdict(
        id="SCV-newer", project_id=pid, slug="auth-flow", commit=FULL,
        verdicts=[{"rule": "r1", "verdict": "match"}],
        created_at=datetime.now(timezone.utc)))
    db.commit()
    assert reviews.signoff_holds(db, project_id=pid, commit=FULL) == []


def test_signoff_without_a_commit_asks_for_one_and_lists_no_differences(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _store_differs(db, pid, "elsewhere")
    assert reviews.signoff_holds(db, project_id=pid, commit=None) == []  # advise
    _level(db, pid, "enforce")
    holds = reviews.signoff_holds(db, project_id=pid, commit=None)
    assert holds == [reviews.NAME_THE_COMMIT]
    assert not any("differs" in h for h in holds)


# GRPH-3795: the Evidence tab reads the holds from the functions that refuse.
def _evidence(db, pid, monkeypatch, head=FULL):
    from app.services import spec_evidence as ev
    from app.services import stack as stack_svc

    monkeypatch.setattr(stack_svc, "project_head_sha", lambda db_, pid_: head)
    return ev.design_evidence(db, pid, "auth-flow")


def test_evidence_blocks_only_at_enforce_and_matches_the_refusal(db, pid, monkeypatch):  # noqa: F811
    _idea(db, pid, SPEC)
    _accept(db, pid)
    _review(db, pid, "critical")
    _store_differs(db, pid, FULL)
    for level in ("off", "advise"):
        _level(db, pid, level)
        e = _evidence(db, pid, monkeypatch)
        assert e["blocking"] is False and e["holds"] == {"approval": [], "signoff": []}
        assert not any(t["blocking"] for t in e["todo"])
        assert e["levels"]["security_review"] == "report"
    _level(db, pid, "enforce")
    e = _evidence(db, pid, monkeypatch)
    assert e["holds"]["approval"] == reviews.approval_holds(db, project_id=pid, slug="auth-flow")
    assert e["holds"]["signoff"] == reviews.signoff_holds(db, project_id=pid, commit=FULL)
    assert e["holds"]["approval"] and e["holds"]["signoff"]
    assert e["blocking"] is True and e["review_level"] == "enforce"
    assert e["levels"]["security_review"] == "enforce"
    blocking = [t["key"] for t in e["todo"] if t["blocking"]]
    assert blocking and e["todo"][0]["blocking"]  # blocking rows come first
    assert e["differing_rules"] == ["r1"]


def test_enforce_would_hold_names_a_missing_review_at_advise(db, pid):  # noqa: F811
    """At advise approval_holds is empty; the preview still names the missing review."""
    _idea(db, pid, SPEC)
    _accept(db, pid)
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=True,
                                actor="user:u1")
    assert reviews.review_level(db, pid) == "advise"
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    preview = reviews.enforce_would_hold(db, pid)["holds"]
    assert any(h.startswith("auth-flow:") and "not reviewed" in h for h in preview)


def test_enforce_would_hold_names_another_spec_of_the_project(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _accept(db, pid)
    _review(db, pid, "low")
    _idea(db, pid, SPEC, slug="billing", title="Billing")
    _accept(db, pid, slug="billing")
    reviews.record_review(db, project_id=pid, slug="billing", commit=ACCEPT_COMMIT,
                          sound=["roles"], not_checked=["rates"],
                          findings=[{"severity": "high", "summary": "keys in the clear"}])
    preview = reviews.enforce_would_hold(db, pid)["holds"]
    assert any(h.startswith("billing:") and "keys in the clear" in h for h in preview)
    assert not any(h.startswith("auth-flow:") and "finding" in h for h in preview)


def test_missing_review_is_one_blocking_row_with_the_agent_action(db, pid, monkeypatch):  # noqa: F811
    _idea(db, pid, SPEC)
    _accept(db, pid)
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=True,
                                actor="user:u1")
    _level(db, pid, "enforce")
    e = _evidence(db, pid, monkeypatch)
    keys = [t["key"] for t in e["todo"]]
    assert keys.count("security_review") == 1
    assert "approval_held" not in keys
    row = next(t for t in e["todo"] if t["key"] == "security_review")
    assert row["blocking"] is True and row["who"] == "agent"
    assert e["todo"][0]["key"] == "security_review"
    assert e["holds"]["approval"] == reviews.approval_holds(db, project_id=pid, slug="auth-flow")


def test_evidence_differing_rules_empty_once_the_risk_is_accepted(db, pid, monkeypatch):  # noqa: F811
    _idea(db, pid, SPEC)
    _accept(db, pid)
    _store_differs(db, pid, FULL)
    _level(db, pid, "enforce")
    reviews.accept_verdict_risk(db, project_id=pid, slug="auth-flow", rule="r1", reason="ok",
                                until=SOON, actor="user:u1", role="owner")
    e = _evidence(db, pid, monkeypatch)
    assert e["differing_rules"] == [] and e["holds"]["signoff"] == []
