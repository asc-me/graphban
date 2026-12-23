"""A standing watcher's spend-cap notice is a drain notice (GRPH-2289, P115 D2).

`POST /api/fleet/drain-notices` with `outcome: cap` writes a `watcher_cap` alert for everyone
on the project and pushes it, with no PRD and no Response Needed. `GET
/api/fleet/drain-notices/latest` gives the watcher its own last notice and whether it made a
start since, so it posts once per stretch over the cap with no memory of its own.

Sabotage: drop the `Enrolment.created_at > since` filter in `harness.watcher_started_since`
and `test_latest_says_whether_the_watcher_started_since` fails (a seat minted before the
notice reads as a start). Drop the key id from `alerts._cap_scope` and
`test_another_keys_watcher_does_not_see_this_notice` fails.
"""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from tests.test_fleet_observations import _item, _ok, _project, _setup_key

from app.config import settings
from app.db import SessionLocal
from app.models import Alert, Membership
from app.services import fleet as fleet_svc
from app.services import push as push_svc

W = "watch-prd-approved-"


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def pushes(monkeypatch):
    monkeypatch.setattr(settings, "vapid_public_key", "BPUB")
    monkeypatch.setattr(settings, "vapid_private_key", "PRIV")
    calls = []

    def fake(*, subscription_info, data=None, **kw):
        calls.append(json.loads(data))
        return SimpleNamespace(status_code=201)

    monkeypatch.setattr(push_svc, "webpush", fake)
    return calls


def _setup(client, auth, db):
    proj, hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    owner = db.query(Membership).filter(Membership.project_id == proj,
                                        Membership.role == "owner").first().user_id
    push_svc.subscribe(db, owner, "https://push.test/a", "p256", "auth")
    return proj, hand, setup


def _cap(client, key, proj, condition="cap:300", text="spend cap 300 tokens per 24 hours "
         "reached (400 spent). Room opens at 2026-12-08T11:01+00:00", watcher=W):
    return client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                       json={"outcome": "cap", "project_id": proj, "watcher": watcher,
                             "condition": condition, "text": text})


def _latest(client, key, proj, watcher=W):
    return client.get("/api/fleet/drain-notices/latest", headers={"X-API-Key": key},
                      params={"watcher": watcher})


def test_cap_notice_is_a_drain_notice_with_no_response_needed(client, auth, db, pushes):
    proj, _hand, setup = _setup(client, auth, db)
    got = _cap(client, setup, proj)
    assert got.status_code == 200, got.text
    assert got.json()["alerts"] == 1 and got.json()["pushed"] == 1
    [alert] = client.get("/api/me/alerts", headers=auth).json()["alerts"]
    assert alert["kind"] == "watcher_cap" and alert["impact"] == "watcher"
    assert "Room opens at 2026-12-08T11:01" in alert["body"]
    db.expire_all()
    kinds = {r.kind for r in db.query(Alert).filter(Alert.project_id == proj)}
    assert kinds == {"watcher_cap"}  # no response_needed, no drain_stuck
    assert pushes and "Room opens at" in pushes[0]["body"] and pushes[0]["url"] == "/fleet"


def test_latest_reads_back_the_watchers_own_notice(client, auth, db, pushes):
    proj, _hand, setup = _setup(client, auth, db)
    empty = _latest(client, setup, proj).json()
    assert empty["condition"] is None and empty["started_since"] is False
    _cap(client, setup, proj, condition="unreported:x", text="child x")
    _cap(client, setup, proj)
    got = _latest(client, setup, proj).json()
    assert got["condition"] == "cap:300" and got["started_since"] is False
    # One live row per person: the earlier notice was replaced, not stacked.
    db.expire_all()
    assert db.query(Alert).filter(Alert.project_id == proj,
                                  Alert.cleared_at.is_(None)).count() == 1


def test_latest_says_whether_the_watcher_started_since(client, auth, db, pushes):
    proj, hand, setup = _setup(client, auth, db)
    sup = _ok(client, setup, "register_agent", {"label": "w", "branch": "gb/w"})
    _w, item = _item(client, hand, title="x")
    before, _ = fleet_svc.issue_enrolment(db, project_id=proj, role="worker",
                                          wave=W + "GRPH-P1", minted_by=sup["agent_id"],
                                          item_id=item)
    before.created_at = before.created_at - timedelta(minutes=5)
    db.commit()
    _cap(client, setup, proj)
    assert _latest(client, setup, proj).json()["started_since"] is False
    # Another event's watcher and a person's own drain on the same key are not this watcher.
    fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave="wave",
                              minted_by=sup["agent_id"], item_id=item)
    fleet_svc.issue_enrolment(db, project_id=proj, role="worker",
                              wave="watch-review-ready-review-X", minted_by=sup["agent_id"],
                              item_id=item)
    assert _latest(client, setup, proj).json()["started_since"] is False
    fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave=W + "GRPH-P2",
                              minted_by=sup["agent_id"], item_id=item)
    assert _latest(client, setup, proj).json()["started_since"] is True
    _cap(client, setup, proj)  # the second stretch's notice resets it
    assert _latest(client, setup, proj).json()["started_since"] is False


def test_another_keys_watcher_does_not_see_this_notice(client, auth, db, pushes):
    proj, _hand, setup = _setup(client, auth, db)
    # Setup uniqueness is per session+project: a second live setup key needs a second sign-in.
    other_login = client.post("/api/auth/login", json={
        "email": "alex@ascme-labs.com", "password": "graphban",
        "machine_id": "gbm_cap_other", "label": "other-box"})
    assert other_login.status_code == 200, other_login.text
    other_auth = {"Authorization": f"Bearer {other_login.json()['access_token']}"}
    other, _oid = _setup_key(client, other_auth, proj)
    _cap(client, setup, proj)
    assert _latest(client, other, proj).json()["condition"] is None


def test_refusals(client, auth, db, pushes):
    proj, _hand, setup = _setup(client, auth, db)
    stranger = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    assert _cap(client, setup, proj, watcher=" ").status_code == 422
    assert _cap(client, setup, proj, condition="").status_code == 422
    assert _cap(client, setup, stranger).status_code == 404
    assert _latest(client, setup, stranger, watcher=" ").status_code == 422
    # A drain outcome still names its PRD.
    r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": setup},
                    json={"outcome": "drained", "project_id": proj})
    assert r.status_code == 422
