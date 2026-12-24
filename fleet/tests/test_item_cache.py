"""GRPH-2795. An unchanged item is not read again: its `version` on the list row says so.

A real `Graphban` against a server that counts calls, so what is asserted is the number of
requests that left the process and not what the cache believes.

Sabotage: make `ItemCache.answer` return None (ignore the version, always read) and
`test_two_ticks_read_only_what_changed` counts 40. Make it ignore the version and always
answer, and the same test hands back the old title.
"""
from __future__ import annotations

import json
from collections import Counter

import httpx
import pytest

from gbfleet import events, item_cache, supervisor, until_delegate
from gbfleet.client import OBSERVATIONS_PATH, Graphban
from gbfleet.item_cache import TRUST_S, ItemCache

TOOLS = frozenset({"search_items", "get_item_details", "update_item", "heartbeat",
                   "fleet_status"})


class Board:
    """A server holding `n` items, each with a version that moves when it is written."""

    def __init__(self, n: int = 20, *, versions: bool = True) -> None:
        self.versions = versions
        self.items = {f"X-{i}": {"id": f"X-{i}", "title": "t", "status": "next"}
                      for i in range(n)}
        self.revs = dict.fromkeys(self.items, 0)
        self.calls: Counter = Counter()
        self.requeued: list[str] = []
        self.on_list = None
        self.transport = httpx.MockTransport(self._handle)

    def client(self, key: str = "k", **kw) -> Graphban:
        return Graphban("http://gb.invalid", key, transport=self.transport, allowed=TOOLS, **kw)

    def write(self, item: str, **fields) -> None:
        self.items[item].update(fields)
        self.revs[item] += 1

    def _row(self, item: str) -> dict:
        row = dict(self.items[item])
        if self.versions:
            row["version"] = f"v{self.revs[item]}"
        return row

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == OBSERVATIONS_PATH:
            self.calls["post"] += 1
            return httpx.Response(200, json={"ok": True})
        body = json.loads(request.content)
        tool, args = body["params"]["name"], body["params"]["arguments"]
        self.calls[tool] += 1
        if tool == "search_items":
            got = {"results": [self._row(i) for i in self.items]}
            if self.on_list:
                self.on_list()
        elif tool == "get_item_details":
            got = {**self._row(args["id"]), "brief": {"mix": {"n": self.calls[tool]}}}
        elif tool == "fleet_status":
            got = {"agents": [], "requeued": self.requeued}
        else:
            self.write(args["id"], **{k: v for k, v in args.items() if k == "status"})
            got = self._row(args["id"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"structuredContent": got}})


def _tick(client: Graphban) -> dict[str, dict]:
    rows = client.call("search_items", fields="full")["results"]
    return {r["id"]: client.call("get_item_details", id=r["id"]) for r in rows}


@pytest.fixture
def clock(monkeypatch):
    """Time the shared caches read, moved by hand."""
    now = [1000.0]
    monkeypatch.setattr(item_cache, "_shared", {})
    real = ItemCache
    monkeypatch.setattr(item_cache, "ItemCache", type(
        "Timed", (real,), {"__init__": lambda self: real.__init__(self, lambda: now[0])}))
    return now


def test_two_ticks_read_only_what_changed():
    board = Board(20)
    client = board.client()
    _tick(client)
    assert board.calls["get_item_details"] == 20
    board.write("X-7", title="new")
    second = _tick(client)
    assert board.calls["get_item_details"] == 21
    assert second["X-7"]["title"] == "new"
    assert {second[i]["title"] for i in second if i != "X-7"} == {"t"}


def test_a_client_on_the_same_key_shares_the_answers_and_another_key_does_not():
    board = Board(3)
    _tick(board.client())
    _tick(board.client())
    assert board.calls["get_item_details"] == 3
    _tick(board.client("other"))
    assert board.calls["get_item_details"] == 6


def test_an_item_no_list_row_has_named_is_read_every_time():
    board = Board(1)
    client = board.client()
    client.call("get_item_details", id="X-0")
    client.call("get_item_details", id="X-0")
    assert board.calls["get_item_details"] == 2


def test_a_server_that_sends_no_version_is_read_every_time():
    board = Board(4, versions=False)
    client = board.client()
    _tick(client)
    _tick(client)
    assert board.calls["get_item_details"] == 8


def test_a_list_row_stops_vouching_after_a_while(clock):
    board = Board(1)
    client = board.client()
    _tick(client)
    clock[0] += TRUST_S
    client.call("get_item_details", id="X-0")
    assert board.calls["get_item_details"] == 1
    clock[0] += 1
    client.call("get_item_details", id="X-0")
    assert board.calls["get_item_details"] == 2


def test_a_different_question_is_not_answered_from_the_cache():
    board = Board(1)
    client = board.client()
    _tick(client)
    client.call("get_item_details", id="X-0", include_brief=False)
    assert board.calls["get_item_details"] == 2


def test_editing_an_answer_does_not_edit_the_next_one():
    client = Board(1).client()
    _tick(client)["X-0"]["brief"]["mix"]["n"] = "edited"
    assert client.call("get_item_details", id="X-0")["brief"]["mix"]["n"] == 1


@pytest.mark.parametrize("act, read_again", [
    # Any write may move an item it does not name: finishing a dependency unblocks its waiter.
    (lambda c: c.call("update_item", id="X-1", status="done"), {"X-0", "X-1"}),
    (lambda c: c._post(OBSERVATIONS_PATH, {"items": ["X-1"]}, timeout=5), {"X-0", "X-1"}),
    (lambda c: c.call("heartbeat", id="X-1"), {"X-1"}),
    (lambda c: c.call("fleet_status"), set()),
], ids=["update_item", "observation", "heartbeat", "fleet_status"])
def test_our_own_write_ends_the_list_rows_say(act, read_again):
    board = Board(2)
    client = board.client()
    _tick(client)
    act(client)
    for item in ("X-0", "X-1"):
        before = board.calls["get_item_details"]
        client.call("get_item_details", id=item)
        assert (board.calls["get_item_details"] > before) is (item in read_again), item


def test_a_roster_read_that_freed_claims_is_a_write():
    board = Board(1)
    client = board.client()
    _tick(client)
    board.requeued = ["X-0"]
    client.call("fleet_status")
    client.call("get_item_details", id="X-0")
    assert board.calls["get_item_details"] == 2


def test_a_page_read_across_a_write_vouches_for_nothing():
    """Asked for before the write, answered after: the page may be the board from before."""
    board = Board(1)
    client = board.client()
    _tick(client)
    board.on_list = lambda: client.item_cache.wrote("update_item", {"id": "X-0"})
    client.call("search_items")
    client.call("get_item_details", id="X-0")
    assert board.calls["get_item_details"] == 2


def test_the_wake_poll_sees_a_change_the_last_list_does_not_show():
    board = Board(1)
    client = board.client()
    _tick(client)
    source = events.LedgerSource.for_client(client)
    interest = events.Interest(items={"X-0"})
    source.read(interest)
    board.write("X-0", status="review")
    assert [e.ref for e in source.read(interest)] == ["X-0"]


def test_a_spawn_reads_the_mix_as_it_is_now():
    client = Board(1).client()
    first = _tick(client)["X-0"]["brief"]["mix"]["n"]
    assert until_delegate._item_brief(client, "X-0")["mix"]["n"] == first + 1


@pytest.mark.parametrize("reap", [supervisor._reap_exited, supervisor._reap_all])
def test_a_child_exit_ends_the_list_rows_say(reap, monkeypatch):
    """The child's last call was after our list, so its lease is read from the server."""
    board = Board(1)
    client = board.client()
    _tick(client)

    class Reached(BaseException):
        pass

    class Child:
        running = reaped = False
        worktree = branch = base = ""

    def stop(_child):
        raise Reached

    monkeypatch.setattr(supervisor, "_repo_of", stop)
    with pytest.raises(Reached):
        reap(None, [Child()], client=client)
    client.call("get_item_details", id="X-0")
    assert board.calls["get_item_details"] == 2


def test_an_unknown_tool_is_a_write():
    assert item_cache.writes("a_tool_added_later")
    assert not item_cache.writes("get_backlog")
