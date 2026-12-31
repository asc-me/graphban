"""GRPH-3441: model and harness of the holder, and `asked_by` for an open question."""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import Agent
from app.services import items as items_svc
from app.services import project_sync_payload as payload


@pytest.fixture()
def db(client):
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def gates(monkeypatch):
    state = {"holders": True, "triage": True}
    monkeypatch.setattr(payload, "holders_allowed", lambda db, pid: state["holders"])
    monkeypatch.setattr(payload, "triage_facts_allowed", lambda db, pid: state["triage"])
    return state


def _agent(db, number, caps, label="opus @ laptop"):
    agent = Agent(id=f"CORE-T{number}", project_id="core", number=number, label=label,
                  capabilities=caps)
    db.add(agent)
    db.commit()
    return agent


def _item(db, **kw):
    item = items_svc.create_item(db, project_id="core", title="t", status="next")
    for k, v in kw.items():
        setattr(item, k, v)
    db.commit()
    return item


def test_holder_model_and_harness(db, gates):
    full = _agent(db, 901, {"vendor": "anthropic", "model": "opus", "harness": "claude-code"})
    bare = _agent(db, 902, {"vendor": "anthropic"})
    got = payload.holders(db, _item(db, claimed_by=full.id))["held_by"]
    assert got["model"] == "opus" and got["harness"] == "claude-code"
    got = payload.holders(db, _item(db, claimed_by=bare.id))["held_by"]
    assert "model" not in got and "harness" not in got
    assert got["agent_kind"] == "anthropic"


def test_gate_closed_sends_none_of_the_three(db, gates):
    agent = _agent(db, 903, {"model": "opus", "harness": "h"})
    item = _item(db, claimed_by=agent.id, tags=["wait:decision"],
                 decision={"question": "q?", "asked_by": agent.id, "asker_model": "opus"})
    gates["triage"] = False
    out = payload.holders(db, item)
    assert "asked_by" not in out
    assert "model" not in out["held_by"] and "harness" not in out["held_by"]


def test_asked_by_uses_stored_values_and_hides_ids(db, gates):
    agent = _agent(db, 904, {"model": "sonnet", "harness": "other"}, label="x @ box")
    item = _item(db, tags=["wait:decision"],
                 decision={"question": "q?", "asked_by": agent.id,
                           "asker_model": "opus", "asker_harness": "claude-code"})
    got = payload.holders(db, item)["asked_by"]
    assert got == {"kind": "agent", "label": "x", "model": "opus", "harness": "claude-code"}
    db.delete(agent)
    db.commit()
    got = payload.holders(db, item)["asked_by"]
    assert got == {"kind": "agent", "label": "agent", "model": "opus",
                   "harness": "claude-code"}
    assert "CORE-T904" not in str(got)


def test_no_asked_by_when_answered_or_no_question(db, gates):
    answered = _item(db, tags=["wait:decision"],
                     decision={"question": "q?", "asked_by": "A", "asker_model": "m",
                               "answer": "yes"})
    assert "asked_by" not in payload.holders(db, answered)
    assert "asked_by" not in payload.holders(db, _item(db))


def test_unknown_asker_model_is_left_out(db, gates):
    item = _item(db, tags=["wait:decision"], decision={"question": "q?", "asked_by": "gone"})
    assert payload.holders(db, item)["asked_by"] == {"kind": "agent", "label": "agent"}
