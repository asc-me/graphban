"""Link actions: eight per direction, new links all on, old links keep today's reach (GRPH-3664)."""
import importlib.util
import json
import pathlib

import pytest
from sqlalchemy import create_engine, text

from app.db import engine
from app.models import Project, ProjectLink
from app.services import link_actions as la
from app.services import project_links

ALL = {"read_prds", "read_tickets", "read_specs", "open_prds", "open_tickets",
       "wait_on_tickets", "edit_prds", "edit_tickets"}
LEGACY_BACK = {"open_prds", "open_tickets", "edit_prds", "edit_tickets"}


def test_names_are_the_eight():
    assert set(la.ALL_ACTIONS) == ALL
    assert all(la.words(a) for a in la.ALL_ACTIONS)


def test_new_link_has_all_eight_both_ways():
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        for pid in ("pa", "pb"):
            db.add(Project(id=pid, name=pid, tag=pid.upper()))
        db.commit()
        link, _ = project_links.create(db, from_project_id="pa", to_project_id="pb", user_id="u1")
        d = project_links.as_dict(link)
        assert set(d["forward_actions"]) == ALL
        assert set(d["back_actions"]) == ALL
        assert d["back_fixes_only"] is False
        touching = project_links.list_touching(db, "pb")[0]
        assert set(touching["back_actions"]) == ALL
        assert touching["back_fixes_only"] is False
        # a row in each direction keeps each direction's own list
        other, _ = project_links.create(db, from_project_id="pb", to_project_id="pa", user_id="u1")
        other.forward_actions = ["read_prds"]
        db.commit()
        entry = project_links.list_touching(db, "pa")
        assert len(entry) == 1  # one entry for both rows (GRPH-3667)
        rows = {r["from_project_id"]: r for r in entry[0]["rows"]}
        assert rows["pa"]["forward_actions"] == la.default_actions()
        assert rows["pb"]["forward_actions"] == ["read_prds"]
    finally:
        db.close()


def test_write_lists_clears_back_fixes_only():
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        for pid in ("pa", "pb"):
            db.add(Project(id=pid, name=pid, tag=pid.upper()))
        db.commit()
        link, _ = project_links.create(db, from_project_id="pa", to_project_id="pb", user_id="u1")
        link.back_fixes_only = True
        db.commit()
        assert project_links.as_dict(link)["back_fixes_only"] is True
        la.write_lists(link, back=la.LEGACY_BACK_ACTIONS)
        db.commit()
        db.refresh(link)
        assert link.back_fixes_only is False
        assert project_links.as_dict(link)["back_fixes_only"] is False
        assert set(project_links.list_touching(db, "pa")[0]["back_actions"]) == LEGACY_BACK
    finally:
        db.close()


@pytest.mark.parametrize("action", la.ALL_ACTIONS)
def test_turning_off_an_action_turns_off_what_needs_it(action):
    out = la.turn_off(la.default_actions(), action)
    assert action not in out
    for a in la.ALL_ACTIONS:
        if la.needs(a) == action:
            assert a not in out
        elif a != action:
            assert a in out


def test_read_tickets_off_takes_wait_off():
    out = la.turn_off(la.default_actions(), "read_tickets")
    assert "wait_on_tickets" not in out and "read_prds" in out


def test_normalise_drops_orphans_and_unknown():
    assert la.normalise(["wait_on_tickets", "bogus", "read_prds"]) == ["read_prds"]


def _migration():
    path = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0374_link_actions.py"
    spec = importlib.util.spec_from_file_location("m0374", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _json_list(value):
    if value is None:
        return []
    if isinstance(value, (bytes, bytearray)):
        value = value.decode()
    if isinstance(value, str):
        return json.loads(value)
    return list(value)


def _as_bool(value):
    if isinstance(value, str):
        return value.lower() in ("1", "true", "t")
    return bool(value)


@pytest.fixture()
def migration():
    """Upgrade 0374 on the suite's engine. SQLite: a database in memory. Postgres:
    a schema of its own, never the suite's tables. Everything is rolled back."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    is_pg = engine.dialect.name == "postgresql"
    eng = engine if is_pg else create_engine("sqlite://")
    with eng.connect() as conn:
        trans = conn.begin()
        if is_pg:
            conn.execute(text("CREATE SCHEMA mig_0374"))
            conn.execute(text("SET LOCAL search_path TO mig_0374"))
        conn.execute(text(
            "CREATE TABLE project_links (id VARCHAR PRIMARY KEY, "
            "from_project_id VARCHAR, to_project_id VARCHAR)"))
        conn.execute(text("INSERT INTO project_links VALUES ('l1','a','b'),('l2','b','a')"))

        def run():
            with Operations.context(MigrationContext.configure(conn)):
                _migration().upgrade()

        try:
            yield conn, run
        finally:
            trans.rollback()
    if not is_pg:
        eng.dispose()


def test_migration_keeps_existing_reach_and_each_direction(migration):
    """Runs the migration's own upgrade on rows made before it, on whichever engine runs the suite."""
    conn, run = migration
    run()
    rows = conn.execute(text(
        "SELECT id, forward_actions, back_actions, back_fixes_only "
        "FROM project_links ORDER BY id")).all()
    assert len(rows) == 2
    for _id, fwd, back, fixes_only in rows:  # both rows keep their own direction's reach
        assert set(_json_list(fwd)) == ALL
        assert set(_json_list(back)) == LEGACY_BACK
        assert _as_bool(fixes_only) is True
