"""Grill grading on the `grill.classify` decider (GRPH-P105 S2).

With a gate-passed decider, classify_grill grades the four dimensions from D2's typed
questions; the chat grader is the fallback for an undecided answer, an unreachable decider
and a gate that has not passed. Sabotage: skip the gate check and the gate-closed test fails;
skip decide_stored and the second-call test sees a second ask.
"""
import json

import pytest

from app.providers.decide import Answer, Decision
from app.services import prds as prd_svc
from app.services.platform import Resolved

HEAD = "grill-head-1"
DIMS = list(prd_svc.DIMENSIONS)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def prd(db):
    p = prd_svc.create_prd(db, title="T", project_id="core", body="# T\n\nbody\n")
    hist = prd_svc.grill_history(db, p.id)
    turns = hist + [{"role": "user", "text": "Hosted mode is out. We ship later."},
                    {"role": "user", "text": "Retry once, then surface the error."}]
    prd_svc.record_grill_turns(db, p.id, turns, via="human")
    return p


class FakeDecider:
    def __init__(self, *, outcome="resolved", cite="2", p=0.95, raises=False):
        self.calls, self.outcome, self.cite, self.p, self.raises = 0, outcome, cite, p, raises

    def decide(self, *, state, questions):
        self.calls += 1
        if self.raises:
            raise RuntimeError("down")
        ans = {}
        for q in questions:
            if q.key.startswith("outcome_"):
                ans[q.key] = Answer(value=self.outcome, probabilities={self.outcome: self.p})
            else:
                ans[q.key] = Answer(value=self.cite, probabilities={self.cite: self.p})
        return Decision(answers=ans, model=HEAD)


class Chat:
    model, base_url = "m", "http://x"

    def __init__(self):
        self.calls = 0

    def chat(self, **kw):
        self.calls += 1
        return json.dumps({d: {"outcome": "resolved", "answered_by": 1, "note": "chat"}
                           for d in DIMS})


def _wire(monkeypatch, decider, *, gate=True):
    chat = Chat()
    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda db, pid, role: Resolved("ollama", chat))
    cfg = {"gate_passed": gate, "calibrated_head": HEAD, "abstain_band": [0.4, 0.6]}
    monkeypatch.setattr(
        prd_svc.platform_svc, "resolve_decider",
        lambda db, pid, role="memory.decide": Resolved(
            "systemone", None, model=HEAD, decider=decider, role_config=cfg))
    return chat


def _graders(db, prd):
    return prd_svc.completion(db, prd.id)["dimensions"]


def test_decider_grades_all_four_and_second_call_asks_nothing(db, prd, monkeypatch):
    fake = FakeDecider()
    chat = _wire(monkeypatch, fake)
    prd_svc.classify_grill(db, prd)
    assert fake.calls == 1 and chat.calls == 0
    dims = _graders(db, prd)
    assert set(dims) == set(DIMS)
    for d in dims.values():
        assert d["outcome"] == "resolved" and d["graded_by"] == HEAD
        assert d["note"].startswith("settled by answer 2: Retry once, then surface the error.")
    prd_svc.classify_grill(db, prd)
    assert fake.calls == 1


def test_undecided_dimension_grades_from_chat(db, prd, monkeypatch):
    fake = FakeDecider(p=0.5)
    chat = _wire(monkeypatch, fake)
    prd_svc.classify_grill(db, prd)
    assert chat.calls == 1
    assert all(d["graded_by"] == "ollama" for d in _graders(db, prd).values())
    prd_svc.classify_grill(db, prd)
    assert fake.calls == 1  # the abstention was stored, not re-asked


def test_unreachable_decider_grades_from_chat(db, prd, monkeypatch):
    chat = _wire(monkeypatch, FakeDecider(raises=True))
    prd_svc.classify_grill(db, prd)
    assert chat.calls == 1


def test_gate_not_passed_never_asks_decider(db, prd, monkeypatch):
    fake = FakeDecider()
    chat = _wire(monkeypatch, fake, gate=False)
    prd_svc.classify_grill(db, prd)
    assert fake.calls == 0 and chat.calls == 1


def test_nonexistent_citation_is_refused_like_chat(db, prd, monkeypatch):
    _wire(monkeypatch, FakeDecider(cite="9"))
    prd_svc.classify_grill(db, prd)
    for d in _graders(db, prd).values():
        assert d["outcome"] == "unanswered"
        assert "cited answer 9 does not exist" in d["note"]


def test_state_puts_answers_before_the_prd_body(db, prd):
    """GRPH-2050: a head keeps the first max_len tokens of the serialized state, so the
    numbered answers must come before the PRD body (D2's order)."""
    answers = ["Hosted mode is out. We ship later.", "Retry once, then surface the error."]
    state = prd_svc._grill_decider_state(prd, answers)
    assert list(state) == ["dimensions", "author_answers", "prd_under_question"]
    text = json.dumps(state)
    assert text.index(json.dumps(answers[0])) < text.index(json.dumps(prd.body))


def test_large_prd_body_is_trimmed_to_fit_the_state_ceiling(db):
    """GRPH-2070: laya refuses a state over 50,000 chars with 413, so only the body is cut
    from the end until `json.dumps(state)` fits; answers and title are never shortened.
    Sabotage: remove the trim and the length assertion fails."""
    body = ("# Big\n\n" + "line of a long \"quoted\" spec é\n" * 8000)[:200_000]
    body = body + "x" * (200_000 - len(body))
    assert len(body) == 200_000
    p = prd_svc.create_prd(db, title="Big PRD", project_id="core", body=body)
    answers = ["Hosted mode is out. We ship later.", "Retry once, then surface the error."]
    state = prd_svc._grill_decider_state(p, answers)
    text = json.dumps(state)
    assert len(text) <= prd_svc.GRILL_DECIDER_STATE_MAX_CHARS == 48_000
    assert len(text) > prd_svc.GRILL_DECIDER_STATE_MAX_CHARS - 50  # the longest prefix that fits
    assert state["author_answers"] == {"1": answers[0], "2": answers[1]}
    assert state["dimensions"] == dict(prd_svc.DIMENSIONS)
    assert state["prd_under_question"]["title"] == "Big PRD"
    trimmed = state["prd_under_question"]["body"]
    assert trimmed and len(trimmed) < len(body) and body.startswith(trimmed)


def test_small_prd_state_is_untrimmed(db, prd):
    answers = ["Hosted mode is out. We ship later.", "Retry once, then surface the error."]
    state = prd_svc._grill_decider_state(prd, answers)
    assert state == {
        "dimensions": dict(prd_svc.DIMENSIONS),
        "author_answers": {"1": answers[0], "2": answers[1]},
        "prd_under_question": {"title": prd.title, "body": prd.body},
    }
