"""A review hold with no live reviewer does not block its siblings (GRPH-2818).

Measured on the GRPH-L1 drain: 137 review-hold reports named no live reviewer. The item was
in review only waiting for CI's `suite_green`, nobody held a review claim, and
`_occupy_review_globs` still marked its files held, so `until` refused to seed every sibling
that shared them. Overlap with an in-progress build already spawns on a soft lease; a review
row nobody is reviewing guards nothing more than that.

Sabotage: in `_occupy_review_globs`, treat every review member as live (replace
`live = {r: bool(reads[r]["holder"]) ...}` with `live = {r: True ...}`). The first test then
fails: the sibling is stripped from every cluster.
"""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import Agent, Item
from app.services import code_graph, collision
from app.services import fleet as fleet_svc
from app.services import items as items_svc


@pytest.fixture()
def db(client, monkeypatch):
    monkeypatch.setattr(code_graph, "search_code", lambda db, q, pid, top_k=5: [])
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _item(db, title, touchpoints):
    return items_svc.create_item(db, title=title, description="", project_id="core",
                                 touchpoints=touchpoints)


def _review(db, item, reviewer: str | None = None):
    items_svc.update_item(db, item.id, status="review")
    if reviewer:
        row = db.get(Item, item.id)
        row.review_claimed_by = reviewer
        row.review_claimed_at = items_svc.utcnow()
        db.commit()


def _with(clusters, item_id):
    return next((c for c in clusters if item_id in c["items"]), None)


def _hold(clusters, item_id):
    held = _with(clusters, item_id)
    return next(h for h in held["held_because"] if h["reserved"] == "review")


def test_a_review_item_with_no_review_claim_leaves_its_sibling_claimable(db):
    r = _item(db, "waiting on CI", ["backend/app/services/hold2818a.py"])
    s = _item(db, "shares the file", ["backend/app/services/hold2818a.py"])
    _review(db, r)

    clusters = collision.clusters_for_project(db, "core")
    sib = _with(clusters, s.id)
    assert sib is not None, "the sibling was stripped from every cluster"
    assert not sib.get("held_by"), sib.get("held_because")
    # Named, like a soft-lease overlap, so a drain can say it spawned alongside it.
    assert sib["soft_overlap"][0]["by"] == r.key
    assert sib["soft_overlap"][0]["review"] is True
    # The review id itself is still not a seed.
    held = _with(clusters, r.id)
    assert "review" in held["held_by"] and s.id not in held["items"]
    hold = _hold(clusters, r.id)
    assert hold["live_holder"] is None and hold["held"] == [] and hold["holds"] == []
    assert "no live reviewer" in hold["rule"]


def test_claim_cluster_hands_out_that_sibling(db):
    """CALL. Free in the partition is not enough if the claim path still refuses it."""
    r = _item(db, "waiting on CI", ["backend/app/services/hold2818b.py"])
    s = _item(db, "shares the file", ["backend/app/services/hold2818b.py"])
    _review(db, r)
    agent = Agent(id="CORE-A2818", project_id="core", number=2818, label="2818",
                  active_role="worker")
    db.add(agent)
    db.commit()

    claimed: list[str] = []
    for _ in range(50):
        got = fleet_svc.claim_cluster(db, agent_id=agent.id, project_id="core", max_items=10)
        if not got["claimed"]:
            break
        claimed += [i["stored_id"] for i in got["items"]]
    assert s.id in claimed and r.id not in claimed


def test_a_live_reviewer_still_holds_the_files(db):
    r = _item(db, "being reviewed", ["backend/app/services/hold2818c.py"])
    s = _item(db, "shares the file", ["backend/app/services/hold2818c.py"])
    _review(db, r, reviewer="GRPH-A2818R")

    clusters = collision.clusters_for_project(db, "core")
    assert _with(clusters, s.id) is None, "a live review hold strips the sibling"
    hold = _hold(clusters, r.id)
    assert hold["live_holder"] == "GRPH-A2818R"
    assert hold["held"] == [s.key]


@pytest.mark.parametrize("path", [
    "backend/alembic/versions/0999_hold2818.py",
    "backend/tests/shard_weights.json",
])
def test_migrations_and_generated_files_stay_held_without_a_reviewer(db, monkeypatch, path):
    from app.services import rule_toggles
    monkeypatch.setattr(rule_toggles, "generated_files",
                        lambda db, pid: ["backend/tests/shard_weights.json"])
    r = _item(db, "adds a migration", [path, "backend/app/services/hold2818d.py"])
    s = _item(db, "touches the same", [path, "backend/app/services/hold2818d.py"])
    _review(db, r)

    clusters = collision.clusters_for_project(db, "core")
    assert _with(clusters, s.id) is None, f"{path} must stay held while its item is in review"
    hold = _hold(clusters, r.id)
    assert hold["live_holder"] is None
    assert hold["holds"] == [path] and hold["held"] == [s.key]


def test_is_migration_reads_the_path_segments():
    assert collision._is_migration("backend/alembic/versions/0001_x.py")
    assert collision._is_migration("db/migrations/0002.sql")
    assert not collision._is_migration("backend/app/services/migrations_helper.py")
    assert not collision._is_migration("docs/alembic.md")
