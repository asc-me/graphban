"""PRD-35 PR 1 — delegation as a ledger fact: the brief, the record, the requested tier.

Each test names the acceptance criterion it pins (§7) and, where it matters, the sabotage
run against it. Rows are read through a session opened after the request so the app's own
commit is what is being inspected.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Agent, AgentCall, Delegation, Item
from app.services import delegation as dsvc
from app.services import fleet as fleet_svc
from app.services import items as items_svc

ROUTERS = Path(__file__).resolve().parents[1] / "app" / "routers"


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


def _err(res) -> dict:
    assert res.get("isError"), res
    return res["structuredContent"]["error"]


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Delegation"}, headers=auth).json()["id"]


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


def _item(client, key, title="delegate me", touchpoints=None, status="next", **kw) -> str:
    # Typed: a task with no type is refused in `next` (GRPH-3485).
    return _ok(_mcp(client, key, "create_item", {
        "title": title, "status": status, "touchpoints": touchpoints or ["backend/app/x.py"],
        "kind": "feature", **kw}))["id"]


def _details(client, key, item_id) -> dict:
    return _ok(_mcp(client, key, "get_item_details", {"id": item_id}))


def _delegate(client, key, item_id, who, lane="backend", tier="cheap", **kw):
    return _mcp(client, key, "delegate", {"id": item_id, "lane": lane, "tier": tier,
                                          "agent_id": who, **kw})


def _rows(db, item_key=None) -> list[Delegation]:
    db.expire_all()
    stmt = select(Delegation).order_by(Delegation.created_at, Delegation.id)
    return db.scalars(stmt).all()


def _stored(db, item_key) -> Item:
    from app.services import keys

    db.expire_all()
    return db.get(Item, keys.resolve_item(db, item_key) or item_key)


# ---- 1–3, 26, 27: the brief ---------------------------------------------------------------

def test_a_fresh_item_briefs_cheap_with_basis_none(client, key):
    """1. Sabotage: drop `basis` from `tier_for` — this fails on the key, not the value."""
    item = _item(client, key)
    brief = _details(client, key, item)["brief"]
    assert brief["tier"] == {"value": "cheap", "basis": "none"}
    assert brief["previous"] is None and brief["attempts"] == []


def test_a_high_fidelity_frontend_item_briefs_frontier_with_basis_fidelity(client, key):
    """GRPH-2913. A first-attempt fidelity-high item in the frontend lane is not suggested
    cheap, and the basis names the rule. Low fidelity, or high fidelity in the backend lane,
    keeps the default.
    Sabotage: return `suggested` unchanged in `fidelity_floor` — the first assert fails."""
    web = ["web/src/features/live/LiveView.tsx"]
    hi = _item(client, key, touchpoints=web, fidelity="high")
    assert _details(client, key, hi)["brief"]["tier"] == {"value": "frontier",
                                                         "basis": "fidelity"}
    lo = _item(client, key, touchpoints=web, fidelity="low")
    assert _details(client, key, lo)["brief"]["tier"] == {"value": "cheap", "basis": "none"}
    back = _item(client, key, fidelity="high")
    assert _details(client, key, back)["brief"]["tier"] == {"value": "cheap", "basis": "none"}


def test_the_fidelity_floor_raises_only_the_default(client, key, db):
    """GRPH-2913. The floor is for the default suggestion alone. A high-fidelity frontend
    item whose last attempt was asked cheap and lost its lease is suggested cheap again,
    basis `previous`: somebody asked for that tier, and the brief says so rather than
    reporting `fidelity`. A decider's cheap keeps its basis too.
    Sabotage: drop `suggested.get("basis") == "none"` from `fidelity_floor` — both read
    frontier / fidelity."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, touchpoints=["web/src/features/live/LiveView.tsx"],
                 fidelity="high")
    assert _details(client, key, item)["brief"]["tier"]["basis"] == "fidelity"
    _ok(_delegate(client, key, item, planner, lane="frontend", tier="cheap"))
    child = _child(client, key, planner, model="haiku", tier="cheap")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))
    brief = _details(client, key, item)["brief"]
    assert brief["lane"]["value"] == "frontend"
    assert brief["tier"] == {"value": "cheap", "basis": "previous"}

    decided = {"value": "cheap", "basis": "decider"}
    assert dsvc.fidelity_floor(decided, "frontend", _stored(db, item)) == decided


def test_lane_is_decided_by_touchpoints_and_names_them(client, key):
    """2."""
    web = _item(client, key, touchpoints=["web/src/features/live/LiveView.tsx"])
    lane = _details(client, key, web)["brief"]["lane"]
    assert lane["value"] == "frontend"
    assert lane["basis"] == ["web/src/features/live/LiveView.tsx"]

    mixed = _item(client, key, touchpoints=["web/src/lib/api.ts", "backend/app/routers/live.py"])
    lane = _details(client, key, mixed)["brief"]["lane"]
    assert lane["value"] == "mixed"
    assert set(lane["basis"]) == {"web/src/lib/api.ts", "backend/app/routers/live.py"}

    assert _details(client, key, _item(client, key))["brief"]["lane"]["value"] == "backend"


def test_the_text_carries_every_field_it_is_derived_from(client, key):
    """3. Sabotage: drop the touchpoint line from `_text` — this fails."""
    item = _item(client, key, touchpoints=["backend/app/mcp_server.py", "docs/mcp.md"])
    _ok(_mcp(client, key, "add_memory", {"text": "lesson one about the dispatcher",
                                          "scope": "item", "item_id": item}))
    brief = _details(client, key, item)["brief"]
    assert brief["checklist"] == "mcp_tool"
    assert len(brief["lessons"]) == 1
    text = brief["text"]
    assert item in text
    for tp in brief["touchpoints"]:
        assert tp in text
    assert "mcp_tool" in text
    assert brief["lessons"][0]["id"] in text


def test_the_text_carries_no_suggestion(client, key):
    """26 / D16. Sabotage: append the tier suggestion to the text — this fails."""
    item = _item(client, key, touchpoints=["web/src/a.tsx"])
    text = _details(client, key, item)["brief"]["text"]
    # The task class ("frontend") is a field of its own and may appear; the LANE and TIER
    # suggestions may not, in any spelling.
    for banned in ("lane", "tier", "Suggest", "cheap", "frontier"):
        assert banned.lower() not in text.lower(), banned


def test_a_bounced_brief_says_the_prior_branch_is_own_work(client, key, db):
    """GRPH-1031. Sabotage: drop the standing line from `_text` — the child is
    never told, and the planner note is ignored the same way the reported waves
    ignored it."""
    item_key = _item(client, key)
    stored = _stored(db, item_key)
    stored.branch = "gb/round-1"
    stored.bounce_reason = "one test failed"
    db.commit()

    text = _details(client, key, item_key)["brief"]["text"]
    assert "gb/round-1" in text
    assert "own prior work" in text
    assert "Do not refuse to merge it" in text
    assert "do not rebuild from the base" in text


def test_a_bounced_brief_names_the_earlier_branch_when_the_new_one_is_empty(client, key, db):
    """GRPH-2959. The receipts are the ones the supervisor route composes, in the order a
    rework that was cut from the base leaves them. Sabotage: have `_standing` skip
    `cut_without_work` and the empty branch is called the item's own prior work."""
    from app.services import fleet as fleet_svc

    head, base = "0e7c71bb2b2e722155aa9a67f5af4bebdb3127fc", "9" * 40
    facts = dict(url=None, reason=None)

    def note(kind, branch, **kw):
        return fleet_svc._observation_receipt(
            kind, branch=branch, **{"base": None, "commit": None, **facts, **kw})

    item_key = _item(client, key)
    stored = _stored(db, item_key)
    stored.branch, stored.bounce_reason = "gb/line-16", "CI red"
    stored.evidence = [
        note("cut_from", "gb/line-14", base=base),
        note("build_outcome", "gb/line-14", commit=head, outcome="committed"),
        note("cut_from", "gb/line-16", base=base),
    ]
    db.commit()
    text = _details(client, key, item_key)["brief"]["text"]
    assert "`gb/line-16` was cut from the base and holds none of this item's work" in text
    assert f"own prior work after a bounce is `gb/line-14` at {head}" in text
    assert "`gb/line-16` is this item's own prior work" not in text

    # The new branch gets a commit: it is the prior work from then on.
    stored.evidence = [*stored.evidence,
                       note("build_outcome", "gb/line-16", commit="a" * 40, outcome="committed")]
    db.commit()
    text = _details(client, key, item_key)["brief"]["text"]
    assert "`gb/line-16` is this item's own prior work" in text

    # A bounce that asked for the fresh cut is not sent back to what it dropped.
    stored.evidence, stored.bounce_reason = stored.evidence[:3], "start over"
    db.commit()
    text = _details(client, key, item_key)["brief"]["text"]
    assert "to start over" in text and "gb/line-14" not in text


def test_the_brief_caps_summary_and_lessons(client, key):
    """27 / D17."""
    long_first = "x" * 700 + "\n\nsecond paragraph must not appear"
    item = _item(client, key, description=long_first)
    for i in range(6):
        _ok(_mcp(client, key, "add_memory", {"text": f"lesson number {i}",
                                              "scope": "item", "item_id": item}))
    brief = _details(client, key, item)["brief"]
    assert len(brief["summary"]) == dsvc.SUMMARY_MAX
    assert "second paragraph" not in brief["summary"]
    assert "second paragraph" not in brief["text"]
    assert len(brief["lessons"]) == dsvc.LESSONS_MAX
    shown = {l["text"] for l in brief["lessons"]}
    missing = {f"lesson number {i}" for i in range(6)} - shown
    assert len(missing) == 1
    assert next(iter(missing)) not in brief["text"]


# ---- 4–6, 24, 25: the write ---------------------------------------------------------------

def test_delegate_requires_tier_and_lane(client, key):
    """4 / D5: no default, because a default is the server choosing."""
    item = _item(client, key)
    me = _agent(client, key, "planner")
    assert _err(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "agent_id": me}))["code"] == "validation"
    assert _err(_mcp(client, key, "delegate", {"id": item, "tier": "cheap", "agent_id": me}))["code"] == "validation"


def test_delegate_refuses_a_blocked_item_and_names_the_blocker(client, key):
    """5a."""
    item = _item(client, key)
    _ok(_mcp(client, key, "update_item", {"id": item, "blocker": "waiting on the schema decision"}))
    me = _agent(client, key, "planner")
    e = _err(_delegate(client, key, item, me))
    assert e["code"] == "conflict" and "waiting on the schema" in e["message"]


def test_delegate_refuses_status_blocked_even_without_a_blocker(client, key, db):
    """GRPH-1032. A supervisor asking for a `blocked` item still hears no."""
    item = _item(client, key)
    stored = _stored(db, item)
    stored.status = "blocked"
    stored.blocker = ""
    db.commit()
    me = _agent(client, key, "planner")
    e = _err(_delegate(client, key, item, me))
    assert e["code"] == "conflict" and "blocked" in e["message"].lower()


def test_delegate_refuses_when_another_delegation_is_open(client, key):
    """5b / 25b: refused with the open one's id and age."""
    item = _item(client, key)
    a = _agent(client, key, "planner-a")
    b = _agent(client, key, "planner-b")
    first = _ok(_delegate(client, key, item, a))
    e = _err(_delegate(client, key, item, b))
    assert e["code"] == "conflict"
    assert first["delegation_id"] in e["message"]
    assert "age_seconds=" in e["message"]


def test_delegate_refuses_the_holder(client, key):
    """6."""
    item = _item(client, key)
    me = _agent(client, key, "worker")
    assert _ok(_mcp(client, key, "claim_next", {"agent_id": me}))["item"]["id"] == item
    e = _err(_delegate(client, key, item, me))
    assert e["code"] == "conflict" and "you hold" in e["message"]


def test_delegate_needs_a_registered_caller(client, key):
    item = _item(client, key)
    e = _err(_mcp(client, key, "delegate", {"id": item, "lane": "backend", "tier": "cheap"}))
    assert e["code"] == "validation" and "register" in e["message"]


def test_the_owner_withdraws_by_redelegating(client, key, db):
    """25a / D14."""
    item = _item(client, key)
    me = _agent(client, key, "planner")
    first = _ok(_delegate(client, key, item, me))
    assert first["withdrew"] is None
    second = _ok(_delegate(client, key, item, me, tier="frontier"))
    assert second["withdrew"] == first["delegation_id"]
    assert second["delegation_id"] != first["delegation_id"]
    rows = {r.id: r for r in _rows(db)}
    assert rows[first["delegation_id"]].closed_reason == "withdrawn"
    assert dsvc.state(rows[first["delegation_id"]]) == "closed"
    assert dsvc.state(rows[second["delegation_id"]]) == "open"


def test_withdraw_closes_the_open_delegation_and_opens_nothing(client, key, db):
    """GRPH-1753. A spawn that never started has nothing to replace the row with.

    Re-delegating would close this row and open another, which is the orphan the next
    planner is refused for. `withdraw: true` closes and stops. Sabotage: ignore the
    flag in the delegate handler and this leaves an open row.
    """
    item = _item(client, key)
    me = _agent(client, key, "planner")
    other = _agent(client, key, "planner-2")
    first = _ok(_delegate(client, key, item, me))
    closed = _ok(_delegate(client, key, item, me, withdraw=True))
    assert closed["withdrew"] == first["delegation_id"]
    assert closed["delegation_id"] == first["delegation_id"]
    assert closed["state"] == "closed"
    assert closed["enrolment_code"] is None
    from app import mcp_server
    bad = _violates(closed, mcp_server._OUTPUT_SCHEMAS["delegate"])
    assert bad == [], bad
    rows = _rows(db)
    assert rows and all(r.closed_reason == "withdrawn" for r in rows)
    assert all(dsvc.state(r) == "closed" for r in rows)
    nxt = _ok(_delegate(client, key, item, other))
    assert nxt["delegation_id"] != first["delegation_id"]
    assert dsvc.state(_rows(db)[-1]) == "open"


def test_withdraw_by_someone_else_is_refused(client, key, db):
    """Another agent's open row is still refused. Withdraw does not close it."""
    item = _item(client, key)
    me = _agent(client, key, "planner")
    other = _agent(client, key, "planner-2")
    first = _ok(_delegate(client, key, item, me))
    err = _err(_delegate(client, key, item, other, withdraw=True))
    assert err["code"] == "conflict"
    assert "already has an open delegation" in err["message"]
    assert first["delegation_id"] in err["message"]
    assert any(dsvc.state(r) == "open" for r in _rows(db))


def _violates(payload: dict, schema: dict) -> list[str]:
    """Declared-vs-actual JSON types for the keys a schema names. Hand-rolled rather than
    pulling in `jsonschema`: this asks one narrow question, and the first version of this
    test used `importorskip` and silently skipped on every machine without that package —
    a regression test that does not run is worse than none.
    """
    kinds = {"string": str, "boolean": bool, "integer": int, "number": (int, float),
             "object": dict, "array": list, "null": type(None)}
    bad = []
    for key, spec in (schema.get("properties") or {}).items():
        if key not in payload:
            continue
        declared = spec.get("type")
        allowed = [declared] if isinstance(declared, str) else list(declared or [])
        if not allowed:
            continue
        types = tuple(t for name in allowed for t in
                      (kinds[name] if isinstance(kinds[name], tuple) else (kinds[name],)))
        value = payload[key]
        # bool is an int subclass; keep "boolean" and "integer" from covering for each other
        ok = isinstance(value, types) and not (
            isinstance(value, bool) and "boolean" not in allowed)
        if not ok:
            bad.append(f"{key}: declared {allowed}, got {type(value).__name__} ({value!r})")
    return bad


def test_the_declared_output_schema_accepts_the_reply_the_server_actually_sends(client, key):
    """A first delegation returns `withdrew: null`, and one without a seat returns
    `enrolment_code: null`. Both were declared `{"type": "string"}`, so a client that
    validates structuredContent — the MCP SDKs do — refused every first delegation with
    "data/withdrew must be string" while the delegation itself had already committed.
    Seats minted that way are unreachable: the code is returned once, in the reply the
    client threw away.

    The schema ratchet could not catch this: `schema_probe` asks whether a declared key was
    ever emitted, and `withdrew` IS emitted — as null. Nothing compared the value to the
    declared type, which is what this does.
    """
    from app import mcp_server

    schema = mcp_server._OUTPUT_SCHEMAS["delegate"]
    item = _item(client, key)
    me = _agent(client, key, "planner")

    first = _ok(_delegate(client, key, item, me))

    assert first["withdrew"] is None, "a first delegation withdraws nothing"
    assert first["enrolment_code"] is None, "no seat was requested"
    assert _violates(first, schema) == []

    # The second fills both slots with strings, so the fix must be a widening, not a swap.
    second = _ok(_delegate(client, key, item, me, seat=True))
    assert isinstance(second["withdrew"], str) and isinstance(second["enrolment_code"], str)
    assert _violates(second, schema) == []


def test_the_type_check_itself_fails_on_a_null_in_a_string_slot():
    """The control. Without it the assertions above are satisfied by a `_violates` that
    always returns [] — which is precisely the shape of the bug being fixed."""
    schema = {"properties": {"withdrew": {"type": "string"}}}

    assert _violates({"withdrew": None}, schema), "a null in a string slot must be caught"
    assert _violates({"withdrew": "dlg_1"}, schema) == []
    assert _violates({}, schema) == [], "an absent key is the ratchet's business, not this"
    assert _violates({"withdrew": None}, {"properties": {"withdrew": _NULLABLE_OUT}}) == []


_NULLABLE_OUT = {"type": ["string", "null"]}


# ---- 7–10: the link ------------------------------------------------------------------------

def _child(client, key, parent, label="child", **caps) -> str:
    return _agent(client, key, label, parent_agent_id=parent, capabilities=caps)


def test_a_declared_child_links_and_a_stranger_supersedes(client, key, db):
    """7 / D7."""
    planner = _agent(client, key, "planner")
    # the child
    item = _item(client, key, "one")
    d = _ok(_delegate(client, key, item, planner))
    child = _child(client, key, planner, model="haiku", tier="cheap")
    assert items_svc.claim_item(db, item, child) is not None
    row = db.get(Delegation, d["delegation_id"]); db.refresh(row)
    assert row.agent_id == child and row.linked_by == "parent"
    assert dsvc.state(row) == "claimed"

    # a stranger
    item2 = _item(client, key, "two")
    d2 = _ok(_delegate(client, key, item2, planner))
    stranger = _agent(client, key, "stranger")
    assert items_svc.claim_item(db, item2, stranger) is not None
    row2 = db.get(Delegation, d2["delegation_id"]); db.refresh(row2)
    assert row2.agent_id is None
    assert row2.closed_reason == "superseded" and row2.closed_by == stranger
    assert dsvc.state(row2) == "closed"

    # the delegator itself — exactly the failure the record exists to show
    item3 = _item(client, key, "three")
    d3 = _ok(_delegate(client, key, item3, planner))
    assert items_svc.claim_item(db, item3, planner) is not None
    row3 = db.get(Delegation, d3["delegation_id"]); db.refresh(row3)
    assert row3.closed_reason == "superseded" and row3.closed_by == planner


def test_a_child_on_a_seat_the_delegator_minted_links_by_seat(client, key, proj, db):
    """7 / D7: a SPAWNED process must not declare a parent (that field feeds review
    independence), so its lineage is the seat. Sabotage: drop the seat branch of
    `lineage` — this fails."""
    planner = _agent(client, key, "planner")
    item = _item(client, key)
    d = _ok(_delegate(client, key, item, planner))
    _, code = fleet_svc.issue_enrolment(db, project_id=proj, role="worker", minted_by=planner)
    child = _agent(client, key, "seat-child", enrolment_code=code)
    assert db.get(Agent, child).parent_agent_id is None
    assert items_svc.claim_item(db, item, child) is not None
    row = db.get(Delegation, d["delegation_id"]); db.refresh(row)
    assert row.agent_id == child and row.linked_by == "seat"


@pytest.mark.parametrize("path", ["claim_next", "claim_item", "claim_cluster", "next_cluster"])
def test_every_claim_path_links(client, key, proj, db, path):
    """8. One write point (`_try_claim`), four doors. Sabotage: skip `on_claim` for one door
    by claiming through a raw UPDATE — the door under test then fails."""
    planner = _agent(client, key, "planner")
    item = _item(client, key)
    d = _ok(_delegate(client, key, item, planner))
    child = _child(client, key, planner)
    if path == "claim_next":
        assert _ok(_mcp(client, key, "claim_next", {"agent_id": child}))["item"]["id"] == item
    elif path == "claim_item":
        assert items_svc.claim_item(db, item, child) is not None
    elif path == "claim_cluster":
        got = fleet_svc.claim_cluster(db, agent_id=child, project_id=proj)
        assert got["claimed"], got
    else:
        from app.services import clustering
        assert clustering.next_cluster(db, child, project_id=proj)
    row = db.get(Delegation, d["delegation_id"]); db.refresh(row)
    assert row.agent_id == child, path


def test_declared_model_and_tier_are_copied_and_undeclared_is_a_word(client, key, db):
    """9 / D8."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "declared")
    d = _ok(_delegate(client, key, item, planner))
    child = _child(client, key, planner, model="qwen3.6:35b", tier="cheap")
    items_svc.claim_item(db, item, child)
    row = dsvc.row_dict(db.get(Delegation, d["delegation_id"]))
    assert row["declared_model"] == "qwen3.6:35b" and row["declared_tier"] == "cheap"
    assert row["mismatch"] is False

    item2 = _item(client, key, "undeclared")
    d2 = _ok(_delegate(client, key, item2, planner))
    bare = _child(client, key, planner, label="bare")
    items_svc.claim_item(db, item2, bare)
    row2 = dsvc.row_dict(db.get(Delegation, d2["delegation_id"]))
    assert row2["declared_tier"] == "undeclared" and row2["declared_model"] is None
    assert row2["mismatch"] is False, "undeclared is neither a match nor a mismatch"


def test_a_mismatch_is_a_row_not_a_refusal(client, key, db):
    """10 / D8."""
    planner = _agent(client, key, "planner")
    item = _item(client, key)
    d = _ok(_delegate(client, key, item, planner, tier="cheap"))
    child = _child(client, key, planner, model="opus-5", tier="frontier")
    assert items_svc.claim_item(db, item, child) is not None
    row = dsvc.row_dict(db.get(Delegation, d["delegation_id"]))
    assert row["requested_tier"] == "cheap" and row["declared_tier"] == "frontier"
    assert row["mismatch"] is True and row["state"] == "claimed"


# ---- 11, 28: the clock --------------------------------------------------------------------

def test_open_becomes_expired_when_the_clock_moves(client, key, db):
    """11 / D9."""
    planner = _agent(client, key, "planner")
    item = _item(client, key)
    d = _ok(_delegate(client, key, item, planner))
    row = db.get(Delegation, d["delegation_id"])
    created = row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at
    assert dsvc.state(row, now=created + timedelta(seconds=1)) == "open"
    assert dsvc.state(row, now=created + timedelta(seconds=row.lease_seconds + 1)) == "expired"


def test_the_lease_is_copied_at_write(client, key, db, monkeypatch):
    """28 / D18. Sabotage: read `DEFAULT_LEASE_SECONDS` in `state` — this fails."""
    planner = _agent(client, key, "planner")
    item = _item(client, key)
    d = _ok(_delegate(client, key, item, planner))
    row = db.get(Delegation, d["delegation_id"])
    assert row.lease_seconds == items_svc.DEFAULT_LEASE_SECONDS
    monkeypatch.setattr(items_svc, "DEFAULT_LEASE_SECONDS", 5)
    created = row.created_at.replace(tzinfo=timezone.utc) if row.created_at.tzinfo is None else row.created_at
    assert dsvc.state(row, now=created + timedelta(seconds=60)) == "open"


def test_an_expired_delegation_can_be_followed_by_another_delegator(client, key, db):
    planner = _agent(client, key, "planner-a")
    other = _agent(client, key, "planner-b")
    item = _item(client, key)
    d = _ok(_delegate(client, key, item, planner))
    row = db.get(Delegation, d["delegation_id"])
    row.created_at = datetime.now(timezone.utc) - timedelta(seconds=row.lease_seconds + 5)
    db.commit()
    second = _ok(_delegate(client, key, item, other))
    assert second["withdrew"] is None
    db.refresh(row)
    assert dsvc.state(row) == "expired", "the spawn that never came stays on the record"


# ---- 12–14, 24: outcomes and re-delegation --------------------------------------------------

def _linked(client, key, db, planner, title="work", **caps):
    item = _item(client, key, title)
    d = _ok(_delegate(client, key, item, planner))
    child = _child(client, key, planner, label=f"child-{title}", instance=title, **caps)
    assert items_svc.claim_item(db, item, child) is not None
    return item, d["delegation_id"], child


def test_sign_off_finishes_the_attempt(client, key, db):
    """12a."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner)
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, "reviewer", capabilities={"instance": "rev"})
    _ok(_mcp(client, key, "sign_off", {"id": item, "agent_id": reviewer,
                                        "evidence": [{"kind": "note", "detail": "read it"}]}))
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome == "signed_off" and dsvc.state(row) == "finished"


def test_bounce_release_and_block_finish_the_attempt(client, key, db):
    """12b–d. Sabotage: remove the hook from one transition — that case fails."""
    planner = _agent(client, key, "planner")

    item, did, child = _linked(client, key, db, planner, "bounced")
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, "reviewer", capabilities={"instance": "rev"})
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "reason": "tests missing"}))
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome == "bounced"

    item, did, child = _linked(client, key, db, planner, "released")
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome == "released"

    item, did, child = _linked(client, key, db, planner, "blocked")
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "blocked", "agent_id": child,
                                           "blocker": "needs a decision on the approach"}))
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome == "blocked"


def test_a_lost_lease_reads_released_when_someone_else_takes_the_item(client, key, db):
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner)
    stored = _stored(db, item)
    stored.claimed_at = datetime.now(timezone.utc) - timedelta(seconds=items_svc.DEFAULT_LEASE_SECONDS + 5)
    db.commit()
    stranger = _agent(client, key, "stranger")
    assert items_svc.claim_item(db, item, stranger) is not None
    row = db.get(Delegation, did); db.refresh(row)
    assert row.outcome == "released" and row.agent_id == child


def _bounced(client, key, db, planner, title="bounce-me", **caps):
    item, did, child = _linked(client, key, db, planner, title, **caps)
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, f"reviewer-{title}", capabilities={"instance": f"rev-{title}"})
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "reason": "flaky test"}))
    return item, did, child


def test_a_pin_refuses_a_stranger_and_admits_the_parent(client, key, db):
    """24 / D15."""
    planner = _agent(client, key, "planner")
    item, did, child = _bounced(client, key, db, planner)
    other = _agent(client, key, "other-planner")
    e = _err(_delegate(client, key, item, other))
    assert e["code"] == "conflict" and "pinned_until=" in e["message"]
    assert _ok(_delegate(client, key, item, planner, tier="frontier"))["state"] == "open"


def test_a_seat_is_not_offered_an_item_pinned_to_a_live_author(client, key, db):
    """GRPH-1332, clause 1. The author is the delegator's own child, so lineage admits a plain
    re-delegation; a SEAT is minted new and could never hold the pin. It is refused with a
    wait naming the pin and when the reservation ends, and no delegation row is written."""
    planner = _agent(client, key, "planner")
    item, did, child = _bounced(client, key, db, planner)
    stored = _stored(db, item)
    e = _err(_delegate(client, key, item, planner, seat=True))
    assert e["code"] == "conflict"
    assert f"pinned_to={child}" in e["message"]
    assert "pinned_until=" in e["message"] and "reserved_until=" in e["message"]
    stamp = e["message"].split("reserved_until=", 1)[1].split(")", 1)[0].split(";", 1)[0].strip()
    reserved = datetime.fromisoformat(stamp)
    pinned = stored.bounce_pinned_until
    pinned = pinned if pinned.tzinfo else pinned.replace(tzinfo=timezone.utc)
    # The earlier of the pin's expiry and the author going offline.
    assert reserved <= pinned
    assert reserved > datetime.now(timezone.utc)
    assert not any(r.item_id == stored.id and r.id != did for r in _rows(db))


def test_a_pinned_item_is_handed_to_a_seat_once_its_author_is_offline(client, key, db):
    """GRPH-1332, clause 2. The same bounce, with the author offline: the pin no longer
    reserves anything, so the seat is minted and the item handed out."""
    planner = _agent(client, key, "planner")
    item, did, child = _bounced(client, key, db, planner, title="offline-author")
    assert _err(_delegate(client, key, item, planner, seat=True))["code"] == "conflict"
    author = db.get(Agent, child)
    author.last_seen_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.commit()
    out = _ok(_delegate(client, key, item, planner, seat=True))
    assert out["enrolment_code"]


def test_a_pinned_item_is_handed_to_a_seat_once_the_pin_lapses(client, key, db):
    """GRPH-1332. The author still online, but the pin's clock has run out: handed out."""
    planner = _agent(client, key, "planner")
    item, did, child = _bounced(client, key, db, planner, title="lapsed-pin")
    stored = _stored(db, item)
    stored.bounce_pinned_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    out = _ok(_delegate(client, key, item, planner, seat=True))
    assert out["enrolment_code"]


def test_redelegation_after_a_bounce_carries_the_history(client, key, db):
    """13 / D10."""
    planner = _agent(client, key, "planner")
    item, did, child = _bounced(client, key, db, planner, model="haiku", tier="cheap")
    brief = _details(client, key, item)["brief"]
    assert brief["tier"] == {"value": "frontier", "basis": "bounced"}
    assert brief["previous"]["requested_tier"] == "cheap"
    assert brief["previous"]["declared_model"] == "haiku"
    assert brief["previous"]["outcome"] == "bounced"
    assert brief["previous"]["bounce_reason"] == "flaky test"
    assert brief["pinned"]["to"] == child
    assert "flaky test" in brief["text"]

    # two more attempts, the second by the parent's next child
    second = _ok(_delegate(client, key, item, planner, tier="frontier"))
    stored = _stored(db, item)
    stored.bounce_pinned_until = None; stored.bounce_pinned_to = None
    db.commit()
    child2 = _child(client, key, planner, label="child-2", model="opus-5", tier="frontier")
    assert items_svc.claim_item(db, item, child2) is not None
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child2}))
    third = _ok(_delegate(client, key, item, planner, tier="cheap"))
    brief = _details(client, key, item)["brief"]
    assert [a["requested_tier"] for a in brief["attempts"]] == ["cheap", "frontier"]
    assert [a["outcome"] for a in brief["attempts"]] == ["bounced", "released"]
    assert brief["previous"]["declared_model"] == "opus-5"
    # GRPH-2786: the last attempt was a FRONTIER one that lost its lease, so the
    # next suggestion stays frontier, basis `previous`.
    assert brief["tier"] == {"value": "frontier", "basis": "previous"}


def test_the_suggestion_is_not_a_default(client, key, db):
    """14 / D5."""
    planner = _agent(client, key, "planner")
    item, did, child = _bounced(client, key, db, planner)
    assert _details(client, key, item)["brief"]["tier"]["value"] == "frontier"
    d = _ok(_delegate(client, key, item, planner, tier="cheap"))
    assert db.get(Delegation, d["delegation_id"]).requested_tier == "cheap"


# ---- 15 (payload), 17, 18, 20: surfaces and guards -------------------------------------------

def test_the_live_payload_carries_delegations_per_delegator(client, key, auth, proj, db):
    """15, payload half / D11, D19. Sabotage: key the board by item instead of delegator —
    planner-b's row leaks into planner-a's and this fails."""
    a = _agent(client, key, "planner-a")
    b = _agent(client, key, "planner-b")
    idle = _agent(client, key, "idle")
    i1 = _item(client, key, "one"); i2 = _item(client, key, "two"); i3 = _item(client, key, "three")
    _ok(_delegate(client, key, i1, a)); _ok(_delegate(client, key, i2, a))
    _ok(_delegate(client, key, i3, b))
    child = _child(client, key, a, model="haiku", tier="cheap")
    items_svc.claim_item(db, i1, child)

    board = client.get(f"/api/live?project_id={proj}", headers=auth).json()
    agents = {ag["id"]: ag for g in board["users"] for ag in g["agents"]}
    assert agents[idle]["delegations"] is None
    da = agents[a]["delegations"]
    assert da["open"] == 1 and da["claimed"] == 1
    assert da["oldest_open_seconds"] is not None
    assert {r["item"] for r in da["rows"]} == {i1, i2}
    assert agents[b]["delegations"]["open"] == 1
    assert {r["item"] for r in agents[b]["delegations"]["rows"]} == {i3}
    claimed = next(r for r in da["rows"] if r["state"] == "claimed")
    assert claimed["declared_model"] == "haiku" and claimed["agent_id"] == child


def test_the_delegate_call_is_a_feed_row_targeting_the_item(client, key, db):
    """17."""
    planner = _agent(client, key, "planner")
    item = _item(client, key)
    _ok(_delegate(client, key, item, planner))
    db.expire_all()
    rows = db.scalars(select(AgentCall).where(AgentCall.tool == "delegate")).all()
    assert len(rows) == 1
    assert rows[0].target == item and rows[0].agent_id == planner and rows[0].ok is True


def test_routers_do_not_touch_the_delegation_model():
    """18 / A12 extended."""
    for name in ("live.py", "fleet.py"):
        assert "Delegation" not in (ROUTERS / name).read_text(encoding="utf-8"), name


def test_delegate_is_tiered_out_of_a_core_manifest_and_still_dispatches(client, auth, proj):
    """20 / D3."""
    core_key = client.post("/api/api-keys", json={"name": "core-only", "project_id": proj,
                                                  "tool_tiers": []}, headers=auth).json()["plaintext"]
    listed = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                         headers={"X-API-Key": core_key}).json()["result"]["tools"]
    assert "delegate" not in {t["name"] for t in listed}
    me = _agent(client, core_key, "planner")
    item = _item(client, core_key)
    assert _ok(_delegate(client, core_key, item, me))["state"] == "open"

    fleet_key = client.post("/api/api-keys", json={"name": "fleet", "project_id": proj,
                                                   "tool_tiers": ["fleet"]}, headers=auth).json()["plaintext"]
    listed = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                         headers={"X-API-Key": fleet_key}).json()["result"]["tools"]
    assert "delegate" in {t["name"] for t in listed}


def test_the_board_query_is_bounded(client, key, proj, db):
    """19 / D19: everything open plus the last ten closed, per delegator."""
    planner = _agent(client, key, "planner")
    for i in range(13):
        item = _item(client, key, f"w{i}")
        d = _ok(_delegate(client, key, item, planner))
        stranger = _agent(client, key, f"s{i}")
        items_svc.claim_item(db, item, stranger)  # each one superseded
    open_item = _item(client, key, "still open")
    _ok(_delegate(client, key, open_item, planner))
    board = dsvc.for_board(db, proj)[planner]
    assert board["closed"] == 13 and board["open"] == 1
    assert len(board["rows"]) == 1 + dsvc.BOARD_CLOSED_MAX


# ---- GRPH-933: a bounce that names the tier the work needs --------------------------------

def test_a_needs_tier_bounce_is_unpinned_and_briefs_that_tier(client, key, db):
    """GRPH-933. A cheap builder bounced because it cannot produce the sabotage receipt: the
    bounce names `needs_tier=frontier`, the cheap author is NOT pinned (it cannot fix it), the
    brief says frontier with basis `needs_tier`, and a seat is minted at once.
    Sabotage: drop `needs` from `tier_for` — the basis reads `bounced` and this fails."""
    planner = _agent(client, key, "planner")
    item, did, child = _linked(client, key, db, planner, "needs-tier", model="qwen", tier="cheap")
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, "reviewer-nt", capabilities={"instance": "rev-nt"})
    out = _ok(_mcp(client, key, "bounce", {
        "id": item, "agent_id": reviewer, "needs_tier": "frontier",
        "reason": "effort 13 needs a sabotage receipt the cheap tier cannot produce"}))
    assert out["status"] == "next"
    stored = _stored(db, item)
    assert stored.bounce_pinned_to is None and stored.bounce_pinned_until is None
    assert stored.bounce_reason.startswith("needs_tier=frontier: effort 13")
    assert fleet_svc.bounce_needs_tier(stored) == "frontier"
    brief = _details(client, key, item)["brief"]
    assert brief["tier"] == {"value": "frontier", "basis": "needs_tier"}
    assert brief["pinned"] is None
    assert _ok(_delegate(client, key, item, planner, tier="frontier", seat=True))["enrolment_code"]


def test_a_plain_bounce_names_no_tier_and_an_unknown_tier_is_refused(client, key, db):
    """GRPH-933. Without `needs_tier` nothing changes (pinned, no marker); a tier outside
    TIERS is a validation error and leaves the item in review."""
    planner = _agent(client, key, "planner")
    item, did, child = _bounced(client, key, db, planner, title="plain-tier")
    stored = _stored(db, item)
    assert fleet_svc.bounce_needs_tier(stored) is None and stored.bounce_pinned_to == child

    item, did, child = _linked(client, key, db, planner, "bad-tier")
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, "reviewer-bt", capabilities={"instance": "rev-bt"})
    e = _err(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer,
                                          "reason": "x", "needs_tier": "galaxy"}))
    assert "needs_tier" in e["message"]
    assert _stored(db, item).status == "review"


def test_needs_tier_is_advertised_to_the_fleet_tier_only():
    """GRPH-933. `needs_tier` rides `_FLEET_ONLY_ARGS`: the core manifest every key pays for
    has no headroom (test_tool_tiers), and only the fleet's brief and `gbfleet until` read it.
    The dispatcher accepts it from any caller (test above), advertised or not."""
    from app import mcp_server

    def bounce_props(tools):
        return next(t for t in tools if t["name"] == "bounce")["inputSchema"]["properties"]

    assert "needs_tier" not in bounce_props(mcp_server.TOOLS)
    fleet = bounce_props(mcp_server._with_fleet_args(mcp_server.TOOLS))
    assert fleet["needs_tier"]["enum"] == list(dsvc.TIERS)


# ---- GRPH-P118: the S tier ------------------------------------------------------------------

def test_the_tier_vocabulary_is_ordered_cheap_frontier_s():
    assert dsvc.TIERS == ("cheap", "frontier", "s")
    assert fleet_svc.tier_is_below("frontier", "s") and not fleet_svc.tier_is_below("s", "frontier")


def test_the_delegate_tool_advertises_s():
    from app import mcp_server

    tool = next(t for t in mcp_server.TOOLS if t["name"] == "delegate")
    assert tool["inputSchema"]["properties"]["tier"]["enum"] == ["cheap", "frontier", "s"]


def test_an_s_delegation_with_no_failed_frontier_attempt_reads_planner(client, key, db):
    """Delegated at `s` and read back: the row, the brief's attempt and the basis."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "hard from the start")
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    row = db.get(Delegation, d["delegation_id"])
    assert row.requested_tier == "s"
    assert row.tier_basis == "planner" and row.tier_head is None
    child = _child(client, key, planner, label="child-s", instance="s", model="fable", tier="s")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))
    brief = _details(client, key, item)["brief"]
    assert brief["previous"]["requested_tier"] == "s"
    assert brief["previous"]["declared_tier"] == "s"


def test_an_s_delegation_after_a_failed_frontier_attempt_reads_escalation(client, key, db):
    planner = _agent(client, key, "planner")
    item = _item(client, key, "frontier bounced")
    _ok(_delegate(client, key, item, planner, tier="frontier"))
    child = _child(client, key, planner, label="child-f", instance="f", model="opus",
                   tier="frontier")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, "reviewer-f", capabilities={"instance": "rev-f"})
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer,
                                      "reason": "frontier work missed the case"}))
    _clear_pin(db, item)
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    assert db.get(Delegation, d["delegation_id"]).tier_basis == "escalation"
    # A withdraw-and-redelegate taught nothing: the failure behind it still escalates.
    d2 = _ok(_delegate(client, key, item, planner, tier="s"))
    assert db.get(Delegation, d2["delegation_id"]).tier_basis == "escalation"


def test_an_s_delegation_after_a_released_frontier_attempt_reads_planner(client, key, db):
    """GRPH-2786. A lost lease is not a work failure, so asking for S is a planner choice."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "frontier released")
    _ok(_delegate(client, key, item, planner, tier="frontier"))
    child = _child(client, key, planner, label="child-fr", instance="fr", model="opus",
                   tier="frontier")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))
    assert _details(client, key, item)["brief"]["tier"] == {
        "value": "frontier", "basis": "previous"}
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    assert db.get(Delegation, d["delegation_id"]).tier_basis == "planner"


def test_a_failed_cheap_attempt_does_not_make_s_an_escalation(client, key, db):
    planner = _agent(client, key, "planner")
    item, _did, _child_id = _bounced(client, key, db, planner, "cheap-bounced")
    stored = _stored(db, item)
    stored.bounce_pinned_until = None; stored.bounce_pinned_to = None
    db.commit()
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    assert db.get(Delegation, d["delegation_id"]).tier_basis == "planner"


def test_an_s_first_delegation_never_records_decider_or_holdout(client, key, db, monkeypatch):
    """Even when the scorer would have routed the item, S is never the decider's call."""
    monkeypatch.setattr(dsvc, "_decider_tier",
                        lambda _db, _item: {"value": "frontier", "basis": "decider",
                                            "probability": 0.1, "head": "h1"})
    planner = _agent(client, key, "planner")
    item = _item(client, key, "scored")
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    row = db.get(Delegation, d["delegation_id"])
    assert row.tier_basis in dsvc.S_BASES and row.tier_basis not in ("decider", "holdout")
    assert row.tier_head is None


def test_the_tier_map_serves_an_s_cell(db, proj, monkeypatch):
    from app.services import fleet_matrix

    s_row = {"harness": "claude", "model": "fable", "vendor": "anthropic", "lane": "any",
             "tier": "s", "status": "unverified", "cost_class": "frontier", "local": False}
    monkeypatch.setattr(fleet_matrix, "ROWS", fleet_matrix.ROWS + (s_row,))
    cells = {(c["harness"], c["tier"]): c for c in fleet_matrix.payload(db, proj)["cells"]}
    assert cells[("claude", "s")]["effective_model"] == "fable"
    fleet_matrix.set_overrides(db, proj, [{"harness": "claude", "tier": "s", "model": "fable"}])
    cells = {(c["harness"], c["tier"]): c for c in fleet_matrix.payload(db, proj)["cells"]}
    assert cells[("claude", "s")]["overridden"] is True


# ---- GRPH-2339: routing to S ----------------------------------------------------------------

@pytest.mark.parametrize("outcome", ["bounced", "blocked"])
def test_a_failed_frontier_attempt_escalates_to_s_and_a_cheap_one_to_frontier(outcome):
    """Escalation. Sabotage: drop the `ESCALATES_TO_S` branch from `tier_for` — the frontier
    case reads `frontier` and this fails."""
    frontier = Delegation(requested_tier="frontier", outcome=outcome)
    assert dsvc.tier_for(frontier) == {"value": "s", "basis": "escalation"}
    cheap = Delegation(requested_tier="cheap", outcome=outcome)
    assert dsvc.tier_for(cheap) == {"value": "frontier", "basis": outcome}


@pytest.mark.parametrize("tier", ["cheap", "frontier", "s"])
def test_a_released_attempt_suggests_the_same_tier(tier):
    """GRPH-2786. A lost lease is not a work failure.

    Sabotage: restore `released` to the escalating outcomes in `tier_for`. This
    fails: cheap reads frontier, frontier and s read s / escalation.
    """
    assert dsvc.tier_for(Delegation(requested_tier=tier, outcome="released")) == {
        "value": tier, "basis": "previous"}


@pytest.mark.parametrize("reason_class", [
    "ci_red", "conflict", "no_pr", "no_commits",
])
def test_a_delivery_bounce_suggests_the_same_tier(reason_class):
    """GRPH-2786. Keyed on `failure_class`, not on the bounce prose.

    Each class stores `delivery`. The reason text is deliberately unrelated so a
    prose match cannot pass this test.
    """
    row = Delegation(requested_tier="frontier", outcome="bounced",
                     failure_class="delivery",
                     bounce_reason=f"stored-class-{reason_class}")
    assert dsvc.tier_for(row) == {"value": "frontier", "basis": "previous"}
    cheap = Delegation(requested_tier="cheap", outcome="bounced",
                       failure_class="delivery")
    assert dsvc.tier_for(cheap) == {"value": "cheap", "basis": "previous"}


def test_a_reviewer_bounce_and_a_work_block_still_escalate():
    """GRPH-2786. Work failures still escalate; a missing class is not delivery."""
    assert dsvc.tier_for(Delegation(requested_tier="frontier", outcome="bounced",
                                    failure_class="work")) == {
        "value": "s", "basis": "escalation"}
    assert dsvc.tier_for(Delegation(requested_tier="cheap", outcome="bounced")) == {
        "value": "frontier", "basis": "bounced"}
    assert dsvc.tier_for(Delegation(requested_tier="frontier", outcome="blocked")) == {
        "value": "s", "basis": "escalation"}
    assert dsvc.tier_for(Delegation(requested_tier="cheap", outcome="blocked")) == {
        "value": "frontier", "basis": "blocked"}


def test_a_stale_base_block_does_not_escalate_the_next_tier(client, key, db):
    """GRPH-2778. The child blocked because the drain's slot was cut before the
    dependency merged. That attempt is not a failure: the next tier stays the one
    that was asked, basis `previous`, not `s` / `escalation`.

    Sabotage: record this block as `blocked` in `update_item` (drop the
    `stale_base_block` branch). The brief then reads `s` / `escalation` and this fails.
    """
    planner = _agent(client, key, "planner")
    item = _item(client, key, "stale cut")
    _ok(_delegate(client, key, item, planner, tier="frontier"))
    child = _child(client, key, planner, label="child-stale", instance="stale",
                   model="opus", tier="frontier")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {
        "id": item, "agent_id": child, "status": "blocked",
        "blocker": "needs a person/supervisor to re-cut this item's branch from current main",
    }))
    row = [r for r in _rows(db) if r.item_id == _stored(db, item).id][-1]
    assert row.outcome == dsvc.STALE_BASE_OUTCOME
    assert dsvc.tier_for(row) == {"value": "frontier", "basis": "previous"}
    assert _details(client, key, item)["brief"]["tier"] == {
        "value": "frontier", "basis": "previous"}
    # A real block still escalates. The stale-base wording is the whole difference.
    assert dsvc.tier_for(Delegation(requested_tier="frontier", outcome="blocked")) == {
        "value": "s", "basis": "escalation"}


# ---- GRPH-3288: a dependency-only block is not a failed attempt ----------------------------

def _dep_item(client, key, db, title, *, dep_done_before=False):
    """An item with a `dependency` link to a second item. `dep_done_before` marks the
    dependency done well BEFORE any attempt ends. Returns (item, dep)."""
    dep = _item(client, key, f"{title} dep")
    if dep_done_before:
        d = _stored(db, dep)
        d.status = "done"
        d.done_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        db.commit()
    item = _item(client, key, title)
    _ok(_mcp(client, key, "link_items", {"a": item, "b": dep, "type": "dependency"}))
    return item, dep


def _blocked_attempt(client, key, db, planner, item, *, tier, n, wrote_commit=False,
                     commit_sha=None, blocker="blocked: needs a person to decide the approach"):
    """Delegate at `tier`, claim with a declared child, and end the attempt `blocked`.

    The fleet records the cut before the block. `wrote_commit` makes that cut note say
    the branch already holds commits. `commit_sha` reports a later attempt's commit on
    the same branch in the blocking update itself. Returns the finished delegation row."""
    from app.services import fleet as fleet_svc

    prior = _stored(db, item)
    prior_branch = (prior.branch or "").strip()
    prior_evidence = list(prior.evidence or [])
    _ok(_delegate(client, key, item, planner, tier=tier))
    child = _child(client, key, planner, label=f"child-{item}-{n}",
                   instance=f"{item}-{n}", model="opus", tier=tier)
    assert items_svc.claim_item(db, item, child) is not None
    stored = _stored(db, item)
    evidence = []
    if commit_sha:
        # The claim stamps the new child's own branch. Put the item back on the branch
        # the earlier attempt left, and record this attempt's commit on it.
        branch = prior_branch or f"gb/dep-{stored.id[:8]}"
        stored.branch = branch
        stored.evidence = prior_evidence
        evidence.append({
            "kind": "note",
            "detail": f"gbfleet: committed {commit_sha} on `{branch}` by {child}",
        })
    else:
        branch = f"gb/dep-{stored.id[:8]}"
        stored.branch = branch
        stored.evidence = [fleet_svc._observation_receipt(
            "cut_from", branch=branch, base="9" * 40, url=None, commit=None,
            reason=("a1b2c3d" if wrote_commit else None))]
    db.commit()
    _ok(_mcp(client, key, "update_item", {
        "id": item, "agent_id": child, "status": "blocked",
        "blocker": blocker, "evidence": evidence}))
    return [r for r in _rows(db) if r.item_id == _stored(db, item).id][-1]


@pytest.mark.parametrize("tier", ["cheap", "frontier"])
def test_a_dependency_only_block_keeps_the_tier(client, key, db, tier):
    """GRPH-3288. A block that wrote no commit while a dependency was still open is not a
    work failure: the next tier is the one last asked, basis `previous`, not an escalation.

    Sabotage: in `on_outcome`, always store `failure_class=work` on a block (skip
    `_dependency_only_block`). The cheap case reads `frontier` / `blocked` and the
    frontier case `s` / `escalation`, and this fails. Dropping `db`/`item` at the
    `tier_for` call does not: the class is already on the row.
    """
    planner = _agent(client, key, "planner")
    item, _dep = _dep_item(client, key, db, f"dep-block-{tier}")
    row = _blocked_attempt(client, key, db, planner, item, tier=tier, n=1)
    assert row.outcome == "blocked" and row.failure_class == dsvc.FAILURE_DEPENDENCY
    stored = _stored(db, item)
    assert dsvc.tier_for(row, db=db, item=stored) == {"value": tier, "basis": "previous"}
    assert _details(client, key, item)["brief"]["tier"] == {"value": tier, "basis": "previous"}


def test_a_dependency_named_in_the_blocker_keeps_the_tier(client, key, db):
    """The blocking update creates the only dependency link. Closing the attempt before
    recording that link would escalate the tier despite the empty cut."""
    planner = _agent(client, key, "planner")
    dep = _item(client, key, "unmerged prerequisite")
    item = _item(client, key, "needs the prerequisite")
    row = _blocked_attempt(client, key, db, planner, item, tier="cheap", n=1,
                           blocker=f"needs {dep} to merge")
    assert items_svc.unfinished_dependency_ids(db, _stored(db, item)) == [_stored(db, dep).id]
    assert row.failure_class == dsvc.FAILURE_DEPENDENCY
    assert _details(client, key, item)["brief"]["tier"] == {"value": "cheap", "basis": "previous"}


def test_a_dependency_only_block_keeps_the_tier_when_the_dependency_merges_later(client, key, db):
    """GRPH-3288. The incident: the dependency merged minutes after the child blocked. Its
    `done_at` falls after the attempt's `finished_at`. The exemption was stored while the
    dependency was open (`failure_class=dependency`), so the tier stays `previous`.

    Sabotage: in `on_outcome`, always store `failure_class=work` (skip
    `_dependency_only_block`). The dependency is done now, nothing on the row says
    otherwise, and the brief escalates.
    """
    planner = _agent(client, key, "planner")
    item, dep = _dep_item(client, key, db, "dep-merges-later")
    row = _blocked_attempt(client, key, db, planner, item, tier="frontier", n=1)
    dep_stored = _stored(db, dep)
    dep_stored.status = "done"
    db.commit()
    row.finished_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.commit()
    assert dep_stored.done_at > row.finished_at
    stored = _stored(db, item)
    assert dsvc.tier_for(row, db=db, item=stored) == {"value": "frontier", "basis": "previous"}
    assert _details(client, key, item)["brief"]["tier"] == {
        "value": "frontier", "basis": "previous"}


@pytest.mark.parametrize("tier,expected", [
    ("cheap", {"value": "frontier", "basis": "blocked"}),
    ("frontier", {"value": "s", "basis": "escalation"}),
])
def test_a_work_block_with_an_already_done_dependency_still_escalates(client, key, db, tier,
                                                                      expected):
    """GRPH-3288. The exemption is for a dependency that was OPEN at the attempt's end. A
    dependency already done when the child blocked does not exempt the block: it still
    escalates as a work failure.

    Sabotage: treat any dependency link (done or not) as exempting in `_dependency_only_block`.
    The block reads `previous` and this fails.
    """
    planner = _agent(client, key, "planner")
    item, _dep = _dep_item(client, key, db, f"work-block-{tier}", dep_done_before=True)
    row = _blocked_attempt(client, key, db, planner, item, tier=tier, n=1)
    stored = _stored(db, item)
    assert dsvc.tier_for(row, db=db, item=stored) == expected
    assert _details(client, key, item)["brief"]["tier"] == expected


def test_a_block_that_wrote_commits_still_escalates_even_with_an_open_dependency(client, key, db):
    """GRPH-3288. "Wrote no commit" is a condition: a child that committed and then blocked
    on the work failed on the work, even with an open dependency. The cut note says the
    branch holds commits beyond the base, so `cut_without_work` is false.

    Sabotage: drop the `cut_without_work` condition from `_dependency_only_block`. The block
    reads `previous` and this fails.
    """
    planner = _agent(client, key, "planner")
    item, _dep = _dep_item(client, key, db, "committed-block")
    row = _blocked_attempt(client, key, db, planner, item, tier="frontier", n=1,
                           wrote_commit=True)
    stored = _stored(db, item)
    assert dsvc.tier_for(row, db=db, item=stored) == {"value": "s", "basis": "escalation"}
    assert _details(client, key, item)["brief"]["tier"] == {"value": "s", "basis": "escalation"}


def test_a_dependency_only_block_spends_no_s_attempt(client, key, db):
    """GRPH-3288. The cap counts S attempts that failed on the work. Two dependency-only
    blocks at S spend nothing: the next S delegation is not refused and no cap wait is filed.

    Sabotage: `_unsigned_s_attempts` counts every finished non-signed-off S row instead of
    calling `_work_failure`. Both blocks count, the third S delegation is refused with
    `s_attempt_cap=2`, and this fails. Dropping `db`/`item` on that call does not: the
    class is already on the row.
    """
    planner = _agent(client, key, "planner")
    item, _dep = _dep_item(client, key, db, "s-dep-block")
    for n in (1, 2):
        row = _blocked_attempt(client, key, db, planner, item, tier="s", n=n)
        assert row.outcome == "blocked"
        stored = _stored(db, item)
        stored.status, stored.blocker = "next", ""
        stored.claimed_by, stored.assignee = None, ""
        db.commit()
    assert dsvc._unsigned_s_attempts(db, _stored(db, item)) == []
    _ok(_delegate(client, key, item, planner, tier="s"))
    stored = _stored(db, item)
    assert stored.status != "blocked" and dsvc._s_cap_waits(db, stored) == []


def test_a_dependency_only_s_block_stays_uncounted_after_a_later_attempt_commits(
        client, key, db):
    """GRPH-3288 bounce. Acceptance 3 breaks if the empty-branch check re-reads the item's
    current evidence. Attempt 1 ends as a dependency-only S block and spends nothing.
    Attempt 2, the normal retry, commits on that same branch and then blocks. The commit
    note makes `cut_without_work` false for the item as it stands now. Attempt 1 was
    classified when it ended, so it is still not counted; only attempt 2 is. One real
    work failure does not hit the cap of two.

    Sabotage: `_work_failure` treats every `blocked` row as a work failure (ignore
    `failure_class`). `_unsigned_s_attempts` returns both rows, the next S delegation is
    refused, and this fails. Skipping `_dependency_only_block` in `on_outcome` does the
    same, because the class is never stored.
    """
    planner = _agent(client, key, "planner")
    item, _dep = _dep_item(client, key, db, "s-dep-then-commit")
    row1 = _blocked_attempt(client, key, db, planner, item, tier="s", n=1)
    assert row1.outcome == "blocked" and row1.failure_class == dsvc.FAILURE_DEPENDENCY
    stored = _stored(db, item)
    assert dsvc._unsigned_s_attempts(db, stored) == []
    stored.status, stored.blocker = "next", ""
    stored.claimed_by, stored.assignee = None, ""
    db.commit()
    row2 = _blocked_attempt(
        client, key, db, planner, item, tier="s", n=2, commit_sha="a" * 40)
    assert row2.id != row1.id
    assert row2.outcome == "blocked" and row2.failure_class == dsvc.FAILURE_WORK
    stored = _stored(db, item)
    # The later note is the one the bounce named, on the same branch.
    committed = f"gbfleet: committed {'a' * 40} on `{stored.branch}`"
    assert any(
        isinstance(e, dict) and committed in str(e.get("detail") or "")
        for e in (stored.evidence or []))
    assert items_svc.cut_without_work(stored.evidence, stored.branch) is False
    counted = dsvc._unsigned_s_attempts(db, stored)
    assert [r.id for r in counted] == [row2.id]
    assert dsvc.tier_for(row1, db=db, item=stored) == {"value": "s", "basis": "previous"}
    assert dsvc.tier_for(row2, db=db, item=stored) == {"value": "s", "basis": "escalation"}
    stored.status, stored.blocker = "next", ""
    stored.claimed_by, stored.assignee = None, ""
    db.commit()
    _ok(_delegate(client, key, item, planner, tier="s"))
    stored = _stored(db, item)
    assert stored.status != "blocked" and dsvc._s_cap_waits(db, stored) == []


def test_a_push_hold_does_not_end_the_attempt_as_a_failure(client, key, db):
    """GRPH-2824. The drain blocks a finished item because its token may not push a branch
    that changes a workflow file. That is not a failed build: no outcome is recorded and the
    next tier does not escalate.

    Sabotage: call `on_outcome` for a push hold in `update_item`. The row reads `blocked`
    and the brief `s` / `escalation`.
    """
    planner = _agent(client, key, "planner")
    item = _item(client, key, "edits a workflow")
    _ok(_delegate(client, key, item, planner, tier="frontier"))
    child = _child(client, key, planner, label="child-push", instance="push",
                   model="opus", tier="frontier")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": child, "status": "review"}))
    got = _ok(_mcp(client, key, "update_item", {
        "id": item, "agent_id": planner, "status": "blocked",
        "blocker": "needs a person: the token has no `workflow` scope [gbfleet push hold]",
    }))
    assert got["status"] == "blocked"
    row = [r for r in _rows(db) if r.item_id == _stored(db, item).id][-1]
    assert not row.outcome
    assert _details(client, key, item)["brief"]["tier"] == {
        "value": "frontier", "basis": "previous"}


def test_a_failed_s_attempt_is_retried_on_s():
    """A work failure on S suggests `s` again, basis `escalation`. Cap is on `delegate`."""
    for outcome in ("bounced", "blocked"):
        assert dsvc.tier_for(Delegation(requested_tier="s", outcome=outcome)) == {
            "value": "s", "basis": "escalation"}
    assert dsvc.tier_for(Delegation(requested_tier="s", outcome="released")) == {
        "value": "s", "basis": "previous"}
    # A withdrawn/superseded S row taught nothing: S again, basis `previous`.
    assert dsvc.tier_for(Delegation(requested_tier="s", outcome=None)) == {
        "value": "s", "basis": "previous"}


def test_a_frontier_bounce_briefs_s_and_its_delegation_records_escalation(client, key, db):
    """End to end: a bounced frontier attempt → the brief suggests `s` / `escalation`."""
    planner = _agent(client, key, "planner")
    item, _did, _child = _bounced(client, key, db, planner, "frontier-bounce",
                                  model="opus", tier="frontier")
    # _bounced delegates at the default `cheap`; re-read with a frontier attempt instead.
    row = db.get(Delegation, _did); row.requested_tier = "frontier"; db.commit()
    assert _details(client, key, item)["brief"]["tier"] == {"value": "s", "basis": "escalation"}
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    assert db.get(Delegation, d["delegation_id"]).tier_basis == "escalation"


def test_a_failed_s_attempt_records_escalation_on_the_next_s_delegation(client, key, db):
    planner = _agent(client, key, "planner")
    item = _item(client, key, "s bounced")
    d0 = _ok(_delegate(client, key, item, planner, tier="s"))
    child = _child(client, key, planner, label="child-s2", instance="s2", model="fable", tier="s")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, "reviewer-s2", capabilities={"instance": "rev-s2"})
    stored = _stored(db, item)
    stored.bounce_pinned_until = None; stored.bounce_pinned_to = None
    db.commit()
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "reason": "work is wrong"}))
    stored = _stored(db, item)
    stored.bounce_pinned_until = None; stored.bounce_pinned_to = None
    db.commit()
    assert _details(client, key, item)["brief"]["tier"] == {"value": "s", "basis": "escalation"}
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    assert db.get(Delegation, d["delegation_id"]).tier_basis == "escalation"
    assert d0["delegation_id"]


def _clear_pin(db, item):
    stored = _stored(db, item)
    stored.bounce_pinned_until = None
    stored.bounce_pinned_to = None
    db.commit()


def _finish_s(client, key, db, planner, item, *, n, bounce_reason, failure_class=None):
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    child = _child(client, key, planner, label=f"child-s-{n}", instance=f"s-{n}",
                   model="fable", tier="s")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, f"reviewer-s-{n}", capabilities={"instance": f"rev-s-{n}"})
    args = {"id": item, "agent_id": reviewer, "reason": bounce_reason}
    if failure_class:
        args["failure_class"] = failure_class
    _ok(_mcp(client, key, "bounce", args))
    _clear_pin(db, item)
    return d["delegation_id"]


def test_a_delivery_bounce_is_stored_and_does_not_escalate(client, key, db):
    """The CALL: bounce with failure_class=delivery writes the field `tier_for` reads."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "ci red")
    _ok(_delegate(client, key, item, planner, tier="frontier"))
    child = _child(client, key, planner, label="child-ci", instance="ci",
                   model="opus", tier="frontier")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, "reviewer-ci", capabilities={"instance": "rev-ci"})
    _ok(_mcp(client, key, "bounce", {
        "id": item, "agent_id": reviewer, "reason": "gbfleet CI red: suite",
        "failure_class": "delivery"}))
    row = [r for r in _rows(db) if r.item_id == _stored(db, item).id][-1]
    assert row.outcome == "bounced" and row.failure_class == "delivery"
    assert row.bounce_reason.startswith("gbfleet CI red:")
    _clear_pin(db, item)
    assert _details(client, key, item)["brief"]["tier"] == {
        "value": "frontier", "basis": "previous"}


def test_two_unsigned_s_attempts_refuse_a_third_delegation_and_file_a_wait(client, key, db):
    """GRPH-2786. Cap of 2. Sabotage: drop `_refuse_s_attempt_cap` from `delegate` —
    the third call writes a row and this fails."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "s cap")
    _finish_s(client, key, db, planner, item, n=1, bounce_reason="first S miss")
    _finish_s(client, key, db, planner, item, n=2, bounce_reason="second S miss")
    err = _err(_delegate(client, key, item, planner, tier="s"))
    assert err["code"] == "conflict"
    assert "S attempt cap of 2" in err["message"]
    assert "s_attempt_cap=2" in err["message"]
    assert "first S miss" in err["message"] and "second S miss" in err["message"]
    stored = _stored(db, item)
    assert stored.status == "blocked" and stored.blocker
    wait = items_svc.get_item(db, stored.blocker)
    assert wait is not None
    assert "wait:decision" in (wait.tags or [])
    assert "first S miss" in (wait.description or "")
    assert "second S miss" in (wait.description or "")
    assert "fable" in (wait.description or "")
    assert wait.decision["options"] == [dsvc.S_CAP_ALLOW]


def test_answering_the_s_cap_wait_allows_two_more_s_attempts(client, key, db):
    """GRPH-2786. The answer lifts the cap for the attempts the wait listed, and only those.

    Sabotage: drop the `allowed` filter from `_unsigned_s_attempts`. The delegation after
    the answer is refused and a second wait is filed, so the answer changed nothing.
    """
    from app.services import waits as waits_svc

    planner = _agent(client, key, "planner")
    item = _item(client, key, "s cap answered")
    _finish_s(client, key, db, planner, item, n=1, bounce_reason="first S miss")
    _finish_s(client, key, db, planner, item, n=2, bounce_reason="second S miss")
    _err(_delegate(client, key, item, planner, tier="s"))
    first = items_svc.get_item(db, _stored(db, item).blocker)
    got = waits_svc.answer_wait(db, first.id, choice=dsvc.S_CAP_ALLOW)
    assert got["released"] == [item]
    stored = _stored(db, item)
    assert stored.status == "next" and not stored.blocker
    # Two more S attempts are delegated, and the brief carries the answer.
    answered = _details(client, key, item)["brief"]["answered_decisions"]
    assert [a["wait"] for a in answered] == [first.key]
    _finish_s(client, key, db, planner, item, n=3, bounce_reason="third S miss")
    _finish_s(client, key, db, planner, item, n=4, bounce_reason="fourth S miss")
    # The cap is back, on the two attempts made since the answer.
    err = _err(_delegate(client, key, item, planner, tier="s"))
    assert "S attempt cap of 2" in err["message"]
    assert "third S miss" in err["message"] and "fourth S miss" in err["message"]
    assert "first S miss" not in err["message"]
    second = items_svc.get_item(db, _stored(db, item).blocker)
    assert second.id != first.id
    assert "third S miss" in second.description and "first S miss" not in second.description


def test_an_open_s_cap_wait_is_reused_and_not_filed_twice(client, key, db):
    """An item moved back to `next` by hand, its cap wait unanswered, is blocked on the
    same wait. Sabotage: always file in `_file_s_cap_wait` — a second wait appears."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "s cap reopened")
    _finish_s(client, key, db, planner, item, n=1, bounce_reason="first S miss")
    _finish_s(client, key, db, planner, item, n=2, bounce_reason="second S miss")
    _err(_delegate(client, key, item, planner, tier="s"))
    stored = _stored(db, item)
    wait_id = stored.blocker
    stored.status, stored.blocker = "next", ""
    db.commit()
    err = _err(_delegate(client, key, item, planner, tier="frontier"))
    assert "s_attempt_cap=2" in err["message"]
    stored = _stored(db, item)
    assert stored.status == "blocked" and stored.blocker == wait_id
    assert len(dsvc._s_cap_waits(db, stored)) == 1


def test_a_held_item_past_the_s_cap_is_refused_as_held_and_not_parked(client, key, db):
    """The cap parks an item nobody holds. One a worker took by a direct claim is refused
    as not ready and stays `in_progress`. Sabotage: run `_refuse_s_attempt_cap` before the
    `claimable` check in `delegate` — the held item is moved to `blocked`."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "s cap held")
    _finish_s(client, key, db, planner, item, n=1, bounce_reason="first S miss")
    _finish_s(client, key, db, planner, item, n=2, bounce_reason="second S miss")
    worker = _agent(client, key, "direct-worker", capabilities={"instance": "direct"})
    assert items_svc.claim_item(db, item, worker) is not None
    err = _err(_delegate(client, key, item, planner, tier="s"))
    assert "is not ready: status in_progress" in err["message"]
    stored = _stored(db, item)
    assert stored.status == "in_progress" and not stored.blocker
    assert dsvc._s_cap_waits(db, stored) == []


def test_lost_leases_stale_bases_and_delivery_bounces_spend_no_s_attempt(client, key, db):
    """GRPH-2902. The cap counts S attempts that failed on the work. A lost lease, a
    stale-base block, and a bounce stored as `delivery` (a base conflict, a false-positive
    scan) each finished unsigned, and none of them is refused with `s_attempt_cap`.

    Sabotage: drop the `_work_failure` filter from `_unsigned_s_attempts`. The second
    S delegation below is refused with `s_attempt_cap=2` and this fails.
    """
    planner = _agent(client, key, "planner")
    item = _item(client, key, "s not on the work")
    # A lost lease.
    _ok(_delegate(client, key, item, planner, tier="s"))
    child = _child(client, key, planner, label="child-rel", instance="rel",
                   model="fable", tier="s")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "release_item", {"id": item, "agent_id": child}))
    # A reviewer bounce for a conflict with the base, classed as delivery.
    _finish_s(client, key, db, planner, item, n=1,
              bounce_reason="conflict with origin/main in docs/mcp.md",
              failure_class="delivery")
    # Two such attempts: the next S delegation is not refused.
    _ok(_delegate(client, key, item, planner, tier="s"))
    child = _child(client, key, planner, label="child-stale-s", instance="stale-s",
                   model="fable", tier="s")
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {
        "id": item, "agent_id": child, "status": "blocked",
        "blocker": "needs a person/supervisor to re-cut this item's branch from current main",
    }))
    stored = _stored(db, item)
    stored.status, stored.blocker = "next", ""
    stored.claimed_by, stored.assignee = None, ""
    db.commit()
    _finish_s(client, key, db, planner, item, n=2,
              bounce_reason="bandit B105 false positive", failure_class="delivery")
    outcomes = sorted((r.outcome, r.failure_class) for r in _rows(db)
                      if r.item_id == _stored(db, item).id and r.outcome)
    assert outcomes == [("bounced", "delivery"), ("bounced", "delivery"),
                        ("released", None), (dsvc.STALE_BASE_OUTCOME, None)]
    assert dsvc._unsigned_s_attempts(db, _stored(db, item)) == []
    _ok(_delegate(client, key, item, planner, tier="s"))
    stored = _stored(db, item)
    assert stored.status != "blocked" and dsvc._s_cap_waits(db, stored) == []


def test_two_work_bounces_still_reach_the_s_cap_after_a_delivery_bounce(client, key, db):
    """GRPH-2902. A delivery bounce between them changes nothing for the two work
    bounces: the third call is refused and the wait lists only the work attempts."""
    planner = _agent(client, key, "planner")
    item = _item(client, key, "s work twice")
    _finish_s(client, key, db, planner, item, n=1, bounce_reason="first S miss",
              failure_class="work")
    _finish_s(client, key, db, planner, item, n=2, bounce_reason="base conflict only",
              failure_class="delivery")
    _finish_s(client, key, db, planner, item, n=3, bounce_reason="second S miss",
              failure_class="work")
    err = _err(_delegate(client, key, item, planner, tier="s"))
    assert "s_attempt_cap=2" in err["message"]
    assert "base conflict only" not in err["message"]
    wait = items_svc.get_item(db, _stored(db, item).blocker)
    assert "wait:decision" in (wait.tags or [])
    assert "second S miss" in wait.description and "base conflict only" not in wait.description


def test_a_needs_tier_s_bounce_sends_the_next_attempt_to_s(client, key, db):
    planner = _agent(client, key, "planner")
    item, _did, child = _linked(client, key, db, planner, "needs-s", model="opus",
                                tier="frontier")
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, "reviewer-ns", capabilities={"instance": "rev-ns"})
    _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer, "needs_tier": "s",
                                      "reason": "needs a stronger model"}))
    assert fleet_svc.bounce_needs_tier(_stored(db, item)) == "s"
    assert _details(client, key, item)["brief"]["tier"] == {"value": "s", "basis": "needs_tier"}


def test_a_tier_s_tag_starts_at_s_with_basis_planner_and_the_decider_is_not_asked(
        client, key, db, monkeypatch):
    """Planner mark. Sabotage: drop the `marked_s` check from `tier_for` — the decider is
    called and the suggestion reads `frontier` / `decider`."""
    asked: list[str] = []

    def decider(_db, item):
        asked.append(item.key)
        return {"value": "frontier", "basis": "decider", "probability": 0.1, "head": "h1"}

    monkeypatch.setattr(dsvc, "_decider_tier", decider)
    item = _item(client, key, "known hard", tags=["tier:s"])
    assert _details(client, key, item)["brief"]["tier"] == {"value": "s", "basis": "planner"}
    planner = _agent(client, key, "planner")
    d = _ok(_delegate(client, key, item, planner, tier="s"))
    assert db.get(Delegation, d["delegation_id"]).tier_basis == "planner"
    assert asked == []
    # An untagged item still asks the decider — the stub is live.
    plain = _item(client, key, "plain")
    assert _details(client, key, plain)["brief"]["tier"]["basis"] == "decider"
    assert asked
