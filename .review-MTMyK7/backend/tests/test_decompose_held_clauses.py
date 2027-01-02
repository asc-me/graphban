"""A rebaseline that adds acceptance to a covered section is not "nothing to file" (GRPH-2573).

An open item covers its section, so decompose proposes no follow-up (GRPH-2036) and the
item's description keeps the clauses it was filed with. After a rebaseline those new
clauses are on no item, and the dry run used to return empty proposals, unassigned,
unfiled and superseded. A planner reading that leaves the acceptance unbuilt, and the
drain rebuilds the held item against the old text.

The new clauses come back in `unfiled_section_clauses`, and `items` names the covering
item whose section changed under its intent hold. A section whose current clauses are
all on items still reports nothing.

An open item that was never stamped does not cover the section (GRPH-2605). P129's
build item was `blocked` on v1.2, and a decision item on the same section had never
been claimed. The dry run read that silence as "the section is covered" and listed
nothing. An item stamped against the current baseline still covers it.
"""
import pytest

from app.services import items as items_svc
from app.services import prds as prd_svc

_SECTION = "Renumbering"
_OLD = "a project keeps the ids it already issued"
_NEW = "an unlinked box never rewrites a prd id"
_NEW_2 = "two linked projects on one box can each hold a prd with the same number"


def _body(section_text: str) -> str:
    return f"# Ids\n\n## {_SECTION}\n{section_text}\n"


_V1 = (
    "Each project numbers its own PRDs in `backend/app/services/prds.py`.\n\n"
    f"Acceptance:\n- {_OLD}"
)
_V2 = (
    "Each project numbers its own PRDs in `backend/app/services/prds.py`.\n\n"
    "Acceptance:\n"
    f"- {_OLD}\n"
    f"- {_NEW}\n"
    f"- {_NEW_2}"
)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _approve(db, prd):
    window = prd_svc.grill_window(db, prd.id)
    prior = prd_svc.grill_history(db, prd.id, since=window)
    prd_svc.record_grill_turns(db, prd.id, prior + [
        {"role": "user", "text": f"Answer, round {len(prd_svc.baseline_chain(db, prd.id))}."}])
    for name in prd_svc.DIMENSIONS:
        prd_svc.set_dimension(db, prd.id, name, "resolved")
    return prd_svc.sync_status(db, prd)


def _rebaseline(db, prd, body):
    prd_svc.request_rebaseline(
        db, prd, reason_type="learning", reason="The stored id has to be rewritten.",
        requested_by="agent:one")
    prd_svc.update_prd(db, prd.id, body=body)
    return _approve(db, prd)


@pytest.fixture()
def held(db, monkeypatch):
    """v1.0 filed and claimed; v1.1 adds two clauses the item's description does not carry."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = _approve(db, prd_svc.create_prd(
        db, title="Ids", project_id="core", body=_body(_V1)))
    item = items_svc.create_item(
        db, title="Implement: Renumbering", project_id="core",
        prd_id=prd.id, prd_section=_SECTION,
        description=f"## Acceptance\n- {_OLD}\n")
    items_svc.claim_item(db, item.id, "agent:two")
    db.refresh(item)
    _rebaseline(db, prd, _body(_V2))
    db.refresh(prd)
    db.refresh(item)
    return db, prd, item


def _dry(db, prd):
    db.expire_all()
    return prd_svc.decompose(db, db.get(type(prd), prd.id), create=False)


def test_a_clause_added_under_a_held_section_is_unfiled_and_names_the_item(held):
    db, prd, item = held
    hold = prd_svc.intent_hold(db, item)
    assert hold is not None and hold["section_affected"] is True
    assert hold["started_against"] == "v1.0" and hold["baseline_version"] == "v1.1"

    out = _dry(db, prd)
    assert out["proposals"] == []
    assert out["unassigned_clauses"] == []
    assert out["superseded"] == []
    by_clause = {u["clause"]: u for u in out["unfiled_section_clauses"]}
    assert set(by_clause) == {_NEW, _NEW_2}
    for clause in (_NEW, _NEW_2):
        assert by_clause[clause] == {
            "clause": clause, "sections": [_SECTION], "items": [item.key]}
    assert _OLD not in by_clause

    from app.services.assistant_tools import _decompose_leftovers
    text = " ".join(_decompose_leftovers(out))
    assert _NEW in text and _NEW_2 in text
    assert item.key in text
    assert "held by" in text
    assert "fully tracked" not in text


def test_a_clause_already_on_the_item_reports_nothing(held):
    db, prd, item = held
    item.description = f"## Acceptance\n- {_OLD}\n- {_NEW}\n- {_NEW_2}\n"
    db.commit()

    out = _dry(db, prd)
    assert out["proposals"] == []
    assert out["unfiled_section_clauses"] == []
    assert out["unassigned_clauses"] == []


def test_a_prose_only_rebaseline_reports_nothing(db, monkeypatch):
    """The section moved, so the hold names it, and every clause is still the one it was filed with."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = _approve(db, prd_svc.create_prd(
        db, title="Ids", project_id="core", body=_body(_V1)))
    item = items_svc.create_item(
        db, title="Implement: Renumbering", project_id="core",
        prd_id=prd.id, prd_section=_SECTION,
        description=f"## Acceptance\n- {_OLD}\n")
    items_svc.claim_item(db, item.id, "agent:two")
    edited = _V1.replace("numbers its own", "numbers only its own")
    _rebaseline(db, prd, _body(edited))
    db.refresh(item)
    assert prd_svc.intent_hold(db, item)["section_affected"] is True

    out = _dry(db, prd)
    assert out["proposals"] == []
    assert out["unfiled_section_clauses"] == []


def _hold_then(db, item, status):
    """Claim, so the start baseline is stamped, then leave the item in `status`."""
    items_svc.claim_item(db, item.id, "agent:two")
    if status == "in_progress":
        db.refresh(item)
        return item
    released = items_svc.release_item(db, item.id, "agent:two", to_status=status)
    assert released is not None and released.status == status
    return released


@pytest.mark.parametrize("status", ["blocked", "backlog", "next", "in_progress"])
def test_an_unstamped_item_does_not_hide_clauses_a_held_item_missed(db, monkeypatch, status):
    """P129: the build item holds an older baseline, and a never-claimed item shares the section.

    The decision item's description overlaps the new clause in words and does not
    carry it. Each new clause is unfiled and names the held item.
    """
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = _approve(db, prd_svc.create_prd(
        db, title="Ids", project_id="core", body=_body(_V1)))
    item = items_svc.create_item(
        db, title="Implement: Renumbering", project_id="core",
        prd_id=prd.id, prd_section=_SECTION,
        description=f"## Acceptance\n- {_OLD}\n")
    item = _hold_then(db, item, status)
    # Filed before the rebaseline, never claimed: no start stamp. Words from the
    # new clause sit in the prose, which is not the clause being on the item.
    sibling = items_svc.create_item(
        db, title="Decide: numbering", project_id="core", status="blocked",
        prd_id=prd.id, prd_section=_SECTION,
        description=(
            "Two linked projects came up while numbering was discussed.\n\n"
            "## Acceptance\n- a person has chosen one option\n"))
    assert sibling.baseline_at_claim is None
    _rebaseline(db, prd, _body(_V2))
    db.refresh(item)
    db.refresh(sibling)

    hold = prd_svc.intent_hold(db, item)
    assert hold is not None and hold["section_affected"] is True
    assert hold["started_against"] == "v1.0" and hold["baseline_version"] == "v1.1"
    assert prd_svc.intent_hold(db, sibling) is None

    out = _dry(db, prd)
    assert out["proposals"] == []
    assert out["unassigned_clauses"] == []
    assert out["superseded"] == []
    by_clause = {u["clause"]: u for u in out["unfiled_section_clauses"]}
    assert set(by_clause) == {_NEW, _NEW_2}
    for clause in (_NEW, _NEW_2):
        assert by_clause[clause] == {
            "clause": clause, "sections": [_SECTION], "items": [item.key]}

    from app.services.assistant_tools import _decompose_leftovers
    text = " ".join(_decompose_leftovers(out))
    assert _NEW in text and _NEW_2 in text
    assert item.key in text and sibling.key not in text
    assert "held by" in text


def test_an_item_stamped_on_the_current_baseline_still_covers_the_section(db, monkeypatch):
    """GRPH-2036 holds when someone actually started against the text the rebaseline froze."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = _approve(db, prd_svc.create_prd(
        db, title="Ids", project_id="core", body=_body(_V1)))
    older = items_svc.create_item(
        db, title="Implement: Renumbering", project_id="core",
        prd_id=prd.id, prd_section=_SECTION,
        description=f"## Acceptance\n- {_OLD}\n")
    older = _hold_then(db, older, "blocked")
    prd = _rebaseline(db, prd, _body(_V2))
    later = items_svc.create_item(
        db, title="Implement: Renumbering, continued", project_id="core",
        prd_id=prd.id, prd_section=_SECTION,
        description=f"## Acceptance\n- {_OLD}\n")
    items_svc.claim_item(db, later.id, "agent:three")
    db.refresh(later)
    assert later.baseline_at_claim == "v1.1"
    assert prd_svc.intent_hold(db, later) is None
    assert prd_svc.intent_hold(db, older)["section_affected"] is True

    out = _dry(db, prd)
    assert out["proposals"] == []
    assert out["unfiled_section_clauses"] == []
    assert out["unassigned_clauses"] == []


def test_an_edit_without_a_rebaseline_still_covers_the_open_item(db, monkeypatch):
    """GRPH-2036: an open item with no hold can be re-read. No rebaseline, no unfiled clause."""
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = _approve(db, prd_svc.create_prd(
        db, title="Ids", project_id="core", body=_body(_V1)))
    item = items_svc.create_item(
        db, title="Implement: Renumbering", project_id="core",
        prd_id=prd.id, prd_section=_SECTION,
        description=f"## Acceptance\n- {_OLD}\n")
    items_svc.claim_item(db, item.id, "agent:two")
    db.refresh(item)
    prd.body = _body(_V2)
    db.commit()
    assert prd_svc.intent_hold(db, item) is None

    out = _dry(db, prd)
    assert out["proposals"] == []
    assert out["unfiled_section_clauses"] == []
