"""Items record which repository they build (GRPH-2690, P127 "Several repositories per project").

A project with several repositories runs one drain per repository. An item names the
repository it builds in, or builds in the project's first (`Project.repo_url`). A drain
pinned to repository R takes items for R, skips items for any other repository, and the
drain of the project's first repository takes an item that names none.
"""
from __future__ import annotations

import pytest

from app.models import Item, Project
from app.models.drain import Drain
from app.services import collision as collision_svc
from app.services import drains as drains_svc
from app.services import items as items_svc

ACCEPT = "Do it.\n\n## Acceptance\n- it works\n"
WEB = "github.com/acme/web"
API = "github.com/acme/api"


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth, db):
    pid = client.post("/api/projects", json={"name": "Two repos"}, headers=auth).json()["id"]
    project = db.get(Project, pid)
    project.repo_url = WEB  # the project's FIRST repository
    db.commit()
    return pid


def _item(db, proj, title, tp, repo=None):
    return items_svc.create_item(db, title=title, project_id=proj, status="next",
                                 description=ACCEPT, touchpoints=[tp], repo=repo)


def _drain(db, proj, name, repo):
    row = Drain(id=f"drain-{name}", project_id=proj, name=name, repo=repo)
    db.add(row)
    db.commit()
    return row


def _pool(db, proj, repo):
    return {i for c in collision_svc.clusters_for_project(db, proj, repo=repo)
            for i in c.get("items") or []}


def test_a_drain_claims_only_its_own_repositorys_items(db, proj):
    """The acceptance, all three: R's item taken, another repository's skipped, an item
    with no repository taken by the drain of the project's first repository only.

    Sabotage: make `items.builds_in` return True unconditionally and the skip assertions
    fail; make `item_repo` ignore `Project.repo_url` and the unnamed item reads as unknown,
    so the API drain takes it too and the last assertion fails."""
    on_api = _item(db, proj, "api work", "server/a.py", repo="git@github.com:Acme/API.git")
    on_web = _item(db, proj, "web work", "src/b.tsx", repo=f"https://{WEB}")
    unnamed = _item(db, proj, "no repo", "src/c.tsx")
    assert on_api.repo == API  # stored in Project.repo_url's spelling
    assert unnamed.repo is None
    assert items_svc.item_repo(db, unnamed) == WEB

    api_drain = _drain(db, proj, "api", API)
    web_drain = _drain(db, proj, "web", WEB)

    assert drains_svc.claims_item(db, api_drain, on_api)
    assert not drains_svc.claims_item(db, api_drain, on_web)
    assert not drains_svc.claims_item(db, api_drain, unnamed)

    assert drains_svc.claims_item(db, web_drain, on_web)
    assert drains_svc.claims_item(db, web_drain, unnamed)
    assert not drains_svc.claims_item(db, web_drain, on_api)

    # The divvy a drain polls applies the same rule to the pool.
    assert _pool(db, proj, API) == {on_api.id}
    assert _pool(db, proj, WEB) == {on_web.id, unnamed.id}
    # No repository asked for: every item, as before.
    assert _pool(db, proj, None) == {on_api.id, on_web.id, unnamed.id}


def test_an_unpinned_drain_and_an_unknown_repository_take_everything(db, client, auth):
    pid = client.post("/api/projects", json={"name": "No repo"}, headers=auth).json()["id"]
    named = _item(db, pid, "named", "a.py", repo=API)
    unnamed = _item(db, pid, "unnamed", "b.py")
    unpinned = _drain(db, pid, "main", None)
    assert drains_svc.claims_item(db, unpinned, named)
    assert drains_svc.claims_item(db, unpinned, unnamed)
    # The project never said which repository it is: "cannot tell" strands nothing.
    assert drains_svc.claims_item(db, _drain(db, pid, "web", WEB), unnamed)


def test_update_sets_and_blank_clears_the_repository(db, proj):
    it = _item(db, proj, "moves", "x.py")
    items_svc.update_item(db, it.id, repo="https://github.com/acme/api.git")
    assert db.get(Item, it.id).repo == API
    assert items_svc.item_dict(db.get(Item, it.id))["repo"] == API
    items_svc.update_item(db, it.id, repo="")
    assert db.get(Item, it.id).repo is None
    assert "repo" not in items_svc.item_dict(db.get(Item, it.id))
    with pytest.raises(ValueError):
        items_svc.update_item(db, it.id, repo="not a repo")


def _mcp(client, key, name, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_the_mcp_surface_records_and_filters_by_repository(client, auth, db, proj):
    """Through the tools a planner files with and a drain polls."""
    key = client.post("/api/api-keys", json={"name": "k", "project_id": proj,
                                             "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    made = _mcp(client, key, "create_item", {"title": "api thing", "status": "next",
                                             "description": ACCEPT,
                                             "touchpoints": ["server/z.py"], "repo": API})
    assert not made.get("isError"), made
    api_key = made["structuredContent"]["id"]
    other = _item(db, proj, "web thing", "src/z.tsx")

    got = _mcp(client, key, "collision_clusters", {"repo": f"git@{API.replace('/', ':', 1)}"})
    assert not got.get("isError"), got
    keys = {k for c in got["structuredContent"]["clusters"] for k in c["items"]}
    assert api_key in keys
    assert other.key not in keys

    bad = _mcp(client, key, "collision_clusters", {"repo": "nope"})
    assert bad.get("isError"), bad
