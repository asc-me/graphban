"""GRPH-2342 (P119): a project graduates out of onboarding once established, one way.

Established = a reported machine, MORE than 20 items, and an independent sign-off. The setup
checklist reports `established_at`, set the first time those hold and never cleared. Home's
"Waiting on you" row reads `review_unsigned` and `stalled_drains` from `/waiting-on-you`;
stalled drains are the open stuck notices, one per drain, and unknown while the stuck watcher
is not reporting.
"""
from datetime import timedelta

import pytest

from app.services import setup as setup_svc


@pytest.fixture()
def db(client):  # `client` first: it creates the schema
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Grad"}, headers=auth).json()["id"]


def _setup(client, auth, pid):
    return client.get(f"/api/projects/{pid}/setup", headers=auth).json()


def _report_machine(client, auth, pid):
    body = {"machine_id": "m-1", "label": "laptop", "os": "darwin", "gban_version": "0.1.0",
            "project": pid, "lines": [{"status": "PASS", "name": "server", "detail": "ok"}]}
    assert client.post("/api/machines/report", json=body, headers=auth).status_code == 200


_seq = iter(range(1, 10_000))


def _items(db, pid, n, **fields):
    from app.models import Item

    rows = []
    for _ in range(n):
        k = next(_seq)
        row = Item(id=f"{pid}-it-{k}", number=k, project_id=pid, title=f"t{k}",
                   status=fields.get("status", "next"),
                   built_by=fields.get("built_by"), reviewed_by=fields.get("reviewed_by"))
        db.add(row)
        rows.append(row)
    db.commit()
    return rows


def _signoff(db, pid, *, reviewer="R", builder="B"):
    return _items(db, pid, 1, status="done", built_by=builder, reviewed_by=reviewer)[0]


def _establish(client, auth, db, pid):
    _report_machine(client, auth, pid)
    _items(db, pid, 20)
    _signoff(db, pid)  # 21 items


# ---- the thresholds: each one alone holds Home in onboarding --------------------------------

def test_all_three_thresholds_establish_and_the_checklist_reports_when(client, auth, db, proj):
    assert _setup(client, auth, proj)["established_at"] is None
    _establish(client, auth, db, proj)
    at = _setup(client, auth, proj)["established_at"]
    assert at is not None
    assert _setup(client, auth, proj)["established_at"] == at  # set once, not re-stamped


def test_no_machine_report_is_not_established(client, auth, db, proj):
    _items(db, proj, 20)
    _signoff(db, proj)
    assert _setup(client, auth, proj)["established_at"] is None


def test_twenty_items_is_not_more_than_twenty(client, auth, db, proj):
    _report_machine(client, auth, proj)
    _items(db, proj, 19)
    _signoff(db, proj)  # 20 items
    assert _setup(client, auth, proj)["established_at"] is None
    _items(db, proj, 1)
    assert _setup(client, auth, proj)["established_at"] is not None


def test_no_sign_off_is_not_established(client, auth, db, proj):
    _report_machine(client, auth, proj)
    _items(db, proj, 25)
    _items(db, proj, 1, status="review", built_by="B")  # waiting for a sign-off is not one
    assert _setup(client, auth, proj)["established_at"] is None


def test_a_self_review_is_not_an_independent_sign_off(client, auth, db, proj):
    _report_machine(client, auth, proj)
    _items(db, proj, 25)
    _signoff(db, proj, reviewer="B", builder="B")
    assert _setup(client, auth, proj)["established_at"] is None


def test_another_projects_machine_does_not_count(client, auth, db, proj):
    _report_machine(client, auth, "core")
    _items(db, proj, 20)
    _signoff(db, proj)
    assert _setup(client, auth, proj)["established_at"] is None


# ---- one way -------------------------------------------------------------------------------

def test_established_survives_a_lapse(client, auth, db, proj):
    from app.models import Item, Machine

    _establish(client, auth, db, proj)
    at = _setup(client, auth, proj)["established_at"]
    db.query(Item).filter(Item.project_id == proj).delete()
    db.query(Machine).delete()
    db.commit()
    assert setup_svc.established_checks(db, proj) == {"machine": False, "items": 0,
                                                      "signoff": False}
    assert _setup(client, auth, proj)["established_at"] == at


def test_established_at_is_stored_so_it_survives_a_restart(client, auth, db, proj):
    from app.models import Project

    _establish(client, auth, db, proj)
    _setup(client, auth, proj)
    db.expire_all()
    assert db.get(Project, proj).established_at is not None


# ---- Waiting on you --------------------------------------------------------------------------

@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "watcher", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


def _waiting(client, auth, pid):
    r = client.get(f"/api/projects/{pid}/waiting-on-you", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _watcher_report(client, key, proj, every=300, event="stuck"):
    return client.post("/api/fleet/watchers/report", headers={"X-API-Key": key},
                       json={"project_id": proj, "watcher": f"watch-{event}-", "event": event,
                             "every": every})


def _stuck(client, key, proj, drain, reason):
    r = client.post("/api/fleet/unstick", headers={"X-API-Key": key},
                    json={"project_id": proj, "action": "alert", "drain": drain,
                          "reason": reason})
    assert r.status_code == 200, r.text


def test_review_unsigned_is_the_items_in_review(client, auth, db, proj):
    _items(db, proj, 3, status="review", built_by="B")
    _items(db, proj, 2, status="done", built_by="B", reviewed_by="R")
    assert _waiting(client, auth, proj)["review_unsigned"] == 3


def test_a_zero_is_zero_while_the_watcher_reports(client, auth, key, proj):
    assert _watcher_report(client, key, proj).status_code == 200
    got = _waiting(client, auth, proj)
    assert got["review_unsigned"] == 0
    assert got["stalled_drains"]["count"] == 0 and got["stalled_drains"]["drains"] == []
    assert got["stalled_drains"]["watcher"]["reporting"] is True


def test_stalled_drains_count_open_stuck_notices_one_per_drain(client, auth, key, proj):
    _watcher_report(client, key, proj)
    _stuck(client, key, proj, "gb-p7", "stuck")
    _stuck(client, key, proj, "gb-p7", "review-unclaimed")  # same drain, second reason
    _stuck(client, key, proj, "GRPH-P9", "idle")
    got = _waiting(client, auth, proj)["stalled_drains"]
    assert got["count"] == 2 == len(got["drains"])
    assert [d["drain"] for d in got["drains"]] == ["GRPH-P9", "gb-p7"]
    assert got["drains"][1]["reasons"] == ["review-unclaimed", "stuck"]
    # a cleared notice is no longer a stalled drain
    client.post("/api/fleet/unstick", headers={"X-API-Key": key},
                json={"project_id": proj, "action": "clear", "drain": "GRPH-P9",
                      "reason": "idle"})
    assert _waiting(client, auth, proj)["stalled_drains"]["count"] == 1


def test_a_watcher_that_never_reported_is_unknown_not_zero(client, auth, key, proj):
    _stuck(client, key, proj, "gb-p7", "stuck")
    got = _waiting(client, auth, proj)["stalled_drains"]
    assert got["count"] is None and got["drains"] is None
    assert got["watcher"] == {"reporting": False, "reported_at": None, "every": None}


def test_a_watcher_silent_past_its_own_interval_is_unknown(client, auth, db, key, proj):
    from app.models import WatcherReport
    from app.services.fleet import DRAIN_RESTART_MARGIN_SECONDS

    _watcher_report(client, key, proj, every=60)
    row = db.get(WatcherReport, (proj, "watch-stuck-"))
    row.reported_at = row.reported_at - timedelta(seconds=60 + DRAIN_RESTART_MARGIN_SECONDS - 30)
    db.commit()
    assert _waiting(client, auth, proj)["stalled_drains"]["count"] == 0  # inside the interval
    row.reported_at = row.reported_at - timedelta(seconds=60)
    db.commit()
    got = _waiting(client, auth, proj)["stalled_drains"]
    assert got["count"] is None and got["watcher"]["reporting"] is False
    assert got["watcher"]["every"] == 60


def test_another_events_watcher_does_not_vouch_for_stuck(client, auth, key, proj):
    _watcher_report(client, key, proj, event="prd-approved")
    assert _waiting(client, auth, proj)["stalled_drains"]["count"] is None


def test_watcher_report_is_refused_without_an_interval_or_a_key(client, auth, key, proj):
    assert _watcher_report(client, key, proj, every=0).status_code == 422
    r = client.post("/api/fleet/watchers/report", headers=auth,
                    json={"project_id": proj, "watcher": "w", "event": "stuck", "every": 5})
    assert r.status_code in (401, 403)


def test_waiting_on_you_needs_a_readable_project(client, auth, proj):
    r = client.post("/api/auth/register", json={
        "accept_license": True, "name": "Eve", "email": "eve@example.com", "handle": "eve",
        "password": "pw-eve-12345"})
    assert r.status_code == 201, r.text
    eve = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.get(f"/api/projects/{proj}/waiting-on-you", headers=eve).status_code in (403, 404)


def test_a_check_that_cannot_run_establishes_nothing(client, auth, db, proj, monkeypatch):
    _establish(client, auth, db, proj)

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(setup_svc, "established_checks", boom)
    assert setup_svc.established_at(db, proj) is None
