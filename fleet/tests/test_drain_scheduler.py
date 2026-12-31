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

#: The repository as the roster's drain record spells it, and the base as the loop holds it:
#: the REF `resolve_wave_base` answers, not the branch name. The capacity sample is keyed by
#: the branch, as its documentation says.
REPO = "github.com/org/repo"
BASE_REF = "origin/main"


def _candidate(key, scope=A, **fields):
    """A row as the review listing sends it: in review the build lease stamp is empty.

    `review_since` is absent unless a test gives one, the way a server without the stage
    record (or a row older than it) answers."""
    kind = "line_id" if scope == L else "prd_id"
    return {"id": key, "project_id": "core", "branch": "gb/" + key, "claimed_at": "",
            "status": "review", "evidence": [], kind: scope, **fields}


def _record(*scopes, agent="host-a"):
    return {"project_id": "core", "repo": REPO,
            "scopes": [{"kind": "line" if s == L else "prd", "scope": s} for s in scopes],
            "leases": [], "merger": {"agent_id": agent, "live": True, "expires_at": "later"}}


def _lease(item, *, live, head=None, branch=None, agent="host-a", host="dead"):
    """A lease row as `drains.leases_payload` sends it."""
    return {"item": item, "agent_id": agent, "host": host, "branch": branch, "head": head,
            "expires_at": "lease-end", "live": live}


def _pool(heads, free=1):
    return {REPO: {"main": {"free_runners": free, "expires_at": 2_000_000_000,
                            "heads": {h: {"demand": 1, "pending_updates": 0} for h in heads}}}}


def _verification(monkeypatch, rows, agent="host-a", free=1):
    monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "other, core")
    run = scheduler.Verification.start("core", agent, BASE_REF, rows)
    run.drains = [_record(A, B, L)]
    run.checked = {key: ("unknown", f"tip-{key}") for key in run.rows}
    run.capacity = _pool([head for _, head in run.checked.values()], free)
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
    assert scheduler.Verification.start("core", "a", BASE_REF, rows) is None
    monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "core-backup")
    assert scheduler.Verification.start("core", "a", BASE_REF, rows) is None


def test_two_drains_one_owner_expiry_and_no_lost_update(monkeypatch):
    rows = [_candidate("shared"), _candidate("free", B), _candidate("dep", blocked_by=["shared"])]
    records = [_record(A), _record(B, agent="host-b")]
    lease = _lease("shared", live=True)
    records[0]["leases"].append(lease)

    def replay(host):
        run = _verification(monkeypatch, rows, host)
        run.drains = records
        return {r["item"]: r for r in run.decisions(SCOPES, 100)}

    for host in ("host-a", "host-b"):
        held = replay(host)["shared"]
        assert (held["would"], held["owner"], held["reconsider"]) == ("hold", "host-a", "lease-end")
        assert (held["reason"], held["lease"]) == ("outstanding delegation", "live")
    assert replay("host-b")["free"]["would"] == "admit"
    assert replay("host-a")["free"]["would"] == "hold"
    assert replay("host-b")["dep"]["reason"] == "blocked dependency"
    # The host dies. The server reports the lease lapsed and elects the next merger, and
    # the row STAYS on the roster: no host takes a lease for an item already in review,
    # and the server deletes none. The branch did not move, so nothing is held for it.
    lease.update(live=False, branch="gb/shared", head="tip-shared")
    records[0]["merger"]["agent_id"] = "host-b"
    for _cycle in range(2):
        recovered = replay("host-b")["shared"]
        assert (recovered["would"], recovered["owner"]) == ("admit", "host-b")
        assert (recovered["lease"], recovered["lease_branch"], recovered["lease_head"]) == (
            "lapsed", "gb/shared", "tip-shared")
    assert replay("host-a")["shared"]["would"] == "hold"
    assert replay("host-a")["shared"]["reason"] == "another merger"
    assert records[0]["leases"] == [lease] and lease["head"] == "tip-shared"


def test_a_lapsed_lease_holds_only_work_the_remote_may_not_have(monkeypatch):
    """The dead host's lease recorded a head. Only an unexplained difference is a hold."""
    gone, head = "0123456789abcdef", "fedcba9876543210"

    def replay(lease, ci="unknown", evidence=()):
        run = _verification(monkeypatch, [_candidate("I", evidence=list(evidence))])
        run.drains[0]["leases"].append(lease)
        run.checked["I"] = (ci, head)
        run.capacity = _pool([head])
        return run.decisions(SCOPES, 100)[0]

    # Git abbreviates: the lease's twelve characters are the head just checked.
    assert replay(_lease("I", live=False, branch="gb/I", head=head[:12]))["would"] == "admit"
    # The branch moved after the lease recorded it, to a commit nothing on the item names.
    moved = replay(_lease("I", live=False, branch="gb/I", head=gone))
    assert (moved["would"], moved["lease"], moved["lease_head"]) == ("hold", "lapsed", gone)
    assert "head moved" in moved["reason"] and gone[:12] in moved["reason"]
    # It moved to a commit gbfleet recorded on the item: the item's own known work
    # (the GRPH-2990 rule), e.g. the P143 rebase that keeps a row in review.
    for note in (f"gbfleet: head is {head}", f"gbfleet: committed {head[:12]} on `gb/I`"):
        known = replay(_lease("I", live=False, branch="gb/I", head=gone),
                       evidence=[{"kind": "note", "detail": note}])
        assert (known["would"], known["lease"]) == ("admit", "lapsed")
    # A branch with no recorded head cannot be compared.
    blind = replay(_lease("I", live=False, branch="gb/I"))
    assert blind["would"] == "hold" and "recorded no head" in blind["reason"]
    # A lapsed lease that never had a branch left nothing behind.
    assert replay(_lease("I", live=False))["would"] == "admit"
    # What CI says of the head is reported before any of it: the loop is already past it.
    for ci, said in (("pending", "verification in progress"), ("green", "already verified")):
        for lease in (_lease("I", live=False, branch="gb/I", head=gone),
                      _lease("I", live=False, branch="gb/I")):
            seen = replay(lease, ci)
            assert (seen["reason"], seen["ci"], seen["lease"]) == (said, ci, "lapsed")


def test_verification_priorities_and_holds_never_change_the_input(monkeypatch):
    import copy

    names = ["old", "new", "dep", "expensive", "updates", "repair", "busy", "wide", "same",
             "pending", "delegated"]
    extra = {"dep": {"blocked_by": ["new"]}, "repair": {"kind": "fix"},
             "busy": {"review_claimed_by": "reviewer"}}
    scope = {"repair": L, "wide": B}
    # Every row has an age, and the newest name entered review first: were the item name
    # or the listing order the tie-break in use, "old" and "new" would swap below.
    rows = [_candidate(name, scope.get(name, A), review_since=1_000 + at, **extra.get(name, {}))
            for at, name in enumerate(reversed(names))]
    run = _verification(monkeypatch, rows, free=4)
    run.checked["pending"] = ("pending", "tip-pending")
    run.checked["same"] = ("unknown", "tip-new")
    run.delegated.add("delegated")
    run.spend = {"stopped": {B: "spend ceiling"}}
    heads = run.capacity[REPO]["main"]["heads"]
    heads["tip-expensive"]["demand"] = 5
    heads["tip-updates"]["pending_updates"] = 2
    before = copy.deepcopy(run)
    decisions = run.decisions([*SCOPES, Scope(L, "line")], 100)
    assert run == before
    assert [d["item"] for d in decisions if d["would"] == "admit"] == [
        "repair", "new", "old", "updates"]
    by_item = {d["item"]: d for d in decisions}
    assert {d["age_order"] for d in decisions} == {"measured"}
    assert by_item["old"]["review_since"] > by_item["new"]["review_since"]
    assert by_item["busy"]["owner"] == "reviewer"
    assert by_item["wide"]["reason"] == "spend ceiling"
    assert by_item["same"]["reason"] == "same head already queued"
    assert by_item["pending"]["reason"] == "verification in progress"
    assert by_item["delegated"]["reason"] == "outstanding delegation"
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
    for data in ({"other": good}, {"core": {"org/repo": good[REPO]}},
                 {"core": {REPO: {"other": good[REPO]["main"]}}},
                 {"core": {REPO: {BASE_REF: good[REPO]["main"]}}}, None):
        path.write_text(json.dumps(data) if data else "{")
        run.read_capacity(tmp_path)
        decision = run.decisions(SCOPES, 100)[0]
        assert decision["capacity"] == decision["would"] == "unknown"
    run.capacity = good
    run.checked["I"] = ("unknown", "new-head")
    assert run.decisions(SCOPES, 100)[0]["would"] == "unknown"
    run.checked["I"] = ("unknown", "tip-I")
    good[REPO]["main"]["free_runners"] = 0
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
    assert all(row["observed_at"] > 0 and row["observer"] for row in on)
    assert {row["drain"] for row in on} == ({"main"} if mode == "drain" else {None})
    if mode == "drain":
        assert {row["owner"] for row in on} == {"GRPH-P1"}
    assert any(isinstance(call, tuple) and call[0] == "github" for call in baseline)
    assert measured == baseline


def test_two_mergers_budget_the_same_head_once_and_respect_the_live_scope(monkeypatch):
    rows = [_candidate("first", review_since=1), _candidate("twin", B, review_since=2),
            _candidate("later", B, review_since=3)]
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

    run = _verification(monkeypatch, [_candidate("first", review_since=1),
                                      _candidate("new", review_since=2), _candidate("wait")])
    run.withheld = {"wait": review_refusal(_candidate("wait", blocked_by=["new"]))}
    admitted = [r["item"] for r in run.decisions(SCOPES, 100) if r["would"] == "admit"]
    assert admitted == ["new"]


def test_a_running_check_holds_another_item_at_the_same_tip(monkeypatch):
    run = _verification(monkeypatch, [_candidate("new"), _candidate("running")])
    run.checked["running"] = ("pending", "tip-new")
    seen = {r["item"]: r for r in run.decisions(SCOPES, 100)}
    assert seen["new"]["reason"] == "same head already queued"
    assert {d["would"] for d in seen.values()} == {"hold"}


def test_the_documented_capacity_file_matches_the_ref_the_loop_holds(monkeypatch, tmp_path):
    """The loop's base is the ref `resolve_wave_base` answers; the file is keyed by branch."""
    import json

    from gbfleet import worktree
    from gbfleet.supervisor import resolve_wave_base
    from tests.test_supervisor import _cloned_repo, _g

    repo = _cloned_repo(tmp_path)
    # A branch name with a slash of its own, pushed from the other clone.
    _g(tmp_path / "seed", "push", "-q", "origin", "main:refs/heads/release/1.2")
    state = tmp_path / "state"
    state.mkdir()
    default = resolve_wave_base(repo, None)
    flagged = resolve_wave_base(repo, None, base_branch="main")
    release = resolve_wave_base(repo, None, base_branch="release/1.2")
    assert default.ref == flagged.ref == worktree.default_ref(repo, "origin") == BASE_REF
    assert release.ref == "origin/release/1.2"
    monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "core")
    for base, branch in ((default, "main"), (flagged, "main"), (release, "release/1.2")):
        run = scheduler.Verification.start("core", "host-a", base.ref, [_candidate("I")])
        run.drains = [_record(A)]
        run.checked["I"] = ("unknown", "tip-I")
        pool = {"expires_at": 2_000_000_000, "free_runners": 2,
                "heads": {"tip-I": {"demand": 1, "pending_updates": 0}}}
        # Exactly the documented shape: project, the roster's repo, the base branch.
        (state / "verification-capacity.json").write_text(
            json.dumps({"core": {REPO: {branch: pool}}}))
        run.read_capacity(state)
        seen = run.decisions(SCOPES, 100)[0]
        assert (seen["would"], seen["capacity"], seen["free_runners"], seen["base"]) == (
            "admit", "measured", 2, branch)
        # A sample for another branch of the same repository is not this base's.
        other = "release/1.2" if branch == "main" else "main"
        (state / "verification-capacity.json").write_text(
            json.dumps({"core": {REPO: {other: pool}}}))
        run.read_capacity(state)
        assert run.decisions(SCOPES, 100)[0]["capacity"] == "unknown"
    assert scheduler.base_branch("") == "" and scheduler.base_branch("main") == "main"


def test_age_is_when_the_row_entered_review_and_a_missing_age_is_not_a_young_one(monkeypatch):
    """One free runner, rows as the server sends them: `claimed_at` "" on every one."""
    def replay(rows):
        run = _verification(monkeypatch, rows)
        return {d["item"]: d for d in run.decisions(SCOPES, 100)}

    # The row longest in review goes first, whatever its number or its place in the list.
    aged = replay([_candidate("G-999", review_since=2_000), _candidate("G-1000", review_since=1_000)])
    assert (aged["G-1000"]["would"], aged["G-999"]["would"]) == ("admit", "hold")
    assert aged["G-999"]["reason"] == "runner demand exceeds capacity"
    assert {d["age_order"] for d in aged.values()} == {"measured"}
    assert aged["G-1000"]["review_since"] == 1_000
    # No age on any row. It is said, and the tie falls to the item NUMBER, not to its
    # spelling: "G-1000" sorts before "G-999" as text.
    for rows in ([_candidate("G-1000"), _candidate("G-999")],
                 [_candidate("G-999"), _candidate("G-1000")]):
        blind = replay(rows)
        assert (blind["G-999"]["would"], blind["G-1000"]["would"]) == ("admit", "hold")
        assert {(d["review_since"], d["age_order"]) for d in blind.values()} == {
            ("unknown", "unknown")}
    # The build lease stamp is not an age. An older row whose builder handed its lease
    # back ("") beside a newer row whose builder is still alive (a recent stamp): the
    # stamp ranks nothing, in either direction.
    for stamp in (1, 1_798_000_000):
        mixed = replay([_candidate("G-999"), _candidate("G-1000", claimed_at=stamp)])
        assert (mixed["G-999"]["would"], mixed["G-1000"]["would"]) == ("admit", "hold")
    # One row with an age and one without: the unknown one is not ranked as the youngest
    # (the row with an age does not jump it), and age is reported as not ordering.
    for known in ("G-999", "G-1000"):
        other = "G-1000" if known == "G-999" else "G-999"
        part = replay([_candidate(known, review_since=5), _candidate(other)])
        assert (part["G-999"]["would"], part["G-1000"]["would"]) == ("admit", "hold")
        assert (part[known]["review_since"], part[other]["review_since"]) == (5, "unknown")
        assert {d["age_order"] for d in part.values()} == {"unknown"}
    # A malformed age is no age.
    for bad in ("", 0, -5, "1798000000", True, None):
        assert replay([_candidate("G-1", review_since=bad)])["G-1"]["review_since"] == "unknown"


def _dead_host_tick(repo, tmp_path, scripts, monkeypatch, ci, *, installed=False):
    """One real drain cycle over GRPH-0, whose cluster lease expired with its host.

    The lease row stays on the roster, as the server leaves it. The documented capacity
    file is on disk. Returns the observations and the roles the loop minted."""
    import json

    from gbfleet import until_merge
    from gbfleet.supervisor import Limits
    from tests.test_supervisor import KEY, _factory
    from tests.test_until_drain_record import Board, Ledger, _drain_clients, _scope

    class PollComplete(Exception):
        pass

    def finish(_seconds):
        raise PollComplete

    workspace = tmp_path / "ws"
    state = tmp_path / "state"
    state.mkdir()
    # Model a linked PR. Otherwise a host with gh installed can attempt a
    # real open and hold the row before the stubbed CI check ever sees it.
    monkeypatch.setattr(until, "_pr_opened", lambda rows, *a, **kw: (rows, []))
    monkeypatch.setattr(until, "state_root", lambda: state)
    head = "head-gb/GRPH-0"
    (state / "verification-capacity.json").write_text(json.dumps({"core": {REPO: {"main": {
        "measured_at": 1, "expires_at": 4_000_000_000, "free_runners": 2,
        "heads": {head: {"demand": 1, "pending_updates": 0, "pr": 7, "pending_base_updates": []}}}}}}))
    rows = [_candidate("GRPH-0", review_since=1_798_000_000)]
    board = Board(Ledger([_scope(A)]))
    payload = board.ledger.payload
    record = _record(A, agent="GRPH-P1")
    record["leases"] = [_lease("GRPH-0", live=False, branch="gb/GRPH-0", head=head)]
    board.ledger.payload = lambda: [{**payload()[0], **record}]
    seen, minted = [], []
    planner, supervisor = _drain_clients(workspace, board, review=rows,
                                         on_mint=lambda role: minted.append(role))
    planner.project_id = supervisor.project_id = "core"
    monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "core")
    monkeypatch.setattr(until_merge, "ci_verdict", lambda repo, branch: (ci, "head-" + branch, ""))

    def heard(event, fields):
        if event == "verification_observation":
            seen.append(fields)

    with until.observe.listening(heard), pytest.raises(PollComplete):
        until.run(repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                  api_key=KEY, server="http://gb.invalid", adapter="fake",
                  state=None if installed else state, workspace=workspace,
                  poll=0, sleep=finish, empty_ticks=3, limits=Limits(max_workers=1), drain="main")
    assert seen and {d["item"] for d in seen} == {"GRPH-0"}
    assert {(d["lease"], d["lease_head"], d["lease_branch"]) for d in seen} == {
        ("lapsed", head, "gb/GRPH-0")}
    assert {(d["review_since"], d["age_order"]) for d in seen} == {(1_798_000_000, "measured")}
    return seen, minted


def test_the_running_loop_matches_the_documented_capacity_file(tmp_path, scripts, monkeypatch, capsys):
    """A clone with a remote: the loop holds `origin/main`, the file says `main`."""
    import json
    from tests.test_supervisor import _cloned_repo

    seen, _ = _dead_host_tick(_cloned_repo(tmp_path), tmp_path, scripts, monkeypatch,
                              "green", installed=True)
    assert {(d["base"], d["repo"], d["capacity"], d["free_runners"]) for d in seen} == {
        ("main", REPO, "measured", 2)}
    # Feed the actual emitted JSON lines, including the logger's event key,
    # through the operator command. A listener alone does not prove the wire.
    log = tmp_path / "drain.log"
    log.write_text(capsys.readouterr().out)
    history = tmp_path / "actual.json"
    history.write_text(json.dumps({"project_id": "core", "repo": REPO, "base": "main",
                                   "runs": [], "run_count": 0, "complete": True}))
    monkeypatch.setattr("sys.argv", ["scheduler", "replay", str(history), str(log)])
    scheduler._main()
    report = json.loads(capsys.readouterr().out)
    assert report["comparisons"][0]["source_head"] == "head-gb/GRPH-0"
    assert report["comparisons"][0]["comparison"] == "match"


@pytest.mark.parametrize("ci, reason", [
    ("green", "already verified"), ("pending", "verification in progress")])
def test_the_running_loop_does_not_hold_a_dead_hosts_row_for_a_takeover(
        ci, reason, git_repo, tmp_path, scripts, monkeypatch):
    """The loop goes on to staff the row, so the observation says what CI said of its head.

    Nothing takes over a lease for an item already in review. A hold "until the takeover"
    was repeated every cycle while the loop spawned reviewers for the same row."""
    seen, minted = _dead_host_tick(git_repo, tmp_path, scripts, monkeypatch, ci)
    assert {(d["ci"], d["reason"], d["head"]) for d in seen} == {(ci, reason, "head-gb/GRPH-0")}
    assert bool(minted) == (ci == "green")


# ---------------------------------------------------------------------------------------------
# Grouped integration in shadow (GRPH-2957). Acceptance: a clean pair, a pair that fails only
# together, an excluded Alembic revision under the existing hard hold and a moved head. No
# scenario writes to an original branch or satisfies a required check, and the report carries
# the cost and safety evidence for a future go/no-go.
# ---------------------------------------------------------------------------------------------

import subprocess  # noqa: E402

from gbfleet import worktree  # noqa: E402
from gbfleet.scheduler import ShadowInput  # noqa: E402


def _g(repo, *args):
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True,
                          check=True).stdout.strip()


def _pr(repo, name, files, base="HEAD"):
    """A PR branch off `base` with `files`; the checkout is left where it was."""
    here = _g(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _g(repo, "checkout", "-q", "-b", name, base)
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    _g(repo, "add", "-A")
    _g(repo, "commit", "-q", "-m", name)
    sha = _g(repo, "rev-parse", "HEAD")
    _g(repo, "checkout", "-q", here)
    return sha


def _refs(repo):
    return (_g(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
            _g(repo, "worktree", "list", "--porcelain"))


def _input(key, sha, paths, **kw):
    return ShadowInput(key, sha, tuple(paths), kw.pop("depends_on", ()), **kw)


#: The required checks of this toy repo: a.txt and b.txt each fit the budget alone, not both.
#: bad.txt fails on its own.
CHECK = ["sh", "-c", "test ! -e bad.txt && { test ! -e a.txt || test ! -e b.txt; }"]


@pytest.fixture
def shadow_repo(git_repo):
    base = _g(git_repo, "rev-parse", "HEAD")
    heads = {
        "GRPH-1": _pr(git_repo, "pr/c", {"c.txt": "c\n"}),
        "GRPH-2": _pr(git_repo, "pr/d", {"d.txt": "d\n"}),
        "GRPH-3": _pr(git_repo, "pr/a", {"a.txt": "a\n"}),
        "GRPH-4": _pr(git_repo, "pr/b", {"b.txt": "b\n"}),
        "GRPH-5": _pr(git_repo, "pr/bad", {"bad.txt": "x\n"}),
        "GRPH-6": _pr(git_repo, "pr/mig", {"backend/alembic/versions/0002_x.py": "rev\n"}),
    }
    return git_repo, base, heads


def _verify(repo):
    return lambda commit: worktree.verify_in_checkout(repo, commit, CHECK, timeout=60)


def test_merge_tree_conflicts_answers_three_ways(shadow_repo):
    repo, base, heads = shadow_repo
    clash = _pr(repo, "pr/clash", {"c.txt": "other\n"})
    assert worktree.merge_tree_conflicts(repo, heads["GRPH-1"], heads["GRPH-2"]) is False
    assert worktree.merge_tree_conflicts(repo, heads["GRPH-1"], clash) is True
    assert worktree.merge_tree_conflicts(repo, heads["GRPH-1"], "no-such-ref") is None


def test_a_clean_pair_passes_in_shadow_and_approves_nothing(shadow_repo):
    repo, base, heads = shadow_repo
    before = _refs(repo)
    pair = [_input("GRPH-1", heads["GRPH-1"], ["c.txt"], minutes=10.0, ready_since=100.0),
            _input("GRPH-2", heads["GRPH-2"], ["d.txt"], minutes=12.0, ready_since=160.0)]
    out = scheduler.evaluate_group(repo, base, pair, verify=_verify(repo),
                                   read_head=heads.get, budget=3)
    assert out["outcome"] == "passed" and out["attribution"] is None
    step = out["steps"][0]
    assert step["order"] == ["GRPH-1", "GRPH-2"]
    assert step["heads"] == [heads["GRPH-1"], heads["GRPH-2"]] and step["base"] == base
    files = _g(repo, "ls-tree", "--name-only", step["tree"]).split()
    assert {"c.txt", "d.txt"} <= set(files)
    assert out["cost"]["shadow_runs"] == 1 and out["cost"]["individual_runner_minutes"] == 22.0
    assert out["cost"]["wait_to_form_seconds"] == 60.0 and out["cost"]["isolate_seconds"] is None
    for key, value in scheduler.SHADOW_ONLY.items():
        assert out[key] == value
    assert _refs(repo) == before  # no branch, trunk, tag or worktree moved


def test_a_pair_that_fails_only_together_is_the_combinations_failure(shadow_repo):
    repo, base, heads = shadow_repo
    before = _refs(repo)
    pair = [_input("GRPH-3", heads["GRPH-3"], ["a.txt"]),
            _input("GRPH-4", heads["GRPH-4"], ["b.txt"])]
    out = scheduler.evaluate_group(repo, base, pair, verify=_verify(repo),
                                   read_head=heads.get, budget=3)
    assert out["outcome"] == "failed"
    assert out["attribution"] == {"combination": ["GRPH-3", "GRPH-4"]}
    assert [s["outcome"] for s in out["steps"]] == ["failed", "passed", "passed"]
    assert out["cost"]["shadow_runs"] == 3 and out["cost"]["isolate_seconds"] is not None
    assert out["rejects"] is False and out["merges"] is False
    assert _refs(repo) == before


def test_a_member_that_fails_alone_is_evidence_against_it_alone(shadow_repo):
    repo, base, heads = shadow_repo
    pair = [_input("GRPH-1", heads["GRPH-1"], ["c.txt"]),
            _input("GRPH-5", heads["GRPH-5"], ["bad.txt"])]
    out = scheduler.evaluate_group(repo, base, pair, verify=_verify(repo),
                                   read_head=heads.get, budget=3)
    assert out["attribution"] == {"members": ["GRPH-5"]}


def test_a_split_past_the_budget_stops_unattributed(shadow_repo):
    repo, base, heads = shadow_repo
    pair = [_input("GRPH-3", heads["GRPH-3"], ["a.txt"]),
            _input("GRPH-4", heads["GRPH-4"], ["b.txt"])]
    out = scheduler.evaluate_group(repo, base, pair, verify=_verify(repo),
                                   read_head=heads.get, budget=1)
    assert out["outcome"] == "failed" and out["attribution"] is None
    assert [s.get("reason") for s in out["steps"][1:]] == ["run budget spent"] * 2


def test_an_alembic_revision_stays_under_the_hard_hold(shadow_repo):
    repo, base, heads = shadow_repo
    rows = [_input("GRPH-6", heads["GRPH-6"], ["backend/alembic/versions/0002_x.py"]),
            _input("GRPH-1", heads["GRPH-1"], ["c.txt"]),
            _input("GRPH-2", heads["GRPH-2"], ["d.txt"])]
    groups, excluded = scheduler.shadow_groups(rows)
    assert excluded == {"GRPH-6": "hard-held path backend/alembic/versions/0002_x.py"}
    assert [[m.item for m in g] for g in groups] == [["GRPH-1", "GRPH-2"]]


def test_coupled_and_ambiguous_inputs_are_excluded():
    rows = [ShadowInput("GRPH-1", "a" * 40, ("x.py",), ()),
            ShadowInput("GRPH-2", "b" * 40, ("x.py",), ()),           # shares x.py
            ShadowInput("GRPH-3", "c" * 40, None, ()),                # paths unknown
            ShadowInput("GRPH-4", "d" * 40, ("y.py",), None),         # deps unknown
            ShadowInput("GRPH-5", "e" * 40, ("z.py",), ("GRPH-6",)),  # depends on a peer
            ShadowInput("GRPH-6", "f" * 40, ("w.py",), ()),
            ShadowInput("GRPH-7", "1" * 40, ("v.py",), (), coupled=True),
            ShadowInput("GRPH-8", "2" * 40, ("u.py",), ("GRPH-99",)),  # outside: independent
            ShadowInput("GRPH-9", "3" * 40, ("t.py",), ())]
    groups, excluded = scheduler.shadow_groups(rows, size=2)
    assert set(excluded) == {"GRPH-1", "GRPH-2", "GRPH-3", "GRPH-4", "GRPH-5", "GRPH-6",
                             "GRPH-7"}
    assert [[m.item for m in g] for g in groups] == [["GRPH-8", "GRPH-9"]]
    with pytest.raises(ValueError):
        scheduler.shadow_groups(rows, size=4)


def test_a_moved_head_discards_the_result(shadow_repo):
    repo, base, heads = shadow_repo
    pair = [_input("GRPH-1", heads["GRPH-1"], ["c.txt"]),
            _input("GRPH-2", heads["GRPH-2"], ["d.txt"])]
    seen = []

    def read_head(item):  # GRPH-2 is pushed to while the group runs
        seen.append(item)
        return "9" * 40 if item == "GRPH-2" and len(seen) > 2 else heads[item]

    out = scheduler.evaluate_group(repo, base, pair, verify=_verify(repo),
                                   read_head=read_head, budget=3)
    assert out["outcome"] == "stale" and out["moved"] == ["GRPH-2"]
    assert out["steps"] == [] and out["attribution"] is None
    assert out["approves"] is False

    # Moved before it starts: nothing runs at all.
    calls = []
    out = scheduler.evaluate_group(repo, base, pair, verify=lambda c: calls.append(c) or True,
                                   read_head=lambda item: "9" * 40, budget=3)
    assert out["outcome"] == "stale" and calls == []


def test_the_budget_never_takes_a_required_checks_runner():
    assert scheduler.shadow_budget(5, 3, max_runs=4) == 2
    assert scheduler.shadow_budget(2, 3, max_runs=4) == 0
    assert scheduler.shadow_budget(None, 0, max_runs=4) == 0
    assert scheduler.shadow_budget(9, None, max_runs=4) == 0
    assert scheduler.shadow_budget(9, 0, max_runs=4) == 4


def test_the_experiment_leaves_the_seat_plan_and_report_shadow_only(shadow_repo):
    repo, base, heads = shadow_repo
    clusters = [{"items": ["GRPH-1"], "scopes": [A]}, {"items": ["GRPH-3"], "scopes": [B]}]
    planned = scheduler.plan(clusters, SCOPES, live_n=0, max_workers=4, capacity=None)
    rows = [_input("GRPH-1", heads["GRPH-1"], ["c.txt"], minutes=10.0, ready_since=0.0),
            _input("GRPH-2", heads["GRPH-2"], ["d.txt"], minutes=10.0, ready_since=30.0),
            _input("GRPH-3", heads["GRPH-3"], ["a.txt"], minutes=10.0, ready_since=0.0),
            _input("GRPH-4", heads["GRPH-4"], ["b.txt"], minutes=10.0, ready_since=0.0),
            _input("GRPH-6", heads["GRPH-6"], ["backend/alembic/versions/0002_x.py"])]
    groups, excluded = scheduler.shadow_groups(rows)
    budget = scheduler.shadow_budget(6, 2, max_runs=4)
    results = [scheduler.evaluate_group(repo, base, g, verify=_verify(repo),
                                        read_head=heads.get, budget=budget) for g in groups]
    report = scheduler.shadow_report(results, excluded)
    assert report["groups"] == 2 and report["passed"] == 1
    assert report["combination_failures"] == [["GRPH-3", "GRPH-4"]]
    assert report["member_failures"] == [] and report["stale_discarded"] == 0
    assert report["excluded"] == {"GRPH-6": "hard-held path backend/alembic/versions/0002_x.py"}
    assert report["individual_runner_minutes"] == 40.0
    assert report["shadow_runner_minutes"] is not None and report["isolate_seconds"] is not None
    assert report["wait_to_form_seconds"] == 30.0
    for key, value in scheduler.SHADOW_ONLY.items():
        assert report[key] == value
    # Shadow work takes no seat and changes no decision the drain makes.
    assert scheduler.plan(clusters, SCOPES, live_n=0, max_workers=4, capacity=None) == planned
    assert len(planned.chosen) == 2


# ---- GRPH-3043: one bounded P145 observation, then offline reconciliation -----------------

def _run_export(identity, pr, head, start, **extra):
    return {"repository": "org/repo", "base": "main", "pr": pr, "head_sha": head,
            "id": identity, "run_attempt": 1, "event": "pull_request", "conclusion": "success",
            "created_at": start, "job_count": 3, "jobs": [
                {"id": i, "labels": ["self-hosted", "graphban-ci"], "created_at": start,
                 "started_at": start + offset, "completed_at": start + offset + 60}
                for i, offset in enumerate([0, 30, 60], 1)], **extra}


def _inventory():
    return {"project_id": "core", "repo": REPO, "base": "main", "measured_at": 500,
            "expires_at": 600, "runner_count": 7, "runners": [
                {"id": i, "labels": [{"name": "graphban-ci" if i != 6 else "graphban-ledger"}],
                 "busy": i == 4, "status": "offline" if i == 5 else "online"}
                for i in range(1, 8)],
            "runs": [_run_export(100, 7, "source", 100), _run_export(101, 8, "other", 100)],
            "pending_count": 2, "pending": [
                {"id": "one", "source_head": "source", "pr": 7, "base_sha": "base-a",
                 "requested_at": "1970-01-01T00:08:00Z"},
                {"id": "two", "source_head": "source", "pr": 7, "base_sha": "base-b",
                 "requested_at": 490}]}


def _observation(monkeypatch, inventory=None):
    verification = _verification(monkeypatch, [_candidate("item"), _candidate("other", B)])
    verification.checked = {"item": ("unknown", "source"), "other": ("unknown", "other")}
    verification.capacity = scheduler.verification_sample(inventory or _inventory())["core"]
    decisions = verification.decisions(SCOPES, 510)
    return {d["item"]: {"event": "verification_observation", **d} for d in decisions}


def _submissions():
    common = dict(owner="host-a", reason="base_refresh", source_head="source",
                  lease_live=True, reservations_clear=True, worktree_idle=True, conflict_free=True)
    return {"project_id": "core", "repo": REPO, "base": "main", "complete": True, "run_count": 3,
            "runs": [
                _run_export(201, 7, "first", 521, request_id="one", base_sha="base-a",
                            tree_sha="tree-1", clean_replay_tree="tree-1",
                            submitted_at="1970-01-01T00:08:40Z", **common),
                _run_export(202, 7, "second", 531, request_id="two", base_sha="base-b",
                            tree_sha="tree-2", clean_replay_tree="tree-2", submitted_at=530,
                            base_ancestors=["base-a"], **common),
                _run_export(203, 8, "other", 545, submitted_at=540, reason="source_edit")]}


def test_export_replay_correlates_actual_revisions_and_proves_only_one_saving(
        tmp_path, monkeypatch, capsys):
    import json

    # Exercise the operator's commands. The duplicate log and repeated page
    # represent the same observation and executions seen by two drain exports.
    sample = tmp_path / "snapshot.json"
    sample.write_text(json.dumps(_inventory()))
    monkeypatch.setattr("sys.argv", ["scheduler", "sample", str(sample)])
    scheduler._main()
    (tmp_path / "verification-capacity.json").write_text(capsys.readouterr().out)
    verification = _verification(monkeypatch, [_candidate("item")])
    verification.checked["item"] = ("unknown", "source")
    verification.read_capacity(tmp_path)
    decision = verification.decisions(SCOPES, 510)[0]
    assert (decision["free_runners"], decision["demand"], decision["pending_updates"]) == (4, 2, 2)
    assert decision["would"] == "admit" and decision["demand_run"] == 100
    assert [u["id"] for u in decision["pending_base_updates"]] == ["one", "two"]
    assert verification.decisions(SCOPES, 600)[0]["capacity"] == "unknown"
    assert verification.decisions(SCOPES, 499)[0]["capacity"] == "unknown"
    assert verification.decisions(SCOPES, 510)[0]["pr"] == 7
    verification.rows["item"]["pr"] = {"url": "https://github.com/org/repo/pull/9"}
    assert verification.decisions(SCOPES, 510)[0]["capacity"] == "unknown"
    event = {"event": "verification_observation", **decision}
    log = tmp_path / "gbfleet.log"
    log.write_text(json.dumps(event) + "\n" + json.dumps(_observation(monkeypatch)["other"]))
    capture = _submissions()
    for reason in ("conflict_resolution", "infrastructure_retry", None):
        identity = len(capture["runs"]) + 300
        capture["runs"].append(_run_export(identity, identity, f"head-{identity}", 550,
                                           submitted_at=549, reason=reason))
    capture["run_count"] = len(capture["runs"])
    capture["runs"].append(capture["runs"][0])
    sample.write_text(json.dumps(capture))
    monkeypatch.setattr("sys.argv", ["scheduler", "replay", str(sample), str(log), str(log)])
    scheduler._main()
    report = json.loads(capsys.readouterr().out)
    assert report["avoidable_runner_minutes"] == 3
    assert [r["run"] for r in report["runs"] if r["avoidable"]] == [201]
    assert [r["reason"] for r in report["runs"]] == [
        "repeated_base_refresh", "unknown", "source_edit", "conflict_resolution",
        "infrastructure_retry", "unknown"]
    first, other = report["comparisons"][:2]
    assert (first["predicted"], first["submitted"], first["comparison"]) == (
        1, ["first", "second"], "different")
    assert other["submitted"] == ["other"] and other["source_head"] == "other"


@pytest.mark.parametrize("defect", [
    "runner_page", "labels", "request_page", "duplicate_id", "job_page", "wrong_repo",
    "wrong_head", "future_job", "wrong_pr", "wrong_base", "missing_pending",
    "stale_pending", "wrong_project"])
def test_partial_samples_cannot_claim_capacity(monkeypatch, defect):
    capture = _inventory()
    run = capture["runs"][0]
    if defect == "runner_page":
        capture["runners"].pop()
    elif defect == "labels":
        capture["runners"][0].pop("labels")
    elif defect == "request_page":
        capture["pending"].pop()
    elif defect == "duplicate_id":
        capture["pending"][1]["id"] = "one"
    elif defect == "job_page":
        run["jobs"].pop()
    elif defect == "wrong_repo":
        run["repository"] = "org/elsewhere"
    elif defect == "wrong_head":
        run["head_sha"] = "older"
    elif defect == "future_job":
        run["jobs"][0]["completed_at"] = 501
    elif defect == "wrong_pr":
        capture["pending"][0]["pr"] = 11
    elif defect == "wrong_base":
        run["base"] = "release"
    elif defect == "stale_pending":
        capture["pending"][0]["source_head"] = "stale"
    elif defect == "wrong_project":
        capture["pending"][0]["project_id"] = "elsewhere"
    else:
        capture.pop("pending")
    decision = _observation(monkeypatch, capture)["item"]
    assert decision["would"] == decision["capacity"] == "unknown"


@pytest.mark.parametrize("defect", [
    "before_observation", "after_expiry", "wrong_owner", "missing_trace", "source_changed",
    "ambiguous_id", "source_edit", "conflict_resolution", "infrastructure_retry", "wrong_tree",
    "lease_live", "reservations_clear", "worktree_idle", "conflict_free", "different_pr",
    "unknown_base", "other_submission", "intervening_edit", "unknown_time", "partial_capture",
    "first_jobs", "second_jobs", "expired_sample", "wrong_project", "ambiguous_sample",
    "already_submitted", "missing_submission"])
def test_uncertain_or_necessary_work_never_earns_savings(monkeypatch, defect):
    event = _observation(monkeypatch)["item"]
    capture = _submissions()
    # Each negative case must start with a genuinely eligible pair. If another
    # PR used all the slots, these tests would pass with every proof check gone.
    assert scheduler.verification_replay(capture, [event])["avoidable_runner_minutes"] == 3
    first, second, _ = capture["runs"]
    if defect == "before_observation":
        first["submitted_at"] = 509
    elif defect == "after_expiry":
        second["submitted_at"] = 601
    elif defect == "wrong_owner":
        second["owner"] = "another"
    elif defect == "missing_trace":
        second.pop("request_id")
    elif defect == "source_changed":
        second["source_head"] = "new"
    elif defect == "ambiguous_id":
        second["request_id"] = "one"
    elif defect in ("source_edit", "conflict_resolution", "infrastructure_retry"):
        first["reason"] = defect
    elif defect == "wrong_tree":
        second["tree_sha"] = "source-edit"
    elif defect in ("lease_live", "reservations_clear", "worktree_idle", "conflict_free"):
        first[defect] = False
    elif defect == "different_pr":
        second["pr"] = 9
    elif defect == "unknown_base":
        second.pop("base_ancestors")
    elif defect in ("other_submission", "intervening_edit"):
        capture["runs"].append({**first, "id": 205, "head_sha": "third", "submitted_at": 525,
                                "source_head": "source" if defect == "other_submission" else "new"})
        capture["run_count"] += 1
    elif defect == "already_submitted":
        capture["runs"].append({**first, "id": 206, "submitted_at": 495})
        capture["run_count"] += 1
    elif defect == "missing_submission":
        capture["run_count"] += 1
    elif defect == "unknown_time":
        second.pop("submitted_at")
    elif defect == "partial_capture":
        capture["complete"] = False
    elif defect in ("first_jobs", "second_jobs"):
        (first if defect == "first_jobs" else second)["jobs"].pop()
    elif defect == "expired_sample":
        event["expires_at"] = 510
    elif defect == "wrong_project":
        event["project_id"] = "another"
    else:
        event["pending_base_updates"][0]["id"] = "two"
    report = scheduler.verification_replay(capture, [event])
    assert report["avoidable_runner_minutes"] == 0
    assert not any(r["avoidable"] for r in report["runs"])


def test_opted_in_project_stops_observing_at_deadline(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("GB_VERIFY_OBSERVE_PROJECTS", "agentledger")
    rows = [_candidate("I", project_id="agentledger")]
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=lambda: 500))
    for value, enabled in [("501", True), ("500", False), ("inf", False), ("bad", False)]:
        monkeypatch.setenv("GB_VERIFY_OBSERVE_UNTIL", value)
        assert bool(scheduler.Verification.start("agentledger", "host", BASE_REF, rows)) == enabled
