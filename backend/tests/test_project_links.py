"""One-way project links: the record, the MCP and REST calls, both ledgers (GRPH-2575).

Who may create or remove a link, and membership of the target, are GRPH-2576.
"""
import json

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.errors import Validation
from app.models import Event
from app.services import mcp_proxy, project_links as project_links_svc


def _project(client, auth, name):
    r = client.post("/api/projects", json={"name": name}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _key(client, auth, project_id):
    r = client.post(
        "/api/api-keys",
        json={"name": "linker", "project_id": project_id, "tool_tiers": ["misc"]},
        headers=auth,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    return body["plaintext"], body["id"]


def _mcp(client, key, name, args):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(client, key, name, args):
    res = _mcp(client, key, name, args)
    assert res.get("isError") is not True, res
    return json.loads(res["content"][0]["text"])


def _err(client, key, name, args):
    res = _mcp(client, key, name, args)
    assert res.get("isError") is True, res
    return res["structuredContent"]["error"]["code"], res["content"][0]["text"]


def _events(project_id):
    s = SessionLocal()
    try:
        rows = s.scalars(
            select(Event).where(
                Event.action == "create_project_link",
                Event.project_id == project_id,
            )
        ).all()
        return [
            {
                "actor_type": row.actor_type,
                "actor_id": row.actor_id,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "surface": row.surface,
                "meta": dict(row.meta or {}),
            }
            for row in rows
        ]
    finally:
        s.close()


def test_create_project_link_stays_local():
    assert "create_project_link" in mcp_proxy.LOCAL_TOOLS


def test_a_link_records_who_created_it(client):
    s = SessionLocal()
    try:
        with pytest.raises(Validation, match="who created it"):
            project_links_svc.create(s, from_project_id="a", to_project_id="b")
    finally:
        s.close()


def test_mcp_create_writes_both_ledgers(client, auth):
    source = _project(client, auth, "Link Source")
    target = _project(client, auth, "Link Target")
    plaintext, key_id = _key(client, auth, source)
    agent = _ok(client, plaintext, "register_agent", {
        "role_hint": "planner",
        "label": "planner-link",
        "capabilities": {"model": "grok-4.7", "tier": "frontier", "vendor": "xai"},
    })
    assert agent["active_role"] == "planner"

    link = _ok(client, plaintext, "create_project_link", {
        "to_project_id": target,
        "agent_id": agent["agent_id"],
    })
    assert link["from_project_id"] == source
    assert link["to_project_id"] == target
    assert link["id"].startswith("pjl_")
    assert link["created_by_agent_id"] == agent["agent_id"]
    assert link["created_by_key_id"] == key_id
    assert link["created_by_user_id"] is None
    assert link["created_at"]
    assert link["rule_spec_ids"] == []
    assert link["contract_spec_ids"] == []
    # Every declared output key is present, including the null creator.
    assert {
        "id", "from_project_id", "to_project_id", "created_by_agent_id",
        "created_by_key_id", "created_by_user_id", "created_at",
        "rule_spec_ids", "contract_spec_ids",
    } <= set(link)

    for project_id in (source, target):
        rows = _events(project_id)
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["actor_type"] == "apikey"
        assert row["actor_id"] == key_id
        assert row["target_type"] == "project_link"
        assert row["target_id"] == link["id"]
        assert row["surface"] == "mcp"
        assert row["meta"]["from_project_id"] == source
        assert row["meta"]["to_project_id"] == target
        assert row["meta"]["created_by_agent_id"] == agent["agent_id"]
        assert "principal" in row["meta"]

    again = _ok(client, plaintext, "create_project_link", {"to_project_id": target})
    assert again["id"] == link["id"]
    assert again["created_by_agent_id"] == agent["agent_id"]
    assert len(_events(source)) == 1
    assert len(_events(target)) == 1


def test_rest_create_writes_both_ledgers_and_lists_direction(client, auth):
    source = _project(client, auth, "Rest Source")
    target = _project(client, auth, "Rest Target")
    me = client.get("/api/auth/me", headers=auth).json()["id"]

    created = client.post(
        f"/api/projects/{source}/links",
        json={"to_project_id": target},
        headers=auth,
    )
    assert created.status_code == 201, created.text
    link = created.json()
    assert link["created_by_user_id"] == me
    assert link["created_by_agent_id"] is None
    assert link["created_by_key_id"] is None
    assert link["rule_spec_ids"] == []
    assert link["contract_spec_ids"] == []

    for project_id in (source, target):
        rows = _events(project_id)
        assert len(rows) == 1
        assert rows[0]["actor_type"] == "user"
        assert rows[0]["actor_id"] == me
        assert rows[0]["surface"] == "rest"
        assert rows[0]["target_id"] == link["id"]
        assert rows[0]["meta"]["from_project_id"] == source
        assert rows[0]["meta"]["to_project_id"] == target

    replay = client.post(
        f"/api/projects/{source}/links",
        json={"to_project_id": target},
        headers=auth,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == link["id"]
    assert len(_events(source)) == 1
    assert len(_events(target)) == 1

    outgoing = client.get(f"/api/projects/{source}/links", headers=auth)
    assert outgoing.status_code == 200
    assert outgoing.json()["results"] == [{**link, "direction": "out"}]
    incoming = client.get(f"/api/projects/{target}/links", headers=auth)
    assert incoming.json()["results"] == [{**link, "direction": "in"}]


def test_reach_is_the_direct_target_only(client, auth):
    a = _project(client, auth, "Reach A")
    b = _project(client, auth, "Reach B")
    c = _project(client, auth, "Reach C")
    ab = client.post(f"/api/projects/{a}/links", json={"to_project_id": b}, headers=auth)
    bc = client.post(f"/api/projects/{b}/links", json={"to_project_id": c}, headers=auth)
    ba = client.post(f"/api/projects/{b}/links", json={"to_project_id": a}, headers=auth)
    assert ab.status_code == 201 and bc.status_code == 201 and ba.status_code == 201
    assert ab.json()["id"] != ba.json()["id"]

    s = SessionLocal()
    try:
        assert project_links_svc.reaches(s, a) == [b]
        assert project_links_svc.reaches(s, b) == sorted([a, c])
        assert c not in project_links_svc.reaches(s, a)
    finally:
        s.close()

    listed = client.get(f"/api/projects/{a}/links", headers=auth).json()["results"]
    ends = {(row["from_project_id"], row["to_project_id"]) for row in listed}
    assert ends == {(a, b), (b, a)}
    assert all(c not in (row["from_project_id"], row["to_project_id"]) for row in listed)


def test_self_link_and_missing_target_and_a_stranger(client, auth):
    source = _project(client, auth, "Gate Source")
    plaintext, _key_id = _key(client, auth, source)

    code, text = _err(client, plaintext, "create_project_link", {"to_project_id": source})
    assert code == "validation"
    assert "itself" in text

    code, text = _err(client, plaintext, "create_project_link", {"to_project_id": "missing-target"})
    assert code == "not_found"
    assert "missing-target" in text

    rest_self = client.post(
        f"/api/projects/{source}/links", json={"to_project_id": source}, headers=auth,
    )
    assert rest_self.status_code == 422
    assert "itself" in rest_self.text

    rest_missing = client.post(
        f"/api/projects/{source}/links", json={"to_project_id": "missing-target"}, headers=auth,
    )
    assert rest_missing.status_code == 404

    stranger = client.post(
        "/api/auth/register",
        json={"accept_license": True, "name": "Pat Lee", "email": "pat-links@example.com",
              "handle": "patlinks", "password": "pw123456"},
    )
    assert stranger.status_code == 201, stranger.text
    hdr = {"Authorization": f"Bearer {stranger.json()['access_token']}"}
    refused = client.post(
        f"/api/projects/{source}/links", json={"to_project_id": "probe"}, headers=hdr,
    )
    assert refused.status_code == 404
    assert _events(source) == []
