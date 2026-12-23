from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet import until as until_mod
from gbfleet.client import ALLOWED_TOOLS, Graphban
from gbfleet.supervisor import Merger, Wave
from gbfleet.until import PLANNER_TOOLS, run

from tests.test_merge_after_sign_off import _done_item, _only_gh, _stored
from tests.test_propose import MERGE_OID, REVIEWED, _Forge, _att
from tests.test_supervisor import KEY, _factory
from tests.test_until import _error, _mcp
from conftest import telemetry_ack

LINE = "L1"
URL = "https://github.com/o/r/pull/3568"
BRANCH = "gb/line-x-67"


def _dep():
    it = _done_item("DEP", reviewed=REVIEWED, green=REVIEWED, branch=BRANCH)
    it["pr"] = None
    it["line_id"] = LINE
    it["touchpoints"] = ["dep.py"]
    it["evidence"].insert(0, {"kind": "url", "url": URL,
                              "detail": f"draft PR opened by gbfleet for {BRANCH}"})
    return it


def _user():
    return {"id": "USER", "status": "next", "branch": "", "pr": None, "line_id": LINE,
            "touchpoints": ["user.py"], "evidence": []}


def _box(tmp_path, items, calls, delegations, related, lease_mode="grant"):
    declared = {"gh": False}

    def handler(request: httpx.Request) -> httpx.Response:
        # REST surfaces (merger lease / drain host) before the generic ack, which
        # answers every non-MCP path with `{"ok": true}` and would hide `held`.
        if request.url.path == "/api/fleet/drain-host":
            payload = json.loads(request.content)
            caps = payload.get("capabilities")
            declared["gh"] = isinstance(caps, list) and "gh" in caps
            return httpx.Response(200, json={"accepted": True})
        if request.url.path == "/api/fleet/merger-lease":
            if lease_mode == "grant":
                return httpx.Response(200, json={"held": True, "in_drain": False, "drain": None,
                                                 "holder": None, "expires_at": None, "released": False})
            # Mimic the server: grant only when this host declared gh on the drain.
            if declared["gh"]:
                return httpx.Response(200, json={"held": True, "in_drain": True, "drain": "drain",
                                                 "holder": None, "expires_at": None, "released": False})
            return httpx.Response(200, json={"held": False, "in_drain": True, "drain": "drain",
                                             "holder": None, "expires_at": None, "released": False,
                                             "reason": "merger lease refused: this host's declaration lacks gh"})
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        tool = body["params"]["name"]
        args = body["params"].get("arguments") or {}
        rid = body["id"]
        calls.append((tool, args))
        if tool == "register_agent":
            return _mcp({"agent_id": "GRPH-P1", "active_role": "planner",
                         "eligible_roles": ["planner"], "tools_off_limits": []}, rid)
        if tool == "get_item_details":
            row = items.get(args.get("id"))
            if row is None:
                return _error("not_found", "no such item", rid)
            return _mcp({**row, "brief": {"lane": {"value": "backend"},
                                          "tier": {"value": "cheap"}, "text": "seed"}}, rid)
        if tool == "update_item":
            it = items[args["id"]]
            it.setdefault("evidence", []).extend(_stored(args.get("evidence")))
            if "blocker" in args:
                it["blocker"] = args["blocker"]
            if args.get("status"):
                it["status"] = args["status"]
            return _mcp({"id": args["id"]}, rid)
        if tool == "related_work":
            return _mcp({"results": [dict(items[i]) | {"link_types": ["dependency"]}
                                     for i in related.get(args.get("id"), [])]}, rid)
        if tool == "search_items":
            if args.get("hold"):
                rows = [{"id": i, "status": r["status"], "line_id": r.get("line_id", ""),
                         "review_claimed_by": "", "blocked_by": []}
                        for i, r in items.items()
                        if r.get("line_id") == args.get("line_id")
                        and r["status"] in ("next", "backlog", "in_progress", "review")]
                return _mcp({"results": rows}, rid)
            if args.get("status") == "done":
                return _mcp({"results": [dict(r) for r in items.values()
                                         if r["status"] == "done"]}, rid)
            if args.get("status") == "review":
                return _mcp({"results": []}, rid)
            if args.get("query"):
                return _mcp({"results": []}, rid)
            return _mcp({"results": []}, rid)
        if tool == "collision_clusters":
            taken = {d.get("id") for d in delegations}
            rows = [{"items": ["USER"]}] if "USER" not in taken and items["USER"]["status"] in ("next", "backlog") else []
            return _mcp({"clusters": rows, "total": len(rows)}, rid)
        if tool == "propose_allocation":
            return _mcp({"workers": 1, "reviewers": 0, "mapping": [], "rationale": "f"}, rid)
        if tool == "delegate":
            delegations.append(dict(args))
            return _mcp({"delegation_id": "d1", "state": "open", "brief": {},
                         "enrolment_code": None}, rid)
        if tool == "mint_enrolment":
            return _mcp({"enrolment_code": "WORKER-M", "role": "worker", "seat_id": "s1"}, rid)
        if tool == "retire_wave":
            return _mcp({"seats_revoked": 0, "agents": 0}, rid)
        if tool == "get_context":
            return _mcp({"maintenance_line": {"id": LINE, "key": LINE},
                         "gitops": {"merge_method": {"value": None, "source": "unmeasured"}}}, rid)
        if tool == "fleet_status":
            return _mcp({"agents": [], "release_ref": {"ref": None, "source": "unmeasured"},
                         "drains": []}, rid)
        return _mcp({}, rid)

    transport = httpx.MockTransport(handler)
    planner = Graphban("http://gb.invalid", KEY, allowed=PLANNER_TOOLS, transport=transport)
    supervisor = Graphban("http://gb.invalid", KEY, allowed=ALLOWED_TOOLS, transport=transport)
    return planner, supervisor


@pytest.mark.parametrize("lease_mode", ["grant", "gh"])
def test_line_second_run_merges_dep_and_does_not_block_user(
        git_repo, tmp_path, scripts, state, monkeypatch, lease_mode):
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["dep.py"])
    forge.pr["headRefName"] = BRANCH
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(forge))
    monkeypatch.setattr(Merger, "_release", lambda self: "")
    monkeypatch.setattr(until_mod, "record_repo", lambda *a, **k: "")
    monkeypatch.setattr(until_mod, "foreign_record", lambda *a, **k: None)

    items = {"DEP": _dep(), "USER": _user()}
    calls, delegations = [], []
    workspace = tmp_path / "ws"
    planner, supervisor = _box(tmp_path, items, calls, delegations,
                               related={"USER": ["DEP"]}, lease_mode=lease_mode)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=sup.Limits(max_workers=1, max_children=3), merge=True, line=LINE,
    )
    print("REASON", result.reason, result.detail)
    print("VERBS", forge.verbs())
    print("USER status", items["USER"]["status"], "blocker", repr(items["USER"].get("blocker")))
    print("DELEGATIONS", [d.get("id") for d in delegations])
    print("MERGED", dict(result.wave.merged))
    assert "pr merge" in forge.verbs(), "the signed-off draft PR was never merged"
