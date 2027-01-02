"""GRPH-2610: docs, generated files and lockfiles never put two items in one cluster.

The paths stay on the item — they are still declared touchpoints and still gate the PR.
Clustering only stops comparing them. A real code file they also share still chains them.

Sabotage: make `_shared_patterns` return (). The same-doc pair becomes one cluster and
`test_the_same_doc_is_two_clusters_and_stays_declared` goes red. A pair that only shares
a code file stays green, which is how a test of the matcher alone would miss a caller
that never asked for the list.
"""
from __future__ import annotations

import pytest

from app.db import SessionLocal
from app.services import code_graph, collision
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import rule_toggles as T
from app.services import rules as R


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _item(db, title, touchpoints):
    return items_svc.create_item(db, title=title, project_id="core", touchpoints=touchpoints)


def _no_code_hits(monkeypatch):
    monkeypatch.setattr(code_graph, "search_code", lambda db, q, pid, top_k=5: [])


def _clusters(db, items):
    return collision.collision_clusters(db, items, "core")


def _together(db, items):
    clusters = _clusters(db, items)
    ids = {it.id for it in items}
    return [c for c in clusters if ids & set(c["items"])]


def test_the_same_doc_is_two_clusters_and_stays_declared(db, monkeypatch):
    """Two items whose only shared touchpoint is one doc are not one cluster, and the
    doc is still on the cluster and on the item."""
    _no_code_hits(monkeypatch)
    a = _item(db, "Doc A", ["docs/fleet.md"])
    b = _item(db, "Doc B", ["docs/fleet.md"])
    found = _together(db, [a, b])
    assert len(found) == 2
    assert all(not c["collides"] for c in found)
    assert "docs/fleet.md" in {p for c in found for p in c["areas"]}
    assert "docs/fleet.md" in list(a.touchpoints or [])


@pytest.mark.parametrize("path", [
    "AGENTS.md", "README.md", "uv.lock", "backend/uv.lock", "web/pnpm-lock.yaml", "docs/**",
])
def test_a_default_shared_path_does_not_chain(db, monkeypatch, path):
    _no_code_hits(monkeypatch)
    a = _item(db, f"A {path}", [path])
    b = _item(db, f"B {path}", [path])
    assert len(_together(db, [a, b])) == 2


def test_a_generated_path_from_its_own_rule_does_not_chain(db, monkeypatch):
    """`build.generated_files` is unioned in, so a path that is not a doc or a lockfile
    still does not chain once the project names it."""
    _no_code_hits(monkeypatch)
    monkeypatch.setattr(T, "generated_files",
                        lambda db, project_id: ["backend/scripts/gban_playbooks.json"])
    path = "backend/scripts/gban_playbooks.json"
    a = _item(db, "Gen A", [path])
    b = _item(db, "Gen B", [path])
    assert len(_together(db, [a, b])) == 2


def test_the_same_code_file_still_chains_when_a_doc_is_also_shared(db, monkeypatch):
    _no_code_hits(monkeypatch)
    both = ["docs/fleet.md", "backend/app/pay.py"]
    a = _item(db, "Pay A", both)
    b = _item(db, "Pay B", both)
    found = _together(db, [a, b])
    assert len(found) == 1 and set(found[0]["items"]) == {a.id, b.id}
    assert "docs/fleet.md" in found[0]["areas"]
    assert "backend/app/pay.py" in found[0]["areas"]


def test_areas_collide_drops_shared_paths_only_when_asked():
    doc = ["docs/fleet.md"]
    assert fleet_svc.areas_collide(doc, doc) == ["docs/fleet.md"]
    assert fleet_svc.areas_collide(doc, doc, shared=("docs/**",)) == []
    assert fleet_svc.areas_collide(
        ["docs/fleet.md", "backend/app/pay.py"],
        ["docs/fleet.md", "backend/app/pay.py"],
        shared=("docs/**",),
    ) == ["backend/app/pay.py"]


def _library(monkeypatch, generated=()):
    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=T.SHARED_FILES_RULE, stage="plan", title="Shared files",
        summary="Docs, generated files and lockfiles do not chain items.",
        enforcement="checked",
        enforcer=R.Enforcer("graphban_source", "app/services/collision.py"),
        default_on=True,
        default_params={"paths": list(T.SHARED_FILES_DEFAULT), "generator": ""},
    ))
    T.register(T.LibraryRule(
        id=T.GENERATED_FILES_RULE, stage="build", title="Generated files",
        summary="Paths the generator rewrites.",
        enforcement="checked",
        enforcer=R.Enforcer("supervisor", "gbfleet until"),
        default_on=True,
        default_params={"paths": list(generated)},
    ))


def _login(client):
    r = client.post("/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_a_project_list_of_only_lockfiles_lets_docs_chain_again(client, db, monkeypatch):
    """The list is the project's. Dropping `docs/**` makes two docs one cluster again,
    while a lockfile and a generated path still do not chain."""
    _no_code_hits(monkeypatch)
    _library(monkeypatch, generated=["backend/scripts/gban_playbooks.json"])
    auth = _login(client)
    # GRPH-2086: a generated-files template default is not the project's list. The project
    # names its paths, the same way the Rules page does, and clustering reads that row.
    named = client.put(
        f"/api/rules/toggles/{T.GENERATED_FILES_RULE}", params={"project_id": "core"},
        json={"params": {"paths": ["backend/scripts/gban_playbooks.json"]},
              "reason": "the playbook index is generated"}, headers=auth)
    assert named.status_code == 200, named.text
    r = client.put(
        f"/api/rules/toggles/{T.SHARED_FILES_RULE}", params={"project_id": "core"},
        json={"params": {"paths": ["**/uv.lock"]}, "reason": "only lockfiles"}, headers=auth)
    assert r.status_code == 200, r.text
    db.expire_all()
    docs = [_item(db, "Doc A", ["docs/fleet.md"]), _item(db, "Doc B", ["docs/fleet.md"])]
    locks = [_item(db, "Lock A", ["uv.lock"]), _item(db, "Lock B", ["backend/uv.lock"])]
    gens = [_item(db, "Gen A", ["backend/scripts/gban_playbooks.json"]),
            _item(db, "Gen B", ["backend/scripts/gban_playbooks.json"])]
    assert len(_together(db, docs)) == 1
    assert len(_together(db, locks)) == 2
    assert len(_together(db, gens)) == 2


def test_switching_the_rule_off_lets_docs_chain(client, db, monkeypatch):
    _no_code_hits(monkeypatch)
    _library(monkeypatch, generated=["backend/scripts/gban_playbooks.json"])
    auth = _login(client)
    named = client.put(
        f"/api/rules/toggles/{T.GENERATED_FILES_RULE}", params={"project_id": "core"},
        json={"params": {"paths": ["backend/scripts/gban_playbooks.json"]},
              "reason": "the playbook index is generated"}, headers=auth)
    assert named.status_code == 200, named.text
    r = client.put(
        f"/api/rules/toggles/{T.SHARED_FILES_RULE}", params={"project_id": "core"},
        json={"on": False, "reason": "chain everything"}, headers=auth)
    assert r.status_code == 200, r.text
    db.expire_all()
    docs = [_item(db, "Off A", ["docs/fleet.md"]), _item(db, "Off B", ["docs/fleet.md"])]
    gens = [_item(db, "Gen off A", ["backend/scripts/gban_playbooks.json"]),
            _item(db, "Gen off B", ["backend/scripts/gban_playbooks.json"])]
    assert len(_together(db, docs)) == 1
    assert len(_together(db, gens)) == 2


def test_observing_lets_docs_chain_and_still_splits_generated(db, monkeypatch):
    _no_code_hits(monkeypatch)
    _library(monkeypatch, generated=["backend/scripts/gban_playbooks.json"])
    # The generated list is the project's own rule. Observing `plan.shared_files` must not
    # drop it, and a template default is not that list (GRPH-2086), so the read is stubbed
    # to the path the project would have set.
    monkeypatch.setattr(T, "generated_files",
                        lambda db, project_id: ["backend/scripts/gban_playbooks.json"])
    monkeypatch.setattr(
        T, "observing_since",
        lambda db, rule_id, project_id: 1 if rule_id == T.SHARED_FILES_RULE else None)
    docs = [_item(db, "Obs A", ["AGENTS.md"]), _item(db, "Obs B", ["AGENTS.md"])]
    gens = [_item(db, "Obs gen A", ["backend/scripts/gban_playbooks.json"]),
            _item(db, "Obs gen B", ["backend/scripts/gban_playbooks.json"])]
    assert len(_together(db, docs)) == 1
    assert len(_together(db, gens)) == 2


def test_endpoint_splits_two_items_that_only_share_a_doc(client, auth, monkeypatch):
    monkeypatch.setattr(code_graph, "search_code", lambda db, q, pid, top_k=5: [])
    a = client.post("/api/items", json={
        "title": "Shared doc A", "project_id": "core", "touchpoints": ["docs/fleet.md"],
    }, headers=auth).json()
    b = client.post("/api/items", json={
        "title": "Shared doc B", "project_id": "core", "touchpoints": ["docs/fleet.md"],
    }, headers=auth).json()
    r = client.get("/api/items/collision-clusters?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    clusters = r.json()["clusters"]
    ca = next(c for c in clusters if a["id"] in c["items"])
    cb = next(c for c in clusters if b["id"] in c["items"])
    assert a["id"] not in cb["items"] and b["id"] not in ca["items"]
    assert "docs/fleet.md" in ca["areas"] and "docs/fleet.md" in cb["areas"]
