"""GRPH-2797: the judge-refresh single-runner guard holds no transaction open.

The guard used to be ``pg_try_advisory_xact_lock`` inside a transaction that stayed open
while ``refresh_judgements`` called judge models: ``pg_stat_activity`` showed that
connection ``idle in transaction`` for five minutes. It is now a session-level lock on a
connection that is committed at once and released in a ``finally``.

The ordering tests run on every engine against a recording connection, so the sabotage is
local: swap ``pg_try_advisory_lock`` back for the transaction-scoped call, or drop the
``commit`` before ``refresh_judgements``, and ``test_the_lock_connection_is_committed_
before_the_judges_run`` fails. The Postgres tests then pin what only a real server can
say: who holds the lock, in what state, and that it is gone afterwards.
"""
from __future__ import annotations

import threading

import pytest
from sqlalchemy import text

from app.db import SessionLocal, engine
from app.services import memory as mem_svc

postgres_only = pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="the advisory lock is Postgres-only; SQLite is one process",
)


# ---- the order of the guard's own statements, on any engine ---------------------------------

class _Result:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class _LockConn:
    """Records what the guard does to its lock connection, in order."""

    def __init__(self, log: list, *, got: bool = True, fail_on: str = ""):
        self.log = log
        self.got = got
        self.fail_on = fail_on

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append("close")
        return False

    def execute(self, statement, params=None):
        sql = str(statement)
        if self.fail_on and self.fail_on in sql:
            self.log.append(f"FAILED {sql}")
            raise RuntimeError("connection lost")
        self.log.append(sql)
        return _Result(self.got)

    def commit(self):
        self.log.append("commit")

    def rollback(self):
        self.log.append("rollback")

    def invalidate(self):
        self.log.append("invalidate")


class _Bind:
    class dialect:
        name = "postgresql"

    def __init__(self, conn):
        self.conn = conn

    def connect(self):
        return self.conn


class _Db:
    def __init__(self, conn):
        self.bind = _Bind(conn)

    def get_bind(self):
        return self.bind


def _guarded(monkeypatch, *, got=True, fail_on="", refresh=None):
    log: list = []

    def ran(db, project_id=None):
        log.append("refresh_judgements")
        return 4

    monkeypatch.setattr(mem_svc, "refresh_judgements", refresh or ran)
    return log, _Db(_LockConn(log, got=got, fail_on=fail_on))


def test_the_lock_connection_is_committed_before_the_judges_run(monkeypatch):
    log, db = _guarded(monkeypatch)
    assert mem_svc.run_judge_refresh(db) == 4
    assert log == [
        "SET application_name = 'graphban:judge_refresh'",
        "SELECT pg_try_advisory_lock(:k)",
        "commit",  # nothing is open on the lock connection while the models are asked
        "refresh_judgements",
        "rollback",
        "SELECT pg_advisory_unlock(:k)",
        "RESET application_name",
        "commit",
        "close",
    ]
    assert not any("xact" in entry for entry in log)


def test_a_pass_that_finds_the_lock_taken_does_nothing_and_unlocks_nothing(monkeypatch):
    log, db = _guarded(monkeypatch, got=False)
    assert mem_svc.run_judge_refresh(db) == 0
    assert "refresh_judgements" not in log
    # It never held the lock: an unlock here would be a warning from Postgres every pass.
    assert not any("pg_advisory_unlock" in entry for entry in log)
    assert log[-3:] == ["RESET application_name", "commit", "close"]


def test_the_lock_is_given_back_when_the_refresh_raises(monkeypatch):
    def boom(db, project_id=None):
        raise ValueError("judge provider fell over")

    log, db = _guarded(monkeypatch, refresh=boom)
    with pytest.raises(ValueError, match="judge provider fell over"):
        mem_svc.run_judge_refresh(db)
    assert log[-5:] == [
        "rollback", "SELECT pg_advisory_unlock(:k)", "RESET application_name", "commit",
        "close",
    ]


def test_a_failed_release_drops_the_connection_and_keeps_the_pass_error(monkeypatch):
    """A pooled connection that could not unlock would carry the lock back into the pool
    and every later pass, on any other connection, would find it taken. Invalidating
    closes the Postgres session, which frees it."""
    def boom(db, project_id=None):
        raise ValueError("the pass's own error")

    log, db = _guarded(monkeypatch, fail_on="pg_advisory_unlock", refresh=boom)
    with pytest.raises(ValueError, match="the pass's own error"):
        mem_svc.run_judge_refresh(db)
    assert "invalidate" in log

    log, db = _guarded(monkeypatch, fail_on="pg_advisory_unlock")
    assert mem_svc.run_judge_refresh(db) == 4  # the release failing is not the pass failing
    assert "invalidate" in log


def test_sqlite_has_nothing_to_arbitrate(monkeypatch, client):
    if engine.dialect.name == "postgresql":
        pytest.skip("covered by the Postgres tests below")
    monkeypatch.setattr(mem_svc, "refresh_judgements", lambda db, project_id=None: 7)
    db = SessionLocal()
    try:
        assert mem_svc.run_judge_refresh(db) == 7
    finally:
        db.close()


# ---- what the server says, Postgres only --------------------------------------------------------

def _holders(conn) -> list[tuple]:
    """``(pid, state, application_name, in_transaction)`` for every backend of this
    database that holds the judge-refresh lock. A bigint advisory key is stored as
    ``classid`` (high 32 bits) and ``objid`` (low 32 bits) with ``objsubid = 1``."""
    rows = conn.execute(text(
        "SELECT a.pid, a.state, a.application_name, a.xact_start IS NOT NULL"
        " FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
        " WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1"
        " AND ((l.classid::bigint << 32) | l.objid::bigint) = :k"
        " AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    ), {"k": mem_svc._JUDGE_REFRESH_LOCK}).all()
    return [tuple(row) for row in rows]


def _run_in_thread(out: dict) -> threading.Thread:
    def run():
        db = SessionLocal()
        try:
            out["returned"] = mem_svc.run_judge_refresh(db)
        except Exception as exc:  # noqa: BLE001 — handed to the test thread
            out["raised"] = exc
        finally:
            db.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


@postgres_only
def test_two_concurrent_passes_run_once_and_the_holder_is_idle_not_in_transaction(
        client, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def slow(db, project_id=None):
        calls.append(1)
        entered.set()
        assert release.wait(30), "the test never released the first pass"
        return 5

    monkeypatch.setattr(mem_svc, "refresh_judgements", slow)
    first: dict = {}
    thread = _run_in_thread(first)
    try:
        assert entered.wait(30), "the first pass never reached the judges"
        # The second pass, while the first is still asking its models.
        db = SessionLocal()
        try:
            assert mem_svc.run_judge_refresh(db) == 0
        finally:
            db.close()
        assert calls == [1], "both passes ran the refresh"
        with engine.connect() as watcher:
            holders = _holders(watcher)
        assert len(holders) == 1, holders
        _pid, state, application, in_transaction = holders[0]
        # `idle in transaction` is the defect: it holds a snapshot open for as long as the
        # models take, and `idle_in_transaction_session_timeout` would kill the guard.
        assert state == "idle", holders
        assert in_transaction is False, holders
        assert application == mem_svc.JUDGE_REFRESH_APPLICATION, holders
    finally:
        release.set()
        thread.join(30)
    assert not thread.is_alive()
    assert first == {"returned": 5}
    with engine.connect() as watcher:
        assert _holders(watcher) == []
        # The pooled connection went back unnamed: no later request wears the loop's name.
        assert watcher.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = :n"
            " AND datname = current_database()"
        ), {"n": mem_svc.JUDGE_REFRESH_APPLICATION}).scalar() == 0


@postgres_only
def test_a_refresh_that_raises_leaves_no_lock_on_the_server(client, monkeypatch):
    def boom(db, project_id=None):
        raise ValueError("judge provider fell over")

    monkeypatch.setattr(mem_svc, "refresh_judgements", boom)
    db = SessionLocal()
    try:
        with pytest.raises(ValueError, match="judge provider fell over"):
            mem_svc.run_judge_refresh(db)
    finally:
        db.close()
    # Asked of the server, not of a second pass: a session-level lock is re-entrant, so a
    # later pass handed the SAME pooled connection would take a leaked lock again and pass.
    with engine.connect() as watcher:
        assert _holders(watcher) == []
    monkeypatch.setattr(mem_svc, "refresh_judgements", lambda db, project_id=None: 3)
    db = SessionLocal()
    try:
        assert mem_svc.run_judge_refresh(db) == 3
    finally:
        db.close()
    with engine.connect() as watcher:
        assert _holders(watcher) == []
