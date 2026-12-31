"""GRPH-3530 — the drain names a framing-ready ticket once, for a planner."""
from gbfleet import observe, scheduler, until_delegate
from gbfleet.supervisor import Wave


class Planner:
    def call(self, tool, **kw):
        if tool == "collision_clusters":
            return {"clusters": [], "framing_ready": ["GRPH-9"]}
        assert tool == "search_items"
        return {"results": [{"id": "GRPH-9", "prd_id": "GRPH-P2", "line_id": "GRPH-L1"}]}


def test_only_the_owning_scope_names_it_once_per_drain():
    planner = Planner()
    wave = Wave()
    other = scheduler.Scope("GRPH-P1")
    mine = scheduler.Scope("GRPH-P2")
    # The cycle map covers the whole record, even on a host seating just one scope.
    owner = scheduler.CycleOwners([other, mine])
    heard = []
    with observe.listening(lambda ev, f: heard.append((ev, f))):
        until_delegate._clusters(planner, None, scopes=[other], owner=owner, wave=wave)
        assert not any(ev == "framing_ready_for_planner" for ev, _ in heard)
        for _ in range(2):
            until_delegate._clusters(planner, None, scopes=[mine], owner=owner, wave=wave)
        assert owner.reads == 1
        got = [f for ev, f in heard if ev == "framing_ready_for_planner"]
        assert len(got) == 1 and "GRPH-9" in got[0]["detail"]

        until_delegate._clusters(planner, None, scopes=[mine], wave=Wave())
        assert sum(ev == "framing_ready_for_planner" for ev, _ in heard) == 2


def test_worker_count_names_framing_even_with_no_clusters():
    planner = Planner()
    wave = Wave()
    heard = []
    with observe.listening(lambda ev, f: heard.append((ev, f))):
        for _ in range(2):
            assert until_delegate._wanted_workers(
                planner, planner, live_n=0, max_workers=1, prd="GRPH-P2", wave=wave
            ) == 0
    got = [f for ev, f in heard if ev == "framing_ready_for_planner"]
    assert len(got) == 1 and "GRPH-9" in got[0]["detail"]


def test_line_uses_the_same_membership_read_as_the_clusters():
    planner = Planner()
    wave = Wave()
    heard = []
    with observe.listening(lambda ev, f: heard.append((ev, f))):
        until_delegate._clusters(planner, None, "GRPH-L2", wave=wave)
        assert not any(ev == "framing_ready_for_planner" for ev, _ in heard)
        until_delegate._clusters(planner, None, "GRPH-L1", wave=wave)
    assert sum(ev == "framing_ready_for_planner" for ev, _ in heard) == 1
