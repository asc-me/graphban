"""A PRD's reports read its own project's rows when another project holds its stored id.

Stored PRD ids are unique per project only (GRPH-2537). GRPH-2807 found `invalidate_approval`
deleting the other project's baseline; the reads around it had the same missing filter, and
`baseline_of` with no project returns whichever baseline is newest. So the other project is
always baselined LAST here, and every answer is compared with the one given before it existed.
"""
from __future__ import annotations

import pytest

from app.services import items as items_svc
from app.services import prds as prd_svc

SID = "PRD-9002"  # not a display key, so once shared the bare id names nobody
BODY = (
    "## Tokens\nTeal accent.\n\n### Acceptance\n- the accent is teal\n\n"
    "## Spacing\nEight point grid.\n\n### Acceptance\n- spacing snaps to the grid\n"
)
OTHER = "## Platypus\nIt swims.\n\n### Acceptance\n- it swims\n"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _prd(db, project_id, body):
    from app.models import Prd

    row = Prd(id=SID, number=9100, project_id=project_id, title="Shared", status="draft",
              version="v0.1", body=body, linked=[])
    db.add(row)
    db.commit()
    return row


@pytest.fixture()
def ours(db):
    prd = _prd(db, "core", BODY)
    prd_svc.freeze_baseline(db, prd)
    return prd


def _share(db):
    """The other project: its own body, two baselines, an answered grill and a walk item."""
    from app.models import GrillTurn, Project

    db.add(Project(id="other-holder", name="Other holder", tag="OTHR"))
    db.commit()
    theirs = _prd(db, "other-holder", OTHER)
    prd_svc.freeze_baseline(db, theirs)
    theirs.body = OTHER + "\n## Otter\nIt also swims.\n\n### Acceptance\n- it floats\n"
    db.commit()
    prd_svc.freeze_baseline(db, theirs)
    db.add(GrillTurn(prd_id=SID, project_id="other-holder", seq=1, role="user", text="Theirs."))
    db.commit()
    assert prd_svc.get_prd(db, SID) is None, "the id is not shared; nothing to prove"
    return theirs


def _item(db, project_id="core", **over):
    fields = dict(title="Build tokens", project_id=project_id, prd_id=SID, prd_section="Tokens",
                  status="done", evidence=[{"kind": "test", "detail": "ok"}])
    from app.models import Item

    number = 9500 + db.query(Item).count()
    row = Item(id=f"IT-{number}", number=number, **(fields | over))
    db.add(row)
    db.commit()
    return row


READS = {
    "baseline_drift": prd_svc.baseline_drift,
    "intent_diff": prd_svc.intent_diff,
    "completeness": prd_svc.completeness,
    "evidence_rollup": prd_svc.evidence_rollup,
    "close_report": prd_svc.close_report,
    "audit_brief": prd_svc.audit_brief,
    "audit_coverage": prd_svc.audit_coverage,
    "scope_drift": prd_svc.scope_drift,
    "dropped_intent": prd_svc.dropped_intent,
    "dropped_or_raise": lambda db, p: prd_svc._dropped_or_raise(db, p, ["Spacing"]),
    "validate_citation": lambda db, p: prd_svc.validate_citation(
        db, p, {"kind": "intent", "ref": "Spacing"}),
    "baseline_chain": lambda db, p: [v.id for v in prd_svc.baseline_chain(
        db, p.id, project_id=p.project_id)],
    "grill_state": lambda db, p: prd_svc.grill_state(db, p.id, project_id=p.project_id),
    "verdicts": lambda db, p: [v.id for v in prd_svc.verdicts(db, p)],
}


@pytest.mark.parametrize("name", READS)
def test_a_report_is_unchanged_by_another_holder_of_the_stored_id(db, ours, name):
    _item(db)
    prd_svc.classifications(db, ours)
    before = READS[name](db, ours)
    _share(db)
    assert READS[name](db, ours) == before


def test_a_pending_rebaseline_is_scoped_against_our_own_baseline(db, ours):
    _share(db)
    ours.body = BODY.replace("Teal accent.", "Navy accent.")
    ours.pending_rebaseline = {"reason_type": "correction", "reason": "colour", "requested_by": "x"}
    db.commit()
    assert prd_svc.rebaseline_scope(db, ours) == ["Tokens"]
    assert prd_svc.rebaseline_added_sections(db, ours) == []


def test_an_unbaselined_prd_does_not_borrow_the_other_projects_baseline(db):
    draft = _prd(db, "core", "## Tokens\nTeal accent.\n")
    _share(db)
    assert prd_svc.acceptance_outstanding(db, draft), "a first grill still owes its acceptance"
    with pytest.raises(ValueError, match="no baseline"):
        prd_svc._dropped_or_raise(db, draft, ["Tokens"])


def test_promotion_seeds_the_successor_from_our_own_baseline(db, ours):
    _share(db)
    successor = prd_svc.promote_to_prd(db, ours, ["Spacing"])
    assert "Eight point grid." in successor.body
    assert prd_svc.lineage(db, successor)["ancestors"][0]["id"] == ours.key
    filed = prd_svc.promote_to_item(db, ours, "Tokens")
    assert "Teal accent." in filed.description


def test_a_verdict_is_filed_on_the_project_it_judges(db, ours):
    theirs = _share(db)
    v = prd_svc.record_verdict(
        db, ours, outcome="pass", signed_by="auditor", section="Tokens",
        citations=[{"kind": "intent", "ref": "Tokens"}])
    assert v.project_id == "core"
    assert v.baseline_version == prd_svc.baseline_of(db, SID, project_id="core").version
    assert [x.id for x in prd_svc.verdicts(db, ours)] == [v.id]
    assert prd_svc.verdicts(db, theirs) == []


def test_classification_and_intent_hold_read_the_items_own_project(db, ours):
    from app.models import WorkClassification

    theirs = _share(db)
    mine = prd_svc.baseline_of(db, SID, project_id="core").version
    it = _item(db, status="in_progress", baseline_at_claim=mine)
    assert prd_svc.intent_hold(db, it) is None

    done = _item(db)
    row = prd_svc.classify_work(db, done)
    assert row is not None and row.baseline_version == mine
    # The other project's rebaseline neither stales our rows nor lists them as its own.
    assert prd_svc.mark_classifications_stale(db, theirs) == 0
    assert db.get(WorkClassification, row.id).stale is False
    assert done.key not in str(prd_svc.classifications(db, theirs))
    assert prd_svc.mark_classifications_stale(db, ours) == 0

    # Our own rebaseline does hold the item, and names what moved in our chain.
    ours.body = BODY.replace("Teal accent.", "Navy accent.")
    db.commit()
    prd_svc.freeze_baseline(db, ours)
    assert prd_svc.intent_hold(db, it)["sections_changed"] == ["Tokens"]


def test_decompose_does_not_reuse_the_other_projects_walk_item(db, ours):
    from app.services import links as links_svc

    theirs = _share(db)
    first = prd_svc._file_walk_item(db, theirs, ["a person walks it"], [], links_svc)
    mine = prd_svc._file_walk_item(db, ours, ["a person walks ours"], [], links_svc)
    assert first and mine and mine != first
    assert items_svc.get_item(db, mine).project_id == "core"


def test_linked_requests_are_our_own(db, ours):
    from app.models import PrdRequestLink, Request

    _share(db)
    req = db.query(Request).first()
    assert req is not None, "the seed lost its requests"
    db.add(PrdRequestLink(project_id="other-holder", prd_id=SID, request_id=req.id))
    db.commit()
    assert prd_svc.linked_requests(db, ours) == []


def test_lineage_lists_only_our_own_successors(db, ours):
    from app.models import Prd

    _share(db)
    db.add(Prd(id="PRD-9003", number=9101, project_id="other-holder", title="Theirs, next",
               status="draft", version="v0.1", body="## A\n", linked=[], supersedes_prd_id=SID))
    db.commit()
    assert "Theirs, next" not in str(prd_svc.lineage(db, ours))


def test_a_request_the_other_project_linked_is_still_suggested(db, ours):
    from app.models import PrdRequestLink, Request

    _share(db)
    before = prd_svc.request_suggestions(db, ours, threshold=-1.0)
    assert before["available"] and before["suggestions"]
    for req in db.query(Request).filter(Request.project_id == "core"):
        db.add(PrdRequestLink(project_id="other-holder", prd_id=SID, request_id=req.id))
    db.commit()
    assert prd_svc.request_suggestions(db, ours, threshold=-1.0) == before


@pytest.mark.parametrize("theirs_first", [True, False])
def test_what_moved_since_a_claim_is_read_from_our_own_chain(db, theirs_first):
    """Both chains hold a `v1.0`, so either order of rows can hand back the wrong one."""
    if theirs_first:
        from app.models import Project

        db.add(Project(id="other-holder", name="Other holder", tag="OTHR"))
        db.commit()
        prd_svc.freeze_baseline(db, _prd(db, "other-holder", OTHER))
    prd = _prd(db, "core", BODY)
    prd_svc.freeze_baseline(db, prd)
    if not theirs_first:
        _share(db)
    it = _item(db, status="in_progress", evidence=[], baseline_at_claim=prd_svc.baseline_of(
        db, SID, project_id="core").version)
    # Started on THEIR current baseline: counted as ours, it would read as covering Tokens.
    _item(db, project_id="other-holder", status="in_progress", evidence=[],
          baseline_at_claim=prd_svc.baseline_of(db, SID, project_id="other-holder").version)
    prd.body = BODY.replace("- the accent is teal", "- the accent is teal\n- the accent is bold")
    db.commit()
    prd_svc.freeze_baseline(db, prd)

    assert prd_svc.intent_hold(db, it)["sections_changed"] == ["Tokens"]
    held = prd_svc._held_section_clauses(db, prd, prd_svc.section_bodies(prd.body))
    assert [(h["clause"], h["items"]) for h in held] == [("the accent is bold", [it.key])]


def test_an_audit_brief_reports_our_own_baseline_history(db, ours):
    ours.body = BODY.replace("Teal accent.", "Navy accent.")
    db.commit()
    prd_svc.freeze_baseline(db, ours)
    before = prd_svc.audit_brief(db, ours)
    _share(db)
    assert prd_svc.audit_brief(db, ours) == before
