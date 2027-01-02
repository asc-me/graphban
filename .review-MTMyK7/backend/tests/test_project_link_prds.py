"""A draft PRD files across a project link, in either direction (GRPH-2914).

`create_prd(project_id=<other>)` writes a draft on the other project with where it came
from. The filing side reads it back and withdraws it until the receiving project takes it
up. It, or a project whose PRD is joined to it by an accepted PRD link, edits it until it
is approved (GRPH-3115). Neither grills, approves, decomposes or rebaselines it, and the
linked side reads no other PRD of the receiving project across the reverse direction.

Every case that is about reach runs both ways round: `out` files along the link (A→B, from
A), `back` files against it (from B).
"""
from dataclasses import dataclass

import pytest

from sqlalchemy import select

from app.db import SessionLocal
from app.models import ApiKey, Prd
from app.services import prds as prd_svc

from tests.test_project_link_reach import (
    _err, _events, _fix, _key, _ok, _prd, _register, world,
)
from tests.test_project_link_refusal_hint import _drop_membership, _hint
from tests.test_project_link_specs import _adopt, _cite, _propose

BODY = "## Problem\nThe link carries only fixes.\n\n## Goals\nCarry a spec.\n"
SCOPE = "outside this key's"
WAYS = ["out", "back"]


@dataclass
class Side:
    w: object
    home: str       # the project that files
    target: str     # the project that receives
    key: str        # the filing side's planner key
    key_id: str
    agent: str


def _side(client, auth, way, *, link=True):
    w = world(client, auth, link=link, source=f"Prd {way} Source", target=f"Prd {way} Target")
    home, target = (w.source, w.target) if way == "out" else (w.target, w.source)
    key, key_id = _key(client, auth, home)
    return Side(w, home, target, key, key_id, _register(client, key, "planner"))


def _file_prd(client, s, title="Scan categories", body=BODY):
    return _ok(client, s.key, "create_prd", {
        "project_id": s.target, "title": title, "body": body, "agent_id": s.agent,
    })


def _get(client, s, prd_id):
    return _ok(client, s.key, "get_prd", {"prd_id": prd_id, "agent_id": s.agent})


def _rest(client, auth, prd_id):
    r = client.get(f"/api/prds/{prd_id}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _receiver(client, auth, s):
    key, _key_id = _key(client, auth, s.target)
    return key, _register(client, key, "planner")


def _count(project_id):
    with SessionLocal() as db:
        return len(db.scalars(select(Prd).where(Prd.project_id == project_id)).all())


@pytest.mark.parametrize("way", WAYS)
def test_either_side_files_a_draft_with_provenance_and_both_ledgers(client, auth, way):
    s = _side(client, auth, way)
    filed = _file_prd(client, s)
    came_from = {"project_id": s.home, "agent_id": s.agent, "key_id": s.key_id}
    assert filed["project_id"] == s.target
    assert filed["status"] == "draft"
    assert filed["sections"] == ["Problem", "Goals"]
    assert filed["filed_from"] == came_from
    # The receiving project's own read says it too, over REST and over MCP.
    row = _rest(client, auth, filed["id"])
    assert row["filed_from"] == came_from
    assert row["status"] == "draft"
    key, agent = _receiver(client, auth, s)
    assert _ok(client, key, "get_prd", {
        "prd_id": filed["id"], "agent_id": agent})["filed_from"] == came_from

    for project_id in (s.home, s.target):
        events = [e for e in _events(project_id) if e["target_type"] == "prd"]
        assert len(events) == 1, events
        assert events[0]["actor_id"] == s.key_id
        assert events[0]["meta"].items() >= {
            "from_project_id": s.home, "to_project_id": s.target, "agent_id": s.agent}.items()

    # The key's person is not made the owner of a PRD in the other project.
    with SessionLocal() as db:
        stored = db.scalars(select(Prd).where(Prd.project_id == s.target)).one()
        assert stored.created_by is None


def test_a_prd_at_home_carries_no_provenance_and_keeps_its_owner(client, auth):
    s = _side(client, auth, "out")
    own = _ok(client, s.key, "create_prd", {
        "title": "Ours", "body": BODY, "agent_id": s.agent})
    assert own["project_id"] == s.home
    assert "filed_from" not in own
    assert "filed_from" not in _rest(client, auth, own["id"])
    assert _events(s.home) == []
    with SessionLocal() as db:
        stored = db.scalars(select(Prd).where(Prd.project_id == s.home)).one()
        assert stored.created_by == db.get(ApiKey, s.key_id).user_id


@pytest.mark.parametrize("way", WAYS)
def test_the_filing_side_reads_back_and_edits_until_it_is_taken_up(client, auth, way):
    s = _side(client, auth, way)
    prd_id = _file_prd(client, s)["id"]
    read = _get(client, s, prd_id)
    assert read["body"] == BODY
    assert read["filed_from"]["project_id"] == s.home

    _ok(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "section": "Goals", "body": "Carry a whole spec."})
    read = _get(client, s, prd_id)
    assert "Carry a whole spec." in read["body"]
    whole = "## Problem\nRewritten.\n"
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "body": whole})
    assert code == "validation" and "base_hash" in text
    edited = _ok(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "title": "Renamed", "body": whole,
        "base_hash": read["body_hash"]})
    assert edited["filed_from"]["project_id"] == s.home
    row = _rest(client, auth, prd_id)
    assert (row["title"], row["body"], row["status"]) == ("Renamed", whole, "draft")
    for project_id in (s.home, s.target):
        events = _events(project_id, "edit_through_link")
        assert len(events) == 2, events
        assert {e["meta"]["agent_id"] for e in events} == {s.agent}


def _grilled(client, auth, s, prd_id):
    key, agent = _receiver(client, auth, s)
    _ok(client, key, "answer_grill", {
        "prd_id": prd_id, "agent_id": agent, "answer": "Mobile is out of scope for v1."})


def _asked(client, auth, s, prd_id):
    """A grill round was put to the author and nothing is answered: still `draft`."""
    with SessionLocal() as db:
        row = db.scalars(select(Prd).where(Prd.project_id == s.target)).one()
        prd_svc.remember_grill_round(
            db, row.id, "1. What happens when the scan times out?", project_id=s.target)
        assert row.grill_round


def _turned(client, auth, s, prd_id):
    """A transcript turn exists while the status still reads `draft`."""
    with SessionLocal() as db:
        row = db.scalars(select(Prd).where(Prd.project_id == s.target)).one()
        prd_svc.append_grill_turn(db, row.id, role="agent", text="What is out of scope?",
                                  project_id=s.target)


def _approved(client, auth, s, prd_id):
    with SessionLocal() as db:
        db.scalars(select(Prd).where(Prd.project_id == s.target)).one().status = "approved"
        db.commit()


def _decomposed(client, auth, s, prd_id):
    r = client.post("/api/items", json={
        "title": "First slice", "project_id": s.target, "kind": "feature", "prd_id": prd_id,
    }, headers=auth)
    assert r.status_code == 201, r.text


def _rebaselined(client, auth, s, prd_id):
    """Approved once (a baseline exists), then reopened by request_rebaseline: `review`."""
    with SessionLocal() as db:
        row = db.scalars(select(Prd).where(Prd.project_id == s.target)).one()
        prd_svc.freeze_baseline(db, row)
        row.status = "review"
        db.commit()


def _closed(client, auth, s, prd_id):
    with SessionLocal() as db:
        row = db.scalars(select(Prd).where(Prd.project_id == s.target)).one()
        row.close_record = {"mode": "delivered", "closed_at": "2026-12-25T00:00:00"}
        row.status = "closed"
        db.commit()


TAKEN_UP = [_grilled, _asked, _turned, _decomposed]


@pytest.mark.parametrize("take_up", TAKEN_UP)
@pytest.mark.parametrize("way", WAYS)
def test_once_taken_up_the_filing_side_edits_one_section_with_a_current_hash(
        client, auth, way, take_up):
    """GRPH-3115: taken up is not frozen. Until approval, one section with `base_hash`."""
    s = _side(client, auth, way)
    prd_id = _file_prd(client, s)["id"]
    take_up(client, auth, s, prd_id)
    before = _rest(client, auth, prd_id)
    read = _get(client, s, prd_id)
    for change, says in (
        ({"body": "## Problem\nRewritten.\n", "base_hash": read["body_hash"]}, "whole-body"),
        ({"section": "Goals", "body": "must not land"}, "base_hash"),
        ({"withdraw": True}, "only the project that filed"),
    ):
        code, text = _err(client, s.key, "update_prd", {
            "prd_id": prd_id, "agent_id": s.agent, **change})
        assert code == "unauthorized", text
        assert "project_links.reach" in text and says in text, text
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "section": "Goals", "body": "must not land",
        "base_hash": "stale"})
    assert code == "conflict" and "changed since you read it" in text, text
    assert _rest(client, auth, prd_id) == before

    edited = _ok(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "section": "Goals",
        "body": "Carry a whole spec.", "base_hash": read["body_hash"], "title": "Renamed"})
    assert edited["title"] == "Renamed"
    row = _rest(client, auth, prd_id)
    assert row["body"].startswith("## Problem\nThe link carries only fixes.\n\n## Goals\n")
    assert "Carry a whole spec." in row["body"] and "Carry a spec." not in row["body"]
    assert row["status"] == before["status"]


@pytest.mark.parametrize("freeze", [_approved, _closed, _rebaselined])
@pytest.mark.parametrize("way", WAYS)
def test_an_approved_closed_or_rebaselined_prd_refuses_the_edit(client, auth, way, freeze):
    s = _side(client, auth, way)
    prd_id = _file_prd(client, s)["id"]
    freeze(client, auth, s, prd_id)
    before = _rest(client, auth, prd_id)
    read = _get(client, s, prd_id)
    for change in ({"title": "must not land"}, {"withdraw": True},
                   {"section": "Goals", "body": "must not land",
                    "base_hash": read["body_hash"]}):
        code, text = _err(client, s.key, "update_prd", {
            "prd_id": prd_id, "agent_id": s.agent, **change})
        assert code == "unauthorized", text
        assert "project_links.reach" in text
        assert "until it is approved" in text and "fix" in text and "new PRD" in text, text
    assert _rest(client, auth, prd_id) == before
    assert _events(s.target, "edit_through_link") == []


@pytest.mark.parametrize("way", WAYS)
def test_withdraw_closes_the_draft_and_writes_both_ledgers(client, auth, way):
    s = _side(client, auth, way)
    prd_id = _file_prd(client, s)["id"]
    taken = _ok(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "title": "Taken back", "withdraw": True})
    assert taken["status"] == "closed"
    assert taken["title"] == "Taken back"
    assert taken["filed_from"]["withdrawn"] is True
    row = _rest(client, auth, prd_id)
    assert row["status"] == "closed" and row["closed_at"]
    assert row["filed_from"]["withdrawn"] is True
    for project_id in (s.home, s.target):
        events = _events(project_id, "withdraw_through_link")
        assert len(events) == 1, events
        assert events[0]["target_type"] == "prd"
        assert events[0]["meta"]["agent_id"] == s.agent

    # Taken back is final: no second withdraw, no edit, and the grill cannot reopen it.
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "withdraw": True})
    assert code == "unauthorized" and "withdrawn one" in text, text
    assert len(_events(s.target, "withdraw_through_link")) == 1
    _grilled(client, auth, s, prd_id)
    assert _rest(client, auth, prd_id)["status"] == "closed"


def test_withdraw_at_home_is_refused_and_writes_nothing(client, auth):
    s = _side(client, auth, "out")
    prd_id = _file_prd(client, s)["id"]
    key, agent = _receiver(client, auth, s)
    code, text = _err(client, key, "update_prd", {
        "prd_id": prd_id, "agent_id": agent, "withdraw": True, "title": "must not land"})
    assert code == "validation", text
    assert "withdraw only applies to a PRD" in text
    row = _rest(client, auth, prd_id)
    assert row["status"] == "draft" and row["title"] == "Scan categories"


@pytest.mark.parametrize("way", WAYS)
def test_the_filing_side_never_grills_approves_or_decomposes(client, auth, way):
    s = _side(client, auth, way)
    prd_id = _file_prd(client, s)["id"]
    before = _rest(client, auth, prd_id)
    for status in ("draft", "review", "approved"):
        code, text = _err(client, s.key, "update_prd", {
            "prd_id": prd_id, "agent_id": s.agent, "status": status, "title": "must not land"})
        assert code == "unauthorized", text
        assert "never sets status" in text
    for tool, extra in (
        ("grill_prd", {}),
        ("answer_grill", {"answer": "Mobile is out."}),
        ("decompose_prd", {"create": True}),
        ("decompose_prd", {}),
        ("request_rebaseline", {"reason_type": "learning", "reason": "we learned"}),
        ("close_prd", {"dispositions": []}),
    ):
        for named in ({}, {"project_id": s.target}):
            code, text = _err(client, s.key, tool, {
                "prd_id": prd_id, "agent_id": s.agent, **extra, **named})
            assert code == "unauthorized", (tool, text)
    assert _rest(client, auth, prd_id) == before
    with SessionLocal() as db:
        row = db.scalars(select(Prd).where(Prd.project_id == s.target)).one()
        assert prd_svc.taken_up(db, row) is False


def test_the_receiving_project_grills_the_prd_it_was_sent(client, auth):
    s = _side(client, auth, "back")
    prd_id = _file_prd(client, s)["id"]
    _grilled(client, auth, s, prd_id)
    assert _rest(client, auth, prd_id)["status"] == "review"
    # The filing side still reads it once it has moved.
    assert _get(client, s, prd_id)["status"] == "review"


def test_the_linked_side_reads_nothing_else_of_the_receiving_project(client, auth):
    s = _side(client, auth, "back")
    ours = _file_prd(client, s)["id"]
    theirs = _ok(client, s.w.planner_key, "create_prd", {
        "title": "Teal gate", "body": "## Secret\nthe teal gate\n", "agent_id": s.w.planner})["id"]
    code, text = _err(client, s.key, "get_prd", {"prd_id": theirs, "agent_id": s.agent})
    assert code == "unauthorized", text
    assert ("read_prds" in text or SCOPE in text) and "teal gate" not in text
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": theirs, "agent_id": s.agent, "title": "must not land"})
    assert code == "unauthorized" and "did not file" in text, text
    assert _rest(client, auth, theirs)["title"] == "Teal gate"

    for tool, args in (
        ("prd_coverage", {"prd_id": theirs}),
        ("prd_acceptance", {"prd_id": theirs, "view": "completeness"}),
        ("search_items", {"project_id": s.target}),
        ("get_backlog", {"project_id": s.target}),
        ("search_docs", {"project_id": s.target, "query": "teal"}),
    ):
        code, text = _err(client, s.key, tool, {"agent_id": s.agent, **args})
        assert code == "unauthorized", (tool, text)
    item = _ok(client, s.w.worker_key, "create_item", {
        "title": "Their own", "kind": "feature", "agent_id": s.w.worker})
    code, text = _err(client, s.key, "get_item_details", {"id": item["id"], "agent_id": s.agent})
    assert code == "unauthorized", text

    # The receiving project's documents on the filed PRD are its own. Absent, not empty.
    key, agent = _receiver(client, auth, s)
    _ok(client, key, "put_document", {
        "kind": "reference", "title": "Teal review", "body": "internal", "prd_id": ours,
        "agent_id": agent})
    assert _ok(client, key, "get_prd", {
        "prd_id": ours, "agent_id": agent})["reference_documents"]
    assert "reference_documents" not in _get(client, s, ours)


def test_a_prd_the_linking_side_did_not_file_is_read_and_not_edited(client, auth):
    """Along the link A reads B's PRDs (GRPH-2577); it still edits only its own filing."""
    s = _side(client, auth, "out")
    theirs = _prd(client, auth, s.target, status="draft")
    assert _get(client, s, theirs)["status"] == "draft"
    for change in ({"title": "must not land"}, {"withdraw": True}):
        code, text = _err(client, s.key, "update_prd", {
            "prd_id": theirs, "agent_id": s.agent, **change})
        assert code == "unauthorized" and "did not file" in text, text
    row = _rest(client, auth, theirs)
    assert row["title"] == "Teal gate" and row["status"] == "draft"


@pytest.mark.parametrize("way", WAYS)
def test_without_a_link_the_call_is_refused_and_the_hint_names_prd_filing(client, auth, way):
    s = _side(client, auth, way, link=False)
    args = {"project_id": s.target, "title": "No road", "body": BODY, "agent_id": s.agent}
    code, message, hint = _hint(client, s.key, "create_prd", args)
    assert code == "unauthorized"
    assert message == (f"project {s.target!r} is outside this key's write scope "
                       f"(in scope: {s.home})")
    assert "allows create_prd" in hint and "create_project_link" in hint
    assert _count(s.target) == 0

    # Someone who cannot write the target learns nothing about it, as today.
    _drop_membership(client, auth, s.target)
    code, again, hint = _hint(client, s.key, "create_prd", args)
    assert (code, again) == ("unauthorized", message)
    assert hint is None or s.target not in hint


@pytest.mark.parametrize("way", WAYS)
def test_a_removed_link_refuses_the_filing_the_read_and_the_edit(client, auth, way):
    s = _side(client, auth, way)
    prd_id = _file_prd(client, s)["id"]
    _ok(client, s.w.planner_key, "remove_project_link", {
        "to_project_id": s.w.target, "agent_id": s.w.planner})
    gone = f"the link from {s.w.source} to {s.w.target} is gone"
    code, text = _err(client, s.key, "create_prd", {
        "project_id": s.target, "title": "After", "body": BODY, "agent_id": s.agent})
    assert code == "unauthorized" and gone in text, text
    code, text = _err(client, s.key, "get_prd", {"prd_id": prd_id, "agent_id": s.agent})
    assert code == "unauthorized" and gone in text, text
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "title": "must not land"})
    assert code == "unauthorized" and SCOPE in text, text
    assert _count(s.target) == 1
    assert _rest(client, auth, prd_id)["title"] == "Scan categories"


@pytest.mark.parametrize("way", WAYS)
def test_a_refusal_across_a_live_link_says_a_prd_can_be_filed(client, auth, way):
    s = _side(client, auth, way)
    _code, _message, hint = _hint(client, s.key, "decompose_prd", {
        "project_id": s.target, "prd_id": _file_prd(client, s)["id"], "agent_id": s.agent})
    assert "create_prd" in hint
    assert "until it is approved" in hint and "accepted PRD link" in hint
    assert "request_rebaseline" in hint


def test_a_feature_filed_back_is_told_to_send_a_prd(client, auth):
    s = _side(client, auth, "back")
    _code, message, hint = _hint(client, s.key, "create_item", {
        "project_id": s.target, "title": "Six categories", "kind": "feature",
        "agent_id": s.agent})
    assert "file only a fix" in message
    assert "work bigger than a fix is a PRD" in hint


def test_the_reach_rule_names_prd_filing():
    from app.services.rules import RULES
    text = next(r for r in RULES if r.id == "project_links.reach")
    assert "PRD can be filed in either direction with create_prd" in str(text)
    assert "accepted PRD link" in str(text) and "until it is approved" in str(text)


def test_an_adopted_rule_that_excludes_filing_refuses_the_prd(client, auth):
    s = _side(client, auth, "out")
    prd_id = _file_prd(client, s)["id"]
    cite = _cite(client, s.w)
    proposal = _propose(client, s.w, cite, slug="nofile", allow=["read", "note"])
    _adopt(client, auth, s.home, proposal["id"], "filing across this link is the relay")
    code, text = _err(client, s.key, "create_prd", {
        "project_id": s.target, "title": "After the rule", "agent_id": s.agent})
    assert code == "unauthorized" and "custom.nofile" in text, text
    assert "does not allow file" in text
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "title": "must not land"})
    assert "custom.nofile" in text and "does not allow edit" in text, text
    assert _count(s.target) == 1


def test_an_archived_project_takes_no_filed_prd(client, auth):
    s = _side(client, auth, "out")
    prd_id = _file_prd(client, s)["id"]
    r = client.post(f"/api/projects/{s.target}/archive", json={"reason": "put away"}, headers=auth)
    assert r.status_code == 200, r.text
    for tool, args in (("create_prd", {"project_id": s.target, "title": "Late"}),
                       ("update_prd", {"prd_id": prd_id, "title": "Late"})):
        _code, text = _err(client, s.key, tool, {"agent_id": s.agent, **args})
        assert "is archived" in text, (tool, text)
    assert _count(s.target) == 1


def test_a_fix_still_files_back_beside_a_prd(client, auth):
    s = _side(client, auth, "back")
    _file_prd(client, s)
    client.post(f"/api/projects/{s.target}/line", json={"title": "Maintenance"}, headers=auth)
    fix = _ok(client, s.key, "create_item", {
        "project_id": s.target, "agent_id": s.agent,
        **_fix("Small one", "backend/app/security/authz.py")})
    assert fix["filed_from"]["project_id"] == s.home


# ---- GRPH-3115: a PRD joined by an accepted PRD link is edited until approval ----------

def _joined(client, auth, s, status="accepted", *, prd_status="review"):
    """A PRD of the receiving project's own (no `filed_from`), joined to one of the filing
    side's by a PRD link in `status`; `None` writes no PRD link at all."""
    import uuid

    from app.models import PrdLink

    theirs = _prd(client, auth, s.target, status="draft", body=BODY)
    ours = _ok(client, s.key, "create_prd", {"title": "Ours", "body": BODY, "agent_id": s.agent})
    with SessionLocal() as db:
        far = db.scalars(select(Prd).where(Prd.project_id == s.target)).one()
        near = db.scalars(select(Prd).where(Prd.project_id == s.home)).one()
        assert ours["id"] == near.key and far.filed_from_project_id is None
        far.status = prd_status
        if status is not None:
            db.add(PrdLink(id="plk_" + uuid.uuid4().hex[:12], prd_a_id=far.id, prd_b_id=near.id,
                           project_a_id=s.target, project_b_id=s.home, status=status))
        db.commit()
    return theirs


@pytest.mark.parametrize("way", WAYS)
def test_a_prd_joined_by_an_accepted_prd_link_is_edited_before_approval(client, auth, way):
    s = _side(client, auth, way)
    prd_id = _joined(client, auth, s)
    read = _get(client, s, prd_id)
    assert read["status"] == "review" and "filed_from" not in read
    _ok(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "section": "Goals",
        "body": "Carry a joined spec.", "base_hash": read["body_hash"]})
    row = _rest(client, auth, prd_id)
    assert "Carry a joined spec." in row["body"] and row["status"] == "review"

    # One event on each ledger naming both projects and this agent, with no `filed_from`.
    with SessionLocal() as db:
        stored = db.scalars(select(Prd).where(Prd.project_id == s.target)).one().id
    for project_id in (s.home, s.target):
        events = _events(project_id, "edit_through_link")
        assert len(events) == 1, events
        assert events[0]["target_type"] == "prd" and events[0]["target_id"] == stored
        assert events[0]["actor_id"] == s.key_id
        assert events[0]["meta"].items() >= {
            "from_project_id": s.home, "to_project_id": s.target, "agent_id": s.agent}.items()

    # Joined is not filed: no withdraw, and never a status or a body beside one.
    for change, says in (({"withdraw": True}, "only the project that filed"),
                         ({"status": "draft", "section": "Goals", "body": "must not land",
                           "base_hash": read["body_hash"]}, "never sets status")):
        code, text = _err(client, s.key, "update_prd", {
            "prd_id": prd_id, "agent_id": s.agent, **change})
        assert code == "unauthorized" and says in text, text
    assert _rest(client, auth, prd_id)["body"] == row["body"]
    assert len(_events(s.target, "edit_through_link")) == 1


@pytest.mark.parametrize("status", ["pending", "declined", "unlinked", None])
@pytest.mark.parametrize("way", WAYS)
def test_a_prd_link_that_is_not_accepted_gives_no_edit(client, auth, way, status):
    s = _side(client, auth, way)
    prd_id = _joined(client, auth, s, status, prd_status="draft")
    before = _rest(client, auth, prd_id)
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "title": "must not land"})
    assert code == "unauthorized", text
    assert "did not file" in text or SCOPE in text, text
    assert _rest(client, auth, prd_id) == before
    assert _events(s.target, "edit_through_link") == []


@pytest.mark.parametrize("way", WAYS)
def test_an_accepted_prd_link_without_the_project_link_gives_no_edit(client, auth, way):
    s = _side(client, auth, way)
    prd_id = _joined(client, auth, s)
    _ok(client, s.w.planner_key, "remove_project_link", {
        "to_project_id": s.w.target, "agent_id": s.w.planner})
    before = _rest(client, auth, prd_id)
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "title": "must not land"})
    assert code == "unauthorized" and SCOPE in text, text
    assert _rest(client, auth, prd_id) == before


@pytest.mark.parametrize("way", WAYS)
def test_an_approved_prd_joined_by_a_prd_link_refuses_the_edit(client, auth, way):
    s = _side(client, auth, way)
    prd_id = _joined(client, auth, s, prd_status="approved")
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "title": "must not land"})
    assert code == "unauthorized" and "until it is approved" in text, text
    assert _rest(client, auth, prd_id)["title"] == "Teal gate"


def test_an_adopted_rule_that_excludes_edit_refuses_a_joined_prd(client, auth):
    s = _side(client, auth, "out")
    prd_id = _joined(client, auth, s)
    cite = _cite(client, s.w)
    proposal = _propose(client, s.w, cite, slug="noedit", allow=["read", "file", "note"])
    _adopt(client, auth, s.home, proposal["id"], "edits across this link go through a person")
    code, text = _err(client, s.key, "update_prd", {
        "prd_id": prd_id, "agent_id": s.agent, "title": "must not land"})
    assert "custom.noedit" in text and "does not allow edit" in text, text
    assert _rest(client, auth, prd_id)["title"] == "Teal gate"
