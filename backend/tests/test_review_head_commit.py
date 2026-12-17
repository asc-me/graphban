"""GRPH-2637: a pushed head is the head under review, and the claim stays while CI has not
reported on it.

The column CI last stored can still name a commit whose suite_green failed. A later
supervisor note (`gbfleet: committed`) is the push. `build.engine_evidence` has to bind
suite_green to that push. Before CI reports there, the item stays claimed and is not
handed to another child.
"""
from __future__ import annotations

import os
import subprocess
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


def test_a_stale_lease_waiting_on_its_own_head_is_not_claimable(db):
    item = _hold(db, [_ci(OLD, passed=False), _pushed(NEW)])
    item.claimed_at = utcnow() - timedelta(hours=2)
    db.commit()
    db.refresh(item)

    assert items_svc.claimable(item) is False

    item.evidence = list(item.evidence) + [_ci(NEW, passed=False)]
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


def test_requeue_skips_an_item_waiting_on_its_own_head(db):
    item = _hold(db, [_ci(OLD, passed=False), _pushed(NEW)], who="GRPH-A2637")
    db.add(Agent(
        id="GRPH-A2637", project_id="core", number=992637, label="offline",
        last_seen_at=utcnow() - timedelta(days=1), state="working",
    ))
    db.commit()

    assert fleet_svc.requeue_offline_items(db, project_id="core") == []
    db.refresh(item)
    assert item.status == "in_progress"
    assert item.claimed_by == "GRPH-A2637"

    item.evidence = list(item.evidence) + [_ci(NEW, passed=False)]
    db.commit()
    released = fleet_svc.requeue_offline_items(db, project_id="core")
    assert item.id in released
    db.refresh(item)
    assert item.status == "next"
    assert item.claimed_by is None


def _git(cwd, *args, env):
    subprocess.run(
        ["git", "-C", str(cwd), "-c", "commit.gpgsign=false", *args],
        check=True, env=env, capture_output=True, text=True,
    )


def _repo(path):
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    })
    _git(path, "init", "-b", "gb/head", env=env)
    _git(path, "config", "user.email", "t@example.com", env=env)
    _git(path, "config", "user.name", "t", env=env)
    (path / "f").write_text("old\n")
    _git(path, "add", "f", env=env)
    _git(path, "commit", "-m", "old", env=env)
    old = subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    (path / "f").write_text("new\n")
    _git(path, "add", "f", env=env)
    _git(path, "commit", "-m", "new", env=env)
    new = subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
    return old, new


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


def test_a_builder_may_declare_the_branch_tip_and_then_waits(client, auth, db, mode, tmp_path):
    """The tip is accepted as the head under review. CI has not reported, so the claim
    stays and the refusal names that tip."""
    mode("agent_targeted")
    old, new = _repo(tmp_path)
    key = _mint(client, auth)
    registered = _rpc(client, key, "register_agent", {
        "worktree": str(tmp_path), "branch": "gb/head", "label": "builder",
    })
    assert not registered["result"].get("isError"), registered
    agent_id = registered["result"]["structuredContent"]["agent_id"]
    item = _hold(db, [_ci(old, passed=False)], head=old, who=agent_id)
    item.branch = "gb/head"
    db.commit()

    err = _error(_rpc(client, key, "update_item", {
        "id": item.id, "agent_id": agent_id, "status": "review", "head_commit": new,
    }))

    assert err, "a verified tip was refused before the CI wait"
    assert "waiting for CI" in err["message"]
    assert new[:12] in err["message"]
    assert "do not exit" in err["message"]
    db.refresh(item)
    assert item.status == "in_progress"
    assert item.claimed_by == agent_id
    assert item.head_commit == old


def test_a_head_that_is_not_the_branch_tip_is_refused(client, auth, db, tmp_path):
    old, new = _repo(tmp_path)
    key = _mint(client, auth)
    registered = _rpc(client, key, "register_agent", {
        "worktree": str(tmp_path), "branch": "gb/head", "label": "builder",
    })
    agent_id = registered["result"]["structuredContent"]["agent_id"]
    item = _hold(db, [], head=old, who=agent_id)
    item.branch = "gb/head"
    db.commit()

    err = _error(_rpc(client, key, "update_item", {
        "id": item.id, "agent_id": agent_id, "head_commit": old,
    }))

    assert err
    assert "head_commit" in err["message"]
    assert "not on" in err["message"]
    db.refresh(item)
    assert item.head_commit == old


def test_a_cut_from_base_and_a_non_ancestor_are_refused(client, auth, db, tmp_path):
    _old, new = _repo(tmp_path)
    key = _mint(client, auth)
    registered = _rpc(client, key, "register_agent", {
        "worktree": str(tmp_path), "branch": "gb/head", "label": "builder",
    })
    agent_id = registered["result"]["structuredContent"]["agent_id"]
    item = _hold(db, [{"kind": "note", "detail": f"{CUT_FROM_MARKER}{new}"}], head="d" * 40,
                 who=agent_id)
    item.branch = "gb/head"
    db.commit()

    err = _error(_rpc(client, key, "update_item", {
        "id": item.id, "agent_id": agent_id, "head_commit": new,
    }))
    assert err and "head_commit" in err["message"] and "not on" in err["message"]
    db.refresh(item)
    assert item.head_commit == "d" * 40
