"""GRPH-3731 — keep what an agent was told: once per text, no secrets, 180 days."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from app.models import AgentInstruction, Delegation, utcnow
from app.services import agent_instructions as instr

from tests.test_harness_telemetry import (_agent, _item, _mcp, _ok, _post, db, key,  # noqa: F401
                                        proj)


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
    return d["enrolment_code"], d


def test_two_delegations_with_the_same_text_store_it_once(client, key, db):
    text = "Follow the graphban-work skill. Build the item and commit."
    rows = []
    for label in ("one", "two"):
        code, d = _delegate_seat(client, key, label)
        _exit(client, key, db, d, text + f"\nRegister with enrolment_code='{code}'")
        rows.append(d)
    db.expire_all()
    d0, d1 = db.scalars(select(Delegation).order_by(Delegation.created_at)).all()[:2]
    n = len(db.scalars(select(AgentInstruction)).all())
    # The same text from two delegations is one row, whichever delegation sends it.
    instr.record(db, d0, fleet_text=text)
    instr.record(db, d1, fleet_text=text)
    db.commit()
    assert d0.instructions_hash == d1.instructions_hash
    assert len(db.scalars(select(AgentInstruction)).all()) == n + 1


def test_kept_text_never_holds_the_key_or_the_seat_token(client, key, db):
    code, d = _delegate_seat(client, key, "secret")
    _exit(client, key, db, d, f"use {code} and key {key} and gb_sk_abcdef123456")
    db.expire_all()
    for row in db.scalars(select(AgentInstruction)).all():
        assert code not in row.text and key not in row.text
        assert "gb_sk_abcdef123456" not in row.text
        assert instr.REDACTED in row.text


def test_text_past_180_days_is_deleted_and_reads_as_not_recorded(client, key, db):
    code, d = _delegate_seat(client, key, "old")
    _exit(client, key, db, d, "old words")
    db.expire_all()
    d = db.scalars(select(Delegation).where(Delegation.instructions_hash.is_not(None))).first()
    assert instr.for_delegation(db, d)["recorded"] is True
    row = db.get(AgentInstruction, d.instructions_hash)
    row.last_used_at = utcnow() - timedelta(days=181)
    db.commit()
    assert instr.purge_expired(db) == 1
    db.expire_all()
    row = db.get(AgentInstruction, d.instructions_hash)
    assert row is not None and row.text is None and row.hash == d.instructions_hash
    assert instr.for_delegation(db, d)["recorded"] is False


def test_an_attempt_with_nothing_kept_is_not_recorded(client, key, db):
    code, d = _delegate_seat(client, key, "none")
    _post(client, key, {"enrolment_code": code, "winner": "gbagent:qwen3.6"}, expect=202)
    db.expire_all()
    row = db.scalars(select(Delegation)).first()
    assert row.instructions_hash is None
    assert instr.for_delegation(db, row)["recorded"] is False
