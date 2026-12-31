"""A project's area list and a task's suggested area (GRPH-3486).

Sabotage (a): make `suggest` return the first match on a tie -> the tie test fails.
(b): drop the `area_chosen` guard in `areas.refresh_item` -> the chosen-area test fails.
(c): swap the subject/code order in `suggest` -> the subject-wins test fails.
"""
import pytest

from app.models import ProjectArea
from app.services import areas as areas_svc


def A(name, kind, *paths):
    return ProjectArea(name=name, kind=kind, paths=list(paths))


LIST = [A("web", "code", "web/"), A("server", "code", "backend/"),
        A("auth", "subject", "backend/app/security/", "**/*auth*")]


def test_subject_wins_over_a_part_of_the_code():
    assert areas_svc.suggest(LIST, ["backend/app/security/authz.py"]) == "auth"


def test_part_of_the_code_when_no_subject_matches():
    assert areas_svc.suggest(LIST, ["web/src/a.ts", "web/src/b.ts"]) == "web"


@pytest.mark.parametrize("tps", [[], ["README.md"], ["web/a.ts", "backend/b.py"]])
def test_no_match_or_tie_gives_no_area(tps):
    assert areas_svc.suggest(LIST, tps) is None


def test_two_subjects_tied_gives_no_area():
    two = LIST + [A("memory", "subject", "**/*memory*")]
    assert areas_svc.suggest(two, ["backend/auth_memory.py"]) is None


@pytest.fixture()
def pid(client, auth):
    return client.get("/api/projects", headers=auth).json()[0]["id"]


def _put(client, auth, pid, areas):
    return client.put(f"/api/projects/{pid}/areas", json={"areas": areas}, headers=auth)


def _item(client, auth, pid, tps):
    r = client.post("/api/items", json={"title": "t", "project_id": pid, "touchpoints": tps},
                    headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()


def test_list_round_trips_and_no_list_behaves_as_before(client, auth, pid):
    assert client.get(f"/api/projects/{pid}/areas", headers=auth).json() == {"areas": []}
    created = _item(client, auth, pid, ["web/x.ts"])
    got = _put(client, auth, pid, [{"name": "docs", "kind": "code", "paths": ["docs/"]},
                                   {"name": "auth", "kind": "subject", "paths": ["a/"]}])
    assert got.status_code == 200
    names = [a["name"] for a in client.get(f"/api/projects/{pid}/areas", headers=auth).json()["areas"]]
    assert names == ["docs", "auth"]
    assert created["area"] is None


def test_bad_kind_and_duplicate_are_refused(client, auth, pid):
    assert _put(client, auth, pid, [{"name": "x", "kind": "nope"}]).status_code == 422
    r = _put(client, auth, pid, [{"name": "x"}, {"name": "X"}])
    assert r.status_code in (400, 422)


def test_area_is_suggested_then_a_choice_sticks(client, auth, pid):
    _put(client, auth, pid, [{"name": "web", "kind": "code", "paths": ["web/"]},
                             {"name": "docs", "kind": "code", "paths": ["docs/"]}])
    item = _item(client, auth, pid, ["web/a.ts"])
    assert item["area"] == "web"
    r = client.patch(f"/api/items/{item['id']}", json={"area": "docs"}, headers=auth)
    assert r.json()["area"] == "docs"
    r = client.patch(f"/api/items/{item['id']}", json={"touchpoints": ["web/b.ts"]}, headers=auth)
    assert r.json()["area"] == "docs"  # not overwritten
    r = client.patch(f"/api/items/{item['id']}", json={"area": ""}, headers=auth)
    assert r.json()["area"] is None
    r = client.patch(f"/api/items/{item['id']}", json={"touchpoints": ["web/c.ts"]}, headers=auth)
    assert r.json()["area"] is None  # a cleared choice is a choice too


def test_unknown_area_is_refused(client, auth, pid):
    item = _item(client, auth, pid, [])
    r = client.patch(f"/api/items/{item['id']}", json={"area": "nope"}, headers=auth)
    assert r.status_code == 422


def test_removing_an_area_keeps_it_on_tasks_and_stops_suggesting(client, auth, pid):
    _put(client, auth, pid, [{"name": "web", "kind": "code", "paths": ["web/"]}])
    item = _item(client, auth, pid, ["web/a.ts"])
    _put(client, auth, pid, [])
    assert client.get(f"/api/items/{item['id']}", headers=auth).json()["area"] == "web"
    assert _item(client, auth, pid, ["web/a.ts"])["area"] is None


def _migration():
    import importlib.util, pathlib
    path = pathlib.Path(__file__).parent.parent / "alembic" / "versions" / "0357_project_areas.py"
    spec = importlib.util.spec_from_file_location("m0357", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_upgrades_seeds_graphban_and_downgrades_on_a_scratch_database():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text

    mod = _migration()
    eng = create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE projects (id VARCHAR PRIMARY KEY, name VARCHAR)"))
        c.execute(text("CREATE TABLE items (id VARCHAR PRIMARY KEY)"))
        c.execute(text("INSERT INTO projects VALUES ('agentledger', 'Graphban'), ('o', 'Other')"))

    def run(fn):
        with eng.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                fn()

    run(mod.upgrade)
    with eng.connect() as c:
        rows = c.execute(text("SELECT project_id, name FROM project_areas ORDER BY position")).all()
    assert {r[0] for r in rows} == {"agentledger"}
    assert [r[1] for r in rows][:6] == ["fleet", "server", "web", "CLI", "release and CI", "docs"]
    assert "area" in [c["name"] for c in inspect(eng).get_columns("items")]
    run(mod.downgrade)
    assert "project_areas" not in inspect(eng).get_table_names()
    assert "area" not in [c["name"] for c in inspect(eng).get_columns("items")]


def test_removed_area_stays_after_a_later_touchpoint_change(client, auth, pid):
    _put(client, auth, pid, [{"name": "web", "kind": "code", "paths": ["web/"]},
                             {"name": "docs", "kind": "code", "paths": ["docs/"]}])
    item = _item(client, auth, pid, ["web/a.ts"])
    assert item["area"] == "web"
    _put(client, auth, pid, [{"name": "docs", "kind": "code", "paths": ["docs/"]}])
    r = client.patch(f"/api/items/{item['id']}", json={"touchpoints": ["web/b.ts"]}, headers=auth)
    assert r.status_code == 200, r.text
    assert client.get(f"/api/items/{item['id']}", headers=auth).json()["area"] == "web"


def test_starting_list_as_the_migration_wrote_it_suggests_the_right_areas():
    from types import SimpleNamespace as NS
    from sqlalchemy import create_engine, text
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from app.services.areas import suggest

    eng = create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE projects (id VARCHAR PRIMARY KEY, name VARCHAR)"))
        c.execute(text("CREATE TABLE items (id VARCHAR PRIMARY KEY)"))
        c.execute(text("INSERT INTO projects VALUES ('agentledger', 'Graphban')"))
    with eng.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            _migration().upgrade()
    with eng.connect() as c:
        rows = c.execute(text(
            "SELECT name, kind, paths FROM project_areas ORDER BY position")).all()
    import json
    areas = [NS(name=n, kind=k, paths=json.loads(p) if isinstance(p, str) else p)
             for n, k, p in rows]
    assert suggest(areas, ["README.md::x"]) == "docs"
    assert suggest(areas, ["fleet/src/gbfleet/until.py::review_wait"]) == "fleet"
    assert suggest(areas, ["backend/app/services/fleet.py::claim"]) == "server"
    assert suggest(areas, ["docs/authoring.md"]) == "docs"
    assert suggest(areas, ["backend/app/security/deps.py"]) == "auth"


def test_suggest_counts_a_file_once():
    from types import SimpleNamespace as NS
    from app.services.areas import suggest
    web = [NS(name="web", kind="code", paths=["web/"]), NS(name="docs", kind="code", paths=["docs/"])]
    assert suggest(web, ["web/a.ts::f", "web/a.ts::g", "docs/x.md", "docs/y.md"]) == "docs"
