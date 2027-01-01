"""`get_backlog` renders the page it returns, not every open row (GRPH-3630)."""
from __future__ import annotations

import json

import pytest

from app import mcp_server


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
