"""A finished scope leaves the drain and a notice says so; the drain runs on (GRPH-2399).

PRD GRPH-P122 "Completion and notices": when a scope has nothing ready, nothing unsigned and
no live lease, it leaves the drain on its own and a notice says so, the same as a single-PRD
drain ending today. The drain keeps running for its other scopes. A drain with no scopes
idles: it does not exit non-zero, and nothing unloads it. The drain run reports each scope's
completion and any stall.

`scope_state` is the pure half; `drain_scope_pass` is driven against a fake ledger; the
acceptance drives the real `until.run` loop through `test_until_drain_record`'s mock server.
"""
from __future__ import annotations

import json

import httpx

from gbfleet import drain_outcome as outcome
from gbfleet import service, until
from gbfleet.client import Graphban, ToolFailed
from gbfleet.drain_outcome import OpenItem, scope_state
from gbfleet.supervisor import Limits, Wave
from gbfleet.until import DrainView, ScopeWatch, drain_scope_pass, run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _mcp
from tests.test_until_drain_record import LINE, P1, P2, Board, Ledger, _drain_clients, _scope


# ---- the classifier --------------------------------------------------------------------------

def test_every_build_item_done_is_drained():
    assert scope_state([OpenItem("A", "done"), OpenItem("W", "next", walk=True)]).state \
        == outcome.DRAINED


def test_a_closed_prd_is_drained_whatever_is_open():
    assert scope_state([OpenItem("A", "next", ready=True)], closed=True).state == outcome.DRAINED


def test_a_ready_item_a_live_lease_unsigned_review_or_our_seat_is_working():
    for item in (OpenItem("A", "next", ready=True), OpenItem("A", "in_progress", live=True),
                 OpenItem("A", "review")):
        assert scope_state([OpenItem("D", "done"), item]).state == outcome.WORKING, item
    assert scope_state([OpenItem("A", "backlog")], seated=True).state == outcome.WORKING


def test_open_items_nobody_can_move_are_a_stall_named_item_by_item():
    found = scope_state([OpenItem("A", "backlog", blocker="needs a key"),
                         OpenItem("B", "next", ready=True)],
                        delegate_refused=[{"item": "B", "reason": "reach"}])
    assert found.state == outcome.STALLED
    assert found.reasons == {"A": "not ready: backlog: needs a key",
                             "B": "delegate refused: reach"}


def test_a_parked_item_is_a_stall_not_a_finish():
    """As a single-PRD drain: a person wait is reported, never read as done."""
    assert scope_state([OpenItem("A", "blocked", parked=True)]).state == outcome.STALLED


# ---- one pass over the record ----------------------------------------------------------------

class Fake(Ledger):
    """`Ledger`, plus the reads and the notice post a scope pass makes."""

    def __init__(self, scopes, items: dict[str, list[dict]], status=None):
        super().__init__(scopes)
        self.items = items
        self.status = dict(status or {})
        self.notices: list[dict] = []
        self.refuse_remove = False
        self.changed = True

    def call(self, tool, /, **kw):
        if tool == "search_items":
            self.calls.append((tool, kw))
            return {"results": list(self.items.get(kw.get("prd_id"), []))}
        if tool == "get_prd":
            self.calls.append((tool, kw))
            return {"id": kw["prd_id"], "status": self.status.get(kw["prd_id"], "approved")}
        if tool == "get_item_details":
            return {"id": kw["id"], "links": []}
        if tool == "remove_from_drain" and self.refuse_remove:
            self.calls.append((tool, kw))
            raise ToolFailed("remove_from_drain", "validation", "refused")
        return super().call(tool, **kw)

    def post_drain_notice(self, **payload):
        self.notices.append(payload)
        return {"changed": self.changed}


def _view(fake: Fake) -> DrainView:
    view = DrainView(ref="main")
    view.refresh(fake)
    return view


DONE = [{"id": "GRPH-1", "status": "done"}]
READY = [{"id": "GRPH-2", "status": "next"}]
STUCK = [{"id": "GRPH-3", "status": "backlog", "blocker": "waits on a person"}]


def test_a_finished_scope_leaves_the_record_and_its_notice_names_the_drain():
    """Sabotage: skip the `remove_from_drain` call; P1 is still in the record."""
    fake = Fake([_scope(P1), _scope(P2)], {P1: DONE, P2: READY})
    view = _view(fake)
    hooked: list[dict] = []
    left = drain_scope_pass(fake, view, Wave(), view.watch, on_notice=hooked.append, now=0)
    assert left == [P1] and view.watch.left == [P1]
    assert fake.holder(P1) is None and fake.holder(P2) == "main"
    assert view.keys("prd") == {P2}
    drained = [n for n in fake.notices if n["outcome"] == "drained"]
    assert drained == [{"prd": P1, "outcome": "drained", "open_items": [], "drain": "main",
                        "held": []}]
    assert [h["prd"] for h in hooked] == [P1]


def test_a_working_scope_stays_and_posts_working_once_per_run():
    fake = Fake([_scope(P2)], {P2: READY})
    view = _view(fake)
    for t in (0, 100, 200):
        assert drain_scope_pass(fake, view, Wave(), view.watch, now=t) == []
    assert fake.holder(P2) == "main"
    assert [n["outcome"] for n in fake.notices] == ["working"]


def test_a_stalled_scope_stays_in_the_drain_and_says_why():
    """Sabotage: treat `stalled` as finished; P1 leaves the drain with a blocked item."""
    fake = Fake([_scope(P1)], {P1: DONE + STUCK})
    view = _view(fake)
    hooked: list[dict] = []
    assert drain_scope_pass(fake, view, Wave(), view.watch, on_notice=hooked.append,
                            now=0) == []
    assert fake.holder(P1) == "main"
    [notice] = fake.notices
    assert notice["outcome"] == "stalled" and notice["drain"] == "main"
    assert notice["open_items"] == [{"item": "GRPH-3",
                                     "reason": "not ready: backlog: waits on a person"}]
    assert [h["outcome"] for h in hooked] == ["stalled"]


def test_a_scope_a_seat_of_ours_is_on_does_not_leave():
    fake = Fake([_scope(P1)], {P1: STUCK})
    view = _view(fake)
    drain_scope_pass(fake, view, Wave(), view.watch, seated={P1}, now=0)
    assert fake.holder(P1) == "main" and [n["outcome"] for n in fake.notices] == ["working"]


def test_a_finished_scope_whose_merge_is_still_landing_stays_until_it_lands():
    """The Merger merges only the record's scopes: leaving first would strand the PR.

    Sabotage: drop the `merging` check; P1 leaves with GRPH-1 still in `watching`."""
    fake = Fake([_scope(P1)], {P1: DONE})
    view = _view(fake)
    assert drain_scope_pass(fake, view, Wave(), view.watch, merging={"GRPH-1"}, now=0) == []
    assert fake.holder(P1) == "main" and fake.notices == []
    assert drain_scope_pass(fake, view, Wave(), view.watch, now=0, force=True) == [P1]


def test_a_closed_prd_leaves():
    fake = Fake([_scope(P1)], {P1: READY}, status={P1: "closed"})
    view = _view(fake)
    assert drain_scope_pass(fake, view, Wave(), view.watch, now=0) == [P1]


def test_a_refused_removal_is_not_said_as_gone():
    fake = Fake([_scope(P1)], {P1: DONE})
    fake.refuse_remove = True
    view = _view(fake)
    assert drain_scope_pass(fake, view, Wave(), view.watch, now=0) == []
    assert view.keys("prd") == {P1} and fake.notices == [] and view.watch.left == []


def test_an_empty_or_failed_listing_is_unknown_not_finished():
    fake = Fake([_scope(P1)], {P1: []})
    view = _view(fake)
    assert drain_scope_pass(fake, view, Wave(), view.watch, now=0) == []
    assert fake.holder(P1) == "main" and fake.notices == []


def test_a_line_never_leaves_and_posts_only_its_held_set():
    """GRPH-3118: a line reports the drain's held set, never a drained or stalled outcome."""
    fake = Fake([_scope(LINE, "line")], {})
    view = _view(fake)
    wave = Wave()
    assert drain_scope_pass(fake, view, wave, view.watch, now=0) == []
    assert drain_scope_pass(fake, view, wave, view.watch, now=0, force=True) == []
    assert fake.holder(LINE) == "main"
    assert fake.tools("search_items") == []
    assert fake.notices == [{"line": LINE, "outcome": "working", "open_items": [],
                             "drain": "main", "held": []}]


def test_a_pass_is_throttled_unless_forced():
    fake = Fake([_scope(P2)], {P2: READY})
    view = _view(fake)
    watch = ScopeWatch(every=60)
    drain_scope_pass(fake, view, Wave(), watch, now=0)
    drain_scope_pass(fake, view, Wave(), watch, now=30)
    assert len(fake.tools("search_items")) == 1
    drain_scope_pass(fake, view, Wave(), watch, now=30, force=True)
    drain_scope_pass(fake, view, Wave(), watch, now=91)
    assert len(fake.tools("search_items")) == 3


# ---- the acceptance: the real loop -----------------------------------------------------------

def _with_scope_reads(planner: Graphban, board: Board, items: dict[str, list[dict]],
                      notices: list[dict]) -> Graphban:
    """The planner `_drain_clients` built, plus a PRD's item listing and the notice route."""
    inner = planner.transport.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/drain-notices":
            body = json.loads(request.content)
            notices.append(body)
            return httpx.Response(200, json={"prd": body.get("prd"), "changed": True})
        try:
            body = json.loads(request.content)
        except ValueError:
            return inner(request)
        if body.get("method") == "tools/call":
            tool = body["params"]["name"]
            args = body["params"].get("arguments") or {}
            if tool == "search_items" and args.get("prd_id") and not args.get("status"):
                return _mcp({"results": list(items.get(args["prd_id"], []))}, body["id"])
            if tool == "remove_from_drain":
                board.ledger.remove(args["drain"], args["scope"])
                return _mcp({"scopes": board.ledger.drains[args["drain"]]}, body["id"])
        return inner(request)

    return Graphban("http://gb.invalid", KEY, allowed=planner.allowed,
                    transport=httpx.MockTransport(handler))


def _run(git_repo, tmp_path, scripts, state, board, items, notices, monkeypatch,
         delegations=None, **kw):
    monkeypatch.setattr(until, "SCOPE_CHECK_SECONDS", 0.0)
    workspace = tmp_path / "ws"
    planner, supervisor = _drain_clients(workspace, board, delegations=delegations)
    planner = _with_scope_reads(planner, board, items, notices)
    return run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
               api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
               workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
               limits=Limits(max_workers=1), drain="main", **kw)


def test_a_finished_scope_leaves_while_the_drain_runs_on_for_the_other(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Acceptance. P1's items are all done; P2 has a ready item. In ONE run P1 leaves the
    record and its `drained` notice names the drain, while P2's item is still seated by the
    same run — the drain did not stop when P1 finished.

    Sabotage: drop the `_scope_pass()` call at the top of the cycle; P1 is still in the record
    when GRPH-2 is delegated (it leaves only at the exit pass).
    """
    ledger = Ledger([_scope(P1), _scope(P2)])
    board = Board(ledger, {"GRPH-2": {"prd_id": P2}})
    items = {P1: [{"id": "GRPH-1", "status": "done", "prd_id": P1}],
             P2: [{"id": "GRPH-2", "status": "next", "prd_id": P2}]}
    notices: list[dict] = []
    delegations: list[dict] = []
    record_at_delegate: list[str | None] = []
    board.on_delegate = lambda args: record_at_delegate.append(ledger.holder(P1))
    result = _run(git_repo, tmp_path, scripts, state, board, items, notices, monkeypatch,
                  delegations=delegations)
    out = result.as_json()
    assert [(d["id"], d.get("scope")) for d in delegations] == [("GRPH-2", P2)]
    assert record_at_delegate == [None], "P1 had already left when P2 was seated"
    assert out["scopes_left"] == [P1]
    assert [s["scope"] for s in out["scopes"]] == [P2]
    assert ledger.holder(P2) == "main"
    drained = [n for n in notices if n["outcome"] == "drained"]
    assert [(n["prd"], n["drain"]) for n in drained] == [(P1, "main")]
    assert not any(n["prd"] == P2 and n["outcome"] == "drained" for n in notices)


def test_a_drain_whose_last_scope_left_idles_and_is_never_unloaded(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """No scopes left: the run ends `idle`, exit 0, and nothing stops the service restarting
    it — it waits for the next `add_to_drain`.

    Sabotage: call `service.stop_restarting` when the record empties; the test sees it."""
    stopped: list = []
    monkeypatch.setattr(service, "stop_restarting", lambda *a, **kw: stopped.append(a))
    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "main")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "300")
    ledger = Ledger([_scope(P1)])
    board = Board(ledger, {})
    items = {P1: [{"id": "GRPH-1", "status": "done", "prd_id": P1}]}
    notices: list[dict] = []
    result = _run(git_repo, tmp_path, scripts, state, board, items, notices, monkeypatch)
    out = result.as_json()
    assert (out["reason"], out["exit"], out["scopes"], out["scopes_left"]) == (
        "idle", 0, [], [P1])
    assert ledger.drains == {"main": []}, "the drain record itself stays"
    assert stopped == []


def test_a_drain_with_no_scopes_at_all_idles_and_asks_nothing(
        git_repo, tmp_path, scripts, state, monkeypatch):
    ledger = Ledger([])
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}})
    notices: list[dict] = []
    result = _run(git_repo, tmp_path, scripts, state, board, {}, notices, monkeypatch)
    out = result.as_json()
    assert (out["reason"], out["exit"], out["scopes_left"]) == ("idle", 0, [])
    assert notices == []


class _SharedCluster(Board):
    """One cluster holding every item: P1's and P2's items share files."""

    def clusters(self) -> list[dict]:
        rows = [i for i in self.items if i not in self.taken]
        return [{"items": rows, "claimable": rows}] if rows else []


def test_a_scope_that_left_is_not_seated_in_the_cycle_it_left(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """P1's build work is done and only a planner's walk is still `next`, in one cluster with
    P2's ready item. P1 leaves at the top of the cycle; the seat that cycle mints is for P2's
    item — the cycle's owner map (GRPH-2410) is made again for the scopes that stayed.

    Sabotage: keep the owner map built before the scope pass; GRPH-W, an item of the scope
    that just left, is the cluster's first member and is delegated.
    """
    ledger = Ledger([_scope(P1), _scope(P2)])
    board = _SharedCluster(ledger, {"GRPH-W": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    items = {P1: [{"id": "GRPH-1", "status": "done", "prd_id": P1},
                  {"id": "GRPH-W", "status": "next", "prd_id": P1, "tags": ["walk"]}],
             P2: [{"id": "GRPH-2", "status": "next", "prd_id": P2}]}
    notices: list[dict] = []
    delegations: list[dict] = []
    result = _run(git_repo, tmp_path, scripts, state, board, items, notices, monkeypatch,
                  delegations=delegations)
    assert result.as_json()["scopes_left"] == [P1]
    assert [(d["id"], d.get("scope")) for d in delegations] == [("GRPH-2", P2)]
