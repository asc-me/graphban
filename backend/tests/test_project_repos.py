"""GRPH-2689: a project carries a list of repositories; `repo_url` stays the first entry.

The migration backfills the list from `repo_url`; PATCH `repos` replaces it (normalized,
deduplicated, order kept); the older PATCH `repo_url` moves that repository to the front and
null clears only the front, so a client that never knew of the list cannot erase it.
"""
import importlib.util
import pathlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from app.db import engine

_BACKEND = pathlib.Path(__file__).parents[1]
_MIGRATION = _BACKEND / "alembic" / "versions" / "0294_project_repos.py"
_IS_SQLITE = engine.url.drivername.startswith("sqlite")


def _migration():
    spec = importlib.util.spec_from_file_location("mig_0294", _MIGRATION)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(eng, fn):
    with eng.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            fn()


def _pid(client, auth) -> str:
    r = client.post("/api/projects", json={"name": "Repos Owner"}, headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


# ---- the migration ---------------------------------------------------------------------------

def test_upgrade_backfills_the_list_from_repo_url_and_downgrade_removes_it():
    """SQLite DDL on a scratch table, every run. Sabotage: drop the backfill loop and the
    project that named its repository reads `[]`."""
    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE projects (id VARCHAR PRIMARY KEY, repo_url VARCHAR)"))
        conn.execute(text("INSERT INTO projects VALUES ('named', 'github.com/acme/web'), "
                          "('never', NULL), ('blank', '')"))
    mod = _migration()
    _run(eng, mod.upgrade)
    with eng.connect() as conn:
        rows = dict(conn.execute(text("SELECT id, repos FROM projects")).all())
    assert rows == {"named": '["github.com/acme/web"]', "never": "[]", "blank": "[]"}

    _run(eng, mod.downgrade)
    assert "repos" not in {c["name"] for c in inspect(eng).get_columns("projects")}
    _run(eng, mod.upgrade)
    with eng.connect() as conn:
        assert conn.execute(text("SELECT repos FROM projects WHERE id='named'")).scalar() \
            == '["github.com/acme/web"]'


def test_0294_follows_0293():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(_BACKEND / "alembic"))
    assert script.get_revision("0294").down_revision == "0293"


@pytest.mark.skipif(_IS_SQLITE, reason="Alembic owns the schema on Postgres only")
def test_postgres_downgrade_and_upgrade_backfill_the_row(client, auth):
    from alembic import command
    from alembic.config import Config

    from app.migrate import _BACKEND_ROOT

    pid = _pid(client, auth)
    assert client.patch(f"/api/projects/{pid}", json={"repos": ["github.com/acme/web",
                        "github.com/acme/api"]}, headers=auth).status_code == 200
    cfg = Config(str(_BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND_ROOT / "alembic"))
    command.downgrade(cfg, "0293")
    assert "repos" not in {c["name"] for c in inspect(engine).get_columns("projects")}
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        got = conn.execute(text("SELECT repos FROM projects WHERE id = :i"), {"i": pid}).scalar()
    assert got == ["github.com/acme/web"]  # backfilled from repo_url, the first entry


# ---- the API ---------------------------------------------------------------------------------

def test_patch_repos_normalizes_dedupes_and_keeps_repo_url_first(client, auth):
    pid = _pid(client, auth)
    r = client.patch(f"/api/projects/{pid}", json={"repos": [
        "git@github.com:Acme/Web.git", "https://github.com/acme/api", "github.com/acme/web"]},
        headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["repos"] == ["github.com/acme/web", "github.com/acme/api"]
    assert r.json()["repo_url"] == "github.com/acme/web"
    listed = {p["id"]: p for p in client.get("/api/projects", headers=auth).json()}
    assert listed[pid]["repos"] == ["github.com/acme/web", "github.com/acme/api"]


def test_removing_the_first_repository_promotes_the_next_to_repo_url(client, auth):
    pid = _pid(client, auth)
    client.patch(f"/api/projects/{pid}", json={"repos": ["github.com/a/web", "github.com/a/api"]},
                 headers=auth)
    r = client.patch(f"/api/projects/{pid}", json={"repos": ["github.com/a/api"]}, headers=auth)
    assert r.json()["repo_url"] == "github.com/a/api"
    r = client.patch(f"/api/projects/{pid}", json={"repos": []}, headers=auth)
    assert r.json()["repos"] == [] and r.json()["repo_url"] is None


def test_an_older_repo_url_write_moves_it_first_and_null_clears_only_the_first(client, auth):
    pid = _pid(client, auth)
    client.patch(f"/api/projects/{pid}", json={"repos": ["github.com/a/web", "github.com/a/api"]},
                 headers=auth)
    r = client.patch(f"/api/projects/{pid}", json={"repo_url": "https://github.com/a/api.git"},
                     headers=auth)
    assert r.json()["repos"] == ["github.com/a/api", "github.com/a/web"]
    r = client.patch(f"/api/projects/{pid}", json={"repo_url": None}, headers=auth)
    assert r.json()["repos"] == ["github.com/a/web"]
    assert r.json()["repo_url"] == "github.com/a/web"


def test_a_repos_entry_that_is_not_a_remote_is_refused_and_nothing_changes(client, auth):
    pid = _pid(client, auth)
    client.patch(f"/api/projects/{pid}", json={"repos": ["github.com/a/web"]}, headers=auth)
    r = client.patch(f"/api/projects/{pid}", json={"repos": ["github.com/a/api", "nonsense"]},
                     headers=auth)
    assert r.status_code == 422
    assert client.get("/api/projects", headers=auth).json()  # still readable
    listed = {p["id"]: p for p in client.get("/api/projects", headers=auth).json()}
    assert listed[pid]["repos"] == ["github.com/a/web"]
