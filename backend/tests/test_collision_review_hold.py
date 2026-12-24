"""An item in review holds from its siblings only what git cannot merge (GRPH-2818, GRPH-2841).

Measured on the GRPH-L1 drain: 137 review-hold reports named no live reviewer, and holds that
had one lasted up to an hour with every sibling waiting. Overlap with an in-progress build
already spawns on a soft lease; a review, staffed or not, guards nothing more than that. What
stays held is the project's `plan.review_holds` list: migrations and generated files by default.

Sabotage: in `_occupy_review_globs`, make `kept` every area of the item
(`kept = {r: list(areas.get(r, [])) ...}`). The first tests fail: the sibling is stripped from
every cluster. Make `patterns` empty at the call in `clusters_for_project` and the hard-hold
tests fail: the migration is handed out under the review.
"""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.models import Agent, Item
from app.services import code_graph, collision
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import rule_toggles, rules

WEIGHTS = "backend/tests/shard_weights.json"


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


def _claims(db, agent_id):
    db.add(Agent(id=agent_id, project_id="core", number=int(agent_id[-4:]), label=agent_id,
                 active_role="worker"))
    db.commit()
    got_ids: list[str] = []
    for _ in range(80):
        got = fleet_svc.claim_cluster(db, agent_id=agent_id, project_id="core", max_items=10)
        if not got["claimed"]:
            break
        got_ids += [i["stored_id"] for i in got["items"]]
    return got_ids


def test_a_live_reviewer_does_not_hold_the_files(db):
    """GRPH-2841 acceptance 1, the server's half: claimable, and the overlap says who."""
    path = "backend/app/services/hold2818c.py"
    r = _item(db, "being reviewed", [path])
    s = _item(db, "shares the file", [path])
    _review(db, r, reviewer="GRPH-A2818R")

    clusters = collision.clusters_for_project(db, "core")
    sib = _with(clusters, s.id)
    assert sib is not None, "a live review must not strip the sibling"
    assert not sib.get("held_by")
    assert sib["soft_overlap"] == [{"area": path, "reserved": path, "by": r.key,
                                    "review": True, "live_holder": "GRPH-A2818R"}]
    hold = _hold(clusters, r.id)
    assert hold["live_holder"] == "GRPH-A2818R"
    assert hold["held"] == [] and hold["holds"] == [] and "hard" not in hold
    assert "GRPH-A2818R" in hold["rule"]
    taken = _claims(db, "CORE-A2841")
    assert s.id in taken and r.id not in taken


@pytest.fixture()
def weights(monkeypatch):
    """This repository's own project value (migration 0244), on the test project."""
    monkeypatch.setattr(rule_toggles, "generated_files", lambda db, pid: [WEIGHTS])


@pytest.mark.parametrize("reviewer", [None, "GRPH-A2841R"])
@pytest.mark.parametrize("path", ["backend/alembic/versions/0999_hold2818.py", WEIGHTS])
def test_migrations_and_generated_files_stay_held(db, weights, path, reviewer):
    r = _item(db, "adds a migration", [path, "backend/app/services/hold2818d.py"])
    s = _item(db, "touches the same", [path, "backend/app/services/hold2818d.py"])
    _review(db, r, reviewer=reviewer)

    clusters = collision.clusters_for_project(db, "core")
    assert _with(clusters, s.id) is None, f"{path} must stay held while its item is in review"
    hold = _hold(clusters, r.id)
    assert hold["live_holder"] == reviewer
    assert hold["holds"] == [path] and s.key in hold["held"] and hold["hard"] is True

    items_svc.update_item(db, r.id, status="next")
    assert _with(collision.clusters_for_project(db, "core"), s.id) is not None


def test_a_generated_file_is_held_across_clusters(db, weights):
    """The partition never compares a generated file, so two items sharing only that one are in
    different clusters. The hold is asked of the whole pool, or it would never fire."""
    r = _item(db, "in review", [WEIGHTS, "backend/app/services/hold2841a.py"])
    s = _item(db, "only the weights", [WEIGHTS, "backend/app/services/hold2841b.py"])
    mate = _item(db, "its cluster mate", ["backend/app/services/hold2841b.py"])
    before = collision.clusters_for_project(db, "core")
    assert r.id not in _with(before, s.id)["items"], "the fixture must be two clusters"
    assert mate.id in _with(before, s.id)["items"]
    _review(db, r, reviewer="GRPH-A2841R")

    clusters = collision.clusters_for_project(db, "core")
    assert _with(clusters, s.id) is None
    assert s.key in _hold(clusters, r.id)["held"]
    # Only the member that shares it: its mate goes back to the pool.
    assert not _with(clusters, mate.id).get("held_by")
    taken = _claims(db, "CORE-A2842")
    assert mate.id in taken and s.id not in taken


def _library(monkeypatch):
    monkeypatch.setattr(rule_toggles, "LIBRARY", {})
    rule_toggles.register(rule_toggles.LibraryRule(
        id=rule_toggles.REVIEW_HOLDS_RULE, stage="plan", title="Review holds", summary="",
        enforcement="checked",
        enforcer=rules.Enforcer("graphban_source", "app/services/collision.py"),
        default_on=True, default_params={"paths": list(rule_toggles.REVIEW_HOLDS_DEFAULT)}))


def _put(client, auth, **body):
    r = client.put(f"/api/rules/toggles/{rule_toggles.REVIEW_HOLDS_RULE}",
                   params={"project_id": "core"}, json={"reason": "GRPH-2841", **body},
                   headers=auth)
    assert r.status_code == 200, r.text


def test_the_list_is_the_projects(client, auth, db, monkeypatch, weights):
    """GRPH-2841 acceptance 3. A project's own list replaces the default whole."""
    _library(monkeypatch)
    mig, own = "backend/alembic/versions/0998_hold2841.py", "schema/hold2841.lock"
    r = _item(db, "in review", [mig, WEIGHTS, own])
    by = {p: _item(db, f"shares {p}", [p]) for p in (mig, WEIGHTS, own)}
    _review(db, r)

    def free():
        db.expire_all()
        clusters = collision.clusters_for_project(db, "core")
        return {p for p, it in by.items() if _with(clusters, it.id) is not None}

    assert free() == {own}, "the default holds migrations and the generated files"
    _put(client, auth, params={"paths": ["schema/*.lock"]})
    assert free() == {mig, WEIGHTS}
    _put(client, auth, on=False)
    assert free() == {mig, WEIGHTS, own}


def test_the_default_without_the_rule_in_the_pack(db, monkeypatch, weights):
    monkeypatch.setattr(rule_toggles, "LIBRARY", {})
    assert rule_toggles.review_hold_patterns(db, "core") == (
        *rule_toggles.REVIEW_HOLDS_DEFAULT, WEIGHTS)


def test_the_default_list_reads_the_path_segments():
    def held(area):
        return collision._held_in_review(area, None, rule_toggles.REVIEW_HOLDS_DEFAULT)

    for area in ("backend/alembic/versions/0001_x.py", "backend/alembic/versions/*",
                 "backend/alembic/versions", "db/migrations/0002.sql", "migrations/0001.sql"):
        assert held(area), area
    assert not held("backend/app/services/migrations_helper.py")
    assert not held("docs/alembic.md")
