"""put_contract and a person's edit go into the negotiation, never into force (GRPH-3674)."""
import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import ContractNegotiation, Document
from app.services import negotiations as neg_svc
from app.services import project_links as links_svc
from tests.test_project_link_reach import _ok, _register, _key, world

V1 = "- Routes: GET /teal returns ok.\n- A missing gate is 404."
V2 = "- Routes: GET /teal returns ok and the gate.\n- A missing gate is 404.\n- Add POST /teal."


def _sides(client, auth, source, target):
    a_key, _ = _key(client, auth, source)
    b_key, _ = _key(client, auth, target)
    return (a_key, _register(client, a_key, "worker")), (b_key, _register(client, b_key, "worker"))


def _send(client, side, other, body):
    key, agent = side
    return _ok(client, key, "put_contract", {
        "counterparty_project_id": other, "body": body, "agent_id": agent})


def _versions():
    with SessionLocal() as s:
        return len(list(s.scalars(select(Document).where(Document.kind == "contract"))))


def _store(w, body):
    """A contract in force, with no negotiation open: the link's own is stopped first."""
    with SessionLocal() as s:
        link = links_svc.resolve_live(s, w.source, w.target, None)
        neg_svc.stop_for_link(s, link.id, reason="test setup")
        s.commit()
        links_svc.store_contract(
            s, home_project_id=w.target, counterparty_project_id=w.source, body=body)


def test_either_side_opens_or_joins_a_negotiation_and_stores_no_version(client, auth):
    w = world(client, auth, source="Prop Source", target="Prop Target")
    a, b = _sides(client, auth, w.source, w.target)
    _store(w, V1)
    assert _versions() == 1

    first = _send(client, a, w.target, V2)  # the linking side, its turn first
    assert first["sent"] is True and first["queued"] is False
    assert first["edited"] is False and first["filed"] is None
    assert first["needs_signatures"] is True
    neg_id = first["negotiation"]["id"]
    assert first["negotiation"]["state"] == "running"
    assert first["negotiation"]["turn_side"] == "to"
    assert _versions() == 1

    joined = _send(client, b, w.source, V2 + "\n- And a fourth rule.")  # the owner, its turn
    assert joined["negotiation"]["id"] == neg_id
    assert joined["sent"] is True and _versions() == 1
    with SessionLocal() as s:
        assert len(list(s.scalars(select(ContractNegotiation).where(
            ContractNegotiation.state != "stopped")))) == 1


def test_text_sent_out_of_turn_is_kept_and_used_on_the_senders_next_turn(client, auth):
    w = world(client, auth, source="Late Source", target="Late Target")
    a, b = _sides(client, auth, w.source, w.target)
    _store(w, V1)
    first = _send(client, a, w.target, V2)
    neg_id = first["negotiation"]["id"]  # now the `to` side's turn
    kept = _send(client, a, w.target, V2 + "\n- A later rule from A.")
    assert kept["sent"] is True and kept["queued"] is True
    with SessionLocal() as s:
        neg = s.get(ContractNegotiation, neg_id)
        assert len(neg.pending_proposals) == 1
        assert neg.turn_side == "to"
        assert "A later rule" not in " ".join(c.text for c in neg_svc.clauses(s, neg_id))
        # The `to` side answers every clause waiting for it; the turn then returns to `from`,
        # where the kept text is used.
        waiting = [c for c in neg_svc.clauses(s, neg_id) if neg_svc.waiting_for(c, "to")]
        answers = [{"clause_id": c.id, "verb": "accept"} for c in waiting]
        answers[0] = {"clause_id": waiting[0].id, "verb": "counter", "text": "Counter text."}
        neg_svc.take_turn(s, negotiation_id=neg_id, side="to", answers=answers)
    with SessionLocal() as s:
        neg = s.get(ContractNegotiation, neg_id)
        assert neg.pending_proposals == []
        assert "A later rule from A." in [c.text for c in neg_svc.clauses(s, neg_id)]
        assert neg.turn_side == "to"  # the kept text was `from`'s turn, so `to` is next again


def test_the_current_contract_sent_unchanged_starts_nothing(client, auth):
    w = world(client, auth, source="Same Source", target="Same Target")
    a, _b = _sides(client, auth, w.source, w.target)
    _store(w, V1)
    same = _send(client, a, w.target, V1)
    assert same["sent"] is False
    assert same["negotiation"] is None
    assert "unchanged" in same["reason"]
    with SessionLocal() as s:
        assert list(s.scalars(select(ContractNegotiation).where(
            ContractNegotiation.state != "stopped"))) == []
    assert _versions() == 1


def test_a_proposal_starts_a_negotiation_with_no_shared_work_and_the_choice_off(client, auth):
    w = world(client, auth, source="Off Source", target="Off Target")
    a, _b = _sides(client, auth, w.source, w.target)
    with SessionLocal() as s:
        link = links_svc.resolve_live(s, w.source, w.target, None)
        link.agree_contract = False
        s.commit()
    sent = _send(client, a, w.target, V1)
    assert sent["sent"] is True and sent["negotiation"]["state"] == "running"
    assert _versions() == 0


def test_plan_turn_classifies_clauses(client, auth):
    class C:
        def __init__(self, id, position, text, state="agreed", accepted=("from", "to")):
            self.id, self.position, self.text = id, position, text
            self.state, self.accepted_by = state, list(accepted)

    rows = [C(1, 1, "Answer within a day."), C(2, 2, "Pay on receipt."), C(3, 3, "Use TLS.")]
    answers, new = neg_svc.plan_turn(
        rows, "from", ["Answer within an hour.", "Pay on receipt.", "Log every call."])
    by = {a["clause_id"]: a for a in answers}
    assert by[1]["verb"] == "counter" and by[1]["text"] == "Answer within an hour."
    assert 2 not in by  # unchanged and agreed
    assert by[3]["verb"] in ("refuse", "counter")
    assert neg_svc.plan_turn(rows, "from", [r.text for r in rows]) == ([], [])
