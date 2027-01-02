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


# ---- an owner of each project agrees (GRPH-3740) -----------------------------


def _owner(*project_ids):
    """A person who owns these projects."""
    s = SessionLocal()
    try:
        uid = "usr_" + uuid.uuid4().hex[:8]
        s.add(User(id=uid, name="o", handle=uid, email=f"{uid}@x.test", password_hash="x"))
        s.flush()
        for pid in project_ids:
            s.add(Membership(user_id=uid, project_id=pid, role="owner", access="write"))
        s.commit()
        return {"Authorization": f"Bearer {create_access_token(uid)}"}, uid
    finally:
        s.close()


def _reach(from_id):
    from app.services import project_links as svc

    s = SessionLocal()
    try:
        return svc.reaches(s, from_id)
    finally:
        s.close()


def _triage_links(client, headers, pid):
    rows = client.get(f"/api/projects/{pid}/triage", headers=headers).json()["rows"]
    return [r for r in rows if r["kind"] == "project_link"]


def _answer(client, headers, link_id, verb="accept", **body):
    return client.post(f"/api/project-links/{link_id}/{verb}", json=body, headers=headers)


def test_an_owner_of_only_the_linked_project_asks_and_the_asking_owner_must_agree(client, auth):
    a, b = _pair(client, auth)  # `auth` owns both
    h, uid = _owner(b)
    h_a, _ = _owner(a)
    # h owns b, can write a through membership
    s = SessionLocal()
    try:
        s.add(Membership(user_id=uid, project_id=a, role="member", access="write"))
        s.commit()
    finally:
        s.close()
    r = _ask(client, h, a, b)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["consent"] == "requested"
    assert body["waiting_for_project_ids"] == [a]
    assert _reach(a) == [] and _reach(b) == []
    # the asker owns b, so b's owner is not asked again; a's owner is
    assert _triage_links(client, h, b) == []
    assert len(_triage_links(client, h_a, a)) == 1
    # the person who asked cannot answer for a project they do not own
    assert _answer(client, h, body["id"]).status_code == 403
    ok = _answer(client, h_a, body["id"])
    assert ok.status_code == 200 and ok.json()["consent"] == "live"
    assert b in _reach(a)


def test_an_owner_of_both_still_gets_a_live_link_from_one_call(client, auth):
    a, b = _pair(client, auth)
    h, _ = _owner(a, b)
    r = _ask(client, h, a, b)
    assert r.status_code == 201 and r.json()["consent"] == "live"
    assert r.json()["waiting_for_project_ids"] == []


def test_an_owner_of_neither_goes_live_only_after_an_owner_of_each_accepts(client, auth):
    a, b = _pair(client, auth)
    h, _ = _writer(a, b)
    h_a, _ = _owner(a)
    h_b, _ = _owner(b)
    link = _ask(client, h, a, b).json()
    assert link["consent"] == "requested"
    assert sorted(link["waiting_for_project_ids"]) == sorted([a, b])
    first = _answer(client, h_b, link["id"])
    assert first.status_code == 200 and first.json()["consent"] == "requested"
    assert first.json()["waiting_for_project_ids"] == [a]
    assert b not in _reach(a)
    # a project that has agreed no longer shows it; the other still does
    assert _triage_links(client, h_b, b) == []
    assert len(_triage_links(client, h_a, a)) == 1
    assert _answer(client, h_b, link["id"]).status_code == 403  # already agreed
    second = _answer(client, h_a, link["id"])
    assert second.json()["consent"] == "live" and b in _reach(a)


def test_either_owners_decline_ends_the_request(client, auth):
    a, b = _pair(client, auth)
    h, _ = _writer(a, b)
    h_a, _ = _owner(a)
    h_b, _ = _owner(b)
    link = _ask(client, h, a, b).json()
    assert _answer(client, h_b, link["id"]).status_code == 200
    declined = _answer(client, h_a, link["id"], "decline")
    assert declined.status_code == 200 and declined.json()["consent"] == "declined"
    assert _reach(a) == []


def test_each_owner_may_turn_actions_off_and_they_add_up(client, auth):
    a, b = _pair(client, auth)
    h, _ = _writer(a, b)
    h_a, _ = _owner(a)
    h_b, _ = _owner(b)
    link = _ask(client, h, a, b, forward_actions=["read_prds", "read_tickets"]).json()
    _answer(client, h_b, link["id"], forward_actions=["read_prds", "read_tickets"][:1])
    done = _answer(client, h_a, link["id"], forward_actions=[])
    assert done.status_code == 200
    assert done.json()["forward_actions"] == []
    assert sorted(done.json()["turned_off"]["forward"]) == ["read_prds", "read_tickets"]
    wrong = _answer(client, h_a, link["id"], forward_actions=["open_tickets"])
    assert wrong.status_code == 409  # already answered


def test_widening_after_one_owner_agreed_does_not_keep_that_agreement(client, auth):
    """Asker owns neither. A trims the back list off; the asker widens it again.

    B accepting must not put the widened list live: A's earlier agreement was
    for the trimmed list, and A never agreed to the eight (GRPH-3740 bounce)."""
    a, b = _pair(client, auth)
    h, _ = _writer(a, b)
    h_a, _ = _owner(a)
    h_b, _ = _owner(b)
    link = _ask(client, h, a, b, back_actions=["read_prds"]).json()
    trimmed = _answer(client, h_a, link["id"], back_actions=[])
    assert trimmed.status_code == 200 and trimmed.json()["consent"] == "requested"
    assert trimmed.json()["back_actions"] == []
    widened = client.patch(f"/api/projects/{a}/links/{link['id']}",
                           json={"back_actions": list(la.ALL_ACTIONS)}, headers=h)
    assert widened.status_code == 200, widened.text
    body = widened.json()
    assert body["consent"] == "requested"
    assert a in body["waiting_for_project_ids"]
    assert body["from_agreed_at"] is None
    after_b = _answer(client, h_b, link["id"])
    assert after_b.status_code == 200, after_b.text
    assert after_b.json()["consent"] == "requested"
    assert _reach(a) == [] and _reach(b) == []
    done = _answer(client, h_a, link["id"], back_actions=[])
    assert done.status_code == 200 and done.json()["consent"] == "live"
    assert done.json()["back_actions"] == []


def test_asking_again_after_removal_does_not_skip_the_asking_owner(client, auth):
    a, b = _pair(client, auth)
    h, uid = _owner(b)
    s = SessionLocal()
    try:
        s.add(Membership(user_id=uid, project_id=a, role="member", access="write"))
        s.commit()
    finally:
        s.close()
    h_a, _ = _owner(a)
    link = _ask(client, h, a, b).json()
    _answer(client, h_a, link["id"], back_actions=[])
    assert client.delete(f"/api/projects/{a}/links/{link['id']}", headers=h_a).status_code in (200, 204)
    again = _ask(client, h, a, b)
    assert again.status_code == 201
    assert again.json()["consent"] == "requested"
    assert again.json()["waiting_for_project_ids"] == [a]
    assert _reach(a) == []


def test_a_link_live_before_the_upgrade_stays_live_and_is_not_asked_about(client, auth):
    a, b = _pair(client, auth)
    s = SessionLocal()
    try:
        s.add(ProjectLink(id="pjl_old" + uuid.uuid4().hex[:6], from_project_id=a,
                          to_project_id=b, created_by_user_id="x", consent="live"))
        s.commit()
    finally:
        s.close()
    assert b in _reach(a)
    assert _triage_links(client, auth, a) == [] and _triage_links(client, auth, b) == []
    row = client.get(f"/api/projects/{a}/links", headers=auth).json()["results"][0]
    assert row["waiting_for_project_ids"] == []


def test_the_picker_says_an_owner_is_asked_unless_the_asker_owns_both(client, auth):
    a, b = _pair(client, auth)
    h, uid = _owner(b)
    s = SessionLocal()
    try:
        s.add(Membership(user_id=uid, project_id=a, role="member", access="write"))
        s.commit()
    finally:
        s.close()
    by = {r["project_id"]: r for r in
          client.get(f"/api/projects/{a}/link-targets", headers=h).json()["results"]}
    assert by[b]["standing"] == "owner_asked"


def _two_sessions(link_id):
    """Two sessions that have both read the link before either writes (GRPH-3744)."""
    s1, s2 = SessionLocal(), SessionLocal()
    return s1, s2, s1.get(ProjectLink, link_id), s2.get(ProjectLink, link_id)


def test_two_owners_accepting_at_once_leave_the_link_live(client, auth):
    from app.services import project_links as svc

    a, b = _pair(client, auth)
    h, _ = _writer(a, b)
    h_a, uid_a = _owner(a)
    h_b, uid_b = _owner(b)
    link = _ask(client, h, a, b).json()
    s1, s2, l1, l2 = _two_sessions(link["id"])
    try:
        assert svc.pending_sides(l1) == ["to", "from"] and svc.pending_sides(l2) == ["to", "from"]
        assert svc.decide(s1, l1, user_id=uid_b, accept=True, sides=("to",))
        assert svc.decide(s2, l2, user_id=uid_a, accept=True, sides=("from",))
        assert l2.consent == "live" and svc.pending_sides(l2) == []
    finally:
        s1.close()
        s2.close()
    s = SessionLocal()
    try:
        assert s.get(ProjectLink, link["id"]).consent == "live"
    finally:
        s.close()


def test_an_accept_that_crosses_a_widening_leaves_the_link_waiting(client, auth):
    from app.services import project_links as svc

    a, b = _pair(client, auth)
    h, uid_w = _writer(a, b)
    h_a, uid_a = _owner(a)
    h_b, uid_b = _owner(b)
    link = _ask(client, h, a, b, back_actions=["read_prds"]).json()
    assert _answer(client, h_b, link["id"]).json()["consent"] == "requested"
    s1, s2, l1, l2 = _two_sessions(link["id"])
    try:
        # the asker widens; A read the request before that and now accepts
        svc.change_request(s1, l1, user_id=uid_w, back_actions=list(la.ALL_ACTIONS))
        assert svc.decide(s2, l2, user_id=uid_a, accept=True, sides=("from",)) is False
    finally:
        s1.close()
        s2.close()
    s = SessionLocal()
    try:
        row = s.get(ProjectLink, link["id"])
        assert row.consent == "requested"
        assert svc.pending_sides(row) == ["from"] or "from" in svc.pending_sides(row)
    finally:
        s.close()
