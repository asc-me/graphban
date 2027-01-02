"""A PRD whose stored id is not its display key still scopes a drain (GRPH-2718).

Console allocation stores ``PRD-2`` while the project tag renders ``GRPH-P2``. Seeded
core already holds stored id ``PRD-2``, so ``db.get(Prd, "PRD-2")`` is None. ``get_prd``
answers the display key. Delegate, drain-host and drain-notices have to accept that
key, the stored id, and the number, inside the caller's project.

Sabotage: in ``_scope_id``, replace ``keys.resolve_prd_in(db, asked, project_id)`` with
``asked if db.get(Prd, asked) is not None else <raise Validation>``. The delegate
assertions below go red: ``GRPH-P2`` is not the stored id, ``PRD-2`` is ambiguous, and
``2`` is not an id.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Alert, Enrolment, Prd


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


def _err(res) -> dict:
    assert res.get("isError"), res
    return res["structuredContent"]["error"]


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _project(client, auth, name, tag) -> str:
    r = client.post("/api/projects", json={"name": name, "tag": tag}, headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _key(client, auth, project_id=None, scopes=None) -> str:
    body = {"name": "k", "scopes": scopes or ["read", "write", "gate"]}
    if project_id is not None:
        body["project_id"] = project_id
    r = client.post("/api/api-keys", json=body, headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()["plaintext"]


def _console_prd(db, project_id, title) -> None:
    db.add(Prd(
        id="PRD-2", number=2, project_id=project_id, title=title,
        status="draft", version="v0.1", body="", linked=[],
    ))
    db.commit()


def _agent(client, key) -> str:
    return _ok(_mcp(client, key, "register_agent",
                    {"label": "planner", "branch": "gb/test"}))["agent_id"]


def _item(client, key) -> str:
    return _ok(_mcp(client, key, "create_item", {
        "title": "diagrams work", "status": "next",
        "touchpoints": ["backend/app/x.py"]}))["id"]


def _delegate(client, key, item_id, agent_id, scope):
    return _mcp(client, key, "delegate", {
        "id": item_id, "lane": "backend", "tier": "cheap", "agent_id": agent_id,
        "seat": True, "scope": scope})


def _seat_prd(db, item_key) -> str | None:
    from app.services import keys

    db.expire_all()
    item_id = keys.resolve_item(db, item_key) or item_key
    row = db.scalar(select(Enrolment).where(Enrolment.item_id == item_id)
                    .order_by(Enrolment.created_at.desc()))
    assert row is not None, item_key
    return row.prd_id


def _host(client, key, project_id, agent_id, scope):
    return client.post("/api/fleet/drain-host", headers={"X-API-Key": key}, json={
        "project_id": project_id, "agent_id": agent_id, "scope": scope, "host": "box"})


def _notice(client, key, prd_ref, project_id=None):
    body = {"prd": prd_ref, "outcome": "drained"}
    if project_id is not None:
        body["project_id"] = project_id
    return client.post("/api/fleet/drain-notices", headers={"X-API-Key": key}, json=body)


def test_display_key_stored_id_and_number_scope_the_callers_project(client, auth, db):
    """The key ``get_prd`` returns for stored id PRD-2 is what the three surfaces accept.

    Project A renders GRPH-P2. Project B and seeded core also store PRD-2. A's key
    must land on A's row for the display key, the stored id and the number, and a
    key that names no PRD in that project is still refused. A wide key that can see
    every copy does not guess.
    """
    a = _project(client, auth, "Diagrams", "GRPH")
    b = _project(client, auth, "Other", "OTHR")
    _console_prd(db, a, "Diagrams")
    _console_prd(db, b, "Other diagrams")
    db.expire_all()
    assert db.get(Prd, "PRD-2") is None
    assert db.get(Prd, (a, "PRD-2")).key == "GRPH-P2"
    assert db.get(Prd, (b, "PRD-2")).key == "OTHR-P2"

    key_a = _key(client, auth, a)
    key_b = _key(client, auth, b)
    wide = _key(client, auth, scopes=["read", "write"])
    agent_a = _agent(client, key_a)
    agent_b = _agent(client, key_b)
    item_a = _item(client, key_a)
    item_b = _item(client, key_b)

    planned = _ok(_mcp(client, key_a, "get_prd", {"prd_id": "PRD-2"}))
    assert planned["id"] == "GRPH-P2", planned
    assert planned["title"] == "Diagrams"
    assert planned["project_id"] == a
    by_number = _ok(_mcp(client, key_a, "get_prd", {"prd_id": "2"}))
    assert by_number["id"] == "GRPH-P2" and by_number["title"] == "Diagrams"
    by_key = _ok(_mcp(client, key_a, "get_prd", {"prd_id": "GRPH-P2"}))
    assert by_key["id"] == "GRPH-P2" and by_key["project_id"] == a

    other = _ok(_mcp(client, key_b, "get_prd", {"prd_id": "PRD-2"}))
    assert other["id"] == "OTHR-P2" and other["title"] == "Other diagrams"
    assert other["project_id"] == b

    for scope in (planned["id"], "PRD-2", "2"):
        got = _ok(_delegate(client, key_a, item_a, agent_a, scope))
        assert got["enrolment_code"], got
        assert _seat_prd(db, item_a) == "PRD-2", scope

    stolen = _err(_delegate(client, key_b, item_b, agent_b, "GRPH-P2"))
    assert stolen["code"] == "validation", stolen
    assert "GRPH-P2" in stolen["message"]
    unknown_scope = _err(_delegate(client, key_a, item_a, agent_a, "NOPE-P9"))
    assert unknown_scope["code"] == "validation"
    assert "NOPE-P9" in unknown_scope["message"]

    for scope in ("GRPH-P2", "PRD-2", "2"):
        hosted = _host(client, key_a, a, agent_a, scope)
        assert hosted.status_code == 404, hosted.text
        assert "GRPH-P2" in hosted.text and "is in no drain" in hosted.text
        assert "unknown scope" not in hosted.text

    missing_host = _host(client, key_a, a, agent_a, "NOPE-P9")
    assert missing_host.status_code == 404
    assert "unknown scope" in missing_host.text

    for ref in ("GRPH-P2", "PRD-2", "2"):
        noted = _notice(client, key_a, ref, a)
        assert noted.status_code == 200, noted.text
        assert noted.json()["prd"] == "PRD-2"
    missing_note = _notice(client, key_a, "NOPE-P9", a)
    assert missing_note.status_code == 404

    db.expire_all()
    live = list(db.scalars(select(Alert).where(
        Alert.prd_id == "PRD-2", Alert.cleared_at.is_(None))))
    assert live and {row.project_id for row in live} == {a}

    ambiguous = _notice(client, wide, "PRD-2")
    assert ambiguous.status_code == 404, ambiguous.text
    assert "no such PRD" in ambiguous.text
    db.expire_all()
    live = list(db.scalars(select(Alert).where(
        Alert.prd_id == "PRD-2", Alert.cleared_at.is_(None))))
    assert {row.project_id for row in live} == {a}
