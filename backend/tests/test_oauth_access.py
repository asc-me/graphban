"""GRPH-3073, P148 "What a signed-in client can do".

Acceptance:
- A signed-in client that calls any of the eight refused tools is refused, and none of them is
  in its tool list.
- A signed-in client that calls any tool in `fleet.TOOL_ROLES`, `mint_enrolment`, `assign_role`
  and `retire_wave` included, is refused, and none of them is in its tool list.
- `delegate` is refused for a signed-in client and is not in its tool list.
- `get_context` on a sign-in token reports no eligible role.
- An ordinary API key with an empty role list still resolves to every role.
- A read and write connection can create an item (GRPH-3075).
"""
import json

import pytest

from app import errors
from app.db import SessionLocal
from app.models import ApiKey
from app.security import apikey
from app.services import fleet
from tests.test_oauth_tokens import _mcp, _signin, clean, person  # noqa: F401  (fixtures)

EIGHT = ("register_agent", "claim_next", "next_cluster", "claim_cluster",
         "claim_review", "sign_off", "bounce", "release_item")


def _call(client, access, name, arguments):
    r = _mcp(client, access, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                              "params": {"name": name, "arguments": arguments}})
    assert r.status_code == 200, r.text
    return r.json()


def _refused(body, name):
    text = json.dumps(body)
    assert f"{name} is not available to a signed-in client" in text, text
    assert "keys.signin_core_tools" in text, text


def _tool_names(client, access):
    r = _mcp(client, access)
    assert r.status_code == 200, r.text
    return {t["name"] for t in r.json()["result"]["tools"]}


def test_the_refused_tools_are_not_in_the_list_and_core_tools_are(client, person):
    _, tok = _signin(client, person)
    names = _tool_names(client, tok["access_token"])
    for name in (*EIGHT, "delegate", "mint_enrolment", "assign_role", "retire_wave"):
        assert name not in names, name
    assert not names & set(fleet.TOOL_ROLES)
    assert {"get_context", "create_item", "update_item", "get_item_details"} <= names


@pytest.mark.parametrize("name, arguments", [
    ("register_agent", {}),
    ("claim_next", {}),
    ("next_cluster", {}),
    ("claim_cluster", {}),
    ("claim_review", {}),
    ("sign_off", {"id": "X-1"}),
    ("bounce", {"id": "X-1", "reason": "r"}),
    ("release_item", {"id": "X-1"}),
    ("delegate", {"id": "X-1", "lane": "backend", "tier": "cheap"}),
    ("mint_enrolment", {"agent_id": "A-1", "role": "worker"}),
    ("assign_role", {"target_agent_id": "A-1", "role": "worker"}),
    ("retire_wave", {"agent_id": "A-1"}),
])
def test_a_signed_in_client_is_refused_the_fleet_tools_when_it_calls_them(client, person,
                                                                          name, arguments):
    _, tok = _signin(client, person)
    _refused(_call(client, tok["access_token"], name, arguments), name)


def test_every_role_gated_tool_refuses_a_signin_credential_whatever_agent_it_names(client, person):
    conn_id, _ = _signin(client, person)
    with SessionLocal() as db:
        key = db.get(ApiKey, conn_id)
        assert fleet.role_for_call(db, api_key=key, agent_id="GRPH-A1") == (fleet.SIGNIN_ROLE, None)
        for name in sorted(set(fleet.TOOL_ROLES) | fleet.SIGNIN_REFUSED_TOOLS):
            for agent_id in (None, "GRPH-A1"):
                with pytest.raises(errors.Refused, match="signed-in client"):
                    fleet.check_tool_role(db, tool=name, api_key=key, agent_id=agent_id)
        # The core tools stay open, and the worker ceiling holds on update_item.
        fleet.check_tool_role(db, tool="get_context", api_key=key, agent_id=None)
        fleet.check_tool_role(db, tool="update_item", api_key=key, agent_id=None,
                              args={"status": "review"})
        for args in ({"status": "done"}, {"branch": "b"}, {"clear_branch": True}):
            with pytest.raises(errors.Refused, match="signed-in client"):
                fleet.check_tool_role(db, tool="update_item", api_key=key, agent_id=None,
                                      args=args)
        with pytest.raises(errors.Refused, match="signed-in client"):
            fleet.register_agent(db, project_id=person[1], api_key=key)


def test_get_context_on_a_signin_token_reports_no_eligible_role(client, person):
    _, tok = _signin(client, person)
    body = _call(client, tok["access_token"], "get_context", {})
    ctx = json.loads(body["result"]["content"][0]["text"])
    assert ctx["eligible_roles"] == []


def test_an_ordinary_key_with_no_roles_still_resolves_to_every_role(person):
    uid, pid = person
    with SessionLocal() as db:
        key, _ = apikey.generate_api_key(db, uid, "plain", scopes=["read", "write"],
                                         project_id=pid, roles=[], owner_kind="person",
                                         owner_id=uid)
        assert key.origin != apikey.OAUTH_ORIGIN
        assert fleet.eligible_roles(key) == fleet.ROLES
        assert fleet.role_for_call(db, api_key=key, agent_id=None) == ("*", None)
        fleet.check_tool_role(db, tool="claim_next", api_key=key, agent_id=None)


# ---- GRPH-3074: part 4 — what the refusal says, and a read-only connection ---------------


def test_the_refusal_says_a_signed_in_client_cannot_and_a_key_or_seat_can(client, person):
    _, tok = _signin(client, person)
    body = _call(client, tok["access_token"], "claim_next", {})
    text = json.dumps(body)
    assert "claim_next is not available to a signed-in client" in text, text
    assert "an API key or a fleet seat can make this call" in text, text


def test_a_read_only_connections_tool_list_holds_only_read_tools(client, person):
    from app.mcp_server import _READ_ONLY

    _, tok = _signin(client, person, scope="mcp:read")
    names = _tool_names(client, tok["access_token"])
    assert names, "a read-only connection still lists its read tools"
    assert names <= set(_READ_ONLY), sorted(names - set(_READ_ONLY))
    assert "get_context" in names
    assert not names & {"create_item", "update_item", *EIGHT}


@pytest.mark.parametrize("name, arguments", [
    ("create_item", {"title": "t"}),
    ("update_item", {"id": "X-1", "status": "review"}),
    ("claim_next", {}),
])
def test_a_read_only_connection_calling_a_write_tool_gets_the_read_only_key_refusal(
        client, person, name, arguments):
    from tests.test_oauth_tokens import HTTPS

    conn_id, tok = _signin(client, person, scope="mcp:read")
    uid, pid = person
    with SessionLocal() as db:
        signin_name = db.get(ApiKey, conn_id).name
        key, plaintext = apikey.generate_api_key(db, uid, "plain-read", scopes=["read"],
                                                 project_id=pid, owner_kind="person",
                                                 owner_id=uid)
        db.commit()
    signin = _call(client, tok["access_token"], name, arguments)
    r = client.post("/api/mcp", headers={**HTTPS, "X-API-Key": plaintext},
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}})
    assert r.status_code == 200, r.text
    plain = r.json()
    assert "mutates state" in json.dumps(signin), signin
    assert "signed-in client" not in json.dumps(signin)
    # The same refusal, but for the key's own name.
    assert json.dumps(signin).replace(json.dumps(signin_name)[1:-1], "<key>") == \
        json.dumps(plain).replace("plain-read", "<key>")


# ---- GRPH-3075: remainder — a read and write connection does write work -------------------


def test_a_read_and_write_connection_can_create_an_item(client, person):
    from app.models import Item

    conn_id, tok = _signin(client, person, scope="mcp:read mcp:write")
    names = _tool_names(client, tok["access_token"])
    assert {"create_item", "update_item"} <= names
    assert not names & set(EIGHT)
    body = _call(client, tok["access_token"], "create_item", {"title": "from a signed-in client"})
    assert "error" not in body and not body["result"].get("isError"), body
    created = json.loads(body["result"]["content"][0]["text"])
    uid, pid = person
    with SessionLocal() as db:
        item = db.get(Item, created["id"])
        assert item is not None and item.title == "from a signed-in client"
        assert item.project_id == pid
