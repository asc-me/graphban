"""GRPH-1423: the `plan.exclusive_areas` rule — which file areas are exclusive, per project."""
from __future__ import annotations

import pytest

from app.models import Agent
from app.services import collision as collision_svc
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import rule_toggles as T
from app.services import rules as R

RULE = T.EXCLUSIVE_AREAS_RULE
MIGRATION = "backend/alembic/versions/x.py"
OTHER = "db/migrations/0001.sql"


def _login(client):
    r = client.post("/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def library(monkeypatch):
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=RULE, stage="plan", title="Exclusive file areas",
        summary="Paths whose leases are exclusive.",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/fleet.py"),
        default_on=True, default_params={"paths": list(T.EXCLUSIVE_AREAS_DEFAULT)}))
    return T.LIBRARY


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _put(client, auth, body, project="core"):
    return client.put(f"/api/rules/toggles/{RULE}", params={"project_id": project},
                      json=body, headers=auth)


def _collides(db, mine, theirs):
    hards = fleet_svc.project_hard_areas(db, "core")
    return bool(fleet_svc.hard_collide([mine], [theirs], hards))


def test_unset_project_has_no_exclusive_areas(client, library, db):
    """GRPH-2607. The migrations directory is not exclusive unless a project lists it."""
    assert fleet_svc.project_hard_areas(db, "core") == ()
    assert not _collides(db, MIGRATION, "backend/alembic/versions/0283_b.py")
    assert not _collides(db, MIGRATION, "backend/alembic/versions/*")
    assert not _collides(db, "backend/app/services/fleet.py", "backend/app/services")
    assert not _collides(db, OTHER, "db/migrations/*")


def test_a_project_path_is_exclusive_and_the_old_default_is_soft(client, library, db):
    auth = _login(client)
    r = _put(client, auth, {"params": {"paths": ["db/migrations/**"]}, "reason": "our migrations"})
    assert r.status_code == 200, r.text
    assert _collides(db, OTHER, "db/migrations/*")
    assert not _collides(db, MIGRATION, "backend/alembic/versions/*")


def test_a_pack_without_the_rule_reads_the_default(client, monkeypatch, db):
    monkeypatch.setattr(T, "LIBRARY", {})
    assert fleet_svc.project_hard_areas(db, "core") == ()


def test_a_pack_that_still_ships_the_retired_migration_default_holds_nothing(client, library, db):
    """The installed pack may still list `backend/alembic/versions`. That list is the
    retired default and reads as none. A project that sets the path itself still holds it.
    Sabotage: drop the rewrite in `_default_params` and `project_hard_areas` is the old path."""
    T.register(T.LibraryRule(
        id=RULE, stage="plan", title="Exclusive file areas",
        summary="Paths whose leases are exclusive.",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/fleet.py"),
        default_on=True, default_params={"paths": list(T.RETIRED_EXCLUSIVE_DEFAULT)}))
    assert fleet_svc.project_hard_areas(db, "core") == ()
    assert not _collides(db, MIGRATION, "backend/alembic/versions/0283_b.py")


def _two_migrations(client, db, name):
    """Two ready items, each adding its own migration, and two workers on one project."""
    auth = _login(client)
    proj = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    a = items_svc.create_item(
        db, title="migration a", project_id=proj, status="next",
        touchpoints=["backend/alembic/versions/0282_a.py"])
    b = items_svc.create_item(
        db, title="migration b", project_id=proj, status="next",
        touchpoints=["backend/alembic/versions/0283_b.py"])
    agents = (f"{name}-A1", f"{name}-A2")
    for n, agent_id in enumerate(agents, start=1):
        db.add(Agent(id=agent_id, project_id=proj, number=n, label=agent_id,
                     active_role="worker"))
    db.commit()
    return proj, a, b, agents


def _seated(db, proj, a, b, agents):
    clusters = collision_svc.clusters_for_project(db, proj)
    homes = [c["items"] for c in clusters if a.id in c["items"] or b.id in c["items"]]
    assert homes == [[a.id], [b.id]] or homes == [[b.id], [a.id]], homes
    first = fleet_svc.claim_cluster(db, agent_id=agents[0], project_id=proj, max_items=1)
    second = fleet_svc.claim_cluster(db, agent_id=agents[1], project_id=proj, max_items=1)
    assert first["claimed"] and second["claimed"], (first, second)
    seated = {i["stored_id"] for i in first["items"]} | {i["stored_id"] for i in second["items"]}
    assert seated == {a.id, b.id}, (first, second)


def test_two_migration_items_are_seated_when_the_pack_lacks_the_rule(client, monkeypatch, db):
    """Acceptance: two items that each add a migration are seated at the same time in one drain.

    Sabotage: set `HARD_AREAS` back to `("backend/alembic/versions",)` and the second
    claim does not take the other migration."""
    monkeypatch.setattr(T, "LIBRARY", {})
    proj, a, b, agents = _two_migrations(client, db, "no-pack")
    assert fleet_svc.project_hard_areas(db, proj) == ()
    _seated(db, proj, a, b, agents)


def test_two_migration_items_are_seated_when_the_pack_ships_the_old_default(client, library, db):
    """The same seating when the loaded pack still carries the retired migrations path.

    Sabotage: drop the rewrite in `_default_params` and these two items share one
    exclusive prefix, so the second worker is not seated."""
    T.register(T.LibraryRule(
        id=RULE, stage="plan", title="Exclusive file areas",
        summary="Paths whose leases are exclusive.",
        enforcement="enforced", enforcer=R.Enforcer("graphban_source", "app/services/fleet.py"),
        default_on=True, default_params={"paths": list(T.RETIRED_EXCLUSIVE_DEFAULT)}))
    proj, a, b, agents = _two_migrations(client, db, "old-pack")
    assert fleet_svc.project_hard_areas(db, proj) == ()
    _seated(db, proj, a, b, agents)


@pytest.mark.parametrize("bad", ["db/migrations", [1, 2], ["ok", 3], {"a": 1}])
def test_paths_that_are_not_a_list_of_strings_are_refused(client, library, bad):
    auth = _login(client)
    r = _put(client, auth, {"params": {"paths": bad}, "reason": "x"})
    assert r.status_code == 422, r.text
