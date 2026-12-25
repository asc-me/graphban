"""The parallel scheduler of a multi-scope drain (GRPH-2396, P122 "Parallel scheduler").

Acceptance: with two PRDs whose items touch the same file, the drain never runs two seats on
that file at once. With two PRDs that touch no common files, seats run for both at the same
time, up to the caps.

The server's half (one project-wide cluster for a shared file; `soft_overlap` naming the seat
that holds it once claimed; `oldest_ready` and `blocking_line_fix`) is pinned in
backend/tests/test_drain_clusters.py. This file pins the drain's half against replies of that
shape.
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from gbfleet import headroom, scheduler, until
from gbfleet.client import ServerUnreachable
from gbfleet.headroom import Headroom
from gbfleet.scheduler import Scope

A, B, L = "GRPH-P1", "GRPH-P2", "GRPH-L1"
SCOPES = [Scope(A, "prd"), Scope(B, "prd")]


class _Server:
    """A planner and supervisor in one: the unscoped divvy, the items, and delegate."""

    def __init__(self, clusters, items, details=None):
        self.clusters = clusters
        self.items = items  # key -> {"prd_id":..., "line_id":..., "status":...}
        self.details = details or {}
        self.calls: list[tuple[str, dict]] = []
        self.delegated: list[dict] = []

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
            return dict(self.details[kw["id"]])
        if tool == "delegate":
            self.delegated.append(kw)
            return {"enrolment_code": "WORKER-X", "bound_only": bool(kw.get("bound_only"))}
        raise AssertionError(tool)


def _wanted(server, scopes=SCOPES, *, live_n=0, max_workers=4, capacity=None, ours=None,
            live_scopes=None):
    return until._wanted_workers(server, server, live_n=live_n, max_workers=max_workers,
                                 scopes=scopes, ours=ours, capacity=capacity,
                                 live_scopes=live_scopes)


# ---- the acceptance -----------------------------------------------------------------------

def test_two_prds_on_one_file_get_one_seat_not_two():
    """The server partitions the whole project, so a file both PRDs touch is ONE cluster,
    and one cluster is one seat however many slots there are.

    Sabotage: send `prd_id` on the drain's divvy (per-scope reads) — the server would answer
    one cluster per PRD and this reads 2. Here, the assertion on the call catches it."""
    server = _Server([{"items": ["A-1", "B-1"], "areas": ["svc/shared.py"]}],
                     {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}})
    assert _wanted(server, max_workers=4) == 1
    divvy = [kw for tool, kw in server.calls if tool == "collision_clusters"]
    assert divvy and all("prd_id" not in kw for kw in divvy)


def test_the_second_prd_waits_while_the_drains_seat_holds_the_file():
    """Seat 1 claimed A-1; it left the pool, and B-1 on the same file is a cluster of its own
    that the server lets through as a SOFT overlap. The drain holds it: never two seats on
    that file. Sabotage: drop `hold_own_seats` from `arrange` and this reads 1."""
    server = _Server(
        [{"items": ["B-1"], "areas": ["svc/shared.py"],
          "soft_overlap": [{"area": "svc/shared.py", "reserved": "svc/shared.py",
                            "by": "GRPH-A7"}]}],
        {"A-1": {"prd_id": A, "status": "in_progress"}, "B-1": {"prd_id": B}})
    assert _wanted(server, live_n=1, ours={"GRPH-A7"}) == 0


def test_a_soft_overlap_with_somebody_elses_agent_does_not_hold():
    """Not this drain's seat: the server's soft-overlap rule stands (GRPH-1389)."""
    server = _Server(
        [{"items": ["B-1"], "soft_overlap": [{"area": "x", "reserved": "x", "by": "GRPH-A9"}]}],
        {"B-1": {"prd_id": B}})
    assert _wanted(server, ours={"GRPH-A7"}) == 1


def test_unknown_seats_hold_every_soft_overlap():
    """`ours=None` is "cannot say which agents are mine", not "none of them are"."""
    server = _Server(
        [{"items": ["B-1"], "soft_overlap": [{"area": "x", "reserved": "x", "by": "GRPH-A9"}]}],
        {"B-1": {"prd_id": B}})
    assert _wanted(server, ours=None) == 0


def test_two_prds_on_disjoint_files_run_at_once_up_to_the_caps():
    """Two clusters, one per PRD: both seated. Then each cap binds on its own."""
    clusters = [{"items": ["A-1"], "areas": ["svc/a.py"]},
                {"items": ["B-1"], "areas": ["web/b.tsx"]}]
    items = {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}}
    assert _wanted(_Server(clusters, items), max_workers=4) == 2
    assert _wanted(_Server(clusters, items), max_workers=1) == 1
    assert _wanted(_Server(clusters, items), max_workers=4, live_n=3) == 1
    assert _wanted(_Server(clusters, items), max_workers=4, capacity=1) == 1
    assert _wanted(_Server(clusters, items), max_workers=4, capacity=0) == 0


def test_both_scopes_are_seated_not_only_the_first():
    """Every free seat goes to ready work, whichever scope it belongs to."""
    clusters = [{"items": ["A-1"]}, {"items": ["A-2"]}, {"items": ["B-1"]}]
    items = {"A-1": {"prd_id": A}, "A-2": {"prd_id": A}, "B-1": {"prd_id": B}}
    server = _Server(clusters, items)
    got = scheduler.cycle(server, SCOPES, ours=set())
    seated = scheduler.plan(got["clusters"], SCOPES, live_n=0, max_workers=3, capacity=None)
    assert sorted(c["seat_scope"] for c in seated.chosen) == [A, A, B]


def test_work_outside_the_drain_is_not_offered_but_still_serializes():
    """A cluster joined through an item of a PRD not in the drain keeps only the drain's
    members — and stays ONE cluster, so the two drain items it joined are still one seat."""
    server = _Server([{"items": ["A-1", "X-1", "B-1"]}, {"items": ["X-2"]}],
                     {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}, "X-1": {"prd_id": "GRPH-P9"},
                      "X-2": {"prd_id": "GRPH-P9"}})
    got = scheduler.cycle(server, SCOPES, ours=set())
    assert [c["items"] for c in got["clusters"]] == [["A-1", "B-1"]]
    assert got["clusters"][0]["scopes"] == [A, B]


# ---- ordering -----------------------------------------------------------------------------

def _ordered(clusters, scopes):
    return [c["items"][0] for c in scheduler.order(clusters, scopes)]


def test_a_blocking_line_fix_goes_first_then_priority_then_age():
    scopes = [Scope(A, "prd", priority=2), Scope(B, "prd", priority=1), Scope(L, "line")]
    clusters = [
        {"items": ["A-old"], "scopes": [A], "oldest_ready": "2026-01-01T00:00:00+00:00"},
        {"items": ["B-new"], "scopes": [B], "oldest_ready": "2026-12-01T00:00:00+00:00"},
        {"items": ["B-old"], "scopes": [B], "oldest_ready": "2026-06-01T00:00:00+00:00"},
        {"items": ["L-fix"], "scopes": [L], "oldest_ready": "2026-12-10T00:00:00+00:00",
         "blocking_line_fix": True},
        {"items": ["L-other"], "scopes": [L], "oldest_ready": "2025-01-01T00:00:00+00:00"},
    ]
    # The line fix jumps every priority; priority 1 before 2; an unprioritised scope last,
    # however old its work; within a priority, the oldest ready item first.
    assert _ordered(clusters, scopes) == ["L-fix", "B-old", "B-new", "A-old", "L-other"]


def test_an_unknown_age_is_not_the_oldest():
    clusters = [{"items": ["no-age"], "scopes": [A], "oldest_ready": None},
                {"items": ["aged"], "scopes": [A], "oldest_ready": "2026-12-01T00:00:00+00:00"}]
    assert _ordered(clusters, [Scope(A)]) == ["aged", "no-age"]


def test_the_seat_goes_to_the_higher_priority_scope_when_clusters_outnumber_seats():
    """The caller side: ONE slot, two scopes — the seat is the priority scope's."""
    server = _Server([{"items": ["A-1"], "oldest_ready": "2026-01-01T00:00:00+00:00"},
                      {"items": ["B-1"], "oldest_ready": "2026-12-01T00:00:00+00:00"}],
                     {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}})
    scopes = [Scope(A, priority=5), Scope(B, priority=1)]
    got = scheduler.cycle(server, scopes, ours=set())
    seated = scheduler.plan(got["clusters"], scopes, live_n=0, max_workers=1, capacity=None)
    assert [c["items"] for c in seated.chosen] == [["B-1"]]
    assert seated.bound == "max_workers"


# ---- per-scope ceilings -------------------------------------------------------------------

def test_a_scope_at_its_ceiling_yields_its_seat_to_another_scope():
    """A ceiling stops THAT scope, not the drain. Sabotage: ignore `max_seats` in `plan` and
    A's second cluster takes the seat."""
    scopes = [Scope(A, priority=1, max_seats=1), Scope(B, priority=2)]
    clusters = [{"items": ["A-2"], "scopes": [A]}, {"items": ["B-1"], "scopes": [B]}]
    seated = scheduler.plan(clusters, scopes, live_n=1, max_workers=4, capacity=None,
                            live_scopes=Counter({A: 1}))
    assert [c["items"] for c in seated.chosen] == [["B-1"]]
    assert seated.capped == [A]


def test_a_two_scope_cluster_takes_its_seat_under_the_scope_with_room():
    scopes = [Scope(A, priority=1, max_seats=1), Scope(B, priority=2)]
    seated = scheduler.plan([{"items": ["A-1", "B-1"], "scopes": [A, B]}], scopes,
                            live_n=1, max_workers=4, capacity=None,
                            live_scopes=Counter({A: 1}))
    assert [c["seat_scope"] for c in seated.chosen] == [B]


def test_live_seats_count_against_each_scope_they_hold():
    owner = {"A-1": [A], "B-1": [B], "AB": [A, B]}
    assert scheduler.live_by_scope([["A-1"], ["AB"], ["B-1", "A-1"]], owner) == Counter(
        {A: 3, B: 2})


def test_the_ceiling_binds_through_wanted_workers():
    """Caller side: `_wanted_workers` passes `live_scopes` to the plan. Sabotage: drop it
    from the call and this reads 1."""
    server = _Server([{"items": ["A-2"]}], {"A-2": {"prd_id": A}})
    assert _wanted(server, [Scope(A, max_seats=1)], live_n=1,
                   live_scopes=Counter({A: 1})) == 0


# ---- the record and the ledger sweep ------------------------------------------------------

def test_a_scope_reads_from_the_drain_record():
    s = Scope.from_record({"scope": L, "kind": "line", "priority": 3, "max_seats": 2,
                           "tiers": {}, "allow": []})
    assert s == Scope(L, "line", 3, 2)
    assert Scope.from_record({"scope": A, "kind": "prd", "priority": None}).priority is None


def test_owners_reads_the_ledger_once_per_status_however_many_scopes():
    items = {f"I-{n}": {"prd_id": A if n % 2 else B} for n in range(6)}
    items["L-1"] = {"line_id": L, "status": "review"}
    server = _Server([], items)
    got = scheduler.owners(server, [Scope(A), Scope(B), Scope(L, "line")])
    assert got["L-1"] == [L] and got["I-1"] == [A] and got["I-2"] == [B]
    assert sum(1 for tool, _ in server.calls if tool == "search_items") == len(
        scheduler.CLUSTER_STATUSES)


# ---- delegation follows the plan ----------------------------------------------------------

def _detail(key, status="next"):
    return {"id": key, "status": status, "blocker": "",
            "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap"},
                      "blocked_by": []}}


def test_delegation_binds_the_seat_to_the_clusters_scope(tmp_path: Path):
    """A line cluster's seat is bound the way a `--line` wave's is (bound_only); a PRD
    cluster's carries that PRD as its scope — never a wave-wide `prd`."""
    server = _Server([{"items": ["L-1"], "blocking_line_fix": True}, {"items": ["A-1"]}],
                     {"L-1": {"line_id": L}, "A-1": {"prd_id": A}},
                     {"L-1": _detail("L-1"), "A-1": _detail("A-1")})
    scopes = [Scope(A, "prd", priority=1), Scope(L, "line")]
    delegated: set[str] = set()
    seed, _code, _want = until._delegate_next(server, "GRPH-A1", "w", delegated, None,
                                              repo=tmp_path, base="", scopes=scopes, ours=set())
    assert seed == "L-1"
    assert server.delegated[-1].get("bound_only") is True and "scope" not in server.delegated[-1]
    seed, _code, _want = until._delegate_next(server, "GRPH-A1", "w", delegated, None,
                                              repo=tmp_path, base="", scopes=scopes, ours=set())
    assert seed == "A-1" and server.delegated[-1].get("scope") == A


def test_delegation_keeps_the_drains_order_over_seed_status(tmp_path: Path):
    """A `backlog` seed of the priority scope is offered before a `next` seed of a lower one.
    Sabotage: keep the `_ready_rank` re-sort for drains and B-1 is delegated."""
    server = _Server([{"items": ["B-1"]}, {"items": ["A-1"]}],
                     {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}},
                     {"A-1": _detail("A-1", "backlog"), "B-1": _detail("B-1", "next")})
    scopes = [Scope(A, priority=1), Scope(B, priority=2)]
    seed, _c, _w = until._delegate_next(server, "GRPH-A1", "w", set(), None, repo=tmp_path,
                                        base="", scopes=scopes, ours=set())
    assert seed == "A-1"


def test_delegation_skips_a_scope_at_its_ceiling(tmp_path: Path):
    server = _Server([{"items": ["A-1"]}, {"items": ["B-1"]}],
                     {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}},
                     {"A-1": _detail("A-1"), "B-1": _detail("B-1")})
    scopes = [Scope(A, priority=1, max_seats=1), Scope(B, priority=2)]
    seed, _c, _w = until._delegate_next(server, "GRPH-A1", "w", set(), None, repo=tmp_path,
                                        base="", scopes=scopes, ours=set(),
                                        live_scopes=Counter({A: 1}))
    assert seed == "B-1"


def _shared(clusters, items, scopes, *, delegated=None, live_scopes=None, tmp_path):
    details = {k: _detail(k) for k in items}
    server = _Server(clusters, items, details)
    seed, _c, _w = until._delegate_next(server, "GRPH-A1", "w", delegated or set(), None,
                                        repo=tmp_path, base="", scopes=scopes, ours=set(),
                                        live_scopes=live_scopes)
    return server, seed


@pytest.mark.parametrize("first", ["A-1", "B-1"])
def test_a_mixed_cluster_binds_each_seat_to_its_own_items_prd(tmp_path: Path, first):
    """GRPH-2971. One cluster holds an item of each PRD; the cluster is seated under the
    better scope (A). Whichever member is delegated, its seat carries ITS PRD. Sabotage: bind
    to the cluster's `seat_scope` (the code before) and B-1's seat says A — refused at claim
    as out-of-scope."""
    other = "B-1" if first == "A-1" else "A-1"
    server, seed = _shared([{"items": ["A-1", "B-1"]}],
                           {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}},
                           [Scope(A, priority=1), Scope(B, priority=2)],
                           delegated={other}, tmp_path=tmp_path)
    assert seed == first
    assert server.delegated[-1]["scope"] == {"A-1": A, "B-1": B}[first]


def test_a_member_in_none_of_the_drains_scopes_is_passed_over(tmp_path: Path):
    """X-1 is on a PRD this drain does not serve: it is never delegated, and the next member
    that is in scope is."""
    server, seed = _shared([{"items": ["X-1", "A-1"]}],
                           {"X-1": {"prd_id": "GRPH-P9"}, "A-1": {"prd_id": A}},
                           SCOPES, tmp_path=tmp_path)
    assert seed == "A-1" and server.delegated[-1]["scope"] == A
    assert [kw["id"] for kw in server.delegated] == ["A-1"]


def test_bound_scope_passes_over_an_item_out_of_every_scope():
    from gbfleet import until_delegate
    assert until_delegate._bound_scope("X-1", A, SCOPES, {"A-1": [A]}, None) == (
        None, "in none of this drain's scopes")


def test_an_item_whose_scope_is_full_is_not_delegated_under_another(tmp_path: Path):
    """A is at max_seats, so the cluster is seated under B. A-1 (first by rank) is not put on
    a B seat; B-1 is delegated under B."""
    server, seed = _shared([{"items": ["A-1", "B-1"]}],
                           {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}},
                           [Scope(A, priority=1, max_seats=1), Scope(B, priority=2)],
                           live_scopes=Counter({A: 1}), tmp_path=tmp_path)
    assert seed == "B-1"
    assert [(kw["id"], kw.get("scope")) for kw in server.delegated] == [("B-1", B)]


def test_a_member_off_the_clusters_scope_takes_its_own_when_it_has_room(tmp_path: Path):
    """B has room but A does too: the cluster is seated under A, and B-1 (A-1 already
    delegated) is bound under B, counted against B's ceiling, not A's."""
    server, seed = _shared([{"items": ["A-1", "B-1"]}],
                           {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}},
                           [Scope(A, priority=1), Scope(B, priority=2, max_seats=2)],
                           delegated={"A-1"}, live_scopes=Counter({B: 1}), tmp_path=tmp_path)
    assert seed == "B-1" and server.delegated[-1]["scope"] == B
    # B full: B-1 waits, and is not seated under A, whose ceiling has room.
    server, seed = _shared([{"items": ["A-1", "B-1"]}],
                           {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}},
                           [Scope(A, priority=1), Scope(B, priority=2, max_seats=1)],
                           delegated={"A-1"}, live_scopes=Counter({B: 1}), tmp_path=tmp_path)
    assert seed is None and server.delegated == []


def test_a_line_item_and_a_prd_item_in_one_cluster_get_their_own_kind(tmp_path: Path):
    items = {"L-1": {"line_id": L}, "A-1": {"prd_id": A}}
    scopes = [Scope(A, "prd", priority=1), Scope(L, "line")]
    server, seed = _shared([{"items": ["L-1", "A-1"]}], items, scopes,
                           delegated={"A-1"}, tmp_path=tmp_path)
    assert seed == "L-1"
    assert server.delegated[-1].get("bound_only") is True and "scope" not in server.delegated[-1]
    server, seed = _shared([{"items": ["L-1", "A-1"]}], items, scopes,
                           delegated={"L-1"}, tmp_path=tmp_path)
    assert seed == "A-1" and server.delegated[-1]["scope"] == A


def test_a_single_scope_wave_sends_what_it_sent_before(tmp_path: Path):
    """No `scopes`: the `--prd` divvy is still filtered by the server, as before."""
    server = _Server([{"items": ["A-1"]}], {"A-1": {"prd_id": A}}, {"A-1": _detail("A-1")})
    until._delegate_next(server, "GRPH-A1", "w", set(), None, prd=A, repo=tmp_path, base="")
    divvy = [kw for tool, kw in server.calls if tool == "collision_clusters"]
    assert divvy == [{"prd_id": A}]
    assert server.delegated[-1].get("scope") == A


# ---- host capacity ------------------------------------------------------------------------

GB = 1024**3
CHILD = headroom.DEFAULT_CHILD_MEMORY


def _on_path(*present):
    return lambda binary: f"/usr/bin/{binary}" if binary in present else None


def test_capacity_is_the_memory_gates_count_with_an_installed_adapter():
    room = Headroom(CHILD, read=lambda: headroom.RESERVE + 3 * CHILD)
    cap = headroom.host_capacity(room, 1, ["claude"], which=_on_path("claude"))
    assert cap.seats == 3 and cap.adapters == ("claude",)


def test_an_adapter_not_installed_or_out_of_quota_offers_no_seats():
    room = Headroom(CHILD, read=lambda: 64 * GB)
    cap = headroom.host_capacity(room, 0, ["claude", "codex"], out_of_quota={"claude"},
                                 which=_on_path("claude"))
    assert cap.seats == 0
    assert "claude: out of quota" in cap.reason and "codex not installed" in cap.reason
    # One usable adapter is enough for the memory gate to decide.
    cap = headroom.host_capacity(room, 0, ["claude", "codex"], out_of_quota={"claude"},
                                 which=_on_path("claude", "codex"))
    assert cap.seats and cap.seats > 0 and cap.unavailable == ("claude: out of quota",)


def test_unmeasurable_memory_does_not_bind_but_no_adapter_still_does():
    room = Headroom(CHILD, read=lambda: None)
    assert headroom.host_capacity(room, 5, ["claude"], which=_on_path("claude")).seats is None
    assert headroom.host_capacity(room, 5, ["claude"], which=_on_path()).seats == 0


def test_the_first_child_is_never_gated_by_the_count_either():
    room = Headroom(CHILD, read=lambda: headroom.RESERVE)
    assert headroom.room_for(room, 0) == 1
    assert headroom.room_for(room, 1) == 0


# ---- one owner read per cycle (GRPH-2410) -------------------------------------------------

def test_a_cycle_s_owner_map_is_read_once_however_often_it_is_asked():
    """The seat count, its re-read before a mint and the delegation share one sweep."""
    server = _Server([{"items": ["A-1"]}], {"A-1": {"prd_id": A}})
    owner = scheduler.CycleOwners(SCOPES)
    for _ in range(3):
        until._clusters(server, None, scopes=SCOPES, ours=set(), owner=owner)
    sweeps = [kw for tool, kw in server.calls if tool == "search_items"]
    assert len(sweeps) == len(scheduler.CLUSTER_STATUSES) and owner.reads == 1
    assert [kw for tool, kw in server.calls if tool == "collision_clusters"] == [{}] * 3


def test_without_a_cycle_map_each_arrange_reads_its_own():
    """The scheduler's own contract is unchanged for a caller that holds no cycle map."""
    server = _Server([{"items": ["A-1"]}], {"A-1": {"prd_id": A}})
    for _ in range(2):
        until._clusters(server, None, scopes=SCOPES, ours=set())
    assert sum(1 for tool, _ in server.calls if tool == "search_items") == 2 * len(
        scheduler.CLUSTER_STATUSES)


def test_a_failed_owner_read_fails_the_cycle_and_is_not_kept():
    """A failed sweep raises out of the seat count — no seat on a stale or empty map — and
    caches nothing: the next ask reads again.

    Sabotage: cache `{}` on failure (or swallow the error) and `_wanted_workers` returns 0
    quietly, or the second read never happens."""
    class Flaky(_Server):
        fail = True

        def call(self, tool, **kw):
            if tool == "search_items" and self.fail:
                self.calls.append((tool, kw))
                raise ServerUnreachable("timed out", tool="search_items")
            return super().call(tool, **kw)

    server = Flaky([{"items": ["A-1"]}], {"A-1": {"prd_id": A}})
    owner = scheduler.CycleOwners(SCOPES)
    with pytest.raises(ServerUnreachable):
        until._wanted_workers(server, server, live_n=0, max_workers=4, scopes=SCOPES,
                              ours=set(), owner=owner)
    assert owner.reads == 0
    server.fail = False
    assert until._wanted_workers(server, server, live_n=0, max_workers=4, scopes=SCOPES,
                                 ours=set(), owner=owner) == 1
    assert owner.reads == 1


def _sweeping_board(scopes, items):
    """A drain run's board that notes, per sweep and per delegation, which cycle it was in.

    A cycle starts with the planner's read of the record (`planner_reads`), so the count at
    the moment of a call names its cycle. Only the `next` sweep is counted: one per owner
    read (the other statuses ride along with it)."""
    from tests.test_until_drain_record import Board, Ledger, _scope

    class Sweeping(Board):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.sweeps: Counter = Counter()
            self.seated: dict[str, int] = {}

        def rows(self, status):
            if status == "next":
                self.sweeps[self.planner_reads] += 1
            return super().rows(status)

    board = Sweeping(Ledger([_scope(k) for k in scopes]), items)
    board.on_delegate = lambda args: board.seated.setdefault(str(args["id"]),
                                                             board.planner_reads)
    return board


def test_one_drain_cycle_that_seats_an_item_sweeps_the_items_once(
        git_repo, tmp_path, scripts, state):
    """Acceptance 1. The cycle that seats GRPH-1 asked for the divvy three times (count,
    re-read, delegation) and read the owner map once.

    Sabotage: drop `"owner": cycle_owner` from `_drain_args` and this cycle sweeps 3 times."""
    from tests.test_until_drain_record import _go

    board = _sweeping_board([A], {"GRPH-1": {"prd_id": A}})
    delegations: list[dict] = []
    _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    assert [d["id"] for d in delegations] == ["GRPH-1"]
    cycle = board.seated["GRPH-1"]
    assert board.sweeps[cycle] == 1
    assert all(n <= 1 for n in board.sweeps.values()), board.sweeps


def test_an_item_moved_between_cycles_is_seated_under_its_new_scope(
        git_repo, tmp_path, scripts, state):
    """Acceptance 2. The map is never carried over: GRPH-2 moves from A to B while GRPH-1's
    seat is minted, and its own seat (a later cycle) is scoped to B.

    Sabotage: build the `CycleOwners` once before the loop and GRPH-2's seat says A."""
    from tests.test_until_drain_record import _go

    board = _sweeping_board([A, B], {"GRPH-1": {"prd_id": A}, "GRPH-2": {"prd_id": A}})

    def move(args):
        board.seated.setdefault(str(args["id"]), board.planner_reads)
        if args["id"] == "GRPH-1":
            board.items["GRPH-2"] = {"prd_id": B}

    board.on_delegate = move
    delegations: list[dict] = []
    _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    assert [(d["id"], d.get("scope")) for d in delegations] == [("GRPH-1", A), ("GRPH-2", B)]
    assert board.seated["GRPH-2"] > board.seated["GRPH-1"]


# ---- Read-only verification, beside the existing divvy and CI gate (GRPH-2955) -----------

def _candidate(key, scope=A, **fields):
    kind = "line_id" if scope == L else "prd_id"
    return {"id": key, "project_id": "core", "branch": "gb/" + key,
            "status": "review", kind: scope, **fields}


def _record(*scopes, agent="host-a"):
    return {"project_id": "core", "repo": "org/repo",
            "scopes": [{"kind": "line" if s == L else "prd", "scope": s} for s in scopes],
            "leases": [], "merger": {"agent_id": agent, "live": True, "expires_at": "later"}}


def _verification(monkeypatch, rows, agent="host-a", free=1):
    monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "other, core")
    run = scheduler.Verification.start("core", agent, "main", rows)
    run.drains = [_record(A, B, L)]
    run.checked = {key: ("unknown", f"tip-{key}") for key in run.rows}
    heads = {head: {"demand": 1, "pending_updates": 0} for _, head in run.checked.values()}
    run.capacity = {"org/repo": {"main": {"free_runners": free,
                                         "expires_at": 2_000_000_000, "heads": heads}}}
    return run


@pytest.mark.parametrize("count", [1, 40])
@pytest.mark.parametrize("scopes", [[Scope(A)], [Scope(L, "line")], [Scope(A), Scope(L, "line")]])
def test_observation_reuses_the_scoped_queue_without_calls(monkeypatch, count, scopes):
    from types import SimpleNamespace

    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=lambda: 100))
    server = _Server([], {})
    rows = [_candidate(f"I-{i}", scopes[i % len(scopes)].key) for i in range(count)]
    # The same item was returned by two scope listings. The second project even
    # reuses an item name. Neither is an additional verification.
    run = _verification(monkeypatch, rows + [rows[0], _candidate("outside", B),
                                           _candidate("wrong", project_id="other")])
    result = scheduler.cycle(server, scopes, verification=run)["verification"]
    assert sorted(d["item"] for d in result) == sorted(row["id"] for row in rows)
    assert server.calls == []
    assert sum(d["would"] == "admit" for d in result) == 1


def test_the_project_must_opt_in_even_for_a_gb_branch(monkeypatch):
    rows = [_candidate("I-1")]
    monkeypatch.delenv("GB_VERIFY_OBSERVE_PROJECTS", raising=False)
    assert scheduler.Verification.start("core", "a", "main", rows) is None
    monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "core-backup")
    assert scheduler.Verification.start("core", "a", "main", rows) is None


def test_two_drains_one_owner_expiry_and_no_lost_update(monkeypatch):
    rows = [_candidate("shared"), _candidate("free", B), _candidate("dep", blocked_by=["shared"])]
    records = [_record(A), _record(B, agent="host-b")]
    lease = {"item": "shared", "host": "dead", "agent_id": "host-a",
             "live": True, "expires_at": "lease-end", "branch": None, "head": None}
    records[0]["leases"].append(lease)

    def replay(host):
        run = _verification(monkeypatch, rows, host)
        run.drains = records
        return {r["item"]: r for r in run.decisions(SCOPES, 100)}

    for host in ("host-a", "host-b"):
        held = replay(host)["shared"]
        assert (held["would"], held["owner"], held["reconsider"]) == ("hold", "host-a", "lease-end")
        assert held["reason"] == "outstanding delegation"
    assert replay("host-b")["free"]["would"] == "admit"
    assert replay("host-a")["free"]["would"] == "hold"
    assert replay("host-b")["dep"]["reason"] == "blocked dependency"
    # The server reports expiry and the next merger election. A recorded branch
    # still needs P143's normal takeover checks, even though the host is gone.
    lease.update(live=False, branch="gb/shared", head="old")
    records[0]["merger"]["agent_id"] = "host-b"
    lapsed = replay("host-b")["shared"]
    assert "takeover" in lapsed["reason"]
    assert (lapsed["lease_branch"], lapsed["lease_head"]) == ("gb/shared", "old")
    assert lease["head"] == "old"
    records[0]["leases"].clear()
    assert replay("host-b")["shared"]["would"] == "admit"
    assert replay("host-a")["shared"]["would"] == "hold"


def test_verification_priorities_and_holds_never_change_the_input(monkeypatch):
    import copy

    rows = [_candidate("old", claimed_at=1), _candidate("new", claimed_at=3),
            _candidate("dep", blocked_by=["new"]), _candidate("expensive"),
            _candidate("updates"), _candidate("repair", L, kind="fix"),
            _candidate("busy", review_claimed_by="reviewer"), _candidate("wide", B),
            _candidate("moved", head_commit="other-tip"), _candidate("same"),
            _candidate("pending"), _candidate("delegated")]
    run = _verification(monkeypatch, rows, free=4)
    run.checked["pending"] = ("pending", "tip-pending")
    run.checked["same"] = ("unknown", "tip-new")
    run.delegated.add("delegated")
    run.spend = {"stopped": {B: "spend ceiling"}}
    heads = run.capacity["org/repo"]["main"]["heads"]
    heads["tip-expensive"]["demand"] = 5
    heads["tip-updates"]["pending_updates"] = 2
    before = copy.deepcopy(run)
    decisions = run.decisions([*SCOPES, Scope(L, "line")], 100)
    assert run == before
    assert [d["item"] for d in decisions if d["would"] == "admit"] == [
        "repair", "new", "old", "updates"]
    by_item = {d["item"]: d for d in decisions}
    assert by_item["busy"]["owner"] == "reviewer"
    assert by_item["wide"]["reason"] == "spend ceiling"
    assert by_item["same"]["reason"] == "same head already queued"
    assert by_item["pending"]["reason"] == "verification in progress"
    assert by_item["delegated"]["reason"] == "outstanding delegation"
    assert by_item["moved"]["reason"] == "head moved"
    assert "consolidate" in by_item["updates"]["reason"]
    assert "exceeds" in by_item["expensive"]["reason"]


def test_capacity_is_project_repo_base_and_head_specific_and_expires(monkeypatch, tmp_path):
    import json

    run = _verification(monkeypatch, [_candidate("I")])
    path = tmp_path / "verification-capacity.json"
    good = run.capacity
    path.write_text(json.dumps({"core": good}))
    for when, want in [(100, "admit"), (2_000_000_000, "unknown")]:
        run.read_capacity(tmp_path)
        assert run.decisions(SCOPES, when)[0]["would"] == want
    for data in ({"other": good}, {"core": {"other/repo": good["org/repo"]}},
                 {"core": {"org/repo": {"other": good["org/repo"]["main"]}}}, None):
        path.write_text(json.dumps(data) if data else "{")
        run.read_capacity(tmp_path)
        decision = run.decisions(SCOPES, 100)[0]
        assert decision["capacity"] == decision["would"] == "unknown"
    run.capacity = good
    run.checked["I"] = ("unknown", "new-head")
    assert run.decisions(SCOPES, 100)[0]["would"] == "unknown"
    run.checked["I"] = ("unknown", "tip-I")
    good["org/repo"]["main"]["free_runners"] = 0
    assert run.decisions(SCOPES, 100)[0]["would"] == "hold"


def test_observed_loop_still_waits_for_the_exact_head_before_minting(
        git_repo, tmp_path, scripts, state, monkeypatch):
    from gbfleet import until_merge
    from gbfleet.supervisor import Limits
    from tests.test_supervisor import KEY, _factory
    from tests.test_until import _clients

    monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "core")
    sequence = []
    events = []
    verdicts = iter(["pending", "green"])

    def verdict(repo, branch):
        name = next(verdicts, "green")
        sequence.append(name)
        return name, "exact-head", ""

    monkeypatch.setattr(until_merge, "ci_verdict", verdict)
    workspace = tmp_path / "ws"
    rows = [_candidate("GRPH-9"), _candidate("GRPH-10", B)]
    planner, supervisor = _clients(workspace, review=rows, on_mint=lambda role: sequence.append("mint"))
    planner.project_id = supervisor.project_id = "core"
    with until.observe.listening(lambda event, fields: events.append((event, fields))):
        result = until.run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                           api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                           workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
                           prd=A, limits=Limits(max_workers=1))
    assert sequence[:3] == ["pending", "green", "mint"]
    assert result.reason == "review-unsigned"
    decisions = [fields for event, fields in events if event == "verification_observation"]
    assert {d["item"] for d in decisions} == {"GRPH-9"}
    assert [(d["ci"], d["head"]) for d in decisions[:2]] == [
        ("pending", "exact-head"), ("green", "exact-head")]
    assert all(d["capacity"] == "unknown" for d in decisions)


@pytest.mark.parametrize("mode", ["prd", "line", "drain"])
@pytest.mark.parametrize("count", [1, 8])
def test_observing_a_real_tick_adds_no_ledger_or_github_reads(
        mode, count, git_repo, tmp_path, scripts, monkeypatch):
    import json

    from gbfleet import until_merge
    from gbfleet.supervisor import Limits
    from tests.test_supervisor import KEY, _factory
    from tests.test_until import _clients
    from tests.test_until_drain_record import Board, Ledger, _drain_clients, _scope

    class PollComplete(Exception):
        pass

    def finish(_seconds):
        raise PollComplete

    scopes = {"prd": [A], "line": [L], "drain": [A, L]}[mode]
    rows = [_candidate(f"GRPH-{i}", scopes[i % len(scopes)]) for i in range(count)]
    expected = {r["id"] for r in rows}
    rows.append(_candidate("GRPH-outside", B))
    if mode == "drain":
        rows.append(dict(rows[0]))

    def tick(enabled):
        monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "core" if enabled else "")
        calls, observed = [], []
        workspace = tmp_path / str(enabled) / "ws"
        state = workspace.parent / "state"
        state.mkdir(parents=True)
        options = {mode: {"prd": A, "line": L, "drain": "main"}[mode]}
        if mode == "drain":
            board = Board(Ledger([_scope(A), _scope(L, kind="line")]))
            payload = board.ledger.payload
            board.ledger.payload = lambda: [{**payload()[0], **_record(A, L, agent="GRPH-P1")}]
            planner, supervisor = _drain_clients(workspace, board, review=rows)
        else:
            planner, supervisor = _clients(workspace, review=rows, maintenance_line={"key": L, "id": L})
        planner.project_id = supervisor.project_id = "core"

        def count_requests(handler):
            def record(request):
                name = request.url.path
                if name == "/api/mcp":
                    name = json.loads(request.content).get("params", {}).get("name", "init")
                calls.append(name)
                return handler(request)
            return record

        for transport in {planner.transport, supervisor.transport}:
            transport.handler = count_requests(transport.handler)

        def verdict(repo, branch):
            calls.append(("github", branch))
            return "pending", "head-" + branch, ""

        def heard(event, fields):
            if event == "verification_observation":
                observed.append(fields)

        monkeypatch.setattr(until_merge, "ci_verdict", verdict)
        with until.observe.listening(heard), pytest.raises(PollComplete):
            until.run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                      api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                      workspace=workspace, poll=0, sleep=finish, empty_ticks=3,
                      limits=Limits(max_workers=1), **options)
        return calls, observed

    baseline, off = tick(False)
    measured, on = tick(True)
    assert not off
    assert sorted(row["item"] for row in on) == sorted(expected)
    if mode == "drain":
        assert {row["owner"] for row in on} == {"GRPH-P1"}
    assert any(isinstance(call, tuple) and call[0] == "github" for call in baseline)
    assert measured == baseline


def test_two_mergers_budget_the_same_head_once_and_respect_the_live_scope(monkeypatch):
    rows = [_candidate("first", claimed_at=1), _candidate("twin", B, claimed_at=2),
            _candidate("later", B, claimed_at=3)]
    for agent in ("host-a", "host-b"):
        run = _verification(monkeypatch, rows, agent, free=2)
        run.drains = [_record(A), _record(B, agent="host-b")]
        run.checked["twin"] = run.checked["first"]
        seen = {d["item"]: d for d in run.decisions(SCOPES, 100)}
        assert seen["first"]["would"] == ("admit" if agent == "host-a" else "hold")
        assert seen["twin"]["owner"] == "host-a" and seen["twin"]["would"] == "hold"
        assert seen["later"]["would"] == ("admit" if agent == "host-b" else "hold")
        run.drains[0]["spend"] = {"reached": True, "cap": 100, "spent": 100}
        capped = run.decisions([Scope(A)], 100)
        assert len(capped) == 1 and "spend cap" in capped[0]["reason"]


def test_existing_review_refusals_prioritize_the_unblocker(monkeypatch):
    from gbfleet.until_review import review_refusal

    run = _verification(monkeypatch, [_candidate("first", claimed_at=1),
                                      _candidate("new", claimed_at=2), _candidate("wait")])
    run.withheld = {"wait": review_refusal(_candidate("wait", blocked_by=["new"]))}
    admitted = [r["item"] for r in run.decisions(SCOPES, 100) if r["would"] == "admit"]
    assert admitted == ["new"]


def test_a_running_check_holds_another_item_at_the_same_tip(monkeypatch):
    run = _verification(monkeypatch, [_candidate("new"), _candidate("running")])
    run.checked["running"] = ("pending", "tip-new")
    seen = {r["item"]: r for r in run.decisions(SCOPES, 100)}
    assert seen["new"]["reason"] == "same head already queued"
    assert {d["would"] for d in seen.values()} == {"hold"}
