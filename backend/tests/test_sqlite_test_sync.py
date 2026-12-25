"""The suite's SQLite databases do not wait for the disk on commit (see tests/conftest.py)."""

import pytest
import sqlalchemy as sa

from app.db import engine

OFF, FULL = 0, 2


def _synchronous(eng) -> int:
    with eng.connect() as conn:
        return conn.execute(sa.text("PRAGMA synchronous")).scalar()


@pytest.mark.skipif(engine.url.drivername.split("+")[0] != "sqlite", reason="SQLite only")
def test_the_apps_engine_does_not_sync_on_commit():
    assert _synchronous(engine) == OFF


def test_an_engine_a_test_makes_does_not_sync_either(tmp_path):
    eng = sa.create_engine(f"sqlite:///{tmp_path}/own.db")
    try:
        assert _synchronous(eng) == OFF
    finally:
        eng.dispose()


def test_a_plain_connection_keeps_the_default(tmp_path):
    """The setting comes from the listener, not from how this SQLite was built: without it,
    the two tests above would have to read FULL."""
    import sqlite3

    conn = sqlite3.connect(tmp_path / "plain.db")
    try:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == FULL
    finally:
        conn.close()
