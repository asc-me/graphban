"""GRPH-2795. An unchanged item is not read again: its `version` on the list row says so.

A real `Graphban` against a server that counts calls, so what is asserted is the number of
requests that left the process and not what the cache believes.

Sabotage: make `ItemCache.answer` return None (ignore the version, always read) and
`test_two_ticks_read_only_what_changed` counts 40. Make it ignore the version and always
answer, and the same test hands back the old title. Make `ItemCache.holds` answer True (keep
a read with its brief) and the spawn's mix, through the drain and through `gbfleet mcp`, and
the drain's tier are the ones an earlier tick read.
"""
from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from gbfleet import events, item_cache, mcp, supervisor, until_delegate
from gbfleet.client import OBSERVATIONS_PATH, Graphban
from gbfleet.item_cache import TRUST_S, ItemCache

TOOLS = frozenset({"search_items", "get_item_details", "update_item", "heartbeat",
                   "fleet_status", "collision_clusters", "related_work", "delegate"})


class Board:
    """A server holding `n` items, each with a version that moves when it is written."""

    def __init__(self, n: int = 20, *, versions: bool = True) -> None:
        self.versions = versions
        self.items = {f"X-{i}": {"id": f"X-{i}", "title": "t", "status": "next", "blocker": ""}
                      for i in range(n)}
        #: What the brief suggests. About the project's decider, not the item: changing it
        #: moves no version.
        self.tier = {"value": "cheap", "basis": "none"}
        #: (item, tier) of every delegation written.
        self.delegations: list[tuple[str, str]] = []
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
            got = self._row(args["id"])
            if args.get("include_brief") is not False:
                got["brief"] = {"mix": {"n": self.calls[tool]}, "tier": dict(self.tier),
                                "lane": {"value": "backend"}, "blocked_by": [],
                                "cross_project_waits": []}
        elif tool == "fleet_status":
            got = {"agents": [], "requeued": self.requeued}
        elif tool == "collision_clusters":
            got = {"clusters": [{"items": [i for i, row in self.items.items()
                                           if row["status"] == "next"]}]}
        elif tool == "related_work":
            got = {"results": []}
        elif tool == "delegate":
            self.delegations.append((args["id"], args["tier"]))
            self.write(args["id"], status="in_progress")
            got = {"enrolment_code": "WORKER-X", "bound_only": True}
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
    client.call("get_item_details", id="X-0", project_id="another")
    assert board.calls["get_item_details"] == 2


def test_a_read_with_its_brief_always_asks_the_server():
    """`version` follows the item. The brief also says things about the project."""
    board = Board(1)
    client = board.client()
    for _ in range(3):
        _tick(client)
        assert "brief" in client.call("get_item_details", id="X-0", include_brief=True)
    assert board.calls["get_item_details"] == 1 + 3


def test_a_client_that_asks_for_the_brief_by_default_is_read_every_time():
    """`gbagent` turns light reads off: its reads are the model's own, brief and all."""
    board = Board(2)
    client = board.client(light_reads=False)
    _tick(client)
    _tick(client)
    assert board.calls["get_item_details"] == 4


def test_editing_an_answer_does_not_edit_the_next_one():
    client = Board(1).client()
    _tick(client)["X-0"]["title"] = "edited"
    assert client.call("get_item_details", id="X-0")["title"] == "t"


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


@pytest.mark.parametrize("brief_of", [
    until_delegate._item_brief,
    lambda client, item: mcp._brief_for(SimpleNamespace(client=client), item),
], ids=["the drain", "gbfleet mcp"])
def test_a_spawn_reads_the_mix_as_it_is_now(brief_of):
    """Both spawn paths pick the harness from this brief. A mix held from an earlier spawn
    would send every child of the wave to the same one."""
    board = Board(1)
    client = board.client()
    _tick(client)
    first = brief_of(client, "X-0")["mix"]["n"]
    _tick(client)  # nothing wrote the item: its version stands and the list row vouches
    assert brief_of(client, "X-0")["mix"]["n"] > first


def test_the_drain_asks_for_the_tier_the_decider_gives_now(tmp_path):
    """The decider was down when the drain first read the item, so the brief said cheap. It
    is back by the next tick. Nothing wrote the item, so its version has not moved, and the
    delegation still asks for what the decider says now."""
    board = Board(1)
    client = board.client()
    _tick(client)
    assert until_delegate._member_details(client, "X-0")["brief"]["tier"]["value"] == "cheap"
    board.tier = {"value": "frontier", "basis": "decider"}
    before = _tick(client)["X-0"]["version"]
    seed, _code, _want = until_delegate._delegate_next(
        client, "GRPH-A1", "w", set(), None, repo=tmp_path, base="", bound_out={})
    assert seed == "X-0" and before == "v0"
    assert board.delegations == [("X-0", "frontier")]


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


# -- GRPH-3202: one pass lists once and reads each item once -------------------------------

from gbfleet import client as client_mod
from gbfleet import github_budget, observe, scheduler, until_merge, until_review, waits
from gbfleet.client import CALLS
from gbfleet.item_cache import DONE_TRUST_S

PASS_TOOLS = TOOLS | {"update_item", "bounce", "release_item"}


class Project:
    """A server that filters and pages `search_items` as the real one does: status or
    `statuses`, tags (any, case-insensitive), `line_id`/`prd_id`/`scopes` (any),
    `limit`/`offset`, lean rows unless
    `fields="full"`, `total` and `has_more` on the page, a `version` on every row."""

    def __init__(self, n: int = 50, *, done: int = 0, totals: bool = True) -> None:
        statuses = ("backlog", "blocked", "in_progress", "review")
        self.items: dict[str, dict] = {}
        for i in range(n):
            status = statuses[i % len(statuses)]
            tags = ["wait:merge"] if status == "blocked" and i % 8 == 1 else []
            self.items[f"X-{i}"] = {"id": f"X-{i}", "title": f"t{i}", "status": status,
                                   "tags": tags, "blocker": "held" if tags else "",
                                   "line_id": "L", "prd_id": None, "links": []}
        for i in range(done):
            self.items[f"D-{i}"] = {"id": f"D-{i}", "title": f"d{i}", "status": "done",
                                   "tags": [], "blocker": "", "line_id": "L", "prd_id": None,
                                   "links": []}
        self.totals = totals
        self.revs = dict.fromkeys(self.items, 0)
        self.calls: Counter = Counter()
        #: get_item_details by item id
        self.reads: Counter = Counter()
        #: the arguments of every search_items that reached the server
        self.searches: list[dict] = []
        #: (tool, arguments) of every write that reached the server
        self.writes: list[tuple[str, dict]] = []
        self.transport = httpx.MockTransport(self._handle)

    def client(self, key: str = "k") -> Graphban:
        return Graphban("http://gb.invalid", key, transport=self.transport, allowed=PASS_TOOLS)

    def add(self, item: str, **fields) -> None:
        self.items[item] = {"id": item, "title": item, "status": "next", "tags": [],
                            "blocker": "", "line_id": "L", "prd_id": None, "links": [],
                            **fields}
        self.revs[item] = 0

    def write(self, item: str, **fields) -> None:
        self.items[item].update(fields)
        self.revs[item] += 1

    def _row(self, item: str) -> dict:
        return {**copy_of(self.items[item]), "version": f"v{self.revs[item]}"}

    def _search(self, args: dict) -> dict:
        wanted = set(args.get("statuses") or ([args["status"]] if args.get("status") else []))
        tags = {t.lower() for t in args.get("tags") or []}
        scopes = [(s.get("kind"), s.get("scope")) for s in args.get("scopes") or []]
        if args.get("line_id"):
            scopes.append(("line", args["line_id"]))
        if args.get("prd_id"):
            scopes.append(("prd", args["prd_id"]))
        rows = [r for i, r in self.items.items()
                if (not wanted or r["status"] in wanted)
                and (not tags or tags & {t.lower() for t in r["tags"]})
                and (not scopes or ("line", r.get("line_id")) in scopes
                     or ("prd", r.get("prd_id")) in scopes)]
        limit, offset = int(args.get("limit", 25)), int(args.get("offset", 0))
        page = [self._row(r["id"]) for r in rows[offset:offset + limit]]
        if args.get("fields") != "full":
            page = [{k: r[k] for k in ("id", "title", "status", "version")} for r in page]
        out: dict = {"results": page}
        if self.totals:
            out.update(total=len(rows), limit=limit, offset=offset,
                       has_more=offset + limit < len(rows))
            if args.get("fields") != "full":
                # As the server's `_with_versions` leaves it: `version` is named last.
                out["fields"] = ["id", "title", "status", "version"]
        return out

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        tool, args = body["params"]["name"], dict(body["params"]["arguments"])
        args.pop("project_id", None)
        self.calls[tool] += 1
        if tool == "search_items":
            self.searches.append(args)
            got = self._search(args)
        elif tool == "get_item_details":
            self.reads[args["id"]] += 1
            got = self._row(args["id"])
        elif tool in ("update_item", "bounce", "release_item", "delegate"):
            self.writes.append((tool, args))
            moved = {"bounce": {"status": "next"}, "release_item": {"status": "next"},
                     "delegate": {"status": "in_progress"}}.get(tool) or {
                k: v for k, v in args.items() if k in ("status", "blocker", "branch", "tags")}
            self.write(args["id"], **moved)
            got = self._row(args["id"])
        else:
            got = {}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"structuredContent": got}})


def copy_of(row: dict) -> dict:
    return json.loads(json.dumps(row))


def _pass(client: Graphban) -> dict:
    """One `until` pass's listings, by the callers that make them, then a read of each item
    they named. What each answered is returned, to compare with a client that shares
    nothing."""
    out: dict = {
        "owners": scheduler.owners(client, [scheduler.Scope("L", "line")], ready={}),
        "blocked": supervisor._search_status_pages(client, "blocked", prd=None),
        "next": supervisor._search_status_pages(client, "next", prd=None),
        "ci": until_merge._builder_ci_misblocked_rows(client, None, "L"),
        "review": until_review._review_rows(client),
        "waits": waits.ids(client),
    }
    seen = sorted({*out["owners"], *(r["id"] for r in out["blocked"] + out["review"])})
    out["details"] = {i: client.call("get_item_details", id=i) for i in seen}
    return out


def _in_a_pass(client: Graphban) -> dict:
    client.reads.begin()
    try:
        return _pass(client)
    finally:
        client.reads.end()


def test_a_pass_over_fifty_open_items_lists_once_and_reads_each_item_once():
    """Acceptance. Nothing is ready (no item is `next`). Before GRPH-3202 these callers made
    15 `search_items` calls a pass; the same pass on a client that shares nothing still
    does, and both are told the same things."""
    project = Project(50)
    got = _in_a_pass(project.client())
    assert project.calls["search_items"] <= 3, project.searches
    assert project.calls["search_items"] == 1
    assert project.reads and max(project.reads.values()) == 1, project.reads
    assert len(got["details"]) == 50

    plain = Project(50)
    assert _pass(plain.client("plain")) == got
    assert plain.calls["search_items"] >= 13


def test_a_second_pass_with_nothing_changed_reads_no_item():
    """Acceptance. Its own listing vouches for every answer the first pass held."""
    project = Project(50)
    client = project.client()
    _in_a_pass(client)
    before = Counter(project.reads)
    second = _in_a_pass(client)
    assert project.reads == before
    assert project.calls["search_items"] == 2
    assert {r["title"] for r in second["details"].values()} == \
        {f"t{i}" for i in range(50)}


def test_an_item_changed_between_passes_is_read_again():
    """Acceptance. Somebody else wrote X-3: its version on the new listing moved."""
    project = Project(50)
    client = project.client()
    _in_a_pass(client)
    project.write("X-3", title="moved")
    second = _in_a_pass(client)
    assert project.reads["X-3"] == 2
    assert sum(project.reads.values()) == 51
    assert second["details"]["X-3"]["title"] == "moved"


def test_a_write_in_the_pass_makes_what_follows_read_the_server():
    """Acceptance: a claim, merge or release reads fresh state just before it acts. A write
    by this process (here a release) ends the shared listing and every row's say; so does a
    child exiting (`distrust`). The next question, and the next item read, reach the server."""
    project = Project(8)
    client = project.client()
    client.reads.begin()
    _pass(client)
    lists, reads = project.calls["search_items"], project.reads["X-0"]
    client.call("update_item", id="X-1", status="next")
    assert [r["id"] for r in until_review._review_rows(client)] == ["X-3", "X-7"]
    assert project.calls["search_items"] == lists + 1
    assert any(r["id"] == "X-1" for r in
               supervisor._search_status_pages(client, "next", prd=None))
    assert project.calls["search_items"] == lists + 1
    # A child exited: what it did is not in the listing, nor in any row read before it.
    client.reads.end()
    client.reads.begin()
    item_cache.distrust(client)
    client.call("get_item_details", id="X-0")
    assert project.reads["X-0"] == reads + 1
    until_review._review_rows(client)
    assert project.calls["search_items"] == lists + 2
    client.reads.end()


def test_the_shared_listing_is_only_trusted_for_a_while(clock):
    project = Project(4)
    client = project.client()
    client.reads.begin()
    until_review._review_rows(client)
    clock[0] += TRUST_S
    until_review._review_rows(client)
    assert project.calls["search_items"] == 1
    clock[0] += 1
    until_review._review_rows(client)
    assert project.calls["search_items"] == 2
    client.reads.end()


def test_outside_a_pass_every_question_reaches_the_server():
    project = Project(8)
    client = project.client()
    until_review._review_rows(client)
    waits.ids(client)
    assert project.calls["search_items"] == 1 + len(waits.WAIT_TAGS)


def test_a_server_that_does_not_page_and_version_is_asked_each_question():
    """No `total`: the listing is not plainly whole, so it stands in for nothing."""
    project = Project(8, totals=False)
    client = project.client()
    client.reads.begin()
    until_review._review_rows(client)
    waits.ids(client)
    client.reads.end()
    # The one listing, then each question as before; the listing is not asked again.
    assert project.calls["search_items"] == 1 + 1 + len(waits.WAIT_TAGS)


def test_a_lean_question_gets_a_lean_page():
    project = Project(16)
    client = project.client()
    client.reads.begin()
    page = client.call("search_items", status="blocked", tags=["WAIT:merge"], limit=1)
    client.reads.end()
    plain = Project(16).client("plain").call(
        "search_items", status="blocked", tags=["WAIT:merge"], limit=1)
    assert page == plain
    assert page["results"] and set(page["results"][0]) == {"id", "title", "status", "version"}
    # `fields` names what a row carries, `version` last, as the server's page does.
    assert page["fields"] == ["id", "title", "status", "version"]


def test_a_done_item_nothing_links_to_is_not_read_again(clock):
    """No open listing carries a done row, so nothing else would ever vouch for it."""
    project = Project(0, done=1)
    client = project.client()
    for _ in range(3):
        assert client.call("get_item_details", id="D-0")["status"] == "done"
    assert project.reads["D-0"] == 1
    clock[0] += DONE_TRUST_S + 1
    client.call("get_item_details", id="D-0")
    assert project.reads["D-0"] == 2


def test_a_done_item_that_is_linked_or_named_is_read_again():
    project = Project(0, done=2)
    project.items["D-1"]["links"] = [{"type": "dependency", "a": "D-1", "b": "X-9"}]
    client = project.client()
    for _ in range(2):
        client.call("get_item_details", id="D-1")
    assert project.reads["D-1"] == 2
    client.call("get_item_details", id="D-0")
    client.call("update_item", id="D-0", status="next")
    client.call("get_item_details", id="D-0")
    assert project.reads["D-0"] == 2
    item_cache.distrust(client, "D-0")
    client.call("get_item_details", id="D-0")
    assert project.reads["D-0"] == 3


def test_the_pass_result_line_carries_its_calls_by_tool(monkeypatch):
    """Acceptance. Nothing said how many calls a pass made."""
    said: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda event, **f: said.append((event, f)))
    monkeypatch.setattr(github_budget, "snapshot", lambda _repo: None)
    project = Project(8)
    client = project.client()
    client.call("get_item_details", id="X-0")  # before the pass: not its call
    with github_budget.meter(None):
        _in_a_pass(client)
    (fields,) = [f for e, f in said if e == "cycle"]
    assert fields["api_calls"] == {"get_item_details": 7, "search_items": 1}
    assert fields["api_calls_total"] == 8
    assert CALLS.since({"a": 1}, {"a": 3, "b": 1}) == {"a": 2, "b": 1}


def test_cycle_counts_detail_reads_by_reason(clock, monkeypatch):
    cycles = []
    monkeypatch.setattr(observe, "emit", lambda event, **fields: cycles.append(fields))
    monkeypatch.setattr(github_budget, "snapshot", lambda _repo: None)
    project = Project(3)
    client = project.client()
    client.call("get_item_details", id="X-0")
    client.call("search_items", status="backlog")

    with github_budget.meter(None):
        client.call("get_item_details", id="X-0")  # cache hit
        client.call("get_item_details", id="X-0", include_brief=True)
        client_mod.item_now(client, "X-0")
        client.call("get_item_details", id="X-1")
        client.call("get_item_details", id="X-1")  # no matching list row
        clock[0] += TRUST_S + 1
        client.call("get_item_details", id="X-0")
        client.call("search_items", status="backlog")
        client.call("update_item", id="X-0", status="blocked")
        client.call("get_item_details", id="X-0")
        client.call("get_item_details", id="X-0")  # the write has now been seen
        client.call("update_item", id="X-0", status="next")
        client.call("search_items", status="next")
        client.call("get_item_details", id="X-0")  # fresh row, changed version
    with github_budget.meter(None):
        client.call("get_item_details", id="X-2")

    first, second = cycles
    reasons = first["get_item_details_by_reason"]
    assert reasons == {
        "brief": 1, "decision": 1, "first_read": 1,
        "no_list_row": 2, "list_too_old": 1, "write_since": 2,
    }
    assert sum(reasons.values()) == first["api_calls"]["get_item_details"] == 8
    assert second["get_item_details_by_reason"] == {"first_read": 1}
    assert second["api_calls"] == {"get_item_details": 1}


# -- GRPH-3202: a decision taken from the shared listing reads the item first ----------------
#
# Several drains on two machines share a line, so an item changing under a pass is the normal
# case. Somebody ELSE writes the item between the pass's listing and the decision, in every
# test below: `project.write`, never this client. Nothing may then be written.
#
# Sabotage: `Graphban.moved_since_listed` returning False sends every one of these writes
# (the 13 tests named `..._somebody_else...` and `test_a_decision_write...` fail). Dropping
# only the site's own check in `_apply_builder_ci_blockers` still writes nothing, but logs the
# head as reopened: the two builder-CI tests fail on `logged`.

CI_BLOCKER = "no local postgres, waiting on CI"


def _listed(project: "Project") -> Graphban:
    """A client in a pass that has listed the board once: the wait pass's first read."""
    client = project.client()
    client.reads.begin()
    supervisor._search_status_pages(client, "blocked", prd=None)
    return client


def _builder_ci_project() -> "Project":
    project = Project(8)
    project.add("X-1", status="next", blocker=CI_BLOCKER, built_by="GRPH-A1", branch="gb/x-1")
    return project


def _reopen_on_red(client, monkeypatch, tmp_path) -> tuple[list[dict], set, bool]:
    monkeypatch.setattr(until_merge, "ci_verdict", lambda _repo, _branch: ("red", "a" * 40, "tests"))
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *_a, **_k: "")
    monkeypatch.setattr(until_merge, "_compared_heads", lambda *_a, **_k: "")
    rows = until_merge._builder_ci_misblocked_rows(client, None, "L")
    logged: set = set()
    _waits, _pending, reopened = until_merge._apply_builder_ci_blockers(
        client, rows, tmp_path, [], logged)
    return rows, logged, reopened


def test_a_builder_ci_reopen_is_sent_when_the_item_is_still_the_listed_row(
        monkeypatch, tmp_path):
    """The control: nobody touched it. One item read, then the reopen, as before."""
    project = _builder_ci_project()
    client = _listed(project)
    rows, logged, reopened = _reopen_on_red(client, monkeypatch, tmp_path)
    assert [r["id"] for r in rows] == ["X-1"] and reopened
    assert [(t, a["id"], a["status"], a["blocker"]) for t, a in project.writes] == [
        ("update_item", "X-1", "next", "")]
    assert project.reads == {"X-1": 1}
    assert project.calls["search_items"] == 1 and logged


@pytest.mark.parametrize("theirs", [
    {"status": "in_progress", "blocker": "", "claimed_by": "GRPH-A9"},
    {"blocker": "waiting on the security review, do not reopen"},
], ids=["another host claimed it", "a person replaced the blocker"])
def test_somebody_else_changes_the_item_before_a_builder_ci_reopen(
        theirs, monkeypatch, tmp_path):
    """The bounce's own case. The listing says `next` with a CI blocker; by the time the red
    head is seen another host holds the item, or a person has written their own reason. The
    reopen would take it from its holder, or erase that reason."""
    project = _builder_ci_project()
    client = _listed(project)
    project.write("X-1", **theirs)
    _rows, logged, reopened = _reopen_on_red(client, monkeypatch, tmp_path)
    assert project.writes == []
    assert not reopened and logged == set()
    # The listing was wrong about one item, so nobody is answered from it again.
    lists = project.calls["search_items"]
    assert until_merge._builder_ci_misblocked_rows(client, None, "L") == []
    assert project.calls["search_items"] == lists + 1


def _review_project() -> "Project":
    project = Project(8)
    project.items["X-3"].update(branch="gb/x-3", built_by="GRPH-A1")
    return project


def _empty_branch(client, monkeypatch, tmp_path):
    monkeypatch.setattr(until_review, "_empty_branch_reason", lambda *_a: "no commits on it")
    monkeypatch.setattr(until_review, "_no_change_needed", lambda _row: False)
    rows = [r for r in until_review._review_rows(client) if r["id"] == "X-3"]
    return until_review._release_empty_branches(client, rows, tmp_path, "main", "GRPH-A0")


def _unfinished_block(client, monkeypatch, tmp_path):
    monkeypatch.setattr(until_review.block_mod, "block_of", lambda _row: object())
    monkeypatch.setattr(until_review.wt_mod, "branch_ref", lambda _repo, branch: branch)
    monkeypatch.setattr(until_review.block_mod, "done_pieces", lambda *_a: [])
    monkeypatch.setattr(until_review.block_mod, "unfinished_reason",
                        lambda *_a: "X-3: 2 of 3 pieces are finished")
    rows = [r for r in until_review._review_rows(client) if r["id"] == "X-3"]
    return until_review._return_unfinished_blocks(client, rows, tmp_path, [], "GRPH-A0")


def _ci_red(client, monkeypatch, tmp_path):
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *_a, **_k: "")
    monkeypatch.setattr(until_merge, "_compared_heads", lambda *_a, **_k: "")
    (row,) = [r for r in until_review._review_rows(client) if r["id"] == "X-3"]
    return until_merge._return_or_block_ci_red(client, row, "a" * 40, "tests", "GRPH-A0")


REVIEW_DECISIONS = {"an empty branch": _empty_branch, "an unfinished block": _unfinished_block,
                    "a red head": _ci_red}


@pytest.mark.parametrize("decide", REVIEW_DECISIONS.values(), ids=REVIEW_DECISIONS.keys())
def test_a_review_row_is_bounced_when_it_is_still_the_listed_row(decide, monkeypatch, tmp_path):
    """The control for the three below: one item read, then the bounce."""
    project = _review_project()
    decide(_listed(project), monkeypatch, tmp_path)
    assert [(t, a["id"]) for t, a in project.writes] == [("bounce", "X-3")]
    assert project.reads == {"X-3": 1}


@pytest.mark.parametrize("decide", REVIEW_DECISIONS.values(), ids=REVIEW_DECISIONS.keys())
def test_somebody_else_signs_the_item_off_before_a_review_row_is_bounced(
        decide, monkeypatch, tmp_path):
    """The item went `done` on another host after this pass listed it in review. Bouncing
    from the listed row would send finished work back to its author."""
    project = _review_project()
    client = _listed(project)
    project.write("X-3", status="done", reviewed_by="GRPH-A7")
    decide(client, monkeypatch, tmp_path)
    assert project.writes == []
    assert project.items["X-3"]["status"] == "done"


def test_somebody_else_rewrites_a_blocker_before_it_is_cleared():
    """`clear_stale_blockers` clears a blocker whose named item is done. A person replaced
    that blocker after the pass listed it: theirs is not erased."""
    def project_with_hold() -> Project:
        project = Project(4)
        project.add("ZZ-1", status="blocked", blocker="waits on ZZ-2")
        project.add("ZZ-2", status="done")
        return project

    project = project_with_hold()
    assert supervisor.clear_stale_blockers(_listed(project)) == ["ZZ-1"]
    assert [(t, a["id"], a["blocker"]) for t, a in project.writes] == [
        ("update_item", "ZZ-1", "")]

    project = project_with_hold()
    client = _listed(project)
    project.write("ZZ-1", blocker="held for the release freeze, ask Dana")
    assert supervisor.clear_stale_blockers(client) == []
    assert project.writes == []
    assert project.items["ZZ-1"]["blocker"] == "held for the release freeze, ask Dana"


DECISION_WRITES = {
    "reopen": ("update_item", {"status": "next"}),
    "block": ("update_item", {"blocker": "blocked by the planner"}),
    "bounce": ("bounce", {"reason": "empty branch"}),
    "release": ("release_item", {"reason": "its child is gone"}),
    "hand out": ("delegate", {"lane": "backend", "tier": "cheap"}),
}


@pytest.mark.parametrize("tool, args", DECISION_WRITES.values(), ids=DECISION_WRITES.keys())
def test_a_decision_write_on_a_listed_row_somebody_else_changed_is_not_sent(tool, args):
    """Whatever site decides it: the one outbound call site refuses a release, reopen,
    bounce, block or hand-out on an item the shared listing no longer describes. It is a
    `ToolFailed`, which every such site already treats as a write that did not land."""
    project = Project(8)
    client = _listed(project)
    project.write("X-1", status="in_progress", claimed_by="GRPH-A9")
    with pytest.raises(client_mod.Moved) as refused:
        client.call(tool, id="X-1", **args)
    assert isinstance(refused.value, client_mod.ToolFailed) and refused.value.code == "moved"
    assert project.writes == []
    # Still refused on a second try in the same pass, and sent by the next pass, which
    # lists the item as it is now.
    with pytest.raises(client_mod.Moved):
        client.call(tool, id="X-1", **args)
    client.reads.end()
    client.reads.begin()
    supervisor._search_status_pages(client, "in_progress", prd=None)
    client.call(tool, id="X-1", **args)
    assert [t for t, _a in project.writes] == [tool]


def test_the_read_before_a_decision_is_the_servers_not_a_held_answer():
    """The item was read in the last pass and again in this one, so both caches hold it and
    this pass's listing vouches for that answer. The check before the write asks the server
    all the same: an answer held from before somebody else's write says nothing moved.

    Sabotage: `fresh=True` dropped from `moved_since_listed`'s read sends the bounce."""
    project = Project(8)
    client = project.client()
    _in_a_pass(client)
    client.reads.begin()
    until_review._review_rows(client)
    assert client.call("get_item_details", id="X-3")["status"] == "review"
    assert project.reads["X-3"] == 1  # held: this pass has not asked the server for it
    project.write("X-3", status="done")
    with pytest.raises(client_mod.Moved):
        client.call("bounce", id="X-3", reason="empty branch")
    assert project.writes == [] and project.reads["X-3"] == 2
    # And whoever reads the item next in this pass is told what the server just said.
    assert client.call("get_item_details", id="X-3")["status"] == "done"
    assert project.reads["X-3"] == 2


def test_a_decision_write_is_sent_when_only_what_no_decision_reads_moved():
    """A child's heartbeat and new evidence move the item's `version`, not what a release
    or a bounce is decided on. Refusing on those would hold a write back for nothing."""
    project = Project(8)
    client = _listed(project)
    project.write("X-1", claimed_at=1798390650, evidence=[{"kind": "note", "detail": "ci"}])
    client.call("update_item", id="X-1", status="next")
    assert [t for t, _a in project.writes] == ["update_item"]
    assert project.reads == {"X-1": 1}


def test_a_record_of_what_happened_is_sent_without_a_read():
    """Evidence, touchpoints and a branch decide nothing about where the item goes."""
    project = Project(8)
    client = _listed(project)
    project.write("X-1", status="in_progress")
    client.call("update_item", id="X-1", evidence=[{"kind": "note", "detail": "pushed"}])
    assert [t for t, _a in project.writes] == ["update_item"] and not project.reads


OWN_RECORDS = {
    "a branch": {"branch": "gb/x-1"},
    "tags": {"tags": ["wait:merge", "repo:fleet"]},
}


@pytest.mark.parametrize("record", OWN_RECORDS.values(), ids=OWN_RECORDS.keys())
def test_our_own_record_on_a_listed_row_does_not_refuse_our_next_decision(record):
    """This process records a branch or tags on an item the listing handed it, then decides
    on that item in the same pass. The fields it wrote itself differ from the listed row,
    and that is not somebody else's change: the decision is read for, and sent.

    Sabotage: `TickReads.own_write` left out of `call` refuses the reopen as `Moved`."""
    project = Project(8)
    client = _listed(project)
    client.call("update_item", id="X-1", **record)
    client.call("update_item", id="X-1", status="next")
    assert [a for _t, a in project.writes] == [{"id": "X-1", **record},
                                               {"id": "X-1", "status": "next"}]
    assert project.reads == {"X-1": 1}  # the decision still asked the server first


@pytest.mark.parametrize("record", OWN_RECORDS.values(), ids=OWN_RECORDS.keys())
def test_our_own_record_does_not_hide_what_somebody_else_changed(record):
    """The reply to our own write shows the item as it is now, somebody else's change
    included. Only the fields we wrote are taken from it: the rest is still checked against
    the listed row, so a decision on an item another host claimed is not sent.

    Sabotage: `own_write` taking every field from the reply sends the reopen."""
    project = Project(8)
    client = _listed(project)
    project.write("X-1", status="in_progress", claimed_by="GRPH-A9")
    client.call("update_item", id="X-1", **record)
    with pytest.raises(client_mod.Moved):
        client.call("update_item", id="X-1", status="next")
    assert [a for _t, a in project.writes] == [{"id": "X-1", **record}]


def test_somebody_else_rewrites_the_field_we_recorded_before_our_decision():
    """We recorded a branch; another host then set a different one. The decision is checked
    against what the server said after OUR write, so theirs is seen and nothing is sent."""
    project = Project(8)
    client = _listed(project)
    client.call("update_item", id="X-1", branch="gb/x-1")
    project.write("X-1", branch="gb/somebody-elses")
    with pytest.raises(client_mod.Moved):
        client.call("bounce", id="X-1", reason="empty branch")
    assert [t for t, _a in project.writes] == ["update_item"]


def test_a_row_the_server_answered_directly_is_decided_on_as_before():
    """No shared listing stands between the caller and the server: outside a pass, and for
    a question the listing does not answer. The write is sent with no extra read."""
    project = Project(8)
    client = project.client()
    until_review._review_rows(client)
    project.write("X-3", status="done")
    client.call("bounce", id="X-3", reason="empty branch")
    assert [t for t, _a in project.writes] == ["bounce"] and not project.reads

    project = Project(8)
    client = _listed(project)
    client.call("search_items", status="blocked", fields="full", limit=50, query="t")
    project.write("X-1", status="next")
    client.call("update_item", id="X-1", status="next")
    assert [t for t, _a in project.writes] == ["update_item"] and not project.reads


def test_after_a_child_exit_its_item_is_decided_from_the_exit():
    """`distrust` is called where a child exited: what the supervisor does next is decided
    from that exit (its lease, its branch), read from the server, not from the listing."""
    project = Project(8)
    client = _listed(project)
    project.write("X-1", status="review")
    item_cache.distrust(client)
    client.call("update_item", id="X-1", status="next")
    assert [t for t, _a in project.writes] == ["update_item"]


def test_a_site_with_its_own_test_is_handed_the_item_as_it_is_now():
    """The merger opens a PR for a handed-off row only if no PR is recorded: a test on
    evidence, which `MOVED_FIELDS` does not cover. It gets the item itself."""
    project = Project(8)
    client = _listed(project)
    (row,) = [r for r in until_review._review_rows(client) if r["id"] == "X-3"]
    project.write("X-3", evidence=[{"kind": "url", "url": "https://x.invalid/o/r/pull/7"}])
    now = client_mod.listed_row_now(client, row)
    assert supervisor._has_pull_url(now) and not supervisor._has_pull_url(row)
    assert project.reads == {"X-3": 1}
    # A row the server answered directly is handed back as it is, unread.
    client.reads.end()
    (direct,) = [r for r in until_review._review_rows(client) if r["id"] == "X-3"]
    assert client_mod.listed_row_now(client, direct) is direct
    assert project.reads == {"X-3": 1}


# -- GRPH-3202: a merge, and a blocker clear, read the item as it is now --------------------
#
# A done item nothing links to keeps its answer for DONE_TRUST_S with no list row. Somebody
# else (another host, an agent, a person) can take it out of `done` in that time, and then no
# `status=done` listing returns a row that says so. The server below filters by status and by
# scope as the real one does: one that listed every item would show the new version and hide
# the defect.
#
# Sabotage, each one alone, on this head:
# - `Merger._attempt` reads with `self.client.call("get_item_details", ...)` again:
#   `test_a_done_item_somebody_else_bounced_is_not_merged[unscoped]` fails, merge is called a
#   second time for the bounced item and it is still watched; so does `[one line]`. Every
#   id of `test_an_item_still_done_is_read_once_for_each_merge_attempt` fails too: the
#   second attempt is decided on the held answer and no read is made.
# - `_attempt` and the scoped re-read in `_discover_candidates` both read with `call` again:
#   every id of the first test fails.
# - only the scoped re-read reads with `call` again:
#   `test_a_done_item_moved_out_of_the_merge_set_is_not_merged` fails.
# - `clear_stale_blockers` does not ask `_named_still_landed`:
#   `test_a_blocker_is_not_cleared_on_a_done_item_somebody_else_reopened` fails.
# - `client.item_heard` always says the server answered: the same test fails, the held
#   answer is taken for the server's and the blocker is cleared.

from gbfleet import propose as propose_mod

from tests.test_merge_after_sign_off import _done_item

#: Between the two ticks: longer than a list row vouches, shorter than a done item's own say.
GAP_S = 120.0

SCOPES = [{}, {"scopes": (set(), {"L"})}, {"line_id": "L"}]
SCOPE_IDS = ["unscoped", "a drain's merge set", "one line"]


def _merger(project: Project, monkeypatch, tmp_path, **scope):
    """A real `Merger` on a real client, and one done, signed-off item that links to nothing
    and has an open PR. `propose.merge` is a stand-in: it records the item it was asked to
    merge and says the checks are pending, so the item stays watched. The merger lease is
    held: a one-line merger asks for it on a REST route this server does not have."""
    project.add("ZZ-1", **{**_done_item("ZZ-1"), "pr": "https://github.com/o/r/pull/1"})
    merges: list[str] = []

    def merge(repo, item_id, selector, **_kw):
        merges.append(item_id)
        return propose_mod.Merged(item=item_id, selector=selector, reason="checks pending")

    monkeypatch.setattr(propose_mod, "merge", merge)
    monkeypatch.setattr(supervisor.Merger, "_hold_merge_lease", lambda self: True)
    return supervisor.Merger(tmp_path, project.client(), enabled=True, **scope), merges


@pytest.mark.parametrize("scope", SCOPES, ids=SCOPE_IDS)
def test_a_done_item_somebody_else_bounced_is_not_merged(scope, clock, monkeypatch, tmp_path):
    assert TRUST_S < GAP_S < DONE_TRUST_S
    project = Project(0)
    merger, merges = _merger(project, monkeypatch, tmp_path, **scope)
    wave = supervisor.Wave()
    merger.tick(wave, now=lambda: clock[0])
    assert merges == ["ZZ-1"] and "ZZ-1" in merger.watching
    # Not this process: nothing here tells its cache the item was written.
    project.write("ZZ-1", status="next", bounce_reason="the head moved after review")
    clock[0] += GAP_S
    merger.tick(wave, now=lambda: clock[0])
    assert merges == ["ZZ-1"]
    assert "ZZ-1" not in merger.watching


def test_a_done_item_moved_out_of_the_merge_set_is_not_merged(clock, monkeypatch, tmp_path):
    """Still done, so only its scope says it may no longer be landed. The scoped listing
    leaves it out, and the read that replaces its row is of the item as it is now."""
    project = Project(0)
    merger, merges = _merger(project, monkeypatch, tmp_path, scopes=(set(), {"L"}))
    wave = supervisor.Wave()
    merger.tick(wave, now=lambda: clock[0])
    assert merges == ["ZZ-1"]
    project.write("ZZ-1", line_id="M")
    clock[0] += GAP_S
    merger.tick(wave, now=lambda: clock[0])
    assert merges == ["ZZ-1"]
    assert "ZZ-1" not in merger.watching


@pytest.mark.parametrize("scope", SCOPES, ids=SCOPE_IDS)
def test_an_item_still_done_is_read_once_for_each_merge_attempt(scope, clock, monkeypatch,
                                                                tmp_path):
    """The read is made when a merge is about to be asked for, and not otherwise: a tick
    with no merge due reads no item."""
    project = Project(0)
    merger, merges = _merger(project, monkeypatch, tmp_path, **scope)
    wave = supervisor.Wave()
    merger.tick(wave, now=lambda: clock[0])
    assert merges == ["ZZ-1"] and project.reads == {"ZZ-1": 1}
    clock[0] += 10
    merger.tick(wave, now=lambda: clock[0])
    assert merges == ["ZZ-1"] and project.reads == {"ZZ-1": 1}
    clock[0] += GAP_S
    merger.tick(wave, now=lambda: clock[0])
    assert merges == ["ZZ-1", "ZZ-1"] and project.reads == {"ZZ-1": 2}


def test_a_blocker_is_not_cleared_on_a_done_item_somebody_else_reopened(clock):
    project = Project(0)
    project.add("ZZ-2", status="done")
    client = project.client()
    # An earlier pass read it: done, on the base, linked to nothing. That answer is held.
    assert client.call("get_item_details", id="ZZ-2")["status"] == "done"
    project.write("ZZ-2", status="next")
    project.add("ZZ-1", status="blocked", blocker="waits on ZZ-2")
    clock[0] += GAP_S
    assert supervisor.clear_stale_blockers(client) == []
    assert project.writes == []
    assert project.items["ZZ-1"]["blocker"] == "waits on ZZ-2"
    assert project.reads["ZZ-2"] == 2
    # Done again, and the `next` row that sweep listed no longer vouches. This sweep's read
    # is the server's own, so the item is not asked twice to clear.
    project.write("ZZ-2", status="done")
    clock[0] += TRUST_S + 1
    assert supervisor.clear_stale_blockers(client) == ["ZZ-1"]
    assert project.reads["ZZ-2"] == 3
    # The sweep's own read of a named item is still the held one: asked now only to clear.
    project.add("ZZ-3", status="done", evidence=[
        {"kind": "url", "detail": "PR", "url": "https://github.com/o/r/pull/3"}])
    project.add("ZZ-4", status="blocked", blocker="waits on ZZ-3")
    for _ in range(3):
        assert supervisor.clear_stale_blockers(client) == []
    assert project.reads["ZZ-3"] == 1


# ── GRPH-3509: a drain asks only for what changed since its last look ──────


class Slow(Project):
    """`Project` with a board the size of the measured one: 80 open items, and 20 done items
    something links to, which no open listing names."""

    def __init__(self, *, delta: bool = True, **kw) -> None:
        super().__init__(80, done=20, **kw)
        #: False: a server from before `changed_since`, which refuses it by name.
        self.delta = delta
        for i in range(20):
            self.items[f"D-{i}"]["links"] = [{"type": "semantic", "a": f"D-{i}", "b": "X-0"}]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        args = body["params"]["arguments"]
        if body["params"]["name"] != "search_items" or "changed_since" not in args:
            return super()._handle(request)
        self.calls["search_items"] += 1
        self.searches.append(args)
        if not self.delta:
            result = {"isError": True, "structuredContent": {"error": {
                "code": "validation",
                "message": "search_items does not take changed_since"}}}
        else:
            result = {"structuredContent": self._changes(args)}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": result})

    def _changes(self, args: dict) -> dict:
        scope = [i for i, r in self.items.items() if r["status"] in args["statuses"]
                 or i in args.get("watch", [])]
        before = json.loads(args["changed_since"] or "{}")
        now = {i: f"v{self.revs[i]}" for i in scope}
        return {"results": [self._row(i) for i in scope if before.get(i) != now[i]],
                "removed": [i for i in before if i not in now], "total": len(scope),
                "order": scope, "has_more": False, "marker": json.dumps(now),
                **({} if before else {"reset": "first"})}


def _idle_passes(client: Graphban, clock, passes: int = 20) -> None:
    """One pass lists, then reads every ticket after the server has taken longer than
    `TRUST_S` to answer. Nothing on the board changes."""
    for _ in range(passes):
        client.reads.begin()
        try:
            scheduler.owners(client, [scheduler.Scope("L", "line")], ready={})
            supervisor._search_status_pages(client, "blocked", prd=None)
            until_review._review_rows(client)
            waits.ids(client)
            clock[0] += TRUST_S + 10
            for item in [*(f"X-{i}" for i in range(80)), *(f"D-{i}" for i in range(20))]:
                client.call("get_item_details", id=item)
        finally:
            client.reads.end()


def test_twenty_idle_passes_read_each_of_a_hundred_tickets_at_most_once(clock):
    """Acceptance. Before GRPH-3509 the same passes made 2000 reads: each of the 100
    tickets once a pass, the open ones because the listing was older than `TRUST_S` by
    then and the done ones because no listing named them."""
    project = Slow()
    _idle_passes(project.client(), clock)
    assert max(project.reads.values()) == 1, project.reads.most_common(3)
    assert sum(project.reads.values()) <= 100


def test_a_server_without_changed_since_is_listed_and_read_as_before(clock):
    project = Slow(delta=False)
    _idle_passes(project.client(), clock)
    assert sum(project.reads.values()) == 2000
    # Asked once, refused, and never again.
    assert sum("changed_since" in a for a in project.searches) == 1


def test_a_delta_that_says_there_is_more_is_not_kept():
    """A short `changed_since` answer is not a board. Applying one would cache a
    scope that never reports an edit past the rows it sent (GRPH-3509)."""
    row = {"id": "X-0", "status": "next", "version": "v1"}
    base = {"results": [row], "removed": [], "total": 1, "order": ["X-0"],
            "marker": "m", "reset": "first"}

    def ask(reply):
        cache = ItemCache(clock=lambda: 0.0)
        _, before = cache.delta("q")
        return cache, cache.looked("q", before, reply, (0, 0.0))

    cache, got = ask({**base, "has_more": True})
    assert got is None and cache.delta("q")[0]["changed_since"] == ""
    cache, got = ask({**base, "has_more": False})
    assert got is not None and cache.delta("q")[0]["changed_since"] == "m"
    # A reply that does not say whether it is complete is not one.
    cache, got = ask(base)
    assert got is None and cache.delta("q")[0]["changed_since"] == ""


def test_a_ticket_that_changed_is_read_again_and_the_others_are_not(clock):
    project = Slow()
    client = project.client()
    _idle_passes(client, clock, 2)
    before = Counter(project.reads)
    project.write("X-3", title="edited")
    project.write("D-4", title="edited")
    _idle_passes(client, clock, 2)
    assert project.reads - before == Counter({"X-3": 1, "D-4": 1})


def test_a_claims_listing_neither_vouches_nor_takes_a_vouching_away():
    """GRPH-3628: claims rows carry no version. Read as an ordinary listing they would drop
    every item's vouching, and the next pass would read each one again."""
    board = Board(n=3, versions=True)
    client = board.client()
    _tick(client)
    board.versions = False
    client.call("search_items", fields="full", claims=True)
    client.call("get_item_details", id="X-0")
    assert board.calls["get_item_details"] == 3
