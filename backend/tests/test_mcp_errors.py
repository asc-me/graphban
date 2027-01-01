"""AL-47: the MCP dispatcher validates args and speaks a typed error taxonomy
with repair hints — the platform's core agent-facing UX (review finding F6)."""
import threading


def _key(client, auth):
    return client.post("/api/api-keys", json={"name": "e"}, headers=auth).json()["plaintext"]


def _call(client, key, tool, arguments):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": arguments}},
        headers={"X-API-Key": key},
    ).json()


def _err(client, key, tool, arguments):
    result = _call(client, key, tool, arguments)["result"]
    assert result.get("isError") is True, result
    return result["structuredContent"]["error"]


# ---- schema validation before dispatch ----

def test_missing_required_arg_is_validation_with_hint(client, auth):
    key = _key(client, auth)
    err = _err(client, key, "create_item", {})  # title is required
    assert err["code"] == "validation"
    assert "title" in err["message"]
    assert "required" in err["hint"]  # names the required set


def test_bad_enum_lists_allowed_values(client, auth):
    key = _key(client, auth)
    err = _err(client, key, "create_item", {"title": "x", "status": "shipped"})
    assert err["code"] == "validation"
    assert "backlog" in err["hint"] and "done" in err["hint"]


def test_wrong_type_is_validation(client, auth):
    key = _key(client, auth)
    err = _err(client, key, "create_item", {"title": "x", "effort": "lots"})
    assert err["code"] == "validation"
    assert "integer" in err["message"]


# ---- taxonomy ----

def test_not_found_carries_repair_hint(client, auth):
    key = _key(client, auth)
    err = _err(client, key, "update_item", {"id": "AL-9999", "status": "done"})
    assert err["code"] == "not_found"
    assert "search_items" in err["hint"]


def test_lease_conflict_is_conflict(client, auth):
    key = _key(client, auth)
    # AL-12 exists but this agent holds no lease on it.
    err = _err(client, key, "heartbeat", {"id": "AL-12"})
    assert err["code"] == "conflict"


def test_unknown_tool_is_validation(client, auth):
    key = _key(client, auth)
    err = _err(client, key, "teleport", {})
    assert err["code"] == "validation"
    assert "tools/list" in err["hint"]


# ---- body parsing no longer escapes the envelope ----

def test_malformed_body_is_parse_error_not_500(client, auth):
    key = _key(client, auth)
    r = client.post("/api/mcp", content=b"{not json", headers={"X-API-Key": key})
    assert r.status_code == 200
    assert r.json()["error"]["code"] == -32700


# ---- idempotency scoping ----

def test_idempotency_key_reuse_across_tools_conflicts(client, auth):
    key = _key(client, auth)
    _call(client, key, "create_item", {"title": "first", "idempotency_key": "tok-1"})
    # Same token, different tool → conflict, not a silent wrong-resource return.
    err = _err(client, key, "add_memory", {"text": "note", "idempotency_key": "tok-1"})
    assert err["code"] == "conflict"
    assert "create_item" in err["message"]


def test_idempotency_same_tool_returns_original(client, auth):
    key = _key(client, auth)
    a = _call(client, key, "create_item", {"title": "once", "idempotency_key": "tok-2"})["result"]
    b = _call(client, key, "create_item", {"title": "once", "idempotency_key": "tok-2"})["result"]
    assert a["structuredContent"]["id"] == b["structuredContent"]["id"]


_FIX_BODY = "Closes the gap.\n\n## Acceptance\n- a retry returns the first item\n"
_GAP_TOUCH = ["backend/app/idem_gap_sentinel.py"]


def _project_key(client, auth, name):
    proj = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    made = client.post(
        "/api/api-keys",
        json={"name": name, "project_id": proj, "scopes": ["read", "write"]},
        headers=auth,
    ).json()
    return proj, made["id"], made["plaintext"]


def test_retry_during_link_inference_returns_the_first_item(client, auth, monkeypatch):
    """A retry that arrives while post-commit link inference is still running gets the
    first item, not a duplicate refusal and not a second row (GRPH-2788).

    The hold rolls back the read transaction `refresh` left open. Otherwise SQLite keeps
    that lock until the first call finishes, and the retry cannot run during the window
    the bug lives in. Rollback does not publish a key that was only staged: the key has
    to already be committed, in the same transaction as the item.
    """
    from app.db import SessionLocal
    from app.mcp_server import _call_tool
    from app.models import ApiKey, IdempotencyKey, Item
    from app.services import clustering

    proj, key_id, _plaintext = _project_key(client, auth, "IdemGap")
    line = _call(client, _plaintext, "create_line", {"project_id": proj})["result"]
    assert not line.get("isError"), line
    args = {
        "title": "gap retry",
        "kind": "fix",
        "description": _FIX_BODY,
        "line_id": line["structuredContent"]["id"],
        "touchpoints": list(_GAP_TOUCH),
        "idempotency_key": "gap-key",
        "project_id": proj,
    }
    entered = threading.Event()
    release = threading.Event()
    real = clustering.sync_code_links

    def hold(db, item, project_id=None, **kw):
        db.rollback()
        entered.set()
        assert release.wait(5), "link step was not released"
        return real(db, item, project_id, **kw)

    monkeypatch.setattr(clustering, "sync_code_links", hold)
    results: dict = {}

    def run(slot):
        db = SessionLocal()
        try:
            call_args = {**args, "touchpoints": list(args["touchpoints"])}
            results[slot] = _call_tool(
                db, "create_item", call_args, db.get(ApiKey, key_id), scope_out={})
        except Exception as exc:  # the assertion below names it
            results[slot] = exc
        finally:
            db.close()

    first = threading.Thread(target=run, args=("first",))
    second = threading.Thread(target=run, args=("second",))
    first.start()
    try:
        assert entered.wait(5), f"link step never started: {results.get('first')!r}"
        with SessionLocal() as db:
            stored = db.get(IdempotencyKey, "gap-key")
            assert stored is not None and stored.tool == "create_item"
            assert db.get(Item, stored.resource_id) is not None
        second.start()
        second.join(5)
        assert not second.is_alive(), "retry blocked for the whole link step"
        assert not isinstance(results["second"], Exception), results["second"]
        assert "possible duplicate" not in str(results["second"])
        with SessionLocal() as db:
            assert results["second"]["id"] == db.get(Item, db.get(IdempotencyKey, "gap-key").resource_id).key
            made = [it for it in db.query(Item).filter(Item.project_id == proj, Item.title == "gap retry")]
        assert len(made) == 1
    finally:
        release.set()
        if second.ident is not None:
            second.join(5)
        first.join(5)
    assert not isinstance(results["first"], Exception), results["first"]
    assert results["first"]["id"] == results["second"]["id"]


def test_decision_wait_commits_the_idempotency_key_with_the_item(client, auth, monkeypatch):
    """The wait stays uncommitted until attach_to_claim, and that commit carries the key.

    Remembering the key after attach_to_claim leaves the item visible with no key.
    """
    from app.db import SessionLocal
    from app.models import IdempotencyKey, Item
    from app.services import waits as waits_svc

    _proj, _key_id, plaintext = _project_key(client, auth, "IdemWait")
    seen: dict = {}
    real = waits_svc.attach_to_claim

    def spy(db, wait, agent_id):
        other = SessionLocal()
        try:
            seen["before_item"] = other.get(Item, wait.id) is not None
            seen["before_key"] = other.get(IdempotencyKey, "wait-key") is not None
        finally:
            other.close()
        out = real(db, wait, agent_id)
        other = SessionLocal()
        try:
            item = other.get(Item, wait.id)
            key = other.get(IdempotencyKey, "wait-key")
            seen["after_item"] = item.id if item is not None else None
            seen["after_key"] = key.resource_id if key is not None else None
        finally:
            other.close()
        return out

    monkeypatch.setattr(waits_svc, "attach_to_claim", spy)
    first = _call(client, plaintext, "create_item", {
        "title": "ask", "issue": "an issue", "question": "ship it?", "idempotency_key": "wait-key",
        "project_id": _proj,
    })["result"]
    assert not first.get("isError"), first
    assert seen["before_item"] is False and seen["before_key"] is False
    assert seen["after_item"] is not None
    assert seen["after_key"] == seen["after_item"]
    again = _call(client, plaintext, "create_item", {
        "title": "ask again", "issue": "an issue", "question": "ship it?", "idempotency_key": "wait-key",
        "project_id": _proj,
    })["result"]
    assert not again.get("isError"), again
    assert again["structuredContent"]["id"] == first["structuredContent"]["id"]


# ---- stable shapes / receipts ----

def test_suggest_next_wraps_item(client, auth):
    key = _key(client, auth)
    res = _call(client, key, "suggest_next", {})["result"]["structuredContent"]
    assert "item" in res  # never a bare null


def test_describe_code_echoes_paths(client, auth):
    key = _key(client, auth)
    res = _call(client, key, "describe_code", {
        "nodes": [{"path": "backend/app/x.py", "kind": "file", "summary": "x"}],
    })["result"]["structuredContent"]
    assert res["upserted_paths"] == ["backend/app/x.py"]
    assert res["stale_paths"] == []


# ---- metering only on success (dashboard not inflated by errors) ----

def test_failed_calls_do_not_meter(client, auth):
    before = {t["name"]: t["calls"] for t in client.get("/api/mcp/tools", headers=auth).json()["tools"]}
    key = _key(client, auth)
    _err(client, key, "update_item", {"id": "AL-9999"})  # not_found
    after = {t["name"]: t["calls"] for t in client.get("/api/mcp/tools", headers=auth).json()["tools"]}
    assert after.get("update_item", 0) == before.get("update_item", 0)


# ---- a dropped filter must not read as the whole set (GRPH-1799) ----

# The reads that refuse an unknown argument. Duplicated here on purpose: the test
# names them, so deleting one from `_FILTER_READS` fails this assertion rather than
# shrinking the set the other test walks.
_FILTERS = {
    "get_context", "list_projects", "setup_project", "search_items", "search_memory",
    "get_lessons", "get_backlog", "suggest_next", "generate_digest", "prd_coverage",
    "unscoped_fixes", "get_rule_toggles", "list_entitlements", "propose_allocation",
    "collision_clusters",
    "fleet_status", "get_code_map", "graph_query", "search_code", "scan_status",
    "scans_due", "prd_acceptance", "learning_loop", "search_docs", "list_threads",
    "tier_savings", "get_flow", "list_project_links",
}
# One subject, named by id (get_document also by slug stack). A dropped extra cannot widen a page.
_IDENTITY = {
    "get_item_details", "get_prd", "grill_prd", "related_work",
    "code_neighbors", "get_document", "get_design_set", "get_contract",
}
# Writes. An unknown field is not a filter of a page. Named so a new tool cannot
# land here by being forgotten.
_WRITES = {
    "add_memory", "answer_grill", "answer_wait", "assign_role", "bench", "bounce",
    "claim_cluster", "claim_next", "claim_review", "close_prd", "compile_prompts",
    "confirm_tier", "create_item", "create_line", "create_prd", "create_project",
    "create_project_link", "remove_project_link", "put_contract",
    "decompose_prd", "delegate", "describe_code", "extract_lessons", "file_finding",
    "heartbeat", "link_code", "link_items", "mint_enrolment", "next_cluster",
    "open_design", "propose_rule", "publish_memory", "put_canvas", "put_document",
    "put_preamble", "put_set_constraints", "record_scan", "register_agent",
    "reject_memory", "release_item", "report_entitlement_event", "report_graphban_issue",
    "report_utilization", "request_rebaseline", "resolve_finding", "retire_wave",
    "review_recommendation", "set_entitlement", "sign_off", "submit_verdict",
    "unlink_code", "unlink_items", "update_item", "update_prd",
    "request_review", "recommend_ruling", "record_spec_review",
    "request_prd_link", "decide_prd_link", "post_comment", "file_suggested_item",
    # GRPH-2394: unknown `settings` keys are refused in the service, by name.
    "add_to_drain", "remove_from_drain",
}


def test_every_tool_is_a_filter_read_or_a_named_exemption():
    """A new tool is one or the other. Landing in neither is how a filter gets dropped."""
    from app.mcp_server import TOOLS, _FILTER_READS

    assert _FILTER_READS == _FILTERS
    names = {t["name"] for t in TOOLS}
    assert names == _FILTER_READS | _IDENTITY | _WRITES


def test_a_filter_read_refuses_an_unknown_argument_and_an_identity_read_does_not():
    """Sabotage the branch, not the set: `search_items` and `get_backlog` both go
    through it, and `get_item_details` must not."""
    import pytest

    from app import errors
    from app.mcp_server import _validate_args

    for name in ("get_backlog", "search_items"):
        with pytest.raises(errors.Validation, match="not_a_filter"):
            _validate_args(name, {"not_a_filter": "x", "agent_id": "GRPH-A1"})
    # The caller, and a fleet-only filter, are known even when the base schema omits them.
    _validate_args("get_backlog", {"agent_id": "GRPH-A1"})
    _validate_args("collision_clusters", {"holds": True, "prd_id": "GRPH-P1"})
    _validate_args("search_items", {"prd_id": "GRPH-P1", "status": "done"})
    _validate_args("fleet_status", {"view": "lean"})
    _validate_args("get_item_details", {"id": "GRPH-1", "line_id": "GRPH-L1"})


def test_get_backlog_line_id_returns_only_that_line(client, auth):
    """Drop the `line_id` comparison in `prioritized` and the off-line item comes back."""
    from app.db import SessionLocal
    from app.services import items as items_svc
    from app.services import lines as lines_svc

    proj = client.post("/api/projects", json={"name": "BacklogLine"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "bl", "project_id": proj},
                      headers=auth).json()["plaintext"]
    with SessionLocal() as db:
        line = lines_svc.create_line(db, proj)
        on = items_svc.create_item(db, title="on the line", project_id=proj, status="next",
                                   kind="fix", line_id=line.id)
        off = items_svc.create_item(db, title="not on the line", project_id=proj, status="next",
                                    kind="feature")
        line_key, on_key, off_key = line.key, on.key, off.key

    page = _call(client, key, "get_backlog", {"line_id": line_key})["result"]["structuredContent"]
    ids = [row["id"] for row in page["results"]]
    assert ids == [on_key]
    assert off_key not in ids
    assert page["total"] == 1

    whole = _call(client, key, "get_backlog", {})["result"]["structuredContent"]
    whole_ids = [row["id"] for row in whole["results"]]
    assert on_key in whole_ids and off_key in whole_ids
    assert whole["total"] == 2


def test_get_backlog_unknown_argument_is_named(client, auth):
    key = _key(client, auth)
    err = _err(client, key, "get_backlog", {"not_a_filter": "x"})
    assert err["code"] == "validation"
    assert "not_a_filter" in err["message"]
    # Naming the caller is not a filter. The call still returns a page.
    res = _call(client, key, "get_backlog", {"agent_id": "not-a-real-agent"})
    assert res["result"].get("isError") is not True
    assert "total" in res["result"]["structuredContent"]


def test_a_blank_or_unknown_line_id_is_not_the_whole_backlog(client, auth):
    key = _key(client, auth)
    blank = _err(client, key, "get_backlog", {"line_id": "  "})
    assert blank["code"] == "validation" and "line_id" in blank["message"]

    proj = client.post("/api/projects", json={"name": "NoLine"}, headers=auth).json()["id"]
    scoped = client.post("/api/api-keys", json={"name": "nl", "project_id": proj},
                         headers=auth).json()["plaintext"]
    missing = _err(client, scoped, "get_backlog", {"line_id": "NOPE-L1"})
    assert missing["code"] == "validation"
    assert "NOPE-L1" in missing["message"]
    assert "results" not in missing


# ---- a delegation verb on an unregistered connection names the exact call (GRPH-1039) ----

def _non_default_project_with_an_item(client, auth, name="zzz NonDefault"):
    """A project that is NOT the key's default, plus one item in it.

    `_key` mints a project-less key, so the dispatcher picks the default by project NAME
    (`authz._member_project_ids` orders by it, and calls that "deterministic default-project
    resolution"). The seeded projects are "Core Platform", "Infra" and "Web App", so a name
    sorting after all three is never the default — which is what makes the "not the default"
    assertion below able to fail. Callers assert that precondition anyway.
    """
    from app.db import SessionLocal
    from app.services import items as items_svc

    proj = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    with SessionLocal() as db:
        item = items_svc.create_item(db, title="delegate me", project_id=proj, status="next")
        return proj, item.key


def _default_project(client, key):
    """The project this key resolves to when the call names none — the server's own answer,
    so the test never re-derives the ordering it is asserting against."""
    return _call(client, key, "get_context", {})["result"]["structuredContent"]["project_id"]


def test_delegate_on_an_unregistered_connection_names_the_call_and_the_items_project(
        client, auth):
    """The reported trap. A fresh session's connection is not an agent, and the old one-line
    refusal named neither the call to make nor the project to make it in — so it read as
    "delegation isn't enabled", and a blind retry registered in the key's DEFAULT project,
    which on a multi-project key is not where the item lives."""
    proj, item_key = _non_default_project_with_an_item(client, auth)
    key = _key(client, auth)
    default = _default_project(client, key)
    assert default != proj, "the item's project IS the default; the test cannot tell them apart"

    err = _err(client, key, "delegate", {"id": item_key, "lane": "backend", "tier": "cheap"})
    assert err["code"] == "validation"
    assert "register_agent" in err["message"]
    assert 'role_hint="planner"' in err["message"]
    assert proj in err["message"]
    # The exact call, quotable as written — not three facts the caller has to assemble.
    assert f'register_agent(role_hint="planner", project_id="{proj}")' in err["message"]
    # Naming the default instead would send the retry somewhere the item is not readable.
    assert f'project_id="{default}"' not in err["message"]


def test_mint_enrolment_for_an_unregistered_agent_names_the_target_project(client, auth):
    """Same shape as `delegate`, and a real hole rather than only an opaque message:
    `mint_enrolment_as` records `minted_by` without resolving it, so an id naming no agent
    used to mint a live seat attributed to nothing."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Enrolment

    proj, _item_key = _non_default_project_with_an_item(client, auth)
    key = _key(client, auth)
    default = _default_project(client, key)
    assert default != proj, "the target project IS the default; the test cannot tell them apart"

    err = _err(client, key, "mint_enrolment",
               {"agent_id": "no-such-agent", "role": "worker", "project_id": proj})
    assert err["code"] == "validation"
    assert "register_agent" in err["message"]
    assert 'role_hint="planner"' in err["message"]
    assert proj in err["message"]
    assert f'project_id="{default}"' not in err["message"]

    # A refusal that still minted would be the old behaviour wearing a better message.
    with SessionLocal() as db:
        assert db.scalars(select(Enrolment)).all() == []


def test_mint_enrolment_for_a_bound_seat_names_the_items_project(client, auth):
    """The bound path already refused, but named no project — and its target is the ITEM's,
    which is the one a planner minting for a wave actually needs."""
    proj, item_key = _non_default_project_with_an_item(client, auth)
    key = _key(client, auth)
    assert _default_project(client, key) != proj

    err = _err(client, key, "mint_enrolment",
               {"agent_id": "no-such-agent", "role": "worker",
                "item": item_key, "bound_only": True})
    assert err["code"] == "validation"
    assert "register_agent" in err["message"]
    assert 'role_hint="planner"' in err["message"]
    assert proj in err["message"]


def test_delegate_still_works_once_the_connection_has_registered(client, auth):
    """The control. Without it the three tests above could pass on a refusal that fires for
    every caller, registered or not — which would be a worse trap than the one being fixed."""
    proj, item_key = _non_default_project_with_an_item(client, auth)
    key = _key(client, auth)

    me = _call(client, key, "register_agent",
               {"role_hint": "planner", "project_id": proj})["result"]["structuredContent"]
    assert me.get("agent_id"), me

    res = _call(client, key, "delegate",
                {"id": item_key, "lane": "backend", "tier": "cheap",
                 "agent_id": me["agent_id"]})["result"]
    assert res.get("isError") is not True, res
    assert res["structuredContent"]["brief"]


# ---- a cross-project filing and its reads agree (GRPH-2896) ----

def test_a_fix_filed_back_across_a_link_is_readable_and_its_duplicates_described(client, auth):
    """A key scoped to B files a fix on A through the link A→B. The filing is allowed,
    so the read of what it filed must be too, and a duplicate it is told to distinguish
    must be described in the refusal. A read of another A item is refused without
    claiming no link exists (sabotage: drop the reverse branch in `missing_link_hint`,
    or `describe=` in `create_item`, and this fails)."""
    from tests.test_project_link_reach import _back, _fix, _ok, world

    w = world(client, auth, source="Dup Back Source", target="Dup Back Target")
    key, _key_id, agent, line_id = _back(client, auth, w)
    touch = "backend/app/security/authz.py"
    theirs = _ok(client, w.worker_key, "create_item", {
        "agent_id": w.worker, **_fix("Already on the linker's line", touch),
    })
    assert theirs["line_id"] == line_id

    refused = _err(client, key, "create_item", {
        "project_id": w.source, "agent_id": agent, **_fix("Same files", touch),
    })
    assert "possible duplicate" in refused["message"], refused
    assert theirs["id"] in refused["message"]
    assert "Already on the linker's line" in refused["message"]
    assert touch in refused["message"]

    # The read of the named duplicate is refused under the reverse reach, and the
    # refusal names the link the filing went through, not a missing one.
    read = _err(client, key, "get_item_details", {"id": theirs["id"], "agent_id": agent})
    assert read["code"] == "unauthorized", read
    hint = read.get("hint") or ""
    assert "there is no project link" not in hint
    assert f"the project link from {w.source} to {w.target}" in hint

    filed = _ok(client, key, "create_item", {
        "project_id": w.source, "agent_id": agent,
        **_fix("Same files", touch,
               distinct_from=[{"id": theirs["id"], "reason": "a different gate"}]),
    })
    assert filed["project_id"] == w.source
    back = _ok(client, key, "get_item_details", {"id": filed["id"], "agent_id": agent})
    assert back["id"] == filed["id"]


def test_a_same_project_duplicate_refusal_stays_a_list_of_keys(client, auth):
    from tests.test_project_link_reach import _back, _fix, _ok, world

    w = world(client, auth, source="Dup Home Source", target="Dup Home Target")
    _back(client, auth, w)  # A's maintenance line
    touch = "backend/app/services/items.py"
    first = _ok(client, w.worker_key, "create_item", {
        "agent_id": w.worker, **_fix("First on the line", touch),
    })
    refused = _err(client, w.worker_key, "create_item", {
        "agent_id": w.worker, **_fix("Second on the line", touch),
    })
    assert "possible duplicate" in refused["message"], refused
    assert first["id"] in refused["message"]
    assert "First on the line" not in refused["message"]
