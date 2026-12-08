"""GRPH-2319 — the roster's offline cut happens in SQL, not after building every agent.

`fleet_status` (MCP, default and `view="live"`), the eligible-reviewer check (`could_review`)
and `propose_allocation` each built every agent in the project — 53,939 rows on the box — and
only then dropped the offline ones in Python. Each test below counts the Agent rows the call
actually loads (the mapper's `load` event), so the old code fails it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, insert, select

from app.models import Agent, ApiKey, Item
from app.services import fleet as fleet_svc

OFFLINE = 5000


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def roster(client, auth, db):
    proj = client.post("/api/projects", json={"name": "Bound"}, headers=auth).json()["id"]
    client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                       "scopes": ["read", "write"]}, headers=auth)
    key_id = db.scalar(select(ApiKey.id).order_by(ApiKey.created_at.desc()))
    item_ids = [client.post("/api/items", json={"title": f"item {i}", "project_id": proj},
                            headers=auth).json()["id"] for i in range(2)]
    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=5)
    rows = []

    def row(n, label, seen, role="worker", branch=""):
        rows.append({"id": f"bound-{n:05d}", "project_id": proj, "number": n,
                     "api_key_id": key_id, "label": label, "active_role": role,
                     "branch": branch, "state": "idle", "last_seen_at": seen,
                     "registered_at": seen})
        return f"bound-{n:05d}"

    live = [row(i + 1, f"live{i}", now - timedelta(seconds=5), role=r)
            for i, r in enumerate(("worker", "worker", "planner"))]
    # Offline holders: one with a build lease, one with a review claim.
    holder = row(4, "dead-holder", old, branch="gb/dead")
    reviewer = row(5, "dead-reviewer", old)
    for i in range(OFFLINE):
        row(10 + i, f"old{i}", old - timedelta(seconds=i), role=("planner", "worker")[i % 2],
            branch=f"gb/old-{i}" if i % 3 == 0 else "")
    db.execute(insert(Agent), rows)
    a, b = db.get(Item, item_ids[0]), db.get(Item, item_ids[1])
    a.claimed_by, a.status = holder, "in_progress"
    b.review_claimed_by, b.status = reviewer, "review"
    db.commit()
    return {"proj": proj, "live": set(live), "holders": {holder, reviewer},
            "builder": holder, "reviewer": reviewer,
            "item": db.get(Item, item_ids[0]), "total": len(rows)}


def _loaded(db, call):
    db.expunge_all()
    seen: set[str] = set()

    def _load(target, context):
        seen.add(target.id)

    event.listen(Agent, "load", _load)
    try:
        out = call()
    finally:
        event.remove(Agent, "load", _load)
    return seen, out


def test_fleet_status_builds_only_live_agents_and_offline_holders(db, roster):
    # `fleet_status` first releases build leases held by offline agents (GRPH-850), so the
    # dead builder's lease is gone by the time the roster is read; the dead REVIEWER's claim
    # is not, and that is the offline holder the roster must still show.
    ids, status = _loaded(db, lambda: fleet_svc.fleet_status(db, roster["proj"],
                                                             roster_only=True))
    # The requeue sweep loads the agents holding a lease (GRPH-1253's own bound), so the
    # build holder is read once to be released; nothing else offline is.
    assert ids == roster["live"] | roster["holders"]
    assert {a["id"] for a in status["agents"]} == roster["live"] | {roster["reviewer"]}
    # The offline totals still cover every row, counted in SQL.
    assert status["total"] == roster["total"]
    assert status["online"] == 3
    assert status["total"] - status["online"] == OFFLINE + 2
    assert status["by_role"]["worker"] == 2 and status["by_role"]["planner"] == 1
    # The dead holder is listed WITH its holding.
    row = next(a for a in status["agents"] if a["id"] == roster["reviewer"])
    assert row["state"] == "offline"
    assert [h["hold"] for h in row["holdings"]] == ["review"]


def test_listed_clause_keeps_an_offline_build_holder(db, roster):
    """Before any requeue, both offline holders are inside the bound, with their holdings."""
    now = datetime.now(timezone.utc)
    ids, rows = _loaded(db, lambda: fleet_svc.list_agents(
        db, roster["proj"], now=now, where=fleet_svc.listed_clause(db, now=now)))
    assert ids == roster["live"] | roster["holders"]
    held = {a["id"]: [h["hold"] for h in a["holdings"]] for a in rows if a["holdings"]}
    assert held == {roster["builder"]: ["build"], roster["reviewer"]: ["review"]}


@pytest.mark.parametrize("view", ["lean", "live"])
def test_mcp_views_are_bounded(db, roster, view):
    ids, got = _loaded(db, lambda: fleet_svc.roster_view(
        fleet_svc.fleet_status(db, roster["proj"], roster_only=True), view))
    assert ids == roster["live"] | roster["holders"]
    listed = {a["id"] for a in got["agents"]}
    # Both narrowed views already dropped a RETIRED agent (GRPH-814), and the dead reviewer
    # here has been silent for hours; `full` is where it stays listed (the test above).
    assert listed == roster["live"]


def test_reviewer_check_builds_only_present_agents(db, roster):
    item = roster["item"]
    item_id = item.id
    ids, who = _loaded(db, lambda: fleet_svc.could_review(
        db, item=db.get(Item, item_id), exclude_agent_id="nobody"))
    # `could_review` reads the item's builder through `db.get`, which may load that one row.
    assert ids <= roster["live"] | {db.get(Item, item_id).built_by}
    assert who in roster["live"]


def test_propose_allocation_builds_only_present_agents(db, roster):
    ids, plan = _loaded(db, lambda: fleet_svc.propose_allocation(db, roster["proj"]))
    assert ids == roster["live"]
    assert {m["agent"] for m in plan["mapping"]} == roster["live"]


def test_sabotage_unbounded_roster_fails_the_rows_loaded_test(db, roster, monkeypatch):
    """Put the old whole-roster read back: the rows-loaded assertion must notice."""
    real = fleet_svc.list_agents
    monkeypatch.setattr(fleet_svc, "list_agents",
                        lambda *a, **k: real(*a, **{**k, "where": None}))
    ids, _ = _loaded(db, lambda: fleet_svc.propose_allocation(db, roster["proj"]))
    assert len(ids) == roster["total"]
