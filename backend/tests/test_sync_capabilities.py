"""GRPH-3440: the box remembers what the console accepts and reports what it sends.

Runs against ``FakeConsole``, which refuses an unknown or repeated name in ``sends`` and a
``detail_sharing`` that is not on/off (GBC-P37).
"""
from __future__ import annotations

import httpx
import pytest

from app.models import SyncLink
from app.services import box_push, code_sync
from app.services import project_sync_lifecycle as lifecycle
from app.services import project_sync_flush as flush
from tests.test_project_sync_holders import TOKEN, Box, db  # noqa: F401  (db is the fixture)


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


def test_triage_facts_alone_reports_sends_without_the_setting(db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts")
    box.tail()
    assert _bodies(box) == [{"effective_sync": "full", "sends": ["triage_facts"]}]


def test_turning_sharing_on_and_off_is_reported_and_an_unchanged_report_is_not_repeated(
        db, monkeypatch):
    box = _box(db, monkeypatch, "triage_facts", "detail_sharing")
    box.tail()
    assert _bodies(box) == [{"effective_sync": "full", "detail_sharing": "off",
                             "sends": ["triage_facts", "detail_sharing"]}]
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
