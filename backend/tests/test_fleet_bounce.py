"""A bounce records the reviewer's reason kind (GRPH-2369, GRPH-P121 "Bounce kind").

`defect` reads back as risk class high, `record` as standard, anything else is refused, and a
bounce with no kind is left out of the review gate rows rather than given a guessed class.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import Event, Item
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import rules as rules_svc


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "BounceKind"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "bk", "project_id": proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


def _in_review(client, auth, db, proj) -> str:
    r = client.post("/api/items", json={"title": "built, waiting on review",
                                        "project_id": proj}, headers=auth)
    assert r.status_code in (200, 201), r.text
    item_id = r.json()["id"]
    row = db.get(Item, item_id)
    row.status = "review"
    row.built_by = "builder-1"
    db.commit()
    return item_id


@pytest.mark.parametrize("kind,risk", [("defect", "high"), ("record", "standard")])
def test_a_bounce_kind_is_stored_and_reads_back_as_its_risk_class(client, auth, db, proj, key,
                                                                  kind, risk):
    """Sabotage: drop `item.bounce_kind = kind` in `fleet.bounce` and this fails."""
    item_id = _in_review(client, auth, db, proj)

    item = fleet_svc.bounce(db, item_id=item_id, agent_id="reviewer-1",
                            reason="acceptance point 2 is not met", kind=kind)

    assert item.status == "next"
    assert item.bounce_kind == kind
    assert rules_svc.bounce_risk_class(item.bounce_kind) == risk
    db.commit()
    detail = _mcp(client, key, "get_item_details", {"id": item_id})["structuredContent"]
    assert detail["bounce_kind"] == kind and detail["bounce_risk"] == risk, detail


@pytest.mark.parametrize("bad", ["bug", "", "  ", "DEFECT", "high"])
def test_any_other_kind_is_refused_and_moves_nothing(client, auth, db, proj, bad):
    """Sabotage: remove the BOUNCE_KINDS check and the item goes to `next` with a junk kind."""
    item_id = _in_review(client, auth, db, proj)

    with pytest.raises(ValueError, match="kind must be one of"):
        fleet_svc.bounce(db, item_id=item_id, agent_id="reviewer-1",
                         reason="whatever", kind=bad)

    db.expire_all()
    row = db.get(Item, item_id)
    assert row.status == "review" and row.bounce_kind is None and not row.bounce_reason


def test_a_bounce_without_a_kind_records_none_and_does_not_inherit_the_last_one(
        client, auth, db, proj, key):
    item_id = _in_review(client, auth, db, proj)
    fleet_svc.bounce(db, item_id=item_id, agent_id="reviewer-1", reason="red suite",
                     kind="defect")
    row = db.get(Item, item_id)
    row.status = "review"
    db.commit()

    item = fleet_svc.bounce(db, item_id=item_id, agent_id="reviewer-2", reason="pr link")

    assert item.bounce_kind is None, "a kindless bounce must not keep the previous class"
    assert rules_svc.bounce_risk_class(item.bounce_kind) is None
    db.commit()
    detail = _mcp(client, key, "get_item_details", {"id": item_id})["structuredContent"]
    assert "bounce_kind" not in detail and "bounce_risk" not in detail


def test_a_bounce_without_a_kind_appears_in_no_review_gate_row():
    """Sabotage: map None to `standard` in `bounce_risk_class` and this fails."""
    assert rules_svc.review_gate_bounces([None, None]) == {}
    assert rules_svc.review_gate_bounces(["defect", None, "record", "defect", None]) == {
        "high": 2, "standard": 1}
    assert rules_svc.bounce_risk_class(None) is None
    assert rules_svc.bounce_risk_class("bug") is None


def test_every_bounce_kind_maps_to_a_risk_class():
    assert set(rules_svc.BOUNCE_KINDS) == {"defect", "record"}
    assert set(rules_svc.BOUNCE_KIND_RISK.values()) <= set(rules_svc.RISKS)


def test_the_mcp_bounce_tool_accepts_and_refuses_a_kind(client, auth, db, proj, key):
    """Through the MCP surface: the kind is stored, read back, and kept on the audit event;
    an unknown kind is a validation error."""
    item_id = _in_review(client, auth, db, proj)

    bad = _mcp(client, key, "bounce", {"id": item_id, "reason": "x", "kind": "oops"})
    assert bad.get("isError"), bad

    res = _mcp(client, key, "bounce", {"id": item_id, "reason": "migration is broken",
                                       "kind": "defect"})
    assert not res.get("isError"), res
    out = res["structuredContent"]
    assert out["bounce_kind"] == "defect" and out["bounce_risk"] == "high", out

    db.expire_all()
    ev = db.scalars(select(Event).where(Event.action == "bounce")).all()
    assert [(e.meta or {}).get("bounce_kind") for e in ev] == ["defect"]


def test_the_mcp_bounce_tool_advertises_kind_to_a_fleet_key_only(client, auth, proj):
    """A fleet-tier key's `tools/list` carries `kind` with both values; the base manifest does
    not, because the ceiling is measured there. Sabotage: drop `kind` from
    `_FLEET_ONLY_ARGS["bounce"]` and the first assertion fails."""
    def bounce_props(tiers):
        raw = client.post("/api/api-keys", json={
            "name": f"adv-{len(tiers)}", "project_id": proj, "scopes": ["read", "write"],
            "tool_tiers": tiers}, headers=auth).json()["plaintext"]
        r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={"X-API-Key": raw})
        tools = {t["name"]: t for t in r.json()["result"]["tools"]}
        return tools["bounce"]["inputSchema"]["properties"]

    from app.services import tool_tiers as tool_tiers_svc
    assert bounce_props(list(tool_tiers_svc.TIERS))["kind"]["enum"] == ["defect", "record"]

    from app.mcp_server import TOOLS
    base = next(t for t in TOOLS if t["name"] == "bounce")
    assert "kind" not in base["inputSchema"]["properties"]


# ---- a return that is not a reviewer's bounce carries no kind --------------------------------
#
# Five other paths rewrite `bounce_reason`: CI and the supervisor sending work back, and the
# green return clearing it. None of them is a reviewer recording a kind, so a `defect` left on
# the item by an earlier review must not read back as the class of their return.

def _reopen_on_red(db, monkeypatch, row):
    from app.services import rule_toggles as T
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=fleet_svc.REOPEN_ON_RED_RULE, stage="merge", title="Reopen on red", summary="s",
        enforcement="enforced",
        enforcer=rules_svc.Enforcer("graphban_source", "app/services/fleet.py"),
        default_on=True, default_params={}))
    monkeypatch.setattr(fleet_svc, "_red_at_signed_head", lambda item, arrived: (
        {"commit": "abcdef0123456789", "run_ref": "https://ci/run/1"},
        {"name": "suite_green", "detail": "backend failed"}))
    row.status = "done"
    assert fleet_svc.reopen_on_red(db, row, []) is True


def _red_hold(db, monkeypatch, row):
    monkeypatch.setattr(fleet_svc, "_red_at", lambda arrived, head: (
        {"commit": head, "run_ref": "https://ci/run/2"}, ["backend failed"]))
    row.status = "review"
    assert fleet_svc.bounce_on_red_hold(db, row, [], held_head="abcdef0123456789") is True


def _behind(db, monkeypatch, row):
    row.status = "review"
    fleet_svc._send_back_behind(db, row, branch="gb/x", reason="behind the trunk")


def _undeclared(db, monkeypatch, row):
    row.status = "review"
    fleet_svc._hold_undeclared(db, row, branch="gb/x", reason="undeclared: docs/x.md")


def _green_return(db, monkeypatch, row):
    fleet_svc._apply_ci_green_return(
        row, {"kind": "attestation", "commit": "abcdef0123456789", "run_ref": ""},
        copy_receipt=False)


@pytest.mark.parametrize("send_back,reason_after", [
    (_reopen_on_red, "CI failed"), (_red_hold, "failed at"), (_behind, "behind the trunk"),
    (_undeclared, "undeclared: docs/x.md"), (_green_return, ""),
], ids=["reopen_on_red", "bounce_on_red_hold", "send_back_behind", "hold_undeclared",
        "ci_green_return"])
def test_a_return_that_is_not_a_reviewers_bounce_drops_the_last_kind(
        client, auth, db, proj, key, monkeypatch, send_back, reason_after):
    """Sabotage: remove `item.bounce_kind = None` from the path and its case fails, reading
    the machine's reason back with the earlier reviewer's `defect` / risk high."""
    item_id = _in_review(client, auth, db, proj)
    row = fleet_svc.bounce(db, item_id=item_id, agent_id="reviewer-1",
                           reason="acceptance point 2 is not met", kind="defect")
    assert row.bounce_kind == "defect"
    db.commit()

    send_back(db, monkeypatch, row)
    db.commit()

    db.expire_all()
    row = db.get(Item, item_id)
    assert reason_after in row.bounce_reason and "acceptance point 2" not in row.bounce_reason
    assert row.bounce_kind is None
    detail = _mcp(client, key, "get_item_details", {"id": item_id})["structuredContent"]
    assert "bounce_kind" not in detail and "bounce_risk" not in detail, detail
    # GRPH-3544: the earlier reviewer is not left named on a machine's return.
    expected = None if reason_after == "" else {"kind": "program", "agent": None}
    assert row.bounced_by == expected
    assert detail.get("bounced_by") == expected, detail


# ---- the item names who bounced it (GRPH-3544) -----------------------------------------------

def test_a_reviewers_bounce_names_them_and_survives_the_re_claim(client, auth, db, proj, key):
    """Sabotage: drop `item.bounced_by = ...` in `fleet.bounce`, or the `bounced_by` lines in
    `items.bounce_fields`, and this fails."""
    item_id = _in_review(client, auth, db, proj)
    fleet_svc.bounce(db, item_id=item_id, agent_id="reviewer-7",
                     reason="acceptance point 2 is not met")
    expected = {"kind": "reviewer", "agent": "reviewer-7"}

    detail = _mcp(client, key, "get_item_details", {"id": item_id})["structuredContent"]
    assert detail["bounced_by"] == expected, detail

    assert items_svc.claim_item(db, item_id, "builder-1") is not None
    db.commit()
    detail = _mcp(client, key, "get_item_details", {"id": item_id})["structuredContent"]
    assert detail["status"] == "in_progress" and detail["bounced_by"] == expected, detail
    found = _mcp(client, key, "search_items",
                 {"query": "built, waiting on review", "fields": "full"})["structuredContent"]
    rows = [r for r in found["results"] if r["title"] == "built, waiting on review"]
    assert rows and rows[0]["bounced_by"] == expected, found


def test_a_delivery_bounce_is_returned_as_a_programs(client, auth, db, proj, key):
    """Sabotage: ignore `failure_class` when setting `bounced_by` and this fails."""
    item_id = _in_review(client, auth, db, proj)

    fleet_svc.bounce(db, item_id=item_id, agent_id="drain-1", reason="gbfleet CI red: x",
                     failure_class="delivery")

    detail = _mcp(client, key, "get_item_details", {"id": item_id})["structuredContent"]
    assert detail["bounced_by"] == {"kind": "program", "agent": "drain-1"}, detail


# ---- a block's bounce names its pieces (GRPH-2839) -------------------------------------------

BLOCK = ('Build it.\n\n```block\n{"id": "B1", "pieces": [{"id": "P1", "job": "a"}, '
         '{"id": "P2", "job": "b"}]}\n```\n')


def _block_in_review(client, auth, db, proj, text=BLOCK) -> str:
    item_id = _in_review(client, auth, db, proj)
    db.get(Item, item_id).description = text
    db.commit()
    return item_id


@pytest.mark.parametrize("reason,says", [
    ("P2 is wrong", "names its pieces"),
    ("Pieces: P9\nwrong", "P9 is not a piece"),
    ("Pieces: P2 because it is wrong", "piece ids only"),
])
def test_a_bounce_of_a_block_that_names_no_piece_is_refused(client, auth, db, proj, key,
                                                            reason, says):
    """Sabotage: drop the `bounce_refusal` call in `fleet.bounce` and this fails."""
    item_id = _block_in_review(client, auth, db, proj)
    got = _mcp(client, key, "bounce", {"id": item_id, "reason": reason})
    text = got["content"][0]["text"]
    assert got.get("isError") and says in text and "P1, P2" in text, got
    db.expire_all()
    row = db.get(Item, item_id)
    assert row.status == "review" and not row.bounce_reason


@pytest.mark.parametrize("extra", [{}, {"needs_tier": "frontier"}])
def test_a_bounce_that_names_a_piece_lands_with_the_line_kept(client, auth, db, proj, extra):
    item_id = _block_in_review(client, auth, db, proj)
    item = fleet_svc.bounce(db, item_id=item_id, agent_id="reviewer-1",
                            reason="Pieces: P2\nthe test cannot fail", **extra)
    assert item.status == "next" and "Pieces: P2\n" in item.bounce_reason


def test_a_delivery_bounce_and_a_plain_items_bounce_name_no_piece(client, auth, db, proj):
    red = _block_in_review(client, auth, db, proj)
    one = _block_in_review(client, auth, db, proj,
                           '```block\n{"pieces": [{"id": "P1", "job": "a"}]}\n```\n')
    assert fleet_svc.bounce(db, item_id=red, agent_id="g", reason="gbfleet CI red: x",
                            failure_class="delivery").status == "next"
    assert fleet_svc.bounce(db, item_id=one, agent_id="r", reason="wrong").status == "next"
