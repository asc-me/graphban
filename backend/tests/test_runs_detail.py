"""Runs S3 (GRPH-2216): GET /api/runs/{id} — timeline, children and left-behind checks.

Sabotage: make `left_behind` swallow a raising check as "found nothing" and the raise test
fails; drop the `expired` branch in `_timeline` and the expiry test fails.

GRPH-2225 sabotage: drop the ledger read of a `claim_review` call's item and the review test
fails; count a review/in-progress branch, or one with an evidence PR receipt, as orphaned and
the orphan test fails; drop the delegation / launch-record fallback in `_children` and the
declared-nothing child test fails.

GRPH-2242 sabotage: keep a `claim_review` nothing names in the timeline and the empty-queue
test fails; drop the verdict read in `_children` and the review-child tests fail.

GRPH-2243 sabotage: drop the review-claim read in `_children` and the no-verdict test fails.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import (
    Agent,
    AgentCall,
    ApiKey,
    AttemptTelemetry,
    Delegation,
    Item,
    Run,
    utcnow,
)
from app.services import fleet as fleet_svc
from app.services import runs as runs_svc


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "RunsDetail"}, headers=auth).json()["id"]


def _seeded(db, proj, *, started_days=0):
    seat = fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave="w", minted_by="GRPH-A1")[0]
    run = db.get(Run, seat.run_id)
    run.started_at = utcnow() - timedelta(days=started_days)
    db.add(Agent(id="GRPH-A9", number=9, project_id=proj, enrolment_id=seat.id,
                 last_seen_at=utcnow()))
    db.commit()
    return run, seat


def _get(client, auth, proj, run_id):
    r = client.get(f"/api/runs/{run_id}", params={"project_id": proj}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_children_and_clean_left_behind(client, db, auth, proj):
    run, seat = _seeded(db, proj)
    db.add(AttemptTelemetry(id="at1", enrolment_id=seat.id, project_id=proj, vendor="anthropic",
                            model="sonnet", wall_seconds=90, outcome="signed_off"))
    db.commit()
    body = _get(client, auth, proj, run.id)
    assert body["children"][0]["vendor"] == "anthropic"
    assert body["children"][0]["wall_seconds"] == 90 and body["children"][0]["outcome"] == "signed_off"
    assert body["left_behind"]["nothing_left_behind"] is True
    assert all(c["result"] == "ran, found nothing" for c in body["left_behind"]["checks"])


def test_timeline_and_found_checks(client, db, auth, proj):
    run, seat = _seeded(db, proj)
    from app.models import User
    key = ApiKey(id="k1", user_id=db.query(User).first().id, project_id=proj, prefix="gb_sk_x",
                 hashed_key="h")
    db.add(key)
    db.flush()
    db.add(AgentCall(project_id=proj, agent_id="GRPH-A9", api_key_id=key.id,
                         tool="claim_next", target="GRPH-1"))
    db.add(Item(id="GRPH-1", number=1, project_id=proj, title="x", status="review", built_by="GRPH-A9",
                branch="gb/x"))
    db.add(Item(id="GRPH-2", number=2, project_id=proj, title="y", status="blocked",
                built_by="GRPH-A9", branch="gb/y"))
    db.commit()
    body = _get(client, auth, proj, run.id)
    assert [e["kind"] for e in body["timeline"]["events"]] == ["claim"]
    by = {c["name"]: c for c in body["left_behind"]["checks"]}
    assert by["orphaned_branches"]["found"] == ["GRPH-2: gb/y"]
    assert by["unsigned_reviews"]["result"] == "ran, found 1"
    assert body["left_behind"]["nothing_left_behind"] is False


def test_call_detail_past_retention_reads_expired(client, db, auth, proj):
    run, _ = _seeded(db, proj, started_days=30)
    body = _get(client, auth, proj, run.id)
    assert body["timeline"]["call_detail"] == "call detail expired"
    assert body["timeline"]["note"] == "call detail expired"


def test_a_raising_check_is_could_not_run_not_nothing(client, db, auth, proj, monkeypatch):
    run, _ = _seeded(db, proj)

    def boom(*a, **k):
        raise RuntimeError("CI pull refused (403)")
    monkeypatch.setitem(runs_svc.CHECKS, "red_ci", boom)
    body = _get(client, auth, proj, run.id)
    by = {c["name"]: c for c in body["left_behind"]["checks"]}
    assert by["red_ci"]["result"] == "could not run: CI pull refused (403)"
    assert by["orphaned_branches"]["result"] == "ran, found nothing"
    assert body["left_behind"]["nothing_left_behind"] is False


def test_unknown_run_is_404(client, auth, proj):
    r = client.get("/api/runs/nope", params={"project_id": proj}, headers=auth)
    assert r.status_code == 404


def _key(db, proj):
    from app.models import User
    key = ApiKey(id="k1", user_id=db.query(User).first().id, project_id=proj, prefix="gb_sk_x",
                 hashed_key="h")
    db.add(key)
    db.flush()
    return key


PR = "https://github.com/o/r/pull/{}"


def _pr_receipt(n):
    return [{"kind": "url", "url": PR.format(n), "detail": "draft PR opened by gbfleet"}]


def test_orphaned_branches_are_only_dead_work(client, db, auth, proj):
    run, _ = _seeded(db, proj)
    rows = [("GRPH-11", "review", []), ("GRPH-12", "in_progress", []),
            ("GRPH-13", "blocked", _pr_receipt(13)),  # open PR: live
            ("GRPH-14", "blocked", []),               # blocked, no PR: orphan
            ("GRPH-15", "next", [])]                  # abandoned, no PR: orphan
    for n, (id_, st, ev) in enumerate(rows):
        db.add(Item(id=id_, number=11 + n, project_id=proj, title=id_, status=st,
                    built_by="GRPH-A9", branch=f"gb/{id_}", evidence=ev))
    db.commit()
    by = {c["name"]: c for c in _get(client, auth, proj, run.id)["left_behind"]["checks"]}
    assert by["orphaned_branches"]["found"] == ["GRPH-14: gb/GRPH-14", "GRPH-15: gb/GRPH-15"]


def test_review_entries_name_their_item_and_what_happened(client, db, auth, proj):
    run, _ = _seeded(db, proj)
    key = _key(db, proj)
    t0 = utcnow() - timedelta(minutes=10)
    db.add(Item(id="GRPH-21", number=21, project_id=proj, title="a", status="done"))
    db.add(Item(id="GRPH-22", number=22, project_id=proj, title="b", status="review",
                review_claimed_by="GRPH-A9"))
    calls = [("claim_review", ""), ("sign_off", "GRPH-21"), ("claim_review", ""),
             ("bounce", "GRPH-21"), ("claim_review", "")]
    for n, (tool, target) in enumerate(calls):
        db.add(AgentCall(project_id=proj, agent_id="GRPH-A9", api_key_id=key.id, tool=tool,
                         target=target, ts=t0 + timedelta(minutes=n)))
    db.commit()
    events = _get(client, auth, proj, run.id)["timeline"]["events"]
    assert [(e["action"], e["item"]) for e in events] == [
        ("claimed for review", "GRPH-21"), ("signed off", "GRPH-21"),
        ("claimed for review", "GRPH-21"), ("bounced", "GRPH-21"),
        ("claimed for review", "GRPH-22")]
    assert events[1]["kind"] == "merge"


def test_review_claim_with_nothing_in_the_ledger_is_not_an_event(client, db, auth, proj):
    run, _ = _seeded(db, proj)
    key = _key(db, proj)
    db.add(AgentCall(project_id=proj, agent_id="GRPH-A9", api_key_id=key.id,
                     tool="claim_review", target=""))
    db.commit()
    assert _get(client, auth, proj, run.id)["timeline"]["events"] == []


def test_empty_claim_review_after_a_sign_off_is_not_a_claim(client, db, auth, proj):
    """GRPH-2242: a reviewer signs off, calls claim_review on an empty queue (claimed: false,
    ok=True). The timeline holds the claim and the sign-off, and no trailing claim."""
    run, _ = _seeded(db, proj)
    key = _key(db, proj)
    t0 = utcnow() - timedelta(minutes=10)
    db.add(Item(id="GRPH-41", number=41, project_id=proj, title="a", status="done"))
    calls = [("claim_review", ""), ("sign_off", "GRPH-41"), ("claim_review", "")]
    for n, (tool, target) in enumerate(calls):
        db.add(AgentCall(project_id=proj, agent_id="GRPH-A9", api_key_id=key.id, tool=tool,
                         target=target, ts=t0 + timedelta(minutes=n)))
    db.commit()
    events = _get(client, auth, proj, run.id)["timeline"]["events"]
    assert [(e["action"], e["item"]) for e in events] == [
        ("claimed for review", "GRPH-41"), ("signed off", "GRPH-41")]


def _review_child(db, proj, *, caps=None, verdicts=()):
    run, seat = _seeded(db, proj)
    key = _key(db, proj)
    agent = db.get(Agent, "GRPH-A9")
    agent.capabilities = caps or {}
    t0 = utcnow() - timedelta(minutes=10)
    for n, (tool, target) in enumerate(verdicts):
        db.add(Item(id=target, number=50 + n, project_id=proj, title=target, status="done"))
        db.add(AgentCall(project_id=proj, agent_id="GRPH-A9", api_key_id=key.id, tool=tool,
                         target=target, ts=t0 + timedelta(minutes=n)))
    db.add(AttemptTelemetry(id="at-r", enrolment_id=seat.id, project_id=proj))
    db.commit()
    return run


def test_review_child_reads_item_and_outcome_from_its_verdict(client, db, auth, proj):
    run = _review_child(db, proj, caps={"vendor": "anthropic", "model": "opus"},
                        verdicts=[("sign_off", "GRPH-51")])
    child = _get(client, auth, proj, run.id)["children"][0]
    assert (child["item_id"], child["outcome"], child["model"]) == ("GRPH-51", "signed_off", "opus")


def test_review_child_that_bounced_reads_bounced(client, db, auth, proj):
    run = _review_child(db, proj, verdicts=[("bounce", "GRPH-52")])
    child = _get(client, auth, proj, run.id)["children"][0]
    assert (child["item_id"], child["outcome"]) == ("GRPH-52", "bounced")


def test_review_child_with_no_source_reads_not_recorded(client, db, auth, proj):
    run = _review_child(db, proj)
    child = _get(client, auth, proj, run.id)["children"][0]
    assert (child["item_id"], child["outcome"], child["model"]) == (
        "not recorded", "not recorded", "not recorded")


def test_declared_nothing_child_reads_its_delegation_and_launch(client, db, auth, proj):
    run, seat = _seeded(db, proj)
    db.add(Agent(id="GRPH-A1", number=1, project_id=proj, last_seen_at=utcnow()))
    db.add(Item(id="GRPH-31", number=31, project_id=proj, title="c", status="review"))
    db.flush()
    db.add(Delegation(id="d1", project_id=proj, item_id="GRPH-31", delegated_by="GRPH-A1",
                      agent_id="GRPH-A9", linked_by="seat", lane="backend",
                      requested_tier="frontier", declared_model="opus"))
    db.add(AttemptTelemetry(id="at2", enrolment_id=seat.id, delegation_id="d1", project_id=proj,
                            adapter_launched="claude", outcome="signed_off"))
    db.commit()
    child = _get(client, auth, proj, run.id)["children"][0]
    assert (child["vendor"], child["model"], child["item_id"]) == ("anthropic", "opus", "GRPH-31")


def _claimed_and_left(db, proj, *, held=None):
    """GRPH-2243: a review seat calls claim_review and exits with no sign_off or bounce.
    `held` is the item it still holds in review; None is an empty queue."""
    run, seat = _seeded(db, proj)
    key = _key(db, proj)
    if held:
        db.add(Item(id=held, number=70, project_id=proj, title=held, status="review",
                    review_claimed_by="GRPH-A9"))
    db.add(AgentCall(project_id=proj, agent_id="GRPH-A9", api_key_id=key.id,
                     tool="claim_review", target="", ts=utcnow() - timedelta(minutes=5)))
    db.add(AttemptTelemetry(id="at-n", enrolment_id=seat.id, project_id=proj))
    db.commit()
    return run


def test_review_child_with_no_verdict_names_what_it_claimed(client, db, auth, proj):
    run = _claimed_and_left(db, proj, held="GRPH-70")
    body = _get(client, auth, proj, run.id)
    child = body["children"][0]
    assert (child["item_id"], child["outcome"]) == ("GRPH-70", "no verdict")
    # The same item the timeline names for that claim.
    assert [(e["action"], e["item"]) for e in body["timeline"]["events"]] == [
        ("claimed for review", "GRPH-70")]


def test_review_child_that_claimed_nothing_keeps_not_recorded(client, db, auth, proj):
    run = _claimed_and_left(db, proj)
    child = _get(client, auth, proj, run.id)["children"][0]
    assert (child["item_id"], child["outcome"]) == ("not recorded", "not recorded")
