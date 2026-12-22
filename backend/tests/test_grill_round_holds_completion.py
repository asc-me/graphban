"""A grill does not complete while a question from the latest `grill_prd` round is
unanswered (GRPH-2184).

Found re-grilling GRPH-P111: `grill_prd` asked three questions, the owner agreed to all
three, and the answers were relayed one at a time. After the second `answer_grill` every
dimension graded resolved, the grill returned `complete: true`, and the body froze with
the third decision never folded. `grill_prd` wrote no turn, so nothing on the server knew
a third question had been put to the author.

The grader here is forced to resolve every dimension on the first answer — the failure
was a grader taking a dimension as settled from earlier answers — so the only thing that
can hold the grill is the round itself.
"""
from __future__ import annotations

import json

import pytest

THREE = (
    "- Which tier does Kotlin get?\n"
    "- What counts as a regex match being missing?\n"
    "- How do semgrep findings fit the finding shape?\n"
)


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "griller"}, headers=auth).json()["plaintext"]


@pytest.fixture()
def prd(client, auth):
    return client.post("/api/prds", json={
        "title": "A spec to grill", "project_id": "core",
        "body": "# A spec\n\n## D1 — the thing\n\nbuild the thing, carefully and well.\n\n"
                "## Acceptance\n\n- D1 — the thing is built.\n",
    }, headers=auth).json()


@pytest.fixture()
def lenient_grader(monkeypatch):
    """Every dimension resolved from the first answer on, as the P111 grader judged."""
    from app.services import prds as prd_svc

    monkeypatch.setattr(prd_svc, "_stub_classification", lambda answers: {
        name: {"outcome": "resolved", "answered_by": 1, "note": "judged from earlier answers"}
        for name in prd_svc.DIMENSIONS
    } if answers else {})


@pytest.fixture()
def three_questions(monkeypatch):
    from app.services import prds as prd_svc

    # grill_prd passes project_id= after it has already resolved the row (GRPH-2674).
    monkeypatch.setattr(
        prd_svc, "grill_questions", lambda _db, _pid, **_kw: (THREE, False))


def _call(client, key, tool, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key}).json()["result"]
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


def _status(client, auth, prd):
    return client.get(f"/api/prds/{prd['id']}", headers=auth).json()["status"]


def test_two_answers_to_three_questions_do_not_complete(
    client, auth, key, prd, lenient_grader, three_questions,
):
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert asked["turns_recorded"] == 0, "grill_prd still records no turn"
    assert len(asked["outstanding_questions"]) == 3

    _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "Kotlin is tier two."})
    out = _call(client, key, "answer_grill",
                {"prd_id": prd["id"], "answer": "Missing means no match in any file."})

    assert out["outstanding"] == [], "the grader resolved every dimension"
    assert out["complete"] is False
    assert out["outstanding_questions"] == ["How do semgrep findings fit the finding shape?"]
    assert _status(client, auth, prd) != "approved", "the body froze with a question open"


def test_answering_the_third_completes_as_before(
    client, auth, key, prd, lenient_grader, three_questions,
):
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    for answer in ("Kotlin is tier two.", "Missing means no match in any file."):
        _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": answer})
    out = _call(client, key, "answer_grill",
                {"prd_id": prd["id"], "answer": "Defer the semgrep shape to the next version."})

    assert out["outstanding_questions"] == []
    assert out["complete"] is True
    assert _status(client, auth, prd) == "approved"


def test_one_answer_numbering_all_three_covers_the_round(
    client, auth, key, prd, lenient_grader, three_questions,
):
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": (
        "1. Kotlin is tier two.\n2. Missing means no match.\n3. Semgrep maps to path+summary."
    )})

    assert out["outstanding_questions"] == []
    assert out["complete"] is True


def test_a_later_round_that_says_stop_does_not_answer_the_open_question(
    client, auth, key, prd, lenient_grader, monkeypatch,
):
    from app.services import prds as prd_svc

    rounds = iter([THREE, prd_svc._GRILL_STOP])
    monkeypatch.setattr(
        prd_svc, "grill_questions", lambda _db, _pid, **_kw: (next(rounds), False))

    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    for answer in ("Kotlin is tier two.", "Missing means no match in any file."):
        _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": answer})
    again = _call(client, key, "grill_prd", {"prd_id": prd["id"]})

    assert again["outstanding_questions"] == ["How do semgrep findings fit the finding shape?"]
    assert _status(client, auth, prd) != "approved"


def test_a_read_only_key_asking_holds_nothing(
    client, auth, prd, lenient_grader, three_questions,
):
    ro = client.post("/api/api-keys", json={"name": "reader", "scopes": ["read"]},
                     headers=auth).json()["plaintext"]
    asked = _call(client, ro, "grill_prd", {"prd_id": prd["id"]})
    assert asked["outstanding_questions"] == []


def test_a_rebaseline_window_drops_the_old_round(client):
    """A round asked before the evidence window moved belongs to a finished interrogation."""
    from app.db import SessionLocal
    from app.services import prds as prd_svc

    db = SessionLocal()
    try:
        prd = prd_svc.create_prd(db, title="Spec", project_id="core", body="# Spec\n")
        prd_svc.remember_grill_round(db, prd.id, THREE)
        assert len(prd_svc.unanswered_round_questions(db, prd.id)) == 3
        prd_svc.record_grill_turns(db, prd.id, [{"role": "user", "text": "one"}])
        prd.grill_from_seq = 1
        db.commit()
        assert prd_svc.unanswered_round_questions(db, prd.id) == []
    finally:
        db.close()


# ---- rounds stored before GRPH-2233 (GRPH-2235) ---------------------------------------
# Before GRPH-2233 a round held one entry per `?` sentence. Three numbered grader questions
# of three sentences each became nine entries, and every later round carried the unanswered
# ones forward ahead of its own questions, so the author owed one answer per fragment.

NINE = (
    "1. Which tier does Kotlin get? Is that the same for Java? If not, why not?\n"
    "2. What counts as a regex match being missing? Per file? Or per repo?\n"
    "3. How do semgrep findings fit the finding shape? Is severity kept? Who maps it?\n"
)


def _store_legacy_round(prd_id: str) -> list[str]:
    """Store NINE the way a pre-GRPH-2233 `remember_grill_round` did: no shape, one entry
    per sentence, counted from the first turn."""
    from app.db import SessionLocal
    from app.models import Prd
    from app.services import prds as prd_svc

    sentences = prd_svc._questions_in(NINE)
    assert len(sentences) == 9
    db = SessionLocal()
    try:
        db.get(Prd, prd_id).grill_round = {"from_seq": 0, "questions": sentences}
        db.commit()
    finally:
        db.close()
    return sentences


def test_a_legacy_round_does_not_demand_one_answer_per_stale_sentence(
    client, auth, key, prd, lenient_grader, three_questions,
):
    from app.db import SessionLocal
    from app.services import prds as prd_svc

    _store_legacy_round(prd["id"])
    db = SessionLocal()
    try:
        # Two earlier answers settled two of the three numbered questions.
        prd_svc.record_grill_turns(db, prd["id"], [
            {"role": "user", "text": "Kotlin is tier two, Java too."},
            {"role": "user", "text": "Missing means no match in any file."},
        ])
    finally:
        db.close()

    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert asked["outstanding_questions"] == [
        "Which tier does Kotlin get?",
        "What counts as a regex match being missing?",
        "How do semgrep findings fit the finding shape?",
    ], "no stale sentence is carried into the new round"

    out = None
    for answer in ("Kotlin is tier two.", "Missing means no match.", "Semgrep maps to path."):
        out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": answer})
    assert out["outstanding_questions"] == []
    assert out["complete"] is True
    assert _status(client, auth, prd) == "approved"


def test_a_legacy_round_is_dropped_once_every_dimension_is_resolved(client):
    from app.db import SessionLocal
    from app.models import Prd
    from app.services import prds as prd_svc

    db = SessionLocal()
    try:
        p = prd_svc.create_prd(db, title="Spec", project_id="core", body="# Spec\n")
        prd_svc.record_grill_turns(db, p.id, [{"role": "user", "text": "an earlier answer"}])
        p.grill_round = {"from_seq": 1, "questions": prd_svc._questions_in(NINE)}
        db.commit()
        # Dimensions still open: the sentences are held together as ONE question.
        assert prd_svc.unanswered_round_questions(db, p.id) == [
            " ".join(prd_svc._questions_in(NINE))
        ]
        for name in prd_svc.DIMENSIONS:
            db.add(prd_svc.GrillDimension(prd_id=p.id, dimension=name, outcome="resolved"))
        db.commit()
        assert prd_svc.unanswered_round_questions(db, p.id) == []
        assert db.get(Prd, p.id).grill_round["questions"], "repaired on read, not rewritten"
    finally:
        db.close()


def test_a_round_in_the_current_shape_is_unchanged_by_the_repair(client):
    from app.db import SessionLocal
    from app.services import prds as prd_svc

    db = SessionLocal()
    try:
        p = prd_svc.create_prd(db, title="Spec", project_id="core", body="# Spec\n")
        asked = prd_svc.remember_grill_round(db, p.id, NINE)
        stored = dict(p.grill_round)
        assert stored["shape"] == prd_svc._ROUND_SHAPE
        assert len(asked) == 3
        assert prd_svc._repaired_round(db, p.id, stored) == stored
        for name in prd_svc.DIMENSIONS:
            db.add(prd_svc.GrillDimension(prd_id=p.id, dimension=name, outcome="resolved"))
        db.commit()
        assert prd_svc._repaired_round(db, p.id, stored) == stored
        assert prd_svc.unanswered_round_questions(db, p.id) == asked
    finally:
        db.close()
