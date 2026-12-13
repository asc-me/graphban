"""GRPH-2449 (P125 Warm rework, part 4): the drain records the adapter's session.

The session id and the time of the child's last turn go on the item's attempt record in the
ledger, and the item's brief reads them back as `session`. Nothing is held in the drain's
memory, so a drain restarted between the bounce and the resume finds the exact session.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import AttemptTelemetry, Item


def _mcp(client, key, name, args=None):
    r = client.post("/api/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args or {}}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Warm"}, headers=auth).json()["id"]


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
    return _ok(_mcp(client, key, "register_agent",
                    {"branch": "gb/test", "label": label, **kw}))["agent_id"]


def _post(client, key, body, expect=(200, 202)):
    r = client.post("/api/fleet/attempts", json=body, headers={"X-API-Key": key})
    assert r.status_code in expect, r.text
    return r.json()


def _launch(client, key, planner, item, label) -> tuple[str, str]:
    """Delegate on a seat, post the launch, register the child. Returns (seat row id, child)."""
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "frontier",
                                           "agent_id": planner, "seat": True}))
    launched = _post(client, key, {"enrolment_code": d["enrolment_code"],
                                   "adapter": "claude", "winner": "anthropic:opus"})
    child = _ok(_mcp(client, key, "register_agent", {
        "branch": "gb/test", "label": label, "enrolment_code": d["enrolment_code"],
        "capabilities": {"vendor": "anthropic", "model": "opus", "instance": label}}))["agent_id"]
    return launched["enrolment_id"], child


def _bounce(client, key, item, child, label):
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    rev = _agent(client, key, f"rev-{label}", capabilities={"instance": f"rev-{label}"})
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": rev, "reason": "tests fail"}))


def _brief_session(client, key, item):
    return _ok(_mcp(client, key, "get_item_details", {"id": item}))["brief"]["session"]


def test_a_restarted_drain_resumes_the_exact_session_from_the_ledger(client, key, db):
    """The acceptance, as a test. The exit post carries the session; the bounce lands; then
    the drain "restarts" — nothing survives but the server — and reads the brief.
    Sabotage: drop `session_id` from the route's `record_exit` values and `session` is None."""
    planner = _agent(client, key, "planner")
    item = _ok(_mcp(client, key, "create_item", {
        "title": "warm", "status": "next", "touchpoints": ["backend/app/x.py"]}))["id"]
    seat, child = _launch(client, key, planner, item, "builder")
    _bounce(client, key, item, child, "one")
    echoed = _post(client, key, {"enrolment_id": seat, "adapter": "claude",
                                 "session_id": "9ddf10e6-8616-4b43-bc6e-31cc7b78401a",
                                 "last_turn_at": "2026-12-13T10:15:00Z"})
    assert echoed["session_id"] == "9ddf10e6-8616-4b43-bc6e-31cc7b78401a"

    # Stored on the item's attempt record — the ledger, not the drain.
    db.expire_all()
    row = db.scalar(select(AttemptTelemetry).where(AttemptTelemetry.enrolment_id == seat))
    assert row.item_id == item
    assert row.session_id == "9ddf10e6-8616-4b43-bc6e-31cc7b78401a"
    assert row.last_turn_at is not None

    session = _brief_session(client, key, item)
    assert session["session_id"] == "9ddf10e6-8616-4b43-bc6e-31cc7b78401a"
    assert session["adapter"] == "claude"
    assert session["last_turn_at"].startswith("2026-12-13T10:15:00")


def test_a_later_attempt_without_a_session_never_resumes_the_abandoned_one(client, key, db):
    """Part 10: once a fresh child has started, the older session is abandoned. Sabotage:
    filter the read to rows WITH a session and the abandoned one is handed back."""
    planner = _agent(client, key, "planner")
    item = _ok(_mcp(client, key, "create_item", {
        "title": "fresh", "status": "next", "touchpoints": ["backend/app/y.py"]}))["id"]
    seat, child = _launch(client, key, planner, item, "first")
    _bounce(client, key, item, child, "first")
    _post(client, key, {"enrolment_id": seat, "session_id": "old-session",
                        "last_turn_at": "2026-12-13T10:00:00Z"})
    assert _brief_session(client, key, item)["session_id"] == "old-session"

    # The bounce pin has lapsed (the author went away); a fresh child takes the item.
    db.expire_all()
    db.get(Item, item).bounce_pinned_until = None
    db.commit()
    _launch(client, key, planner, item, "second")
    assert _brief_session(client, key, item) is None


def test_an_item_with_no_recorded_session_starts_fresh(client, key, db):
    """Part 6: every item in flight when this ships has no session id."""
    item = _ok(_mcp(client, key, "create_item", {
        "title": "cold", "status": "next", "touchpoints": ["backend/app/z.py"]}))["id"]
    assert _brief_session(client, key, item) is None


def test_a_null_session_on_a_repost_does_not_clear_the_recorded_one(client, key, db):
    """D3's merge rule applies: a repost without the session keeps it."""
    planner = _agent(client, key, "planner")
    item = _ok(_mcp(client, key, "create_item", {
        "title": "repost", "status": "next", "touchpoints": ["backend/app/w.py"]}))["id"]
    seat, _child = _launch(client, key, planner, item, "repost")
    _post(client, key, {"enrolment_id": seat, "session_id": "kept"})
    _post(client, key, {"enrolment_id": seat, "branch_published": True})
    assert _brief_session(client, key, item)["session_id"] == "kept"
