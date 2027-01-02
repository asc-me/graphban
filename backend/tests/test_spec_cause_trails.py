"""GRPH-3732 — trace a gap to the work behind it: range, ticket, PRD section, instructions."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from app.models import (AgentInstruction, AppTopology, Delegation, FlowStage, Item, Prd,
                        PrdVersion, StackFirstSeen)
from app.services import spec_causes as causes
from app.services import stack as stack_svc

from tests.test_harness_telemetry import _agent, _item, db, key, proj  # noqa: F401

SHA1, SHA2, SHA3 = "1" * 40, "2" * 40, "3" * 40


def _body(sha, *, web=False):
    body = {
        "project_id": "x", "producer_id": "gban", "producer_version": "1", "mapped_sha": sha,
        "components": [{"id": "api", "dir": "backend", "label": "API",
                       "provenance": {"file": "backend/main.py", "rule": "r", "line": 1}}],
        "infrastructure": [], "external": [], "edges": [],
    }
    if web:
        body["components"].append({"id": "web", "dir": "web", "label": "Web",
                                   "provenance": {"file": "web/src/main.tsx", "rule": "r",
                                                  "line": 1}})
        body["edges"] = [{"from": "web", "to": "api", "protocol": "http", "label": "calls",
                          "provenance": {"file": "web/src/api.ts", "rule": "r", "line": 2}}]
    return body


def _merge(db, item_id, sha):
    it = db.get(Item, item_id)
    now = datetime.now(timezone.utc)
    it.status = "done"
    it.evidence = list(it.evidence or []) + [{"kind": "url", "detail": "merged by gbfleet",
                                              "commit": sha, "url": ""}]
    db.add(FlowStage(project_id=it.project_id, item_id=item_id, stage="waiting_to_merge",
                     started_at=now, ended_at=now))
    db.commit()


def _two_maps(db, proj, between):
    stack_svc.replace_app_topology(db, proj, _body(SHA1), posted_by="t")
    between()
    stack_svc.replace_app_topology(db, proj, _body(SHA2, web=True), posted_by="t")


def test_a_part_added_by_one_ticket_is_traced_to_each_step(client, key, proj, db):
    item = _item(client, key, "add web", touchpoints=["web/*"])
    planner = _agent(client, key, "planner")

    def between():
        it = db.get(Item, item)
        it.prd_id, it.prd_section, it.baseline_at_claim = "GRPH-P1", "The web", "1.0"
        db.add(Prd(id="GRPH-P1", project_id=proj, number=1, title="p", body="## The web\n\nAdd a web.\n"))
        db.add(PrdVersion(prd_id="GRPH-P1", project_id=proj, version="1.0",
                          body="## The web\n\nAdd a web.\n"))
        db.add(AgentInstruction(hash="h" * 64, text="build the web", skills={"graphban-work": "v1"}))
        db.add(Delegation(id="D-1", project_id=proj, item_id=item, delegated_by=planner, lane="backend",
                          requested_tier="cheap", outcome="signed_off", instructions_hash="h" * 64))
        db.commit()
        _merge(db, item, "c" * 40)

    _two_maps(db, proj, between)
    row = db.scalars(select(StackFirstSeen).where(StackFirstSeen.key == "app:web")).one()
    assert (row.from_sha, row.to_sha) == (SHA1, SHA2)
    # The part that was already mapped has no range recorded.
    assert db.scalars(select(StackFirstSeen).where(StackFirstSeen.key == "app:backend")).first() is None
    t = causes.trail(db, proj, "part", "app:web")
    assert t["status"] == "traced" and t["missing"] == []
    assert t["gap"] == {"kind": "part", "key": "app:web"}                      # step 1
    assert [x["id"] for x in t["tickets"]] == [item]                            # step 2
    assert t["prd_section"]["version"] == "1.0" and "Add a web" in t["prd_section"]["text"]  # 3
    assert t["instructions"]["text"] == "build the web"                        # step 4
    c = causes.trail(db, proj, "connection", causes.connection_key("app:web", "app:backend"))
    assert c["status"] == "traced" and c["tickets"][0]["id"] == item


def test_two_tickets_are_both_named_and_none_is_picked(client, key, proj, db):
    a = _item(client, key, "a", touchpoints=["web/*"])
    b = _item(client, key, "b", touchpoints=["web/src/main.tsx"])

    def between():
        _merge(db, a, "a" * 40)
        _merge(db, b, "b" * 40)

    _two_maps(db, proj, between)
    t = causes.trail(db, proj, "part", "app:web")
    assert t["status"] == "ambiguous"
    assert sorted(x["id"] for x in t["tickets"]) == sorted([a, b])
    assert t["prd_section"] is None and t["instructions"] is None


def test_a_change_with_no_ticket_ends_the_trail(client, key, proj, db):
    other = _item(client, key, "other", touchpoints=["docs/*"])
    _two_maps(db, proj, lambda: _merge(db, other, "d" * 40))
    t = causes.trail(db, proj, "part", "app:web")
    assert t["status"] == "no_ticket" and t["tickets"] == []


def test_a_missing_step_is_named_and_an_old_part_has_no_range(client, key, proj, db):
    item = _item(client, key, "bare", touchpoints=["web/*"])
    _two_maps(db, proj, lambda: _merge(db, item, "e" * 40))
    t = causes.trail(db, proj, "part", "app:web")
    assert t["status"] == "traced"
    assert any(m.startswith("prd_section") for m in t["missing"])
    assert any(m.startswith("instructions") for m in t["missing"])
    old = causes.trail(db, proj, "part", "app:backend")
    assert old["status"] == "unknown" and old["missing"][0].startswith("range")


def test_building_and_reading_a_trail_calls_no_network_and_writes_nothing(
        client, key, proj, db, monkeypatch):
    import socket

    item = _item(client, key, "quiet", touchpoints=["web/*"])
    _two_maps(db, proj, lambda: _merge(db, item, "f" * 40))

    def no_net(*a, **k):
        raise AssertionError("network call")

    monkeypatch.setattr(socket.socket, "connect", no_net)
    monkeypatch.setattr(socket, "create_connection", no_net)
    from sqlalchemy import event
    from app.db import engine

    writes = []
    def spy(conn, cursor, statement, *a):
        if statement.lstrip().split(None, 1)[0].upper() in ("INSERT", "UPDATE", "DELETE"):
            writes.append(statement)
    event.listen(engine, "before_cursor_execute", spy)
    try:
        causes.trail(db, proj, "part", "app:web")
        causes.summary(db, proj)
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    assert writes == []


def test_the_causes_route_counts_trails_and_reads_only(client, auth, key, proj, db):
    r = client.get(f"/api/specs/causes?project_id={proj}", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["counts"] == {"trails": 0, "with_missing_step": 0, "ambiguous": 0,
                                  "no_ticket": 0, "causes": {}, "undecided": 0, "rejected": 0}
