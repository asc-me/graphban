"""Asking with an action list, trimming it, and one link for both directions (GRPH-3667)."""
import uuid

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Event, Membership, ProjectLink, User
from app.security.jwt import create_access_token
from app.services import link_actions as la

pytestmark = pytest.mark.link_consent


def _project(client, auth, name):
    r = client.post("/api/projects", json={"name": name + uuid.uuid4().hex[:4]}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _writer(*project_ids):
    """A person who can write these projects without owning them."""
    s = SessionLocal()
    try:
        uid = "usr_" + uuid.uuid4().hex[:8]
        s.add(User(id=uid, name="w", handle=uid, email=f"{uid}@x.test", password_hash="x"))
        s.flush()
        for pid in project_ids:
            s.add(Membership(user_id=uid, project_id=pid, role="member", access="write"))
        s.commit()
        return {"Authorization": f"Bearer {create_access_token(uid)}"}, uid
    finally:
        s.close()


def _ask(client, headers, src, dst, **body):
    return client.post(f"/api/projects/{src}/links", json={"to_project_id": dst, **body},
                       headers=headers)


def _pair(client, auth):
    return _project(client, auth, "a"), _project(client, auth, "b")


def test_an_owner_of_both_gets_a_live_link_and_a_writer_gets_a_request(client, auth):
    a, b = _pair(client, auth)
    r = _ask(client, auth, a, b)
    assert r.status_code == 201 and r.json()["consent"] == "live"
    assert r.json()["forward_actions"] == list(la.ALL_ACTIONS)
    assert r.json()["agree_contract"] is True
    c, d = _pair(client, auth)
    headers, _ = _writer(c, d)
    r = _ask(client, headers, c, d, back_actions=["read_prds"], agree_contract=False)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["consent"] == "requested"
    assert body["back_actions"] == ["read_prds"]
    assert body["forward_actions"] == list(la.ALL_ACTIONS)
    assert body["agree_contract"] is False


def test_the_asker_can_change_a_request_until_it_is_answered(client, auth):
    a, b = _pair(client, auth)
    headers, _ = _writer(a, b)
    link = _ask(client, headers, a, b).json()
    r = client.patch(f"/api/projects/{a}/links/{link['id']}",
                     json={"forward_actions": ["read_tickets"]}, headers=headers)
    assert r.status_code == 200 and r.json()["forward_actions"] == ["read_tickets"]
    other, _ = _writer(a, b)
    assert client.patch(f"/api/projects/{a}/links/{link['id']}",
                        json={"forward_actions": []}, headers=other).status_code == 403
    assert client.post(f"/api/project-links/{link['id']}/accept", headers=auth).status_code == 200
    late = client.patch(f"/api/projects/{a}/links/{link['id']}",
                        json={"forward_actions": ["read_prds"]}, headers=headers)
    assert late.status_code == 409


def test_the_other_owner_can_turn_off_but_not_turn_on_and_the_asker_is_told(client, auth):
    a, b = _pair(client, auth)
    headers, _ = _writer(a, b)
    link = _ask(client, headers, a, b, forward_actions=["read_tickets", "read_prds"]).json()
    wrong = client.post(f"/api/project-links/{link['id']}/accept",
                        json={"forward_actions": ["read_prds", "open_tickets"]}, headers=auth)
    assert wrong.status_code == 422 and "open tickets" in wrong.text
    s = SessionLocal()
    try:
        assert s.get(ProjectLink, link["id"]).consent == "requested"
    finally:
        s.close()
    ok = client.post(f"/api/project-links/{link['id']}/accept",
                     json={"forward_actions": ["read_prds"]}, headers=auth)
    assert ok.status_code == 200, ok.text
    assert ok.json()["forward_actions"] == ["read_prds"]
    assert ok.json()["turned_off"]["forward"] == ["read_tickets"]
    s = SessionLocal()
    try:
        ev = s.scalars(select(Event).where(
            Event.action == "accept_project_link", Event.project_id == a)).all()
        assert ev and ev[-1].meta["turned_off_words"]["forward"] == ["read tickets"]
    finally:
        s.close()


def test_the_request_row_in_triage_carries_the_list(client, auth):
    a, b = _pair(client, auth)
    headers, _ = _writer(a, b)
    _ask(client, headers, a, b, forward_actions=["read_prds"])
    rows = client.get(f"/api/projects/{b}/triage", headers=auth).json()["rows"]
    row = next(r for r in rows if r["kind"] == "project_link")
    assert row["forward_actions"] == ["read_prds"]
    assert row["back_actions"] == list(la.ALL_ACTIONS)


def test_two_rows_show_as_one_link_and_removing_it_removes_both(client, auth):
    a, b = _pair(client, auth)
    out = _ask(client, auth, a, b).json()
    back = _ask(client, auth, b, a).json()
    client.put(f"/api/project-links/{out['id']}/actions",
               json={"direction": "forward", "actions": ["read_prds"]}, headers=auth)
    client.put(f"/api/project-links/{back['id']}/actions",
               json={"direction": "forward", "actions": ["read_specs"]}, headers=auth)
    res = client.get(f"/api/projects/{a}/links", headers=auth).json()["results"]
    assert len(res) == 1
    entry = res[0]
    assert sorted(entry["link_ids"]) == sorted([out["id"], back["id"]])
    # A's agents in B: A->B's own list. B's agents in A: B->A's own list.
    assert entry["mine_in_other"] == ["read_prds"]
    assert entry["other_in_mine"] == ["read_specs"]
    assert entry["direction"] == "out" and len(entry["rows"]) == 2
    assert client.delete(f"/api/projects/{a}/links/{out['id']}", headers=auth).status_code == 200
    after = client.get(f"/api/projects/{a}/links", headers=auth).json()["results"]
    assert len(after) == 1 and all(r["removed_at"] for r in after[0]["rows"])


def test_the_picker_says_who_owns_what(client, auth):
    a, b = _pair(client, auth)
    headers, _ = _writer(a)
    c = _project(client, auth, "c")
    res = client.get(f"/api/projects/{a}/link-targets", headers=auth).json()["results"]
    by = {r["project_id"]: r for r in res}
    assert by[b]["standing"] == "you_own"
    res = client.get(f"/api/projects/{a}/link-targets", headers=headers).json()["results"]
    assert res == []  # a writer sees only projects they can already read
    h2, _ = _writer(a, b)
    by = {r["project_id"]: r for r in
          client.get(f"/api/projects/{a}/link-targets", headers=h2).json()["results"]}
    assert by[b]["standing"] == "owner_asked" and c not in by
