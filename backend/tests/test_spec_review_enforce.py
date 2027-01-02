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
from app.services import documents as docs
from app.services import prds as prd_svc
from app.services import spec_checks as sc
from app.services import spec_reviews as reviews
from tests.prd_approve import approve
from tests.test_documents import (  # noqa: F401
    ACCEPT_COMMIT, BODY as PRD_BODY, _SPEC_DIAGRAM, _accept, _idea, db, pid)
from tests.test_prd_close import _defer_all

SPEC = ("## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\n- only an admin can delete\n")
SOON = datetime.now(timezone.utc) + timedelta(days=30)


def _review(db, pid, severity):
    reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                          sound=["roles"], not_checked=["rates"], independent=True,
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


def test_not_independent_review_is_the_same_one_blocking_row(db, pid, monkeypatch):  # noqa: F811
    """GRPH-3796's hold folds into the row a missing review uses: one Blocking row, no
    separate approval_held row, and the row says why."""
    _idea(db, pid, SPEC)
    _accept(db, pid)
    _required(db, pid)
    _row(db, pid, independent=False)
    e = _evidence(db, pid, monkeypatch)
    assert e["holds"]["approval"] == [reviews.NOT_INDEPENDENT_HOLD]
    assert e["holds"]["approval"] == reviews.approval_holds(db, project_id=pid, slug="auth-flow")
    keys = [t["key"] for t in e["todo"]]
    assert keys.count("security_review") == 1 and "approval_held" not in keys
    row = e["todo"][0]
    assert row["key"] == "security_review" and row["blocking"] is True
    assert row["who"] == "agent" and row["why"] == reviews.NOT_INDEPENDENT_HOLD
    assert e["blocking"] is True and e["security_review"]["not_independent"] is True
    # At advise the row stays, says the review is not independent, and blocks nothing.
    _level(db, pid, "advise")
    e = _evidence(db, pid, monkeypatch)
    row = next(t for t in e["todo"] if t["key"] == "security_review")
    assert not row.get("blocking") and "not independent" in row["why"]
    assert e["blocking"] is False and e["holds"]["approval"] == []


def test_evidence_differing_rules_empty_once_the_risk_is_accepted(db, pid, monkeypatch):  # noqa: F811
    _idea(db, pid, SPEC)
    _accept(db, pid)
    _store_differs(db, pid, FULL)
    _level(db, pid, "enforce")
    reviews.accept_verdict_risk(db, project_id=pid, slug="auth-flow", rule="r1", reason="ok",
                                until=SOON, actor="user:u1", role="owner")
    e = _evidence(db, pid, monkeypatch)
    assert e["differing_rules"] == [] and e["holds"]["signoff"] == []


# GRPH-3796: at enforce a review that is not independent does not count as the required one.
from app.models import Agent, SpecReview  # noqa: E402


def _required(db, pid, level="enforce"):
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=True,
                                actor="user:u1")
    _level(db, pid, level)


def _row(db, pid, *, independent, reviewer="", age=0):
    from app.services import documents as docs
    rows = docs._spec_rows(db, pid, "auth-flow")
    db.add(SpecReview(
        id=f"SR-t{age}{int(independent)}", project_id=pid, slug="auth-flow",
        spec_version=docs.spec_label(rows[-1]), commit=ACCEPT_COMMIT, reviewer=reviewer,
        sound=["x"], not_checked=["y"], independent=independent,
        created_at=datetime.now(timezone.utc) - timedelta(minutes=age)))
    db.commit()


def test_not_independent_review_holds_at_enforce_independent_releases_advise_refuses_none(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _row(db, pid, independent=False)
    _required(db, pid, "advise")
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    _level(db, pid, "enforce")
    holds = reviews.approval_holds(db, project_id=pid, slug="auth-flow")
    assert holds and "not independent" in holds[0]
    _row(db, pid, independent=True, age=5)  # older, but independent: still released
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []


def test_a_newer_not_independent_review_does_not_hide_an_earlier_independent_one(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _required(db, pid)
    _row(db, pid, independent=True, age=10)
    _row(db, pid, independent=False, age=0)
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []


def test_a_review_sharing_only_vendor_and_model_is_shown_as_such_and_counts(db, pid):  # noqa: F811
    caps = {"vendor": "anthropic", "model": "opus", "tier": "frontier"}
    db.add(Agent(id="a-author", project_id=pid, number=1, capabilities=caps))
    db.add(Agent(id="a-rev", project_id=pid, number=2, capabilities=caps))
    db.commit()
    _idea(db, pid, SPEC, by="a-author")
    _required(db, pid)
    out = reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                                sound=["a"], not_checked=["b"], agent=db.get(Agent, "a-rev"))
    assert out["independent"] is False
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []


def test_a_same_key_review_holds_at_enforce(db, pid):  # noqa: F811
    from sqlalchemy import select
    from app.models import ApiKey, User

    user = db.scalars(select(User)).first()
    assert user is not None
    key = ApiKey(id="k-same-3796", user_id=user.id, project_id=pid,
                 prefix="gb_sk_s", hashed_key="h")
    db.add(key)
    db.flush()
    db.add(Agent(id="a-author", project_id=pid, number=1, api_key_id=key.id,
                 capabilities={"vendor": "anthropic", "model": "opus", "tier": "frontier"}))
    db.add(Agent(id="a-rev", project_id=pid, number=2, api_key_id=key.id,
                 capabilities={"vendor": "xai", "model": "grok-4.7", "tier": "frontier"}))
    db.commit()
    _idea(db, pid, SPEC, by="a-author")
    _required(db, pid, "advise")
    out = reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                                sound=["a"], not_checked=["b"], agent=db.get(Agent, "a-rev"))
    assert out["independent"] is False
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    _level(db, pid, "enforce")
    holds = reviews.approval_holds(db, project_id=pid, slug="auth-flow")
    assert holds and "not independent" in holds[0]


def _waiting(db, pid):
    return [r for r in reviews.waiting(db, project_id=pid)["wanted"] if r["slug"] == "auth-flow"]


def test_a_held_spec_is_waiting_until_an_independent_review_clears_both(db, pid):  # noqa: F811
    """GRPH-3796: the hold has a way out. A spec whose only review of its newest version is on
    a shared key is held at enforce AND is in `waiting`, so a reviewer is started for it; an
    independent review clears both."""
    from sqlalchemy import select
    from app.models import ApiKey, User

    user = db.scalars(select(User)).first()
    shared = ApiKey(id="k-shared-3796", user_id=user.id, project_id=pid,
                    prefix="gb_sk_a", hashed_key="h1")
    other = ApiKey(id="k-other-3796", user_id=user.id, project_id=pid,
                   prefix="gb_sk_b", hashed_key="h2")
    db.add_all([shared, other])
    db.flush()
    db.add(Agent(id="a-author", project_id=pid, number=1, api_key_id=shared.id,
                 capabilities={"vendor": "anthropic", "model": "opus", "tier": "frontier"}))
    db.add(Agent(id="a-same-key", project_id=pid, number=2, api_key_id=shared.id,
                 capabilities={"vendor": "xai", "model": "grok-4.7", "tier": "frontier"}))
    db.add(Agent(id="a-apart", project_id=pid, number=3, api_key_id=other.id,
                 capabilities={"vendor": "xai", "model": "grok-4.7", "tier": "frontier"}))
    db.commit()
    _idea(db, pid, SPEC, by="a-author")
    _required(db, pid)
    before = _waiting(db, pid)
    assert [r["slug"] for r in before] == ["auth-flow"]  # no review yet

    out = reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                                sound=["a"], not_checked=["b"], agent=db.get(Agent, "a-same-key"))
    assert out["independent"] is False
    holds = reviews.approval_holds(db, project_id=pid, slug="auth-flow")
    assert holds and "not independent" in holds[0]
    # Still waiting, on the same row: the watcher's back-off for a reviewer that ended with
    # its spec still waiting is keyed on this slug and version, so it is not started again
    # at once (fleet `test_a_review_that_ended_without_a_result_waits_out_its_back_off`).
    assert _waiting(db, pid) == before
    version = before[0]["spec_version"]
    assert reviews.review_standing(db, project_id=pid, slug="auth-flow",
                                   version=version) == reviews.NOT_INDEPENDENT

    out = reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                                sound=["a"], not_checked=["b"], agent=db.get(Agent, "a-apart"))
    assert out["independent"] is True
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    assert _waiting(db, pid) == []
    assert reviews.review_standing(db, project_id=pid, slug="auth-flow",
                                   version=version) == reviews.COUNTS


def test_waiting_and_the_hold_agree_when_a_newer_review_does_not_count(db, pid):  # noqa: F811
    """An earlier independent review is not hidden from `waiting` by a newer one that does not
    count, and a review sharing only the vendor and model takes the spec off the list."""
    _idea(db, pid, SPEC)
    _required(db, pid)
    _row(db, pid, independent=True, age=10)
    _row(db, pid, independent=False, age=0)
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    assert _waiting(db, pid) == []


def test_waiting_lists_a_not_independent_review_at_advise_too(db, pid):  # noqa: F811
    """`waiting` does not read the level: advise refuses nothing, and the review is still wanted."""
    _idea(db, pid, SPEC)
    _row(db, pid, independent=False)
    _required(db, pid, "advise")
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    assert [r["slug"] for r in _waiting(db, pid)] == ["auth-flow"]


def test_an_accepted_risk_past_its_end_date_holds_the_next_approval_only(db, pid):  # noqa: F811
    _idea(db, pid, SPEC)
    _review(db, pid, "critical")
    fid = reviews.security_review(db, project_id=pid, slug="auth-flow")["findings"][0]["id"]
    reviews.set_finding_state(db, project_id=pid, slug="auth-flow", finding_id=fid,
                              state="accepted", actor="user:u1", role="owner",
                              reason="known", until=SOON)
    _level(db, pid, "enforce")
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow") == []
    approved = _accept(db, pid)["status"]
    prd = prd_svc.create_prd(db, title="Cites auth", project_id=pid,
                             body=PRD_BODY + "\n\nRelies on @spec:auth-flow.\n")
    approve(db, prd)
    cited = [s for s in docs.specs_for_prd(db, prd.id, pid) if s["slug"] == "auth-flow"]
    assert cited and cited[0]["relation"] == "relies"
    prd_svc.close_prd(db, prd, dispositions=_defer_all(db, prd), closed_by="user:1")
    db.refresh(prd)
    closed_status, closed_record = prd.status, dict(prd.close_record)
    assert closed_status == "closed"
    from app.models import SpecFinding
    f = db.get(SpecFinding, fid)
    f.accepted_until = datetime.now(timezone.utc) - timedelta(days=1)
    db.commit()
    shown = reviews.security_review(db, project_id=pid, slug="auth-flow")["findings"][0]
    assert shown["state"] == "open" and shown["accepted_by"] == "user:u1"
    assert shown["accepted_reason"] == "known"
    assert reviews.approval_holds(db, project_id=pid, slug="auth-flow")
    assert docs._spec_rows(db, pid, "auth-flow")[-1].status == approved
    db.refresh(prd)
    assert prd.status == closed_status == "closed"
    assert prd.close_record == closed_record
