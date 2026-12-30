"""Fleet-wave keys and keys with registered agents must name the attesting agent (GRPH-3419)."""
import pytest

from app.db import SessionLocal
from app.models import ApiKey, Item
from app.services.keys import resolve_item

SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def _rpc(client, key, tool, args=None):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key},
    ).json()["result"]


def _ok(client, key, tool, args=None):
    res = _rpc(client, key, tool, args)
    assert not res.get("isError"), res
    return res["structuredContent"]


def _err(client, key, tool, args=None):
    res = _rpc(client, key, tool, args)
    assert res.get("isError"), "expected a refusal"
    return (res.get("structuredContent") or {}).get("error") or {}


def _mint(client, auth, scopes, proj):
    return client.post("/api/api-keys",
                       json={"name": "gt", "scopes": scopes, "project_id": proj},
                       headers=auth).json()["plaintext"]


def _attest(adapter="reviewer"):
    return {"kind": "attestation", "adapter": adapter, "commit": SHA,
            "predicates": [{"name": "suite_green", "passed": True, "detail": "ok"}]}


@pytest.fixture()
def setup(client, auth):
    proj = client.post("/api/projects", json={"name": "NamesAgent"}, headers=auth).json()["id"]
    plain = _mint(client, auth, ["read", "write"], proj)
    gate = _mint(client, auth, ["read", "write", "gate"], proj)
    builder = _ok(client, gate, "register_agent",
                  {"branch": "gb/t", "label": "b", "role_hint": "worker",
                   "capabilities": {"vendor": "t", "instance": "b"}})["agent_id"]
    other = _ok(client, gate, "register_agent",
                {"branch": "gb/t", "label": "o", "role_hint": "worker",
                 "capabilities": {"vendor": "t", "instance": "o"}})["agent_id"]
    made = _ok(client, plain, "create_item", {"title": "x"})
    _ok(client, plain, "update_item", {"id": made["id"], "status": "next"})
    item = _ok(client, gate, "claim_next", {"agent_id": builder})["item"]["id"]
    _ok(client, gate, "update_item", {"id": item, "status": "review", "agent_id": builder})
    return client, auth, proj, gate, other, item


def test_key_with_agents_must_pass_agent_id(setup):
    client, _, _, gate, _, item = setup
    err = _err(client, gate, "update_item", {"id": item, "evidence": [_attest()]})
    assert "agent_id" in (err["message"] + str(err.get("hint", "")))


def test_uppercase_ci_attestation_requires_id_and_rejects_ci(setup):
    client, _, _, gate, other, item = setup
    receipt = dict(_attest("ci"), kind="ATTESTATION")
    args = {"id": item, "evidence": [receipt]}
    err = _err(client, gate, "update_item", args)
    assert "agent_id" in (err["message"] + str(err.get("hint", "")))
    err = _err(client, gate, "update_item", {**args, "agent_id": other})
    assert "`ci`" in err["message"]

    stored = _ok(client, gate, "get_item_details", {"id": item})
    assert not any(e.get("kind") == "attestation" for e in stored["evidence"])


def test_registered_key_can_report_head_without_attesting(setup):
    client, _, _, gate, _, item = setup
    updated = _ok(client, gate, "update_item", {"id": item, "head_commit": SHA})
    assert not any(e.get("kind") == "attestation" for e in updated["evidence"])
    with SessionLocal() as db:
        assert db.get(Item, resolve_item(db, item)).head_commit == SHA


def test_fleet_wave_requires_agent_id_before_registration(setup):
    client, auth, proj, _, _, item = setup
    # Give the wave key gate scope so the request reaches the authorship check.
    key = client.post("/api/api-keys", headers=auth, json={
        "name": "wave", "scopes": ["read", "write", "gate"], "project_id": proj,
    }).json()
    with SessionLocal() as db:
        db.get(ApiKey, key["id"]).fleet_wave = "w1"
        db.commit()

    err = _err(client, key["plaintext"], "update_item", {"id": item, "evidence": [_attest()]})
    assert "agent_id" in (err["message"] + str(err.get("hint", "")))


def test_bogus_agent_id_is_refused(setup):
    client, _, _, gate, _, item = setup
    err = _err(client, gate, "update_item",
               {"id": item, "evidence": [_attest()], "agent_id": "GRPH-NOPE1"})
    assert "agent_id" in (err["message"] + str(err.get("hint", "")))


def test_foreign_agent_id_is_refused(setup):
    client, auth, proj, gate, _, item = setup
    other_key = _mint(client, auth, ["read", "write", "gate"], proj)
    foreign = _ok(client, other_key, "register_agent",
                  {"branch": "gb/t", "label": "f", "role_hint": "worker",
                   "capabilities": {"vendor": "t", "instance": "f"}})["agent_id"]
    err = _err(client, gate, "update_item",
               {"id": item, "evidence": [_attest()], "agent_id": foreign})
    assert "agent_id" in (err["message"] + str(err.get("hint", "")))


def test_key_with_agents_cannot_store_ci_adapter(setup):
    client, _, _, gate, other, item = setup
    err = _err(client, gate, "update_item",
               {"id": item, "evidence": [_attest("ci")], "agent_id": other})
    assert "`ci`" in err["message"]
    _ok(client, gate, "update_item",
        {"id": item, "evidence": [_attest()], "agent_id": other})


@pytest.mark.parametrize("kind", ["attestation", "ATTESTATION"])
def test_gate_key_without_agents_attests_anonymously(setup, kind):
    client, auth, proj, _, _, item = setup
    ci = _mint(client, auth, ["read", "write", "gate"], proj)
    receipt = dict(_attest("ci"), kind=kind)
    updated = _ok(client, ci, "update_item", {"id": item, "evidence": [receipt]})
    assert any(e["kind"] == "attestation" and e["adapter"] == "ci" for e in updated["evidence"])
