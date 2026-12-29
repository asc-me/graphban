"""An id that decides the project is not a guess (GRPH-3305).

`get_prd(prd_id=…)` on a key spanning several projects read the right PRD and then named
whichever project sorts first in `resolved_project`, with the GRPH-482 note claiming the
call "named none". The same guessed value fed the audit row and the metering. Only the
note was wrong about the read — but an agent trusting it would think it had just written
to a benchmark project.

The fix resolves the call's TARGET row in `_resolve_call_project` and marks the call
decided. These tests pin the three surfaces (reply note, audit row, and the boundary
against tools that merely reference a row while creating one of their own), each from a
PRD/item in the project that sorts LAST, so the sort-order guess can never coincide with
the right answer.

A shard id, an artifact id and the source item of a link decide the same way. The first
fix covered rendered item and PRD keys only, so `reject_memory(shard_id=…)` still audited
the sort-order project while the shard it rejected lived in the last one.

A PRD is found the way its handler finds it: inside the caller's projects, where a bare
number and a stored id another project shares each name one PRD (GRPH-2718). The second
fix asked `keys.find`, which answers to neither.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.models import AgentCall


def _rpc(client, key, tool, args=None):
    return client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": tool, "arguments": args or {}}},
                       headers={"X-API-Key": key}).json()["result"]


def _call(client, key, tool, args=None):
    r = _rpc(client, key, tool, args)
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


@pytest.fixture()
def last_project(client, auth):
    """Sorts after every project the spanning key can see, so `allowed[0]` is never it."""
    return client.post("/api/projects", json={"name": "zzz-id-decided"},
                       headers=auth).json()["id"]


@pytest.fixture()
def spanning_key(client, auth, last_project):
    """No project of its own: without the fix, every call below falls through to sort order."""
    return client.post("/api/api-keys", json={"name": "spanning-id"},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def prd(client, spanning_key, last_project):
    return _call(client, spanning_key, "create_prd",
                 {"project_id": last_project, "title": "decided by id"})


@pytest.fixture()
def item(client, spanning_key, last_project):
    return _call(client, spanning_key, "create_item",
                 {"project_id": last_project, "title": "decided by id", "status": "next"})


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _audit_rows(db, tool):
    db.expire_all()
    return db.scalars(select(AgentCall).where(AgentCall.tool == tool)
                      .order_by(AgentCall.id)).all()


# ── the reply: quiet, or naming the row's own project ─────────────────────────

def test_get_prd_by_id_is_not_a_guess(client, spanning_key, prd, last_project):
    out = _call(client, spanning_key, "get_prd", {"prd_id": prd["id"]})
    assert out["project_id"] == last_project
    assert out.get("resolved_project", last_project) == last_project, (
        "the id decided the project; naming another one is worse than naming none")
    assert "resolved_project_note" not in out


def test_update_prd_by_id_is_not_a_guess(client, spanning_key, prd, last_project):
    out = _call(client, spanning_key, "update_prd",
                {"prd_id": prd["id"], "title": "renamed by id"})
    assert out["project_id"] == last_project
    assert out.get("resolved_project", last_project) == last_project
    assert "resolved_project_note" not in out


def test_update_item_by_id_is_not_a_guess(client, spanning_key, item, last_project):
    """The evidence note's live defect: a note added to an agentledger item came back
    naming a benchmark project."""
    out = _call(client, spanning_key, "update_item",
                {"id": item["id"], "evidence": [{"kind": "note", "detail": "a receipt"}]})
    assert out["project_id"] == last_project
    assert out.get("resolved_project", last_project) == last_project
    assert "resolved_project_note" not in out


# ── the audit row names the id's project, not the guess ───────────────────────

def test_the_audit_row_names_the_ids_project(client, spanning_key, prd, item,
                                             last_project, db):
    _call(client, spanning_key, "get_prd", {"prd_id": prd["id"]})
    _call(client, spanning_key, "update_item",
          {"id": item["id"], "evidence": [{"kind": "note", "detail": "a receipt"}]})
    for tool in ("get_prd", "update_item"):
        rows = _audit_rows(db, tool)
        assert rows, f"no audit row for {tool}"
        for row in rows:
            assert row.project_id == last_project, (
                f"{tool} acted on a row in {last_project} but was audited against "
                f"{row.project_id}")


def test_the_target_outranks_the_agents_registration(client, spanning_key, prd,
                                                     last_project, db):
    """A registered agent's project decides calls that name no target. When the call
    names a row in another in-scope project, the row is what it acts on."""
    me = _call(client, spanning_key, "register_agent", {"label": "first-sorted"})
    assert me["project_id"] != last_project
    out = _call(client, spanning_key, "get_prd",
                {"prd_id": prd["id"], "agent_id": me["agent_id"]})
    assert out["project_id"] == last_project
    assert "resolved_project_note" not in out
    rows = _audit_rows(db, "get_prd")
    assert rows and rows[-1].project_id == last_project


# ── a real guess still says so (GRPH-482 unchanged) ───────────────────────────

def test_a_call_with_no_target_is_still_told_what_was_chosen(client, spanning_key,
                                                             last_project):
    out = _call(client, spanning_key, "get_backlog")
    assert out["resolved_project"] != last_project
    assert "project_id" in out["resolved_project_note"]


# ── the boundary: referencing a row is not targeting it ───────────────────────

def test_create_item_with_a_foreign_prd_still_lands_in_the_resolved_project(
        client, spanning_key, prd, last_project):
    """`create_item(prd_id=…)` creates a NEW row in the resolved project; the PRD is a
    reference, not the target. Redirecting it would turn this refusal into a write in
    the PRD's project — a behaviour change wearing the note fix's clothes."""
    guess = _call(client, spanning_key, "get_backlog")["resolved_project"]
    assert guess != last_project
    r = _rpc(client, spanning_key, "create_item", {"title": "x", "prd_id": prd["id"]})
    assert r.get("isError"), r
    text = r["content"][0]["text"]
    assert f"not '{guess}'" in text, (
        "the refusal must name the project the call actually resolved to; a redirect "
        "would have filed the item in the PRD's project instead")


def test_add_memory_with_an_item_ref_still_lands_in_the_resolved_project(
        client, spanning_key, item, last_project):
    """The shard is a NEW row in the resolved project; `item_id` links it to the item
    but does not move where it lives. The guess note here is honest."""
    guess = _call(client, spanning_key, "get_backlog")["resolved_project"]
    assert guess != last_project
    out = _call(client, spanning_key, "add_memory",
                {"text": "a candidate shard", "item_id": item["id"]})
    assert out["project_id"] == guess
    assert out["resolved_project"] == guess


def _allow_adjudication(client, auth, project_id):
    r = client.patch(f"/api/projects/{project_id}",
                     json={"agent_adjudication": True}, headers=auth)
    assert r.status_code == 200, r.text


def _last_audit(db, tool, project_id):
    rows = _audit_rows(db, tool)
    assert rows, f"no audit row for {tool}"
    assert rows[-1].project_id == project_id, (
        f"{tool} acted on a row in {project_id} but was audited against "
        f"{rows[-1].project_id}")


# ── a shard id decides, the same way an item id does ──────────────────────────

def test_reject_memory_by_shard_id_names_the_shards_project(
        client, auth, spanning_key, last_project, db):
    """The bounce: add a candidate in the last project, then reject it by shard id
    alone. The shard comes back in that project; the audit row must name it too."""
    _allow_adjudication(client, auth, last_project)
    shard = _call(client, spanning_key, "add_memory",
                  {"project_id": last_project, "text": "noise to discard"})
    assert shard["project_id"] == last_project
    out = _call(client, spanning_key, "reject_memory",
                {"shard_id": shard["id"], "reason": "noise"})
    assert out["project_id"] == last_project
    assert out["status"] == "rejected"
    assert "resolved_project_note" not in out
    _last_audit(db, "reject_memory", last_project)


def test_publish_memory_by_shard_id_names_the_shards_project(
        client, auth, spanning_key, last_project, db, monkeypatch):
    """`publish_memory` loads the same shard. The judge's verdict does not choose
    the project; the shard id already did."""
    from app.services import memory as mem_svc

    _allow_adjudication(client, auth, last_project)
    shard = _call(client, spanning_key, "add_memory",
                  {"project_id": last_project, "text": "a candidate to submit"})
    monkeypatch.setattr(
        mem_svc, "judge_verdict",
        lambda db, shard: ({"keep": False, "quality": 0.1, "reason": "thin"}, "ok"))
    out = _call(client, spanning_key, "publish_memory", {"shard_id": shard["id"]})
    assert out["shard"]["project_id"] == last_project
    assert "resolved_project_note" not in out
    _last_audit(db, "publish_memory", last_project)


# ── other rows the handler loads by id, ignoring the guessed project ──────────

def test_link_items_is_audited_against_the_source_item(
        client, spanning_key, item, last_project, db):
    """The link is stored in `a`'s project, not whichever project sorts first."""
    other = _call(client, spanning_key, "create_item",
                  {"project_id": last_project, "title": "the other end", "status": "next"})
    out = _call(client, spanning_key, "link_items",
                {"a": item["id"], "b": other["id"], "type": "semantic"})
    assert "resolved_project_note" not in out
    _last_audit(db, "link_items", last_project)
    gone = _call(client, spanning_key, "unlink_items",
                 {"a": item["id"], "b": other["id"], "type": "semantic"})
    assert gone["removed"] >= 1
    assert "resolved_project_note" not in gone
    _last_audit(db, "unlink_items", last_project)


def test_review_recommendation_by_id_names_the_artifacts_project(
        client, spanning_key, last_project, db):
    from app.models import ArtifactRecommendation

    rec = ArtifactRecommendation(
        project_id=last_project, tier="skill", scope="id-decided", title="id-decided",
        status="queued", draft="# x", draft_path="p/x", install_class="file_additive",
        lesson_ids=[])
    db.add(rec)
    db.commit()
    db.refresh(rec)
    out = _call(client, spanning_key, "review_recommendation",
                {"id": rec.id, "decision": "reject"})
    assert out["status"] == "rejected"
    assert "resolved_project_note" not in out
    _last_audit(db, "review_recommendation", last_project)


def test_learning_loop_artifact_view_names_the_artifacts_project(
        client, spanning_key, last_project, db):
    """Only `view=artifact` is decided by the id. A usage read still says it guessed."""
    from app.models import ArtifactRecommendation

    rec = ArtifactRecommendation(
        project_id=last_project, tier="skill", scope="id-decided-read",
        title="id-decided-read", status="queued", draft="# x", draft_path="p/y",
        install_class="file_additive", lesson_ids=[])
    db.add(rec)
    db.commit()
    db.refresh(rec)
    out = _call(client, spanning_key, "learning_loop",
                {"view": "artifact", "id": rec.id})
    assert "resolved_project_note" not in out
    _last_audit(db, "learning_loop", last_project)
    usage = _call(client, spanning_key, "learning_loop", {"view": "usage"})
    assert usage["resolved_project"] != last_project
    assert "project_id" in usage["resolved_project_note"]


def test_assign_role_names_the_target_agents_project(
        client, spanning_key, last_project, db):
    """The role change is on the named agent, which outranks the caller. The caller
    is registered in the sort-order project; only the target lives in the last one."""
    caller = _call(client, spanning_key, "register_agent", {"label": "first-sorted"})
    target = _call(client, spanning_key, "register_agent",
                   {"label": "lives-in-last", "project_id": last_project})
    assert caller["project_id"] != last_project
    assert target["project_id"] == last_project
    _rpc(client, spanning_key, "assign_role",
         {"target_agent_id": target["agent_id"], "role": "planner",
          "agent_id": caller["agent_id"]})
    _last_audit(db, "assign_role", last_project)


def test_request_prd_link_names_the_requesting_prd(
        client, spanning_key, prd, last_project, db):
    guess = _call(client, spanning_key, "get_backlog")["resolved_project"]
    assert guess != last_project
    other = _call(client, spanning_key, "create_prd",
                  {"project_id": guess, "title": "the other side"})
    requested = _call(client, spanning_key, "request_prd_link",
                      {"prd": prd["id"], "other_prd": other["id"],
                       "reason": "share the spec"})
    assert "resolved_project_note" not in requested
    _last_audit(db, "request_prd_link", last_project)


def test_decide_prd_link_names_the_receiving_side(
        client, spanning_key, prd, last_project, db):
    """The decision is written on the receiving project, which here sorts last —
    so a sort-order guess cannot pass for the right answer."""
    guess = _call(client, spanning_key, "get_backlog")["resolved_project"]
    home = _call(client, spanning_key, "create_prd",
                 {"project_id": guess, "title": "the requesting side"})
    requested = _call(client, spanning_key, "request_prd_link",
                      {"prd": home["id"], "other_prd": prd["id"],
                       "reason": "share the spec"})
    _rpc(client, spanning_key, "decide_prd_link",
         {"link": requested["id"], "decision": "decline", "reason": "not yet"})
    _last_audit(db, "decide_prd_link", last_project)


# ── a PRD is found the way its handler finds it (GRPH-2718) ───────────────────
#
# The second fix asked `keys.find` which project a `prd_id` names. The handlers ask
# `prd_svc.get_prd(…, project_ids=<scope>)`, which also answers to a bare number and to a
# stored id another project holds too. For those two refs the handler read the right PRD
# and the reply, the audit row and the metering still named the sort-order project.

def _plant_prd(db, project_id, number):
    """A PRD with a fixed number and a `PRD-<n>` stored id, as the console allocates them."""
    from app.models import Prd
    db.add(Prd(id=f"PRD-{number}", number=number, project_id=project_id, title="planted"))
    db.commit()
    return f"PRD-{number}"


@pytest.fixture()
def guess(client, spanning_key, last_project):
    """The project sort order picks for this key. Never the last one."""
    picked = _call(client, spanning_key, "get_backlog")["resolved_project"]
    assert picked != last_project
    return picked


def test_get_prd_by_bare_number_names_the_prds_project(
        client, spanning_key, last_project, db):
    """`789` is nobody's key, and inside the caller's projects it is one PRD's number."""
    _plant_prd(db, last_project, 789)
    out = _call(client, spanning_key, "get_prd", {"prd_id": "789"})
    assert out["project_id"] == last_project
    assert out.get("resolved_project", last_project) == last_project
    assert "resolved_project_note" not in out
    _last_audit(db, "get_prd", last_project)


def test_update_prd_by_a_stored_id_another_project_shares(
        client, spanning_key, last_project, db):
    """Two projects hold `PRD-790`, one of them outside this key. Box-wide the id names
    nothing; inside the key's write scope it names one PRD, and the write lands there."""
    from app.models import Project
    from app.services import keys

    db.add(Project(id="aaa-not-ours", name="aaa-not-ours", tag="NOTOURS"))
    db.commit()
    stored = _plant_prd(db, last_project, 790)
    _plant_prd(db, "aaa-not-ours", 790)
    assert keys.find(db, stored, "prd") is None, "the id has to be ambiguous box-wide"

    out = _call(client, spanning_key, "update_prd", {"prd_id": stored, "title": "renamed"})
    assert out["project_id"] == last_project
    assert out.get("resolved_project", last_project) == last_project
    assert "resolved_project_note" not in out
    _last_audit(db, "update_prd", last_project)


@pytest.mark.parametrize("tool,extra", [
    ("prd_coverage", {}),
    ("prd_acceptance", {"view": "completeness"}),
    ("request_rebaseline", {"reason_type": "learning", "reason": "found on the walk"}),
    ("submit_verdict", {"outcome": "accepted",
                        "citations": [{"kind": "intent", "ref": "Goals"}]}),
    ("close_prd", {"dispositions": []}),
])
def test_every_prd_tool_resolves_a_bare_number_like_get_prd(
        client, spanning_key, last_project, db, tool, extra):
    """Refused or not, the call was about the PRD in the last project and is audited
    there. `_rpc`, not `_call`: a draft PRD refuses a verdict, and that is not the point."""
    _plant_prd(db, last_project, 789)
    _rpc(client, spanning_key, tool, {"prd_id": "789", **extra})
    _last_audit(db, tool, last_project)


def test_a_number_two_of_the_keys_projects_hold_decides_nothing(
        client, spanning_key, last_project, guess, db):
    """Two hits is not a pick (GRPH-2674). The handler refuses the ref, and the refused
    call stays on the project the key resolved to rather than on either PRD's."""
    _plant_prd(db, last_project, 791)
    _plant_prd(db, guess, 791)
    refused = _rpc(client, spanning_key, "get_prd", {"prd_id": "791"})
    assert refused.get("isError"), refused
    _last_audit(db, "get_prd", guess)
