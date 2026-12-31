"""GRPH-3439: an agent label goes to the console without its host unless sharing is on.

Dropping the ``short_agent_label`` call in ``holders`` or ``_display_actor`` fails the
digest/backfill test below: the host ``mac:wt-2`` shows up in a label.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.db import SessionLocal
from app.models import Agent, Event, SyncManifest
from app.services import digest_publish
from app.services import project_sync_lifecycle as lifecycle
from app.services import project_sync_payload as payload
from tests.test_project_sync_payload import USER_ID, _world

HOST = "mac:wt-2"
LABEL = f"opus @ {HOST}"


@pytest.fixture()
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.mark.parametrize("label,hosts,want", [
    (LABEL, (HOST,), "opus"),
    ("@ mac", (), "agent"),
    ("plain", (), "plain"),
    ("mac", ("mac",), "agent"),
    ("opus on mac review", ("mac",), "opus on review"),
])
def test_short_agent_label(label, hosts, want):
    assert payload.short_agent_label(label, hosts) == want


def _held(db, monkeypatch, *, share):
    monkeypatch.setattr(payload, "holders_allowed", lambda _db, _pid: True)
    monkeypatch.setattr(payload, "details_shared", lambda _db, _pid: share)
    world = _world(db)
    pid = world["project"].id
    db.add(Agent(id="ag_3439", project_id=pid, number=93, api_key_id="k_p89_payload",
                 label=LABEL, capabilities={"vendor": "anthropic", "host": HOST}))
    world["item"].claimed_by = "ag_3439"
    db.add(Event(actor_type="agent", actor_id="ag_3439", actor_label=f"worker {HOST}",
                 surface="mcp", action="update_item", target_type="item",
                 target_id=world["item"].id, project_id=pid, meta={"status": "review"}))
    db.add(Event(actor_type="user", actor_id="", actor_label=f"Ada @ {HOST}",
                 surface="rest", action="update_item", target_type="item",
                 target_id=world["item"].id, project_id=pid, meta={"status": "done"}))
    db.commit()
    return world, pid


def test_digest_and_backfill_carry_no_host_when_sharing_is_off(db, monkeypatch):
    world, pid = _held(db, monkeypatch, share=False)
    rows = digest_publish._item_rows(db, pid, datetime(2000, 1, 1, tzinfo=timezone.utc), True)
    digest = next(r for r in rows if r["id"] == world["item"].key)
    assert digest["held_by"]["label"] == "opus"
    body = next(r["body"] for r in payload.backfill(db, pid) if r["id"] == world["item"].key)
    assert body["held_by"]["label"] == "opus"
    actors = [h["actor"] for h in body["status_history"]]
    assert "worker" in actors
    assert HOST not in str(digest) and HOST not in str(
        [body["held_by"], actors[:-1]])
    # A person's name is not shortened, even with an @ and a host in it.
    assert actors[-1] == f"Ada @ {HOST}"


def test_labels_go_as_registered_when_sharing_is_on(db, monkeypatch):
    world, pid = _held(db, monkeypatch, share=True)
    body = next(r["body"] for r in payload.backfill(db, pid) if r["id"] == world["item"].key)
    assert body["held_by"]["label"] == LABEL
    assert f"worker {HOST}" in [h["actor"] for h in body["status_history"]]


def test_bulk_and_single_builds_give_the_same_body(db, monkeypatch):
    world, pid = _held(db, monkeypatch, share=False)
    bulk = next(r["body"] for r in payload.backfill(db, pid) if r["id"] == world["item"].key)
    assert payload.entity(db, "item", world["item"].key)["body"] == bulk


def test_resume_queues_only_the_item_whose_label_had_a_host(db, monkeypatch):
    world, pid = _held(db, monkeypatch, share=True)
    for record in payload.backfill(db, pid):
        db.add(SyncManifest(project_id=pid, entity_type=record["type"],
                            entity_id=record["id"], version=1, hash=record["hash"]))
    db.commit()
    assert lifecycle._resume(db, pid, datetime.now(timezone.utc)) == 0
    monkeypatch.setattr(payload, "details_shared", lambda _db, _pid: False)
    assert lifecycle._resume(db, pid, datetime.now(timezone.utc)) == 1
