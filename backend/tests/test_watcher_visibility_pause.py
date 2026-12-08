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


# GRPH-2307: the box UI lists the project's watchers by tag.

def _watchers(client, auth, proj):
    r = client.get("/api/fleet/watchers", headers=auth, params={"project_id": proj})
    assert r.status_code == 200, r.text
    return r.json()["watchers"]


def test_watchers_list_names_each_tag_with_its_latest_notice(client, auth, db, pushes):  # noqa: F811
    proj, _hand, setup = _setup(client, auth, db)
    assert _watchers(client, auth, proj) == []
    _notice(client, setup, proj, "watcher_started")
    _notice(client, setup, proj, "watcher_idle")
    [row] = _watchers(client, auth, proj)
    assert row["watcher"] == W and row["paused"] is False
    assert row["last_kind"] == "watcher_notice" and "finished (idle)" in row["last_title"]


def test_watchers_list_reads_paused_and_resumed(client, auth, db, pushes):  # noqa: F811
    proj, _hand, setup = _setup(client, auth, db)
    _notice(client, setup, proj, "watcher_started")
    _pause(client, auth, proj)
    assert [r["paused"] for r in _watchers(client, auth, proj)] == [True]
    _pause(client, auth, proj, paused=False)
    assert [r["paused"] for r in _watchers(client, auth, proj)] == [False]


def test_a_paused_tag_with_no_notice_is_still_listed(client, auth, db, pushes):  # noqa: F811
    proj, _hand, _setup_key = _setup(client, auth, db)
    _pause(client, auth, proj)
    assert _watchers(client, auth, proj) == [
        {"watcher": W, "paused": True, "last_kind": None, "last_title": None, "last_at": None}]
