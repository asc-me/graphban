"""Who may mark a fix for stable, and what the board is allowed to read (GRPH-2622)."""
from __future__ import annotations

import pytest

from app.models import Agent, BACKPORT_TAG
from app.schemas import ItemOut
from app.services import items as items_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def test_a_worker_cannot_add_or_remove_the_backport_tag(db):
    item = items_svc.create_item(db, title="fix the gate", project_id="core")
    with pytest.raises(ValueError, match="never a builder"):
        items_svc.update_item(db, item.id, actor_role="worker", tags=[BACKPORT_TAG])
    db.refresh(item)
    assert BACKPORT_TAG not in (item.tags or [])
    assert item.backport is None

    items_svc.update_item(db, item.id, actor_role="planner", tags=[BACKPORT_TAG])
    with pytest.raises(ValueError, match="never a builder"):
        items_svc.update_item(db, item.id, actor_role="worker", tags=[])
    db.refresh(item)
    assert BACKPORT_TAG in (item.tags or [])
    assert item.backport["state"] == "marked"


def test_a_worker_identity_is_refused_even_without_actor_role(db):
    db.add(Agent(id="GRPH-A9", project_id="core", number=9001, label="worker"))
    db.commit()
    item = items_svc.create_item(db, title="fix the gate", project_id="core")
    with pytest.raises(ValueError, match="never a builder"):
        items_svc.update_item(
            db, item.id, submitted_by="GRPH-A9", tags=[BACKPORT_TAG])


def test_a_planner_or_a_person_may_mark_it_and_a_worker_may_record_progress(db):
    item = items_svc.create_item(db, title="fix the gate", project_id="core")
    marked = items_svc.update_item(db, item.id, actor_role="person", tags=[BACKPORT_TAG])
    assert marked.backport["state"] == "marked"
    assert marked.backport_public["on_stable"] is False

    progressed = items_svc.update_item(
        db, item.id, actor_role="worker",
        backport={
            "state": "pending", "pr": "https://github.com/o/r/pull/9",
            "main_commit": "a" * 40, "branch": "backport/GRPH-1",
        },
    )
    assert progressed.backport["state"] == "pending"
    # Re-saving the tag does not knock a later state back to marked.
    again = items_svc.update_item(db, item.id, actor_role="planner", tags=[BACKPORT_TAG])
    assert again.backport["state"] == "pending"

    cleared = items_svc.update_item(db, item.id, actor_role="person", tags=[])
    assert cleared.backport is None
    assert cleared.backport_public is None


def test_create_refuses_a_worker_and_starts_a_planner_at_marked(db):
    with pytest.raises(ValueError, match="never a builder"):
        items_svc.create_item(
            db, title="no", project_id="core", tags=[BACKPORT_TAG], actor_role="worker")
    item = items_svc.create_item(
        db, title="yes", project_id="core", tags=[BACKPORT_TAG], actor_role="planner")
    assert item.backport["state"] == "marked"


def test_an_unmarked_item_omits_backport_and_only_on_stable_reads_as_landed(db):
    item = items_svc.create_item(db, title="ordinary", project_id="core")
    assert "backport" not in items_svc.item_dict(item)
    dumped = ItemOut.model_validate(item).model_dump()
    assert "backport" not in dumped

    item.tags = [BACKPORT_TAG]
    item.backport = {"state": "pending"}
    db.commit()
    db.refresh(item)
    public = item.backport_public
    assert public["state"] == "pending" and public["on_stable"] is False
    assert ItemOut.model_validate(item).model_dump()["backport"]["on_stable"] is False

    item.backport = {"state": "nope"}
    db.commit()
    db.refresh(item)
    assert item.backport_public["state"] == "marked"
    assert item.backport_public["on_stable"] is False

    item.backport = {"state": "on_stable", "stable_commit": "b" * 40}
    db.commit()
    db.refresh(item)
    assert item.backport_public["on_stable"] is True
    assert items_svc.item_dict(item)["backport"]["on_stable"] is True


def test_on_stable_requires_the_stable_commit(db):
    item = items_svc.create_item(db, title="fix the gate", project_id="core")
    items_svc.update_item(db, item.id, actor_role="planner", tags=[BACKPORT_TAG])
    with pytest.raises(ValueError, match="stable commit"):
        items_svc.update_item(
            db, item.id, actor_role="worker", backport={"state": "on_stable"})
    db.refresh(item)
    assert item.backport["state"] == "marked"
    assert item.backport["stable_commit"] == ""

    landed = items_svc.update_item(
        db, item.id, actor_role="worker",
        backport={"state": "on_stable", "stable_commit": "c" * 40},
    )
    assert landed.backport["state"] == "on_stable"
    assert landed.backport["stable_commit"] == "c" * 40


def test_unidentified_and_expired_cannot_mark(db):
    item = items_svc.create_item(db, title="fix", project_id="core")
    for role in ("unidentified", "expired"):
        with pytest.raises(ValueError, match="never a builder"):
            items_svc.update_item(db, item.id, actor_role=role, tags=[BACKPORT_TAG])
