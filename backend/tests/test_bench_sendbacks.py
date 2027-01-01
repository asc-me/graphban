"""Send-back pairs for review tasks (GRPH-3725): read from harness_review_checks."""
from datetime import datetime, timedelta, timezone

import pytest

from app.models import Agent, Delegation, HarnessReviewCheck, Item


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Pairs"}, headers=auth).json()["id"]


T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)


def _item(client, auth, db, proj, title, *, status="done", pr=None, description=""):
    iid = client.post("/api/items", json={"project_id": proj, "title": title,
                                          "description": description}, headers=auth).json()["id"]
    row = db.get(Item, iid)
    row.status = status
    if pr:
        row.pr = {"url": pr}
    db.commit()
    return iid


_n = [0]


def _check(db, proj, iid, verdict, commit, minutes, *, reviewer_model="opus",
           delegation_id=None):
    _n[0] += 1
    db.add(HarnessReviewCheck(
        id=f"hrc_pair_{_n[0]}", project_id=proj,
        delegation_id=delegation_id or f"d_pair_{_n[0]}", item_id=iid,
        reviewer_agent_id="r", reviewer_model=reviewer_model, verdict=verdict,
        kind="confirmed", head_commit=commit,
        verdict_at=T0 + timedelta(minutes=minutes)))
    db.commit()


def _delegation(db, proj, iid, did, *, failure_class=None, bounce_reason=""):
    if db.get(Agent, "a_pair") is None:
        db.add(Agent(id="a_pair", project_id=proj, number=1, label="planner"))
        db.commit()
    db.add(Delegation(id=did, project_id=proj, item_id=iid, delegated_by="a_pair",
                      lane="backend", requested_tier="cheap", outcome="bounced",
                      failure_class=failure_class, bounce_reason=bounce_reason))
    db.commit()


def _pairs(client, auth, proj, **q):
    r = client.get("/api/bench/sendback-pairs", params={"project_id": proj, **q}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["pairs"]


def test_a_sent_back_then_signed_off_ticket_is_a_pair(client, auth, proj, db):
    iid = _item(client, auth, db, proj, "Fix the thing", pr="https://github.com/o/r/pull/77",
                description="Make it work.\n\n## Acceptance\n- it works\n- it is fast\n")
    _check(db, proj, iid, "bounced", "aaa111", 1)
    _check(db, proj, iid, "signed_off", "bbb222", 5)
    [p] = _pairs(client, auth, proj)
    assert (p["sent_back"], p["signed_off"], p["item"]) == ("aaa111", "bbb222", iid)
    assert p["title"] == "Fix the thing" and p["pr_number"] == 77
    assert p["acceptance"] == ["it works", "it is fast"] and "Make it work." in p["description"]


def test_no_pair_without_a_later_sign_off_at_another_commit(client, auth, proj, db):
    first = _item(client, auth, db, proj, "first time")
    _check(db, proj, first, "signed_off", "c1", 1)
    open_ = _item(client, auth, db, proj, "not signed off yet", status="next")
    _check(db, proj, open_, "bounced", "c2", 1)
    unsigned_done = _item(client, auth, db, proj, "bounced only")
    _check(db, proj, unsigned_done, "bounced", "c3", 1)
    same = _item(client, auth, db, proj, "same commit")
    _check(db, proj, same, "bounced", "c4", 1)
    _check(db, proj, same, "signed_off", "c4", 2)
    before = _item(client, auth, db, proj, "signed off before the bounce")
    _check(db, proj, before, "signed_off", "c5", 1)
    _check(db, proj, before, "bounced", "c6", 2)
    assert _pairs(client, auth, proj) == []


def test_newest_sign_off_and_newest_first_with_limit(client, auth, proj, db):
    a = _item(client, auth, db, proj, "a")
    _check(db, proj, a, "bounced", "a1", 1)
    _check(db, proj, a, "signed_off", "a2", 2)
    _check(db, proj, a, "signed_off", "a3", 3)
    b = _item(client, auth, db, proj, "b")
    _check(db, proj, b, "bounced", "b1", 10)
    _check(db, proj, b, "signed_off", "b2", 11)
    got = _pairs(client, auth, proj)
    assert [(p["sent_back"], p["signed_off"]) for p in got] == [("b1", "b2"), ("a1", "a3")]
    assert [p["title"] for p in _pairs(client, auth, proj, limit=1)] == ["b"]


def test_a_red_ci_or_undeclared_bounce_is_not_a_pair(client, auth, proj, db):
    delivery = _item(client, auth, db, proj, "red CI delivery")
    _delegation(db, proj, delivery, "d_delivery", failure_class="delivery",
                bounce_reason="gbfleet CI red: tests failed")
    _check(db, proj, delivery, "bounced", "d1", 1, delegation_id="d_delivery")
    _check(db, proj, delivery, "signed_off", "d2", 2)
    older = _item(client, auth, db, proj, "older undeclared")
    _check(db, proj, older, "bounced", "e1", 1, reviewer_model="undeclared")
    _check(db, proj, older, "signed_off", "e2", 2)
    prefix = _item(client, auth, db, proj, "red CI prefix")
    _delegation(db, proj, prefix, "d_prefix", bounce_reason="gbfleet CI red: backend")
    _check(db, proj, prefix, "bounced", "f1", 1, delegation_id="d_prefix")
    _check(db, proj, prefix, "signed_off", "f2", 2)
    kept = _item(client, auth, db, proj, "reviewer bounce")
    _delegation(db, proj, kept, "d_work", failure_class="work",
                bounce_reason="the test does not cover the empty list")
    _check(db, proj, kept, "bounced", "g1", 1, delegation_id="d_work")
    _check(db, proj, kept, "signed_off", "g2", 2)
    got = _pairs(client, auth, proj)
    assert [(p["item"], p["sent_back"], p["signed_off"]) for p in got] == [(kept, "g1", "g2")]


def test_a_key_without_access_cannot_read_the_pairs(client, auth, proj, db):
    other = client.post("/api/projects", json={"name": "Other"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "scoped", "scopes": ["read"],
                                             "project_id": other}, headers=auth).json()["plaintext"]
    r = client.get(f"/api/bench/sendback-pairs?project_id={proj}", headers={"X-API-Key": key})
    assert r.status_code == 404
