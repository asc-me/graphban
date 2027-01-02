"""A section whose only item was closed as a duplicate or superseded is a gap (GRPH-2017).

GRPH-P105's section 7 was filed whole as one item, which decompose refused as oversized.
The section was re-cut into pieces and the whole-section item closed `superseded` so the
pieces could be filed. Coverage then read the section `gap: false` — one item, zero
delivered, one resolved — and `decompose_prd` offered nothing for it, split or not. A
closure built nothing (GRPH-1671), so it covers nothing either: absence must not read as
clean.
"""
import pytest

from app.db import SessionLocal
from app.models import Item, Prd
from app.services import items as items_svc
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


def _item(db, prd_id, section, *, resolution=None, status="backlog"):
    it = items_svc.create_item(db, title=f"Implement: {section}", project_id="core",
                               prd_id=prd_id, prd_section=section)
    if resolution:
        row = db.get(Item, it.id)
        row.status, row.resolution = "done", resolution
        db.commit()
    elif status != "backlog":
        row = db.get(Item, it.id)
        row.status = status
        db.commit()
    return it


def _coverage(db, prd_id):
    db.expire_all()
    cov = prd_svc.coverage(db, db.get(Prd, prd_id))
    return cov, {p["section"]: p for p in cov["sections"]}


def _proposed(db, prd_id, **kw):
    db.expire_all()
    out = prd_svc.decompose(db, db.get(Prd, prd_id), **kw)
    return {p["section"]: p for p in out["proposals"]}


@pytest.mark.parametrize("kind", ["superseded", "duplicate"])
def test_a_section_whose_only_item_was_resolved_is_a_gap_and_is_proposed_again(setup, kind):
    db, prd_id = setup
    other = _item(db, prd_id, _S2)
    _item(db, prd_id, _S1, resolution={"kind": kind, "of": other.id, "reason": "re-cut"})

    cov, by = _coverage(db, prd_id)
    s1 = by[_S1]
    assert (s1["item_count"], s1["done"], s1["resolved"]) == (1, 0, 1)
    assert s1["gap"] is True
    assert _S1 in cov["gaps"]
    assert _S2 not in cov["gaps"]

    proposed = _proposed(db, prd_id, touchpoints=_TPS)
    assert set(proposed) == {_S1}
    assert proposed[_S1]["oversized"] is True
    assert [s["heading"] for s in proposed[_S1]["sub_items"]] == _PIECES

    # And filing honours `splits` for it: the pieces land on the section, the closure
    # stays closed, and the section is covered by them.
    approve_id(prd_id)
    db.expire_all()
    made = prd_svc.decompose(db, db.get(Prd, prd_id), create=True, touchpoints=_TPS,
                             splits={_S1: _PIECES})
    filed = [db.get(Item, i) for i in made["created"]]
    assert sorted(it.title for it in filed) == sorted(f"Implement: {_S1} — {h}" for h in _PIECES)
    assert {it.prd_section for it in filed} == {_S1}
    cov, by = _coverage(db, prd_id)
    assert by[_S1]["gap"] is False and _S1 not in cov["gaps"]
    assert _proposed(db, prd_id, touchpoints=_TPS) == {}

def test_a_section_with_a_resolved_and_an_open_item_is_covered(setup):
    db, prd_id = setup
    live = _item(db, prd_id, _S1)
    _item(db, prd_id, _S1, resolution={"kind": "superseded", "of": live.id,
                                       "reason": "re-cut"})
    _item(db, prd_id, _S2)

    cov, by = _coverage(db, prd_id)
    assert by[_S1]["gap"] is False
    assert _S1 not in cov["gaps"] and _S2 not in cov["gaps"]
    assert _proposed(db, prd_id, touchpoints=_TPS) == {}


def test_filed_pieces_link_to_the_live_item_and_never_to_a_closure(setup):
    """GRPH-2019. `_covering_items` picks the dependency targets decompose links new work
    onto; a closure built nothing, so nothing builds on it. S1's only item is closed, so
    S1 is filed again; it depends on S2, which carries a live item AND a closure. The
    pieces must gain their dependency on the live item — so the check below cannot pass
    by creating no links — and on no closed item."""
    from app.models import Link

    db, prd_id = setup
    live = _item(db, prd_id, _S2)
    closed_s2 = _item(db, prd_id, _S2, resolution={"kind": "duplicate", "of": live.id,
                                                   "reason": "filed twice"})
    closed_s1 = _item(db, prd_id, _S1, resolution={"kind": "superseded", "of": live.id,
                                                   "reason": "re-cut"})
    closed = {closed_s1.id, closed_s2.id}

    approve_id(prd_id)
    db.expire_all()
    made = prd_svc.decompose(db, db.get(Prd, prd_id), create=True, touchpoints=_TPS,
                             splits={_S1: _PIECES},
                             add_links=[{"section": _S1, "depends_on": _S2}])
    filed = set(made["created"])
    assert len(filed) == len(_PIECES)

    db.expire_all()
    deps = db.query(Link).filter(Link.type == "dependency",
                                 Link.a.in_(sorted(filed))).all()
    targets = {(lk.a, lk.b) for lk in deps}
    # Control: every filed piece depends on S2's live item.
    assert targets == {(f, live.id) for f in filed}
    assert not {b for _a, b in targets} & closed
    # The reported links agree with the rows.
    assert {lk["b"] for lk in made["links"]} == {db.get(Item, live.id).key}
