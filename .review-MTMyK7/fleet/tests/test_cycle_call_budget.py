"""A drain cycle has a call budget, and it does not read the project (GRPH-2615).

GRPH-2579's cross-project wait pass called `get_item_details` for every open item in the
project on `--line` and `--drain` runs: about 160 reads at 7.5 s each, so the 600 s watchdog
killed every such run on gbfleet 0.18.75 (GRPH-2614). Its tests used a fake client holding a
handful of items that answered at once. None counted calls, none put items outside the run's
scope, and none ran `--line` or `--drain`.

These tests drive the real `until.run` loop for each run kind against one board: a few items
in the run's scope and `OUTSIDERS` open items outside it, on other PRDs, other lines and
neither. Every RPC is counted by tool and bucketed into the cycle it was made in, and two
things are asserted, with the counts and the item ids in the failure message:

- no RPC names an out-of-scope item (a per-item read, a write, a delegation);
- each cycle stays under `CYCLE_BASE + PER_IN_SCOPE * in_scope` calls, a ceiling that does
  not grow with the project.

A new per-cycle pass that walks the whole project fails both without a change here: it
either names out-of-scope ids, or its calls grow with `OUTSIDERS`.

Sabotage, against the base this was written on: restore the GRPH-2579 call
`note_cross_project_waits(wave, planner, prd=prd)` in `_loop` (prd is None on a line or
drain run). The `--line` and `--drain` cases fail, naming `get_item_details` and the
OUT- ids it read; the `--prd` case still passes.
"""
from __future__ import annotations

import json
from collections import Counter

import httpx
import pytest

from gbfleet import until, watchdog
from gbfleet.client import Graphban
from gbfleet.supervisor import Limits
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients, _mcp
from tests.test_until_drain_record import Board, Ledger, _drain_clients, _scope

P_IN, LINE = "GRPH-P1", "GRPH-L1"

#: Open items on the board that no run here is scoped to. The incident's project had ~160.
OUTSIDERS = 240

#: The ceiling on one cycle's RPCs: a fixed part for the cycle's own reads (roster, review
#: rows, divvy, record, links, the wait pass), plus a fixed part per in-scope item. Neither
#: term knows how many items the project holds. Measured on 2e5d88cd: the busiest cycle
#: was a `--line` run's exit cycle, 39 calls with 3 in scope; `--prd` peaked at 30 (3 in
#: scope) and `--drain` at 31 (6 in scope). The GRPH-2579 pass added ~120 to a line cycle.
CYCLE_BASE = 45
PER_IN_SCOPE = 3

#: What one call cost on the box the incident ran on (GRPH-2614: ~7.5 s per brief).
SECONDS_PER_CALL = 7.5

#: Startup (identify, base, seats, record) happens once per run, not per cycle.
STARTUP_BUDGET = 40

#: Arguments that name an item. Anything else (a status, a query, a scope) does not.
_ID_KEYS = {"id", "item", "item_id", "ids", "items", "a", "b", "seed"}


def _board_rows() -> list[dict]:
    """In-scope rows on `P_IN` and on `LINE`, then `OUTSIDERS` rows on neither."""
    rows: list[dict] = []
    for scope, key in (("prd_id", P_IN), ("line_id", LINE)):
        tag = "P" if scope == "prd_id" else "L"
        for suffix, status, waits in (("WAIT", "next", ["FAR-1"]),
                                      ("OPEN", "backlog", []),
                                      ("BUSY", "in_progress", [])):
            rows.append({"id": f"IN-{tag}-{suffix}", "status": status, "title": suffix,
                         "prd_id": key if scope == "prd_id" else None,
                         "line_id": key if scope == "line_id" else None,
                         "blocker": "", "tags": [], "_waits": waits})
    statuses = ("next", "backlog", "blocked", "in_progress")
    for i in range(OUTSIDERS):
        rows.append({
            "id": f"OUT-{i}",
            "status": statuses[i % len(statuses)],
            "title": f"outsider {i}",
            "prd_id": f"GRPH-PX{i % 7}" if i % 3 else None,
            "line_id": f"GRPH-LX{i % 3}" if i % 3 == 1 else None,
            "blocker": "",
            "tags": [],
            # A wait on every outsider: a pass that reads them also writes them.
            "_waits": [f"FAR-OUT-{i}"],
        })
    return rows


class Meter:
    """The project as the server holds it, and every RPC a run made, by cycle.

    `search_items` is answered from the board, filtered by the arguments the real server
    filters by (status, prd_id, line_id, scopes, tags, query) and paged by limit/offset. A
    search that names no scope returns the whole project, as the server does: that is how a
    pass with `prd=None` used to see every open item.
    """

    def __init__(self, in_scope: set[str]):
        self.rows = _board_rows()
        self.by_id = {row["id"]: row for row in self.rows}
        self.in_scope = in_scope
        self.cycle = 0
        #: (cycle, tool, args)
        self.calls: list[tuple[int, str, dict]] = []
        #: (cycle, tool, out-of-scope ids the call named)
        self.strays: list[tuple[int, str, list[str]]] = []
        #: cycle -> ids a listing returned (information, not a failure)
        self.listed: dict[int, Counter] = {}

    # -- the server's half ----------------------------------------------------------------

    def search(self, args: dict) -> dict:
        page = [row for row in self.rows if self._matches(row, args)]
        offset = int(args.get("offset") or 0)
        limit = int(args.get("limit") or 25)
        chunk = page[offset:offset + limit]
        out = []
        for row in chunk:
            shown = {k: v for k, v in row.items() if not k.startswith("_")}
            if args.get("cross_project_waits"):
                shown["cross_project_waits"] = list(row["_waits"])
            out.append(shown)
        self.listed.setdefault(self.cycle, Counter()).update(r["id"] for r in out)
        return {"results": out, "has_more": offset + limit < len(page), "total": len(page)}

    @staticmethod
    def _matches(row: dict, args: dict) -> bool:
        if args.get("status") and row["status"] != args["status"]:
            return False
        if args.get("prd_id") and row.get("prd_id") != args["prd_id"]:
            return False
        if args.get("line_id") and row.get("line_id") != args["line_id"]:
            return False
        if "scopes" in args:
            prds = {s.get("scope") for s in args["scopes"] or [] if s.get("kind") == "prd"}
            lines = {s.get("scope") for s in args["scopes"] or [] if s.get("kind") == "line"}
            if row.get("prd_id") not in prds and row.get("line_id") not in lines:
                return False
        if args.get("tags") and not set(args["tags"]) & set(row.get("tags") or []):
            return False
        if args.get("query") and str(args["query"]).lower() not in row["title"].lower():
            return False
        return True

    def details(self, item_id: str) -> dict:
        row = self.by_id[item_id]
        return {
            "id": item_id, "title": row["title"], "status": row["status"],
            "blocker": row["blocker"], "prd_id": row.get("prd_id"),
            "line_id": row.get("line_id"), "links": [],
            "brief": {"lane": {"value": "backend", "basis": []},
                      "tier": {"value": "cheap", "basis": "none"},
                      "text": row["title"], "cross_project_waits": list(row["_waits"])},
        }

    # -- the meter's half -----------------------------------------------------------------

    def record(self, tool: str, args: dict) -> None:
        self.calls.append((self.cycle, tool, args))
        named = sorted(i for i in _named_ids(args)
                       if i in self.by_id and i not in self.in_scope)
        if named:
            self.strays.append((self.cycle, tool, named))

    def per_cycle(self) -> dict[int, Counter]:
        out: dict[int, Counter] = {}
        for cycle, tool, _args in self.calls:
            out.setdefault(cycle, Counter())[tool] += 1
        return out

    def report(self) -> str:
        lines = [f"in scope: {sorted(self.in_scope)}"]
        for cycle, tools in sorted(self.per_cycle().items()):
            name = "startup" if cycle == 0 else f"cycle {cycle}"
            lines.append(f"{name}: {sum(tools.values())} calls {dict(sorted(tools.items()))}")
            outside = sorted(i for i in self.listed.get(cycle, ()) if i not in self.in_scope)
            if outside:
                lines.append(f"  listings returned {len(outside)} out-of-scope rows")
        by_tool: dict[str, set[str]] = {}
        for _cycle, tool, ids in self.strays:
            by_tool.setdefault(tool, set()).update(ids)
        for tool, ids in sorted(by_tool.items()):
            shown = sorted(ids, key=lambda i: (len(i), i))
            lines.append(f"out-of-scope ids named by {tool} ({len(ids)}): "
                         f"{shown[:20]}{' ...' if len(shown) > 20 else ''}")
        return "\n".join(lines)


def _named_ids(value, key: str | None = None):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _named_ids(v, k)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _named_ids(v, key)
    elif isinstance(value, str) and key in _ID_KEYS:
        yield value


def _metered(client: Graphban, meter: Meter) -> Graphban:
    """`client` with every MCP tool call counted and the board's reads answered."""
    inner = client.transport.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/mcp":
            return inner(request)
        try:
            body = json.loads(request.content)
        except ValueError:
            return inner(request)
        if body.get("method") != "tools/call":
            return inner(request)
        tool = body["params"]["name"]
        args = body["params"].get("arguments") or {}
        meter.record(tool, args)
        if tool == "search_items":
            return _mcp(meter.search(args), body["id"])
        if tool == "get_item_details" and args.get("id") in meter.by_id:
            return _mcp(meter.details(args["id"]), body["id"])
        if tool == "update_item" and args.get("id") in meter.by_id:
            row = meter.by_id[args["id"]]
            return _mcp({"id": row["id"], "status": args.get("status") or row["status"]},
                        body["id"])
        return inner(request)

    return Graphban("http://gb.invalid", KEY, allowed=client.allowed,
                    transport=httpx.MockTransport(handler))


def _count_cycles(monkeypatch, meter: Meter) -> None:
    """A cycle starts at its `watch_tick`, the loop's first act on the children."""
    real = until.watch_tick

    def tick(*a, **kw):
        meter.cycle += 1
        return real(*a, **kw)

    monkeypatch.setattr(until, "watch_tick", tick)


def _in_scope(kind: str) -> set[str]:
    rows = _board_rows()
    if kind == "prd":
        return {r["id"] for r in rows if r.get("prd_id") == P_IN}
    if kind == "line":
        return {r["id"] for r in rows if r.get("line_id") == LINE}
    return {r["id"] for r in rows if r.get("prd_id") == P_IN or r.get("line_id") == LINE}


def _drive(kind: str, git_repo, tmp_path, scripts, state, monkeypatch) -> Meter:
    meter = Meter(_in_scope(kind))
    _count_cycles(monkeypatch, meter)
    workspace = tmp_path / "ws"
    scope: dict = {}
    if kind == "drain":
        monkeypatch.setattr(until, "SCOPE_CHECK_SECONDS", 0.0)
        board = Board(Ledger([_scope(P_IN), _scope(LINE, "line")]), {})
        planner, supervisor = _drain_clients(workspace, board,
                                             maintenance_line={"id": LINE, "key": LINE})
        scope["drain"] = "main"
    else:
        planner, supervisor = _clients(workspace, maintenance_line={"id": LINE, "key": LINE})
        scope["prd" if kind == "prd" else "line"] = P_IN if kind == "prd" else LINE
    planner, supervisor = _metered(planner, meter), _metered(supervisor, meter)
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1), **scope)
    return meter


def test_the_budget_is_inside_the_watchdog_on_the_incident_s_latency():
    """The ceiling itself must fit: a cycle at the ceiling, at the measured per-call cost,
    finishes before the watchdog kills it. Raising the ceiling past that fails here."""
    in_scope = len(_in_scope("drain"))
    assert (CYCLE_BASE + PER_IN_SCOPE * in_scope) * SECONDS_PER_CALL < watchdog.STALL_AFTER_S
    # And the incident, read at the same price, does not.
    assert 160 * SECONDS_PER_CALL > watchdog.STALL_AFTER_S


@pytest.mark.parametrize("kind", ["prd", "line", "drain"])
def test_a_cycle_reads_only_its_scope_within_a_fixed_call_budget(
        kind, git_repo, tmp_path, scripts, state, monkeypatch):
    """Acceptance (GRPH-2615). One full `until` run of each kind against a board of
    `OUTSIDERS` open items outside its scope and six inside it.

    Sabotage: `note_cross_project_waits(wave, planner, prd=prd)` in `_loop` (the GRPH-2579
    pass) turns `line` and `drain` red on both assertions; `prd` stays green.
    """
    meter = _drive(kind, git_repo, tmp_path, scripts, state, monkeypatch)
    report = meter.report()
    cycles = meter.per_cycle()
    assert meter.cycle >= 1, "the loop never ran a cycle\n" + report
    assert not meter.strays, f"a {kind} run named items outside its scope\n" + report
    ceiling = CYCLE_BASE + PER_IN_SCOPE * len(meter.in_scope)
    over = {c: sum(t.values()) for c, t in cycles.items() if c and sum(t.values()) > ceiling}
    assert not over, (f"a {kind} cycle went over {ceiling} calls "
                      f"({CYCLE_BASE} + {PER_IN_SCOPE} x {len(meter.in_scope)} in scope): "
                      f"{over}\n" + report)
    startup = sum(cycles.get(0, Counter()).values())
    assert startup <= STARTUP_BUDGET, f"startup made {startup} calls\n" + report


def test_the_meter_sees_a_whole_project_pass(git_repo, tmp_path, scripts, state, monkeypatch):
    """The test above can fail. A pass added to every cycle that briefs each open item in
    the project, the shape of GRPH-2579's, is caught on a `--line` run by both checks."""
    real = until.note_removed_links

    def walks_the_project(wave, client):
        real(wave, client)
        got = client.call("search_items", status="next", fields="full", limit=500)
        for row in got.get("results") or []:
            client.call("get_item_details", id=row["id"])

    monkeypatch.setattr(until, "note_removed_links", walks_the_project)
    meter = _drive("line", git_repo, tmp_path, scripts, state, monkeypatch)
    assert any(tool == "get_item_details" for _c, tool, _ids in meter.strays)
    ceiling = CYCLE_BASE + PER_IN_SCOPE * len(meter.in_scope)
    assert any(sum(t.values()) > ceiling for c, t in meter.per_cycle().items() if c)
    assert "out-of-scope ids named by get_item_details" in meter.report()
