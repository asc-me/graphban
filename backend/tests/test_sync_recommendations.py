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
    item.claimed_by = agent.id  # nothing waits on it: its own holder, as Triage reads it
    db.commit()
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


def _waiting_pair(db, n, *, asker=None, holder=None):
    """A question and the ticket that waits on it, as Triage reads them."""
    from app.services import links as links_svc

    ticket = items_svc.create_item(db, project_id="core", title=f"t{n}", status="in_progress")
    wait = items_svc.create_item(db, project_id="core", title=f"w{n}", status="blocked",
                                 question="Which store?", options=["a", "b"])
    links_svc.create_link(db, a=ticket.id, b=wait.id, type_="dependency", project_id="core")
    items_svc.update_item(db, ticket.id, status="blocked")
    ticket.claimed_by = holder
    if asker:
        wait.decision = {**wait.decision, "asked_by": asker}
    db.commit()
    return ticket, wait


@pytest.mark.parametrize("bulk", [False, True])
def test_host_is_the_agent_triage_names(db, gates, bulk):
    """The record's host is the Triage feed row's outpost for a question: the holder of the
    ticket waiting on it, not the asker's (a, b), and nothing when Triage says no agent (c)."""
    from app.models import Agent
    from app.services import triage
    from app.models import utcnow

    asker = _agent(db, 10, {"host": "host-asker"})
    holder = _agent(db, 11, {"host": "host-holder"})
    cases = [_waiting_pair(db, 1, holder=holder.id),
             _waiting_pair(db, 2, asker=asker.id, holder=holder.id),
             _waiting_pair(db, 3, asker=asker.id)]
    rows = {r["id"]: r for r in triage._blocker_rows(db, "core", utcnow())}
    assert isinstance(holder, Agent)
    expected = ["host-holder", "host-holder", None]
    for (_, wait), want in zip(cases, expected):
        outpost = rows[wait.key]["outpost"]
        assert outpost == (want or triage.NO_AGENT)
        body = _body(db, wait, bulk)
        assert body.get("host") == want
        assert outpost not in (triage.NO_AGENT, triage.NO_HOST) or "host" not in body


def test_a_question_waited_on_from_another_project_names_that_tickets_host(db, gates):
    """The waiting ticket is in another project, so the whole-project build reads it as a link
    end only: its holder still decides the host, as Triage reads it, and the build still equals
    the per-row read."""
    from app.models import Link, User
    from app.services import projects as projects_svc

    owner = db.query(User).first()
    other = projects_svc.create_project(db, name="Other", owner_user_id=owner.id, tag="OTHX")
    agent = Agent(id="OTHX-R1", project_id=other.id, number=1, label="a",
                  capabilities={"host": "far-host"})
    db.add(agent)
    ticket = items_svc.create_item(db, project_id=other.id, title="t", status="blocked")
    ticket.claimed_by = agent.id
    wait = _question(db)
    db.add(Link(project_id="core", a=ticket.id, b=wait.id, type="dependency", reason="r"))
    db.commit()
    row = next(r for r in payload.backfill(db, "core") if r["id"] == wait.key)
    assert row["body"]["host"] == "far-host"
    assert _body(db, wait)["host"] == "far-host"


def test_a_finished_lower_numbered_waiter_is_not_the_one_whose_host_is_sent(db, gates):
    """Triage and the single read skip a finished ticket; so must the whole build."""
    from app.models import Link
    from app.services import triage

    done_agent = _agent(db, 20, {"host": "host-done"})
    live_agent = _agent(db, 21, {"host": "host-live"})
    wait = _question(db)
    for n, (agent, status) in enumerate(((done_agent, "done"), (live_agent, "in_progress"))):
        ticket = items_svc.create_item(db, project_id="core", title=f"w{n}", status="next")
        ticket.claimed_by = agent.id
        ticket.status = status
        db.add(Link(project_id="core", a=ticket.id, b=wait.id, type="dependency", reason="r"))
    db.commit()
    row = next(r for r in payload.backfill(db, "core") if r["id"] == wait.key)
    assert row["body"]["host"] == "host-live" == _body(db, wait)["host"]
    assert triage.first_dependant([]) is None


def test_a_whole_build_reads_only_the_agents_its_items_name(db, gates):
    from sqlalchemy import event

    named = _agent(db, 30, {"host": "named-host"})
    _agent(db, 31, {"host": "stranger"})
    item = _question(db)
    item.claimed_by = named.id
    db.commit()
    key = item.key
    db.expunge_all()
    loaded: list[str] = []
    listen = lambda target, _ctx: loaded.append(target.id)  # noqa: E731
    event.listen(Agent, "load", listen)
    try:
        rows = payload.backfill(db, "core")
    finally:
        event.remove(Agent, "load", listen)
    assert next(r for r in rows if r["id"] == key)["body"]["host"] == "named-host"
    assert "CORE-R31" not in loaded and "CORE-R30" in loaded
