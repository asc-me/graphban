"""A done item built against an earlier text does not cover acceptance added since (GRPH-2036).

GRPH-P105 was rebaselined: section 6 gained a paragraph and two acceptance clauses. Its only
item, GRPH-2013, was `done` and `drifted`. `prd_coverage` read the section covered and
`decompose_prd` proposed nothing, so the new clauses were on no item and read as delivered.
A done item covers the clauses it was created with, not the edited section.
"""
import pytest

from app.db import SessionLocal
from app.models import Item, Prd
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

_S = "6. S0 — Calibration per job"
_OTHER = "7. S1 — Grader store"
_OLD_CLAUSE = "a job records its calibration score"
_NEW_CLAUSE = "the grill bar re-grades the holdout with the chat grader"
_TPS = {_S: ["backend/app/calibration.py"], _OTHER: ["backend/app/grader_store.py"]}


def _body(s_text: str) -> str:
    return (
        "# Calibration\n\n"
        f"## {_S}\n{s_text}\n\n"
        f"## {_OTHER}\nStore each grader in `backend/app/grader_store.py`.\n\n"
        "Acceptance:\n- a grader is stored\n"
    )


_V1 = (f"Calibrate each job in `backend/app/calibration.py`.\n\n"
       f"Acceptance:\n- {_OLD_CLAUSE}")


@pytest.fixture()
def built(client, auth):
    """The section filed by decompose, its item delivered, the other section's item open."""
    prd = client.post("/api/prds", json={"title": "Calibration", "body": _body(_V1),
                                         "project_id": "core"}, headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    made = prd_svc.decompose(db, db.get(Prd, prd["id"]), create=True, touchpoints=_TPS)
    by_section = {db.get(Item, i).prd_section: db.get(Item, i) for i in made["created"]}
    assert set(by_section) == {_S, _OTHER}
    by_section[_S].status = "done"
    db.commit()
    yield db, prd["id"], by_section[_S]
    db.close()


def _edit(db, prd_id, s_text):
    row = db.get(Prd, prd_id)
    row.body = _body(s_text)
    db.commit()


def _cov(db, prd_id):
    db.expire_all()
    cov = prd_svc.coverage(db, db.get(Prd, prd_id))
    return cov, {p["section"]: p for p in cov["sections"]}


def _proposed(db, prd_id, **kw):
    db.expire_all()
    out = prd_svc.decompose(db, db.get(Prd, prd_id), touchpoints=_TPS, **kw)
    return out, {p["section"]: p for p in out["proposals"]}


def test_a_clause_added_after_the_done_item_is_proposed_and_filed_alone(built):
    db, prd_id, done = built
    _edit(db, prd_id, f"{_V1}\n- {_NEW_CLAUSE}\n\nThe re-grade writes nothing.")

    cov, by = _cov(db, prd_id)
    s = by[_S]
    assert s["drift"][0]["state"] == "drifted"
    assert s["uncovered_clauses"] == [_NEW_CLAUSE]
    assert s["gap"] is True and _S in cov["gaps"]
    assert by[_OTHER]["uncovered_clauses"] == [] and _OTHER not in cov["gaps"]

    out, proposed = _proposed(db, prd_id)
    assert set(proposed) == {_S}
    pr = proposed[_S]
    assert pr["uncovered_clauses"] == [_NEW_CLAUSE]
    assert pr["follows"] == [done.key]
    from app.services.fleet import parse_acceptance
    assert parse_acceptance(pr["description"])[0] == [_NEW_CLAUSE]
    assert _OLD_CLAUSE not in pr["description"]
    assert pr["blocked"] is False
    assert out["unassigned_clauses"] == []

    approve_id(prd_id)
    db.expire_all()
    made = prd_svc.decompose(db, db.get(Prd, prd_id), create=True, touchpoints=_TPS)
    assert len(made["created"]) == 1
    filed = db.get(Item, made["created"][0])
    assert filed.prd_section == _S and filed.prd_id == prd_id
    assert parse_acceptance(filed.description)[0] == [_NEW_CLAUSE]

    # Filed: the section is covered again, and nothing more is proposed.
    cov, by = _cov(db, prd_id)
    assert by[_S]["gap"] is False and by[_S]["uncovered_clauses"] == []
    assert _proposed(db, prd_id)[1] == {}


def test_a_prose_only_edit_proposes_nothing(built):
    db, prd_id, _done = built
    _edit(db, prd_id, f"Calibrate every job, nightly, in `backend/app/calibration.py`.\n\n"
                      f"Acceptance:\n- {_OLD_CLAUSE}")
    cov, by = _cov(db, prd_id)
    assert by[_S]["drift"][0]["state"] == "drifted"
    assert by[_S]["uncovered_clauses"] == [] and by[_S]["gap"] is False
    assert _proposed(db, prd_id)[1] == {}


def test_an_open_item_still_covers_its_edited_section(built):
    db, prd_id, done = built
    row = db.get(Item, done.id)
    row.status = "in_progress"
    db.commit()
    _edit(db, prd_id, f"{_V1}\n- {_NEW_CLAUSE}")
    cov, by = _cov(db, prd_id)
    assert by[_S]["drift"][0]["state"] == "drifted"
    assert by[_S]["uncovered_clauses"] == [] and by[_S]["gap"] is False
    assert _proposed(db, prd_id)[1] == {}
