"""GRPH-3458 (GRPH-P160 S2): is a live spec still current."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.services import documents as docs
from app.services import spec_evidence as ev
from app.services import stack as stack_svc
from tests.test_documents import (  # noqa: F401 — fixtures and builders shared with that module
    _SPEC_DIAGRAM, _accept, _history, _idea, db, pid)

BODY = "## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\nmust hold"


def _map(monkeypatch, *, live="up", edges=(("api", "db", "sql"),), extra=(), label="API",
         freshness="mapped"):
    boxes = [{"id": i, "label": label if i == "api" else i, "kind": "service", "liveness": live}
             for i in ("api", "db", *extra)]
    doc = {"boxes": boxes, "freshness": freshness, "gaps": [], "commit": "abc",
           "connections": [{"from": a, "to": b, "protocol": p, "label": "x"}
                           for a, b, p in edges]}
    monkeypatch.setattr(stack_svc, "export_map", lambda db, project_id, **_k: doc)


def _live(db, pid):
    db.expire_all()
    return next(r for r in reversed(_history(db, pid, "auth-flow")) if r.governing)


def _go_live(db, pid):
    _idea(db, pid, BODY, by="user:u1")
    _accept(db, pid, by="user:u2")
    return _live(db, pid)


def _status(db, pid):
    return ev.currency(db, _live(db, pid))


def test_the_shape_is_stored_when_a_version_goes_live(db, pid, monkeypatch):
    _map(monkeypatch)
    doc = _go_live(db, pid)
    assert doc.stack_shape == {"boxes": ["api", "db"], "connections": [["api", "db", "sql"]]}
    assert _status(db, pid)["status"] == ev.CURRENT


def test_adding_removing_or_reconnecting_makes_it_changed_and_lists_what(db, pid, monkeypatch):
    _map(monkeypatch)
    _go_live(db, pid)
    _map(monkeypatch, extra=("cache",))
    got = _status(db, pid)
    assert got["status"] == ev.CHANGED and got["added"] == ["cache"] and got["removed"] == []
    _map(monkeypatch, edges=())
    got = _status(db, pid)
    assert got["status"] == ev.CHANGED and got["removed"] == ["api > db (sql)"]
    _map(monkeypatch, edges=(("api", "db", "grpc"),))
    got = _status(db, pid)
    assert got["added"] == ["api > db (grpc)"] and got["removed"] == ["api > db (sql)"]


def test_a_liveness_or_label_change_is_not_a_change(db, pid, monkeypatch):
    _map(monkeypatch)
    _go_live(db, pid)
    _map(monkeypatch, live="down", label="Renamed API")
    assert _status(db, pid)["status"] == ev.CURRENT


def test_more_than_twelve_months_is_overdue_and_a_change_wins(db, pid, monkeypatch):
    _map(monkeypatch)
    doc = _go_live(db, pid)
    late = datetime.now(timezone.utc) + timedelta(days=366)
    assert ev.currency(db, doc, now=late)["status"] == ev.OVERDUE
    soon = datetime.now(timezone.utc) + timedelta(days=300)
    assert ev.currency(db, doc, now=soon)["status"] == ev.CURRENT
    _map(monkeypatch, extra=("cache",))
    assert ev.currency(db, doc, now=late)["status"] == ev.CHANGED


def test_no_map_then_or_no_current_map_now_is_not_comparable(db, pid, monkeypatch):
    _map(monkeypatch, freshness="unmapped")
    doc = _go_live(db, pid)
    assert doc.stack_shape is None
    _map(monkeypatch)
    assert _status(db, pid)["status"] == ev.NOT_COMPARABLE
    # a map stored, then a stale or unreadable one now
    other = _live(db, pid)
    other.stack_shape = {"boxes": ["api", "db"], "connections": []}
    db.commit()
    _map(monkeypatch, edges=(), freshness="stale")
    assert _status(db, pid)["status"] == ev.NOT_COMPARABLE

    def boom(*a, **k):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(stack_svc, "export_map", boom)
    assert _status(db, pid)["status"] == ev.NOT_COMPARABLE


def test_an_unreadable_map_never_refuses_accepting(db, pid, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(stack_svc, "export_map", boom)
    out = _go_live(db, pid)
    assert out.status == docs.LOCKED and out.stack_shape is None


def test_reading_currency_writes_nothing(db, pid, monkeypatch):
    _map(monkeypatch)
    _go_live(db, pid)
    before = [(r.id, r.stack_shape) for r in _history(db, pid, "auth-flow")]
    ev.live_specs(db, pid)
    db.expire_all()
    assert before == [(r.id, r.stack_shape) for r in _history(db, pid, "auth-flow")]
    assert ev.live_specs(db, pid)[0]["currency"]["status"] == ev.CURRENT


def _review(db, pid, **kw):
    args = dict(project_id=pid, slug="auth-flow", reviewed_by="user:u1", at_commit="c0ffee",
                actor="user:u1")
    args.update(kw)
    return ev.review_spec(db, **args)


def test_still_correct_clears_changed_and_overdue_and_makes_no_version(db, pid, monkeypatch):
    _map(monkeypatch)
    doc = _go_live(db, pid)
    text, versions = doc.spec_text_hash, len(_history(db, pid, "auth-flow"))
    # Backdate created_at past 12 months so OVERDUE is true from go-live time.
    # A currency() that still reads created_at after a review cannot then report CURRENT.
    doc.created_at = datetime.now(timezone.utc) - timedelta(days=400)
    db.commit()
    db.expire_all()
    assert _status(db, pid)["status"] == ev.OVERDUE
    out = _review(db, pid)
    assert out["status"] == ev.CURRENT
    live = _live(db, pid)
    assert live.reviewed_by.startswith("user:") and live.reviewed_commit == "c0ffee"
    assert live.reviewed_at is not None
    assert live.spec_text_hash == text and len(_history(db, pid, "auth-flow")) == versions

    _map(monkeypatch, extra=("cache",))
    assert _status(db, pid)["status"] == ev.CHANGED
    out = _review(db, pid)
    assert out["status"] == ev.CURRENT and out["added"] == [] and out["removed"] == []
    live = _live(db, pid)
    assert live.spec_text_hash == text and len(_history(db, pid, "auth-flow")) == versions
    late = datetime.now(timezone.utc) + timedelta(days=300)
    assert ev.currency(db, live, now=late)["status"] == ev.CURRENT
    later = datetime.now(timezone.utc) + timedelta(days=366)
    assert ev.currency(db, live, now=later)["status"] == ev.OVERDUE


def test_an_agent_cannot_record_still_correct(db, pid, monkeypatch):
    import pytest
    from app import errors
    _map(monkeypatch)
    _go_live(db, pid)
    with pytest.raises(errors.Validation):
        _review(db, pid, reviewed_by="", actor="agent:a1")
    with pytest.raises(errors.Validation):
        _review(db, pid, at_commit=" ")
    assert _live(db, pid).reviewed_by == ""


def test_rest_review_route_records_the_signed_in_person(client, auth, db, pid, monkeypatch):
    """POST /api/specs/review is the person's form: the session identity is stored,
    an empty commit is refused, and currency comes back current."""
    from app.models import User
    from sqlalchemy import select

    _map(monkeypatch)
    _go_live(db, pid)
    empty = client.post("/api/specs/review", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "commit": ""})
    assert empty.status_code == 422 and "commit" in empty.json()["detail"]

    res = client.post("/api/specs/review", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "commit": "c0ffee"})
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["status"] == ev.CURRENT
    uid = db.scalars(select(User).where(User.email == "alex@ascme-labs.com")).first().id
    live = _live(db, pid)
    assert live.reviewed_by == f"user:{uid}" and live.reviewed_commit == "c0ffee"
    assert live.reviewed_at is not None
