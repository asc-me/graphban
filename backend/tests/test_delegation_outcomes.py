"""GRPH-1226: a builder handing back its lease from `review` must not pre-empt the verdict."""
from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from app.models import AttemptTelemetry, Delegation, HarnessReviewCheck, Item
from app.services import delegation as dsvc
from app.services import harness
from app.services import items as items_svc

from test_delegation import (_agent, _child, _delegate, _details, _err, _item, _mcp, _ok,  # noqa: F401
                             _linked, _stored, db, key, proj)

MIGRATION = (Path(__file__).resolve().parents[1] / "alembic" / "versions"
             / "0159_backfill_review_handin_outcomes.py")


def _handed_in(client, key, db, title):
    planner = _agent(client, key, f"planner-{title}")
    item, did, child = _linked(client, key, db, planner, title)
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome is None, "the release from review must leave the attempt open"
    return item, did


def test_release_after_hand_in_then_sign_off_is_signed_off(client, key, db):
    item, did = _handed_in(client, key, db, "so")
    reviewer = _agent(client, key, "rev-so", capabilities={"instance": "rev-so"})
    _ok(_mcp(client, key, "sign_off", {"id": item, "agent_id": reviewer,
                                        "evidence": [{"kind": "note", "detail": "read it"}]}))
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome == "signed_off"


def test_release_after_hand_in_then_bounce_is_bounced(client, key, db):
    item, did = _handed_in(client, key, db, "bo")
    reviewer = _agent(client, key, "rev-bo", capabilities={"instance": "rev-bo"})
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "reason": "no tests"}))
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome == "bounced"


def test_release_from_in_progress_is_still_released(client, key, db):
    planner = _agent(client, key, "planner-ip")
    item, did, child = _linked(client, key, db, planner, "ip")
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome == "released"


def _load_migration():
    spec = importlib.util.spec_from_file_location("m0159", MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_backfill_rewrites_preempted_rows_only_and_is_idempotent(client, key, db):
    planner = _agent(client, key, "planner-mig")
    a, did_a, _ = _linked(client, key, db, planner, "mig-a")
    b, did_b, _ = _linked(client, key, db, planner, "mig-b")
    c, did_c, _ = _linked(client, key, db, planner, "mig-c")
    t = datetime.now(timezone.utc)
    for did in (did_a, did_b, did_c):
        row = db.get(Delegation, did)
        row.outcome, row.claimed_at, row.finished_at = "released", t - timedelta(minutes=10), t
        db.add(AttemptTelemetry(id=f"at_{did[-8:]}", delegation_id=did, project_id=row.project_id,
                                item_id=row.item_id, outcome="released", capabilities=["E1"]))
    db.get(Item, c).bounce_reason = "no tests for the new path"
    for hrc, did, verdict in (("hrc_mig_a", did_a, "signed_off"), ("hrc_mig_c", did_c, "bounced")):
        db.add(HarnessReviewCheck(
            id=hrc, project_id=db.get(Delegation, did).project_id, delegation_id=did,
            item_id=db.get(Delegation, did).item_id, reviewer_agent_id="r", verdict=verdict,
            kind="confirmed", capabilities=["E1"], bounce_category=None,
            checked_at=t + timedelta(minutes=5)))
    db.commit()
    mig, bind = _load_migration(), db.connection()

    assert mig.backfill(bind, dry_run=True) == 2
    assert db.get(Delegation, did_a).outcome == "released", "dry run writes nothing"
    assert mig.backfill(bind) == 2
    assert mig.backfill(bind) == 0, "second run changes nothing more"
    db.commit(); db.expire_all()

    def tel(did):
        return db.scalars(select(AttemptTelemetry).where(AttemptTelemetry.delegation_id == did)).one()

    assert db.get(Delegation, did_a).outcome == "signed_off"
    assert db.get(Delegation, did_c).outcome == "bounced"
    assert db.get(Delegation, did_b).outcome == "released"
    assert "E1" in tel(did_b).capabilities, "an untouched release keeps its derivation"
    for did in (did_a, did_c):
        row = tel(did)
        assert "E1" not in row.capabilities, "a verdict ending is not a protocol failure"
        assert row.claim_to_finish_s == 15 * 60, "the attempt ends at the verdict"
        assert "E1" not in db.get(HarnessReviewCheck, f"hrc_mig_{'a' if did == did_a else 'c'}").capabilities
    assert tel(did_a).outcome == "signed_off" and tel(did_a).bounce_category is None
    assert tel(did_c).outcome == "bounced"
    assert tel(did_c).bounce_category == harness.bounce_category("no tests for the new path")
    assert tel(did_c).bounce_category is not None
    assert db.get(HarnessReviewCheck, "hrc_mig_c").bounce_category == tel(did_c).bounce_category


# ---- GRPH-3210: repeated red CI raises the tier --------------------------------------------

H1, H2, H3, H4 = "a1" * 20, "b2" * 20, "c3" * 20, "d4" * 20


def _mark(head):
    """What `gbfleet.until_merge.red_head_mark` writes; its own test pins the same text."""
    return f" [gbfleet red head {head[:12]} names a failing test]"


def _red(client, key, db, planner, item, head, *, tier="cheap", hold=False, named=True,
         reason="", failure_class="delivery"):
    """One attempt at `tier` that CI answered red: bounced, or (`hold`) only reopened."""
    did = _ok(_delegate(client, key, item, planner, tier=tier))["delegation_id"]
    stored = _stored(db, item)
    stored.bounce_pinned_to = stored.bounce_pinned_until = None
    db.commit()
    child = _child(client, key, planner, label=f"c-{did}", instance=did)
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))  # it exits
    text = (f"gbfleet.review_ci_red: CI red at {head[:12]} — failing check: suite."
            f"{_mark(head) if named else ''}\nFailing tests:\nsuite:\nFAILED t.py::test_x")
    if hold:
        _ok(_mcp(client, key, "update_item", {
            "id": item, "status": "next", "blocker": "", "agent_id": planner,
            "evidence": [{"kind": "note", "detail": text}]}))
    else:
        _ok(_mcp(client, key, "bounce", {
            "id": item, "agent_id": planner, "failure_class": failure_class,
            "reason": reason or f"gbfleet CI red: {text}"}))
    return did


def _tier(client, key, item):
    return _details(client, key, item)["brief"]["tier"]


def test_two_red_heads_naming_a_test_raise_the_tier_and_record_why(client, key, db):
    """The first red is a bounce and the second only reopens the item; both count. The next
    tier starts its own count, and `frontier` goes on to `s` the same way."""
    planner = _agent(client, key, "planner-red")
    item = _item(client, key, "red twice")
    _red(client, key, db, planner, item, H1)
    assert _tier(client, key, item) == {"value": "cheap", "basis": "previous"}, "one is not two"
    held = _red(client, key, db, planner, item, H2, hold=True)
    assert _tier(client, key, item) == {
        "value": "frontier", "basis": "red_ci", "red_heads": [H1[:12], H2[:12]]}
    row = db.get(Delegation, held); db.refresh(row)
    assert row.outcome is None and H2[:12] in row.bounce_reason

    raised = _red(client, key, db, planner, item, H3, tier="frontier")
    row = db.get(Delegation, raised); db.refresh(row)
    assert (row.requested_tier, row.tier_basis) == ("frontier", "red_ci")
    assert _tier(client, key, item) == {"value": "frontier", "basis": "previous"}

    _red(client, key, db, planner, item, H4, tier="frontier", hold=True)
    assert _tier(client, key, item)["value"] == "s"
    did = _ok(_delegate(client, key, item, planner, tier="s"))["delegation_id"]
    assert db.get(Delegation, did).tier_basis == "red_ci"


def test_the_same_head_red_twice_is_one_verdict(client, key, db):
    planner = _agent(client, key, "planner-same")
    item = _item(client, key, "same head")
    _red(client, key, db, planner, item, H1)
    _red(client, key, db, planner, item, H1, hold=True)
    assert _tier(client, key, item) == {"value": "cheap", "basis": "previous"}


def test_a_red_that_names_no_test_and_a_conflict_do_not_count(client, key, db):
    planner = _agent(client, key, "planner-none")
    item = _item(client, key, "killed and conflicted")
    _red(client, key, db, planner, item, H1)
    _red(client, key, db, planner, item, H2, named=False)
    _red(client, key, db, planner, item, H3, named=False, hold=True)
    _red(client, key, db, planner, item, H4, reason="gbfleet: conflicts with origin/main")
    assert _tier(client, key, item) == {"value": "cheap", "basis": "previous"}


def test_only_the_first_line_of_a_red_hold_note_is_read(client, key, db):
    """A log that prints a mark, or a note gbfleet did not write, adds no head."""
    assert dsvc.red_heads(f"lead\nFAILED t.py::x{_mark(H1)}") == set()
    planner = _agent(client, key, "planner-note")
    item = _item(client, key, "stray note")
    _red(client, key, db, planner, item, H1)
    did = _red(client, key, db, planner, item, H2, hold=True, named=False)
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": planner, "evidence": [
        {"kind": "note", "detail": f"I read{_mark(H3)} earlier"}]}))
    row = db.get(Delegation, did); db.refresh(row)
    assert not row.bounce_reason
    assert _tier(client, key, item)["basis"] == "previous"


def test_a_hold_then_a_bounce_on_one_attempt_keeps_both_heads(client, key, db):
    """The author of a held head may take the item back under the same delegation."""
    planner = _agent(client, key, "planner-both")
    item = _item(client, key, "hold then bounce")
    did = _red(client, key, db, planner, item, H1, hold=True)
    child = db.get(Delegation, did).agent_id
    _stored(db, item)  # the hold came in on another session
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": planner, "failure_class": "delivery",
                                     "reason": f"gbfleet CI red: x{_mark(H2)}"}))
    assert _tier(client, key, item)["red_heads"] == [H1[:12], H2[:12]]


def test_the_servers_own_red_bounce_counts_when_its_receipt_names_a_test():
    lead = f"gbfleet CI red: suite_green failed at {H1[:12]}, the head reviewers held for CI (x)"
    assert dsvc.red_heads(f"{lead} — failing: a; first failing tests: t.py::x") == {H1[:12]}
    assert dsvc.red_heads(f"{lead} — failing: a; timed out: suite") == set()


def test_a_pinned_tier_outranks_repeated_red_ci(client, key, db):
    planner = _agent(client, key, "planner-pin")
    item = _item(client, key, "pinned cheap")
    did = _red(client, key, db, planner, item, H1, hold=True)
    child = db.get(Delegation, did).agent_id
    _stored(db, item)  # the hold came in on another session
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": planner, "needs_tier": "cheap",
                                     "failure_class": "delivery", "reason": "stay cheap"}))
    _red(client, key, db, planner, item, H2, hold=True)
    assert _tier(client, key, item) == {"value": "cheap", "basis": "needs_tier"}
    did = _ok(_delegate(client, key, item, planner, tier="cheap"))["delegation_id"]
    assert db.get(Delegation, did).tier_basis is None


def test_red_heads_at_s_stay_at_s_and_spend_no_capped_attempt(client, key, db):
    """`s` has no tier above it, and the S cap still counts work failures only."""
    planner = _agent(client, key, "planner-s")
    item = _item(client, key, "red at s")
    for head in (H1, H2):
        _red(client, key, db, planner, item, head, tier="s")
    assert _tier(client, key, item) == {"value": "s", "basis": "previous"}
    for n in (1, 2):
        _red(client, key, db, planner, item, H3, tier="s", failure_class="work",
             reason=f"S miss {n}")
    err = _err(_delegate(client, key, item, planner, tier="s"))
    assert "s_attempt_cap=2" in err["message"] and "S miss 1" in err["message"]
