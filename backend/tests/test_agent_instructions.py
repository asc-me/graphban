"""GRPH-3731 — keep what an agent was told: once per text, no secrets, 180 days."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from app.models import AgentInstruction, Delegation, utcnow
from app.services import agent_instructions as instr
from app.services import delegation as delegation_svc
from app.services import items as items_svc

from tests.test_harness_telemetry import (_agent, _item, _mcp, _ok, _post, db, key,  # noqa: F401
                                        proj)


def _launch(client, key, code, text):
    _post(client, key, {"enrolment_code": code, "winner": "gbagent:qwen3.6",
                        "instructions": text}, expect=202)


def _exit(client, key, db, d, text):
    """The exit post names the seat's row id, as the supervisor does."""
    from app.models import Enrolment

    db.expire_all()
    seat = db.scalar(select(Enrolment).where(Enrolment.delegation_id == d["delegation_id"]))
    assert seat is not None, d
    _post(client, key, {"enrolment_id": seat.id, "instructions": text}, expect=202)


def _delegate_seat(client, key, label):
    planner = _agent(client, key, "planner")
    item = _item(client, key, label)
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "cheap",
                                           "agent_id": planner, "seat": True}))
    return d["enrolment_code"], d, item


def test_the_kept_text_is_the_brief_handed_over_not_a_later_rebuild(client, key, db):
    code, d, item_id = _delegate_seat(client, key, "handed")
    db.expire_all()
    row = db.get(Delegation, d["delegation_id"])
    handed = row.instructions_brief
    assert handed, "delegate stores the brief it handed over"
    assert handed == d["brief"]["text"]
    fleet = f"Register with enrolment_code='{code}'"
    _launch(client, key, code, fleet)
    # The item moves on: a rebuilt brief at the exit post would pick up this title.
    items_svc.update_item(db, item_id, title="handed after the work ran")
    db.commit()
    rebuilt = delegation_svc.brief(db, items_svc.get_item(db, item_id)).get("text")
    assert rebuilt != handed
    assert "handed after the work ran" in rebuilt
    _exit(client, key, db, d, fleet)
    db.expire_all()
    kept = instr.for_delegation(db, db.get(Delegation, d["delegation_id"]))
    assert kept["recorded"] is True
    assert handed in kept["text"]
    assert fleet.replace(code, instr.REDACTED) in kept["text"] or instr.REDACTED in kept["text"]
    assert rebuilt not in kept["text"]


def test_two_delegations_with_the_same_text_store_it_once(client, key, db):
    text = "Follow the graphban-work skill. Build the item and commit."
    briefs = []
    for label in ("one", "two"):
        code, d, _ = _delegate_seat(client, key, label)
        briefs.append(d)
        db.expire_all()
        row = db.get(Delegation, d["delegation_id"])
        # Same fleet text and the same stored brief: the combined text is identical.
        row.instructions_brief = "Item SHARED: same brief"
        db.commit()
        _launch(client, key, code, text)
    db.expire_all()
    rows = [db.get(Delegation, d["delegation_id"]) for d in briefs]
    assert rows[0].instructions_hash and rows[0].instructions_hash == rows[1].instructions_hash
    hashes = {r.hash for r in db.scalars(select(AgentInstruction)).all()}
    assert rows[0].instructions_hash in hashes
    assert len([h for h in hashes if h == rows[0].instructions_hash]) == 1
    n = len(db.scalars(select(AgentInstruction).where(
        AgentInstruction.hash == rows[0].instructions_hash)).all())
    assert n == 1


def test_kept_text_never_holds_the_key_or_the_seat_token(client, key, db):
    code, d, _ = _delegate_seat(client, key, "secret")
    _launch(client, key, code, f"use {code} and key {key} and gb_sk_abcdef123456")
    db.expire_all()
    rows = list(db.scalars(select(AgentInstruction)).all())
    assert rows, "launch post kept nothing"
    for row in rows:
        assert row.text
        assert code not in row.text and key not in row.text
        assert "gb_sk_abcdef123456" not in row.text
        assert instr.REDACTED in row.text


def test_text_past_180_days_is_deleted_and_reads_as_not_recorded(client, key, db):
    code, d, _ = _delegate_seat(client, key, "old")
    _launch(client, key, code, "old words")
    db.expire_all()
    stored = db.get(Delegation, d["delegation_id"])
    assert instr.for_delegation(db, stored)["recorded"] is True
    kept = db.get(AgentInstruction, stored.instructions_hash)
    kept.last_used_at = utcnow() - timedelta(days=181)
    db.commit()
    assert instr.purge_expired(db) == 1
    db.expire_all()
    kept = db.get(AgentInstruction, stored.instructions_hash)
    assert kept is not None and kept.text is None and kept.hash == stored.instructions_hash
    assert instr.for_delegation(db, db.get(Delegation, d["delegation_id"]))["recorded"] is False


def test_an_attempt_with_nothing_kept_is_not_recorded(client, key, db):
    code, d, _ = _delegate_seat(client, key, "none")
    _post(client, key, {"enrolment_code": code, "winner": "gbagent:qwen3.6"}, expect=202)
    db.expire_all()
    row = db.get(Delegation, d["delegation_id"])
    assert row.instructions_hash is None
    assert instr.for_delegation(db, row)["recorded"] is False


def test_the_instructions_route_says_not_recorded_and_hides_another_project(
        client, auth, key, db):
    code, d, item_id = _delegate_seat(client, key, "route")
    _post(client, key, {"enrolment_code": code, "winner": "gbagent:qwen3.6"}, expect=202)
    got = client.get(f"/api/items/{item_id}/instructions", headers=auth)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["attempts"]
    assert body["attempts"][0]["recorded"] is False
    assert body["attempts"][0]["text"] is None

    bare = client.get(f"/api/items/{item_id}/instructions")
    assert bare.status_code in (401, 403)

    stranger = client.post("/api/auth/login", json={"email": "ops@ascme-labs.com",
                                                    "password": "graphban"})
    ops = {"Authorization": f"Bearer {stranger.json()['access_token']}"}
    hidden = client.get(f"/api/items/{item_id}/instructions", headers=ops)
    assert hidden.status_code in (403, 404)
    assert "Register" not in hidden.text
