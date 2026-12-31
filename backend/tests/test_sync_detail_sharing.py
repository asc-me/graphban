"""GRPH-3438: the per-project "share hosts and recommendations" setting.

A project owner who is not a box admin is refused twice: by the route's first act
and by ``set_share_details`` itself. Dropping one leaves the other standing. Dropping
both lets the owner's write through, which fails
``test_a_project_owner_who_is_no_server_admin_reads_it_and_cannot_change_it``.
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, select, text

from app.db import SessionLocal
from app.models import Event, SyncProject, User
from app.services import project_sync_lifecycle as lifecycle
from tests.test_project_sync_api import _link, _local, _login, _stub_console


@pytest.fixture()
def db(client):
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _row(db, project_id="core", **kw):
    db.add(SyncProject(local_project_id=project_id, cloud_project_id=f"cloud-{project_id}", **kw))
    db.commit()


def _stored(db, project_id="core") -> bool:
    db.expire_all()
    return db.get(SyncProject, project_id).share_details


def _share_events(db, project_id="core") -> list[Event]:
    db.expire_all()
    return list(db.scalars(
        select(Event).where(Event.action == lifecycle.SHARE_DETAILS_ACTION,
                            Event.project_id == project_id).order_by(Event.id)))


def _status_row(client, headers, project_id):
    body = client.get("/api/sync/status", headers=headers)
    assert body.status_code == 200, body.text
    return next(p for p in body.json()["projects"] if p["project_id"] == project_id)


def test_the_migration_adds_it_off_for_every_row_and_runs_backwards():
    path = (pathlib.Path(__file__).parents[1] / "alembic" / "versions"
            / "0350_sync_detail_sharing.py")
    spec = importlib.util.spec_from_file_location("mig_0350", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE sync_project (local_project_id VARCHAR PRIMARY KEY)"))
        conn.execute(text("INSERT INTO sync_project (local_project_id) VALUES ('core'), ('web')"))
        with Operations.context(MigrationContext.configure(conn)):
            mig.upgrade()
        before = conn.execute(text("SELECT share_details FROM sync_project")).all()
        # A row written after the upgrade, by code that does not name the column.
        conn.execute(text("INSERT INTO sync_project (local_project_id) VALUES ('later')"))
        later = conn.execute(text(
            "SELECT share_details FROM sync_project WHERE local_project_id = 'later'")).one()
    assert [bool(r[0]) for r in before] == [False, False]
    assert all(r[0] is not None for r in before)
    assert later[0] is not None and bool(later[0]) is False

    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            mig.downgrade()
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(sync_project)")).all()}
        kept = conn.execute(text("SELECT count(*) FROM sync_project")).scalar()
    assert "share_details" not in cols and kept == 3


def test_a_project_synced_later_has_it_off(client, auth, db, monkeypatch):
    _link(db)
    _stub_console(monkeypatch)
    saved = client.put("/api/sync/projects/core", headers=auth,
                       json={"sync_level": "digests", "cloud_project_id": "cloud-1"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["project"]["share_details"] is False
    assert _stored(db) is False
    body = client.get("/api/sync/projects", headers=auth).json()
    assert _local(body)["share_details"] is False
    assert body["mapping"][0]["share_details"] is False
    assert _status_row(client, auth, "core")["share_details"] is False
    # A project with no mapping reads off too, never null.
    assert _local(body, "web")["share_details"] is False
    assert _status_row(client, auth, "web")["share_details"] is False


def test_a_server_admin_changes_it_and_an_audit_event_says_who_and_when(
        client, auth, db, monkeypatch):
    _link(db)
    _stub_console(monkeypatch)
    _row(db, sync_level="digests")
    assert _share_events(db) == []
    me = client.get("/api/auth/me", headers=auth).json()

    r = client.put("/api/sync/projects/core", headers=auth, json={"share_details": True})
    assert r.status_code == 200, r.text
    assert r.json()["project"]["share_details"] is True
    db.expire_all()
    row = db.get(SyncProject, "core")
    assert row.share_details is True
    assert row.sync_level == "digests"  # sharing never changes the level
    assert row.enabled_by == me["email"] and row.enabled_at is not None

    [event] = _share_events(db)
    assert (event.actor_type, event.actor_id, event.surface) == ("user", me["id"], "rest")
    assert db.get(User, event.actor_id).email == me["email"]
    assert event.ts is not None
    assert (event.target_type, event.target_id) == ("project", "core")
    assert event.meta == {"share_details": True, "was": False}
    # Both reads the pages use now answer on.
    body = client.get("/api/sync/projects", headers=auth).json()
    assert _local(body)["share_details"] is True
    assert body["mapping"][0]["share_details"] is True
    assert _status_row(client, auth, "core")["share_details"] is True

    # Saving the stored value again is not a change: no second event.
    again = client.put("/api/sync/projects/core", headers=auth, json={"share_details": True})
    assert again.status_code == 200, again.text
    assert len(_share_events(db)) == 1

    off = client.put("/api/sync/projects/core", headers=auth, json={"share_details": False})
    assert off.status_code == 200, off.text
    assert off.json()["project"]["share_details"] is False
    events = _share_events(db)
    assert [e.meta for e in events] == [
        {"share_details": True, "was": False}, {"share_details": False, "was": True}]
    assert _stored(db) is False


def test_a_level_change_leaves_the_setting_and_writes_no_sharing_event(
        client, auth, db, monkeypatch):
    _link(db)
    _stub_console(monkeypatch)
    _row(db, sync_level="digests", share_details=True)
    r = client.put("/api/sync/projects/core", headers=auth, json={"cloud_permission": "comments"})
    assert r.status_code == 200, r.text
    assert r.json()["project"]["share_details"] is True
    assert _stored(db) is True and _share_events(db) == []


def test_a_project_owner_who_is_no_server_admin_reads_it_and_cannot_change_it(
        client, auth, db):
    ops = _login(client, "ops@ascme-labs.com")
    made = client.post("/api/projects", json={"name": "Opsown"}, headers=ops)
    assert made.status_code in (200, 201), made.text
    pid = made.json()["id"]
    # The owner seat is what makes this the D3 case.
    seats = client.get(f"/api/projects/{pid}/members", headers=ops).json()
    assert [(m["user"]["email"], m["role"]) for m in seats] == [("ops@ascme-labs.com", "owner")]
    _row(db, pid, sync_level="sync", share_details=True)

    seen = _status_row(client, ops, pid)
    assert seen["share_details"] is True  # the owner reads it
    assert seen["effective_sync"] in ("full", "summaries")
    assert seen["share_details_unconfirmed"] is False
    listed = client.get("/api/sync/projects", headers=ops)
    assert listed.status_code == 403, listed.text
    for want in (False, True):
        refused = client.put(f"/api/sync/projects/{pid}", headers=ops,
                             json={"share_details": want})
        assert refused.status_code == 403, refused.text
        assert refused.json()["rule_id"] == "sync.link_needs_box_admin"
    assert _stored(db, pid) is True
    assert _share_events(db, pid) == []
    assert _status_row(client, ops, pid)["share_details"] is True

    # Off is read as off, and a refused "on" leaves it off.
    row = db.get(SyncProject, pid)
    row.share_details = False
    db.commit()
    assert _status_row(client, ops, pid)["share_details"] is False
    assert client.put(f"/api/sync/projects/{pid}", headers=ops,
                      json={"share_details": True}).status_code == 403
    assert _stored(db, pid) is False


def test_an_api_key_is_refused_and_the_setting_does_not_change(client, auth, db):
    """The key is the server admin's own, with every scope: it is still refused."""
    _row(db, sync_level="sync")
    minted = client.post("/api/api-keys", headers=auth,
                         json={"name": "admin key", "project_id": "core"})
    assert minted.status_code in (200, 201), minted.text
    key = minted.json()["plaintext"]
    for headers in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"},
                    {"X-API-Key": key, "Authorization": f"Bearer {key}"}):
        refused = client.put("/api/sync/projects/core", headers=headers,
                             json={"share_details": True})
        assert refused.status_code == 401, refused.text
        assert _stored(db) is False
    assert _share_events(db) == []
    # The same body from the signed-in admin is accepted, so the key was the reason.
    assert client.put("/api/sync/projects/core", headers=auth,
                      json={"share_details": True}).status_code == 200
    assert _stored(db) is True


def test_details_go_out_only_with_the_setting_on_and_holders_on(db):
    _row(db, sync_level="sync", console_sync="full", reported_sync="full")
    row = db.get(SyncProject, "core")
    assert lifecycle.holders_on(row) is True
    assert lifecycle.details_may_go_out(row) is False  # setting off
    row.share_details = True
    assert lifecycle.details_may_go_out(row) is True
    row.reported_sync = "summaries"  # the console has not confirmed full
    assert lifecycle.details_may_go_out(row) is False
    row.reported_sync, row.console_sync = "full", "summaries"  # effective level summaries
    assert lifecycle.effective_sync(row) == "summaries"
    assert lifecycle.details_may_go_out(row) is False
    row.console_sync, row.sync_level = "full", "digests"  # this box is not on full sync
    assert lifecycle.details_may_go_out(row) is False
    assert lifecycle.details_may_go_out(None) is False


def test_remapping_to_another_console_project_turns_it_off(db):
    from app.services import code_sync
    _row(db, share_details=True)
    code_sync.set_project_map(db, [("core", "cloud-other")])
    assert _stored(db) is False


def test_saving_the_same_console_project_keeps_it(db):
    from app.services import code_sync
    _row(db, share_details=True)
    code_sync.set_project_map(db, [("core", "cloud-core")])
    assert _stored(db) is True


def test_the_admin_save_to_another_console_project_turns_it_off_and_same_keeps_it(db):
    from app.services import project_sync_admin as admin
    _row(db, share_details=True)
    admin._point(db, "core", "cloud-core", "")
    assert _stored(db) is True
    admin._point(db, "core", "cloud-other", "")
    assert _stored(db) is False


def test_a_legacy_fill_turns_it_off(db):
    from app.services import link_device
    db.add(SyncProject(local_project_id="core", cloud_project_id="", share_details=True))
    db.commit()
    link_device.fill_legacy_projects(db, "cloud-key")
    db.commit()
    assert _stored(db) is False
