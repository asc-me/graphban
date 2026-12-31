"""GRPH-3446: `arbiter` on item records, and the flush that sends it again when an attempt dies."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.db import SessionLocal
from app.models import Agent, ApiKey, Project, Ruling, SyncLink, SyncManifest, SyncOutbox, SyncProject, User
from app.security import secrets
from app.services import arbiter_config
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import project_sync_client
from app.services import project_sync_flush as flush
from app.services import project_sync_lifecycle as lifecycle
from app.services import project_sync_payload as payload
from app.services import rulings as rulings_svc
from tests.project_sync_fake import FakeConsole

CONSOLE = "https://console.example"
TOKEN = "gb_dep_SYNC_ARBITER_STATUS_TOKEN_MUST_NOT_LEAK_9c2e"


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


def _due(after: datetime | None = None) -> datetime:
    """Past the outbox debounce, so a row dirtied at `after` is ready to flush."""
    return (after or datetime.now(timezone.utc)) + timedelta(seconds=6)


class _FailPush(httpx.BaseTransport):
    """Contract reads still reach the console; the entity push answers 503."""

    def __init__(self, inner):
        self.inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/sync/project-entities":
            return httpx.Response(503, json={"detail": "down"})
        return self.inner.handle_request(request)

    def close(self) -> None:
        return None


def _linked(db):
    fake = FakeConsole()
    fake.add_deployment(TOKEN, engineer="eng-ada", label="Ada")
    db.add(SyncLink(id="instance", console_url=CONSOLE, cloud_url=CONSOLE,
                    token_enc=secrets.encrypt(TOKEN)))
    db.commit()
    created = project_sync_client.register_project(
        db, tag="CP", name="Core Platform", transport=fake.transport())
    assert created.status == "ok" and created.cloud_project_id
    db.add(SyncProject(local_project_id="core", cloud_project_id=created.cloud_project_id,
                       sync_level="sync"))
    db.commit()
    return fake, created.cloud_project_id, fake.transport(), flush.FlushState()


def _console_status(fake, cloud_id, item):
    rec = fake._by_id[cloud_id].entities.get(("item", item.key))
    if rec is None:
        return None
    arbiter = rec.get("body", {}).get("arbiter")
    return None if not isinstance(arbiter, dict) else arbiter.get("status")


def _arbiter_agent(db, item, seat="seat1"):
    uid = db.query(User).filter(User.email == "alex@ascme-labs.com").one().id
    db.add(ApiKey(id="k_arb", user_id=uid, project_id="core", name="arbiter", prefix="gb_sk_x",
                  hashed_key="x", scopes=["read", "write"], arbiter_question_id=item.id,
                  arbiter_seat_id=seat))
    db.flush()
    now = datetime.now(timezone.utc)
    agent = Agent(id="CORE-ARB", project_id="core", number=900, api_key_id="k_arb",
                  capabilities={"model": "opus"}, status_text="reading the PRD",
                  status_at=now, last_seen_at=now)
    db.add(agent)
    db.commit()
    return agent


def test_a_failed_push_of_looking_to_writing_is_sent_on_the_next_flush(db, gates):
    """Acceptance: a looking→writing change whose push fails goes out on the next flush.

    The change is an arbiter child reporting a status that starts with "writing" through
    `fleet.report_status`. Replacing `_queue_arbiter_writing` in that call with `pass`
    leaves the console on looking.
    """
    _on(db, True)
    fake, cloud_id, wire, state = _linked(db)
    item = _question(db)
    item.decision = {**item.decision, "arbiter_working": _working(
        item, datetime.now(timezone.utc), "seat1")}
    db.commit()
    agent = _arbiter_agent(db, item)
    rulings_svc.queue_for_sync(db, item)
    db.commit()
    assert flush.flush_once(db, now=_due(), transport=wire, state=state, rng=lambda: 0) >= 1
    assert _console_status(fake, cloud_id, item) == "looking"

    fleet_svc.report_status(db, agent, "writing recommendation", None)
    assert _arbiter(db, item)["status"] == "writing"
    assert len(_rows(db, item)) == 1

    failed_at = _due()
    assert flush.flush_once(db, now=failed_at, transport=_FailPush(wire),
                            state=state, rng=lambda: 0) == 0
    assert len(_rows(db, item)) == 1
    assert _console_status(fake, cloud_id, item) == "looking"

    assert flush.flush_once(db, now=failed_at + timedelta(seconds=2), transport=wire,
                            state=state, rng=lambda: 0) >= 1
    assert _console_status(fake, cloud_id, item) == "writing"
    assert _rows(db, item) == []


def test_flush_once_sends_a_dead_attempt_as_not_answered_once(db, gates):
    """A dead attempt is noticed by the flush pass, not only by a direct sweep call.

    Replacing `_requeue_dead_attempts` in `_flush` with `pass` leaves the console on looking.
    """
    _on(db, True)
    fake, cloud_id, wire, state = _linked(db)
    item = _question(db)
    now = datetime.now(timezone.utc)
    item.decision = {**item.decision, "arbiter_working": _working(item, now)}
    db.commit()
    rulings_svc.queue_for_sync(db, item)
    db.commit()
    looking_at = _due(now)
    assert flush.flush_once(db, now=looking_at, transport=wire, state=state, rng=lambda: 0) >= 1
    assert _console_status(fake, cloud_id, item) == "looking"

    item.decision = {**item.decision, "arbiter_working": _working(
        item, now - timedelta(seconds=rulings_svc.WORKING_SECONDS + 5))}
    db.commit()
    assert _arbiter(db, item)["status"] == "not_answered"
    assert _rows(db, item) == []

    # The sweep runs at most once a minute, and a newly queued row waits out the debounce.
    sweep_at = looking_at + timedelta(seconds=61)
    flush.flush_once(db, now=sweep_at, transport=wire, state=state, rng=lambda: 0)
    assert len(_rows(db, item)) == 1
    send_at = sweep_at + timedelta(seconds=6)
    assert flush.flush_once(db, now=send_at, transport=wire, state=state, rng=lambda: 0) >= 1
    assert _console_status(fake, cloud_id, item) == "not_answered"
    assert _rows(db, item) == []

    assert flush.flush_once(db, now=send_at + timedelta(minutes=2), transport=wire,
                            state=state, rng=lambda: 0) == 0
    assert _console_status(fake, cloud_id, item) == "not_answered"
