"""GRPH-3345: a question says what the issue is and what its asker recommends and why."""
from __future__ import annotations

import json

import pytest

from app.db import SessionLocal
from app.mcp_server import _as_arbiter_material
from app.models import Item
from app.services import rulings as rulings_svc
from app.services import waits as waits_svc


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "QuestionIssue"},
                       headers=auth).json()["id"]


def _key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "k", "project_id": proj},
                       headers=auth).json()["plaintext"]


def _create(client, key, args):
    r = client.post("/api/mcp", headers={"X-API-Key": key}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "create_item", "arguments": args}}).json()["result"]
    text = r["content"][0]["text"]
    return r.get("isError"), text


def _ok(client, key, args):
    err, text = _create(client, key, args)
    assert not err, text
    return json.loads(text)


def test_a_new_question_without_an_issue_is_refused_and_says_what_to_add(client, auth, proj):
    key = _key(client, auth, proj)
    err, text = _create(client, key, {"title": "q", "question": "Which?", "options": ["a", "b"]})
    assert err and "`issue`" in text and "Nothing was written" in text


def test_issue_and_recommendation_are_returned_and_absent_when_not_filed(client, auth, proj):
    key = _key(client, auth, proj)
    with_rec = _ok(client, key, {
        "title": "q", "question": "Which?", "options": ["a", "b"], "issue": "Two stores exist.",
        "recommended": "b", "recommended_reason": "cheaper"})
    assert with_rec["decision"]["issue"] == "Two stores exist."
    assert with_rec["decision"]["asker_recommendation"] == {"option": "b", "reason": "cheaper"}
    bare = _ok(client, key, {"title": "q2", "question": "Which?", "options": ["a"], "issue": "x"})
    assert "asker_recommendation" not in bare["decision"]


@pytest.mark.parametrize("extra, word", [
    ({"recommended": "a"}, "recommended_reason"),
    ({"recommended": "zzz", "recommended_reason": "r"}, "'zzz'"),
    ({"recommended_reason": "r"}, "recommended_reason"),
])
def test_a_bad_recommendation_is_refused_naming_the_problem(client, auth, proj, extra, word):
    key = _key(client, auth, proj)
    err, text = _create(client, key, {"title": "q", "question": "Which?", "options": ["a", "b"],
                                      "issue": "i", **extra})
    assert err and word in text


def test_text_recommendation_and_version_is_unchanged_by_it(db):
    from app.services import items as items_svc
    a = items_svc.create_item(db, project_id="core", title="a", question="Which?", options=["x"],
                              issue="i", recommended_text="neither", recommended_reason="why")
    b = items_svc.create_item(db, project_id="core", title="b", question="Which?", options=["x"])
    assert waits_svc.decision_dict(a)["asker_recommendation"] == {"text": "neither", "reason": "why"}
    assert rulings_svc.question_version(a) == rulings_svc.question_version(b)
    assert "issue" not in waits_svc.decision_dict(b)


def test_the_arbiter_is_told_the_recommendation_is_the_askers_opinion():
    out = _as_arbiter_material({"decision": {"asker_recommendation": {"option": "a", "reason": "r"}}})
    assert "not a source" in out["decision"]["asker_recommendation_note"]
    assert out["decision"]["asker_recommendation"]["option"] == "a"
    assert "reason" in out["decision"]["asker_recommendation"]
