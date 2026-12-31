"""GRPH-3444: a ticket is sent again when another ticket moves its `triage`.

Sabotage: walk only direct links in `triage.linked_component` and
`test_finishing_a_queues_c_through_b` fails; drop the `TRIAGE_MARK` check in `requeue_triage`
and `test_a_queued_record_does_not_start_another_pass` fails.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import SyncManifest, SyncOutbox, SyncProject
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import project_sync_outbox as outbox
from app.services import project_sync_payload as payload
from tests.test_project_sync_payload_bulk import _fresh, _project, _refs, db  # noqa: F401

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 31, 12, 5, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def gate_open(monkeypatch):
    monkeypatch.setattr(payload, "triage_facts_sent", lambda db, project_id: True)


def _chain(db, tag="TRQ"):
    project, _prd, _line = _project(db, tag)
    db.add(SyncProject(local_project_id=project.id, cloud_project_id="c",
                       sync_level=outbox.SYNC_LEVEL_SYNC))
    db.commit()
    a = items_svc.create_item(db, title="A", project_id=project.id, status="next")
    b = items_svc.create_item(db, title="B", project_id=project.id, status="blocked")
    c = items_svc.create_item(db, title="C", project_id=project.id, status="blocked")
    d = items_svc.create_item(db, title="D", project_id=project.id, status="next")
    links_svc.create_link(db, a=b.id, b=a.id, project_id=project.id)
    links_svc.create_link(db, a=c.id, b=b.id, project_id=project.id)
    return project.id, a, b, c, d


def _confirm_all(db, project_id, items):
    """The console holds each ticket's current body; nothing is waiting."""
    db.query(SyncOutbox).delete()
    _fresh(db)
    records = payload.entities(db, project_id, _refs(items))
    for it in items:
        db.merge(SyncManifest(project_id=project_id, entity_type="item", entity_id=it.key,
                              version=1, hash=records[("item", it.key)]["hash"]))
    db.commit()


def _pending(db):
    db.expire_all()
    return {r.entity_id: r for r in db.scalars(select(SyncOutbox)).all()}


def _finish(db, a):
    a = db.get(type(a), a.id)
    a.status = "done"
    db.commit()
    outbox.capture(db, project_id=a.project_id, entity_type="item", entity_id=a.key,
                   change_class=outbox.CHANGE_STATUS, action="sign_off", now=NOW)
    db.commit()


def test_finishing_a_queues_c_through_b(db):
    pid, a, b, c, d = _chain(db)
    keys = {x.key for x in (a, b, c, d)}
    _confirm_all(db, pid, [a, b, c, d])
    _finish(db, a)
    assert outbox.requeue_triage(db, LATER) == 2
    pending = _pending(db)
    assert set(pending) == {a.key, b.key, c.key}
    assert d.key in keys and d.key not in pending
    assert pending[c.key].hash.startswith(outbox.TRIAGE_MARK)
    assert pending[c.key].version == 1


def test_a_queued_record_does_not_start_another_pass(db):
    pid, a, b, c, d = _chain(db)
    _confirm_all(db, pid, [a, b, c, d])
    _finish(db, a)
    assert outbox.requeue_triage(db, LATER) == 2
    before = {k: r.version for k, r in _pending(db).items()}
    assert outbox.requeue_triage(db, LATER) == 0
    assert {k: r.version for k, r in _pending(db).items()} == before


def test_an_edit_that_moves_no_other_ticket_queues_only_that_ticket(db):
    pid, a, b, c, d = _chain(db)
    _confirm_all(db, pid, [a, b, c, d])
    d = db.get(type(d), d.id)
    d.title = "D renamed"
    db.commit()
    outbox.capture(db, project_id=pid, entity_type="item", entity_id=d.key,
                   change_class=outbox.CHANGE_EDIT, action="update_item", now=NOW)
    db.commit()
    assert outbox.requeue_triage(db, LATER) == 0
    assert set(_pending(db)) == {d.key}


def test_adding_and_removing_a_dependency_queue_the_tickets_that_moved(db):
    pid, a, b, c, d = _chain(db)
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    _confirm_all(db, pid, [a, b, c, d])
    # A now waits on D: C's chain ends at D, and neither end of the new link is C.
    links_svc.create_link(db, a=a.id, b=d.id, project_id=pid)
    assert set(_pending(db)) == {a.key, d.key}
    assert outbox.requeue_triage(db, later) >= 1
    assert c.key in _pending(db)

    _confirm_all(db, pid, [a, b, c, d])
    _finish_later = links_svc.delete_link(db, a=a.id, b=d.id, project_id=pid)
    assert _finish_later == 1
    assert set(_pending(db)) == {a.key, d.key}
    assert outbox.requeue_triage(db, later) >= 1
    assert c.key in _pending(db)


def test_a_loop_ends_and_queues_each_ticket_once(db):
    pid, a, b, c, d = _chain(db)
    from app.models import Link

    db.add(Link(project_id=pid, a=a.id, b=c.id, type="dependency", reason="loop"))
    db.commit()
    _confirm_all(db, pid, [a, b, c, d])
    _finish(db, a)
    outbox.requeue_triage(db, LATER)
    rows = _pending(db)
    assert all(r.version == 1 for k, r in rows.items() if k != a.key)
