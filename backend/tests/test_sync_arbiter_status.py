"""GRPH-3446: `arbiter` on item records, and the flush that sends it again when an attempt dies."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.db import SessionLocal
from app.models import Project, Ruling, SyncManifest, SyncOutbox, SyncProject
from app.services import arbiter_config
from app.services import items as items_svc
from app.services import project_sync_flush as flush
from app.services import project_sync_lifecycle as lifecycle
from app.services import project_sync_payload as payload
from app.services import rulings as rulings_svc


@pytest.fixture()
def db(client):
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def gates(monkeypatch):
    state = {"details": True}
    monkeypatch.setattr(payload, "holders_allowed", lambda db, pid: True)
    monkeypatch.setattr(payload, "triage_facts_allowed", lambda db, pid: True)
    monkeypatch.setattr(payload, "detail_fields_allowed", lambda db, pid: state["details"])
    monkeypatch.setattr(lifecycle, "detail_fields_on", lambda db, m: state["details"])
    return state


@pytest.fixture()
def synced(db):
    db.add(SyncProject(local_project_id="core", cloud_project_id="c1", sync_level="sync"))
    db.commit()


def _question(db, **decision):
    item = items_svc.create_item(db, project_id="core", title="q", status="next")
    item.tags = ["wait:decision"]
    item.decision = {"question": "Which plan?", "options": ["Red", "Blue"], **decision}
    db.commit()
    return item


def _ruling(db, item, kind="recommend", **kw):
    db.add(Ruling(project_id="core", item_id=item.id, kind=kind, option="Blue",
                  question_version=rulings_svc.question_version(item), reason="r",
                  sources=[], nothing_recorded="n", **kw))
    db.commit()


def _working(item, started, phase_seat=""):
    return {"question_version": rulings_svc.question_version(item),
            "started_at": started.isoformat(), "model": "opus", "harness": "",
            "limit_seconds": rulings_svc.WORKING_SECONDS, "seat": phase_seat}


def _arbiter(db, item, bulk=False):
    if not bulk:
        return payload._item_body(db, item)["arbiter"]
    b = payload._Bulk(db, "core", [item], [], [], whole=False)
    with b.rendering(db):
        return payload._item_body(db, item, b)["arbiter"]


def _on(db, on):
    project = db.get(Project, "core")
    project.arbiter_mode = "on" if on else "off"
    db.commit()


@pytest.mark.parametrize("bulk", [False, True])
def test_off(db, gates, bulk):
    _on(db, False)
    assert _arbiter(db, _question(db), bulk)["status"] == "off"


def test_off_does_not_hide_a_ruling(db, gates):
    _on(db, False)
    item = _question(db)
    _ruling(db, item)
    assert _arbiter(db, item)["status"] == "answered"


def test_looking_and_not_answered(db, gates):
    _on(db, True)
    item = _question(db)
    assert _arbiter(db, item)["status"] == "not_answered"
    item.decision = {**item.decision, "arbiter_working": _working(item, datetime.now(timezone.utc))}
    db.commit()
    assert _arbiter(db, item)["status"] == "looking"


def test_writing(db, gates, monkeypatch):
    _on(db, True)
    item = _question(db)
    item.decision = {**item.decision, "arbiter_working": _working(
        item, datetime.now(timezone.utc), "seat1")}
    db.commit()
    monkeypatch.setattr(rulings_svc, "_arbiter_writing", lambda db, it, seat: seat == "seat1")
    assert _arbiter(db, item)["status"] == "writing"


def test_answered(db, gates):
    _on(db, True)
    item = _question(db)
    _ruling(db, item)
    assert _arbiter(db, item)["status"] == "answered"


def test_left_to_you(db, gates):
    _on(db, True)
    item = _question(db)
    _ruling(db, item, kind="decline")
    assert _arbiter(db, item)["status"] == "left_to_you"


def test_hidden_until_you_answer_and_then_answered(db, gates):
    _on(db, True)
    item = _question(db)
    _ruling(db, item, answer_first=True)
    assert _arbiter(db, item)["status"] == "hidden_until_you_answer"
    item.decision = {**item.decision, "answer": {"choice": "Red", "text": ""}}
    db.commit()
    assert _arbiter(db, item)["status"] == "answered"


def test_follow_reads_the_servers_setting(db, gates, monkeypatch):
    project = db.get(Project, "core")
    project.arbiter_mode = "follow"
    db.commit()
    item = _question(db)
    monkeypatch.setattr(arbiter_config, "read", lambda db: {"on": False})
    assert _arbiter(db, item)["status"] == "off"
    monkeypatch.setattr(arbiter_config, "read", lambda db: {"on": True})
    assert _arbiter(db, item)["status"] == "not_answered"


def test_sharing_off_has_no_arbiter(db, gates):
    item = _question(db)
    gates["details"] = False
    assert "arbiter" not in payload._item_body(db, item)


def test_at_does_not_count_in_the_hash(db, gates):
    _on(db, True)
    item = _question(db)
    first = payload._item_body(db, item)
    second = payload._item_body(db, item)
    assert first["arbiter"]["at"] != "" and "at" in second["arbiter"]
    first["arbiter"]["at"] = "x"
    assert payload.content_hash(first) == payload.content_hash(second)
    second["arbiter"]["status"] = "off"
    assert payload.content_hash(first) != payload.content_hash(second)


def _confirm(db, item):
    rec = payload.entity(db, "item", item.key)
    db.merge(SyncManifest(project_id="core", entity_type="item", entity_id=item.key,
                          version=rec["version"], hash=rec["hash"]))
    db.query(SyncOutbox).filter_by(project_id="core", entity_id=item.key).delete()
    db.commit()


def _rows(db, item):
    db.expire_all()
    return db.query(SyncOutbox).filter_by(project_id="core", entity_id=item.key).all()


def test_a_start_a_ruling_and_a_decline_each_queue_the_item(db, gates, synced):
    _on(db, True)
    item = _question(db)
    rulings_svc.record_try(db, "core", item.key, model="opus", ended=rulings_svc.START_EVENT,
                           seat="s1")
    assert len(_rows(db, item)) == 1
    _confirm(db, item)
    assert _rows(db, item) == []
    rulings_svc.recommend(db, item.key, agent="CORE-R9", kind="decline", reason="out of scope")
    assert len(_rows(db, item)) == 1


def test_a_dead_attempt_is_sent_as_not_answered_once(db, gates, synced):
    _on(db, True)
    item = _question(db)
    now = datetime.now(timezone.utc)
    item.decision = {**item.decision, "arbiter_working": _working(item, now)}
    db.commit()
    _confirm(db, item)
    assert _arbiter(db, item)["status"] == "looking"
    later = now + timedelta(seconds=rulings_svc.WORKING_SECONDS + 5)
    state = flush.FlushState()
    flush._requeue_dead_attempts(db, state, now)  # still live: nothing
    assert _rows(db, item) == []
    # the item is not edited: only the clock moved
    item.decision = {**item.decision, "arbiter_working": _working(
        item, now - timedelta(seconds=rulings_svc.WORKING_SECONDS + 5))}
    db.commit()
    assert _arbiter(db, item)["status"] == "not_answered"
    flush._requeue_dead_attempts(db, flush.FlushState(), later)
    assert len(_rows(db, item)) == 1
    flush._requeue_dead_attempts(db, flush.FlushState(), later + timedelta(minutes=2))
    assert len(_rows(db, item)) == 1 and _rows(db, item)[0].version == 1
    _confirm(db, item)
    flush._requeue_dead_attempts(db, flush.FlushState(), later + timedelta(minutes=5))
    assert _rows(db, item) == []


def test_two_passes_with_no_change_queue_nothing(db, gates, synced):
    _on(db, True)
    item = _question(db)
    _confirm(db, item)
    for minutes in (0, 2):
        flush._requeue_dead_attempts(db, flush.FlushState(),
                                     datetime.now(timezone.utc) + timedelta(minutes=minutes))
    assert _rows(db, item) == []


def test_a_failed_push_of_looking_to_writing_stays_queued(db, gates, synced):
    _on(db, True)
    item = _question(db)
    rulings_svc.queue_for_sync(db, item)
    db.commit()
    before = _rows(db, item)[0].version
    rulings_svc.queue_for_sync(db, item)
    db.commit()
    assert _rows(db, item)[0].version == before + 1  # still waiting for the next flush
