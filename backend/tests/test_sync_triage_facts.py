"""GRPH-3442: item records carry `triage` (view, next_step, since, work, holds_up) behind the
`triage_facts` gate, from the code the Triage page uses.

Sabotage: make `triage.sync_facts` return a view of its own (say "waiting" for every row) and
`test_view_and_next_step_equal_the_triage_feed` fails; read `updated_at` in `_waiting_since`
and `test_since_does_not_move_when_the_description_is_edited` fails.
"""
from __future__ import annotations

import gc

import pytest

from app.models import Event, Link
from app.services import items as items_svc
from app.services import project_sync_payload as payload
from app.services import triage as triage_svc
from tests.test_project_sync_payload_bulk import (
    _fresh, _more, _project, _reads, _refs, _seeded, _statements, db,  # noqa: F401
)


@pytest.fixture()
def gate_open(monkeypatch):
    monkeypatch.setattr(payload, "triage_facts_sent", lambda db, project_id: True)


def _records(db, project_id, items):
    _fresh(db)
    return payload.entities(db, project_id, _refs(items))


def _mixed(db):
    project, prd, line = _project(db, "TRF")
    made = []
    plain = items_svc.create_item(db, title="Plain", project_id=project.id, status="next")
    reasoned = items_svc.create_item(db, title="Reasoned", project_id=project.id,
                                     status="blocked")
    reasoned.blocker = "waiting for the vendor"
    silent = items_svc.create_item(db, title="Silent", project_id=project.id, status="blocked")
    chained = items_svc.create_item(db, title="Chained", project_id=project.id,
                                    status="blocked")
    asked = items_svc.create_item(db, title="Asked", project_id=project.id, status="blocked",
                                  tags=["wait:decision"], question="Which store?",
                                  options=["a", "b"])
    asked.decision = {**asked.decision, "needs_person_at": "2026-12-29T10:00:00+00:00"}
    db.add(Link(project_id=project.id, a=chained.id, b=plain.id, type="dependency", reason="r"))
    for it in (reasoned, silent, chained):
        db.add(Event(actor_type="user", actor_id="u", actor_label="x", surface="rest",
                     action="update_item", target_type="item", target_id=it.id,
                     project_id=project.id, meta={"status": "blocked"}))
    db.commit()
    return project, [plain, reasoned, silent, chained, asked]


def test_view_and_next_step_equal_the_triage_feed(db, gate_open):
    project, items = _mixed(db)
    rows = {r["id"]: r for r in triage_svc.feed(db, project.id)["rows"]}
    records = _records(db, project.id, items)
    seen_view = False
    for item in items:
        triage = records[("item", item.key)]["body"]["triage"]
        row = rows.get(item.key)
        if row is None:
            assert "view" not in triage and "work" in triage
            continue
        seen_view = True
        assert triage["view"] == row["view"]
        if row["next_step"] == triage_svc.NOT_RECORDED:
            assert "next_step" not in triage
        else:
            assert triage["next_step"] == row["next_step"]
        assert triage["holds_up"] == row["holds_up"]
    assert seen_view
    listed_views = {rows[item.key]["view"] for item in items if item.key in rows}
    assert listed_views == {"needs_you", "waiting", "no_reason"}
    assert rows[items[4].key]["view"] == "needs_you"
    assert records[("item", items[0].key)]["body"]["triage"]["holds_up"] == [
        {"id": items[3].key, "title": "Chained", "status": "blocked"}]


def test_since_does_not_move_when_the_description_is_edited(db, gate_open):
    project, items = _mixed(db)
    blocked, asked = items[1], items[4]
    before = _records(db, project.id, items)
    blocked_before = before[("item", blocked.key)]["body"]["triage"]
    asked_before = before[("item", asked.key)]["body"]["triage"]
    assert "since" in blocked_before
    assert "since" in asked_before
    assert asked_before["since"] == payload._iso(asked.created_at)
    blocked.description = "Edited later.\n"
    asked.description = "Edited later.\n"
    db.commit()
    after = _records(db, project.id, items)
    assert after[("item", blocked.key)]["body"]["triage"]["since"] == blocked_before["since"]
    assert after[("item", asked.key)]["body"]["triage"]["since"] == asked_before["since"]


def test_without_the_gate_no_triage_key_is_sent(db):
    project, items = _mixed(db)
    records = _records(db, project.id, items)
    assert all("triage" not in r["body"] for r in records.values())


def test_2000_items_read_what_20_do(db, gate_open):
    project_id, small = _seeded(db, 20, "TRG")
    _fresh(db)
    few = _reads(_statements(lambda: payload.backfill(db, project_id)))
    _more(db, project_id, 1980)
    _fresh(db)
    many = _reads(_statements(lambda: payload.backfill(db, project_id)))
    assert len(many) <= len(few) + 4, (len(few), len(many))
