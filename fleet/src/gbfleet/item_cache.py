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
        #: (project the read named, item id) -> when the server said it names no item
        self._absent: dict[tuple[str, str], float] = {}
        #: Moves on every loss of trust. A page asked for before a write and answered after it
        #: may show the board from before, so it is not recorded.
        self._epoch = 0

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

    def answer(self, arguments: dict[str, Any]) -> dict | None:
        """The held answer, when a list row still vouches for it. None: read the server."""
        if not self.holds(arguments):
            return None
        key = self._key(arguments)
        with self._lock:
            held, row = self._answers.get(key), self._listed.get(key[0])
            if held is None or row is None:
                return None
            if row[0] != held[0] or self._clock() - row[1] > TRUST_S:
                return None
            # A copy: callers edit what they were handed, and a shared dict would carry one
            # caller's edit into the next one's "server" answer.
            return copy.deepcopy(held[1])

    def store(self, arguments: dict[str, Any], reply: dict) -> None:
        if not self.holds(arguments):
            return
        version = reply.get("version")
        key = self._key(arguments)
        with self._lock:
            if not isinstance(version, str) or not version:
                self._answers.pop(key, None)
                return
            self._answers[key] = (version, copy.deepcopy(reply))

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

    def distrust(self, item: str | None = None) -> None:
        """No list row read so far vouches for `item` (every item when None). The answers stay:
        the next page may show their version unchanged."""
        with self._lock:
            self._epoch += 1
            if item is None:
                self._listed.clear()
            else:
                self._listed.pop(item, None)

    def wrote(self, tool: str, arguments: dict[str, Any]) -> None:
        if tool == "heartbeat":
            if arguments.get("id"):
                self.distrust(str(arguments["id"]))
            return
        self.distrust()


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
