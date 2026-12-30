"""A thread's item or PRD must belong to the thread's project.

Two organisations: the caller works in `core`; the other organisation's project holds an
item and a PRD the caller cannot read.
"""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AssistantProposedAction, AssistantThread, Item, Organization, Prd, Project
from app.providers.toolcall import ToolCall
from app.services import assistant as asst
from app.services import assistant_approval as approval
from app.services import items as items_svc
from app.services import prds as prds_svc


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def other(db):
    """An item and a PRD in a project of another organisation the caller cannot read."""
    db.add(Organization(id="orgX", name="Org X"))
    db.flush()
    db.add(Project(id="projX", name="Proj X", tag="PJX", org_id="orgX"))
    db.commit()
    item = items_svc.create_item(db, title="secret item", description="SECRET-ITEM", project_id="projX")
    prd = prds_svc.create_prd(db, title="secret prd", body="SECRET-PRD", project_id="projX")
    return {"item": item.id, "prd": prd.id}


def _mismatched_thread(db, entity_type, entity_id):
    """A row as it could already exist: its entity is in another project."""
    t = AssistantThread(id="th_mismatch", project_id="core", entity_type=entity_type,
                        entity_id=entity_id, provider="stub")
    db.add(t)
    db.commit()
    return t


def _create(client, auth, entity_type, entity_id):
    return client.post("/api/assistant/threads", json={
        "project_id": "core", "entity_type": entity_type, "entity_id": entity_id}, headers=auth)


@pytest.mark.parametrize("kind", ["item", "prd"])
def test_create_refused_for_other_project_and_missing_alike(client, auth, other, kind):
    foreign = _create(client, auth, kind, other[kind])
    missing = _create(client, auth, kind, "NOPE-999")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()


def test_create_in_unreadable_project_refused(client, auth, other):
    r = client.post("/api/assistant/threads", json={
        "project_id": "projX", "entity_type": "item", "entity_id": other["item"]}, headers=auth)
    assert r.status_code in (403, 404)


@pytest.mark.parametrize("kind", ["item", "prd"])
def test_mismatched_thread_gives_no_context(db, other, kind):
    t = _mismatched_thread(db, kind, other[kind])
    ctx = asst.thread_context(db, t)
    assert "SECRET" not in ctx and "secret" not in ctx


@pytest.mark.parametrize("kind", ["item", "prd"])
def test_mismatched_thread_message_refused(client, auth, db, other, kind):
    t = _mismatched_thread(db, kind, other[kind])
    r = client.post(f"/api/assistant/threads/{t.id}/message", json={"message": "hi"}, headers=auth)
    assert r.status_code == 404 and "SECRET" not in r.text


def test_mismatched_thread_no_diagram_preview_or_stage(db, other):
    t = _mismatched_thread(db, "prd", other["prd"])
    res, action = approval.process_call(db, t, "u1", ToolCall(
        id="c", name="edit_diagram", input={"lang": "mermaid", "source": "graph TD; A-->B"}))
    assert action is None and res.is_error
    res, action = approval.process_call(db, t, "u1", ToolCall(
        id="c2", name="update_prd", input={"body": "overwritten"}))
    assert action is None and res.is_error


def _staged(db, t, tool, args):
    a = AssistantProposedAction(id="pa_x", thread_id=t.id, project_id="core", tool=tool,
                                args=args, summary="s", status="pending", provider="stub")
    db.add(a)
    db.commit()
    return a


def test_mismatched_thread_apply_refused(client, auth, db, other):
    t = _mismatched_thread(db, "prd", other["prd"])
    a = _staged(db, t, "update_prd", {"body": "overwritten"})
    r = client.post(f"/api/assistant/actions/{a.id}/apply", headers=auth)
    assert r.status_code == 404
    action, result = approval.apply(db, a.id, user_id="u1")
    assert result == "not found" and action.status == "pending"
    db.expire_all()
    assert db.get(Prd, other["prd"]).body == "SECRET-PRD"


def test_mismatched_thread_revert_refused(db, other):
    t = _mismatched_thread(db, "item", other["item"])
    a = _staged(db, t, "update_item", {"description": "x"})
    a.status = "applied"
    a.prior_value = {"description": "overwritten"}
    db.commit()
    action, result = approval.revert(db, a.id, user_id="u1")
    assert result == "not found" and action.status == "applied"
    db.expire_all()
    assert db.get(Item, other["item"]).description == "SECRET-ITEM"


def test_every_entity_type_has_a_project_check(db):
    assert set(asst.ENTITY_TYPES) == set(asst._ENTITY_PROJECT)
    for kind in asst.ENTITY_TYPES:
        assert asst.entity_in_project(db, kind, "NOPE-999", "core") is False
