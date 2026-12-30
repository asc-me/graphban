"""GRPH-3438: the per-project "share hosts and recommendations" setting.

Dropping the box-admin check on ``PUT /api/sync/projects/{id}`` makes the non-admin
write succeed, which fails ``test_non_admin_is_refused_and_setting_unchanged``.
"""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import SyncProject
from app.services import project_sync_lifecycle as lifecycle
from tests.test_project_sync_api import _link, _local, _login, _stub_console


@pytest.fixture()
def db(client):
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _row(db, **kw):
    db.add(SyncProject(local_project_id="core", cloud_project_id="cloud-1", **kw))
    db.commit()


def test_default_is_off(client, auth, db, monkeypatch):
    _link(db)
    _stub_console(monkeypatch)
    _row(db, sync_level="sync")
    db.expire_all()
    assert db.get(SyncProject, "core").share_details is False
    body = client.get("/api/sync/projects", headers=auth).json()
    assert _local(body)["share_details"] is False
    assert body["mapping"][0]["share_details"] is False


def test_admin_sets_it_and_audit_is_written(client, auth, db, monkeypatch):
    _link(db)
    _stub_console(monkeypatch)
    _row(db, sync_level="digests")
    r = client.put("/api/sync/projects/core", headers=auth, json={"share_details": True})
    assert r.status_code == 200, r.text
    assert r.json()["project"]["share_details"] is True
    db.expire_all()
    row = db.get(SyncProject, "core")
    assert row.share_details is True and row.enabled_by and row.enabled_at
    assert row.sync_level == "digests"  # sharing never changes the level


def test_non_admin_is_refused_and_setting_unchanged(client, auth, db):
    _row(db, sync_level="sync")
    ops = _login(client, "ops@ascme-labs.com")
    assert client.put(
        "/api/sync/projects/core", headers=ops, json={"share_details": True},
    ).status_code == 403
    db.expire_all()
    assert db.get(SyncProject, "core").share_details is False


def test_guard_needs_setting_and_holders_on(db):
    _row(db, sync_level="sync", console_sync="full", reported_sync="full")
    row = db.get(SyncProject, "core")
    assert lifecycle.details_may_go_out(row) is False  # setting off
    row.share_details = True
    assert lifecycle.details_may_go_out(row) is True
    row.reported_sync = "summaries"  # holders_on false
    assert lifecycle.details_may_go_out(row) is False
    row.reported_sync, row.console_sync = "full", "summaries"  # effective level summaries
    assert lifecycle.details_may_go_out(row) is False
    assert lifecycle.details_may_go_out(None) is False
