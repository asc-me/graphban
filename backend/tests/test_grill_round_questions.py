"""One answer that covers several round questions retires each of them (GRPH-2357).

Seen on GRPH-P120's rebaseline grill on 2026-12-08: every dimension resolved and the body
had absorbed every answer, yet `outstanding_questions` kept questions answers had answered
word for word. Each answer retired exactly one question, and each further `grill_prd`
opened three more on top, so the grill only completed after one answer per open question.
"""
from __future__ import annotations

import pytest

from tests.test_grill_round import (  # noqa: F401 — fixtures
    _answer, _call, _prd, db, key, lenient_grader, rounds,
)

THREE = (
    "1. How does a worker recover an expired lease?\n"
    "2. What exit code does bench compare return on a regression?\n"
    "3. Who reads the yield report?\n"
)


def test_one_answer_covering_two_questions_retires_both(client, auth, key, rounds):
    prd = _prd(client, auth)
    rounds.append(THREE)
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert len(asked["outstanding_questions"]) == 3

    out = _answer(client, key, prd, "A worker recovers an expired lease by reclaiming it, "
                                    "and the owner reads the yield report.")
    assert out["outstanding_questions"] == [
        "What exit code does bench compare return on a regression?",
    ]
    assert out["complete"] is False


def test_replay_grph_p120_the_worded_answer_retires_its_question(client, auth, key, rounds):
    prd = _prd(client, auth)
    rounds.append("- Is a worktree at the scratchpad root itself kept?\n"
                  "- How long is a pruned branch kept on the remote?\n"
                  "- Who is told when a scratchpad is reaped?\n")
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    out = _answer(client, key, prd,
                  "The owner is told when a scratchpad is reaped; a worktree at the root "
                  "itself is kept as one under it is.")
    assert out["outstanding_questions"] == [
        "How long is a pruned branch kept on the remote?",
    ]


def test_an_answer_sharing_a_word_with_another_question_retires_only_its_own(
    client, auth, key, rounds,
):
    prd = _prd(client, auth)
    rounds.append(THREE)
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    out = _answer(client, key, prd, "The owner reads the yield report after each worker run.")
    assert out["outstanding_questions"] == [
        "How does a worker recover an expired lease?",
        "What exit code does bench compare return on a regression?",
    ]


def test_a_finished_grill_opens_no_new_round(client, auth, key, rounds, db):
    from app.services import prds as prd_svc

    prd = _prd(client, auth)
    rounds.extend(["- Who reads the yield report?\n",
                   "1. What is the timeout?\n2. Is the order stable?\n3. Who is paged?\n"])
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    out = _answer(client, key, prd, "The owner reads the yield report.")
    assert out["complete"] is True, out

    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert asked["outstanding_questions"] == []
    assert asked["complete"] is True
    assert prd_svc.completion(db, prd["id"])["complete"] is True


def test_a_finished_grill_is_told_to_stop_not_asked_again(client, auth, key, rounds,
                                                          monkeypatch, db):
    """The real `grill_questions` asks no model once the grill is complete."""
    from app.services import prds as prd_svc

    prd = _prd(client, auth)
    rounds.append("- Who reads the yield report?\n")
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert _answer(client, key, prd, "The owner reads the yield report.")["complete"] is True

    monkeypatch.undo()  # back to the real grill_questions; the grader is no longer asked
    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda *a, **k: pytest.fail("a finished grill asked the model"))
    text, retried = prd_svc.grill_questions(db, prd["id"])
    assert text == prd_svc._GRILL_STOP
    assert retried is False
