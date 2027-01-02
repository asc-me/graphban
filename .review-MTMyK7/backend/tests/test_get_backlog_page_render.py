"""`get_backlog` renders the page it returns, not every open row (GRPH-3630)."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import event

from app import mcp_server
from app.db import engine


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "backlog"}, headers=auth).json()["plaintext"]


def _backlog(client, key, **args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "get_backlog", "arguments": args}},
                    headers={"X-API-Key": key}).json()["result"]
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


@pytest.mark.parametrize("fields,renderer", [("lean", "_lean_item"), ("full", "_item_dict")])
def test_only_the_rows_on_the_page_are_rendered(client, auth, key, monkeypatch,
                                                fields, renderer):
    for n in range(7):
        client.post("/api/items", json={"title": f"open row {n}", "status": "next"},
                    headers=auth)
    whole = _backlog(client, key, fields=fields, limit=100)
    assert whole["total"] >= 7

    rendered = []
    real = getattr(mcp_server, renderer)
    monkeypatch.setattr(mcp_server, renderer,
                        lambda item: rendered.append(item.key) or real(item))
    page = _backlog(client, key, fields=fields, limit=2, offset=3)

    assert rendered == [row["id"] for row in page["results"]]
    assert page["results"] == whole["results"][3:5]
    assert (page["total"], page["has_more"]) == (whole["total"], True)


@pytest.mark.parametrize("fields,body_reads", [("lean", 0), ("full", 1)])
def test_only_the_rows_on_the_page_have_their_bodies_read(client, auth, key, fields,
                                                          body_reads):
    for n in range(7):
        client.post("/api/items", json={"title": f"open row {n}", "status": "next",
                                        "description": f"body {n}"}, headers=auth)

    seen = []

    def spy(conn, cursor, statement, parameters, context, executemany):
        if "items.description" in statement:
            seen.append(list(parameters.values() if isinstance(parameters, dict)
                             else parameters))

    event.listen(engine, "before_cursor_execute", spy)
    try:
        page = _backlog(client, key, fields=fields, limit=3, offset=2)
    finally:
        event.remove(engine, "before_cursor_execute", spy)

    assert len(page["results"]) == 3
    # One statement for the page's bodies on a full read, and none on a lean one. A second
    # statement is a row fetched on its own, or the whole board loaded with its bodies.
    assert len(seen) == body_reads, seen
    if body_reads:
        assert len(seen[0]) == 3, "bodies were asked for rows off the page"
