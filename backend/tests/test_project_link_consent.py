"""A link waits for the other project's owner (GRPH-P167, GRPH-3496)."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Event, Membership, ProjectLink, User
from app.security.jwt import create_access_token
from app.services import project_links as links_svc

pytestmark = pytest.mark.link_consent


def _project(client, auth, name):
    r = client.post("/api/projects", json={"name": name}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _key(client, auth, project_id):
    r = client.post("/api/api-keys", json={"name": "k", "project_id": project_id,
                                           "tool_tiers": ["misc"]}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["plaintext"]


def _mcp(client, key, name, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _person(project_id, role, access="write"):
    s = SessionLocal()
    try:
        uid = "usr_" + uuid.uuid4().hex[:8]
        s.add(User(id=uid, name=role, handle=uid, email=f"{uid}@x.test", password_hash="x"))
        s.flush()
        s.add(Membership(user_id=uid, project_id=project_id, role=role, access=access))
        s.commit()
        return {"Authorization": f"Bearer {create_access_token(uid)}"}, uid
    finally:
        s.close()


def _ask(client, key, source, target):
    return _mcp(client, key, "create_project_link", {"to_project_id": target})


def _world(client, auth, tag):
    source = _project(client, auth, f"{tag} src")
    target = _project(client, auth, f"{tag} dst")
    key = _key(client, auth, source)
    res = _ask(client, key, source, target)
    assert res.get("isError") is not True, res
    link = json.loads(res["content"][0]["text"])
    return source, target, key, link


def _row(link_id):
    s = SessionLocal()
    try:
        r = s.get(ProjectLink, link_id)
        s.expunge(r)
        return r
    finally:
        s.close()


def test_a_key_made_by_the_owner_gets_a_request_and_a_repeat_returns_it(client, auth):
    source, target, key, link = _world(client, auth, "req")
    assert link["consent"] == "requested"
    assert "waiting for the owner" in link["filing"]
    again = json.loads(_ask(client, key, source, target)["content"][0]["text"])
    assert again["id"] == link["id"]
    s = SessionLocal()
    try:
        assert len(s.scalars(select(ProjectLink)).all()) == 1
        acts = [e.action for e in s.scalars(select(Event).where(Event.target_id == link["id"]))]
    finally:
        s.close()
    assert acts.count("request_project_link") == 2  # one on each project


def test_a_signed_in_owner_of_the_linked_project_gets_a_live_link(client, auth):
    source = _project(client, auth, "own src")
    target = _project(client, auth, "own dst")
    r = client.post(f"/api/projects/{source}/links", json={"to_project_id": target},
                    headers=auth)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["consent"] == "live" and body["filing"] == "open"
    assert body["agreed_by_user_id"] and body["agreed_by_user_id"] == body["created_by_user_id"]


def test_a_request_gives_no_reach_for_a_read_a_filing_or_a_dependency(client, auth):
    source, target, key, link = _world(client, auth, "reach")
    wait = "waiting for the owner"
    for tool, args in (
        ("search_items", {"project_id": target}),
        ("create_item", {"project_id": target, "title": "t", "kind": "fix",
                         "description": "x\n## Acceptance\n- a\n", "touchpoints": ["a.py"]}),
    ):
        res = _mcp(client, key, tool, args)
        assert res.get("isError") is True, (tool, res)
        assert wait in res["content"][0]["text"], (tool, res)
    s = SessionLocal()
    try:
        assert links_svc.reaches(s, source) == []
        assert wait in links_svc.filing_block(s, source, target)
    finally:
        s.close()
    # a dependency onto an item in the target is refused too
    far = client.post("/api/items", json={"title": "far", "project_id": target}, headers=auth)
    near = client.post("/api/items", json={"title": "near", "project_id": source}, headers=auth)
    assert far.status_code == 201 and near.status_code == 201, (far.text, near.text)
    res = _mcp(client, key, "link_items", {"a": near.json()["id"], "b": far.json()["id"],
                                           "type": "dependency"})
    assert res.get("isError") is True, res
    # once an owner of each project accepts (GRPH-3740), the same read works
    owner, _ = _person(target, "owner")
    assert client.post(f"/api/project-links/{link['id']}/accept", headers=owner).status_code == 200
    res = _mcp(client, key, "search_items", {"project_id": target})
    assert res.get("isError") is True, res  # the asking project's owner has not agreed
    asker_owner, _ = _person(source, "owner")
    assert client.post(f"/api/project-links/{link['id']}/accept",
                       headers=asker_owner).status_code == 200
    res = _mcp(client, key, "search_items", {"project_id": target})
    assert res.get("isError") is not True, res


def test_only_a_signed_in_owner_of_the_linked_project_decides(client, auth):
    source, target, key, link = _world(client, auth, "decide")
    path = f"/api/project-links/{link['id']}/accept"
    admin, _ = _person(target, "admin")
    writer, _ = _person(target, "member", "write")
    asker_owner, _ = _person(source, "owner")
    stranger, _ = _person(_project(client, auth, "decide other"), "owner")
    for who in (admin, writer):
        assert client.post(path, headers=who).status_code == 403
    assert client.post(path, headers=stranger).status_code == 404
    # an API key made by the owner is not a signed-in person
    r = client.post(path, headers={"X-API-Key": key})
    assert r.status_code == 401
    assert _row(link["id"]).consent == "requested"
    # the owner of the asking project may answer too (GRPH-3740), and it stays a request
    # until the owner of the linked project has agreed as well
    assert client.post(path, headers=asker_owner).status_code == 200
    assert _row(link["id"]).consent == "requested"
    owner, owner_id = _person(target, "owner")
    ok = client.post(path, headers=owner)
    assert ok.status_code == 200 and ok.json()["consent"] == "live"
    assert ok.json()["decided_by_user_id"] == owner_id
    s = SessionLocal()
    try:
        evs = s.scalars(select(Event).where(Event.action == "accept_project_link")).all()
    finally:
        s.close()
    assert {e.project_id for e in evs} == {source, target}


def test_decline_blocks_for_seven_days_then_a_request_can_be_made_again(client, auth):
    source, target, key, link = _world(client, auth, "dec")
    owner, _ = _person(target, "owner")
    r = client.post(f"/api/project-links/{link['id']}/decline", headers=owner)
    assert r.status_code == 200 and r.json()["consent"] == "declined"
    res = _ask(client, key, source, target)
    assert res.get("isError") is True and "declined" in res["content"][0]["text"]
    s = SessionLocal()
    try:
        row = s.get(ProjectLink, link["id"])
        row.decided_at = datetime.now(timezone.utc) - timedelta(days=8)
        s.commit()
    finally:
        s.close()
    again = json.loads(_ask(client, key, source, target)["content"][0]["text"])
    assert again["id"] == link["id"] and again["consent"] == "requested"


def test_decline_then_remove_then_ask_is_refused_before_seven_days(client, auth):
    source, target, key, link = _world(client, auth, "skip")
    owner, _ = _person(target, "owner")
    r = client.post(f"/api/project-links/{link['id']}/decline", headers=owner)
    assert r.status_code == 200 and r.json()["consent"] == "declined"
    gone = _mcp(client, key, "remove_project_link", {"to_project_id": target})
    assert gone.get("isError") is not True, gone
    res = _ask(client, key, source, target)
    assert res.get("isError") is True and "declined" in res["content"][0]["text"]
    assert _row(link["id"]).consent == "declined"
    assert _row(link["id"]).removed_at is not None
    s = SessionLocal()
    try:
        row = s.get(ProjectLink, link["id"])
        row.decided_at = datetime.now(timezone.utc) - timedelta(days=8)
        s.commit()
    finally:
        s.close()
    again = json.loads(_ask(client, key, source, target)["content"][0]["text"])
    assert again["id"] == link["id"] and again["consent"] == "requested"
    assert again["removed_at"] is None


def test_opening_a_removed_link_makes_a_request(client, auth):
    source = _project(client, auth, "rm src")
    target = _project(client, auth, "rm dst")
    link = client.post(f"/api/projects/{source}/links", json={"to_project_id": target},
                       headers=auth).json()
    assert link["consent"] == "live"
    assert client.delete(f"/api/projects/{source}/links/{link['id']}",
                         headers=auth).status_code == 200
    key = _key(client, auth, source)
    again = json.loads(_ask(client, key, source, target)["content"][0]["text"])
    assert again["id"] == link["id"] and again["consent"] == "requested"
    assert again["agreed_by_user_id"] is None


def test_a_link_from_before_consent_stays_live_with_no_agreement(client, auth):
    source = _project(client, auth, "old src")
    target = _project(client, auth, "old dst")
    s = SessionLocal()
    try:
        s.add(ProjectLink(id="pjl_old", from_project_id=source, to_project_id=target,
                          created_by_user_id="u", rule_spec_ids=[], contract_spec_ids=[]))
        s.commit()
        assert links_svc.reaches(s, source) == [target]
        assert links_svc.as_dict(s.get(ProjectLink, "pjl_old"))["agreed_by_user_id"] is None
    finally:
        s.close()


def test_a_link_from_before_owners_were_asked_is_marked_and_its_owner_can_accept(client, auth):
    source = _project(client, auth, "mark src")
    target = _project(client, auth, "mark dst")
    s = SessionLocal()
    try:
        s.add(ProjectLink(id="pjl_mark", from_project_id=source, to_project_id=target,
                          created_by_user_id="u", rule_spec_ids=[], contract_spec_ids=[]))
        s.commit()
        assert links_svc.as_dict(s.get(ProjectLink, "pjl_mark"))["made_before_owners_asked"] is True
        assert links_svc.reaches(s, source) == [target]
    finally:
        s.close()
    owner, owner_id = _person(target, "owner")
    # a legacy link cannot be declined, only accepted or removed
    assert client.post("/api/project-links/pjl_mark/decline", headers=owner).status_code == 409
    ok = client.post("/api/project-links/pjl_mark/accept", headers=owner)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["consent"] == "live" and body["made_before_owners_asked"] is False
    assert body["agreed_by_user_id"] == owner_id


def test_a_link_across_two_organizations_is_refused_in_hosted_mode(client, auth, monkeypatch):
    from app.config import settings
    from app.models import Organization, Project

    s = SessionLocal()
    try:
        for oid in ("org_a", "org_b"):
            s.add(Organization(id=oid, name=oid))
        s.flush()
        a = Project(id="pjx_a", name="A", tag="PJXA", org_id="org_a")
        b = Project(id="pjx_b", name="B", tag="PJXB", org_id="org_b")
        c = Project(id="pjx_c", name="C", tag="PJXC", org_id="org_a")
        s.add_all([a, b, c])
        s.commit()
        monkeypatch.setattr(settings, "hosted_mode", True)
        with pytest.raises(Exception, match="different organizations"):
            links_svc.create(s, from_project_id="pjx_a", to_project_id="pjx_b", user_id="u")
        link, made = links_svc.create(s, from_project_id="pjx_a", to_project_id="pjx_c",
                                      user_id="u")
        assert made
        monkeypatch.setattr(settings, "hosted_mode", False)
        _, made = links_svc.create(s, from_project_id="pjx_a", to_project_id="pjx_b", user_id="u")
        assert made
    finally:
        s.close()


def test_the_consent_migration_keeps_an_old_link_live_and_marks_it(client, auth):
    """Take the columns away with 0362's own downgrade, write a link the old way (no consent
    columns), run 0362's upgrade, and read it back: live, no agreement, marked."""
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    from app.db import engine
    from app.migrate import _BACKEND_ROOT

    source = _project(client, auth, "mig src")
    target = _project(client, auth, "mig dst")
    path = next((_BACKEND_ROOT / "alembic" / "versions").glob("0362_*.py"))
    spec = importlib.util.spec_from_file_location("rev0362", path)
    rev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rev)
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            rev.downgrade()
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO project_links (id, from_project_id, to_project_id, "
                "created_by_user_id, created_at, rule_spec_ids, contract_spec_ids) VALUES "
                "('pjl_mig', :a, :b, 'u', CURRENT_TIMESTAMP, '[]', '[]')"),
                {"a": source, "b": target})
    finally:
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                rev.upgrade()
    s = SessionLocal()
    try:
        link = s.get(ProjectLink, "pjl_mig")
        assert link.consent == "live" and link.agreed_at is None
        assert links_svc.as_dict(link)["made_before_owners_asked"] is True
        assert links_svc.reaches(s, source) == [target]
    finally:
        s.close()
