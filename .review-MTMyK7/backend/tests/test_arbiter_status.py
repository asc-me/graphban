"""What the Arbiter page reads (GRPH-3433, P163).

Sabotage (a): treat a late machine as running in `arbiter_status._machines` -> the
not-checking-in test fails. (b): drop the `is_admin` gate on `machines` -> the member test
fails. (c): settle per project in `rulings.wanted_rows` again -> the query-count test fails.
(d): hand every project every project's rulings in `rulings.summary_many` (`list(all_rows)`
for the `r.project_id == pid` filter) -> the two-project test fails on the admin's rows.
(e): drop the reader's project filter in `arbiter_status.status` (the query's
`Project.id.in_(shown)` and the rows' `if p.id in shown`) -> the two-project test fails on the
member's single row.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select

from app.models import (ApiKey, ArbiterPause, ArbiterStart, ArbiterWatcherReport, Membership, Ruling,
                        User, utcnow)
from app.services import arbiter_starts, arbiter_status, rulings, triage, waits
from app.services import items as items_svc
from app.services import links as links_svc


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


def _recommended(db, monkeypatch, project):
    """A decision wait in `project` with one recommendation on it: (wait, ruling)."""
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: False)
    work = items_svc.create_item(db, project_id=project, title="feature", status="in_progress")
    work.claimed_by, work.claimed_at = "GRPH-A1", utcnow()
    wait = items_svc.create_item(db, project_id=project, title="which store?", status="blocked",
                                 question="Which store?", options=["redis", "postgres"],
                                 question_kind="release")
    links_svc.create_link(db, a=work.id, b=wait.id, type_="dependency", project_id=project)
    items_svc.update_item(db, work.id, status="blocked")
    db.refresh(wait)
    ruling = rulings.recommend(db, wait.id, agent="GRPH-A9", option="postgres", reason="r",
                               nothing_recorded=True)["ruling"]
    return wait, ruling


def _answer(client, auth, wait, **body):
    r = client.post(f"/api/items/{wait.key}/answer", json=body, headers=auth)
    assert r.status_code == 200, r.text


def _summary_totals(client, headers, project):
    """The totals of `GET /api/projects/{id}/rulings/summary`, added up over its kinds."""
    r = client.get(f"/api/projects/{project}/rulings/summary", headers=headers)
    assert r.status_code == 200, r.text
    kinds = r.json()["kinds"]
    return {f: sum(k[f] for k in kinds)
            for f in ("recommendations", "accepted", "answered_differently", "passed_on")}


def _numbers(row):
    return {f: row["agreement"][f]
            for f in ("recommendations", "accepted", "answered_differently", "passed_on")}


def test_each_project_row_carries_only_its_own_numbers(client, auth, db, monkeypatch):
    """Two projects with different outcomes: each row equals that project's
    `/rulings/summary`, the server's totals are the two added up, and a member who can read
    one of them gets that one row with that project's numbers and nothing of the other.

    Sabotage: `list(all_rows)` for the per-project filter in `rulings.summary_many` -> an
    admin's rows each read the whole server's numbers and this test fails. Dropping the
    reader's project filter in `arbiter_status.status` -> the member gets the other project's
    row too and this test fails.
    """
    other = client.post("/api/projects", json={"name": "Other Project"}, headers=auth).json()["id"]
    # core: three recommendations, two accepted and one answered differently.
    for _ in range(2):
        wait, ruling = _recommended(db, monkeypatch, "core")
        _answer(client, auth, wait, accept_ruling=ruling["id"],
                question_version=ruling["question_version"])
    wait, _r = _recommended(db, monkeypatch, "core")
    _answer(client, auth, wait, option="redis")
    # other: three recommendations, one answered differently, one passed on, one still open.
    wait, _r = _recommended(db, monkeypatch, other)
    _answer(client, auth, wait, option="redis")
    wait, _r = _recommended(db, monkeypatch, other)
    waits.answer_wait(db, wait.key, choice="postgres", agent="GRPH-A5",
                      source={"kind": "session", "quote": "postgres"})
    _recommended(db, monkeypatch, other)
    expected = {
        "core": {"recommendations": 3, "accepted": 2, "answered_differently": 1, "passed_on": 0},
        other: {"recommendations": 3, "accepted": 0, "answered_differently": 1, "passed_on": 1}}
    for pid, want in expected.items():  # the stored rows, read as they are
        assert db.query(Ruling).filter(Ruling.project_id == pid,
                                       Ruling.kind == "recommend").count() == want["recommendations"]
        for o in ("accepted", "answered_differently", "passed_on"):
            assert db.query(Ruling).filter(Ruling.project_id == pid,
                                           Ruling.outcome == o).count() == want[o], (pid, o)

    admin = _status(client, auth)
    rows = {p["id"]: p for p in admin["projects"]}
    for pid, want in expected.items():
        assert _numbers(rows[pid]) == _summary_totals(client, auth, pid) == want, pid
    assert rows["core"]["agreement"]["agreement"] == 0.6667
    assert rows[other]["agreement"]["agreement"] == 0.0
    assert _numbers(admin["server"]) == {
        "recommendations": 6, "accepted": 2, "answered_differently": 2, "passed_on": 1}
    assert admin["server"]["agreement"]["agreement"] == 0.5

    member = _member(client)
    uid = db.scalar(select(User.id).where(User.email == "member@example.com"))
    db.add(Membership(user_id=uid, project_id=other, role="member", access="read"))
    db.commit()
    out = _status(client, member)
    assert [p["id"] for p in out["projects"]] == [other]
    assert _numbers(out["projects"][0]) == _summary_totals(client, member, other) == expected[other]
    assert out["projects"][0]["agreement"]["agreement"] == 0.0
    assert out["server"] is None and out["machines"] is None and out["last_failure"] is None
    assert client.get("/api/projects/core/rulings/summary", headers=member).status_code in (403, 404)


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
    # The second read is made five seconds later by the feed's clock: its rows carry
    # `age_seconds`, so whole rows are equal only when no second passes between the two reads.
    monkeypatch.setattr(triage, "utcnow", lambda: utcnow() + timedelta(seconds=5))
    f = client.get("/api/projects/core/triage", headers=auth).json()
    assert "arbiter" in f["failed_sources"]
    assert f["arbiter_not_coming"] is None
    assert on["rows"], "the seeded project has Triage rows, so the comparison is not of nothing"
    assert [(r["id"], r["kind"]) for r in f["rows"]] == [(r["id"], r["kind"]) for r in on["rows"]]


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


def _handed(db, title, project="core"):
    """A decision wait already handed to a person, so the arbiter may be started for it."""
    item = items_svc.create_item(db, project_id=project, title=title, status="blocked",
                                 question=f"{title}?", options=["a", "b"], question_kind="release")
    item.decision = {**item.decision, "needs_person_at": "2026-11-11T10:00:00+00:00"}
    db.commit()
    return item


def _start(db, item, *, ago):
    version = rulings.question_version(item)
    db.add(ArbiterStart(project_id=item.project_id, question_id=item.id, question_version=version,
                        started_at=utcnow() - timedelta(seconds=ago),
                        open_slot=f"{item.id}:{version}"))
    db.commit()


def test_looking_into_and_waiting_are_counted_apart_and_an_expired_start_is_not_looked_at(
        client, auth, db):
    _watch(client, auth, db)
    client.put("/api/settings/arbiter", json={"on": True}, headers=auth)
    first, second, third = (_handed(db, f"q{n}") for n in range(3))
    _start(db, first, ago=60)
    _start(db, second, ago=arbiter_starts.GIVE_UP_SECONDS + 60)
    server = _status(client, auth)["server"]
    # The expired start is given up by the read, so its question waits again.
    assert (server["looking_into"], server["waiting"]) == (1, 2)


def test_looking_into_ignores_an_expired_start_that_is_not_yet_settled(db, client, auth):
    q = _handed(db, "q")
    _start(db, q, ago=arbiter_starts.GIVE_UP_SECONDS + 60)
    assert arbiter_status._looking_into(db, ["core"], utcnow()) == set()


def test_a_member_gets_neither_count(client, auth, db):
    _watch(client, auth, db)
    client.put("/api/settings/arbiter", json={"on": True}, headers=auth)
    _start(db, _handed(db, "q"), ago=60)
    assert _status(client, _member(client))["server"] is None


def test_triage_carries_the_last_check_in_when_no_machine_is_checking_in(client, auth, db):
    client.put("/api/settings/arbiter", json={"on": True}, headers=auth)
    _watch(client, auth, db, "old", ago=7200)
    _watch(client, auth, db, "newer", ago=3600)
    got = client.get("/api/projects/core/triage", headers=auth).json()["arbiter_not_coming"]
    assert got["state"] == "not_checking_in"
    at = datetime.fromisoformat(got["last_checked_at"].replace("Z", "+00:00"))
    assert abs((utcnow() - at).total_seconds() - 3600) < 120
    assert "newer" not in str(got)
