"""The drain notice carries the tickets the cycle ledger held back (GRPH-2935, P144).

Sabotage: drop the `held` argument in `until_notices.notify_outcome` and the payload test
fails; map a divvy hold to any kind but `contention` and the kinds test fails.
"""
from __future__ import annotations

from gbfleet import cycle_ledger as ledger_mod
from gbfleet.until import Wave, notify_outcome


class Planner:
    def __init__(self):
        self.posts: list[dict] = []

    def call(self, tool, /, **kw):
        return {"results": [{"id": "A", "status": "next", "tags": []}]} \
            if tool == "search_items" else {}

    def post_drain_notice(self, **p):
        self.posts.append(p)
        return {"changed": True}


def _ledger() -> ledger_mod.CycleLedger:
    led = ledger_mod.CycleLedger()
    led.note_ready("prd:GRPH-P1", ["A", "B", "C", "D"])
    led.note_divvy({"A": "held: its cluster is reserved by GRPH-A9"})
    led.heard("delegate_held", {"item": "B", "detail": "review hold is stale"})
    led.heard("delegated", {"item": "C"})
    return led


def test_held_names_kind_and_detail():
    assert _ledger().held() == [
        {"item": "A", "kind": "contention", "detail": "held: its cluster is reserved by GRPH-A9"},
        {"item": "B", "kind": "delegate_held", "detail": "delegate_held: review hold is stale"},
        {"item": "D", "kind": "not_offered",
         "detail": _ledger().why_left("D")},
    ]


def test_note_skip_kinds_and_a_later_delegation_drops_it():
    led = ledger_mod.CycleLedger()
    led.note_ready("s", ["E", "F"])
    led.note_skip("E", "held: undeclared files", kind="proposal_held_undeclared")
    led.note_skip("F", "held: not in this repository")
    assert [(r["item"], r["kind"]) for r in led.held()] == [
        ("E", "proposal_held_undeclared"), ("F", "held")]
    led.heard("delegated", {"item": "E"})
    assert [r["item"] for r in led.held()] == ["F"]


def test_the_notice_payload_carries_the_ledgers_held_tickets():
    wave, planner = Wave(), Planner()
    wave.cycle = _ledger()
    notify_outcome(planner, wave, "idle", "GRPH-P1")
    assert len(planner.posts) == 1
    assert planner.posts[0]["held"] == wave.cycle.held()
    assert [r["item"] for r in planner.posts[0]["held"]] == ["A", "B", "D"]


def test_a_wave_with_no_ledger_sends_no_held_field():
    wave, planner = Wave(), Planner()
    wave.cycle = None
    notify_outcome(planner, wave, "idle", "GRPH-P1")
    assert "held" not in planner.posts[0]
