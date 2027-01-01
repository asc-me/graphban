"""Link actions: eight per direction, new links all on, old links keep today's reach (GRPH-3664)."""
import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models import Project, ProjectLink
from app.services import link_actions as la
from app.services import project_links

ALL = {"read_prds", "read_tickets", "read_specs", "open_prds", "open_tickets",
       "wait_on_tickets", "edit_prds", "edit_tickets"}


def test_names_are_the_eight():
    assert set(la.ALL_ACTIONS) == ALL
    assert all(la.words(a) for a in la.ALL_ACTIONS)


def test_new_link_has_all_eight_both_ways():
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        for pid in ("pa", "pb", "pc"):
            db.add(Project(id=pid, name=pid, tag=pid.upper()))
        db.commit()
        link, _ = project_links.create(db, from_project_id="pa", to_project_id="pb", user_id="u1")
        d = project_links.as_dict(link)
        assert set(d["forward_actions"]) == ALL
        assert set(d["back_actions"]) == ALL
        assert set(project_links.list_touching(db, "pb")[0]["back_actions"]) == ALL
        # a row in each direction keeps each direction's own list
        other, _ = project_links.create(db, from_project_id="pb", to_project_id="pa", user_id="u1")
        other.forward_actions = ["read_prds"]
        db.commit()
        rows = {(r["from_project_id"]): r for r in project_links.list_touching(db, "pa")}
        assert rows["pa"]["forward_actions"] == la.default_actions()
        assert rows["pb"]["forward_actions"] == ["read_prds"]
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
    path = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0372_link_actions.py"
    spec = importlib.util.spec_from_file_location("m0372", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_keeps_existing_reach_and_each_direction():
    """Runs the migration's own upgrade on rows made before it, on whichever engine runs the suite."""
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(sa.text("CREATE TABLE project_links (id VARCHAR PRIMARY KEY, "
                             "from_project_id VARCHAR, to_project_id VARCHAR)"))
        conn.execute(sa.text("INSERT INTO project_links VALUES ('l1','a','b'),('l2','b','a')"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            _migration().upgrade()
        rows = conn.execute(sa.text(
            "SELECT id, forward_actions, back_actions FROM project_links ORDER BY id")).all()
    import json
    assert len(rows) == 2
    for _id, fwd, back in rows:  # both rows keep their own direction's reach
        assert set(json.loads(fwd)) == ALL
        assert set(json.loads(back)) == {"open_prds", "open_tickets", "edit_prds", "edit_tickets"}
