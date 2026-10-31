"""Entitlement registry (GRPH-1248): REST + MCP over one service, no secret on a subscription."""
from __future__ import annotations

import pytest


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Ents"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


def _body(**kw):
    return {"vendor": "anthropic", "kind": "subscription", "runner": "alex-mac",
            "plan": "max", "reset_cadence": "weekly", **kw}


def test_rest_crud_round_trip(client, auth, proj):
    r = client.post(f"/api/entitlements?project_id={proj}", json=_body(token_budget=1000), headers=auth)
    assert r.status_code == 201, r.text
    eid = r.json()["id"]
    got = client.get(f"/api/entitlements?project_id={proj}", headers=auth).json()
    assert [e["id"] for e in got["entitlements"]] == [eid]
    assert "trusted, not verified" in got["runner_declaration_note"]
    r = client.patch(f"/api/entitlements/{eid}?project_id={proj}", json={"plan": "pro"}, headers=auth)
    assert r.json()["plan"] == "pro" and r.json()["token_budget"] == 1000
    assert client.delete(f"/api/entitlements/{eid}?project_id={proj}", headers=auth).status_code == 204
    assert client.get(f"/api/entitlements?project_id={proj}", headers=auth).json()["entitlements"] == []


def test_a_subscription_cannot_carry_a_secret_ref(client, auth, proj):
    r = client.post(f"/api/entitlements?project_id={proj}", json=_body(secret_ref="vault://x"), headers=auth)
    assert r.status_code in (400, 422), r.text
    ok = client.post(f"/api/entitlements?project_id={proj}",
                     json=_body(kind="api_key", secret_ref="vault://x"), headers=auth)
    assert ok.status_code == 201
    r = client.patch(f"/api/entitlements/{ok.json()['id']}?project_id={proj}",
                     json={"kind": "subscription"}, headers=auth)
    assert r.status_code in (400, 422), r.text


def test_bad_enums_are_refused(client, auth, proj):
    assert client.post(f"/api/entitlements?project_id={proj}", json=_body(kind="pool"),
                       headers=auth).status_code in (400, 422)
    assert client.post(f"/api/entitlements?project_id={proj}", json=_body(reset_cadence="hourly"),
                       headers=auth).status_code in (400, 422)


def test_mcp_list_and_edit(client, key):
    out = _mcp(client, key, "entitlements", {"op": "save", "fields": _body()})["structuredContent"]
    eid = out["entitlements"][0]["id"]
    out = _mcp(client, key, "entitlements", {"op": "save", "id": eid, "fields": {"plan": "pro"}})["structuredContent"]
    assert out["entitlements"][0]["plan"] == "pro"
    assert _mcp(client, key, "entitlements")["structuredContent"]["entitlements"][0]["id"] == eid
    assert _mcp(client, key, "entitlements", {"op": "save", "fields": _body(secret_ref="s")}).get("isError")
    assert _mcp(client, key, "entitlements", {"op": "remove", "id": eid})["structuredContent"] == {"removed": eid}


def test_runner_declaration_is_kept_and_unknown_ids_are_reported(client, key):
    eid = _mcp(client, key, "entitlements", {"op": "save", "fields": _body()})["structuredContent"]["entitlements"][0]["id"]
    reg = _mcp(client, key, "register_agent",
               {"capabilities": {"vendor": "anthropic", "entitlements": [eid, "nope"]}})["structuredContent"]
    roster = _mcp(client, key, "fleet_status", {"view": "full"})["structuredContent"]
    agent = next(a for a in roster["agents"] if reg["agent_id"] in (a.get("id"), a.get("key")))
    assert agent["capabilities"]["entitlements"] == [eid]
    assert agent["capabilities"]["entitlements_unknown"] == ["nope"]
