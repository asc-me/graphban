"""A signed-in owner changes what agents can do over a link (GRPH-3666)."""
import json

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Event
from app.services import link_actions as la
from app.services import project_links as links_svc
from tests.test_project_link_consent import _key, _mcp, _person, _project

pytestmark = pytest.mark.link_consent


def _world(client, auth, tag):
    source = _project(client, auth, f"{tag} src")
    target = _project(client, auth, f"{tag} dst")
    key = _key(client, auth, source)
    res = _mcp(client, key, "create_project_link", {"to_project_id": target})
    link = json.loads(res["content"][0]["text"])
    assert link["consent"] == "requested"
    r = client.post(f"/api/project-links/{link['id']}/accept", headers=auth)
    assert r.status_code == 200, r.text
    owner_a, _ = _person(source, "owner")
    owner_b, _ = _person(target, "owner")
    return source, target, key, link["id"], owner_a, owner_b


def _put(client, headers, link_id, direction, actions):
    return client.put(f"/api/project-links/{link_id}/actions", headers=headers,
                      json={"direction": direction, "actions": actions})


def _events(project_id):
    s = SessionLocal()
    try:
        return list(s.scalars(select(Event).where(
            Event.project_id == project_id, Event.action == "change_link_actions")))
    finally:
        s.close()


def test_key_agent_and_stranger_are_refused(client, auth):
    source, target, key, link_id, owner_a, owner_b = _world(client, auth, "refuse")
    # an API key (even one an owner made) never reaches the route
    r = client.put(f"/api/project-links/{link_id}/actions", headers={"X-API-Key": key},
                   json={"direction": "forward", "actions": []})
    assert r.status_code in (401, 403), r.text
    # a person who owns neither project
    other = _project(client, auth, "refuse other")
    stranger, _ = _person(other, "owner")
    assert _put(client, stranger, link_id, "forward", []).status_code in (403, 404)
    # an owner of A cannot turn on an action in B
    off = [a for a in la.ALL_ACTIONS if a != "read_specs"]
    assert _put(client, owner_b, link_id, "forward", off).status_code == 200
    r = _put(client, owner_a, link_id, "forward", list(la.ALL_ACTIONS))
    assert r.status_code == 403, r.text
    # an owner of B cannot turn on what B's agents do in A (back: B's agents act in A)
    assert _put(client, owner_a, link_id, "back", []).status_code == 200
    r = _put(client, owner_b, link_id, "back", list(la.ALL_ACTIONS))
    assert r.status_code == 403, r.text


def test_owner_of_the_other_project_turns_off_what_their_agents_do(client, auth):
    source, target, key, link_id, owner_a, owner_b = _world(client, auth, "off")
    # back = B's agents in A; the owner of A ("the other project") may turn those off
    r = _put(client, owner_a, link_id, "back", ["read_prds"])
    assert r.status_code == 200, r.text
    assert r.json()["back_actions"] == ["read_prds"]
    # an owner of A may also turn off what A's agents do in B
    r = _put(client, owner_a, link_id, "forward", ["read_prds"])
    assert r.status_code == 200, r.text
    assert r.json()["forward_actions"] == ["read_prds"]
    # an owner of B can turn them back on
    r = _put(client, owner_b, link_id, "forward", list(la.ALL_ACTIONS))
    assert r.status_code == 200, r.text
    assert set(r.json()["forward_actions"]) == set(la.ALL_ACTIONS)


def _set_fixes_only(link_id, value=True):
    s = SessionLocal()
    try:
        row = s.get(links_svc.ProjectLink, link_id)
        row.back_fixes_only = value
        s.commit()
    finally:
        s.close()


def test_dependent_actions_drop_and_fixes_only_clears(client, auth):
    source, target, key, link_id, owner_a, owner_b = _world(client, auth, "dep")
    _set_fixes_only(link_id)
    r = _put(client, owner_b, link_id, "forward", ["edit_tickets", "read_prds"])
    assert r.status_code == 200
    assert r.json()["forward_actions"] == ["read_prds"]
    # owner of B does not own the from project, so the fixes-only limit stays
    assert r.json()["back_fixes_only"] is True
    _set_fixes_only(link_id)
    r = _put(client, owner_a, link_id, "forward", ["read_prds"])
    assert r.status_code == 200
    assert r.json()["forward_actions"] == ["read_prds"]
    assert r.json()["back_fixes_only"] is False


def test_only_the_from_project_owner_clears_fixes_only(client, auth):
    source, target, key, link_id, owner_a, owner_b = _world(client, auth, "fixonly")
    _set_fixes_only(link_id)
    r = _put(client, owner_b, link_id, "forward", ["read_prds"])
    assert r.status_code == 200, r.text
    assert r.json()["back_fixes_only"] is True
    stored_back = r.json()["back_actions"]
    r = _put(client, owner_b, link_id, "back", stored_back)
    assert r.status_code == 200, r.text
    assert r.json()["back_fixes_only"] is True
    r = _put(client, owner_a, link_id, "back", stored_back)
    assert r.status_code == 200, r.text
    assert r.json()["back_fixes_only"] is False


def test_rule_holds_an_action_off_and_turning_it_on_is_refused(client, auth, monkeypatch):
    source, target, key, link_id, owner_a, owner_b = _world(client, auth, "rule")
    assert _put(client, owner_b, link_id, "forward", ["read_prds"]).status_code == 200
    monkeypatch.setattr(links_svc, "_active_link_rules",
                        lambda db, link: [("rule_no_reads", frozenset({"file", "edit"}))])
    r = _put(client, owner_b, link_id, "forward", ["read_prds", "read_tickets"])
    assert r.status_code == 422, r.text
    assert "rule_no_reads" in r.json()["detail"]
    got = client.get(f"/api/projects/{target}/links", headers=owner_b).json()["results"][0]
    rows = {x["action"]: x for x in got["actions"]["forward"]}
    assert rows["read_prds"]["held_off_by_rule"] == "rule_no_reads"
    assert rows["read_prds"]["on"] is False
    assert rows["read_prds"]["can_turn_on"] is False
    assert rows["read_prds"]["can_turn_off"] is False
    assert rows["read_tickets"]["held_off_by_rule"] == "rule_no_reads"
    assert rows["read_tickets"]["on"] is False
    assert rows["read_tickets"]["can_turn_on"] is False
    assert rows["open_prds"]["held_off_by_rule"] is None
    assert rows["open_prds"]["can_turn_on"] is True


def test_a_change_appears_once_in_each_project_activity(client, auth):
    source, target, key, link_id, owner_a, owner_b = _world(client, auth, "audit")
    r = _put(client, owner_b, link_id, "forward", ["read_prds", "read_tickets"])
    assert r.status_code == 200, r.text
    for pid in (source, target):
        ev = _events(pid)
        assert len(ev) == 1
        meta = ev[0].meta
        assert meta["direction"] == "forward"
        assert meta["changed_by_user_id"] == ev[0].actor_id
        assert "edit_prds" in meta["turned_off"] and meta["turned_on"] == []
    # saving the same list again changes nothing and records nothing
    assert _put(client, owner_b, link_id, "forward", ["read_prds", "read_tickets"]).status_code == 200
    assert len(_events(target)) == 1


def test_unknown_action_is_422(client, auth):
    *_, link_id, owner_a, owner_b = _world(client, auth, "bad")
    assert _put(client, owner_b, link_id, "forward", ["fly"]).status_code == 422
    assert _put(client, owner_b, link_id, "sideways", []).status_code == 422


def test_a_gone_link_refuses_an_actions_save(client, auth):
    source, target, key, link_id, owner_a, owner_b = _world(client, auth, "gone")
    gone = client.delete(f"/api/projects/{target}/links/{link_id}", headers=owner_b)
    assert gone.status_code == 200, gone.text
    r = _put(client, owner_b, link_id, "forward", ["read_prds"])
    assert r.status_code == 409, r.text
    assert "gone" in r.json()["detail"]
    assert r.json().get("rule_id") == "project_links.actions_link_gone"
