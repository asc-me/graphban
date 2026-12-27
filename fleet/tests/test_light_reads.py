"""A supervisor asks for the cheap form of a read, once per tick (GRPH-2791).

Measured on 2026-12-23: 13 drains made ~8,000 `get_item_details` and `fleet_status` calls an
hour, and each rebuilt the server's whole measured matrix (~3-5 s) for a brief or a matrix
nothing opened. The server has had the opt-outs since GRPH-2639 and GRPH-2301; gbfleet sent
neither. The same item was also read again within a minute 1,421 times.

`_Box` is a fake server that records every call's arguments and charges a fixed price for a
brief and for a roster with the matrix in it. `_drive` runs the real `until.run` against it:
one build child stays alive while two rows sit in review (one claimed, one withheld on a
dependency), and an item signed off meanwhile is merged.

Sabotage, run by hand and by the tests below:
- drop the client's default (`light_reads=False`): `heavy` names the calls;
- drop the tick reuse (`TickReads.get` answers None): `repeats` names the second reads.
"""
from __future__ import annotations

import copy
import json
import os
import time
from collections import Counter

import httpx
import pytest

from gbfleet import client as client_mod
from gbfleet import supervisor as sup
from gbfleet import until as until_mod
from gbfleet.client import Graphban, TickReads, share_reads
from gbfleet.until import run
from gbfleet.until_review import ReviewBlockers, review_refusal

from tests.test_propose import REVIEWED, _Forge
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients, _error, _mcp
from tests.test_until_merge import BRANCH, URL, _signed_off, _wire

PRD = "GRPH-P1"

#: Seconds the fake charges. A brief and a full roster each build the measured matrix.
BRIEF_S = 4.5
MATRIX_S = 3.3
LIGHT_S = 0.05


class _Clock:
    """`time`, with a `perf_counter` only the fake server moves. `server_s` is read off it."""

    def __init__(self) -> None:
        self.now = 0.0

    def perf_counter(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class _Box:
    """The project as the server holds it, and every MCP call the run made, by tick."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.tick: int | str = 0
        #: True while a spawn waits for its child to appear on the roster. That is a poll
        #: for a change, not a second reader of the same answer.
        self.registering = False
        #: (tick, registering, tool, args), in order.
        self.calls: list[tuple] = []
        self.items: dict[str, dict] = {
            "BUILD": self._row("BUILD", "next", touchpoints=["feature.py"]),
            "HELD": self._row("HELD", "review", review_claimed_by="GRPH-A9"),
            "WAITS": self._row("WAITS", "review", blocked_by=["DEP-OPEN"]),
            "LANDS": {**_signed_off("LANDS", line=""), "prd_id": PRD, "status": "in_progress"},
        }

    @staticmethod
    def _row(key: str, status: str, **kw) -> dict:
        return {"id": key, "title": key, "status": status, "prd_id": PRD, "line_id": "",
                "blocker": "", "tags": [], "evidence": [], "touchpoints": [], "branch": "",
                "links": [], "review_claimed_by": "", "blocked_by": [], **kw}

    def answer(self, tool: str, args: dict, rid: int, inner):
        self.calls.append((self.tick, self.registering, tool, dict(args)))
        self.clock.now += LIGHT_S
        if tool == "get_item_details":
            row = self.items.get(str(args.get("id")))
            if row is None:
                return _error("not_found", "no such item", rid)
            # The real reply has no top-level `blocked_by`: only the brief says it.
            out = {k: copy.deepcopy(v) for k, v in row.items() if k != "blocked_by"}
            if args.get("include_brief") is not False:
                self.clock.now += BRIEF_S
                out["brief"] = {"lane": {"value": "backend"}, "tier": {"value": "cheap"},
                                "text": "seed", "blocked_by": list(row.get("blocked_by") or []),
                                "cross_project_waits": []}
            return _mcp(out, rid)
        if tool == "fleet_status":
            got = json.loads(inner().content)["result"]["structuredContent"]
            got.update({"release_ref": {"ref": None, "source": "unmeasured"}, "drains": [],
                        "requeued": [], "presence_ttl_seconds": 150})
            if args.get("view") != "roster":
                self.clock.now += MATRIX_S
                got.update({"measured": {}, "routing_guidance": "", "probe_suggestions": []})
            return _mcp(got, rid)
        if tool == "search_items":
            return _mcp({"results": self._search(args)}, rid)
        if tool == "update_item":
            row = self.items[args["id"]]
            row["evidence"] = [*row["evidence"], *(args.get("evidence") or [])]
            row.update({k: args[k] for k in ("status", "blocker") if k in args})
            return _mcp({"id": args["id"], "status": row["status"]}, rid)
        if tool == "delegate" and not args.get("withdraw"):
            self.items[args["id"]]["status"] = "in_progress"
        if tool == "collision_clusters":
            if args.get("prd_id") != PRD:  # the start-up probe that the filter is honoured
                return _mcp({"clusters": [], "total": 0}, rid)
            held = [{"items": [], "held_by": ["review"], "held_because": [
                        {"reserved": "review", "by": by, "live_holder": None, "held": []}]}
                    for by in ("HELD", "WAITS") if self.items[by]["status"] == "review"]
            free = [{"items": ["BUILD"]}] if self.items["BUILD"]["status"] == "next" else []
            return _mcp({"clusters": free + held, "total": len(free + held)}, rid)
        if tool == "related_work":
            return _mcp({"results": []}, rid)
        return inner()

    def _search(self, args: dict) -> list[dict]:
        wanted = [args["status"]] if args.get("status") else args.get("statuses")
        rows = [r for r in self.items.values()
                if (not wanted or r["status"] in wanted)
                and (not args.get("prd_id") or r.get("prd_id") == args["prd_id"])
                and not args.get("tags") and not args.get("query")]
        if args.get("hold"):
            return [{k: r.get(k) or ([] if k == "blocked_by" else "") for k in
                     ("id", "status", "line_id", "review_claimed_by", "blocked_by")}
                    for r in rows]
        return [{k: copy.deepcopy(v) for k, v in r.items() if k != "blocked_by"} for r in rows]

    # -- what the tests read --------------------------------------------------------------

    def heavy(self) -> list[tuple]:
        """Every call that made the server build the matrix."""
        return [(tick, tool, args) for tick, _reg, tool, args in self.calls
                if (tool == "get_item_details" and args.get("include_brief") is not False)
                or (tool == "fleet_status" and args.get("view") != "roster")]

    def repeats(self) -> list[tuple]:
        """Reads of something the same tick had already read, with no write to it between."""
        out, seen, tick_now = [], set(), None
        for tick, registering, tool, args in self.calls:
            if tick != tick_now:
                seen, tick_now = set(), tick
            if not isinstance(tick, int) or tick == 0 or registering:
                continue
            if tool in ("update_item", "delegate", "bounce", "release_item",
                        "post_observation"):
                seen.discard(("get_item_details", args.get("id")))
            if tool not in ("get_item_details", "fleet_status"):
                continue
            key = (tool, args.get("id"))
            if key in seen:
                out.append((tick, tool, args))
            seen.add(key)
        return out

    def report(self) -> str:
        ticks = sorted({t for t, *_ in self.calls if isinstance(t, int)})
        lines = [f"{len(ticks)} ticks, {self.clock.now:.1f}s of server time"]
        for tool in ("get_item_details", "fleet_status", "search_items"):
            lines.append(f"  {tool}: {sum(1 for c in self.calls if c[2] == tool)}")
        lines.append(f"  built the matrix: {len(self.heavy())}")
        for tick in ticks:
            made = Counter(c[2] for c in self.calls if c[0] == tick)
            lines.append(f"  tick {tick}: {dict(sorted(made.items()))}")
        return "\n".join(lines)


def _through(client: Graphban, box: _Box) -> Graphban:
    """`client` with its MCP tool calls answered by `box`."""
    inner = client.transport.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == client_mod.MERGER_LEASE_PATH:
            return httpx.Response(200, json={"held": True, "in_drain": False, "drain": None})
        if request.url.path != "/api/mcp":
            # An observation about an item is a write to it: the row read before is old.
            sent = json.loads(request.content or b"{}")
            if isinstance(sent, dict) and sent.get("item_id"):
                box.calls.append((box.tick, box.registering, "post_observation",
                                  {"id": sent["item_id"]}))
            return inner(request)
        body = json.loads(request.content)
        if body.get("method") != "tools/call":
            return inner(request)
        return box.answer(body["params"]["name"], body["params"].get("arguments") or {},
                          body["id"], lambda: inner(request))

    return Graphban("http://gb.invalid", KEY, allowed=client.allowed,
                    transport=httpx.MockTransport(handler))


def _drive(git_repo, tmp_path, scripts, state, monkeypatch, *, light: bool = True):
    """One run: a live build child, two review rows, and a merge while the child lives."""
    clock = _Clock()
    monkeypatch.setattr(client_mod, "time", clock)
    box = _Box(clock)
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["dep.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    monkeypatch.setattr(sup, "MERGE_RECHECK_S", 0)
    events: list[tuple[str, dict]] = []
    emit = until_mod.observe.emit
    monkeypatch.setattr(until_mod.observe, "emit",
                        lambda kind, **kw: (events.append((kind, kw)), emit(kind, **kw)))

    real_tick, real_wait = until_mod.watch_tick, sup.await_registration
    real_stop = until_mod._stop_children_holding_nothing

    def tick(*a, **kw):
        box.tick = (box.tick if isinstance(box.tick, int) else 0) + 1
        return real_tick(*a, **kw)

    def wait(*a, **kw):
        box.registering = True
        try:
            return real_wait(*a, **kw)
        finally:
            box.registering = False

    def leaving(*a, **kw):
        box.tick = "exit"
        return real_stop(*a, **kw)

    monkeypatch.setattr(until_mod, "watch_tick", tick)
    monkeypatch.setattr(sup, "await_registration", wait)
    monkeypatch.setattr(until_mod, "_stop_children_holding_nothing", leaving)

    holdings = [{"id": "BUILD", "phase": "building"}]
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, agent_holdings=holdings)
    planner, supervisor = _through(planner, box), _through(supervisor, box)
    planner.light_reads = supervisor.light_reads = light

    release = scripts["works_until_released"].parent / "release"
    polls = {"n": 0, "live": 0}

    def sleep(_):
        polls["n"] += 1
        assert polls["n"] < 200, "the loop did not finish\n" + box.report()
        if polls["n"] == 2:
            box.items["LANDS"]["status"] = "done"  # signed off while the child is running
        if polls["n"] == 6:
            polls["live"] = box.tick
            for row in box.items.values():
                row["status"] = "done"
            holdings.clear()
            release.write_text("", encoding="utf-8")
        if polls["n"] > 6:
            time.sleep(0.05)

    result = run(git_repo, _factory(scripts, "works_until_released"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=sleep, empty_ticks=3, prd=PRD, merge=True,
        limits=sup.Limits(max_workers=1, max_children=2))
    assert "pr merge" in forge.verbs(), f"nothing merged: {result}\n" + box.report()
    cycle = [kw for kind, kw in events if kind == "cycle" and "server_s" in kw]
    if os.environ.get("GBFLEET_READ_COST"):
        print(f"\ncycle server_s={cycle and cycle[0]['server_s']}\n{box.report()}")
    return box, polls["live"], cycle


def _expected_heavy(box: _Box) -> list[tuple]:
    """The reads that are for the matrix: the routing read at the start of the cycle, and the
    seed's brief (lane, tier, dependencies) in the tick that delegates it."""
    delegating = {c[0] for c in box.calls if c[2] == "delegate"}
    return [(t, tool, a) for t, tool, a in box.heavy()
            if (tool == "fleet_status" and t == 0)
            or (tool == "get_item_details" and a.get("id") == "BUILD" and t in delegating)
            or (tool == "get_item_details" and a.get("id") == "BUILD" and t == 1)]


def test_a_cycle_builds_the_matrix_only_where_it_is_read(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Review holds, a live child and a merge: none of them asks for a brief or a matrix."""
    box, live, cycle = _drive(git_repo, tmp_path, scripts, state, monkeypatch)
    assert live >= 4, "the child was not live across ticks\n" + box.report()
    stray = [c for c in box.heavy() if c not in _expected_heavy(box)]
    assert not stray, f"read the matrix for nothing: {stray}\n" + box.report()
    assert sum(1 for c in box.heavy() if c[1] == "fleet_status") == 1, box.heavy()
    # Every read says so itself: an omitted argument is the server's expensive default.
    for _t, _r, tool, args in box.calls:
        if tool == "get_item_details":
            assert "include_brief" in args, args
        if tool == "fleet_status":
            assert args.get("view") in ("roster", "lean"), args
    assert len(cycle) == 1


def test_a_tick_reads_the_roster_once_and_each_item_once(
        git_repo, tmp_path, scripts, state, monkeypatch):
    box, _live, _cycle = _drive(git_repo, tmp_path, scripts, state, monkeypatch)
    assert not box.repeats(), f"read twice in one tick: {box.repeats()}\n" + box.report()
    # And each tick did ask: nothing is carried from one to the next.
    asked = {c[0] for c in box.calls if c[2] == "fleet_status" and isinstance(c[0], int)}
    ticks = {c[0] for c in box.calls if isinstance(c[0], int)}
    assert asked == ticks, box.report()


def test_the_withheld_review_row_is_still_withheld_without_a_brief(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """`WAITS` depends on unfinished work. The light row does not say so; the hold page does,
    and no reviewer is minted for it (GRPH-2426)."""
    box, live, _cycle = _drive(git_repo, tmp_path, scripts, state, monkeypatch)
    minted = [a for t, _r, tool, a in box.calls
              if tool == "mint_enrolment" and a.get("review_only")]
    assert not minted, minted


def test_without_the_default_the_first_check_names_the_call(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Sabotage: the client's default dropped."""
    box, _live, _cycle = _drive(git_repo, tmp_path, scripts, state, monkeypatch, light=False)
    stray = [c for c in box.heavy() if c not in _expected_heavy(box)]
    assert {tool for _t, tool, _a in stray} == {"get_item_details", "fleet_status"}


def test_without_the_reuse_the_second_check_names_the_reads(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Sabotage: the tick's answers dropped."""
    monkeypatch.setattr(TickReads, "get", lambda self, tool, arguments: None)
    box, _live, _cycle = _drive(git_repo, tmp_path, scripts, state, monkeypatch)
    assert {tool for _t, tool, _a in box.repeats()} == {"get_item_details", "fleet_status"}


# --- the cache on its own -----------------------------------------------------------------


class _Server:
    """Answers with a counter, so a reused reply is told apart from a second one."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.requeued: list[str] = []
        self.fail: set[str] = set()
        self.during = None

    def client(self, **kw) -> Graphban:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path != "/api/mcp":
                return httpx.Response(200, json={"ok": True})
            body = json.loads(request.content)
            tool, args = body["params"]["name"], body["params"].get("arguments") or {}
            self.calls.append((tool, args))
            if self.during is not None:
                self.during()
            if tool in self.fail:
                return _error("error", "no", body["id"])
            return _mcp({"n": len(self.calls), "id": args.get("id"), "status": "next",
                         "requeued": list(self.requeued)}, body["id"])

        return Graphban("http://gb.invalid", KEY, transport=httpx.MockTransport(handler),
                        allowed=frozenset({"get_item_details", "fleet_status", "update_item",
                                           "delegate", "bounce", "release_item", "sign_off",
                                           "search_items", "retire_wave"}), **kw)


def _read(client: Graphban, item: str = "A", **kw) -> int:
    return client.call("get_item_details", id=item, **kw)["n"]


def test_outside_a_tick_every_read_asks_the_server():
    client = _Server().client()
    assert _read(client) != _read(client)
    client.reads.begin()
    assert _read(client) == _read(client)
    client.reads.end()
    assert _read(client) != _read(client)


def test_nothing_is_reused_across_ticks():
    client = _Server().client()
    client.reads.begin()
    item, roster = _read(client), client.fleet_status()["n"]
    client.reads.begin()
    assert _read(client) != item
    assert client.fleet_status()["n"] != roster


@pytest.mark.parametrize("tool", ["update_item", "delegate", "bounce", "release_item",
                                  "sign_off"])
def test_a_write_drops_that_item_and_no_other(tool):
    client = _Server().client()
    client.reads.begin()
    a, b, roster = _read(client, "A"), _read(client, "B"), client.fleet_status()["n"]
    client.call(tool, id="A")
    assert _read(client, "A") != a
    assert _read(client, "B") == b
    assert client.fleet_status()["n"] == roster


def test_a_failed_write_drops_the_row_too():
    """A write that timed out may have landed."""
    server = _Server()
    client = server.client()
    client.reads.begin()
    before = _read(client)
    server.fail = {"update_item"}
    with pytest.raises(client_mod.ToolFailed):
        client.call("update_item", id="A")
    assert _read(client) != before


def test_a_light_row_never_answers_a_brief_and_a_brief_answers_both():
    client = _Server().client()
    client.reads.begin()
    light = _read(client)
    full = _read(client, include_brief=True)
    assert full != light
    assert _read(client) == full == _read(client, include_brief=True)


def test_a_failed_read_is_not_kept():
    server = _Server()
    client = server.client()
    client.reads.begin()
    server.fail = {"get_item_details"}
    with pytest.raises(client_mod.ToolFailed):
        _read(client)
    server.fail = set()
    assert _read(client)


def test_a_reader_that_edits_its_row_does_not_edit_the_next_readers():
    client = _Server().client()
    client.reads.begin()
    client.call("get_item_details", id="A")["status"] = "edited"
    client.call("get_item_details", id="A")["status"] = "edited"
    assert client.call("get_item_details", id="A")["status"] == "next"


def test_a_reply_that_crossed_a_write_is_not_kept():
    """The row was read before the write landed, so it is not an answer from after it."""
    server = _Server()
    client = server.client()
    client.reads.begin()
    server.during = lambda: client.reads.wrote("update_item", {"id": "A"})
    crossed = _read(client)
    server.during = None
    assert _read(client) != crossed


def test_a_claim_the_roster_read_cleared_is_read_again():
    """`fleet_status` runs the offline sweep: a row from before it shows the dead holder."""
    server = _Server()
    client = server.client()
    client.reads.begin()
    a, b = _read(client, "A"), _read(client, "B")
    server.requeued = ["A"]
    client.fleet_status()
    assert _read(client, "A") != a
    assert _read(client, "B") == b


def test_an_attempt_post_drops_briefs_and_an_observation_drops_its_item():
    client = _Server().client()
    client.reads.begin()
    light, full = _read(client, "A"), _read(client, "B", include_brief=True)
    client.post_attempt(enrolment_id="s1")
    assert _read(client, "A") == light
    assert _read(client, "B", include_brief=True) != full
    client.post_observation(item_id="A", kind="pr_opened")
    assert _read(client, "A") != light


def test_the_registration_poll_asks_the_server_each_time():
    """It waits for the roster to change, inside the tick that spawned the child."""
    client = _Server().client()
    client.reads.begin()
    partition = sup.Partition()
    first = sup._roster(client, partition)["n"]
    assert sup._roster(client, partition)["n"] == first
    assert sup._roster(client, partition, fresh=True)["n"] != first


def test_the_two_clients_of_a_run_share_a_tick_and_a_stranger_does_not():
    server = _Server()
    planner, supervisor, other = server.client(), server.client(), server.client(project_id="P2")
    share_reads(planner, supervisor, other).begin()
    assert planner.fleet_status()["n"] == supervisor.fleet_status()["n"]
    assert other.fleet_status()["n"] != planner.fleet_status()["n"]


def test_gbagent_reads_keep_the_brief():
    """The model's own `get_item_details` is what the brief is for."""
    from gbagent.coord import Coordinator

    assert Coordinator.connect("http://gb.invalid", KEY, "A").client.light_reads is False
    server = _Server()
    server.client(light_reads=False).call("get_item_details", id="A")
    assert server.calls == [("get_item_details", {"id": "A"})]


# --- `blocked_by` without a brief ---------------------------------------------------------


class _Planner:
    def __init__(self, page):
        self.page, self.calls = page, []

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "search_items":
            if isinstance(self.page, Exception):
                raise self.page
            return {"results": self.page}
        return {"id": kw["id"], "status": "review", "brief": {"blocked_by": ["DEP"]}}


def test_a_review_rows_dependencies_come_from_one_hold_page():
    planner = _Planner([{"id": "R1", "blocked_by": ["DEP"]}, {"id": "R2", "blocked_by": []}])
    blockers = ReviewBlockers(planner)
    assert "DEP" in review_refusal(blockers.onto({"id": "R1", "status": "review"}))
    assert review_refusal(blockers.onto({"id": "R2", "status": "review"})) == ""
    assert [t for t, _ in planner.calls] == ["search_items"]


@pytest.mark.parametrize("page", [
    [], [{"id": "R1", "status": "review"}],
    client_mod.ToolFailed("search_items", "validation", "does not take hold")])
def test_a_server_that_does_not_say_is_asked_for_the_brief(page):
    """An unread list is not "no blockers": that starts a reviewer the server refuses."""
    planner = _Planner(page)
    row = ReviewBlockers(planner).onto({"id": "R1", "status": "review"})
    assert "DEP" in review_refusal(row)
    assert planner.calls[-1] == ("get_item_details", {"id": "R1", "include_brief": True})


@pytest.mark.parametrize("row", [
    {"id": "R1", "status": "next"},
    {"id": "R1", "status": "review", "review_claimed_by": "GRPH-A9"},
    {"id": "R1", "status": "review", "review_refused": "same builder"},
    {"id": "R1", "status": "review", "blocked_by": []},
    {"id": "R1", "status": "review", "brief": {}}])
def test_a_row_nothing_would_read_the_list_of_asks_nothing(row):
    planner = _Planner([])
    assert ReviewBlockers(planner).onto(row) is row
    assert planner.calls == []
