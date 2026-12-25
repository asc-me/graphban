"""GRPH-2986 (P146 "Agent and command line access"): the MCP tool `get_flow` returns the Flow
page's numbers — the page's endpoint and the tool read one service, so they cannot disagree.
`gban flow` reads that same endpoint (cli/tests/test_flow.py)."""
from __future__ import annotations

import pytest

from app.mcp_server import _READ_ONLY, FLOW_OMITTED, TOOLS
from app.services import tool_tiers
from tests.test_flow_api import END, START, Q, _h, _seed, db  # noqa: F401  (db is a fixture)


def _mcp(client, key, arguments):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_flow", "arguments": arguments}}
    return client.post("/api/mcp", json=body, headers={"X-API-Key": key}).json()


def _key(client, auth, scopes=("read", "write"), tiers=("misc",)):
    r = client.post("/api/api-keys", json={"name": "flow", "scopes": list(scopes),
                                           "tool_tiers": list(tiers)}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["plaintext"]


def _tool(client, key, **arguments):
    out = _mcp(client, key, {"project_id": "core", **arguments})
    assert "error" not in out, out
    assert out["result"].get("isError") is not True, out
    return out["result"]["structuredContent"]


def _page(client, auth, **params):
    r = client.get("/api/flow", params={**Q, **params}, headers=auth)
    assert r.status_code == 200, r.text
    return {k: v for k, v in r.json().items() if k not in FLOW_OMITTED}


@pytest.mark.parametrize("extra", [
    {},
    {"compare": "previous"},
    {"compare": "release", "at": _h(12).isoformat()},
    {"kind": "fix"},
])
def test_the_tool_returns_the_pages_numbers_for_the_same_project_and_period(
        client, auth, db, extra):
    """The acceptance: one project, one period, the same numbers. Sabotage: round the tool's
    headline differently, or drop the comparison, and this fails."""
    _seed(db)
    key = _key(client, auth)
    tool = _tool(client, key, start=START.isoformat(), end=END.isoformat(), **extra)
    assert tool == _page(client, auth, **extra)
    assert tool["headline"]["items_merged"] >= 1
    if extra.get("compare"):
        assert tool["comparison"]["mode"] == extra["compare"]


def test_the_tool_carries_summary_findings_and_comparison_and_not_the_merged_table(
        client, auth, db):
    _seed(db)
    tool = _tool(client, _key(client, auth), start=START.isoformat(), end=END.isoformat(),
                 compare="previous")
    assert tool["headline"] == {"items_merged": 3, "median_hours": 6.0, "p90_hours": 11.0,
                                "no_bounce_share": 0.667}
    # Fewer than 10 measured items: findings are held, with the reason, never an empty list.
    assert tool["findings"] is None and "held back" in tool["findings_held"]["reason"]
    # A baseline with nothing merged has no median — null, never 0.
    assert tool["comparison"]["values"]["median_hours"]["baseline"] is None
    assert "merged" not in tool


def test_an_empty_period_has_no_median_not_zero(client, auth):
    tool = _tool(client, _key(client, auth), start=START.isoformat(), end=END.isoformat())
    assert tool["headline"]["items_merged"] == 0
    assert tool["headline"]["median_hours"] is None


@pytest.mark.parametrize("arguments", [
    {"start": "not a date"},
    {"start": END.isoformat(), "end": START.isoformat()},
    {"compare": "date"},
    {"kind": "epic"},
    {"start": 5},
])
def test_a_malformed_read_is_refused(client, auth, arguments):
    out = _mcp(client, _key(client, auth), {"project_id": "core", **arguments})
    assert "error" in out or out["result"].get("isError") is True, out


def test_the_tool_is_a_read_on_the_misc_tier_and_a_read_only_key_may_call_it(client, auth):
    (tool,) = [t for t in TOOLS if t["name"] == "get_flow"]
    assert "null, not 0" in tool["description"]
    assert "get_flow" in _READ_ONLY
    assert tool_tiers.TOOL_TIERS["get_flow"] == "misc"
    ro = _key(client, auth, scopes=("read",))
    listed = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                         headers={"X-API-Key": ro}).json()["result"]["tools"]
    assert "get_flow" in [t["name"] for t in listed]
    assert _tool(client, ro)["project_id"] == "core"
