"""GRPH-2288 — a watcher reads the attempt records of the children it started.

The spend cap's 24-hour window comes from `GET /api/fleet/watcher-attempts`. A record counts
only for a seat minted by an agent on the calling key; a running child (no exit report) is
absent; a missing token report comes back null, never zero.

Sabotage: drop the `_key_supervises_seat` test in `harness.watcher_attempts` and
`test_another_keys_children_are_not_returned` fails.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from tests.test_fleet_observations import _bind, _item, _ok, _project, _setup_key

from app.models import AttemptTelemetry


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _attempt(db, proj, seat, *, reported, tin=10, tout=5):
    row = AttemptTelemetry(id=str(uuid.uuid4()), project_id=proj, enrolment_id=seat.id,
                           tokens_in=tin, tokens_out=tout, reported_at=reported)
    db.add(row)
    db.commit()
    return row


def _get(client, key, since):
    return client.get("/api/fleet/watcher-attempts", params={"since": since.isoformat()},
                      headers={"X-API-Key": key})


def test_returns_own_finished_children_in_the_window_only(client, auth, db):
    proj, hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    sup = _ok(client, setup, "register_agent", {"label": "w", "branch": "gb/w"})
    _w, item = _item(client, hand, title="x")
    now = datetime.now(timezone.utc)
    inside = _attempt(db, proj, _bind(db, proj, item, wave="w", minted_by=sup["agent_id"]),
                      reported=now - timedelta(hours=2))
    _attempt(db, proj, _bind(db, proj, item, wave="w", minted_by=sup["agent_id"]),
             reported=now - timedelta(hours=30))
    running = _attempt(db, proj, _bind(db, proj, item, wave="w", minted_by=sup["agent_id"]),
                       reported=now)
    running.reported_at = None
    db.commit()
    unreported = _attempt(db, proj, _bind(db, proj, item, wave="w", minted_by=sup["agent_id"]),
                          reported=now - timedelta(hours=1), tin=None, tout=None)
    got = _get(client, setup, now - timedelta(hours=24))
    assert got.status_code == 200, got.text
    rows = {r["id"]: r for r in got.json()["attempts"]}
    assert set(rows) == {inside.id, unreported.id}
    assert rows[inside.id]["tokens_in"] == 10
    assert rows[unreported.id]["tokens_in"] is None and rows[unreported.id]["tokens_out"] is None


def test_another_keys_children_are_not_returned(client, auth, db):
    proj, hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    other, _oid = _setup_key(client, auth, proj)
    mine = _ok(client, setup, "register_agent", {"label": "a", "branch": "gb/a"})
    _w, item = _item(client, hand, title="y")
    now = datetime.now(timezone.utc)
    _attempt(db, proj, _bind(db, proj, item, wave="w", minted_by=mine["agent_id"]),
             reported=now - timedelta(hours=1))
    got = _get(client, other, now - timedelta(hours=24))
    assert got.status_code == 200 and got.json()["attempts"] == []
