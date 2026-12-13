"""An oversized section written as one paragraph is offered whole, not refused.

GRPH-2459, found decomposing GRPH-P125. Its "Review after green" section is one paragraph
carrying three acceptance clauses: over the clause limit, with no sub-heading, bold piece
or second paragraph to split on. Decompose filed it blocked (GRPH-2446), and on an
approved PRD the only exits were a hand-edit or a rebaseline. The section is the smallest
piece its author wrote, so it is offered whole, as a section whose paragraphs share one
clause already is (GRPH-2402).
"""
from types import SimpleNamespace

from sqlalchemy import select

from app.models import Item
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

_HEADING = "Review after green"
_CLAUSES = [
    "A reviewer claims an item only once its head has suite_green",
    "An item whose head is red stays out of the review queue",
    "The review queue names the head each item was claimed at",
]
_BODY = (
    "# Review\n\n"
    f"## {_HEADING}\n\n"
    "Review starts once CI is green on the head: a red head is not offered to a reviewer, "
    "and the claim records the head it was taken at.\n\n"
    "## Acceptance\n\n"
    f"### {_HEADING}\n"
    + "".join(f"- {c}\n" for c in _CLAUSES)
)
_TPS = {_HEADING: ["backend/app/services/fleet.py", "backend/app/routers/fleet.py"]}
_NO_PIECE = "no sub-heading, bold piece or second paragraph to split on"


def _prd(client, auth, monkeypatch, body=_BODY):
    # No embedder in the test: the semantic touchpoint tier proposes nothing.
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Review", "body": body},
                      headers=auth).json()
    approve_id(prd["id"])
    return prd["id"]


def _decompose(prd_id, **kw):
    from app.db import SessionLocal

    kw.setdefault("touchpoints", _TPS)
    db = SessionLocal()
    try:
        out = prd_svc.decompose(db, prd_svc.get_prd(db, prd_id), **kw)
    finally:
        db.close()
    return out, next(p for p in out["proposals"] if p["section"] == _HEADING)


def _rows(prd_id):
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        return [SimpleNamespace(key=r.key, status=r.status, blocker=r.blocker or "",
                                title=r.title, description=r.description or "")
                for r in db.scalars(select(Item).where(
                    Item.prd_id == prd_id, Item.prd_section == _HEADING))]
    finally:
        db.close()


def test_a_one_paragraph_three_clause_section_is_offered_whole(client, auth, monkeypatch):
    prd_id = _prd(client, auth, monkeypatch)
    _out, p = _decompose(prd_id)
    assert p["acceptance"] == _CLAUSES
    assert p["oversized_reason"] == "acceptance_clauses 3 > 2"
    assert _NO_PIECE not in p["split_refused"], p["split_refused"]
    assert "offered whole" in p["split_refused"], p["split_refused"]
    assert p["blocked"] is False, p["blocker"]
    assert "oversized section refused" not in (p["blocker"] or "")
    assert p["sub_items"] == []

    _decompose(prd_id, create=True)
    [row] = _rows(prd_id)
    assert row.status != "blocked" and not row.blocker, (row.status, row.blocker)
    assert row.title == f"Implement: {_HEADING}"
    assert all(c in row.description for c in _CLAUSES)


def test_a_one_paragraph_wall_of_text_is_still_refused(client, auth, monkeypatch):
    """Over the body limit the size is the problem: still refused (GRPH-1900)."""
    body = _BODY.replace("is not offered", "is not offered " + "x" * 3001 + " and")
    prd_id = _prd(client, auth, monkeypatch, body)
    _out, p = _decompose(prd_id)
    assert p["split_refused"].endswith(_NO_PIECE), p["split_refused"]
    assert p["blocked"] is True


def test_a_refused_one_paragraph_section_is_superseded_on_rerun(client, auth, monkeypatch):
    """Filed blocked before the rule (GRPH-2446), the rerun files it whole and closes it."""
    prd_id = _prd(client, auth, monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(prd_svc, "one_paragraph_whole", lambda body: False)
        _decompose(prd_id, create=True)
    [refused] = _rows(prd_id)
    assert refused.status == "blocked"
    assert f"acceptance_clauses 3 > 2; {_NO_PIECE}" in refused.blocker, refused.blocker

    dry, p = _decompose(prd_id)
    assert p["supersedes"] == [refused.key]
    assert p["blocked"] is False, p["blocker"]

    out, _p = _decompose(prd_id, create=True)
    assert [e["superseded"] for e in out["superseded"]] == [refused.key]
    rows = _rows(prd_id)
    assert not [r for r in rows if r.status == "blocked" and _NO_PIECE in r.blocker]
    [whole] = [r for r in rows if r.key != refused.key]
    assert whole.status != "blocked" and not whole.blocker, (whole.status, whole.blocker)
    assert whole.title == f"Implement: {_HEADING}"
