"""GRPH-3530 — a decisions-only ticket the framing close would accept is not offered to a builder."""
from __future__ import annotations

import pytest

from app.models import Item
from app.services import collision as collision_svc
from app.services import items as items_svc
from tests.test_framing_close import BODY, _depends, _item, _refused, db, prd  # noqa: F401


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


def test_claim_cluster_does_not_offer_it(db, ready):
    from app.services import fleet as fleet_svc

    out = fleet_svc.claim_cluster(db, agent_id="CORE-A1", project_id="core")
    assert ready.key not in [str(i.get("key", i)) if isinstance(i, dict) else str(i)
                             for i in out.get("items", [])]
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
