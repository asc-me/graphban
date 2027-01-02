"""The fleet routes a PRD-limited key may call, walked from one table (GRPH-3422).

`authz.PRD_KEY_FLEET_ROUTES` lists every route of routers/fleet.py an API key can
authenticate, and classifies every field each takes. These tests read the app's routes the
way test_key_route_reach.py does, and the request models, so a new key route, or a new field
on a listed one, fails here until it is classified. Then they walk the table: a foreign id
in each listed field is refused and stores nothing, and the key's own request on every
listed route is still let through. With the table emptied, every key route refuses the
limited key, which is how a route that takes a key around the check fails here.
"""
from __future__ import annotations

import copy
import inspect
import types
import typing
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel
from sqlalchemy import select

from app.db import Base
from app.models import Delegation, Enrolment
from app.routers import fleet as fleet_router
from app.security import authz
from app.security.deps import get_agent_key, get_current_user, get_user_or_agent_key
from app.services import alerts as alerts_svc
from app.services import keys as keys_svc
from tests.test_api_key_prd_scope import (  # noqa: F401  (fixtures)
    _item, db, other_proj, proj,
)
from tests.test_key_route_reach import _key_routes
from tests.test_prd_key_allowlist import (  # noqa: F401  (fixtures)
    _person_seat, _stored_prd, two_drains,
)

TABLE = authz.PRD_KEY_FLEET_ROUTES
#: The fleet router's own key dependencies. Each resolves the key and then runs the one
#: check, `fleet_router._prd_key_gate`; a route of this router takes a key through one of
#: them and no other way.
GATED = {fleet_router._fleet_key, fleet_router._fleet_user_or_key, fleet_router._mint_caller}
#: The dependencies that let an API key in. A route with one of these, or with no session
#: check at all, is a key route.
KEY_DEPENDENCIES = {get_agent_key, get_user_or_agent_key} | GATED


def _routes():
    return [(method, route) for route in fleet_router.router.routes
            for method in sorted(route.methods - {"HEAD", "OPTIONS"})]


def _calls(dependant) -> set:
    found = set()
    for dep in dependant.dependencies:
        found.add(dep.call)
        found |= _calls(dep)
    return found


def _takes_a_key(route) -> bool:
    calls = _calls(route.dependant)
    return bool(calls & KEY_DEPENDENCIES) or get_current_user not in calls


def _app_key_routes() -> set:
    """The fleet router's routes among the app's key routes, as test_key_route_reach.py
    finds them: by reading what each handler and dependency calls, so a handler that
    resolves a key by hand is a key route too."""
    from app.main import app

    own = {(method, "/api" + route.path) for method, route in _routes()}
    return {(method, path.removeprefix("/api")) for method, path in _key_routes(app)
            if (method, path) in own}


def _fleet_key_routes() -> set:
    return _app_key_routes() | {(method, route.path) for method, route in _routes()
                                if _takes_a_key(route)}


def _outside_the_gate(dependant) -> set:
    """The key resolvers a route reaches without passing through a gated dependency."""
    found = set()
    for dep in dependant.dependencies:
        if dep.call in GATED:
            continue
        if dep.call in (get_agent_key, get_user_or_agent_key):
            found.add(dep.call.__name__)
        found |= _outside_the_gate(dep)
    return found


# ---- the table lists every key route, and classifies every field ------------------------------

def test_every_key_route_of_the_fleet_router_is_in_the_table():
    from_app = _app_key_routes()
    assert from_app, "the app's key-route inventory found no fleet route"
    key_routes = _fleet_key_routes()
    unlisted = key_routes - set(TABLE)
    assert not unlisted, (
        "a fleet route takes an API key and is not in authz.PRD_KEY_FLEET_ROUTES; list it "
        f"with every field classified: {sorted(unlisted)}")
    stale = set(TABLE) - key_routes
    assert not stale, f"listed, but not a key route of the fleet router: {sorted(stale)}"
    assert from_app == set(TABLE), (
        "the app's key-route inventory and the table disagree: "
        f"{sorted(from_app ^ set(TABLE))}")


def test_every_key_route_takes_its_key_through_the_gate():
    """The declared half: a key route's resolver sits under one of the gated dependencies.
    The half that is run is `test_with_no_table_every_key_route_refuses_a_prd_key`."""
    by_path = {(method, route.path): route for method, route in _routes()}
    for where in sorted(_fleet_key_routes()):
        route = by_path[where]
        assert _calls(route.dependant) & GATED, (
            f"{where} takes an API key and none of the fleet router's gated dependencies")
        loose = _outside_the_gate(route.dependant)
        assert not loose, (
            f"{where} reaches {sorted(loose)} without the PRD check; take the key with "
            "Depends(_fleet_key) or Depends(_fleet_user_or_key)")


def _leaves(annotation, prefix: str) -> list[str]:
    """The fields a request type carries, as table paths: `[]` for a list, `.` into a model.
    An untyped object or list (`dict`, `Any`) is one leaf: the table lists what is in it."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        found: list[str] = []
        for arg in typing.get_args(annotation):
            if arg is not type(None):
                found += [p for p in _leaves(arg, prefix) if p not in found]
        return found
    if origin in (list, set, tuple):
        args = typing.get_args(annotation)
        return _leaves(args[0] if args else typing.Any, prefix + "[]")
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
        found = []
        for name, info in annotation.model_fields.items():
            found += _leaves(info.annotation, f"{prefix}.{name}" if prefix else name)
        return found
    return [prefix]


def _request_fields(route) -> set[str]:
    """Every query, path and body field the route's handler takes, as `where:path`."""
    hints = typing.get_type_hints(route.endpoint)
    fields: set[str] = set()
    for name, param in inspect.signature(route.endpoint).parameters.items():
        if type(param.default).__name__ == "Depends":
            continue
        annotation = hints.get(name, typing.Any)
        if inspect.isclass(annotation) and annotation.__name__ == "Request":
            continue
        if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
            fields |= {f"body:{leaf}" for leaf in _leaves(annotation, "")}
        elif "{" + name + "}" in route.path:
            fields.add(f"path:{name}")
        elif typing.get_origin(annotation) is dict or annotation in (dict, list, typing.Any):
            fields.add("body:")  # an untyped body: nothing here can classify it
        else:
            fields.add(f"query:{name}")
    return fields


def _covered(name: str, entry: str) -> bool:
    """`entry` classifies `name`: the same field, or a plain name everything is under."""
    return name == entry or name.startswith((entry + ".", entry + "[]"))


def test_every_field_of_a_listed_route_is_classified():
    by_key = {(method, route.path): route for method, route in _routes()}
    problems: list[str] = []
    for where, listed in TABLE.items():
        route = by_key.get(where)
        if route is None:
            continue  # the test above names it
        fields = _request_fields(route)
        if listed.refused:
            continue  # refused whole: no field of it is read
        unknown_kinds = set(listed.ids.values()) - authz.PRD_KEY_ID_KINDS
        if unknown_kinds:
            problems.append(f"{where}: unknown kinds {sorted(unknown_kinds)}")
        both = [name for name in listed.ids if any(_covered(name, p) for p in listed.plain)]
        if both:
            problems.append(f"{where}: both an id and plain: {both}")
        for name in sorted(fields):
            # An untyped object is classified by the id paths listed inside it.
            inside = any(i.startswith((name + ".", name + "[]")) for i in listed.ids)
            if not (name in listed.ids or inside
                    or any(_covered(name, p) for p in listed.plain)):
                problems.append(
                    f"{where}: field {name!r} is not classified. Add it to `ids` with the "
                    "kind of record it names, or to `plain` when it names none")
        for name in sorted(set(listed.ids) | set(listed.plain)):
            if not any(_covered(name, f) or _covered(f, name) for f in fields):
                problems.append(f"{where}: {name!r} is listed but the route takes no such "
                                "field")
        for name in (*listed.needs, *listed.only):
            if name not in listed.ids and name not in listed.plain:
                problems.append(f"{where}: {name!r} in needs/only is not a listed field")
    assert not problems, "\n".join(problems)


def test_the_notices_a_prd_key_may_post_are_the_drains_own():
    """`cap`, `refused` and `watcher_*` are a watcher's; every other outcome the route takes
    is on the list, so a new one is refused to a PRD-limited key until it is put there."""
    only = TABLE[("POST", "/fleet/drain-notices")].only["body:outcome"]
    watcher = {fleet_router.CAP_OUTCOME, fleet_router.REFUSED_OUTCOME,
               *fleet_router.WATCHER_OUTCOMES}
    assert only == {*alerts_svc.DRAIN_OUTCOMES, fleet_router.CAPABILITY_OUTCOME,
                    fleet_router.RATE_LIMIT_OUTCOME}
    assert not only & watcher


# ---- the walk ---------------------------------------------------------------------------------

#: Tables a refused request may write: the refusal's own audit row, and the key's last use.
NOT_THE_WRITE = {"events", "api_keys"}


def _snapshot(db) -> dict[str, list[str]]:
    db.rollback()
    db.expire_all()
    return {table.name: sorted(repr(tuple(row)) for row in db.execute(select(table)).all())
            for table in Base.metadata.sorted_tables if table.name not in NOT_THE_WRITE}


def _changed(before: dict, after: dict) -> list[str]:
    return sorted(name for name in before if before[name] != after[name])


def _put(body: dict, path: str, value) -> dict:
    """`body` with `value` at a table path, as the only row of every list on the way."""
    body = copy.deepcopy(body)
    node = body
    parts = path.split(".")
    for index, part in enumerate(parts):
        many, name = part.endswith("[]"), part.removesuffix("[]")
        if index == len(parts) - 1:
            node[name] = [value] if many else value
        else:
            child: dict = {}
            node[name] = [child] if many else child
            node = child
    return body


def _world(client, auth, db, d, other_project) -> dict:
    """The key's own records, and for every kind of id the foreign ones to send."""
    proj = d["proj"]
    inside = _item(client, d["planner_key"], "inside", ["y.py"], prd_id=d["own"])
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    line = client.post(f"/api/projects/{proj}/line", json={"title": "Maintenance"},
                       headers=auth)
    assert line.status_code in (200, 201), line.text
    own_seat = _person_seat(client, auth, db, proj, prd_id=_stored_prd(db, d["own"]))
    launch_seat = _person_seat(client, auth, db, proj, prd_id=_stored_prd(db, d["own"]))
    their_seat = _person_seat(client, auth, db, proj, prd_id=_stored_prd(db, d["other"]))
    their_item_seat = _person_seat(client, auth, db, proj,
                                   item_id=keys_svc.resolve_item(db, outside))
    unscoped_seat = _person_seat(client, auth, db, proj)
    for did, item in (("dlg-own", inside), ("dlg-other", outside)):
        db.add(Delegation(id=did, project_id=proj, item_id=keys_svc.resolve_item(db, item),
                          delegated_by=d["planner"], lane="backend", requested_tier="cheap"))
    db.commit()
    return {
        "proj": proj, "inside": inside, "own_seat": own_seat, "launch_seat": launch_seat,
        "foreign": {
            "project": [other_project, "no-such-project"],
            "prd": [d["other"], "NOPE-P999"],
            "scope": [d["other"], line.json()["id"], "NOPE-P999"],
            "line": [line.json()["id"]],
            "drain": ["other", "no-such-drain"],
            "item": [outside, "NOPE-999999"],
            "seat_code": [their_seat[1], their_item_seat[1], unscoped_seat[1],
                          "WORKER-NOSUCH"],
            "seat_id": [their_seat[0], their_item_seat[0], unscoped_seat[0], "enr-nosuch"],
            "delegation": ["dlg-other", "dlg-nosuch"],
            "watcher": ["watch-stuck-"],
        },
    }


def _own_requests(d: dict, w: dict) -> dict:
    """One request per listed route, naming only the key's own PRD: `(json, params)`."""
    agent, proj, inside, own = d["agent"], d["proj"], w["inside"], d["own"]
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    host = {"agent_id": agent, "drain": "own", "host": "h"}
    return {
        ("POST", "/fleet/keys"): ({"project_id": proj, "role": "worker", "wave": "wave-9"}, None),
        ("POST", "/fleet/merger-lease"): ({"agent_id": agent, "drain": "own", "scope": own},
                                          None),
        ("POST", "/fleet/cluster-lease"): ({**host, "items": [inside], "scopes": [own]}, None),
        ("POST", "/fleet/drain-host"): ({
            **host, "scope": own, "scopes": [own],
            "keep": [{"item": inside, "branch": "b", "head": "a" * 40}],
            "reservation_waits": {"measured": True, "items": [{"item": inside, "seconds": 5}]},
        }, None),
        ("POST", "/fleet/github-token"): (host, None),
        ("POST", "/fleet/gitlab-token"): (host, None),
        ("POST", "/fleet/drain-cycle"): ({**host, "stalled": False}, None),
        ("GET", "/fleet/drain-cycles"): (None, {"project_id": proj}),
        ("GET", "/fleet/tier-map"): (None, {"project_id": proj}),
        ("POST", "/fleet/attempts"): ({"enrolment_id": w["own_seat"][0],
                                       "binary_version": "1.0"}, None),
        ("GET", "/fleet/spend-limits"): (None, {"project_id": proj}),
        ("GET", "/fleet/watcher-attempts"): (None, {"since": since, "wave_prefix": "watch-"}),
        ("GET", "/fleet/qwen-unreported"): (None, {"since": since}),
        ("POST", "/fleet/observations"): ({"item_id": inside, "kind": "base", "branch": "b",
                                           "base": "a" * 40}, None),
        ("POST", "/fleet/seat-launches"): ({"enrolment_code": w["launch_seat"][1],
                                            "model": "m", "host": "h"}, None),
        ("POST", "/fleet/drain-notices"): ({
            "prd": own, "drain": "own", "outcome": "working",
            "held": [{"item": inside, "detail": "busy"}],
            "open_items": [{"item": inside, "reason": "r"}]}, None),
        ("GET", "/fleet/watchers/paused"): (None, {"project_id": proj}),
        ("POST", "/fleet/watchers/report"): ({"watcher": "w", "event": "stuck", "every": 60},
                                             None),
        ("GET", "/fleet/drain-notices/latest"): (None, {"watcher": "w"}),
        ("POST", "/fleet/unstick"): ({"project_id": proj, "action": "state", "drain": "own",
                                      "reason": "idle"}, None),
        ("POST", "/fleet/model-inventory"): ({
            "project_id": proj, "machine": "m", "harness": "claude-code",
            "binary_version": "1", "models": ["x"], "asked_at": since}, None),
    }


#: What the key's own request answers on each route that is not a plain 200. The two token
#: routes have no installation to mint from here, an observation needs a wave that cut the
#: item, and a mint is held to the asking key's scopes (`keys.fleet_mint_within_asking_key`).
#: None of those answers is the PRD limit.
OWN_STATUS = {
    ("POST", "/fleet/keys"): {403},
    ("POST", "/fleet/github-token"): {422},
    ("POST", "/fleet/gitlab-token"): {422},
    ("POST", "/fleet/attempts"): {200, 202},
    ("POST", "/fleet/observations"): {403, 404},
}


def _send(client, hdr, where, json, params):
    method, path = where
    return client.request(method, "/api" + path, headers=hdr, json=json, params=params)


def _is_prd_refusal(reply, listed) -> bool:
    if reply.status_code == 403:
        body = reply.json()
        return body.get("rule_id") == authz.PRD_KEY_RULE and "limited to PRD" in reply.text
    if reply.status_code == 404:
        return reply.json().get("detail") in {
            "no such project", listed.not_found, listed.item_not_found}
    return False


def test_a_foreign_id_in_any_listed_field_is_refused_and_stores_nothing(
        client, auth, db, two_drains, other_proj):
    d = two_drains
    w = _world(client, auth, db, d, other_proj)
    own = _own_requests(d, w)
    assert set(own) == set(TABLE), (
        "a listed route has no request in this walk, or the walk names one that is not "
        f"listed: {sorted(set(own) ^ set(TABLE))}")
    hdr = d["limited_hdr"]
    before = _snapshot(db)
    sent = 0
    problems: list[str] = []
    for where, listed in TABLE.items():
        json, params = own[where]
        if listed.refused:
            reply = _send(client, hdr, where, json, params)
            if not _is_prd_refusal(reply, listed) or reply.status_code != 403:
                problems.append(f"{where}: a refused route answered {reply.status_code} "
                                f"{reply.text[:200]}")
            sent += 1
            continue
        for name, kind in listed.ids.items():
            place, _, path = name.partition(":")
            for value in w["foreign"][kind]:
                if place == "query":
                    reply = _send(client, hdr, where, json, {**(params or {}), path: value})
                else:
                    reply = _send(client, hdr, where, _put(json or {}, path, value), params)
                sent += 1
                if not _is_prd_refusal(reply, listed):
                    problems.append(
                        f"{where} {name}={value!r} ({kind}): not refused, answered "
                        f"{reply.status_code} {reply.text[:200]}")
                if kind in ("seat_code", "seat_id", "delegation") and listed.not_found:
                    if reply.status_code != 404:
                        problems.append(f"{where} {name}: a foreign {kind} answers 404 here, "
                                        f"got {reply.status_code}")
                elif kind == "item" and listed.item_not_found:
                    if reply.status_code != 404:
                        problems.append(f"{where} {name}: a foreign item answers 404 here, "
                                        f"got {reply.status_code}")
                elif kind != "project" and reply.status_code != 403:
                    problems.append(f"{where} {name}={value!r}: expected the 403 "
                                    f"{authz.PRD_KEY_RULE} refusal, got {reply.status_code}")
        if listed.needs:
            bare = {k: v for k, v in (json or {}).items()
                    if f"body:{k}" not in listed.needs}
            reply = _send(client, hdr, where, bare, params)
            sent += 1
            if not _is_prd_refusal(reply, listed):
                problems.append(f"{where}: naming none of {listed.needs} was not refused: "
                                f"{reply.status_code} {reply.text[:200]}")
        for name, allowed in listed.only.items():
            path = name.partition(":")[2]
            for value in ("cap", "refused", "watcher_started", "a-new-outcome"):
                assert value not in allowed
                reply = _send(client, hdr, where, _put(json or {}, path, value), params)
                sent += 1
                if not _is_prd_refusal(reply, listed):
                    problems.append(f"{where} {name}={value!r}: not refused: "
                                    f"{reply.status_code} {reply.text[:200]}")
    assert not problems, "\n".join(problems)
    assert sent > 60, f"the walk sent only {sent} requests: the table or the ids are empty"
    changed = _changed(before, _snapshot(db))
    assert not changed, f"a refused request wrote to: {changed}"

    # The key's own PRD still goes through on every route it may call.
    for where, listed in TABLE.items():
        if listed.refused:
            continue
        json, params = own[where]
        reply = _send(client, hdr, where, json, params)
        # An `item_not_found` route's 404 is also its own answer for an item no wave cut;
        # test_prd_key_observation_probe.py shows its own cut item is accepted.
        if not (listed.item_not_found and reply.status_code == 404):
            assert not _is_prd_refusal(reply, listed), (where, reply.text)
        assert reply.status_code in OWN_STATUS.get(where, {200}), (
            where, reply.status_code, reply.text[:300])
    # Its own requests are what wrote: the walk's snapshot can see a write.
    assert _changed(before, _snapshot(db))


def test_an_unlimited_key_is_not_narrowed_by_the_table(client, auth, db, two_drains, other_proj):
    """Control for the walk: the same foreign ids from an unlimited key of the project are not
    the PRD limit's to refuse, on a route of each kind."""
    d = two_drains
    w = _world(client, auth, db, d, other_proj)
    planner = d["planner_hdr"]
    outside = w["foreign"]["item"][0]
    notice = client.post("/api/fleet/drain-notices", headers=planner, json={
        "prd": d["other"], "drain": "other", "outcome": "working",
        "held": [{"item": outside, "detail": "busy"}]})
    assert notice.status_code == 200, notice.text
    lease = client.post("/api/fleet/cluster-lease", headers=planner, json={
        "agent_id": d["planner"], "drain": "other", "items": [outside], "host": "h"})
    assert lease.status_code == 200, lease.text
    launch = client.post("/api/fleet/seat-launches", headers=planner, json={
        "enrolment_code": w["foreign"]["seat_code"][0], "model": "m"})
    assert launch.status_code == 200, launch.text
    report = client.post("/api/fleet/watchers/report", headers=planner,
                         json={"watcher": "w", "event": "stuck", "every": 60})
    assert report.status_code == 200, report.text


def test_the_gate_reads_the_key_from_either_header(client, auth, db, two_drains, other_proj):
    d = two_drains
    w = _world(client, auth, db, d, other_proj)
    body = {"agent_id": d["agent"], "drain": "own", "host": "h",
            "items": [w["foreign"]["item"][0]]}
    before = _snapshot(db)
    for hdr in (d["limited_hdr"], {"Authorization": f"Bearer {d['limited']}"}):
        reply = client.post("/api/fleet/cluster-lease", json=body, headers=hdr)
        assert reply.status_code == 403 and "limited to PRD" in reply.text, reply.text
    assert not _changed(before, _snapshot(db))


def test_with_no_table_every_key_route_refuses_a_prd_key(client, db, two_drains, monkeypatch):
    """The check is in front of every key route, and a route it does not list is refused:
    with the table emptied, each one answers the limited key 403 by name and stores
    nothing, while an unlimited key of the project is not refused by it."""
    d = two_drains
    monkeypatch.setattr(authz, "PRD_KEY_FLEET_ROUTES", {})
    before = _snapshot(db)
    checked = 0
    for method, path in sorted(_fleet_key_routes()):
        assert "{" not in path, f"a path parameter this test does not fill: {path}"
        limited = client.request(method, "/api" + path, headers=d["limited_hdr"], json={})
        assert limited.status_code == 403, (method, path, limited.status_code, limited.text[:200])
        assert limited.json().get("rule_id") == authz.PRD_KEY_RULE, (method, path, limited.text)
        assert "is not a route that key may call" in limited.text, (method, path, limited.text)
        plain = client.request(method, "/api" + path, headers=d["planner_hdr"], json={})
        assert "limited to PRD" not in plain.text, (method, path, plain.text[:200])
        checked += 1
    assert checked == len(TABLE)
    assert not _changed(before, _snapshot(db))


def test_a_fleet_route_outside_the_table_takes_no_key(client, db, two_drains):
    """A route that is not listed is a person's: no API key authenticates there, limited to
    a PRD or not, so the table is the whole of a PRD-limited key's reach on this router."""
    d = two_drains
    listed = _fleet_key_routes()
    checked = 0
    for method, route in _routes():
        if (method, route.path) in listed:
            continue
        path = "/api" + route.path.replace("{seat_id}", "x").replace("{agent_id}", "x") \
            .replace("{drain}", "x")
        assert "{" not in path, f"a path parameter this test does not fill: {route.path}"
        for hdr in (d["planner_hdr"], d["limited_hdr"],
                    {"Authorization": f"Bearer {d['limited']}"}):
            reply = client.request(method, path, headers=hdr, json={})
            assert reply.status_code == 401, (method, path, reply.status_code, reply.text[:200])
        checked += 1
    assert checked, "every fleet route is in the table: nothing was checked"


def test_a_seat_code_is_never_echoed_in_a_refusal(client, auth, db, two_drains, other_proj):
    d = two_drains
    w = _world(client, auth, db, d, other_proj)
    code = w["foreign"]["seat_code"][0]
    reply = client.post("/api/fleet/observations", headers=d["limited_hdr"],
                        json={"kind": "seats", "seats": [code]})
    assert reply.status_code == 403 and "limited to PRD" in reply.text, reply.text
    assert code not in reply.text
    assert db.get(Enrolment, w["foreign"]["seat_id"][0]) is not None
