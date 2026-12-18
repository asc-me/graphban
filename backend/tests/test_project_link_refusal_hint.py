"""A scope refusal a project link would have admitted names the link (GRPH-2657).

`through_link` keeps a missing link and a project the key was never aimed at as one
sentence, so a refusal does not reveal which projects exist. The hint naming
`create_project_link` is added only when the key's owner already has write
membership on the target, which reveals nothing new. Everyone else, and any tool a
link would not allow, keeps today's refusal.
"""
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Membership

from tests.test_project_link_reach import _err, _fix, _mcp, _ok, world


def _hint(client, key, name, args):
    res = _mcp(client, key, name, args)
    assert res.get("isError") is True, res
    err = res["structuredContent"]["error"]
    return err["code"], err["message"], err.get("hint")


def _drop_membership(client, auth, project_id):
    me = client.get("/api/auth/me", headers=auth).json()["id"]
    s = SessionLocal()
    try:
        row = s.scalars(select(Membership).where(
            Membership.user_id == me, Membership.project_id == project_id,
        )).one()
        s.delete(row)
        s.commit()
    finally:
        s.close()


def test_create_item_without_a_link_names_create_project_link_to_a_member(client, auth):
    w = world(client, auth, link=False, source="Hint Source", target="Hint Target")
    code, message, hint = _hint(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("No road yet", "backend/app/security/authz.py"),
    })
    assert code == "unauthorized"
    assert message == (f"project {w.target!r} is outside this key's write scope "
                       f"(in scope: {w.source})")
    assert hint is not None
    assert "create_project_link" in hint
    assert f"{w.source} → {w.target}" in hint
    assert "planner-only" in hint


def test_linked_read_and_dependency_without_a_link_carry_the_hint(client, auth):
    w = world(client, auth, link=False, source="Read Source", target="Read Target")
    code, _message, hint = _hint(client, w.worker_key, "get_backlog", {
        "project_id": w.target, "agent_id": w.worker,
    })
    assert code == "unauthorized"
    assert hint and "create_project_link" in hint

    ours = _ok(client, w.worker_key, "create_item", {
        "title": "Ours", "kind": "feature", "agent_id": w.worker,
    })
    theirs = client.post("/api/items", json={
        "title": "Theirs", "project_id": w.target, "kind": "feature",
    }, headers=auth).json()
    code, _message, hint = _hint(client, w.worker_key, "get_item_details", {
        "id": theirs["id"], "agent_id": w.worker,
    })
    assert code == "unauthorized"
    assert hint and "create_project_link" in hint

    code, _message, hint = _hint(client, w.worker_key, "link_items", {
        "a": ours["id"], "b": theirs["id"], "type": "dependency", "agent_id": w.worker,
    })
    assert code == "unauthorized"
    assert hint and "create_project_link" in hint

    # A semantic link is not one a project link would allow: no hint names it.
    _code, _message, hint = _hint(client, w.worker_key, "link_items", {
        "a": ours["id"], "b": theirs["id"], "type": "semantic", "agent_id": w.worker,
    })
    assert not hint or "create_project_link" not in hint


def test_a_non_member_keeps_todays_sentence_and_no_hint_names_the_target(client, auth):
    w = world(client, auth, link=False, source="Stranger Source", target="Stranger Target")
    _drop_membership(client, auth, w.target)
    code, message, hint = _hint(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("No road", "backend/app/services/project_links.py"),
    })
    assert code == "unauthorized"
    assert message == (f"project {w.target!r} is outside this key's write scope "
                       f"(in scope: {w.source})")
    assert hint is None or w.target not in hint
    _code, _message, hint = _hint(client, w.worker_key, "get_backlog", {
        "project_id": w.target, "agent_id": w.worker,
    })
    assert hint is None or w.target not in hint


def test_a_tool_no_link_allows_keeps_todays_refusal(client, auth):
    w = world(client, auth, link=False, source="Prd Source", target="Prd Target")
    planner_code, text = _err(client, w.planner_key, "update_prd", {
        "project_id": w.target, "prd_id": "PRD-1", "title": "x", "agent_id": w.planner,
    })
    assert planner_code == "unauthorized", text
    assert f"project {w.target!r} is outside this key's write scope" in text
    assert "create_project_link" not in text


def test_an_existing_link_is_not_hinted(client, auth):
    w = world(client, auth, source="Live Source", target="Live Target")
    filed = _ok(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("Files fine", "backend/app/mcp_server.py"),
    })
    assert filed["project_id"] == w.target
