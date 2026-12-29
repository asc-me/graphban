"""An id that decides the project is not a guess (GRPH-3305).

`get_prd(prd_id=…)` on a key spanning several projects read the right PRD and then named
whichever project sorts first in `resolved_project`, with the GRPH-482 note claiming the
call "named none". The same guessed value fed the audit row and the metering. Only the
note was wrong about the read — but an agent trusting it would think it had just written
to a benchmark project.

The fix resolves the call's TARGET row in `_resolve_call_project` and marks the call
decided. These tests pin the three surfaces (reply note, audit row, and the boundary
against tools that merely reference a row while creating one of their own), each from a
PRD/item in the project that sorts LAST, so the sort-order guess can never coincide with
the right answer.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.models import AgentCall


def _rpc(client, key, tool, args=None):
    return client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": tool, "arguments": args or {}}},
                       headers={"X-API-Key": key}).json()["result"]


def _call(client, key, tool, args=None):
    r = _rpc(client, key, tool, args)
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


@pytest.fixture()
def last_project(client, auth):
    """Sorts after every project the spanning key can see, so `allowed[0]` is never it."""
    return client.post("/api/projects", json={"name": "zzz-id-decided"},
                       headers=auth).json()["id"]


@pytest.fixture()
def spanning_key(client, auth, last_project):
    """No project of its own: without the fix, every call below falls through to sort order."""
    return client.post("/api/api-keys", json={"name": "spanning-id"},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def prd(client, spanning_key, last_project):
    return _call(client, spanning_key, "create_prd",
                 {"project_id": last_project, "title": "decided by id"})


@pytest.fixture()
def item(client, spanning_key, last_project):
    return _call(client, spanning_key, "create_item",
                 {"project_id": last_project, "title": "decided by id", "status": "next"})


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _audit_rows(db, tool):
    db.expire_all()
    return db.scalars(select(AgentCall).where(AgentCall.tool == tool)
                      .order_by(AgentCall.id)).all()


# ── the reply: quiet, or naming the row's own project ─────────────────────────

def test_get_prd_by_id_is_not_a_guess(client, spanning_key, prd, last_project):
    out = _call(client, spanning_key, "get_prd", {"prd_id": prd["id"]})
    assert out["project_id"] == last_project
    assert out.get("resolved_project", last_project) == last_project, (
        "the id decided the project; naming another one is worse than naming none")
    assert "resolved_project_note" not in out


def test_update_prd_by_id_is_not_a_guess(client, spanning_key, prd, last_project):
    out = _call(client, spanning_key, "update_prd",
                {"prd_id": prd["id"], "title": "renamed by id"})
    assert out["project_id"] == last_project
    assert out.get("resolved_project", last_project) == last_project
    assert "resolved_project_note" not in out


def test_update_item_by_id_is_not_a_guess(client, spanning_key, item, last_project):
    """The evidence note's live defect: a note added to an agentledger item came back
    naming a benchmark project."""
    out = _call(client, spanning_key, "update_item",
                {"id": item["id"], "evidence": [{"kind": "note", "detail": "a receipt"}]})
    assert out["project_id"] == last_project
    assert out.get("resolved_project", last_project) == last_project
    assert "resolved_project_note" not in out


# ── the audit row names the id's project, not the guess ───────────────────────

def test_the_audit_row_names_the_ids_project(client, spanning_key, prd, item,
                                             last_project, db):
    _call(client, spanning_key, "get_prd", {"prd_id": prd["id"]})
    _call(client, spanning_key, "update_item",
          {"id": item["id"], "evidence": [{"kind": "note", "detail": "a receipt"}]})
    for tool in ("get_prd", "update_item"):
        rows = _audit_rows(db, tool)
        assert rows, f"no audit row for {tool}"
        for row in rows:
            assert row.project_id == last_project, (
                f"{tool} acted on a row in {last_project} but was audited against "
                f"{row.project_id}")


def test_the_target_outranks_the_agents_registration(client, spanning_key, prd,
                                                     last_project, db):
    """A registered agent's project decides calls that name no target. When the call
    names a row in another in-scope project, the row is what it acts on."""
    me = _call(client, spanning_key, "register_agent", {"label": "first-sorted"})
    assert me["project_id"] != last_project
    out = _call(client, spanning_key, "get_prd",
                {"prd_id": prd["id"], "agent_id": me["agent_id"]})
    assert out["project_id"] == last_project
    assert "resolved_project_note" not in out
    rows = _audit_rows(db, "get_prd")
    assert rows and rows[-1].project_id == last_project


# ── a real guess still says so (GRPH-482 unchanged) ───────────────────────────

def test_a_call_with_no_target_is_still_told_what_was_chosen(client, spanning_key,
                                                             last_project):
    out = _call(client, spanning_key, "get_backlog")
    assert out["resolved_project"] != last_project
    assert "project_id" in out["resolved_project_note"]


# ── the boundary: referencing a row is not targeting it ───────────────────────

def test_create_item_with_a_foreign_prd_still_lands_in_the_resolved_project(
        client, spanning_key, prd, last_project):
    """`create_item(prd_id=…)` creates a NEW row in the resolved project; the PRD is a
    reference, not the target. Redirecting it would turn this refusal into a write in
    the PRD's project — a behaviour change wearing the note fix's clothes."""
    guess = _call(client, spanning_key, "get_backlog")["resolved_project"]
    assert guess != last_project
    r = _rpc(client, spanning_key, "create_item", {"title": "x", "prd_id": prd["id"]})
    assert r.get("isError"), r
    text = r["content"][0]["text"]
    assert f"not '{guess}'" in text, (
        "the refusal must name the project the call actually resolved to; a redirect "
        "would have filed the item in the PRD's project instead")


def test_add_memory_with_an_item_ref_still_lands_in_the_resolved_project(
        client, spanning_key, item, last_project):
    """The shard is a NEW row in the resolved project; `item_id` links it to the item
    but does not move where it lives. The guess note here is honest."""
    guess = _call(client, spanning_key, "get_backlog")["resolved_project"]
    assert guess != last_project
    out = _call(client, spanning_key, "add_memory",
                {"text": "a candidate shard", "item_id": item["id"]})
    assert out["project_id"] == guess
    assert out["resolved_project"] == guess
