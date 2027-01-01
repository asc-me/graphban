"""GRPH-3633: schema teardown must not drop every table in one transaction.

The session fixture is the caller. Inspecting `_drop_schema` stays green if that
fixture goes back to `_drop_schema()` or drops the schema itself in one
transaction — the previous tests did exactly that. These tests execute the
fixture body. On Postgres they also measure lock peaks and run four worker
teardowns at once against disposable databases.
"""
from __future__ import annotations

import inspect
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

from sqlalchemy import Column, Integer, MetaData, Table, create_engine, text

import conftest
from tests.conftest import _DROP_BATCH, _drop_tables_in_batches

_BACKEND = str(Path(__file__).resolve().parents[1])
_CHILD = textwrap.dedent("""
    import os, sys
    sys.path.insert(0, os.environ["GB3633_BACKEND"])
    sys.path.insert(0, os.path.join(os.environ["GB3633_BACKEND"], "tests"))
    peaks = []
    import conftest
    import app.models  # register every table; an empty metadata drop holds no locks
    from sqlalchemy import text
    import app.db as db
    orig = db.engine.begin
    def begin():
        ctx = orig()
        class Watch:
            def __enter__(self):
                self.conn = ctx.__enter__()
                return self.conn
            def __exit__(self, et, ev, tb):
                try:
                    peaks.append(int(self.conn.execute(text(
                        "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid()"
                    )).scalar() or 0))
                except Exception:
                    peaks.append(-1)
                return ctx.__exit__(et, ev, tb)
        return Watch()
    db.engine.begin = begin
    exec(os.environ["GB3633_BODY"], vars(conftest))
    print(f"GB3633 drop_txns={len(peaks)} peak={max(peaks) if peaks else 0}", flush=True)
""")


def _is_postgres() -> bool:
    from app.db import engine

    return engine.url.drivername.startswith("postgres")


def _fixture_lines() -> list[str]:
    source = inspect.getsource(conftest._schema)
    return source.splitlines()


def _yield_index(lines: list[str]) -> int:
    # The docstring mentions yield. Only the statement line is the split.
    found = [i for i, line in enumerate(lines) if line.strip() == "yield"]
    assert len(found) == 1, "the session fixture no longer has one yield statement"
    return found[0]


def _before_yield() -> str:
    lines = _fixture_lines()
    def_at = next(i for i, line in enumerate(lines) if line.strip().startswith("def "))
    return textwrap.dedent("\n".join(lines[def_at + 1:_yield_index(lines)]))


def _after_yield() -> str:
    lines = _fixture_lines()
    return textwrap.dedent("\n".join(lines[_yield_index(lines) + 1:]))


def test_drop_is_split_into_small_transactions():
    md = MetaData()
    for i in range(25):
        Table(f"t{i}", md, Column("id", Integer, primary_key=True))
    eng = create_engine("sqlite://")
    md.create_all(eng)
    begins = []
    real = eng.begin
    eng.begin = lambda: (begins.append(1), real())[1]
    n = _drop_tables_in_batches(eng, md.sorted_tables)
    assert n == len(begins) == -(-25 // _DROP_BATCH) and n > 1
    from sqlalchemy import inspect as sa_inspect
    assert sa_inspect(eng).get_table_names() == []


def test_batch_size_stays_small():
    assert _DROP_BATCH <= 20


def test_the_session_fixture_teardown_is_what_runs(monkeypatch):
    """Execute the lines after yield. A one-transaction drop written there, or a
    return to `_drop_schema()` with no teardown flag, is this call and fails it."""
    calls: list[tuple] = []

    def drop_schema(*, teardown: bool = False):
        calls.append(("schema", teardown))

    def drop_templates():
        calls.append(("templates",))

    def drop_worker():
        calls.append(("worker",))

    def drop_all(*_a, **_k):
        calls.append(("drop_all",))

    monkeypatch.setattr(conftest, "_drop_schema", drop_schema)
    monkeypatch.setattr(conftest, "_drop_templates", drop_templates)
    monkeypatch.setattr(conftest, "_drop_worker_database", drop_worker)
    monkeypatch.setattr(conftest, "drop_all", drop_all, raising=False)
    exec(_after_yield(), vars(conftest))  # noqa: S102 — the fixture body is the caller
    assert calls == [("schema", True), ("templates",), ("worker",)], calls
    assert ("drop_all",) not in calls


def test_the_session_fixture_starts_by_clearing_a_dead_run(monkeypatch):
    calls: list[tuple] = []

    def drop_schema(*, teardown: bool = False):
        calls.append(("schema", teardown))

    def build():
        calls.append(("build",))

    monkeypatch.setattr(conftest, "_drop_schema", drop_schema)
    monkeypatch.setattr(conftest, "_build_templates", build)
    exec(_before_yield(), vars(conftest))  # noqa: S102
    assert ("schema", False) in calls, calls
    assert calls.index(("schema", False)) < calls.index(("build",))


def _admin():
    return conftest._admin_engine()


def _ident(name: str) -> str:
    assert name.startswith("gb3633") and name.replace("_", "").isalnum(), name
    return name


def _exists(name: str) -> bool:
    with _admin().connect() as conn:
        return conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}
        ).first() is not None


def _drop_named(*names: str) -> None:
    admin = _admin()
    for name in names:
        _ident(name)
        with admin.begin() as conn:
            conn.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :n AND pid <> pg_backend_pid()"), {"n": name})
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')


def _clone(source: str, target: str) -> None:
    _ident(target)
    admin = _admin()
    with admin.begin() as conn:
        conftest._terminate_backends(conn, source, target)
        conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{target}"')
        conn.exec_driver_sql(
            f'CREATE DATABASE "{target}" TEMPLATE "{source}"{conftest._COPY_STRATEGY}'
        )


def _engine(name: str):
    from app.db import engine

    return create_engine(engine.url.set(database=name), pool_pre_ping=True)


def _locks_held(conn) -> int:
    return int(conn.execute(text(
        "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid()"
    )).scalar() or 0)


def _lock_slots() -> int:
    with _admin().connect() as conn:
        def setting(name: str) -> int:
            return int(conn.exec_driver_sql(f"SHOW {name}").scalar())

        return setting("max_locks_per_transaction") * (
            setting("max_connections") + setting("max_prepared_transactions"))


def _relation_count(name: str) -> int:
    eng = _engine(name)
    try:
        with eng.connect() as conn:
            return int(conn.execute(text(
                "SELECT count(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind IN ('r','i','S','t')"
            )).scalar() or 0)
    finally:
        eng.dispose()


def _one_transaction_peak(name: str) -> int:
    """Locks held at the end of one drop of every table, then rolled back.

    This is the teardown that ran out of shared memory: every lock stays until
    that single transaction commits.
    """
    import app.models  # noqa: F401 — register tables on Base.metadata
    from app.db import Base

    eng = _engine(name)
    try:
        with eng.connect() as conn:
            trans = conn.begin()
            Base.metadata.drop_all(bind=conn)
            peak = _locks_held(conn)
            trans.rollback()
        return peak
    finally:
        eng.dispose()


def _batch_peak(name: str) -> int:
    import app.models  # noqa: F401
    from app.db import Base

    eng = _engine(name)
    peaks: list[int] = []
    orig = eng.begin

    def begin():
        ctx = orig()

        class Watch:
            def __enter__(self):
                self.conn = ctx.__enter__()
                return self.conn

            def __exit__(self, et, ev, tb):
                try:
                    peaks.append(_locks_held(self.conn))
                finally:
                    return ctx.__exit__(et, ev, tb)

        return Watch()

    eng.begin = begin
    try:
        _drop_tables_in_batches(eng, Base.metadata.sorted_tables)
    finally:
        eng.dispose()
    assert peaks, "the batched drop opened no transaction"
    return max(peaks)


def _empty_database(name: str) -> None:
    _ident(name)
    with _admin().begin() as conn:
        conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
        conn.exec_driver_sql(f'CREATE DATABASE "{name}"')


def _run_worker(url: str, worker: str, body: str) -> tuple[int, int, str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = url
    env["PYTEST_XDIST_WORKER"] = worker
    env["PGAPPNAME"] = f"gb3633{worker}"
    env["GB3633_BACKEND"] = _BACKEND
    env["GB3633_BODY"] = body
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD],
        cwd=_BACKEND,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc  # type: ignore[return-value]


def _alembic_version(name: str) -> str:
    eng = _engine(name)
    try:
        with eng.connect() as conn:
            return str(conn.execute(text(
                "SELECT version_num FROM alembic_version"
            )).scalar())
    finally:
        eng.dispose()


def _has_table(name: str, table: str) -> bool:
    eng = _engine(name)
    try:
        with eng.connect() as conn:
            return conn.execute(text(
                "SELECT 1 FROM information_schema.tables WHERE table_name = :t"
            ), {"t": table}).first() is not None
    finally:
        eng.dispose()


def test_four_workers_tear_down_under_the_lock_limit(monkeypatch):
    """Peak locks before (one transaction) and after (the fixture), and four
    workers tearing down together. SQLite has no lock table; it still executes
    the fixture body, and the Postgres run records the peaks."""
    if not _is_postgres():
        test_the_session_fixture_teardown_is_what_runs(monkeypatch)
        return

    import app.models  # noqa: F401
    from app.db import Base, engine
    from tests.dbnames import template_name

    assert len(Base.metadata.sorted_tables) >= 100, (
        "lock peak would be measured against an empty metadata, which reads as safe")
    source = template_name(engine.url.database, conftest._TMPL_EMPTY)
    pid = os.getpid()
    before = f"gb3633{pid}before"
    batched = f"gb3633{pid}batch"
    names = [before, batched]
    for i in range(4):
        names.append(f"gb3633{pid}_gw{i}")
        names.append(f"gb3633{pid}_gw{i}_t0")
        names.append(f"gb3633{pid}_gw{i}_t1")
    try:
        _clone(source, before)
        relations = _relation_count(before)
        assert relations >= 100, relations
        one_peak = _one_transaction_peak(before)
        _clone(source, batched)
        batch_peak = _batch_peak(batched)
        slots = _lock_slots()
        assert one_peak > batch_peak * 2, (
            f"one transaction peaked at {one_peak}, a batch of {_DROP_BATCH} at {batch_peak}")
        # Default lock table is max_locks_per_transaction × max_connections (6400).
        # Four workers each holding the one-transaction peak are what ran out of memory.
        assert 4 * one_peak > slots, (one_peak, slots)
        assert 4 * batch_peak < slots // 2, (batch_peak, slots)
        assert one_peak > 1000, one_peak

        body = _after_yield()
        urls = []
        for i in range(4):
            worker_db = f"gb3633{pid}_gw{i}"
            _clone(source, worker_db)
            _empty_database(f"{worker_db}_t0")
            _empty_database(f"{worker_db}_t1")
            url = engine.url.set(database=worker_db).render_as_string(hide_password=False)
            assert url.endswith(f"_gw{i}"), url
            urls.append((url, f"gw{i}"))

        observed: list[int] = []
        stop = threading.Event()

        def poll():
            poller = create_engine(
                engine.url.set(database="postgres"),
                isolation_level="AUTOCOMMIT", pool_size=1)
            try:
                while not stop.is_set():
                    with poller.connect() as conn:
                        observed.append(int(conn.execute(text(
                            "SELECT count(*) FROM pg_locks l "
                            "JOIN pg_stat_activity a ON a.pid = l.pid "
                            "WHERE a.application_name LIKE 'gb3633%'"
                        )).scalar() or 0))
            finally:
                poller.dispose()

        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        procs = [_run_worker(url, worker, body) for url, worker in urls]
        results = []
        try:
            for proc in procs:
                out, err = proc.communicate(timeout=180)
                assert proc.returncode == 0, (proc.returncode, out, err[-2000:])
                line = next(ln for ln in out.splitlines() if ln.startswith("GB3633 "))
                results.append(line)
        finally:
            stop.set()
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
            thread.join(timeout=5)

        for line in results:
            txns = int(line.split("drop_txns=")[1].split()[0])
            peak = int(line.split("peak=")[1])
            assert txns == 0, (
                f"worker teardown opened {txns} drop transaction(s) peaking at {peak}; "
                "a single transaction, or dropping tables at all, is the failure")
            assert peak == 0, (line, one_peak)
        for i in range(4):
            worker_db = f"gb3633{pid}_gw{i}"
            assert not _exists(worker_db), worker_db
            assert not _exists(f"{worker_db}_t0")
            assert not _exists(f"{worker_db}_t1")
        four = max(observed) if observed else 0
        assert four < slots // 2, (four, slots, observed[-5:])
        print(
            f"GRPH-3633 locks one_transaction={one_peak} batch={batch_peak} "
            f"worker_drop_txns=0 worker_peak=0 four_observed={four} "
            f"slots={slots} relations={relations} tables={len(Base.metadata.sorted_tables)}",
            flush=True,
        )
    finally:
        _drop_named(*names)


def test_an_interrupted_run_is_cleaned_up_at_the_next_start(monkeypatch):
    if not _is_postgres():
        test_the_session_fixture_starts_by_clearing_a_dead_run(monkeypatch)
        return

    from sqlalchemy.orm import sessionmaker

    import app.db as db
    from app.config import settings
    from app.db import engine
    from tests.dbnames import template_name

    source = template_name(engine.url.database, conftest._TMPL_EMPTY)
    pid = os.getpid()
    worker = f"gw{pid % 1000}"
    # owns() requires the database name to end with the worker id.
    live = f"gb3633{pid}x_{worker}"
    names = [live, f"{live}_t0", f"{live}_t1"]
    old_engine, old_session = db.engine, db.SessionLocal
    old_url = settings.database_url
    scratch = None
    try:
        _clone(source, live)
        scratch = _engine(live)
        with scratch.begin() as conn:
            # A mapped-table drop removes this. An extra table would survive
            # drop_all and be copied into the new templates, which reads as a miss.
            conn.exec_driver_sql(
                "UPDATE alembic_version SET version_num = 'stale-grph3633'")
        scratch.dispose()
        _clone(live, f"{live}_t0")
        _clone(live, f"{live}_t1")
        for suffix in ("_t0", "_t1"):
            tmpl = _engine(f"{live}{suffix}")
            try:
                with tmpl.begin() as conn:
                    conn.exec_driver_sql("CREATE TABLE grph3633_stale (id integer)")
            finally:
                tmpl.dispose()
        assert _alembic_version(live) == "stale-grph3633"
        assert _has_table(f"{live}_t0", "grph3633_stale")

        url = engine.url.set(database=live).render_as_string(hide_password=False)
        scratch = create_engine(url, pool_pre_ping=True)
        settings.database_url = url
        db.engine = scratch
        db.SessionLocal = sessionmaker(
            bind=scratch, autoflush=False, autocommit=False, class_=db.LedgerSession)
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
        exec(_before_yield(), vars(conftest))  # noqa: S102 — next start of a dead run
        assert _exists(live), "the next start dropped the worker database instead of reusing it"
        assert _alembic_version(live) != "stale-grph3633", (
            "the dead run's schema version survived the next start")
        assert _has_table(live, "users"), "the next start did not rebuild the schema"
        assert _exists(f"{live}_t0") and _exists(f"{live}_t1")
        assert not _has_table(f"{live}_t0", "grph3633_stale"), (
            "the dead run's template was kept")
        assert not _has_table(f"{live}_t1", "grph3633_stale")
        assert _alembic_version(f"{live}_t0") != "stale-grph3633"

        exec(_after_yield(), vars(conftest))  # noqa: S102
        assert not _exists(live)
        assert not _exists(f"{live}_t0")
        assert not _exists(f"{live}_t1")
    finally:
        settings.database_url = old_url
        db.engine = old_engine
        db.SessionLocal = old_session
        if scratch is not None:
            scratch.dispose()
        _drop_named(*names)
