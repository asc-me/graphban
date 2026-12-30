"""A key uses a project link only while its person still has access to the home project."""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import ApiKey, Membership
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
