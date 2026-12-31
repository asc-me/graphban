"""GRPH-3440: the box remembers what the console accepts and reports what it sends.

Runs against ``FakeConsole``, which refuses an unknown or repeated name in ``sends`` and a
``detail_sharing`` that is not on/off (GBC-P37).
"""
from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import SyncLink, SyncOutbox, SyncProject
from app.security import secrets
from app.services import box_push, code_sync, link_device
from app.services import project_sync_lifecycle as lifecycle
from app.services import project_sync_flush as flush
from tests.test_project_sync_holders import CONSOLE, TOKEN, Box, db  # noqa: F401  (db is the fixture)


class _Receipt:
    def __init__(self, caps):
        self.caps = caps

    def json(self):
        return {"capabilities": self.caps}


def _receipt(db, *caps):
    box_push._read_receipt(_Receipt(list(caps)), db)
    db.expire_all()


def _bodies(box):
    return [b for _, _, b in box.console.report_bodies]


def _box(db, monkeypatch, *caps):
    box = Box(db, monkeypatch)
    box.choose("full")
    _receipt(db, *caps)
    return box


def test_a_console_that_lists_neither_gets_the_body_it_always_got(db, monkeypatch):
    box = _box(db, monkeypatch)
    box.tail()
    assert _bodies(box) == [{"effective_sync": "full"}]
    box.mapping().share_details = True
    db.commit()
    box.tail()
    assert _bodies(box) == [{"effective_sync": "full"}]  # nothing to say, nothing sent


def test_the_capabilities_are_kept_with_the_link_across_a_restart(db, monkeypatch):
    _box(db, monkeypatch, "triage_facts", "detail_sharing")
    box_push.reset_refusal()  # a restart: every process global is gone
    assert box_push.group_capabilities(db) == (True, True)
    link = db.get(SyncLink, "instance")
    assert link.triage_facts_seen and link.detail_sharing_seen
    _receipt(db, "triage_facts")  # a later receipt that lists one only
    assert box_push.group_capabilities(db) == (True, False)
    _receipt(db)
    assert box_push.group_capabilities(db) == (False, False)


def test_push_box_view_stores_the_receipt_capabilities_for_a_fresh_session(db, monkeypatch):
    """The production push, not a direct `_read_receipt` call: a later worker still knows."""
    box = Box(db, monkeypatch)
    box.console.receipt_capabilities = ["triage_facts", "detail_sharing"]
    out = box_push.push_box_view(db, cloud_url=CONSOLE, api_key=TOKEN)
    assert out["pushed"] is True
    box_push.reset_refusal()
    other = SessionLocal()
    try:
        assert box_push.group_capabilities(other) == (True, True)
        link = other.get(SyncLink, "instance")
        assert link.triage_facts_seen and link.detail_sharing_seen
    finally:
        other.close()


def test_triage_facts_alone_reports_sends_without_the_setting(db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts")
    box.tail()
    assert _bodies(box) == [{"effective_sync": "full", "sends": ["triage_facts", "answer_decision"]}]


def test_turning_sharing_on_and_off_is_reported_and_an_unchanged_report_is_not_repeated(
        db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts", "detail_sharing")
    box.tail()
    assert _bodies(box) == [{"effective_sync": "full", "detail_sharing": "off",
                             "sends": ["triage_facts", "detail_sharing", "answer_decision"]}]
    box.tail()
    assert len(_bodies(box)) == 1
    box.mapping().share_details = True
    db.commit()
    box.tail()
    assert [b["detail_sharing"] for b in _bodies(box)] == ["off", "on"]
    box.mapping().share_details = False
    db.commit()
    box.tail()
    assert [b["detail_sharing"] for b in _bodies(box)] == ["off", "on", "off"]


def test_the_sharing_gate_opens_only_after_the_200(db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts", "detail_sharing")
    box.mapping().share_details = True
    db.commit()
    assert not lifecycle.triage_facts_on(db, box.mapping())
    box.console.status_once(500)
    box.tail()  # the report fails
    assert not lifecycle.triage_facts_on(db, box.mapping())
    assert not lifecycle.detail_fields_on(db, box.mapping())
    box.tail()
    mapping = box.mapping()
    assert lifecycle.triage_facts_on(db, mapping)
    assert lifecycle.detail_fields_on(db, mapping)


def test_turning_sharing_off_closes_the_gate_at_once_and_the_next_sync_reports_off(
        db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts", "detail_sharing")
    box.mapping().share_details = True
    db.commit()
    box.tail()
    assert lifecycle.detail_fields_on(db, box.mapping())
    box.mapping().share_details = False
    db.commit()
    box.console.status_once(503)  # unreachable
    box.tail()
    mapping = box.mapping()
    assert not lifecycle.detail_fields_on(db, mapping)
    assert mapping.reported_detail_sharing == "on"  # what was last reported stays stored
    box.tail()
    assert box.mapping().reported_detail_sharing == "off"
    assert _bodies(box)[-1]["detail_sharing"] == "off"


@pytest.mark.parametrize("field", ["triage", "question", "asked_by", "host",
                                   "recommendations", "arbiter"])
def test_a_422_naming_a_group_field_is_a_level_refusal(field):
    assert field in flush._LEVEL_FIELDS
    from app.services import digest_publish
    assert "asked_by" in digest_publish._HOLDER_FIELDS


@pytest.mark.parametrize("field", ["triage", "question", "asked_by", "host",
                                   "recommendations", "arbiter"])
def test_a_422_naming_a_group_field_parks_nothing_and_rebuilds(db, monkeypatch, field):
    box = _box(db, monkeypatch, "triage_facts", "detail_sharing")
    box.tail()
    assert lifecycle.triage_facts_on(db, box.mapping())
    item = box.item("Needs a push")
    # A later receipt listed neither group. The stored report still names them until
    # the 422 forces a refresh, and that refresh is what the rebuilt push follows.
    link = db.get(SyncLink, "instance")
    link.triage_facts_seen = False
    link.detail_sharing_seen = False
    db.commit()
    reports_before = len(box.console.report_bodies)
    box.console.refuse_entities_once(field)
    box.flush()
    db.expire_all()
    parked = [row for row in db.scalars(select(SyncOutbox).where(
        SyncOutbox.project_id == "core")) if row.parked_reason]
    assert parked == []
    assert len(box.console.report_bodies) > reports_before
    held = box.console.reported.get((TOKEN, box.cloud), {})
    assert not held.get("sends")
    assert not lifecycle.triage_facts_on(db, box.mapping())
    stored = [e for e in box.console.entities(box.cloud)
              if e["type"] == "item" and e["id"] == item.key]
    assert stored, "the rebuilt push stored the item under the gate the console now holds"
    body = stored[0]["body"]
    for name in ("triage", "question", "asked_by", "host", "recommendations", "arbiter"):
        assert name not in body


def _pending_signin(db, console_url):
    link = db.get(SyncLink, "instance")
    link.pending_device_enc = secrets.encrypt(json.dumps({
        "console_url": console_url, "user_code": "ABCD-EFGH",
        "verification_url": f"{console_url}/link",
        "expires_at": "2030-01-01T00:00:00Z", "interval": 5,
        "device_code": "dev-code-1",
    }))
    db.commit()


def _approve_poll(monkeypatch):
    def post(url, json=None, timeout=None, **kw):
        return httpx.Response(200, json={
            "status": "approved", "org": {"id": "o1", "name": "Acme"},
            "email": "ada@example.test", "token": TOKEN, "deployment_id": "dep-1",
        }, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(link_device.httpx, "post", post)


def test_poll_to_a_different_console_forgets_both(db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts", "detail_sharing")
    box.tail()
    assert box.mapping().reported_sends
    assert box.mapping().reported_detail_sharing
    _pending_signin(db, "https://other.example")
    _approve_poll(monkeypatch)
    assert link_device.poll(db)["status"] == "approved"
    db.expire_all()
    assert box_push.group_capabilities(db) == (False, False)
    for mapping in db.scalars(select(SyncProject)):
        assert mapping.reported_sends is None
        assert mapping.reported_detail_sharing is None


def test_poll_to_the_same_console_keeps_both(db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts", "detail_sharing", "scan_secrets")
    box.tail()
    sends = box.mapping().reported_sends
    sharing = box.mapping().reported_detail_sharing
    assert sends and sharing
    _pending_signin(db, CONSOLE)
    _approve_poll(monkeypatch)
    assert link_device.poll(db)["status"] == "approved"
    db.expire_all()
    assert box_push.group_capabilities(db) == (True, True)
    assert box_push.scan_categories_seen(db) == {"secrets"}
    mapping = box.mapping()
    assert mapping.reported_sends == sends
    assert mapping.reported_detail_sharing == sharing


def test_linking_to_another_console_forgets_both(db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts", "detail_sharing")
    box.tail()
    assert box.mapping().reported_sends
    code_sync.set_link(db, cloud_url="https://other.example", api_key="")
    db.expire_all()
    assert box_push.group_capabilities(db) == (False, False)
    mapping = box.mapping()
    assert mapping.reported_sends is None and mapping.reported_detail_sharing is None
    # The same console again keeps what it learned.
    _receipt(db, "triage_facts")
    code_sync.set_link(db, cloud_url="https://other.example", api_key="")
    assert box_push.group_capabilities(db) == (True, False)
