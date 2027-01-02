"""A later `--line --merge` run lands a PR signed off after the opener exited (GRPH-2754).

The merger used to list every done item in the project and filter by line in Python.
That unscoped full read outlasts the client's 30s deadline on this board, discovery
returns as if nothing were done, and a dependent is held "waiting on #N to merge"
while #N stays a draft. The listing is asked with `line_id`.

Sabotage: drop `line_id` from `Merger._done_search_args`. The timeout ledger then
never sees the signed-off item and `test_an_unscoped_done_timeout_still_merges_the_line_pr`
fails.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet import until as until_mod
from gbfleet.client import ALLOWED_TOOLS, Graphban, ServerUnreachable
from gbfleet.supervisor import Merger, Wave
from gbfleet.until import PLANNER_TOOLS, run

from tests.test_merge_after_sign_off import _Ledger, _done_item, _only_gh, _stored
from tests.test_propose import MERGE_OID, MOVED, REVIEWED, _Forge
from tests.test_supervisor import KEY, _factory
from tests.test_until import _error, _mcp
from conftest import telemetry_ack

REPO = Path("/tmp/does-not-matter")
LINE = "L1"
URL = "https://github.com/o/r/pull/3568"
BRANCH = "gb/line-x-67"


def _signed_off(item_id="DEP", *, line=LINE, green=REVIEWED, head_receipt=True) -> dict:
    it = _done_item(item_id, reviewed=REVIEWED, green=green, branch=BRANCH)
    it["pr"] = None
    it["line_id"] = line
    it["touchpoints"] = ["dep.py"]
    if head_receipt:
        it["evidence"].insert(0, {"kind": "url", "url": URL,
                                  "detail": f"draft PR opened by gbfleet for {BRANCH}"})
    return it


class _LineLedger(_Ledger):
    """Done listing that times out unless the caller names this line."""

    def call(self, tool, **kw):
        if tool == "search_items" and kw.get("status") == "done":
            self.calls.append((tool, kw))
            if not kw.get("line_id") and not kw.get("prd_id") and "scopes" not in kw:
                raise ServerUnreachable("no complete reply within 30s", tool="search_items")
            rows = [r for r in self.items.values() if r["status"] == "done"]
            if kw.get("line_id"):
                rows = [r for r in rows if r.get("line_id") == kw["line_id"]]
            return {"results": rows}
        return super().call(tool, **kw)


def _wire(monkeypatch, forge):
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(forge))
    monkeypatch.setattr("gbfleet.worktree.gh_can_read_prs", lambda *a, **k: True)
    monkeypatch.setattr("gbfleet.worktree.can_push", lambda *a, **k: True)


def _merge_argv(forge) -> list[str]:
    for call in forge.calls:
        if call[1:3] == ["pr", "merge"]:
            return call
    return []


def test_a_line_merger_asks_search_items_for_that_line(monkeypatch):
    asked: list[dict] = []

    class _Recorder(_Ledger):
        def call(self, tool, **kw):
            if tool == "search_items":
                asked.append(kw)
            return super().call(tool, **kw)

    monkeypatch.setattr(Merger, "_attempt", lambda self, wave, item_id, release="": None)
    ledger = _Recorder({"DEP": _signed_off(), "OTHER": _signed_off("OTHER", line="L2")})
    Merger(REPO, ledger, enabled=True, line_id=LINE).tick(Wave())
    done = [kw for kw in asked if kw.get("status") == "done"]
    assert done, "the merger never listed done items"
    assert all(kw.get("line_id") == LINE for kw in done), done


def test_an_unscoped_done_timeout_still_merges_the_line_pr(monkeypatch):
    """Second run: the item is already done, the PR is still a draft at the signed-off head."""
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["dep.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    ledger = _LineLedger({"DEP": _signed_off()})
    wave = Wave()
    landed = Merger(REPO, ledger, enabled=True, line_id=LINE, agent_id="GRPH-P").tick(wave)
    assert landed is True
    assert "pr ready" in forge.verbs()
    merge = _merge_argv(forge)
    assert merge, "the signed-off draft was never merged"
    assert "--squash" in merge
    assert "--match-head-commit" in merge
    assert merge[merge.index("--match-head-commit") + 1] == REVIEWED
    assert wave.merged["DEP"].ok and wave.merged["DEP"].commit == MERGE_OID


def test_a_moved_head_is_not_merged_on_a_line_run(monkeypatch):
    forge = _Forge(draft=True, head=MOVED, url=URL, files=["dep.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    item = _signed_off()
    item["touchpoints"] = []
    ledger = _LineLedger({"DEP": item})
    wave = Wave()
    Merger(REPO, ledger, enabled=True, line_id=LINE, agent_id="GRPH-P").tick(wave)
    assert "pr merge" not in forge.verbs()
    got = wave.merged.get("DEP")
    assert got is not None and not got.ok


def test_ungreen_ci_is_not_merged_on_a_line_run(monkeypatch):
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["dep.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    ledger = _LineLedger({"DEP": _signed_off(green="c" * 40)})
    wave = Wave()
    Merger(REPO, ledger, enabled=True, line_id=LINE, agent_id="GRPH-P").tick(wave)
    assert "pr merge" not in forge.verbs()
    got = wave.merged.get("DEP")
    assert got is None or not got.ok


def _scoped_merger(ledger) -> Merger:
    merger = Merger(REPO, ledger, enabled=True, agent_id="GRPH-P")
    merger.scopes = ({"P-in"}, set())
    merger.watching["OUT"] = "gb/old"
    return merger


class _OmitsWatched(_Ledger):
    """A scoped done listing that does not return the watched id."""

    def call(self, tool, **kw):
        if tool == "search_items" and kw.get("status") == "done":
            self.calls.append((tool, kw))
            return {"results": [r for r in self.items.values() if r.get("id") != "OUT"]}
        if tool == "get_item_details" and kw.get("id") == "OUT":
            self.calls.append((tool, kw))
            if isinstance(self.detail, BaseException):
                raise self.detail
            return self.detail
        return super().call(tool, **kw)


def test_a_read_watched_item_outside_the_merge_set_is_dropped():
    """The scoped listing omits a watched id whose PRD left the set. The detail
    read supplies the row, and the id leaves `watching`.

    Sabotage: skip the `get_item_details` read. The id stays, and a turned-off
    opt-in keeps landing.
    """
    inside = _signed_off("IN")
    inside["prd_id"] = "P-in"
    ledger = _OmitsWatched({"IN": inside})
    ledger.detail = {"id": "OUT", "prd_id": "P-out", "status": "done"}
    merger = _scoped_merger(ledger)
    merger._discover_candidates(Wave())
    assert "OUT" not in merger.watching
    assert "IN" in merger.watching
    assert any(tool == "get_item_details" and kw.get("id") == "OUT"
               for tool, kw in ledger.calls)


def test_a_failed_detail_read_is_not_a_withdrawal():
    """The same read failing leaves the watched id in place, and still finds the
    in-scope item. Unread is not a withdrawal, and it does not abort discovery.

    Sabotage: drop the id in the handler. `OUT` leaves `watching`.
    """
    inside = _signed_off("IN")
    inside["prd_id"] = "P-in"
    ledger = _OmitsWatched({"IN": inside})
    ledger.detail = RuntimeError("details unread")
    merger = _scoped_merger(ledger)
    merger._discover_candidates(Wave())
    assert "OUT" in merger.watching
    assert "IN" in merger.watching


def _user():
    return {"id": "USER", "status": "next", "branch": "", "pr": None, "line_id": LINE,
            "touchpoints": ["user.py"], "evidence": []}


def _box(items, calls, delegations, related):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/drain-host":
            return httpx.Response(200, json={"accepted": True})
        if request.url.path == "/api/fleet/merger-lease":
            return httpx.Response(200, json={"held": True, "in_drain": False, "drain": None,
                                             "holder": None, "expires_at": None,
                                             "released": False})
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
                # The production miss: an unscoped full done listing times out.
                if not args.get("line_id") and not args.get("prd_id") and "scopes" not in args:
                    raise httpx.ReadTimeout("no complete reply within 30s")
                rows = [dict(r) for r in items.values() if r["status"] == "done"]
                if args.get("line_id"):
                    rows = [r for r in rows if r.get("line_id") == args.get("line_id")]
                return _mcp({"results": rows}, rid)
            if args.get("status") == "review":
                return _mcp({"results": []}, rid)
            if args.get("line_id"):
                rows = [dict(r) for r in items.values()
                        if r.get("line_id") == args.get("line_id")]
                return _mcp({"results": rows}, rid)
            return _mcp({"results": []}, rid)
        if tool == "collision_clusters":
            taken = {d.get("id") for d in delegations}
            ready = items["USER"]["status"] in ("next", "backlog")
            rows = [{"items": ["USER"]}] if "USER" not in taken and ready else []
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


def test_a_second_line_run_merges_and_does_not_block_the_dependent(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """The opener exited. This run finds DEP already done, merges #3568, and USER is not held."""
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["dep.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    monkeypatch.setattr(Merger, "_release", lambda self: "")
    monkeypatch.setattr(until_mod, "record_repo", lambda *a, **k: "")
    monkeypatch.setattr(until_mod, "foreign_record", lambda *a, **k: None)
    monkeypatch.setattr(sup, "MERGE_RECHECK_S", 0)

    items = {"DEP": _signed_off(), "USER": _user()}
    calls, delegations = [], []
    workspace = tmp_path / "ws"
    planner, supervisor = _box(items, calls, delegations, related={"USER": ["DEP"]})
    polls = {"n": 0}

    def sleep(_):
        polls["n"] += 1
        if polls["n"] > 40:
            raise AssertionError(
                f"loop did not finish after 40 polls; verbs={forge.verbs()} "
                f"user={items['USER']} delegations={delegations}")

    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=sleep, empty_ticks=3,
        limits=sup.Limits(max_workers=1, max_children=3), merge=True, line=LINE,
    )
    assert "pr merge" in forge.verbs(), (
        f"the signed-off draft PR was never merged; reason={result.reason} {result.detail}")
    merge = _merge_argv(forge)
    assert "--squash" in merge and "--match-head-commit" in merge
    assert merge[merge.index("--match-head-commit") + 1] == REVIEWED
    blocker = str(items["USER"].get("blocker") or "")
    assert "waiting on #3568" not in blocker
    assert items["USER"]["status"] != "blocked"
    assert any(d.get("id") == "USER" for d in delegations) or items["USER"]["status"] == "next"
