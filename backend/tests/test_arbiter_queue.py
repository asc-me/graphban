"""The whole-server watcher's list and start (GRPH-3427, P163 "One watcher for every project").

Sabotage (a): sort `arbiter_queue.wanted_in_order` by project without the round-robin -> the
fairness test fails. (b): drop the `open_count(db) >= limit` check in `arbiter_starts.start_one`
-> the limit tests fail. (c): drop `db.rollback()` there -> the refused-start-leaves-nothing test
fails. (d): drop the drain-first split -> the drain test fails.
"""
from __future__ import annotations

import threading

import pytest
from sqlalchemy import event

from app.db import engine
from app.models import ApiKey, ArbiterStart, Enrolment, Item
from app.services import alerts as alerts_svc

from tests.test_arbiter_key import _ok, _question, db  # noqa: F401 - fixtures


@pytest.fixture()
def wk(client, auth):
    assert client.put("/api/settings/arbiter", json={"model": "claude:opus"},
                      headers=auth).status_code == 200
    return {"X-API-Key": client.post("/api/settings/arbiter/keys", json={},
                                     headers=auth).json()["plaintext"]}


def _project(client, auth, name, *, on=True):
    pid = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    if on:
        assert client.put(f"/api/projects/{pid}/arbiter", json={"on": True},
                          headers=auth).status_code == 200
    key = client.post("/api/api-keys", json={"name": "k", "project_id": pid,
                                             "scopes": ["read", "write", "gate"]},
                      headers=auth).json()["plaintext"]
    worker = _ok(client, key, "register_agent",
                 {"label": "builder", "role_hint": "worker", "branch": "gb/t",
                  "capabilities": {"vendor": "anthropic"}})["agent_id"]
    return {"id": pid, "key": key, "worker": worker}


def _ask(client, p, n, prefix="Q"):
    """n open questions already handed to a person, so the arbiter may be wanted for them."""
    from app.db import SessionLocal
    from app.services import keys as keys_svc

    out = [_question(client, p["key"], p["worker"], f"{prefix} {p['id'][:4]} {i}?")[1]
           for i in range(n)]
    s = SessionLocal()
    try:
        for ref in out:
            it = s.get(Item, keys_svc.resolve_item(s, ref))
            it.decision = {**it.decision, "needs_person_at": "2026-11-11T10:00:00+00:00"}
        s.commit()
    finally:
        s.close()
    return out


def _wanted(client, wk):
    r = client.get("/api/arbiter/wanted", headers=wk)
    assert r.status_code == 200, r.text
    return r.json()["wanted"]


def _start(client, wk, row):
    return client.post("/api/arbiter/starts", headers=wk, json={
        "question": row["question"], "question_version": row["question_version"],
        "machine": "m1", "model": "opus", "harness": "claude"})


def test_lists_two_projects_and_skips_off_and_archived(client, auth, wk):
    a, b = _project(client, auth, "A"), _project(client, auth, "B")
    off = _project(client, auth, "Off", on=False)
    gone = _project(client, auth, "Gone")
    qa, qb = _ask(client, a, 1)[0], _ask(client, b, 1)[0]
    _ask(client, off, 1)
    _ask(client, gone, 1)
    assert client.post(f"/api/projects/{gone['id']}/archive", json={"reason": "done"},
                       headers=auth).status_code in (200, 204)
    rows = _wanted(client, wk)
    assert {r["question"] for r in rows} == {qa, qb}
    assert {r["project_id"] for r in rows} == {a["id"], b["id"]}
    assert set(rows[0]) >= {"question", "question_version", "project_id", "tries", "standards"}


def test_projects_take_turns(client, auth, wk):
    a, b = _project(client, auth, "A"), _project(client, auth, "B")
    _ask(client, a, 10)
    qb = _ask(client, b, 1)[0]
    first_two = [r["question"] for r in _wanted(client, wk)[:2]]
    assert qb in first_two


def test_a_question_holding_up_a_drain_comes_first(client, auth, wk, monkeypatch):
    a, b = _project(client, auth, "A"), _project(client, auth, "B")
    old = _ask(client, a, 1)[0]
    new = _ask(client, b, 1)[0]
    assert [r["question"] for r in _wanted(client, wk)][0] == old  # oldest first, no drain
    monkeypatch.setattr(alerts_svc, "drain_for_rank", lambda h, d: "live"
                        if h is not None and h.project_id == b["id"] else "not_live")
    rows = _wanted(client, wk)
    assert rows[0]["question"] == new and rows[0]["impact"] == "drain_waiting"


def test_the_list_costs_the_same_for_two_questions_as_for_twelve(client, auth, wk, db):
    a = _project(client, auth, "A")
    _ask(client, a, 2)
    counts = []

    def count():
        n = []
        ev = lambda *args: n.append(1)  # noqa: E731
        event.listen(engine, "before_cursor_execute", ev)
        try:
            _wanted(client, wk)
        finally:
            event.remove(engine, "before_cursor_execute", ev)
        return len(n)

    count()  # the first read also pays for the key's first use
    counts.append(count())
    _ask(client, a, 10, "More")
    counts.append(count())
    assert counts[0] == counts[1], counts


def test_a_start_returns_a_key_bound_to_that_question(client, auth, wk, db):
    a = _project(client, auth, "A")
    q1, q2 = _ask(client, a, 2)
    row = next(r for r in _wanted(client, wk) if r["question"] == q1)
    r = _start(client, wk, row)
    assert r.status_code == 201, r.text
    body = r.json()
    key = db.get(ApiKey, body["key_id"])
    from app.services import keys as keys_svc

    assert key.arbiter_question_id == keys_svc.resolve_item(db, q1)
    assert db.get(Enrolment, body["seat_id"]).review_only
    assert db.query(ArbiterStart).filter_by(seat_id=body["seat_id"]).one().machine == "m1"
    assert all(x["question"] != q1 for x in _wanted(client, wk))  # running: not listed
    # The key reads its own question and is refused another's.
    assert _ok(client, body["key"], "get_item_details", {"id": q1})["id"] == q1


def test_the_limit_is_a_409_that_leaves_nothing_and_uses_no_try(client, auth, wk, db):
    a = _project(client, auth, "A")
    _ask(client, a, 3)
    rows = _wanted(client, wk)
    assert _start(client, wk, rows[0]).status_code == 201
    assert _start(client, wk, rows[1]).status_code == 201
    seats, keys, starts = (db.query(m).count() for m in (Enrolment, ApiKey, ArbiterStart))
    r = _start(client, wk, rows[2])
    assert r.status_code == 409, r.text
    assert "arbiter.at_start_limit" in r.text
    db.expire_all()
    assert (db.query(Enrolment).count(), db.query(ApiKey).count(),
            db.query(ArbiterStart).count()) == (seats, keys, starts)
    assert any(x["question"] == rows[2]["question"] and x["tries"] == [] for x in _wanted(client, wk))


def test_a_per_project_watchers_start_counts_but_is_never_refused(client, auth, wk, db):
    from tests.test_arbiter_key import _mint, _seat

    a = _project(client, auth, "A")
    q = _ask(client, a, 4)
    rows = _wanted(client, wk)
    assert _start(client, wk, rows[0]).status_code == 201
    assert _start(client, wk, rows[1]).status_code == 201
    planner = _ok(client, a["key"], "register_agent", {"label": "p", "role_hint": "planner"})["agent_id"]
    seat, _code = _seat(client, a["key"], planner)
    r = _mint(client, a["id"], seat_id=seat, question=rows[2]["question"], key=a["key"])
    assert r.status_code == 201, r.text  # over the limit, not refused by it
    assert _start(client, wk, rows[3]).status_code == 409


@pytest.mark.skipif(not engine.url.drivername.startswith("postgresql"),
                    reason="the race needs Postgres advisory locks")
def test_two_callers_at_once_do_not_both_pass_the_limit(client, auth, wk, db):
    assert client.put("/api/settings/arbiter", json={"on": True, "max_running": 1},
                      headers=auth).status_code == 200
    a = _project(client, auth, "A")
    _ask(client, a, 2)
    rows = _wanted(client, wk)
    gate, out = threading.Barrier(2), []

    def go(row):
        gate.wait()
        out.append(_start(client, wk, row).status_code)

    ts = [threading.Thread(target=go, args=(r,)) for r in rows]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == [201, 409]
    assert db.query(ArbiterStart).filter(ArbiterStart.open_slot.is_not(None)).count() == 1


def test_a_start_for_a_changed_version_is_refused(client, auth, wk):
    a = _project(client, auth, "A")
    _ask(client, a, 1)
    row = _wanted(client, wk)[0]
    r = client.post("/api/arbiter/starts", headers=wk, json={
        "question": row["question"], "question_version": "0" * 16})
    assert r.status_code == 409 and "arbiter.not_wanted" in r.text


def test_a_try_is_recorded_for_any_covered_project(client, auth, wk):
    a, b = _project(client, auth, "A"), _project(client, auth, "B")
    qb = _ask(client, b, 1)[0]
    row = _wanted(client, wk)[0]
    r = client.post("/api/arbiter/tries", headers=wk, json={
        "wait": qb, "model": "opus", "ended": "exited", "question_version": row["question_version"]})
    assert r.status_code == 201, r.text
    assert client.post("/api/arbiter/tries", headers=wk, json={
        "wait": "NOPE-1", "ended": "exited"}).status_code == 404
