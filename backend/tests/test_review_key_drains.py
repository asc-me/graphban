"""Older drains are named with their version on the Fleet page (GRPH-3503).

The server decides from the `review_keys` capability, never from the version number.
`GET /api/fleet` is the caller the Fleet page reads: dropping `stale_review_key_drains`
from `fleet_status` has to fail here.
"""
from __future__ import annotations

import pytest

from app.services import fleet as fleet_svc


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "ReviewKeyDrains"},
                       headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    minted = client.post(
        "/api/api-keys",
        json={"name": "drain supervisor", "project_id": proj, "expires_in_days": None,
              "tool_tiers": ["fleet", "prd"], "origin": "gban_setup"},
        headers=auth)
    assert minted.status_code == 201, minted.text
    return minted.json()["plaintext"]


def _register(client, key, label, capabilities):
    return _ok(_mcp(client, key, "register_agent", {
        "label": label, "role_hint": "planner", "capabilities": capabilities,
    }))["agent_id"]


def test_fleet_status_always_carries_stale_review_key_drains(client, key):
    status = _ok(_mcp(client, key, "fleet_status", {"view": "full"}))
    assert status["stale_review_key_drains"] == []


def test_an_older_drain_is_named_with_its_version_on_the_fleet_page(
        client, auth, db, proj, key):
    old = _register(client, key, "gbfleet until (claude)",
                    {"gbfleet": "0.17.0", "scope": {"prd": "GRPH-P1"}})
    current = _register(client, key, "gbfleet until (codex)",
                        {"gbfleet": "0.18.78", "review_keys": True,
                         "scope": {"prd": "GRPH-P1"}})
    unknown = _register(client, key, "gbfleet until", {"drain": {"service": "drain"}})
    _register(client, key, "opus @ macbook", {"vendor": "anthropic", "model": "opus"})

    page = client.get("/api/fleet", params={"project_id": proj}, headers=auth)
    assert page.status_code == 200, page.text
    rows = page.json()["stale_review_key_drains"]
    by_id = {row["agent_id"]: row for row in rows}
    assert set(by_id) == {old, unknown}
    assert by_id[old] == {"agent_id": old, "name": "gbfleet until (claude)",
                          "version": "0.17.0"}
    assert by_id[unknown]["version"] == "unknown"
    assert current not in by_id
    # The MCP roster is the same look, so a supervisor sees what the page shows.
    status = fleet_svc.fleet_status(db, proj)
    assert status["stale_review_key_drains"] == rows


def test_a_newer_version_without_the_capability_is_still_named(client, auth, proj, key):
    """The version number is never the decision. A high version that did not declare
    `review_keys` is still too old."""
    newer = _register(client, key, "gbfleet until (claude)",
                      {"gbfleet": "9.9.9", "scope": {"prd": "GRPH-P1"}})
    rows = client.get("/api/fleet", params={"project_id": proj}, headers=auth).json()[
        "stale_review_key_drains"]
    assert rows == [{"agent_id": newer, "name": "gbfleet until (claude)",
                     "version": "9.9.9"}]
