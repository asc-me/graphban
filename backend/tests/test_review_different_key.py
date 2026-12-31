"""GRPH-P168 "The rule": a review runs on a different key than the build.

A project with no stored value is at `advise`, where a same-key review with two seats is
still accepted. At `enforce` two seats on one key are refused at claim and at sign-off, two
keys are accepted, and a renewed form of the builder's key is the same key.
"""
from app.models import ApiKey, Project
from app.services import fleet

from tests.test_fleet_enrolment import (  # noqa: F401
    _built_by, _ok, _rpc, _seat, db, key, proj)


def _set_rule(db, proj, level):
    db.get(Project, proj).review_key_rule = level
    db.commit()


def _two_seats_one_key(client, key, db, proj):
    _, wcode = _seat(db, proj, "worker")
    _, rcode = _seat(db, proj, "worker")
    w = _ok(client, key, "register_agent", {"branch": "gb/t", "label": "w", "enrolment_code": wcode})
    r = _ok(client, key, "register_agent", {"branch": "gb/t", "label": "r", "enrolment_code": rcode})
    return w["agent_id"], r["agent_id"]


def _other_key(client, auth, proj, name="reviewer"):
    return client.post("/api/api-keys", json={"name": name, "project_id": proj,
                       "scopes": ["read", "write", "gate"]}, headers=auth).json()


def test_a_project_with_no_stored_value_is_at_advise_and_accepts_a_same_key_review(
        client, key, proj, db):
    assert fleet.review_key_rule(db, proj) == "advise"
    assert db.get(Project, proj).review_key_rule == "advise"
    w, r = _two_seats_one_key(client, key, db, proj)
    _built_by(client, key, w)

    assert _ok(client, key, "claim_review", {"agent_id": r})["claimed"] is True


def test_at_enforce_two_seats_on_one_key_are_refused_at_claim_and_sign_off(
        client, key, proj, db):
    w, r = _two_seats_one_key(client, key, db, proj)
    item_id = _built_by(client, key, w)
    _set_rule(db, proj, "enforce")

    claimed = _ok(client, key, "claim_review", {"agent_id": r})
    assert claimed["claimed"] is False
    withheld = " ".join(w["reason"] for w in claimed["withheld"]) + " " + claimed["reason"]
    assert fleet.REVIEW_KEY_REFUSAL in withheld
    assert "Redeem your own enrolment seat" not in withheld
    out = _rpc(client, key, "sign_off", {"id": item_id, "agent_id": r})
    text = str(out)
    assert fleet.REVIEW_KEY_REFUSAL in text
    assert "Redeem your own enrolment seat" not in text
    assert "capabilities.instance" not in text


def test_at_enforce_a_reviewer_on_a_different_key_is_accepted(client, auth, key, proj, db):
    w, _ = _two_seats_one_key(client, key, db, proj)
    item_id = _built_by(client, key, w)
    _set_rule(db, proj, "enforce")
    other = _other_key(client, auth, proj)
    _, code = _seat(db, proj, "worker", review_only=True)
    r = _ok(client, other["plaintext"], "register_agent",
            {"branch": "gb/t", "label": "r2", "enrolment_code": code})

    assert _ok(client, other["plaintext"], "claim_review",
              {"agent_id": r["agent_id"]})["claimed"] is True
    signed = _ok(client, other["plaintext"], "sign_off",
                 {"id": item_id, "agent_id": r["agent_id"]})
    assert signed["status"] == "done"


def test_at_enforce_the_renewed_form_of_the_builders_key_is_the_same_key(
        client, auth, key, proj, db):
    w, _ = _two_seats_one_key(client, key, db, proj)
    item_id = _built_by(client, key, w)
    _set_rule(db, proj, "enforce")
    old = db.query(ApiKey).filter(ApiKey.project_id == proj, ApiKey.name == "shared").one()
    other = _other_key(client, auth, proj, "renewed")
    old.successor_id = other["id"]
    db.commit()
    item = db.get(fleet.Item, item_id)
    from app.models import Agent
    probe = Agent(id="x", api_key_id=other["id"], enrolment_id="s", capabilities={})

    assert fleet.dependent_author(db, probe, item) == w
