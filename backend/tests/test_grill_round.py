"""The grill round floor counts questions in the unit answers retire them in (GRPH-2233).

Seen on GBC-P23 and GRPH-P113: every dimension graded resolved, yet `complete` stayed
false, `outstanding_questions` kept questions already answered, and the grill reported
`stalled: true`. Three defects in the GRPH-2184 floor:

1. A round was stored one entry per `?` sentence, but answers retire one question each —
   so "Does X …? If the latter, how …?" needed two answers.
2. Carried questions only grew, so answers to new questions kept landing on old entries.
3. A round's copy of the acceptance question outlived the `## Acceptance` list that fixed it.

The grader resolves every dimension from the first answer, so only the round (and the
body's acceptance list) can hold these grills.
"""
from __future__ import annotations

import json

import pytest

THREE_WITH_FOLLOW_UPS = (
    "A few things are still open.\n\n"
    "1. Does the scanner run per file or per tree? If the latter, how are partial runs "
    "reported?\n"
    "2. What counts as a missing match?\n"
    "3. Are findings deduplicated across runs? If so, what is the key?\n"
)
INLINE = (
    "# A spec\n\n"
    "## D1 — the scanner\n\nRun semgrep over the tree.\n\n"
    "Acceptance: findings land in the finding shape.\n"
)
LISTED = (
    "# A spec\n\n"
    "## D1 — the scanner\n\nRun semgrep over the tree.\n\n"
    "## Acceptance\n\n"
    "- D1 — the scanner: findings land in the finding shape.\n"
)


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "griller"}, headers=auth).json()["plaintext"]


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def lenient_grader(monkeypatch):
    from app.services import prds as prd_svc

    monkeypatch.setattr(prd_svc, "_stub_classification", lambda answers: {
        name: {"outcome": "resolved", "answered_by": 1, "note": "settled"}
        for name in prd_svc.DIMENSIONS
    } if answers else {})


@pytest.fixture()
def rounds(monkeypatch):
    """Each `grill_prd` call asks the next text pushed onto the returned list."""
    from app.services import prds as prd_svc

    queue: list[str] = []
    monkeypatch.setattr(prd_svc, "grill_questions", lambda _db, _pid: (queue.pop(0), False))
    return queue


def _prd(client, auth, body=LISTED):
    r = client.post("/api/prds", json={"title": "Spec", "project_id": "core", "body": body},
                    headers=auth)
    assert r.status_code == 201, r.text
    return r.json()


def _call(client, key, tool, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key}).json()["result"]
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


def _answer(client, key, prd, text):
    return _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": text})


def _status(client, auth, prd):
    return client.get(f"/api/prds/{prd['id']}", headers=auth).json()["status"]


def test_a_question_with_a_follow_up_is_one_question(client, auth, key, rounds):
    prd = _prd(client, auth)
    rounds.append(THREE_WITH_FOLLOW_UPS)
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert asked["outstanding_questions"] == [
        "Does the scanner run per file or per tree? If the latter, how are partial runs "
        "reported?",
        "What counts as a missing match?",
        "Are findings deduplicated across runs? If so, what is the key?",
    ]

    for text in ("Per tree; a partial run is reported as incomplete.",
                 "No match in any file.",
                 "Yes, keyed on path and rule."):
        out = _answer(client, key, prd, text)

    assert out["outstanding"] == []
    assert out["outstanding_questions"] == []
    assert out["complete"] is True, out
    assert out["stalled"] is False
    assert _status(client, auth, prd) == "approved"


def test_a_question_wrapped_over_lines_is_one_question():
    from app.services import prds as prd_svc

    text = ("**Contracts**\n\n"
            "1. Does the report list each finding once?\n"
            "   If not, which one wins?\n\n"
            "   And is the order stable?\n"
            "2. Who reads it?\n\n"
            "Anything else on timeouts? Say so.\n")
    assert prd_svc._round_questions(text) == [
        "Does the report list each finding once? If not, which one wins? "
        "And is the order stable?",
        "Who reads it?",
        "Anything else on timeouts?",
    ]


def test_a_carried_question_is_retired_by_the_answer_that_covers_it(
    client, auth, key, rounds,
):
    prd = _prd(client, auth)
    rounds.extend(["- What is A?\n- What is B?\n", "- What is C?\n"])
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    _answer(client, key, prd, "A is the scanner.")
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert asked["outstanding_questions"] == ["What is B?", "What is C?"]

    _answer(client, key, prd, "B is the report.")
    out = _answer(client, key, prd, "C is the finding shape.")

    assert out["outstanding_questions"] == []
    assert out["complete"] is True, out


def test_a_round_re_asking_a_carried_question_does_not_add_it_twice(
    client, auth, key, rounds,
):
    prd = _prd(client, auth)
    rounds.extend(["- What is A?\n- What is B?\n", "- what is  B?\n- What is C?\n"])
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    _answer(client, key, prd, "A is the scanner.")
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert asked["outstanding_questions"] == ["What is B?", "What is C?"]


def test_the_acceptance_question_goes_once_the_body_has_the_list(client, auth, key, db):
    from app.services import prds as prd_svc

    prd = _prd(client, auth, INLINE)
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert prd_svc.ACCEPTANCE_QUESTION in asked["questions"]
    assert any(q.startswith(prd_svc.ACCEPTANCE_QUESTION) for q in asked["outstanding_questions"])

    r = client.patch(f"/api/prds/{prd['id']}", json={"body": LISTED}, headers=auth)
    assert r.status_code == 200, r.text

    done = prd_svc.completion(db, prd["id"])
    assert done["answers"] == 0, "no answer was recorded"
    assert not any(q.startswith(prd_svc.ACCEPTANCE_QUESTION)
                   for q in done["outstanding_questions"]), done["outstanding_questions"]


def test_replay_grph_p113(client, auth, key, rounds):
    """3 rounds, 6 answers, the acceptance list added mid-grill: it completes."""
    from app.services import prds as prd_svc

    prd = _prd(client, auth, INLINE)
    rounds.extend([
        "1. Does the scanner run per tree? If so, what about partial runs?\n"
        "2. What is a missing match? Is an empty file one?\n\n"
        f"- {prd_svc.ACCEPTANCE_QUESTION}\n",
        "1. What is the finding shape? Does it carry the rule id?\n"
        "2. Who reads the report?\n"
        "3. What happens on timeout? If it retries, how often?\n",
        "1. Is the order stable? If not, why not?\n",
    ])

    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    _answer(client, key, prd, "Per tree; partial runs are reported incomplete.")
    out = _answer(client, key, prd, "No match in any file; an empty file is not one.")
    assert out["outstanding"] == []
    assert len(out["outstanding_questions"]) == 1, "only the body's acceptance list holds it"
    assert out["complete"] is False

    r = client.patch(f"/api/prds/{prd['id']}", json={"body": LISTED}, headers=auth)
    assert r.status_code == 200, r.text

    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert len(asked["outstanding_questions"]) == 3
    _answer(client, key, prd, "Path, rule id and summary.")
    out = _answer(client, key, prd, "The owner reads it.")
    assert out["complete"] is False
    assert out["stalled"] is False

    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert asked["outstanding_questions"] == [
        "What happens on timeout? If it retries, how often?",
        "Is the order stable? If not, why not?",
    ]
    _answer(client, key, prd, "One retry, then reported incomplete.")
    out = _answer(client, key, prd, "Stable: sorted by path then rule.")

    assert out["answers"] == 6
    assert out["outstanding_questions"] == []
    assert out["stalled"] is False
    assert out["complete"] is True, out
    assert _status(client, auth, prd) == "approved"


# ---- which question an answer retires (GRPH-2237) ------------------------------------
# Re-grilling GRPH-P113 on 2026.12.13: round 3 asked three questions, the author answered
# all three, and each answer retired the oldest carried question instead — the three just
# answered stayed listed. Answers are matched to the question they answer.


def test_an_answer_retires_the_question_it_answers_not_the_oldest(
    client, auth, key, rounds,
):
    prd = _prd(client, auth)
    rounds.extend([
        "- How does a worker recover an expired lease?\n"
        "- What exit code does bench compare return on a regression?\n",
        "- How granular is the yield report, per task or per run?\n",
    ])
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert asked["outstanding_questions"] == [
        "How does a worker recover an expired lease?",
        "What exit code does bench compare return on a regression?",
        "How granular is the yield report, per task or per run?",
    ]

    out = _answer(client, key, prd, "The yield report is granular per task.")
    assert out["outstanding_questions"] == [
        "How does a worker recover an expired lease?",
        "What exit code does bench compare return on a regression?",
    ]
    out = _answer(client, key, prd, "Bench compare exits 1 on any regression.")
    assert out["outstanding_questions"] == ["How does a worker recover an expired lease?"]
    out = _answer(client, key, prd, "The lease expires and the worker reclaims it.")
    assert out["outstanding_questions"] == []
    assert out["complete"] is True, out


def test_an_answer_matching_no_question_retires_the_oldest(client, auth, key, rounds):
    prd = _prd(client, auth)
    rounds.append("- How does a worker recover an expired lease?\n"
                  "- What exit code does bench compare return?\n")
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    out = _answer(client, key, prd, "Agreed, as proposed.")
    assert out["outstanding_questions"] == ["What exit code does bench compare return?"]


def test_a_listed_answer_retires_each_question_its_items_answer(client, auth, key, rounds):
    prd = _prd(client, auth)
    rounds.append("1. How does a worker recover an expired lease?\n"
                  "2. What exit code does bench compare return?\n"
                  "3. Who reads the yield report?\n")
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    out = _answer(client, key, prd, "Two of them:\n1. The owner reads the yield report.\n"
                                    "2. Bench compare exits 1.\n")
    assert out["outstanding_questions"] == ["How does a worker recover an expired lease?"]


def test_no_answers_still_refuses_completion(client, auth, key, rounds, db):
    from app.services import prds as prd_svc

    prd = _prd(client, auth)
    rounds.append("- What exit code does bench compare return?\n")
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    done = prd_svc.completion(db, prd["id"])
    assert done["answers"] == 0
    assert done["complete"] is False
    assert done["outstanding_questions"] == ["What exit code does bench compare return?"]


def test_replay_rounds_answered_out_of_order_complete(client, auth, key, rounds):
    """GRPH-2233-format rounds, answered in reverse: the list empties and the grill completes."""
    prd = _prd(client, auth)
    rounds.extend([
        "1. Does the scanner run per tree? If so, what about partial runs?\n"
        "2. What is a missing match? Is an empty file one?\n",
        "1. What is the finding shape? Does it carry the rule id?\n"
        "2. What happens on timeout? If it retries, how often?\n",
    ])
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert len(asked["outstanding_questions"]) == 4

    out = _answer(client, key, prd, "On timeout it retries once.")
    assert "What happens on timeout? If it retries, how often?" not in out["outstanding_questions"]
    out = _answer(client, key, prd, "The finding shape carries path and rule id.")
    out = _answer(client, key, prd, "An empty file is not a missing match.")
    assert out["outstanding_questions"] == [
        "Does the scanner run per tree? If so, what about partial runs?",
    ]
    assert out["complete"] is False
    out = _answer(client, key, prd, "Per tree; partial runs are reported incomplete.")
    assert out["outstanding_questions"] == []
    assert out["complete"] is True, out
    assert _status(client, auth, prd) == "approved"
