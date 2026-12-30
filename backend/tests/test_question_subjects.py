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
    args = {"title": "when to cut", "issue": "an issue", "question": "When do we cut the next Beta?",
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
    assert item.decision == {"question": "When do we cut the next Beta?", "options": [], "issue": "an issue"}
    # Two questions with no subject never refuse each other.
    assert not _ask(client, key).get("isError")


def test_a_subject_needs_a_question(db):
    with pytest.raises(ValueError, match="send `question`"):
        items_svc.create_item(db, project_id="core", title="x", subject="next-beta")


def test_rest_files_kind_and_subject_and_refuses_a_second_open_one(client, auth):
    made = client.post("/api/items", headers=auth, json={
        "title": "pick", "project_id": "core", "status": "blocked", "issue": "an issue", "question": "Which?",
        "question_kind": "priority", "subject": "rest-subject"})
    assert made.status_code == 201, made.text
    assert made.json()["decision"]["question_kind"] == "priority"
    assert made.json()["decision"]["subject"] == "rest-subject"
    again = client.post("/api/items", headers=auth, json={
        "title": "pick", "project_id": "core", "issue": "an issue", "question": "Which now?",
        "subject": "rest-subject"})
    assert again.status_code == 409, again.text
    assert made.json()["id"] in again.text


def test_the_rules_are_registered():
    ids = {r.id for r in rules.RULES}
    assert {"decision.one_open_per_subject", "decision.subject_names_project"} <= ids


# --- GRPH-3342: a session watching a drain files its question before asking in chat, and
# adds the arbiter's recommendation as a follow-up. The deliverable is prose, so these tests
# assert each statement is in the skill text — the source and both generated copies — and in
# the stored scheduler prompt. The copies-match-source check is gen_subagents.py --check. ---

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SKILL_COPIES = ("cli/src/gban/skills/{slug}/SKILL.md",
                 ".claude/skills/{slug}/SKILL.md",
                 ".agents/skills/{slug}/SKILL.md")


def _skill_bodies(slug):
    return [(_ROOT / rel.format(slug=slug)).read_text(encoding="utf-8")
            for rel in _SKILL_COPIES]


def _stored_prompt(slug):
    # The skill's single fenced block is the self-contained scheduler prompt.
    body = (_ROOT / _SKILL_COPIES[0].format(slug=slug)).read_text(encoding="utf-8")
    return body.split("```")[1]


def test_answer_files_and_hands_over_in_the_same_turn_it_asks():
    for body in _skill_bodies("graphban-answer"):
        assert "ask the person in chat in the same turn" in body
        assert "answer_wait(needs_person=true)" in body
        assert "Asking never waits for the arbiter" in body
        assert "with a link to the question" in body
        assert "create_item" in body and "question_kind" in body


def test_stored_prompt_reads_the_handed_question_and_prints_one_follow_up():
    prompt = _stored_prompt("graphban-answer")
    assert "already handed to a person" in prompt
    assert "needs_person_at" in prompt
    assert "rulings" in prompt and "out_of_date" in prompt
    assert "follow-up" in prompt and "decline" in prompt
    # Dedup across fires that share no memory: the marker is an evidence note on the question.
    assert "share no memory" in prompt
    assert "evidence" in prompt
    assert "ruling id" in prompt and "already printed" in prompt


def test_hidden_recommendation_only_exists_and_none_after_answered():
    for body in _skill_bodies("graphban-answer"):
        assert "says only that a recommendation exists" in body
        assert "None after the question is answered" in body
    prompt = _stored_prompt("graphban-answer")
    assert "say only that a recommendation exists" in prompt
    assert "none after the question is answered" in prompt


def test_recommendation_is_neither_source_nor_answer_and_accept_stays_on_triage():
    for body in _skill_bodies("graphban-answer"):
        assert "It is not a source and not an answer" in body
        assert "Accept stays on the Triage page" in body


def test_unstick_files_a_question_through_graphban_answer():
    for body in _skill_bodies("graphban-unstick"):
        assert "graphban-answer" in body
        assert "person's choice" in body
        assert "answer_wait(needs_person=true)" in body
        assert "in the same turn" in body


def test_watch_wave_points_the_follow_up_at_graphban_answer():
    for body in _skill_bodies("watch-wave"):
        assert "follow-up" in body and "graphban-answer" in body
        assert "clears no wait" in body


def test_triage_doc_says_chat_follow_up_and_accept_stays_on_triage():
    text = " ".join((_ROOT / "docs/triage.md").read_text(encoding="utf-8").split())
    assert "in chat as a follow-up" in text
    assert "Accept stays on the Triage page" in text
