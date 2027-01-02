"""An owner of each project signs; a change clears signatures; the last one puts it in force
(GRPH-3673)."""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.errors import Validation
from app.models import ContractSignature, ProjectLink
from app.services import contract_signing as signing
from app.services import negotiations as neg_svc
from app.services import project_links as links_svc
from app.services import triage as triage_svc

from tests.test_project_link_consent import _key, _person, _project


@pytest.fixture()
def world(client, auth):
    a = _project(client, auth, "sign a")
    b = _project(client, auth, "sign b")
    with SessionLocal() as s:
        s.add(ProjectLink(id="pjl_sg", from_project_id=a, to_project_id=b))
        s.commit()
    owner_a, ua = _person(a, "owner")
    owner_b, ub = _person(b, "owner")
    return {"a": a, "b": b, "link": "pjl_sg", "owner_a": (owner_a, ua),
            "owner_b": (owner_b, ub), "auth": auth, "client": client}


def _ready(link_id, texts=("pay in 30 days", "report weekly")):
    with SessionLocal() as s:
        n = neg_svc.start(s, link_id=link_id)
        neg_svc.take_turn(s, negotiation_id=n.id, side="from", new_clauses=list(texts))
        ids = [c.id for c in neg_svc.clauses(s, n.id)]
        neg_svc.take_turn(s, negotiation_id=n.id, side="to",
                          answers=[{"clause_id": i, "verb": "accept"} for i in ids])
        return n.id


def _read(nid):
    with SessionLocal() as s:
        return signing.read(s, nid)


def _sign(nid, uid, h=None):
    with SessionLocal() as s:
        return signing.sign(s, negotiation_id=nid, user_id=uid,
                            contract_hash_shown=h or signing.contract_hash(s, nid))


def _contract(w):
    with SessionLocal() as s:
        return links_svc.contract_between(s, w["b"], w["a"], w["link"])


def test_an_owner_of_each_project_signs_and_the_last_puts_it_in_force(world):
    nid = _ready(world["link"])
    first = _sign(nid, world["owner_a"][1])
    assert first["state"] == "ready_to_sign"
    assert _contract(world)["attached"] is False  # nothing in force until the last signature
    last = _sign(nid, world["owner_b"][1])
    assert last["state"] == "signed"
    c = _contract(world)
    assert c["attached"] and c["signed"] is True
    assert c["body"] == "pay in 30 days\n\nreport weekly"


def test_one_signature_is_enough_from_a_person_who_owns_both(world):
    nid = _ready(world["link"])
    both, uid = _person(world["a"], "owner")
    with SessionLocal() as s:
        from app.models import Membership
        s.add(Membership(user_id=uid, project_id=world["b"], role="owner", access="write"))
        s.commit()
    out = _sign(nid, uid)
    assert out["state"] == "signed"
    with SessionLocal() as s:
        rows = s.scalars(select(ContractSignature).where(
            ContractSignature.negotiation_id == nid)).all()
    assert {r.project_id for r in rows} == {world["a"], world["b"]}


def test_a_key_an_agent_or_a_non_owner_cannot_sign(world):
    client = world["client"]
    nid = _ready(world["link"])
    h = _read(nid)["contract_hash"]
    path = f"/api/project-links/{world['link']}/negotiation/sign"
    key = _key(client, world["auth"], world["a"])  # made by an owner
    assert client.post(path, json={"contract_hash": h}, headers={"X-API-Key": key}).status_code == 401
    writer, _ = _person(world["a"], "member", "write")
    assert client.post(path, json={"contract_hash": h}, headers=writer).status_code == 403
    with SessionLocal() as s, pytest.raises(signing.NotOwner):
        signing.sign(s, negotiation_id=nid, user_id=None, contract_hash_shown=h)
    assert _read(nid)["signatures"] == []
    ok = client.post(path, json={"contract_hash": h}, headers=world["owner_a"][0])
    assert ok.status_code == 200 and len(ok.json()["signatures"]) == 1


def test_only_the_hash_shown_and_only_when_ready_to_sign(world):
    with SessionLocal() as s:
        n = neg_svc.start(s, link_id=world["link"])
        neg_svc.take_turn(s, negotiation_id=n.id, side="from", new_clauses=["x"])
        with pytest.raises(Validation):  # still running
            signing.sign(s, negotiation_id=n.id, user_id=world["owner_a"][1],
                         contract_hash_shown=signing.contract_hash(s, n.id))
    # one open negotiation per link: stop this one before opening the next
    with SessionLocal() as s:
        neg_svc.stop_for_link(s, world["link"])
        s.commit()
    nid = _ready(world["link"])
    with SessionLocal() as s, pytest.raises(Validation):
        signing.sign(s, negotiation_id=nid, user_id=world["owner_a"][1],
                     contract_hash_shown="sha256:stale")


def test_a_change_after_one_signature_clears_it_and_says_what_changed(world):
    nid = _ready(world["link"])
    _sign(nid, world["owner_a"][1])
    with SessionLocal() as s:
        signing.send_back(s, negotiation_id=nid, user_id=world["owner_b"][1],
                          note="weekly is too often")
    out = _read(nid)
    assert out["state"] == "running" and out["signatures"] == []
    assert out["send_back_note"] == "weekly is too often"
    with SessionLocal() as s:
        weekly = [c for c in neg_svc.clauses(s, nid) if c.text == "report weekly"][0]
        neg_svc.take_turn(s, negotiation_id=nid, side="from", answers=[
            {"clause_id": weekly.id, "verb": "counter", "text": "report monthly"}],
            new_clauses=["audit yearly"])
        neg_svc.take_turn(s, negotiation_id=nid, side="to", answers=[
            {"clause_id": c.id, "verb": "accept"}
            for c in neg_svc.clauses(s, nid) if neg_svc.waiting_for(c, "to")])
    out = _read(nid)
    assert out["state"] == "ready_to_sign" and out["signatures"] == []
    (seen,) = [x for x in out["changed_since_signed"] if x["user_id"] == world["owner_a"][1]]
    assert seen["changes"]["added"] == ["audit yearly"]
    assert seen["changes"]["reworded"] == [{"was": "report weekly", "now": "report monthly"}]
    assert seen["changes"]["removed"] == []
    with SessionLocal() as s:  # the old row is kept, marked cleared
        row = s.scalars(select(ContractSignature)).one()
        assert row.cleared_at is not None


def test_a_clause_change_clears_standing_signatures_in_its_own_transaction(world):
    nid = _ready(world["link"])
    _sign(nid, world["owner_a"][1])
    with SessionLocal() as s:
        neg = s.get(neg_svc.ContractNegotiation, nid)
        neg.state, neg.turn_side = "running", "from"  # a change is possible only when open
        s.commit()
        neg_svc.take_turn(s, negotiation_id=nid, side="from", new_clauses=["one more"])
    assert _read(nid)["signatures"] == []


def test_builders_get_the_earlier_version_until_the_last_signature(world):
    with SessionLocal() as s:
        links_svc.store_contract(s, home_project_id=world["b"], counterparty_project_id=world["a"],
                               body="the old contract", link_id=world["link"])
    assert _contract(world)["signed"] is False  # from before signing: in force, not signed
    assert _contract(world)["body"] == "the old contract"
    nid = _ready(world["link"])
    _sign(nid, world["owner_a"][1])
    assert _contract(world)["body"] == "the old contract"
    _sign(nid, world["owner_b"][1])
    c = _contract(world)
    assert c["body"] == "pay in 30 days\n\nreport weekly" and c["version"] == 2
    assert c["signed"] is True


def test_each_owner_gets_a_triage_row_until_they_sign_or_it_changes(world):
    nid = _ready(world["link"])

    def rows(project):
        with SessionLocal() as s:
            f = triage_svc.feed(s, project)
        return [r for r in f["rows"] if r["kind"] == "contract_signature"]

    assert len(rows(world["a"])) == 1 and len(rows(world["b"])) == 1
    _sign(nid, world["owner_a"][1])
    assert rows(world["a"]) == [] and len(rows(world["b"])) == 1
    with SessionLocal() as s:
        signing.send_back(s, negotiation_id=nid, user_id=world["owner_b"][1], note="no")
    assert rows(world["a"]) == [] and rows(world["b"]) == []
