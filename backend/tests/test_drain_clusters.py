"""The server's half of the multi-PRD drain scheduler (GRPH-2396, P122 "Parallel scheduler").

A drain's work units are the server's collision clusters computed across the WHOLE project,
so two scopes that touch the same file are serialized by the partition, not by the operator.
A drain cannot get that from per-PRD calls: `prd_id` filters the pool BEFORE partitioning,
so each PRD alone reads as one free cluster and two seats would build the same file.

The other half is ordering: when ready clusters outnumber seats, a line fix that unblocks
work goes first, then scope priority, then the oldest ready item. Priority lives in the drain
record; the two facts the drain cannot read off the keys are annotated on every cluster here:
`blocking_line_fix` and `oldest_ready`.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models import Prd, utcnow
from app.services import collision as collision_svc
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import keys as keys_svc
from app.services import lines as lines_svc
from app.services import links as links_svc

ACCEPT = "Do it.\n\n## Acceptance\n- it works\n"


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Drained"}, headers=auth).json()["id"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _prd(client, auth, db, proj, slug) -> str:
    r = client.post("/api/prds", json={"title": f"PRD {slug}", "project_id": proj,
                                       "body": "## Build\n\nThe thing.\n"}, headers=auth)
    assert r.status_code in (200, 201), r.text
    return db.get(Prd, keys_svc.resolve_prd(db, r.json()["id"])).id


def _item(db, proj, title, tp, *, prd=None, line=None, kind="feature", status="next",
          age_days=0, blocks=None):
    # A PRD's blocking fix is refused without `blocks` (GRPH-1798), so it is filed with one;
    # every other edge is written as the link it becomes.
    filed_with = blocks.id if (blocks is not None and prd and kind == "fix") else None
    it = items_svc.create_item(db, title=title, project_id=proj, status=status, kind=kind,
                               description=ACCEPT, prd_id=prd, line_id=line,
                               touchpoints=list(tp), blocks=filed_with)
    if age_days:
        it.created_at = utcnow() - timedelta(days=age_days)
        db.commit()
    if blocks is not None and filed_with is None:
        # `blocks` waits on this item: the dependency edge a red-CI fix is filed with.
        links_svc.create_link(db, a=blocks.id, b=it.id, type_="dependency", project_id=proj)
        db.commit()
    return it


def _holding(clusters, item_id):
    return [c for c in clusters if item_id in (c.get("items") or [])]


# ---- whole-project partition --------------------------------------------------------------

def test_two_prds_on_one_file_are_one_cluster_across_the_project(client, auth, db, proj):
    """The acceptance's first half, at the server: one cluster, so a drain offers ONE seat.

    Per-PRD calls each see a free cluster of their own — which is why the drain asks once
    for the whole project. Sabotage: filter the pool by `prd_id` on the unscoped call and the
    first assertion fails (two clusters)."""
    a = _prd(client, auth, db, proj, "a")
    b = _prd(client, auth, db, proj, "b")
    ia = _item(db, proj, "a builds shared", ["svc/shared.py"], prd=a)
    ib = _item(db, proj, "b builds shared", ["svc/shared.py"], prd=b)

    whole = collision_svc.clusters_for_project(db, proj)
    assert len(whole) == 1
    assert sorted(whole[0]["items"]) == sorted([ia.id, ib.id])

    only_a = collision_svc.clusters_for_project(db, proj, prd_id=a)
    only_b = collision_svc.clusters_for_project(db, proj, prd_id=b)
    assert [c["items"] for c in only_a] == [[ia.id]]
    assert [c["items"] for c in only_b] == [[ib.id]]


def test_two_prds_on_disjoint_files_are_two_clusters(client, auth, db, proj):
    """The acceptance's second half: nothing shared, two clusters, two seats can run."""
    a = _prd(client, auth, db, proj, "a")
    b = _prd(client, auth, db, proj, "b")
    ia = _item(db, proj, "a", ["svc/a.py"], prd=a)
    ib = _item(db, proj, "b", ["web/b.tsx"], prd=b)

    whole = collision_svc.clusters_for_project(db, proj)
    assert sorted(sorted(c["items"]) for c in whole) == sorted([[ia.id], [ib.id]])
    assert not any(c.get("held_by") for c in whole)


def _claimed(db, proj, item, area):
    """`item` claimed by a live seat that reserved `area`, as `claim_cluster` leaves it."""
    from app.models import Agent

    agent = db.get(Agent, f"{proj}-A1")
    if agent is None:
        agent = Agent(id=f"{proj}-A1", project_id=proj, number=1, label="seat",
                      active_role="worker", last_seen_at=utcnow())
        db.add(agent)
        db.commit()
    item.status, item.claimed_by, item.claimed_at = "in_progress", agent.id, utcnow()
    fleet_svc.reserve_areas(db, agent_id=agent.id, item_id=item.id, areas=[area],
                            expires_at=utcnow() + timedelta(seconds=600), predicted=False)
    db.commit()
    return agent.id


def test_a_claimed_file_in_one_prd_is_named_on_the_other_prds_cluster(client, auth, db, proj):
    """Once one scope's seat holds a file, the other scope's cluster says who holds it.

    A plain source file is a SOFT overlap (GRPH-1389: claimable, but said), so the server
    does not hold it — the drain does, for its own seats, from the `by` named here. Without
    this the drain could not tell its second seat on `svc/shared.py` from a fresh file."""
    a = _prd(client, auth, db, proj, "a")
    b = _prd(client, auth, db, proj, "b")
    ia = _item(db, proj, "a", ["svc/shared.py"], prd=a)
    ib = _item(db, proj, "b", ["svc/shared.py"], prd=b)
    holder = _claimed(db, proj, ia, "svc/shared.py")

    got = collision_svc.clusters_for_project(db, proj)
    mine = _holding(got, ib.id)
    assert mine, got
    assert [o["by"] for o in mine[0].get("soft_overlap") or []] == [holder], mine[0]


def test_a_claimed_migration_in_one_prd_holds_the_other_prds_cluster(
        client, auth, db, proj, monkeypatch):
    """An exclusive area is held by the server outright, across every scope.

    The migrations directory is no longer exclusive by default (GRPH-2607); this test lists
    it so the hold is the exclusive-area hold, not a soft overlap."""
    monkeypatch.setattr(fleet_svc, "HARD_AREAS", ("backend/alembic/versions",))
    a = _prd(client, auth, db, proj, "a")
    b = _prd(client, auth, db, proj, "b")
    ia = _item(db, proj, "a", ["backend/alembic/versions/0001_a.py"], prd=a)
    ib = _item(db, proj, "b", ["backend/alembic/versions/0001_a.py"], prd=b)
    holder = _claimed(db, proj, ia, "backend/alembic/versions/0001_a.py")

    mine = _holding(collision_svc.clusters_for_project(db, proj), ib.id)
    assert mine and mine[0].get("held_by") == [holder], mine


# ---- ordering facts -----------------------------------------------------------------------

def test_oldest_ready_is_the_oldest_member_of_the_cluster(client, auth, db, proj):
    """`oldest_ready` is the tie-break below priority: the cluster's OLDEST ready member, not
    its first by id. Sabotage: take `max` instead of `min` and the value moves to the new row."""
    _item(db, proj, "first by id, newer", ["svc/x.py"], age_days=1)
    old = _item(db, proj, "second by id, older", ["svc/x.py"], age_days=3)

    mine = _holding(collision_svc.clusters_for_project(db, proj), old.id)
    assert mine
    assert mine[0]["oldest_ready"] == collision_svc._aware(old.created_at).isoformat()


def test_a_cluster_of_only_review_rows_has_no_age(client, auth, db, proj):
    """A review member is not ready work: a cluster of only review rows is `null`, never an
    invented age that would rank it first. Sabotage: count review rows and this reads ten
    days old."""
    rev = _item(db, proj, "in review", ["svc/r.py"], status="review", age_days=10)
    mine = _holding(collision_svc.clusters_for_project(db, proj), rev.id)
    assert mine and mine[0]["oldest_ready"] is None


def test_a_line_fix_with_an_open_dependent_is_a_blocking_line_fix(client, auth, db, proj):
    """The red-CI repair: a fix on the line, filed with `blocks=` the held item."""
    line = lines_svc.create_line(db, proj)
    held = _item(db, proj, "held by red CI", ["svc/held.py"], status="backlog")
    fix = _item(db, proj, "fix red CI", ["svc/ci.py"], line=line.id, kind="fix", blocks=held)
    idle = _item(db, proj, "line fix nobody waits on", ["svc/idle.py"], line=line.id, kind="fix")

    clusters = collision_svc.clusters_for_project(db, proj)
    assert _holding(clusters, fix.id)[0]["blocking_line_fix"] is True
    assert _holding(clusters, idle.id)[0]["blocking_line_fix"] is False


def test_a_prd_fix_is_not_a_blocking_line_fix(client, auth, db, proj):
    """Only a LINE fix jumps every scope's priority. A PRD's own blocking fix is ordered
    inside its scope (GRPH-1685, `_scoped_order`). Sabotage: drop the `line_id` condition in
    `_blocking_line_fix` and this fails."""
    a = _prd(client, auth, db, proj, "a")
    held = _item(db, proj, "held", ["svc/h1.py"], prd=a, status="backlog")
    prd_fix = _item(db, proj, "prd fix", ["svc/p.py"], prd=a, kind="fix", blocks=held)

    clusters = collision_svc.clusters_for_project(db, proj)
    assert _holding(clusters, prd_fix.id)[0]["blocking_line_fix"] is False


def test_a_fix_whose_dependent_is_done_no_longer_jumps_the_queue(client, auth, db, proj):
    line = lines_svc.create_line(db, proj)
    held = _item(db, proj, "was held", ["svc/held.py"], status="backlog")
    fix = _item(db, proj, "fix", ["svc/ci.py"], line=line.id, kind="fix", blocks=held)
    held.status = "done"
    db.commit()

    assert _holding(collision_svc.clusters_for_project(db, proj), fix.id)[0][
        "blocking_line_fix"] is False


def test_the_mcp_divvy_carries_both_facts(client, auth, db, proj):
    """Through the surface the drain actually polls. Sabotage (caller side): drop the
    `_with_drain_order` call from `clusters_for_project` and this fails on the missing keys."""
    key = client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    old = _item(db, proj, "old", ["svc/x.py"], age_days=2)
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "collision_clusters", "arguments": {}}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    got = r.json()["result"]["structuredContent"]["clusters"]
    mine = [c for c in got if old.key in c["items"]]
    assert mine
    assert mine[0]["oldest_ready"] == collision_svc._aware(old.created_at).isoformat()
    assert mine[0]["blocking_line_fix"] is False
