"""Pause the arbiter when its model is out of quota or signed out (GRPH-3429, P163).

Sabotage (a): make `rulings.record_try` fall through to the try path for `out_of_quota` -> the
no-try test fails. (b): drop the `is_paused` check in `arbiter_starts.start_one` -> the refusal
tests fail. (c): drop the live-alert check in `arbiter_pause._sync_alert` -> the one-alert test
fails. (d): compare against `any` instead of all recent machines in `read` -> the two-machine
test fails.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models import Alert, ArbiterPause, ArbiterStart, ArbiterWatcherReport, Item, utcnow
from app.services import arbiter_pause

from tests.test_arbiter_key import (  # noqa: F401 - fixtures
    _ok, _question, _recommend, _register, db, fleet, other_proj, proj, watcher_key,
)
from tests.test_arbiter_queue import _ask, _project, _start as _queue_start, _wanted, wk  # noqa: F401
from tests.test_arbiter_starts import _end, _item, _start, _tries  # noqa: F401


def _checked_in(db, *machines):
    from app.models import ApiKey

    key_id = db.query(ApiKey).first().id
    for m in machines:
        db.add(ArbiterWatcherReport(key_id=key_id, machine=m, last_checked_at=utcnow()))
    db.commit()


def _on(db, seat, machine="m1"):
    db.query(ArbiterStart).filter(ArbiterStart.seat_id == seat).update({"machine": machine})
    db.commit()


@pytest.fixture()
def admin_alerts(db):
    def live():
        db.expire_all()
        return db.query(Alert).filter(Alert.kind == arbiter_pause.ALERT_KIND,
                                      Alert.cleared_at.is_(None)).all()
    return live


def test_parse_reset_treats_bad_values_as_unknown():
    now = utcnow()
    assert arbiter_pause.parse_reset("", now) is None
    assert arbiter_pause.parse_reset("nonsense", now) is None
    assert arbiter_pause.parse_reset((now - timedelta(hours=1)).isoformat(), now) is None
    assert arbiter_pause.parse_reset((now + timedelta(days=9)).isoformat(), now) is None
    assert arbiter_pause.parse_reset((now + timedelta(hours=2)).isoformat(), now) is not None


@pytest.mark.parametrize("ending", ["out_of_quota", "signed_out"])
def test_the_ending_uses_no_try_and_the_question_stays_wanted(
        client, proj, watcher_key, fleet, db, ending):
    _item_row, wait = _question(client, watcher_key, fleet["worker"])
    seat, _c, r = _start(client, proj, watcher_key, fleet, wait)
    assert r.status_code == 201
    _on(db, seat)
    out = _end(client, watcher_key, proj, wait, seat, ended=ending)
    assert out["try"] is None and out["paused"] is True
    db.expire_all()
    start = db.query(ArbiterStart).filter_by(seat_id=seat).one()
    assert start.ending == ending and start.open_slot is None
    assert _tries(db, wait) == []
    assert "arbiter_left_to_person" not in (_item(db, wait).decision or {})
    assert db.query(ArbiterPause).filter_by(machine="m1").one().reason == ending


@pytest.mark.parametrize("ending", ["out_of_quota", "signed_out"])
def test_a_recommendation_then_a_pause_ending_is_recorded_as_recommended(
        client, proj, watcher_key, fleet, db, ending):
    """GRPH-3432: a child that recommended is stored as it is today, even if the watcher
    later reports out_of_quota or signed_out. The ruling is the ending; no pause."""
    _item_row, wait = _question(client, watcher_key, fleet["worker"])
    seat, code, r = _start(client, proj, watcher_key, fleet, wait)
    assert r.status_code == 201
    _on(db, seat)
    bound = {"key": r.json()["plaintext"], "code": code}
    me = _register(client, bound)
    _ok(client, bound["key"], "recommend_ruling",
        _recommend(client, bound["key"], me, wait))
    out = _end(client, watcher_key, proj, wait, seat, ended=ending)
    assert out["try"]["ended"] == "recommended" and out["try"]["recommended"] is True
    assert out.get("paused") is not True
    db.expire_all()
    [tried] = _tries(db, wait)
    assert (tried["ended"], tried["recommended"]) == ("recommended", True)
    assert db.query(ArbiterPause).filter_by(machine="m1").first() is None
    start = db.query(ArbiterStart).filter_by(seat_id=seat).one()
    assert start.ending == "recommended" and start.open_slot is None


def test_no_reset_time_refuses_for_30_minutes_then_allows_one(db):
    now = utcnow()
    arbiter_pause.pause(db, "m1", "out_of_quota", now=now)
    db.commit()
    assert arbiter_pause.is_paused(db, "m1", now + timedelta(minutes=29)) is not None
    assert arbiter_pause.is_paused(db, "m1", now + timedelta(minutes=31)) is None


def test_a_known_reset_time_is_kept(db):
    now = utcnow()
    row = arbiter_pause.pause(db, "m1", "signed_out", reset_at=(now + timedelta(hours=3)).isoformat(),
                              now=now)
    db.commit()
    assert row.reset_known
    assert arbiter_pause.is_paused(db, "m1", now + timedelta(hours=2, minutes=59)) is not None
    assert arbiter_pause.is_paused(db, "m1", now + timedelta(hours=3, minutes=1)) is None


def test_a_paused_machine_is_refused_a_start_and_costs_no_try(client, auth, wk, db):
    p = _project(client, auth, "A")
    q = _ask(client, p, 1)[0]
    row = _wanted(client, wk)[0]
    arbiter_pause.pause(db, "m1", "out_of_quota")
    db.commit()
    r = _queue_start(client, wk, row)  # machine m1
    assert r.status_code == 409 and arbiter_pause.PAUSED_RULE in r.text
    assert db.query(ArbiterStart).count() == 0
    assert [w["question"] for w in _wanted(client, wk)] == [q]  # still wanted, no try
    # Another machine is not refused.
    r2 = client.post("/api/arbiter/starts", headers=wk, json={
        "question": row["question"], "question_version": row["question_version"],
        "machine": "m2", "model": "opus", "harness": "claude"})
    assert r2.status_code == 201, r2.text


def test_after_the_reset_only_one_start_is_allowed(client, auth, wk, db):
    p = _project(client, auth, "A")
    _ask(client, p, 2)
    a, b = _wanted(client, wk)[:2]
    now = utcnow()
    arbiter_pause.pause(db, "m1", "out_of_quota", now=now - timedelta(minutes=40))
    db.commit()
    assert _queue_start(client, wk, a).status_code == 201
    assert _queue_start(client, wk, b).status_code == 409


def test_one_alert_per_pause_and_a_new_one_after_a_success(db, admin_alerts, auth, client, proj, watcher_key):
    _checked_in(db, "m1")
    arbiter_pause.pause(db, "m1", "out_of_quota")
    db.commit()
    n = len(admin_alerts())
    assert n >= 1
    assert "m1" in admin_alerts()[0].body and "tries again" in admin_alerts()[0].body
    for _ in range(3):  # tried again and failed the same way
        arbiter_pause.pause(db, "m1", "out_of_quota")
        db.commit()
    assert len(admin_alerts()) == n
    arbiter_pause.succeeded(db, "m1")
    db.commit()
    assert admin_alerts() == []
    arbiter_pause.pause(db, "m1", "signed_out")
    db.commit()
    assert len(admin_alerts()) == n


def test_with_two_machines_one_paused_the_arbiter_is_not_paused(db, admin_alerts, proj, watcher_key):
    _checked_in(db, "m1", "m2")
    arbiter_pause.pause(db, "m1", "out_of_quota")
    db.commit()
    assert admin_alerts() == [] and arbiter_pause.read(db)["paused"] is False
    arbiter_pause.pause(db, "m2", "out_of_quota")
    db.commit()
    state = arbiter_pause.read(db)
    assert state["paused"] is True and state["reason"] == "out_of_quota"
    assert state["resume_at"] is not None and {m["machine"] for m in state["machines"]} == {"m1", "m2"}
