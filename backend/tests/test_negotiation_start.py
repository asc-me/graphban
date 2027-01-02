"""When a contract negotiation starts, and what it starts from (GRPH-3669)."""
import pytest
from sqlalchemy import event, select

from app.db import SessionLocal, engine
from app.models import (ContractClause, ContractNegotiation, Organization, Project,
                        ProjectLink)
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import negotiations as neg_svc
from app.services import project_links as pl_svc
from app.services import shared_work


@pytest.fixture()
def db(_clean_database):
    with SessionLocal() as s:
        s.add(Organization(id="ns_org", name="N", plan="free"))
        s.flush()
        s.add(Project(id="ns_a", name="Alpha Works", tag="NSA", org_id="ns_org"))
        s.add(Project(id="ns_b", name="Beta Yard", tag="NSB", org_id="ns_org"))
        s.flush()
        s.add(ProjectLink(id="pjl_ns", from_project_id="ns_a", to_project_id="ns_b"))
        s.commit()
        yield s


def _link(db):
    return db.get(ProjectLink, "pjl_ns")


def _neg(db):
    db.expire_all()
    return db.scalar(select(ContractNegotiation).where(ContractNegotiation.link_id == "pjl_ns"))


def _item(db, project, title, description="", **kw):
    return items_svc.create_item(db, title=title, description=description,
                                 project_id=project, **kw)


def test_waits_for_work_then_runs_when_a_ticket_touches_both(db):
    assert neg_svc.begin_for_link(db, _link(db)).state == "waiting_for_work"
    _item(db, "ns_a", "Unrelated chore")
    assert _neg(db).state == "waiting_for_work"
    _item(db, "ns_a", "Needs a change in Beta Yard")
    neg = _neg(db)
    assert neg.state == "running" and neg.turn_side == "from"


def test_each_kind_of_shared_work_is_found_and_closed_is_not(db):
    a1 = _item(db, "ns_a", "waits")
    b1 = _item(db, "ns_b", "blocker")
    links_svc.create_link(db, a=a1.id, b=b1.id, type_="dependency", project_id="ns_a")
    by_tag = _item(db, "ns_a", "Uses NSB tag", "see NSB-12 for details")
    tag_in_word = _item(db, "ns_a", "Mentions XNSBX", "nothing here")
    from app.services import lines as lines_svc
    lines_svc.create_line(db, "ns_b")
    through = _item(db, "ns_b", "Filed through", kind="fix", through_link={"project_id": "ns_a"})
    closed = _item(db, "ns_a", "Tells Beta Yard")
    closed.status = "done"
    db.commit()
    found = {(e["kind"], e["ref"]): e["reason"] for e in shared_work.find(db, _link(db))}
    assert ("ticket", a1.key) in found and "waits on" in found[("ticket", a1.key)]
    assert ("ticket", by_tag.key) in found
    assert ("ticket", through.key) in found and "through the link" in found[("ticket", through.key)]
    assert ("ticket", tag_in_word.key) not in found
    assert ("ticket", closed.key) not in found


def test_prds_named_and_joined_are_found(db):
    from app.models import Prd, PrdLink
    db.add(Prd(id="p1", project_id="ns_a", number=1, title="Plan", body="touches NSB-3"))
    db.add(Prd(id="p2", project_id="ns_b", number=1, title="Other", body="plain"))
    db.add(Prd(id="p3", project_id="ns_a", number=2, title="Joined", body="plain"))
    db.add(PrdLink(id="plk_1", prd_a_id="p3", prd_b_id="p2", project_a_id="ns_a",
                   project_b_id="ns_b", status="accepted"))
    db.commit()
    found = {(e["kind"], e["ref"]) for e in shared_work.find(db, _link(db))}
    assert found == {("prd", "NSA-P1"), ("prd", "NSA-P2"), ("prd", "NSB-P1")}


def test_a_contract_starts_as_agreed_clauses(db):
    pl_svc.store_contract(db, home_project_id="ns_b", counterparty_project_id="ns_a",
                        body="# Rules\n\n- Fixes only\n- Note freely\n", link_id="pjl_ns")
    neg = neg_svc.begin_for_link(db, _link(db))
    rows = neg_svc.clauses(db, neg.id)
    assert [c.text for c in rows] == ["Fixes only", "Note freely"]
    assert all(c.state == "agreed" and c.accepted_by == ["from", "to"] for c in rows)
    assert neg.base_contract_version


def test_contract_choice_off_gets_no_negotiation(db):
    _link(db).agree_contract = False
    db.commit()
    _item(db, "ns_a", "Needs Beta Yard")
    assert neg_svc.begin_for_link(db, _link(db)) is None
    assert _neg(db) is None


def test_shared_work_query_count_does_not_grow(db):
    def count():
        n = []

        def hook(*a, **k):
            n.append(1)
        event.listen(engine, "before_cursor_execute", hook)
        try:
            shared_work.find(db, _link(db))
        finally:
            event.remove(engine, "before_cursor_execute", hook)
        return len(n)

    for i in range(10):
        _item(db, "ns_a", f"t{i}", "Beta Yard")
    few = count()
    for i in range(190):
        _item(db, "ns_b", f"u{i}", "Alpha Works")
    assert count() == few
