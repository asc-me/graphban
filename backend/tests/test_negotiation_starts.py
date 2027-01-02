"""Starting an agent on a contract negotiation's turn (GRPH-3675, GRPH-P174).

The arbiter's watcher lists the waiting turns and asks for one start at a time; the server
holds the shared limit, the arbiter's model check, the pause and the give-up time.

Sabotage (a): make `arbiter_starts.shared_open_count` return `open_count(db)` only -> the
limit test fails. (b): drop the `_behind_arbiter` check in `negotiation_starts.start_one` ->
`test_a_start_waits_behind_an_arbiter_question` fails. (c): drop the `_turn_is_open` test in
`settle` -> `test_a_stored_turn_is_finished_whatever_the_process_did` fails.
"""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db import engine
from app.models import (ApiKey, ContractNegotiation, Enrolment, Item, NegotiationStart,
                        ProjectLink, User, utcnow)
from app.services import negotiation_questions as nq
from app.services import negotiations as neg_svc

from tests.test_arbiter_key import db  # noqa: F401 - fixture
from tests.test_arbiter_queue import _ask, _project, _start as _arbiter_start, wk  # noqa: F401
from tests.test_project_link_consent import _key as _link_key, _person as _link_person
from tests.test_project_link_consent import _project as _link_project

GIVE_UP = "negotiation.turn"


def _world(client, auth, db, n=1):
    """n links, each with a running negotiation on the `to` side's turn (one clause stored)."""
    a = client.post("/api/projects", json={"name": "Side A"}, headers=auth).json()["id"]
    out = []
    for i in range(n):
        b = client.post("/api/projects", json={"name": f"Side B{i}"}, headers=auth).json()["id"]
        link = ProjectLink(id=f"pjl_st{i}", from_project_id=a, to_project_id=b)
        db.add(link)
        db.commit()
        neg = neg_svc.start(db, link_id=link.id)
        neg.state = "running"
        db.commit()
        neg_svc.take_turn(db, negotiation_id=neg.id, side="from", new_clauses=[f"clause {i}"])
        out.append(neg.id)
    return out


def _watch(client, wk):
    assert client.put("/api/arbiter/watcher", headers=wk, json={
        "machine": "m1", "model": "opus", "check_every_seconds": 30}).status_code == 200


def _turns(client, wk):
    r = client.get("/api/arbiter/turns", headers=wk)
    assert r.status_code == 200, r.text
    return r.json()


def _go(client, wk, row, machine="m1"):
    return client.post("/api/arbiter/turns/starts", headers=wk, json={
        "negotiation": row["negotiation_id"], "side": row["side"], "round": row["round"],
        "machine": machine, "model": "opus", "harness": "claude"})


def _end(client, wk, start_id, ended="exited", **kw):
    r = client.post("/api/arbiter/turns/tries", headers=wk,
                    json={"start_id": start_id, "ended": ended, **kw})
    assert r.status_code == 201, r.text
    return r.json()


def _counts(db):
    db.expire_all()
    return (db.query(NegotiationStart).count(), db.query(Enrolment).count(),
            db.query(ApiKey).count())


def _age(db, start_id, minutes=21):
    db.query(NegotiationStart).filter(NegotiationStart.id == start_id).update(
        {"started_at": utcnow() - timedelta(minutes=minutes)})
    db.commit()


def test_lists_waiting_turns_oldest_first_with_the_model_and_includes_arbiter_off(
        client, auth, db, wk):
    _watch(client, wk)
    first, second = _world(client, auth, db, 2)
    db.get(ContractNegotiation, first).updated_at = utcnow()
    db.get(ContractNegotiation, second).updated_at = utcnow() - timedelta(hours=1)
    db.commit()
    out = _turns(client, wk)
    assert out["model"] == "claude:opus"
    assert [t["negotiation_id"] for t in out["turns"]] == [second, first]
    assert all(t["side"] == "to" and t["round"] == 1 and t["can_start"] for t in out["turns"])
    started = _go(client, wk, out["turns"][0])
    assert started.status_code == 201, started.text
    assert [t["negotiation_id"] for t in _turns(client, wk)["turns"]] == [first]


def test_a_start_makes_the_seat_and_the_sides_key_together(client, auth, db, wk):
    _watch(client, wk)
    [neg] = _world(client, auth, db)
    r = _go(client, wk, _turns(client, wk)["turns"][0])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["enrolment_code"] and body["key"] and body["side"] == "to"
    [row] = db.query(NegotiationStart).all()
    assert (row.seat_id, row.key_id, row.open_slot) == (
        body["seat_id"], body["key_id"], f"{neg}:to:1")
    key = db.get(ApiKey, body["key_id"])
    assert (key.negotiation_id, key.negotiation_side, key.negotiation_round) == (neg, "to", 1)
    again = _go(client, wk, {"negotiation_id": neg, "side": "to", "round": 1})
    assert again.status_code == 409 and "one_start_per_turn" in again.text


def test_a_refused_start_leaves_no_seat_key_or_start(client, auth, db, wk):
    _watch(client, wk)
    [neg] = _world(client, auth, db)
    row = _turns(client, wk)["turns"][0]
    before = _counts(db)
    stale = client.post("/api/arbiter/turns/starts", headers=wk, json={
        "negotiation": neg, "side": "to", "round": 0, "machine": "m1", "model": "opus",
        "harness": "claude"})
    wrong_side = client.post("/api/arbiter/turns/starts", headers=wk, json={
        "negotiation": neg, "side": "from", "round": 1, "machine": "m1", "model": "opus",
        "harness": "claude"})
    weak = client.post("/api/arbiter/turns/starts", headers=wk, json={
        "negotiation": neg, "side": "to", "round": 1, "machine": "m1", "model": "haiku",
        "harness": "claude"})
    assert [r.status_code for r in (stale, wrong_side, weak)] == [409, 409, 409]
    assert "negotiation.not_this_turn" in stale.text
    assert "arbiter.model_below_frontier" in weak.text
    assert _counts(db) == before
    assert _turns(client, wk)["turns"][0]["negotiation_id"] == row["negotiation_id"]


def test_the_limit_counts_arbiter_and_negotiation_starts_together(client, auth, db, wk):
    _watch(client, wk)
    p = _project(client, auth, "Asks")
    q = _ask(client, p, 1)[0]
    [neg] = _world(client, auth, db)
    assert client.put("/api/settings/arbiter", json={"max_running": 1},
                      headers=auth).status_code == 200
    wanted = client.get("/api/arbiter/wanted", headers=wk).json()["wanted"]
    assert wanted[0]["question"] == q or wanted
    assert _arbiter_start(client, wk, wanted[0]).status_code == 201  # the one place is taken
    refused = _go(client, wk, _turns(client, wk)["turns"][0])
    assert refused.status_code == 409 and "arbiter.at_start_limit" in refused.text
    assert db.query(NegotiationStart).count() == 0


def test_a_running_negotiation_agent_takes_a_place_from_the_arbiter(client, auth, db, wk):
    _watch(client, wk)
    _world(client, auth, db)
    assert client.put("/api/settings/arbiter", json={"max_running": 1},
                      headers=auth).status_code == 200
    assert _go(client, wk, _turns(client, wk)["turns"][0]).status_code == 201
    p = _project(client, auth, "Asks")
    _ask(client, p, 1)
    wanted = client.get("/api/arbiter/wanted", headers=wk).json()["wanted"]
    refused = _arbiter_start(client, wk, wanted[0])
    assert refused.status_code == 409 and "arbiter.at_start_limit" in refused.text


def test_a_start_waits_behind_an_arbiter_question(client, auth, db, wk):
    _watch(client, wk)
    p = _project(client, auth, "Asks")
    _ask(client, p, 1)
    _world(client, auth, db)
    turn = _turns(client, wk)["turns"][0]
    assert turn["can_start"] is False and turn["why"]["reason"] == "behind_arbiter"
    before = _counts(db)
    r = _go(client, wk, turn)
    assert r.status_code == 409 and "negotiation.behind_arbiter" in r.text
    assert _counts(db) == before


@pytest.mark.skipif(not engine.url.drivername.startswith("postgresql"),
                    reason="the race needs Postgres advisory locks")
def test_two_callers_at_once_never_pass_the_shared_limit(client, auth, db, wk):
    _watch(client, wk)
    _world(client, auth, db, 2)
    assert client.put("/api/settings/arbiter", json={"max_running": 1},
                      headers=auth).status_code == 200
    rows = _turns(client, wk)["turns"]
    gate, out = threading.Barrier(2), []

    def go(row):
        gate.wait()
        out.append(_go(client, wk, row).status_code)

    threads = [threading.Thread(target=go, args=(r,)) for r in rows]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(out) == [201, 409]
    assert db.query(NegotiationStart).filter(NegotiationStart.open_slot.is_not(None)).count() == 1


def test_the_reason_nothing_is_running_is_named_and_clears(client, auth, db, wk):
    [neg] = _world(client, auth, db)
    fresh = client.put("/api/settings/arbiter", json={"model": ""}, headers=auth)
    # no machine has reported yet
    turn = _turns(client, wk)["turns"][0]
    assert turn["why"]["reason"] in ("no_model", "no_machine"), fresh.text
    if turn["why"]["reason"] == "no_model":
        assert client.put("/api/settings/arbiter", json={"model": "claude:opus"},
                          headers=auth).status_code == 200
        turn = _turns(client, wk)["turns"][0]
    assert turn["why"]["reason"] == "no_machine" and "no machine" in turn["why"]["text"]
    _watch(client, wk)
    assert _turns(client, wk)["turns"][0]["why"] is None
    for reason in ("out_of_quota", "signed_out"):
        start = _go(client, wk, _turns(client, wk)["turns"][0]).json()["start_id"]
        at = (utcnow() + timedelta(hours=2)).isoformat()
        assert _end(client, wk, start, reason, reset_at=at)["counted"] is False
        why = _turns(client, wk)["turns"][0]["why"]
        assert why["reason"] == reason and (
            "m1" in why["text"] if reason == "signed_out" else "out of quota" in why["text"])
        refused = _go(client, wk, _turns(client, wk)["turns"][0])
        assert refused.status_code == 409 and "arbiter.paused" in refused.text
        db.expire_all()
        from app.models import ArbiterPause
        db.query(ArbiterPause).delete()  # the time passes: the pause clears
        db.commit()
        assert _turns(client, wk)["turns"][0]["why"] is None
    assert db.query(NegotiationStart).filter(NegotiationStart.ending.in_(
        ["exited", "timed_out", "failed_to_start", "gave_up"])).count() == 0  # no try used
    view = neg_svc.view(db, negotiation_id=neg, side="to")
    assert view["not_running"] is None


def test_a_turn_past_twenty_minutes_is_given_up_and_the_second_failure_tells_a_person_once(
        client, auth, db, wk):
    _watch(client, wk)
    [neg] = _world(client, auth, db)
    first = _go(client, wk, _turns(client, wk)["turns"][0]).json()["start_id"]
    _age(db, first)
    row = _turns(client, wk)["turns"][0]  # reading the turns gives the old start up
    db.expire_all()
    assert db.get(NegotiationStart, first).ending == "gave_up" and row["can_start"]
    assert _counts(db)[0] == 1
    second = _go(client, wk, row).json()["start_id"]
    told = _end(client, wk, second, "exited", detail="crashed")
    assert told["counted"] is True and told["told_person"] is True
    db.expire_all()
    link = db.get(ProjectLink, db.get(ContractNegotiation, neg).link_id)
    mine = nq.for_project(db, link.from_project_id)
    theirs = nq.for_project(db, link.to_project_id)
    assert len(mine) == 1 and [i.id for i in mine] == [i.id for i in theirs]
    assert mine[0].decision["options"] == ["Try again"]
    # No third agent, and no second question.
    turn = _turns(client, wk)["turns"][0]
    assert turn["can_start"] is False and turn["why"]["reason"] == "needs_person"
    refused = _go(client, wk, turn)
    assert refused.status_code == 409 and "negotiation.needs_person" in refused.text
    assert db.query(Item).filter(Item.title.like("Contract negotiation: the agents%")).count() == 1
    assert neg_svc.view(db, negotiation_id=neg, side="to")["not_running"]["reason"] == \
        "needs_person"


def test_an_agent_that_dies_leaves_earlier_turns_saved_and_the_turn_open(client, auth, db, wk):
    _watch(client, wk)
    [neg] = _world(client, auth, db)
    before = len(neg_svc.turns(db, neg))
    start = _go(client, wk, _turns(client, wk)["turns"][0]).json()["start_id"]
    out = _end(client, wk, start, "exited", detail="process died")
    assert out["counted"] is True and out["told_person"] is False
    db.expire_all()
    assert len(neg_svc.turns(db, neg)) == before
    row = _turns(client, wk)["turns"][0]
    assert (row["negotiation_id"], row["side"], row["round"]) == (neg, "to", 1)
    assert _go(client, wk, row).status_code == 201  # another agent takes the open turn


def test_a_stored_turn_is_finished_whatever_the_process_did(client, auth, db, wk):
    _watch(client, wk)
    [neg] = _world(client, auth, db)
    start = _go(client, wk, _turns(client, wk)["turns"][0]).json()["start_id"]
    clause = neg_svc.clauses(db, neg)[0]
    neg_svc.take_turn(db, negotiation_id=neg, side="to",
                      answers=[{"clause_id": clause.id, "verb": "accept"}])
    out = _end(client, wk, start, "exited", detail="crashed after saving")
    assert out["counted"] is False
    db.expire_all()
    assert db.get(NegotiationStart, start).ending == "taken"
    assert db.query(Item).filter(Item.title.like("Contract negotiation: the agents%")).count() == 0


def test_only_the_watcher_key_reaches_the_turn_routes(client, auth, db, wk):
    plain = client.post("/api/api-keys", json={"name": "k", "project_id": "core",
                        "scopes": ["read", "write"]}, headers=auth).json()["plaintext"]
    for method, path in (("get", "/api/arbiter/turns"), ("post", "/api/arbiter/turns/starts"),
                         ("post", "/api/arbiter/turns/tries")):
        r = getattr(client, method)(path, headers={"X-API-Key": plain})
        assert r.status_code == 403, (path, r.text)


# ── Answering Try again after two failures (GRPH-3771) ───────────────────────────────

def _two_owner_world(client, auth, db):
    """A live link with one clause and one running negotiation on the to side's turn, with
    separate owners of the linking and linked projects."""
    a = _link_project(client, auth, "TryLinker")
    b = _link_project(client, auth, "TryLinked")
    link = ProjectLink(id="pjl_try", from_project_id=a, to_project_id=b)
    db.add(link)
    db.commit()
    neg = neg_svc.start(db, link_id=link.id)
    neg.state = "running"
    db.commit()
    neg_svc.take_turn(db, negotiation_id=neg.id, side="from", new_clauses=["pay in 30 days"])
    oa, ua = _link_person(a, "owner")
    ob, ub = _link_person(b, "owner")
    return {"a": a, "b": b, "link": link.id, "neg": neg.id,
            "oa": oa, "ob": ob, "ua": ua, "ub": ub}


def _open_failures(client, wk, w):
    """Two failed starts on the open turn, leaving one open question."""
    turn = _turns(client, wk)["turns"][0]
    assert turn["negotiation_id"] == w["neg"]
    first = _go(client, wk, turn)
    assert first.status_code == 201, first.text
    assert _end(client, wk, first.json()["start_id"], "exited", detail="one")["told_person"] is False
    second = _go(client, wk, turn)
    assert second.status_code == 201, second.text
    assert _end(client, wk, second.json()["start_id"], "exited", detail="two")["told_person"] is True
    return turn


def _answer_link(client, w, headers, **body):
    return client.post(f"/api/project-links/{w['link']}/negotiation/answer",
                       json=body, headers=headers)


def _last_start_succeeds(client, wk, w):
    turn = _turns(client, wk)["turns"][0]
    assert turn["negotiation_id"] == w["neg"] and turn["can_start"] is True, turn
    r = _go(client, wk, turn)
    assert r.status_code == 201, r.text
    return r.json()


def _question_rows(db, w):
    db.expire_all()
    return nq.for_project(db, w["a"])


@pytest.mark.parametrize("which", ["oa", "ob"])
def test_an_owner_of_either_project_answers_try_again_on_the_link(
        client, auth, db, wk, which):
    _watch(client, wk)
    w = _two_owner_world(client, auth, db)
    _open_failures(client, wk, w)
    qid = _question_rows(db, w)[0].id
    r = _answer_link(client, w, w[which], option="Try again")
    assert r.status_code == 200, r.text
    assert r.json()["clause_id"] is None
    db.expire_all()
    q = db.get(Item, qid)
    assert q.status == "done" and q.decision["answer"]["choice"] == "Try again"
    assert _question_rows(db, w) == []
    _last_start_succeeds(client, wk, w)


def test_a_writer_a_stranger_a_key_and_an_agent_are_refused(client, auth, db, wk):
    _watch(client, wk)
    w = _two_owner_world(client, auth, db)
    _open_failures(client, wk, w)
    writer, _ = _link_person(w["a"], "member", "write")
    r = _answer_link(client, w, writer, option="Try again")
    assert r.status_code == 403, r.text
    other = _link_project(client, auth, "TryElsewhere")
    stranger, _ = _link_person(other, "owner")
    r = _answer_link(client, w, stranger, option="Try again")
    assert r.status_code in (403, 404), r.text
    key = _link_key(client, auth, w["a"])
    r = client.post(f"/api/project-links/{w['link']}/negotiation/answer",
                    json={"option": "Try again"}, headers={"X-API-Key": key})
    assert r.status_code == 401, r.text
    q = _question_rows(db, w)[0]
    mcp = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "answer_wait", "arguments": {"wait": q.key, "option": "Try again"}}},
        headers={"X-API-Key": key})
    assert mcp.status_code == 200, mcp.text
    assert mcp.json()["result"].get("isError") is True, mcp.json()
    assert len(_question_rows(db, w)) == 1
    assert _answer_link(client, w, w["oa"], option="Try again").status_code == 200


def test_after_try_again_two_more_failures_ask_again_once(client, auth, db, wk):
    _watch(client, wk)
    w = _two_owner_world(client, auth, db)
    _open_failures(client, wk, w)
    assert _answer_link(client, w, w["oa"], option="Try again").status_code == 200
    turn = _turns(client, wk)["turns"][0]
    start = _go(client, wk, turn).json()["start_id"]
    first = _end(client, wk, start, "exited", detail="after 1")
    assert first["counted"] is True and first["told_person"] is False
    turn = _turns(client, wk)["turns"][0]
    start = _go(client, wk, turn).json()["start_id"]
    second = _end(client, wk, start, "exited", detail="after 2")
    assert second["counted"] is True and second["told_person"] is True
    assert len(_question_rows(db, w)) == 1
    db.expire_all()
    total = [it for it in db.scalars(select(Item))
             if "contract-clause" in (it.tags or [])
             and ((it.decision or {}).get("negotiation") or {}).get("cause") == "agent_failed"]
    assert len(total) == 2
    turn = _turns(client, wk)["turns"][0]
    assert turn["can_start"] is False and turn["why"]["reason"] == "needs_person"


def test_editing_the_answered_ticket_does_not_change_failures_count(client, auth, db, wk):
    _watch(client, wk)
    w = _two_owner_world(client, auth, db)
    _open_failures(client, wk, w)
    key = _question_rows(db, w)[0].key
    assert _answer_link(client, w, w["oa"], option="Try again").status_code == 200
    turn = _turns(client, wk)["turns"][0]
    start = _go(client, wk, turn).json()["start_id"]
    assert _end(client, wk, start, "exited", detail="first new")["told_person"] is False
    edited = client.patch(f"/api/items/{key}", json={"description": "edited after answer"},
                          headers=w["oa"])
    assert edited.status_code == 200, edited.text
    turn = _turns(client, wk)["turns"][0]
    start = _go(client, wk, turn).json()["start_id"]
    assert _end(client, wk, start, "exited", detail="second new")["told_person"] is True
    assert len(_question_rows(db, w)) == 1


def _feed_ids(client, project_id, headers):
    r = client.get(f"/api/projects/{project_id}/triage", headers=headers)
    assert r.status_code == 200, r.text
    return {row["id"]: row for row in r.json()["rows"]}


def test_triage_in_both_projects_leads_to_an_answer_that_works(client, auth, db, wk):
    _watch(client, wk)
    w = _two_owner_world(client, auth, db)
    _open_failures(client, wk, w)
    q = _question_rows(db, w)[0]
    linking = _feed_ids(client, w["a"], w["oa"])[q.key]
    assert linking["kind"] == "blocker"
    assert linking["decision"]["options"] == ["Try again"]
    # The linking project's Triage posts to the ordinary answer route.
    r = client.post(f"/api/items/{q.key}/answer", json={"option": "Try again"}, headers=w["oa"])
    assert r.status_code == 200, r.text
    _last_start_succeeds(client, wk, w)


def test_linked_project_triage_row_names_the_link_answer(client, auth, db, wk):
    _watch(client, wk)
    w = _two_owner_world(client, auth, db)
    _open_failures(client, wk, w)
    q = _question_rows(db, w)[0]
    row = _feed_ids(client, w["b"], w["ob"])[q.key]
    assert row["kind"] == "negotiation_question"
    assert row["link_id"] == w["link"] and row["clause_id"] is None
    assert "Try again" in row["next_step"]
    r = _answer_link(client, w, w["ob"], option="Try again")
    assert r.status_code == 200, r.text
    _last_start_succeeds(client, wk, w)


def test_stopping_the_negotiation_closes_the_question(client, auth, db, wk):
    _watch(client, wk)
    w = _two_owner_world(client, auth, db)
    _open_failures(client, wk, w)
    q = _question_rows(db, w)[0]
    key, qid = q.key, q.id
    assert key in _feed_ids(client, w["a"], w["oa"])
    assert key in _feed_ids(client, w["b"], w["ob"])
    r = client.delete(f"/api/projects/{w['a']}/links/{w['link']}", headers=w["oa"])
    assert r.status_code == 200, r.text
    assert _question_rows(db, w) == [] and nq.for_project(db, w["b"]) == []
    assert key not in _feed_ids(client, w["a"], w["oa"])
    assert key not in _feed_ids(client, w["b"], w["ob"])
    db.expire_all()
    closed = db.get(Item, qid)
    assert closed.status == "done"
    assert (closed.decision or {}).get("answer", {}).get("closed") is True


def test_a_taken_turn_closes_the_question(client, auth, db, wk):
    _watch(client, wk)
    w = _two_owner_world(client, auth, db)
    _open_failures(client, wk, w)
    q = _question_rows(db, w)[0]
    key, qid = q.key, q.id
    clause = neg_svc.clauses(db, w["neg"])[0]
    neg_svc.take_turn(db, negotiation_id=w["neg"], side="to",
                      answers=[{"clause_id": clause.id, "verb": "accept"}])
    assert _question_rows(db, w) == [] and nq.for_project(db, w["b"]) == []
    assert key not in _feed_ids(client, w["a"], w["oa"])
    assert key not in _feed_ids(client, w["b"], w["ob"])
    db.expire_all()
    closed = db.get(Item, qid)
    assert closed.status == "done"
    assert (closed.decision or {}).get("answer", {}).get("closed") is True
