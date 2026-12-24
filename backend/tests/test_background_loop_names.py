"""GRPH-2797: every background loop's transactions carry an ``application_name``.

``pg_stat_activity`` showed a backend idle in transaction for over a minute and nothing
said which loop owned it. Each pass now opens its session with ``main._loop_session``,
and on Postgres every transaction of that session is ``graphban:<loop>``.

Sabotage: put ``SessionLocal()`` back in any ``_*_pass`` and
``test_every_background_pass_opens_a_named_session`` names the function. Drop the
``event.listen`` in ``_loop_session`` and ``test_each_transaction_of_a_loop_session_is_
named`` fails on every engine.
"""
from __future__ import annotations

import inspect
import re

import pytest
from sqlalchemy import text

import app.main as main
from app.db import engine


def _passes() -> dict[str, str]:
    """Source of every function a loop runs in its worker thread."""
    return {
        name: inspect.getsource(fn) for name, fn in vars(main).items()
        if inspect.isfunction(fn) and fn.__module__ == main.__name__
        and re.fullmatch(r"_(one_)?\w+_pass", name)
    }


def test_every_background_pass_opens_a_named_session():
    passes = _passes()
    assert len(passes) >= 12, sorted(passes)  # an empty scan would pass everything below
    names: list[str] = []
    for fn, source in passes.items():
        assert "SessionLocal()" not in source, f"{fn} opens an unnamed session"
        found = re.findall(r'_loop_session\("([a-z_]+)"\)', source)
        assert found, f"{fn} opens no named session"
        names += found
    assert len(names) == len(set(names)), "two passes share a name"
    assert {"project_sync_flush", "judge_refresh"} <= set(names)


def test_every_loop_runs_a_pass_that_was_scanned():
    """THE CALL. A loop that opened its own session inline would be outside the scan."""
    passes = _passes()
    loops = {
        name: inspect.getsource(fn) for name, fn in vars(main).items()
        if inspect.iscoroutinefunction(fn) and name.endswith("_loop")
    }
    assert len(loops) >= 12, sorted(loops)
    for name, source in loops.items():
        assert "SessionLocal()" not in source, f"{name} opens a session of its own"
        assert any(f"to_thread({fn}" in source for fn in passes), f"{name} runs no pass"


@pytest.mark.parametrize("run, patched, expected", [
    ("_project_sync_flush_pass", "app.services.project_sync_flush.flush_once",
     "graphban:project_sync_flush"),
    ("_one_memory_judge_pass", "app.services.memory.run_judge_refresh",
     "graphban:judge_refresh"),
])
def test_the_pass_hands_its_named_session_to_the_work(client, monkeypatch, run, patched,
                                                      expected):
    seen: dict = {}

    def work(db, *args, **kwargs):
        seen["name"] = db.info.get("application_name")
        return 0

    monkeypatch.setattr(patched, work)
    getattr(main, run)()
    assert seen == {"name": expected}


class _Connection:
    def __init__(self, dialect: str):
        self.dialect = type("Dialect", (), {"name": dialect})()
        self.sql: list[str] = []

    def exec_driver_sql(self, statement):
        self.sql.append(statement)


def test_the_name_is_set_for_the_transaction_only_and_only_on_postgres():
    session = type("S", (), {"info": {"application_name": "graphban:probe"}})()
    pg = _Connection("postgresql")
    main._name_transaction(session, None, pg)
    # LOCAL: it ends with the transaction, so the pooled connection goes back unnamed.
    assert pg.sql == ["SET LOCAL application_name = 'graphban:probe'"]
    lite = _Connection("sqlite")
    main._name_transaction(session, None, lite)
    assert lite.sql == []


def test_each_transaction_of_a_loop_session_is_named(client, monkeypatch):
    named: list[str] = []
    monkeypatch.setattr(
        main, "_name_transaction",
        lambda session, _txn, _conn: named.append(session.info["application_name"]))
    db = main._loop_session("probe")
    try:
        db.execute(text("SELECT 1"))
        db.commit()
        db.execute(text("SELECT 1"))
        db.rollback()
    finally:
        db.close()
    assert named == ["graphban:probe", "graphban:probe"]


@pytest.mark.skipif(engine.dialect.name != "postgresql",
                    reason="application_name is a Postgres setting")
def test_pg_stat_activity_names_the_loop_while_its_transaction_is_open(client):
    def seen_by_another_backend(pid: int) -> str:
        with engine.connect() as watcher:
            return watcher.execute(text(
                "SELECT application_name FROM pg_stat_activity WHERE pid = :pid"
            ), {"pid": pid}).scalar()

    db = main._loop_session("probe")
    try:
        pid = db.execute(text("SELECT pg_backend_pid()")).scalar()
        assert db.execute(text("SELECT current_setting('application_name')")).scalar() \
            == "graphban:probe"
        assert seen_by_another_backend(pid) == "graphban:probe"
        db.commit()
        # The transaction is over and the connection is back in the pool, unnamed.
        assert seen_by_another_backend(pid) != "graphban:probe"
        db.execute(text("SELECT 1"))  # the next transaction is named again
        assert db.execute(text("SELECT current_setting('application_name')")).scalar() \
            == "graphban:probe"
    finally:
        db.close()
