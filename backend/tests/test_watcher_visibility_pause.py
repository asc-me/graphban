"""A standing watcher's start/idle/stuck notices and its pause (GRPH-2292, P115 D3).

`POST /api/fleet/drain-notices` with `outcome: watcher_started|watcher_idle|watcher_stuck`
writes one `watcher_notice` alert per person naming the watcher and the PRD or item.
`PUT /api/fleet/watchers/pause` pauses a watcher from the box UI; the watcher reads
`GET /api/fleet/watchers/paused` each cycle.

Sabotage: drop the `Alert.kind != PAUSE_KIND` filter in `alerts.list_for_user` and
`test_pause_is_state_not_a_bell_alert` fails; drop the `Alert.cleared_at.is_(None)` filter in
`alerts.paused_watchers` and `test_resume_clears_the_pause` fails.
"""
from __future__ import annotations

import pytest
from tests.test_watcher_cap_notice import W, _setup, db, pushes  # noqa: F401


def _notice(client, key, proj, outcome, subject="GRPH-P115"):
    return client.post("/api/fleet/drain-notices", headers={"X-API-Key": key},
                       json={"outcome": outcome, "project_id": proj, "watcher": W,
                             "condition": subject, "text": ""})


@pytest.mark.parametrize("outcome,phrase", [
    ("watcher_started", "started work on"), ("watcher_idle", "finished (idle) on"),
    ("watcher_stuck", "is stuck on")])
def test_each_event_is_one_notice_naming_watcher_and_subject(client, auth, db, pushes,  # noqa: F811
                                                             outcome, phrase):
    proj, _hand, setup = _setup(client, auth, db)
    got = _notice(client, setup, proj, outcome)
    assert got.status_code == 200, got.text
    assert got.json()["alerts"] == 1
    [alert] = client.get("/api/me/alerts", headers=auth).json()["alerts"]
    assert alert["kind"] == "watcher_notice"
    assert W.rstrip("-") in alert["title"] and "GRPH-P115" in alert["title"]
    assert phrase in alert["title"]
    assert pushes and pushes[0]["url"] == "/fleet"


def test_notice_without_subject_is_refused(client, auth, db, pushes):  # noqa: F811
    proj, _hand, setup = _setup(client, auth, db)
    assert _notice(client, setup, proj, "watcher_started", subject="").status_code == 422


def _pause(client, auth, proj, paused=True):
    return client.put("/api/fleet/watchers/pause", headers=auth,
                      json={"project_id": proj, "watcher": W, "paused": paused})


def _paused(client, key, proj):
    return client.get("/api/fleet/watchers/paused", headers={"X-API-Key": key},
                      params={"project_id": proj}).json()["paused"]


def test_pause_is_read_by_the_watcher_and_idempotent(client, auth, db, pushes):  # noqa: F811
    proj, _hand, setup = _setup(client, auth, db)
    assert _paused(client, setup, proj) == []
    assert _pause(client, auth, proj).json()["paused"] is True
    _pause(client, auth, proj)
    assert _paused(client, setup, proj) == [W]


def test_resume_clears_the_pause(client, auth, db, pushes):  # noqa: F811
    proj, _hand, setup = _setup(client, auth, db)
    _pause(client, auth, proj)
    _pause(client, auth, proj, paused=False)
    assert _paused(client, setup, proj) == []


def test_pause_is_state_not_a_bell_alert(client, auth, db, pushes):  # noqa: F811
    proj, _hand, _setup_key = _setup(client, auth, db)
    _pause(client, auth, proj)
    assert client.get("/api/me/alerts", headers=auth).json()["alerts"] == []
