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
