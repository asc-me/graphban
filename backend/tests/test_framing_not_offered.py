"""GRPH-3530 — a decisions-only ticket the framing close would accept is not offered to a builder."""
from __future__ import annotations

import pytest

from app.models import Item
from app.services import collision as collision_svc
from app.services import items as items_svc
from tests.test_collision import _open_item_loads, _statements, _tool, _without_key_stamp
from tests.test_framing_close import (
    BODY, _depends, _item, _mcp, _refused, db, key, prd,
)  # noqa: F401


@pytest.fixture()
def ready(db, prd):
    built = _item(db, "Implement: Apply", prd_id=prd.id, prd_section="Apply", status="done")
    dec = _item(db, "Implement: Decisions", prd_id=prd.id, prd_section="Decisions",
                status="next")
    _depends(db, dec, built)
    return dec


def test_claim_next_does_not_offer_it(db, ready):
    assert ready.id not in [c.id for c in items_svc._ready_candidates(db, "core", 600)]
    got = items_svc.claim_next(db, "CORE-A1", "core")
    assert got is None or got.id != ready.id


def test_collision_clusters_do_not_offer_it(db, ready):
    clusters, framing = collision_svc.project_divvy(db, "core")
    members = [i for c in clusters for i in c["items"]]
    assert ready.id not in members
    assert framing == {ready.id}


def test_mcp_divvy_names_the_framing_ticket_outside_the_clusters(client, key, ready):
    result = _mcp(client, key, "collision_clusters", {})
    assert not result.get("isError"), result
    divvy = result["structuredContent"]
    assert divvy["framing_ready"] == [ready.key]
    assert all(ready.key not in cluster["items"] for cluster in divvy["clusters"])


def test_framing_reads_are_bounded_at_the_divvy_and_claim_sweep(client, key, db, ready):
    """GRPH-3530. Count the whole MCP call, including the planner keys, on a cold session.

    Declared touchpoints keep prediction out of the measurement. Both a ticket with no
    dependencies and one with delivered work must be present at both sizes so even the
    batched reads have the same work to do.
    """
    prd_id, section, framing_key = ready.prd_id, ready.prd_section, ready.key
    ready.touchpoints = ["backend/app/decisions.py"]
    db.commit()
    _tool(client, key)

    plain, framing = set(), {framing_key}

    def measure(n):
        for i in range(n):
            item = _item(db, f"Ordinary {n}-{i}", prd_id=prd_id, prd_section=section,
                         status="next", touchpoints=[f"backend/app/ordinary_{n}_{i}.py"])
            plain.add(item.key)
            built = _item(db, f"Built {n}-{i}", status="done")
            decision = _item(db, f"Decision {n}-{i}", prd_id=prd_id, prd_section=section,
                             status="next", touchpoints=[f"backend/app/decision_{n}_{i}.py"])
            _depends(db, decision, built)
            framing.add(decision.key)
        db.expunge_all()
        with _statements(db) as divvy_sql:
            divvy = _tool(client, key)
        assert set(divvy["framing_ready"]) == framing
        members = {k for cluster in divvy["clusters"] for k in cluster["items"]}
        assert plain <= members and not framing & members
        db.expunge_all()
        with _statements(db) as claim_sql:
            candidates = items_svc._ready_candidates(db, "core", 600)
        offered = {item.key for item in candidates}
        assert plain <= offered and not framing & offered
        return _without_key_stamp(divvy_sql), claim_sql

    small, small_claim = measure(1)
    large, large_claim = measure(30)
    assert (len(small), len(small_claim)) == (len(large), len(large_claim))
    assert len(_open_item_loads(large)) == 1


def test_only_delivered_dependencies_reach_the_body_read(db, ready):
    from sqlalchemy import inspect

    from app.services import prioritization

    duplicate = _item(db, "Duplicate", status="done", resolution={"kind": "duplicate"})
    pending = _item(db, "Still building", status="review")
    ordinary = _item(db, "Ordinary", prd_id=ready.prd_id, prd_section="Decisions", status="next")
    refused = _item(db, "Refused", prd_id=ready.prd_id, prd_section="Decisions", status="next")
    _depends(db, refused, duplicate)
    _depends(db, ordinary, pending)
    ids = {ordinary.id, refused.id}
    ready_id = ready.id
    db.expunge_all()
    rows = items_svc.list_items(db, "core", open_only=True, light=True)
    ctx = prioritization.context(db, "core", open_only=True, items=rows)
    assert items_svc.framing_ready_ids(db, rows, ctx) == {ready_id}
    for item_id in ids:
        assert {"description", "evidence"} <= inspect(ctx.by_id[item_id]).unloaded
    assert not {"description", "evidence"} & inspect(ctx.by_id[ready_id]).unloaded


def test_claim_cluster_does_not_offer_it(db, ready):
    """This ticket is the only one left to take. The call must not store its id.

    One call on the seeded board claims AL-16 (CP-16) and never reaches this fixture, so
    the assertion passed with the framing filter in collision.py removed. Blocking every
    other open item is what makes that removal claim this ticket.
    """
    from sqlalchemy import select

    from app.services import fleet as fleet_svc

    others = db.scalars(select(Item).where(
        Item.project_id == "core", Item.id != ready.id,
        Item.status.in_(("backlog", "next", "in_progress")))).all()
    for it in others:
        it.status = "blocked"
        it.blocker = "held out so this claim sees one candidate"
    db.commit()

    out = fleet_svc.claim_cluster(db, agent_id="CORE-A1", project_id="core")
    stored = [row["stored_id"] for row in out.get("items") or []]
    assert ready.id not in stored
    assert stored == []
    db.refresh(ready)
    assert ready.claimed_by is None


def test_ordinary_clauseless_ticket_is_still_offered(db, prd):
    plain = _item(db, "Plain chore", prd_id=prd.id, prd_section="Decisions", status="next")
    assert plain.id in [c.id for c in items_svc._ready_candidates(db, "core", 600)]
    assert collision_svc.project_divvy(db, "core")[1] == set()


def test_empty_branch_with_nothing_outcome_does_not_block_close(db, ready):
    ready.branch = "gb/x-1"
    ready.evidence = [{"kind": "note", "detail": "gbfleet: build outcome: nothing"}]
    db.commit()
    out = items_svc.resolve_item(db, ready.id, kind="framing", actor="CORE-A1",
                                 actor_agent="CORE-A1")
    assert out.status == "done"


def test_a_later_nothing_does_not_erase_a_stranded_commit(db, ready):
    """A salvage sha stays code after a later empty run on the same branch.

    `recorded_heads` does not see a `stranded` note. `branch_heads` does. A following
    `nothing` with no commit must not make the framing close accept the ticket.
    """
    from app.services import fleet as fleet_svc

    branch = "gb/x-1"
    ready.branch = branch
    ready.evidence = [
        fleet_svc._build_outcome_receipt(
            branch=branch, commit="abcdef1234567", outcome="stranded", reason=None),
        fleet_svc._build_outcome_receipt(
            branch=branch, commit=None, outcome="nothing", reason=None),
    ]
    db.commit()
    assert items_svc.branch_heads(ready.evidence)
    assert _refused(db, ready)[0] == "has_code"


def test_recorded_commit_still_blocks_close(db, ready):
    ready.branch = "gb/x-1"
    ready.head_commit = "abcdef1234567"
    ready.evidence = [{"kind": "note", "detail": "gbfleet: build outcome: nothing"}]
    db.commit()
    assert _refused(db, ready)[0] == "has_code"
    ready.head_commit = ""
    ready.evidence = [{"kind": "note", "detail": "gbfleet: build outcome: committed"}]
    db.commit()
    assert _refused(db, ready)[0] == "has_code"
