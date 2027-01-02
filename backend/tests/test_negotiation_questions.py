"""The question a person gets when the agents stop on a clause (GRPH-3671)."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.errors import Validation
from app.models import Item, Organization, Prd, Project, ProjectLink
from app.services import negotiation_questions as nq
from app.services import negotiations as neg_svc
from app.services import triage


@pytest.fixture()
def db(_clean_database):
    with SessionLocal() as s:
        s.add(Organization(id="nq_org", name="N", plan="free"))
        s.flush()
        s.add(Project(id="nq_a", name="A", tag="QA", org_id="nq_org"))
        s.add(Project(id="nq_b", name="B", tag="QB", org_id="nq_org"))
        s.flush()
        s.add(ProjectLink(id="pjl_nq", from_project_id="nq_a", to_project_id="nq_b",
                          forward_actions=["read_tickets"], back_actions=["read_tickets"]))
        s.commit()
        yield s


def _neg(db):
    return neg_svc.start(db, link_id="pjl_nq")


def _questions(db, pid="nq_a"):
    db.expire_all()
    return [i for i in db.scalars(select(Item).where(Item.project_id == pid))
            if "contract-clause" in (i.tags or [])]


def _state(db, nid):
    db.expire_all()
    return db.get(type(_neg_row(db, nid)), nid).state


def _neg_row(db, nid):
    from app.models import ContractNegotiation
    return db.get(ContractNegotiation, nid)


def _shown_in_both(db, clause_id):
    for pid in ("nq_a", "nq_b"):
        feed = triage.feed(db, pid)
        assert feed["failed_sources"] == []
        hits = [r for r in feed["rows"]
                if (r["kind"] == "negotiation_question" and r["clause_id"] == clause_id)
                or (r["kind"] == "blocker" and "Contract clause" in str(r.get("title")))]
        assert len(hits) == 1, (pid, [r.get("kind") for r in feed["rows"]])


def _open_clause(db, n):
    neg_svc.take_turn(db, negotiation_id=n.id, side="from", new_clauses=["pay in 30 days"])
    return neg_svc.clauses(db, n.id)[0]


def test_three_rounds_without_agreement_ask_one_question(db):
    n = _neg(db)
    c = _open_clause(db, n)
    sides = ["to", "from", "to", "from", "to"]
    for i, side in enumerate(sides):
        neg_svc.take_turn(db, negotiation_id=n.id, side=side, answers=[
            {"clause_id": c.id, "verb": "counter", "text": f"{i} days", "reason": f"why {i}"}])
    qs = _questions(db)
    assert len(qs) == 1
    d = qs[0].decision
    assert len(d["options"]) == 2 and d["negotiation"]["cause"] == "rounds"
    assert "why 4" in qs[0].description
    db.refresh(c)
    assert c.state == "needs_person"
    _shown_in_both(db, c.id)


def test_limits_ask_one_question(db):
    n = _neg(db)
    neg_svc.take_turn(db, negotiation_id=n.id, side="from",
                      new_clauses=[f"c{i}" for i in range(20)])
    qs = _questions(db)
    assert len(qs) == 1 and qs[0].decision["negotiation"]["cause"] == "clause_limit"
    _shown_in_both(db, qs[0].decision["negotiation"]["clause_id"])


def test_clause_21_is_refused(db):
    n = _neg(db)
    with pytest.raises(Validation):
        neg_svc.take_turn(db, negotiation_id=n.id, side="from",
                          new_clauses=[f"c{i}" for i in range(21)])
    assert neg_svc.clauses(db, n.id) == []
    neg_svc.take_turn(db, negotiation_id=n.id, side="from",
                      new_clauses=[f"c{i}" for i in range(20)])
    assert len(neg_svc.clauses(db, n.id)) == 20
    waiting = [{"clause_id": c.id, "verb": "accept"} for c in neg_svc.clauses(db, n.id)
               if neg_svc.waiting_for(c, "to")]
    with pytest.raises(Validation):
        neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=waiting,
                          new_clauses=["c21"])
    db.expire_all()
    assert len(neg_svc.clauses(db, n.id)) == 20


def _keep_open(db, n, side, i):
    """Answer waiting clauses with a counter so at least one stays open, then add one."""
    answers = []
    for c in neg_svc.clauses(db, n.id):
        if c.state == "needs_person":
            continue
        if neg_svc.waiting_for(c, side):
            answers.append({"clause_id": c.id, "verb": "counter",
                            "text": f"{side}-{i}-{c.id}", "reason": "still open"})
    neg_svc.take_turn(db, negotiation_id=n.id, side=side, answers=answers,
                      new_clauses=[f"{side}-new-{i}"])


def test_a_thirteenth_turn_from_one_side_is_refused(db, monkeypatch):
    monkeypatch.setattr(nq, "CLAUSE_LIMIT", 100)
    monkeypatch.setattr(nq, "ROUNDS_LIMIT", 100)  # counters must not stop the clause first
    n = _neg(db)
    side = "from"
    from_turns = 0
    i = 0
    while from_turns < nq.SIDE_TURN_LIMIT:
        _keep_open(db, n, side, i)
        if side == "from":
            from_turns += 1
        side = "to" if side == "from" else "from"
        i += 1
    db.expire_all()
    row = _neg_row(db, n.id)
    assert row.state == "running"
    if row.turn_side == "to":
        _keep_open(db, n, "to", i)
        db.expire_all()
        row = _neg_row(db, n.id)
    before = len(neg_svc.clauses(db, n.id))
    with pytest.raises(Validation):
        _keep_open(db, n, "from", i + 1)
    db.expire_all()
    assert len(neg_svc.clauses(db, n.id)) == before
    assert len({t.round for t in neg_svc.turns(db, n.id) if t.side == "from"}) == 12


def test_twelve_turns_for_one_side_ask_one_question(db, monkeypatch):
    monkeypatch.setattr(nq, "CLAUSE_LIMIT", 100)  # 24 turns add 24 clauses
    n = _neg(db)
    side = "from"
    for i in range(23):
        waiting = [{"clause_id": c.id, "verb": "accept"} for c in neg_svc.clauses(db, n.id)
                   if neg_svc.waiting_for(c, side)]
        neg_svc.take_turn(db, negotiation_id=n.id, side=side, answers=waiting,
                          new_clauses=[f"c{i}"])
        side = "to" if side == "from" else "from"
        if _questions(db):
            break
    qs = _questions(db)
    assert len(qs) == 1 and qs[0].decision["negotiation"]["cause"] == "turn_limit"
    _shown_in_both(db, qs[0].decision["negotiation"]["clause_id"])


def test_a_clause_needing_an_action_that_is_off(db):
    n = _neg(db)
    c = _open_clause(db, n)
    with pytest.raises(Validation):
        neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=[{
            "clause_id": c.id, "verb": "refuse", "reason": "r", "needs_action": "read_tickets"}])
    neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=[{
        "clause_id": c.id, "verb": "refuse", "reason": "needs to edit",
        "needs_action": "edit_tickets"}])
    (q,) = _questions(db)
    assert q.decision["negotiation"]["cause"] == "action_off"
    assert "edit_tickets" in q.description and "turn it on" in q.description
    _shown_in_both(db, c.id)


def test_a_clause_against_an_approved_prd(db):
    db.add(Prd(id="QB-P1", project_id="nq_b", number=1, title="P", status="approved",
               body="## Payments\nNet 60.\n"))
    db.add(Prd(id="QB-P2", project_id="nq_b", number=2, title="D", status="draft",
               body="## Payments\nx\n"))
    db.commit()
    n = _neg(db)
    c = _open_clause(db, n)
    for bad in ({"prd_id": "QB-P9", "section": "Payments"},
                {"prd_id": "QB-P2", "section": "Payments"},
                {"prd_id": "QB-P1", "section": "Nope"}):
        with pytest.raises(Validation):
            neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=[{
                "clause_id": c.id, "verb": "refuse", "reason": "r", "contradicts_prd": bad}])
    neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=[{
        "clause_id": c.id, "verb": "refuse", "reason": "net 60",
        "contradicts_prd": {"prd_id": "QB-P1", "section": "Payments"}}])
    (q,) = _questions(db)
    assert q.decision["negotiation"]["cause"] == "prd_conflict"
    assert "Payments" in q.description
    _shown_in_both(db, c.id)


def test_other_clauses_still_agree_while_one_waits(db):
    n = _neg(db)
    neg_svc.take_turn(db, negotiation_id=n.id, side="from", new_clauses=["a", "b"])
    a, b = neg_svc.clauses(db, n.id)
    neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=[
        {"clause_id": a.id, "verb": "refuse", "reason": "no"},
        {"clause_id": b.id, "verb": "counter", "text": "b2"}])
    assert _state(db, n.id) == "running"
    neg_svc.take_turn(db, negotiation_id=n.id, side="from", answers=[
        {"clause_id": b.id, "verb": "accept"}])
    db.refresh(b)
    assert b.state == "agreed"
    assert _state(db, n.id) == "needs_person"  # nothing else can move
    assert len(_questions(db)) == 1


def test_an_unanswered_question_changes_nothing_in_30_days(db, monkeypatch):
    n = _neg(db)
    c = _open_clause(db, n)
    neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=[
        {"clause_id": c.id, "verb": "refuse", "reason": "no"}])
    from datetime import datetime, timezone
    real = neg_svc._now()
    monkeypatch.setattr(neg_svc, "_now", lambda: real + timedelta(days=30))
    monkeypatch.setattr("app.services.waits.utcnow", lambda: real + timedelta(days=30),
                        raising=False)
    db.expire_all()
    db.refresh(c)
    assert c.state == "needs_person"
    (q,) = _questions(db)
    assert not (q.decision or {}).get("answer") and q.status != "done"
    assert _state(db, n.id) == "needs_person"
    assert len(_questions(db)) == 1


def test_only_people_who_can_read_a_project_see_the_question(db):
    n = _neg(db)
    c = _open_clause(db, n)
    neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=[
        {"clause_id": c.id, "verb": "refuse", "reason": "no"}])
    db.add(Project(id="nq_c", name="C", tag="QC", org_id="nq_org"))
    db.commit()
    assert nq.for_project(db, "nq_c") == []
    assert len(nq.for_project(db, "nq_a")) == 1 and len(nq.for_project(db, "nq_b")) == 1
    assert [r for r in triage.feed(db, "nq_c")["rows"]
            if r.get("kind") == "negotiation_question"] == []


def test_the_arbiters_list_includes_the_question(db):
    from app.models import Project as P
    from app.services import rulings

    db.get(P, "nq_a").arbiter_mode = "on"
    n = _neg(db)
    c = _open_clause(db, n)
    neg_svc.take_turn(db, negotiation_id=n.id, side="to", answers=[
        {"clause_id": c.id, "verb": "refuse", "reason": "no"}])
    (q,) = _questions(db)
    d = dict(q.decision)
    d["needs_person_at"] = "2027-01-01T00:00:00+00:00"
    q.decision = d
    db.commit()
    assert [i.id for i, _ in rulings.wanted_rows(db, ["nq_a"])] == [q.id]
