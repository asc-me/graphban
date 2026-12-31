"""GRPH-3532: a failing Stack map read never breaks a spec page, and is read once."""
from __future__ import annotations

from sqlalchemy import text

from app.services import spec_evidence as ev
from app.services import stack as stack_svc
from tests.test_documents import _accept, _idea, db, pid  # noqa: F401
from tests.test_spec_currency import BODY, _map


def _three_live(db, pid, monkeypatch):
    _map(monkeypatch)
    for slug in ("one", "two", "three"):
        _idea(db, pid, BODY, by="user:u1", slug=slug)
        _accept(db, pid, by="user:u2", slug=slug)


def test_a_database_error_in_the_read_leaves_the_session_usable(db, pid, monkeypatch):
    _three_live(db, pid, monkeypatch)

    def boom(db_, project_id, **_k):
        db_.execute(text("select * from table_that_does_not_exist"))

    monkeypatch.setattr(stack_svc, "export_map", boom)
    rows = ev.live_specs(db, pid)
    assert rows and all(r["currency"]["status"] == ev.NOT_COMPARABLE for r in rows)
    assert db.execute(text("select 1")).scalar() == 1


def test_the_map_is_read_once_for_many_live_specs(db, pid, monkeypatch):
    _three_live(db, pid, monkeypatch)
    real, calls = stack_svc.export_map, []
    monkeypatch.setattr(stack_svc, "export_map",
                        lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    rows = ev.live_specs(db, pid)
    assert len(rows) == 3 and len(calls) == 1
