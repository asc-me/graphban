"""serve.py runs N uvicorn workers, SQLite stays at one (GRPH-1241)."""
from __future__ import annotations

import ctypes
import subprocess
import sys
import threading
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import leader, serve
from app.main import app


def _run_main(monkeypatch, **overrides):
    for k, v in overrides.items():
        monkeypatch.setattr(serve.settings, k, v, raising=False)
    with mock.patch.object(serve.uvicorn, "run") as run, \
            mock.patch.object(serve, "configure_logging"):
        serve.main()
    return run.call_args.kwargs


def test_workers_come_from_settings_on_postgres(monkeypatch):
    kw = _run_main(monkeypatch, database_url="postgresql+psycopg://u:p@h/db", web_concurrency=3)
    assert kw["workers"] == 3
    assert kw["log_config"] is None


def test_default_is_min_of_four_and_cpu_count(monkeypatch):
    monkeypatch.setattr(serve.os, "cpu_count", lambda: 16)
    kw = _run_main(monkeypatch, database_url="postgresql+psycopg://u:p@h/db", web_concurrency=0)
    assert kw["workers"] == 4
    monkeypatch.setattr(serve.os, "cpu_count", lambda: 2)
    kw = _run_main(monkeypatch, database_url="postgresql+psycopg://u:p@h/db", web_concurrency=0)
    assert kw["workers"] == 2


def test_sqlite_forces_one_worker_and_says_so(monkeypatch, caplog):
    with caplog.at_level("WARNING", logger="graphban.serve"):
        kw = _run_main(monkeypatch, database_url="sqlite:///x.db", web_concurrency=4)
    assert kw["workers"] == 1
    assert "SQLite" in caplog.text


def test_sqlite_leader_helpers_are_noops(monkeypatch):
    monkeypatch.setattr(leader.settings, "database_url", "sqlite:///x.db")
    with leader.boot_lock():
        pass
    assert leader.claim_background_leader() is True


# --- Postgres: the advisory locks themselves -------------------------------------------
# A second engine is a second session, which is what a second uvicorn worker is.

import pytest  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

_pg = pytest.mark.skipif(leader.settings.is_sqlite, reason="advisory locks are Postgres-only")


@_pg
def test_only_one_session_wins_the_background_leader():
    other = create_engine(leader.settings.database_url)
    try:
        assert leader.claim_background_leader() is True
        with other.connect() as conn:
            got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                               {"k": leader._LEADER_KEY}).scalar()
            assert got is False  # a second worker loses
        leader.release_background_leader()
        with other.connect() as conn:
            got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                               {"k": leader._LEADER_KEY}).scalar()
            assert got is True  # released, so a successor can take over
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": leader._LEADER_KEY})
    finally:
        leader.release_background_leader()
        other.dispose()


@_pg
def test_boot_lock_excludes_other_sessions_while_held():
    other = create_engine(leader.settings.database_url)
    try:
        with leader.boot_lock():
            with other.connect() as conn:
                got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                   {"k": leader._BOOT_KEY}).scalar()
                assert got is False  # a second worker would wait here
        with other.connect() as conn:
            got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                               {"k": leader._BOOT_KEY}).scalar()
            assert got is True
            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": leader._BOOT_KEY})
    finally:
        other.dispose()


# --- the log-export panel answers for the leader, not for the worker it lands on --------

from app.services import logexport  # noqa: E402
from tests.test_logexport import _enable, db  # noqa: E402, F401


def test_sqlite_has_no_leader_elsewhere(db, monkeypatch):
    monkeypatch.setattr(leader.settings, "database_url", "sqlite:///x.db")
    assert leader.leader_lock_held(db.connection()) is False


@_pg
def test_a_non_leader_worker_reports_the_leaders_exporter(db, monkeypatch):
    """This session holds no lock and runs no loop; another session (the leader worker) holds
    the leader lock. The panel must say "exporting", not "not running"."""
    _enable(db)
    leader.release_background_leader()  # this process is the non-leader worker
    logexport.mark_exporter_stopped()
    monkeypatch.setattr(logexport.settings, "log_export_seconds", 60)

    out = logexport.status(db)
    assert out["state"] == "not_running"  # nobody holds the lock: nothing is draining
    assert out["queue_depth"] is None

    other = create_engine(leader.settings.database_url)
    try:
        with other.connect() as conn:
            assert conn.execute(text("SELECT pg_try_advisory_lock(:k)"),
                                {"k": leader._LEADER_KEY}).scalar() is True
            assert leader.leader_lock_held(db.connection()) is True
            out = logexport.status(db)
            assert out["state"] == "exporting"
            assert out["exporter_running"] is True
            assert isinstance(out["queue_depth"], int)

            # The leader runs no exporter when the loop is disabled; holding the lock is not enough.
            monkeypatch.setattr(logexport.settings, "log_export_seconds", 0)
            assert logexport.status(db)["state"] == "not_running"
            monkeypatch.setattr(logexport.settings, "log_export_seconds", 60)

            conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": leader._LEADER_KEY})
            conn.commit()
        assert logexport.status(db)["state"] == "not_running"  # leader gone: say so
    finally:
        other.dispose()


def test_a_failed_presence_read_is_named_not_read_as_draining(db, monkeypatch):
    _enable(db)
    logexport.mark_exporter_stopped()
    monkeypatch.setattr(logexport.settings, "log_export_seconds", 60)

    def explode(_conn):
        raise RuntimeError("pg_locks unreadable")

    monkeypatch.setattr(leader, "leader_lock_held", explode)
    out = logexport.status(db)
    assert out["exporter_running"] is False
    assert out["queue_depth"] is None
    assert out["coverage"] == "unavailable"
    assert "exporter presence" in out["note"]


# --- why a worker was replaced (GRPH-3495) -----------------------------------------------

import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import time  # noqa: E402

import uvicorn  # noqa: E402
from uvicorn.supervisors import multiprocess  # noqa: E402

from app.observability import _JsonFormatter  # noqa: E402


async def tiny_app(scope, receive, send):
    """What the supervised workers below serve: nothing."""
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            await send({"type": message["type"] + ".complete"})
            if message["type"] == "lifespan.shutdown":
                return


def test_the_ping_timeout_is_passed_to_uvicorn(monkeypatch):
    kw = _run_main(monkeypatch, worker_healthcheck_timeout_seconds=42)
    assert kw["timeout_worker_healthcheck"] == 42


def test_main_caps_arenas_and_explains_replacements(monkeypatch):
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    with mock.patch.object(serve, "explain_replacements") as explain:
        _run_main(monkeypatch)
    assert os.environ["MALLOC_ARENA_MAX"] == "2"
    explain.assert_called_once()


def test_an_operators_arena_setting_is_left_alone(monkeypatch):
    monkeypatch.setenv("MALLOC_ARENA_MAX", "7")
    with mock.patch.object(serve.ctypes, "CDLL") as libc:
        serve.limit_malloc_arenas()
    assert os.environ["MALLOC_ARENA_MAX"] == "7"
    libc.assert_not_called()


@pytest.fixture
def supervisor():
    """A real uvicorn supervisor with one real worker, checked by hand."""
    serve.explain_replacements()
    handlers = {s: signal.getsignal(s) for s in multiprocess.SIGNALS}
    config = uvicorn.Config("tests.test_serve_workers:tiny_app", host="127.0.0.1", port=0,
                            workers=1, timeout_worker_healthcheck=2, log_config=None)
    sock = config.bind_socket()
    sup = multiprocess.Multiprocess(config, sockets=[sock])
    try:
        sup.init_processes()
        assert sup.processes[0].wait_until_ready(60)
        yield sup
    finally:
        for p in sup.processes:
            p.kill()
            p.process.join(10)
        sock.close()
        for s, handler in handlers.items():
            signal.signal(s, handler)


def _drain(worker) -> None:
    """Discard late ping replies. uvicorn leaves the answer to a ping that timed out in the
    pipe (a slow boot does that), and the next ping reads it as its own, so a worker that has
    just stopped would pass one more check."""
    while worker.parent_conn.poll(0.5):
        worker.parent_conn.recv()


def _replacement_line(caplog) -> logging.LogRecord:
    (record,) = [r for r in caplog.records if hasattr(r, "worker")]
    return record


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="needs POSIX signals")
def test_a_worker_that_stops_answering_is_replaced_and_logged(supervisor, caplog):
    old = supervisor.processes[0].pid
    supervisor.keep_subprocess_alive()  # healthy: nothing replaced, nothing said
    assert supervisor.processes[0].pid == old
    _drain(supervisor.processes[0])
    os.kill(old, signal.SIGSTOP)
    os.waitpid(old, os.WUNTRACED)  # the signal is asynchronous; wait until it has stopped
    with caplog.at_level("WARNING", logger="graphban.serve"):
        supervisor.keep_subprocess_alive()
    assert supervisor.processes[0].pid != old
    record = _replacement_line(caplog)
    assert record.worker["pid"] == old
    assert record.worker["reason"] == "unresponsive"
    assert record.worker["exit_code"] == -signal.SIGKILL
    assert record.worker["age_s"] > 0
    if os.path.exists("/proc/self/status"):
        assert record.worker["rss_mb"] > 0
    assert "did not answer the ping within 2s" in record.getMessage()


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs POSIX signals")
def test_a_worker_that_had_exited_is_logged_as_exited(supervisor, caplog):
    worker = supervisor.processes[0]
    old = worker.pid
    supervisor.keep_subprocess_alive()  # the reading an exited worker is reported with
    os.kill(old, signal.SIGKILL)
    deadline = time.monotonic() + 10
    while worker.process.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    with caplog.at_level("WARNING", logger="graphban.serve"):
        supervisor.keep_subprocess_alive()
    assert supervisor.processes[0].pid != old
    record = _replacement_line(caplog)
    assert record.worker["reason"] == "exited"
    assert record.worker["exit_code"] == -signal.SIGKILL
    assert record.worker["age_s"] > 0
    if os.path.exists("/proc/self/status"):
        assert record.worker["rss_mb"] > 0
    assert "had already exited" in record.getMessage()


def test_the_worker_fields_reach_a_json_log_line():
    record = logging.LogRecord("graphban.serve", logging.WARNING, __file__, 1, "m", None, None)
    record.worker = {"reason": "exited", "exit_code": -9}
    assert json.loads(_JsonFormatter().format(record))["worker"] == record.worker


# --- GRPH-3627: freed memory goes back to the kernel ------------------------------------

# Holes between blocks that stay: glibc cannot shrink the heap from its top, so only
# `malloc_trim` returns these pages.
_HOLES = """
import time
from app import serve

def rss():
    with open("/proc/self/status") as f:
        return next(int(l.split()[1]) // 1024 for l in f if l.startswith("VmRSS:"))

blocks = [bytes(4000) for _ in range(60_000)]
kept = blocks[::10]
del blocks
held = rss()
assert serve.start_malloc_trim(0.1) is not None
deadline = time.monotonic() + 20
while held - rss() < 150 and time.monotonic() < deadline:
    time.sleep(0.1)
print(held - rss())
"""


@pytest.mark.skipif(not hasattr(ctypes.CDLL(None), "malloc_trim"), reason="glibc only")
def test_a_worker_returns_freed_memory_to_the_kernel():
    out = subprocess.run([sys.executable, "-c", _HOLES], capture_output=True, text=True,
                         cwd=Path(__file__).resolve().parent.parent, timeout=60, check=True)
    assert int(out.stdout.split()[-1]) >= 150


def test_the_trimmer_calls_malloc_trim_and_starts_once(monkeypatch):
    called = threading.Event()
    libc = mock.Mock()
    libc.malloc_trim.side_effect = lambda pad: called.set()
    monkeypatch.setattr(serve.ctypes, "CDLL", lambda name: libc)
    monkeypatch.setattr(serve, "_trimmer", None)
    first = serve.start_malloc_trim(0.01)
    assert called.wait(5)
    assert serve.start_malloc_trim(0.01) is first
    libc.malloc_trim.side_effect = None


def test_every_worker_starts_the_trimmer_as_the_app_starts():
    with mock.patch.object(serve, "start_malloc_trim") as start, TestClient(app):
        pass
    start.assert_called_once_with()
