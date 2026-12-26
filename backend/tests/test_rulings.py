"""The arbiter's recommendation record (GRPH-3107, GRPH-P153 "Recommendation record")."""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import Agent, MemoryShard, Ruling, utcnow
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import rulings
from app.services import waits


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _pair(db, *, holder="GRPH-A1", options=("redis", "postgres")):
    original = items_svc.create_item(db, project_id="core", title="feature", status="in_progress")
    original.claimed_by, original.claimed_at = holder, utcnow()
    wait = items_svc.create_item(db, project_id="core", title="which store?", status="blocked",
                                 question="Which store?", options=list(options))
    links_svc.create_link(db, a=original.id, b=wait.id, type_="dependency", project_id="core")
    items_svc.update_item(db, original.id, status="blocked")
    db.refresh(original)
    return original, wait


def _shard(db, sid="m_store"):
    db.add(MemoryShard(id=sid, project_id="core", text="we run postgres everywhere",
                       status="published"))
    db.commit()
    return sid


def test_a_recommendation_records_every_field_and_the_model(db):
    _, wait = _pair(db)
    db.add(Agent(id="GRPH-A9", project_id="core", number=9,
                 capabilities={"vendor": "anthropic", "model": "opus"}))
    db.commit()
    sid = _shard(db)
    out = rulings.recommend(
        db, wait.key, agent="GRPH-A9", option="postgres", reason="one store to run",
        would_change="a cache-only workload",
        sources=[{"kind": "memory", "ref": sid, "quote": "postgres everywhere"}])
    r = out["ruling"]
    assert (r["kind"], r["option"], r["reason"], r["would_change"]) == (
        "recommend", "postgres", "one store to run", "a cache-only workload")
    assert r["sources"] == [{"kind": "memory", "ref": sid, "quote": "postgres everywhere"}]
    assert (r["agent_id"], r["model"]) == ("GRPH-A9", "opus")
    assert r["question"] == "Which store?" and r["options"] == ["redis", "postgres"]
    assert r["question_version"] == rulings.question_version(wait)
    assert r["out_of_date"] is False and r["nothing_recorded"] == ""


def test_a_source_that_does_not_resolve_is_refused(db):
    _, wait = _pair(db)
    for bad in ({"kind": "memory", "ref": "m_nope"}, {"kind": "prd", "ref": "PRD-999"},
                {"kind": "decision", "ref": wait.key}, {"kind": "rumour", "ref": "x"}):
        with pytest.raises(rulings.SourceRefused):
            rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                              sources=[bad])
    assert db.query(Ruling).count() == 0


def test_no_source_is_refused_unless_it_says_nothing_recorded_decides(db):
    _, wait = _pair(db)
    with pytest.raises(rulings.SourceRefused, match="nothing recorded"):
        rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="fast")
    assert db.query(Ruling).count() == 0
    out = rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="fast",
                            nothing_recorded=True)
    assert out["ruling"]["nothing_recorded"] == rulings.NOTHING_RECORDED
    assert out["ruling"]["sources"] == []


def test_a_second_recommendation_on_the_same_version_is_refused(db):
    _, wait = _pair(db)
    rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                      nothing_recorded=True)
    with pytest.raises(rulings.AlreadyRecommended):
        rulings.recommend(db, wait.id, agent="GRPH-A3", option="postgres", reason="r",
                          sources=[{"kind": "session", "quote": "said postgres"}])
    with pytest.raises(rulings.AlreadyRecommended):
        rulings.recommend(db, wait.id, agent="GRPH-A3", kind="decline", reason="a person's")
    assert db.query(Ruling).count() == 1


def test_recording_changes_nothing_else(db):
    original, wait = _pair(db)
    before = (wait.status, dict(wait.decision), list(wait.tags), wait.claimed_by,
              original.status, original.claimed_by)
    rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                      nothing_recorded=True)
    db.expire_all()
    wait, original = db.get(type(wait), wait.id), db.get(type(original), original.id)
    assert (wait.status, dict(wait.decision), list(wait.tags), wait.claimed_by,
            original.status, original.claimed_by) == before
    assert wait.status == "blocked" and "answer" not in wait.decision
    assert original.status == "blocked"
    assert waits.question_state(db, wait) is not None
    assert wait in waits.open_decision_waits(db, "core")


def test_changed_options_make_the_earlier_one_out_of_date_and_free_a_new_one(db):
    _, wait = _pair(db)
    rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                      nothing_recorded=True)
    waits.set_decision(wait, "Which store?", ["redis", "postgres", "sqlite"])
    db.commit()
    [old] = rulings.for_item(db, wait)
    assert old["out_of_date"] is True
    out = rulings.recommend(db, wait.id, agent="GRPH-A3", option="sqlite", reason="tiny",
                            nothing_recorded=True)
    assert out["ruling"]["out_of_date"] is False
    assert [r["out_of_date"] for r in out["rulings"]] == [True, False]


def test_decline_is_recorded_the_same_way_and_needs_a_reason(db):
    _, wait = _pair(db)
    with pytest.raises(rulings.RulingRefused, match="reason"):
        rulings.recommend(db, wait.id, agent="GRPH-A2", kind="decline")
    with pytest.raises(rulings.RulingRefused):
        rulings.recommend(db, wait.id, agent="GRPH-A2", kind="decline", option="redis",
                          reason="r")
    out = rulings.recommend(db, wait.id, agent="GRPH-A2", kind="decline",
                            reason="spending money is the owner's call")
    assert out["ruling"]["kind"] == "decline" and out["ruling"]["option"] == ""
    assert db.get(type(wait), wait.id).status == "blocked"


def test_unknown_option_answered_wait_and_non_wait_are_refused(db):
    _, wait = _pair(db)
    with pytest.raises(rulings.RulingRefused, match="not one of the options"):
        rulings.recommend(db, wait.id, agent="GRPH-A2", option="mysql", reason="r",
                          nothing_recorded=True)
    plain = items_svc.create_item(db, project_id="core", title="plain")
    with pytest.raises(rulings.RulingRefused, match="not a decision wait"):
        rulings.recommend(db, plain.id, agent="GRPH-A2", text="x", reason="r",
                          nothing_recorded=True)
    waits.answer_wait(db, wait.id, choice="redis")
    with pytest.raises(rulings.RulingRefused, match="already answered"):
        rulings.recommend(db, wait.id, agent="GRPH-A2", option="redis", reason="r",
                          nothing_recorded=True)


def _mcp(client, auth, tool, args):
    key = client.post("/api/api-keys", json={"name": "arbiter", "project_id": "core",
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()


def test_mcp_recommend_ruling_records_and_names_its_rules(client, auth, db):
    original, wait = _pair(db)
    res = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "redis", "reason": "r", "agent_id": "GRPH-A2",
        "sources": [{"kind": "session", "quote": "the user said redis"}]})["result"]
    assert not res.get("isError"), res
    assert res["structuredContent"]["ruling"]["agent_id"] == "GRPH-A2"
    again = _mcp(client, auth, "recommend_ruling", {
        "wait": wait.key, "option": "postgres", "reason": "r", "nothing_recorded": True})
    assert "ruling.one_per_version" in str(again)
    _, other = _pair(db)
    bad = _mcp(client, auth, "recommend_ruling", {
        "wait": other.key, "option": "redis", "reason": "r",
        "sources": [{"kind": "memory", "ref": "m_nope"}]})
    assert "ruling.sources_resolve" in str(bad)
    details = _mcp(client, auth, "get_item_details", {"id": wait.key})["result"]
    [shown] = details["structuredContent"]["rulings"]
    assert shown["option"] == "redis" and shown["out_of_date"] is False
    db.refresh(original)
    assert original.status == "blocked"
