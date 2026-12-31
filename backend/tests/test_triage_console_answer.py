"""GRPH-3447: an answer given on the console is applied through `waits.answer_wait`.

The payload is flat or nested: `{id, target, decision: "answer", answer: {choice?,
text?, accept?, question_version}, answered_by}`. The console's accept of an option
recommendation is `{accept: "arbiter", text}` with no `choice`.
"""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Event, Item, Ruling, User, utcnow
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import rulings as rulings_svc
from app.services import triage, waits


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _pair(db, options=("redis", "postgres")):
    original = items_svc.create_item(db, project_id="core", title="feature", status="in_progress")
    wait = items_svc.create_item(db, project_id="core", title="which store?", status="blocked",
                                 question="Which store?", options=list(options))
    links_svc.create_link(db, a=original.id, b=wait.id, type_="dependency", project_id="core")
    items_svc.update_item(db, original.id, status="blocked")
    db.refresh(original)
    return original, wait


def _ans(db, wait, n=1, **kw):
    d = {"id": f"d{n}", "target": {"kind": "item", "item_id": wait.key}, "decision": "answer",
         "question_version": rulings_svc.sync_question_version_for(db, wait),
         "answered_by": "Mo Manager"}
    d.update(kw)
    return d


def test_a_choice_answers_and_releases_the_waiter(db):
    original, wait = _pair(db)
    r = triage.apply_decision(db, _ans(db, wait, choice="redis"), "core")
    assert r == {"id": "d1", "result": "applied"}
    db.refresh(wait); db.refresh(original)
    assert wait.status == "done" and original.status != "blocked"
    a = wait.decision["answer"]
    assert a["choice"] == "redis" and a["by"] == {"user": "Mo Manager", "console": True}
    assert waits.answered_by_line(a) == "answered by Mo Manager on the console"


def test_free_text_answers(db):
    _, wait = _pair(db, options=())
    assert triage.apply_decision(db, _ans(db, wait, text="use sqlite"), "core")["result"] == "applied"
    db.refresh(wait)
    assert wait.decision["answer"]["text"] == "use sqlite"


def test_delivery_twice_records_one_answer_and_reports_applied_both_times(db):
    _, wait = _pair(db)
    d = _ans(db, wait, choice="redis")
    assert triage.apply_decision(db, d, "core")["result"] == "applied"
    assert triage.apply_decision(db, d, "core")["result"] == "applied"
    events = [e for e in db.scalars(select(Event).where(Event.action == triage.APPLIED_ACTION))]
    assert len(events) == 1


def test_applied_event_is_written_with_the_answer(db, monkeypatch):
    """The event is added before the commit that records the answer, not after it."""
    _, wait = _pair(db)
    seen = []
    from app.services import items as items_mod
    orig = items_mod.update_item

    def spy(*a, **k):
        db.flush()
        seen.append(len(db.scalars(select(Event).where(
            Event.action == triage.APPLIED_ACTION)).all()))
        return orig(*a, **k)
    monkeypatch.setattr(items_mod, "update_item", spy)
    triage.apply_decision(db, _ans(db, wait, choice="redis"), "core")
    assert seen and seen[0] == 1


def test_already_answered_reports_the_recorded_text(db):
    _, wait = _pair(db)
    waits.answer_wait(db, wait.id, choice="postgres")
    r = triage.apply_decision(db, _ans(db, wait, 2, choice="redis"), "core")
    assert r["result"] == "refused" and r["code"] == "already_answered"
    assert r["answer"] == "postgres"


def test_an_earlier_version_is_refused_and_changes_nothing(db):
    _, wait = _pair(db)
    d = _ans(db, wait, choice="redis")
    waits.set_decision(wait, "Which database?", ["redis", "postgres"])
    db.commit()
    r = triage.apply_decision(db, d, "core")
    assert r["code"] == "question_changed"
    db.refresh(wait)
    assert not wait.decision.get("answer") and wait.status == "blocked"


def test_an_item_that_asks_nothing_is_question_changed(db):
    item = items_svc.create_item(db, project_id="core", title="plain", status="next")
    d = {"id": "d9", "target": {"kind": "item", "item_id": item.key}, "decision": "answer",
         "text": "x", "question_version": "abc"}
    assert triage.apply_decision(db, d, "core")["code"] == "question_changed"


def test_a_choice_that_is_not_an_option_is_other_with_words(db):
    _, wait = _pair(db)
    r = triage.apply_decision(db, _ans(db, wait, choice="mysql"), "core")
    assert r["code"] == "other" and "not one of the options" in r["reason"]
    db.refresh(wait)
    assert not wait.decision.get("answer")


def test_the_name_is_never_linked_to_an_account(db):
    db.add(User(id="u-mo", handle="mo", email="mo@example.com", name="Mo Manager", password_hash="x"))
    db.commit()
    _, wait = _pair(db)
    triage.apply_decision(db, _ans(db, wait, choice="redis"), "core")
    db.refresh(wait)
    by = wait.decision["answer"]["by"]
    assert by == {"user": "Mo Manager", "console": True} and "id" not in by


def test_another_project_is_refused_and_changes_nothing(db):
    _, wait = _pair(db)
    r = triage.apply_decision(db, _ans(db, wait, choice="redis"), "other")
    assert r["reason"] == "wrong_project"
    db.refresh(wait)
    assert not wait.decision.get("answer")


def test_accept_records_the_console_text_and_settles_when_it_says_the_same(db):
    _, wait = _pair(db)
    rec = rulings_svc.recommend(db, wait.id, agent="GRPH-A9", option="postgres",
                                reason="one store", nothing_recorded=True)["ruling"]
    r = triage.apply_decision(db, _ans(db, wait, choice="postgres", text="", accept=True), "core")
    assert r["result"] == "applied"
    assert db.get(Ruling, rec["id"]).outcome == "accepted"


def test_nested_accept_of_an_option_recommendation_settles_accepted(db):
    """The contract payload has no `choice`: accept names the arbiter and `text` is the option."""
    _, wait = _pair(db)
    rec = rulings_svc.recommend(db, wait.id, agent="GRPH-A9", option="postgres",
                                reason="one store", nothing_recorded=True)["ruling"]
    version = rulings_svc.sync_question_version_for(db, wait)
    r = triage.apply_decision(db, {
        "id": "d-nested-accept",
        "target": {"kind": "item", "item_id": wait.key},
        "decision": "answer",
        "answered_by": "Mo Manager",
        "answer": {"question_version": version, "accept": "arbiter", "text": "postgres"},
    }, "core")
    assert r["result"] == "applied"
    db.refresh(wait)
    a = wait.decision["answer"]
    assert a["text"] == "postgres" and a["choice"] == ""
    assert db.get(Ruling, rec["id"]).outcome == "accepted"


def test_accept_with_changed_text_is_not_settled_as_accepted(db):
    _, wait = _pair(db, options=())
    rec = rulings_svc.recommend(db, wait.id, agent="GRPH-A9", text="use redis",
                                reason="one store", nothing_recorded=True)["ruling"]
    r = triage.apply_decision(db, _ans(db, wait, text="use memcached", accept=True), "core")
    assert r["result"] == "applied"
    db.refresh(wait)
    assert wait.decision["answer"]["text"] == "use memcached"
    assert db.get(Ruling, rec["id"]).outcome != "accepted"


def test_an_api_key_still_cannot_accept(db):
    _, wait = _pair(db)
    rec = rulings_svc.recommend(db, wait.id, agent="GRPH-A9", option="postgres",
                                reason="one store", nothing_recorded=True)["ruling"]
    with pytest.raises(rulings_svc.AcceptNeedsPerson):
        waits.answer_wait(db, wait.key, agent="GRPH-A5", accept_ruling=rec["id"],
                          source={"kind": "session", "quote": "accept it"})


def test_other_decisions_keep_their_refusals(db):
    r = triage.apply_decision(db, {"id": "x", "target": {"kind": "item", "item_id": "core-1"},
                                   "decision": "bogus"}, "core")
    assert r == {"id": "x", "result": "refused", "reason": "unknown_decision"} or r["reason"] in (
        "unknown_decision", "not_found")
