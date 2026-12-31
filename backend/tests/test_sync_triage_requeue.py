"""GRPH-3444: a ticket is sent again when another ticket moves its `triage`.

Sabotage: walk only direct links in `triage.linked_component` and
`test_finishing_a_queues_c_through_b` fails; drop the hash comparison in `requeue_triage`
(queue every connected ticket, moved or not) and
`test_finishing_a_queues_each_ticket_whose_next_step_or_holds_up_changed` and
`test_an_edit_to_a_linked_ticket_that_moves_no_other_queues_only_that_ticket` fail; drop the
`TRIAGE_MARK` check in `requeue_triage` and
`test_rows_the_pass_queued_do_not_start_a_pass_of_their_own` fails; read each ticket's links
separately in `linked_component` (one `Item` get and one link query per ticket) and
`test_reads_grow_by_at_most_one_per_chain_level` fails; take the `db.commit()` off the end of
`project_sync_flush._requeue_dead_attempts` and
`test_a_failed_triage_pass_does_not_lose_a_dead_arbiter_attempt` fails.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from app.db import engine
from app.models import SyncManifest, SyncOutbox, SyncProject
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import project_sync_flush as flush
from app.services import project_sync_outbox as outbox
from app.services import project_sync_payload as payload
from app.services import rulings as rulings_svc
from app.services import triage as triage_svc
from tests import test_sync_arbiter_status as arbiter
from tests.test_project_sync_payload_bulk import _fresh, _project, _refs, db  # noqa: F401
from tests.test_sync_arbiter_status import gates  # noqa: F401

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 31, 12, 5, 0, tzinfo=timezone.utc)
#: Past the outbox's quiet period after LATER, so rows a pass queued at LATER are due.
MUCH_LATER = datetime(2026, 12, 31, 12, 10, 0, tzinfo=timezone.utc)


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


def _bystanders(db, pid, a, b):
    """Two tickets connected to A whose records finishing A does not move.

    E is joined to A by a `semantic` link: it waits on nothing and holds nothing up. H is a
    second unfinished dependency of B: it holds up B before and after. Both are in A's
    linked component, so the pass builds their records and has to tell them from B and C."""
    e = items_svc.create_item(db, title="E", project_id=pid, status="next")
    h = items_svc.create_item(db, title="H", project_id=pid, status="next")
    links_svc.create_link(db, a=e.id, b=a.id, type_="semantic", project_id=pid)
    links_svc.create_link(db, a=b.id, b=h.id, project_id=pid)
    assert {e.id, h.id} <= triage_svc.linked_component(db, {a.id})
    return e, h


def _level_chain(db, levels, tag):
    """A linear dependency chain of `levels` hops (`levels + 1` tickets)."""
    project, _prd, _line = _project(db, tag)
    db.add(SyncProject(local_project_id=project.id, cloud_project_id="c",
                       sync_level=outbox.SYNC_LEVEL_SYNC))
    db.commit()
    tickets = [
        items_svc.create_item(db, title=f"T{i}", project_id=project.id,
                              status="next" if i == 0 else "blocked")
        for i in range(levels + 1)
    ]
    for i in range(1, len(tickets)):
        links_svc.create_link(db, a=tickets[i].id, b=tickets[i - 1].id,
                              project_id=project.id)
    return project.id, tickets


def _confirm_all(db, project_id, items):
    """The console holds each ticket's current body; nothing is waiting."""
    db.query(SyncOutbox).delete()
    _fresh(db)
    records = payload.entities(db, project_id, _refs(items))
    for it in items:
        db.merge(SyncManifest(project_id=project_id, entity_type="item", entity_id=it.key,
                              version=1, hash=records[("item", it.key)]["hash"]))
    db.commit()


def _deliver(db, pid, item):
    """The console confirmed `item`'s current body, and its outbox row is gone."""
    db.query(SyncOutbox).filter_by(project_id=pid, entity_type="item",
                                   entity_id=item.key).delete()
    _fresh(db)
    record = payload.entities(db, pid, _refs([item]))[("item", item.key)]
    db.merge(SyncManifest(project_id=pid, entity_type="item", entity_id=item.key,
                          version=2, hash=record["hash"]))
    db.commit()


def _hashes(db, pid, items):
    _fresh(db)
    records = payload.entities(db, pid, _refs(items))
    return {it.key: records[("item", it.key)]["hash"] for it in items}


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


def _triage_pair(record):
    body = (record or {}).get("body") or {}
    triage = body.get("triage") or {}
    held = tuple((h.get("id"), h.get("status")) for h in (triage.get("holds_up") or []))
    return triage.get("next_step"), held


def _selects_during(fn) -> int:
    seen = {"n": 0}

    def hook(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            seen["n"] += 1

    event.listen(engine, "before_cursor_execute", hook)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return seen["n"]


def test_finishing_a_queues_each_ticket_whose_next_step_or_holds_up_changed(db):
    """Finishing a ticket queues each ticket whose next step or `holds_up` changed, and no others."""
    pid, a, b, c, d = _chain(db, "TRQ1")
    e, h = _bystanders(db, pid, a, b)
    items = [a, b, c, d, e, h]
    _confirm_all(db, pid, items)
    before = payload.entities(db, pid, _refs(items))
    _finish(db, a)
    assert outbox.requeue_triage(db, LATER) == 2
    _fresh(db)
    after = payload.entities(db, pid, _refs(items))
    moved = {it.key for it in items
             if _triage_pair(before[("item", it.key)]) != _triage_pair(after[("item", it.key)])}
    assert moved == {a.key, b.key, c.key}
    # E and H are connected to A and their records are the ones the console holds.
    for still in (d, e, h):
        assert before[("item", still.key)]["hash"] == after[("item", still.key)]["hash"]
    pending = set(_pending(db))
    assert pending == moved
    assert not pending & {d.key, e.key, h.key}


def test_finishing_a_queues_c_through_b(db):
    pid, a, b, c, d = _chain(db)
    keys = {x.key for x in (a, b, c, d)}
    _confirm_all(db, pid, [a, b, c, d])
    before_c = payload.entities(db, pid, _refs([c]))[("item", c.key)]
    _finish(db, a)
    assert outbox.requeue_triage(db, LATER) == 2
    pending = _pending(db)
    assert set(pending) == {a.key, b.key, c.key}
    assert d.key in keys and d.key not in pending
    after_c = payload.entities(db, pid, _refs([c]))[("item", c.key)]
    assert _triage_pair(before_c) != _triage_pair(after_c)
    assert after_c["body"]["triage"]["next_step"] != before_c["body"]["triage"].get("next_step")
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


def test_rows_the_pass_queued_do_not_start_a_pass_of_their_own(db, monkeypatch):
    """Queuing a record is not a change to the item: with only such rows due, the next pass
    walks nothing and queues nothing, even where a connected ticket's copy is out of date. A
    real change to one of those tickets takes the mark off, and that does start a pass."""
    pid, a, b, c, d = _chain(db)
    e, h = _bystanders(db, pid, a, b)
    _confirm_all(db, pid, [a, b, c, d, e, h])
    _finish(db, a)
    assert outbox.requeue_triage(db, LATER) == 2
    _deliver(db, pid, a)
    # E's body moved with no capture, so nothing but a pass from B or C would find it.
    e = db.get(type(e), e.id)
    e.title = "E, changed with no capture"
    db.commit()
    due_rows = outbox.due(db, MUCH_LATER)
    assert {r.entity_id for r in due_rows} == {b.key, c.key}
    assert all(r.hash.startswith(outbox.TRIAGE_MARK) for r in due_rows)

    walks = []
    real = triage_svc.linked_component

    def walk(db_, seeds, *args, **kwargs):
        walks.append(set(seeds))
        return real(db_, seeds, *args, **kwargs)

    monkeypatch.setattr(triage_svc, "linked_component", walk)
    assert outbox.requeue_triage(db, MUCH_LATER) == 0
    assert walks == []
    assert set(_pending(db)) == {b.key, c.key}

    outbox.capture(db, project_id=pid, entity_type="item", entity_id=b.key,
                   change_class=outbox.CHANGE_EDIT, action="update_item", now=MUCH_LATER)
    db.commit()
    after_capture = MUCH_LATER + timedelta(minutes=5)
    assert outbox.requeue_triage(db, after_capture) == 1
    assert walks == [{b.id}]
    assert set(_pending(db)) == {b.key, c.key, e.key}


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


def test_an_edit_to_a_linked_ticket_that_moves_no_other_queues_only_that_ticket(db):
    """A change that moves no other ticket's value queues only the edited ticket."""
    pid, a, b, c, d = _chain(db)
    e, h = _bystanders(db, pid, a, b)
    items = [a, b, c, d, e, h]
    _confirm_all(db, pid, items)
    before = _hashes(db, pid, items)
    # B sits in the middle of the chain: A, C, E and H are all connected to it.
    b = db.get(type(b), b.id)
    b.description = "B, with more detail"
    db.commit()
    outbox.capture(db, project_id=pid, entity_type="item", entity_id=b.key,
                   change_class=outbox.CHANGE_EDIT, action="update_item", now=NOW)
    db.commit()
    after = _hashes(db, pid, items)
    assert {k for k in before if before[k] != after[k]} == {b.key}
    assert outbox.requeue_triage(db, LATER) == 0
    assert set(_pending(db)) == {b.key}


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


def test_reads_grow_by_at_most_one_per_chain_level(db):
    """The number of database reads does not grow with the length of the chain by more than one per level."""
    counts = {}
    for levels, tag in ((2, "LV2"), (8, "LV8")):
        pid, tickets = _level_chain(db, levels, tag)
        _confirm_all(db, pid, tickets)
        _finish(db, tickets[0])
        counts[levels] = _selects_during(lambda: outbox.requeue_triage(db, LATER))
        pending = _pending(db)
        assert tickets[-1].key in pending
    extra_levels = 8 - 2
    assert counts[8] - counts[2] <= extra_levels, (
        f"reads grew by {counts[8] - counts[2]} from {counts[2]} at 2 levels "
        f"to {counts[8]} at 8 levels; allowed {extra_levels}"
    )


def test_a_failed_triage_pass_does_not_lose_a_dead_arbiter_attempt(db, gates, monkeypatch):  # noqa: F811
    """The flush runs the dead-attempt sweep (GRPH-3446) and then this pass, and a failed pass
    rolls the session back. The sweep has committed what it queued by then, so the question
    whose attempt died still goes out as `not_answered`."""
    arbiter._on(db, True)
    fake, cloud_id, wire, state = arbiter._linked(db)
    item = arbiter._question(db)
    now = datetime.now(timezone.utc)
    item.decision = {**item.decision, "arbiter_working": arbiter._working(item, now)}
    db.commit()
    rulings_svc.queue_for_sync(db, item)
    db.commit()
    looking_at = arbiter._due(now)
    assert flush.flush_once(db, now=looking_at, transport=wire, state=state, rng=lambda: 0) >= 1
    assert arbiter._console_status(fake, cloud_id, item) == "looking"

    # The attempt is past its limit; nothing is waiting until the sweep notices.
    item.decision = {**item.decision, "arbiter_working": arbiter._working(
        item, now - timedelta(seconds=rulings_svc.WORKING_SECONDS + 5))}
    db.commit()
    assert arbiter._rows(db, item) == []

    failed = []

    def broken_pass(db_, now_):
        failed.append(now_)
        raise RuntimeError("the triage pass failed")

    monkeypatch.setattr(flush, "requeue_triage", broken_pass)
    sweep_at = looking_at + timedelta(seconds=61)
    flush.flush_once(db, now=sweep_at, transport=wire, state=state, rng=lambda: 0)
    assert len(failed) == 1
    assert len(arbiter._rows(db, item)) == 1

    send_at = sweep_at + timedelta(seconds=6)
    assert flush.flush_once(db, now=send_at, transport=wire, state=state, rng=lambda: 0) >= 1
    assert len(failed) == 2
    assert arbiter._console_status(fake, cloud_id, item) == "not_answered"
    assert arbiter._rows(db, item) == []
