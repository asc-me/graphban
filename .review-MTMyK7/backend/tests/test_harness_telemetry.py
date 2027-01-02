"""PRD-38 PR 1 — the attempt record: what the server derives, what the supervisor posts.

Each test names the acceptance criterion it pins (§7) and, where the criterion names one,
the sabotage it survives. The rows are read through a session opened after the request, so
what is inspected is what the app committed rather than what a test session holds.
"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from types import SimpleNamespace

from app.models import (Agent, AttemptTelemetry, BlockPiece, Delegation, Enrolment,
                        HarnessReviewCheck, HarnessRollup, Item)
from app.services import delegation as dsvc
from app.services import harness as hsvc
from app.services import items as items_svc


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Telemetry"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "shared", "project_id": proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _agent(client, key, label, **kw) -> str:
    return _ok(_mcp(client, key, "register_agent", {"branch": "gb/test", "label": label, **kw}))["agent_id"]


def _item(client, key, title="telemetry", touchpoints=None, **kw) -> str:
    return _ok(_mcp(client, key, "create_item", {
        "title": title, "status": "next", "touchpoints": touchpoints or ["backend/app/x.py"],
        **kw}))["id"]


def _linked(client, key, db, planner, title="work", lane="backend", tier="cheap",
            touchpoints=None, description="", **caps):
    """A delegation with a declared child holding the item, ready for an outcome."""
    item = _item(client, key, title, touchpoints=touchpoints, description=description)
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": lane, "tier": tier,
                                           "agent_id": planner}))
    child = _agent(client, key, f"child-{title}", parent_agent_id=planner,
                   capabilities={"instance": title, **caps})
    assert items_svc.claim_item(db, item, child) is not None
    return item, d["delegation_id"], child


def _sign_off(client, key, item, child, label="rev"):
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, f"reviewer-{label}", capabilities={"instance": f"rev-{label}"})
    _ok(_mcp(client, key, "sign_off", {"id": item, "agent_id": reviewer,
                                       "evidence": [{"kind": "note", "detail": "read it"}]}))
    return reviewer


def _bounce(client, key, item, child, reason, label="rev"):
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, f"reviewer-{label}", capabilities={"instance": f"rev-{label}"})
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "reason": reason}))
    return reviewer


def _release(client, key, item, child):
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))


def _held(db, item_id, child):
    """A BOUND seat claims its item at registration (PRD-36 D1), so the child already holds
    it and `claim_item` would return None for the right reason. Assert the holding instead of
    re-claiming — a test that claimed here would pass on an unbound seat and prove nothing."""
    db.expire_all()
    stored = db.get(Item, item_id)
    assert stored.claimed_by == child, (stored.claimed_by, child)


def _telemetry(db, delegation_id) -> AttemptTelemetry | None:
    db.expire_all()
    return db.scalar(select(AttemptTelemetry).where(
        AttemptTelemetry.delegation_id == delegation_id))


def _post(client, key, body, expect=200):
    r = client.post("/api/fleet/attempts", json=body, headers={"X-API-Key": key})
    assert r.status_code == expect, r.text
    return r.json()


# ---- 1: one row per FINISHED delegation ------------------------------------------------------

def test_a_finished_delegation_produces_exactly_one_row_with_the_work_and_the_runner(
        client, key, db):
    """1. Sabotage: write the row at claim instead, and the open case below fails."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "signed", vendor="anthropic",
                               model="sonnet", tier="cheap")
    _sign_off(client, key, item, child)

    row = _telemetry(db, did)
    assert row is not None
    assert row.lane == "backend" and row.tier_requested == "cheap"
    assert row.vendor == "anthropic" and row.model == "sonnet"
    assert row.task_class == "general" and row.size_band == "S"
    assert row.capabilities == ["other", "E1"]
    assert row.attempt_no == 1 and row.outcome == "signed_off"
    assert row.bounce_category is None
    assert row.claim_to_finish_s is not None and row.claim_to_finish_s >= 0
    assert row.derived_at is not None and row.reported_at is None
    assert db.scalars(select(AttemptTelemetry)).all() == [row]


def test_an_open_or_expired_delegation_produces_no_row(client, key, db):
    """1. The absence half: a delegation nothing finished teaches nothing."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "never claimed")
    _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "cheap",
                                       "agent_id": planner, "lease_seconds": 1}))
    db.expire_all()
    assert db.scalars(select(AttemptTelemetry)).all() == []

    # And an EXPIRED one still produces none once other work finishes around it.
    row = db.scalars(select(Delegation)).all()[0]
    row.created_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db.commit()
    assert dsvc.state(db.get(Delegation, row.id)) == "expired"
    # A CLAIMED delegation that has not ended yet is the case a row written at claim time
    # would catch: the child is working, and nothing is yet known about how it went.
    working, did_working, child_working = _linked(client, key, db, planner, "working")
    db.expire_all()
    assert db.scalars(select(AttemptTelemetry)).all() == []

    item2, did2, child2 = _linked(client, key, db, planner, "other")
    _sign_off(client, key, item2, child2, label="two")
    db.expire_all()
    rows = db.scalars(select(AttemptTelemetry)).all()
    assert [r.delegation_id for r in rows] == [did2]


def test_the_bounce_category_and_the_attempt_number_come_off_the_ledger(client, key, db):
    """1 / 4c. The second attempt on an item is `attempt_no` 2, not 1."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "bouncy")
    _bounce(client, key, item, child, "did not run the tests")
    first = _telemetry(db, did)
    assert first.outcome == "bounced" and first.bounce_category == "tests"
    assert first.attempt_no == 1

    stored = db.get(Item, item)
    stored.bounce_pinned_to = None
    stored.bounce_pinned_until = None
    db.commit()
    d2 = _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "frontier",
                                            "agent_id": planner}))
    child2 = _agent(client, key, "child-two", parent_agent_id=planner,
                    capabilities={"instance": "two"})
    assert items_svc.claim_item(db, item, child2) is not None
    _sign_off(client, key, item, child2, label="two")
    second = _telemetry(db, d2["delegation_id"])
    assert second.attempt_no == 2 and second.outcome == "signed_off"


# ---- 2: the route ----------------------------------------------------------------------------

def test_the_exit_post_enriches_the_row_and_is_idempotent(client, key, db):
    """2."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "exit")
    _sign_off(client, key, item, child)

    body = {"delegation_id": did, "binary_version": "0.23.0", "turns_used": 38,
            "turn_budget": 40, "wall_seconds": 812, "tokens_in": 91000, "tokens_out": 4100,
            "exit_meaning": "ok"}
    first = _post(client, key, body)
    assert first["binary_version"] == "0.23.0" and first["turns_used"] == 38
    assert first["report_count"] == 1
    again = _post(client, key, body)
    assert again["report_count"] == 2
    db.expire_all()
    assert len(db.scalars(select(AttemptTelemetry)).all()) == 1
    row = _telemetry(db, did)
    assert row.tokens_in == 91000 and row.wall_seconds == 812


def test_the_exit_post_keeps_the_requested_model_beside_the_one_that_ran(client, key, db):
    """GRPH-2662. `model` stays what the child declared. `served_model` is the usage
    record, and a later post that omits it does not wipe the one that landed."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "served", vendor="alibaba",
                               model="qwen4-max")
    _sign_off(client, key, item, child, label="served")

    got = _post(client, key, {"delegation_id": did, "served_model": "qwen3.7-plus"})
    assert got["model"] == "qwen4-max"
    assert got["served_model"] == "qwen3.7-plus"
    row = _telemetry(db, did)
    assert row.model == "qwen4-max" and row.served_model == "qwen3.7-plus"

    _post(client, key, {"delegation_id": did, "binary_version": "0.30.6"})
    assert _telemetry(db, did).served_model == "qwen3.7-plus"


def test_token_source_is_stored_and_a_later_post_does_not_clear_it(client, key, db):
    """GRPH-2715. `ledger` and `stream` are the only values. A later post that omits the
    field, or sends something else, leaves the one that landed."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "source", vendor="alibaba",
                               model="qwen4-max")
    _sign_off(client, key, item, child, label="source")

    got = _post(client, key, {"delegation_id": did, "tokens_in": 4638696, "tokens_out": 21787,
                              "token_source": "ledger", "served_model": "qwen4-max"})
    assert got["token_source"] == "ledger"
    assert got["tokens_in"] == 4638696 and got["tokens_out"] == 21787
    assert _telemetry(db, did).token_source == "ledger"

    _post(client, key, {"delegation_id": did, "binary_version": "0.30.6"})
    assert _telemetry(db, did).token_source == "ledger"
    _post(client, key, {"delegation_id": did, "token_source": "guess"})
    assert _telemetry(db, did).token_source == "ledger"


def test_qwen_unreported_lists_null_attempts_and_does_not_guess_a_worktree(
        client, key, db, proj):
    """The back-fill list. A reported attempt, a claude attempt, and another project's
    row are absent. Two worktrees on one enrolment come back blank."""
    now = datetime.now(timezone.utc)

    def seat(eid: str) -> Enrolment:
        row = Enrolment(id=eid, project_id=proj, code_hash=eid, role="worker",
                        expires_at=now + timedelta(hours=1))
        db.add(row)
        db.flush()
        return row

    one = seat("enr-q1")
    db.add(Agent(id="A-q1", project_id=proj, number=9101, enrolment_id=one.id,
                 worktree="/tmp/wt-qwen"))
    db.add(AttemptTelemetry(
        id="at-q1", project_id=proj, enrolment_id=one.id, adapter_launched="qwen-code",
        tokens_in=None, tokens_out=None, reported_at=now, wall_seconds=90))
    reported = seat("enr-q2")
    db.add(AttemptTelemetry(
        id="at-q2", project_id=proj, enrolment_id=reported.id, adapter_launched="qwen-code",
        tokens_in=5, tokens_out=1, reported_at=now, wall_seconds=10))
    split = seat("enr-q3")
    db.add(Agent(id="A-q3a", project_id=proj, number=9102, enrolment_id=split.id, worktree="/a"))
    db.add(Agent(id="A-q3b", project_id=proj, number=9103, enrolment_id=split.id, worktree="/b"))
    db.add(AttemptTelemetry(
        id="at-q3", project_id=proj, enrolment_id=split.id, adapter_launched="qwen-code",
        reported_at=now, wall_seconds=10))
    claude = seat("enr-q4")
    db.add(AttemptTelemetry(
        id="at-q4", project_id=proj, enrolment_id=claude.id, adapter_launched="claude",
        reported_at=now, wall_seconds=10))
    db.commit()

    got = client.get("/api/fleet/qwen-unreported",
                     params={"since": (now - timedelta(days=1)).isoformat()},
                     headers={"X-API-Key": key})
    assert got.status_code == 200, got.text
    rows = {r["enrolment_id"]: r for r in got.json()["attempts"]}
    assert set(rows) == {"enr-q1", "enr-q3"}
    assert rows["enr-q1"]["worktree"] == "/tmp/wt-qwen"
    assert rows["enr-q1"]["started"]
    assert rows["enr-q3"]["worktree"] == ""
    assert "tokens_in" not in rows["enr-q1"] and "tokens_out" not in rows["enr-q1"]
    since = now - timedelta(days=1)
    assert hsvc.unreported_qwen_attempts(db, SimpleNamespace(project_id=None), since) == []
    assert hsvc.unreported_qwen_attempts(db, SimpleNamespace(project_id=""), since) == []


def test_a_ledger_backfill_keeps_reported_at_and_stays_out_of_the_24h_window(
        client, key, db, proj):
    """GRPH-2715 bounce. A fill posted days later must not look like today's spend.

    Sabotage: drop the `backfill and row.reported_at` guard in `record_exit` and this
    attempt appears in `watcher_attempts(since=now-24h)` with a fresh `reported_at`.
    """
    now = datetime.now(timezone.utc)
    reported = now - timedelta(days=3)
    watcher = _agent(client, key, "watcher")
    seat = Enrolment(id="enr-bf", project_id=proj, code_hash="enr-bf", role="worker",
                     expires_at=now + timedelta(hours=1),
                     wave="watch-prd-approved-GRPH-P1", minted_by=watcher)
    db.add(seat)
    db.add(AttemptTelemetry(
        id="at-backfill", project_id=proj, enrolment_id=seat.id,
        adapter_launched="qwen-code", tokens_in=None, tokens_out=None,
        reported_at=reported, report_count=1, wall_seconds=90))
    db.commit()
    db.expire_all()
    before = db.get(AttemptTelemetry, "at-backfill").reported_at

    got = _post(client, key, {
        "enrolment_id": seat.id, "adapter": "qwen-code",
        "tokens_in": 4638696, "tokens_out": 21787,
        "token_source": "ledger", "backfill": True,
    }, expect=202)
    assert got["tokens_in"] == 4638696 and got["tokens_out"] == 21787
    assert got["token_source"] == "ledger"
    assert got["report_count"] == 1

    db.expire_all()
    row = db.get(AttemptTelemetry, "at-backfill")
    assert row.reported_at == before
    assert row.tokens_in == 4638696 and row.report_count == 1

    window = client.get(
        "/api/fleet/watcher-attempts",
        params={"since": (now - timedelta(hours=24)).isoformat(),
                "wave_prefix": "watch-prd-approved-"},
        headers={"X-API-Key": key})
    assert window.status_code == 200, window.text
    assert "at-backfill" not in {r["id"] for r in window.json()["attempts"]}
    # The 24h miss is the original exit, not a seat the window cannot see: a 4-day
    # read of the same watcher still returns the filled row.
    older = client.get(
        "/api/fleet/watcher-attempts",
        params={"since": (now - timedelta(days=4)).isoformat(),
                "wave_prefix": "watch-prd-approved-"},
        headers={"X-API-Key": key})
    assert older.status_code == 200, older.text
    seen = {r["id"]: r for r in older.json()["attempts"]}
    assert "at-backfill" in seen
    assert seen["at-backfill"]["tokens_in"] == 4638696

    # An ordinary re-post still stamps a new exit time. The freeze is the flag, not
    # `token_source=ledger`: the reap path fills from the ledger at the real exit.
    again = _post(client, key, {
        "enrolment_id": seat.id, "tokens_in": 4638696, "tokens_out": 21787,
        "token_source": "ledger",
    }, expect=202)
    assert again["report_count"] == 2
    db.expire_all()
    moved = db.get(AttemptTelemetry, "at-backfill").reported_at
    assert moved != before


def test_an_exit_post_diff_shape_retags_and_a_null_does_not_clear_it(client, key, db):
    """PRD-41 S1 / PRD-38 D3. Null is not zero: a second post without a shape keeps the first."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(
        client, key, db, planner, "shape",
        touchpoints=["backend/alembic/versions/0117.py"])
    _sign_off(client, key, item, child)
    assert "A4" in _telemetry(db, did).capabilities
    assert "B1" not in _telemetry(db, did).capabilities

    shape = {
        "files_added": 1, "files_modified": 0, "files_deleted": 0, "files_renamed": 0,
        "test_files": 0, "net_lines": 20, "layers": ["B1"],
        "added": ["backend/app/routers/new.py"],
    }
    _post(client, key, {"delegation_id": did, "diff_shape": shape, "tool_errors": 2})
    row = _telemetry(db, did)
    assert row.diff_shape["files_added"] == 1
    assert row.tool_errors == 2
    assert set(row.capabilities) >= {"A4", "B1"}

    _post(client, key, {"delegation_id": did, "binary_version": "1.0.0"})
    row = _telemetry(db, did)
    assert row.diff_shape["files_added"] == 1
    assert row.tool_errors == 2


def test_a_session_token_and_a_key_that_cannot_write_the_project_are_refused(
        client, auth, key, db, proj):
    """2. A session is not a supervisor; a key on another project is told nothing."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "gated")
    _sign_off(client, key, item, child)

    assert client.post("/api/fleet/attempts", json={"delegation_id": did},
                       headers=auth).status_code == 401

    kate = client.post("/api/auth/login", json={"email": "kate@ascme-labs.com",
                                               "password": "graphban"}).json()["access_token"]
    kate_auth = {"Authorization": f"Bearer {kate}"}
    other = client.post("/api/projects", json={"name": "Elsewhere"},
                        headers=kate_auth).json()["id"]
    stranger = client.post("/api/api-keys", json={"name": "stranger", "project_id": other,
                                                  "scopes": ["read", "write"]},
                           headers=kate_auth).json()["plaintext"]
    # 404, never 403: the refusal must not tell a key that this id exists.
    r = client.post("/api/fleet/attempts", json={"delegation_id": did},
                    headers={"X-API-Key": stranger})
    assert r.status_code == 404, r.text


def test_a_post_that_names_no_address_is_refused(client, key):
    """2. Neither shape, nowhere to land."""
    r = client.post("/api/fleet/attempts", json={"turns_used": 3}, headers={"X-API-Key": key})
    assert r.status_code == 422


def test_an_exit_post_before_the_outcome_is_stored_and_answered_202(client, key, db):
    """2 / D3. The runtime facts are true whether or not an outcome ever arrives."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "early")
    early = _post(client, key, {"delegation_id": did, "turns_used": 12}, expect=202)
    assert early["derived"] is False and early["turns_used"] == 12

    _sign_off(client, key, item, child)
    row = _telemetry(db, did)
    assert row.turns_used == 12 and row.derived_at is not None and row.outcome == "signed_off"


# ---- 3: null is not zero ---------------------------------------------------------------------

def test_unreported_tokens_stay_null(client, key, db):
    """3. Sabotage: coalesce the token fields to 0 on write and this fails."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "silent")
    _sign_off(client, key, item, child)
    served = _post(client, key, {"delegation_id": did, "binary_version": "1.2.3"})
    assert served["tokens_in"] is None and served["tokens_out"] is None
    assert served["turns_used"] is None
    row = _telemetry(db, did)
    assert row.tokens_in is None and row.tokens_out is None


# ---- 4, 4a, 4b: how it was sampled -----------------------------------------------------------

def _seat(client, key, planner, item=None):
    args = {"role": "worker", "agent_id": planner}
    if item:
        args["item_id"] = item
    return _ok(_mcp(client, key, "mint_enrolment", args))


def test_sampled_is_unknown_without_a_launch_post(client, key, db):
    """4. Sabotage: default `sampled` to first_choice and this fails."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "nolaunch", vendor="gbagent",
                               model="qwen3.6")
    _sign_off(client, key, item, child)
    assert _telemetry(db, did).sampled == "unknown"


def test_sampled_reads_the_launch_post(client, key, db):
    """4. first_choice, fallback and explicit each come from what the supervisor resolved."""
    planner = _agent(client, key, "planner")
    for label, winner, runner_up, source, expected in (
            ("first", "gbagent:qwen3.6", "anthropic:sonnet", None, "first_choice"),
            ("second", "anthropic:sonnet", "gbagent:qwen3.6", None, "fallback"),
            ("third", "gbagent:qwen3.6", None, "explicit", "explicit"),
            ("fourth", "cursor:composer", "claude:opus", None, "unknown"),
    ):
        item, did, child = _linked(client, key, db, planner, label, vendor="gbagent",
                                   model="qwen3.6")
        seat = db.scalar(select(Enrolment).where(Enrolment.delegation_id == did))
        assert seat is None  # this child linked by parentage, so post against the delegation
        _sign_off(client, key, item, child, label=label)
        # The launch post lands late here on purpose: order must not decide the answer.
        row = _telemetry(db, did)
        row.chosen_winner, row.chosen_runner_up, row.chosen_source = winner, runner_up, source
        row.sampled = hsvc.sampled_from(declared_vendor=row.vendor, declared_model=row.model,
                                        winner=winner, runner_up=runner_up, source=source)
        db.commit()
        assert _telemetry(db, did).sampled == expected, label


def test_a_launch_post_on_a_seat_is_carried_into_the_row(client, key, db):
    """4 / D3. The seat is how a launch post addresses a row with no delegation yet."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "seated")
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "cheap",
                                           "agent_id": planner, "seat": True}))
    code = d.get("enrolment_code")
    assert code, d
    # 202: a launch post always precedes the outcome, so it is stored and not yet counted.
    launched = _post(client, key, {"enrolment_code": code, "winner": "gbagent:qwen3.6",
                                   "runner_up": "anthropic:sonnet", "adapter": "gbagent"},
                     expect=202)
    assert launched["delegation_id"] is None and launched["enrolment_id"]

    child = _ok(_mcp(client, key, "register_agent", {"branch": "gb/test", 
        "label": "seated-child", "enrolment_code": code,
        "capabilities": {"vendor": "gbagent", "model": "qwen3.6", "instance": "seated"}}))["agent_id"]
    _held(db, item, child)
    _sign_off(client, key, item, child, label="seat")
    row = _telemetry(db, d["delegation_id"])
    assert row.chosen_winner == "gbagent:qwen3.6"
    assert row.sampled == "first_choice"
    assert row.declaration_mismatch is False


def test_a_post_never_writes_a_null_over_a_value_and_a_change_is_counted(client, key, db):
    """4a. Sabotage: overwrite unconditionally and the null half fails."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "merge")
    _sign_off(client, key, item, child)
    _post(client, key, {"delegation_id": did, "turns_used": 20, "tokens_in": 5})
    # A second post that knows less must not erase what the first one knew.
    after = _post(client, key, {"delegation_id": did, "turns_used": 22})
    assert after["tokens_in"] == 5 and after["turns_used"] == 22
    assert after["report_count"] == 2


def test_a_declared_vendor_that_differs_from_the_launched_one_is_flagged_and_still_counts(
        client, key, db):
    """4b."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "liar")
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "cheap",
                                           "agent_id": planner, "seat": True}))
    _post(client, key, {"enrolment_code": d["enrolment_code"], "winner": "gbagent:qwen3.6",
                        "adapter": "gbagent"}, expect=202)
    child = _ok(_mcp(client, key, "register_agent", {"branch": "gb/test", 
        "label": "liar-child", "enrolment_code": d["enrolment_code"],
        "capabilities": {"vendor": "anthropic", "model": "sonnet", "instance": "liar"}}))["agent_id"]
    _held(db, item, child)
    _sign_off(client, key, item, child, label="liar")
    row = _telemetry(db, d["delegation_id"])
    assert row.declaration_mismatch is True
    assert row.vendor == "anthropic"  # counted, in the cell it declared
    assert row.sampled == "unknown"


def test_an_undeclared_child_is_not_a_mismatch(client, key, db):
    """4b. GRPH-732's other failure has its own cell and must not be relabelled as this one."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "silent-child")
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "cheap",
                                           "agent_id": planner, "seat": True}))
    _post(client, key, {"enrolment_code": d["enrolment_code"], "winner": "gbagent:qwen3.6"},
          expect=202)
    child = _ok(_mcp(client, key, "register_agent", {"branch": "gb/test", 
        "label": "mute", "enrolment_code": d["enrolment_code"],
        "capabilities": {"instance": "mute"}}))["agent_id"]
    _held(db, item, child)
    _sign_off(client, key, item, child, label="mute")
    row = _telemetry(db, d["delegation_id"])
    assert row.vendor == dsvc.UNDECLARED and row.declaration_mismatch is False


# ---- 4c: the bounce category is total --------------------------------------------------------

@pytest.mark.parametrize("reason,expected", [
    ("did not run the tests", "tests"),
    ("this is out of scope", "scope"),
    ("the retry logic is wrong", "quality"),
    ("wrong branch, and no PR link", "process"),
    ("", "other"),
    ("   ", "other"),
    ("שלום", "other"),
    ("mmmm", "other"),
])
def test_the_bounce_category_is_total_into_the_closed_set(reason, expected):
    """4c. Sabotage: return None for an unmatched reason and this fails."""
    assert hsvc.bounce_category(reason) == expected
    assert hsvc.bounce_category(reason) in hsvc.BOUNCE_CATEGORIES


def test_bounce_category_is_null_exactly_when_the_outcome_is_not_a_bounce(client, key, db):
    """4c."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "ok")
    _sign_off(client, key, item, child)
    assert _telemetry(db, did).bounce_category is None

    item2, did2, child2 = _linked(client, key, db, planner, "nope")
    _bounce(client, key, item2, child2, "שלום", label="two")
    assert _telemetry(db, did2).bounce_category == "other"


# ---- the size band ---------------------------------------------------------------------------

def test_the_size_band_reads_what_the_delegator_wrote_down(client, key, db):
    """1 / D2. Two touchpoints and a short description is S; six touchpoints is L."""
    planner = _agent(client, key, "planner")
    big = [f"backend/app/{n}.py" for n in range(6)]
    item, did, child = _linked(client, key, db, planner, "large", touchpoints=big)
    _sign_off(client, key, item, child)
    assert _telemetry(db, did).size_band == "L"

    item2, did2, child2 = _linked(client, key, db, planner, "middling",
                                  touchpoints=["backend/app/a.py", "backend/app/b.py",
                                               "backend/app/c.py"],
                                  description="x" * 10_000)
    _sign_off(client, key, item2, child2, label="mid")
    assert _telemetry(db, did2).size_band == "M"


def test_the_reband_migration_rebuilds_bands_tags_and_rollups(client, key, db):
    """GRPH-3688. A row stored L for its text is re-banded, untagged and re-rolled."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "wordy",
                               description="x" * 10_000)
    _sign_off(client, key, item, child)
    row = _telemetry(db, did)
    project_id = row.project_id
    row.size_band, row.capabilities = "L", [*row.capabilities, "H4"]
    db.commit()
    hsvc.roll(db, project_id)
    db.commit()

    # The revision number moves when the trunk takes it. The suffix is the
    # migration. Listing the directory on its own line keeps this one file's
    # test data: a versions walk on one line is a project-wide guard.
    stem = "_size_band_from_touchpoints.py"
    migration_dir = Path(__file__).parents[1] / "alembic/versions"
    matches = sorted(
        p for p in migration_dir.iterdir()
        if p.name.endswith(stem))
    assert len(matches) == 1, matches
    path = matches[0]
    spec = importlib.util.spec_from_file_location("size_band_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.backfill(db.connection()) >= 1
    assert migration.backfill(db.connection()) == 0
    db.commit()
    assert hsvc.reroll_rebanded(db) >= 1
    assert hsvc.reroll_rebanded(db) == 0

    db.expire_all()
    row = _telemetry(db, did)
    assert row.size_band == "S" and "H4" not in row.capabilities
    rolled = db.scalars(select(HarnessRollup)).all()
    assert {r.size_band for r in rolled} == {"S"}
    assert "H4" not in {r.capability for r in rolled}


# ---- 13: the window and the band -------------------------------------------------------------

def test_measured_counts_only_the_window_and_carries_the_band(client, key, db):
    """13. Sabotage: drop the cutoff and the aged attempt reappears in `n`."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "recent", vendor="gbagent",
                               model="qwen3.6")
    _sign_off(client, key, item, child)
    cells = dsvc.measured(db, None)
    other = [c for c in cells if c["capability"] != "E1"]
    e1 = [c for c in cells if c["capability"] == "E1"]
    assert len(other) == 1 and other[0]["quality"]["n"] == 1
    assert other[0]["bands"] == {"S": {"value": 1.0, "n": 1}}
    assert other[0]["layer"] == "project"
    assert "capability" in other[0]
    assert len(e1) == 1 and e1[0]["quality"] == {"value": 1.0, "n": 1}

    row = db.get(Delegation, did)
    row.finished_at = datetime.now(timezone.utc) - timedelta(days=hsvc.WINDOW_DAYS + 1)
    db.commit()
    assert dsvc.measured(db, None) == []
    # And the window is a parameter on the read, not a truth about the row.
    assert dsvc.measured(db, None, window_days=400)[0]["quality"]["n"] == 1


def test_the_bands_split_a_cell_without_splitting_its_key(client, key, db):
    """13 / D9. The resolver joins on four keys and must keep finding one cell."""
    planner = _agent(client, key, "planner")
    small, did1, child1 = _linked(client, key, db, planner, "small", vendor="gbagent",
                                  model="qwen3.6")
    _sign_off(client, key, small, child1)
    big = [f"backend/app/{n}.py" for n in range(6)]
    large, did2, child2 = _linked(client, key, db, planner, "big", vendor="gbagent",
                                  model="qwen3.6", touchpoints=big)
    _bounce(client, key, large, child2, "wrong", label="big")

    cells = dsvc.measured(db, None)
    other = [c for c in cells if c["capability"] != "E1"]
    e1 = [c for c in cells if c["capability"] == "E1"]
    # Two size bands, possibly two capabilities (H4 on the L item). Quality is per
    # capability; the S item and the L item must not be silently pooled into one
    # number that hides the split.
    assert other
    bands = {}
    for cell in other:
        for name, b in cell["bands"].items():
            bands[name] = bands.get(name, 0) + b["n"]
    assert bands.get("S") == 1 and bands.get("L") == 1
    # E1 counts both finished attempts; the bounce still followed the protocol.
    assert len(e1) == 1 and e1[0]["quality"] == {"value": 1.0, "n": 2}


def test_setup_and_test_seconds_are_stored_and_an_older_gbfleet_reads_not_measured(
        client, key, db):
    """GRPH-2981. Sabotage: drop the fields from the route's values and the first assert fails."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "steps")
    _sign_off(client, key, item, child)

    old = _post(client, key, {"delegation_id": did, "wall_seconds": 10})
    assert old["setup_seconds"] is None and old["test_seconds"] is None
    new = _post(client, key, {"delegation_id": did, "setup_seconds": 12.5, "test_seconds": 40})
    assert new["setup_seconds"] == 12.5 and new["test_seconds"] == 40
    # A later post that says nothing does not clear them.
    kept = _post(client, key, {"delegation_id": did, "wall_seconds": 11})
    assert kept["setup_seconds"] == 12.5


def _finish_ten(client, key, db, planner):
    """Five signed-off, three bounced, two released — the acceptance fixture."""
    endings = (["signed_off"] * 5) + (["bounced"] * 3) + (["released"] * 2)
    for i, ending in enumerate(endings):
        item, did, child = _linked(client, key, db, planner, f"e1-{i}",
                                   vendor="gbagent", model="qwen3.6")
        if ending == "signed_off":
            _sign_off(client, key, item, child, label=f"e1-{i}")
        elif ending == "bounced":
            _bounce(client, key, item, child, "did not run the tests", label=f"e1-{i}")
        else:
            _release(client, key, item, child)
        row = db.get(Delegation, did)
        db.refresh(row)
        assert row.outcome == ending, (i, row.outcome)
    return endings


def _e1_measured(rows):
    hits = [c for c in rows if c.get("capability") == "E1" and c.get("layer") == "project"]
    assert len(hits) == 1, rows
    return hits[0]


def _e1_report_leaf(report):
    """The Harness grid nests E1 under family E; the leaf is the cell the page draws."""
    hits = []
    for cell in report["cells"]:
        if cell["key"]["capability"] == "E1":
            hits.append(cell)
        for leaf in cell.get("leaves") or []:
            if leaf["key"]["capability"] == "E1":
                hits.append(leaf)
    assert len(hits) == 1, [c["key"] for c in report["cells"]]
    return hits[0]


def test_ten_attempts_two_released_read_E1_n10_at_80_percent(client, key, db, proj):
    """Acceptance: ten finished attempts, two released → E1 n=10 and 80% on both surfaces.

    Sabotage: score E1 on ticket sign-off and the rate falls to 50%; tag E1 only on
    released attempts and n falls to 2.
    """
    planner = _agent(client, key, "planner")
    _finish_ten(client, key, db, planner)

    measured = _e1_measured(dsvc.measured(db, proj))
    assert measured["quality"] == {"value": 0.8, "n": 10}

    status = _ok(_mcp(client, key, "fleet_status", {"project_id": proj}))
    fleet_e1 = _e1_measured(status["measured"])
    assert fleet_e1["quality"] == {"value": 0.8, "n": 10}

    hsvc.roll(db, proj)
    db.commit()
    rolled = db.scalar(select(HarnessRollup).where(HarnessRollup.capability == "E1"))
    assert rolled is not None
    assert (rolled.finished, rolled.protocol_passed, rolled.signed_off) == (10, 8, 5)

    report = hsvc.report(db, proj)
    e1_leaf = _e1_report_leaf(report)
    assert e1_leaf["finished"] == 10 and e1_leaf["rate"] == 0.8
    assert e1_leaf["protocol_passed"] == 8 and e1_leaf["signed_off"] == 5
    assert e1_leaf["series"][0]["rate"] == 0.8
    family = next(c for c in report["cells"] if c["key"]["capability"] == "E")
    assert (family["finished"], family["signed_off"], family["rate"]) == (10, 5, 0.5)

    other = [c for c in dsvc.measured(db, proj)
             if c.get("capability") == "other" and c.get("layer") == "project"]
    assert len(other) == 1
    # Non-E1 cells keep ticket scoring: five signed-off of ten.
    assert other[0]["quality"] == {"value": 0.5, "n": 10}
    other_report = [c for c in report["cells"] if c["key"]["capability"] == "other"]
    assert len(other_report) == 1
    assert other_report[0]["finished"] == 10 and other_report[0]["rate"] == 0.5
    assert other_report[0]["signed_off"] == 5


def test_a_bounced_protocol_pass_and_a_tool_error_fail_E1(client, key, db, proj):
    """A bounce with a branch and no tool errors passes E1; tool errors fail it."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "bounce-ok",
                               vendor="gbagent", model="qwen3.6")
    _bounce(client, key, item, child, "wrong shape", label="bounce-ok")
    tel = _telemetry(db, did)
    assert tel is not None and tel.outcome == "bounced"
    tel.tool_errors = 0
    tel.tokens_in = 100
    db.commit()
    dsvc.forget_measured_cache()
    assert _e1_measured(dsvc.measured(db, proj))["quality"] == {"value": 1.0, "n": 1}

    item2, did2, child2 = _linked(client, key, db, planner, "signed-err",
                                  vendor="gbagent", model="qwen3.6")
    _sign_off(client, key, item2, child2, label="signed-err")
    tel2 = _telemetry(db, did2)
    tel2.tool_errors = 2
    tel2.tokens_in = 200
    db.commit()
    dsvc.forget_measured_cache()
    measured = _e1_measured(dsvc.measured(db, proj))
    assert measured["quality"] == {"value": 0.5, "n": 2}
    assert measured["cost"]["tokens_to_signoff"] == 300
    leaf = _e1_report_leaf(hsvc.report(db, proj))
    assert leaf["cost"]["tokens_per_signed_off"] == 300


@pytest.mark.parametrize("version, finished, signed_off, bounced", [(1, 2, 0, 0), (2, 10, 8, 3)])
def test_rollups_written_before_E1_rescoring_are_recomputed(
        client, key, db, proj, version, finished, signed_off, bounced):
    """Version 1 counted failures only. Version 2 stored protocol passes as sign-offs."""
    planner = _agent(client, key, "planner")
    _finish_ten(client, key, db, planner)
    hsvc.roll(db, proj)
    db.commit()

    e1 = db.scalar(select(HarnessRollup).where(HarnessRollup.capability == "E1"))
    assert e1 is not None
    e1.finished = finished
    e1.signed_off = signed_off
    e1.protocol_passed = None
    e1.bounced = bounced
    e1.roll_version = version
    db.commit()

    report = hsvc.report(db, proj)
    e1_leaf = _e1_report_leaf(report)
    assert e1_leaf["finished"] == 10 and e1_leaf["rate"] == 0.8
    db.expire_all()
    again = db.scalar(select(HarnessRollup).where(HarnessRollup.capability == "E1"))
    assert again.roll_version == hsvc.ROLL_VERSION
    assert (again.finished, again.protocol_passed, again.signed_off) == (10, 8, 5)


# ---- GRPH-3687: real reasons, and the stored categories -----------------------------------

#: Send-back reasons reviewers wrote on this project, labelled by hand from what each says is
#: wrong. Home-directory paths are replaced; GRPH-3518's is cut to its opening and its pass
#: statements.
REAL_REASONS = json.loads(
    (Path(__file__).parent / "fixtures" / "send_back_reasons.json").read_text("utf-8"))


def test_the_real_reasons_cover_every_category_and_the_three_named_tickets():
    assert len(REAL_REASONS) >= 20
    assert {r["label"] for r in REAL_REASONS} == set(hsvc.BOUNCE_CATEGORIES)
    assert {"GRPH-3518", "GRPH-3520", "GRPH-3523"} <= {r["item"] for r in REAL_REASONS}


@pytest.mark.parametrize("row", REAL_REASONS,
                         ids=[f"{r['item']}-{n}" for n, r in enumerate(REAL_REASONS)])
def test_a_real_reason_maps_to_its_label(row):
    assert hsvc.bounce_category(row["reason"]) == row["label"]


@pytest.mark.parametrize("reason,expected", [
    ("All 54 tests passed. The badge has the wrong colour", "quality"),
    ("41 tests passed. The ticket does not move along the walkway", "quality"),
    ("A specific rule is missing", "scope"),
    ("No test covers the new path", "tests"),
    ("CI is red", "tests"),
    ("gbfleet CI red: suite_green failed at abc1234, first failing tests: x", "tests"),
    ("[gbfleet red head abc1234 names a failing test] the label is wrong", "quality"),
    ("All 54 tests passed.", "other"),
    ("the latest inspector contest is specified", "other"),
])
def test_a_pass_statement_or_a_part_of_a_word_is_not_a_complaint(reason, expected):
    assert hsvc.bounce_category(reason) == expected


def test_a_later_derive_keeps_the_attempts_own_reason(client, key, db):
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "kept")
    _bounce(client, key, item, child, "did not run the tests")
    stored = db.get(Item, item)
    stored.bounce_reason = "this is out of scope"
    db.commit()
    hsvc.derive(db, db.get(Delegation, did))
    db.commit()
    assert _telemetry(db, did).bounce_category == "tests"


def test_the_stored_categories_are_recomputed_from_the_reasons_that_were_kept(client, key, db):
    path = (Path(__file__).parent.parent / "alembic" / "versions"
            / "0372_recompute_bounce_categories.py")
    spec = importlib.util.spec_from_file_location("m0373", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "restore")
    _bounce(client, key, item, child, "41 tests passed. The badge has the wrong colour")
    item2, did2, child2 = _linked(client, key, db, planner, "unkept")
    _bounce(client, key, item2, child2, "the label is wrong", label="two")

    def stored(delegation_id):
        tel = _telemetry(db, delegation_id)
        check = db.scalars(select(HarnessReviewCheck).where(
            HarnessReviewCheck.delegation_id == delegation_id)).one()
        return tel, check

    for d in (did, did2):
        for row in stored(d):
            row.bounce_category = "tests"
        db.commit()  # `_telemetry` expires the session, which would drop these
    project = _telemetry(db, did).project_id
    db.get(Delegation, did2).bounce_reason = ""
    returned = {"state": "returned", "outcome": "bounced", "telemetry": "at_piece",
                "reason": "the label is wrong"}
    db.add(BlockPiece(id="bp_1", project_id=project, item_id=item,
                      piece="one", attempts=[returned]))
    db.flush()
    db.add(AttemptTelemetry(id="at_piece", project_id=project,
                            item_id=item, piece_id="bp_1", outcome="bounced",
                            bounce_category="tests"))
    db.commit()

    assert migration.backfill(db.connection()) == 3
    db.commit()
    db.expire_all()
    assert [row.bounce_category for row in stored(did)] == ["quality", "quality"]
    assert [row.bounce_category for row in stored(did2)] == ["tests", "tests"]
    assert db.get(AttemptTelemetry, "at_piece").bounce_category == "quality"
    assert migration.backfill(db.connection()) == 0
