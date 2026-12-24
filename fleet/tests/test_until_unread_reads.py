"""A read the server never answered is not "nothing ready" (GRPH-2816).

2026-12-23: a drain on an overloaded server exited `idle-with-waits` twice while GRPH-2724 sat
ready at `next`. Its dependency reads had timed out inside the scope pass, and no event said
why the item was left. The exit now names the read and the items, and every ready item a cycle
leaves has one `ready_item_left` event.

These drive the real `until.run` loop against `test_until_drain_record`'s mock server.

Sabotage: drop the `_missed(dep_id, exc)` call in `_dependencies_not_done`; the timed-out
dependency test exits `idle` again. Drop `ledger.report_left()` in `run`; every event
assertion goes red.
"""
from __future__ import annotations

import json

import httpx
import pytest

from gbfleet import observe, until
from gbfleet.client import Graphban, ServerUnreachable
from gbfleet.cycle_ledger import CycleLedger
from gbfleet.supervisor import Limits, Wave
from gbfleet.until import _finish, run

from tests.test_drain_scope_done import _with_scope_reads
from tests.test_supervisor import KEY, _factory
from tests.test_until import _mcp
from tests.test_until_drain_record import LINE, P1, Board, Ledger, _drain_clients, _scope

ITEM, DEP = "GRPH-2724", "GRPH-2700"


class Undivvied(Board):
    """The item is ready on its row and in no free cluster: `held` says who holds it, else
    the divvy leaves it out and says nothing."""

    held: list[str] | None = None

    def clusters(self) -> list[dict]:
        if self.held is None:
            return []
        return [{"items": [i], "claimable": [], "held_by": self.held, "review_unstaffed": True}
                for i in self.items]


def _run(git_repo, tmp_path, scripts, state, board, monkeypatch, *, fail=lambda tool, args: False,
         limits=None, delegations=None):
    """One drain cycle; `fail(tool, args)` makes that planner call time out."""
    monkeypatch.setattr(until, "SCOPE_CHECK_SECONDS", 0.0)
    planner, supervisor = _drain_clients(tmp_path / "ws", board, delegations=delegations)
    rows = {P1: [{"id": i, "status": "next", **row} for i, row in board.items.items()
                 if row.get("prd_id") == P1]}
    inner = _with_scope_reads(planner, board, rows, []).transport.handler

    def handler(request: httpx.Request) -> httpx.Response:
        try:
            body = json.loads(request.content)
        except ValueError:
            return inner(request)
        if body.get("method") == "tools/call":
            tool, args = body["params"]["name"], body["params"].get("arguments") or {}
            if fail(tool, args):
                raise httpx.ReadTimeout("timed out", request=request)
            if tool == "get_item_details" and args.get("id") == ITEM:
                return _mcp({"id": ITEM, "status": "next", "prd_id": P1, "links": [
                    {"type": "dependency", "a": ITEM, "b": DEP}]}, body["id"])
            if tool == "get_item_details" and args.get("id") == DEP:
                return _mcp({"id": DEP, "status": "done"}, body["id"])
        return inner(request)

    planner = Graphban("http://gb.invalid", KEY, allowed=planner.allowed,
                       transport=httpx.MockTransport(handler))
    events: list[tuple[str, dict]] = []
    with observe.listening(lambda event, fields: events.append((event, dict(fields)))):
        result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                     api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                     workspace=tmp_path / "ws", poll=0, sleep=lambda _: None, empty_ticks=3,
                     limits=limits or Limits(max_workers=1), drain="main")
    left = [(f["item"], f["detail"]) for e, f in events if e == "ready_item_left"]
    return result.as_json(), left


def _board(cls=Undivvied, **row) -> Board:
    row = row or {"prd_id": P1}
    scope = _scope(LINE, "line") if "line_id" in row else _scope(P1)
    return cls(Ledger([scope]), {ITEM: row})


def test_a_dependency_read_that_times_out_is_not_idle(
        git_repo, tmp_path, scripts, state, monkeypatch):
    out, left = _run(git_repo, tmp_path, scripts, state, _board(), monkeypatch,
                     fail=lambda tool, args: tool == "get_item_details" and args["id"] == DEP)
    assert (out["reason"], out["ok"], out["exit"]) == ("server_unreachable", False, 1)
    assert f"get_item_details({DEP})" in out["detail"] and ITEM in out["detail"]
    [row] = out["unread"]
    assert (row["read"], row["items"], row["scope"]) == (f"get_item_details({DEP})", [ITEM], P1)
    [(item, why)] = left
    assert item == ITEM and "unread" in why and DEP in why


def test_a_scope_listing_that_times_out_names_the_items_last_seen_ready(
        git_repo, tmp_path, scripts, state, monkeypatch):
    seen = {"n": 0}

    def fail(tool, args):
        if tool == "search_items" and args.get("prd_id") == P1 and not args.get("status"):
            seen["n"] += 1
            return seen["n"] > 1
        return False

    out, left = _run(git_repo, tmp_path, scripts, state, _board(), monkeypatch, fail=fail)
    assert out["reason"] == "server_unreachable"
    [row] = out["unread"]
    assert (row["read"], row["items"]) == ("search_items", [ITEM])
    assert [i for i, _ in left] == [ITEM]


def test_a_read_that_recovers_leaves_the_exit_idle_and_still_names_the_item(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """The control: the first pass times out, the exit's own pass reads. Not unreachable —
    and the item the divvy never offered is still named."""
    seen = {"n": 0}

    def fail(tool, args):
        if tool == "get_item_details" and args["id"] == DEP:
            seen["n"] += 1
            return seen["n"] == 1
        return False

    out, left = _run(git_repo, tmp_path, scripts, state, _board(), monkeypatch, fail=fail)
    assert seen["n"] > 1
    assert out["reason"] == "idle" and "unread" not in out
    [(item, why)] = left
    assert item == ITEM and "did not offer it" in why
    assert [r["item"] for r in out["left"]] == [ITEM]


@pytest.mark.parametrize("row", [{"prd_id": P1}, {"line_id": LINE}])
def test_a_held_cluster_is_named_per_item(
        git_repo, tmp_path, scripts, state, monkeypatch, row):
    """`review_unstaffed` clusters are held with no `contention` line at all. On a line scope
    too, which has no scope pass."""
    board = _board(**row)
    board.held = ["GRPH-A1"]
    _, left = _run(git_repo, tmp_path, scripts, state, board, monkeypatch)
    [(item, why)] = left
    assert item == ITEM and "held by GRPH-A1" in why


def test_no_slot_is_named(git_repo, tmp_path, scripts, state, monkeypatch):
    _, left = _run(git_repo, tmp_path, scripts, state, _board(Board), monkeypatch,
                   limits=Limits(max_workers=0))
    [(item, why)] = left
    assert item == ITEM and "no slot" in why


def test_a_delegate_call_that_times_out_is_not_idle(
        git_repo, tmp_path, scripts, state, monkeypatch):
    out, left = _run(git_repo, tmp_path, scripts, state, _board(Board), monkeypatch,
                     fail=lambda tool, args: tool == "delegate")
    assert out["reason"] == "server_unreachable"
    assert f"delegate({ITEM})" in out["detail"]
    [(item, why)] = left
    assert item == ITEM and "delegate_refused" in why


def test_a_delegated_item_is_not_reported_left(
        git_repo, tmp_path, scripts, state, monkeypatch):
    delegations: list[dict] = []
    _, left = _run(git_repo, tmp_path, scripts, state, _board(Board), monkeypatch,
                   delegations=delegations)
    assert [d["id"] for d in delegations] == [ITEM]
    assert left == []


# ---- a one-scope `--prd` exit, and the ledger on its own -------------------------------------

class Down:
    """A PRD whose one ready item has a dependency nobody could read."""

    def __init__(self, extra=()):
        self.extra = list(extra)

    def call(self, tool, /, **kw):
        if tool == "search_items":
            return {"results": [{"id": ITEM, "status": "next"}, *self.extra]}
        if tool == "get_item_details":
            raise ServerUnreachable("timed out", tool=tool)
        return {}

    def post_drain_notice(self, **_):
        return {"changed": False}


def _exit(server):
    return _finish(Wave(), "idle-with-waits", 0, 0, server, review=[], waits=["w"],
                   outside=[], prd=P1)


def test_a_prd_exit_over_an_unread_dependency_is_unreachable():
    report = _exit(Down())
    assert (report.reason, report.exit, report.stuck) == ("server_unreachable", 1, None)
    assert ITEM in report.detail


def test_a_prd_with_another_item_that_was_read_and_is_stuck_stays_stuck():
    report = _exit(Down([{"id": "GRPH-9", "status": "backlog", "blocker": "a person"}]))
    assert report.reason == "stuck"
    assert report.as_json()["unread"][0]["items"] == [ITEM]


def test_a_scope_another_host_seats_is_neither_unread_nor_left_here():
    ledger = CycleLedger()
    ledger.note_ready(P1, [ITEM])
    ledger.scope_unread(P1, "search_items", ServerUnreachable("timed out"))
    assert ledger.unread_rows() and ledger.left()
    ledger.only = {LINE}
    assert ledger.unread_rows() == [] and ledger.left() == []


def test_a_scope_that_left_the_drain_is_forgotten():
    ledger = CycleLedger()
    ledger.note_ready(P1, [ITEM])
    ledger.scope_unread(P1, "search_items", ServerUnreachable("timed out"))
    ledger.keep_scopes([LINE])
    assert ledger.unread_rows() == [] and ledger.left() == []
