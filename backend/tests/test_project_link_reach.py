"""What a live project link allows a key scoped to the source to do in the target
(GRPH-2577, GRPH-P130).

Filing does not re-check write membership of the target. Claim, review, sign-off,
a status change and a PRD edit stay refused. The edit window for an item this key
filed is GRPH-2578: until that lands, an edit of an item this key filed is refused
the same way as an edit of one it did not.
"""
import json
from dataclasses import dataclass

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Event, Link, Membership, Prd, ProjectLink
from app.services import keys

TEAL = "The contract says the teal gate holds."


def _project(client, auth, name):
    r = client.post("/api/projects", json={"name": name}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _key(client, auth, project_id):
    r = client.post(
        "/api/api-keys",
        json={"name": "reach", "project_id": project_id, "tool_tiers": ["misc"]},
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


def _register(client, key, role):
    agent = _ok(client, key, "register_agent", {
        "role_hint": role,
        "label": role,
        "capabilities": {"model": "grok-4.7", "tier": "frontier", "vendor": "xai"},
    })
    assert agent["active_role"] == role, agent
    return agent["agent_id"]


def _line(client, auth, project_id):
    r = client.post(f"/api/projects/{project_id}/line", json={"title": "Maintenance"},
                    headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _prd(client, auth, project_id, *, status="approved", body=None):
    r = client.post("/api/prds", json={
        "title": "Teal gate",
        "body": body if body is not None else f"{TEAL}\n",
        "project_id": project_id,
    }, headers=auth)
    assert r.status_code == 201, r.text
    prd_id = r.json()["id"]
    if status != "draft":
        s = SessionLocal()
        try:
            row = s.scalars(select(Prd).where(Prd.project_id == project_id)).one()
            row.status = status
            s.commit()
        finally:
            s.close()
    return prd_id


def _events(project_id, action="file_through_link"):
    s = SessionLocal()
    try:
        rows = s.scalars(select(Event).where(
            Event.action == action, Event.project_id == project_id,
        )).all()
        return [{
            "actor_type": row.actor_type,
            "actor_id": row.actor_id,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "surface": row.surface,
            "meta": dict(row.meta or {}),
        } for row in rows]
    finally:
        s.close()


def _stored_item(rendered):
    s = SessionLocal()
    try:
        return keys.resolve_item(s, rendered)
    finally:
        s.close()


def _deps_on(stored_b):
    s = SessionLocal()
    try:
        rows = s.scalars(select(Link).where(Link.b == stored_b, Link.type == "dependency")).all()
        return [{"a": row.a, "reason": row.reason, "project_id": row.project_id} for row in rows]
    finally:
        s.close()


def _fix(title, touch, **extra):
    return {
        "title": title,
        "kind": "fix",
        "description": "Hold the gate.\n## Acceptance\n- the teal gate holds\n",
        "touchpoints": [touch],
        **extra,
    }


@dataclass
class World:
    source: str
    target: str
    line_id: str | None
    planner_key: str
    planner: str
    worker_key: str
    worker_key_id: str
    worker: str


def world(client, auth, *, link=True, line=True, source="Reach Source", target="Reach Target"):
    src = _project(client, auth, source)
    dst = _project(client, auth, target)
    line_id = _line(client, auth, dst) if line else None
    planner_key, _planner_key_id = _key(client, auth, src)
    planner = _register(client, planner_key, "planner")
    if link:
        _ok(client, planner_key, "create_project_link", {
            "to_project_id": dst, "agent_id": planner,
        })
    worker_key, worker_key_id = _key(client, auth, src)
    worker = _register(client, worker_key, "worker")
    return World(src, dst, line_id, planner_key, planner, worker_key, worker_key_id, worker)


def _file(client, w, **extra):
    return _ok(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker, **extra,
    })


def test_a_fix_lands_on_the_line_with_provenance_and_both_ledgers(client, auth):
    w = world(client, auth)
    waiter = _ok(client, w.worker_key, "create_item", {
        "title": "Waiting at home", "kind": "feature", "agent_id": w.worker,
    })
    assert waiter["project_id"] == w.source

    filed = _file(client, w, waiting_item_id=waiter["id"], **_fix(
        "Filed across", "backend/app/security/authz.py"))
    assert filed["project_id"] == w.target
    assert filed["line_id"] == w.line_id
    assert filed["prd_id"] is None
    assert filed["kind"] == "fix"
    assert filed["filed_from"] == {
        "project_id": w.source,
        "agent_id": w.worker,
        "key_id": w.worker_key_id,
        "waiting_item_id": waiter["id"],
    }

    detail = client.get(f"/api/items/{filed['id']}", headers=auth)
    assert detail.status_code == 200, detail.text
    assert detail.json()["filed_from"]["waiting_item_id"] == waiter["id"]
    assert detail.json()["project_id"] == w.target

    ordinary = client.post("/api/items", json={
        "title": "Local only", "project_id": w.target, "kind": "feature",
    }, headers=auth)
    assert ordinary.status_code == 201, ordinary.text
    assert "filed_from" not in ordinary.json()
    assert "filed_from" not in client.get(
        f"/api/items/{ordinary.json()['id']}", headers=auth).json()

    listed = client.get(f"/api/items?project_id={w.target}", headers=auth).json()
    by_id = {row["id"]: row for row in listed}
    assert by_id[filed["id"]]["filed_from"]["project_id"] == w.source
    assert by_id[filed["id"]]["filed_from"]["agent_id"] == w.worker
    assert "filed_from" not in by_id[ordinary.json()["id"]]

    stored_filed = _stored_item(filed["id"])
    stored_waiter = _stored_item(waiter["id"])
    deps = _deps_on(stored_filed)
    assert deps == [{
        "a": stored_waiter,
        "reason": "filed through a project link",
        "project_id": w.source,
    }]

    for project_id in (w.source, w.target):
        rows = _events(project_id)
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["actor_type"] == "apikey"
        assert row["actor_id"] == w.worker_key_id
        assert row["target_type"] == "item"
        assert row["target_id"] == stored_filed
        assert row["surface"] == "mcp"
        assert row["meta"]["from_project_id"] == w.source
        assert row["meta"]["to_project_id"] == w.target
        assert row["meta"]["agent_id"] == w.worker
        assert row["meta"]["waiting_item_id"] == stored_waiter


def test_an_item_naming_an_open_approved_prd_lands_on_it(client, auth):
    w = world(client, auth, source="Prd Source", target="Prd Target")
    prd_id = _prd(client, auth, w.target)
    filed = _file(client, w, prd_id=prd_id, **_fix(
        "On the spec", "backend/app/services/items.py"))
    assert filed["prd_id"] == prd_id
    assert filed["line_id"] is None
    assert filed["filed_from"]["project_id"] == w.source
    assert filed["filed_from"]["waiting_item_id"] is None
    assert _deps_on(_stored_item(filed["id"])) == []

    feature = _file(client, w, title="Feature on the spec", kind="feature", prd_id=prd_id)
    assert feature["prd_id"] == prd_id
    assert feature["line_id"] is None
    assert feature["kind"] == "feature"


def test_a_prd_that_is_not_open_and_approved_is_refused_by_name(client, auth):
    w = world(client, auth, source="Status Source", target="Status Target")
    draft = _prd(client, auth, w.target, status="draft")
    code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker, "prd_id": draft,
        **_fix("Draft spec", "backend/app/services/lines.py"),
    })
    assert code == "validation", text
    assert f"{draft} is 'draft', not an open approved PRD of {w.target}" in text

    s = SessionLocal()
    try:
        row = s.scalars(select(Prd).where(Prd.project_id == w.target)).one()
        row.status = "closed"
        s.commit()
    finally:
        s.close()
    code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker, "prd_id": draft,
        **_fix("Closed spec", "backend/app/mcp_server.py"),
    })
    assert code == "validation", text
    assert f"{draft} is 'closed', not an open approved PRD of {w.target}" in text
    assert client.get(f"/api/items?project_id={w.target}", headers=auth).json() == []


def test_a_feature_with_no_prd_and_both_scopes_and_a_missing_line_are_refused(client, auth):
    w = world(client, auth, source="Shape Source", target="Shape Target")
    prd_id = _prd(client, auth, w.target)
    code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        "title": "Just a feature", "kind": "feature",
    })
    assert code == "validation", text
    assert "a feature filed through a link names an open, approved PRD" in text

    code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker, "prd_id": prd_id, "line_id": w.line_id,
        **_fix("Both scopes", "docs/mcp.md"),
    })
    assert code == "validation", text
    assert "cannot have both prd_id and line_id" in text

    bare = world(client, auth, line=False, source="No Line Source", target="No Line Target")
    code, text = _err(client, bare.worker_key, "create_item", {
        "project_id": bare.target, "agent_id": bare.worker,
        **_fix("Nowhere to land", "backend/tests/test_project_link_reach.py"),
    })
    assert code == "validation", text
    assert "no maintenance line" in text


def test_a_chore_lands_on_the_maintenance_line(client, auth):
    w = world(client, auth, source="Chore Source", target="Chore Target")
    filed = _file(client, w, title="Sweep the gate", kind="chore")
    assert filed["kind"] == "chore"
    assert filed["line_id"] == w.line_id
    assert filed["prd_id"] is None
    assert filed["filed_from"]["agent_id"] == w.worker
    assert filed["filed_from"]["waiting_item_id"] is None


def test_reads_items_prds_and_the_contract_spec_the_link_names(client, auth):
    w = world(client, auth, source="Read Source", target="Read Target")
    prd_id = _prd(client, auth, w.target)
    filed = _file(client, w, **_fix("Readable fix", "backend/app/security/authz.py"))

    s = SessionLocal()
    try:
        row = s.scalars(select(ProjectLink).where(
            ProjectLink.from_project_id == w.source,
            ProjectLink.to_project_id == w.target,
        )).one()
        row.contract_spec_ids = [prd_id]
        s.commit()
    finally:
        s.close()

    details = _ok(client, w.worker_key, "get_item_details", {
        "id": filed["id"], "agent_id": w.worker,
    })
    assert details["project_id"] == w.target
    assert details["filed_from"]["project_id"] == w.source
    assert TEAL not in (details.get("description") or "")

    spec = _ok(client, w.worker_key, "get_prd", {"prd_id": prd_id, "agent_id": w.worker})
    assert spec["project_id"] == w.target
    assert TEAL in spec["body"]
    assert spec["status"] == "approved"

    listed = _ok(client, w.worker_key, "list_project_links", {"agent_id": w.worker})
    named = [row for row in listed["results"] if row["to_project_id"] == w.target]
    assert named and named[0]["contract_spec_ids"] == [prd_id]

    backlog = _ok(client, w.worker_key, "get_backlog", {
        "project_id": w.target, "agent_id": w.worker,
    })
    hit = next(row for row in backlog["results"] if row["id"] == filed["id"])
    assert hit["filed_from"]["waiting_item_id"] is None
    assert "filed_from" in backlog["fields"]

    found = _ok(client, w.worker_key, "search_items", {
        "query": "Readable fix", "project_id": w.target, "agent_id": w.worker,
    })
    assert found["results"][0]["id"] == filed["id"]
    assert found["results"][0]["filed_from"]["project_id"] == w.source

    docs = _ok(client, w.worker_key, "search_docs", {
        "query": "teal", "project_id": w.target, "agent_id": w.worker,
    })
    assert "results" in docs

    code, text = _err(client, w.worker_key, "get_document", {
        "id": "no-such-doc", "project_id": w.target, "agent_id": w.worker,
    })
    assert code == "not_found", text

    related = _ok(client, w.worker_key, "related_work", {
        "id": filed["id"], "agent_id": w.worker,
    })
    assert "results" in related

    coverage = _ok(client, w.worker_key, "prd_coverage", {
        "prd_id": prd_id, "agent_id": w.worker,
    })
    assert coverage["prd_id"] == prd_id
    assert "sections" in coverage


def test_no_link_a_removed_link_and_a_link_one_hop_away_do_not_reach(client, auth):
    absent = world(client, auth, link=False, source="Unlinked Source", target="Unlinked Target")
    code, text = _err(client, absent.worker_key, "create_item", {
        "project_id": absent.target, "agent_id": absent.worker,
        **_fix("No road", "backend/app/services/project_links.py"),
    })
    assert code == "unauthorized", text
    assert "outside this key's write scope" in text
    assert "is gone" not in text

    w = world(client, auth, source="Gone Source", target="Gone Target")
    _ok(client, w.planner_key, "remove_project_link", {
        "to_project_id": w.target, "agent_id": w.planner,
    })
    code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("After removal", "backend/app/services/links.py"),
    })
    assert code == "unauthorized", text
    assert f"the link from {w.source} to {w.target} is gone" in text

    code, text = _err(client, w.worker_key, "get_backlog", {
        "project_id": w.target, "agent_id": w.worker,
    })
    assert code == "unauthorized", text
    assert "is gone" in text

    chain = world(client, auth, source="Chain Source", target="Chain Middle")
    end = _project(client, auth, "Chain End")
    mid_key, _mid_id = _key(client, auth, chain.target)
    mid_planner = _register(client, mid_key, "planner")
    _ok(client, mid_key, "create_project_link", {"to_project_id": end, "agent_id": mid_planner})
    code, text = _err(client, chain.worker_key, "create_item", {
        "project_id": end, "agent_id": chain.worker,
        **_fix("Two hops", "backend/tests/test_authz.py"),
    })
    assert code == "unauthorized", text
    assert "outside this key's write scope" in text
    code, text = _err(client, chain.worker_key, "get_backlog", {
        "project_id": end, "agent_id": chain.worker,
    })
    assert code == "unauthorized", text
    assert "outside" in text


def test_a_dependency_from_our_item_onto_theirs_and_nothing_else(client, auth):
    w = world(client, auth, source="Edge Source", target="Edge Target")
    ours = _ok(client, w.worker_key, "create_item", {
        "title": "Ours", "kind": "feature", "agent_id": w.worker,
    })
    filed = _file(client, w, title="Theirs filed", kind="chore")
    assert filed["filed_from"]["waiting_item_id"] is None

    linked = _ok(client, w.worker_key, "link_items", {
        "a": ours["id"], "b": filed["id"], "type": "dependency", "agent_id": w.worker,
    })
    assert linked["type"] == "dependency"
    assert linked["a"] == ours["id"]
    assert linked["b"] == filed["id"]
    again = _ok(client, w.worker_key, "get_item_details", {
        "id": filed["id"], "agent_id": w.worker,
    })
    assert again["filed_from"]["waiting_item_id"] == ours["id"]

    theirs = client.post("/api/items", json={
        "title": "Ordinary in B", "project_id": w.target, "kind": "feature",
    }, headers=auth).json()
    other = _ok(client, w.worker_key, "link_items", {
        "a": ours["id"], "b": theirs["id"], "type": "dependency", "agent_id": w.worker,
    })
    assert other["b"] == theirs["id"]

    code, text = _err(client, w.worker_key, "link_items", {
        "a": ours["id"], "b": theirs["id"], "type": "semantic", "agent_id": w.worker,
    })
    assert code == "unauthorized", text
    assert "a link allows a dependency from your own item" in text

    code, text = _err(client, w.worker_key, "link_items", {
        "a": theirs["id"], "b": ours["id"], "type": "dependency", "agent_id": w.worker,
    })
    assert code == "unauthorized", text
    assert "write scope" in text


def test_filing_does_not_recheck_write_membership_of_the_target(client, auth):
    w = world(client, auth, source="Member Source", target="Member Target")
    me = client.get("/api/auth/me", headers=auth).json()["id"]
    s = SessionLocal()
    try:
        row = s.scalars(select(Membership).where(
            Membership.user_id == me, Membership.project_id == w.target,
        )).one()
        s.delete(row)
        s.commit()
    finally:
        s.close()
    filed = _file(client, w, **_fix("Still files", "backend/app/models/__init__.py"))
    assert filed["project_id"] == w.target
    assert filed["line_id"] == w.line_id
    assert filed["filed_from"]["project_id"] == w.source


def test_waiting_item_id_is_only_an_item_of_the_linking_project(client, auth):
    w = world(client, auth, source="Wait Source", target="Wait Target")
    theirs = client.post("/api/items", json={
        "title": "Not ours", "project_id": w.target, "kind": "feature",
    }, headers=auth).json()
    code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker, "waiting_item_id": theirs["id"],
        **_fix("Wrong waiter", "web/src/features/tracker/ItemDetailPanel.tsx"),
    })
    assert code == "validation", text
    assert f"{theirs['id']} is not an item of the linking project {w.source}" in text

    code, text = _err(client, w.worker_key, "create_item", {
        "title": "At home", "kind": "feature", "agent_id": w.worker,
        "waiting_item_id": theirs["id"],
    })
    assert code == "validation", text
    assert "waiting_item_id is only for an item filed through a project link" in text
