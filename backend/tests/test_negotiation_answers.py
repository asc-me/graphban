"""A person answers a clause the agents stopped on (GRPH-3672)."""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import ContractClause, ContractTurn, Item, Membership, ProjectLink
from app.services import negotiation_questions as nq
from app.services import negotiations as neg_svc

from tests.test_project_link_consent import _key, _person, _project


@pytest.fixture()
def world(client, auth):
    a, b = _project(client, auth, "ans a"), _project(client, auth, "ans b")
    with SessionLocal() as s:
        s.add(ProjectLink(id="pjl_an", from_project_id=a, to_project_id=b,
                          forward_actions=[], back_actions=[]))
        s.commit()
    oa, ua = _person(a, "owner")
    ob, ub = _person(b, "owner")
    return {"a": a, "b": b, "link": "pjl_an", "oa": oa, "ob": ob, "ua": ua, "ub": ub,
            "client": client, "auth": auth}


def _stopped(refuse=None):
    """A negotiation whose one clause is waiting for a person; returns (neg_id, clause_id)."""
    with SessionLocal() as s:
        n = neg_svc.start(s, link_id="pjl_an")
        neg_svc.take_turn(s, negotiation_id=n.id, side="from", new_clauses=["pay in 30 days"])
        c = neg_svc.clauses(s, n.id)[0].id
        if refuse:
            neg_svc.take_turn(s, negotiation_id=n.id, side="to", answers=[
                {"clause_id": c, "verb": "counter", "text": "pay in 60 days", "reason": "cash"}])
            neg_svc.take_turn(s, negotiation_id=n.id, side="from", answers=[
                {"clause_id": c, "verb": "refuse", "reason": "no", **refuse}])
        else:
            neg_svc.take_turn(s, negotiation_id=n.id, side="to", answers=[
                {"clause_id": c, "verb": "counter", "text": "pay in 60 days", "reason": "cash"}])
            neg_svc.take_turn(s, negotiation_id=n.id, side="from", answers=[
                {"clause_id": c, "verb": "refuse", "reason": "no"}])
        return n.id, c


def _post(w, headers, c, **body):
    return w["client"].post(f"/api/project-links/{w['link']}/negotiation/answer",
                            json={"clause_id": c, **body}, headers=headers)


def _clause(c):
    with SessionLocal() as s:
        return s.get(ContractClause, c)


def _state(nid):
    from app.models import ContractNegotiation
    with SessionLocal() as s:
        n = s.get(ContractNegotiation, nid)
        return n.state, n.turn_side


def test_giving_way_settles_and_own_side_does_not(world):
    # from-side owner picks the to side's text: gives way, settles.
    nid, c = _stopped()
    r = _post(world, world["oa"], c, option="to")
    assert r.status_code == 200, r.text
    assert r.json()["settled"] is True
    cl = _clause(c)
    assert cl.state == "agreed" and cl.text == "pay in 60 days"
    assert _state(nid)[0] == "ready_to_sign"


def test_picking_own_sides_text_waits_for_the_other_owner(world):
    nid, c = _stopped()
    r = _post(world, world["oa"], c, option="from")  # from owner picks from's text
    assert r.status_code == 200, r.text
    assert r.json()["settled"] is False
    assert _clause(c).state == "needs_person"
    with SessionLocal() as s:
        q = nq.for_project(s, world["b"])
        assert len(q) == 1 and "chose the from side" in q[0].description
        assert q[0].decision["negotiation"]["picks"][0]["user_id"] == world["ua"]
    # the to owner gives way to the from side's text: settles on it.
    r = _post(world, world["ob"], c, option="from")
    assert r.json()["settled"] is True
    assert _clause(c).text == "pay in 30 days"
    with SessionLocal() as s:
        assert nq.for_project(s, world["a"]) == []


@pytest.mark.parametrize("pick,text", [("from", "pay in 30 days"), ("to", "pay in 60 days")])
def test_an_owner_of_both_settles_either_choice(world, pick, text):
    nid, c = _stopped()
    both, uid = _person(world["a"], "owner")
    with SessionLocal() as s:
        s.add(Membership(user_id=uid, project_id=world["b"], role="owner", access="write"))
        s.commit()
    r = _post(world, both, c, option=pick)
    assert r.status_code == 200, r.text
    assert r.json()["settled"] is True
    assert _clause(c).text == text


def test_words_of_their_own_reach_both_agents_and_give_three_more_rounds(world):
    nid, c = _stopped()
    r = _post(world, world["oa"], c, text="split it: 45 days")
    assert r.status_code == 200, r.text
    assert _clause(c).state == "open"
    assert _state(nid) == ("running", "to")  # the side whose turn it was
    with SessionLocal() as s:
        for side in ("from", "to"):
            v = neg_svc.view(s, negotiation_id=nid, side=side)
            assert v["from_a_person"][0]["text"] == "split it: 45 days"
            assert v["from_a_person"][0]["by"] == f"user:{world['ua']}"
        assert nq.clause_rounds(s, c) == 0
        assert nq.for_project(s, world["a"]) == []
        # three more rounds: five counters are fine, the sixth stops it again
        sides = ["to", "from", "to", "from", "to"]
        for i, side in enumerate(sides):
            neg_svc.take_turn(s, negotiation_id=nid, side=side, answers=[
                {"clause_id": c, "verb": "counter", "text": f"{i} d", "reason": "r"}])
            assert _clause(c).state == "open"
        neg_svc.take_turn(s, negotiation_id=nid, side="from", answers=[
            {"clause_id": c, "verb": "counter", "text": "x", "reason": "r"}])
    assert _clause(c).state == "needs_person"


def test_a_key_or_a_stranger_is_refused(world):
    nid, c = _stopped()
    key = _key(world["client"], world["auth"], world["a"])
    r = world["client"].post(f"/api/project-links/{world['link']}/negotiation/answer",
                             json={"clause_id": c, "option": "to"}, headers={"X-API-Key": key})
    assert r.status_code == 401
    writer, _ = _person(world["a"], "member", "write")
    assert _post(world, writer, c, option="to").status_code == 403
    other = _project(world["client"], world["auth"], "elsewhere")
    stranger, _ = _person(other, "owner")
    assert _post(world, stranger, c, option="to").status_code in (403, 404)
    assert _clause(c).state == "needs_person"
    with SessionLocal() as s, pytest.raises(nq.NotOwner):
        nq.answer(s, user=None, neg_id=nid, clause_id=c, option="to")


def test_turning_an_action_on_in_the_answer_follows_the_actions_rule(world):
    nid, c = _stopped(refuse={"needs_action": "read_tickets"})
    turn_on = {"direction": "forward", "action": "read_tickets"}
    body = {"text": "ok, with read access", "turn_on": turn_on}
    # A person who could not turn it on from the list (a writer, a stranger) is refused,
    # and nothing is stored: the clause, the link and the question are unchanged.
    writer, _ = _person(world["b"], "member", "write")
    assert _post(world, writer, c, **body).status_code == 403
    assert _clause(c).state == "needs_person"
    with SessionLocal() as s:
        assert s.get(ProjectLink, "pjl_an").forward_actions == []
        assert len(nq.for_project(s, world["a"])) == 1
    # Not the action the clause is about: refused whole.
    bad = {"text": "x", "turn_on": {"direction": "forward", "action": "open_prds"}}
    assert _post(world, world["ob"], c, **bad).status_code == 422
    with SessionLocal() as s:
        assert s.get(ProjectLink, "pjl_an").forward_actions == []
    r = _post(world, world["ob"], c, **body)
    assert r.status_code == 200, r.text
    with SessionLocal() as s:
        assert "read_tickets" in s.get(ProjectLink, "pjl_an").forward_actions
    assert _clause(c).state == "open"


@pytest.mark.link_consent
def test_from_owner_cannot_turn_on_a_forward_action_in_the_answer(world):
    """Acceptance 5: an owner who may answer may still be refused the turn-on.

    `oa` owns the from project, so they can answer; turning a forward action on is
    for an owner of the to project. The autouse `_project_links_agreed` patch makes
    `_owns` true for every owner, so this case needs the real rule (`link_consent`).
    """
    nid, c = _stopped(refuse={"needs_action": "read_tickets"})
    body = {"text": "ok, with read access",
            "turn_on": {"direction": "forward", "action": "read_tickets"}}
    r = _post(world, world["oa"], c, **body)
    assert r.status_code == 403, r.text
    assert r.json().get("rule_id") == "project_links.actions_owner_only"
    assert "only an owner of" in r.json()["detail"]
    assert _clause(c).state == "needs_person"
    with SessionLocal() as s:
        assert s.get(ProjectLink, "pjl_an").forward_actions == []
        assert len(nq.for_project(s, world["a"])) == 1
    r = _post(world, world["ob"], c, **body)
    assert r.status_code == 200, r.text
    with SessionLocal() as s:
        assert "read_tickets" in s.get(ProjectLink, "pjl_an").forward_actions
        assert nq.for_project(s, world["a"]) == []
    assert _clause(c).state == "open"
