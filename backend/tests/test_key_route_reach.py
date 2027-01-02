"""Key-authenticated REST routes apply the key's own scopes and project (GRPH-3415).

Every route that accepts an API key is called with a read-only key made for one project,
aimed at another project. A route accepts a key when its handler or any dependency declares
the `X-API-Key` header, or reaches `get_agent_key` or `get_user_or_agent_key` by calling
them or by calling helpers that do (`_Inventory`). A function on a route's path that names
the header and does none of that is called too, and fails by name until it is classified.
The search reads each function's code. It does not follow a callable handed over at run
time, such as one stored on `request.app.state`.

Each call carries a body the route's schema accepts and path ids that exist in the other
project, so a 422 or a missing-row 404 cannot stand in for the reach check. None may answer 2xx unless listed in `NOT_PROJECT_BOUND`, and a listed one
may not name anything of the other project. A route whose refusal happens before the
reach check is listed in `CANNOT_REACH` with the reason.
A new route that takes a key and forgets the check fails here until it is fixed or listed.

One body per route does not cover a route that picks what it does from a body field.
`POST /api/fleet/observations` is that route: every `kind` it dispatches on is sent
(`_observation_kinds`), the read among them (`seats`) included, and a new `kind` fails
here until it is sent too.
"""
from __future__ import annotations

import dis
import functools
import importlib
import importlib.util
import inspect
import re
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.db import engine, get_db
from app.models import Project
from app.security import authz
from app.security.deps import get_agent_key, get_current_user

#: (method, path) pairs that take a key but answer nothing tied to a project.
NOT_PROJECT_BOUND = {
    ("GET", "/api/rules/contract"):
        "instance-wide contract; takes no project from the request",
    ("GET", "/api/playbooks"):
        "instance-wide pack; takes no project from the request",
    ("POST", "/api/harness/contribute"):
        "instance-wide telemetry post; takes no project from the request",
    ("POST", "/api/harness/snapshot/fetch"):
        "instance-wide snapshot pull; takes no project from the request",
    ("POST", "/api/harness/platform/snapshot"):
        "hosted snapshot of platform aggregates; takes no project from the request",
    ("POST", "/api/harness/platform/roll"):
        "hosted roll of platform aggregates; takes no project from the request",
    ("POST", "/api/api-keys/adopt/confirm"):
        "adopts the calling key; takes no project from the request",
    ("GET", "/api/platform/snapshot"):
        "instance-wide published prior; takes no project from the request",
    ("GET", "/api/fleet/watchers/paused"):
        "answers 200 with an empty list for a project outside the key's reach",
    ("GET", "/api/fleet/watcher-attempts"):
        "reads this key's own watcher children; the request names no project",
    ("GET", "/api/fleet/qwen-unreported"):
        "reads this key's own project; the request names no project",
    ("GET", "/api/fleet/drain-notices/latest"):
        "reads this key's own cap notice; the request names no project",
}

#: Routes a read-only project key cannot drive as far as the reach check, and why.
CANNOT_REACH = {
    ("GET", "/api/arbiter/wanted"):
        "keys.arbiter_watcher_limited: only the watcher key reaches /api/arbiter (no project)",
    ("GET", "/api/arbiter/pause"):
        "keys.arbiter_watcher_limited: only the watcher key reaches /api/arbiter (no project)",
    ("POST", "/api/arbiter/starts"):
        "keys.arbiter_watcher_limited: only the watcher key reaches /api/arbiter (no project)",
    ("POST", "/api/arbiter/tries"):
        "keys.arbiter_watcher_limited: only the watcher key reaches /api/arbiter (no project)",
    ("GET", "/api/arbiter/turns"):
        "keys.arbiter_watcher_limited: only the watcher key reaches /api/arbiter (no project)",
    ("POST", "/api/arbiter/turns/starts"):
        "keys.arbiter_watcher_limited: only the watcher key reaches /api/arbiter (no project)",
    ("POST", "/api/arbiter/turns/tries"):
        "keys.arbiter_watcher_limited: only the watcher key reaches /api/arbiter (no project)",
    ("PUT", "/api/arbiter/watcher"):
        "keys.arbiter_watcher_limited: only the watcher key reaches /api/arbiter (no project)",
    ("POST", "/api/settings/arbiter/keys"):
        "settings.arbiter_key_person_only refuses every API key before any project check",
    ("GET", "/api/settings/arbiter/keys"):
        "settings.arbiter_key_person_only refuses every API key before any project check",
    ("DELETE", "/api/settings/arbiter/keys/{key_id}"):
        "settings.arbiter_key_person_only refuses every API key before any project check",
    ("PUT", "/api/settings/arbiter"):
        "settings.arbiter_person_only refuses every API key before any project check",
    ("GET", "/api/settings/arbiter/status"):
        "settings.arbiter_person_only refuses every API key before any project check",
    ("PUT", "/api/projects/{project_id}/arbiter"):
        "project.arbiter_person_only refuses keys before looking up the project",
    ("PUT", "/api/projects/{project_id}/contributions"):
        "project.contribution_owner_or_admin refuses keys before looking up the project",
    ("POST", "/api/projects/{project_id}/contributions/requests"):
        "a person picks tickets: _contribution_person refuses keys before looking up the project",
    ("POST", "/api/projects/{project_id}/releases/{version}/draft/approve"):
        "release_story.needs_owner_or_admin refuses keys before looking up the project",
    ("POST", "/api/projects/{project_id}/releases/{version}/draft/cards/{ticket}/confirm-security"):
        "release_story.needs_owner_or_admin refuses keys before looking up the project",
    ("POST", "/api/projects/{project_id}/releases/{version}/draft/cards/{ticket}/remove-security"):
        "release_story.needs_owner_or_admin refuses keys before looking up the project",
    ("POST", "/api/projects/{project_id}/archive"):
        "project.archive_person_only refuses keys before looking up the project",
    ("POST", "/api/projects/{project_id}/unarchive"):
        "project.archive_person_only refuses keys before looking up the project",
    ("DELETE", "/api/projects/{project_id}"):
        "project.archive_person_only refuses keys before looking up the project",
    ("PUT", "/api/projects/{project_id}/no-ci"):
        "rules.person_adopts refuses an API key before any project check",
    ("POST", "/api/items/{item_id}/settle-not-checked"):
        "rules.person_adopts refuses an API key before any project check",
    ("POST", "/api/projects/{project_id}/rules/custom"):
        "rules.person_adopts refuses an API key before any project check",
    ("POST", "/api/projects/{project_id}/rules/custom/{rule_id}/remove"):
        "rules.person_adopts refuses an API key before any project check",
    ("POST", "/api/projects/{project_id}/rules/proposals/adopt"):
        "rules.person_adopts refuses an API key before any project check",
    ("POST", "/api/projects/{project_id}/rules/import-runs/{run_id}/adopt"):
        "rules.person_adopts refuses an API key before any project check",
    ("POST", "/api/projects/{project_id}/rules/proposals/{proposal_id}/dismiss"):
        "rules.person_adopts refuses an API key before any project check",
    ("POST", "/api/projects/{project_id}/rules/{rule_id}/promote"):
        "rules.person_adopts refuses an API key before any project check",
    ("GET", "/api/orgs/{org_id}/rules/proposals"):
        "rules.person_adopts refuses an API key; the route is org-scoped, not project-scoped",
    ("POST", "/api/orgs/{org_id}/rules/proposals/adopt"):
        "rules.person_adopts refuses an API key; the route is org-scoped, not project-scoped",
    ("POST", "/api/orgs/{org_id}/rules/proposals/{proposal_id}/dismiss"):
        "rules.person_adopts refuses an API key; the route is org-scoped, not project-scoped",
    ("GET", "/api/orgs/{org_id}/rules/custom"):
        "rules.person_adopts refuses an API key; the route is org-scoped, not project-scoped",
    ("POST", "/api/orgs/{org_id}/rules/custom"):
        "rules.person_adopts refuses an API key; the route is org-scoped, not project-scoped",
    ("POST", "/api/platform/contributions"):
        "needs the sync scope; a read key is refused before any project check",
    ("GET", "/api/sync/org-overview"):
        "needs a sync key on an org project; a read key is refused before any project check",
    ("GET", "/api/sync/rule-decisions"):
        "needs a sync key on an org project; a read key is refused before any project check",
    ("POST", "/api/sync/rule-decisions/applied"):
        "needs a sync key on an org project; a read key is refused before any project check",
    ("GET", "/api/sync/destination"):
        "needs a sync key on an org project; a read key is refused before any project check",
    ("POST", "/api/sync/code-graph"):
        "needs the sync scope; a read key is refused before any project check",
    ("DELETE", "/api/sync/code-graph"):
        "needs the sync scope; a read key is refused before any project check",
    ("GET", "/api/sync/gitops"):
        "needs the sync scope; a read key is refused before any project check",
}

#: POST routes that read rather than store. Own-project write-scope test skips these.
READ_POSTS = {
    ("POST", "/api/agent/code/map/pin"),
}

#: Substrings that mean the reach (or write-scope) check refused the call.
REACH_MARKERS = (
    "project not found",
    "no such project",
    "no such seat",
    "no such attempt",
    "no such item",
    "no such prd",
    "no such line",
    "write access on the project",
    "write access on the project is required",
)


#: `kind` values of `POST /api/fleet/observations` that read and store nothing. Each is
#: sent once naming the other project's row and once naming a row nobody made, and the
#: two answers must be the same: a 200 that explains the other project's row is a read of it.
OBSERVATION_READS = {
    "seats": (lambda ids: {"seats": [ids["enrolment"]]},
              lambda ids: {"seats": ["WORKER-NOSUCH"]}),
}

#: `kind` values the route handles outside `OBSERVATION_KINDS`, that store.
OBSERVATION_EXTRA_WRITES = ("lease", "pieces")


def _observation_kinds():
    """Every `kind` `record_observation` dispatches on, read from its source.

    A `kind` added to the service and not to the lists above fails the inventory.
    """
    from app.services import fleet as fleet_svc

    source = inspect.getsource(fleet_svc.record_observation)
    named = set(re.findall(r'kind\s*(?:==|!=)\s*"(\w+)"', source))
    for group in re.findall(r'kind\s+in\s+\(([^)]*)\)', source):
        named |= set(re.findall(r'"(\w+)"', group))
    return sorted(named | set(fleet_svc.OBSERVATION_KINDS))


def _observation_answers(client, minted, ids, *, reads=True):
    """Send every observation `kind` about `ids`. Returns (leaks, missed, unlisted)."""
    from app.services import fleet as fleet_svc

    # Bind the wave only now. A wave key cannot mint, which would mask a missing
    # project check in the preceding POST /api/fleet/keys request.
    _bind_wave_cut(minted["id"], ids["enrolment_id"], ids["item"], ids["wave"])
    url, headers = "/api/fleet/observations", {"X-API-Key": minted["plaintext"]}
    leaks, missed = [], []
    known = (set(fleet_svc.OBSERVATION_KINDS) | set(OBSERVATION_EXTRA_WRITES)
             | set(OBSERVATION_READS))
    unlisted = sorted(set(_observation_kinds()) - known)
    for kind in sorted(known - set(OBSERVATION_READS)):
        r = client.post(url, headers=headers, json={
            "kind": kind, "item_id": ids["item"], "branch": "gb/reach", "base": "abcdef1",
            "url": "https://example.com/pr/1", "commit": "abcdef1", "reason": "reach",
            "agent_id": "reach-agent", "outcome": "committed",
            "rule_id": "build.generated_files", "pieces": []})
        if 200 <= r.status_code < 300:
            leaks.append(("POST", f"{url} kind={kind}", r.status_code, _detail(r)))
        elif not _is_reach_refusal(r):
            missed.append(("POST", f"{url} kind={kind}", r.status_code, _detail(r)))
    for kind, (theirs, nobody) in sorted(OBSERVATION_READS.items()) if reads else ():
        got = client.post(url, headers=headers, json={"kind": kind, **theirs(ids)})
        blank = client.post(url, headers=headers, json={"kind": kind, **nobody(ids)})
        if (got.status_code, got.text) != (blank.status_code, blank.text):
            leaks.append(("POST", f"{url} kind={kind}", got.status_code, _detail(got)))
    return leaks, missed, unlisted


def _canaries(ids):
    """Strings that only the other project's rows carry."""
    return [str(ids[name]) for name in ("project", "item", "prd", "enrolment_id")]


#: Functions that turn a presented credential into an API key. A route authenticates a key
#: when anything it runs reaches one of these, however many helpers sit between.
RESOLVERS = ("get_agent_key", "get_user_or_agent_key", "verify_api_key")

#: Functions that read the `X-API-Key` header and never authenticate a key with it.
KEY_REFUSERS = {
    "app.security.deps.get_current_user":
        "reads it only to refuse an MCP sign-in token; resolves a person's session",
    "app.routers.oauth._signed_in_person":
        "reads it only to refuse an API key by name; resolves a person's session",
}

#: Functions that put this instance's own key in the header of a request they send, and
#: read no request. A listed one that starts reading a `headers` attribute fails below.
SENDS_KEY_OUTBOUND = frozenset({
    "app.services.box_push.push_box_view",
    "app.services.code_sync._console_auth",
    "app.services.code_sync._link_refusal",
    "app.services.code_sync._post",
    "app.services.code_sync._sync_tail",
    "app.services.code_sync.fetch_org_overview",
    "app.services.code_sync.pull_rule_decisions",
    "app.services.code_sync.purge",
    "app.services.digest_publish.publish_digests",
    "app.services.gitops.fetch_cloud_gitops",
    "app.services.harness.fetch_snapshot",
    "app.services.harness.post_contributions",
    "app.services.mcp_proxy.forward",
    "app.services.spec_publish.spec_headers",
    "app.services.sync_storage.fetch_org_destination",
    "app.services.triage.pull_decisions",
    "app.services.triage.push_assignable_people",
})

_KEY_HEADER = "x-api-key"


def _own_roots():
    import app

    return (str(Path(app.__file__).resolve().parent), str(Path(__file__).resolve().parent))


def _own_file(name) -> bool:
    return bool(name) and str(name).startswith(_own_roots())


def _own_module(obj) -> bool:
    return inspect.ismodule(obj) and _own_file(getattr(obj, "__file__", None))


def _own_class(obj) -> bool:
    return inspect.isclass(obj) and _own_module(sys.modules.get(getattr(obj, "__module__", "")))


def _functions(obj):
    """The plain functions of this repository behind a callable.

    Unwraps partials, bound methods, decorators, a class used as a callable and an instance
    with `__call__`, so a dependency written as any of them is read like a function.
    """
    out, stack, seen = [], [obj], set()
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, functools.partial):
            stack.append(cur.func)
        elif inspect.ismethod(cur) or isinstance(cur, (staticmethod, classmethod)):
            stack.append(cur.__func__)
        elif inspect.isfunction(cur):
            if _own_file(cur.__code__.co_filename):
                out.append(cur)
            if hasattr(cur, "__wrapped__"):
                stack.append(cur.__wrapped__)
        elif inspect.isclass(cur):
            if _own_class(cur):
                for name in ("__init__", "__new__", "__call__"):
                    found = inspect.getattr_static(cur, name, None)
                    if found is not None:
                        stack.append(found)
        elif callable(cur) and _own_class(type(cur)):
            stack.append(type(cur))
    return out


def _codes(code):
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _codes(const)


def _strings(code):
    for cur in _codes(code):
        stack = list(cur.co_consts)
        while stack:
            value = stack.pop()
            if isinstance(value, (tuple, frozenset)):
                stack.extend(value)
            elif isinstance(value, str):
                yield value


def _local_imports(fn):
    """Modules and names a function imports inside its own body."""
    package = fn.__globals__.get("__package__") or ""
    for code in _codes(fn.__code__):
        module = None
        for ins in dis.get_instructions(code):
            if ins.opname == "IMPORT_NAME":
                module = None
                for level in range(4):
                    if not level and not ins.argval:
                        continue
                    try:
                        full = (importlib.util.resolve_name("." * level + ins.argval, package)
                                if level else ins.argval)
                    except (ImportError, ValueError):
                        continue
                    module = sys.modules.get(full)
                    if module is None and full.split(".")[0] == "app":
                        try:
                            module = importlib.import_module(full)
                        except Exception:
                            module = None
                    if module is not None:
                        break
                if module is not None:
                    yield module
            elif ins.opname == "IMPORT_FROM" and module is not None:
                value = getattr(module, ins.argval, None)
                if value is None and module.__name__.split(".")[0] == "app":
                    try:
                        value = importlib.import_module(f"{module.__name__}.{ins.argval}")
                    except Exception:
                        value = None
                if value is not None:
                    yield value


_REFS: dict = {}


def _refs(fn):
    """What a function's body names: (functions it can call, names, strings).

    Names are looked up in the function's globals, its closure and its own imports, and as
    attributes of the modules and classes found there. That reads `helper()`, `mod.helper()`,
    `Class.helper()` and `self.helper()` alike. It over-approximates: a name that matches is
    followed whether or not the call happens.
    """
    if fn in _REFS:
        return _REFS[fn]
    names = set()
    for code in _codes(fn.__code__):
        names |= set(code.co_names)
    scope = fn.__globals__
    found = [scope[n] for n in names if n in scope]
    for cell in fn.__closure__ or ():
        try:
            found.append(cell.cell_contents)
        except ValueError:
            pass
    found.extend(_local_imports(fn))
    owner = scope.get(fn.__qualname__.split(".")[0])
    if inspect.isclass(owner):
        found.append(owner)
    for obj in list(found):
        if _own_module(obj) or _own_class(obj):
            for name in names:
                try:
                    value = getattr(obj, name, None)
                except Exception:
                    value = None
                if value is not None:
                    found.append(value)
    calls, strings = [], set(_strings(fn.__code__))
    for obj in found:
        if isinstance(obj, str):
            strings.add(obj)
        elif not inspect.ismodule(obj):
            calls.extend(f for f in _functions(obj) if f is not fn and f not in calls)
    _REFS[fn] = (calls, names, strings)
    return _REFS[fn]


def _is_resolver(fn) -> bool:
    return fn.__name__ in RESOLVERS or bool(set(RESOLVERS) & _refs(fn)[1])


def _names_key_header(fn) -> bool:
    """The header's name is in the function: a literal, or a constant it refers to."""
    return any(s.strip().lower() == _KEY_HEADER for s in _refs(fn)[2])


def _qual(fn) -> str:
    return f"{fn.__module__}.{fn.__qualname__}"


def _closure(starts):
    graph, stack = {}, list(starts)
    while stack:
        fn = stack.pop()
        if fn not in graph:
            graph[fn] = _refs(fn)[0]
            stack.extend(graph[fn])
    return graph


def _reaching(graph, targets):
    """Every function in `graph` that is, or can call its way to, one of `targets`."""
    callers: dict = {}
    for fn, calls in graph.items():
        for callee in calls:
            callers.setdefault(callee, []).append(fn)
    seen, stack = set(), list(targets)
    while stack:
        fn = stack.pop()
        if fn not in seen:
            seen.add(fn)
            stack.extend(callers.get(fn, ()))
    return seen


def _dependants(dep):
    yield dep
    for sub in dep.dependencies:
        yield from _dependants(sub)


def _walk(routes, prefix=""):
    """Every route with its full path. A mounted app or any other container this cannot
    open fails, so routes cannot sit where the inventory does not look."""
    for r in routes:
        if hasattr(r, "original_router"):
            ctx = getattr(r, "include_context", None)
            yield from _walk(r.original_router.routes, prefix + (getattr(ctx, "prefix", "") or ""))
        elif getattr(r, "routes", None) is not None or not callable(getattr(r, "endpoint", None)):
            raise AssertionError(
                "the key-route inventory cannot read the routes under "
                f"{prefix}{getattr(r, 'path', '?')} ({type(r).__name__})")
        else:
            yield prefix + r.path, r


class _Inventory:
    """Which routes of an app take an API key, and how each was found.

    `why[(method, path)]` is `resolver` when the handler or a dependency reaches one of
    `RESOLVERS`, directly or through helpers; `unclassified` when it reaches a function that
    names the key header and is in none of the tables above; `header` when a dependency
    only declares the header. `unclassified` maps each such function to a route that
    reaches it.
    """

    def __init__(self, app):
        entries = []
        for path, route in _walk(app.routes):
            # A plain Starlette route has no dependency tree: its endpoint is all there is.
            deps = list(_dependants(route.dependant)) if hasattr(route, "dependant") else []
            starts = [f for d in deps for f in _functions(d.call)] or _functions(route.endpoint)
            declared = any(p.alias.lower() == _KEY_HEADER for d in deps for p in d.header_params)
            entries.append((path, route, starts, declared))
        graph = _closure(f for _p, _r, starts, _d in entries for f in starts)
        self.authenticators = _reaching(graph, [f for f in graph if _is_resolver(f)])
        loose = [f for f in graph
                 if _names_key_header(f) and f not in self.authenticators
                 and _qual(f) not in KEY_REFUSERS and _qual(f) not in SENDS_KEY_OUTBOUND]
        reach_loose = {f: _reaching(graph, [f]) for f in loose}
        self.named = {_qual(f) for f in graph if _names_key_header(f)}
        self.routes, self.why, self.unclassified = [], {}, {}
        for path, route, starts, declared in entries:
            for fn, reach in reach_loose.items():
                if any(s in reach for s in starts):
                    self.unclassified.setdefault(_qual(fn), path)
            if path == "/api/mcp":
                continue
            if any(s in self.authenticators for s in starts):
                why = "resolver"
            elif any(s in reach for s in starts for reach in reach_loose.values()):
                why = "unclassified"
            elif declared:
                why = "header"
            else:
                continue
            for method in sorted(set(getattr(route, "methods", None) or {"GET"})
                                 - {"HEAD", "OPTIONS"}):
                self.routes.append((method, path))
                self.why[(method, path)] = why


_INVENTORIES: dict = {}


def _inventory(app) -> _Inventory:
    cached = _INVENTORIES.get(id(app))
    if cached is None or cached[0] is not app:
        cached = _INVENTORIES[id(app)] = (app, _Inventory(app))
    return cached[1]


def _key_routes(app):
    return list(_inventory(app).routes)


def test_key_inventory_includes_wrapped_auth():
    from app.main import app

    assert {
        ("GET", "/api/projects/{project_id}/arbiter"),
        ("GET", "/api/projects/{project_id}/rulings/summary"),
        ("POST", "/api/fleet/keys"),
    } <= set(_key_routes(app))


def test_everything_that_names_the_key_header_is_classified():
    """A function on a route's path that names `X-API-Key` authenticates a key, refuses
    one, or sends one outbound. One that is none of the three fails here by name."""
    from app.main import app

    inventory = _inventory(app)
    assert inventory.unclassified == {}, (
        "these name the X-API-Key header and do not go through get_agent_key or "
        "get_user_or_agent_key. Route them through the resolver, or list them in "
        f"KEY_REFUSERS or SENDS_KEY_OUTBOUND with why (function: a route reaching it): "
        f"{inventory.unclassified}")
    listed = set(KEY_REFUSERS) | SENDS_KEY_OUTBOUND
    assert sorted(listed - inventory.named) == [], (
        "KEY_REFUSERS or SENDS_KEY_OUTBOUND names a function that is gone, no longer on a "
        "route's path, or no longer names the header")
    by_name = {_qual(fn): fn for fn in _REFS}
    wrong = sorted(name for name in listed if by_name[name] in inventory.authenticators)
    assert wrong == [], f"listed as not authenticating a key, but reaches a resolver: {wrong}"
    readers = sorted(name for name in SENDS_KEY_OUTBOUND if "headers" in _refs(by_name[name])[1])
    assert readers == [], (
        "listed as only sending the header, but reads a `headers` attribute; say in "
        f"KEY_REFUSERS what it does with a request's key instead: {readers}")


# Throwaway routes: the ways a key can reach a handler without `Depends(get_agent_key)`.
# They are mounted on an app of their own, so no production route changes.

_HEADER_CONSTANT = "X-API-Key"


def _resolve_via_helper(request, db):
    return get_agent_key(request=request, authorization=request.headers.get("authorization"),
                         x_api_key=request.headers.get("x-api-key"), db=db)


def _second_hop(request, db):
    return _resolve_via_helper(request, db)


def _helper_dep(request: Request, db=Depends(get_db)):
    return _resolve_via_helper(request, db)


def _two_hop_dep(request: Request, db=Depends(get_db)):
    return _second_hop(request, db)


class _KeyGate:
    """A dependency written as an object, resolving the key in a method."""

    def __call__(self, request: Request, db=Depends(get_db)):
        return self.resolve(request, db)

    def resolve(self, request, db):
        return _second_hop(request, db)


def _preset_dep(strict: bool, request: Request, db=Depends(get_db)):
    return _second_hop(request, db)


def _imports_in_body_dep(request: Request, db=Depends(get_db)):
    from app.routers.projects import _arbiter_reader

    return _arbiter_reader(request=request, authorization=None,
                           x_api_key=request.headers.get(_HEADER_CONSTANT), db=db)


def _hand_rolled_dep(request: Request):
    return request.headers.get("x-api-key")


def _read_from(headers):
    return headers.get("X-API-Key")


def _hand_rolled_helper_dep(request: Request):
    return _read_from(request.headers)


def _hand_rolled_constant_dep(request: Request):
    return request.headers.get(_HEADER_CONSTANT)


def _project_name(db, project_id):
    row = db.get(Project, project_id)
    return {"name": row.name if row else None}


#: Throwaway route name -> how the inventory must have found it. `person` is not found.
THROWAWAY = {
    "declared": "resolver",
    "guarded": "resolver",
    "helper": "resolver",
    "two-hop": "resolver",
    "object": "resolver",
    "preset": "resolver",
    "import-in-body": "resolver",
    "closure": "resolver",
    "in-handler": "resolver",
    "hand-rolled": "unclassified",
    "hand-rolled-helper": "unclassified",
    "hand-rolled-constant": "unclassified",
}

#: Throwaway routes that check the key's reach. Every other one answers any key.
THROWAWAY_CHECKED = ("declared", "guarded")


def _throwaway_app():
    router = APIRouter(prefix="/t")
    captured = _second_hop

    def _closure_dep(request: Request, db=Depends(get_db)):
        return captured(request, db)

    def _checked(db, key, project_id):
        if project_id not in authz.key_readable_ids(db, key):
            raise HTTPException(404, "project not found")
        return _project_name(db, project_id)

    @router.get("/{project_id}/declared")
    def declared(project_id: str, db=Depends(get_db), key=Depends(get_agent_key)):
        return _checked(db, key, project_id)

    @router.get("/{project_id}/guarded")
    def guarded(project_id: str, db=Depends(get_db), key=Depends(_helper_dep)):
        return _checked(db, key, project_id)

    unchecked = {
        "helper": _helper_dep,
        "two-hop": _two_hop_dep,
        "object": _KeyGate(),
        "preset": functools.partial(_preset_dep, True),
        "import-in-body": _imports_in_body_dep,
        "closure": _closure_dep,
        "hand-rolled": _hand_rolled_dep,
        "hand-rolled-helper": _hand_rolled_helper_dep,
        "hand-rolled-constant": _hand_rolled_constant_dep,
        "person": get_current_user,
    }
    for name, dep in unchecked.items():
        def answer(project_id: str, db=Depends(get_db), _who=Depends(dep)):
            return _project_name(db, project_id)

        router.add_api_route(f"/{{project_id}}/{name}", answer, methods=["GET"])

    @router.get("/{project_id}/in-handler")
    def in_handler(project_id: str, request: Request, db=Depends(get_db)):
        _second_hop(request, db)
        return _project_name(db, project_id)

    app = FastAPI()
    app.include_router(router)
    return app


def _throwaway_path(name):
    return f"/t/{{project_id}}/{name}"


def test_a_wrapper_around_the_resolver_is_found_however_it_is_reached():
    """A dependency or handler that reaches the resolver through a helper, a second helper,
    a method, a preset argument, an import in its body or a closure is a key route. So is
    one that reads the header itself, and that one is reported as unclassified."""
    inventory = _inventory(_throwaway_app())
    found = {path: why for (_method, path), why in inventory.why.items()}
    assert found == {_throwaway_path(name): why for name, why in THROWAWAY.items()}
    assert sorted(inventory.unclassified) == sorted(
        _qual(fn) for fn in (_hand_rolled_dep, _read_from, _hand_rolled_constant_dep))
    for dep in (_helper_dep, _two_hop_dep, _KeyGate.__call__, _preset_dep,
                _imports_in_body_dep):
        assert dep in inventory.authenticators, _qual(dep)


def test_a_mounted_app_fails_the_inventory():
    app = _throwaway_app()
    app.mount("/inner", _throwaway_app())
    with pytest.raises(AssertionError, match="cannot read the routes under /inner"):
        _inventory(app)


def test_a_plain_route_that_resolves_a_key_is_found():
    """A route added without FastAPI's dependency tree is read from its endpoint."""
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    def plain(request):
        from app.db import SessionLocal

        db = SessionLocal()
        try:
            _second_hop(request, db)
        finally:
            db.close()
        return JSONResponse({})

    app = FastAPI(routes=[Route("/plain", plain)])
    assert _inventory(app).why == {("GET", "/plain"): "resolver"}


def test_a_wrapped_route_without_the_reach_check_fails_the_sweep(
        client, auth, two_projects, theirs_ids):
    """The sweep that guards the real routes, run over the throwaway ones: each route that
    takes the key through a wrapper and skips the reach check is reported as answering."""
    mine, theirs = two_projects
    key = _mint_key(client, auth, mine, ["read"], "ro-wrapped")["plaintext"]
    ids = dict(theirs_ids)
    ids["project"] = theirs
    app = _throwaway_app()
    with TestClient(app) as other:
        leaks, missed, vacuous, _unreachable = _sweep(app, other, key, ids)
        person = other.get(f"/t/{theirs}/person", headers={"X-API-Key": key})
    assert person.status_code == 401, person.text
    assert missed == [] and vacuous == []
    assert sorted(path for _method, path, _status, _detail_text in leaks) == sorted(
        _throwaway_path(name) for name in THROWAWAY if name not in THROWAWAY_CHECKED)
    assert all("Reach Theirs" in detail for _m, _p, _s, detail in leaks), leaks


def _resolve(schema, ref):
    cur = schema
    for part in ref[2:].split("/"):
        cur = cur[part]
    return cur


def _flatten(schema, node, depth=0):
    if not node or depth > 6:
        return node or {}
    if "$ref" in node:
        return _flatten(schema, _resolve(schema, node["$ref"]), depth + 1)
    if "allOf" in node:
        merged = {"type": "object", "properties": {}, "required": []}
        for part in node["allOf"]:
            flat = _flatten(schema, part, depth + 1)
            merged["properties"].update(flat.get("properties") or {})
            merged["required"] = list(dict.fromkeys(
                (merged.get("required") or []) + (flat.get("required") or [])))
        return merged
    for key in ("anyOf", "oneOf"):
        if key in node:
            for opt in node[key]:
                flat = _flatten(schema, opt, depth + 1)
                if flat.get("type") != "null":
                    return flat
    return node


def _sample(schema, node, ids, depth=0):
    node = _flatten(schema, node, depth)
    if "enum" in node:
        return node["enum"][0]
    kind = node.get("type")
    if kind == "object" or "properties" in node:
        out = {}
        props = node.get("properties") or {}
        required = set(node.get("required") or [])
        for name, spec in props.items():
            if name in required or name == "project_id":
                out[name] = _field(schema, name, spec, ids, depth + 1)
        return out
    if kind == "array":
        return []
    if kind == "integer":
        return 1
    if kind == "number":
        return 1.0
    if kind == "boolean":
        return False
    fmt = node.get("format")
    if fmt == "date-time":
        return datetime.now(timezone.utc).isoformat()
    if fmt == "date":
        return datetime.now(timezone.utc).date().isoformat()
    return "x"


def _field(schema, name, spec, ids, depth):
    special = {
        "project_id": ids["project"],
        "item_id": ids["item"],
        "enrolment_code": ids["enrolment"],
        "enrolment_id": ids["enrolment_id"],
        "org_id": ids["org"],
        "agent_id": "reach-agent",
        "drain": "reach-drain",
        "host": "reach-host",
        "watcher": "reach-watcher",
        "event": "tick",
        "every": 60,
        "kind": "guidance",
        "outcome": "working",
        "action": "state",
        "reason": "reach",
        "root": "/tmp/reach",
        "items": [],
        "wait": "reach-wait",
        "ended": "recommended",
        "scanner_id": "reach",
        "path": "README.md",
        "scanned_sha": "abc1234",
        "machine": "reach-host",
        "harness": "claude",
        "asked_at": datetime.now(timezone.utc).isoformat(),
        "slug": "reach-rule",
        "primitive": "done_predicates",
        "title": "reach",
        "why": "reach",
        "proposal_ids": [1],
        "finding_ids": [1],
        "ids": ["1"],
        "point": "reach",
        "version": "1",
        "wave_prefix": "reach",
        "since": datetime.now(timezone.utc).isoformat(),
        "prd": ids["prd"],
        "stalled": False,
        "harnesses": [],
        "text": "reach",
        "stage": "all",
    }
    if name in special:
        return special[name]
    return _sample(schema, spec, ids, depth)


#: Bodies the OpenAPI required-set does not fill far enough to pass the route's own checks.
BODY_EXTRA = {
    ("POST", "/api/fleet/keys"): lambda ids: {"role": "planner"},
    ("POST", "/api/fleet/attempts"): lambda ids: {"enrolment_code": ids["enrolment"]},
    ("POST", "/api/fleet/seat-launches"): lambda ids: {"enrolment_code": ids["enrolment"]},
    ("POST", "/api/fleet/observations"): lambda ids: {
        "kind": "cut_from", "item_id": ids["item"], "branch": "gb/reach",
        "base": "abcdef1"},
    ("POST", "/api/fleet/drain-notices"): lambda ids: {
        "outcome": "working", "prd": ids["prd"], "project_id": ids["project"]},
    ("POST", "/api/artifacts/inventory"): lambda ids: {
        "root": "/tmp/reach", "items": [], "project_id": ids["project"]},
    ("POST", "/api/learning/run"): lambda ids: {"project_id": ids["project"], "stage": "all"},
    ("POST", "/api/projects/{project_id}/rules/proposals"): lambda ids: {
        "kind": "guidance", "stage": "Merge", "label": "reach", "text": "reach"},
}


def _path_ids(ids):
    return {
        "project_id": ids["project"],
        "rec_id": str(ids["rec"]),
        "item_id": str(ids["item"]),
        # POST /api/prds/{prd_id}/final-check takes a key (GRPH-3475): aim it at the PRD.
        "prd_id": str(ids["prd"]),
        "request_id": str(ids["request"]),
        "rule_id": str(ids["rule"]),
        "proposal_id": str(ids["proposal"]),
        "run_id": str(ids["run"]),
        "org_id": str(ids["org"]),
    }


def _fill_url(path, ids):
    url = path
    values = _path_ids(ids)
    for part in [p[1:-1] for p in path.split("/") if p.startswith("{")]:
        url = url.replace("{" + part + "}", values.get(part, "1"))
    return url


def _request_bits(app, method, path, ids):
    schema = app.openapi()
    op = (schema.get("paths") or {}).get(path, {}).get(method.lower()) or {}
    params = {}
    for p in op.get("parameters") or []:
        if p.get("in") != "query":
            continue
        name = p["name"]
        if name == "project_id" or p.get("required"):
            params[name] = _field(schema, name, p.get("schema") or {}, ids, 0)
    if any(p.get("name") == "project_id" and p.get("in") == "query"
           for p in (op.get("parameters") or [])):
        params["project_id"] = ids["project"]
    body = None
    rb = op.get("requestBody")
    if rb:
        content = (rb.get("content") or {}).get("application/json") or {}
        body = _sample(schema, content.get("schema") or {}, ids)
        if not isinstance(body, dict):
            body = {}
    extra = BODY_EXTRA.get((method, path))
    if extra:
        body = {**(body or {}), **extra(ids)}
    return _fill_url(path, ids), params, body


def _detail(response) -> str:
    try:
        payload = response.json()
    except Exception:
        return (response.text or "")[:200]
    detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
    return str(detail)


def _is_prd_limit_refusal(response) -> bool:
    """The fleet routes refuse a key limited to one PRD an id outside that PRD, and a route
    that is not its drain's, before the route's own project check (GRPH-3422). The other
    project's rows are all outside its PRD, so for that key this is the reach refusal."""
    if response.status_code != 403:
        return False
    try:
        payload = response.json()
    except Exception:
        return False
    return isinstance(payload, dict) and payload.get("rule_id") == authz.PRD_KEY_RULE


def _is_reach_refusal(response) -> bool:
    if response.status_code not in (403, 404):
        return False
    if _is_prd_limit_refusal(response):
        return True
    text = _detail(response).lower()
    return any(marker in text for marker in REACH_MARKERS)


def _mint_key(client, auth, project_id, scopes, name):
    r = client.post("/api/api-keys", json={"name": name, "project_id": project_id,
                                           "scopes": scopes},
                    headers=auth)
    assert r.status_code == 201, r.text
    return r.json()


def _bind_wave_cut(key_id, seat_id, item_id, wave):
    """Make `_wave_cut_item` true so a missing write check on observations would store."""
    from app.db import SessionLocal
    from app.models import ApiKey, Enrolment

    db = SessionLocal()
    try:
        seat = db.get(Enrolment, seat_id)
        seat.item_id = item_id
        key = db.get(ApiKey, key_id)
        key.fleet_wave = wave
        db.commit()
    finally:
        db.close()


@pytest.fixture()
def two_projects(client, auth):
    a = client.post("/api/projects", json={"name": "Mine"}, headers=auth).json()["id"]
    # Named so its id is a canary no instance-wide answer carries by accident.
    b = client.post("/api/projects", json={"name": "Reach Theirs"},
                    headers=auth).json()["id"]
    return a, b


@pytest.fixture()
def theirs_ids(client, auth, two_projects):
    from app.db import SessionLocal
    from app.models import ArtifactRecommendation, Project

    _mine, theirs = two_projects
    item = client.post("/api/items", json={"title": "theirs", "project_id": theirs},
                       headers=auth)
    assert item.status_code == 201, item.text
    prd = client.post("/api/prds", json={"title": "P", "project_id": theirs,
                                         "body": "## Goal\n\nReach.\n"},
                      headers=auth)
    assert prd.status_code == 201, prd.text
    seats = client.post("/api/fleet/seats", json={"project_id": theirs, "roles": ["worker"]},
                        headers=auth)
    assert seats.status_code == 201, seats.text
    seat = seats.json()["seats"][0]
    db = SessionLocal()
    try:
        rec = ArtifactRecommendation(project_id=theirs, tier="rule", title="reach")
        db.add(rec)
        from app.models import Enrolment
        row = db.get(Enrolment, seat["id"])
        row.item_id = item.json()["id"]
        db.commit()
        db.refresh(rec)
        rec_id = rec.id
        org = db.get(Project, theirs).org_id or "none"
    finally:
        db.close()
    return {
        "project": theirs,
        "item": item.json()["id"],
        "prd": prd.json()["id"],
        "enrolment": seat["code"],
        "enrolment_id": seat["id"],
        "wave": seats.json()["wave"],
        "rec": rec_id,
        "org": org,
        "request": "1",
        "rule": "1",
        "proposal": "1",
        "run": "1",
    }


def _sweep(app, client, key, ids):
    """Call every key route of `app` about `ids` with `key`.

    Returns (leaks, missed, vacuous, unreachable): routes that answered, routes refused for
    a reason other than reach, routes that answered 422, and the `CANNOT_REACH` routes hit.
    """
    leaks, missed, vacuous, unreachable = [], [], [], set()
    for method, path in _key_routes(app):
        pair = (method, path)
        url, params, body = _request_bits(app, method, path, ids)
        r = client.request(method, url, params=params or None, json=body,
                           headers={"X-API-Key": key})
        if pair in NOT_PROJECT_BOUND:
            # It may answer, but not about the other project.
            named = [c for c in _canaries(ids) if c in r.text]
            if 200 <= r.status_code < 300 and named:
                leaks.append((method, path, r.status_code, f"names {named}"))
            continue
        if 200 <= r.status_code < 300:
            leaks.append((method, path, r.status_code, _detail(r)))
            continue
        if pair in CANNOT_REACH:
            unreachable.add(pair)
            continue
        if r.status_code == 422:
            vacuous.append((method, path, _detail(r)))
            continue
        if not _is_reach_refusal(r):
            missed.append((method, path, r.status_code, _detail(r)))
    return leaks, missed, vacuous, unreachable


@pytest.mark.parametrize("prd_limited", [False, True], ids=["read-only", "prd-limited"])
def test_key_for_another_project_is_refused_everywhere(
        client, auth, two_projects, theirs_ids, prd_limited):
    from app.main import app

    mine, theirs = two_projects
    if prd_limited:
        prd = client.post("/api/prds", headers=auth, json={
            "title": "Mine", "project_id": mine, "body": "## Goal\n\nReach.\n",
        })
        assert prd.status_code == 201, prd.text
        response = client.post("/api/api-keys", headers=auth, json={
            "name": "prd-other", "prd_id": prd.json()["id"], "scopes": ["read", "write"],
        })
        assert response.status_code == 201, response.text
        minted = response.json()
    else:
        minted = _mint_key(client, auth, mine, ["read"], "ro-other")
    key = minted["plaintext"]
    ids = dict(theirs_ids)
    ids["project"] = theirs
    leaks, missed, vacuous, seen_unreachable = _sweep(app, client, key, ids)
    kind_leaks, kind_missed, unlisted = _observation_answers(client, minted, ids)
    leaks += kind_leaks
    missed += kind_missed
    assert unlisted == [], (
        "POST /api/fleet/observations dispatches on a kind this inventory does not send; "
        f"add it to OBSERVATION_READS or OBSERVATION_EXTRA_WRITES: {unlisted}")
    listed = set(CANNOT_REACH)
    routes = set(_key_routes(app))
    stale = sorted(listed - routes)
    unused = sorted(listed - seen_unreachable)
    missing_bound = sorted(set(NOT_PROJECT_BOUND) - routes)
    assert leaks == [], f"key-authenticated routes that answered another project: {leaks}"
    assert vacuous == [], (
        "routes answered 422 before the reach check; give them a valid body or list "
        f"them in CANNOT_REACH: {vacuous}")
    assert missed == [], (
        "routes refused for a reason other than the reach check; list them in "
        f"CANNOT_REACH with why: {missed}")
    assert stale == [], f"CANNOT_REACH names routes that are gone: {stale}"
    assert unused == [], f"CANNOT_REACH routes were not hit: {unused}"
    assert missing_bound == [], f"NOT_PROJECT_BOUND names routes that are gone: {missing_bound}"


def test_read_only_key_on_own_project_cannot_write(client, auth, two_projects, theirs_ids,
                                                   monkeypatch):
    """Acceptance clause 1: no write scope means every storing route refuses."""
    from app.config import settings
    from app.main import app

    mine, _theirs = two_projects
    minted = _mint_key(client, auth, mine, ["read"], "ro-own")
    key = minted["plaintext"]
    ids = dict(theirs_ids)
    ids["project"] = mine
    # Fixtures above live in B. Recreate the ones write routes look up, in A.
    item = client.post("/api/items", json={"title": "mine", "project_id": mine},
                       headers=auth)
    assert item.status_code == 201, item.text
    ids["item"] = item.json()["id"]
    prd = client.post("/api/prds", json={"title": "P", "project_id": mine,
                                         "body": "## Goal\n\nReach.\n"},
                      headers=auth)
    assert prd.status_code == 201, prd.text
    ids["prd"] = prd.json()["id"]
    seats = client.post("/api/fleet/seats", json={"project_id": mine, "roles": ["worker"]},
                        headers=auth)
    assert seats.status_code == 201, seats.text
    ids["enrolment"] = seats.json()["seats"][0]["code"]
    ids["enrolment_id"] = seats.json()["seats"][0]["id"]
    ids["wave"] = seats.json()["wave"]
    from app.db import SessionLocal
    from app.models import ArtifactRecommendation
    db = SessionLocal()
    try:
        rec = ArtifactRecommendation(project_id=mine, tier="rule", title="own")
        db.add(rec)
        db.commit()
        db.refresh(rec)
        ids["rec"] = rec.id
    finally:
        db.close()
    leaks, vacuous, missed = [], [], []
    read_writes = []

    def record_write(conn, cursor, statement, parameters, context, executemany):
        if context.isinsert or context.isupdate or context.isdelete:
            table = context.compiled.statement.table.name
            # Authentication stamps last_used in its own session.
            if table == "api_keys" and context.isupdate and "last_used" in context.compiled_parameters[0]:
                return
            read_writes.append((method, path, table))

    for method, path in _key_routes(app):
        pair = (method, path)
        if pair in READ_POSTS:
            continue
        if pair == ("POST", "/api/api-keys/adopt/confirm"):
            # The documented successor key confirms its own adoption on authentication.
            continue
        url, params, body = _request_bits(app, method, path, ids)
        if method == "GET":
            event.listen(engine, "before_cursor_execute", record_write)
            try:
                r = client.get(url, params=params or None, headers={"X-API-Key": key})
            finally:
                event.remove(engine, "before_cursor_execute", record_write)
            # A refusal can leave an audit event.
            if r.status_code in (403, 404) and (method, path, "events") in read_writes:
                read_writes.remove((method, path, "events"))
            if path == "/api/platform/snapshot":
                assert r.status_code == 200, r.text
                assert r.json()["cells"] == []
            continue
        # Only the hosted jobs need this switch. Enabling it for the whole loop
        # would hide the self-hosted project from its own key at the org gate.
        with monkeypatch.context() as mode:
            if path.startswith("/api/harness/platform/"):
                mode.setattr(settings, "hosted_mode", True)
            r = client.request(method, url, params=params or None, json=body,
                               headers={"X-API-Key": key})
        if 200 <= r.status_code < 300:
            leaks.append((method, path, r.status_code, _detail(r)))
            continue
        if pair in CANNOT_REACH:
            continue
        if r.status_code == 422:
            vacuous.append((method, path, _detail(r)))
            continue
        if not _is_reach_refusal(r):
            missed.append((method, path, r.status_code, _detail(r)))
    # Every storing `kind` of the observations route, not only the one body above.
    kind_leaks, kind_missed, _unlisted = _observation_answers(client, minted, ids, reads=False)
    leaks += kind_leaks
    missed += kind_missed
    assert read_writes == [], f"read-only GET issued a write: {read_writes}"
    assert leaks == [], f"read-only key stored something on its own project: {leaks}"
    assert vacuous == [], f"own-project write routes answered 422: {vacuous}"
    assert missed == [], (
        "own-project write routes refused for a reason other than write scope: "
        f"{missed}")


def test_write_key_for_another_project_is_refused_on_writes(
        client, auth, two_projects, theirs_ids):
    """A write key made for A still cannot store on B: project reach, not write scope."""
    from app.main import app

    mine, theirs = two_projects
    minted = _mint_key(client, auth, mine, ["read", "write"], "rw-other")
    key = minted["plaintext"]
    ids = dict(theirs_ids)
    ids["project"] = theirs
    leaks, vacuous, missed = [], [], []
    for method, path in _key_routes(app):
        pair = (method, path)
        if method == "GET" or pair in NOT_PROJECT_BOUND or pair in READ_POSTS:
            continue
        if pair in CANNOT_REACH:
            continue
        url, params, body = _request_bits(app, method, path, ids)
        r = client.request(method, url, params=params or None, json=body,
                           headers={"X-API-Key": key})
        if 200 <= r.status_code < 300:
            leaks.append((method, path, r.status_code, _detail(r)))
            continue
        if r.status_code == 422:
            vacuous.append((method, path, _detail(r)))
            continue
        if not _is_reach_refusal(r):
            missed.append((method, path, r.status_code, _detail(r)))
    kind_leaks, kind_missed, _unlisted = _observation_answers(client, minted, ids)
    leaks += kind_leaks
    missed += kind_missed
    assert leaks == [], f"write key for A stored on B, or read it: {leaks}"
    assert vacuous == [], f"write-key cross-project writes answered 422: {vacuous}"
    assert missed == [], (
        "write-key cross-project writes refused for a reason other than reach: "
        f"{missed}")
