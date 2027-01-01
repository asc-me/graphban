"""GRPH-3504 "Advise first, then block": advise marks a same-key review, enforce refuses it,
the setting reports the last 14 days, and only a project owner or admin changes it."""
from app.models import Event
from app.services import fleet

from tests.test_fleet_enrolment import (  # noqa: F401
    _built_by, _ok, _rpc, _seat, db, key, proj)
from tests.test_review_different_key import _set_rule, _two_seats_one_key


def test_at_advise_a_same_key_review_is_accepted_and_marked(client, key, proj, db):
    w, r = _two_seats_one_key(client, key, db, proj)
    item_id = _built_by(client, key, w)
    assert _ok(client, key, "claim_review", {"agent_id": r})["claimed"] is True

    signed = _ok(client, key, "sign_off", {"id": item_id, "agent_id": r})

    assert signed["status"] == "done"
    item = db.get(fleet.Item, item_id)
    assert any(e.get("detail") == fleet.SAME_KEY_MARK for e in item.evidence)
    ev = db.query(Event).filter(Event.action == "review_same_key",
                                Event.target_id == item_id).one()
    assert ev.meta["note"] == fleet.SAME_KEY_MARK
    counts = fleet.review_key_counts(db, proj)
    assert counts["same"] == 1 and counts["different"] == 0


def test_at_enforce_the_same_review_is_refused_with_how_to_get_a_review_key(
        client, key, proj, db):
    w, r = _two_seats_one_key(client, key, db, proj)
    item_id = _built_by(client, key, w)
    _set_rule(db, proj, "enforce")

    out = str(_rpc(client, key, "sign_off", {"id": item_id, "agent_id": r}))

    assert "review key" in out and fleet.REVIEW_KEY_REFUSAL in out
    assert db.get(fleet.Item, item_id).status != "done"


def test_only_a_person_who_owns_or_administers_changes_the_level(client, auth, key, proj, db):
    got = client.get(f"/api/projects/{proj}/review-key", headers=auth)
    assert got.status_code == 200 and got.json()["level"] == "advise"
    assert got.json()["days"] == 14

    put = client.put(f"/api/projects/{proj}/review-key", json={"level": "enforce"},
                     headers=auth)
    assert put.status_code == 200 and put.json()["level"] == "enforce"
    assert client.put(f"/api/projects/{proj}/review-key", json={"level": "loud"},
                      headers=auth).status_code == 422
    # An agent's API key is not a person's session.
    agent = client.put(f"/api/projects/{proj}/review-key", json={"level": "advise"},
                       headers={"Authorization": f"Bearer {key}"})
    assert agent.status_code in (401, 403)
    assert fleet.review_key_rule(db, proj) == "enforce"
