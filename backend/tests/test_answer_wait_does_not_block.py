"""Answering a decision wait must not wait on a model (GRPH-3080).

`answer_wait` closed the wait through `update_item(status="done")` with no scheduler, so the
judge and the lesson extractor ran before the reply. The caller timed out on an answer that
had been recorded, answered again, and was told the wait was already answered.
"""
from __future__ import annotations

import ast
import asyncio
import json
import threading
from collections import Counter
from pathlib import Path

import pytest

import app as app_pkg
from app.db import SessionLocal
from app.models import Item
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import platform as platform_svc
from app.services import prds as prd_svc


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


class _BlockedModel:
    """Judge and extractor that block until the reply's last byte is out.

    A model call made before the reply cannot be released by it, so the wait runs out and
    `reply_first` records False. The timeout is only how long a FAILING run takes."""

    def __init__(self):
        self.replied = threading.Event()
        self.judged: list[tuple[str, bool]] = []
        self.extracted: list[tuple[str, bool]] = []
        self.stored_at_reply: dict[str, tuple] = {}

    def judge(self, db, item):
        self.judged.append((item.id, self.replied.wait(3)))

    def extract(self, *, title, description):
        self.extracted.append((title, self.replied.wait(3)))
        return ["a lesson"]


@pytest.fixture()
def model(monkeypatch):
    m = _BlockedModel()
    monkeypatch.setattr(prd_svc, "classify_work", m.judge)
    monkeypatch.setattr(platform_svc, "extractor_for", lambda db, pid: m)
    return m


def _post(client, model, path, body, headers, watch=()):
    """POST through the real ASGI app, noting when the reply is complete.

    Not `client.post`: the test client returns only after background tasks have run, so it
    cannot see which came first. `watch` items are read from a separate session at the moment
    the reply completes, so they show only what was committed by then."""
    raw = json.dumps(body).encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "server": ("testserver", 80), "client": ("testclient", 50000),
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                    (b"content-length", str(len(raw)).encode()),
                    *((k.lower().encode(), v.encode()) for k, v in headers.items())],
    }
    sent = {"status": None, "body": b""}
    asked = False

    async def receive():
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]
        elif message["type"] == "http.response.body":
            sent["body"] += message.get("body", b"")
            if not message.get("more_body"):
                with SessionLocal() as s:
                    for item_id in watch:
                        row = s.get(Item, item_id)
                        model.stored_at_reply[item_id] = (row.status, row.decision)
                model.replied.set()

    asyncio.run(client.app(scope, receive, send))
    assert sent["status"] == 200, sent
    return json.loads(sent["body"])


def _pair(db):
    original = items_svc.create_item(db, project_id="core", title="feature", status="blocked")
    wait = items_svc.create_item(db, project_id="core", title="which store?", status="blocked",
                                 question="Which store?", options=["redis", "postgres"])
    links_svc.create_link(db, a=original.id, b=wait.id, type_="dependency", project_id="core")
    ids = original.id, wait.id
    db.commit()
    return ids


def _assert_replied_first_then_enriched_once(model, wait_id):
    assert model.judged == [(wait_id, True)], "judge: once, for the wait, after the reply"
    assert model.extracted == [("which store?", True)], "extractor: once, after the reply"


def _assert_committed_at_reply(model, original_id, wait_id):
    status, decision = model.stored_at_reply[wait_id]
    assert status == "done"
    assert decision["answer"]["choice"] == "redis"
    assert model.stored_at_reply[original_id][0] == "next"


def test_rest_answer_replies_before_the_model_calls(client, auth, db, model):
    original_id, wait_id = _pair(db)
    out = _post(client, model, f"/api/items/{wait_id}/answer", {"option": "redis"}, auth,
                watch=(original_id, wait_id))
    assert out["status"] == "done"
    _assert_replied_first_then_enriched_once(model, wait_id)
    _assert_committed_at_reply(model, original_id, wait_id)


def test_mcp_answer_replies_before_the_model_calls(client, auth, db, model):
    original_id, wait_id = _pair(db)
    key = client.post("/api/api-keys", json={"name": "answerer", "project_id": "core",
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    out = _post(client, model, "/api/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "answer_wait", "arguments": {
            "wait": wait_id, "option": "redis", "agent_id": "GRPH-A2",
            "source": {"kind": "session", "quote": "the user said redis"}}},
    }, {"X-API-Key": key}, watch=(original_id, wait_id))
    assert not out["result"].get("isError"), out
    _assert_replied_first_then_enriched_once(model, wait_id)
    _assert_committed_at_reply(model, original_id, wait_id)


def test_an_approved_assistant_completion_replies_before_the_model_calls(client, auth, db, model):
    """The assistant's `update_item` can write `done` too, and its approval is a request."""
    from app.providers.toolcall import ToolCall
    from app.services import assistant as asst
    from app.services import assistant_approval as approval

    wait = items_svc.create_item(db, project_id="core", title="which store?", status="blocked",
                                 tags=["wait:merge"])
    wait_id = wait.id
    thread = asst.create_thread(db, project_id="core", entity_type="item", entity_id=wait_id,
                                provider="stub")
    action_id = approval.stage(db, thread, ToolCall(id="c1", name="update_item",
                                                    input={"status": "done"})).id
    db.commit()
    out = _post(client, model, f"/api/assistant/actions/{action_id}/apply", {}, auth,
                watch=(wait_id,))
    assert out["status"] == "applied", out
    assert model.stored_at_reply[wait_id][0] == "done"
    _assert_replied_first_then_enriched_once(model, wait_id)


# --- every other caller -----------------------------------------------------------------

#: Service functions that reach `update_item(status="done")` and take a scheduler.
_TAKES_DEFER = {"update_item", "resolve_item", "owner_close", "answer_wait"}

#: Calls that pass no scheduler, by (file, enclosing function): how many, and why that is right.
_NO_SCHEDULER = {
    ("routers/public.py", "github_webhook"): (1, "writes only `github_url`"),
    ("services/assistant_tools.py", "_edit_diagram"): (1, "writes only `description`"),
    ("services/ci_pull.py", "_poll_merges"): (1, "writes only `evidence`"),
    ("services/ci_pull.py", "_write"): (1, "writes only `evidence`"),
    ("services/drains.py", "hold_lapsed"): (1, "writes `blocked`, never `done`"),
    ("services/evals.py", "_run_extract_lessons"): (1, "writes only `evidence`"),
    ("services/prds.py", "_supersede_refused"): (
        1, "writes `done`, but MCP and REST run decompose on a job thread that answers "
           "`pending` within `decompose.INLINE_SECONDS`; an assistant approval runs the "
           "whole decompose, its own model calls included, in the request"),
    ("services/project_sync_proposals.py", "_apply_edit"): (
        1, "`_never_reason` refuses `done`, and it runs in the background poll"),
    ("services/prototypes.py", "record_verdict"): (1, "writes only `evidence`"),
    ("services/triage.py", "_apply_assign"): (1, "writes only `assignee`"),
    ("services/triage.py", "_apply_one"): (2, "writes `next` or `backlog`, or only `tags`"),
}


def _calls_without_a_scheduler() -> Counter[tuple[str, str]]:
    root = Path(app_pkg.__file__).parent
    found: Counter[tuple[str, str]] = Counter()

    def visit(node, rel, func):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(child, ast.Call):
                name = getattr(child.func, "attr", None) or getattr(child.func, "id", None)
                given = {k.arg for k in child.keywords}
                # Several modules have a `resolve_item` that only looks an item up. The one
                # that closes an item is the one given `of`.
                closes = name in _TAKES_DEFER and (name != "resolve_item" or "of" in given)
                if closes and "defer" not in given:
                    found[(rel, func)] += 1
            visit(child, rel, inner)

    for path in sorted(root.rglob("*.py")):
        visit(ast.parse(path.read_text()), path.relative_to(root).as_posix(), "<module>")
    return found


def test_every_caller_passes_a_scheduler_or_says_why_not():
    """A call that omits `defer` runs two model calls inline when it writes `done`. A new one
    fails here until it passes a scheduler or is listed above with its reason."""
    listed = {where: count for where, (count, _why) in _NO_SCHEDULER.items()}
    assert dict(_calls_without_a_scheduler()) == listed, (
        "pass `defer`, or list the caller and why it needs none; drop entries that are gone")
