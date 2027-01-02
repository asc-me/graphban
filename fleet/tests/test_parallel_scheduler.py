"""The drain talks to a server that partitions a scope union, and names what held a ticket.

GRPH-3798. A multi-scope drain asks `collision_clusters` once for all its scopes. A server
that takes `scopes` joins only the drain's own tickets, except that a ticket someone holds
or that is in review still holds its files. An older server takes the old unscoped call and
the fleet keeps its client-side restriction.
"""
from __future__ import annotations

from gbfleet import cycle_ledger as ledger_mod
from gbfleet import scheduler, until
from gbfleet.scheduler import Scope
from gbfleet.until import Wave

A, B = "GRPH-P1", "GRPH-P2"
SCOPES = [Scope(A, "prd"), Scope(B, "prd")]


class Server:
    def __init__(self, clusters, items, *, scopes_supported=True):
        self.clusters = clusters
        self.items = items
        self.scopes_supported = scopes_supported
        self.calls: list[tuple[str, dict]] = []

    def list_tools(self):
        props = {"scopes": {"type": "array"}} if self.scopes_supported else {
            "prd_id": {"type": "string"}}
        return [{"name": "collision_clusters",
                 "inputSchema": {"type": "object", "properties": props}}]

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "collision_clusters":
            return {"clusters": [dict(c) for c in self.clusters]}
        if tool == "search_items":
            rows = [{"id": k, **v} for k, v in self.items.items()
                    if v.get("status", "next") == kw.get("status")]
            return {"results": rows}
        if tool == "fleet_status":
            return {"agents": []}
        if tool == "get_item_details":
            return {"id": kw["id"], "status": "review", "blocked_by": []}
        raise AssertionError(tool)


def test_the_scope_union_is_sent_once_and_two_clusters_get_two_seats():
    """Two in-scope tickets the server partitioned apart are two seats: the drain asks for
    its union in one call and never once per PRD."""
    server = Server([{"items": ["A-1"], "areas": ["svc/a.py"]},
                     {"items": ["B-1"], "areas": ["svc/b.py"]}],
                    {"A-1": {"prd_id": A, "status": "next"},
                     "B-1": {"prd_id": B, "status": "next"}})
    need = until._wanted_workers(server, server, live_n=0, max_workers=4,
                                 scopes=SCOPES, ours=set())
    assert need == 2
    divvy = [kw for tool, kw in server.calls if tool == "collision_clusters"]
    assert divvy == [{"scopes": [{"kind": "prd", "scope": A},
                                 {"kind": "prd", "scope": B}]}]


def test_an_older_server_keeps_the_old_unscoped_call_and_restriction():
    """No `scopes` in its manifest: the fleet sends what it always sent, and still drops the
    outside member from the cluster as today."""
    server = Server([{"items": ["A-1", "X-1", "B-1"]}],
                    {"A-1": {"prd_id": A, "status": "next"},
                     "B-1": {"prd_id": B, "status": "next"},
                     "X-1": {"prd_id": "GRPH-P9", "status": "next"}},
                    scopes_supported=False)
    need = until._wanted_workers(server, server, live_n=0, max_workers=4,
                                 scopes=SCOPES, ours=set())
    assert need == 1
    divvy = [kw for tool, kw in server.calls if tool == "collision_clusters"]
    assert divvy == [{}]
    # The outside member is dropped by the client, as an older server requires.
    got = until._clusters(server, None, scopes=SCOPES, ours=set())
    assert [c["items"] for c in got["clusters"]] == [["A-1", "B-1"]]


def _pass_with_log(monkeypatch, clusters, items, *, ours=set()):
    server = Server(clusters, items)
    wave = Wave()
    wave.cycle = ledger_mod.CycleLedger()
    owner = scheduler.CycleOwners(SCOPES)
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda name, **f: seen.append((name, f)))
    need = until._wanted_workers(server, server, live_n=0, max_workers=4, scopes=SCOPES,
                                 ours=ours, owner=owner, wave=wave)
    wave.cycle.report_left()
    return need, wave.cycle, seen


def test_a_ready_ticket_held_by_a_seat_is_named_with_the_seat_in_the_log(monkeypatch):
    clusters = [{"items": ["A-1"], "held_by": ["GRPH-A9"], "free_in": 60,
                 "held_because": [{"area": "svc/a.py", "reserved": "svc/a.py",
                                   "by": "GRPH-A9", "rule": "exact"}]}]
    items = {"A-1": {"prd_id": A, "status": "next"}}
    need, ledger, seen = _pass_with_log(monkeypatch, clusters, items)

    assert need == 0
    left = ledger.left()
    assert [r["item"] for r in left] == ["A-1"]
    assert "GRPH-A9" in left[0]["reason"]
    log = [f["detail"] for name, f in seen if name == "ready_item_left"]
    assert log and "A-1" in log[0] and "GRPH-A9" in log[0], seen
    # The pass sentence the reported run logged names the ticket and the seat too.
    from gbfleet import until as until_mod

    wave = Wave()
    wave.cycle = ledger
    said = until_mod._review_before_build(wave, [{"id": "R-1"}], wanted=1)
    assert "A-1" in said and "GRPH-A9" in said, said


def test_a_ready_ticket_held_by_a_ticket_is_named_with_that_ticket(monkeypatch):
    clusters = [{"items": ["A-1"], "held_by": ["review"],
                 "held_because": [{"reserved": "review", "by": "R-1",
                                   "holds": ["migrations/0001_x.py"], "held": ["A-1"],
                                   "live_holder": "GRPH-A9", "lapse": None, "lapses_in": 300,
                                   "hard": True,
                                   "rule": "R-1 is in review with live reviewer GRPH-A9"}]}]
    items = {"A-1": {"prd_id": A, "status": "next"}}
    need, ledger, seen = _pass_with_log(monkeypatch, clusters, items)

    assert need == 0
    left = ledger.left()
    assert [r["item"] for r in left] == ["A-1"]
    assert "R-1" in left[0]["reason"]
    log = [f["detail"] for name, f in seen if name == "ready_item_left"]
    assert log and "A-1" in log[0] and "R-1" in log[0], seen


def test_a_stripped_sibling_ready_ticket_is_named_with_the_holding_ticket(monkeypatch):
    """A hard review hold strips the ready sibling from `items` and names it in `held`; the
    cycle log still names the ready ticket and the review ticket holding it."""
    clusters = [{"items": ["R-1"], "held_by": ["review"],
                 "held_because": [{"reserved": "review", "by": "R-1",
                                   "holds": ["migrations/0001_x.py"], "held": ["A-1"],
                                   "live_holder": "GRPH-A9", "lapse": None, "lapses_in": 300,
                                   "hard": True,
                                   "rule": "R-1 is in review with live reviewer GRPH-A9"}]}]
    items = {"A-1": {"prd_id": A, "status": "next"},
             "R-1": {"prd_id": A, "status": "review"}}
    need, ledger, seen = _pass_with_log(monkeypatch, clusters, items)

    assert need == 0
    left = {r["item"]: r["reason"] for r in ledger.left()}
    assert "A-1" in left and "R-1" in left["A-1"], left
    log = [f["detail"] for name, f in seen if name == "ready_item_left"]
    assert log and "A-1" in log[0] and "R-1" in log[0], seen


def test_a_ready_ticket_held_by_this_drains_own_seat_names_the_seat():
    """`hold_own_seats` labels the hold `drain-seat`; the log names the actual seat."""
    server = Server([{"items": ["B-1"], "areas": ["svc/shared.py"],
                      "soft_overlap": [{"area": "svc/shared.py",
                                        "reserved": "svc/shared.py", "by": "GRPH-A7"}]}],
                    {"B-1": {"prd_id": B, "status": "next"}})
    wave = Wave()
    wave.cycle = ledger_mod.CycleLedger()
    owner = scheduler.CycleOwners(SCOPES)
    need = until._wanted_workers(server, server, live_n=1, max_workers=4, scopes=SCOPES,
                                 ours={"GRPH-A7"}, owner=owner, wave=wave)
    assert need == 0
    left = {r["item"]: r["reason"] for r in wave.cycle.left()}
    assert "GRPH-A7" in left["B-1"], left
    assert "drain-seat" not in left["B-1"]
