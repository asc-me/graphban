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


_MID_END = "UNIQUE_END_OF_THE_SECTION_THAT_STRADDLES_THE_CUT"


def _long_draft(db, pid, prd_id, slug):
    """Start and Fill are shown whole, Middle starts before the context cut and ends after
    it, and End lies wholly past it. The stored draft reads back as this exact text."""
    body = ("## Start\nshort opening\n\n"
            "## Fill\n" + ("fill text " * 290).strip() + "\n\n"
            "## Middle\n" + ("section text " * 320).strip() + f"\n{_MID_END}\n\n"
            f"## End\n{_TAIL}")
    cut = asst._CONTEXT_BUDGET
    assert body.index("## Middle") < cut < body.index(_MID_END) < body.index("## End")
    draft = docs.put_document(db, project_id=pid, kind="system_spec", body=body,
                              title="Long", slug=slug, prd_id=prd_id, created_by="user:owner")
    assert docs.body_text(db.get(Document, draft["id"])) == body
    return draft, body


def _draft_thread(db, title, slug, body=None):
    pid = db.scalars(select(Project.id)).first()
    prd = prd_svc.create_prd(db, title=title, project_id=pid, body=BODY)
    if body is None:
        draft, body = _long_draft(db, pid, prd.id, slug)
    else:
        draft = docs.put_document(db, project_id=pid, kind="system_spec", body=body, title=title,
                                  slug=slug, prd_id=prd.id, created_by="user:owner")
    thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                entity_id=draft["id"], provider="anthropic")
    return thread, draft, _text(db, draft)


def _text(db, draft):
    from app.services import diagram_edit
    return docs.body_text(diagram_edit.draft_head(db, draft["id"]))


def _person_saves(db, draft, body):
    """A person saves the draft in the editor: a new version of the same line."""
    from app.services import diagram_edit
    head = diagram_edit.draft_head(db, draft["id"])
    docs.put_draft(db, project_id=head.project_id, body=body, title=head.title, slug=head.slug,
                   prd_id=head.prd_id, created_by="user:owner", base=docs.spec_label(head))


def _call(name, **inp):
    return ToolCall(id="c-" + name, name=name, input=inp)


def test_a_long_draft_keeps_text_the_assistant_was_not_shown(client):
    db = SessionLocal()
    try:
        thread, draft, body = _draft_thread(db, "Long chat", "chat-long")
        ctx = asst.thread_context(db, thread)
        assert "(truncated)" in ctx and _TAIL not in ctx and _MID_END not in ctx
        # The context names what may be changed as shown, and what must be read first.
        assert "Shown in full above: Start, Fill." in ctx
        assert "Not shown in full: Middle, End." in ctx
        # A whole-text rewrite of what was shown is not staged: the unseen end stays.
        turn = approval.executor(db, thread, user_id="u1")
        res = turn(_call("update_spec_draft", body="## Start\nrewritten without the end\n"))
        assert res.is_error and "whole-text" in res.content
        assert approval.list_pending(db, thread.id) == []
        # Apply refuses it too, should one reach it some other way.
        pa = approval.stage(db, thread, _call("update_spec_draft", body="## Start\nrewritten\n"))
        action, msg = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "pending" and "whole-text" in msg
        assert _text(db, draft) == body
        approval.reject(db, pa.id)
        # A section shown in full is changed, and everything else is kept.
        res = turn(_call("update_spec_draft", heading="Start", body="changed start"))
        assert not res.is_error, res.content
        (pa,) = approval.list_pending(db, thread.id)
        assert pa.summary.endswith("the Start section")
        applied, msg = approval.apply(db, pa.id, user_id="u1")
        assert applied.status == "applied", msg
        saved = _text(db, draft)
        assert "changed start" in saved and "short opening" not in saved
        assert _MID_END in saved and _TAIL in saved
        assert saved.replace("changed start", "short opening") == body
        # Undo puts back the captured full text. The long-draft guard is for a
        # truncated rewrite, and must not make that restore impossible.
        action, msg = approval.revert(db, applied.id, user_id="u1")
        assert action.status == "reverted", msg
        assert _text(db, draft) == body
    finally:
        db.close()


@pytest.mark.parametrize("heading,unseen", [("End", _TAIL), ("Middle", _MID_END)],
                         ids=["heading_past_the_cut", "section_straddling_the_cut"])
def test_a_section_the_assistant_was_not_shown_in_full_keeps_its_unseen_text(client, heading, unseen):
    db = SessionLocal()
    try:
        thread, draft, body = _draft_thread(db, f"Unseen {heading}", f"chat-unseen-{heading.lower()}")
        assert unseen not in asst.thread_context(db, thread)
        turn = approval.executor(db, thread, user_id="u1")
        res = turn(_call("update_spec_draft", heading=heading, body="rewritten blind"))
        assert res.is_error and "not shown in full" in res.content
        assert "read_spec_section" in res.content
        # The fingerprint is the server's. One the model sends does not stand in for a read.
        sec = asst.find_section(body, heading)
        forged = asst.mark(body[sec.start:sec.end])
        res = turn(_call("update_spec_draft", heading=heading, body="rewritten blind", seen=forged))
        assert res.is_error and "not shown in full" in res.content
        assert approval.list_pending(db, thread.id) == []
        # Apply refuses on its own, for a proposal that was staged without the check.
        pa = approval.stage(db, thread, _call("update_spec_draft", heading=heading, body="rewritten blind"))
        action, msg = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "pending" and "not shown in full" in msg
        saved = _text(db, draft)
        assert saved == body and unseen in saved
    finally:
        db.close()


def test_a_section_read_in_full_this_turn_can_be_changed(client):
    db = SessionLocal()
    try:
        thread, draft, body = _draft_thread(db, "Read then edit", "chat-read")
        turn = approval.executor(db, thread, user_id="u1")
        read = turn(_call("read_spec_section", heading="End"))
        assert not read.is_error and read.content == f"## End\n{_TAIL}"
        assert approval.list_pending(db, thread.id) == []  # a read stages nothing
        res = turn(_call("update_spec_draft", heading="End", body="a new end"))
        assert not res.is_error, res.content
        (pa,) = approval.list_pending(db, thread.id)
        applied, msg = approval.apply(db, pa.id, user_id="u1")
        assert applied.status == "applied", msg
        saved = _text(db, draft)
        # Only the section that was read is replaced.
        assert saved == body.replace(f"## End\n{_TAIL}", "## End\na new end")
        assert _MID_END in saved
        # Reading one section does not open another.
        res = turn(_call("update_spec_draft", heading="Middle", body="blind"))
        assert res.is_error and "not shown in full" in res.content
        # The read belongs to its turn: the next turn no longer holds that text.
        assert _MID_END in turn(_call("read_spec_section", heading="Middle")).content
        later = approval.executor(db, thread, user_id="u1")
        res = later(_call("update_spec_draft", heading="Middle", body="blind again"))
        assert res.is_error and "read_spec_section" in res.content
        assert approval.list_pending(db, thread.id) == [] and _text(db, draft) == saved
    finally:
        db.close()


def test_a_section_that_cannot_be_named_or_read_is_not_changed(client, monkeypatch):
    db = SessionLocal()
    try:
        thread, draft, body = _draft_thread(db, "Huge section", "chat-huge")
        monkeypatch.setattr(asst, "_READ_BUDGET", 1000)  # Middle is longer than a read returns
        turn = approval.executor(db, thread, user_id="u1")
        read = turn(_call("read_spec_section", heading="Middle"))
        assert read.is_error and "more than can be read" in read.content
        res = turn(_call("update_spec_draft", heading="Middle", body="blind"))
        assert res.is_error and "too long to read here" in res.content
        res = turn(_call("update_spec_draft", heading="Nowhere", body="x"))
        assert res.is_error and "no section headed" in res.content
        res = turn(_call("update_spec_draft", heading="Start"))
        assert res.is_error and "body is required" in res.content
        assert approval.list_pending(db, thread.id) == [] and _text(db, draft) == body

        twice = "## Notes\nfirst\n\n## Notes\nsecond\n"
        thread, draft, body = _draft_thread(db, "Same heading", "chat-twice", body=twice)
        turn = approval.executor(db, thread, user_id="u1")
        res = turn(_call("update_spec_draft", heading="Notes", body="which one"))
        assert res.is_error and "2 sections are headed" in res.content
        assert approval.list_pending(db, thread.id) == [] and _text(db, draft) == body
        # A `## ` line inside a code block is not a heading, so it ends no section.
        fenced = "## Code\n```text\n## not a heading\n```\nafter the block\n\n## Next\nkept\n"
        assert [s.heading for s in asst.sections(fenced)] == ["Code", "Next"]
        assert asst.replace_section(fenced, "Code", "## Code\nnew") == "## Code\nnew\n\n## Next\nkept\n"
        assert asst.find_section(fenced, "## Next").heading == "Next"
    finally:
        db.close()


def test_a_draft_edit_is_refused_when_its_text_changed_after_it_was_proposed(client):
    db = SessionLocal()
    try:
        first = "## A\none\n\n## B\ntwo\n"
        thread, draft, _ = _draft_thread(db, "Changed since", "chat-since", body=first)
        turn = approval.executor(db, thread, user_id="u1")
        turn(_call("update_spec_draft", heading="A", body="one, by chat"))
        (on_a,) = approval.list_pending(db, thread.id)
        # A save that changes ANOTHER section does not stop the edit, and is kept.
        _person_saves(db, draft, "## A\none\n\n## B\ntwo, by a person\n")
        action, msg = approval.apply(db, on_a.id, user_id="u1")
        assert action.status == "applied", msg
        assert _text(db, draft) == "## A\none, by chat\n\n## B\ntwo, by a person\n"
        # A save that changes the section the edit replaces does: the person's text stays.
        turn(_call("update_spec_draft", heading="B", body="two, by chat"))
        (on_b,) = approval.list_pending(db, thread.id)
        _person_saves(db, draft, "## A\none, by chat\n\n## B\nthree, by a person\n")
        action, msg = approval.apply(db, on_b.id, user_id="u1")
        assert action.status == "pending" and "changed after this was proposed" in msg
        assert "three, by a person" in _text(db, draft)
        approval.reject(db, on_b.id)
        # The same for a whole-text rewrite of a short draft.
        turn(_call("update_spec_draft", body="## A\nall new\n"))
        (whole,) = approval.list_pending(db, thread.id)
        _person_saves(db, draft, "## A\none, by chat\n\n## B\nfour, by a person\n")
        action, msg = approval.apply(db, whole.id, user_id="u1")
        assert action.status == "pending" and "changed after this was proposed" in msg
        assert "four, by a person" in _text(db, draft)
        approval.reject(db, whole.id)
        # And for a diagram: the card showed a drawing that is no longer the one in the draft.
        thread, draft, _ = _draft_thread(db, "Diagram since", "chat-since-diagram", body=_DRAFT)
        approval.executor(db, thread, user_id="u1")(_call("edit_diagram", lang="mermaid", source=_NEW))
        (pa,) = approval.list_pending(db, thread.id)
        _person_saves(db, draft, _DRAFT.replace("A-->B", "A-->B\n  B-->PERSON"))
        action, msg = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "pending" and "changed after this was proposed" in msg
        assert "B-->PERSON" in _text(db, draft)
    finally:
        db.close()


def test_a_diagram_the_assistant_was_not_shown_is_not_replaced(client):
    db = SessionLocal()
    try:
        long = ("## Start\nshort\n\n## Pad\n" + ("pad " * 900) + "\n\n## More\n" + ("pad " * 900) + "\n\n"
                "## Flow\n```mermaid\n%% type: user-flow\nflowchart LR\n"
                "  A[Start]\n  B[End]\n  H[HIDDEN_NODE]\n  A-->B\n  B-->H\n```\n")
        thread, draft, body = _draft_thread(db, "Hidden diagram", "chat-hidden", body=long)
        assert body.index("```mermaid") > asst._CONTEXT_BUDGET
        assert "HIDDEN_NODE" not in asst.thread_context(db, thread)
        turn = approval.executor(db, thread, user_id="u1")
        res = turn(_call("edit_diagram", lang="mermaid", source=_NEW))
        assert res.is_error and "not shown in full" in res.content and "'Flow'" in res.content
        assert approval.list_pending(db, thread.id) == []
        pa = approval.stage(db, thread, _call("edit_diagram", lang="mermaid", source=_NEW))
        action, msg = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "pending" and "not shown in full" in msg
        assert _text(db, draft) == body
        approval.reject(db, pa.id)
        # After its section is read, the drawing can be replaced.
        read = turn(_call("read_spec_section", heading="Flow"))
        assert "HIDDEN_NODE" in read.content
        res = turn(_call("edit_diagram", lang="mermaid", source=_NEW))
        assert not res.is_error, res.content
        (pa,) = approval.list_pending(db, thread.id)
        approval.reject(db, pa.id)
        # A convert is made by the server from the block itself, so nothing unseen is dropped.
        fresh = approval.executor(db, thread, user_id="u1")
        res = fresh(_call("edit_diagram", convert="mermaid_to_sketch"))
        assert not res.is_error, res.content
        (pa,) = approval.list_pending(db, thread.id)
        action, msg = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "applied", msg
        assert "HIDDEN_NODE" in _text(db, draft) and "```sketch" in _text(db, draft)
    finally:
        db.close()


def test_the_chat_route_reads_a_section_before_it_changes_it(client, auth, monkeypatch):
    """The streamed turn end to end: a section past the cut is refused unread, and is
    changed once the same turn has read it. The read does not carry to the next message."""
    import json

    from app.providers.toolcall import ToolTurn
    from app.routers import assistant as router

    script: list[ToolTurn] = []
    shown: list[str] = []

    class _Session:
        def run_turn(self, tools):
            assert {"read_spec_section", "update_spec_draft", "edit_diagram"} <= {t.name for t in tools}
            return script.pop(0)

        def add_results(self, results):
            pass

    class _Chat:
        def tool_session(self, *, system, context, question):
            shown.append(context)
            return _Session()

    monkeypatch.setattr(router.platform_svc, "resolve_chat_for", lambda db, pid, prov: ("openai", _Chat()))

    def say(thread_id, message, *turns):
        script[:] = [*turns, ToolTurn(text="done", wants_tools=False)]
        r = client.post(f"/api/assistant/threads/{thread_id}/message", json={"message": message}, headers=auth)
        events = []
        for block in r.text.strip().split("\n\n"):
            lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
            events.append((lines.get("event"), json.loads(lines.get("data") or "{}")))
        return events

    def wants(name, **inp):
        return ToolTurn(tool_calls=[_call(name, **inp)], wants_tools=True)

    db = SessionLocal()
    try:
        thread, draft, body = _draft_thread(db, "Route read", "chat-route-read")
        blind = say(thread.id, "rewrite the end", wants("update_spec_draft", heading="End", body="blind"))
        assert _TAIL not in shown[-1] and "Not shown in full: Middle, End." in shown[-1]
        assert [e for e, _ in blind if e == "proposed_action"] == []
        (refused,) = [d for e, d in blind if e == "tool_result"]
        assert refused["is_error"] and "read_spec_section" in refused["content"]

        read = say(thread.id, "read it, then rewrite the end",
                   wants("read_spec_section", heading="End"),
                   wants("update_spec_draft", heading="End", body="a new end"))
        (got,) = [d for e, d in read if e == "tool_result"]
        assert not got["is_error"] and _TAIL in got["content"]
        (proposal,) = [d for e, d in read if e == "proposed_action"]
        assert proposal["tool"] == "update_spec_draft" and proposal["summary"].endswith("the End section")
        def card(doc_id):
            """The proposal's card as the page gets it after a reload, found by the draft row."""
            (listed,) = client.get("/api/assistant/threads", headers=auth, params={
                "project_id": thread.project_id, "entity_type": "document", "entity_id": doc_id}).json()
            detail = client.get(f"/api/assistant/threads/{listed['id']}", headers=auth).json()
            (found,) = [a for m in detail["messages"] for a in m["proposed_actions"] if a["id"] == proposal["id"]]
            return found

        assert card(draft["id"])["status"] == "pending"
        applied = client.post(f"/api/assistant/actions/{proposal['id']}/apply", headers=auth).json()
        assert applied["status"] == "applied", applied
        db.expire_all()
        assert _text(db, draft) == body.replace(f"## End\n{_TAIL}", "## End\na new end")
        # The page opens the new version and loads the thread again: the card reads applied.
        from app.services import diagram_edit
        new_id = diagram_edit.draft_head(db, draft["id"]).id
        assert new_id != draft["id"] and card(new_id)["status"] == "applied"
        # A section sent with its own heading line is not doubled.
        again = say(thread.id, "rename the start",
                    wants("update_spec_draft", heading="Start", body="## Start\nopening, once"))
        (second,) = [d for e, d in again if e == "proposed_action"]
        assert client.post(f"/api/assistant/actions/{second['id']}/apply", headers=auth).json()["status"] == "applied"
        db.expire_all()
        assert _text(db, draft).startswith("## Start\nopening, once\n\n## Fill\n")
        undone = client.post(f"/api/assistant/actions/{second['id']}/revert", headers=auth).json()
        assert undone["status"] == "reverted", undone
        db.expire_all()
        assert _text(db, draft) == body.replace(f"## End\n{_TAIL}", "## End\na new end")
        (reloaded,) = [a for m in client.get(f"/api/assistant/threads/{thread.id}", headers=auth).json()["messages"]
                       for a in m["proposed_actions"] if a["id"] == second["id"]]
        assert reloaded["status"] == "reverted"

        # A new message is a new turn. What the last one read is not in this one's context.
        say(thread.id, "read the middle", wants("read_spec_section", heading="Middle"))
        after = say(thread.id, "now rewrite it", wants("update_spec_draft", heading="Middle", body="blind"))
        assert [e for e, _ in after if e == "proposed_action"] == []
        db.expire_all()
        assert _MID_END in _text(db, draft)
    finally:
        db.close()


def test_undo_through_the_route_is_only_for_a_spec_draft(client, auth):
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Undo scope", project_id=pid, body=BODY)
        on_prd = asst.create_thread(db, project_id=pid, entity_type="prd", entity_id=prd.id,
                                    provider="anthropic")
        approval.executor(db, on_prd, user_id="u1")(_call("update_prd", body="## Tokens\nby chat\n"))
        (pa,) = approval.list_pending(db, on_prd.id)
        action, msg = approval.apply(db, pa.id, user_id="u1")
        assert action.status == "applied", msg
        # Someone edits the PRD afterwards. Undo would write the old body over that edit.
        prd_svc.update_prd(db, prd.id, body="## Tokens\na later edit by a person\n")
        r = client.post(f"/api/assistant/actions/{pa.id}/revert", headers=auth)
        assert r.status_code == 200 and r.json()["status"] == "applied"
        assert r.json()["result"].startswith("not undone") and "spec draft" in r.json()["result"]
        db.expire_all()
        assert prd_svc.get_prd(db, prd.id).body == "## Tokens\na later edit by a person\n"
        assert db.get(type(pa), pa.id).status == "applied"
        # The same for an item's description.
        from app.models import Item
        item = db.scalars(select(Item).where(Item.project_id == pid)).first()
        on_item = asst.create_thread(db, project_id=pid, entity_type="item", entity_id=item.id,
                                     provider="anthropic")
        approval.executor(db, on_item, user_id="u1")(_call("update_item", description="by chat"))
        (pi,) = approval.list_pending(db, on_item.id)
        action, msg = approval.apply(db, pi.id, user_id="u1")
        assert action.status == "applied", msg
        item.description = "a later edit by a person"
        db.commit()
        r = client.post(f"/api/assistant/actions/{pi.id}/revert", headers=auth)
        assert r.json()["status"] == "applied" and r.json()["result"].startswith("not undone")
        db.expire_all()
        assert db.get(Item, item.id).description == "a later edit by a person"

        thread, draft, body = _draft_thread(db, "Undo draft", "chat-undo-route", body=_DRAFT)
        approval.executor(db, thread, user_id="u1")(_call("edit_diagram", lang="mermaid", source=_NEW))
        (pa,) = approval.list_pending(db, thread.id)
        approval.apply(db, pa.id, user_id="u1")
        assert "B-->C" in _text(db, draft)
        r = client.post(f"/api/assistant/actions/{pa.id}/revert", headers=auth)
        assert r.status_code == 200 and r.json()["status"] == "reverted", r.text
        db.expire_all()
        assert _text(db, draft) == body
    finally:
        db.close()


def test_a_sketch_that_carries_a_type_is_still_a_drawable_scene(client):
    """mermaid_to_sketch writes the diagram's type into the scene. The scene rules the
    renderer uses read `shapes` and `arrows` only, so the extra key changes nothing."""
    import json

    from app.services import diagram_edit
    sketch = diagram_edit.mermaid_to_sketch("%% type: user-flow\nflowchart LR\n  A[Start]\n  B[End]\n  A-->B")
    scene = json.loads(sketch)
    assert scene["type"] == "user-flow"
    parsed = diagram_edit._parse_sketch(sketch)
    assert [s["label"] for s in parsed["shapes"]] == ["Start", "End"] and set(parsed) == {"shapes", "arrows"}
    assert diagrams.diagram_problems(f"```sketch\n{sketch}\n```\n") == []
    back = diagram_edit.sketch_to_mermaid(sketch)
    assert "Start" in back and "End" in back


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
            with pytest.raises(LookupError, match="not found"):
                asst.create_thread(db, project_id=pid, entity_type="document", entity_id=bad)
            r = client.post("/api/assistant/threads", headers=auth, json={
                "project_id": pid, "entity_type": "document", "entity_id": bad})
            assert r.status_code == 404
        with pytest.raises(LookupError, match="not found"):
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



def test_a_pending_spec_draft_proposal_carries_the_section_diff(client):
    """GRPH-3396: the card shows what the section would change, before Approve."""
    db = SessionLocal()
    try:
        pid = db.scalars(select(Project.id)).first()
        prd = prd_svc.create_prd(db, title="Diff draft", project_id=pid, body=BODY)
        draft = docs.put_document(db, project_id=pid, kind="system_spec", body=BODY,
                                  title="Tokens", slug="diff-draft", prd_id=prd.id,
                                  created_by="user:owner")
        thread = asst.create_thread(db, project_id=pid, entity_type="document",
                                    entity_id=draft["id"], provider="anthropic")
        res = approval.executor(db, thread, user_id="u1")(ToolCall(
            id="c1", name="update_spec_draft",
            input={"heading": "Tokens", "body": "Use the amber accent everywhere."}))
        assert not res.is_error, res.content
        (pa,) = approval.list_pending(db, thread.id)
        diff = approval.text_diff_for(db, thread, pa, "u1")
        assert "-Use the teal accent everywhere." in diff
        assert "+Use the amber accent everywhere." in diff
    finally:
        db.close()
