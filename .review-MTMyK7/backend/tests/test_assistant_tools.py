"""AL-173: assistant tool surface — advertising, scoping, authz, dispatch."""
import json

import pytest

from app.db import SessionLocal
from app.models import Item
from app.providers.toolcall import ToolCall
from app.services import assistant_tools as at


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _ctx(db, entity_type, entity_id, user_id="u1"):  # u1 = owner (write) on core
    return at.ToolContext(db=db, user_id=user_id, project_id="core",
                          entity_type=entity_type, entity_id=entity_id)


def test_available_tools_are_entity_scoped(db):
    item_tools = {s.name for s in at.available_tools(_ctx(db, "item", "AL-08"))}
    prd_tools = {s.name for s in at.available_tools(_ctx(db, "prd", "PRD-1"))}
    assert "update_item" in item_tools and "update_prd" not in item_tools
    assert "update_prd" in prd_tools and "update_item" not in prd_tools
    # reads + project-scoped writes are available on both
    assert {"get_item_details", "search_items", "search_memory", "create_item", "add_memory"} <= item_tools


def test_dispatch_read_returns_item(db):
    r = at.dispatch(_ctx(db, "item", "AL-08"), ToolCall(id="c1", name="get_item_details", input={}))
    assert not r.is_error
    assert json.loads(r.content)["id"] == "CP-8"  # rendered, not the stored id


def test_dispatch_update_item_is_scoped_to_the_thread_entity(db):
    r = at.dispatch(_ctx(db, "item", "AL-08"),
                    ToolCall(id="c1", name="update_item", input={"status": "review"}))
    assert not r.is_error and "AL-08" in r.content
    assert db.get(Item, "AL-08").status == "review"


# ---- GRPH-3485: the assistant can set the type the `next` check asks for ----------------


def test_update_and_create_item_advertise_kind(db):
    specs = {s.name: s for s in at.available_tools(_ctx(db, "item", "AL-08"))}
    for name in ("update_item", "create_item"):
        assert specs[name].input_schema["properties"]["kind"] == {"type": "string"}, name
    assert "kind" in specs["update_item"].description


def test_a_kind_that_is_not_a_type_is_refused_naming_the_four(db):
    """The schema is a plain string (the prompt-size line), so the refusal carries the list."""
    r = at.dispatch(_ctx(db, "item", "AL-08"),
                    ToolCall(id="c1", name="update_item", input={"kind": "perf"}))
    assert r.is_error and "feature, fix, performance, chore" in r.content


def test_update_item_moves_an_untyped_task_to_next_once_it_sends_a_kind(db):
    from app.services import items as items_svc

    item = items_svc.create_item(db, title="assistant untyped", project_id="core")
    ctx = _ctx(db, "item", item.id)
    bare = at.dispatch(ctx, ToolCall(id="c1", name="update_item", input={"status": "next"}))
    # The refusal reaches the model as a tool error that says what to send.
    assert bare.is_error and "set kind to one of feature, fix, performance, chore" in bare.content
    db.expire_all()
    assert db.get(Item, item.id).status == "backlog"
    typed = at.dispatch(ctx, ToolCall(id="c2", name="update_item",
                                      input={"status": "next", "kind": "performance"}))
    assert not typed.is_error, typed.content
    db.expire_all()
    row = db.get(Item, item.id)
    assert (row.status, row.kind) == ("next", "performance")


def test_update_item_changes_the_kind_alone(db):
    r = at.dispatch(_ctx(db, "item", "AL-08"),
                    ToolCall(id="c1", name="update_item", input={"kind": "chore"}))
    assert not r.is_error, r.content
    db.expire_all()
    assert db.get(Item, "AL-08").kind == "chore"


def test_create_item_records_the_kind_it_is_given_and_guesses_none(db):
    ctx = _ctx(db, "item", "AL-08")
    r = at.dispatch(ctx, ToolCall(id="c1", name="create_item",
                                  input={"title": "assistant typed", "kind": "performance"}))
    assert not r.is_error, r.content
    r = at.dispatch(ctx, ToolCall(id="c2", name="create_item",
                                  input={"title": "assistant bare"}))
    assert not r.is_error, r.content
    db.expire_all()
    typed = db.query(Item).filter(Item.title == "assistant typed").one()
    bare = db.query(Item).filter(Item.title == "assistant bare").one()
    assert (typed.status, typed.kind) == ("backlog", "performance")
    assert (bare.status, bare.kind) == ("backlog", "")
    bad = at.dispatch(ctx, ToolCall(id="c3", name="create_item",
                                    input={"title": "assistant bad", "kind": "speed"}))
    assert bad.is_error and "invalid kind" in bad.content


def test_update_item_unavailable_on_a_prd_thread(db):
    r = at.dispatch(_ctx(db, "prd", "PRD-1"),
                    ToolCall(id="c1", name="update_item", input={"status": "done"}))
    assert r.is_error and "not available" in r.content


def test_add_memory_enters_as_a_candidate_scoped_to_the_item(db):
    from app.services import memory as mem_svc

    r = at.dispatch(_ctx(db, "item", "AL-08"),
                    ToolCall(id="c1", name="add_memory", input={"text": "assistant lesson xyz"}))
    assert not r.is_error and "candidate" in r.content
    shard = next(s for s in mem_svc.list_shards(db, project_id="core", status="candidate")
                 if s.text == "assistant lesson xyz")
    assert shard.item_id == "AL-08" and shard.origin == "assistant"


def test_dispatch_unknown_tool_is_error(db):
    r = at.dispatch(_ctx(db, "item", "AL-08"), ToolCall(id="c1", name="delete_everything", input={}))
    assert r.is_error and "unknown tool" in r.content


def test_writes_require_writable_authz(db):
    # u3 (Ops Lee) is read-only on core.
    ro = _ctx(db, "item", "AL-08", user_id="u3")
    w = at.dispatch(ro, ToolCall(id="c1", name="update_item", input={"status": "done"}))
    assert w.is_error and "not authorized" in w.content
    assert db.get(Item, "AL-08").status != "done"  # nothing changed
    # a read is fine for the same user
    rd = at.dispatch(ro, ToolCall(id="c2", name="search_items", input={"query": "pgvector"}))
    assert not rd.is_error


def test_tool_kind_seam_for_the_approval_flow(db):
    assert at.tool_kind("search_items") == "read"
    assert at.tool_kind("update_item") == "write"
    assert at.tool_kind("nope") is None


# ---- AL-182: link_items / decompose_prd / grill_apply ----
def test_new_tools_are_entity_scoped(db):
    item_tools = {s.name for s in at.available_tools(_ctx(db, "item", "AL-08"))}
    prd_tools = {s.name for s in at.available_tools(_ctx(db, "prd", "PRD-1"))}
    assert "link_items" in item_tools and "link_items" not in prd_tools
    assert {"decompose_prd", "grill_apply"} <= prd_tools
    assert not ({"decompose_prd", "grill_apply"} & item_tools)


def test_link_items_creates_a_typed_link(db):
    from app.services import links as links_svc

    r = at.dispatch(_ctx(db, "item", "AL-08"),
                    ToolCall(id="c1", name="link_items", input={"target_id": "AL-04"}))
    assert not r.is_error and "AL-08 → AL-04" in r.content
    made = [l for l in links_svc.list_links(db, project_id="core") if l.a == "AL-08" and l.b == "AL-04"]
    assert made and made[0].type == "dependency"


def test_link_items_soft_rejects_unknown_target_and_self(db):
    # soft failures come back as content (not is_error) so the model can self-correct
    bad = at.dispatch(_ctx(db, "item", "AL-08"),
                      ToolCall(id="c1", name="link_items", input={"target_id": "AL-999"}))
    assert "does not exist" in bad.content  # the scope rule's refusal (GRPH-1063)
    same = at.dispatch(_ctx(db, "item", "AL-08"),
                       ToolCall(id="c2", name="link_items", input={"target_id": "AL-08"}))
    assert "itself" in same.content


def test_decompose_prd_creates_tracked_tasks(db):
    from app.services import items as items_svc
    from app.services import prds as prd_svc

    from tests.prd_approve import approve
    prd = prd_svc.create_prd(db, title="Sync Spec", body=(
        "# Sync Spec\n\n## API sync endpoint\n"
        "The server exposes a sync endpoint that ingests external events.\n"))
    approve(db, prd)
    r = at.dispatch(_ctx(db, "prd", prd.id), ToolCall(id="c1", name="decompose_prd", input={}))
    assert not r.is_error and "created" in r.content and prd.id in r.content
    assert any(i.prd_id == prd.id for i in items_svc.search_items(db, query="sync", project_id="core"))


def test_grill_apply_folds_conversation_into_prd_body(db):
    from app.services import assistant as asst
    from app.services import prds as prd_svc

    prd = prd_svc.create_prd(db, title="Grill Target", body="# Grill Target\n\n## Overview\nInitial.\n")
    thread = asst.create_thread(db, project_id="core", entity_type="prd", entity_id=prd.id, provider="stub")
    asst.add_message(db, thread.id, role="user", content="We will support offline mode.")
    asst.add_message(db, thread.id, role="assistant", content="Noted.")
    ctx = at.ToolContext(db=db, user_id="u1", project_id="core", entity_type="prd",
                         entity_id=prd.id, thread_id=thread.id)
    r = at.dispatch(ctx, ToolCall(id="c1", name="grill_apply", input={}))
    assert not r.is_error and "rewrote" in r.content
    assert "offline mode" in prd_svc.get_prd(db, prd.id).body


# ---- GRPH-2005: leftover clauses must not read as "already fully tracked" ----

_LEFTOVER_PRD = (
    "# Sync Spec\n\n## API sync endpoint\n"
    "The server exposes a sync endpoint that ingests external events.\n\n"
    "## Acceptance\n- The sync endpoint ingests an event\n- The moon is cheese\n")


def test_decompose_rerun_with_an_unassigned_clause_is_not_fully_tracked(db):
    from app.services import prds as prd_svc

    from tests.prd_approve import approve
    prd = prd_svc.create_prd(db, title="Sync Spec", body=_LEFTOVER_PRD)
    approve(db, prd)
    first = at.dispatch(_ctx(db, "prd", prd.id), ToolCall(id="c1", name="decompose_prd", input={}))
    assert not first.is_error and "created" in first.content
    assert "The moon is cheese" in first.content  # named even when something was filed
    again = at.dispatch(_ctx(db, "prd", prd.id), ToolCall(id="c2", name="decompose_prd", input={}))
    assert not again.is_error
    assert "fully tracked" not in again.content.replace("NOT fully tracked", "")
    assert "NOT fully tracked" in again.content
    assert "The moon is cheese" in again.content


def test_decompose_with_an_unfiled_section_clause_is_not_fully_tracked(db, monkeypatch):
    from app.services import prds as prd_svc

    prd = prd_svc.create_prd(db, title="Framing", body="# Framing\n\n## S1. Thing\nA thing.\n")
    monkeypatch.setattr(prd_svc, "decompose", lambda *a, **k: {
        "created": [], "unassigned_clauses": [], "unfiled_pieces": [],
        "unfiled_section_clauses": [{"clause": "**S6:** the note is readable",
                                     "sections": ["S6. Framing notes"]}]})
    r = at.dispatch(_ctx(db, "prd", prd.id), ToolCall(id="c1", name="decompose_prd", input={}))
    assert not r.is_error
    assert "NOT fully tracked" in r.content
    assert "**S6:** the note is readable" in r.content and "S6. Framing notes" in r.content


def test_decompose_with_nothing_left_over_keeps_its_reply(db, monkeypatch):
    from app.services import prds as prd_svc

    prd = prd_svc.create_prd(db, title="Done", body="# Done\n\n## S1. Thing\nA thing.\n")
    monkeypatch.setattr(prd_svc, "decompose", lambda *a, **k: {
        "created": [], "unassigned_clauses": [], "unfiled_section_clauses": [],
        "unfiled_pieces": None})
    r = at.dispatch(_ctx(db, "prd", prd.id), ToolCall(id="c1", name="decompose_prd", input={}))
    assert r.content == f"{prd.id}: no uncovered sections to decompose (already fully tracked)"
