"""A key limited to one review seat and one item (GRPH-3087, P149 "Running code from outside").

A reviewer running beside outside code needs an API key, and neither the watcher's own key
(it can mint seats) nor a fleet wave key (it can create items and claim build work) may go
into that container. This key is bound to one review-only seat and the one item it reviews.

Refusal tests: each refusal sits next to a control showing the same key let in, so a gate
that refused everything could not pass.

Sabotage (a): delete the `if key.review_seat_id:` block at the top of `mcp_server._call_tool`.
`create_item`, `claim_next`, reading another item and signing another item off are then let
through, and the refusal tests fail.

Sabotage (b): delete the `review_seat_item` narrowing in `fleet.claim_review`. The key is then
handed the head of the queue, and `test_claim_review_hands_out_its_own_item_or_nothing` fails.

Sabotage (c): delete the seat check in `apikey.verify_api_key`. A revoked seat's key keeps
working, and `test_the_key_dies_with_its_seat` fails.
"""
from __future__ import annotations

import pytest

from app.models import ApiKey

_CUT_FROM = "0000111122223333444455556666777788889999"
_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
RULE = "keys.review_seat_limited"


def _rpc(client, key, tool, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    return r


def _ok(client, key, tool, args=None):
    r = _rpc(client, key, tool, args)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


def _refused(client, key, tool, args=None):
    r = _rpc(client, key, tool, args)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res.get("isError"), (tool, res)
    err = res["structuredContent"]["error"]
    assert err["code"] == "unauthorized", (tool, err)
    return err


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Outside code"},
                       headers=auth).json()["id"]


@pytest.fixture()
def watcher_key(client, auth, proj):
    """The watcher's own key: it mints the seat and the review-seat key, never goes inside."""
    return client.post("/api/api-keys", json={"name": "watcher", "project_id": proj,
                             "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def fleet(client, watcher_key, proj):
    planner = _ok(client, watcher_key, "register_agent",
                  {"label": "planner", "role_hint": "planner"})["agent_id"]
    worker = _ok(client, watcher_key, "register_agent",
                 {"label": "builder", "role_hint": "worker", "branch": "gb/test",
                  "capabilities": {"vendor": "anthropic"}})["agent_id"]
    return {"planner": planner, "worker": worker}


def _in_review(client, key, worker, title, *, prd_id=None):
    """An item built by `worker` and waiting in review."""
    args = {"title": title, "status": "next", "effort": 1, "agent_id": worker,
            "description": "Work.\n\n## Acceptance\n- it works\n"}
    if prd_id:
        args["prd_id"] = prd_id
    item = _ok(client, key, "create_item", args)["id"]
    _ok(client, key, "update_item",
        {"id": item, "agent_id": worker, "status": "in_progress"})
    _ok(client, key, "update_item",
        {"id": item, "agent_id": worker,
         "evidence": [{"kind": "note", "detail": f"gbfleet: branch cut from {_CUT_FROM} "
                                                 "(`gb/test`)"},
                      {"kind": "url", "url": f"https://github.com/o/r/pull/{title.__len__()}"}]})
    _ok(client, key, "update_item", {"id": item, "agent_id": worker, "status": "review"})
    return item


def _seat(client, key, planner, *, review_only=True):
    out = _ok(client, key, "mint_enrolment",
              {"agent_id": planner, "role": "worker", "review_only": review_only})
    return out["seat_id"], out["enrolment_code"]


def _mint(client, proj, *, seat_id, item, key=None, headers=None, role="worker"):
    hdrs = headers or {"X-API-Key": key}
    return client.post("/api/fleet/keys", json={
        "project_id": proj, "role": role, "wave": "outside-1",
        "review_seat": seat_id, "item": item}, headers=hdrs)


@pytest.fixture()
def bound(client, proj, watcher_key, fleet):
    """A review-seat key for item A, with item B ahead of it in the review queue."""
    ahead = _in_review(client, watcher_key, fleet["worker"], "ahead in the queue")
    mine = _in_review(client, watcher_key, fleet["worker"], "the one to review")
    seat_id, code = _seat(client, watcher_key, fleet["planner"])
    r = _mint(client, proj, seat_id=seat_id, item=mine, key=watcher_key)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["review_seat"] == seat_id
    return {"key": body["plaintext"], "key_id": body["id"], "seat_id": seat_id, "code": code,
            "mine": mine, "ahead": ahead}


def _register(client, bound):
    out = _ok(client, bound["key"], "register_agent",
              {"label": "outside reviewer", "enrolment_code": bound["code"],
               "capabilities": {"vendor": "openai"}})
    return out["agent_id"]


def test_the_key_registers_claims_its_review_and_signs_it_off(client, bound):
    me = _register(client, bound)
    got = _ok(client, bound["key"], "claim_review", {"agent_id": me})
    assert got["claimed"] is True, repr({k: got[k] for k in got if k not in ("item",)})
    assert got["item"]["id"] == bound["mine"]
    assert _ok(client, bound["key"], "get_item_details", {"id": bound["mine"]})["id"] \
        == bound["mine"]
    _ok(client, bound["key"], "heartbeat", {"agent_id": me, "status": "reviewing"})
    out = _ok(client, bound["key"], "sign_off", {
        "id": bound["mine"], "agent_id": me, "commit": _SHA,
        "evidence": [{"kind": "test", "detail": "it works"}]})
    assert out["status"] == "done"


def test_the_key_registers_on_no_other_seat_and_not_without_one(client, bound, watcher_key,
                                                                fleet):
    _other_id, other_code = _seat(client, watcher_key, fleet["planner"])
    err = _refused(client, bound["key"], "register_agent",
                   {"label": "x", "enrolment_code": other_code})
    assert err.get("rule_id") == RULE, err
    err = _refused(client, bound["key"], "register_agent", {"label": "x"})
    assert err.get("rule_id") == RULE, err
    # Control: its own seat registers.
    assert _register(client, bound)


def test_claim_review_hands_out_its_own_item_or_nothing(client, bound, watcher_key, fleet, db):
    me = _register(client, bound)
    got = _ok(client, bound["key"], "claim_review", {"agent_id": me})
    assert got["item"]["id"] == bound["mine"], "the item ahead in the queue was handed out"
    # Once its item leaves review the key authenticates no one, so it cannot be
    # handed the item still waiting ahead of it (GRPH-3503).
    _ok(client, bound["key"], "bounce", {"id": bound["mine"], "agent_id": me,
                                         "reason": "the test for it fails"})
    r = _rpc(client, bound["key"], "claim_review", {"agent_id": me})
    assert r.status_code == 401, r.text


def test_sign_off_and_bounce_on_another_item_are_refused(client, bound):
    me = _register(client, bound)
    err = _refused(client, bound["key"], "sign_off", {
        "id": bound["ahead"], "agent_id": me, "commit": _SHA,
        "evidence": [{"kind": "test", "detail": "it works"}]})
    assert err.get("rule_id") == RULE, err
    err = _refused(client, bound["key"], "bounce",
                   {"id": bound["ahead"], "agent_id": me, "reason": "no"})
    assert err.get("rule_id") == RULE, err


@pytest.mark.parametrize("tool,args", [
    ("create_item", {"title": "planted"}),
    ("update_item", {"status": "review"}),
    ("claim_next", {}),
    ("claim_cluster", {}),
    ("mint_enrolment", {"role": "worker", "review_only": True}),
])
def test_the_wider_tools_are_refused_by_name(client, bound, tool, args):
    me = _register(client, bound)
    args = {**args, "agent_id": me}
    if tool == "update_item":
        args["id"] = bound["mine"]
    err = _refused(client, bound["key"], tool, args)
    assert err.get("rule_id") == RULE, err
    assert tool in err["message"], err


def test_the_fleet_key_route_and_other_routes_refuse_the_key(client, bound, proj):
    r = _mint(client, proj, seat_id=bound["seat_id"], item=bound["mine"], key=bound["key"])
    assert r.status_code == 403, r.text
    assert "/api/fleet/keys" in r.text
    r = client.get(f"/api/items?project_id={proj}", headers={"X-API-Key": bound["key"]})
    assert r.status_code in (401, 403), r.text
    # Control: the start-up seat check `gbfleet up` posts answers, and only for its seat.
    r = client.post("/api/fleet/observations", json={
        "item_id": "", "kind": "seats", "seats": [bound["code"]]},
        headers={"X-API-Key": bound["key"]})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    r = client.post("/api/fleet/observations", json={
        "item_id": bound["mine"], "kind": "lease", "branch": "gb/x"},
        headers={"X-API-Key": bound["key"]})
    assert r.status_code == 403, r.text


def test_reading_another_item_is_refused(client, bound):
    me = _register(client, bound)
    err = _refused(client, bound["key"], "get_item_details",
                   {"id": bound["ahead"], "agent_id": me})
    assert err.get("rule_id") == RULE, err
    assert _ok(client, bound["key"], "get_item_details", {"id": bound["mine"]})


def test_the_roster_reads_only_its_own_seat(client, bound, fleet):
    me = _register(client, bound)
    status = _ok(client, bound["key"], "fleet_status", {})
    assert [a["id"] for a in status["agents"]] == [me]
    assert fleet["worker"] not in str(status)


def test_a_credential_that_did_not_mint_the_seat_cannot_bind_it(client, auth, proj, bound,
                                                                watcher_key, fleet):
    other = client.post("/api/api-keys", json={"name": "someone else", "project_id": proj,
                              "scopes": ["read", "write", "gate"]},
                        headers=auth).json()["plaintext"]
    seat_id, _code = _seat(client, watcher_key, fleet["planner"])
    r = _mint(client, proj, seat_id=seat_id, item=bound["mine"], key=other)
    assert r.status_code == 403, r.text
    # The person signed in did not issue it either: a planner agent minted it.
    r = _mint(client, proj, seat_id=seat_id, item=bound["mine"], headers=auth)
    assert r.status_code == 403, r.text
    # Control: the minting credential binds it.
    r = _mint(client, proj, seat_id=seat_id, item=bound["mine"], key=watcher_key)
    assert r.status_code == 201, r.text


def test_a_seat_that_is_not_review_only_cannot_be_bound(client, proj, bound, watcher_key,
                                                        fleet):
    seat_id, _code = _seat(client, watcher_key, fleet["planner"], review_only=False)
    r = _mint(client, proj, seat_id=seat_id, item=bound["mine"], key=watcher_key)
    assert r.status_code == 422, r.text
    assert "review-only" in r.text


def test_the_review_key_is_refused_after_the_review_ends(client, bound):
    me = _register(client, bound)
    _ok(client, bound["key"], "claim_review", {"agent_id": me})
    _ok(client, bound["key"], "sign_off", {
        "id": bound["mine"], "agent_id": me, "commit": _SHA,
        "evidence": [{"kind": "test", "detail": "it works"}]})
    r = _rpc(client, bound["key"], "get_item_details", {"id": bound["mine"]})
    assert r.status_code == 401, r.text


def test_the_review_key_is_refused_after_one_day(client, bound, db):
    from datetime import datetime, timedelta, timezone

    from app.models import ApiKey

    me = _register(client, bound)
    assert _ok(client, bound["key"], "get_item_details", {"id": bound["mine"], "agent_id": me})
    row = db.get(ApiKey, bound["key_id"])
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    r = _rpc(client, bound["key"], "get_item_details", {"id": bound["mine"]})
    assert r.status_code == 401, r.text


def test_the_key_dies_with_its_seat(client, bound, db):
    me = _register(client, bound)
    assert _ok(client, bound["key"], "get_item_details", {"id": bound["mine"], "agent_id": me})
    from app.models import Enrolment

    seat = db.get(Enrolment, bound["seat_id"])
    seat.revoked = True
    db.commit()
    r = _rpc(client, bound["key"], "get_item_details", {"id": bound["mine"]})
    assert r.status_code == 401, r.text


def test_keys_minted_before_this_change_are_unbound(client, watcher_key, fleet, proj, db):
    """An ordinary fleet key carries no binding and keeps its wider tools."""
    r = client.post("/api/fleet/keys", json={"project_id": proj, "role": "worker"},
                    headers={"X-API-Key": watcher_key})
    assert r.status_code == 201, r.text
    row = db.get(ApiKey, r.json()["id"])
    assert row.review_seat_id is None and row.review_item_id is None
    wave = r.json()["plaintext"]
    agent = _ok(client, wave, "register_agent", {"label": "w"})["agent_id"]
    assert _ok(client, wave, "create_item", {"title": "allowed", "agent_id": agent})["id"]


def test_get_context_names_only_what_gbfleet_up_needs(client, bound):
    """The key runs beside hostile code: no readable projects, links or maintenance line."""
    ctx = _ok(client, bound["key"], "get_context", {})
    assert set(ctx) == {"project_id", "project_name", "repo_url", "key_project_id",
                        "eligible_roles", "scopes", "gitops", "release_channel"}
    for absent in ("readable_projects", "writable_projects", "project_count",
                   "pending_prd_links", "maintenance_line"):
        assert absent not in ctx


def test_gbfleet_up_starts_a_child_on_the_key(client, bound):
    """The reads and the seat check `gbfleet up` makes before it starts a child, through the
    real gbfleet client, land on the three allowed routes and none of them stops the wave."""
    import sys
    from pathlib import Path

    import httpx

    src = Path(__file__).resolve().parents[2] / "fleet" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from gbfleet.client import Graphban
    from gbfleet.seat import Seat
    from gbfleet.supervisor import Wave, _read_allocation, gitops_base_branch, seats_unrecordable

    from app.security.deps import REVIEW_SEAT_KEY_ROUTES

    paths: list[str] = []

    class _Bridge(httpx.BaseTransport):
        def handle_request(self, request):
            paths.append(request.url.path)
            headers = {k: v for k, v in request.headers.items()
                       if k.lower() not in {"host", "content-length"}}
            sent = client.request(request.method, request.url.path, content=request.content,
                                  headers=headers)
            return httpx.Response(sent.status_code, content=sent.content, headers={
                "content-type": sent.headers.get("content-type", "application/json")})

    gb = Graphban(base_url="http://testserver", api_key=bound["key"], transport=_Bridge())
    wave = Wave()
    assert _read_allocation(gb, wave) is not None
    assert not wave.server_error and not wave.offline, wave.failures
    assert seats_unrecordable(gb, [Seat(code=bound["code"], server_url="http://testserver",
                                        api_key=bound["key"])]) == []
    gitops_base_branch(gb)
    gb.fleet_status()
    assert paths and set(paths) <= REVIEW_SEAT_KEY_ROUTES, paths


def test_a_read_write_key_cannot_mint_a_review_seat_key(client, auth, proj, fleet, watcher_key):
    """GRPH-3214: the review child signs off and so carries `gate`; a read/write asking key is
    refused by the mint-within rule, and docs/fleet.md says the watcher needs a gate key."""
    rw = client.post("/api/api-keys", json={"name": "rw", "project_id": proj,
                     "scopes": ["read", "write"]}, headers=auth).json()["plaintext"]
    item = _in_review(client, watcher_key, fleet["worker"], "needs review")
    seat_id, _code = _seat(client, watcher_key, fleet["planner"])
    # The control: the same mint with a gate-scoped asking key goes through.
    assert _mint(client, proj, seat_id=seat_id, item=item, key=watcher_key).status_code == 201
    planner = _ok(client, rw, "register_agent",
                  {"label": "rw planner", "role_hint": "planner"})["agent_id"]
    seat2, _c = _seat(client, rw, planner)
    r = _mint(client, proj, seat_id=seat2, item=item, key=rw)
    assert r.status_code == 403, r.text
    assert "gate scope" in r.text and "fleet_mint_within_asking_key" in r.text


def test_every_writing_tool_is_classified_for_a_review_seat_key():
    """A new writing tool on neither list fails here, so it cannot slip through unnamed."""
    from app.mcp_server import TOOLS, _READ_ONLY
    from app.security import authz

    writes = {t["name"] for t in TOOLS} - set(_READ_ONLY)
    both = authz.REVIEW_SEAT_KEY_ALLOWED_WRITES & authz.REVIEW_SEAT_KEY_REFUSED_WRITES
    assert not both, f"on both lists: {sorted(both)}"
    unlisted = writes - authz.REVIEW_SEAT_KEY_ALLOWED_WRITES - authz.REVIEW_SEAT_KEY_REFUSED_WRITES
    assert not unlisted, f"a writing tool on neither review-seat list: {sorted(unlisted)}"
    extra = (authz.REVIEW_SEAT_KEY_ALLOWED_WRITES | authz.REVIEW_SEAT_KEY_REFUSED_WRITES) - writes
    assert not extra, f"classified as a write but not a writing tool: {sorted(extra)}"


def test_the_review_key_reads_the_rules_the_code_graph_and_the_notes(client, bound):
    me = _register(client, bound)
    assert _ok(client, bound["key"], "get_rule_toggles", {"agent_id": me}) is not None
    assert "results" in _ok(client, bound["key"], "search_code",
                            {"query": "review", "top_k": 1, "agent_id": me})
    assert "results" in _ok(client, bound["key"], "search_memory",
                            {"query": "review", "top_k": 1, "agent_id": me})
    # Control: a writing tool outside the review is still refused.
    err = _refused(client, bound["key"], "update_item",
                   {"id": bound["mine"], "agent_id": me, "status": "review"})
    assert err.get("rule_id") == RULE, err


@pytest.mark.parametrize("tool", sorted([
    "create_item", "claim_next", "update_item", "describe_code", "add_memory",
]))
def test_a_classified_writing_tool_is_refused(client, bound, tool):
    me = _register(client, bound)
    args = {"agent_id": me, "title": "x", "id": bound["mine"], "query": "x",
            "text": "x", "scope": "global"}
    err = _refused(client, bound["key"], tool, args)
    assert err.get("rule_id") == RULE, err
    assert tool in err["message"], err


def test_a_build_and_its_review_hold_different_keys_and_each_is_refused_the_other_job(
        client, bound, watcher_key, fleet, proj):
    """GRPH-3503. The builder's key is refused `claim_review` and `sign_off`; the reviewer's
    key is refused every building tool."""
    minted = client.post("/api/fleet/keys", json={
        "project_id": proj, "role": "worker", "wave": "build-1",
        "label": "builder", "build_only": True}, headers={"X-API-Key": watcher_key})
    assert minted.status_code == 201, minted.text
    body = minted.json()
    assert body["build_only"] is True
    builder_key = body["plaintext"]
    assert builder_key != bound["key"] != watcher_key

    builder = _ok(client, builder_key, "register_agent",
                  {"label": "builder", "role_hint": "worker",
                   "capabilities": {"vendor": "anthropic"}})["agent_id"]
    item = _in_review(client, builder_key, builder, "built on a builder key")
    err = _refused(client, builder_key, "claim_review", {"agent_id": builder})
    assert err.get("rule_id") == "keys.build_only", err
    err = _refused(client, builder_key, "sign_off",
                   {"id": item, "agent_id": builder, "commit": _SHA})
    assert err.get("rule_id") == "keys.build_only", err
    err = _refused(client, builder_key, "bounce",
                   {"id": item, "agent_id": builder, "reason": "no"})
    assert err.get("rule_id") == "keys.build_only", err

    me = _register(client, bound)
    for tool, args in (("create_item", {"title": "planted"}), ("claim_next", {}),
                       ("claim_cluster", {}),
                       ("update_item", {"id": bound["mine"], "status": "review"})):
        err = _refused(client, bound["key"], tool, {**args, "agent_id": me})
        assert err.get("rule_id") == RULE, (tool, err)
