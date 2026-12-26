"""GRPH-2447 (P125 Warm rework, part 1): the ledger half of resuming a builder's session.

The drain decides resume-or-fresh; these pin what it decides ON. The resume count is kept
per item on its attempt records, so a drain restart does not reset it, and the adapter's own
"context is full" signal is stored with the session. Both are read back on the item's brief
as `session.resumes` and `session.context_full`. The drain's half is pinned in
`fleet/tests/test_warm_rework.py`.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import AttemptTelemetry, Item
from app.services import harness as harness_svc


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


def _item(client, key, title) -> str:
    return _ok(_mcp(client, key, "create_item", {
        "title": title, "status": "next", "touchpoints": [f"backend/app/{title}.py"]}))["id"]


def _attempt(client, key, db, planner, item, label, *, resumes: str | None = None,
             session: str | None = "s-1", context_full: bool | None = None) -> str:
    """One whole attempt as the drain runs it: delegate, the launch post (naming the session
    it resumes, if any), the child registers, it is bounced, and the exit post lands.
    Returns the seat's row id."""
    db.expire_all()
    db.get(Item, item).bounce_pinned_until = None  # the earlier author went away
    db.commit()
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "frontier",
                                           "agent_id": planner, "seat": True}))
    launch = {"enrolment_code": d["enrolment_code"], "adapter": "claude"}
    if resumes is not None:
        launch["resumed_session"] = resumes
    seat = _post(client, key, launch)["enrolment_id"]
    child = _ok(_mcp(client, key, "register_agent", {
        "branch": "gb/test", "label": label, "enrolment_code": d["enrolment_code"],
        "capabilities": {"vendor": "anthropic", "model": "opus", "instance": label}}))["agent_id"]
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    rev = _agent(client, key, f"rev-{label}", capabilities={"instance": f"rev-{label}"})
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": rev, "reason": "tests fail"}))
    exit_post = {"enrolment_id": seat, "adapter": "claude"}
    if session is not None:
        exit_post |= {"session_id": session, "last_turn_at": "2026-12-13T10:15:00Z"}
    if context_full is not None:
        exit_post["context_full"] = context_full
    _post(client, key, exit_post)
    return seat


def _session(client, key, item):
    return _ok(_mcp(client, key, "get_item_details", {"id": item}))["brief"]["session"]


def test_the_resume_count_is_kept_on_the_items_attempt_records(client, key, db):
    """Part 6. Each launch that resumes a session says so on its attempt record, and the
    brief counts them — from the ledger, so a drain that restarted reads the same number.
    Sabotage: drop `resumed_session` from `record_launch`'s merge and the count stays 0."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "count")

    _attempt(client, key, db, planner, item, "first")
    assert _session(client, key, item)["resumes"] == 0, "a fresh first build resumed nothing"

    seat = _attempt(client, key, db, planner, item, "second", resumes="s-1")
    assert _session(client, key, item)["resumes"] == 1
    db.expire_all()
    row = db.scalar(select(AttemptTelemetry).where(AttemptTelemetry.enrolment_id == seat))
    assert (row.item_id, row.resumed_session, row.session_id) == (item, "s-1", "s-1")

    _attempt(client, key, db, planner, item, "third", resumes="s-1")
    session = _session(client, key, item)
    assert session["resumes"] == 2 and session["session_id"] == "s-1"
    assert harness_svc.resume_count(db, item) == 2


def test_the_count_is_per_item_not_per_session(client, key, db):
    """After two resumes the drain starts a fresh child, which reports a NEW session. That
    session does not earn the item two more resumes, and another item's count is its own."""
    planner = _agent(client, key, "planner")
    item, other = _item(client, key, "capped"), _item(client, key, "other")
    _attempt(client, key, db, planner, item, "a")
    _attempt(client, key, db, planner, item, "b", resumes="s-1")
    _attempt(client, key, db, planner, item, "c", resumes="s-1")
    _attempt(client, key, db, planner, item, "d", session="s-2")  # the fresh child

    session = _session(client, key, item)
    assert (session["session_id"], session["resumes"]) == ("s-2", 2)
    _attempt(client, key, db, planner, other, "e")
    assert _session(client, key, other)["resumes"] == 0


def test_an_item_with_no_recorded_session_has_nothing_to_resume_and_counts_zero(
        client, key, db):
    """Every item in flight when this ships: no session, so a fresh start, count zero."""
    item = _item(client, key, "cold")
    assert _session(client, key, item) is None
    assert harness_svc.resume_count(db, item) == 0


def test_the_adapters_context_full_signal_is_stored_with_the_session(client, key, db):
    """Part 8. The supervisor posts what the adapter's module read; the brief hands it back,
    and a later post without it does not clear it (D3's merge rule)."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "full")
    seat = _attempt(client, key, db, planner, item, "first")
    assert _session(client, key, item)["context_full"] is False

    echoed = _post(client, key, {"enrolment_id": seat, "context_full": True})
    assert echoed["context_full"] is True
    assert _session(client, key, item)["context_full"] is True
    _post(client, key, {"enrolment_id": seat, "branch_published": True})
    assert _session(client, key, item)["context_full"] is True


def test_a_launch_post_echoes_the_session_it_resumed(client, key, db):
    planner = _agent(client, key, "planner")
    item = _item(client, key, "echo")
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "frontier",
                                           "agent_id": planner, "seat": True}))
    fresh = _post(client, key, {"enrolment_code": d["enrolment_code"], "adapter": "claude"})
    assert fresh["resumed_session"] is None and fresh["context_full"] is None
    again = _post(client, key, {"enrolment_code": d["enrolment_code"], "adapter": "claude",
                                "resumed_session": "  s-9  "})
    assert again["resumed_session"] == "s-9"
    r = client.post("/api/fleet/attempts", headers={"X-API-Key": key},
                    json={"enrolment_code": d["enrolment_code"], "resumed_session": "x" * 129})
    assert r.status_code == 422


def test_the_host_that_ran_the_session_is_read_back_with_it(client, key, db):
    """GRPH-3101. An adapter keeps a session on the machine that ran it, so the brief names
    that machine. A post from an older `gbfleet` names none, which reads back as None.
    Sabotage: drop `session_host` from the exit values and the second read stays None."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "session_host")
    seat = _attempt(client, key, db, planner, item, "first")
    assert _session(client, key, item)["host"] is None

    echoed = _post(client, key, {"enrolment_id": seat, "session_host": "  ab12cd34ab12cd34 "})
    assert echoed["session_host"] == "ab12cd34ab12cd34"
    assert _session(client, key, item)["host"] == "ab12cd34ab12cd34"
    _post(client, key, {"enrolment_id": seat, "session_host": "x" * 65}, expect=(422,))
