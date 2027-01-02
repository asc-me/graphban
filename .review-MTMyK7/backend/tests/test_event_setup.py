"""GRPH-3596: `events` calls named handlers; `app.event_setup` registers them."""
import importlib
import subprocess
import sys

import pytest
from sqlalchemy import select

from app import event_setup
from app.db import SessionLocal
from app.models import Event, SyncOutbox, SyncProject
from app.services import events, project_sync_outbox as outbox


@pytest.fixture()
def db(client):
    session = SessionLocal()
    try:
        session.add(SyncProject(local_project_id="core", cloud_project_id="cloud-1",
                                sync_level=outbox.SYNC_LEVEL_SYNC))
        session.commit()
        yield session
    finally:
        session.close()


def _record(db, action="create_item"):
    return events.record(db, actor_type="system", surface="rest", action=action,
                         target_type="item", target_id="ITEM-1", project_id="core")


def test_event_and_outbox_row_are_saved_together(db):
    assert _record(db) is not None
    assert db.scalar(select(Event).where(Event.target_id == "ITEM-1")) is not None
    assert db.get(SyncOutbox, ("core", "item", "ITEM-1")) is not None


def test_neither_is_saved_when_the_transaction_rolls_back(db):
    # `record` commits at its end; roll back the same transaction before that point.
    real = events.handler("note_event")

    def note_then_fail(*a, **kw):
        real(*a, **kw)
        raise RuntimeError("boom")

    events.register_handler("note_event", note_then_fail)
    try:
        assert _record(db) is None
    finally:
        event_setup.setup()
    db.expire_all()
    assert db.scalar(select(Event).where(Event.target_id == "ITEM-1")) is None
    assert db.get(SyncOutbox, ("core", "item", "ITEM-1")) is None


@pytest.mark.parametrize("name", events.REQUIRED_HANDLERS)
def test_missing_handler_raises_and_saves_nothing(db, monkeypatch, name):
    monkeypatch.delitem(events._HANDLERS, name)
    with pytest.raises(events.HandlerMissing) as err:
        _record(db)
    assert name in str(err.value) and "event_setup" in str(err.value)
    db.rollback()
    assert db.scalar(select(Event).where(Event.target_id == "ITEM-1")) is None


def test_setup_twice_changes_nothing():
    before = dict(events._HANDLERS)
    event_setup.setup()
    event_setup.setup()
    assert events._HANDLERS == before


@pytest.mark.parametrize("module", ["app.main", "app.cli", "app.bootstrap", "app.seed",
                                    "app.migrate"])
def test_every_entry_point_registers_the_same_handlers(module):
    code = (
        "import importlib, sys\n"
        f"m = importlib.import_module({module!r})\n"
        "if hasattr(m, '_session'): m._session().close()\n"
        "from app.services import events\n"
        "print(sorted((k, v.__module__ + '.' + v.__name__) for k, v in events._HANDLERS.items()))\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                         cwd=".", env={**__import__("os").environ, "PYTHONPATH": "."})
    assert out.returncode == 0, out.stderr[-500:]
    expected = sorted((k, v.__module__ + "." + v.__name__) for k, v in events._HANDLERS.items())
    assert out.stdout.strip() == str(expected)


def _refusal_project(db, target_type, target_id):
    events.record_refusal(db, rule_id=None, surface="rest", where="GET /x", status=409,
                          detail="no", target_type=target_type, target_id=target_id)
    return db.scalars(select(Event).where(Event.action == "refusal_unmapped")
                      .order_by(Event.id.desc())).first().project_id


def test_refusal_project_for_ticket_prd_and_shard(client, auth, db):
    """GRPH-3636: the project of a refusal's target comes through the `resolve_key` handler."""
    from app.models import Item, LegacyEntityKey, MemoryShard, Prd

    db.add_all([Item(id="T-1", project_id="core", number=1, title="t"),
                Prd(id="PRD-7", project_id="core", number=7, title="p", body=""),
                MemoryShard(id="s_1", project_id="core", text="x"),
                LegacyEntityKey(old_key="OLD-1", entity_type="item", entity_id="T-1",
                                project_id="core")])
    db.commit()
    assert _refusal_project(db, "item", "T-1") == "core"
    assert _refusal_project(db, "item", "OLD-1") == "core"  # an old key
    assert _refusal_project(db, "prd", "PRD-7") == "core"
    assert _refusal_project(db, "shard", "s_1") == "core"
