"""Every call across a link checks the stored action list, in both directions (GRPH-3665).

A link row stores `forward_actions` (what the from project's agents may do in the to
project) and `back_actions` (the other way). One check decides both. `way` is `out`
(home is the from project) or `back` (home is the to project).
"""
import pytest

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Item, Prd, ProjectLink
from app.services import link_actions

from tests.test_project_link_reach import (
    _err, _fix, _key, _line, _ok, _prd, _register, world,
)
from tests.test_project_link_specs import _adopt, _cite, _propose

WAYS = ["out", "back"]
BODY = "## Problem\nA link carries a list.\n\n## Goals\nCheck it.\n"


def set_lists(source, target, *, forward=None, back=None):
    db = SessionLocal()
    try:
        row = db.scalar(select(ProjectLink).where(
            ProjectLink.from_project_id == source, ProjectLink.to_project_id == target))
        row.back_fixes_only = False
        row.forward_actions = list(link_actions.ALL_ACTIONS if forward is None else forward)
        row.back_actions = list(link_actions.ALL_ACTIONS if back is None else back)
        db.commit()
    finally:
        db.close()


def set_home_list(s, actions):
    if s.way == "out":
        set_lists(s.w.source, s.w.target, forward=actions)
    else:
        set_lists(s.w.source, s.w.target, back=actions)


class Side:
    pass


def setup(client, auth, way, tag):
    s = Side()
    s.way = way
    s.w = w = world(client, auth, source=f"Chk {tag} Src", target=f"Chk {tag} Dst")
    s.home, s.target = (w.source, w.target) if way == "out" else (w.target, w.source)
    if way == "back":
        _line(client, auth, w.source)
    s.hk, _ = _key(client, auth, s.home)
    s.ha = _register(client, s.hk, "planner")
    s.tk, _ = _key(client, auth, s.target)
    s.ta = _register(client, s.tk, "planner")
    set_lists(w.source, w.target)
    s.prd_t = _prd(client, auth, s.target)
    s.own_prd = _ok(client, s.hk, "create_prd", {
        "project_id": s.target, "title": "Mine", "body": BODY, "agent_id": s.ha})["id"]
    s.own_fix = _ok(client, s.hk, "create_item", {
        "project_id": s.target, "agent_id": s.ha,
        **_fix("Mine too", "backend/app/security/authz.py")})["id"]
    s.home_item = _ok(client, s.hk, "create_item", {
        "title": "Waiting at home", "kind": "feature", "agent_id": s.ha})["id"]
    s.far_item = _ok(client, s.tk, "create_item", {
        "title": "Far item", "kind": "feature", "agent_id": s.ta})["id"]
    return s


def probe(client, s, action):
    """The call that needs `action`; returns (ok-result or None, error text or None)."""
    tool, args = {
        "read_prds": ("get_prd", {"prd_id": s.prd_t}),
        "read_tickets": ("get_backlog", {"project_id": s.target}),
        "read_specs": ("search_docs", {"query": "teal", "project_id": s.target}),
        "open_prds": ("create_prd", {"project_id": s.target, "title": "New", "body": BODY}),
        "open_tickets": ("create_item", {
            "project_id": s.target, **_fix("A new fix", "docs/mcp.md")}),
        "wait_on_tickets": ("link_items", {
            "a": s.home_item, "b": s.far_item, "type": "dependency"}),
        "edit_prds": ("update_prd", {"prd_id": s.own_prd, "title": "Edited"}),
        "edit_tickets": ("update_item", {
            "id": s.own_fix,
            "description": "Edited.\n## Acceptance\n- edited across the link\n"}),
    }[action]
    args = {**args, "agent_id": s.ha}
    from tests.test_project_link_reach import _mcp

    res = _mcp(client, s.hk, tool, args)
    if res.get("isError"):
        return None, res["content"][0]["text"]
    return res, None


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("action", link_actions.ALL_ACTIONS)
def test_an_action_is_accepted_when_on_and_refused_naming_it_when_off(client, auth, way, action):
    s = setup(client, auth, way, f"{way}-{action}")
    ok, err = probe(client, s, action)
    assert err is None, err

    set_home_list(s, link_actions.turn_off(link_actions.default_actions(), action))
    ok, err = probe(client, s, action)
    assert ok is None
    assert action in err, err
    assert "is off" in err


@pytest.mark.parametrize("way", WAYS)
def test_turning_off_read_tickets_also_refuses_a_new_wait(client, auth, way):
    s = setup(client, auth, way, f"wait-{way}")
    set_home_list(s, link_actions.turn_off(link_actions.default_actions(), "read_tickets"))
    ok, err = probe(client, s, "wait_on_tickets")
    assert ok is None
    assert "wait_on_tickets" in err, err


def test_an_adopted_link_rule_wins_over_the_list_and_names_itself(client, auth):
    s = setup(client, auth, "out", "rule")
    cite = _cite(client, s.w)
    proposal = _propose(client, s.w, cite, slug="wins", allow=[])
    _adopt(client, auth, s.w.source, proposal["id"], "this link allows nothing")
    ok, err = probe(client, s, "read_tickets")
    assert ok is None
    assert "custom.wins" in err, err


@pytest.mark.parametrize("way", WAYS)
def test_claiming_building_reviewing_closing_grilling_approving_stay_refused(client, auth, way):
    s = setup(client, auth, way, f"never-{way}")
    calls = [
        ("claim_next", {"project_id": s.target}),
        ("claim_review", {"project_id": s.target}),
        ("update_item", {"id": s.own_fix, "status": "in_progress"}),
        ("update_item", {"id": s.own_fix, "status": "review"}),
        ("sign_off", {"id": s.own_fix}),
        ("close_prd", {"prd_id": s.own_prd, "dispositions": []}),
        ("grill_prd", {"prd_id": s.own_prd}),
        ("update_prd", {"prd_id": s.own_prd, "status": "approved"}),
    ]
    for tool, args in calls:
        code, text = _err(client, s.hk, tool, {**args, "agent_id": s.ha})
        assert text, (tool, code)
    db = SessionLocal()
    try:
        assert db.get(Item, s.own_fix).status in ("backlog", "next")
        assert db.get(Prd, s.own_prd).status == "draft"
    finally:
        db.close()


@pytest.mark.parametrize("way", WAYS)
def test_with_every_action_off_a_project_reads_and_notes_what_it_opened(client, auth, way):
    s = setup(client, auth, way, f"floor-{way}")
    set_home_list(s, [])
    got = _ok(client, s.hk, "get_item_details", {"id": s.own_fix, "agent_id": s.ha})
    assert got["id"] == s.own_fix
    noted = _ok(client, s.hk, "update_item", {
        "id": s.own_fix, "agent_id": s.ha,
        "evidence": [{"kind": "note", "detail": "a note with every action off"}]})
    assert noted["id"] == s.own_fix
    prd = _ok(client, s.hk, "get_prd", {"prd_id": s.own_prd, "agent_id": s.ha})
    assert prd["id"] == s.own_prd
    contract = _ok(client, s.hk, "get_contract", {
        "counterparty_project_id": s.target, "agent_id": s.ha})
    assert contract["attached"] is False
