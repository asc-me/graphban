"""Soft leases (GRPH-1389): overlapping areas git can merge no longer block a second drain.

`areas_collide` still defines clustering. Reservations are exclusive only on a project's
`plan.exclusive_areas`. GRPH-2607: the migrations directory is not in that default, so two
new migrations do not block each other. A project that lists the directory still holds it.
"""
from datetime import timedelta

import pytest

from app.services import collision as collision_svc
from app.services import fleet as fleet_svc
from app.services import items as items_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _item(client, auth, title, touchpoints):
    r = client.post("/api/items", json={"title": title, "project_id": "core",
                                        "touchpoints": touchpoints}, headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _agent(db, n):
    from app.models import Agent

    a = Agent(id=f"CORE-A{n}", project_id="core", number=n, label=f"drain-{n}",
              active_role="worker")
    db.add(a)
    db.commit()
    return a.id


def _hold(db, agent, areas, item_id):
    fleet_svc.reserve_areas(db, agent_id=agent, item_id=item_id, areas=areas,
                            expires_at=items_svc.utcnow() + timedelta(seconds=600),
                            predicted=False)
    db.commit()


def test_hard_area_classification():
    assert not fleet_svc.is_hard_area("backend/alembic/versions/*")
    assert not fleet_svc.is_hard_area("backend/alembic/versions/0188_x.py")
    assert fleet_svc.is_hard_area("db/migrations/0001.sql", ("db/migrations",))
    assert not fleet_svc.is_hard_area("backend/app/services/fleet.py")
    assert not fleet_svc.is_hard_area("backend/alembic/env.py")


def test_soft_overlap_does_not_collide_for_reservations():
    a, b = ["backend/app/services/fleet.py"], ["backend/app/services"]
    assert fleet_svc.areas_collide(a, b), "clustering still sees the overlap"
    assert fleet_svc.hard_collide(a, b) == []


def test_two_migrations_do_not_collide_unless_the_project_lists_them():
    a = ["backend/alembic/versions/0188_a.py"]
    b = ["backend/alembic/versions/0189_b.py"]
    assert fleet_svc.hard_collide(a, b) == []
    assert fleet_svc.hard_collide(a, b, ("backend/alembic/versions",)) == ["backend/alembic/versions"]


def test_second_drain_claims_over_a_soft_overlap_without_waiting(client, auth, db):
    held = _item(client, auth, "first", ["backend/app/services/fleet.py"])
    second = _item(client, auth, "second", ["backend/app/services/fleet.py"])
    holder, other = _agent(db, 71), _agent(db, 72)
    _hold(db, holder, ["backend/app/services/fleet.py"], held)

    got = fleet_svc.claim_cluster(db, agent_id=other, project_id="core")

    assert got["claimed"] is True, got
    assert second in {i["stored_id"] for i in got["items"]}, got


def test_second_drain_is_held_by_a_migration_lease(client, auth, db, monkeypatch):
    """A project that still lists the migrations directory holds a second drain on it."""
    monkeypatch.setattr(fleet_svc, "HARD_AREAS", ("backend/alembic/versions",))
    held = _item(client, auth, "first", ["backend/alembic/versions/*"])
    second = _item(client, auth, "second", ["backend/alembic/versions/*"])
    holder, other = _agent(db, 73), _agent(db, 74)
    _hold(db, holder, ["backend/alembic/versions/*"], held)

    got = fleet_svc.claim_cluster(db, agent_id=other, project_id="core")

    # Other free clusters may be claimed; the migration cluster must not be.
    assert second not in {i["stored_id"] for i in got.get("items") or []}, got


def test_a_cluster_over_a_soft_overlap_carries_no_holder(client, auth, db):
    held = _item(client, auth, "first", ["backend/app/x.py"])
    holder = _agent(db, 75)
    _hold(db, holder, ["backend/app/x.py"], held)

    got = collision_svc.clusters_for_project(db, "core")
    mine = next(c for c in got if "backend/app/x.py" in (c.get("areas") or []))

    assert "held_by" not in mine
    # … but it says what it overlaps, so the drain can report it (GRPH-1389).
    assert mine["soft_overlap"] == [{"area": "backend/app/x.py", "reserved": "backend/app/x.py",
                                     "by": holder}]


def test_a_cluster_over_a_migration_lease_names_its_holder(client, auth, db, monkeypatch):
    """When the project lists the directory, the cluster names the holder, not a soft overlap."""
    monkeypatch.setattr(fleet_svc, "HARD_AREAS", ("backend/alembic/versions",))
    held = _item(client, auth, "first", ["backend/alembic/versions/*"])
    holder = _agent(db, 76)
    _hold(db, holder, ["backend/alembic/versions/*"], held)

    got = collision_svc.clusters_for_project(db, "core")
    mine = next(c for c in got if "backend/alembic/versions/*" in (c.get("areas") or []))

    assert mine["held_by"] == [holder]
    assert "soft_overlap" not in mine


# ---- a signed-off item whose merge hits a rebase conflict can go back (GRPH-1389) ---------------

def _done(db, client, auth, *, evidence=None):
    from app.models import Item

    item_id = _item(client, auth, "signed off, PR behind its base", ["backend/app/x.py"])
    row = db.get(Item, item_id)
    row.status = "done"
    row.built_by = "CORE-A71"
    row.reviewed_by = "CORE-A72"
    row.evidence = [_PR_OPENED] if evidence is None else evidence
    db.commit()
    return item_id


#: What `_observation_receipt` writes for `pr_opened`: the Merger holds this item's merge.
_PR_OPENED = {"kind": "url", "detail": "draft PR opened by gbfleet for gb/core-7",
              "url": "https://github.com/o/r/pull/9"}


def test_a_done_item_whose_merge_has_not_landed_can_be_bounced(client, auth, db):
    """The Merger only watches `done` items. A rebase conflict there must be able to send the
    item back. Sabotage: make `_require_bounceable` call `_require_in_review` for `done` too
    and this fails with NotInReview."""
    item_id = _done(db, client, auth)

    item = fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73",
                            reason="rebase conflict in backend/app/x.py")

    assert item.status == "next"
    assert item.bounce_reason == "rebase conflict in backend/app/x.py"
    assert item.bounce_pinned_to == "CORE-A71", "the author keeps the worktree"
    assert item.reviewed_by is None


def test_a_done_item_whose_merge_landed_is_not_bounced(client, auth, db):
    item_id = _done(db, client, auth, evidence=[_PR_OPENED, {
        "kind": "url", "detail": "merged by gbfleet: squash of #9 landed as abcdef123456",
        "url": "https://github.com/o/r/pull/9", "commit": "abcdef1234567890"}])

    with pytest.raises(fleet_svc.NotInReview, match="merge has landed"):
        fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73", reason="too late")


def test_a_done_item_gbfleet_opened_no_pr_for_is_not_bounced(client, auth, db):
    """Work merged by hand (or before the Merger, or where it is not used) has no merge receipt
    either. Without a gbfleet PR receipt no merge is pending, so a bounce must not reopen it.
    Sabotage: drop the `merger_holds` check and this bounces shipped work to `next`."""
    from app.models import Item

    item_id = _done(db, client, auth, evidence=[
        {"kind": "test", "detail": "suite green", "passed": 10, "failed": 0}])

    with pytest.raises(fleet_svc.NotInReview, match="opened no PR"):
        fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73", reason="reopen it")
    db.expire_all()
    assert db.get(Item, item_id).status == "done"


def test_a_pr_receipt_without_a_url_does_not_count(client, auth, db):
    item_id = _done(db, client, auth, evidence=[
        {"kind": "url", "detail": "draft PR opened by gbfleet for gb/core-7", "url": ""}])

    with pytest.raises(fleet_svc.NotInReview, match="opened no PR"):
        fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73", reason="reopen it")


#: The canonical receipt a planner writes when it opens a held-back branch's PR by hand
#: (GRPH-1929). The Merger watches that PR as it watches a gbfleet one.
_PLANNER_PR = {"kind": "url", "detail": "draft PR opened by planner for gb/line-408",
               "url": "https://github.com/o/r/pull/2253"}


def test_a_done_item_whose_planner_opened_pr_conflicts_can_be_bounced(client, auth, db):
    """GRPH-1929. A planner opened the PR after declaring touchpoints, the item was signed
    off, and a base change conflicted with it. The Merger tries to merge that PR. The gate
    must agree a merge is pending and let the conflict send the item back.
    Sabotage: match only `PR_RECEIPT_PREFIX` in `merger_holds` and this raises
    NotInReview "opened no PR"."""
    item_id = _done(db, client, auth, evidence=[_PLANNER_PR])

    item = fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73",
                            reason="conflicts with the base in backend/app/services/prds.py")

    assert item.status == "next"
    assert item.bounce_pinned_to == "CORE-A71"


def test_the_incident_planner_receipt_wording_is_recognised(client, auth, db):
    """The row GRPH-1910 carried: the canonical head followed by an explanation."""
    item_id = _done(db, client, auth, evidence=[{
        "kind": "url", "url": "https://github.com/o/r/pull/2253",
        "detail": "draft PR opened by planner for gb/line-408 after declaring its touchpoints"}])

    assert fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73",
                            reason="conflict").status == "next"


def test_a_planner_pr_whose_merge_landed_is_not_bounced(client, auth, db):
    item_id = _done(db, client, auth, evidence=[_PLANNER_PR, {
        "kind": "url", "detail": "merged by gbfleet: squash of #2253 landed as abcdef123456",
        "url": "https://github.com/o/r/pull/2253", "commit": "abcdef1234567890"}])

    with pytest.raises(fleet_svc.NotInReview, match="merge has landed"):
        fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73", reason="too late")


def test_the_refusal_names_the_receipts_it_looked_for(client, auth, db):
    """A PR link recorded in other words is not a pending merge. The refusal says what
    would have been, so whoever recorded it can write the canonical row."""
    item_id = _done(db, client, auth, evidence=[{
        "kind": "url", "url": "https://github.com/o/r/pull/7", "detail": "the PR"}])

    with pytest.raises(fleet_svc.NotInReview) as exc:
        fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73", reason="reopen it")
    text = str(exc.value)
    assert "opened no PR" in text
    assert '"draft PR opened by gbfleet for <branch>"' in text
    assert '"draft PR opened by planner for <branch>"' in text


def test_work_in_progress_is_still_not_bounceable(client, auth, db):
    from app.models import Item

    item_id = _item(client, auth, "still building", ["backend/app/y.py"])
    db.get(Item, item_id).status = "in_progress"
    db.commit()

    with pytest.raises(fleet_svc.NotInReview, match="not awaiting review"):
        fleet_svc.bounce(db, item_id=item_id, agent_id="CORE-A73", reason="no")
