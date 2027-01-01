"""Contract negotiation: clauses, turns and whose turn it is (GRPH-3668)."""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.errors import Validation
from app.models import ContractTurn, Organization, Project, ProjectLink
from app.services import negotiations as neg_svc
from app.services import project_links as links_svc


@pytest.fixture()
def link(_clean_database):
    with SessionLocal() as s:
        s.add(Organization(id="ng_org", name="N", plan="free"))
        s.flush()
        s.add(Project(id="ng_a", name="A", tag="NA", org_id="ng_org"))
        s.add(Project(id="ng_b", name="B", tag="NB", org_id="ng_org"))
        s.flush()
        s.add(ProjectLink(id="pjl_ng", from_project_id="ng_a", to_project_id="ng_b"))
        s.commit()
    return "pjl_ng"


@pytest.fixture()
def db(link):
    with SessionLocal() as s:
        yield s


def _turn_rows(db, nid):
    db.expire_all()
    return db.scalars(select(ContractTurn).where(ContractTurn.negotiation_id == nid)).all()


def test_a_turn_from_the_wrong_side_is_refused(db, link):
    n = neg_svc.start(db, link_id=link)
    with pytest.raises(Validation):
        neg_svc.take_turn(db, negotiation_id=n.id, side="to", new_clauses=["x"])
    assert _turn_rows(db, n.id) == []
    neg_svc.take_turn(db, negotiation_id=n.id, side="from", new_clauses=["x"])
    with pytest.raises(Validation):  # the turn has passed
        neg_svc.take_turn(db, negotiation_id=n.id, side="from", new_clauses=["y"])
    assert len(_turn_rows(db, n.id)) == 1


def test_agreed_needs_both_and_a_counter_reopens(db, link):
    n = neg_svc.start(db, link_id=link)
    neg_svc.take_turn(db, negotiation_id=n.id, side="from", new_clauses=["pay in 30 days"])
    c = neg_svc.clauses(db, n.id)[0]
    assert c.state == "open" and c.accepted_by == ["from"]
    neg_svc.take_turn(db, negotiation_id=n.id, side="to",
                      answers=[{"clause_id": c.id, "verb": "accept"}])
    db.refresh(c)
    assert c.state == "agreed"
    assert db.get(type(n), n.id).state == "ready_to_sign"
    # a counter of the agreed clause opens it again (turn passes only while running)
    n.state, n.turn_side = "running", "from"
    db.commit()
    neg_svc.take_turn(db, negotiation_id=n.id, side="from",
                      answers=[{"clause_id": c.id, "verb": "counter", "text": "pay in 15 days"}])
    db.refresh(c)
    assert c.state == "open" and c.text == "pay in 15 days" and c.accepted_by == ["from"]


def test_acceptance_of_different_text_does_not_agree(db, link):
    n = neg_svc.start(db, link_id=link)
    neg_svc.take_turn(db, negotiation_id=n.id, side="from", new_clauses=["a"])
    c = neg_svc.clauses(db, n.id)[0]
    neg_svc.take_turn(db, negotiation_id=n.id, side="to",
                      answers=[{"clause_id": c.id, "verb": "counter", "text": "b"}])
    db.refresh(c)
    assert c.state == "open" and c.accepted_by == ["to"]


def test_a_turn_that_leaves_a_waiting_clause_out_stores_nothing(db, link):
    n = neg_svc.start(db, link_id=link)
    neg_svc.take_turn(db, negotiation_id=n.id, side="from", new_clauses=["a", "b"])
    c1, _c2 = neg_svc.clauses(db, n.id)
    before = len(_turn_rows(db, n.id))
    with pytest.raises(Validation):
        neg_svc.take_turn(db, negotiation_id=n.id, side="to", new_clauses=["c"],
                          answers=[{"clause_id": c1.id, "verb": "accept"}])
    with pytest.raises(Validation):  # refusal without a reason
        neg_svc.take_turn(db, negotiation_id=n.id, side="to",
                          answers=[{"clause_id": c1.id, "verb": "refuse"}])
    assert len(_turn_rows(db, n.id)) == before
    assert len(neg_svc.clauses(db, n.id)) == 2
    db.refresh(n)
    assert n.turn_side == "to" and n.rounds == 1


def test_one_open_negotiation_per_link_and_removal_stops_it(db, link):
    n = neg_svc.start(db, link_id=link)
    with pytest.raises(Validation):
        neg_svc.start(db, link_id=link)
    neg_svc.take_turn(db, negotiation_id=n.id, side="from", new_clauses=["a"])
    links_svc.remove(db, from_project_id="ng_a", to_project_id="ng_b", user_id="u1")
    db.expire_all()
    n = db.get(type(n), n.id)
    assert n.state == "stopped" and n.turn_side is None and n.stopped_at is not None
    assert len(_turn_rows(db, n.id)) == 1 and len(neg_svc.clauses(db, n.id)) == 1


@pytest.mark.skipif(
    not __import__("app.db", fromlist=["engine"]).engine.url.drivername.startswith("postgresql"),
    reason="FOR UPDATE is a no-op on SQLite; CI runs this on Postgres")
def test_two_turns_sent_together_store_one(link):
    import threading

    with SessionLocal() as s:
        nid = neg_svc.start(s, link_id=link).id
    barrier, out = threading.Barrier(2), []

    def send(tag):
        with SessionLocal() as s:
            neg = s.get(neg_svc.ContractNegotiation, nid)  # stale load before the lock
            assert neg is not None
            barrier.wait(timeout=20)
            try:
                neg_svc.take_turn(s, negotiation_id=nid, side="from", new_clauses=[tag])
                out.append("ok")
            except Validation:
                out.append("refused")

    ts = [threading.Thread(target=send, args=(t,)) for t in ("one", "two")]
    for t in ts:
        t.start()
    for t in ts:
        t.join(40)
    assert sorted(out) == ["ok", "refused"]
    with SessionLocal() as s:
        assert len(_turn_rows(s, nid)) == 1
