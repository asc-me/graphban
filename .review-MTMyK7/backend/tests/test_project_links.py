"""One-way project links: the record, the MCP and REST calls, both ledgers (GRPH-2575).

Who may create or remove a link, and membership of the target, are GRPH-2576.
"""
import json

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.errors import Validation
from app.models import Event, Membership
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


def _events(project_id, action="create_project_link"):
    s = SessionLocal()
    try:
        rows = s.scalars(
            select(Event).where(
                Event.action == action,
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
    assert "remove_project_link" in mcp_proxy.LOCAL_TOOLS
    assert "list_project_links" in mcp_proxy.LOCAL_TOOLS
    assert "put_contract" in mcp_proxy.LOCAL_TOOLS
    assert "get_contract" in mcp_proxy.LOCAL_TOOLS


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
        "removed_at", "removed_by_agent_id", "removed_by_key_id", "removed_by_user_id",
        "rule_spec_ids", "contract_spec_ids", "filing",
    } <= set(link)
    assert link["filing"] == "open"
    assert link["removed_at"] is None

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

    again = _ok(client, plaintext, "create_project_link", {
        "to_project_id": target, "agent_id": agent["agent_id"],
    })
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
    got = outgoing.json()["results"]
    assert set(got[0].pop("actions")) == {"forward", "back"}  # GRPH-3666
    merged = [got[0].pop(k) for k in ("other_project_id", "link_ids", "rows",
                                      "mine_in_other", "other_in_mine")]  # GRPH-3667
    assert merged[:2] == [target, [link["id"]]]
    assert got == [{**link, "direction": "out", "can_answer": False}]
    incoming = client.get(f"/api/projects/{target}/links", headers=auth)
    got = incoming.json()["results"]
    assert set(got[0].pop("actions")) == {"forward", "back"}
    for k in ("other_project_id", "link_ids", "rows", "mine_in_other", "other_in_mine"):
        got[0].pop(k)
    assert got == [{**link, "direction": "in", "can_answer": False}]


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
    # A->B and B->A show as one entry for B (GRPH-3667), each row still there.
    assert [row["other_project_id"] for row in listed] == [b]
    ends = {(r["from_project_id"], r["to_project_id"]) for r in listed[0]["rows"]}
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


def _planner(client, plaintext):
    agent = _ok(client, plaintext, "register_agent", {
        "role_hint": "planner",
        "label": "planner-link",
        "capabilities": {"model": "grok-4.7", "tier": "frontier", "vendor": "xai"},
    })
    assert agent["active_role"] == "planner"
    return agent["agent_id"]


def _register(client, name, email, handle):
    stranger = client.post(
        "/api/auth/register",
        json={"accept_license": True, "name": name, "email": email,
              "handle": handle, "password": "pw123456"},
    )
    assert stranger.status_code == 201, stranger.text
    return {"Authorization": f"Bearer {stranger.json()['access_token']}"}


def test_a_worker_cannot_create_or_remove_and_the_refusal_names_planner(client, auth):
    source = _project(client, auth, "Worker Source")
    target = _project(client, auth, "Worker Target")
    plaintext, _key_id = _key(client, auth, source)
    worker = _ok(client, plaintext, "register_agent", {
        "role_hint": "worker",
        "label": "worker-link",
        "capabilities": {"model": "grok-4.7", "tier": "frontier", "vendor": "xai"},
    })
    assert worker["active_role"] == "worker"
    for tool in ("create_project_link", "remove_project_link"):
        code, text = _err(client, plaintext, tool, {
            "to_project_id": target, "agent_id": worker["agent_id"],
        })
        assert code == "unauthorized", text
        assert "planner" in text
        assert "worker" in text
    assert _events(source) == []


def test_a_link_is_refused_when_the_minter_cannot_write_the_target(client, auth):
    source = _project(client, auth, "Member Source")
    other = _register(client, "Quinn Lee", "quinn-links@example.com", "quinnlinks")
    target = _project(client, other, "Member Target")
    plaintext, _key_id = _key(client, auth, source)
    planner = _planner(client, plaintext)

    code, text = _err(client, plaintext, "create_project_link", {
        "to_project_id": target, "agent_id": planner,
    })
    assert code == "unauthorized", text
    assert f"missing membership: write on project {target}" in text
    assert _events(source) == []

    rest = client.post(
        f"/api/projects/{source}/links", json={"to_project_id": target}, headers=auth,
    )
    assert rest.status_code == 403
    assert f"missing membership: write on project {target}" in rest.text
    assert _events(source) == []


def test_remove_stops_filing_keeps_the_item_and_names_the_gone_link(client, auth):
    source = _project(client, auth, "Remove Source")
    target = _project(client, auth, "Remove Target")
    plaintext, key_id = _key(client, auth, source)
    planner = _planner(client, plaintext)
    link = _ok(client, plaintext, "create_project_link", {
        "to_project_id": target, "agent_id": planner,
    })
    filed = client.post(
        "/api/items", json={"title": "already in B", "project_id": target}, headers=auth,
    )
    assert filed.status_code == 201, filed.text
    item_id = filed.json()["id"]

    s = SessionLocal()
    try:
        assert project_links_svc.filing_block(s, source, target) is None
        assert project_links_svc.filing_block(s, source, "no-such") == (
            f"no link from {source} to no-such"
        )
    finally:
        s.close()

    # A planner registered on the target does not remove the source's outgoing link.
    target_key, _target_key_id = _key(client, auth, target)
    target_planner = _planner(client, target_key)
    code, text = _err(client, target_key, "remove_project_link", {
        "to_project_id": source, "agent_id": target_planner,
    })
    assert code == "not_found", text
    assert f"no link from {target} to {source}" in text

    gone = _ok(client, plaintext, "remove_project_link", {
        "to_project_id": target, "agent_id": planner,
    })
    assert gone["id"] == link["id"]
    assert gone["removed_at"]
    assert gone["removed_by_agent_id"] == planner
    assert gone["removed_by_key_id"] == key_id
    assert "is gone" in gone["filing"]
    assert f"the link from {source} to {target} is gone" == gone["filing"]

    again = _ok(client, plaintext, "remove_project_link", {
        "to_project_id": target, "agent_id": planner,
    })
    assert again["id"] == link["id"]
    for project_id in (source, target):
        rows = _events(project_id, "remove_project_link")
        assert len(rows) == 1, rows
        assert rows[0]["actor_type"] == "apikey"
        assert rows[0]["surface"] == "mcp"
        assert rows[0]["target_id"] == link["id"]
        assert rows[0]["meta"]["from_project_id"] == source
        assert rows[0]["meta"]["to_project_id"] == target

    s = SessionLocal()
    try:
        assert project_links_svc.reaches(s, source) == []
        assert project_links_svc.filing_block(s, source, target) == (
            f"the link from {source} to {target} is gone"
        )
    finally:
        s.close()

    listed = _ok(client, plaintext, "list_project_links", {"agent_id": planner})
    assert len(listed["results"]) == 1
    assert listed["results"][0]["filing"] == f"the link from {source} to {target} is gone"
    assert listed["results"][0]["direction"] == "out"

    stayed = client.get(f"/api/items/{item_id}", headers=auth)
    assert stayed.status_code == 200, stayed.text
    assert stayed.json()["project_id"] == target

    # A direct write into B is not filing through the link, and still works.
    direct = client.post(
        "/api/items", json={"title": "written straight into B", "project_id": target},
        headers=auth,
    )
    assert direct.status_code == 201, direct.text


def test_a_person_on_either_project_can_remove_and_a_stranger_cannot(client, auth):
    source = _project(client, auth, "Person Source")
    target = _project(client, auth, "Person Target")
    created = client.post(
        f"/api/projects/{source}/links", json={"to_project_id": target}, headers=auth,
    )
    assert created.status_code == 201, created.text
    link_id = created.json()["id"]

    reader = _register(client, "Riley Lee", "riley-links@example.com", "rileylinks")
    me = client.get("/api/auth/me", headers=reader).json()["id"]
    s = SessionLocal()
    try:
        s.add(Membership(user_id=me, project_id=target, role="member", access="read"))
        s.commit()
    finally:
        s.close()

    stranger = _register(client, "Sam Lee", "sam-links@example.com", "samlinks")
    assert client.delete(
        f"/api/projects/{target}/links/{link_id}", headers=stranger,
    ).status_code == 404
    other = _project(client, auth, "Person Other")
    assert client.delete(
        f"/api/projects/{other}/links/{link_id}", headers=auth,
    ).status_code == 404

    removed = client.delete(f"/api/projects/{target}/links/{link_id}", headers=reader)
    assert removed.status_code == 200, removed.text
    assert removed.json()["filing"] == f"the link from {source} to {target} is gone"
    repeat = client.delete(f"/api/projects/{source}/links/{link_id}", headers=auth)
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["id"] == link_id
    for project_id in (source, target):
        assert len(_events(project_id, "remove_project_link")) == 1

    listed = client.get(f"/api/projects/{source}/links", headers=auth).json()["results"]
    assert listed[0]["filing"] == f"the link from {source} to {target} is gone"
    assert listed[0]["direction"] == "out"


def test_reopening_a_removed_link_writes_the_create_again(client, auth):
    source = _project(client, auth, "Reopen Source")
    target = _project(client, auth, "Reopen Target")
    plaintext, _key_id = _key(client, auth, source)
    planner = _planner(client, plaintext)
    first = _ok(client, plaintext, "create_project_link", {
        "to_project_id": target, "agent_id": planner,
    })
    _ok(client, plaintext, "remove_project_link", {
        "to_project_id": target, "agent_id": planner,
    })
    again = _ok(client, plaintext, "create_project_link", {
        "to_project_id": target, "agent_id": planner,
    })
    assert again["id"] == first["id"]
    assert again["filing"] == "open"
    assert again["removed_at"] is None
    assert len(_events(source)) == 2
    s = SessionLocal()
    try:
        assert project_links_svc.reaches(s, source) == [target]
        assert project_links_svc.filing_block(s, source, target) is None
    finally:
        s.close()


def test_a_person_reads_and_writes_the_contract_through_the_link(client, auth):
    source = _project(client, auth, "Contract Source")
    target = _project(client, auth, "Contract Target")
    link_id = client.post(
        f"/api/projects/{source}/links", json={"to_project_id": target}, headers=auth,
    ).json()["id"]
    me = client.get("/api/auth/me", headers=auth).json()["id"]

    linker = _register(client, "Tess Lee", "tess-contract@example.com", "tesscontract")
    tess = client.get("/api/auth/me", headers=linker).json()["id"]
    stranger = _register(client, "Uma Lee", "uma-contract@example.com", "umacontract")
    s = SessionLocal()
    try:
        s.add(Membership(user_id=tess, project_id=source, role="member", access="write"))
        s.commit()
    finally:
        s.close()

    from app.services import lines as lines_svc
    s = SessionLocal()
    try:
        lines_svc.create_line(s, target)
    finally:
        s.close()

    url = f"/api/project-links/{link_id}/contract"
    # a person who can read neither project gets 404 on both routes
    assert client.get(url, headers=stranger).status_code == 404
    assert client.put(url, json={"body": "x"}, headers=stranger).status_code == 404

    # owner writes a version stamped user:<id>; the linking person reads it
    put = client.put(url, json={"body": "Contract v1"}, headers=auth)
    assert put.status_code == 200, put.text
    assert put.json()["edited"] is True
    got = client.get(url, headers=linker)
    assert got.status_code == 200, got.text
    assert got.json()["body"] == "Contract v1"
    assert got.json()["attached"] is True
    from app.models import Document
    s = SessionLocal()
    try:
        docs = list(s.scalars(select(Document).where(Document.kind == "contract")))
        assert [d.created_by for d in docs] == [f"user:{me}"]
    finally:
        s.close()

    # the linking person files a fix on the owner and stores no version
    proposed = client.put(url, json={"body": "Contract v2"}, headers=linker)
    assert proposed.status_code == 200, proposed.text
    filed = proposed.json()["filed"]
    assert filed["project_id"] == target
    assert proposed.json()["edited"] is False
    s = SessionLocal()
    try:
        assert s.scalar(select(Document).where(
            Document.kind == "contract", Document.version == 2)) is None
    finally:
        s.close()
    assert client.get(url, headers=linker).json()["body"] == "Contract v1"

    # filing does not let that person read the owner's items: the filed item
    # itself is 404 to them and 200 to the owner
    owner_read = client.get(f"/api/items/{filed['id']}", headers=auth)
    assert owner_read.status_code == 200, owner_read.text
    assert owner_read.json()["project_id"] == target
    assert owner_read.json()["kind"] == "fix"
    assert "Contract v2" in owner_read.json()["description"]
    assert owner_read.json()["reporter"]["name"] == "Tess Lee"
    linker_read = client.get(f"/api/items/{filed['id']}", headers=linker)
    assert linker_read.status_code == 404, linker_read.text


def test_a_person_not_on_the_owner_proposes_through_the_link_and_a_rule_refuses(client, auth):
    source = _project(client, auth, "Propose Source")
    target = _project(client, auth, "Propose Target")
    link_id = client.post(
        f"/api/projects/{source}/links", json={"to_project_id": target}, headers=auth,
    ).json()["id"]
    linker = _register(client, "Pia Lee", "pia-propose@example.com", "piapropose")
    pia = client.get("/api/auth/me", headers=linker).json()["id"]
    s = SessionLocal()
    try:
        s.add(Membership(user_id=pia, project_id=source, role="member", access="write"))
        s.commit()
        from app.services import lines as lines_svc
        lines_svc.create_line(s, target)
    finally:
        s.close()

    url = f"/api/project-links/{link_id}/contract"
    # Pia is not a member of the owning project.
    s = SessionLocal()
    try:
        assert s.scalar(select(Membership).where(
            Membership.user_id == pia, Membership.project_id == target)) is None
    finally:
        s.close()

    r = client.put(url, json={"body": "Contract from Pia"}, headers=linker)
    assert r.status_code == 200, r.text
    filed = r.json()["filed"]
    assert filed["project_id"] == target
    item = client.get(f"/api/items/{filed['id']}", headers=auth).json()
    assert f"user:{pia}" in item["description"]
    assert link_id in item["description"]

    # A rule that drops `file` refuses the proposal, names itself, files nothing.
    from app.models import Item
    s = SessionLocal()
    try:
        before = len(list(s.scalars(select(Item).where(Item.project_id == target))))
    finally:
        s.close()
    mp = pytest.MonkeyPatch()
    mp.setattr(project_links_svc, "_active_link_rules", lambda db, lk: [
        ("custom.nofile", frozenset({"read", "edit", "withdraw", "note"}))])
    try:
        refused = client.put(url, json={"body": "Another contract"}, headers=linker)
    finally:
        mp.undo()
    assert refused.status_code == 403, refused.text
    assert "custom.nofile" in refused.text
    s = SessionLocal()
    try:
        after = len(list(s.scalars(select(Item).where(Item.project_id == target))))
    finally:
        s.close()
    assert after == before
