"""The project setting "new approvals start opted in to the standing watcher" (GRPH-2406).
Since GRPH-2726 it is the project's override of an org default that is on; the tests that
need it off set the override off.

It acts only at the approval transition, never grants merge, changes no PRD that already
exists, and never overrides a person's own choice on the PRD — an opt-out included."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import Event, Membership, Project, User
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
def project_id(client, auth):
    return client.post("/api/projects", json={"name": "Away"}, headers=auth).json()["id"]


def _prd(client, auth, project_id):
    r = client.post("/api/prds", json={"title": "P", "project_id": project_id, "body": BODY},
                    headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _setting(client, hdr, project_id, on=True):
    return client.put(f"/api/projects/{project_id}/watcher-opt-in-on-approval", json={"on": on},
                      headers=hdr)


def _get(client, auth, prd_id):
    return client.get(f"/api/prds/{prd_id}", headers=auth).json()


def _login(client, db, uid, role, project_id):
    from app.security.passwords import hash_password

    db.add(User(id=uid, name=uid, handle=uid, email=f"{uid}@example.com", initials="X",
                password_hash=hash_password("graphban")))
    db.add(Membership(user_id=uid, project_id=project_id, role=role, access="write"))
    db.commit()
    t = client.post("/api/auth/login", json={
        "email": f"{uid}@example.com", "password": "graphban"}).json()["access_token"]
    return {"Authorization": f"Bearer {t}"}


def test_the_setting_defaults_to_inheriting_on(client, auth, db):
    """GRPH-2726: a new project sets no override and inherits the default, which is on."""
    p = client.post("/api/projects", json={"name": "Fresh"}, headers=auth).json()
    assert p["watcher_opt_in_on_approval"] is None
    assert p["watcher_opt_in_resolved"] is True
    assert p["watcher_opt_in_on_approval_source"] == "org"
    assert db.get(Project, p["id"]).watcher_opt_in_on_approval is None


def test_with_it_on_a_completed_grill_opts_in_without_merge(client, auth, db, project_id):
    r = _setting(client, auth, project_id)
    assert r.status_code == 200, r.text
    assert r.json()["watcher_opt_in_on_approval"] is True
    pid = _prd(client, auth, project_id)
    assert _get(client, auth, pid)["watcher_opt_in"] is False  # nothing before approval

    approve_id(pid)
    got = _get(client, auth, pid)
    assert got["status"] == "approved"
    assert got["watcher_opt_in"] is True
    assert got["watcher_merge"] is False
    assert got["watcher_opt_in_source"] == "project_setting"
    read = client.get(f"/api/prds/{pid}/watcher-opt-in", headers=auth).json()
    assert read["source"] == "project_setting" and read["opt_in"] is True
    ev = db.scalars(select(Event).where(Event.action == "watcher_opt_in",
                                        Event.target_id == pid)).all()
    assert [e.meta["source"] for e in ev] == ["project_setting"]


def test_with_it_off_a_completed_grill_stays_opted_out(client, auth, project_id):
    assert _setting(client, auth, project_id, False).status_code == 200
    pid = _prd(client, auth, project_id)
    approve_id(pid)
    got = _get(client, auth, pid)
    assert got["status"] == "approved"
    assert got["watcher_opt_in"] is False
    assert got["watcher_opt_in_source"] is None


def test_turning_it_on_changes_no_prd_already_approved(client, auth, project_id):
    _setting(client, auth, project_id, False)
    pid = _prd(client, auth, project_id)
    approve_id(pid)
    assert _setting(client, auth, project_id).status_code == 200
    assert _get(client, auth, pid)["watcher_opt_in"] is False
    # The control: a PRD approved after it was turned on is opted in.
    later = _prd(client, auth, project_id)
    approve_id(later)
    assert _get(client, auth, later)["watcher_opt_in"] is True


def test_turning_it_off_changes_no_prd(client, auth, project_id):
    _setting(client, auth, project_id)
    pid = _prd(client, auth, project_id)
    approve_id(pid)
    assert _setting(client, auth, project_id, False).json()["watcher_opt_in_on_approval"] is False
    assert _get(client, auth, pid)["watcher_opt_in"] is True


def test_an_opt_out_by_hand_survives_a_rebaseline_re_approval(client, auth, db, project_id):
    _setting(client, auth, project_id)
    pid = _prd(client, auth, project_id)
    approve_id(pid)
    assert _get(client, auth, pid)["watcher_opt_in"] is True
    r = client.put(f"/api/prds/{pid}/watcher-opt-in", json={"opt_in": False}, headers=auth)
    assert r.status_code == 200 and r.json()["watcher_opt_in_source"] == "person"

    prd = prd_svc.get_prd(db, pid)
    prd_svc.request_rebaseline(db, prd, reason_type="learning", reason="we learnt something",
                               requested_by="user:test")
    assert _get(client, auth, pid)["status"] == "review"
    approve_id(pid)
    got = _get(client, auth, pid)
    assert got["status"] == "approved"
    assert got["watcher_opt_in"] is False
    assert got["watcher_opt_in_source"] == "person"


def test_a_prd_not_set_by_hand_is_opted_in_at_re_approval(client, auth, db, project_id):
    """The control for the opt-out test above: the same rebaseline path, with nobody having
    touched the PRD's opt-in, does take the setting — so it is the hand-set mark that holds."""
    _setting(client, auth, project_id, False)
    pid = _prd(client, auth, project_id)
    approve_id(pid)
    _setting(client, auth, project_id)
    assert _get(client, auth, pid)["watcher_opt_in"] is False
    prd = prd_svc.get_prd(db, pid)
    prd_svc.request_rebaseline(db, prd, reason_type="learning", reason="we learnt something",
                               requested_by="user:test")
    approve_id(pid)
    assert _get(client, auth, pid)["watcher_opt_in"] is True


def test_a_non_admin_person_is_refused(client, auth, db, project_id):
    member = _login(client, db, "u_wmem", "member", project_id)
    r = _setting(client, member, project_id)
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "project.watcher_opt_in_on_approval_needs_admin"
    db.expire_all()
    assert db.get(Project, project_id).watcher_opt_in_on_approval is None
    # The control: an admin who is not the owner may set it.
    admin = _login(client, db, "u_wadm", "admin", project_id)
    assert _setting(client, admin, project_id).status_code == 200


def test_an_agent_credential_is_refused(client, auth, db, project_id):
    key = client.post("/api/api-keys", json={"name": "k", "project_id": project_id},
                      headers=auth).json()["plaintext"]
    for hdr in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        r = _setting(client, hdr, project_id)
        assert r.status_code == 401, r.text
    db.expire_all()
    assert db.get(Project, project_id).watcher_opt_in_on_approval is None
    assert _setting(client, auth, project_id).status_code == 200  # control


def test_each_change_records_who_changed_it(client, auth, db, project_id):
    _setting(client, auth, project_id)
    _setting(client, auth, project_id)  # unchanged: no second event
    _setting(client, auth, project_id, False)
    ev = db.scalars(select(Event).where(Event.action == "watcher_opt_in_on_approval",
                                        Event.project_id == project_id)).all()
    assert [e.meta["value"] for e in ev] == [True, False]
    assert all(e.meta["by"] for e in ev)
