"""GRPH-3442: item records carry `triage` (view, next_step, since, work, holds_up) behind the
`triage_facts` gate, from the code the Triage page uses.

Sabotage: make `triage.sync_facts` return a view of its own (say "waiting" for every row) and
`test_view_and_next_step_equal_the_triage_feed` fails; read `updated_at` in `_waiting_since`
and `test_since_does_not_move_when_the_description_is_edited` fails; take the newest audit row
that names `blocked` in `_blocked_by_log` and
`test_since_does_not_move_when_update_item_edits_the_description[audit_log]` fails; read a
whole build's links by lists of ids again (drop `whole and` in `_Bulk`) and
`test_2000_items_read_what_20_do` fails with 41 reads against 44.
"""
from __future__ import annotations

import gc
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.models import Event, FlowStage, Link
from app.services import items as items_svc
from app.services import project_sync_payload as payload
from app.services import triage as triage_svc
from tests.test_mcp_errors import _call, _key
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
    # The same number, with no allowance: a read per 500 ids is a read that grows.
    assert len(many) == len(few), (len(few), len(many))


# ---- `since` when the ticket is written the way agents write it: over `/api/mcp` -------------
#
# `mcp_server._audit_tool` logs `meta.status` on every item write whose result carries evidence.
# A description-only `update_item` on a blocked ticket with evidence therefore logs one more
# row naming `blocked`. Editing the ORM object, as the test above does, logs nothing.

SOURCES = ("stage_record", "audit_log")


def _tool(client, key, name, **arguments):
    result = _call(client, key, name, {"project_id": "core", **arguments})["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


def _blocked_over_mcp(client, auth):
    """A blocked ticket that carries evidence, with every write made through `/api/mcp`."""
    key = _key(client, auth)
    dep = _tool(client, key, "create_item", title="The work it waits on", status="next")
    made = _tool(client, key, "create_item", title="Waits")
    _tool(client, key, "update_item", id=made["id"],
          evidence=[{"kind": "note", "detail": "looked at it"}])
    _tool(client, key, "update_item", id=made["id"], status="blocked",
          blocker=f"needs {dep['id']}")
    return key, made["id"]


def _blocked_rows(db, item):
    """The audit rows that name `blocked` for `item`, oldest first."""
    rows = db.scalars(select(Event).where(
        Event.target_type == "item", Event.target_id.in_((item.id, item.key)))
        .order_by(Event.id)).all()
    return [e for e in rows if (e.meta or {}).get("status") == "blocked"]


def _only_the_log(db, item) -> None:
    """Drop the ticket's stage rows, so `since` can only come from the audit log."""
    db.execute(delete(FlowStage).where(FlowStage.item_id == item.id))
    db.commit()


def _since(db, item):
    _fresh(db)
    body = payload.entities(db, item.project_id, _refs([item]))[("item", item.key)]["body"]
    return body["triage"].get("since")


@pytest.mark.parametrize("source", SOURCES)
def test_since_does_not_move_when_update_item_edits_the_description(
        client, auth, db, gate_open, source):
    key, item_key = _blocked_over_mcp(client, auth)
    item = items_svc.get_item(db, item_key)
    assert item.status == "blocked" and item.evidence
    if source == "audit_log":
        _only_the_log(db, item)
    before = _since(db, item)
    assert before
    logged = len(_blocked_rows(db, item))
    assert logged >= 1

    _tool(client, key, "update_item", id=item_key, description="Edited later.\n")

    db.expire_all()
    assert item.description.startswith("Edited later.")
    # The edit did log another row that names `blocked`: the row that used to move `since`.
    assert len(_blocked_rows(db, item)) == logged + 1
    if source == "audit_log":
        assert db.scalar(select(FlowStage.id).where(FlowStage.item_id == item.id)) is None
    assert _since(db, item) == before


@pytest.mark.parametrize("source", SOURCES)
def test_since_is_the_latest_move_into_blocked(client, auth, db, gate_open, source):
    key, item_key = _blocked_over_mcp(client, auth)
    item = items_svc.get_item(db, item_key)
    first = _since(db, item)
    blocker = item.blocker
    _tool(client, key, "update_item", id=item_key, status="next", blocker="")
    db.expire_all()
    assert item.status == "next"
    assert _since(db, item) is None
    _tool(client, key, "update_item", id=item_key, status="blocked", blocker=blocker)
    _tool(client, key, "update_item", id=item_key, description="Edited after the second block.\n")
    db.expire_all()
    assert item.status == "blocked"
    if source == "audit_log":
        _only_the_log(db, item)
    second = _since(db, item)
    assert second and second > first
    # Not the edit that came after it either.
    edit = _blocked_rows(db, item)[-1]
    assert second < payload._iso(edit.ts)


def test_a_ticket_blocked_with_no_evidence_still_has_since(client, auth, db, gate_open):
    """No evidence, so the audit log never names `blocked`: the stage record is the source."""
    key = _key(client, auth)
    dep = _tool(client, key, "create_item", title="The work it waits on", status="next")
    made = _tool(client, key, "create_item", title="Waits")
    _tool(client, key, "update_item", id=made["id"], status="blocked",
          blocker=f"needs {dep['id']}")
    item = items_svc.get_item(db, made["id"])
    assert item.status == "blocked" and not _blocked_rows(db, item)
    stage = db.scalars(select(FlowStage).where(
        FlowStage.item_id == item.id, FlowStage.ended_at.is_(None))).one()
    assert stage.stage == "blocked"
    before = _since(db, item)
    assert before == payload._iso(stage.started_at)
    _tool(client, key, "update_item", id=made["id"], description="Edited later.\n")
    assert _since(db, item) == before


def test_the_log_reads_only_item_statuses():
    """A refusal logs its HTTP code as `meta.status`: that is not the ticket leaving `blocked`."""
    t0 = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc)

    def row(n, status):
        return SimpleNamespace(id=n, ts=t0 + timedelta(minutes=n), meta={"status": status})

    log = [row(1, "next"), row(2, "blocked"), row(3, 409), row(4, "blocked"), row(5, None)]
    assert triage_svc._blocked_by_log(log) == t0 + timedelta(minutes=2)
    assert triage_svc._blocked_by_log(list(reversed(log))) == t0 + timedelta(minutes=2)
    assert triage_svc._blocked_by_log(log + [row(6, "in_progress")]) is None
    assert triage_svc._blocked_by_log([]) is None
