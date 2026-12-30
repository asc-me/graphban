"""Key-authenticated REST routes apply the key's own scopes and project (GRPH-3415).

Every route that accepts an API key is called with a read-only key made for one project,
aimed at another project. None may answer 2xx unless it is listed in `NOT_PROJECT_BOUND`
with the reason it is not about a project. A new route that takes a key and forgets the
reach check fails here until it is fixed or listed.
"""
from __future__ import annotations

import pytest
from fastapi.routing import APIRoute

from app.security.deps import get_agent_key, get_user_or_agent_key

KEY_DEPS = {get_agent_key, get_user_or_agent_key}

#: (method, path) pairs that take a key but answer nothing tied to a project.
NOT_PROJECT_BOUND = {
    ("GET", "/api/rules/contract"),
    # Instance-wide: they take no project from the request.
    ("GET", "/api/playbooks"),
    ("POST", "/api/harness/contribute"),
    ("POST", "/api/harness/snapshot/fetch"),
    ("POST", "/api/api-keys/adopt/confirm"),
    ("GET", "/api/platform/snapshot"),
    # Answers 200 with an empty list for a project outside the key's reach.
    ("GET", "/api/fleet/watchers/paused"),
}


def _uses_key(dep) -> bool:
    if dep.call in KEY_DEPS:
        return True
    return any(_uses_key(d) for d in dep.dependencies)


def _walk(routes, prefix=""):
    for r in routes:
        if isinstance(r, APIRoute):
            yield prefix + r.path, r
        elif hasattr(r, "original_router"):
            ctx = getattr(r, "include_context", None)
            yield from _walk(r.original_router.routes, prefix + (getattr(ctx, "prefix", "") or ""))


def _key_routes(app):
    out = []
    for path, r in _walk(app.routes):
        if _uses_key(r.dependant):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                out.append((m, path))
    return out


@pytest.fixture()
def two_projects(client, auth):
    a = client.post("/api/projects", json={"name": "Mine"}, headers=auth).json()["id"]
    b = client.post("/api/projects", json={"name": "Theirs"}, headers=auth).json()["id"]
    return a, b


def test_read_only_key_for_another_project_is_refused_everywhere(client, auth, two_projects):
    from app.main import app

    mine, theirs = two_projects
    key = client.post("/api/api-keys", json={"name": "ro", "project_id": mine,
                                             "scopes": ["read"]},
                      headers=auth).json()["plaintext"]
    leaks = []
    for method, path in _key_routes(app):
        if (method, path) in NOT_PROJECT_BOUND:
            continue
        url = path
        for part in [p[1:-1] for p in path.split("/") if p.startswith("{")]:
            url = url.replace("{" + part + "}", "1")
        r = client.request(method, url, params={"project_id": theirs},
                           json={"project_id": theirs} if method != "GET" else None,
                           headers={"X-API-Key": key})
        if 200 <= r.status_code < 300:
            leaks.append((method, path, r.status_code))
    assert leaks == [], f"key-authenticated routes that answered another project: {leaks}"
