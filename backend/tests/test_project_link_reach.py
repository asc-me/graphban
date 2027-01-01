"""What a live project link allows a key scoped to the source to do in the target
(GRPH-2577, GRPH-2578, GRPH-P130).

Filing does not re-check write membership of the target. Claim, review, sign-off,
a status change and a PRD edit stay refused. Until the linked project claims an
item this project filed, it may edit that item's description, acceptance and
touchpoints and withdraw it. After the claim, only a note. An item it did not
file stays refused. A missing link and a removed link keep today's scope sentence
on update_item.
"""
import json
from dataclasses import dataclass

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Event, Item, Link, Membership, Prd, ProjectLink
from app.services import items as items_svc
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


def legacy_link(src, dst):
    """Make the link the kind that existed before the action lists: the linked side opens
    only fixes and edits what it opened (`back_fixes_only`, GRPH-3664)."""
    from app.db import SessionLocal
    from app.models import ProjectLink
    from app.services import link_actions

    db = SessionLocal()
    try:
        row = db.scalar(select(ProjectLink).where(
            ProjectLink.from_project_id == src, ProjectLink.to_project_id == dst))
        row.back_fixes_only = True
        row.back_actions = list(link_actions.LEGACY_BACK_ACTIONS)
        db.commit()
    finally:
        db.close()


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
        legacy_link(src, dst)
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


def _row(client, auth, item_id):
    r = client.get(f"/api/items/{item_id}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _refuses_update(text, source, target):
    assert f"a link from {source} to {target} does not allow update_item" in text


BLOCKER = "withdrawn by the linking project before the linked project claimed it"
TAKEN_BACK = "withdrawn before the linked project claimed it"


def _target_worker(client, auth, w):
    key, _key_id = _key(client, auth, w.target)
    return key, _register(client, key, "worker")


def test_until_claim_the_linking_project_edits_text_and_not_status(client, auth):
    w = world(client, auth, source="Edit Source", target="Edit Target")
    filed = _file(client, w, **_fix("Editable", "backend/app/security/authz.py"))
    acceptance = (
        "Hold the gate.\n## Acceptance\n- the teal gate holds\n- the amber clause holds\n"
    )
    edited = _ok(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker, "description": acceptance,
        "touchpoints": ["backend/app/services/rules.py"],
    })
    assert edited["status"] == "backlog"
    assert "backend/app/services/rules.py" in edited["touchpoints"]
    assert "backend/app/security/authz.py" in edited["touchpoints"]
    assert "withdrawn" not in edited["filed_from"]

    _ok(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker,
        "touchpoints_remove": ["backend/app/security/authz.py"],
    })
    detail = _ok(client, w.worker_key, "get_item_details", {
        "id": filed["id"], "agent_id": w.worker,
    })
    assert "the amber clause holds" in detail["description"]
    assert detail["status"] == "backlog"
    assert detail["touchpoints"] == ["backend/app/services/rules.py"]
    assert detail["blocker"] == ""

    other_key, _other_id = _key(client, auth, w.source)
    other = _register(client, other_key, "worker")
    _ok(client, other_key, "update_item", {
        "id": filed["id"], "agent_id": other,
        "description": acceptance + "- and another agent on the linking project\n",
    })
    again = _row(client, auth, filed["id"])
    assert "another agent on the linking project" in again["description"]
    assert again["status"] == "backlog"

    for bad in (
        {"title": "Renamed through the link"},
        {"status": "next"},
        {"title": "Renamed too", "description": "must not land\n## Acceptance\n- no\n"},
    ):
        before = _row(client, auth, filed["id"])
        code, text = _err(client, w.worker_key, "update_item", {
            "id": filed["id"], "agent_id": w.worker, **bad,
        })
        assert code == "unauthorized", text
        _refuses_update(text, w.source, w.target)
        after = _row(client, auth, filed["id"])
        assert after["title"] == before["title"]
        assert after["status"] == before["status"] == "backlog"
        assert after["description"] == before["description"]
        assert "must not land" not in after["description"]

    _ok(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker, "withdraw": False,
    })
    code, text = _err(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker, "withdraw": "true",
    })
    assert code == "validation", text
    assert "withdraw must be a boolean" in text
    stayed = _row(client, auth, filed["id"])
    assert "link:withdrawn" not in stayed["tags"]
    assert stayed["blocker"] == ""
    assert stayed["filed_from"].get("withdrawn") is not True


def test_withdraw_before_claim_keeps_status_and_is_not_claimable(client, auth):
    w = world(client, auth, source="Withdraw Source", target="Withdraw Target")
    filed = _file(client, w, **_fix("Take back", "backend/app/services/items.py"))
    taken = _ok(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker, "withdraw": True,
        "description": "Hold the gate.\n## Acceptance\n- withdrawn with its text\n",
    })
    assert taken["status"] == "backlog"
    assert taken["filed_from"]["withdrawn"] is True
    assert taken["filed_from"]["project_id"] == w.source
    assert "link:withdrawn" in taken["tags"]
    stored = _stored_item(filed["id"])
    row = _row(client, auth, filed["id"])
    assert row["status"] == "backlog"
    assert row["blocker"] == BLOCKER
    assert row["filed_from"]["withdrawn"] is True
    assert any(
        e.get("kind") == "note" and "withdrawn through the link" in e.get("detail", "")
        for e in row["evidence"]
    )
    notes = [e for e in row["evidence"] if e.get("kind") == "note"]

    for project_id in (w.source, w.target):
        events = _events(project_id, "withdraw_through_link")
        assert len(events) == 1, events
        assert events[0]["target_id"] == stored
        assert events[0]["target_type"] == "item"
        assert events[0]["meta"]["from_project_id"] == w.source
        assert events[0]["meta"]["to_project_id"] == w.target

    _ok(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker, "withdraw": True,
    })
    for project_id in (w.source, w.target):
        assert len(_events(project_id, "withdraw_through_link")) == 1
    again = _row(client, auth, filed["id"])
    assert [e for e in again["evidence"] if e.get("kind") == "note"] == notes
    assert again["status"] == "backlog"

    still = _ok(client, w.worker_key, "get_item_details", {
        "id": filed["id"], "agent_id": w.worker,
    })
    assert "withdrawn with its text" in still["description"]
    assert still["status"] == "backlog"
    assert still["blocker"] == BLOCKER
    assert TAKEN_BACK not in still["description"]

    cleared = client.patch(f"/api/items/{filed['id']}", json={"blocker": ""}, headers=auth)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["blocker"] == ""
    assert "link:withdrawn" in cleared.json()["tags"]
    key, agent = _target_worker(client, auth, w)
    claim = _ok(client, key, "claim_next", {"project_id": w.target, "agent_id": agent})
    assert claim["claimed"] is False
    assert claim["item"] is None
    left = _row(client, auth, filed["id"])
    assert left["status"] == "backlog"
    assert left["claimed_by"] is None
    assert "link:withdrawn" in left["tags"]


def test_an_item_the_linking_project_did_not_file_stays_refused(client, auth):
    w = world(client, auth, source="Foreign Source", target="Foreign Target")
    theirs = client.post("/api/items", json={
        "title": "B's own", "project_id": w.target, "kind": "feature",
        "description": "Leave this text alone.\n",
    }, headers=auth).json()
    for args in (
        {"description": "rewritten through the link"},
        {"evidence": [{"kind": "note", "detail": "a note on someone else's item"}]},
    ):
        before = _row(client, auth, theirs["id"])
        code, text = _err(client, w.worker_key, "update_item", {
            "id": theirs["id"], "agent_id": w.worker, **args,
        })
        assert code == "unauthorized", text
        _refuses_update(text, w.source, w.target)
        after = _row(client, auth, theirs["id"])
        assert after["description"] == before["description"]
        assert after["evidence"] == before["evidence"]
        assert after["status"] == "backlog"


def test_after_claim_only_a_note_and_a_release_reopens_the_text(client, auth):
    w = world(client, auth, source="Claimed Source", target="Claimed Target")
    filed = _file(client, w, **_fix("Held", "backend/app/mcp_server.py"))
    key, agent = _target_worker(client, auth, w)
    claim = _ok(client, key, "claim_next", {"project_id": w.target, "agent_id": agent})
    assert claim["claimed"] is True, claim
    assert claim["item"]["id"] == filed["id"]
    assert claim["item"]["status"] == "in_progress"

    before = _row(client, auth, filed["id"])
    code, text = _err(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker,
        "description": "must not land after the claim\n## Acceptance\n- no\n",
    })
    assert code == "unauthorized", text
    _refuses_update(text, w.source, w.target)
    code, text = _err(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker, "withdraw": True,
    })
    assert code == "unauthorized", text
    _refuses_update(text, w.source, w.target)
    code, text = _err(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker,
        "evidence": [{"kind": "test", "detail": "a build receipt is the holder's"}],
    })
    assert code == "unauthorized", text
    _refuses_update(text, w.source, w.target)

    noted = _ok(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker,
        "evidence": [{"kind": "note", "detail": "still watching from the linking project"}],
    })
    assert any(
        e.get("kind") == "note" and e.get("detail") == "still watching from the linking project"
        for e in noted["evidence"]
    )
    after = _row(client, auth, filed["id"])
    assert after["description"] == before["description"]
    assert after["status"] == "in_progress"
    assert "link:withdrawn" not in after["tags"]
    assert not any(e.get("kind") == "test" for e in after["evidence"])
    assert _events(w.source, "withdraw_through_link") == []

    released = _ok(client, key, "release_item", {"id": filed["id"], "agent_id": agent})
    assert released["status"] == "next"
    assert not released["claimed_by"]
    reopened = (
        "Hold the gate.\n## Acceptance\n- the teal gate holds\n- open again after release\n"
    )
    _ok(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker, "description": reopened,
    })
    detail = _ok(client, w.worker_key, "get_item_details", {
        "id": filed["id"], "agent_id": w.worker,
    })
    assert "open again after release" in detail["description"]
    assert detail["status"] == "next"


def test_no_link_and_a_removed_link_keep_the_scope_sentence_on_update(client, auth):
    absent = world(client, auth, link=False, source="No Link Source", target="No Link Target")
    theirs = client.post("/api/items", json={
        "title": "Unlinked", "project_id": absent.target, "kind": "feature",
        "description": "Stay put.\n",
    }, headers=auth).json()
    code, text = _err(client, absent.worker_key, "update_item", {
        "id": theirs["id"], "agent_id": absent.worker, "description": "should not land",
    })
    assert code == "unauthorized", text
    assert "outside this key's project scope" in text
    assert "does not allow update_item" not in text
    assert _row(client, auth, theirs["id"])["description"] == "Stay put.\n"

    w = world(client, auth, source="Removed Update Source", target="Removed Update Target")
    filed = _file(client, w, **_fix("Then gone", "backend/tests/test_project_link_reach.py"))
    original = filed["description"] if "description" in filed else _row(client, auth, filed["id"])["description"]
    _ok(client, w.planner_key, "remove_project_link", {
        "to_project_id": w.target, "agent_id": w.planner,
    })
    code, text = _err(client, w.worker_key, "update_item", {
        "id": filed["id"], "agent_id": w.worker, "description": "should not land after removal",
    })
    assert code == "unauthorized", text
    assert "outside this key's project scope" in text
    assert "does not allow update_item" not in text
    assert "is gone" not in text
    assert _row(client, auth, filed["id"])["description"] == original


WITHDRAW_ONLY = (
    "withdraw only applies to an item this project filed in another project through a link"
)


def test_update_item_advertises_withdraw_as_a_boolean():
    """tools/list is the contract. A filing cannot be withdrawn from a paragraph
    the manifest does not carry. `delegate` already declares `withdraw` as a boolean."""
    from pathlib import Path

    from app.mcp_server import TOOLS

    props = next(t for t in TOOLS if t["name"] == "update_item")["inputSchema"]["properties"]
    assert props["withdraw"]["type"] == "boolean"
    docs = Path(__file__).resolve().parents[2].joinpath("docs/mcp.md").read_text().splitlines()
    row = next(line for line in docs if line.startswith("| `update_item` |"))
    assert "`withdraw`" in row.split("|")[2]


def test_withdraw_outside_a_link_is_refused_and_writes_nothing(client, auth):
    """A key in the item's own project, and a key with no project, used to get 200
    and a row that did not move. That is the absence `reach` refuses.

    Sabotage: drop the `elif args.get("withdraw") is True` refusal in the
    update_item handler. This returns isError false and the status lands.
    """
    w = world(client, auth, source="Home Withdraw", target="Other Withdraw")
    home = _ok(client, w.worker_key, "create_item", {
        "title": "Stays here", "kind": "feature", "agent_id": w.worker,
        "description": "Leave this text.\n## Acceptance\n- still here\n",
    })
    assert home["project_id"] == w.source
    before = _row(client, auth, home["id"])

    code, text = _err(client, w.worker_key, "update_item", {
        "id": home["id"], "agent_id": w.worker, "withdraw": True,
        "status": "next",
        "description": "must not land\n## Acceptance\n- no\n",
    })
    assert code == "validation", text
    assert WITHDRAW_ONLY in text
    after = _row(client, auth, home["id"])
    assert after["status"] == before["status"] == "backlog"
    assert after["description"] == before["description"]
    assert "must not land" not in after["description"]
    assert "link:withdrawn" not in (after.get("tags") or [])
    assert after.get("blocker") in (None, "")

    # false is not a withdrawal. A real edit sent beside it still lands.
    edited = _ok(client, w.worker_key, "update_item", {
        "id": home["id"], "agent_id": w.worker, "withdraw": False,
        "description": "Leave this text.\n## Acceptance\n- still here, edited\n",
    })
    assert edited["status"] == "backlog"
    edited_row = _row(client, auth, home["id"])
    assert "still here, edited" in edited_row["description"]

    bare = client.post(
        "/api/api-keys",
        json={"name": "everywhere", "scopes": ["read", "write"], "project_id": None},
        headers=auth,
    )
    assert bare.status_code == 201, bare.text
    code, text = _err(client, bare.json()["plaintext"], "update_item", {
        "id": home["id"], "withdraw": True, "title": "renamed by a key with no project",
    })
    assert code == "validation", text
    assert WITHDRAW_ONLY in text
    still = _row(client, auth, home["id"])
    assert still["title"] == before["title"]
    assert still["status"] == "backlog"
    assert "link:withdrawn" not in (still.get("tags") or [])
    assert "still here, edited" in still["description"]


# ---- a fix files in either direction (GRPH-2806) -----------------------------
# A link from A (source) to B (target) also lets B file a fix on A, read back,
# edit, note and withdraw that fix until A claims it. Nothing else of A's.

REVERSE = "a project link lets either side file a fix"


def _back(client, auth, w, *, line=True):
    """A worker on the linked project (B), and A's maintenance line."""
    line_id = _line(client, auth, w.source) if line else None
    key, key_id = _key(client, auth, w.target)
    return key, key_id, _register(client, key, "worker"), line_id


def test_the_linked_project_files_a_fix_back_on_the_linking_project(client, auth):
    w = world(client, auth, source="Back Source", target="Back Target")
    key, key_id, agent, line_id = _back(client, auth, w)
    filed = _ok(client, key, "create_item", {
        "project_id": w.source, "agent_id": agent,
        **_fix("Found in the linker", "backend/app/security/authz.py"),
    })
    assert filed["project_id"] == w.source
    assert filed["kind"] == "fix"
    assert filed["line_id"] == line_id
    assert filed["filed_from"]["project_id"] == w.target
    assert filed["filed_from"]["agent_id"] == agent
    assert filed["filed_from"]["key_id"] == key_id
    for project_id in (w.source, w.target):
        rows = _events(project_id)
        assert len(rows) == 1, rows
        assert rows[0]["meta"]["from_project_id"] == w.target
        assert rows[0]["meta"]["to_project_id"] == w.source

    # A bug tag with no kind is a fix too.
    tagged = _ok(client, key, "create_item", {
        "project_id": w.source, "agent_id": agent, "title": "Tagged bug",
        "tags": ["bug"],
        "description": "Hold the gate.\n## Acceptance\n- the bug is fixed\n",
        "touchpoints": ["backend/app/services/rules.py"],
    })
    assert tagged["kind"] == "fix"
    assert tagged["project_id"] == w.source


def test_the_linked_project_reads_edits_notes_and_withdraws_its_fix(client, auth):
    w = world(client, auth, source="Back Edit Source", target="Back Edit Target")
    key, _key_id, agent, _line_id = _back(client, auth, w)
    filed = _ok(client, key, "create_item", {
        "project_id": w.source, "agent_id": agent,
        **_fix("Editable back", "backend/app/services/items.py"),
    })
    detail = _ok(client, key, "get_item_details", {"id": filed["id"], "agent_id": agent})
    assert detail["project_id"] == w.source
    assert "brief" not in detail

    edited = _ok(client, key, "update_item", {
        "id": filed["id"], "agent_id": agent,
        "description": "Hold the gate.\n## Acceptance\n- edited from the linked side\n",
    })
    assert edited["status"] == "backlog"
    _ok(client, key, "update_item", {
        "id": filed["id"], "agent_id": agent,
        "evidence": [{"kind": "note", "detail": "a note from the linked side"}],
    })
    row = _row(client, auth, filed["id"])
    assert "edited from the linked side" in row["description"]
    assert any(e.get("detail") == "a note from the linked side" for e in row["evidence"])

    code, text = _err(client, key, "update_item", {
        "id": filed["id"], "agent_id": agent, "status": "next",
    })
    assert code == "unauthorized", text
    assert _row(client, auth, filed["id"])["status"] == "backlog"

    taken = _ok(client, key, "update_item", {
        "id": filed["id"], "agent_id": agent, "withdraw": True,
    })
    assert taken["filed_from"]["withdrawn"] is True
    assert _row(client, auth, filed["id"])["blocker"] == BLOCKER

    # After A claims a second fix, the linked side only adds notes.
    second = _ok(client, key, "create_item", {
        "project_id": w.source, "agent_id": agent,
        **_fix("Claimed back", "backend/app/services/project_links.py"),
    })
    client.patch(f"/api/items/{second['id']}", json={"status": "next"}, headers=auth)
    claim = _ok(client, w.worker_key, "claim_next", {
        "project_id": w.source, "agent_id": w.worker,
    })
    assert claim["claimed"] is True and claim["item"]["id"] == second["id"], claim
    code, text = _err(client, key, "update_item", {
        "id": second["id"], "agent_id": agent,
        "description": "must not land\n## Acceptance\n- no\n",
    })
    assert code == "unauthorized", text
    assert "must not land" not in _row(client, auth, second["id"])["description"]
    # The read back and a note are not bounded by the claim.
    held = _ok(client, key, "get_item_details", {"id": second["id"], "agent_id": agent})
    assert held["status"] == "in_progress"
    assert "brief" not in held
    _ok(client, key, "update_item", {
        "id": second["id"], "agent_id": agent,
        "evidence": [{"kind": "note", "detail": "a note after the claim"}],
    })
    assert any(e.get("detail") == "a note after the claim"
               for e in _row(client, auth, second["id"])["evidence"])


def test_the_linked_project_files_only_a_fix_and_reads_nothing_else(client, auth):
    w = world(client, auth, source="Back Only Source", target="Back Only Target")
    key, _key_id, agent, _line_id = _back(client, auth, w)
    for kind in ("feature", "chore"):
        code, text = _err(client, key, "create_item", {
            "project_id": w.source, "agent_id": agent,
            "title": f"A {kind} back", "kind": kind,
        })
        assert code == "unauthorized", text
        assert "project_links.reach" in text
        assert "file only a fix" in text
        assert REVERSE in text

    theirs = _ok(client, w.worker_key, "create_item", {
        "title": "A's own", "kind": "feature", "agent_id": w.worker,
    })
    code, text = _err(client, key, "get_item_details", {"id": theirs["id"], "agent_id": agent})
    assert code == "unauthorized", text
    assert "read_tickets" in text and "is off" in text  # the stored list says so (GRPH-3665)
    code, text = _err(client, key, "update_item", {
        "id": theirs["id"], "agent_id": agent,
        "evidence": [{"kind": "note", "detail": "not ours"}],
    })
    assert code == "unauthorized", text
    for tool in ("search_items", "get_backlog"):
        code, text = _err(client, key, tool, {"project_id": w.source, "agent_id": agent})
        assert code == "unauthorized", text
        assert "read_tickets" in text
    prd_id = _prd(client, auth, w.source)
    code, text = _err(client, key, "get_prd", {"prd_id": prd_id, "agent_id": agent})
    assert code == "unauthorized", text


def test_no_link_or_a_removed_link_refuses_the_fix_back(client, auth):
    absent = world(client, auth, link=False, source="Back None Source",
                   target="Back None Target")
    key, _key_id, agent, _line_id = _back(client, auth, absent)
    code, text = _err(client, key, "create_item", {
        "project_id": absent.source, "agent_id": agent,
        **_fix("No link", "backend/app/security/authz.py"),
    })
    assert code == "unauthorized", text
    assert "outside this key's write scope" in text

    w = world(client, auth, source="Back Gone Source", target="Back Gone Target")
    key, _key_id, agent, _line_id = _back(client, auth, w)
    _ok(client, w.planner_key, "remove_project_link", {
        "to_project_id": w.target, "agent_id": w.planner,
    })
    code, text = _err(client, key, "create_item", {
        "project_id": w.source, "agent_id": agent,
        **_fix("After removal back", "backend/app/security/authz.py"),
    })
    assert code == "unauthorized", text
    assert f"the link from {w.source} to {w.target} is gone" in text


def test_the_reach_hint_says_a_fix_files_in_either_direction(client, auth):
    w = world(client, auth, source="Hint Source", target="Hint Target")
    code, text = _err(client, w.worker_key, "claim_next", {
        "project_id": w.target, "agent_id": w.worker,
    })
    assert code == "unauthorized", text
    assert "A fix can be filed in either direction" in text


def _placement(rendered):
    """(kind, rendered line, rendered prd) as stored: the REST item carries no `line_id`."""
    with SessionLocal() as s:
        item = s.get(Item, keys.resolve_item(s, rendered))
        out = items_svc.item_dict(item)
        return out["kind"], out["line_id"], out["prd_id"]


def test_a_linked_chore_on_the_line_takes_updates(client, auth):
    """GRPH-3359. The update path held a linked chore to the ordinary create rule."""
    w = world(client, auth, source="Chore Edit Source", target="Chore Edit Target")
    filed = _file(client, w, title="Sweep the gate", kind="chore")
    gate = client.post("/api/items", json={
        "title": "The gate", "project_id": w.target, "kind": "feature",
    }, headers=auth).json()
    for change in (
        {"evidence": [{"kind": "note", "detail": "looked at it"}]},
        {"status": "blocked", "blocker": f"waiting on {gate['id']}"},
        {"status": "next", "blocker": ""},
        {"line_id": w.line_id},
    ):
        out = client.patch(f"/api/items/{filed['id']}", json=change, headers=auth)
        assert out.status_code == 200, (change, out.text)
        assert _placement(filed["id"]) == ("chore", w.line_id, None), change
    row = _row(client, auth, filed["id"])
    assert any(e.get("detail") == "looked at it" for e in row["evidence"])

    prd_id = _prd(client, auth, w.target)
    moved = client.patch(f"/api/items/{filed['id']}",
                         json={"line_id": "", "prd_id": prd_id}, headers=auth)
    assert moved.status_code == 200, moved.text
    assert _placement(filed["id"]) == ("chore", None, prd_id)


def test_a_chore_or_feature_still_cannot_be_moved_onto_a_line(client, auth):
    w = world(client, auth, source="Chore Move Source", target="Chore Move Target")
    for kind in ("chore", "feature"):
        plain = client.post("/api/items", json={
            "title": f"Ordinary {kind}", "project_id": w.target, "kind": kind,
        }, headers=auth).json()
        out = client.patch(f"/api/items/{plain['id']}", json={"line_id": w.line_id},
                           headers=auth)
        assert out.status_code != 200, out.text
        assert f"only a fix can carry line_id (kind is '{kind}')" in out.text

    # A linked chore does not turn into a feature that keeps the line.
    filed = _file(client, w, title="Sweep the gate", kind="chore")
    out = client.patch(f"/api/items/{filed['id']}", json={"kind": "feature"}, headers=auth)
    assert out.status_code != 200, out.text
    assert "only a fix can carry line_id (kind is 'feature')" in out.text

    # Nor does a fix on the line turn into a chore, filed through a link or not.
    linked_fix = _file(client, w, **_fix("Linked fix", "backend/app/services/items.py"))
    plain_fix = client.post("/api/items", json={
        "title": "Ordinary fix", "project_id": w.target, "kind": "fix",
        "line_id": w.line_id, "description": "Broke.\n\n## Acceptance\n- it holds\n",
        "touchpoints": ["backend/app/services/items.py"],
    }, headers=auth)
    assert plain_fix.status_code == 201, plain_fix.text
    for fix in (linked_fix, plain_fix.json()):
        out = client.patch(f"/api/items/{fix['id']}", json={"kind": "chore"}, headers=auth)
        assert out.status_code != 200, out.text
        assert "only a fix can carry line_id (kind is 'chore')" in out.text
