"""GRPH-3011 — write feedback: `diagram_problems` and `unresolved_citations` on every write
that carries a body, over MCP as a real client sees them."""
from __future__ import annotations

import pytest

from app.services.citations import citation_tokens

BODY = "## Goals\n\nShip it.\n"
NO_SHAPES = "```sketch\n{\"arrows\": []}\n```\n"


@pytest.fixture()
def mcp_key(client, auth):
    return client.post("/api/api-keys", json={"name": "feedback"},
                       headers=auth).json()["plaintext"]


def _call(client, key, name, **args):
    res = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args}},
        headers={"X-API-Key": key},
    ).json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


def _prd(client, key):
    return _call(client, key, "create_prd", title="P", body=BODY, project_id="core")


def test_tokens_are_read_like_the_reader_reads_them():
    body = ("Prose cites @item:GRPH-1 and @prd:GRPH-P2#Goals. Then more.\n"
            "A `@item:GRPH-3` code span and a [@item:GRPH-4](https://x.test) link are not read.\n"
            "<!-- @item:GRPH-5 -->\n"
            "```python\n@item:GRPH-6\n```\n"
            "```mermaid\nflowchart LR\n  A[\"@code:app/x.py\"] --> B\n%% @item:GRPH-7\n```\n"
            "- list @stack:redis\n- again @item:GRPH-1\n")
    assert citation_tokens(body) == [
        "@item:GRPH-1", "@prd:GRPH-P2#Goals", "@code:app/x.py", "@stack:redis"]


def test_update_prd_sketch_missing_shapes_is_reported_and_the_body_is_stored(client, mcp_key):
    prd = _prd(client, mcp_key)
    out = _call(client, mcp_key, "update_prd", prd_id=prd["id"], section="Goals",
                body="Ship it.\n\n" + NO_SHAPES)
    assert out["diagram_problems"] == [
        {"block": 1, "lang": "sketch", "reason": "did not render: missing shapes"}]
    assert out["unresolved_citations"] == []
    stored = _call(client, mcp_key, "get_prd", prd_id=prd["id"])["body"]
    assert NO_SHAPES.strip() in stored


def test_update_prd_mermaid_with_no_known_type_is_one_problem(client, mcp_key):
    prd = _prd(client, mcp_key)
    out = _call(client, mcp_key, "update_prd", prd_id=prd["id"], section="Goals",
                body="```mermaid\nboxes LR\n  A-->B\n```\n")
    assert len(out["diagram_problems"]) == 1
    assert out["diagram_problems"][0]["block"] == 1
    assert out["diagram_problems"][0]["lang"] == "mermaid"


def test_a_plain_body_answers_both_fields_as_empty_lists(client, mcp_key):
    """Empty means checked and clean. Absent would mean not checked: the sabotage that drops
    the fields from the reply fails the `in` checks here."""
    prd = _prd(client, mcp_key)
    assert prd["diagram_problems"] == [] and prd["unresolved_citations"] == []
    out = _call(client, mcp_key, "update_prd", prd_id=prd["id"], section="Goals",
                body="Plain words.\n")
    assert "diagram_problems" in out and "unresolved_citations" in out
    assert out["diagram_problems"] == [] and out["unresolved_citations"] == []
    doc = _call(client, mcp_key, "put_document", kind="reference", title="R",
                body="Nothing cited.\n", project_id="core")
    assert doc["diagram_problems"] == [] and doc["unresolved_citations"] == []


def test_put_document_over_mcp_names_a_missing_item(client, mcp_key):
    doc = _call(client, mcp_key, "put_document", kind="reference", title="R",
                body="See @item:GRPH-999999.\n", project_id="core")
    assert doc["unresolved_citations"] == [{"token": "@item:GRPH-999999", "reason": "no such item"}]


def test_item_description_writes_carry_feedback(client, mcp_key):
    item = _call(client, mcp_key, "create_item", title="T", project_id="core",
                 description="Needs @item:GRPH-999999.\n\n" + NO_SHAPES)
    assert item["unresolved_citations"] == [{"token": "@item:GRPH-999999", "reason": "no such item"}]
    assert item["diagram_problems"][0]["block"] == 1
    upd = _call(client, mcp_key, "update_item", id=item["id"], description="Clean now.\n")
    assert upd["diagram_problems"] == [] and upd["unresolved_citations"] == []
    # A write with no description has no body to check.
    plain = _call(client, mcp_key, "update_item", id=item["id"], title="T2")
    assert "diagram_problems" not in plain
