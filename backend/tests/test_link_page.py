"""GET /api/project-links/{id}: what the link's page shows, from real data (GRPH-3678)."""
import pytest

from app.db import SessionLocal
from app.models import ProjectLink
from app.services import contract_signing as signing
from app.services import negotiations as neg_svc

from tests.test_project_link_consent import _person, _project


@pytest.fixture()
def world(client, auth):
    a = _project(client, auth, "page a")
    b = _project(client, auth, "page b")
    with SessionLocal() as s:
        s.add(ProjectLink(id="pjl_pg", from_project_id=a, to_project_id=b))
        s.commit()
    owner_a, ua = _person(a, "owner")
    owner_b, ub = _person(b, "owner")
    return {"a": a, "b": b, "link": "pjl_pg", "client": client, "auth": auth,
            "owner_a": (owner_a, ua), "owner_b": (owner_b, ub)}


def _get(w, headers=None):
    return w["client"].get(f"/api/project-links/{w['link']}", headers=headers or w["auth"])


def test_a_link_without_a_negotiation_is_linked_with_no_contract(world):
    r = _get(world)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "linked_no_contract"
    assert [s["key"] for s in body["steps"]] == ["linked"]
    assert body["from_project"]["id"] == world["a"]
    assert len(body["agents"]) == 2


def test_a_request_waiting_for_the_owner_says_what_was_asked(world):
    with SessionLocal() as s:
        link = s.get(ProjectLink, world["link"])
        link.consent = "requested"
        link.forward_actions = ["read_prds"]
        s.commit()
    body = _get(world).json()
    assert body["state"] == "waiting_for_owner"
    assert body["asked"]["forward_actions"] == ["read_prds"]
    assert [s["key"] for s in body["steps"]] == ["linked"]


def test_negotiating_shows_clauses_with_their_turns(world):
    with SessionLocal() as s:
        n = neg_svc.start(s, link_id=world["link"])
        neg_svc.take_turn(s, negotiation_id=n.id, side="from",
                          new_clauses=["pay in 30 days", "report weekly"])
    body = _get(world).json()
    assert body["negotiation"]["state"] == "running"
    assert [c["text"] for c in body["clauses"]] == ["pay in 30 days", "report weekly"]
    assert body["clauses"][0]["turns"][0]["verb"] == "propose"
    assert body["clauses"][0]["needed_action"] is None
    assert body["clauses_agreed"] == 0
    assert [s["key"] for s in body["steps"]] == ["linked", "agree", "sign", "in_force"]
    assert [a["its_turn"] for a in body["agents"]] == [False, True]


def test_ready_to_sign_then_in_force_names_who_signed(world):
    with SessionLocal() as s:
        n = neg_svc.start(s, link_id=world["link"])
        neg_svc.take_turn(s, negotiation_id=n.id, side="from", new_clauses=["pay"])
        ids = [c.id for c in neg_svc.clauses(s, n.id)]
        neg_svc.take_turn(s, negotiation_id=n.id, side="to",
                          answers=[{"clause_id": i, "verb": "accept"} for i in ids])
        nid = n.id
    assert _get(world).json()["state"] == "ready_to_sign"
    for who in ("owner_a", "owner_b"):
        with SessionLocal() as s:
            signing.sign(s, negotiation_id=nid, user_id=world[who][1],
                         contract_hash_shown=signing.contract_hash(s, nid))
    body = _get(world).json()
    assert body["state"] == "in_force"
    assert len(body["signatures"]) == 2
    assert body["clauses_agreed"] == 1


def test_a_person_who_can_read_neither_project_gets_404(world):
    other = _project(world["client"], world["auth"], "page other")
    stranger, _ = _person(other, "owner")
    assert _get(world, stranger).status_code == 404
    assert _get(world, world["owner_a"][0]).status_code == 200
