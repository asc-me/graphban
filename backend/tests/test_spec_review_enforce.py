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


def test_signoff_is_held_by_differs_at_enforce_and_released_by_accepting(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    sc.store_change_verdicts(db, project_id=pid, slug="auth-flow", commit="c1", verdicts=[
        {"rule": "r1", "verdict": "differs", "code_location": "a.py", "wrong": "code"},
        {"rule": "r2", "verdict": "not verified", "reason": "no test"}])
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
