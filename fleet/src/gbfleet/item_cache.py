"""The last `get_item_details` answer for each item, reused while its `version` stands (GRPH-2795).

Every cycle a supervisor lists its board and then reads each watched item again. On one box
that was 4,468 reads an hour of 217 items, 3,770 of them within five minutes of the same read.
The server now puts an opaque `version` on every `search_items` row and on `get_item_details`:
equal versions mean the read would say the same thing. So a list row whose version matches the
answer already held stands in for the read.

It sits under `Graphban.call`, the one outbound call site, so no caller has to know about it.
What a caller can know, and this module cannot, is when a list row is no longer evidence. A row
says what was true when the page was read, and vouches for an item only until the first of:

- `TRUST_S` after the page was asked for;
- a call by this process that may write (`READS` names what does not). A `heartbeat` moves one
  item's claim; any other write may move an item it does not name, so it ends every row's say;
- `distrust`, called where something outside this process has just changed the ledger: a child
  exited, or a wait is polling for that very change.

An answer with no `version` (a server older than this) is never kept, and a row with none
never vouches, so such a server is read exactly as before.

Only a read WITHOUT its brief is ever held (`include_brief=False`, which a supervisor's client
asks for by default). The brief is advice built from the item and from the project as it is at
that moment: the tier a decider suggests, the lane and checklist the path classes give, `mix`,
`measured_for_lane`, `policy`, period spend, guidance. `version` follows the item, not those.
A held brief would hand a wave the tier a decider outage produced hours ago, or send every
child to the same harness. So a read that asks for the brief always reaches the server, and no
caller has to remember to say so.

Memory only, per process: a restart holds nothing, and an item never read is never here.

Two more reads are shared (GRPH-3202). Eight idle drains made about 60,000 calls an hour, and
an idle `until` pass made 15 `search_items` calls: the scheduler's owners (next, backlog,
in_progress, review), the wait pass's two status pages (blocked, next), the builder-CI pass
(blocked, next), the review rows (review) and `waits.ids` (one per wait tag, blocked). Each
is a status, and sometimes a tag, filter over the same open items. So:

- one pass asks the server once for every open item (`OPEN`) and answers each of those
  questions from that page (`servable`, `from_listing`). The page is held only while the pass
  runs (`TickReads`), only until `TRUST_S`, and only while nothing has moved this cache's
  epoch: any write by this process, any `distrust`, any roster read that freed claims;
- the page answers questions; it does not license a write. Another host, agent or person
  can change an item after the page was read, and nothing in this process hears of it. So a
  decision on a row the page handed out (a release, reopen, bounce, block or hand-out: see
  `client.DECISION_TOOLS`) first reads that item from the server, whatever is held here,
  and is not sent when what a decision reads (`client.MOVED_FIELDS`) no longer stands.
  `Graphban.call` does this for every such write (`client.Moved`, a `ToolFailed`); the
  sites that log or count before they write ask first (`client.moved`). A pass that
  writes nothing makes no such read, so an idle pass costs what it did;
- a `done` item that links to nothing (`links` empty) keeps its answer for `DONE_TRUST_S`
  with no list row to vouch for it. No open listing carries a done row, so without this every
  such read went to the server, every pass. A write by this process that names the item, or
  `distrust(item)`, ends it. A write by anybody else does not, so the merger and the
  blocker sweep read the item again (`client.item_now`) before they act on it.

A pass keeps its board across passes (GRPH-3509). A server that takes `changed_since` is sent
the marker of its last answer and returns only the rows that changed, arrived or left; the
board is that answer applied to the last one, and every row on it vouches as a listed row
does, so an unchanged ticket is not read. `watch` names the items this process holds an answer
for, so a done or linked one the open statuses leave out is vouched for too. A server without
it refuses the argument, is not asked again, and is listed as before.

It also holds the opposite answer: a key the server said names no item (GRPH-3205). No list row
can vouch for that one, so it stands for `ABSENT_S` and is then asked again. Only the blocker
sweep reads it. `Graphban.call` does not: a caller about to act on one item gets the server's word.
"""

from __future__ import annotations

import copy
import json
import threading
import time
from typing import Any, Callable

DETAILS = "get_item_details"
LIST = "search_items"

#: How long a list row vouches for an item, from before the page was requested. Long enough for
#: one cycle to use the page it read at its top, short enough that a decision is never taken on
#: a board older than the cycle that is taking it.
TRUST_S = 30.0

#: How long a `not_found` is believed (GRPH-3205). A blocker is free text, so it can name a key
#: that never existed, and the sweep that reads it runs every pass. It can also name an item
#: that is filed later, so this is bounded: that blocker clears at most this much late.
ABSENT_S = 1800.0

#: Calls that write nothing an item read reports. A name not here, or not matching a prefix
#: below, is treated as a write: a new tool costs an extra read, never a stale one.
READS: frozenset[str] = frozenset({
    "fleet_status", "propose_allocation", "collision_clusters", "related_work", "suggest_next",
    "code_neighbors", "graph_query", "tier_savings", "learning_loop", "scan_status", "scans_due",
    "grill_prd", "setup_project", "generate_digest",
})
_READ_PREFIXES = ("get_", "search_", "list_", "prd_")

#: How long a done item that links to nothing keeps its answer without a list row. It is the
#: end of an item's life and nothing points at it: what it says moves only when somebody
#: reopens or links it. That somebody can be another host or a person, and no `status=done`
#: listing then returns a row that says so, so this answer is for a reader that only
#: reports. A caller that acts on it (a merge, a blocker cleared because the item is done)
#: asks the server first: `client.item_now`.
DONE_TRUST_S = 300.0

#: The statuses one pass lists once (GRPH-3202). `done` is not one: the project's history
#: is most of its items and no pass's question asks for it.
OPEN: tuple[str, ...] = ("next", "backlog", "blocked", "in_progress", "review")

#: The most held items a `changed_since` call asks the server to keep watching.
WATCH_CAP = 1000

#: The least time between two looks a `get_item_details` asks for itself. Under it, the read
#: goes to the server as before: a write and a read of the same item in turn would
#: otherwise cost a look at the whole board for each.
REFRESH_MIN_S = 5.0

#: The most rows the shared listing asks for. A page that says there are more is not used.
LISTING_LIMIT = 10_000

#: What a lean `search_items` row carries (the server's `LEAN_FIELDS`).
LEAN_FIELDS: tuple[str, ...] = ("id", "title", "status")

#: Arguments the shared listing can answer. Anything else (a query, a scope, a PRD or line,
#: `hold`, `cross_project_waits`, `statuses`) is the server's question to answer.
_SERVABLE_KEYS = frozenset({"status", "tags", "fields", "limit", "offset", "project_id"})


def listing_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """The one listing that answers `arguments`: every open item, full rows."""
    out: dict[str, Any] = {"statuses": list(OPEN), "fields": "full", "limit": LISTING_LIMIT}
    if arguments.get("project_id"):
        out["project_id"] = arguments["project_id"]
    return out


def servable(arguments: dict[str, Any]) -> bool:
    """Whether a `search_items` question is a status (and tag) filter over open items."""
    if not set(arguments) <= _SERVABLE_KEYS or arguments.get("status") not in OPEN:
        return False
    if arguments.get("fields") not in (None, "full"):
        return False
    tags = arguments.get("tags")
    if tags is not None and not (isinstance(tags, list)
                                 and all(isinstance(t, str) for t in tags)):
        return False
    try:
        return int(arguments.get("limit", 25)) >= 0 and int(arguments.get("offset", 0)) >= 0
    except (TypeError, ValueError):
        return False


def complete(reply: dict) -> list[dict] | None:
    """The shared listing's rows, or None when it cannot stand in for the questions.

    It stands in only when it is plainly the whole of the open items, as a server that pages
    and versions its rows says: `total` equal to the rows it sent, nothing more to page, and a
    `status` and a `version` on every row. A server older than GRPH-2795, or one that ignored
    `statuses` and paged, is asked each question as before."""
    rows = reply.get("results")
    total = reply.get("total")
    if not isinstance(rows, list) or reply.get("has_more") is not False \
            or not isinstance(total, int) or total != len(rows):
        return None
    for row in rows:
        if not isinstance(row, dict) or not row.get("id") or not isinstance(
                row.get("status"), str) or not isinstance(row.get("version"), str) \
                or not row["version"]:
            return None
    return rows


def from_listing(rows: list[dict], arguments: dict[str, Any]) -> dict:
    """The page the server would answer `arguments` with, from the open items' full rows.

    The server filters status in SQL and tags case-insensitively, keeps `sort_order`, then
    pages; a lean row is `LEAN_FIELDS` (and `filed_from` where the item was filed from
    elsewhere) plus its `version`, and the page's `fields` names them in that order."""
    status = arguments.get("status")
    want = {t.lower() for t in arguments.get("tags") or []}
    matched = [r for r in rows if r.get("status") == status and (
        not want or want & {str(t).lower() for t in r.get("tags") or []})]
    limit, offset = int(arguments.get("limit", 25)), int(arguments.get("offset", 0))
    page = copy.deepcopy(matched[offset:offset + limit])
    out: dict[str, Any] = {"total": len(matched), "limit": limit, "offset": offset,
                           "has_more": offset + limit < len(matched)}
    if arguments.get("fields") != "full":
        keep = (*LEAN_FIELDS, "filed_from", "version")
        page = [{k: r[k] for k in keep if k in r} for r in page]
        fields = list(LEAN_FIELDS)
        if any(r.get("filed_from") for r in matched):
            fields.append("filed_from")
        # The server names `version` last, after it has put one on each row of the page.
        fields.append("version")
        out["fields"] = fields
    out["results"] = page
    return out


class Board:
    """The open items as the last `changed_since` answer left them (GRPH-3509)."""

    def __init__(self, marker: str, rows: dict[str, dict], order: list[str],
                 at: float) -> None:
        self.marker, self.rows, self.order, self.at = marker, rows, order, at

    def applied(self, reply: dict, at: float) -> "Board | None":
        """This board with `reply` applied, or None when the two do not add up to a whole
        board: then nothing is answered from it.

        `has_more` other than false means the server did not send the whole scope. A
        marker from that answer leaves out later rows, and applying it would cache a
        board that never reports an edit to them (GRPH-3509). Absent is the same: a
        reply that does not say it is complete is not one."""
        if reply.get("has_more") is not False:
            return None
        rows = {} if reply.get("reset") else dict(self.rows)
        for item in reply.get("removed") or []:
            rows.pop(str(item), None)
        for row in reply.get("results") or []:
            if isinstance(row, dict) and row.get("id"):
                rows[str(row["id"])] = row
        order = reply.get("order")
        order = self.order if order is None else [str(i) for i in order]
        marker = reply.get("marker")
        if not isinstance(marker, str) or len(order) != len(rows) \
                or reply.get("total") != len(rows) or any(i not in rows for i in order) \
                or complete({"results": list(rows.values()), "total": len(rows),
                             "has_more": False}) is None:
            return None
        return Board(marker, rows, order, at)


def _named(arguments: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for key in ("id", "item", "item_id", "a", "b", "items"):
        value = arguments.get(key)
        for one in value if isinstance(value, (list, tuple)) else (value,):
            if isinstance(one, str) and one:
                found.add(one)
    return found

#: REST posts that land on an item: evidence the supervisor observed, and the attempt records
#: its brief reports.
ITEM_POSTS: frozenset[str] = frozenset({"/api/fleet/observations", "/api/fleet/attempts"})


def writes(tool: str) -> bool:
    return tool not in READS and not tool.startswith(_READ_PREFIXES)


class ItemCache:
    """One credential's view. Thread-safe: `gbfleet mcp` ticks on a thread of its own."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        #: (item id, the call's other arguments) -> (version, answer)
        self._answers: dict[tuple[str, str], tuple[str, dict]] = {}
        #: item id -> (version on the newest list row, when that page was asked for)
        self._listed: dict[str, tuple[str, float]] = {}
        #: A write invalidated this item's row or named it since its last read.
        self._written: set[str] = set()
        #: (project the read named, item id) -> when the server said it names no item
        self._absent: dict[tuple[str, str], float] = {}
        #: Moves on every loss of trust. A page asked for before a write and answered after it
        #: may show the board from before, so it is not recorded.
        self._epoch = 0
        #: item id -> (version, when stored) for a held done answer that links to nothing
        self._done: dict[str, tuple[str, float]] = {}
        #: the shared listing's question -> its board (GRPH-3509)
        self._boards: dict[str, Board] = {}
        #: The server refused `changed_since`: it is one from before GRPH-3509.
        self._no_delta = False

    @staticmethod
    def _key(arguments: dict[str, Any]) -> tuple[str, str]:
        # Another project or view is a different answer, so the arguments are part of the
        # key and not only the id.
        rest = {k: v for k, v in arguments.items() if k != "id"}
        return str(arguments.get("id") or ""), json.dumps(rest, sort_keys=True, default=str)

    def begin(self) -> tuple[int, float]:
        """Taken before a request; `store` and `listed` are given it back with the reply."""
        with self._lock:
            return self._epoch, self._clock()

    @staticmethod
    def holds(arguments: dict[str, Any]) -> bool:
        """Whether this question's answer may be kept: only a read that leaves the brief out.
        `version` does not cover what the brief says about the project."""
        return arguments.get("include_brief") is False

    def answer(self, arguments: dict[str, Any]) -> tuple[dict | None, str]:
        """The held answer or the reason to read the server (GRPH-3509)."""
        if not self.holds(arguments):
            return None, "brief"
        key = self._key(arguments)
        with self._lock:
            held, row = self._answers.get(key), self._listed.get(key[0])
            if held is None:
                return None, "first_read"
            now = self._clock()
            if row is not None and now - row[1] <= TRUST_S:
                # A row read since vouches, or says the item moved.
                if row[0] != held[0]:
                    return None, "write_since" if key[0] in self._written else "no_list_row"
            else:
                done = self._done.get(key[0])
                if done is None or done[0] != held[0] or now - done[1] > DONE_TRUST_S:
                    if row is not None:
                        return None, "list_too_old"
                    return None, "write_since" if key[0] in self._written else "no_list_row"
            # A copy: callers edit what they were handed, and a shared dict would carry one
            # caller's edit into the next one's "server" answer.
            return copy.deepcopy(held[1]), ""

    def store(self, arguments: dict[str, Any], reply: dict) -> None:
        if not self.holds(arguments):
            return
        version = reply.get("version")
        key = self._key(arguments)
        with self._lock:
            if not isinstance(version, str) or not version:
                self._answers.pop(key, None)
                self._done.pop(key[0], None)
                return
            self._answers[key] = (version, copy.deepcopy(reply))
            self._written.discard(key[0])
            links = reply.get("links")
            if reply.get("status") == "done" and isinstance(links, list) and not links:
                self._done[key[0]] = (version, self._clock())
            else:
                self._done.pop(key[0], None)

    def delta(self, question: str) -> tuple[dict[str, Any], Board] | None:
        """What to add to the listing to ask only for changes, and the board the answer
        applies to. None for a server that refused it."""
        with self._lock:
            if self._no_delta:
                return None
            board = self._boards.get(question) or Board("", {}, [], 0.0)
            watch = list(dict.fromkeys(key[0] for key in self._answers if key[0]))
        extra: dict[str, Any] = {"changed_since": board.marker}
        if watch:
            extra["watch"] = watch[-WATCH_CAP:]
        return extra, board

    def looked(self, question: str, before: Board, reply: dict,
               began: tuple[int, float]) -> list[dict] | None:
        """The whole board after a `changed_since` answer, each row vouching for its item;
        None when it could not be put together, and the next look starts over."""
        board = before.applied(reply, began[1])
        with self._lock:
            if board is None:
                self._boards.pop(question, None)
                return None
            self._boards[question] = board
        rows = copy.deepcopy([board.rows[i] for i in board.order])
        self.listed({"results": rows}, began)
        return rows

    def no_delta(self) -> None:
        with self._lock:
            self._no_delta = True
            self._boards.clear()

    def worth_looking(self, question: str, arguments: dict[str, Any]) -> bool:
        """Whether a fresh look at the board could stand in for this read: an answer is
        held for it, and the board is old enough to be worth asking about."""
        if not self.holds(arguments):
            return False
        with self._lock:
            board = self._boards.get(question)
            return board is not None and self._key(arguments) in self._answers \
                and self._clock() - board.at >= REFRESH_MIN_S

    def listed(self, reply: dict, began: tuple[int, float]) -> None:
        rows = reply.get("results")
        if not isinstance(rows, list):
            return
        epoch, asked = began
        with self._lock:
            for row in rows:
                if not isinstance(row, dict) or not row.get("id"):
                    continue
                item, version = str(row["id"]), row.get("version")
                if epoch != self._epoch or not isinstance(version, str) or not version:
                    self._listed.pop(item, None)
                else:
                    self._listed[item] = (version, asked)

    def now(self) -> float:
        """This cache's clock, for a shared listing's age."""
        return self._clock()

    @property
    def epoch(self) -> int:
        """Moves whenever trust is lost. A shared listing taken at one epoch is not used at
        another (GRPH-3202)."""
        with self._lock:
            return self._epoch

    def note_absent(self, project: str, item: str) -> None:
        """The server answered `not_found` for `item`. Never call this for a read that failed
        any other way: a timeout says nothing about whether the item exists."""
        with self._lock:
            self._absent[(project, item)] = self._clock()

    def absent(self, project: str, item: str) -> bool:
        """Whether the server said, within `ABSENT_S`, that `item` names no item."""
        with self._lock:
            said = self._absent.get((project, item))
            if said is None:
                return False
            if self._clock() - said > ABSENT_S:
                del self._absent[(project, item)]
                return False
            return True

    def distrust(self, item: str | None = None, *, write: bool = False) -> None:
        """No list row read so far vouches for `item` (every item when None). The answers stay:
        the next page may show their version unchanged.

        A done item's own standing ends only when it is named: a child exiting does not
        reopen an item nothing links to."""
        with self._lock:
            self._epoch += 1
            if item is None:
                if write:
                    self._written.update(self._listed)
                self._listed.clear()
            else:
                if write:
                    self._written.add(item)
                self._listed.pop(item, None)
                self._done.pop(item, None)

    def wrote(self, tool: str, arguments: dict[str, Any]) -> None:
        if tool == "heartbeat":
            if arguments.get("id"):
                self.distrust(str(arguments["id"]), write=True)
            return
        named = _named(arguments)
        with self._lock:
            self._written.update(named)
            for item in named:
                self._done.pop(item, None)
        self.distrust(write=True)


_shared: dict[tuple, ItemCache] = {}
_shared_lock = threading.Lock()


def shared(base_url: str, api_key: str, transport: Any = None) -> ItemCache:
    """The process's one cache for a credential.

    A drain holds several clients on one key (planner, supervisor, merger). One of them lists
    and another reads, and a write by any of them ends the trust of all. Never shared across
    keys: what an item read says depends on what its reader may see. `transport` is a test's
    injected server, and a different server is a different board."""
    key = (base_url.rstrip("/"), api_key, transport)
    with _shared_lock:
        return _shared.setdefault(key, ItemCache())


def distrust(client: Any, item: str | None = None) -> None:
    """Make `client` read the server for `item` (every item when None) until it lists again.

    Tolerates None and a stand-in with no cache: such a client reads the server every time."""
    cache = getattr(client, "item_cache", None)
    if isinstance(cache, ItemCache):
        cache.distrust(item)
    # What follows is decided from what just happened outside (a child's exit), not from
    # the pass's shared listing: its rows are no longer what a write is checked against.
    settle = getattr(getattr(client, "reads", None), "settle", None)
    if callable(settle):
        settle(None if item is None else [item])
