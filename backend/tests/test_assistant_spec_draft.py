"""GRPH-3389: the chat editor on a spec draft proposes changes to the draft, not the PRD."""
import pytest
from app.db import SessionLocal
from app.models import Document, Project
from app.providers.toolcall import ToolCall
from app.services import assistant as asst
from app.services import assistant_approval as approval
from app.services import diagrams
from app.services import documents as docs
from app.services import prds as prd_svc
from sqlalchemy import select

BODY = (
    "## Tokens\nUse the teal accent everywhere.\n\n### Acceptance\n- the accent is teal\n\n"
)
_DRAFT = "## Flow\n```mermaid\n%% type: user-flow\nflowchart LR\n  A-->B\n```\n"
_NEW = 'flowchart LR\n  A-->B\n  B-->C'


def test_an_approved_proposal_changes_the_draft_and_leaves_the_prd_body(client):
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Chat draft", project_id=pid, body=BODY)
        draft = docs.put_document(db, project_id=pid, kind="system_spec", body=_DRAFT,
                                  title="Flow", slug="chat-draft", prd_id=prd.id,
                                  created_by="user:owner")
        before = prd_svc.get_prd(db, prd.id).body
        thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                    entity_id=draft["id"], provider="anthropic")
        assert "Spec draft" in asst.thread_context(db, thread)
        assert "A-->B" in asst.thread_context(db, thread)
        res = approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c1", name="edit_diagram", input={"lang": "mermaid", "source": _NEW}))
        assert "awaiting your approval" in res.content and not res.is_error
        (pa,) = approval.list_pending(db, thread.id)
        action, _ = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "applied"
        # the proposal target is the draft document: a new draft version holds the change
        from app.services import diagram_edit
        head = diagram_edit.draft_head(db, draft["id"])
        assert head.version > draft["version"]
        assert "B-->C" in docs.body_text(head)
        assert prd_svc.get_prd(db, prd.id).body == before
        # undo restores the earlier text on the draft, still not the PRD
        approval.revert(db, pa.id, user_id="u1")
        assert "B-->C" not in docs.body_text(diagram_edit.draft_head(db, draft["id"]))
        assert prd_svc.get_prd(db, prd.id).body == before
    finally:
        db.close()


def test_update_prd_is_not_offered_on_a_draft_thread(client):
    from app.services import assistant_tools as at
    ctx = at.ToolContext(db=None, user_id="u", project_id="p", entity_type="document", entity_id="d")
    names = {t.name for t in at.available_tools(ctx)}
    assert "edit_diagram" in names and "update_spec_draft" in names
    assert "update_prd" not in names


def test_undo_refuses_when_the_draft_was_saved_again_after_the_edit(client):
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Chat undo", project_id=pid, body=BODY)
        draft = docs.put_document(db, project_id=pid, kind="system_spec", body=_DRAFT,
                                  title="Flow", slug="chat-undo", prd_id=prd.id,
                                  created_by="user:owner")
        thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                    entity_id=draft["id"], provider="anthropic")
        approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c1", name="edit_diagram", input={"lang": "mermaid", "source": _NEW}))
        (pa,) = approval.list_pending(db, thread.id)
        approval.apply(db, pa.id, user_id="u1")
        from app.services import diagram_edit
        head = diagram_edit.draft_head(db, draft["id"])
        later = _DRAFT.replace("A-->B", "A-->B\n  B-->D")
        docs.put_draft(db, project_id=pid, body=later, title="Flow", slug="chat-undo",
                       prd_id=prd.id, created_by="user:owner", base=docs.spec_label(head))
        action, msg = approval.revert(db, pa.id, user_id="u1")
        assert action.status == "applied" and "saved again" in msg
        assert "B-->D" in docs.body_text(diagram_edit.draft_head(db, draft["id"]))
    finally:
        db.close()


_TAIL = "UNIQUE_TAIL_THE_ASSISTANT_WAS_NOT_SHOWN"
_FLOW_NODES = (
    "## Flow\n```mermaid\n%% type: user-flow\nflowchart LR\n"
    "  A[Start]\n  B[End]\n  A-->B\n```\n"
)


def _long_draft(db, pid, prd_id, slug):
    body = "## Start\n" + ("section text " * 500) + f"\n## End\n{_TAIL}\n"
    assert len(body) > asst._CONTEXT_BUDGET
    return docs.put_document(db, project_id=pid, kind="system_spec", body=body,
                             title="Long", slug=slug, prd_id=prd_id, created_by="user:owner"), body


def test_a_long_draft_keeps_text_the_assistant_was_not_shown(client):
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Long chat", project_id=pid, body=BODY)
        draft, body = _long_draft(db, pid, prd.id, "chat-long")
        thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                    entity_id=draft["id"], provider="anthropic")
        ctx = asst.thread_context(db, thread)
        assert "(truncated)" in ctx and _TAIL not in ctx
        # A whole-text rewrite of what was shown must not land: the unseen tail stays.
        approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c1", name="update_spec_draft",
                     input={"body": "## Start\nrewritten without the tail\n"}))
        (pa,) = approval.list_pending(db, thread.id)
        action, msg = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "pending" and "whole-text" in msg
        from app.services import diagram_edit
        assert _TAIL in docs.body_text(diagram_edit.draft_head(db, draft["id"]))
        # Editing one heading keeps the unseen tail.
        approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c2", name="update_spec_draft",
                     input={"heading": "Start", "body": "changed start"}))
        pending = [a for a in approval.list_pending(db, thread.id) if a.id != pa.id]
        assert pending
        applied, _ = approval.apply(db, pending[0].id, user_id="u1")
        assert applied.status == "applied"
        saved = docs.body_text(diagram_edit.draft_head(db, draft["id"]))
        assert "changed start" in saved and _TAIL in saved
        assert body != saved
        # Undo puts back the captured full text. The long-draft guard is for a
        # truncated rewrite, and must not make that restore impossible.
        action, msg = approval.revert(db, applied.id, user_id="u1")
        assert action.status == "reverted", msg
        restored = docs.body_text(diagram_edit.draft_head(db, draft["id"]))
        assert _TAIL in restored and "changed start" not in restored
    finally:
        db.close()


def test_an_untagged_chat_edit_keeps_the_user_flow_tag(client):
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Tag chat", project_id=pid, body=BODY)
        draft = docs.put_document(db, project_id=pid, kind="system_spec", body=_FLOW_NODES,
                                  title="Flow", slug="chat-tag", prd_id=prd.id,
                                  created_by="user:owner")
        thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                    entity_id=draft["id"], provider="anthropic")
        approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c1", name="edit_diagram",
                     input={"lang": "mermaid",
                            "source": "flowchart LR\n  A[Start]\n  B[End]\n  C[More]\n  A-->B\n  B-->C"}))
        (pa,) = approval.list_pending(db, thread.id)
        action, _ = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "applied"
        from app.services import diagram_edit
        saved = docs.body_text(diagram_edit.draft_head(db, draft["id"]))
        assert "%% type: user-flow" in saved
        assert diagrams.idea_only_blocks(saved) == []
    finally:
        db.close()


def test_both_converts_keep_the_user_flow_tag(client):
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Convert tag", project_id=pid, body=BODY)
        draft = docs.put_document(db, project_id=pid, kind="system_spec", body=_FLOW_NODES,
                                  title="Flow", slug="chat-convert", prd_id=prd.id,
                                  created_by="user:owner")
        thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                    entity_id=draft["id"], provider="anthropic")
        from app.services import diagram_edit
        approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c1", name="edit_diagram", input={"convert": "mermaid_to_sketch"}))
        (pa,) = approval.list_pending(db, thread.id)
        action, msg = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "applied", msg
        sketched = docs.body_text(diagram_edit.draft_head(db, draft["id"]))
        assert "```sketch" in sketched and '"type": "user-flow"' in sketched
        approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c2", name="edit_diagram", input={"convert": "sketch_to_mermaid"}))
        pending = [a for a in approval.list_pending(db, thread.id)]
        action, msg = approval.apply(db, pending[0].id, user_id="u1")
        assert action.status == "applied", msg
        saved = docs.body_text(diagram_edit.draft_head(db, draft["id"]))
        assert "%% type: user-flow" in saved
        assert diagrams.idea_only_blocks(saved) == []
    finally:
        db.close()


def test_the_conversation_is_still_listed_after_an_approved_edit(client):
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Thread line", project_id=pid, body=BODY)
        draft = docs.put_document(db, project_id=pid, kind="system_spec", body=_DRAFT,
                                  title="Flow", slug="chat-thread", prd_id=prd.id,
                                  created_by="user:owner")
        thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                    entity_id=draft["id"], provider="anthropic")
        asst.add_message(db, thread.id, role="user", content="add a step")
        approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c1", name="edit_diagram", input={"lang": "mermaid", "source": _NEW}))
        (pa,) = approval.list_pending(db, thread.id)
        approval.apply(db, pa.id, user_id="u1")
        from app.services import diagram_edit
        head = diagram_edit.draft_head(db, draft["id"])
        assert head.id != draft["id"]
        listed = asst.list_threads(db, project_id=pid, entity_type="document", entity_id=head.id)
        assert [t.id for t in listed] == [thread.id]
        detail = asst.get_thread(db, listed[0].id)
        assert any(m.content == "add a step" for m in detail.messages)
    finally:
        db.close()


def test_a_document_thread_refuses_what_is_not_this_projects_spec_draft(client, auth):
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Scope chat", project_id=pid, body=BODY)
        draft = docs.put_document(db, project_id=pid, kind="system_spec", body=_DRAFT,
                                  title="Flow", slug="chat-scope", prd_id=prd.id,
                                  created_by="user:owner")
        ref = docs.put_document(db, project_id=pid, kind="reference", body="notes",
                                title="Notes", prd_id=prd.id, created_by="user:owner")
        idea = docs.put_document(db, project_id=pid, kind="system_spec", body=_DRAFT,
                                 title="Idea", slug="chat-idea", prd_id=None,
                                 created_by="user:owner")
        for bad in (ref["id"], idea["id"], "DOC-missing"):
            with pytest.raises(ValueError, match="not found"):
                asst.create_thread(db, project_id=pid, entity_type="document", entity_id=bad)
            r = client.post("/api/assistant/threads", headers=auth, json={
                "project_id": pid, "entity_type": "document", "entity_id": bad})
            assert r.status_code == 404
        with pytest.raises(ValueError, match="not found"):
            asst.create_thread(db, project_id="other-project", entity_type="document",
                               entity_id=draft["id"])
        thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                    entity_id=draft["id"], provider="stub")
        assert "Spec draft" in asst.thread_context(db, thread)
        row = db.get(Document, draft["id"])
        row.prd_id = None
        db.commit()
        assert "not found" in asst.thread_context(db, thread)
        msg = client.post(f"/api/assistant/threads/{thread.id}/message", headers=auth,
                          json={"message": "hello"})
        assert msg.status_code == 404
        # Restore so apply/revert can be staged, then hide the draft again.
        row.prd_id = prd.id
        db.commit()
        approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c1", name="edit_diagram", input={"lang": "mermaid", "source": _NEW}))
        (pa,) = approval.list_pending(db, thread.id)
        row.prd_id = None
        db.commit()
        action, text = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "pending" and "not found" in text
        row.prd_id = prd.id
        db.commit()
        approval.apply(db, pa.id, user_id="u1")
        row.prd_id = None
        db.commit()
        action, text = approval.revert(db, pa.id, user_id="u1")
        assert action.status == "applied" and "not found" in text
    finally:
        db.close()

