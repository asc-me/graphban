"""A rebaseline's grill converges on the correction's scope (GRPH-2131).

Found re-grilling GRPH-P110 after a correction: `contracts`, `failure_modes` and
`scope_edges` closed, `open_decisions` never did. Each recorded answer was a real owner
decision, folded into the body first, and each grading round found a finer one to ask —
so the grill reported `stalled` and the rebaseline could not be earned.

The grader below is that grader: it settles three dimensions on the first answer and
keeps `open_decisions` open forever, each round naming a narrower question.
"""
from __future__ import annotations

import json
from collections import namedtuple

import pytest

from app.services import prds as prd_svc
from tests.prd_approve import ensure_acceptance

Resolved = namedtuple("Resolved", "provider_id chat")

BODY = (
    "# Spec\n\n"
    "## Problem\n\nSetup is confusing.\n\n"
    "## Ports\n\nThe server listens on 8000 and also on 9000.\n\n"
    "## Scope\n\nLocal installs only.\n"
)
CORRECTED = BODY.replace("The server listens on 8000 and also on 9000.",
                         "The server listens on 8000.")
ANSWERS = [
    "The server listens on port 8000 only.",
    "The env file defaults the port to 8000.",
    "The lan flag shows the bound address in status.",
    "A rerun validates the port again before binding.",
]


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def finer_grader(monkeypatch):
    """Three dimensions settle on answer 1; `open_decisions` always has a next question."""
    rounds = {"n": 0}

    class _Chat:
        def chat(self, **kw):
            rounds["n"] += 1
            return json.dumps({
                "scope_edges": {"outcome": "resolved", "note": "local", "answered_by": 1},
                "failure_modes": {"outcome": "resolved", "note": "rerun", "answered_by": 1},
                "contracts": {"outcome": "resolved", "note": "port", "answered_by": 1},
                "open_decisions": {"outcome": "unanswered",
                                   "note": f"Still open: what about finer detail "
                                           f"{rounds['n']}?"},
            })

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_chat",
                        lambda db, pid: Resolved("anthropic", _Chat()))
    return rounds


def _answer(db, prd, text):
    history = prd_svc.grill_history(db, prd.id, since=prd_svc.grill_window(db, prd.id))
    prd_svc.record_grill_turns(db, prd.id, history + [{"role": "user", "text": text}],
                               via="agent", actor="agent:t")
    return prd_svc.classify_grill(db, prd)


def _fold(db, prd, text):
    """Write the answer into the Ports section, the way the relaying agent folds it."""
    ports = prd_svc.section_content(prd.body, "Ports")
    prd_svc.update_prd(db, prd.id, section="Ports", body=f"{ports}\n\n{text}\n")
    db.refresh(prd)


@pytest.fixture()
def approved(db):
    prd = prd_svc.create_prd(db, title="Spec", project_id="core", body=BODY)
    for i in range(4):
        prd_svc.record_grill_turns(
            db, prd.id, prd_svc.grill_history(db, prd.id) + [{"role": "user", "text": f"a{i}"}],
            via="agent", actor="agent:t")
    ensure_acceptance(db, prd)
    for name in prd_svc.DIMENSIONS:
        prd_svc.set_dimension(db, prd.id, name, "resolved")
    prd_svc.sync_status(db, prd)
    assert prd.status == "approved"
    return prd


def _corrected(db, prd):
    prd_svc.request_rebaseline(db, prd, reason_type="correction",
                               reason="The Ports section contradicts itself.",
                               requested_by="agent:t")
    prd_svc.update_prd(db, prd.id, body=CORRECTED)
    db.refresh(prd)
    return prd


def test_a_correction_rebaseline_completes_once_its_scope_is_answered_and_folded(
        db, approved, finer_grader):
    _corrected(db, approved)
    rounds = 0
    for text in ANSWERS:
        _fold(db, approved, text)
        done = _answer(db, approved, text)
        rounds += 1
        if done["complete"]:
            break

    assert done["complete"] is True, done["outstanding"]
    assert rounds == 1, "the grader's finer follow-ups were counted as outstanding"
    assert approved.status == "approved"
    assert [v.version for v in prd_svc.baseline_chain(db, approved.id)] == ["v1.0", "v1.1"]
    note = done["dimensions"]["open_decisions"]["note"]
    assert "Ports" in note and "optional" in note, note
    assert "finer detail" in note, "the grader's follow-up is offered, not dropped"


def test_an_answer_not_yet_folded_keeps_open_decisions_outstanding(db, approved, finer_grader):
    """The rule is 'answered AND folded' — an answer the body does not say is not settled."""
    _corrected(db, approved)
    _answer(db, approved, ANSWERS[1])  # recorded, never folded
    _fold(db, approved, ANSWERS[0])
    done = _answer(db, approved, ANSWERS[0])

    assert done["outstanding"] == ["open_decisions"]
    assert approved.status == "review"


def test_a_rebaseline_with_no_new_answers_still_does_not_complete(db, approved, finer_grader):
    """GRPH-322's floor stands: scope does not let history grade the new body."""
    _corrected(db, approved)
    done = prd_svc.classify_grill(db, approved)
    assert done["complete"] is False
    assert approved.status == "review"


def test_a_fresh_grill_with_an_unfolded_answer_still_requires_open_decisions(db, finer_grader):
    """A fresh grill closes `open_decisions` on folded answers too (GRPH-2245) — but only
    when every answer is folded. The first answer here never reaches the body."""
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=BODY)
    _answer(db, prd, ANSWERS[0])
    for text in ANSWERS[1:]:
        prd_svc.update_prd(db, prd.id, section="Ports",
                           body=prd_svc.section_content(prd.body, "Ports") + f"\n\n{text}\n")
        db.refresh(prd)
        done = _answer(db, prd, text)

    assert done["complete"] is False
    assert done["outstanding"] == ["open_decisions"]
    assert prd.status != "approved"


def test_a_stalled_grill_names_its_dimension_and_last_questions(db, finer_grader):
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=BODY)
    _answer(db, prd, ANSWERS[0])
    for text in ANSWERS[1:]:
        _answer(db, prd, text)

    out = prd_svc.stall(db, prd.id)
    assert out["stalled"] is True
    assert out["dimension"] == "open_decisions"
    assert out["questions"] and all(q.endswith("?") for q in out["questions"])
    assert len(out["questions"]) <= 3


def test_a_stalled_grill_prefers_the_questions_the_conversation_asked(db, finer_grader):
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=BODY)
    _answer(db, prd, ANSWERS[0])
    history = prd_svc.grill_history(db, prd.id)
    prd_svc.record_grill_turns(db, prd.id, history + [
        {"role": "agent", "text": "- Which env file wins?\n- How does --lan show status?\n"
                                  "- Is the port re-validated on re-run?\n- Who owns 9000?"},
    ], via="agent", actor="agent:t")
    for text in ANSWERS[1:]:
        _answer(db, prd, text)

    out = prd_svc.stall(db, prd.id)
    assert out["stalled"] is True
    assert out["questions"] == ["How does --lan show status?",
                                "Is the port re-validated on re-run?", "Who owns 9000?"]


def test_a_grill_that_is_not_stalled_names_nothing(db, finer_grader):
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=BODY)
    _answer(db, prd, ANSWERS[0])
    out = prd_svc.stall(db, prd.id)
    assert out["stalled"] is False
    assert out["dimension"] is None and out["questions"] == []
