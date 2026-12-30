"""A PRD-limited key is an allowlist of tools and drain routes (GRPH-3422).

Every tool that writes is on the allowed list or the refused list; a new one on neither fails
here. Refusals sit next to a control showing the key's own PRD still works.
"""
from __future__ import annotations

import pytest

from app import mcp_server
from app.security import authz
from tests.test_api_key_prd_scope import (  # noqa: F401  (fixtures)
    _agent, _err, _item, _mcp, _mint, _ok, db, drain, mine, other_proj, owner_key, proj, theirs,
)


def test_every_writing_tool_is_allowed_or_refused():
    writes = {t["name"] for t in mcp_server.TOOLS} - set(mcp_server._READ_ONLY)
    both = authz.PRD_KEY_ALLOWED_WRITES & authz.PRD_KEY_REFUSED_WRITES
    assert not both, f"on both lists: {sorted(both)}"
    unlisted = writes - authz.PRD_KEY_ALLOWED_WRITES - authz.PRD_KEY_REFUSED_WRITES
    assert not unlisted, f"a writing tool on neither PRD-key list: {sorted(unlisted)}"


@pytest.mark.parametrize("tool", [
    "create_project", "create_prd", "create_line", "close_prd",
    "request_review", "post_comment",
])
def test_a_refused_tool_is_refused_by_name(client, drain, tool):
    err = _err(_mcp(client, drain["plaintext"], tool, {"name": "x", "title": "x"}))
    assert tool in err["message"]


def test_it_edits_only_its_own_prd(client, drain, mine, theirs):
    key = drain["plaintext"]
    assert "update_prd" in authz.PRD_KEY_ALLOWED_WRITES
    err = _err(_mcp(client, key, "update_prd", {"prd_id": theirs["id"], "title": "taken"}))
    assert "limited to PRD" in err["message"]
    res = _mcp(client, key, "update_prd", {"prd_id": mine["id"], "title": "renamed"})
    assert "limited to PRD" not in str(res)


def test_its_own_work_still_goes_through(client, drain, mine):
    key = drain["plaintext"]
    agent = _agent(client, key, "w")
    item = _item(client, key, "mine", ["a.py"], prd_id=mine["id"])
    assert item
    _ok(_mcp(client, key, "heartbeat", {"agent_id": agent}))


def _wait(client, key, title, prd_id):
    return _ok(_mcp(client, key, "create_item", {
        "title": title, "prd_id": prd_id, "issue": "the drain needs a choice",
        "question": "which store?", "options": ["redis", "postgres"],
    }))["id"]


def test_a_prd_key_cannot_answer_another_prds_wait(client, drain, mine, theirs, owner_key):
    """Clause 1 and clause 4: another PRD's wait is refused; its own wait still answers."""
    key = drain["plaintext"]
    agent = _agent(client, key, "w")
    outside = _wait(client, owner_key, "other PRD's wait", theirs["id"])
    inside = _wait(client, owner_key, "the drain's wait", mine["id"])
    source = {"kind": "session", "quote": "the user said redis"}

    err = _err(_mcp(client, key, "answer_wait", {
        "wait": outside, "answer": "redis", "agent_id": agent, "source": source}))
    assert err.get("rule_id") == authz.PRD_KEY_RULE, err
    assert "limited to PRD" in err["message"]
    assert outside in err["message"]

    out = _ok(_mcp(client, key, "answer_wait", {
        "wait": inside, "answer": "redis", "agent_id": agent, "source": source}))
    assert out["wait"] == inside


def test_a_prd_key_cannot_extract_lessons_from_another_prds_item(
        client, drain, mine, theirs, owner_key):
    outside = _item(client, owner_key, "other PRD's work", ["ops/deploy.sh"], prd_id=theirs["id"])
    inside = _item(client, owner_key, "the drain's work", ["svc/a.py"], prd_id=mine["id"])
    err = _err(_mcp(client, drain["plaintext"], "extract_lessons", {"id": outside}))
    assert err.get("rule_id") == authz.PRD_KEY_RULE, err
    assert "limited to PRD" in err["message"]
    res = _mcp(client, drain["plaintext"], "extract_lessons", {"id": inside})
    if res.get("isError"):
        assert res["structuredContent"]["error"].get("rule_id") != authz.PRD_KEY_RULE, res
    else:
        _ok(res)


def test_drain_routes_refuse_another_prd(client, auth, drain, mine, theirs):
    key = {"X-API-Key": drain["plaintext"]}
    agent = _agent(client, drain["plaintext"], "w")
    body = {"agent_id": agent, "host": "h", "scope": theirs["key"] if "key" in theirs
            else theirs["id"]}
    for path in ("/api/fleet/github-token", "/api/fleet/gitlab-token"):
        r = client.post(path, json=body, headers=key)
        assert r.status_code == 403, (path, r.text)
    r = client.post("/api/fleet/merger-lease", json={"agent_id": agent, "scope": theirs["id"]},
                    headers=key)
    assert r.status_code == 403, r.text
    r = client.post("/api/fleet/drain-host", json={"agent_id": agent, "host": "h"}, headers=key)
    assert r.status_code == 403, r.text
    # control: its own PRD is not refused by the PRD limit
    r = client.post("/api/fleet/merger-lease", json={"agent_id": agent, "scope": mine["id"]},
                    headers=key)
    assert r.status_code != 403, r.text
