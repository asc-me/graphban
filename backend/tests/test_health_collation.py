"""`/health` reports a system collation that moved under the database (GRPH-3082).

A Postgres image update can bring a newer glibc to an existing volume. Postgres warns in each
psql session and rebuilds no index, so the box has to say it somewhere a person looks.
"""
import pathlib
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text

import app.main as main
from app.db import engine

ON_POSTGRES = engine.dialect.name == "postgresql"
DEPLOY = pathlib.Path(__file__).resolve().parents[2] / "docs" / "deploy.md"


class _FakePostgres:
    """A session that answers the version query, so SQLite runs cover the Postgres branch."""

    def __init__(self, recorded, actual, error=None):
        self.row, self.error, self.statements = (recorded, actual), error, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    def execute(self, statement):
        self.statements.append(str(statement))
        if "datcollversion" in str(statement) and self.error:
            raise self.error
        return SimpleNamespace(one=lambda: self.row)


def _health(monkeypatch, *args, **kwargs):
    """The handler, not a request: a middleware shares `main.SessionLocal` and would get the
    fake on the first request a process serves. The real-engine tests below use HTTP."""
    fake = _FakePostgres(*args, **kwargs)
    monkeypatch.setattr(main, "SessionLocal", lambda: fake)
    return main.health(), fake


def _assert_reads_only(statements):
    assert statements, "nothing was recorded, so this proves nothing"
    for statement in statements:
        assert statement.lstrip().upper().startswith("SELECT"), statement
        assert "REINDEX" not in statement.upper()
        assert "ALTER DATABASE" not in statement.upper()


def test_mismatch_names_both_versions_and_only_reads(client, monkeypatch):
    body, fake = _health(monkeypatch, "2.36", "2.41")
    assert body["db_collation"] == {
        "state": "mismatch", "database_version": "2.36", "system_version": "2.41"}
    # The box still serves: an update poll waiting for "ok" must not hang on this.
    assert (body["status"], body["db"]) == ("ok", "ok")
    assert any("datcollversion" in s for s in fake.statements)
    _assert_reads_only(fake.statements)


@pytest.mark.parametrize("recorded, actual, state", [
    ("2.41", "2.41", "match"),
    (None, None, "not_applicable"),  # C / POSIX locale: no version to compare
    (None, "2.41", "unknown"),
    ("2.36", None, "unknown"),
])
def test_other_states_carry_no_versions(client, monkeypatch, recorded, actual, state):
    body, _ = _health(monkeypatch, recorded, actual)
    assert body["db_collation"] == {"state": state}


def test_a_failed_read_is_unknown_and_does_not_mark_the_database_down(client, monkeypatch):
    body, _ = _health(monkeypatch, None, None, error=RuntimeError("no such column"))
    assert body["db_collation"] == {"state": "unknown"}
    assert (body["status"], body["db"]) == ("ok", "ok")


def test_an_unreachable_database_is_unknown(client, monkeypatch):
    def down():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(main, "SessionLocal", down)
    body = main.health()
    assert body["db"] == "down"
    assert body["db_collation"] == {"state": "unknown"}


@pytest.mark.skipif(ON_POSTGRES, reason="SQLite only")
def test_sqlite_is_not_applicable(client):
    body = client.get("/health").json()
    assert body["db_collation"] == {"state": "not_applicable"}
    assert (body["status"], body["db"]) == ("ok", "ok")


@pytest.mark.skipif(not ON_POSTGRES, reason="reads the real pg_database catalog")
def test_real_postgres_match_then_mismatch_without_a_write(client):
    def record(version):
        with engine.begin() as conn:
            conn.execute(text("UPDATE pg_database SET datcollversion = :v "
                              "WHERE datname = current_database()"), {"v": version})

    with engine.connect() as conn:
        recorded, actual = conn.execute(text(
            "SELECT datcollversion, pg_database_collation_actual_version(oid) "
            "FROM pg_database WHERE datname = current_database()")).one()
    assert actual, "this server's locale has no version, so the test cannot run on it"

    statements = []

    def seen(conn, cursor, statement, *rest):
        statements.append(statement)

    try:
        record(actual)
        assert client.get("/health").json()["db_collation"] == {"state": "match"}
        record("0.1")
        event.listen(engine, "before_cursor_execute", seen)
        try:
            body = client.get("/health").json()
        finally:
            event.remove(engine, "before_cursor_execute", seen)
        assert body["db_collation"] == {
            "state": "mismatch", "database_version": "0.1", "system_version": actual}
        assert any("datcollversion" in s for s in statements)
        _assert_reads_only(statements)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT datcollversion FROM pg_database WHERE datname = "
                                     "current_database()")).scalar() == "0.1"
    finally:
        record(recorded)


def test_the_docs_give_the_repair_in_order():
    section = DEPLOY.read_text().split("### Collation version mismatch", 1)[1].split("\n## ", 1)[0]
    steps = [section.index(s) for s in (
        "pg_dump -U", '-c "REINDEX DATABASE', '-c "ALTER DATABASE agentledger REFRESH COLLATION')]
    assert steps == sorted(steps)
    assert "rebuilds nothing" in section[steps[-1]:]
