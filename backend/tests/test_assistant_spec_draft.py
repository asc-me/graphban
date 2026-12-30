"""GRPH-3389: the chat editor on a spec draft proposes changes to the draft, not the PRD."""
from app.db import SessionLocal
from app.models import Project
from app.providers.toolcall import ToolCall
from app.services import assistant as asst
from app.services import assistant_approval as approval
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
