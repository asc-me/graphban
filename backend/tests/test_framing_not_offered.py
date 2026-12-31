"""GRPH-3530 — a decisions-only ticket the framing close would accept is not offered to a builder."""
from __future__ import annotations

import pytest

from app.models import Item
from app.services import collision as collision_svc
from app.services import items as items_svc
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
    members = [i for c in collision_svc.clusters_for_project(db, "core") for i in c["items"]]
    assert ready.id not in members
    assert collision_svc.framing_ready_keys(db, "core") == [ready.key]


def test_mcp_divvy_names_the_framing_ticket_outside_the_clusters(client, key, ready):
    result = _mcp(client, key, "collision_clusters", {})
    assert not result.get("isError"), result
    divvy = result["structuredContent"]
    assert divvy["framing_ready"] == [ready.key]
    assert all(ready.key not in cluster["items"] for cluster in divvy["clusters"])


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
    assert collision_svc.framing_ready_keys(db, "core") == []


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
