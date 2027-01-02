"""GRPH-3467: the spec reviewer runs on a seat limited to one spec and one review.

The key is an allowlist. Every writing tool is refused by `keys.spec_review_limited`; a new
writing tool that is neither allowed nor classified in `authz.SPEC_REVIEW_KEY_REFUSED_WRITES`
fails `test_every_writing_tool_is_classified`. The review is refused to a cheap-tier agent,
to the agent that wrote the spec, and to the agent that built an item the spec cites, and
stored as not independent when it shares a model with the author or that builder.
`record_spec_review` is refused to a key with no spec-review seat.

Sabotage (a): delete the `if key.spec_review_seat_id:` block in `mcp_server._call_tool`; the
refusal tests fail. Sabotage (b): drop the tier check in `spec_reviews._reviewer_standing`;
`test_a_cheap_tier_review_never_starts` fails. Sabotage (c): drop the builder check in
`_reviewer_standing`; `test_the_agent_that_built_cited_code_is_refused_its_review` fails.
Sabotage (d): drop the seat check in `tool_record_spec_review`;
`test_an_ordinary_worker_key_cannot_name_a_foreign_agent` fails.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select, update

from app.mcp_server import TOOLS, _READ_ONLY
from app.models import Agent, Document, Item, SpecReview
from app.security import authz

RULE = "keys.spec_review_limited"
BODY = "# Auth flow\n\n## Rules\n- only an admin can delete\n"


def _rpc(client, key, tool, args=None):
    return client.post(
        "/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key})


def _result(client, key, tool, args=None):
    r = _rpc(client, key, tool, args)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(client, key, tool, args=None):
    res = _result(client, key, tool, args)
    assert not res.get("isError"), res
    return res["structuredContent"]


def _err(client, key, tool, args=None):
    res = _result(client, key, tool, args)
    assert res.get("isError"), (tool, res)
    return res["structuredContent"]["error"]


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
    return client.post("/api/projects", json={"name": "Reviewed"}, headers=auth).json()["id"]


@pytest.fixture()
def boss(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "boss", "project_id": proj,
                       "scopes": ["read", "write", "gate"]}, headers=auth).json()["plaintext"]


@pytest.fixture()
def planner(client, boss):
    return _ok(client, boss, "register_agent",
               {"label": "planner", "role_hint": "planner"})["agent_id"]


@pytest.fixture()
def spec(client, auth, proj):
    res = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": proj, "slug": "auth-flow", "title": "Auth flow", "body": BODY})
    assert res.status_code == 200, res.text
    return "auth-flow"


def _bound(client, proj, boss, planner, spec):
    out = _ok(client, boss, "mint_enrolment",
              {"agent_id": planner, "role": "worker", "review_only": True})
    r = client.post("/api/fleet/keys", json={
        "project_id": proj, "role": "worker", "wave": "spec-1",
        "spec_review_seat": out["seat_id"], "spec_slug": spec},
        headers={"X-API-Key": boss})
    assert r.status_code == 201, r.text
    return {"key": r.json()["plaintext"], "code": out["enrolment_code"],
            "seat_id": out["seat_id"]}


def _register(client, bound, **caps):
    caps = {"vendor": "openai", "model": "gpt", "tier": "frontier", **caps}
    return _ok(client, bound["key"], "register_agent",
               {"label": "spec reviewer", "enrolment_code": bound["code"],
                "capabilities": caps})["agent_id"]


@pytest.fixture()
def bound(client, proj, boss, planner, spec):
    return _bound(client, proj, boss, planner, spec)


def _review(me, **over):
    return {"slug": "auth-flow", "commit": "abc123", "agent_id": me,
            "sound": ["deletes check the role"], "not_checked": ["rate limiting"], **over}


REFUSED = sorted({t for names in authz.SPEC_REVIEW_KEY_REFUSED_WRITES.values()
                  for t in names} & {t["name"] for t in TOOLS})


def _dummy_args(tool):
    """Every required argument, filled by its declared type, so the schema check passes and
    the seat's gate is what answers."""
    schema = next(t for t in TOOLS if t["name"] == tool)["inputSchema"]
    fill = {"string": "x", "array": [], "object": {}, "boolean": False, "integer": 1}
    out = {}
    for k in schema.get("required", []):
        prop = schema["properties"].get(k) or {}
        out[k] = prop["enum"][0] if prop.get("enum") else fill.get(prop.get("type"), "x")
    return out


@pytest.mark.parametrize("tool", REFUSED)
def test_every_classified_writing_tool_is_refused(client, bound, tool):
    err = _err(client, bound["key"], tool, _dummy_args(tool))
    assert err["code"] == "unauthorized" and err.get("rule_id") == RULE, (tool, err)


def test_every_writing_tool_is_classified():
    """Fails when a tool that writes is neither allowed to the seat nor classified as refused."""
    classified = {t for names in authz.SPEC_REVIEW_KEY_REFUSED_WRITES.values() for t in names}
    unclassified = sorted(
        t["name"] for t in TOOLS
        if t["name"] not in _READ_ONLY and t["name"] not in authz.SPEC_REVIEW_KEY_TOOLS
        and t["name"] not in classified)
    assert not unclassified, f"classify in SPEC_REVIEW_KEY_REFUSED_WRITES: {unclassified}"


def test_the_manifest_is_exactly_the_allowlist(client, bound):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers={"X-API-Key": bound["key"]})
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert names == set(authz.SPEC_REVIEW_KEY_TOOLS) & {t["name"] for t in TOOLS}


def test_a_frontier_reviewer_records_an_independent_review(client, bound, db):
    me = _register(client, bound)
    out = _ok(client, bound["key"], "record_spec_review", _review(me))
    assert out["independent"] is True
    row = db.scalars(select(SpecReview)).one()
    assert row.reviewer == me and row.model == "gpt" and row.independent is True


def test_a_review_of_another_spec_is_refused(client, bound):
    me = _register(client, bound)
    err = _err(client, bound["key"], "record_spec_review", _review(me, slug="other-spec"))
    assert err.get("rule_id") == RULE


@pytest.mark.parametrize("tier", ["cheap", ""])
def test_a_cheap_tier_review_never_starts(client, bound, db, tier):
    me = _register(client, bound, tier=tier)
    err = _err(client, bound["key"], "record_spec_review", _review(me))
    assert err.get("rule_id") == "spec_review.tier", err
    assert db.scalars(select(SpecReview)).all() == []


def test_the_agent_that_wrote_the_spec_is_refused_its_review(client, bound, db):
    me = _register(client, bound)
    db.execute(update(Document).where(Document.slug == "auth-flow").values(created_by=me))
    db.commit()
    err = _err(client, bound["key"], "record_spec_review", _review(me))
    assert err.get("rule_id") == "spec_review.not_the_author", err
    assert db.scalars(select(SpecReview)).all() == []


def test_a_reviewer_sharing_a_model_with_the_author_is_stored_not_independent(
        client, bound, boss, db):
    author = _ok(client, boss, "register_agent",
                 {"label": "author", "role_hint": "worker", "branch": "gb/x",
                  "capabilities": {"vendor": "openai", "model": "gpt", "tier": "frontier"}}
                 )["agent_id"]
    db.execute(update(Document).where(Document.slug == "auth-flow").values(created_by=author))
    db.commit()
    me = _register(client, bound)
    out = _ok(client, bound["key"], "record_spec_review", _review(me))
    assert out["independent"] is False
    assert db.scalars(select(SpecReview)).one().independent is False


def _item_cited_by_spec(client, auth, proj, db, built_by):
    item = client.post("/api/items", json={"title": "build auth", "project_id": proj},
                       headers=auth).json()
    body = BODY + f"\nBuilt as @item:{item['id']}\n"
    res = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": proj, "slug": "auth-flow", "title": "Auth flow", "body": body})
    assert res.status_code == 200, res.text
    db.execute(update(Item).where(Item.id == item["id"]).values(built_by=built_by))
    db.commit()
    return item


def test_the_agent_that_built_cited_code_is_refused_its_review(
        client, auth, proj, bound, db):
    me = _register(client, bound)
    _item_cited_by_spec(client, auth, proj, db, me)
    err = _err(client, bound["key"], "record_spec_review", _review(me))
    assert err.get("rule_id") == "spec_review.not_the_builder", err
    assert db.scalars(select(SpecReview)).all() == []


def test_a_reviewer_sharing_a_model_with_the_builder_is_stored_not_independent(
        client, auth, proj, bound, boss, db):
    builder = _ok(client, boss, "register_agent",
                  {"label": "builder", "role_hint": "worker", "branch": "gb/x",
                   "capabilities": {"vendor": "openai", "model": "gpt", "tier": "frontier"}}
                  )["agent_id"]
    _item_cited_by_spec(client, auth, proj, db, builder)
    me = _register(client, bound)
    out = _ok(client, bound["key"], "record_spec_review", _review(me))
    assert out["independent"] is False
    assert db.scalars(select(SpecReview)).one().independent is False


def test_a_reviewer_sharing_a_key_with_the_builder_is_stored_not_independent(
        client, auth, proj, bound, boss, db):
    builder = _ok(client, boss, "register_agent",
                  {"label": "builder", "role_hint": "worker", "branch": "gb/y",
                   "capabilities": {"vendor": "anthropic", "model": "sonnet",
                                    "tier": "frontier"}}
                  )["agent_id"]
    _item_cited_by_spec(client, auth, proj, db, builder)
    me = _register(client, bound)
    reviewer = db.get(Agent, me)
    db.execute(update(Agent).where(Agent.id == builder).values(
        api_key_id=reviewer.api_key_id))
    db.commit()
    out = _ok(client, bound["key"], "record_spec_review", _review(me))
    assert out["independent"] is False
    assert db.scalars(select(SpecReview)).one().independent is False


def test_an_ordinary_worker_key_cannot_name_a_foreign_agent(
        client, proj, boss, bound, db):
    frontier = _register(client, bound)
    r = client.post("/api/fleet/keys", json={
        "project_id": proj, "role": "worker", "wave": "build-1"},
        headers={"X-API-Key": boss})
    assert r.status_code == 201, r.text
    worker_key = r.json()["plaintext"]
    _ok(client, worker_key, "register_agent",
        {"label": "cheap builder",
         "capabilities": {"vendor": "anthropic", "model": "sonnet", "tier": "cheap"}})
    err = _err(client, worker_key, "record_spec_review", _review(frontier))
    assert err.get("rule_id") == "spec_review.seat_only", err
    assert db.scalars(select(SpecReview)).all() == []


def test_the_key_dies_with_its_seat(client, bound, boss, db):
    _register(client, bound)
    from app.models import Enrolment

    db.execute(update(Enrolment).where(Enrolment.id == bound["seat_id"]).values(
        revoked=True))
    db.commit()
    r = _rpc(client, bound["key"], "get_context")
    assert r.status_code in (401, 403)
