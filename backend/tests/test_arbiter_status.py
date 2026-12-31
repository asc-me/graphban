"""What the Arbiter page reads (GRPH-3433, P163).

Sabotage (a): treat a late machine as running in `arbiter_status._machines` -> the
not-checking-in test fails. (b): drop the `is_admin` gate on `machines` -> the member test
fails. (c): settle per project in `rulings.wanted_rows` again -> the query-count test fails.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import event, select

from app.models import ApiKey, ArbiterPause, ArbiterWatcherReport, utcnow
from app.services import arbiter_status, rulings


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _status(client, headers):
    r = client.get("/api/settings/arbiter/status", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _watch(client, auth, db, machine="m1", *, ago=0, every=60):
    if db.scalar(select(ApiKey.id).where(ApiKey.arbiter_watcher.is_(True))) is None:
        assert client.post("/api/settings/arbiter/keys", json={}, headers=auth).status_code == 201
    key_id = db.scalar(select(ApiKey.id).where(ApiKey.arbiter_watcher.is_(True)))
    db.add(ArbiterWatcherReport(key_id=key_id, machine=machine, model="claude:opus",
                                check_every_seconds=every,
                                last_checked_at=utcnow() - timedelta(seconds=ago)))
    db.commit()


def _member(client):
    r = client.post("/api/auth/register", json={
        "name": "Member", "email": "member@example.com", "handle": "member",
        "password": "s3cure-pass", "accept_license": True})
    assert r.status_code == 201, r.text
    token = client.post("/api/auth/login", json={
        "email": "member@example.com", "password": "s3cure-pass"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_not_set_up_with_no_machine(client, auth):
    out = _status(client, auth)
    assert out["state"] == "not_set_up" and out["machines"] == []


def test_running_when_a_machine_checked_in(client, auth, db):
    _watch(client, auth, db)
    out = _status(client, auth)
    assert out["state"] == "running"
    assert [(m["machine"], m["state"], m["model"]) for m in out["machines"]] == \
        [("m1", "running", "claude:opus")]


def test_not_checking_in_after_three_missed_checks(client, auth, db):
    _watch(client, auth, db, every=900, ago=3 * 900 + 60)
    out = _status(client, auth)
    assert out["state"] == "not_checking_in"
    assert out["machines"][0]["state"] == "not_checking_in"
    _watch(client, auth, db, "m2", every=900, ago=2 * 900)  # two missed is still running
    assert {m["machine"]: m["state"] for m in _status(client, auth)["machines"]}["m2"] == "running"


def test_paused_says_why_and_when_it_tries_again(client, auth, db):
    _watch(client, auth, db)
    resume = utcnow() + timedelta(hours=2)
    db.add(ArbiterPause(machine="m1", reason="out_of_quota", paused_at=utcnow(),
                        resume_at=resume, reset_known=True))
    db.commit()
    out = _status(client, auth)
    assert out["state"] == "paused"
    m = out["machines"][0]
    assert (m["state"], m["paused_reason"]) == ("paused", "out_of_quota") and m["resume_at"]
    assert "out of quota" in out["last_failure"]["what"] and out["last_failure"]["do"]


def test_a_member_sees_no_machines_totals_or_other_projects(client, auth, db):
    _watch(client, auth, db)
    client.post("/api/projects", json={"name": "Secret Project"}, headers=auth)
    member = _member(client)
    out = _status(client, member)
    assert out["machines"] is None and out["server"] is None and out["last_failure"] is None
    assert "Secret Project" not in str(out) and "m1" not in str(out)
    assert out["projects"] == []
    admin = _status(client, auth)
    assert admin["server"]["agreement"]["recommendations"] == 0
    assert "Secret Project" in {p["name"] for p in admin["projects"]}


def test_an_api_key_is_refused(client, auth):
    key = client.post("/api/api-keys", json={"name": "k", "project_id": "core",
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    for h in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        r = client.get("/api/settings/arbiter/status", headers=h)
        assert r.status_code == 403 and "settings.arbiter_person_only" in r.text


def test_a_project_row_matches_the_rulings_summary(client, auth, db):
    client.put("/api/projects/core/arbiter", json={"on": True}, headers=auth)
    row = next(p for p in _status(client, auth)["projects"] if p["id"] == "core")
    s = client.get("/api/projects/core/rulings/summary", headers=auth).json()
    assert row["agreement"]["recommendations"] == sum(k["recommendations"] for k in s["kinds"])
    assert (row["setting"], row["on"], row["has_preamble"], row["own_watcher"]) == \
        ("on", True, False, False)
    assert row["waiting"] == 0


def test_triage_says_why_only_where_the_arbiter_is_on(client, auth, db):
    off = client.get("/api/projects/core/triage", headers=auth).json()
    assert off["arbiter_not_coming"] is None
    client.put("/api/projects/core/arbiter", json={"on": True}, headers=auth)
    on = client.get("/api/projects/core/triage", headers=auth).json()["arbiter_not_coming"]
    assert on["state"] == "not_set_up" and "no arbiter machine is set up" in on["text"]
    _watch(client, auth, db)
    assert client.get("/api/projects/core/triage", headers=auth).json()["arbiter_not_coming"] is None


def test_a_failed_arbiter_read_is_named_not_a_clean_null(client, auth, monkeypatch):
    """A failed `not_coming` must not look like the arbiter being off or running.

    Sabotage: drop `failed.append("arbiter")` in `triage.feed` -> this test fails.
    """
    client.put("/api/projects/core/arbiter", json={"on": True}, headers=auth)
    on = client.get("/api/projects/core/triage", headers=auth).json()
    assert on["arbiter_not_coming"]["state"] == "not_set_up"
    assert on["failed_sources"] == []

    def boom(*a, **k):
        raise RuntimeError("watcher reports down")

    monkeypatch.setattr(arbiter_status, "not_coming", boom)
    f = client.get("/api/projects/core/triage", headers=auth).json()
    assert "arbiter" in f["failed_sources"]
    assert f["arbiter_not_coming"] is None
    assert f["rows"] == on["rows"]


def test_the_statement_count_does_not_grow_with_projects(client, auth, db):
    from app.db import engine

    client.put("/api/settings/arbiter", json={"on": True}, headers=auth)
    _watch(client, auth, db)

    def count():
        n = []
        def hook(*a, **k): n.append(1)
        event.listen(engine, "before_cursor_execute", hook)
        try:
            _status(client, auth)
        finally:
            event.remove(engine, "before_cursor_execute", hook)
        return len(n)

    for i in range(2):
        client.post("/api/projects", json={"name": f"P{i}"}, headers=auth)
    few = count()
    for i in range(2, 8):
        client.post("/api/projects", json={"name": f"P{i}"}, headers=auth)
    assert count() == few
