"""A key uses a project link only while its owner still has access to the home project."""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import ApiKey, Membership, Organization, OrgMembership, Project, User
from app.security import authz
from app.security.authz import Refused
from tests.test_project_link_reach import _err, _file, _fix, _ok, world


def _set_access(project_id, access):
    s = SessionLocal()
    try:
        rows = s.scalars(select(Membership).where(Membership.project_id == project_id)).all()
        for row in rows:
            if access is None:
                s.delete(row)
            else:
                row.access = access
        s.commit()
    finally:
        s.close()


def test_a_member_keeps_reach_through_the_link(client, auth):
    w = world(client, auth, source="Home Ok", target="Home Ok Target")
    filed = _file(client, w, **_fix("Still a member", "backend/app/a.py"))
    assert filed
    _ok(client, w.worker_key, "search_items", {"project_id": w.target, "agent_id": w.worker})


def test_removing_the_person_from_home_refuses_reads_and_writes(client, auth):
    w = world(client, auth, source="Home Gone", target="Home Gone Target")
    db = SessionLocal()
    try:
        key = db.get(ApiKey, w.worker_key_id)
        assert authz.through_link(db, key, "search_items", w.target) == "read"
        assert authz.through_link(db, key, "create_item", w.target) == "file"
        _set_access(w.source, None)
        for tool in ("search_items", "get_item_details", "create_item", "update_item"):
            with pytest.raises(Refused) as exc:
                authz.through_link(db, key, tool, w.target)
            assert exc.value.status_code == 403
    finally:
        db.close()


def test_read_only_access_reads_but_cannot_file(client, auth):
    w = world(client, auth, source="Home Read", target="Home Read Target")
    _set_access(w.source, "read")
    _ok(client, w.worker_key, "search_items", {"project_id": w.target, "agent_id": w.worker})
    _code, text = _err(client, w.worker_key, "create_item", {
        "project_id": w.target, "agent_id": w.worker,
        **_fix("Read only", "backend/app/d.py")})
    assert "no longer has write access" in text


def _mint(client, auth, project_id, **body):
    r = client.post(
        "/api/api-keys",
        json={"name": "home-access", "project_id": project_id,
              "tool_tiers": ["misc"], **body},
        headers=auth,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _attach_org(project_id, org_id="org_home"):
    s = SessionLocal()
    try:
        s.add(Organization(id=org_id, name="Home Org"))
        s.flush()
        project = s.get(Project, project_id)
        project.org_id = org_id
        user = s.scalars(select(User).where(User.email == "alex@ascme-labs.com")).one()
        s.add(OrgMembership(org_id=org_id, user_id=user.id, role="owner"))
        s.commit()
        return user.id
    finally:
        s.close()


def test_a_session_key_loses_link_reach_when_the_person_leaves_home(client, auth):
    w = world(client, auth, source="Home Session", target="Home Session Target")
    minted = _mint(client, auth, w.source, origin="gban_setup")
    db = SessionLocal()
    try:
        key = db.get(ApiKey, minted["id"])
        assert key.owner_kind == "session"
        assert authz.through_link(db, key, "search_items", w.target) == "read"
        assert authz.through_link(db, key, "create_item", w.target) == "file"
        _set_access(w.source, None)
        for tool in ("search_items", "create_item"):
            with pytest.raises(Refused) as exc:
                authz.through_link(db, key, tool, w.target)
            assert exc.value.status_code == 403
    finally:
        db.close()
    _ok(client, minted["plaintext"], "get_context", {})


def test_an_org_key_keeps_link_reach_after_the_minter_leaves_home(client, auth):
    w = world(client, auth, source="Home Org Keep", target="Home Org Keep Target")
    _attach_org(w.source, "org_keep")
    minted = _mint(client, auth, w.source, origin="web", owner="org")
    db = SessionLocal()
    try:
        key = db.get(ApiKey, minted["id"])
        assert key.owner_kind == "org" and key.owner_id == "org_keep"
        _set_access(w.source, None)
        assert authz.through_link(db, key, "search_items", w.target) == "read"
        assert authz.through_link(db, key, "create_item", w.target) == "file"
    finally:
        db.close()


def test_an_org_key_loses_link_reach_when_the_org_no_longer_holds_home(client, auth):
    w = world(client, auth, source="Home Org Gone", target="Home Org Gone Target")
    _attach_org(w.source, "org_gone")
    minted = _mint(client, auth, w.source, origin="web", owner="org")
    db = SessionLocal()
    try:
        key = db.get(ApiKey, minted["id"])
        assert key.owner_kind == "org"
        assert authz.through_link(db, key, "search_items", w.target) == "read"
        home = db.get(Project, w.source)
        home.org_id = None
        db.commit()
        db.refresh(key)
        for tool in ("search_items", "create_item"):
            with pytest.raises(Refused) as exc:
                authz.through_link(db, key, tool, w.target)
            assert exc.value.status_code == 403
            assert "organization no longer holds" in str(exc.value)
    finally:
        db.close()
