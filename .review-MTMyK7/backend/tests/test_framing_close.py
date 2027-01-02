"""GRPH-2433 — a planner closes a framing item once the work it frames is done.

Decompose filed a clause-less `## Decisions` section as its own item. No acceptance maps to
it, so sign-off refuses it, an approved PRD cannot gain clauses, and owner-close (a person's
act) was the only exit: GRPH-1917, 2296, 2361 and 2412 all waited on a person. These pin the
narrow planner close: every condition has its own refusal, a worker key is refused, the close
is neither a sign-off nor an owner-close, and close_prd / prd_acceptance count the section as
delivered.
"""
from __future__ import annotations

import pytest

from app.models import Item
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import prds as prd_svc

BODY = (
    "# Adopt\n\n## Problem\n\nNothing backs a trial out.\n\n"
    "## Decisions\n\n- Undo keeps the server project.\n- Apply sets every rule to observe.\n\n"
    "## Apply\n\nApply writes the manifest and observes every rule.\n\n"
    "## Undo\n\nUndo reverses the manifest.\n\n"
    "## Acceptance\n\n"
    "- Apply: every applied rule is in observe mode.\n"
    "- Undo: after undo every repo file is byte-identical to before.\n"
)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _item(db, title="t", project_id="core", **kw) -> Item:
    it = items_svc.create_item(db, project_id=project_id, title=title)
    for k, v in kw.items():
        setattr(it, k, v)
    db.commit()
    db.refresh(it)
    return it


def _depends(db, a: Item, b: Item) -> None:
    links_svc.create_link(db, a=a.id, b=b.id, type_="dependency", reason="builds it",
                          project_id=a.project_id)


@pytest.fixture()
def prd(db):
    from tests.test_completeness import _approve

    return _approve(db, prd_svc.create_prd(db, title="Adopt", project_id="core", body=BODY))


@pytest.fixture()
def framing(db, prd):
    """The P123 shape: Decisions filed blocked, depending on the two items that build it."""
    apply_ = _item(db, "Implement: Apply", prd_id=prd.id, prd_section="Apply", status="done")
    undo = _item(db, "Implement: Undo", prd_id=prd.id, prd_section="Undo", status="done")
    dec = _item(db, "Implement: Decisions", prd_id=prd.id, prd_section="Decisions",
                status="blocked", blocker="no acceptance clause maps to this section")
    _depends(db, dec, apply_)
    _depends(db, dec, undo)
    return dec, apply_, undo


def _refused(db, item, **kw) -> tuple[str, str]:
    with pytest.raises(items_svc.ResolutionRefused) as e:
        items_svc.resolve_item(db, item.id, kind="framing", actor="CORE-A1", **kw)
    db.rollback()
    db.refresh(item)
    assert item.status != "done" and item.resolution is None
    return e.value.reason, str(e.value)


# ── the service ───────────────────────────────────────────────────────────────

def test_a_framing_item_closes_once_its_dependencies_are_done(db, framing):
    dec, apply_, undo = framing
    out = items_svc.resolve_item(db, dec.id, kind="framing", actor="CORE-A1",
                                 actor_agent="CORE-A1")
    assert out.status == "done"
    assert out.resolution["kind"] == "framing"
    assert out.resolution["covers"] == sorted([apply_.key, undo.key])
    assert out.resolution["by"] == "CORE-A1"
    assert out.delivered is True
    # Never a sign-off or an owner-close receipt: no attestation at all.
    assert not items_svc.attestation_receipts(out.evidence)
    notes = [e["detail"] for e in out.evidence if e.get("kind") == "note"]
    assert any("framing close by CORE-A1" in n and apply_.key in n and undo.key in n
               for n in notes), notes


def test_refused_when_a_clause_maps_to_the_section(db, framing):
    """Sabotage: drop the `clause_mapped` check and this closes real work as framing."""
    dec, apply_, _undo = framing
    # Apply's section has a clause; make it the framing candidate.
    other = _item(db, "Implement: Apply again", prd_id=dec.prd_id, prd_section="Apply")
    _depends(db, other, _undo)
    reason, msg = _refused(db, other)
    assert reason == "clause_mapped" and "observe" in msg


def test_refused_when_the_item_carries_its_own_acceptance(db, framing):
    dec, *_ = framing
    dec.description = "## Acceptance\n- something to check\n"
    db.commit()
    assert _refused(db, dec)[0] == "clause_mapped"


@pytest.mark.parametrize("field,value", [("pr", "https://github.com/o/r/pull/9"),
                                         ("branch", "gb/line-9"),
                                         ("head_commit", "abc123")])
def test_refused_when_it_carries_code(db, framing, field, value):
    dec, *_ = framing
    setattr(dec, field, value)
    db.commit()
    reason, msg = _refused(db, dec)
    assert reason == "has_code" and value in msg


def test_refused_while_a_dependency_is_not_done(db, framing):
    dec, _apply, undo = framing
    undo.status = "review"
    db.commit()
    reason, msg = _refused(db, dec)
    assert reason == "dependency_not_done" and undo.key in msg and "review" in msg


def test_a_dependency_closed_as_a_duplicate_does_not_cover_it(db, framing):
    dec, _apply, undo = framing
    undo.status = "next"
    db.commit()
    fix = _item(db, "elsewhere", status="done")
    items_svc.resolve_item(db, undo.id, kind="duplicate", of=fix.key, actor="owner")
    assert _refused(db, dec)[0] == "dependency_not_done"


def test_refused_with_no_dependencies(db, prd):
    dec = _item(db, "Implement: Decisions", prd_id=prd.id, prd_section="Decisions")
    assert _refused(db, dec)[0] == "no_dependencies"


def test_refused_off_a_prd_section(db):
    dec = _item(db, "loose")
    assert _refused(db, dec)[0] == "not_framing"


def test_the_agent_holding_it_cannot_close_it(db, framing):
    dec, *_ = framing
    dec.claimed_by = "CORE-A7"
    db.commit()
    with pytest.raises(items_svc.ResolutionRefused) as e:
        items_svc.resolve_item(db, dec.id, kind="framing", actor="CORE-A7",
                               actor_agent="CORE-A7")
    assert e.value.reason == "claim_holder"


# ── close_prd and prd_acceptance ──────────────────────────────────────────────

def test_completeness_and_coverage_count_a_framing_close_as_delivered(db, prd, framing):
    """Sabotage: leave `Item.delivered` false for a framing close and Decisions reads
    undelivered again, and decompose would offer it once more."""
    dec, *_ = framing
    items_svc.resolve_item(db, dec.id, kind="framing", actor="CORE-A1")
    report = prd_svc.completeness(db, prd)
    assert report["governed"], report
    assert "Decisions" not in report["undelivered"]
    sec = next(s for s in report["sections"] if s["section"] == "Decisions")
    assert sec["delivered"] == 1
    cov = prd_svc.coverage(db, prd)
    csec = next(s for s in cov["sections"] if s["section"] == "Decisions")
    assert csec["done"] == 1 and csec["resolved"] == 0 and csec["covering_count"] == 1
    assert not csec["gap"]


def test_close_prd_needs_no_disposition_for_a_framing_closed_section(db, prd, framing):
    dec, *_ = framing
    items_svc.resolve_item(db, dec.id, kind="framing", actor="CORE-A1")
    out = prd_svc.close_prd(db, prd, dispositions=[], closed_by="planner")
    assert out is not None
    db.refresh(prd)
    assert prd.status == "closed"


def test_an_item_waiting_on_a_framing_close_is_satisfied(db, framing):
    dec, *_ = framing
    items_svc.resolve_item(db, dec.id, kind="framing", actor="CORE-A1")
    db.refresh(dec)
    assert items_svc._delivered(dec)


# ── the MCP boundary ──────────────────────────────────────────────────────────

def _mcp(client, key, name, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "shared", "project_id": "core",
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


def test_mcp_planner_closes_framing(client, key, framing):
    dec, *_ = framing
    res = _mcp(client, key, "update_item",
               {"id": dec.key, "resolution": {"kind": "framing"}})
    assert not res.get("isError"), res
    body = res["structuredContent"]
    assert body["status"] == "done" and body["resolution"]["kind"] == "framing"


def test_mcp_refusal_names_the_condition(client, key, db, framing):
    dec, _apply, undo = framing
    undo.status = "review"
    db.commit()
    res = _mcp(client, key, "update_item",
               {"id": dec.key, "resolution": {"kind": "framing"}})
    assert res.get("isError"), res
    err = res["structuredContent"]["error"]
    assert err["code"] == "conflict" and undo.key in err["message"]


def test_mcp_worker_is_refused(client, auth, key, db, framing):
    dec, *_ = framing
    code = client.post("/api/fleet/seats", json={"project_id": "core", "roles": ["worker"],
                                                 "wave": "w"},
                       headers=auth).json()["seats"][0]["code"]
    me = _mcp(client, key, "register_agent", {"branch": "gb/t", "label": "w",
                                              "enrolment_code": code})["structuredContent"]["agent_id"]
    res = _mcp(client, key, "update_item", {"id": dec.key, "agent_id": me,
                                            "resolution": {"kind": "framing"}})
    assert res.get("isError"), res
    assert res["structuredContent"]["error"]["code"] == "unauthorized"
    db.expire_all()
    assert items_svc.get_item(db, dec.id).status != "done"
