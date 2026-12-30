"""GRPH-2668: a PRD-link request reaches the receiving project's Triage and a notification
at request time — not only the org's Link oversight page and the 72h stale reminder."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import Alert, Organization, OrgMembership, Project, User, utcnow
from app.services import alerts as alerts_svc
from app.services import links as L
from app.services import oversight as O
from app.services import prds as prds_svc
from app.services import requests as req_svc
from app.services import triage as triage_svc
from app.services.links import Caller


@pytest.fixture()
def world(client):
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        db.add(Organization(id="o1", name="O1"))
        db.flush()
        db.add_all([Project(id="pa", name="A", tag="PAA", org_id="o1"),
                    Project(id="pb", name="B", tag="PBB", org_id="o1"),
                    User(id="u_owner", name="Olive", handle="olive", email="o@x.io",
                         password_hash="x")])
        db.flush()
        db.add(OrgMembership(org_id="o1", user_id="u_owner", role="owner"))
        a = prds_svc.create_prd(db, title="A one", project_id="pa")
        b = prds_svc.create_prd(db, title="B two", project_id="pb")
        yield db, a, b
    finally:
        db.close()


def _a():
    return Caller(readable=["pa"], writable=["pa"], is_agent=True, label="agent-a", owner="Ann")


def _b():
    return Caller(readable=["pb"], writable=["pb"], label="Bob", owner="Bob")


def _live(db, kind, link_id):
    return list(db.scalars(select(Alert).where(
        Alert.kind == kind, Alert.item_id == link_id, Alert.cleared_at.is_(None))))


def test_request_puts_a_row_on_receiving_triage_and_alerts_at_request_time(world):
    db, a, b = world
    link = L.request_prd_link(db, _a(), a.id, b.id, reason="need the console contract")

    # Link oversight still lists the request. That page listing it is the old path.
    # The inbox row and the bell below are what this item adds: dropping either write
    # fails this test while this oversight row remains.
    view = O.overview(db, db.get(User, "u_owner"), "o1")
    assert any(t["link"]["id"] == link.id for t in view["threads"])

    feed = triage_svc.feed(db, "pb")
    row = next(r for r in feed["rows"] if r["id"] == link.id)
    assert row["kind"] == "prd_link"
    assert row["reason"] == "need the console contract"
    assert row["by"] == _a().who
    assert row["from"]["id"] == a.key and row["to"]["id"] == b.key
    assert row["to"]["title"] == b.title
    assert "title" not in row["from"]  # a pending link shares no far-side title
    assert feed["failed_sources"] == []
    assert row["view"] == "needs_you"  # a link request is a person's to decide (GRPH-3344)
    assert feed["counts"]["needs_you"] >= 1 and feed["counts"]["all"] >= 1

    # The requesting project's Triage does not carry the receiving project's decision.
    assert all(r["id"] != link.id for r in triage_svc.feed(db, "pa")["rows"])

    # The notification exists at request time, before any stale sweep.
    alerts = _live(db, O.REQUEST_KIND, link.id)
    assert alerts and {al.user_id for al in alerts} == {"u_owner"}
    assert all(al.project_id == "pb" for al in alerts)
    assert O.sweep(db, "o1")["raised"] == 0  # fresh: no stale reminder yet
    # The org-owner fallback recipient sees it in the bell (GRPH-P104 S5).
    bell = alerts_svc.list_for_user(db, "u_owner")
    assert any(al["kind"] == O.REQUEST_KIND for al in bell["alerts"])


def test_re_request_of_a_pending_link_writes_no_second_alert(world):
    db, a, b = world
    link = L.request_prd_link(db, _a(), a.id, b.id, reason="r")
    before = len(_live(db, O.REQUEST_KIND, link.id))
    assert L.request_prd_link(db, _a(), a.id, b.id, reason="again").id == link.id
    assert len(_live(db, O.REQUEST_KIND, link.id)) == before


def test_accept_removes_the_row_and_clears_the_notification(world):
    db, a, b = world
    link = L.request_prd_link(db, _a(), a.id, b.id, reason="r")
    assert _live(db, O.REQUEST_KIND, link.id)
    L.accept_prd_link(db, _b(), link.id)
    assert all(r["id"] != link.id for r in triage_svc.feed(db, "pb")["rows"])
    assert not _live(db, O.REQUEST_KIND, link.id)


def test_decline_removes_the_row_and_clears_the_notification(world):
    db, a, b = world
    link = L.request_prd_link(db, _a(), a.id, b.id, reason="r")
    L.decline_prd_link(db, _b(), link.id, reason="not now")
    assert all(r["id"] != link.id for r in triage_svc.feed(db, "pb")["rows"])
    assert not _live(db, O.REQUEST_KIND, link.id)


def test_a_failing_link_source_is_named_not_an_empty_queue(world, monkeypatch):
    db, a, b = world
    L.request_prd_link(db, _a(), a.id, b.id, reason="r")
    req_svc.create_request(db, type_="bug", title="Crash", project_id="pb")

    def boom(*a, **k):
        raise RuntimeError("link source down")

    monkeypatch.setattr(triage_svc, "_prd_link_rows", boom)
    feed = triage_svc.feed(db, "pb")
    assert "prd_links" in feed["failed_sources"]
    assert all(r["kind"] != "prd_link" for r in feed["rows"])
    assert any(r["kind"] == "bug" for r in feed["rows"])  # the other sources still answered


def test_stale_reminder_still_raises_and_a_decision_clears_both(world):
    db, a, b = world
    link = L.request_prd_link(db, _a(), a.id, b.id, reason="r")
    link.created_at = utcnow() - timedelta(hours=O.DEFAULT_STALE_HOURS + 1)
    db.commit()
    assert O.sweep(db, "o1")["raised"] >= 1
    assert _live(db, O.REQUEST_KIND, link.id) and _live(db, O.KIND, link.id)
    L.accept_prd_link(db, _b(), link.id)
    assert not _live(db, O.REQUEST_KIND, link.id) and not _live(db, O.KIND, link.id)


def test_waiting_and_held_counts_include_pending_links_and_move_on_a_decision(world):
    db, a, b = world
    link = L.request_prd_link(db, _a(), a.id, b.id, reason="r")
    triage_svc.forget_held_waiting("pb")
    page = triage_svc.feed(db, "pb")["counts"]["needs_you"]
    assert triage_svc.waiting_count(db, "pb") == page
    assert triage_svc.held_waiting_count(db, "pb") == page
    L.accept_prd_link(db, _b(), link.id)
    assert triage_svc.held_waiting_count(db, "pb") == triage_svc.feed(db, "pb")["counts"]["needs_you"]


def _sign_in(client, db, uid, access):
    from app.models import Membership
    from app.security.passwords import hash_password

    db.add(User(id=uid, name=uid, handle=uid, email=f"{uid}@example.com",
                password_hash=hash_password("graphban")))
    db.flush()
    db.add(OrgMembership(org_id="o1", user_id=uid, role="member"))
    db.add(Membership(user_id=uid, project_id="pb", role="member", access=access))
    db.commit()
    r = client.post("/api/auth/login",
                    json={"email": f"{uid}@example.com", "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _link_rows(client, headers):
    r = client.get("/api/projects/pb/triage", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["failed_sources"] == []
    return [row for row in r.json()["rows"] if row["kind"] == "prd_link"]


@pytest.mark.parametrize("decision,body", [("accept", None), ("decline", {"reason": "not now"})])
def test_the_row_says_who_can_decide_and_the_decide_route_agrees(world, client, decision, body):
    """GRPH-2810: `can_decide` on the Triage row is the viewer's write access on the receiving
    project — the flag Link oversight carries, and what the decide route enforces."""
    db, a, b = world
    link = L.request_prd_link(db, _a(), a.id, b.id, reason="r")
    writer = _sign_in(client, db, "u_writer", "write")
    reader = _sign_in(client, db, "u_reader", "read")

    for uid, headers, may in (("u_writer", writer, True), ("u_reader", reader, False)):
        [row] = _link_rows(client, headers)
        assert row["id"] == link.id and row["can_decide"] is may
        [seen] = O.overview(db, db.get(User, uid), "o1")["threads"]
        assert seen["can_decide"] is may

    url = f"/api/prd-links/{link.id}/{decision}"
    assert client.post(url, json=body, headers=reader).status_code == 403
    assert len(_link_rows(client, writer)) == 1  # the refusal decided nothing
    assert client.post(url, json=body, headers=writer).status_code == 200
    assert _link_rows(client, writer) == []


def test_a_feed_read_for_nobody_offers_no_decision(world):
    db, a, b = world
    L.request_prd_link(db, _a(), a.id, b.id, reason="r")
    [row] = [r for r in triage_svc.feed(db, "pb")["rows"] if r["kind"] == "prd_link"]
    assert row["can_decide"] is False
