"""GRPH-2711: an approved chat proposal does not change a diagram on an approved PRD.

The text editor and the visual editor refuse in the web tests. This is the apply
path: approving the card names request_rebaseline and leaves the body hash alone.
"""
from app.db import SessionLocal
from app.providers.toolcall import ToolCall
from app.services import assistant as asst
from app.services import assistant_approval as approval
from app.services import prds as prd_svc

_OLD = 'flowchart TD\n  start["Start"]'
_NEW = 'flowchart TD\n  start["Start"]\n  retry["Retry"]\n  start --> retry'


def test_an_approved_chat_proposal_refuses_the_diagram_and_the_body_hash_is_unchanged(client):
    db = SessionLocal()
    try:
        body = f"A flow.\n\n```mermaid\n{_OLD}\n```\n"
        prd = prd_svc.create_prd(db, title="Frozen diagram", body=body, project_id="core")
        prd.status = "approved"
        db.commit()
        db.refresh(prd)
        before = prd_svc.body_hash(prd.body)

        thread = asst.create_thread(
            db, project_id="core", entity_type="prd", entity_id=prd.id, provider="anthropic")
        res = approval.executor(db, thread, user_id="u1")(
            ToolCall(id="c1", name="edit_diagram", input={"lang": "mermaid", "source": _NEW}))
        assert "awaiting your approval" in res.content and not res.is_error
        assert prd_svc.body_hash(prd_svc.get_prd(db, prd.id).body) == before

        (pa,) = approval.list_pending(db, thread.id)
        action, result = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "pending"
        assert "this diagram is part of its frozen baseline" in result
        assert "request_rebaseline" in result

        frozen = prd_svc.get_prd(db, prd.id)
        assert frozen.status == "approved"
        assert frozen.body == body
        assert prd_svc.body_hash(frozen.body) == before
        assert "Retry" not in frozen.body
    finally:
        db.close()
