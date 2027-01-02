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


@pytest.mark.parametrize("home", [True, False])
def test_each_kind_of_answer_releases_its_waiter_on_a_home_server_and_on_another(
        db, monkeypatch, home):
    """A choice, a free text and an accept, pulled as the console serves them, on a server the
    console calls the project's home and on one it does not."""
    from app.models import SyncProject
    from app.services import project_sync_lifecycle as lifecycle
    from tests.test_triage_console_wire import _Console, _did, _project_name

    db.add(SyncProject(local_project_id="core", cloud_project_id="c-core", console_home=home))
    db.commit()
    assert lifecycle.non_home(db.get(SyncProject, "core")) is (not home)
    chosen, said, accepted = _pair(db), _pair(db, options=()), _pair(db)
    rulings_svc.recommend(db, accepted[1].id, agent="GRPH-A9", option="postgres",
                          reason="one store", nothing_recorded=True)

    def served(n, wait, **answer):
        answer["question_version"] = rulings_svc.sync_question_version_for(db, wait)
        return {"id": _did(n), "target": {"kind": "item", "item_id": wait.key},
                "decision": "answer", "answer": answer, "answered_by": "Mo Manager"}

    console = _Console({_project_name(db): [
        served(1, chosen[1], choice="redis"), served(2, said[1], text="use sqlite"),
        served(3, accepted[1], accept="arbiter", text="postgres")]}).install(monkeypatch)
    out = triage.pull_decisions(db, cloud_url="https://c", api_key="k")
    assert out == {"applied": 3, "refused": 0, "errors": []} and console.refused == []
    assert [body for _, body in console.posts] == [
        {"decision_id": _did(n), "outcome": "applied", "reason": ""} for n in (1, 2, 3)]
    for (original, wait), text in ((chosen, "redis"), (said, "use sqlite"),
                                   (accepted, "postgres")):
        db.refresh(original); db.refresh(wait)
        a = wait.decision["answer"]
        assert wait.status == "done" and (a["choice"] or a["text"]) == text
        assert original.status != "blocked"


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


def _record_answers(db, wait):
    """The answer text the pushed records carry for this wait: the item record's
    `question.answer` (None for a shape it leaves out) and the wait record's `answer`."""
    from app.services import project_sync_payload as payload

    db.refresh(wait)
    question = payload.question_of(wait, db=db) or {}
    return question.get("answer"), payload._wait_body(db, wait)["answer"]


@pytest.mark.parametrize("given, told", [
    ({"choice": "postgres", "text": "we already run it"}, "postgres: we already run it"),
    ({"choice": "postgres"}, "postgres"),
    ({"text": "we already run it"}, "we already run it"),
])
def test_already_answered_tells_the_console_the_answer_its_record_holds(db, given, told):
    """A choice given with a text keeps both, as the pushed record says them."""
    _, wait = _pair(db)
    waits.answer_wait(db, wait.id, **given)
    r = triage.apply_decision(db, _ans(db, wait, 2, choice="redis"), "core")
    assert r == {"id": "d2", "result": "refused", "code": "already_answered",
                 "reason": "already_answered", "answer": told}
    assert _record_answers(db, wait) == (told, told)


def test_already_answered_with_an_answer_stored_as_a_plain_string(db):
    """An older answer is the bare string; the report still carries it."""
    _, wait = _pair(db)
    wait.decision = {**wait.decision, "answer": "postgres, as before"}
    db.commit()
    r = triage.apply_decision(db, _ans(db, wait, 2, choice="redis"), "core")
    assert r == {"id": "d2", "result": "refused", "code": "already_answered",
                 "reason": "already_answered", "answer": "postgres, as before"}
    assert _record_answers(db, wait)[1] == "postgres, as before"
    db.refresh(wait)
    assert wait.decision["answer"] == "postgres, as before" and wait.status == "blocked"


def test_a_question_closed_with_no_answer_is_question_changed(db):
    """Nothing was recorded, so there is no text to report: the item asks nothing now."""
    _, wait = _pair(db)
    d = _ans(db, wait, choice="redis")
    wait.status = "done"
    db.commit()
    r = triage.apply_decision(db, d, "core")
    assert r == {"id": "d1", "result": "refused", "code": "question_changed",
                 "reason": "question_changed"}
    db.refresh(wait)
    assert not wait.decision.get("answer")


def test_an_answer_here_at_the_same_moment_wins_and_the_console_is_told_its_text(db, monkeypatch):
    """Answered here after the console's answer was read but before it took the row lock."""
    original, wait = _pair(db)
    d = _ans(db, wait, choice="redis")
    read_own_work = waits.carries_own_work

    def answered_meanwhile(session, item):
        if session is db:
            other = SessionLocal()
            try:
                waits.answer_wait(other, wait.id, choice="postgres")
            finally:
                other.close()
        return read_own_work(session, item)

    monkeypatch.setattr(waits, "carries_own_work", answered_meanwhile)
    r = triage.apply_decision(db, d, "core")
    assert r == {"id": "d1", "result": "refused", "code": "already_answered",
                 "reason": "already_answered", "answer": "postgres"}
    db.refresh(wait)
    a = wait.decision["answer"]
    assert a["choice"] == "postgres" and not a["by"].get("console")
    assert not db.scalars(select(Event).where(Event.action == triage.APPLIED_ACTION)).all()


def test_an_earlier_version_is_refused_and_changes_nothing(db):
    _, wait = _pair(db)
    d = _ans(db, wait, choice="redis")
    waits.set_decision(wait, "Which database?", ["redis", "postgres"])
    db.commit()
    r = triage.apply_decision(db, d, "core")
    assert r["code"] == "question_changed"
    db.refresh(wait)
    assert not wait.decision.get("answer") and wait.status == "blocked"


def test_an_earlier_version_whose_option_was_removed_is_question_changed(db):
    """The edit took away the option the person chose: still an answer to an earlier version,
    so the version is read before the choice is held against the options."""
    original, wait = _pair(db)
    d = _ans(db, wait, choice="redis")
    waits.set_decision(wait, "Which database?", ["sqlite", "postgres"])
    db.commit()
    r = triage.apply_decision(db, d, "core")
    assert r == {"id": "d1", "result": "refused", "code": "question_changed",
                 "reason": "question_changed"}
    db.refresh(wait); db.refresh(original)
    assert not wait.decision.get("answer") and wait.status == "blocked"
    assert original.status == "blocked"
    assert not db.scalars(select(Event).where(Event.action == triage.APPLIED_ACTION)).all()
    # The same choice against the version that still offers it is `other`, in words.
    r = triage.apply_decision(db, _ans(db, wait, 2, choice="redis"), "core")
    assert r["code"] == "other" and "not one of the options" in r["reason"]


def test_an_earlier_version_with_nothing_said_is_question_changed(db):
    _, wait = _pair(db)
    d = _ans(db, wait)
    waits.set_decision(wait, "Which database?", ["redis", "postgres"])
    db.commit()
    assert triage.apply_decision(db, d, "core")["code"] == "question_changed"
    r = triage.apply_decision(db, _ans(db, wait, 2), "core")
    assert r["code"] == "other" and "needs a chosen" in r["reason"]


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
    # Neither ledger row of the answer names the account that has this name.
    rows = db.scalars(select(Event).where(Event.target_id == wait.key, Event.action.in_(
        ("blocker.answer", triage.APPLIED_ACTION)))).all()
    assert [(e.actor_type, e.actor_id, e.actor_label) for e in rows] == [
        ("console", "", "Mo Manager")] * 2
    feed = [r for r in triage.feed(db, "core")["rows"] if r["id"] == wait.key]
    assert [r["answered_by"] for r in feed] == ["answered by Mo Manager on the console"]


def test_another_project_is_refused_and_changes_nothing(db):
    _, wait = _pair(db)
    r = triage.apply_decision(db, _ans(db, wait, choice="redis"), "other")
    assert r == {"id": "d1", "result": "refused", "code": "other",
                 "reason": f"{wait.key} is not in the project the decision was made for"}
    db.refresh(wait)
    assert not wait.decision.get("answer") and wait.status == "blocked"
    assert not db.scalars(select(Event).where(Event.action == triage.APPLIED_ACTION)).all()


@pytest.mark.parametrize("change, words", [
    ({"target": {"kind": "item", "item_id": "GRPH-99999"}}, "there is no item GRPH-99999"),
    ({"target": "GRPH-1"}, "names no item"),
    ({"target": {"kind": "request", "request_id": "r1", "title": "t"}}, "only ever served"),
    ({"question_version": ""}, "question_version"),
])
def test_every_other_answer_refusal_is_other_with_the_reason_in_words(db, change, words):
    _, wait = _pair(db)
    r = triage.apply_decision(db, _ans(db, wait, choice="redis", **change), "core")
    assert r["result"] == "refused" and r["code"] == "other" and words in r["reason"]
    assert set(r) == {"id", "result", "code", "reason"}
    db.refresh(wait)
    assert not wait.decision.get("answer")


def test_the_console_is_told_the_code_and_the_recorded_answer(db, monkeypatch):
    """`pull_decisions` reports `code` on every refused answer, and `answer` with
    `already_answered` only."""
    from tests.test_triage_console_wire import _Console, _did, _project_name

    _, taken = _pair(db)
    _, stale = _pair(db)
    _, fresh = _pair(db)
    _, open_ = _pair(db)
    elsewhere = items_svc.create_item(db, project_id="web", title="which?", status="blocked",
                                      question="Which?", options=["a", "b"])
    rows = [_ans(db, w, choice=c, id=_did(n)) for n, (w, c) in enumerate(
        [(taken, "redis"), (stale, "redis"), (fresh, "postgres"), (elsewhere, "a"),
         (open_, "mysql")], start=1)]
    waits.answer_wait(db, taken.id, choice="postgres")
    waits.set_decision(stale, "Which database?", ["sqlite", "postgres"])
    db.commit()
    console = _Console({_project_name(db): rows}).install(monkeypatch)
    out = triage.pull_decisions(db, cloud_url="https://c", api_key="k")
    assert out == {"applied": 1, "refused": 4, "errors": []} and console.refused == []
    reports = [body for _, body in console.posts]
    assert reports[0] == {"decision_id": _did(1), "outcome": "refused", "code": "already_answered",
                          "reason": "already_answered", "answer": "postgres"}
    assert reports[1] == {"decision_id": _did(2), "outcome": "refused",
                          "code": "question_changed", "reason": "question_changed"}
    assert reports[2] == {"decision_id": _did(3), "outcome": "applied", "reason": ""}
    assert reports[3] == {
        "decision_id": _did(4), "outcome": "refused", "code": "other",
        "reason": f"{elsewhere.key} is not in the project the decision was made for"}
    assert reports[4] == {"decision_id": _did(5), "outcome": "refused", "code": "other",
                          "reason": "'mysql' is not one of the options: redis, postgres"}
    db.refresh(elsewhere)
    assert not elsewhere.decision.get("answer")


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
    """No `code`, and the reason is the short name it always was."""
    _, wait = _pair(db)

    def at(n, key, kind, **kw):
        return {"id": f"x{n}", "target": {"kind": "item", "item_id": key}, "decision": kind, **kw}

    for n, (d, project, reason) in enumerate([
            (at(1, wait.key, "bogus"), "core", "unknown_decision"),
            (at(2, wait.key, "assign"), "other", "wrong_project"),
            (at(3, wait.key, "duplicate"), "other", "wrong_project"),
            (at(4, "GRPH-99999", "defer"), "core", "not_found"),
            (at(5, wait.key, "accept", move={"from": {}}), "core", "bad_decision"),
            ({"id": "x6", "target": "nothing", "decision": "accept"}, "core", "bad_decision"),
    ], start=1):
        assert triage.apply_decision(db, d, project) == {
            "id": f"x{n}", "result": "refused", "reason": reason}
