"""GRPH-3443: item records carry `question`, with a version that never comes back."""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.services import items as items_svc
from app.services import project_sync_payload as payload
from app.services import rulings as rulings_svc
from app.services import waits


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _ask(db, question="Which store?", options=("redis", "postgres")):
    return items_svc.create_item(db, project_id="core", title="which store?", status="blocked",
                                 question=question, options=list(options))


def _edit(db, wait, question, options=("redis", "postgres")):
    waits.set_decision(wait, question, list(options))
    db.commit()


def _v(db, wait):
    db.refresh(wait)
    return rulings_svc.sync_question_version_for(db, wait)


def test_edit_and_edit_back_gives_three_versions(db):
    wait = _ask(db)
    first = _v(db, wait)
    _edit(db, wait, "Which database?")
    second = _v(db, wait)
    _edit(db, wait, "Which store?")
    third = _v(db, wait)
    assert len({first, second, third}) == 3
    # The arbiter's digest is the same for the first and third: it stays as it was.
    assert rulings_svc.question_version(wait) == first


def test_options_edit_changes_version_and_same_text_does_not(db):
    wait = _ask(db)
    first = _v(db, wait)
    _edit(db, wait, "Which store?")  # nothing changed
    assert _v(db, wait) == first
    _edit(db, wait, "Which store?", options=("redis",))
    assert _v(db, wait) != first


def test_answer_then_undo_is_new_each_time(db):
    wait = _ask(db)
    seen = [_v(db, wait)]
    for _ in range(2):
        waits.answer_wait(db, wait.id, choice="redis")
        waits.undo(db, wait.id)
        seen.append(_v(db, wait))
    assert len(set(seen)) == 3


def test_other_changes_keep_the_version(db):
    wait = _ask(db)
    first = _v(db, wait)
    items_svc.update_item(db, wait.id, title="renamed")
    waits.answer_wait(db, wait.id, choice="redis")
    assert _v(db, wait) == first


def test_question_before_this_ticket_has_the_bare_digest(db):
    wait = _ask(db)
    assert _v(db, wait) == rulings_svc.question_version(wait)


def test_answer_key_only_when_answered(db):
    wait = _ask(db)
    assert "answer" not in payload.question_of(wait, [])
    waits.answer_wait(db, wait.id, choice="redis")
    db.refresh(wait)
    q = payload.question_of(wait, [])
    assert q["answer"] and q["text"] == "Which store?" and q["options"] == ["redis", "postgres"]


def test_item_record_carries_question_behind_the_gate(db, monkeypatch):
    wait = _ask(db)
    pid = wait.project_id
    mine = lambda recs: next(r["body"] for r in recs if r["type"] == "item" and r["id"] == wait.key)
    assert "question" not in mine(payload.backfill(db, pid))
    monkeypatch.setattr(payload, "triage_facts_allowed", lambda _db, _pid: True)
    monkeypatch.setattr(payload, "holders_allowed", lambda _db, _pid: True)
    recs = payload.backfill(db, pid)
    assert mine(recs)["question"]["version"] == _v(db, wait)
    assert payload.entity_hashes(db, pid) == [(r["type"], r["id"], r["hash"]) for r in recs]
