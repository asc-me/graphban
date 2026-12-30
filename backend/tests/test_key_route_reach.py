"""Key-authenticated REST routes apply the key's own scopes and project (GRPH-3415).

Every route that accepts an API key is called with a read-only key made for one project,
aimed at another project. Each call carries a body the route's schema accepts and path ids
that exist in the other project, so a 422 or a missing-row 404 cannot stand in for the
reach check. None may answer 2xx unless listed in `NOT_PROJECT_BOUND`, and a listed one
may not name anything of the other project. A route whose refusal happens before the
reach check is listed in `CANNOT_REACH` with the reason.
A new route that takes a key and forgets the check fails here until it is fixed or listed.

One body per route does not cover a route that picks what it does from a body field.
`POST /api/fleet/observations` is that route: every `kind` it dispatches on is sent
(`_observation_kinds`), the read among them (`seats`) included, and a new `kind` fails
here until it is sent too.
"""
from __future__ import annotations

import inspect
import re
from datetime import datetime, timezone

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import event

from app.db import engine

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
    ("PUT", "/api/projects/{project_id}/arbiter"):
        "project.arbiter_person_only refuses keys before looking up the project",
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


def _uses_key(dep) -> bool:
    # A wrapper can call get_agent_key itself instead of declaring Depends(get_agent_key).
    # Follow the header through the dependency tree so new wrappers need no registration.
    if any(field.alias.lower() == "x-api-key" for field in dep.header_params):
        return True
    # A handler or wrapper can also read the header directly from Request. Check
    # references to the resolvers in its body, including module-qualified calls.
    if inspect.isfunction(dep.call) and {"get_agent_key", "get_user_or_agent_key"}.intersection(
            dep.call.__code__.co_names):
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
        if path != "/api/mcp" and _uses_key(r.dependant):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                out.append((m, path))
    return out


def test_key_inventory_includes_wrapped_auth():
    from app.main import app

    assert {
        ("GET", "/api/projects/{project_id}/arbiter"),
        ("GET", "/api/projects/{project_id}/rulings/summary"),
        ("POST", "/api/fleet/keys"),
    } <= set(_key_routes(app))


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


def _is_reach_refusal(response) -> bool:
    if response.status_code not in (403, 404):
        return False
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
    leaks, missed, vacuous, stale = [], [], [], []
    seen_unreachable = set()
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
            seen_unreachable.add(pair)
            continue
        if r.status_code == 422:
            vacuous.append((method, path, _detail(r)))
            continue
        if not _is_reach_refusal(r):
            missed.append((method, path, r.status_code, _detail(r)))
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
