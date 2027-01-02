"""`until --drain` reads the drain record every cycle; `--prd` / `--line` keep working (GRPH-2395).

PRD GRPH-P122 "Service reads the record": a scope added with `add_to_drain` to a RUNNING drain
is seated on the next cycle of the same run, with no restart and no new key — one planner and
one supervisor client mint and record every seat of every scope. The scopes the record names
are handed to the parallel scheduler (GRPH-2396) each cycle. A `--prd` or `--line` run
creates or reuses its own one-scope record, best effort, and otherwise runs exactly as it did.

The end-to-end tests drive the real `until.run` loop against `tests.test_until._clients`'
mock Graphban, with the three reads a drain adds answered here: `fleet_status.drains`, the
unscoped `collision_clusters`, and the per-status `search_items` sweep the scheduler makes.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from gbfleet import scheduler as sched
from gbfleet import service, until
from gbfleet.client import ALLOWED_TOOLS, Graphban, ServerUnreachable, ToolFailed
from gbfleet.server_compat import RELEASED_WITH
from gbfleet.supervisor import Limits, Merger, Wave
from gbfleet.until import ConfigError, DrainView, PLANNER_TOOLS, Report, run

from tests.test_drain_remove_rekey import (  # noqa: F401 — `kind` and `world` are fixtures
    PRD as _REKEY_PRD, _cli as _rekey_cli, _install as _rekey_install, _key as _rekey_key,
    kind, world,
)
from tests.test_merge_after_sign_off import _done_item, _Ledger
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients, _error, _mcp

P1, P2, LINE = "GRPH-P1", "GRPH-P2", "GRPH-L1"


#: A drain's `spend` block with nothing spent and no cap stated (GRPH-2400).
_NO_CAP = {"window_hours": 24, "unit": "tokens", "spent": 0, "reported": 0, "unreported": 0,
           "cap": None, "cap_from": None, "reached": False, "over_by": 0, "by_scope": []}


def _scope(key, kind="prd", priority=None, max_seats=None):
    return {"scope": key, "kind": kind, "priority": priority, "max_seats": max_seats}


# ---- the server's half -------------------------------------------------------------------------

class Ledger:
    """Drain records as the server keeps them (GRPH-2394): a scope is in ONE drain only.

    `add_to_drain` on a scope another drain holds is refused with the server's own sentence
    (`backend/app/services/drains.py`), which is the rule the migration has to live with.
    """

    def __init__(self, scopes: list[dict] | None = None, name: str = "main"):
        self.drains: dict[str, list[dict]] = {name: list(scopes or [])} if name else {}
        self.calls: list[tuple[str, dict]] = []
        self.refuse_add: str | None = None
        self.fail_reads: str | None = None
        self.no_record = False
        #: GRPH-2400. Every record carries a `spend` block; this one states no cap. A test
        #: sets `spend[name]` to a block of its own, or to None for a server that has none.
        self.spend: dict[str, dict | None] = {}

    def add(self, drain: str, key: str, kind: str = "prd", **settings) -> None:
        for other, scopes in self.drains.items():
            if other != drain and any(s["scope"] == key for s in scopes):
                raise ToolFailed(
                    "add_to_drain", "validation",
                    f"{key} is already in drain {other!r}; a {kind} can be in one drain only "
                    "— remove_from_drain there first")
        rows = self.drains.setdefault(drain, [])
        if not any(s["scope"] == key for s in rows):
            rows.append(_scope(key, kind, **settings))

    def remove(self, drain: str, key: str) -> None:
        self.drains[drain] = [s for s in self.drains.get(drain, []) if s["scope"] != key]

    def holder(self, key: str) -> str | None:
        return next((d for d, rows in self.drains.items()
                     if any(s["scope"] == key for s in rows)), None)

    def payload(self) -> list[dict]:
        out = []
        for name, rows in self.drains.items():
            record = {"id": f"drn_{name}", "name": name, "scopes": json.loads(json.dumps(rows))}
            block = self.spend.get(name, _NO_CAP)
            if block is not None:
                record["spend"] = json.loads(json.dumps(block))
            out.append(record)
        return out

    # The MCP surface a planner client offers, for the tests that need no HTTP.
    def call(self, tool, /, **kw):
        self.calls.append((tool, kw))
        if tool == "fleet_status":
            if self.fail_reads:
                raise ServerUnreachable(self.fail_reads, tool="fleet_status")
            return {"agents": []} if self.no_record else {"agents": [], "drains": self.payload()}
        if tool == "get_prd":
            return {"id": kw["prd_id"]}
        if tool == "get_context":
            return {"maintenance_line": {"id": LINE, "key": LINE}}
        if tool == "add_to_drain":
            if self.refuse_add:
                raise ToolFailed("add_to_drain", "validation", self.refuse_add)
            self.add(kw["drain"], kw["scope"], "line" if kw["scope"] == LINE else "prd")
            return {"scopes": self.drains[kw["drain"]]}
        if tool == "remove_from_drain":
            self.remove(kw["drain"], kw["scope"])
            return {"scopes": self.drains[kw["drain"]]}
        return {}

    def tools(self, name: str) -> list[dict]:
        return [kw for t, kw in self.calls if t == name]


class Board:
    """What a drain run reads beyond `_clients`' fixture: the record, the project-wide
    clusters and the items' scopes. An item leaves the divvy once it is delegated, as on the
    real server (GRPH-1189)."""

    def __init__(self, ledger: Ledger, items: dict[str, dict] | None = None):
        self.ledger = ledger
        self.items = dict(items or {})  # id -> {"prd_id": ...} or {"line_id": ...}
        self.taken: list[str] = []
        self.on_delegate = None
        #: GRPH-2729. Items the server refuses to delegate (id -> (error code, text)): a reach
        #: refusal a person must clear (GRPH-2727), or a reservation conflict (PRD-36 D13).
        #: Each attempt is recorded.
        self.refuse: dict[str, tuple[str, str]] = {}
        self.refused_attempts: list[str] = []
        #: `fleet_status` calls the PLANNER client made (the drain's read is the planner's).
        self.planner_reads = 0
        #: Fail the planner's `fleet_status` from this read on (1-based). None: never.
        self.fail_from: int | None = None
        #: GRPH-2411. The server's cluster leases: item -> the agent holding it, and every
        #: `/api/fleet/cluster-lease`, `/api/fleet/drain-host` and `/api/fleet/drain-cycle`
        #: bodies this run posted.
        self.leases: dict[str, str] = {}
        self.lease_posts: list[dict] = []
        self.host_posts: list[dict] = []
        self.cycle_posts: list[dict] = []

    def lease(self, body: dict) -> dict:
        """`cluster_lease` as the server answers it, for one drain: whole or nothing."""
        self.lease_posts.append(body)
        items, agent = list(body.get("items") or []), body.get("agent_id")
        if body.get("release"):
            gone = [i for i in items if self.leases.get(i) == agent]
            for i in gone:
                del self.leases[i]
            return {"granted": False, "released": len(gone), "items": items}
        held = [{"item": i, "agent_id": self.leases[i], "host": "other"} for i in items
                if self.leases.get(i) not in (None, agent)]
        if held:
            return {"granted": False, "held_by": held, "lapsed": [], "items": items}
        self.leases.update({i: agent for i in items})
        return {"granted": True, "held_by": [], "lapsed": [], "items": items}

    def declare(self, body: dict) -> dict:
        """`declare_host`: renew what is kept, give back this agent's other leases.

        `renew_leases: false` is the capability stamp (GRPH-2598). It records the
        post and does not give cluster leases back — an empty `keep` on that post
        is not "this agent holds nothing".
        """
        self.host_posts.append(body)
        if body.get("renew_leases") is False:
            return {"lease_seconds": 150, "renewed": [], "released": [], "lost": []}
        agent = body.get("agent_id")
        kept = {r["item"] for r in body.get("keep") or []}
        released = [i for i, a in self.leases.items() if a == agent and i not in kept]
        for i in released:
            del self.leases[i]
        return {"lease_seconds": 150, "renewed": sorted(kept), "released": released,
                "lost": []}

    def clusters(self) -> list[dict]:
        return [{"items": [i], "claimable": [i]} for i in self.items if i not in self.taken]

    def rows(self, status: str) -> list[dict]:
        want = "next" if status == "next" else None
        return [{"id": i, "status": "next", **row} for i, row in self.items.items()
                if want and i not in self.taken]


def _drain_clients(workspace: Path, board: Board, **kw):
    """`_clients`, with a drain's reads answered from `board`. Two transports over one
    handler, so the planner's reads can be told from the supervisor's."""
    inner_planner, _ = _clients(workspace, bound_seats=True, **kw)
    inner = inner_planner.transport.handler

    def handler_for(who: str):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/fleet/observations":
                return inner(request)
            if request.url.path == "/api/fleet/cluster-lease":
                return httpx.Response(200, json=board.lease(json.loads(request.content)))
            if request.url.path == "/api/fleet/drain-host":
                return httpx.Response(200, json=board.declare(json.loads(request.content)))
            if request.url.path == "/api/fleet/drain-cycle":
                posted = json.loads(request.content)
                board.cycle_posts.append(posted)
                return httpx.Response(200, json={
                    "id": "cyc_1", "stalled": posted.get("stalled"),
                    "channel": posted.get("channel", "")})
            try:
                body = json.loads(request.content)
            except ValueError:
                return inner(request)
            if body.get("method") == "initialize":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0", "id": body.get("id"),
                    "result": {"serverInfo": {
                        "name": "graphban", "version": RELEASED_WITH,
                        "release_channel": "beta",
                    }},
                })
            if body.get("method") != "tools/call":
                return inner(request)
            tool = body["params"]["name"]
            args = body["params"].get("arguments") or {}
            rid = body["id"]
            if tool == "fleet_status":
                if who == "planner":
                    board.planner_reads += 1
                    if board.fail_from is not None and board.planner_reads >= board.fail_from:
                        return _error("internal", "fleet_status failed", rid)
                payload = inner(request).json()["result"]["structuredContent"]
                if not board.ledger.no_record:
                    payload = {**payload, "drains": board.ledger.payload()}
                return _mcp(payload, rid)
            if tool == "collision_clusters":
                assert "prd_id" not in args, "a drain reads the divvy UNSCOPED (GRPH-2396)"
                rows = board.clusters()
                return _mcp({"clusters": rows, "total": len(rows)}, rid)
            if (tool == "search_items" and args.get("fields") == "full"
                    and args.get("limit") == 10_000 and args.get("status") in ("next", "backlog",
                                                                              "in_progress")):
                return _mcp({"results": board.rows(args["status"])}, rid)
            if tool == "get_prd" and getattr(board, "merge_opt_in", None) is not None:
                pid = str(args.get("prd_id"))
                if pid in getattr(board, "merge_fail", ()):
                    return _error("internal", f"get_prd failed for {pid}", rid)
                return _mcp({"id": pid, "status": "approved",
                             "watcher_merge": bool(board.merge_opt_in.get(pid))}, rid)
            if tool == "delegate":
                if str(args.get("id")) in board.refuse:
                    board.refused_attempts.append(str(args.get("id")))
                    code, text = board.refuse[str(args.get("id"))]
                    return _error(code, text, rid)
                board.taken.append(str(args.get("id")))
                if board.on_delegate is not None:
                    board.on_delegate(dict(args))
            return inner(request)
        return handler

    planner = Graphban("http://gb.invalid", KEY, allowed=PLANNER_TOOLS,
                       transport=httpx.MockTransport(handler_for("planner")))
    supervisor = Graphban("http://gb.invalid", KEY, allowed=ALLOWED_TOOLS,
                          transport=httpx.MockTransport(handler_for("supervisor")))
    return planner, supervisor


def _go(git_repo, tmp_path, scripts, state, board, *, max_workers=1, drain="main",
        empty_ticks=3, **kw):
    workspace = tmp_path / "ws"
    run_kw = {k: kw.pop(k) for k in (
        "prd", "line", "seats", "merge", "merge_prds", "follow_watcher_merge") if k in kw}
    planner, supervisor = _drain_clients(workspace, board, **kw)
    return run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=empty_ticks,
        limits=Limits(max_workers=max_workers), drain=drain, **run_kw)


# ---- reading the record ------------------------------------------------------------------------

def test_the_record_is_found_by_name_or_id():
    ledger = Ledger([_scope(P1)])
    assert until.read_drain(ledger, "main")["id"] == "drn_main"
    assert until.read_drain(ledger, "drn_main")["name"] == "main"


def test_a_drain_the_project_does_not_have_names_how_one_is_made():
    with pytest.raises(ConfigError, match="add_to_drain"):
        until.read_drain(Ledger(), "other")


def test_a_server_without_the_record_is_refused_not_read_as_empty():
    ledger = Ledger([_scope(P1)])
    ledger.no_record = True
    with pytest.raises(ConfigError, match="predates the drain record"):
        until.read_drain(ledger, "main")


def test_a_view_says_when_the_scopes_changed_and_keeps_the_record_s_order():
    ledger = Ledger([_scope(P1), _scope(LINE, "line", priority=1, max_seats=2)])
    view = DrainView(ref="main")
    assert view.refresh(ledger) is True
    assert view.scopes == [sched.Scope(P1), sched.Scope(LINE, "line", 1, 2)]
    assert view.refresh(ledger) is False and view.reads == 2
    ledger.add("main", P2)
    assert view.refresh(ledger) is True
    assert [s.key for s in view.scopes] == [P1, LINE, P2]


def test_a_failed_read_keeps_the_last_scopes_and_says_why():
    """An unread record is not an empty one: the scopes still say whose the live work is.

    Sabotage: clear `scopes` on a failed read, and the drain reads its own rows as outside.
    """
    ledger = Ledger([_scope(P1)])
    view = DrainView(ref="main")
    view.refresh(ledger)
    ledger.fail_reads = "connection refused"
    assert view.refresh(ledger) is False
    assert view.error == "connection refused" and [s.key for s in view.scopes] == [P1]
    assert view.reads == 1
    ledger.fail_reads = None
    view.refresh(ledger)
    assert view.error == ""

    class Erroring:
        def call(self, tool, /, **kw):
            raise ToolFailed("fleet_status", "internal", "boom")

    assert view.refresh(Erroring()) is False
    assert "boom" in view.error and [s.key for s in view.scopes] == [P1]


def test_a_view_splits_rows_the_way_a_one_scope_run_does_over_every_scope():
    view = DrainView(ref="main", scopes=[sched.Scope(P1), sched.Scope(LINE, "line")])
    rows = [{"id": "a", "prd_id": P1}, {"id": "b", "prd_id": P2}, {"id": "c", "line_id": LINE},
            {"id": "d"}, {"id": "e", "prd_id": P1, "line_id": "GRPH-L9"},
            {"id": "f", "prd_id": P2, "line_id": LINE}]
    inside, outside = view.split(rows)
    assert [r["id"] for r in inside] == ["a", "c", "f"]
    assert [r["id"] for r in outside] == ["b", "d", "e"]
    # `review.staff_every_row` adds other PRDs' rows only: never a line's, never an unscoped one.
    assert [r["id"] for r in view.widen(outside)] == ["b"]
    assert view.bind(rows[0]) == (P1, None)
    assert view.bind(rows[2]) == (None, LINE) and view.bind(rows[5]) == (None, LINE)
    assert view.bind(rows[1]) == (None, None)


def test_the_planner_may_write_its_one_scope_record():
    assert "add_to_drain" in until.PLANNER_TOOLS
    assert "fleet_status" in until.PLANNER_TOOLS


# ---- the acceptance: a scope added to a running drain ------------------------------------------

def test_a_prd_added_to_a_running_drain_is_seated_on_the_next_cycle_with_the_same_key(
        git_repo, tmp_path, scripts, state):
    """Acceptance 1. The drain names P1; its seat is minted. Meanwhile a planner adds P2
    (`add_to_drain`). The same `run` call — one planner client, one supervisor client, one
    key — seats P2's ready item with a seat scoped to P2. No restart.

    Sabotage: read the record once before the loop instead of every cycle (`refresh` in
    `_loop` skipped); GRPH-2 is never delegated.
    """
    ledger = Ledger([_scope(P1)])
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    delegations: list[dict] = []
    board.on_delegate = lambda args: ledger.add("main", P2) if args["id"] == "GRPH-1" else None
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    out = result.as_json()
    assert [(d["id"], d.get("scope")) for d in delegations] == [("GRPH-1", P1), ("GRPH-2", P2)]
    assert all(d.get("seat") is True for d in delegations)
    assert out["spawned"] == 2 and out["drain"] == "main"
    assert [s["scope"] for s in out["scopes"]] == [P1, P2]
    # Read once before the loop and then at the start of every cycle, never once for the run.
    assert out["drain_reads"] > 2


def test_an_item_of_a_prd_the_record_does_not_name_is_never_seated(
        git_repo, tmp_path, scripts, state):
    """The control for the acceptance: with nobody adding P2, its ready item stays put."""
    board = Board(Ledger([_scope(P1)]), {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    assert [d["id"] for d in delegations] == ["GRPH-1"]
    assert result.reason == "idle" and result.spawned == 1


def test_a_prd_looping_on_a_refused_item_does_not_stop_another_prd_seating(
        git_repo, tmp_path, scripts, state):
    """GRPH-2729 acceptance: P1's only ready item is refused on delegate and loops (the reach
    refusal GRPH-2727 looped on), while P2's item is delegated in the SAME cycle and built.
    The refused PRD does not hold the record's other PRDs back.

    Sabotage: stop the seating pass at the first refused delegate; GRPH-2 is never delegated.
    """
    ledger = Ledger([_scope(P1), _scope(P2)])
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    board.refuse = {"GRPH-1": ("refused", "GRPH-1 reach is deploy: a person must run it")}
    delegations: list[dict] = []
    refused_before: list[int] = []
    board.on_delegate = lambda args: refused_before.append(len(board.refused_attempts))
    result = _go(git_repo, tmp_path, scripts, state, board, max_workers=2,
                 delegations=delegations)
    assert [d["id"] for d in delegations] == ["GRPH-2"]
    assert refused_before and refused_before[0] >= 1, \
        "GRPH-2 was not seated in the same cycle as GRPH-1's refusal"
    assert set(board.refused_attempts) == {"GRPH-1"} and len(board.refused_attempts) >= 2, \
        "the refused item did not loop while the other PRD drained"
    # A refused delegation is a stall, not a wait: the run says so (the incident's P134),
    # but P2's item was built regardless — the stall of one PRD did not gate the other.
    assert result.spawned == 1 and result.reason == "stalled"
    assert "GRPH-1" not in board.taken


def test_a_colliding_item_waits_on_the_reservation_without_holding_its_prd_back(
        git_repo, tmp_path, scripts, state):
    """GRPH-2729 acceptance, item by item: P2's GRPH-2 collides with another PRD's held area
    and the server refuses its bound seat (the reservation, PRD-36 D13), while P2's GRPH-3
    is seated regardless. One colliding item does not hold the whole PRD back."""
    ledger = Ledger([_scope(P1), _scope(P2)])
    board = Board(ledger, {"GRPH-2": {"prd_id": P2}, "GRPH-3": {"prd_id": P2}})
    board.refuse = {"GRPH-2": ("conflict", "areas are reserved by GRPH-A9")}
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, max_workers=2,
                 delegations=delegations)
    assert [d["id"] for d in delegations] == ["GRPH-3"]
    assert set(board.refused_attempts) == {"GRPH-2"}
    assert result.spawned == 1


def test_a_scope_removed_from_the_record_is_not_seated_again(
        git_repo, tmp_path, scripts, state):
    """`remove_from_drain` while the drain runs: P2's item was next in line and is left.

    Sabotage: as above — a record read once still names P2, and GRPH-2 is delegated."""
    ledger = Ledger([_scope(P1, priority=1), _scope(P2, priority=2)])
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    delegations: list[dict] = []
    board.on_delegate = lambda args: ledger.remove("main", P2)
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    assert [d["id"] for d in delegations] == ["GRPH-1"]
    assert [s["scope"] for s in result.as_json()["scopes"]] == [P1]


def test_the_scheduler_orders_the_run_by_scope_priority(git_repo, tmp_path, scripts, state):
    """The record's scopes reach the scheduler: with one seat, P2 (priority 1) goes before P1
    (no priority), whatever order the server lists the clusters in.

    Sabotage: drop `**_drain_args(...)` from the `_delegate_next` call; the unscoped walk
    delegates GRPH-1 first, with no scope on its seat.
    """
    ledger = Ledger([_scope(P1), _scope(P2, priority=1)])
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    delegations: list[dict] = []
    _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    assert [(d["id"], d.get("scope")) for d in delegations] == [("GRPH-2", P2), ("GRPH-1", P1)]


def test_two_prds_with_nothing_in_common_are_both_seated_by_one_run(
        git_repo, tmp_path, scripts, state):
    """Two scopes, two free clusters, two seats: both are minted by the one run, each scoped
    to its own PRD."""
    board = Board(Ledger([_scope(P1), _scope(P2)]),
                  {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations,
                 max_workers=2)
    assert sorted((d["id"], d.get("scope")) for d in delegations) == [
        ("GRPH-1", P1), ("GRPH-2", P2)]
    assert result.spawned == 2


def test_a_scope_at_its_seat_ceiling_gets_no_second_seat_while_the_first_is_live(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """`max_seats` on a scope, counted from the seats THIS run minted under it: P1 has two
    free clusters and a ceiling of one, so the second is seated only after the first exits.

    The first child waits on a gate file the test opens once the scheduler has been asked
    with that child live — an ordering, not a time budget.

    Sabotage: stop recording `seated_under[seed]`; the scheduler is never told P1 holds a
    seat, and `held` below is empty.
    """
    import time

    gate = tmp_path / "gate"
    script = tmp_path / "waits_for_gate.py"
    script.write_text(
        "import pathlib, time\n"
        f"gate = pathlib.Path({str(gate)!r})\n"
        "deadline = time.monotonic() + 60\n"
        "while not gate.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "pathlib.Path('feature.py').write_text('print(1)\\n', encoding='utf-8')\n",
        encoding="utf-8")
    scripts["waits_for_gate"] = script
    board = Board(Ledger([_scope(P1, max_seats=1)]),
                  {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P1}})
    delegations: list[dict] = []
    workspace = tmp_path / "ws"
    planner, supervisor = _drain_clients(workspace, board, delegations=delegations)
    seen: list[tuple] = []
    real = until._wanted_workers

    def wanted(*a, **kw):
        got = real(*a, **kw)
        seen.append((kw["live_n"], dict(kw["live_scopes"]), got, len(delegations)))
        if kw["live_n"] and kw["live_scopes"].get(P1) == 1:
            gate.write_text("open", encoding="utf-8")
        return got

    monkeypatch.setattr(until, "_wanted_workers", wanted)
    result = run(git_repo, _factory(scripts, "waits_for_gate"), planner, supervisor,
                 api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                 workspace=workspace, poll=0, sleep=lambda _: time.sleep(0.01),
                 empty_ticks=3, limits=Limits(max_workers=2), drain="main")
    assert result.spawned == 2, result.as_json()
    assert [d["id"] for d in delegations] == ["GRPH-1", "GRPH-2"]
    # With a seat under P1 live, the scheduler was told so and offered no second seat, though
    # `max_workers` had room and a cluster was free.
    held = [got for live_n, scopes, got, _ in seen if live_n and scopes.get(P1) == 1]
    assert held and set(held) == {0}, seen


def test_a_line_scope_is_seated_bound_to_its_item(git_repo, tmp_path, scripts, state):
    """A line in the record: `delegate` takes no line, so the seat is `bound_only`."""
    board = Board(Ledger([_scope(LINE, "line")]), {"GRPH-1": {"line_id": LINE}})
    delegations: list[dict] = []
    _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    assert [d["id"] for d in delegations] == ["GRPH-1"]
    assert delegations[0].get("bound_only") is True and not delegations[0].get("scope")


def test_a_drain_with_no_scopes_seats_nothing_and_idles(git_repo, tmp_path, scripts, state):
    """An empty record is not "the whole project": ready work exists and none of it is ours."""
    board = Board(Ledger([]), {"GRPH-1": {"prd_id": P1}})
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    out = result.as_json()
    assert delegations == [] and out["spawned"] == 0
    assert (out["reason"], out["exit"], out["drain"], out["scopes"]) == ("idle", 0, "main", [])


def test_an_idle_drain_records_each_finished_cycle(git_repo, tmp_path, scripts, state,
                                                   monkeypatch):
    """The pass that just ended is posted. Dropping `note_finished_cycle` in `_count`
    leaves `cycle_posts` empty, and hardcoding `stalled=False` would still pass this
    idle run — the route test is what catches a hardcoded stall."""
    monkeypatch.delenv("GRAPHBAN_RELEASE_CHANNEL", raising=False)
    board = Board(Ledger([]), {"GRPH-1": {"prd_id": P1}})
    result = _go(git_repo, tmp_path, scripts, state, board)
    assert result.as_json()["reason"] == "idle"
    assert board.cycle_posts, "a finished cycle was not recorded"
    assert all(post["stalled"] is False for post in board.cycle_posts)
    assert all(post["channel"] == "beta" for post in board.cycle_posts)
    assert all(post["drain"] == "main" for post in board.cycle_posts)
    assert all(post["box_version"] == RELEASED_WITH for post in board.cycle_posts)
    assert all("fleet_version" in post for post in board.cycle_posts)


# ---- host capacity ----------------------------------------------------------------------------

def _capacity(adapter, *, dead=(), lanes=(), on_path=(), monkeypatch):
    import shutil

    from gbfleet import headroom
    from gbfleet.tiers import TierLane, TierTable

    monkeypatch.setattr(shutil, "which", lambda b: f"/bin/{b}" if b in on_path else None)
    wave = Wave()
    for name in dead:
        wave.adapters.dead[name] = "never registered"
    tiers = TierTable(lanes={f"t{i}": TierLane(adapter=a, model="m", effort="")
                             for i, a in enumerate(lanes)})
    room = headroom.Headroom(1024**3, read=lambda: 8 * 1024**3)
    return until._drain_capacity(room, 1, wave, adapter, tiers, None)


def test_the_run_s_own_adapter_is_not_looked_up_on_path_again(monkeypatch):
    """`until --binary /opt/x/claude`: the adapter was resolved at start and is nowhere on
    PATH. The scheduler must not read that as "not installed" and seat nothing.

    Sabotage: pass no `which=` to `host_capacity`; capacity is 0 and the drain idles.
    """
    cap = _capacity("claude", monkeypatch=monkeypatch)
    assert cap.seats and cap.seats > 0 and cap.adapters == ("claude",)


def test_a_dead_adapter_with_nothing_else_installed_offers_no_seats(monkeypatch):
    cap = _capacity("claude", dead=["claude"], lanes=["codex"], monkeypatch=monkeypatch)
    assert cap.seats == 0 and "no usable adapter" in cap.reason
    live = _capacity("claude", dead=["claude"], lanes=["codex"], on_path=["codex"],
                     monkeypatch=monkeypatch)
    assert live.seats and live.adapters == ("codex",)


def test_a_caller_s_own_launch_factory_is_counted_by_memory_only(monkeypatch):
    cap = _capacity("fake", monkeypatch=monkeypatch)
    assert cap.seats and cap.seats > 0 and cap.adapters == ()


# ---- a record that cannot be read --------------------------------------------------------------

def test_a_record_unreadable_at_start_is_a_server_error_not_idle(
        git_repo, tmp_path, scripts, state):
    board = Board(Ledger([_scope(P1)]), {"GRPH-1": {"prd_id": P1}})
    board.fail_from = 1
    calls: list = []
    result = _go(git_repo, tmp_path, scripts, state, board, calls=calls)
    out = result.as_json()
    assert (out["ok"], out["reason"], out["exit"]) == (False, "server_error", 1)
    assert "drain record" in out["detail"] and "delegate" not in calls


def test_a_record_unreadable_mid_run_with_nothing_live_is_not_idle(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """The start read and the first cycle's read succeed; every later one fails. Nothing is
    live, so the run exits saying what it could not read.

    Sabotage: drop the `drain.error` branch in `_loop`; the run counts empty ticks on the
    last scopes it knew and exits `idle`, exit 0.
    """
    real, reads = DrainView.refresh, []

    def refresh(self, planner):
        reads.append(1)
        if len(reads) >= 3:
            self.error = "connection refused"
            return False
        return real(self, planner)

    monkeypatch.setattr(DrainView, "refresh", refresh)
    board = Board(Ledger([_scope(P1)]))
    result = _go(git_repo, tmp_path, scripts, state, board, empty_ticks=5)
    out = result.as_json()
    assert (out["ok"], out["reason"], out["exit"]) == (False, "server_unreachable", 1)
    assert "drain record" in out["detail"] and "connection refused" in out["detail"]
    assert [s["scope"] for s in out["scopes"]] == [P1]  # the last GOOD read, still reported


def test_a_drain_deleted_mid_run_stops_as_config(git_repo, tmp_path, scripts, state):
    ledger = Ledger([_scope(P1)])
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}})
    board.on_delegate = lambda args: ledger.drains.clear()
    result = _go(git_repo, tmp_path, scripts, state, board)
    out = result.as_json()
    assert (out["ok"], out["reason"], out["exit"]) == (False, "config", 2)
    assert "add_to_drain" in out["detail"]


def test_a_drain_the_project_does_not_have_is_refused_before_anything_is_minted(
        git_repo, tmp_path, scripts, state):
    calls: list = []
    result = _go(git_repo, tmp_path, scripts, state, Board(Ledger([_scope(P1)])),
                 drain="other", calls=calls)
    assert result.reason == "config" and result.exit == 2 and "'other'" in result.detail
    assert "register_agent" not in calls and "mint_enrolment" not in calls


@pytest.mark.parametrize("extra", [{"prd": P1}, {"line": ""}])
def test_run_refuses_a_scope_flag_beside_the_record(git_repo, tmp_path, scripts, state, extra):
    result = _go(git_repo, tmp_path, scripts, state, Board(Ledger([_scope(P1)])), **extra)
    assert result.reason == "config" and result.exit == 2 and "--drain" in result.detail


def test_run_refuses_pre_minted_seats_beside_the_record(git_repo, tmp_path, scripts, state):
    from tests.test_supervisor import _seats

    result = _go(git_repo, tmp_path, scripts, state, Board(Ledger([_scope(P1)])),
                 seats=_seats(1))
    assert result.reason == "config" and "--seats" in result.detail


# ---- review rows and merges stay inside the record ---------------------------------------------

def test_the_drain_staffs_its_own_review_row_with_a_seat_scoped_to_that_row(
        git_repo, tmp_path, scripts, state):
    """A review row of a PRD in the record gets a review-only seat scoped to THAT PRD; a row
    of a PRD outside the record is not staffed and is reported outside.

    Sabotage: mint the reviewer with the run's own `prd` (None for a drain); the seat has no
    scope and could review the whole project.
    """
    mints: list[dict] = []
    review = [{"id": "GRPH-5", "status": "review", "claimed_by": "GRPH-A1",
               "review_claimed_by": "", "prd_id": P2},
              {"id": "GRPH-6", "status": "review", "claimed_by": "GRPH-A1",
               "review_claimed_by": "", "prd_id": "GRPH-P9"}]
    board = Board(Ledger([_scope(P1), _scope(P2)]))
    result = _go(git_repo, tmp_path, scripts, state, board, review=review, minted_args=mints)
    assert result.spawned >= 1, result.as_json()
    assert mints and all(m.get("review_only") and m.get("scope") == P2 for m in mints), mints
    assert result.review == ["GRPH-5"]
    assert result.as_json()["review_outside_prd"] == ["GRPH-6"]


def _merge_lookups(monkeypatch) -> list[str]:
    asked: list[str] = []
    monkeypatch.setattr(Merger, "_attempt",
                        lambda self, wave, item_id, release="": asked.append(item_id))
    monkeypatch.setattr(Merger, "_release", lambda self: "")
    return asked


def _done(item_id: str, **scope) -> dict:
    row = _done_item(item_id)
    row["pr"] = f"https://github.com/o/r/pull/{item_id[-1]}"
    row.update(scope)
    return row


def test_a_drain_merges_only_its_scopes_items(monkeypatch):
    """Sabotage: drop the `scopes` branch in `Merger._discover_candidates`; every done item
    in the project is looked up."""
    asked = _merge_lookups(monkeypatch)
    ledger = _Ledger({"G-1": _done("G-1", prd_id=P1), "G-2": _done("G-2", prd_id="GRPH-P9"),
                      "G-3": _done("G-3", line_id=LINE), "G-4": _done("G-4")})
    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True)
    merger.scopes = ({P1}, {LINE})
    merger.tick(Wave())
    assert sorted(asked) == ["G-1", "G-3"]


def test_an_empty_record_merges_nothing_rather_than_everything(monkeypatch):
    asked = _merge_lookups(monkeypatch)
    ledger = _Ledger({"G-1": _done("G-1", prd_id=P1)})
    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True)
    merger.scopes = (set(), set())
    merger.tick(Wave())
    assert asked == []


def test_a_prd_that_joins_the_merge_set_is_landed_on_the_next_tick(monkeypatch):
    """P2 opts in after the first tick. That tick lands G-2. G-1 never opted in.

    Sabotage: drop the scopes check in `_discover_candidates`. G-1 is landed on
    the first tick.
    """
    asked = _merge_lookups(monkeypatch)
    ledger = _Ledger({"G-1": _done("G-1", prd_id=P1), "G-2": _done("G-2", prd_id=P2)})
    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True)
    merger.scopes = (set(), set())
    merger.tick(Wave(), now=lambda: 0.0)
    assert asked == []
    merger.scopes = ({P2}, set())
    merger.tick(Wave(), now=lambda: 1000.0)
    assert asked == ["G-2"]


def test_a_candidate_already_watched_is_not_landed_after_merge_is_turned_off(monkeypatch):
    """G-1 is landed while P1 is opted in. The owner turns watcher_merge off. The next
    tick does not land it, and turning the opt-in back on lands it again.

    Sabotage: skip `_drop_outside_merge_set`. The second tick asks for G-1 again.
    """
    asked = _merge_lookups(monkeypatch)
    ledger = _Ledger({"G-1": _done("G-1", prd_id=P1), "G-2": _done("G-2", prd_id=P2)})
    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True)
    merger.scopes = ({P1}, set())
    merger.tick(Wave(), now=lambda: 0.0)
    assert asked == ["G-1"]
    assert "G-1" in merger.watching
    merger.scopes = (set(), set())
    merger.tick(Wave(), now=lambda: 1000.0)
    assert asked == ["G-1"]
    assert "G-1" not in merger.watching
    merger.scopes = ({P1}, set())
    merger.tick(Wave(), now=lambda: 2000.0)
    assert asked == ["G-1", "G-1"]


def test_a_hold_outside_the_merge_set_is_not_landed(monkeypatch):
    """A dependency hold is a merge. When scopes are a per-PRD merge choice, the
    hold is landed only while its PRD or line is in that set. G-2 is in P2 and the
    set is {P1}, so it is not asked. A hold that was inside the set is dropped on
    the tick that turns the set off.

    Sabotage: accept a hold whose PRD is outside the set. G-2 is in `holds`
    before the tick. Or keep a hold in `_drop_outside_merge_set`: G-1 is asked
    again after the set is empty.
    """
    asked = _merge_lookups(monkeypatch)
    ledger = _Ledger({"G-1": _done("G-1", prd_id=P1), "G-2": _done("G-2", prd_id=P2)})
    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True)
    merger.scopes = ({P1}, set())
    merger.note_hold([{"id": "G-2"}])
    # Before the tick. `_drop_outside_merge_set` would remove an accepted hold
    # on the same tick, and that would hide a `note_hold` that accepted it.
    assert "G-2" not in merger.watching and "G-2" not in merger.holds
    merger.tick(Wave(), now=lambda: 0.0)
    assert asked == ["G-1"]
    assert "G-2" not in merger.watching and "G-2" not in merger.holds
    merger.note_hold([{"id": "G-1"}])
    assert "G-1" in merger.holds
    merger.scopes = (set(), set())
    merger.tick(Wave(), now=lambda: 1000.0)
    assert asked == ["G-1"]
    assert "G-1" not in merger.watching and "G-1" not in merger.holds


# ---- per-PRD merge opt-in inside a shared drain (GRPH-2729) ------------------------------------

def test_merge_scopes_narrows_the_prds_and_keeps_the_lines():
    view = DrainView(ref="main", scopes=[sched.Scope(P1), sched.Scope(P2),
                                         sched.Scope(LINE, "line")])
    assert view.merge_scopes(None) == ({P1, P2}, {LINE})
    assert view.merge_scopes(frozenset({P1})) == ({P1}, {LINE})
    assert view.merge_scopes(frozenset()) == (set(), {LINE})
    assert view.merge_scopes(frozenset({"GRPH-P9"})) == (set(), {LINE})


def test_a_shared_drain_lands_only_the_prds_that_chose_merge(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """GRPH-2729: the watcher's record holds P1, P2 and a line; only P1 opted into merge.
    The run's merger is scoped to P1 (and the line) every cycle — P2's items open PRs and
    stop. Sabotage: drop `merge_prds` on the way to `_loop`; the merger takes every PRD scope.
    """
    seen: list[tuple[set[str], set[str]]] = []
    orig = Merger.tick
    monkeypatch.setattr(Merger, "tick",
                        lambda self, wave: (seen.append(self.scopes), orig(self, wave))[1])
    board = Board(Ledger([_scope(P1), _scope(P2), _scope(LINE, "line")]),
                  {"GRPH-1": {"prd_id": P2}})
    _go(git_repo, tmp_path, scripts, state, board, merge=True, merge_prds=frozenset({P1}))
    assert seen and all(s == ({P1}, {LINE}) for s in seen), seen


def test_watcher_merge_choice_omits_a_no_and_names_an_unread_prd():
    """A PRD that answered `watcher_merge` false is not an unread one. A read that
    failed is not a no: it is named, and it is not landed."""
    view = DrainView(ref="main", scopes=[sched.Scope(P1), sched.Scope(P2),
                                         sched.Scope(LINE, "line")])

    class Down:
        def call(self, tool, /, **kw):
            assert tool == "get_prd"
            if kw["prd_id"] == P1:
                raise ToolFailed("get_prd", "internal", "down")
            return {"id": P2, "watcher_merge": False}

    chosen, unread = view.watcher_merge_choice(Down())
    assert chosen == frozenset() and unread == (P1,)

    class Live:
        def call(self, tool, /, **kw):
            return {"id": kw["prd_id"], "watcher_merge": kw["prd_id"] == P1}

    chosen, unread = view.watcher_merge_choice(Live())
    assert chosen == frozenset({P1}) and unread == ()


def _record_scopes(monkeypatch, mutate=None):
    seen: list[tuple[set[str], set[str]]] = []
    orig = Merger.tick

    def tick(self, wave):
        seen.append(self.scopes)
        if mutate is not None and len(seen) == 1:
            mutate()
        return orig(self, wave)

    monkeypatch.setattr(Merger, "tick", tick)
    return seen


def test_a_prd_added_with_watcher_merge_while_the_drain_runs_is_landed(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """GRPH-2729: P2 is added with watcher_merge after the first cycle, and a later
    cycle lands it. P1 never opted in, so it is not landed.

    Sabotage: skip the live read in `_set_merger_scopes` and keep `merge_prds`
    (None, every PRD scope). P1 is landed on the first cycle.
    """
    opt_in = {P1: False}
    board = Board(Ledger([_scope(P1)]), {"GRPH-1": {"prd_id": P1}})
    board.merge_opt_in = opt_in

    def add_p2():
        board.ledger.add("main", P2)
        opt_in[P2] = True

    seen = _record_scopes(monkeypatch, add_p2)
    _go(git_repo, tmp_path, scripts, state, board, merge=True, follow_watcher_merge=True)
    assert len(seen) >= 2, seen
    assert seen[0] == (set(), set())
    assert any(scopes == ({P2}, set()) for scopes in seen[1:]), seen


def test_a_prd_whose_merge_is_turned_off_mid_run_is_not_landed(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """P1 starts opted in. After the first cycle the owner turns watcher_merge off,
    and a later cycle does not land it. P2 never opted in.

    Sabotage: skip the live read and pass the spawn-time set `{P1}`. P1 stays landed.
    """
    opt_in = {P1: True, P2: False}
    board = Board(Ledger([_scope(P1), _scope(P2)]), {"GRPH-1": {"prd_id": P2}})
    board.merge_opt_in = opt_in
    seen = _record_scopes(monkeypatch, lambda: opt_in.__setitem__(P1, False))
    _go(git_repo, tmp_path, scripts, state, board, merge=True, follow_watcher_merge=True)
    assert len(seen) >= 2, seen
    assert seen[0] == ({P1}, set())
    assert any(P1 not in prds and P2 not in prds for prds, _lines in seen[1:]), seen


def test_an_unread_merge_choice_is_not_landed(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """get_prd fails for P1, which had opted in. P1 is not landed. P2 answered and is.

    Sabotage: treat a failed get_prd as opted in. P1 appears in the merger scopes.
    """
    board = Board(Ledger([_scope(P1), _scope(P2)]), {"GRPH-1": {"prd_id": P2}})
    board.merge_opt_in = {P1: True, P2: True}
    board.merge_fail = {P1}
    seen = _record_scopes(monkeypatch)
    _go(git_repo, tmp_path, scripts, state, board, merge=True, follow_watcher_merge=True)
    assert seen and all(scopes == ({P2}, set()) for scopes in seen), seen


def test_a_candidate_outside_the_merge_set_does_not_name_its_dependency(
        git_repo, monkeypatch):
    """The call. P2 opted in; P1 did not. GRPH-1 is in P1 and depends on G-DEP,
    whose own PRD is P2, so the merger would accept the hold. The candidate's
    PRD is what the call checks, and the hold is not named.

    Sabotage: call `note_hold` for every candidate. G-DEP is in `watching`.
    """
    from gbfleet import until_delegate

    monkeypatch.setattr(
        until_delegate.deps, "check",
        lambda *a, **k: ([{
            "id": "G-DEP", "prd_id": P2, "title": "dep",
            "commits": ["a" * 40], "pr": "#9",
        }], []))
    brief = {"lane": {"value": "backend"}, "tier": {"value": "cheap"}, "blocked_by": []}

    class Server:
        def call(self, tool, **kw):
            if tool == "collision_clusters":
                return {"clusters": [{"items": ["GRPH-1"]}]}
            if tool == "get_item_details":
                return {"id": kw["id"], "status": "next", "prd_id": P1,
                        "brief": brief, "blocker": ""}
            if tool == "update_item":
                return {}
            if tool == "delegate":
                return {"enrolment_code": "WORKER-X"}
            raise AssertionError(tool)

    merger = Merger(git_repo, Server(), enabled=True)
    merger.scopes = ({P2}, set())
    held: dict[str, list[str]] = {}
    until._delegate_next(Server(), "GRPH-A1", "w", set(), None,
                         repo=git_repo, base="main", held=held, merger=merger)
    assert held.get("GRPH-1") == ["G-DEP"]
    assert "G-DEP" not in merger.watching and "G-DEP" not in merger.holds


def _origin_main(repo: Path, bare: Path) -> None:
    """A remote default, so the wave has a base and the dependency check runs.

    A repository with no remote cuts children from HEAD and passes an empty base.
    `deps.check` returns nothing on an empty base, and the item is delegated.
    """
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "set-head", "origin", "main"], check=True)


def test_a_shared_drain_whose_prds_opted_out_holds_and_merges_nothing(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """GRPH-2729 clause 6. The watcher enables the merger on every shared drain.
    P1 and P2 both have watcher_merge off, so the merge set is empty. GRPH-1
    depends on done, unmerged G-DEP in P1. The item is held. Nothing is merged.

    Sabotage: call `note_hold` for a candidate outside the set and accept every
    hold. G-DEP is asked.
    """
    from gbfleet import propose as propose_mod

    _origin_main(git_repo, tmp_path / "origin.git")
    asked: list[str] = []

    def attempt(self, wave, item_id, release=""):
        asked.append(item_id)
        return None

    monkeypatch.setattr(Merger, "_attempt", attempt)
    monkeypatch.setattr(Merger, "_release", lambda self: "")
    # The drain's merger lease is what lets a watched hold be asked. A refused
    # lease leaves the hold in `watching` and `asked` empty, which would read
    # as nothing merged.
    monkeypatch.setattr(Merger, "_hold_merge_lease", lambda self: True)
    monkeypatch.setattr(propose_mod, "opens_prs", lambda caps: True)
    monkeypatch.setattr(
        "gbfleet.deps.propose_mod.view",
        lambda *a, **k: ({"state": "OPEN", "number": 9}, ""))
    # A hold left in `watching` stops the idle counter. The assertion is `asked`;
    # this lets a regression finish and fail instead of spinning.
    monkeypatch.setattr(until, "_merge_pending", lambda merger, wave: [])

    ledger = Ledger([_scope(P1), _scope(P2)])
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}})
    board.merge_opt_in = {P1: False, P2: False}
    workspace = tmp_path / "ws"
    planner, supervisor = _drain_clients(workspace, board)
    real = planner.call
    updates: list[dict] = []

    def call(tool, /, **kw):
        if tool == "get_item_details":
            got = real(tool, **kw)
            if isinstance(got, dict):
                got = {**got, **(board.items.get(str(kw.get("id"))) or {})}
                if kw.get("id") == "G-DEP":
                    got = {**got, "id": "G-DEP", "prd_id": P1, "status": "done"}
            return got
        if tool == "related_work" and kw.get("id") == "GRPH-1":
            return {"results": [{
                "id": "G-DEP", "title": "finished dependency", "status": "done",
                "prd_id": P1, "link_types": ["dependency"],
                "evidence": [
                    {"kind": "attestation", "commit": "ab" * 20},
                    {"kind": "url", "url": "https://github.com/o/r/pull/9"},
                ],
            }]}
        if tool == "update_item":
            updates.append(dict(kw))
            return {"id": kw.get("id")}
        return real(tool, **kw)

    planner.call = call
    result = run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=2,
        limits=Limits(max_workers=1), drain="main", merge=True,
        follow_watcher_merge=True)
    assert result.reason == "idle", result.as_json()
    assert "GRPH-1" not in board.taken
    assert any(kw.get("id") == "GRPH-1" and "dependency hold" in str(kw.get("blocker") or "")
               for kw in updates), updates
    assert asked == []


def test_a_shared_drain_with_no_merge_prds_choice_lands_every_prd_scope(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """The control: a plain `--drain --merge` run (no `--prd-merge`) merges every PRD scope,
    as it did before the watcher's per-PRD opt-in existed."""
    seen: list[tuple[set[str], set[str]]] = []
    orig = Merger.tick
    monkeypatch.setattr(Merger, "tick",
                        lambda self, wave: (seen.append(self.scopes), orig(self, wave))[1])
    board = Board(Ledger([_scope(P1), _scope(P2), _scope(LINE, "line")]),
                  {"GRPH-1": {"prd_id": P2}})
    _go(git_repo, tmp_path, scripts, state, board, merge=True)
    assert seen and all(s == ({P1, P2}, {LINE}) for s in seen), seen


# ---- --prd / --line: a one-scope record, best effort -------------------------------------------

def test_a_prd_run_records_its_one_scope_drain_under_the_service_name():
    ledger = Ledger(name="")
    note = until.ensure_scope_record(ledger, prd="P7", name="drain-p7")
    assert ledger.tools("add_to_drain") == [{"drain": "drain-p7", "scope": "P7"}]
    assert ledger.holder("P7") == "drain-p7" and "drain-p7" in note


def test_a_run_whose_own_record_exists_reuses_it():
    ledger = Ledger([_scope("P7")], name="drain-p7")
    note = until.ensure_scope_record(ledger, prd="P7", name="drain-p7")
    assert ledger.tools("add_to_drain") == []
    assert "recorded as drain 'drain-p7'" in note and "uninstall" not in note


def test_a_line_run_records_the_line_under_its_key():
    ledger = Ledger(name="")
    until.ensure_scope_record(ledger, line="")
    assert ledger.tools("add_to_drain") == [{"drain": LINE, "scope": LINE}]


def test_a_refused_record_is_a_note_and_never_stops_the_run():
    """An unapproved PRD, coverage gaps, an old server, a key that may not plan: the run goes
    on exactly as it did before the record existed."""
    ledger = Ledger(name="")
    ledger.refuse_add = "P7 is draft, not approved"
    note = until.ensure_scope_record(ledger, prd="P7")
    assert "draft" in note and "as before" in note

    class Broken:
        def call(self, *a, **k):
            raise RuntimeError("no transport")

    assert "as before" in until.ensure_scope_record(Broken(), prd="P7")


def test_a_prd_run_on_a_server_with_no_drain_record_asks_for_none():
    """What a live deployment answered on 2026-12-11: `fleet_status` with no `drains` key at
    all. The run writes no record there and says so; it is not read as "in no drain"."""
    ledger = Ledger(name="")
    ledger.no_record = True
    note = until.ensure_scope_record(ledger, prd="P7", name="drain-p7")
    assert ledger.tools("add_to_drain") == []
    assert "keeps none yet" in note and "as before" in note


class FleetLedger(Ledger):
    """A ledger whose credential already runs a fleet (GRPH-2960): `add_to_drain` is refused
    to an unidentified caller, as `backend/app/services/fleet.py` does, and to an identified
    caller whose registered role is not a planner. `register_agent` answers with `role`."""

    def __init__(self, *a, role: str | None = "planner", **kw):
        super().__init__(*a, **kw)
        self.role = role  # None: a server that will not register this caller
        self.registered: dict[str, str] = {}

    def call(self, tool, /, **kw):
        if tool == "register_agent":
            self.calls.append((tool, kw))
            if self.role is None:
                raise ToolFailed("register_agent", "not_found", "unknown tool register_agent")
            agent_id = f"GRPH-A{len(self.registered) + 1}"
            self.registered[agent_id] = self.role
            return {"agent_id": agent_id, "active_role": self.role}
        if tool == "add_to_drain":
            caller = kw.get("agent_id")
            if not caller:
                self.calls.append((tool, kw))
                raise ToolFailed(
                    "add_to_drain", "forbidden",
                    "add_to_drain needs to know which agent is calling: this credential is "
                    "running a fleet, so an unidentified caller cannot be assumed to be a "
                    "planner; pass agent_id")
            if self.registered.get(caller) != "planner":
                self.calls.append((tool, kw))
                raise ToolFailed("add_to_drain", "role",
                                 f"add_to_drain is planner work; {caller} is registered as "
                                 f"{self.registered.get(caller)!r}")
        return super().call(tool, **kw)


def test_a_prd_run_on_a_credential_running_a_fleet_records_its_drain_as_a_planner():
    """GRPH-2960. `gban fleet until --prd P --max-workers 0` on a shared credential that
    already runs a fleet: the startup record write names its registered planner, so the
    record is made rather than falling back to an unrecorded run.

    Sabotage: drop `agent_id` from the `add_to_drain` call in `ensure_scope_record`; the
    server refuses the unidentified caller and the note is the fallback sentence.
    """
    ledger = FleetLedger(name="")
    note = until.ensure_scope_record(ledger, prd="P7", name="drain-p7")
    assert note == "P7 recorded as drain 'drain-p7'", note
    assert ledger.holder("P7") == "drain-p7"
    [reg] = ledger.tools("register_agent")
    assert reg["role_hint"] == "planner"
    [add] = ledger.tools("add_to_drain")
    assert add == {"drain": "drain-p7", "scope": "P7", "agent_id": "GRPH-A1"}
    # The scope never widens, and the record write seats nothing: a review-only
    # (`--max-workers 0`) run is not handed a worker by its record.
    assert {t for t, _ in ledger.calls} <= {"fleet_status", "get_prd", "register_agent",
                                            "add_to_drain"}
    assert [k for k, v in ledger.drains.items() if v] == ["drain-p7"]
    assert [s["scope"] for s in ledger.drains["drain-p7"]] == ["P7"]


def test_a_reused_record_on_a_fleet_credential_registers_nobody():
    """A record that already holds the scope is read, not written: no roster row per start."""
    ledger = FleetLedger([_scope("P7")], name="drain-p7")
    note = until.ensure_scope_record(ledger, prd="P7", name="drain-p7")
    assert note == "P7 is recorded as drain 'drain-p7'"
    assert ledger.tools("register_agent") == [] and ledger.tools("add_to_drain") == []

    joined = FleetLedger([_scope("P7")], name="main")
    assert until.ensure_scope_record(joined, prd="P7", name="drain-p7") == "joined main"
    assert joined.tools("register_agent") == [] and joined.tools("add_to_drain") == []


def test_the_role_gate_still_refuses_a_key_that_may_not_plan_and_says_why():
    """The identity is passed, never the role: a caller the server registers as a worker is
    still refused, and the run keeps its one scope with the server's own reason."""
    ledger = FleetLedger(name="", role="worker")
    note = until.ensure_scope_record(ledger, prd="P7", name="drain-p7")
    assert "planner work" in note and "registered as 'worker'" in note and "as before" in note
    assert ledger.holder("P7") is None


def test_a_server_that_will_not_register_still_asks_and_reports_the_refusal():
    """An earlier server (no `register_agent` for this key): the write is still asked without
    an id. A key running no fleet records it; a fleet credential's refusal is the note."""
    quiet = Ledger(name="")
    quiet_note = until.ensure_scope_record(quiet, prd="P7", name="drain-p7")
    assert quiet.tools("add_to_drain") == [{"drain": "drain-p7", "scope": "P7"}]
    assert quiet_note == "P7 recorded as drain 'drain-p7'"

    ledger = FleetLedger(name="", role=None)
    note = until.ensure_scope_record(ledger, prd="P7", name="drain-p7")
    assert ledger.tools("add_to_drain") == [{"drain": "drain-p7", "scope": "P7"}]
    assert "unidentified caller" in note and "as before" in note
    assert ledger.holder("P7") is None


# ---- migrating a single-PRD service into a shared drain ----------------------------------------

def test_migrating_a_prd_service_into_a_shared_drain_against_the_one_drain_rule():
    """The bounce on this item: every `--prd` install records its scope in its OWN drain, and
    the server keeps a scope in one drain only. So the move is what docs/fleet.md says, in
    that order: uninstall the old unit, `remove_from_drain` its record, `add_to_drain` the
    shared one. This drives each step against a ledger that enforces the rule.
    """
    ledger = Ledger([_scope(P1)], name="main")           # the shared drain, running P1
    # The existing single-PRD service starts, as it does every interval: its record is made.
    until.ensure_scope_record(ledger, prd=P2, name="drain-p2")
    assert ledger.holder(P2) == "drain-p2"

    # One `add_to_drain` on its own is REFUSED, and the refusal names the way out.
    with pytest.raises(ToolFailed, match="remove_from_drain there first"):
        ledger.call("add_to_drain", drain="main", scope=P2)
    assert ledger.holder(P2) == "drain-p2"

    # The documented move (the old unit is uninstalled first, so it cannot start in between).
    ledger.call("remove_from_drain", drain="drain-p2", scope=P2)
    ledger.call("add_to_drain", drain="main", scope=P2)
    assert ledger.holder(P2) == "main"

    # The shared drain's next read names it: no restart of that service.
    view = DrainView(ref="main")
    view.refresh(ledger)
    assert [s.key for s in view.scopes] == [P1, P2]


def test_a_unit_whose_scope_is_in_another_record_names_it_and_takes_nothing_back():
    """An old `--prd` unit after its PRD moved, or a second host's new unit (GRPH-2594): it
    must not pull the scope back into its own record (the other drain would lose it), must
    not spam a refused `add_to_drain`, and the sentence is `joined <record>`.

    Sabotage: drop the foreign-drain branch in `ensure_scope_record`; the unit calls
    `add_to_drain` every start and reports only the server's refusal.
    """
    ledger = Ledger([_scope(P1), _scope(P2)], name="main")
    before = len(ledger.calls)
    note = until.ensure_scope_record(ledger, prd=P2, name="drain-p2")
    assert ledger.tools("add_to_drain") == [] and ledger.holder(P2) == "main"
    assert note == "joined main"
    assert "uninstall" not in note.lower()
    assert len(ledger.calls) > before  # it did look


def test_a_second_hosts_new_line_unit_is_not_told_to_uninstall_itself():
    """GRPH-2594: on the second host, `grph-l1` starts while the line is already recorded as
    drain `drain` by the first host. The sentence is `joined drain`, and it never tells the
    operator to uninstall the unit they just installed.

    Sabotage: restore "uninstall this unit" in the foreign-drain sentence; this fails.
    """
    ledger = Ledger([_scope(P1)], name="drain")
    note = until.ensure_scope_record(ledger, prd=P1, name="grph-l1")
    assert note == "joined drain"
    assert "uninstall" not in note.lower()
    assert ledger.tools("add_to_drain") == [] and ledger.holder(P1) == "drain"


def test_a_unit_named_as_its_record_does_not_print_the_join_or_uninstall_sentence():
    ledger = Ledger([_scope(P1)], name="drain")
    note = until.ensure_scope_record(ledger, prd=P1, name="drain")
    assert note == f"{P1} is recorded as drain 'drain'"
    assert "uninstall" not in note and "--drain" not in note


def test_an_old_unit_that_starts_between_the_two_calls_takes_the_scope_back():
    """Why the unit is uninstalled FIRST: started between `remove_from_drain` and
    `add_to_drain`, it records its scope again and the shared `add_to_drain` is refused."""
    ledger = Ledger([_scope(P1)], name="main")
    until.ensure_scope_record(ledger, prd=P2, name="drain-p2")
    ledger.call("remove_from_drain", drain="drain-p2", scope=P2)
    until.ensure_scope_record(ledger, prd=P2, name="drain-p2")  # the unit's next start
    with pytest.raises(ToolFailed, match="already in drain 'drain-p2'"):
        ledger.call("add_to_drain", drain="main", scope=P2)


# ---- removing the old unit releases its record: the move is then ONE add_to_drain --------------

def test_removing_the_old_unit_then_one_add_to_drain_moves_the_prd():
    """PRD P122: "Migrating an existing single-PRD service into a shared drain is one
    `add_to_drain` call plus removing the old unit." Removing the unit releases the record it
    made for itself, so the one call is no longer refused by the one-drain rule.

    Sabotage: make `release_scope_record` return without calling `remove_from_drain`; the
    `add_to_drain` below is refused, as the bounce on this item found.
    """
    ledger = Ledger([_scope(P1)], name="main")
    until.ensure_scope_record(ledger, prd=P2, name="drain-p2")       # the old unit, running
    said = until.release_scope_record(ledger, prd=P2, name="drain-p2")  # ... and removed
    assert "released from drain 'drain-p2'" in said and ledger.holder(P2) is None
    ledger.call("add_to_drain", drain="main", scope=P2)               # the one call
    assert ledger.holder(P2) == "main"


def test_release_leaves_a_scope_another_drain_holds_and_never_empties_a_shared_drain():
    ledger = Ledger([_scope(P1), _scope(P2)], name="main")
    said = until.release_scope_record(ledger, prd=P2, name="drain-p2")
    assert "left there" in said and ledger.tools("remove_from_drain") == []
    assert ledger.holder(P2) == "main"
    assert "nothing to release" in until.release_scope_record(ledger, prd="P9", name="drain-p9")


def test_a_release_that_cannot_be_asked_names_the_call_that_does_it_by_hand():
    ledger = Ledger([_scope(P2)], name="drain-p2")
    ledger.fail_reads = "connection refused"
    said = until.release_scope_record(ledger, prd=P2, name="drain-p2")
    assert said.startswith("NOT released") and "remove_from_drain('drain-p2'" in said
    assert ledger.holder(P2) == "drain-p2"


class _Unit:
    """An installed unit, as `drain.release_record` reads it: its `until` args and its key."""

    def __init__(self, monkeypatch, tmp_path, args: list[str], key: str = KEY):
        from gbfleet import drain

        env = tmp_path / "unit.env"
        env.write_text(f"{service.API_KEY_ENV}={key}\n" if key else "", encoding="utf-8")
        monkeypatch.setattr(service, "until_args_of", lambda name, kind: list(args))
        monkeypatch.setattr(service, "borrowed_credential", lambda name, kind: "")
        monkeypatch.setattr(service, "env_path_for", lambda name: env)
        self.drain = drain
        self.made: list[dict] = []

    def release(self, ledger: Ledger, name: str = "drain-p2") -> str:
        import io

        def connect(**kw):
            self.made.append(kw)
            return ledger

        return self.drain.release_record(name, "systemd", out=io.StringIO(), connect=connect)


def test_removing_a_prd_unit_releases_its_record_with_the_unit_s_own_key_and_server(
        monkeypatch, tmp_path):
    """The caller's side: the scope, server and project come from the unit, the key from its
    env file, and the client may call only what a release needs.

    Sabotage: skip the `release_record` call in `drain.remove` / `service uninstall` and the
    record outlives the unit (`test_service_uninstall_releases_the_record_first` goes red).
    """
    unit = _Unit(monkeypatch, tmp_path, ["--prd", P2, "--server", "http://gb.invalid",
                                         "--project", "proj", "--repo", "/r"])
    ledger = Ledger([_scope(P2)], name="drain-p2")
    said = unit.release(ledger)
    assert said.startswith("drain record: ") and "released" in said
    assert ledger.holder(P2) is None
    made = unit.made[0]
    assert (made["base_url"], made["api_key"], made["project_id"]) == (
        "http://gb.invalid", KEY, "proj")
    assert made["allowed"] == until.RECORD_RELEASE_TOOLS
    # GRPH-2399: a running `--drain` loop removes a FINISHED scope from its own record, so the
    # planner allowlist carries the call; the release client is still the narrower set.
    assert until.RECORD_RELEASE_TOOLS < until.PLANNER_TOOLS


def test_removing_a_line_unit_releases_the_line(monkeypatch, tmp_path):
    unit = _Unit(monkeypatch, tmp_path, ["--line", "--server", "http://gb.invalid"])
    ledger = Ledger([_scope(LINE, "line")], name="drain-line")
    assert "released" in unit.release(ledger, name="drain-line")
    assert ledger.holder(LINE) is None


@pytest.mark.parametrize("args", [
    ["--drain", "main", "--server", "http://gb.invalid"],    # a shared drain's own unit
    ["--on", "stuck", "--server", "http://gb.invalid"],      # a watcher
    ["--server", "http://gb.invalid"],                       # an unscoped drain
])
def test_a_unit_that_made_no_record_asks_nothing(monkeypatch, tmp_path, args):
    """A `--drain main` unit named `main` must never empty the shared drain it runs."""
    unit = _Unit(monkeypatch, tmp_path, args)
    ledger = Ledger([_scope(P1), _scope(P2)], name="main")
    assert unit.release(ledger, name="main") == ""
    assert unit.made == [] and ledger.calls == []
    assert [s["scope"] for s in ledger.drains["main"]] == [P1, P2]


def test_a_unit_with_no_key_says_the_record_was_not_released(monkeypatch, tmp_path):
    unit = _Unit(monkeypatch, tmp_path, ["--prd", P2], key="")
    said = unit.release(Ledger([_scope(P2)], name="drain-p2"))
    assert "NOT released" in said and "remove_from_drain('drain-p2'" in said and unit.made == []


def test_an_unreachable_ledger_never_stops_a_removal(monkeypatch, tmp_path):
    """The suite's own default (conftest): the ask is refused, and the line says so."""
    import io

    unit = _Unit(monkeypatch, tmp_path, ["--prd", P2, "--server", "http://gb.invalid"])
    said = unit.drain.release_record("drain-p2", "systemd", out=io.StringIO())
    assert said.startswith("drain record: NOT released")


def test_service_uninstall_releases_the_record_first(monkeypatch, capsys):
    """`gbfleet service uninstall` releases BEFORE it removes: after, the key file is gone."""
    from gbfleet import cli, drain

    order: list[str] = []
    monkeypatch.setattr(drain, "release_record",
                        lambda name, kind, **kw: order.append(f"release {name} {kind}") or "")
    monkeypatch.setattr(service, "host", lambda: service.Host(kind="systemd", why=""))
    monkeypatch.setattr(service, "uninstall",
                        lambda name, **kw: order.append(f"uninstall {name}") or [])
    assert cli.main(["service", "uninstall", "--name", "drain-p2"]) == 0
    assert order == ["release drain-p2 systemd", "uninstall drain-p2"]


def test_drain_remove_releases_the_record_before_the_unit_and_its_key_go(
        world, capsys, monkeypatch):
    """`gbfleet drain remove` on a real unit and env file: the release is asked with the
    drain's OWN key while its env file still exists, and the PRD leaves the drain's record.

    Sabotage: drop the `release_record` call from `drain.remove`; nothing is asked and the
    PRD is still held by a drain whose unit is gone.
    """
    from gbfleet import drain

    key = _rekey_key(world)
    _rekey_install(world, "d1", key, marker="d1")
    ledger = Ledger([_scope(_REKEY_PRD)], name="d1")
    asked: list[tuple] = []

    def connect(**kw):
        asked.append((kw["api_key"], kw["project_id"], service.env_path_for("d1").exists()))
        return ledger

    monkeypatch.setattr(drain, "_record_ledger", connect)
    code, out, err = _rekey_cli(capsys, "remove", "d1")
    assert code == 0, err
    assert asked == [(key, "proj", True)]
    assert ledger.holder(_REKEY_PRD) is None
    assert "drain record: " in out and "released from drain 'd1'" in out
    assert not service.env_path_for("d1").exists()


# ---- joining a record another host already holds (GRPH-2594) -----------------------------------

def test_foreign_record_names_another_hosts_drain_and_nothing_else():
    """Own record, no record, a server with no drains key, and a failed read are all None.

    None is what keeps a `--prd` / `--line` run on the path it had. A name is the record
    `run` joins. Sabotage: treat a failed read as a foreign record; a down server would
    stop a one-scope run that should have drained as before.
    """
    own = Ledger([_scope(P1)], name=P1)
    assert until.foreign_record(own, scope=P1, own="") is None
    assert until.foreign_record(own, scope=P1, own=P1) is None
    other = Ledger([_scope(P1), _scope(P2)], name="main")
    assert until.foreign_record(other, scope=P1, own="") == "main"
    assert until.foreign_record(other, scope=P1, own="main") is None
    assert until.foreign_record(other, scope="GRPH-P9", own="") is None
    assert until.foreign_record(Ledger(name=""), scope=P1, own="") is None

    class NoDrains:
        def call(self, tool, /, **kw):
            return {"agents": []}

    class Broken:
        def call(self, tool, /, **kw):
            raise ServerUnreachable("down")

    assert until.foreign_record(NoDrains(), scope=P1, own="") is None
    assert until.foreign_record(Broken(), scope=P1, own="") is None


def _joined(git_repo, tmp_path, scripts, state, board, *, prd=None, line=None,
            monkeypatch=None, max_workers=2, empty_ticks=3):
    """`run` with a scope and no `--drain`. A foreign record is what makes it join."""
    workspace = tmp_path / "ws"
    kw = {}
    if line is not None:
        kw["maintenance_line"] = {"id": line, "key": line}
    planner, supervisor = _drain_clients(workspace, board, **kw)
    constructed: list[str] = []
    if monkeypatch is not None:
        real = Merger.__init__

        def init(self, *a, **k):
            constructed.append(k.get("drain") or "")
            return real(self, *a, **k)

        monkeypatch.setattr(Merger, "__init__", init)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=empty_ticks,
        limits=Limits(max_workers=max_workers), prd=prd, line=line)
    return result, constructed


def test_a_prd_run_whose_scope_is_in_another_record_joins_it(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Acceptance: the run is a host of that record, seats only its scope, leases before
    it seats, declares `scopes: [X]`, asks the merger lease by the record, and writes no
    one-scope record of its own.

    Sabotage: drop the `seat_only` filter in `_drain_args`. With two seats, GRPH-2 (the
    record's other scope) is delegated and leased too.
    """
    ledger = Ledger([_scope(P1), _scope(P2)], name="main")
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    result, mergers = _joined(git_repo, tmp_path, scripts, state, board,
                              prd=P1, monkeypatch=monkeypatch)
    out = result.as_json()
    assert out["joined"] == "joined main"
    assert out["drain"] == "main"
    assert [s["scope"] for s in out["scopes"]] == [P1, P2]  # the whole record, not only X
    assert set(board.taken) == {"GRPH-1"}
    leased = {i for post in board.lease_posts for i in post.get("items") or []}
    assert leased == {"GRPH-1"}
    assert board.lease_posts, "a joined host leases a cluster before it seats it"
    assert all(post.get("scopes") == [P1] for post in board.host_posts)
    assert board.host_posts, "a joined host declares itself with drain-host"
    assert mergers == ["main"]
    assert ledger.tools("add_to_drain") == []


def test_a_line_run_whose_scope_is_in_another_record_joins_it(
        git_repo, tmp_path, scripts, state, monkeypatch):
    ledger = Ledger([_scope(P1), _scope(LINE, "line")], name="main")
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-9": {"line_id": LINE}})
    result, mergers = _joined(git_repo, tmp_path, scripts, state, board,
                              line=LINE, monkeypatch=monkeypatch)
    out = result.as_json()
    assert out["joined"] == "joined main"
    assert set(board.taken) == {"GRPH-9"}
    leased = {i for post in board.lease_posts for i in post.get("items") or []}
    assert leased == {"GRPH-9"}
    assert all(post.get("scopes") == [LINE] for post in board.host_posts)
    assert mergers == ["main"]
    assert ledger.tools("add_to_drain") == []


def test_a_prd_run_on_its_own_record_does_not_join(git_repo, tmp_path, scripts, state):
    """The record is named after the scope, so this unit already holds it. No lease, no
    `joined`, and the one-scope run still seats its item."""
    workspace = tmp_path / "ws"
    delegated: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-1"]], delegations=delegated,
        bound_seats=True, prds={P1: P1})
    real = planner.call

    def call(tool, /, **kw):
        # The one-scope mock answers every `collision_clusters` with its clusters, prd_id
        # or not. The scope probe asks for a PRD that cannot exist and must get nothing,
        # or the run refuses before it seats (GRPH-800).
        if tool == "collision_clusters" and kw.get("prd_id") == until.PROBE_PRD:
            return {"clusters": [], "total": 0}
        if tool == "fleet_status":
            got = dict(real(tool, **kw) or {})
            got.setdefault("drains", [{
                "id": "drn_own", "name": P1, "scopes": [_scope(P1)],
                "spend": dict(_NO_CAP)}])
            return got
        return real(tool, **kw)

    planner.call = call
    result = run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1), prd=P1)
    out = result.as_json()
    assert "joined" not in out and "drain" not in out
    assert out["reason"] == "idle"
    assert delegated and delegated[0]["id"] == "GRPH-1"


def test_a_joining_run_that_cannot_read_the_record_seats_nothing(
        git_repo, tmp_path, scripts, state):
    """Discovery sees the foreign record; the refresh that follows fails. Nothing is seated.

    An explicit `--drain` that cannot be read at start stays `server_error` (pinned above).
    A join exits `server_unreachable`.
    """
    ledger = Ledger([_scope(P1), _scope(P2)], name="main")
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    board.fail_from = 2
    result, _ = _joined(git_repo, tmp_path, scripts, state, board, prd=P1, max_workers=2)
    out = result.as_json()
    assert (out["ok"], out["reason"], out["exit"]) == (False, "server_unreachable", 1)
    assert out["spawned"] == 0 and board.taken == [] and board.lease_posts == []


def test_a_joining_run_whose_record_is_gone_exits_config(
        git_repo, tmp_path, scripts, state):
    ledger = Ledger([_scope(P1)], name="main")
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}})
    real = ledger.payload
    seen = {"n": 0}

    def payload():
        seen["n"] += 1
        if seen["n"] >= 2:
            return []
        return real()

    ledger.payload = payload
    result, _ = _joined(git_repo, tmp_path, scripts, state, board, prd=P1)
    out = result.as_json()
    assert (out["reason"], out["exit"], out["spawned"]) == ("config", 2, 0)
    assert board.taken == [] and board.lease_posts == []


def test_a_joined_host_asks_the_merger_lease_by_the_record(git_repo):
    """The same ask a `--drain` host makes: by the record, with no scope beside it."""
    asked: list[dict] = []

    class Client:
        def post_merger_lease(self, **kw):
            asked.append(kw)
            return {"held": True, "drain": "main", "in_drain": True}

    merger = Merger(git_repo, Client(), enabled=True, drain="main", prd_id=P1, agent_id="A1")
    assert merger._hold_merge_lease() is True
    assert asked[0]["drain"] == "main" and asked[0]["scope"] == ""


# ---- the CLI and the service unit --------------------------------------------------------------

class _FakeGB:
    made: list = []

    def __init__(self, base_url, api_key, allowed=None, **_kw):
        self.allowed = allowed
        self.ledger = Ledger([_scope("P1")])
        _FakeGB.made.append(self)

    def call(self, tool, /, **kw):
        return self.ledger.call(tool, **kw)

    def close(self):
        pass


@pytest.fixture
def cli_env(monkeypatch):
    from gbfleet import cli

    _FakeGB.made = []
    monkeypatch.setenv("GBFLEET_API_KEY", KEY)
    monkeypatch.setattr(cli, "Graphban", _FakeGB)
    monkeypatch.setattr(cli, "make_adapter_factory", lambda *a, **k: object())
    return cli


def _until_argv(repo, *extra):
    return ["until", "--repo", str(repo), "--server", "http://gb.invalid",
            "--adapter", "gbagent", *extra]


def test_until_drain_hands_the_record_s_name_to_one_run_with_one_pair_of_clients(
        cli_env, monkeypatch, git_repo, capsys):
    """One `run`, one planner and one supervisor client, and the drain's name — no scope.

    Sabotage: drop `drain=` from the CLI's `run_until` call; the run is an unscoped one.
    """
    seen = []

    def fake_run(repo, factory, planner, supervisor, **kw):
        seen.append((kw, planner, supervisor))
        return Report(ok=True, reason="idle", exit=0, drain="main",
                      scopes=[_scope("P1")], drain_reads=1)

    monkeypatch.setattr(cli_env, "run_until", fake_run)
    code = cli_env.main(_until_argv(git_repo, "--drain", "main"))
    assert code == 0 and len(seen) == 1
    kw, planner, supervisor = seen[0]
    assert kw["drain"] == "main" and kw["prd"] is None and kw["line"] is None
    assert planner.allowed == until.PLANNER_TOOLS and supervisor.allowed == ALLOWED_TOOLS
    assert len(_FakeGB.made) == 2
    assert planner.ledger.tools("add_to_drain") == []  # a drain run records no scope of its own
    last = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert last["drain"] == "main" and last["scopes"][0]["scope"] == "P1"


@pytest.mark.parametrize("extra", [["--prd", "P1"], ["--line"], ["--seats-file", "x"]])
def test_until_drain_refuses_a_second_scope_source(cli_env, git_repo, extra, capsys):
    assert cli_env.main(_until_argv(git_repo, "--drain", "main", *extra)) == 2
    assert "--drain" in capsys.readouterr().err


def test_an_existing_prd_run_is_unchanged_and_records_its_scope(cli_env, monkeypatch, git_repo):
    """Acceptance 2. `--prd` still calls `run` with its PRD and no drain, and the one-scope
    record is written beside it.

    Sabotage: replace the CLI's `ensure_scope_record` branch with `if False:`; no record.
    """
    seen = []

    def fake_run(repo, factory, planner, supervisor, **kw):
        seen.append(kw)
        return Report(ok=True, reason="idle", exit=0)

    monkeypatch.setattr(cli_env, "run_until", fake_run)
    code = cli_env.main(_until_argv(git_repo, "--prd", "P5"))
    assert code == 0 and seen[0]["prd"] == "P5" and seen[0]["line"] is None
    assert "drain" not in seen[0]
    planner = _FakeGB.made[0]
    assert planner.ledger.tools("add_to_drain") == [{"drain": "P5", "scope": "P5"}]


def test_a_prd_already_in_another_record_prints_joined_and_records_nothing(
        cli_env, monkeypatch, git_repo, capsys):
    """The ledger's FakeGB already holds P1 in drain `main`. `--prd P1` joins it."""
    seen = []
    monkeypatch.setattr(cli_env, "run_until",
                        lambda *a, **kw: seen.append(kw) or Report(ok=True, reason="idle", exit=0))
    code = cli_env.main(_until_argv(git_repo, "--prd", "P1"))
    err = capsys.readouterr().err
    assert code == 0, err
    assert "joined main" in err and "uninstall" not in err.lower()
    assert seen[0]["prd"] == "P1" and "drain" not in seen[0]
    assert _FakeGB.made[0].ledger.tools("add_to_drain") == []


def test_an_existing_prd_run_whose_record_is_refused_still_runs(cli_env, monkeypatch, git_repo):
    seen = []
    monkeypatch.setattr(cli_env, "run_until",
                        lambda *a, **kw: seen.append(kw) or Report(ok=True, reason="idle", exit=0))
    real_init = _FakeGB.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        self.ledger.refuse_add = "P5 has coverage gaps"

    monkeypatch.setattr(_FakeGB, "__init__", init)
    assert cli_env.main(_until_argv(git_repo, "--prd", "P5")) == 0
    assert seen and seen[0]["prd"] == "P5"


def test_a_one_scope_run_s_report_carries_no_drain_keys(git_repo, tmp_path, scripts, state):
    """Acceptance 2, through `run` itself: with no `drain` the loop reads no drain record,
    and its JSON is the JSON it printed before. (What a `--prd` / `--line` run asks and
    mints is pinned by the `test_until*` files, which this change leaves green.)"""
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace)
    reads: list = []
    real = DrainView.refresh
    DrainView.refresh = lambda self, p: reads.append(1) or real(self, p)
    try:
        result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                     api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                     workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=2)
    finally:
        DrainView.refresh = real
    out = result.as_json()
    assert out["reason"] == "idle" and reads == []
    assert not {"drain", "scopes", "drain_reads"} & set(out)


def test_service_install_drain_puts_drain_on_the_unit(git_repo):
    plan = service.make_plan(
        ["--drain", "main", "--repo", str(git_repo), "--server", "http://gb.invalid",
         "--project", "p", "--adapter", "claude"], kind="systemd", binary="/opt/gbfleet",
        name="drain-main")
    assert service._value_of(plan.until_args, "--drain") == "main"


@pytest.mark.parametrize("scope", [["--prd", "P1"], ["--line"], ["--line=GRPH-L1"]])
def test_a_unit_with_drain_and_a_scope_flag_is_refused(git_repo, scope):
    with pytest.raises(service.Refused, match="--drain"):
        service.make_plan(
            ["--drain", "main", *scope, "--repo", str(git_repo), "--server", "http://x",
             "--project", "p", "--adapter", "claude"], kind="systemd", binary="/opt/gbfleet")


def test_service_install_drain_flag_reaches_the_until_args(monkeypatch, git_repo, capsys):
    from gbfleet import cli

    captured = {}

    def fake_plan(rest, **kw):
        captured["rest"] = rest
        raise service.Refused("stop here")

    monkeypatch.setattr(service, "make_plan", fake_plan)
    code = cli.main(["service", "install", "--name", "d", "--drain", "main", "--",
                     "--repo", str(git_repo), "--server", "http://x", "--adapter", "claude"])
    assert code == 2
    assert captured["rest"][:2] == ["--drain", "main"]
