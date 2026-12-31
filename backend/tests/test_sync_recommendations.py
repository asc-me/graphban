"""GRPH-3445: `host` and `recommendations` on item records, behind the sharing gate."""
from __future__ import annotations

import json

import pytest

from app.db import SessionLocal
from app.models import Agent, Ruling
from app.services import items as items_svc
from app.services import rulings as rulings_svc
from app.services import project_sync_payload as payload

ARBITER_TEXT = "ZEBRA-ANSWER-7731"
ARBITER_OPTION = "Blue plan"


@pytest.fixture()
def db(client):
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def gates(monkeypatch):
    state = {"holders": True, "triage": True, "details": True}
    monkeypatch.setattr(payload, "holders_allowed", lambda db, pid: state["holders"])
    monkeypatch.setattr(payload, "triage_facts_allowed", lambda db, pid: state["triage"])
    monkeypatch.setattr(payload, "detail_fields_allowed", lambda db, pid: state["details"])
    return state


def _agent(db, number, caps=None, label="opus @ laptop"):
    agent = Agent(id=f"CORE-R{number}", project_id="core", number=number, label=label,
                  capabilities=caps if caps is not None else {"host": "mac-2"})
    db.add(agent)
    db.commit()
    return agent


def _question(db, **decision):
    item = items_svc.create_item(db, project_id="core", title="q", status="next")
    item.tags = ["wait:decision"]
    item.decision = {"question": "Which plan?", "options": ["Red plan", ARBITER_OPTION],
                     **decision}
    db.commit()
    return item


def _ruling(db, item, **kw):
    row = Ruling(project_id="core", item_id=item.id, kind="recommend",
                 question_version=rulings_svc.question_version(item), option=ARBITER_OPTION,
                 reason=f"because {ARBITER_TEXT}", sources=[], nothing_recorded="Nothing recorded.",
                 model="opus", **kw)
    db.add(row)
    db.commit()
    return row


def _body(db, item, bulk=False):
    if not bulk:
        return payload._item_body(db, item)
    b = payload._Bulk(db, "core", [item], [], [], whole=False)
    with b.rendering(db):
        return payload._item_body(db, item, b)


@pytest.mark.parametrize("bulk", [False, True])
def test_setting_off_sends_neither(db, gates, bulk):
    agent = _agent(db, 1)
    item = _question(db, asked_by=agent.id,
                     asker_recommendation={"option": "Red plan", "reason": "r"})
    _ruling(db, item)
    gates["details"] = False
    body = _body(db, item, bulk)
    assert "host" not in body and "recommendations" not in body


@pytest.mark.parametrize("bulk", [False, True])
def test_asker_and_arbiter_recommendations(db, gates, bulk):
    agent = _agent(db, 2)
    item = _question(db, asked_by=agent.id, asker_model="sonnet",
                     asker_recommendation={"option": "Red plan", "reason": "cheap"})
    _ruling(db, item, purpose_conflict="it ships nothing")
    body = _body(db, item, bulk)
    version = body["question"]["version"]
    asker, arbiter = body["recommendations"]
    assert asker == {"from": "asker", "answer": "Red plan", "version": version,
                     "why": "cheap", "model": "sonnet"}
    assert "based_on" not in asker
    assert arbiter["from"] == "arbiter" and arbiter["answer"] == ARBITER_OPTION
    assert arbiter["why"].endswith("Goes against the project's purpose: it ships nothing")
    assert arbiter["based_on"] == "Nothing recorded."
    assert body["host"] == "mac-2"


def test_host_left_out_when_unknown(db, gates):
    agent = _agent(db, 3, caps={}, label="opus")
    item = _question(db, asked_by=agent.id)
    assert "host" not in _body(db, item)
    assert "host" not in _body(db, _question(db))


def test_host_of_last_builder_without_question(db, gates):
    agent = _agent(db, 4)
    item = items_svc.create_item(db, project_id="core", title="t", status="review")
    item.built_by = agent.id
    db.commit()
    body = _body(db, item)
    assert body["host"] == "mac-2" and "recommendations" not in body


@pytest.mark.parametrize("bulk", [False, True])
def test_answer_first_stays_hidden_until_answered(db, gates, bulk):
    item = _question(db)
    _ruling(db, item, answer_first=True)
    body = _body(db, item, bulk)
    assert "recommendations" not in body
    wire = json.dumps({k: v for k, v in body.items() if k != "question"})
    assert ARBITER_TEXT not in wire and ARBITER_OPTION not in wire
    whole = json.dumps(body)
    assert ARBITER_TEXT not in whole
    item.decision = {**item.decision, "answer": {"choice": "Red plan", "text": ""}}
    db.commit()
    got = _body(db, item, bulk)["recommendations"]
    assert got[0]["answer"] == ARBITER_OPTION and ARBITER_TEXT in got[0]["why"]


def test_answer_first_with_asker_sends_only_the_asker(db, gates):
    item = _question(db, asker_recommendation={"option": "Red plan", "reason": "r"})
    _ruling(db, item, answer_first=True)
    body = _body(db, item)
    assert [r["from"] for r in body["recommendations"]] == ["asker"]
    assert ARBITER_TEXT not in json.dumps({k: v for k, v in body.items() if k != "question"})


def test_earlier_version_is_not_sent(db, gates):
    item = _question(db)
    row = _ruling(db, item)
    row.question_version = "old-digest"
    db.commit()
    assert "recommendations" not in _body(db, item)


def test_no_recommendations_is_an_empty_list(db, gates):
    assert _body(db, _question(db))["recommendations"] == []
