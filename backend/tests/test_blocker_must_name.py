"""A blocker must name what it waits on (GRPH-1960).

GRPH-1953's builder wrote "Needs the `gban rules import` command and findings pipeline ...
which are not in this branch." Nothing tied that note to the work, so when it merged nothing
released the item and the P92 drain idled for hours. `update_item(blocker=...)` over MCP and
REST now takes a blocker only when it names an item key, a person or a decision, a typed wait,
or a blocking-fix filing.

GRPH-3352 adds the other half: marking a ticket blocked (update_item, create_item, REST)
needs a reason at all — a blocker, an unfinished dependency, a wait:* tag or a question —
and a blocker naming a person or a decision must say the step they take, not only that
they are needed.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Item, Link
from app.services import items as items_svc
from app.services.items import blocker_names_person_or_decision
from tests import attest

RULE = "build.blocker_names_what_it_waits_on"
TEXT_1953 = ("Needs the `gban rules import` command and findings pipeline (D1 parsers, D3 "
             "command), which are not in this branch.")


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


def _err(res) -> dict:
    assert res.get("isError"), res
    return res["structuredContent"]["error"]


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "k", "project_id": "core",
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _item(client, auth, title="x", **kw):
    return client.post("/api/items", json={"title": title, "project_id": "core", **kw},
                       headers=auth).json()


def _blocker(db, item_id):
    db.expire_all()
    return db.get(Item, item_id).blocker or ""


def _key(db, item):
    return db.get(Item, item["id"]).key


def _blocker_links(db, item_id):
    db.expire_all()
    return set(db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item_id,
        Link.reason == items_svc.BLOCKER_DEP_REASON)).all())


def test_the_1953_text_is_refused_over_mcp_and_nothing_is_written(client, auth, key, db):
    it = _item(client, auth)
    e = _err(_mcp(client, key, "update_item", {"id": it["id"], "blocker": TEXT_1953,
                                               "title": "renamed"}))
    assert e["code"] == "conflict"
    assert e.get("rule_id") == RULE or RULE in str(e)
    assert "item key" in e["message"]
    row = db.get(Item, it["id"])
    assert (row.blocker or "") == "" and row.title == "x"


def test_the_1953_text_is_refused_over_rest(client, auth, db):
    it = _item(client, auth)
    r = client.patch(f"/api/items/{it['id']}", json={"blocker": TEXT_1953}, headers=auth)
    assert r.status_code == 409, r.text
    assert r.json()["rule_id"] == RULE
    assert (db.get(Item, it["id"]).blocker or "") == ""


def test_the_1950_text_gives_two_links_and_releases_when_both_are_done(client, auth, key, db):
    d1, d3 = _item(client, auth, "D1 parsers"), _item(client, auth, "D3 command")
    it = _item(client, auth, "waits")
    text = (f"needs {_key(db, d1)} (D1 parsers) and {_key(db, d3)} (D3 command) to land "
            "first")
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "blocker": text}))
    assert _blocker(db, it["id"]) == text
    assert _blocker_links(db, it["id"]) == {d1["id"], d3["id"]}
    attest.complete(db, d1["id"])
    assert _blocker(db, it["id"]) == text, "one of two named items is still open"
    attest.complete(db, d3["id"])
    assert _blocker(db, it["id"]) == ""


@pytest.mark.parametrize("text", [
    "waiting on a decision about the schema",
    "needs a person to rotate the token",
    "the human owner has to say yes",
    "a person in legal must approve the release",
    "waiting on a decision between SQLite and Postgres",
])
def test_a_person_or_decision_is_accepted(client, key, auth, db, text):
    it = _item(client, auth)
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "blocker": text}))
    assert _blocker(db, it["id"]) == text


def test_a_typed_wait_is_accepted_whether_tagged_before_or_in_the_same_call(client, auth, key):
    it = _item(client, auth)
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked",
                                          "tags": ["wait:merge"], "blocker": "PR 12 open"}))
    other = _item(client, auth, tags=["wait:access"])
    r = client.patch(f"/api/items/{other['id']}", json={"blocker": "staging credentials"},
                     headers=auth)
    assert r.status_code == 200, r.text


def test_a_blocking_fix_filing_is_accepted(client, auth, key, db):
    it = _item(client, auth)
    text = f"GRPH-424242{items_svc.BLOCKING_FIX_BLOCKER_SUFFIX}"
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "blocker": text}))
    assert _blocker(db, it["id"]) == text


def test_a_key_that_resolves_to_nothing_is_refused_and_named(client, auth, key):
    it = _item(client, auth)
    e = _err(_mcp(client, key, "update_item", {"id": it["id"], "blocker": "needs GRPH-999999"}))
    assert e["code"] == "conflict" and "GRPH-999999" in e["message"]


def test_an_empty_blocker_still_clears(client, auth, key, db):
    dep = _item(client, auth)
    it = _item(client, auth)
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "blocker": f"needs {_key(db, dep)}"}))
    assert _blocker(db, it["id"])
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "blocker": ""}))
    assert _blocker(db, it["id"]) == ""


def test_a_gbfleet_hold_is_accepted(client, auth, key, db):
    it = _item(client, auth)
    text = ("external check still red: lint. Repo actions passed; not returned to the author. "
            "[gbfleet external check hold]")
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "blocker": text}))
    assert _blocker(db, it["id"]) == text


def test_naming_only_its_own_key_is_refused(client, auth, key, db):
    it = _item(client, auth)
    e = _err(_mcp(client, key, "update_item",
                  {"id": it["id"], "blocker": f"{_key(db, it)} needs the import command"}))
    assert e["code"] == "conflict"
    assert _blocker(db, it["id"]) == ""


# --- GRPH-3352: blocked needs a reason, and a person wait must say the step ---


def test_marking_blocked_with_no_reason_is_refused_over_mcp(client, auth, key, db):
    it = _item(client, auth)
    e = _err(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked",
                                               "title": "renamed"}))
    assert e["code"] == "conflict"
    assert e.get("rule_id") == RULE
    assert "blocker" in e["message"] and "wait:" in e["message"]
    row = db.get(Item, it["id"])
    assert row.status == "backlog" and row.title == "x"


def test_marking_blocked_with_no_reason_is_refused_over_rest(client, auth, db):
    it = _item(client, auth)
    r = client.patch(f"/api/items/{it['id']}", json={"status": "blocked"}, headers=auth)
    assert r.status_code == 409, r.text
    assert r.json()["rule_id"] == RULE
    assert "blocker" in r.json()["detail"]
    assert db.get(Item, it["id"]).status == "backlog"


def test_creating_blocked_with_no_reason_is_refused_over_mcp(client, auth, key, db):
    e = _err(_mcp(client, key, "create_item", {"title": "born blocked",
                                               "project_id": "core", "status": "blocked"}))
    assert e["code"] == "conflict"
    assert e.get("rule_id") == RULE
    assert db.scalars(select(Item).where(Item.title == "born blocked")).all() == []


def test_creating_blocked_with_no_reason_is_refused_over_rest(client, auth, db):
    r = client.post("/api/items", json={"title": "born blocked", "project_id": "core",
                                        "status": "blocked"}, headers=auth)
    assert r.status_code == 409, r.text
    assert r.json()["rule_id"] == RULE
    assert db.scalars(select(Item).where(Item.title == "born blocked")).all() == []


def test_blocked_with_an_unfinished_dependency_needs_no_text(client, auth, key, db):
    dep = _item(client, auth, "the work")
    it = _item(client, auth, "waits")
    db.add(Link(project_id="core", a=it["id"], b=dep["id"], type="dependency",
                reason="test", confidence=1.0))
    db.commit()
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked"}))
    db.expire_all()
    assert db.get(Item, it["id"]).status == "blocked"


def test_blocked_with_a_wait_tag_needs_no_text(client, auth, key, db):
    it = _item(client, auth)
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked",
                                          "tags": ["wait:deploy"]}))
    other = _item(client, auth, "rest wait")
    r = client.patch(f"/api/items/{other['id']}",
                     json={"status": "blocked", "tags": ["wait:access"]}, headers=auth)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.get(Item, it["id"]).status == "blocked"
    assert db.get(Item, other["id"]).status == "blocked"


def test_naming_an_open_ticket_can_mark_blocked(client, auth, key, db):
    dep = _item(client, auth, "the work")
    it = _item(client, auth, "waits")
    text = f"needs {_key(db, dep)}"
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked",
                                          "blocker": text}))
    db.expire_all()
    row = db.get(Item, it["id"])
    assert row.status == "blocked" and row.blocker == text


def test_a_question_filed_blocked_is_accepted(client, auth, key):
    res = _ok(_mcp(client, key, "create_item",
                   {"title": "q", "project_id": "core", "status": "blocked",
                    "issue": "an issue", "question": "Which?", "options": ["a", "b"]}))
    assert res["status"] == "blocked"
    r = client.post("/api/items", json={"title": "q2", "project_id": "core",
                                        "status": "blocked", "issue": "an issue", "question": "Which?",
                                        "options": ["a", "b"]}, headers=auth)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "blocked"


@pytest.mark.parametrize("text", [
    "waiting on a person",
    "Waiting on a person.",
    "needs a human",
    "waiting on a decision",
    # A leftover word that names no act and no work is not a step (GRPH-3352 bounce).
    "still waiting on a person here",
    "waiting on a person there",
    "waiting on a decision please",
    "needs a human soon",
])
def test_a_person_with_no_step_is_refused(client, auth, key, db, text):
    it = _item(client, auth)
    e = _err(_mcp(client, key, "update_item", {"id": it["id"], "blocker": text}))
    assert e["code"] == "conflict"
    assert e.get("rule_id") == RULE
    assert "step" in e["message"]
    assert _blocker(db, it["id"]) == ""


def test_a_person_with_no_step_is_refused_over_rest(client, auth, db):
    it = _item(client, auth)
    r = client.patch(f"/api/items/{it['id']}", json={"blocker": "waiting on a person"},
                     headers=auth)
    assert r.status_code == 409, r.text
    assert r.json()["rule_id"] == RULE
    assert (db.get(Item, it["id"]).blocker or "") == ""


@pytest.mark.parametrize("text", [
    "a person installs 2026.12.88, then the drain continues",
    "needs a person to renew the certificate",
    "needs a person to rerun CI",
    "the deploy failed. A human must reconcile the two manifests",
    "waiting on a person. Please reissue the certificate",
    "a person renews the certificate today",
    "needs a person: rerun CI",
])
def test_a_person_with_a_step_is_accepted(client, auth, key, db, text):
    it = _item(client, auth)
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked",
                                          "blocker": text}))
    db.expire_all()
    row = db.get(Item, it["id"])
    assert row.status == "blocked" and row.blocker == text

    other = _item(client, auth, "rest action")
    r = client.patch(f"/api/items/{other['id']}",
                     json={"status": "blocked", "blocker": text}, headers=auth)
    assert r.status_code == 200, r.text
    db.expire_all()
    row = db.get(Item, other["id"])
    assert row.status == "blocked" and row.blocker == text


@pytest.mark.parametrize("text", [
    "still waiting on a person here",
    "still waiting on a person today",
    "waiting on a person. Deploy failed",
    "waiting on a person. Review is pending",
    "waiting on a person. The deploy needs to be retried",
    "waiting on a person: review is pending",
    "waiting on a person: deploy failed",
    "waiting on a person: today",
    "a person is reviewing the release",
    "needs a human to be available",
    "needs a person to act",
    "waiting on a person today for the release",
    "waiting on a human until Friday",
    "waiting on a person in legal",
    "needs a person urgently",
    "waiting on a decision next week",
    "waiting on a decision on Friday",
    "waiting on a person for the release",
    "a person is needed to do something",
    "waiting on a person for 2026.12.88",
])
def test_wait_without_a_step_does_not_mark_blocked(client, auth, key, db, text):
    it = _item(client, auth)
    e = _err(_mcp(client, key, "update_item",
                  {"id": it["id"], "status": "blocked", "blocker": text}))
    assert e["code"] == "conflict"
    assert e.get("rule_id") == RULE
    assert "step" in e["message"]
    db.expire_all()
    row = db.get(Item, it["id"])
    assert row.status != "blocked" and (row.blocker or "") == ""

    other = _item(client, auth, "rest wait")
    r = client.patch(f"/api/items/{other['id']}",
                     json={"status": "blocked", "blocker": text}, headers=auth)
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["rule_id"] == RULE and "step" in body["detail"]
    db.expire_all()
    row = db.get(Item, other["id"])
    assert row.status != "blocked" and (row.blocker or "") == ""

    kept = "a person installs the release here today, then the drain continues"
    _ok(_mcp(client, key, "update_item",
             {"id": it["id"], "status": "blocked", "blocker": kept}))
    db.expire_all()
    row = db.get(Item, it["id"])
    assert row.status == "blocked" and row.blocker == kept


def test_a_person_wait_can_name_an_existing_ticket(client, auth, key, db):
    dep = _item(client, auth, "Review the release")
    it = _item(client, auth)
    for ref in (_key(db, it), "ZZZZ-999"):
        e = _err(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked",
                                                   "blocker": f"waiting on a person for {ref}"}))
        assert e["code"] == "conflict" and e["rule_id"] == RULE
    text = f"waiting on a person for {_key(db, dep)}"
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked",
                                          "blocker": text}))
    assert _blocker(db, it["id"]) == text


def test_an_already_blocked_ticket_stays_editable_without_a_reason(client, auth, key, db):
    it = _item(client, auth)
    row = db.get(Item, it["id"])
    row.status = "blocked"  # a legacy row: blocked before the rule, no reason recorded
    db.commit()
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "title": "renamed"}))
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked"}))
    r = client.patch(f"/api/items/{it['id']}",
                     json={"evidence": [{"kind": "note", "detail": "still editable"}]},
                     headers=auth)
    assert r.status_code == 200, r.text
    db.expire_all()
    row = db.get(Item, it["id"])
    assert row.status == "blocked" and row.title == "renamed"


def test_a_gbfleet_hold_can_mark_blocked(client, auth, key, db):
    it = _item(client, auth)
    text = ("external check still red: lint. Repo actions passed; not returned to the "
            "author. [gbfleet external check hold]")
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "status": "blocked",
                                          "blocker": text}))
    db.expire_all()
    row = db.get(Item, it["id"])
    assert row.status == "blocked" and row.blocker == text


# --- GRPH-3410: a named person or the owner, and a decision with its owner ---

_OWNER_STEPS = [
    "Waiting on a decision by Dana, the project owner: whether to accept the auth spec as built.",
    "Dana, the project owner, reads the auth spec and, if it is right, chooses \"Accept as built\".",
    "Waiting on a decision by Dana, the project owner: Dana reads the auth spec and chooses "
    "\"Accept as built\" on its page.",
    "the owner reads the spec and chooses Accept as built",
]


@pytest.mark.parametrize("text", _OWNER_STEPS)
def test_a_named_owner_step_is_accepted(client, key, auth, db, text):
    it = _item(client, auth)
    _ok(_mcp(client, key, "update_item", {"id": it["id"], "blocker": text}))
    assert _blocker(db, it["id"]) == text


@pytest.mark.parametrize("text", ["Waiting on the project owner", "waiting on a decision"])
def test_an_owner_or_decision_with_no_step_is_still_refused(client, key, auth, db, text):
    it = _item(client, auth)
    e = _err(_mcp(client, key, "update_item", {"id": it["id"], "blocker": text}))
    assert e["code"] == "conflict"
    assert _blocker(db, it["id"]) == ""


def test_only_its_own_key_says_it_cannot_wait_on_itself(client, key, auth, db):
    it = _item(client, auth)
    e = _err(_mcp(client, key, "update_item",
                  {"id": it["id"], "blocker": f"needs {_key(db, it)} to land"}))
    assert "cannot wait on itself" in e["message"]
    assert "resolve to no item" not in e["message"]


@pytest.mark.parametrize("text", _OWNER_STEPS)
def test_fleet_and_server_classify_owner_texts_alike(text):
    from app.services.items import _blocker_states_a_step
    assert blocker_names_person_or_decision(text) and _blocker_states_a_step(text)
    src = (Path(__file__).resolve().parents[2] / "fleet/src/gbfleet/supervisor.py").read_text()
    m = re.search(r"^_PERSON_OR_DECISION = re\.compile\((.+), re\.IGNORECASE\)$", src, re.M)
    assert m
    assert re.search(eval(m.group(1)), text, re.IGNORECASE)
