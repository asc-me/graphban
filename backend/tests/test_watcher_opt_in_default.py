"""Standing-watcher opt-in defaults on, from an org default projects inherit (GRPH-2726).

An approved PRD used to sit unbuilt until a person found a per-project toggle. Now the org
default is on, every project inherits it until it sets its own override, a person's choice on a
PRD still wins, and nothing already approved changes when this ships."""
from __future__ import annotations

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from sqlalchemy import select

from app.config import settings
from app.models import Event, Membership, Organization, OrgMembership, Project, User
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

BODY = "## Goal\n\nWork moves while away.\n\n## Build\n\nThe build.\n"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def hosted(monkeypatch):
    monkeypatch.setattr(settings, "hosted_mode", True)


def _me(db) -> User:
    return db.scalars(select(User).where(User.email == "alex@ascme-labs.com")).one()


def _org(db, owner_id: str, org_id: str = "org_w") -> str:
    db.add(Organization(id=org_id, name="Watch Co"))
    db.flush()
    db.add(OrgMembership(org_id=org_id, user_id=owner_id, role="owner", handle=owner_id))
    db.commit()
    return org_id


def _project(client, auth, db, org_id: str | None, name: str = "Away") -> str:
    pid = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    if org_id is not None:
        db.get(Project, pid).org_id = org_id
        db.commit()
    return pid


def _prd(client, auth, project_id):
    r = client.post("/api/prds", json={"title": "P", "project_id": project_id, "body": BODY},
                    headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _project_view(client, auth, project_id) -> dict:
    return next(p for p in client.get("/api/projects", headers=auth).json()
                if p["id"] == project_id)


def _override(client, hdr, project_id, on):
    return client.put(f"/api/projects/{project_id}/watcher-opt-in-on-approval",
                      json={"on": on}, headers=hdr)


def _org_default(client, hdr, org_id, on):
    return client.put(f"/api/orgs/{org_id}/watcher-opt-in-on-approval", json={"on": on},
                      headers=hdr)


def _login(client, db, uid, *, project_id=None, role=None, org_id=None, org_role=None):
    from app.security.passwords import hash_password

    db.add(User(id=uid, name=uid, handle=uid, email=f"{uid}@example.com", initials="X",
                password_hash=hash_password("graphban")))
    db.flush()
    if project_id:
        db.add(Membership(user_id=uid, project_id=project_id, role=role, access="write"))
    if org_id:
        db.add(OrgMembership(org_id=org_id, user_id=uid, role=org_role, handle=uid))
    db.commit()
    t = client.post("/api/auth/login", json={
        "email": f"{uid}@example.com", "password": "graphban"}).json()["access_token"]
    return {"Authorization": f"Bearer {t}"}


def _got(client, auth, prd_id):
    return client.get(f"/api/prds/{prd_id}", headers=auth).json()


def test_a_new_org_and_project_resolve_on_and_an_approved_prd_is_opted_in(client, auth, db):
    org_id = _org(db, _me(db).id)
    assert db.get(Organization, org_id).watcher_opt_in_on_approval is True
    pid = _project(client, auth, db, org_id)
    view = _project_view(client, auth, pid)
    assert view["watcher_opt_in_on_approval"] is None
    assert (view["watcher_opt_in_resolved"], view["watcher_opt_in_on_approval_source"]) == \
        (True, "org")

    prd = _prd(client, auth, pid)
    approve_id(prd)
    got = _got(client, auth, prd)
    assert got["status"] == "approved"
    assert (got["watcher_opt_in"], got["watcher_opt_in_source"]) == (True, "org_setting")
    assert got["watcher_merge"] is False
    ev = db.scalars(select(Event).where(Event.action == "watcher_opt_in",
                                        Event.target_id == prd)).all()
    assert [e.meta["source"] for e in ev] == ["org_setting"]


def test_a_project_with_no_org_inherits_on(client, auth, db):
    pid = _project(client, auth, db, None)
    prd = _prd(client, auth, pid)
    approve_id(prd)
    assert _got(client, auth, prd)["watcher_opt_in"] is True


def test_org_off_turns_inheriting_projects_off_and_leaves_an_on_override_on(
        client, auth, db, hosted):
    org_id = _org(db, _me(db).id)
    inherits = _project(client, auth, db, org_id, "Inherits")
    own_on = _project(client, auth, db, org_id, "OwnOn")
    assert _override(client, auth, own_on, True).status_code == 200

    r = _org_default(client, auth, org_id, False)
    assert r.status_code == 200, r.text
    assert r.json() == {"on": False}
    assert client.get(f"/api/orgs/{org_id}/watcher-opt-in-on-approval",
                      headers=auth).json() == {"on": False}
    org_row = next(o for o in client.get("/api/orgs", headers=auth).json() if o["id"] == org_id)
    assert org_row["watcher_opt_in_on_approval"] is False

    v = _project_view(client, auth, inherits)
    assert (v["watcher_opt_in_resolved"], v["watcher_opt_in_on_approval_source"]) == (False, "org")
    v = _project_view(client, auth, own_on)
    assert (v["watcher_opt_in_resolved"], v["watcher_opt_in_on_approval_source"]) == \
        (True, "project")

    a, b = _prd(client, auth, inherits), _prd(client, auth, own_on)
    approve_id(a)
    approve_id(b)
    assert _got(client, auth, a)["watcher_opt_in"] is False
    got = _got(client, auth, b)
    assert (got["watcher_opt_in"], got["watcher_opt_in_source"]) == (True, "project_setting")


def test_an_org_member_cannot_change_the_org_default(client, auth, db, hosted):
    org_id = _org(db, _me(db).id)
    member = _login(client, db, "u_omem", org_id=org_id, org_role="member")
    assert _org_default(client, member, org_id, False).status_code == 403
    db.expire_all()
    assert db.get(Organization, org_id).watcher_opt_in_on_approval is True
    admin = _login(client, db, "u_oadm", org_id=org_id, org_role="admin")
    assert _org_default(client, admin, org_id, False).status_code == 200  # control


def test_a_project_admin_sets_on_off_and_back_to_inherit_and_a_member_is_refused(
        client, auth, db):
    org_id = _org(db, _me(db).id)
    pid = _project(client, auth, db, org_id)
    member = _login(client, db, "u_pmem", project_id=pid, role="member")
    for on in (True, False, None):
        r = _override(client, member, pid, on)
        assert r.status_code == 403, r.text
        assert r.json()["rule_id"] == "project.watcher_opt_in_on_approval_needs_admin"
    db.expire_all()
    assert db.get(Project, pid).watcher_opt_in_on_approval is None

    admin = _login(client, db, "u_padm", project_id=pid, role="admin")
    r = _override(client, admin, pid, False)
    assert r.status_code == 200
    assert (r.json()["watcher_opt_in_on_approval"], r.json()["watcher_opt_in_resolved"],
            r.json()["watcher_opt_in_on_approval_source"]) == (False, False, "project")
    r = _override(client, admin, pid, True)
    assert (r.json()["watcher_opt_in_resolved"], r.json()["watcher_opt_in_on_approval_source"]) \
        == (True, "project")
    r = _override(client, admin, pid, None)
    assert (r.json()["watcher_opt_in_on_approval"], r.json()["watcher_opt_in_resolved"],
            r.json()["watcher_opt_in_on_approval_source"]) == (None, True, "org")
    # An omitted `on` is refused rather than read as inherit.
    assert client.put(f"/api/projects/{pid}/watcher-opt-in-on-approval", json={},
                      headers=admin).status_code == 422
    vals = [e.meta["value"] for e in db.scalars(select(Event).where(
        Event.action == "watcher_opt_in_on_approval", Event.project_id == pid))]
    assert vals == [False, True, None]


def test_a_person_opt_out_survives_rebaseline_re_approval_under_a_default_on_org(
        client, auth, db):
    org_id = _org(db, _me(db).id)
    pid = _project(client, auth, db, org_id)
    prd = _prd(client, auth, pid)
    approve_id(prd)
    assert _got(client, auth, prd)["watcher_opt_in"] is True
    r = client.put(f"/api/prds/{prd}/watcher-opt-in", json={"opt_in": False}, headers=auth)
    assert r.status_code == 200 and r.json()["watcher_opt_in_source"] == "person"

    row = prd_svc.get_prd(db, prd)
    prd_svc.request_rebaseline(db, row, reason_type="learning", reason="we learnt something",
                               requested_by="user:test")
    assert _got(client, auth, prd)["status"] == "review"
    approve_id(prd)
    got = _got(client, auth, prd)
    assert got["status"] == "approved"
    assert (got["watcher_opt_in"], got["watcher_opt_in_source"]) == (False, "person")


def test_turning_the_default_on_changes_no_prd_already_approved(client, auth, db, hosted):
    """No backfill: a PRD approved while the setting was off stays out after it turns on."""
    org_id = _org(db, _me(db).id)
    assert _org_default(client, auth, org_id, False).status_code == 200
    pid = _project(client, auth, db, org_id)
    old = _prd(client, auth, pid)
    approve_id(old)
    assert _got(client, auth, old)["watcher_opt_in"] is False

    assert _org_default(client, auth, org_id, True).status_code == 200
    assert _got(client, auth, old)["watcher_opt_in"] is False
    later = _prd(client, auth, pid)  # the control: one approved after is opted in
    approve_id(later)
    assert _got(client, auth, later)["watcher_opt_in"] is True


def _run_0301(conn) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = pathlib.Path(__file__).parents[1] / "alembic" / "versions" / \
        "0301_watcher_opt_in_org_default.py"
    spec = importlib.util.spec_from_file_location("mig_0301", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    with Operations.context(MigrationContext.configure(conn)):
        mig.upgrade()


def test_the_migration_keeps_on_and_a_person_off_and_makes_an_untouched_off_inherit():
    """The real 0301 upgrade() against rows as they stood under GRPH-2406, PRDs included."""
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE organizations (id VARCHAR PRIMARY KEY, name VARCHAR)"))
        conn.execute(sa.text(
            "CREATE TABLE projects (id VARCHAR PRIMARY KEY, "
            "watcher_opt_in_on_approval BOOLEAN NOT NULL DEFAULT 0)"))
        conn.execute(sa.text(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, action VARCHAR, target_type VARCHAR, "
            "target_id VARCHAR)"))
        conn.execute(sa.text(
            "CREATE TABLE prds (id VARCHAR PRIMARY KEY, project_id VARCHAR, "
            "watcher_opt_in BOOLEAN, watcher_opt_in_source VARCHAR)"))
        conn.execute(sa.text("INSERT INTO organizations VALUES ('o', 'Org')"))
        conn.execute(sa.text(
            "INSERT INTO projects VALUES ('on', 1), ('untouched', 0), ('turned_off', 0)"))
        conn.execute(sa.text(
            "INSERT INTO events (action, target_type, target_id) VALUES "
            "('watcher_opt_in_on_approval', 'project', 'turned_off'), "
            "('watcher_opt_in_on_approval', 'project', 'turned_off'), "
            "('watcher_opt_in', 'prd', 'untouched')"))
        conn.execute(sa.text(
            "INSERT INTO prds VALUES ('P-old', 'untouched', 0, NULL), "
            "('P-in', 'on', 1, 'project_setting')"))
        _run_0301(conn)
        rows = dict(conn.execute(sa.text(
            "SELECT id, watcher_opt_in_on_approval FROM projects")).all())
        org = conn.execute(sa.text(
            "SELECT watcher_opt_in_on_approval FROM organizations")).scalar_one()
        prds = conn.execute(sa.text(
            "SELECT id, watcher_opt_in, watcher_opt_in_source FROM prds ORDER BY id")).all()
        conn.execute(sa.text("INSERT INTO organizations (id, name) VALUES ('o2', 'New')"))
        new_org = conn.execute(sa.text(
            "SELECT watcher_opt_in_on_approval FROM organizations WHERE id = 'o2'")).scalar_one()
    assert {k: (None if v is None else bool(v)) for k, v in rows.items()} == \
        {"on": True, "untouched": None, "turned_off": False}
    assert bool(org) is True and bool(new_org) is True
    # PRDs approved before this ships keep their opt-in exactly.
    assert [(p[0], bool(p[1]), p[2]) for p in prds] == \
        [("P-in", True, "project_setting"), ("P-old", False, None)]
