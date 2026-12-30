"""AL-175: assistant chat surface — threads, the SSE message loop, apply/reject, picker."""
import json

import httpx

from app.db import SessionLocal
from app.models import Prd
from app.providers.toolcall import ToolCall, ToolTurn


def _login(client, email="alex@ascme-labs.com"):
    r = client.post("/api/auth/login", json={"email": email, "password": "graphban"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _events(text: str):
    out = []
    for block in text.strip().split("\n\n"):
        ev = data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                ev = line[len("event: "):]
            elif line.startswith("data: "):
                data = line[len("data: "):]
        if ev:
            out.append((ev, data))
    return out


def _new_thread(client, auth, entity_type="item", entity_id="AL-08"):
    return client.post("/api/assistant/threads", json={
        "project_id": "core", "entity_type": entity_type, "entity_id": entity_id}, headers=auth).json()


# ---- threads ----
def test_create_list_get_thread(client, auth):
    t = _new_thread(client, auth, "prd", "PRD-1")
    assert t["entity_type"] == "prd" and t["provider"]  # defaults to project active provider

    listed = client.get("/api/assistant/threads?project_id=core&entity_type=prd&entity_id=PRD-1",
                        headers=auth).json()
    assert [x["id"] for x in listed] == [t["id"]]

    detail = client.get(f"/api/assistant/threads/{t['id']}", headers=auth).json()
    assert detail["id"] == t["id"] and detail["messages"] == []


def test_create_thread_rejects_bad_entity(client, auth):
    r = client.post("/api/assistant/threads",
                    json={"project_id": "core", "entity_type": "epic", "entity_id": "X"}, headers=auth)
    assert r.status_code == 422


def test_message_with_stub_streams_text_and_persists(client, auth):
    t = _new_thread(client, auth)  # defaults to the stub provider on core
    r = client.post(f"/api/assistant/threads/{t['id']}/message",
                    json={"message": "what is this item about?"}, headers=auth)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = _events(r.text)
    assert ("delta" in [e for e, _ in events]) and events[-1][0] == "done"
    # user + assistant messages persisted
    detail = client.get(f"/api/assistant/threads/{t['id']}", headers=auth).json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]


def test_message_stages_a_write_then_apply_executes_it(client, auth, monkeypatch):
    from app.routers import assistant as router

    class _FakeSession:
        def __init__(self):
            self.n = 0

        def run_turn(self, tools):
            self.n += 1
            if self.n == 1:  # first turn: request a write tool
                return ToolTurn(tool_calls=[ToolCall(id="c1", name="update_item",
                                                     input={"status": "review"})], wants_tools=True)
            return ToolTurn(text="I've proposed setting it to review.", wants_tools=False)

        def add_results(self, results):
            pass

    class _FakeChat:
        def tool_session(self, *, system, context, question):
            return _FakeSession()

    monkeypatch.setattr(router.platform_svc, "resolve_chat_for",
                        lambda db, pid, prov: ("openai", _FakeChat()))

    t = _new_thread(client, auth)  # item AL-08
    r = client.post(f"/api/assistant/threads/{t['id']}/message",
                    json={"message": "mark it in review"}, headers=auth)
    events = _events(r.text)
    kinds = [e for e, _ in events]
    assert "tool_call" in kinds and "proposed_action" in kinds and kinds[-1] == "done"

    # the write did NOT execute yet — it's staged
    assert client.get("/api/items/AL-08", headers=auth).json()["status"] != "review"
    action = json.loads(next(d for e, d in events if e == "proposed_action"))
    assert action["tool"] == "update_item" and action["status"] == "pending"

    # approve → executes
    applied = client.post(f"/api/assistant/actions/{action['id']}/apply", headers=auth).json()
    assert applied["status"] == "applied"
    assert client.get("/api/items/AL-08", headers=auth).json()["status"] == "review"


def test_reject_action_leaves_no_change(client, auth, monkeypatch):
    from app.routers import assistant as router

    class _S:
        def run_turn(self, tools):
            return ToolTurn(tool_calls=[ToolCall(id="c1", name="update_item", input={"status": "done"})],
                            wants_tools=True) if not getattr(self, "d", False) else ToolTurn(wants_tools=False)

        def add_results(self, results):
            self.d = True

    monkeypatch.setattr(router.platform_svc, "resolve_chat_for",
                        lambda db, pid, prov: ("openai", type("C", (), {"tool_session": lambda s, **k: _S()})()))
    t = _new_thread(client, auth)
    r = client.post(f"/api/assistant/threads/{t['id']}/message", json={"message": "close it"}, headers=auth)
    action = json.loads(next(d for e, d in _events(r.text) if e == "proposed_action"))
    assert client.post(f"/api/assistant/actions/{action['id']}/reject", headers=auth).json()["status"] == "rejected"
    assert client.get("/api/items/AL-08", headers=auth).json()["status"] != "done"


def test_read_only_user_cannot_apply(client, auth, monkeypatch):
    from app.routers import assistant as router

    class _S:
        def run_turn(self, tools):
            return ToolTurn(tool_calls=[ToolCall(id="c1", name="update_item", input={"status": "review"})],
                            wants_tools=True) if not getattr(self, "d", False) else ToolTurn(wants_tools=False)

        def add_results(self, results):
            self.d = True

    monkeypatch.setattr(router.platform_svc, "resolve_chat_for",
                        lambda db, pid, prov: ("openai", type("C", (), {"tool_session": lambda s, **k: _S()})()))
    t = _new_thread(client, auth)  # owner stages
    r = client.post(f"/api/assistant/threads/{t['id']}/message", json={"message": "review it"}, headers=auth)
    action = json.loads(next(d for e, d in _events(r.text) if e == "proposed_action"))
    ops = _login(client, "ops@ascme-labs.com")  # read-only on core
    assert client.post(f"/api/assistant/actions/{action['id']}/apply", headers=ops).status_code == 403


def test_ollama_thread_does_not_500(client, auth, monkeypatch):
    """AL-184: an Ollama-backed thread used to crash (OllamaChat had no tool_session).
    It now streams through Ollama's OpenAI-compatible endpoint — over the AL-183 token
    stream, so the transport we mock is httpx.stream (not the buffered httpx.post)."""
    from app.providers import openai_compat, probe

    # The model probe would ask ollama.local for its tags — a real lookup and a real GET
    # (GRPH-2387). Unreachable is what it found before: "unchecked", never "invalid".
    def _unreachable(*a, **k):
        raise httpx.ConnectError("ollama.local is not reachable from the test suite")

    monkeypatch.setattr(probe, "_ollama", _unreachable)

    client.patch("/api/platform", json={"providers": {
        "ollama": {"base_url": "http://ollama.local:11434", "chat_model": "qwen2.5-coder"}}}, headers=auth)

    lines = [
        'data: {"choices":[{"delta":{"content":"Hi from Ollama."}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
        "data: [DONE]",
    ]

    class _Stream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_lines(self):
            yield from lines

    monkeypatch.setattr(openai_compat.httpx, "stream", lambda *a, **k: _Stream())

    t = client.post("/api/assistant/threads", json={
        "project_id": "core", "entity_type": "item", "entity_id": "AL-08", "provider": "ollama"},
        headers=auth).json()
    r = client.post(f"/api/assistant/threads/{t['id']}/message", json={"message": "hi"}, headers=auth)

    assert r.status_code == 200
    kinds = [e for e, _ in _events(r.text)]
    assert "delta" in kinds and kinds[-1] == "done"
    detail = client.get(f"/api/assistant/threads/{t['id']}", headers=auth).json()
    assert detail["messages"][-1]["content"] == "Hi from Ollama."


def test_providers_and_set_model(client, auth):
    client.patch("/api/platform", json={"active_chat_provider": "openai",
                 "providers": {"openai": {"api_key": "sk-x", "chat_model": "gpt-4o-mini"}}}, headers=auth)
    provs = client.get("/api/assistant/providers?project_id=core", headers=auth).json()["providers"]
    ids = {p["id"] for p in provs}
    assert "stub" not in ids and next(p for p in provs if p["id"] == "openai")["configured"] is True

    t = _new_thread(client, auth)
    updated = client.post(f"/api/assistant/threads/{t['id']}/model",
                          json={"provider": "openai", "model": "gpt-4o-mini"}, headers=auth).json()
    assert updated["provider"] == "openai" and updated["model"] == "gpt-4o-mini"


def test_update_prd_card_carries_a_text_diff_that_survives_reload(client, auth, monkeypatch):
    """GRPH-3396: the person sees the proposed text before Approve, and again after a reload."""
    from app.routers import assistant as router

    new_body = "## Brand new section\n" + "line\n" * 5000  # long enough to be cut

    class _FakeSession:
        def __init__(self):
            self.n = 0

        def run_turn(self, tools):
            self.n += 1
            if self.n == 1:
                return ToolTurn(tool_calls=[ToolCall(id="c1", name="update_prd",
                                                     input={"body": new_body})], wants_tools=True)
            return ToolTurn(text="Proposed.", wants_tools=False)

        def add_results(self, results):
            pass

    class _FakeChat:
        def tool_session(self, *, system, context, question):
            return _FakeSession()

    monkeypatch.setattr(router.platform_svc, "resolve_chat_for",
                        lambda db, pid, prov: ("openai", _FakeChat()))
    t = _new_thread(client, auth, "prd", "PRD-1")
    r = client.post(f"/api/assistant/threads/{t['id']}/message",
                    json={"message": "rewrite it"}, headers=auth)
    action = json.loads(next(d for e, d in _events(r.text) if e == "proposed_action"))
    assert action["status"] == "pending"
    assert "+## Brand new section" in action["text_diff"]
    assert "diff cut at" in action["text_diff"]

    reloaded = client.get(f"/api/assistant/threads/{t['id']}", headers=auth).json()
    stored = [a for m in reloaded["messages"] for a in m["proposed_actions"]]
    assert stored[0]["text_diff"] == action["text_diff"]


def test_update_spec_draft_card_carries_a_section_diff_that_survives_reload(client, auth, monkeypatch):
    """GRPH-3397: a pending spec-draft edit shows its section diff, and keeps it on reload."""
    from app.routers import assistant as router
    from app.services import documents as docs
    from app.services import prds as prd_svc

    db = SessionLocal()
    try:
        prd = prd_svc.create_prd(db, title="Spec diff", project_id="core",
                                 body="## Tokens\nbody\n")
        draft = docs.put_document(
            db, project_id="core", kind="system_spec", title="Tokens", slug="spec-diff",
            prd_id=prd.id, created_by="user:owner",
            body="## Tokens\nUse the teal accent everywhere.\n\n## Other\nkeep\n")
        doc_id = draft["id"]
    finally:
        db.close()

    class _FakeSession:
        def __init__(self):
            self.n = 0

        def run_turn(self, tools):
            self.n += 1
            if self.n == 1:
                return ToolTurn(tool_calls=[ToolCall(
                    id="c1", name="update_spec_draft",
                    input={"heading": "Tokens", "body": "Use the amber accent everywhere."})],
                    wants_tools=True)
            return ToolTurn(text="Proposed.", wants_tools=False)

        def add_results(self, results):
            pass

    class _FakeChat:
        def tool_session(self, *, system, context, question):
            return _FakeSession()

    monkeypatch.setattr(router.platform_svc, "resolve_chat_for",
                        lambda db, pid, prov: ("openai", _FakeChat()))
    t = _new_thread(client, auth, "document", doc_id)
    r = client.post(f"/api/assistant/threads/{t['id']}/message",
                    json={"message": "recolour"}, headers=auth)
    action = json.loads(next(d for e, d in _events(r.text) if e == "proposed_action"))
    assert action["tool"] == "update_spec_draft" and action["status"] == "pending"
    assert "-Use the teal accent everywhere." in action["text_diff"]
    assert "+Use the amber accent everywhere." in action["text_diff"]

    reloaded = client.get(f"/api/assistant/threads/{t['id']}", headers=auth).json()
    stored = [a for m in reloaded["messages"] for a in m["proposed_actions"]]
    assert stored[0]["text_diff"] == action["text_diff"]


def _propose_prd_body(client, auth, monkeypatch, body: str):
    from app.routers import assistant as router

    class _FakeSession:
        def __init__(self):
            self.n = 0

        def run_turn(self, tools):
            self.n += 1
            if self.n == 1:
                return ToolTurn(tool_calls=[ToolCall(id="c1", name="update_prd",
                                                     input={"body": body})], wants_tools=True)
            return ToolTurn(text="Proposed.", wants_tools=False)

        def add_results(self, results):
            pass

    class _FakeChat:
        def tool_session(self, *, system, context, question):
            return _FakeSession()

    monkeypatch.setattr(router.platform_svc, "resolve_chat_for",
                        lambda db, pid, prov: ("openai", _FakeChat()))
    t = _new_thread(client, auth, "prd", "PRD-1")
    r = client.post(f"/api/assistant/threads/{t['id']}/message",
                    json={"message": "rewrite it"}, headers=auth)
    return json.loads(next(d for e, d in _events(r.text) if e == "proposed_action"))


def test_update_prd_card_diff_separates_unterminated_lines(client, auth, monkeypatch):
    """GRPH-3396: old→new with no final newline must not join as one deletion line."""
    db = SessionLocal()
    try:
        db.get(Prd, "PRD-1").body = "old"
        db.commit()
    finally:
        db.close()

    action = _propose_prd_body(client, auth, monkeypatch, "new")
    diff = action["text_diff"]
    lines = diff.splitlines()
    assert "-old+new" not in diff
    assert "-old" in lines
    assert "+new" in lines
    assert "\\ No newline at end of file" in lines


def test_update_prd_card_diff_shows_a_newline_only_change(client, auth, monkeypatch):
    """GRPH-3396: dropping the final newline is a visible change, not a silent rewrite."""
    db = SessionLocal()
    try:
        db.get(Prd, "PRD-1").body = "old\n"
        db.commit()
    finally:
        db.close()

    action = _propose_prd_body(client, auth, monkeypatch, "old")
    lines = action["text_diff"].splitlines()
    assert "-old" in lines
    assert "+old" in lines
    assert "\\ No newline at end of file" in lines
