"""GRPH-2240 — a fix tagged `wait:decision` with no question could not be cleared.

`resolve_item` refused it as a typed wait ("answer it"), and `answer_wait` refused it as "not a
decision wait" because it carried no question payload. One predicate (`is_decision_wait`) now
decides both, so the exit the refusal names is open: answer it, then the planner's resolution
goes through.
"""
from __future__ import annotations

import pytest

from app.models import Item
from app.services import items as items_svc
from app.services import waits as waits_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _grph_2020_shape(db) -> Item:
    """kind=fix, blocked, `wait:decision`, no question/options — what stalled the drain."""
    it = items_svc.create_item(db, project_id="core", title="close me as superseded")
    it.kind = "fix"
    it.status = "blocked"
    it.blocker = "planner: please close this as superseded by the newer fix"
    it.tags = ["wait:decision"]
    it.decision = None
    db.commit()
    db.refresh(it)
    return it


def test_both_services_agree_on_what_a_decision_wait_is(db):
    wait = _grph_2020_shape(db)
    assert waits_svc.is_decision_wait(wait)
    newer = items_svc.create_item(db, project_id="core", title="the newer fix")

    with pytest.raises(items_svc.ResolutionRefused) as e:
        items_svc.resolve_item(db, wait.id, kind="superseded", of=newer.key,
                               reason="newer fix covers it", actor="owner")
    db.rollback()
    assert e.value.reason == "typed_wait"
    assert "answer" in str(e.value)


def test_answering_the_tag_only_wait_lets_the_resolution_through(db):
    """Sabotage: restore `not wait.decision` in answer_wait's guard and this fails with
    `not a decision wait` — the GRPH-2020 dead end."""
    wait = _grph_2020_shape(db)
    newer = items_svc.create_item(db, project_id="core", title="the newer fix")

    out = waits_svc.answer_wait(db, wait.id, text="close it as superseded by the newer fix")
    assert out["answer"]["text"].startswith("close it")
    db.refresh(wait)
    assert not waits_svc.is_decision_wait(wait)
    assert wait.status != "blocked"
    assert wait.decision["answer"]["text"].startswith("close it")

    closed = items_svc.resolve_item(db, wait.id, kind="superseded", of=newer.key,
                                    reason="newer fix covers it", actor="owner")
    assert closed.status == "done"
    assert closed.resolution["kind"] == "superseded"
    assert closed.resolution["of"] == newer.key


def test_a_tag_only_wait_still_refuses_a_second_answer(db):
    wait = _grph_2020_shape(db)
    waits_svc.answer_wait(db, wait.id, text="first")
    db.refresh(wait)
    # The tag is gone once answered, so it no longer reads as a decision wait at all.
    with pytest.raises(waits_svc.ActionRefused):
        waits_svc.answer_wait(db, wait.id, text="second")
    db.rollback()


def test_a_non_decision_typed_wait_keeps_its_own_refusal(db):
    it = items_svc.create_item(db, project_id="core", title="needs a deploy")
    it.status = "blocked"
    it.blocker = "deploy needed"
    it.tags = ["wait:deploy"]
    db.commit()
    newer = items_svc.create_item(db, project_id="core", title="other")
    assert not waits_svc.is_decision_wait(it)
    with pytest.raises(items_svc.ResolutionRefused) as e:
        items_svc.resolve_item(db, it.id, kind="superseded", of=newer.key,
                               reason="x", actor="owner")
    db.rollback()
    assert e.value.reason == "typed_wait"
    assert "typed human wait" in str(e.value)
    with pytest.raises(waits_svc.ActionRefused, match="not a decision wait"):
        waits_svc.answer_wait(db, it.id, text="nope")
    db.rollback()
