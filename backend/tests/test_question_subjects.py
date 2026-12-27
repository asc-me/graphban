"""Question kinds and subjects (GRPH-3108, GRPH-P153 "Question kinds and subjects")."""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.services import items as items_svc
from app.services import rules
from app.services import waits


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _key(client, auth, project_id="core"):
    body = {"name": "asker", "scopes": ["read", "write"]}
    if project_id:
        body["project_id"] = project_id
    return client.post("/api/api-keys", json=body, headers=auth).json()["plaintext"]


def _mcp(client, key, tool, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ask(client, key, **extra):
    args = {"title": "when to cut", "question": "When do we cut the next Beta?",
            "status": "blocked", **extra}
    return _mcp(client, key, "create_item", args)


def test_an_unknown_kind_is_refused_and_the_refusal_lists_the_kinds(client, auth, db):
    key = _key(client, auth)
    res = _ask(client, key, question_kind="vibes")
    assert res.get("isError"), res
    text = str(res)
    for kind in waits.QUESTION_KINDS:
        assert kind in text
    with pytest.raises(ValueError, match="merge-order, send-back, scope, priority, release, other"):
        items_svc.create_item(db, project_id="core", title="q", question="Which?",
                              question_kind="vibes")


def test_a_second_question_on_an_open_subject_is_refused_naming_the_open_one(client, auth):
    key = _key(client, auth)
    first = _ask(client, key, subject="next-beta", question_kind="release")
    assert not first.get("isError"), first
    first_id = first["structuredContent"]["id"]
    assert first["structuredContent"]["decision"]["subject"] == "next-beta"
    assert first["structuredContent"]["decision"]["question_kind"] == "release"
    second = _ask(client, key, subject="Next-Beta", question="Is the Beta ready?")
    assert second.get("isError"), second
    assert first_id in str(second)
    assert "decision.one_open_per_subject" in str(second)


def test_the_same_subject_in_another_project_is_accepted(client, auth, db):
    other = client.post("/api/projects", json={"name": "Other"}, headers=auth).json()["id"]
    assert not _ask(client, _key(client, auth), subject="next-beta").get("isError")
    res = _ask(client, _key(client, auth, other), subject="next-beta", project_id=other)
    assert not res.get("isError"), res
    assert res["structuredContent"]["project_id"] == other
    assert "subject_answered_before" not in res["structuredContent"]


def test_a_key_seeing_several_projects_names_the_project_with_a_subject(client, auth):
    client.post("/api/projects", json={"name": "Second"}, headers=auth)
    key = _key(client, auth, project_id=None)
    res = _ask(client, key, subject="next-beta")
    assert res.get("isError"), res
    assert "decision.subject_names_project" in str(res) and "project_id" in str(res)
    ok = _ask(client, key, subject="next-beta", project_id="core")
    assert not ok.get("isError"), ok
    # Without a subject the same key files a question as it does today.
    plain = _ask(client, key, question="Something else?")
    assert not plain.get("isError"), plain


def test_a_subject_answered_before_returns_the_earlier_question_and_its_answer(client, auth, db):
    key = _key(client, auth)
    first = _ask(client, key, subject="next-beta", options=["friday", "monday"])
    first_id = first["structuredContent"]["id"]
    waits.answer_wait(db, first_id, choice="monday", text="after the freeze")
    again = _ask(client, key, subject="next-beta", question="Cut the Beta now?")
    assert not again.get("isError"), again
    earlier = again["structuredContent"]["subject_answered_before"]
    assert earlier["question"] == first_id
    assert earlier["text"] == "When do we cut the next Beta?"
    assert earlier["answer"]["choice"] == "monday"
    assert earlier["answer"]["text"] == "after the freeze"



def _found(client, key, query, **extra):
    res = _mcp(client, key, "search_items", {"query": query, "project_id": "core", **extra})
    assert not res.get("isError"), res
    return [row["id"] for row in res["structuredContent"]["results"]]


def test_search_items_finds_an_open_and_an_answered_question_by_its_subject(client, auth, db):
    """GRPH-3113: graphban-answer looks for a question on the same subject with search_items.
    The subject is matched, ignoring case, even when the title and question never say it.
    An answered question that carried its own work drops `wait:decision` and goes to `next`,
    so the skill searches by the subject alone, with no tag filter."""
    key = _key(client, auth)
    open_q = _ask(client, key, subject="Train-Seven")["structuredContent"]["id"]
    assert open_q in _found(client, key, "train-seven")
    assert open_q in _found(client, key, "TRAIN-SEVEN", status="blocked",
                            tags=["wait:decision"])
    waits.answer_wait(db, open_q, text="on friday")
    db.commit()
    assert open_q in _found(client, key, "train-seven")
    read = _mcp(client, key, "get_item_details", {"id": open_q})["structuredContent"]
    assert read["decision"]["subject"] == "Train-Seven"
    assert read["decision"]["answer"]["text"] == "on friday"
    assert _found(client, key, "no-such-subject") == []

def test_no_kind_and_no_subject_behaves_as_today_and_reads_other(client, auth, db):
    key = _key(client, auth)
    res = _ask(client, key)
    assert not res.get("isError"), res
    sc = res["structuredContent"]
    assert sc["decision"]["question_kind"] == "other"
    assert "subject" not in sc["decision"]
    assert "subject_answered_before" not in sc
    item = db.get(items_svc.Item, sc["id"]) or items_svc.get_item(db, sc["id"])
    # Stored exactly as before kinds existed.
    assert item.decision == {"question": "When do we cut the next Beta?", "options": []}
    # Two questions with no subject never refuse each other.
    assert not _ask(client, key).get("isError")


def test_a_subject_needs_a_question(db):
    with pytest.raises(ValueError, match="send `question`"):
        items_svc.create_item(db, project_id="core", title="x", subject="next-beta")


def test_rest_files_kind_and_subject_and_refuses_a_second_open_one(client, auth):
    made = client.post("/api/items", headers=auth, json={
        "title": "pick", "project_id": "core", "status": "blocked", "question": "Which?",
        "question_kind": "priority", "subject": "rest-subject"})
    assert made.status_code == 201, made.text
    assert made.json()["decision"]["question_kind"] == "priority"
    assert made.json()["decision"]["subject"] == "rest-subject"
    again = client.post("/api/items", headers=auth, json={
        "title": "pick", "project_id": "core", "question": "Which now?",
        "subject": "rest-subject"})
    assert again.status_code == 409, again.text
    assert made.json()["id"] in again.text


def test_the_rules_are_registered():
    ids = {r.id for r in rules.RULES}
    assert {"decision.one_open_per_subject", "decision.subject_names_project"} <= ids
