"""GRPH-2637: a pushed head is the head under review, and the claim stays while CI has not
reported on it.

The column CI last stored can still name a commit whose suite_green failed. A later
supervisor note (`gbfleet: committed`) is the push. `build.engine_evidence` has to bind
suite_green to that push. Before CI reports there, the item stays claimed and is not
handed to another child.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models import Agent, utcnow
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import rule_toggles as T
from app.services import rules as R
from app.services.items import COMMITTED_MARKER, CUT_FROM_MARKER

RULE = "build.engine_evidence"
OLD = "a" * 40
NEW = "b" * 40
BASE = "c" * 40
MIGRATION = ["backend/alembic/versions/0999_review_head.py"]


def _ci(commit, passed=True):
    return {"kind": "attestation", "adapter": "ci", "commit": commit,
            "predicates": [{"name": "suite_green", "passed": passed, "detail": "ci"}]}


def _pushed(sha, who="GRPH-A1"):
    return {"kind": "note", "detail": f"{COMMITTED_MARKER}{sha} on `gb/x` by {who}"}


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def mode(monkeypatch):
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=RULE, stage="build", title="Engine evidence", summary="s",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/items.py"),
        default_on=True, default_params={"path": "alembic/versions/", "engine": "postgres"}))

    def set_mode(m):
        monkeypatch.setattr(T, "test_scope_mode", lambda db, project_id: m)
    return set_mode


def _hold(db, evidence, *, head=OLD, who="GRPH-A1"):
    item = items_svc.create_item(db, project_id="core", title="pushed head")
    items_svc.update_item(
        db, item.id, touchpoints=MIGRATION, head_commit=head, evidence=list(evidence))
    item.status = "in_progress"
    item.claimed_by = who
    item.claimed_at = utcnow()
    db.commit()
    db.refresh(item)
    return item


def test_a_green_push_moves_to_review_on_the_new_head(db, mode):
    """Recorded head failed. A later push carries suite_green. Review succeeds for the
    same claimant — no second child."""
    mode("agent_targeted")
    item = _hold(db, [_ci(OLD, passed=False), _pushed(NEW), _ci(NEW)])
    who = item.claimed_by

    out = items_svc.update_item(db, item.id, status="review")

    assert out.status == "review"
    assert out.claimed_by == who
    assert items_svc.review_commit(item) == NEW


def test_before_ci_reports_the_claim_stays(db, mode):
    """The same item, before any suite_green at the new head, stays in progress."""
    mode("agent_targeted")
    item = _hold(db, [_ci(OLD, passed=False), _pushed(NEW)])
    who = item.claimed_by

    with pytest.raises(items_svc.EvidenceRequired) as exc:
        items_svc.update_item(db, item.id, status="review")

    text = str(exc.value)
    assert "waiting for CI" in text
    assert "do not exit" in text
    assert NEW[:12] in text
    db.refresh(item)
    assert item.status == "in_progress"
    assert item.claimed_by == who


def test_a_live_lease_waiting_on_its_own_head_is_not_claimable(db):
    """A holder still inside the lease is not replaced. A stale lease is: the hold ends
    with the holder, or a head CI never reports stays unclaimable."""
    item = _hold(db, [_ci(OLD, passed=False), _pushed(NEW)])
    assert items_svc.claimable(item) is False

    item.claimed_at = utcnow() - timedelta(hours=2)
    db.commit()
    db.refresh(item)
    assert items_svc.claimable(item) is True


def test_a_first_push_with_no_ci_history_stays_claimable(db):
    item = _hold(db, [_pushed(NEW)], head="")
    item.claimed_at = utcnow() - timedelta(hours=2)
    db.commit()
    db.refresh(item)
    assert items_svc.awaiting_own_ci(item) is False
    assert items_svc.claimable(item) is True


def test_a_lease_moves_the_recorded_head_without_moving_the_clock(db):
    from sqlalchemy import update as sql_update

    from app.models import Item

    item = _hold(db, [], head="")
    who = item.claimed_by
    # A raw UPDATE pins the authorship clock the way a claim does: updated_at is not
    # after claimed_at. The lease has to leave that order alone.
    db.execute(sql_update(Item).where(Item.id == item.id).values(updated_at=item.claimed_at))
    db.commit()
    db.refresh(item)
    before_updated = item.updated_at

    fleet_svc._record_lease(db, item, branch="gb/x", agent_id=who, commit=NEW)
    db.commit()
    db.refresh(item)

    assert item.head_commit == NEW
    assert item.updated_at == before_updated
    assert item.updated_at <= item.claimed_at
    notes = [e for e in item.evidence if COMMITTED_MARKER in str(e.get("detail"))]
    assert len(notes) == 1

    # A later beat of a sha whose note already landed still heals a stale column.
    item.head_commit = OLD
    db.commit()
    fleet_svc._record_lease(db, item, branch="gb/x", agent_id=who, commit=NEW)
    db.commit()
    db.refresh(item)
    assert item.head_commit == NEW
    assert len([e for e in item.evidence if COMMITTED_MARKER in str(e.get("detail"))]) == 1


def test_a_cut_from_base_does_not_become_the_head(db):
    item = _hold(db, [{"kind": "note", "detail": f"{CUT_FROM_MARKER}{BASE} (`gb/x`)"}], head="")
    fleet_svc._record_lease(db, item, branch="gb/x", agent_id=item.claimed_by, commit=BASE)
    db.commit()
    db.refresh(item)
    assert item.head_commit in ("", None)
    assert not any(COMMITTED_MARKER in str(e.get("detail")) for e in item.evidence or [])


def test_requeue_releases_an_offline_holder_even_while_it_waits(db):
    """A holder the roster still calls present keeps the item. Presence lapsed with
    the lease still live keeps it too (GRPH-2675). Once the lease has lapsed, an
    offline holder is released, wait or not: that is the deadline on a head CI
    never reports."""
    item = _hold(db, [_ci(OLD, passed=False), _pushed(NEW)], who="GRPH-A2637")
    holder = Agent(
        id="GRPH-A2637", project_id="core", number=992637, label="present",
        last_seen_at=utcnow(), state="working",
    )
    db.add(holder)
    db.commit()

    assert fleet_svc.requeue_offline_items(db, project_id="core") == []
    db.refresh(item)
    assert item.status == "in_progress"
    assert item.claimed_by == "GRPH-A2637"

    holder.last_seen_at = utcnow() - timedelta(days=1)
    db.commit()
    assert fleet_svc.requeue_offline_items(db, project_id="core") == []
    db.refresh(item)
    assert item.status == "in_progress" and item.claimed_by == "GRPH-A2637"

    item.claimed_at = utcnow() - timedelta(seconds=items_svc.DEFAULT_LEASE_SECONDS + 2)
    db.commit()
    released = fleet_svc.requeue_offline_items(db, project_id="core")
    assert item.id in released
    db.refresh(item)
    assert item.status == "next"
    assert item.claimed_by is None


def _rpc(client, key, name, arguments):
    return client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }, headers={"X-API-Key": key}).json()


def _error(out):
    result = out.get("result") or {}
    if not result.get("isError"):
        return None
    return (result.get("structuredContent") or {}).get("error") or {}


def _mint(client, auth):
    return client.post("/api/api-keys", json={
        "name": "builder", "scopes": ["read", "write"], "project_id": "core",
    }, headers=auth).json()["plaintext"]


def test_a_builder_may_declare_the_observed_push_and_then_waits(client, auth, db, mode):
    """The supervisor's newest push is the head under review. CI has not reported,
    so the claim stays and the refusal names that push. No worktree is consulted."""
    mode("agent_targeted")
    key = _mint(client, auth)
    registered = _rpc(client, key, "register_agent", {"label": "builder", "branch": "gb/head"})
    assert not registered["result"].get("isError"), registered
    agent_id = registered["result"]["structuredContent"]["agent_id"]
    item = _hold(db, [_ci(OLD, passed=False), _pushed(NEW)], head=OLD, who=agent_id)
    item.branch = "gb/head"
    db.commit()

    err = _error(_rpc(client, key, "update_item", {
        "id": item.id, "agent_id": agent_id, "status": "review", "head_commit": NEW,
    }))

    assert err, "an observed push was refused before the CI wait"
    assert "waiting for CI" in err["message"]
    assert NEW[:12] in err["message"]
    assert "do not exit" in err["message"]
    db.refresh(item)
    assert item.status == "in_progress"
    assert item.claimed_by == agent_id
    assert item.head_commit == OLD


def test_a_head_the_supervisor_did_not_observe_is_refused(client, auth, db):
    key = _mint(client, auth)
    registered = _rpc(client, key, "register_agent", {"label": "builder", "branch": "gb/head"})
    agent_id = registered["result"]["structuredContent"]["agent_id"]
    item = _hold(db, [_pushed(NEW)], head=OLD, who=agent_id)
    item.branch = "gb/head"
    db.commit()

    err = _error(_rpc(client, key, "update_item", {
        "id": item.id, "agent_id": agent_id, "head_commit": OLD,
    }))

    assert err
    assert "head_commit" in err["message"]
    assert "not on" in err["message"]
    db.refresh(item)
    assert item.head_commit == OLD


def test_a_cut_from_base_is_not_a_declarable_head(client, auth, db):
    key = _mint(client, auth)
    registered = _rpc(client, key, "register_agent", {"label": "builder", "branch": "gb/head"})
    agent_id = registered["result"]["structuredContent"]["agent_id"]
    item = _hold(db, [{"kind": "note", "detail": f"{CUT_FROM_MARKER}{NEW}"}], head="d" * 40,
                 who=agent_id)
    item.branch = "gb/head"
    db.commit()

    err = _error(_rpc(client, key, "update_item", {
        "id": item.id, "agent_id": agent_id, "head_commit": NEW,
    }))
    assert err and "head_commit" in err["message"] and "not on" in err["message"]
    db.refresh(item)
    assert item.head_commit == "d" * 40


def test_the_notes_in_grph_3503_order_move_to_review_on_the_item_branch_head(db, mode):
    """GRPH-3713. A late-branch build outcome written after the item branch's push note
    must not become the head the gate waits on.

    The notes are in the order GRPH-3503 recorded them: the item branch's merge push note
    names the green head, the build outcome then names the leftover `--late` branch at
    its older salvage commit, and CI's passing `suite_green` names the item branch's head.
    """
    mode("agent_targeted")
    from app.services.fleet import _build_outcome_receipt

    item_branch = "gb/watch-prd-approved-shared-f128ed48a1fa34d338c4b437fb3d0087-5"
    late_branch = f"{item_branch}--GRPH-3503--late"
    green = "31345364a9f0d5e964a640745f81432ed1378eec"
    late = "3404c6cb0cb423ec16accc7136898135830eae88"
    local = "d0e2fa9498956ebd7ddd8501e0cedf665f9b2115"
    evidence = [
        {"kind": "note", "detail": (
            f"gbfleet: `{item_branch}`: merged origin/main@7a199c28a56a into the branch "
            "before proposing (2 behind; shared files: docs/prds.md, "
            f"web/e2e/prd-read.play.ts); gbfleet: head is {green}")},
        _build_outcome_receipt(
            branch=late_branch, commit=late, outcome="committed",
            reason="salvage commit sits on top of earlier work"),
        _ci(green),
    ]
    item = items_svc.create_item(db, project_id="core", title="late head")
    items_svc.update_item(
        db, item.id, touchpoints=MIGRATION, branch=item_branch,
        head_commit=local, evidence=evidence)
    item.status = "in_progress"
    item.claimed_by = "GRPH-A1"
    item.claimed_at = utcnow()
    db.commit()
    db.refresh(item)

    out = items_svc.update_item(db, item.id, status="review")

    assert out.status == "review"
    assert items_svc.review_commit(item) == green
