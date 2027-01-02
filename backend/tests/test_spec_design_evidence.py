"""GRPH-3464 (GRPH-P160 S7): what the Evidence tab shows, and that reading it writes nothing."""
from __future__ import annotations

from sqlalchemy import select

from app.models import Document
from app.services import documents as docs
from app.services import spec_evidence as ev
from app.services import stack as stack_svc
from tests.test_documents import (  # noqa: F401 — fixtures and builders shared with that module
    _accept, _idea, db, pid)
from tests.test_spec_labels import BASE
from tests.test_spec_match import FULL, HEAD, _map, _spec


def _keys(got):
    return [t["key"] for t in got["todo"]]


def test_no_live_spec_has_no_evidence(db, pid):
    assert ev.design_evidence(db, pid, "auth-flow") is None


def test_no_map_is_a_thing_to_do_never_a_pass(db, pid, monkeypatch):
    _spec(db, pid, FULL)
    _map(monkeypatch, freshness="unmapped")
    got = ev.design_evidence(db, pid, "auth-flow")
    assert got["match"]["status"] == "no_map"
    assert "update_map" in _keys(got) and got["blocking"] is False
    assert all(t["blocking"] is False for t in got["todo"])


def test_author_approval_and_unknown_approver_each_name_an_action(db, pid, monkeypatch):
    _map(monkeypatch)
    _idea(db, pid, "## D\n```mermaid\n" + FULL + "\n```\nb\n\n## Rules\nmust hold", by="user:u1")
    _accept(db, pid, by="user:u1")
    got = ev.design_evidence(db, pid, "auth-flow")
    assert "independent_approval" in _keys(got)
    row = next(t for t in got["todo"] if t["key"] == "independent_approval")
    assert row["who"] == "person"
    assert "settle_commit" not in _keys(got)


def test_differences_in_each_direction_are_one_settle_row(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, HEAD + "web[Web]\nweb --> web2[Other]\n%% stack web: web/\n")
    got = ev.design_evidence(db, pid, "auth-flow")
    assert "settle_match" in _keys(got)
    assert got["match"]["counts"]["components_recorded_not_drawn"] >= 1


def test_contradicted_label_is_a_thing_to_do(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, BASE + "%% link browser > api: auth=session, transit=tls\n")
    got = ev.design_evidence(db, pid, "auth-flow")
    assert got["labels"]["counts"]["crossings_contradicted"] == 1
    assert "fix_labels" in _keys(got)


def test_a_rule_check_shows_the_real_level_and_it_changes(db, pid, monkeypatch):
    _map(monkeypatch)
    body = "## D\n```mermaid\n" + FULL + "\n```\nb\n\n## Rules\n- keep it [check: rule some-rule]\n- plain\n"
    _idea(db, pid, body, by="user:u1")
    _accept(db, pid, by="user:u2")
    from app.services import rules as rules_svc
    monkeypatch.setattr(rules_svc, "levels_in_force", lambda db, p: {"some-rule": "observe"})
    r = ev.design_evidence(db, pid, "auth-flow")["rules"]["rules"]
    assert r[0]["level"] == "observe" and r[0]["status"] == "failing"
    assert r[1]["level"] == "report" and r[1]["status"] == "unchecked"
    monkeypatch.setattr(rules_svc, "levels_in_force", lambda db, p: {"some-rule": "enforce"})
    assert ev.design_evidence(db, pid, "auth-flow")["rules"]["rules"][0]["level"] == "enforce"
    monkeypatch.setattr(rules_svc, "levels_in_force", lambda db, p: {})
    assert ev.design_evidence(db, pid, "auth-flow")["rules"]["rules"][0]["level"] == "report"


def test_summary_counts_equal_the_counts_sent_and_reading_writes_nothing(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, FULL)
    before = [(d.id, d.version, d.status) for d in db.scalars(select(Document)).all()]
    got = ev.design_summary(db, pid)
    assert got["sent"] == ev.design_sent(db, pid, list(ev.DESIGN_CAPABILITIES))
    assert got["specs"][0]["slug"] == "auth-flow"
    assert got["specs"][0]["todo_count"] == ev.design_evidence(db, pid, "auth-flow")["todo_count"]
    db.expire_all()
    assert before == [(d.id, d.version, d.status) for d in db.scalars(select(Document)).all()]


def test_get_document_carries_the_same_evidence(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, FULL)
    got = docs.get_document(db, pid, slug="auth-flow")
    assert got["evidence"] == ev.design_evidence(db, pid, "auth-flow")


def test_still_correct_commit_is_the_project_head_not_the_approval(db, pid, monkeypatch):
    _map(monkeypatch)
    _idea(db, pid, "## Design\n```mermaid\n" + FULL + "\n```\nbuilt\n\n## Rules\nmust hold", by="user:u1")
    _accept(db, pid, by="user:u2", commit="approvedA")
    monkeypatch.setattr(stack_svc, "project_head_sha", lambda db, p, **_k: "headB")
    got = ev.design_evidence(db, pid, "auth-flow")
    assert got["approval"]["commit"] == "approvedA"
    assert got["project_head_sha"] == "headB"
    monkeypatch.setattr(stack_svc, "project_head_sha", lambda db, p, **_k: None)
    unknown = ev.design_evidence(db, pid, "auth-flow")
    assert unknown["project_head_sha"] == ""
    assert unknown["approval"]["commit"] == "approvedA"


def test_label_todo_is_plain_words_without_a_zero_part(db, pid, monkeypatch):
    _map(monkeypatch)
    from tests.test_spec_labels import BASE
    _spec(db, pid, BASE + "%% link browser > api: auth=session\n")
    got = ev.design_evidence(db, pid, "auth-flow")
    row = next(t for t in got["todo"] if t["key"] == "fix_labels")
    assert "(s)" not in row["action"]
    assert "Correct 0" not in row["action"]
    assert row["action"].startswith("Add ")
    crossing = next(c for c in got["labels"]["crossings"] if not c["labelled"])
    assert crossing["auth"] == "session" and not crossing["transit"]


def test_rule_todos_name_the_rule(db, pid, monkeypatch):
    _map(monkeypatch)
    body = "## D\n```mermaid\n" + FULL + "\n```\nb\n\n## Rules\n- keep it [check: rule some-rule]\n- plain statement\n"
    _idea(db, pid, body, by="user:u1")
    _accept(db, pid, by="user:u2")
    from app.services import rules as rules_svc
    monkeypatch.setattr(rules_svc, "levels_in_force", lambda db, p: {"some-rule": "observe"})
    got = ev.design_evidence(db, pid, "auth-flow")
    actions = [t["action"] for t in got["todo"]]
    assert any("keep it" in a for a in actions)
    assert any("plain statement" in a for a in actions)


def test_security_review_needed_reviewed_and_turned_off(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, FULL)
    from app.services import spec_reviews as reviews
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=True, actor="user:u2")
    needed = ev.design_evidence(db, pid, "auth-flow")
    assert needed["security_review"]["status"] == "needed"
    assert "security_review" in _keys(needed)
    row = next(t for t in needed["todo"] if t["key"] == "security_review")
    assert row["who"] == "agent"
    assert needed["todo_count"] == docs.get_document(db, pid, slug="auth-flow")["evidence"]["todo_count"]
    assert ev.design_summary(db, pid)["specs"][0]["todo_count"] == needed["todo_count"]
    reviews.record_review(db, project_id=pid, slug="auth-flow", commit="abc123",
                          sound=["ok"], not_checked=["n"], reviewer="user:u2")
    # GRPH-3796: a review that is not independent leaves the row, and the row says why.
    shared = ev.design_evidence(db, pid, "auth-flow")
    assert shared["security_review"]["status"] == "needed"
    assert shared["security_review"]["not_independent"] is True
    assert shared["security_review"]["review"]["status"] == "Reviewed"
    row = next(t for t in shared["todo"] if t["key"] == "security_review")
    assert row["action"] == "Get the security review done"
    assert "not independent" in row["why"]
    assert needed["security_review"]["not_independent"] is False
    assert "not independent" not in next(
        t for t in needed["todo"] if t["key"] == "security_review")["why"]
    reviews.record_review(db, project_id=pid, slug="auth-flow", commit="abc123",
                          sound=["ok"], not_checked=["n"], reviewer="user:u3", independent=True)
    reviewed = ev.design_evidence(db, pid, "auth-flow")
    assert reviewed["security_review"]["not_independent"] is False
    assert reviewed["security_review"]["status"] == "reviewed"
    assert "security_review" not in _keys(reviewed)
    reviews.set_review_required(db, project_id=pid, slug="auth-flow", required=False,
                                reason="Describes a test page with no real data.", actor="user:u2")
    off = ev.design_evidence(db, pid, "auth-flow")
    assert off["security_review"]["status"] == "turned_off"
    assert off["security_review"]["set_by"] == "user:u2"
    assert "test page" in off["security_review"]["reason"]
    assert "security_review" not in _keys(off)


def test_design_summary_computes_project_wide_checks_once(db, pid, monkeypatch):
    _map(monkeypatch)
    _spec(db, pid, FULL)
    _idea(db, pid, "## Design\n```mermaid\n" + FULL + "\n```\nbuilt\n\n## Rules\nmust hold",
          by="user:u1", slug="other-flow")
    _accept(db, pid, by="user:u2", slug="other-flow")
    calls = {"match": 0, "labels": 0, "rules": 0}
    real = {"match": ev.match, "labels": ev.labels, "rules": ev.rule_checks}

    def wrap(name):
        def inner(*a, **k):
            calls[name] += 1
            return real[name](*a, **k)
        return inner

    monkeypatch.setattr(ev, "match", wrap("match"))
    monkeypatch.setattr(ev, "labels", wrap("labels"))
    monkeypatch.setattr(ev, "rule_checks", wrap("rules"))
    ev.design_summary(db, pid)
    # design_sent already runs each check once; the per-spec loop must reuse those
    # results rather than running them again for every live spec.
    assert calls["match"] <= 2 and calls["labels"] <= 2 and calls["rules"] <= 2
