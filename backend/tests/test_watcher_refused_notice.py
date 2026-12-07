"""A standing watcher's refused start is a drain notice that can land (GRPH-2290, P115 D2).

`POST /api/fleet/drain-notices` with `outcome: refused` writes a `watcher_refused` alert for
everyone on the WATCHER's project, naming the refused PRD in its title and the server's words in
its body. It is not keyed on the PRD: a PRD outside the project resolves in no project the key
can write, so a PRD-keyed notice (`stalled`) answers 404 and alerts no one. The watcher posts
every cycle it is refused; the server keeps one live row per watcher and PRD.

Sabotage: drop the `all(r.body == body ...)` early return in `alerts.post_refused_notice` and
`test_an_unchanged_refusal_is_one_alert` fails (each cycle stacks a second push).
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from tests.test_fleet_observations import _project, _setup_key

from app.config import settings
from app.db import SessionLocal
from app.models import Alert, Membership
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
    return proj, setup


def _refused(client, key, proj, prd="GRPH-P999", text=None, watcher=W):
    text = text or f"watcher watch-prd-approved could not start {prd}: get_prd: not_found: no PRD"
    return client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                       json={"outcome": "refused", "project_id": proj, "watcher": watcher,
                             "prd": prd, "text": text})


def test_a_prd_outside_the_project_is_refused_where_the_notice_can_land(
        client, auth, db, pushes):
    proj, setup = _setup(client, auth, db)
    # The PRD-keyed notice the first build posted: 404, alerts no one.
    stalled = client.post("/api/fleet/drain-notices", headers={"X-API-Key": setup},
                          json={"outcome": "stalled", "prd": "GRPH-P999",
                                "open_items": [{"item": "GRPH-P999", "reason": "refused"}]})
    assert stalled.status_code == 404
    got = _refused(client, setup, proj)
    assert got.status_code == 200, got.text
    assert got.json()["alerts"] == 1 and got.json()["changed"] is True
    [alert] = client.get("/api/me/alerts", headers=auth).json()["alerts"]
    assert alert["kind"] == "watcher_refused" and alert["impact"] == "watcher"
    assert "GRPH-P999" in alert["title"] and "not_found" in alert["body"]
    assert pushes and pushes[0]["url"] == "/fleet" and "GRPH-P999" in pushes[0]["body"]


def test_an_unchanged_refusal_is_one_alert(client, auth, db, pushes):
    proj, setup = _setup(client, auth, db)
    assert _refused(client, setup, proj).json()["changed"] is True
    again = _refused(client, setup, proj).json()  # the next cycle, same refusal
    assert again["changed"] is False and again["alerts"] == 0
    assert len(pushes) == 1
    _refused(client, setup, proj, text="watcher could not start GRPH-P999: forbidden")
    db.expire_all()
    live = db.query(Alert).filter(Alert.project_id == proj, Alert.cleared_at.is_(None)).all()
    assert len(live) == 1 and "forbidden" in live[0].body  # replaced, not stacked
    # Another PRD is its own notice.
    _refused(client, setup, proj, prd="GRPH-P998")
    db.expire_all()
    assert db.query(Alert).filter(Alert.project_id == proj,
                                  Alert.cleared_at.is_(None)).count() == 2


def test_a_refused_listing_names_no_prd(client, auth, db, pushes):
    proj, setup = _setup(client, auth, db)
    r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": setup},
                    json={"outcome": "refused", "project_id": proj, "watcher": W,
                          "text": "watcher watch-prd-approved could not list PRDs: HTTP 403"})
    assert r.status_code == 200 and r.json()["prd"] is None
    [alert] = client.get("/api/me/alerts", headers=auth).json()["alerts"]
    assert alert["title"] == "watcher watch-prd-approved could not list PRDs"


def test_refusals_of_a_refused_notice(client, auth, db, pushes):
    proj, setup = _setup(client, auth, db)
    stranger = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    assert _refused(client, setup, proj, watcher=" ").status_code == 422
    assert _refused(client, setup, stranger).status_code == 404
    # A revoked key cannot post one at all: the watcher's `--on-notify` hook is its channel.
    r = client.post("/api/fleet/drain-notices", headers={"X-API-Key": "gbk_revoked"},
                    json={"outcome": "refused", "project_id": proj, "watcher": W, "text": "x"})
    assert r.status_code == 401
