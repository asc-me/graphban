"""A record of each arbiter start: one open start per question version (GRPH-3425, P163).

The start is written in the transaction that mints the arbiter's key. A refusal is a 409 (a 403
would leave the question to the person for good in an installed watcher, GRPH-3214) and costs
no try. A start with no ending is given up after 20 minutes and counts as one try.

Sabotage (a): drop the `open_start` check and the unique `open_slot` in `arbiter_starts.begin`
-> a second mint succeeds; `test_a_second_start_on_a_running_question_is_a_409_naming_the_rule`
fails. (b): drop the `arbiter_is_on` check -> the two turned-off tests fail. (c): drop the
`late` branch in `rulings.record_try` -> the late ending adds a second try.
"""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from app.db import engine
from app.models import ApiKey, ArbiterStart, Item, utcnow
from app.services import arbiter_starts, rulings

from tests.test_arbiter_key import (  # noqa: F401 - fixtures
    _mint, _ok, _question, _recommend, _register, _seat, db, fleet, other_proj, proj,
    watcher_key,
)

RULE = arbiter_starts.ONE_START_RULE


@pytest.fixture()
def q(client, watcher_key, fleet):
    _item, wait = _question(client, watcher_key, fleet["worker"])
    return wait


def _start(client, proj, watcher_key, fleet, wait):
    seat_id, code = _seat(client, watcher_key, fleet["planner"])
    r = _mint(client, proj, seat_id=seat_id, question=wait, key=watcher_key)
    return seat_id, code, r


def _item(db, wait):
    db.expire_all()
    return db.get(Item, wait)


def _tries(db, wait):
    return list((_item(db, wait).decision or {}).get("arbiter_tries") or [])


def _age(db, seat_id, minutes=21):
    db.query(ArbiterStart).filter(ArbiterStart.seat_id == seat_id).update(
        {"started_at": utcnow() - timedelta(minutes=minutes)})
    db.commit()


def _end(client, watcher_key, proj, wait, seat, ended="timed_out"):
    r = client.post(f"/api/projects/{proj}/arbiter/tries", headers={"X-API-Key": watcher_key},
                    json={"wait": wait, "model": "opus", "ended": ended, "seat": seat})
    assert r.status_code == 201, r.text
    return r.json()


def test_a_start_is_recorded_with_the_key(client, proj, watcher_key, fleet, q, db):
    seat, _code, r = _start(client, proj, watcher_key, fleet, q)
    assert r.status_code == 201, r.text
    [row] = db.query(ArbiterStart).all()
    assert (row.seat_id, row.question_id, row.ending) == (seat, q, None)
    assert row.open_slot and row.question_version == rulings.question_version(_item(db, q))


def test_a_second_start_on_a_running_question_is_a_409_naming_the_rule(
        client, proj, watcher_key, fleet, q, db):
    _start(client, proj, watcher_key, fleet, q)
    keys = db.query(ApiKey).count()
    _seat2, _c, r = _start(client, proj, watcher_key, fleet, q)
    assert r.status_code == 409, r.text
    assert RULE in r.text
    db.expire_all()
    assert db.query(ApiKey).count() == keys and db.query(ArbiterStart).count() == 1
    # Neither a try used nor the question left to the person.
    assert _tries(db, q) == []
    assert "arbiter_left_to_person" not in (_item(db, q).decision or {})
    # And it is not offered by the wanted list while the first runs.
    assert q not in [w["id"] for w in rulings.wanted(db, proj)] \
        and _item(db, q).key not in [w["id"] for w in rulings.wanted(db, proj)]


@pytest.mark.parametrize("mode", ["off", "follow"])
def test_a_start_after_the_arbiter_was_turned_off_is_a_409_and_mints_nothing(
        client, auth, proj, watcher_key, fleet, q, db, mode):
    assert client.put(f"/api/projects/{proj}/arbiter", json={"mode": mode},
                      headers=auth).status_code == 200
    keys = db.query(ApiKey).count()
    _seat1, _c, r = _start(client, proj, watcher_key, fleet, q)
    assert r.status_code == 409, r.text
    assert arbiter_starts.TURNED_OFF_RULE in r.text
    db.expire_all()
    assert db.query(ApiKey).count() == keys and db.query(ArbiterStart).count() == 0
    assert _tries(db, q) == [] and "arbiter_left_to_person" not in (_item(db, q).decision or {})


def test_a_start_with_no_ending_is_given_up_and_counts_one_try(
        client, proj, watcher_key, fleet, q, db):
    seat, _c, r = _start(client, proj, watcher_key, fleet, q)
    assert r.status_code == 201
    _age(db, seat, 19)
    assert _start(client, proj, watcher_key, fleet, q)[2].status_code == 409  # not yet
    _age(db, seat, 21)
    seat2, _c, r2 = _start(client, proj, watcher_key, fleet, q)  # asking settles the first
    assert r2.status_code == 201, r2.text
    tries = _tries(db, q)
    assert [t["ended"] for t in tries] == ["timed_out"]
    first = db.query(ArbiterStart).filter_by(seat_id=seat).one()
    assert first.ending == "gave_up" and first.open_slot is None
    # The second also goes unended: that is the second try, and the person gets it, with why.
    _age(db, seat2, 21)
    assert rulings.wanted(db, proj) == []
    tries = _tries(db, q)
    assert len(tries) == 2
    left = _item(db, q).decision["arbiter_left_to_person"]
    assert "2 arbiter tries" in left["reason"]


def test_reading_the_wanted_list_gives_up_a_stale_start(client, proj, watcher_key, fleet, q, db):
    seat, _c, _r = _start(client, proj, watcher_key, fleet, q)
    _age(db, seat)
    rulings.wanted(db, proj)
    assert len(_tries(db, q)) == 1


def test_a_late_ending_adds_no_second_try_and_closes_no_newer_start(
        client, proj, watcher_key, fleet, q, db):
    seat1, _c, _r = _start(client, proj, watcher_key, fleet, q)
    _age(db, seat1)
    seat2, _c, r2 = _start(client, proj, watcher_key, fleet, q)
    assert r2.status_code == 201
    assert len(_tries(db, q)) == 1
    out = _end(client, watcher_key, proj, q, seat1)
    assert out.get("late") is True and out["try"] is None
    assert len(_tries(db, q)) == 1
    newer = db.query(ArbiterStart).filter_by(seat_id=seat2).one()
    db.refresh(newer)
    assert newer.open_slot is not None and newer.ending is None
    # The newer start's own ending closes it and counts its try.
    _end(client, watcher_key, proj, q, seat2)
    db.expire_all()
    assert db.query(ArbiterStart).filter_by(seat_id=seat2).one().open_slot is None
    assert len(_tries(db, q)) == 2


def test_an_ending_closes_the_start_and_the_next_is_not_blocked(
        client, proj, watcher_key, fleet, q, db):
    seat, _c, _r = _start(client, proj, watcher_key, fleet, q)
    _end(client, watcher_key, proj, q, seat, "failed_to_start")
    db.expire_all()
    assert db.query(ArbiterStart).filter_by(seat_id=seat).one().ending == "failed_to_start"
    assert _start(client, proj, watcher_key, fleet, q)[2].status_code == 201


def test_a_recommendation_closes_the_start(client, proj, watcher_key, fleet, q, db):
    seat, code, r = _start(client, proj, watcher_key, fleet, q)
    bound = {"key": r.json()["plaintext"], "code": code}
    me = _register(client, bound)
    _ok(client, bound["key"], "recommend_ruling", _recommend(client, bound["key"], me, q))
    db.expire_all()
    row = db.query(ArbiterStart).filter_by(seat_id=seat).one()
    assert row.ending == "recommended" and row.open_slot is None


@pytest.mark.skipif(not engine.url.drivername.startswith("postgresql"),
                    reason="the race needs Postgres row locks and a real unique index wait")
def test_two_callers_for_the_same_question_get_one_key(client, proj, watcher_key, fleet, q, db):
    seats = [_seat(client, watcher_key, fleet["planner"])[0] for _ in range(2)]
    gate = threading.Barrier(2)
    out = []

    def go(seat):
        gate.wait()
        out.append(_mint(client, proj, seat_id=seat, question=q, key=watcher_key).status_code)

    threads = [threading.Thread(target=go, args=(s,)) for s in seats]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(out) == [201, 409]
    assert db.query(ArbiterStart).filter(ArbiterStart.open_slot.is_not(None)).count() == 1
