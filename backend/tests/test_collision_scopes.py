"""A drain's scope union is partitioned on its own tickets (GRPH-3798).

Ready tickets outside a drain's scopes used to chain its own tickets into one cluster, so
tickets that share no file waited for each other. `scopes` asks for the union once: the
drain's tickets are partitioned together, while a ticket someone holds or that is in review
still holds its files whether or not it is in the scopes. An older fleet sends no `scopes`
and gets the old whole-project answer.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models import Agent, Prd, utcnow
from app.services import collision as collision_svc
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import keys as keys_svc
from app.services import rule_toggles

ACCEPT = "Do it.\n\n## Acceptance\n- it works\n"


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Scoped"}, headers=auth).json()["id"]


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


def _item(db, proj, title, tp, *, prd=None, line=None, status="next"):
    it = items_svc.create_item(db, title=title, project_id=proj, status=status,
                               kind="feature", description=ACCEPT, prd_id=prd,
                               line_id=line, touchpoints=list(tp))
    return it


def _holding(clusters, item_id):
    return [c for c in clusters if item_id in (c.get("items") or [])]


def _claimed(db, proj, item, area):
    """`item` claimed by a live seat that reserved `area`, as `claim_cluster` leaves it."""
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


# ---- acceptance: outside ready tickets do not chain the drain's own -------------------------

def test_a_chain_of_three_outside_ready_tickets_does_not_join_two_in_scope_tickets(
        client, auth, db, proj):
    """A and B share no file, joined only by three ready tickets of another PRD.

    Sabotage: drop `scopes` from the partition (old whole-project call) and this reads one
    cluster, which is the old-server compatibility assertion below.
    """
    a = _prd(client, auth, db, proj, "a")
    b = _prd(client, auth, db, proj, "b")
    x = _prd(client, auth, db, proj, "x")
    ia = _item(db, proj, "a", ["svc/a0.py"], prd=a)
    _item(db, proj, "x1", ["svc/a0.py", "svc/x1.py"], prd=x)
    _item(db, proj, "x2", ["svc/x1.py", "svc/x2.py"], prd=x)
    _item(db, proj, "x3", ["svc/x2.py", "svc/b0.py"], prd=x)
    ib = _item(db, proj, "b", ["svc/b0.py"], prd=b)

    got = collision_svc.clusters_for_project(db, proj, scopes=([a, b], []))
    assert sorted(sorted(c["items"]) for c in got) == sorted([[ia.id], [ib.id]])

    # An older fleet sends no `scopes` and still gets today's whole-project chain.
    old = collision_svc.clusters_for_project(db, proj)
    assert len(old) == 1 and {ia.id, ib.id} <= set(old[0]["items"])


def test_two_prds_in_one_drain_sharing_a_file_stay_one_cluster(client, auth, db, proj):
    """The union is the partition boundary, not one cluster per PRD."""
    a = _prd(client, auth, db, proj, "a")
    b = _prd(client, auth, db, proj, "b")
    ia = _item(db, proj, "a", ["svc/shared.py"], prd=a)
    ib = _item(db, proj, "b", ["svc/shared.py"], prd=b)

    got = collision_svc.clusters_for_project(db, proj, scopes=([a, b], []))
    assert len(got) == 1 and sorted(got[0]["items"]) == sorted([ia.id, ib.id])


# ---- acceptance: holds outside the scopes still hold --------------------------------------

def test_a_held_ticket_outside_the_scopes_holds_its_file_for_the_drain(
        client, auth, db, proj, monkeypatch):
    monkeypatch.setattr(fleet_svc, "HARD_AREAS", ("backend/alembic/versions",))
    a = _prd(client, auth, db, proj, "a")
    x = _prd(client, auth, db, proj, "x")
    path = "backend/alembic/versions/0999_scope_hold.py"
    ia = _item(db, proj, "in scope", [path], prd=a)
    ih = _item(db, proj, "held outside", [path], prd=x)
    holder = _claimed(db, proj, ih, path)

    got = collision_svc.clusters_for_project(db, proj, scopes=([a], []))
    mine = _holding(got, ia.id)
    assert mine and mine[0].get("held_by") == [holder], got


def test_a_held_source_file_outside_the_scopes_is_named_as_a_soft_overlap(
        client, auth, db, proj):
    """A plain source file is a soft overlap today; the scope union must not drop the note."""
    a = _prd(client, auth, db, proj, "a")
    x = _prd(client, auth, db, proj, "x")
    path = "svc/scope_soft.py"
    ia = _item(db, proj, "in scope", [path], prd=a)
    ih = _item(db, proj, "held outside", [path], prd=x)
    holder = _claimed(db, proj, ih, path)

    got = collision_svc.clusters_for_project(db, proj, scopes=([a], []))
    mine = _holding(got, ia.id)
    assert mine and [o["by"] for o in mine[0].get("soft_overlap") or []] == [holder], got


def test_a_review_item_outside_the_scopes_still_holds_a_migration(
        client, auth, db, proj, monkeypatch):
    """A review hold outside the scopes keeps its hard hold, and its held in-scope sibling is
    still returned so the drain log can name the ticket and the ticket that holds it."""
    monkeypatch.setattr(rule_toggles, "review_hold_patterns",
                        lambda db, pid: ("backend/alembic/versions/*",))
    a = _prd(client, auth, db, proj, "a")
    x = _prd(client, auth, db, proj, "x")
    path = "backend/alembic/versions/0998_scope_review.py"
    ia = _item(db, proj, "ready in scope", [path, "svc/other_a.py"], prd=a)
    ir = _item(db, proj, "in review outside", [path, "svc/other_r.py"], prd=x,
               status="review")

    got = collision_svc.clusters_for_project(db, proj, scopes=([a], []))
    mine = _holding(got, ia.id)
    assert mine and mine[0].get("held_by") == ["review"], got
    hold = next(h for h in mine[0]["held_because"] if h.get("reserved") == "review")
    assert hold["by"] == ir.key and ia.key in hold["held"], hold
    assert all(ir.id not in (c.get("items") or []) for c in got)


def test_a_review_item_outside_the_scopes_keeps_the_soft_overlap_note(
        client, auth, db, proj):
    a = _prd(client, auth, db, proj, "a")
    x = _prd(client, auth, db, proj, "x")
    path = "svc/scope_review_soft.py"
    ia = _item(db, proj, "ready in scope", [path], prd=a)
    ir = _item(db, proj, "in review outside", [path, "svc/other_soft.py"], prd=x,
               status="review")

    got = collision_svc.clusters_for_project(db, proj, scopes=([a], []))
    mine = _holding(got, ia.id)
    assert mine and not mine[0].get("held_by")
    assert [o["by"] for o in mine[0].get("soft_overlap") or []] == [ir.key]


# ---- the surface the drain polls -----------------------------------------------------------

def test_the_mcp_call_takes_a_scope_union(client, auth, db, proj):
    a = _prd(client, auth, db, proj, "a")
    b = _prd(client, auth, db, proj, "b")
    x = _prd(client, auth, db, proj, "x")
    ia = _item(db, proj, "a", ["svc/a0.py"], prd=a)
    ib = _item(db, proj, "b", ["svc/b0.py"], prd=b)
    _item(db, proj, "x1", ["svc/a0.py", "svc/x1.py"], prd=x)
    _item(db, proj, "x2", ["svc/x1.py", "svc/b0.py"], prd=x)
    key = client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    ka, kb = db.get(Prd, a).key, db.get(Prd, b).key
    arguments = {"scopes": [{"kind": "prd", "scope": ka}, {"kind": "prd", "scope": kb}]}
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "collision_clusters",
                                                 "arguments": arguments}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    got = r.json()["result"]["structuredContent"]["clusters"]
    assert sorted(sorted(c["items"]) for c in got) == sorted([[ia.key], [ib.key]])

    r_bad = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "collision_clusters",
                   "arguments": {"scopes": [{"kind": "nope", "scope": a}]}}},
        headers={"X-API-Key": key})
    assert r_bad.json()["result"]["structuredContent"]["error"]["code"] == "validation"
