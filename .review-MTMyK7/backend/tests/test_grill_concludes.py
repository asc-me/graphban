"""The grill can end (AL-298 / PRD-15 D2).

`GRILL_CHAT_SYSTEM` told the model to "keep grilling" with no terminal state, so "all
questions answered" could never become true and approval-by-grilling was unreachable by
construction. Two paths make it terminable: a real model classifies each dimension, and
the offline stub gets a deterministic bar.

The stub half matters more than it looks. `CHAT_PROVIDER=stub` is the shipped default, so
without it no PRD could be approved on a fresh install — which would break the
zero-browser flow AL-283 delivered.
"""
import json

import pytest

from app.services import prds as prd_svc
from app.services.platform import Resolved


@pytest.fixture()
def prd(client, auth):
    r = client.post("/api/prds", json={"title": "Concludes", "project_id": "core"}, headers=auth)
    return r.json()["id"]


def _apply(client, auth, prd_id, history):
    r = client.post(f"/api/prds/{prd_id}/grill/apply", json={"history": history}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _state(client, auth, prd_id):
    return client.get(f"/api/prds/{prd_id}/grill", headers=auth).json()


def _qa(n: int) -> list[dict]:
    out = []
    for i in range(n):
        out += [{"role": "agent", "text": f"Question {i}?"},
                {"role": "user", "text": f"A substantive answer about topic {i}."}]
    return out


# ---- the offline stub can conclude ----------------------------------------------------
def test_the_stub_asks_one_question_per_dimension(client):
    """The offline grill must ask exactly what the standard grades. Previously a fixed
    list that only overlapped the dimensions by coincidence."""
    from app.models import Prd

    text = prd_svc._stub_command("grill", Prd(id="x", title="t", body="## A\n\nshort"))
    for question in prd_svc.DIMENSIONS.values():
        assert question in text, question


def test_a_stub_grill_reaches_complete(client, auth, prd):
    """The shipped default must be able to approve something, or the zero-browser install
    dead-ends at the first PRD."""
    assert _state(client, auth, prd)["complete"] is False
    _apply(client, auth, prd, _qa(len(prd_svc.DIMENSIONS)))
    state = _state(client, auth, prd)
    assert state["complete"] is True, state["outstanding"]
    assert state["outstanding"] == []


def test_the_stub_resolves_only_as_many_dimensions_as_answers(client, auth, prd):
    """The bar is mechanical but not free — two answers cannot clear four dimensions."""
    _apply(client, auth, prd, _qa(2))
    state = _state(client, auth, prd)
    assert state["complete"] is False
    assert len(state["outstanding"]) == 2


def test_the_stub_says_it_did_not_assess_substance(client, auth, prd):
    """A stub cannot judge substance, and pretending otherwise would be worse than
    admitting it. The note is what tells a reader which bar was actually applied."""
    _apply(client, auth, prd, _qa(1))
    note = _state(client, auth, prd)["dimensions"]["scope_edges"]["note"]
    assert "substance not assessed" in note, note


# ---- a real model classifies ----------------------------------------------------------
def _fake_model(monkeypatch, payload: str):
    """Stand in for a configured chat provider; `_classify_dimensions` bails on stub."""
    class _Chat:
        def chat(self, **kw):
            return payload

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_chat",
                        lambda db, pid: Resolved("anthropic", _Chat()))


def test_a_real_model_verdict_is_recorded(client, auth, prd, monkeypatch):
    # Citations are mandatory: each verdict names the answer that settled it.
    _fake_model(monkeypatch, json.dumps({
        "scope_edges": {"outcome": "resolved", "note": "local only",
                        "answered_by": 1},
        "failure_modes": {"outcome": "resolved", "note": "retries once",
                          "answered_by": 2},
        "contracts": {"outcome": "deferred", "note": "after the prototype",
                      "answered_by": 1},
        "open_decisions": {"outcome": "unanswered", "note": "not discussed"},
    }))
    # A deferral has to be in the cited answer's words (GRPH-2181), so answer 1 says it.
    qa = _qa(2)
    qa[1] = {"role": "user", "text": "Local only; the contract is deferred until after the prototype."}
    _apply(client, auth, prd, qa)

    state = _state(client, auth, prd)
    assert state["dimensions"]["contracts"]["outcome"] == "deferred"
    assert state["outstanding"] == ["open_decisions"]
    assert state["complete"] is False


def test_an_evasive_answer_is_not_completion(client, auth, prd, monkeypatch):
    """The distinction the whole standard rests on: 'we'll figure it out later' without
    an explicit decision to defer is `unanswered`, not `resolved`."""
    _fake_model(monkeypatch, json.dumps(
        {name: {"outcome": "unanswered", "note": "hand-waved"} for name in prd_svc.DIMENSIONS}
    ))
    _apply(client, auth, prd, _qa(4))
    assert _state(client, auth, prd)["complete"] is False


@pytest.mark.parametrize("payload", ["not json at all", "{}", '{"scope_edges": "resolved"}',
                                     '{"scope_edges": {"outcome": "vibes"}}'])
def test_an_unparseable_verdict_records_nothing_rather_than_erroring(client, auth, prd, monkeypatch, payload):
    """A malformed reply must not break the grill and must not invent outcomes.

    It also must not fall back to the OFFLINE bar. That is what this originally asserted,
    and it was wrong: applying the stub's mechanical rule after a real model failed grades
    with a weaker standard than the one that just refused to answer, on a project that
    pays for a model. Nothing is recorded; the next round tries again."""
    _fake_model(monkeypatch, payload)
    _apply(client, auth, prd, _qa(1))
    state = _state(client, auth, prd)
    assert state["dimensions"]["scope_edges"]["outcome"] == "unanswered"
    assert state["complete"] is False


def test_a_model_outage_does_not_break_classification(client, auth, prd, monkeypatch):
    """Scoped to `classify_grill`. `grill_apply`'s own body-synthesis call is separately
    unguarded and surfaces a provider outage as an error — pre-existing, deliberately
    unchanged, since swallowing it would return an unedited PRD as though the rewrite had
    succeeded.

    An outage leaves the dimensions alone rather than grading them offline: a provider
    being down is not evidence about what the author said."""
    from app.db import SessionLocal

    class _Boom:
        def chat(self, **kw):
            raise RuntimeError("provider down")

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_chat", lambda db, pid: Resolved("anthropic", _Boom()))
    db = SessionLocal()
    try:
        prd_svc.record_grill_turns(db, prd, _qa(1))
        done = prd_svc.classify_grill(db, prd_svc.get_prd(db, prd))  # must not raise
        assert done["dimensions"]["scope_edges"]["outcome"] == "unanswered"
        assert done["answers"] == 1, "the answer itself is still on record"
    finally:
        db.close()


# ---- deferral is the author's, and it sticks ------------------------------------------
def test_the_author_can_defer_explicitly(client, auth, prd):
    """Deferring is a decision, not something a model infers — and on a stub instance
    this route is the only way to record one."""
    r = client.post(f"/api/prds/{prd}/grill/defer",
                    json={"dimension": "contracts", "reason": "wire format after the spike"},
                    headers=auth)
    assert r.status_code == 200, r.text
    d = r.json()["dimensions"]["contracts"]
    assert d["outcome"] == "deferred" and "spike" in d["note"]


def test_a_later_round_never_downgrades_a_deferral(client, auth, prd, monkeypatch):
    """An author's decision to leave something open is theirs. A later classification
    that didn't see the deferral restated must not quietly reopen it — that would make
    deferral useless in any conversation that continues."""
    client.post(f"/api/prds/{prd}/grill/defer",
                json={"dimension": "contracts", "reason": "after the spike"}, headers=auth)
    _fake_model(monkeypatch, json.dumps(
        {name: {"outcome": "unanswered", "note": "reopened"} for name in prd_svc.DIMENSIONS}
    ))
    _apply(client, auth, prd, _qa(1))
    assert _state(client, auth, prd)["dimensions"]["contracts"]["outcome"] == "deferred"


def test_a_deferred_dimension_lets_the_grill_complete(client, auth, prd):
    """End to end on the stub: three answers plus one explicit deferral is a finished
    grill. This is the AL-303 case that must work on the shipped default."""
    _apply(client, auth, prd, _qa(3))
    client.post(f"/api/prds/{prd}/grill/defer",
                json={"dimension": "open_decisions", "reason": "pricing after beta"},
                headers=auth)
    state = _state(client, auth, prd)
    assert state["complete"] is True, state["outstanding"]
    assert state["deferred"] == ["open_decisions"]


def test_an_unknown_dimension_is_refused(client, auth, prd):
    r = client.post(f"/api/prds/{prd}/grill/defer",
                    json={"dimension": "vibes", "reason": "x"}, headers=auth)
    assert r.status_code == 422, r.text


# ---- a fresh grill closes open_decisions once every answer is folded (GRPH-2245) ------
# Seen on GRPH-P113: a fresh grill, every other dimension closed, and each round asked
# three finer questions about answers already folded into the body. The grader below is
# that grader — `open_decisions` is never settled by it.
FRESH_BODY = (
    "# Spec\n\n"
    "## Problem\n\nRuns are slow.\n\n"
    "## Decisions\n\nNone yet.\n\n"
    "## Acceptance\n\n- Decisions: the compare is one call.\n"
)
FRESH_ANSWERS = [
    "Compare takes one pair per call, never several.",
    "A retried lease is owned by the agent that took it first.",
    "Quick coverage is counted per leaf test module.",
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
    rounds = {"n": 0}

    class _Chat:
        def chat(self, **kw):
            rounds["n"] += 1
            n = rounds["n"]
            return json.dumps({
                "scope_edges": {"outcome": "resolved", "note": "one pair", "answered_by": 1},
                "failure_modes": {"outcome": "resolved", "note": "lease", "answered_by": 1},
                "contracts": {"outcome": "resolved", "note": "per leaf", "answered_by": 1},
                "open_decisions": {"outcome": "unanswered",
                                   "note": f"Still open: side effects {n}? "
                                           f"A late outcome {n}? A suite change {n}?"},
            })

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_chat",
                        lambda db, pid: Resolved("anthropic", _Chat()))
    return rounds


def _fresh_answer(db, prd, text, *, fold: str | None = None):
    """Fold `fold` (default: the answer itself) into Decisions, then record the answer."""
    decisions = prd_svc.section_content(prd.body, "Decisions")
    prd_svc.update_prd(db, prd.id, section="Decisions",
                       body=f"{decisions}\n\n{text if fold is None else fold}\n")
    db.refresh(prd)
    history = prd_svc.grill_history(db, prd.id, since=prd_svc.grill_window(db, prd.id))
    prd_svc.record_grill_turns(db, prd.id, history + [{"role": "user", "text": text}],
                               via="agent", actor="agent:t")
    return prd_svc.classify_grill(db, prd)


def test_a_fresh_grill_completes_once_every_answer_is_folded(db, finer_grader):
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    rounds = 0
    for text in FRESH_ANSWERS:
        done = _fresh_answer(db, prd, text)
        rounds += 1
        if done["complete"]:
            break

    assert done["complete"] is True, done["outstanding"]
    assert rounds == 1, "the grader's finer follow-ups were counted as outstanding"
    assert prd.status == "approved"
    assert done["outstanding"] == []
    note = done["dimensions"]["open_decisions"]["note"]
    assert "optional follow-ups" in note and "A late outcome 1?" in note, note
    assert done["completed_because"] == (
        "every answer folded; open_decisions closed with 3 optional follow-ups")
    assert done["optional_followups"] == ["side effects 1?",
                                          "A late outcome 1?", "A suite change 1?"]


def test_one_paraphrased_answer_keeps_open_decisions_open(db, finer_grader):
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    _fresh_answer(db, prd, FRESH_ANSWERS[0],
                  fold="Compare handles a single pair on each call.")
    for text in FRESH_ANSWERS[1:]:
        done = _fresh_answer(db, prd, text)

    assert done["complete"] is False
    assert done["outstanding"] == ["open_decisions"]
    assert done["completed_because"] == "" and done["optional_followups"] == []
    assert prd.status != "approved"


def test_another_dimension_open_keeps_open_decisions_open(db, monkeypatch):
    class _Chat:
        def chat(self, **kw):
            return json.dumps({
                "scope_edges": {"outcome": "resolved", "note": "x", "answered_by": 1},
                "failure_modes": {"outcome": "unanswered", "note": "What on timeout?"},
                "contracts": {"outcome": "resolved", "note": "x", "answered_by": 1},
                "open_decisions": {"outcome": "unanswered", "note": "Finer?"},
            })

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_chat",
                        lambda db, pid: Resolved("anthropic", _Chat()))
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    done = _fresh_answer(db, prd, FRESH_ANSWERS[0])
    assert done["outstanding"] == ["failure_modes", "open_decisions"]


def test_an_unanswered_round_question_keeps_open_decisions_open(db, finer_grader):
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    prd_svc.remember_grill_round(db, prd.id, "- How does compare pair runs?\n"
                                             "- Who owns the drain when it starves?")
    done = _fresh_answer(db, prd, FRESH_ANSWERS[0])

    assert done["outstanding"] == ["open_decisions"]
    assert done["complete"] is False


def test_a_fresh_grill_with_no_answers_is_unchanged(db, finer_grader):
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    done = prd_svc.classify_grill(db, prd)
    assert done["complete"] is False
    assert "open_decisions" in done["outstanding"]


# ---- a paraphrased answer is named, not hidden behind body_absorbed (GRPH-2802) -------
# Seen grilling GRPH-P136: 78 answers, every round's questions answered, and every return
# said `body_absorbed: true` and `answers_body_has_not_absorbed: 0` while 16 answers sat
# paraphrased in the body and held the folded-answers exit shut. Nothing said which.
def _mcp(client, key, tool, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key}).json()["result"]
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


def test_the_service_names_a_paraphrased_answer_and_its_missing_sentence(db, finer_grader):
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    _fresh_answer(db, prd, FRESH_ANSWERS[0],
                  fold="Compare handles a single pair on each call.")
    done = _fresh_answer(db, prd, FRESH_ANSWERS[1])

    assert done["outstanding"] == ["open_decisions"]
    assert done["answers_not_in_body"] == 1
    assert done["unfolded_answers"] == [{
        "answer": 1, "seq": done["unfolded_answers"][0]["seq"],
        "missing_sentences": [FRESH_ANSWERS[0]]}]


def test_answer_grill_and_grill_prd_name_the_paraphrased_answer(client, auth, db, finer_grader,
                                                                monkeypatch):
    """The P136 replay: answer first, fold a paraphrase after (so the edit-ordering check
    reads absorbed), then a verbatim answer. The result names answer 1 and its sentence,
    and does not call the body absorbed."""
    key = client.post("/api/api-keys", json={"name": "griller"},
                      headers=auth).json()["plaintext"]
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    pid = prd.key

    _mcp(client, key, "answer_grill", {"prd_id": pid, "answer": FRESH_ANSWERS[0]})
    decisions = prd_svc.section_content(prd.body, "Decisions")
    prd_svc.update_prd(db, prd.id, section="Decisions",
                       body=f"{decisions}\n\nCompare handles a single pair on each call.\n\n"
                            f"{FRESH_ANSWERS[1]}\n")
    out = _mcp(client, key, "answer_grill", {"prd_id": pid, "answer": FRESH_ANSWERS[1]})

    assert out["complete"] is False
    assert out["outstanding"] == ["open_decisions"]
    assert out["outstanding_questions"] == []
    assert out["answers_not_in_body"] == 1
    assert [(u["answer"], u["missing_sentences"]) for u in out["unfolded_answers"]] == [
        (1, [FRESH_ANSWERS[0]])]
    assert out["body_absorbed"] is False
    assert out["answers_body_has_not_absorbed"] == 1

    monkeypatch.setattr(prd_svc, "grill_questions", lambda _db, _pid, **_kw: ("- Finer?", False))
    asked = _mcp(client, key, "grill_prd", {"prd_id": pid})
    assert asked["answers_not_in_body"] == 1
    assert asked["unfolded_answers"][0]["answer"] == 1
    assert asked["unfolded_answers"][0]["missing_sentences"] == [FRESH_ANSWERS[0]]


def test_a_word_for_word_grill_reports_nothing_unfolded(client, auth, db, finer_grader):
    key = client.post("/api/api-keys", json={"name": "griller"},
                      headers=auth).json()["plaintext"]
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    decisions = prd_svc.section_content(prd.body, "Decisions")
    prd_svc.update_prd(db, prd.id, section="Decisions",
                       body=f"{decisions}\n\n{FRESH_ANSWERS[0]}\n")
    out = _mcp(client, key, "answer_grill", {"prd_id": prd.key, "answer": FRESH_ANSWERS[0]})

    assert out["complete"] is True, out
    assert out["answers_not_in_body"] == 0 and out["unfolded_answers"] == []
    assert out["body_absorbed"] is True
    assert out["completed_because"].startswith(prd_svc.FOLDED_PREFIX)


def test_answer_grill_that_completes_a_grill_with_the_answer_in_the_spec_draft_is_absorbed(
        client, auth, db, finer_grader):
    """GRPH-3387: the call that finishes the grill approves the PRD and locks the spec
    draft; the answer is in that locked version, so it reports `body_absorbed: true`."""
    from app.services import documents as docs

    key = client.post("/api/api-keys", json={"name": "griller"},
                      headers=auth).json()["plaintext"]
    prd = prd_svc.create_prd(db, title="Fresh", project_id="core", body=FRESH_BODY)
    docs.put_document(db, project_id="core", kind="system_spec",
                      body=(f"## Flow\n{FRESH_ANSWERS[0]}\n"
                            "```mermaid\n%% type: user-flow\nflowchart LR\n  A-->B\n```\n"
                            "\n## Rules\nmust hold\n"),
                      title="Flow", slug="flow",
                      prd_id=prd.id, created_by="user:test")
    out = _mcp(client, key, "answer_grill", {"prd_id": prd.key, "answer": FRESH_ANSWERS[0]})

    assert out["complete"] is True, out
    assert out["body_absorbed"] is True, out
    assert out["unfolded_answers"] == []
