"""An oversized section is never filed whole and unblocked (GRPH-2329).

On GRPH-P119 the dry run reported two sections `oversized` with three `sub_items` each and
an empty `split_refused`. `decompose create:true`, called without `splits`, then filed each
section as ONE backlog item: unblocked, unsplit, and not the refused-oversized item the
resplit path (GRPH-2305) recognises. The pieces the dry run offered are what create files
when the caller names none. A rerun then listed clauses the filed items already carry under
`unassigned_clauses`.
"""
import pytest

from app.db import SessionLocal
from app.models import Item, Prd
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

_S1 = "7. S1 — Per-job decider resolution"
_S2 = "8. S2 — Grill grading"
_PIECES = ["Resolution and store", "Provider page"]
# Three trees, so the section is oversized and decompose offers the two pieces.
_TPS = {_S1: ["backend/app/decider.py", "fleet/gbfleet/decider.py",
              "web/src/features/providers/Page.tsx"],
        _S2: ["backend/app/grill.py"]}

_BODY = (
    "# Decider\n\n"
    f"## {_S1}\n"
    "### Resolution and store\n"
    "resolve the decider in `backend/app/decider.py` and `fleet/gbfleet/decider.py`\n"
    "### Provider page\nshow it on `web/src/features/providers/Page.tsx`\n\n"
    f"## {_S2}\nGrade each grill answer in `backend/app/grill.py`.\n\n"
    "## Acceptance\n"
    "### Resolution and store\n- a job resolves its decider\n"
    "### Provider page\n- the provider page names the decider\n"
    f"### {_S2}\n- a grill answer is graded\n"
)


@pytest.fixture()
def setup(client, auth):
    prd = client.post("/api/prds", json={"title": "Decider", "body": _BODY,
                                         "project_id": "core"}, headers=auth).json()
    db = SessionLocal()
    yield db, prd["id"]
    db.close()


def _decompose(db, prd_id, **kw):
    db.expire_all()
    return prd_svc.decompose(db, db.get(Prd, prd_id), **kw)


def test_create_without_splits_files_the_offered_pieces_not_the_whole_section(setup):
    db, prd_id = setup
    dry = {p["section"]: p for p in _decompose(db, prd_id, touchpoints=_TPS)["proposals"]}
    assert dry[_S1]["oversized"] is True and dry[_S1]["split_refused"] == ""
    assert [s["heading"] for s in dry[_S1]["sub_items"]] == _PIECES

    approve_id(prd_id)
    made = _decompose(db, prd_id, create=True, touchpoints=_TPS)
    filed = [db.get(Item, i) for i in made["created"]]
    s1 = sorted(it.title for it in filed if it.prd_section == _S1)
    assert f"Implement: {_S1}" not in s1
    assert s1 == sorted(f"Implement: {_S1} — {h}" for h in _PIECES)
    # The section that was not oversized is still one item.
    assert [it.title for it in filed if it.prd_section == _S2] == [f"Implement: {_S2}"]
    # Each piece carries its own clause, and no item carries the whole section.
    by_title = {it.title: it.description or "" for it in filed}
    assert "a job resolves its decider" in by_title[f"Implement: {_S1} — Resolution and store"]
    assert "a job resolves its decider" not in by_title[f"Implement: {_S1} — Provider page"]
    assert made["unfiled_pieces"] == []


def test_create_with_a_partial_split_still_files_only_what_was_named_plus_remainder(setup):
    """Naming pieces keeps working as before: the named piece and a remainder."""
    db, prd_id = setup
    approve_id(prd_id)
    made = _decompose(db, prd_id, create=True, touchpoints=_TPS,
                      splits={_S1: [_PIECES[0]]})
    titles = [db.get(Item, i).title for i in made["created"]]
    assert f"Implement: {_S1} — {_PIECES[0]}" in titles
    assert f"Implement: {_S1}" not in titles
    assert [r["headings"] for r in made["split_remainders"]] == [[_PIECES[1]]]


def test_a_rerun_on_a_covered_prd_lists_no_clause_a_filed_item_carries(setup):
    db, prd_id = setup
    approve_id(prd_id)
    first = _decompose(db, prd_id, create=True, touchpoints=_TPS)
    assert first["created"]
    again = _decompose(db, prd_id, create=True, touchpoints=_TPS)
    assert again["created"] == []
    assert again["proposals"] == []
    assert again["unassigned_clauses"] == []



# Trimmed from GRPH-P119: Home's acceptance is grouped under its piece headings, and the
# clauses share too few words with Home's prose for word overlap to place them.
_HOME = "Home graduates out of onboarding"
_BADGES = "Sidebar badges ask for action"
_P119 = (
    "# Point people at what needs them\n\n"
    f"## {_HOME}\n\n"
    "### Established and the Waiting on you row\n\n"
    "A project is established when it has a reported machine, more than 20 items, and "
    "at least one independent sign-off. Home opens with a \"Waiting on you\" row: items "
    "waiting in Triage, review-unsigned items, stalled drains and memory to decide. Each "
    "shows a count and links to its page. A zero count is shown as zero, not hidden.\n\n"
    "Files: `backend/app/services/setup.py`, `web/src/features/projecthome/ProjectHome.tsx`.\n\n"
    "### Recent activity\n\n"
    "Recent activity rows show actor, verb, item title and relative time. Dot colour "
    "encodes event kind, with a legend.\n\n"
    "Files: `web/src/features/projecthome/ProjectHome.tsx`.\n\n"
    "### Box health\n\n"
    "Box banners (HTTPS trust, stale machine report, agent connection) collapse into one "
    "\"Box health\" line with a count that expands on click.\n\n"
    "Files: `web/src/components/shell/AppFrame.tsx`.\n\n"
    f"## {_BADGES}\n\n"
    "- Badges appear only on Triage (waiting), Memory (to decide) and the review-unsigned "
    "count.\n\n"
    "Files: `web/src/components/shell/LeftNav.tsx`.\n\n"
    "## Acceptance\n\n"
    "### Established and the Waiting on you row\n\n"
    "- An established project's Home renders the \"Waiting on you\" row first.\n"
    "- Each \"Waiting on you\" count equals its page's own count and links to that page, "
    "and a zero renders as 0.\n\n"
    "### Recent activity\n\n"
    "- Recent activity rows render actor, verb, item title and relative time, and a "
    "legend names every dot colour used.\n\n"
    "### Box health\n\n"
    "- Box banners render as one \"Box health\" line with a count; clicking expands the "
    "individual notices.\n\n"
    f"### {_BADGES}\n\n"
    "- Only Triage, Memory and review-unsigned carry numeric badges.\n"
)


def test_a_rerun_after_a_cut_off_create_lists_no_clause_the_filed_pieces_carry(client, auth):
    """P119's first create timed out after filing Home's pieces; the retry then listed
    Home's piece clauses under `unassigned_clauses` although its filed items carry them."""
    prd = client.post("/api/prds", json={"title": "P119", "body": _P119,
                                         "project_id": "core"}, headers=auth).json()
    db = SessionLocal()
    try:
        prd_id = prd["id"]
        assert _decompose(db, prd_id)["unassigned_clauses"] == []
        approve_id(prd_id)
        first = _decompose(db, prd_id, create=True)
        filed = [db.get(Item, i) for i in first["created"]]
        assert f"Implement: {_HOME}" not in [it.title for it in filed]
        assert len([it for it in filed if it.prd_section == _HOME]) == 3
        # The cut-off call never filed the badges section.
        for it in filed:
            if it.prd_section == _BADGES:
                db.delete(it)
        db.commit()
        again = _decompose(db, prd_id)
        assert [p["section"] for p in again["proposals"]] == [_BADGES]
        assert again["unassigned_clauses"] == []
        # And once every section is covered, a repeat create files and reports nothing.
        _decompose(db, prd_id, create=True)
        last = _decompose(db, prd_id, create=True)
        assert last["created"] == [] and last["unassigned_clauses"] == []
    finally:
        db.close()
