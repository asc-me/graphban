"""GRPH-3219: `collision_clusters` asks the embedder once per item text, not once per call."""
import threading
import time

import pytest
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal, engine
from app.models import CodeNode, Item, Link, TouchPrediction
from app.providers.stub import StubEmbedder
from app.services import code_graph, collision
from app.services import items as items_svc

WORDS = ["billing invoice ledger", "avatar upload crop", "webhook retry queue",
         "calendar timezone picker", "search ranking tokens", "export archive zip"]


class Counting(StubEmbedder):
    """The stub, recording every request. `down` fails them; `model` names another model."""

    def __init__(self, model="one"):
        super().__init__()
        self.model, self.asked, self.down = model, [], False

    def embed(self, text):
        self.asked.append(text)
        if self.down:
            raise RuntimeError("embedder down")
        return super().embed(text)


@pytest.fixture()
def embedder(monkeypatch):
    e = Counting()
    monkeypatch.setattr(code_graph, "get_embedder", lambda: e)
    return e


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def board(db, embedder):
    """Six open items without touchpoints, one with, and a code graph that matches each."""
    db.query(Item).filter(Item.project_id == "core").update({"status": "done"})
    db.query(CodeNode).filter(CodeNode.project_id == "core").delete()
    for n, words in enumerate(WORDS):
        db.add(CodeNode(id=f"cn_{n}", project_id="core", path=f"app/m{n}/x.py", summary=words,
                        embedding=embedder.embed(words)))
        db.add(Item(id=f"p-{n}", project_id="core", number=9000 + n, title=words,
                    description=words, status="next", sort_order=n, touchpoints=[]))
    db.add(Item(id="p-real", project_id="core", number=9100, title="real", description="",
                status="next", sort_order=99, touchpoints=["app/m0/x.py"]))
    db.commit()
    db.expunge_all()
    embedder.asked.clear()
    return db


@pytest.fixture()
def call(client, auth):
    """The MCP tool itself: a request of its own, so a session of its own."""
    r = client.post("/api/api-keys", json={"name": "k", "scopes": ["read", "write"],
                                           "project_id": "core"}, headers=auth)
    headers = {"X-API-Key": r.json()["plaintext"]}

    def _call():
        r = client.post("/api/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "collision_clusters", "arguments": {}}})
        body = r.json()["result"]
        assert not body.get("isError"), body
        return body["structuredContent"]["clusters"]
    return _call


def _areas(clusters, item_id):
    """The areas of the cluster holding `p-<n>`, which the tool names by key (`TAG-900<n>`)."""
    number = f"-{9000 + int(item_id.removeprefix('p-'))}"
    return next(c["areas"] for c in clusters if any(k.endswith(number) for k in c["items"]))


def test_a_second_call_asks_the_embedder_nothing(board, call, embedder):
    first = call()
    assert len(embedder.asked) == len(WORDS)
    embedder.asked.clear()
    assert call() == first
    assert embedder.asked == []


@pytest.mark.parametrize("field", ["title", "description"])
def test_an_edit_predicts_that_item_again_and_only_that_item(board, call, embedder, field):
    call()
    embedder.asked.clear()
    items_svc.update_item(board, "p-1", **{field: "webhook retry queue " * 3})
    embedder.asked.clear()  # what the edit itself embeds is not the planner's
    clusters = call()
    assert len(embedder.asked) == 1 and "webhook retry queue" in embedder.asked[0]
    assert "app/m2/x.py" in _areas(clusters, "p-1")
    embedder.asked.clear()
    call()
    assert embedder.asked == []


def test_a_new_code_graph_is_used_by_the_next_call(board, call, embedder):
    assert "app/new/y.py" not in _areas(call(), "p-3")
    code_graph.describe_code(board, project_id="core", nodes=[
        {"path": "app/new/y.py", "summary": WORDS[3]}])
    assert "app/new/y.py" in _areas(call(), "p-3")


def test_a_removed_node_is_not_predicted_any_more(board, call):
    assert "app/m3/x.py" in _areas(call(), "p-3")
    board.delete(board.scalars(select(CodeNode).where(CodeNode.path == "app/m3/x.py")).one())
    board.commit()
    assert "app/m3/x.py" not in _areas(call(), "p-3")


def test_a_node_committed_late_with_an_older_time_still_moves_the_basis(board, embedder):
    """`updated_at` is stamped before the commit, so the latest one alone can stand still."""
    from datetime import timedelta

    nodes = board.scalars(select(CodeNode).where(CodeNode.project_id == "core")
                          .order_by(CodeNode.updated_at)).all()
    nodes[0].updated_at = nodes[-1].updated_at - timedelta(seconds=60)
    board.commit()
    before = code_graph.search_basis(board, "core")
    nodes[0].updated_at = nodes[-1].updated_at - timedelta(seconds=5)
    board.commit()
    assert code_graph.search_basis(board, "core") != before


def test_another_embedding_model_predicts_again(board, call, monkeypatch):
    call()
    other = Counting(model="two")
    monkeypatch.setattr(code_graph, "get_embedder", lambda: other)
    call()
    assert len(other.asked) == len(WORDS)


def test_a_failed_request_is_not_remembered(board, call, embedder):
    embedder.down = True
    assert all("app/m3/x.py" not in c["areas"] for c in call())
    assert board.scalars(select(TouchPrediction)).all() == []
    embedder.down = False
    embedder.asked.clear()
    assert "app/m3/x.py" in _areas(call(), "p-3")
    assert len(embedder.asked) == len(WORDS)


def test_remembered_clusters_equal_computed_ones(board, call, monkeypatch):
    call()
    remembered = call()
    monkeypatch.setattr(collision, "_inferred", lambda db, items, pid: {})
    computed = call()
    assert remembered == computed
    assert sum(c["predicted"] for c in computed) >= 5
    assert any(c["collides"] for c in computed)


def test_a_new_link_shows_at_once_without_the_embedder(board, call, embedder):
    assert "app/linked.py" not in _areas(call(), "p-4")
    board.add(Item(id="p-done", project_id="core", number=9200, title="d", status="done",
                   sort_order=200, touchpoints=["app/linked.py"]))
    board.add(Link(project_id="core", a="p-4", b="p-done", type="semantic"))
    board.commit()
    embedder.asked.clear()
    assert "app/linked.py" in _areas(call(), "p-4")
    assert embedder.asked == []


def test_a_finished_item_loses_its_row(board, call):
    call()
    assert board.get(TouchPrediction, "p-5") is not None
    board.expunge_all()
    board.get(Item, "p-5").status = "done"
    board.get(Item, "p-1").title = "changed"
    board.commit()
    call()
    board.expire_all()
    assert board.get(TouchPrediction, "p-5") is None
    assert board.get(TouchPrediction, "p-1") is not None


def test_a_store_that_cannot_write_does_not_break_the_clusters(board, call, embedder, monkeypatch):
    expected = call()
    board.query(TouchPrediction).delete()
    board.commit()

    def refuse():
        raise RuntimeError("no connection")
    with monkeypatch.context() as m:
        m.setattr(collision, "_side_session", refuse)
        areas, _ = collision._areas_for(
            board, items_svc.list_items(board, project_id="core", open_only=True), "core")
    assert areas["p-3"] == _areas(expected, "p-3")


def test_a_store_does_not_queue_behind_an_exhausted_pool(board, embedder, monkeypatch):
    """GRPH-3221: every pooled connection taken, the prediction is still stored, at once."""
    pool = engine.pool
    monkeypatch.setattr(pool, "_timeout", 3)  # a regression waits this long, not 30 s
    board.connection()  # the caller's own connection, as a request holds it
    held = []
    try:
        while pool.checkedout() < pool.size() + pool._max_overflow:
            held.append(engine.connect())
        started = time.monotonic()
        areas, _ = collision._areas_for(
            board, items_svc.list_items(board, project_id="core", open_only=True), "core")
        elapsed = time.monotonic() - started
    finally:
        for conn in held:
            conn.close()
    board.rollback()
    assert "app/m3/x.py" in areas["p-3"]
    assert elapsed < 2, elapsed
    assert board.get(TouchPrediction, "p-3") is not None


def test_stores_open_at_once_are_bounded_and_one_over_is_skipped(board, embedder, monkeypatch):
    """GRPH-3231: each store holds a connection outside the pool, so one worker opens at most
    `MAX_STORES_AT_ONCE` of them; one more is skipped at once, not queued."""
    real, opened, release = collision._side_session, [], threading.Event()
    stalled = threading.Semaphore(0)

    def slow():
        opened.append(threading.current_thread().name)
        if threading.current_thread() is not threading.main_thread():
            stalled.release()
            release.wait(10)
        return real()
    monkeypatch.setattr(collision, "_side_session", slow)
    row = {"project_id": "core", "basis": "b", "paths": ["app/m0/x.py"]}
    busy = [threading.Thread(target=collision._remember, name=f"store-{n}",
                             args=("core", [{**row, "item_id": f"p-{n}"}]))
            for n in range(collision.MAX_STORES_AT_ONCE)]
    for t in busy:
        t.start()
    try:
        for _ in busy:
            assert stalled.acquire(timeout=5)
        started = time.monotonic()
        areas, _ = collision._areas_for(
            board, items_svc.list_items(board, project_id="core", open_only=True), "core")
        elapsed = time.monotonic() - started
    finally:
        release.set()
        for t in busy:
            t.join(10)
    assert "app/m3/x.py" in areas["p-3"]
    assert elapsed < 2, elapsed
    assert "MainThread" not in opened
    assert len(opened) == collision.MAX_STORES_AT_ONCE
    board.expire_all()
    assert board.get(TouchPrediction, "p-3") is None
    assert board.get(TouchPrediction, "p-0") is not None  # the bounded ones still stored

    # The bound is a count held only while storing: once they finish, the next store runs.
    collision._areas_for(
        board, items_svc.list_items(board, project_id="core", open_only=True), "core")
    board.expire_all()
    assert board.get(TouchPrediction, "p-3") is not None


def test_a_changed_embed_max_chars_asks_again_for_a_long_text_only(board, call, embedder,
                                                                     monkeypatch):
    """GRPH-3221: how much of the text is embedded is part of what the answer depends on."""
    long_text = WORDS[2] + " " + "padding " * 100
    board.get(Item, "p-2").description = long_text
    board.commit()
    monkeypatch.setattr(settings, "embed_max_chars", 300)
    call()
    embedder.asked.clear()
    call()
    assert embedder.asked == []
    monkeypatch.setattr(settings, "embed_max_chars", 400)
    call()
    assert len(embedder.asked) == 1 and embedder.asked[0].startswith(WORDS[2])
    embedder.asked.clear()
    call()
    assert embedder.asked == []


def test_undoing_an_accept_leaves_no_prediction_row(client, auth, board, embedder):
    """GRPH-3221: the item an accept created goes on undo, and so does its remembered row."""
    r = client.post("/api/requests", headers=auth, json={
        "type": "feature", "title": "webhook retry queue", "project_id": "core"})
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    r = client.post(f"/api/requests/{rid}/accept", headers=auth, json={"status": "next"})
    assert r.status_code == 200, r.text
    item_id, action_id = r.json()["item"]["id"], r.json()["action_id"]
    collision._areas_for(board, items_svc.list_items(board, project_id="core", open_only=True),
                         "core")
    board.rollback()
    assert board.get(TouchPrediction, item_id) is not None
    u = client.post(f"/api/requests/{rid}/undo", headers=auth, json={"action_id": action_id})
    assert u.status_code == 200, u.text
    board.expire_all()
    assert board.get(Item, item_id) is None
    assert board.get(TouchPrediction, item_id) is None
