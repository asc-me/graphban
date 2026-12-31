"""AL-177: propose-then-approve — writes stage, apply executes + audits + is reversible."""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Event, Item
from app.providers.toolcall import ToolCall
from app.services import assistant as asst
from app.services import assistant_approval as approval


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _item_thread(db, provider="anthropic"):
    return asst.create_thread(db, project_id="core", entity_type="item", entity_id="AL-08",
                              provider=provider)


def _prd_thread(db, entity_id="PRD-3", provider="anthropic"):
    return asst.create_thread(db, project_id="core", entity_type="prd", entity_id=entity_id,
                              provider=provider)


def test_write_is_staged_not_executed(db):
    thread = _item_thread(db)
    before = db.get(Item, "AL-08").status
    execute = approval.executor(db, thread, user_id="u1")

    res = execute(ToolCall(id="c1", name="update_item", input={"status": "review"}))

    assert "awaiting your approval" in res.content and not res.is_error
    assert db.get(Item, "AL-08").status == before  # NOT mutated
    pending = approval.list_pending(db, thread.id)
    assert len(pending) == 1 and pending[0].tool == "update_item" and pending[0].status == "pending"


def test_read_executes_immediately(db):
    thread = _item_thread(db)
    res = approval.executor(db, thread, user_id="u1")(ToolCall(id="c1", name="get_item_details", input={}))
    assert not res.is_error and "CP-8" in res.content  # rendered key
    assert approval.list_pending(db, thread.id) == []  # reads don't stage


def test_apply_executes_captures_prior_and_audits(db):
    thread = _item_thread(db)
    before = db.get(Item, "AL-08").status
    execute = approval.executor(db, thread, user_id="u1")
    execute(ToolCall(id="c1", name="update_item", input={"status": "review"}))
    (pa,) = approval.list_pending(db, thread.id)

    action, msg = approval.apply(db, pa.id, user_id="u1")

    assert action.status == "applied"
    assert db.get(Item, "AL-08").status == "review"      # now executed
    assert action.prior_value == {"status": before}      # prior captured for revert
    ev = db.scalars(select(Event).where(Event.action == "assistant_apply")).first()
    assert ev.meta["origin"] == "assistant:anthropic" and ev.meta["tool"] == "update_item"


def test_reject_drops_without_mutation(db):
    thread = _item_thread(db)
    before = db.get(Item, "AL-08").status
    approval.executor(db, thread, user_id="u1")(
        ToolCall(id="c1", name="update_item", input={"status": "done"}))
    (pa,) = approval.list_pending(db, thread.id)

    approval.reject(db, pa.id)

    assert db.get(approval.AssistantProposedAction, pa.id).status == "rejected"
    assert db.get(Item, "AL-08").status == before
    assert approval.list_pending(db, thread.id) == []


def test_revert_restores_prior_value(db):
    thread = _item_thread(db)
    orig = db.get(Item, "AL-08").status
    execute = approval.executor(db, thread, user_id="u1")
    execute(ToolCall(id="c1", name="update_item", input={"status": "review"}))
    (pa,) = approval.list_pending(db, thread.id)
    approval.apply(db, pa.id, user_id="u1")
    assert db.get(Item, "AL-08").status == "review"

    action, msg = approval.revert(db, pa.id, user_id="u1")

    assert action.status == "reverted"
    assert db.get(Item, "AL-08").status == orig  # restored


def test_a_move_to_next_with_a_kind_applies_and_its_undo_restores_both(db):
    """GRPH-3485. The assistant sends the type with the status; undo puts back the status
    and the empty type the task had."""
    from app.services import items as items_svc

    item = items_svc.create_item(db, title="approval untyped", project_id="core")
    thread = asst.create_thread(db, project_id="core", entity_type="item", entity_id=item.id,
                                provider="anthropic")
    execute = approval.executor(db, thread, user_id="u1")
    execute(ToolCall(id="c1", name="update_item", input={"status": "next", "kind": "feature"}))
    (pa,) = approval.list_pending(db, thread.id)
    action, _ = approval.apply(db, pa.id, user_id="u1")
    assert action.status == "applied"
    assert action.prior_value == {"status": "backlog", "kind": ""}
    row = db.get(Item, item.id)
    assert (row.status, row.kind) == ("next", "feature")

    action, _ = approval.revert(db, pa.id, user_id="u1")
    assert action.status == "reverted"
    row = db.get(Item, item.id)
    assert (row.status, row.kind) == ("backlog", "")


def test_apply_is_idempotent_against_double_click(db):
    thread = _item_thread(db)
    approval.executor(db, thread, user_id="u1")(
        ToolCall(id="c1", name="update_item", input={"status": "review"}))
    (pa,) = approval.list_pending(db, thread.id)
    approval.apply(db, pa.id, user_id="u1")
    _, msg = approval.apply(db, pa.id, user_id="u1")  # second apply
    assert "already applied" in msg


def test_read_only_user_cannot_stage_a_write(db):
    thread = _item_thread(db)
    before = db.get(Item, "AL-08").status
    # u3 (Ops Lee) is read-only on core.
    res = approval.executor(db, thread, user_id="u3")(
        ToolCall(id="c1", name="update_item", input={"status": "done"}))
    assert res.is_error and "not authorized" in res.content
    assert approval.list_pending(db, thread.id) == []  # nothing staged
    assert db.get(Item, "AL-08").status == before


# ---- AL-182: the new write tools flow through the same propose-then-approve gate ----
def test_link_items_stages_then_applies(db):
    from app.services import links as links_svc

    thread = _item_thread(db)
    def _link(): return [l for l in links_svc.list_links(db, project_id="core")
                         if l.a == "AL-08" and l.b == "AL-04"]
    res = approval.executor(db, thread, user_id="u1")(
        ToolCall(id="c1", name="link_items", input={"target_id": "AL-04"}))

    assert "awaiting your approval" in res.content
    (pa,) = approval.list_pending(db, thread.id)
    assert pa.tool == "link_items" and "AL-08 → AL-04" in pa.summary
    assert not _link()  # staged, not linked yet

    approval.apply(db, pa.id, user_id="u1")
    assert _link()  # now linked


def test_grill_apply_stages_applies_and_is_revertible(db):
    from app.services import prds as prd_svc

    thread = _prd_thread(db)  # PRD-3
    asst.add_message(db, thread.id, role="user", content="Ship read-only mode first.")
    before = prd_svc.get_prd(db, "PRD-3").body
    execute = approval.executor(db, thread, user_id="u1")

    res = execute(ToolCall(id="c1", name="grill_apply", input={}))
    assert "awaiting your approval" in res.content
    assert prd_svc.get_prd(db, "PRD-3").body == before  # synthesis deferred until approval
    (pa,) = approval.list_pending(db, thread.id)
    assert pa.summary.startswith("Rewrite PRD PRD-3")

    action, _ = approval.apply(db, pa.id, user_id="u1")
    assert action.status == "applied"
    assert "Ship read-only mode first." in prd_svc.get_prd(db, "PRD-3").body
    assert action.prior_value == {"body": before}  # whole-body snapshot captured

    action, _ = approval.revert(db, pa.id, user_id="u1")
    assert action.status == "reverted"
    assert prd_svc.get_prd(db, "PRD-3").body == before  # restored verbatim


# ---- GRPH-2710: a diagram change is a proposal. The body hash moves only on approve. ----
_OLD_FLOW = 'flowchart TD\n  start["Start"]'
_NEW_FLOW = 'flowchart TD\n  start["Start"]\n  retry["Retry"]\n  start --> retry'

_SKETCH = {
    "shapes": [
        {"id": "retry", "kind": "rectangle", "x": 8, "y": 8, "w": 80, "h": 36, "label": "Retry", "style": ""},
        {"id": "ok", "kind": "ellipse", "x": 140, "y": 8, "w": 80, "h": 36, "label": "Ok", "style": ""},
        {"id": "choice", "kind": "diamond", "x": 8, "y": 80, "w": 80, "h": 48, "label": "Choice", "style": ""},
        {"id": "note", "kind": "text", "x": 140, "y": 88, "w": 60, "h": 18, "label": "Note", "style": ""},
        {"id": "mark", "kind": "freehand", "x": 250, "y": 20, "w": 40, "h": 36, "label": "Mark", "style": ""},
    ],
    "arrows": [
        {"from": "retry", "to": "ok", "label": "then"},
        {"from": "ok", "to": "choice"},
    ],
}


def _flowchart_parts(text: str) -> tuple[list[str], list[str]]:
    """Node lines and edge lines, read off the Mermaid text rather than a counter the
    converter could return without emitting either."""
    nodes, edges = [], []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith(("flowchart", "graph ")):
            continue
        if "-->" in stripped:
            edges.append(stripped)
        else:
            nodes.append(stripped)
    return nodes, edges


def test_diagram_change_keeps_the_body_hash_until_approve_and_reject_keeps_it(db):
    """The card carries the diagram before, the diagram after, and the text diff.
    Reject leaves the hash. Approve moves it. Revert puts it back."""
    from app.services import diagram_edit
    from app.services import prds as prd_svc

    body = f"A flow.\n\n```mermaid\n{_OLD_FLOW}\n```\n"
    prd = prd_svc.create_prd(db, title="Chat diagram", body=body, project_id="core")
    before_hash = prd_svc.body_hash(prd.body)
    thread = _prd_thread(db, entity_id=prd.id)
    execute = approval.executor(db, thread, user_id="u1")

    res = execute(ToolCall(id="c1", name="edit_diagram", input={"lang": "mermaid", "source": _NEW_FLOW}))
    assert "awaiting your approval" in res.content and not res.is_error
    assert prd_svc.body_hash(prd_svc.get_prd(db, prd.id).body) == before_hash
    (pa,) = approval.list_pending(db, thread.id)
    card = diagram_edit.card_for(db, "prd", prd.id, pa.args)
    assert isinstance(card, dict)
    assert card["before_lang"] == "mermaid" and card["after_lang"] == "mermaid"
    assert "Start" in card["before"] and "Retry" not in card["before"]
    assert "Retry" in card["after"]
    assert card["diff"].startswith("---") and "Retry" in card["diff"]

    approval.reject(db, pa.id)
    assert prd_svc.body_hash(prd_svc.get_prd(db, prd.id).body) == before_hash
    assert "Retry" not in prd_svc.get_prd(db, prd.id).body
    assert approval.list_pending(db, thread.id) == []

    execute(ToolCall(id="c2", name="edit_diagram", input={"lang": "mermaid", "source": _NEW_FLOW}))
    (pa,) = approval.list_pending(db, thread.id)
    action, _ = approval.apply(db, pa.id, user_id="u1")
    assert action.status == "applied"
    updated = prd_svc.get_prd(db, prd.id)
    assert prd_svc.body_hash(updated.body) != before_hash
    assert "Retry" in updated.body and "```mermaid" in updated.body

    action, _ = approval.revert(db, pa.id, user_id="u1")
    assert action.status == "reverted"
    assert prd_svc.body_hash(prd_svc.get_prd(db, prd.id).body) == before_hash


def test_converting_when_there_is_no_sketch_is_not_a_proposal(db):
    from app.services import prds as prd_svc

    prd = prd_svc.create_prd(db, title="No sketch", body="Just prose.\n", project_id="core")
    before_hash = prd_svc.body_hash(prd.body)
    thread = _prd_thread(db, entity_id=prd.id)
    res = approval.executor(db, thread, user_id="u1")(
        ToolCall(id="c1", name="edit_diagram", input={"convert": "sketch_to_mermaid"}))
    assert res.is_error and "no sketch" in res.content
    assert approval.list_pending(db, thread.id) == []
    assert prd_svc.body_hash(prd_svc.get_prd(db, prd.id).body) == before_hash


def test_fixed_reply_converts_a_sketch_into_a_node_per_shape(client, auth, monkeypatch):
    """A fixed assistant reply — not a live model — asks to convert the sketch.
    The proposal's Mermaid has one node per shape and one edge per arrow, and the
    body hash is the same until somebody approves."""
    import json

    from app.providers.toolcall import ToolCall, ToolTurn
    from app.routers import assistant as router
    from app.services import prds as prd_svc

    sketch = json.dumps(_SKETCH, indent=2)
    body = f"The picture.\n\n```sketch\n{sketch}\n```\n"
    prd = client.post("/api/prds", json={"title": "Sketch to flow", "body": body}, headers=auth).json()
    before_hash = prd_svc.body_hash(prd["body"])

    class _Session:
        def __init__(self):
            self.n = 0

        def run_turn(self, tools):
            self.n += 1
            if self.n == 1:
                return ToolTurn(
                    tool_calls=[ToolCall(id="c1", name="edit_diagram",
                                         input={"convert": "sketch_to_mermaid"})],
                    wants_tools=True)
            return ToolTurn(text="Proposed a flowchart from the sketch.", wants_tools=False)

        def add_results(self, results):
            pass

    class _Chat:
        def tool_session(self, *, system, context, question):
            return _Session()

    monkeypatch.setattr(router.platform_svc, "resolve_chat_for",
                        lambda db, pid, prov: ("openai", _Chat()))

    thread = client.post("/api/assistant/threads", json={
        "project_id": "core", "entity_type": "prd", "entity_id": prd["id"]}, headers=auth).json()
    r = client.post(f"/api/assistant/threads/{thread['id']}/message",
                    json={"message": "turn this sketch into a flowchart"}, headers=auth)
    assert r.status_code == 200
    events = []
    for block in r.text.strip().split("\n\n"):
        ev = data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                ev = line[len("event: "):]
            elif line.startswith("data: "):
                data = line[len("data: "):]
        if ev:
            events.append((ev, data))
    action = json.loads(next(d for e, d in events if e == "proposed_action"))
    assert action["tool"] == "edit_diagram" and action["status"] == "pending"
    assert action["before_lang"] == "sketch" and action["after_lang"] == "mermaid"
    assert action["diff"].startswith("---") and "flowchart TD" in action["diff"]
    nodes, edges = _flowchart_parts(action["after"])
    assert len(nodes) == len(_SKETCH["shapes"])
    assert len(edges) == len(_SKETCH["arrows"])
    assert any(n.startswith('retry["') and "Retry" in n for n in nodes)
    assert any(n.startswith("ok((") and "Ok" in n for n in nodes)
    assert any(n.startswith("choice{") and "Choice" in n for n in nodes)
    assert any(n.startswith('note["') and "Note" in n for n in nodes)
    assert any(n.startswith('mark["') and "Mark" in n for n in nodes)
    assert 'retry -->|"then"| ok' in edges
    assert "ok --> choice" in edges

    detail = client.get(f"/api/assistant/threads/{thread['id']}", headers=auth).json()
    stored = detail["messages"][-1]["proposed_actions"][0]
    assert stored["after"] == action["after"] and stored["diff"] == action["diff"]
    current = client.get(f"/api/prds/{prd['id']}", headers=auth).json()
    assert prd_svc.body_hash(current["body"]) == before_hash
    assert "flowchart TD" not in current["body"]


def test_mermaid_to_sketch_is_a_proposal_with_a_shape_per_node(db):
    import json

    from app.services import prds as prd_svc

    mermaid = (
        "flowchart TD\n"
        '  retry["Retry"]\n'
        '  ok(("Ok"))\n'
        '  choice{"Choice"}\n'
        '  retry -->|"then"| ok\n'
        "  ok --> choice"
    )
    body = f"```mermaid\n{mermaid}\n```\n"
    prd = prd_svc.create_prd(db, title="Flow to sketch", body=body, project_id="core")
    before_hash = prd_svc.body_hash(prd.body)
    thread = _prd_thread(db, entity_id=prd.id)
    res = approval.executor(db, thread, user_id="u1")(
        ToolCall(id="c1", name="edit_diagram", input={"convert": "mermaid_to_sketch"}))
    assert "awaiting your approval" in res.content and not res.is_error
    assert prd_svc.body_hash(prd_svc.get_prd(db, prd.id).body) == before_hash
    (pa,) = approval.list_pending(db, thread.id)
    assert pa.summary.startswith("Convert the Mermaid diagram")
    from app.services import diagram_edit
    card = diagram_edit.card_for(db, "prd", prd.id, pa.args)
    scene = json.loads(card["after"])
    assert card["after_lang"] == "sketch"
    assert len(scene["shapes"]) == 3
    assert len(scene["arrows"]) == 2
    kinds = {s["id"]: s["kind"] for s in scene["shapes"]}
    assert kinds == {"retry": "rectangle", "ok": "ellipse", "choice": "diamond"}
    assert scene["arrows"][0] == {"from": "retry", "to": "ok", "label": "then"}
    assert scene["arrows"][1] == {"from": "ok", "to": "choice"}


def test_item_diagram_edit_keeps_the_description_hash_until_approval(db):
    from app.services import items as items_svc
    from app.services import prds as prd_svc

    item = items_svc.create_item(
        db, title="Diagram item", project_id="core",
        description=f"```mermaid\n{_OLD_FLOW}\n```\n")
    before_hash = prd_svc.body_hash(item.description or "")
    thread = asst.create_thread(db, project_id="core", entity_type="item", entity_id=item.id,
                                provider="anthropic")
    execute = approval.executor(db, thread, user_id="u1")
    res = execute(ToolCall(id="c1", name="edit_diagram", input={"lang": "mermaid", "source": _NEW_FLOW}))
    assert not res.is_error
    assert prd_svc.body_hash(db.get(Item, item.id).description or "") == before_hash
    (pa,) = approval.list_pending(db, thread.id)
    approval.reject(db, pa.id)
    assert prd_svc.body_hash(db.get(Item, item.id).description or "") == before_hash

    execute(ToolCall(id="c2", name="edit_diagram", input={"lang": "mermaid", "source": _NEW_FLOW}))
    (pa,) = approval.list_pending(db, thread.id)
    approval.apply(db, pa.id, user_id="u1")
    described = db.get(Item, item.id).description or ""
    assert prd_svc.body_hash(described) != before_hash
    assert "Retry" in described
