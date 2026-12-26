"""Agreement numbers (GRPH-3112, GRPH-P153 "Agreement numbers").

`GET /api/projects/{id}/rulings/summary`, from `rulings.summary`: per question kind, what was
done with the arbiter's recommendations, read from the stored rows as they are.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import event

from app.db import SessionLocal, engine
from app.models import Item, Ruling, utcnow
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import rulings, waits


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _wait(db, *, kind=None, options=("redis", "postgres"), project="core"):
    original = items_svc.create_item(db, project_id=project, title="feature", status="in_progress")
    original.claimed_by, original.claimed_at = "GRPH-A1", utcnow()
    extra = {"question_kind": kind} if kind else {}
    wait = items_svc.create_item(db, project_id=project, title="which store?", status="blocked",
                                 question="Which store?", options=list(options), **extra)
    links_svc.create_link(db, a=original.id, b=wait.id, type_="dependency", project_id=project)
    items_svc.update_item(db, original.id, status="blocked")
    db.refresh(wait)
    return wait


def _rec(db, wait, monkeypatch, *, answer_first=False, kind="recommend", option="postgres"):
    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: answer_first)
    if kind == "decline":
        return rulings.recommend(db, wait.id, agent="GRPH-A9", kind="decline",
                                 reason="a person's call")["ruling"]
    return rulings.recommend(db, wait.id, agent="GRPH-A9", option=option, reason="r",
                             nothing_recorded=True)["ruling"]


def _answer(client, auth, wait, **body):
    res = client.post(f"/api/items/{wait.key}/answer", json=body, headers=auth)
    assert res.status_code == 200, res.text
    return res


def _kind(out, kind):
    return next(k for k in out["kinds"] if k["kind"] == kind)


def _get(client, auth, project="core"):
    res = client.get(f"/api/projects/{project}/rulings/summary", headers=auth)
    assert res.status_code == 200, res.text
    return res.json()


def test_the_counts_for_each_kind_match_the_stored_outcomes(client, auth, db, monkeypatch):
    """The summary gives the counts for each kind, and they match the stored outcomes."""
    a = _wait(db, kind="release")
    ra = _rec(db, a, monkeypatch)
    _answer(client, auth, a, accept_ruling=ra["id"], question_version=ra["question_version"])
    b = _wait(db, kind="release")
    _rec(db, b, monkeypatch)
    _answer(client, auth, b, option="redis")
    c = _wait(db, kind="release")
    _rec(db, c, monkeypatch)
    waits.answer_wait(db, c.key, choice="postgres", agent="GRPH-A5",
                      source={"kind": "session", "quote": "postgres"})
    d = _wait(db, kind="release")
    _rec(db, d, monkeypatch)                        # still open
    e = _wait(db, kind="release")
    _rec(db, e, monkeypatch, kind="decline")       # declined: never an outcome
    f = _wait(db, kind="scope")
    _rec(db, f, monkeypatch)
    _answer(client, auth, f, option="redis")

    out = _get(client, auth)
    release = _kind(out, "release")
    stored = {o: db.query(Ruling).join(Item, Item.id == Ruling.item_id).filter(
        Ruling.outcome == o, Item.id.in_([a.id, b.id, c.id, d.id, e.id])).count()
        for o in rulings.OUTCOMES}
    assert {o: release[o] for o in rulings.OUTCOMES} == stored == {
        "accepted": 1, "answered_differently": 1, "passed_on": 1}
    assert (release["recommendations"], release["declined"], release["open"],
            release["out_of_date"]) == (4, 1, 1, 0)
    assert release["agreement"] == 0.5
    assert release["middle_seconds"] is not None and release["middle_seconds"] >= 0
    scope = _kind(out, "scope")
    assert (scope["recommendations"], scope["answered_differently"], scope["agreement"]) == (
        1, 1, 0.0)
    assert out["decides_nothing"] == rulings.DECIDES_NOTHING
    assert "do not let the arbiter decide anything" in out["decides_nothing"]


def test_answers_that_were_passed_on_are_left_out_of_the_accepted_share(
        client, auth, db, monkeypatch):
    """Answers that were passed on are left out of the accepted share."""
    a = _wait(db, kind="priority")
    ra = _rec(db, a, monkeypatch)
    _answer(client, auth, a, accept_ruling=ra["id"])
    for _ in range(3):
        w = _wait(db, kind="priority")
        _rec(db, w, monkeypatch)
        waits.answer_wait(db, w.key, choice="redis", agent="GRPH-A5",
                          source={"kind": "session", "quote": "redis"})
    k = _kind(_get(client, auth), "priority")
    assert (k["accepted"], k["passed_on"], k["agreement"]) == (1, 3, 1.0)
    # passed on alone: no answers either way, no percentage
    only = _wait(db, kind="merge-order")
    _rec(db, only, monkeypatch)
    waits.answer_wait(db, only.key, choice="redis", agent="GRPH-A5",
                      source={"kind": "session", "quote": "redis"})
    m = _kind(_get(client, auth), "merge-order")
    assert (m["passed_on"], m["agreement"]) == (1, None)


def test_questions_answered_before_the_recommendation_was_shown_are_counted_separately(
        client, auth, db, monkeypatch):
    """Questions answered before the recommendation was shown are counted separately, with their own share of agreement."""
    seen = _wait(db, kind="send-back")
    r = _rec(db, seen, monkeypatch)
    _answer(client, auth, seen, accept_ruling=r["id"])
    first_same = _wait(db, kind="send-back")
    _rec(db, first_same, monkeypatch, answer_first=True)
    _answer(client, auth, first_same, option="postgres")
    first_diff = _wait(db, kind="send-back")
    _rec(db, first_diff, monkeypatch, answer_first=True)
    _answer(client, auth, first_diff, option="redis")
    first_open = _wait(db, kind="send-back")
    _rec(db, first_open, monkeypatch, answer_first=True)   # hidden, still open

    k = _kind(_get(client, auth), "send-back")
    assert (k["accepted"], k["answered_differently"], k["open"]) == (2, 1, 1)
    assert round(k["agreement"], 4) == round(2 / 3, 4)
    assert k["answer_first"] == {"accepted": 1, "answered_differently": 1, "passed_on": 0,
                                 "agreement": 0.5}


def test_a_kind_with_no_recommendations_is_shown_as_having_none_with_no_percentage(
        client, auth, db):
    """A kind with no recommendations is shown as having none, with no percentage."""
    out = _get(client, auth)
    assert [k["kind"] for k in out["kinds"]] == list(waits.QUESTION_KINDS)
    for k in out["kinds"]:
        assert k["recommendations"] == 0 and k["agreement"] is None
        assert k["answer_first"]["agreement"] is None and k["middle_seconds"] is None


def test_an_older_version_is_out_of_date_never_open(client, auth, db, monkeypatch):
    w = _wait(db, kind="scope")
    _rec(db, w, monkeypatch)
    row = db.get(Item, w.id)
    row.decision = {**row.decision, "question": "Which store, now?"}
    db.commit()
    k = _kind(_get(client, auth), "scope")
    assert (k["recommendations"], k["open"], k["out_of_date"]) == (1, 0, 1)


def test_a_question_with_no_kind_counts_as_other(client, auth, db, monkeypatch):
    w = _wait(db)
    _rec(db, w, monkeypatch)
    assert _kind(_get(client, auth), "other")["open"] == 1


def test_undoing_an_answer_takes_it_out_of_the_counts(client, auth, db, monkeypatch):
    w = _wait(db, kind="release")
    r = _rec(db, w, monkeypatch, answer_first=True)
    _answer(client, auth, w, option="postgres")
    assert _kind(_get(client, auth), "release")["answer_first"]["accepted"] == 1
    assert client.post(f"/api/items/{w.key}/undo", headers=auth).status_code == 200
    k = _kind(_get(client, auth), "release")
    assert (k["accepted"], k["open"], k["answer_first"]["accepted"]) == (0, 1, 0)
    assert db.get(Ruling, r["id"]) is not None


def test_the_middle_time_runs_from_the_question_to_the_answer(client, auth, db, monkeypatch):
    spans = (60, 600, 6000)
    for span in spans:
        w = _wait(db, kind="priority")
        _rec(db, w, monkeypatch)
        row = db.get(Item, w.id)
        row.created_at = utcnow() - timedelta(seconds=span)
        db.commit()
        _answer(client, auth, w, option="redis")
    mid = _kind(_get(client, auth), "priority")["middle_seconds"]
    assert 590 <= mid <= 620


def test_the_summary_leaks_no_text_of_a_hidden_recommendation(client, auth, db, monkeypatch):
    w = _wait(db, kind="scope", options=("alpha-secret", "beta"))
    _rec(db, w, monkeypatch, answer_first=True, option="alpha-secret")
    res = client.get("/api/projects/core/rulings/summary", headers=auth)
    assert "alpha-secret" not in res.text and "Which store" not in res.text
    assert w.key not in res.text


def test_one_statement_per_table_however_many_rulings(client, auth, db, monkeypatch):
    for _ in range(6):
        _rec(db, _wait(db, kind="scope"), monkeypatch)
    seen: list[str] = []

    def count(conn, cursor, statement, *a):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        s = SessionLocal()
        try:
            rulings.summary(s, "core")
        finally:
            s.close()
    finally:
        event.remove(engine, "before_cursor_execute", count)
    selects = [q for q in seen if q.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 2, selects


def test_an_api_key_reads_only_a_project_it_can_read(client, auth, db):
    mine = client.post("/api/projects", json={"name": "Summed"}, headers=auth).json()["id"]
    other = client.post("/api/projects", json={"name": "Not summed"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "reader", "project_id": mine,
                                             "scopes": ["read"]},
                      headers=auth).json()["plaintext"]
    ok = client.get(f"/api/projects/{mine}/rulings/summary", headers={"X-API-Key": key})
    assert ok.status_code == 200, ok.text
    assert ok.json()["project_id"] == mine
    refused = client.get(f"/api/projects/{other}/rulings/summary", headers={"X-API-Key": key})
    assert refused.status_code == 404
    assert client.get(f"/api/projects/{mine}/rulings/summary").status_code == 401
