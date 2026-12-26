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


# ---- a `--drain` run's scope notices (GRPH-3118) -----------------------------------------------

from gbfleet.until import DrainView, ScopeWatch, drain_scope_pass  # noqa: E402
from tests.test_drain_scope_done import Fake  # noqa: E402
from tests.test_until_drain_record import LINE, P2, _scope  # noqa: E402


TWO_READY = [{"id": "A", "status": "next"}, {"id": "B", "status": "next"}]


def _scope_ledger() -> ledger_mod.CycleLedger:
    """Two ready tickets of P2 held back: one by the divvy, one by a stale review hold."""
    led = ledger_mod.CycleLedger()
    led.note_ready(P2, ["A", "B"])
    led.note_ready(LINE, ["A", "B"])
    led.note_divvy({"A": "held: its cluster is reserved by GRPH-A9"})
    led.heard("delegate_held", {"item": "B", "detail": "review hold is stale"})
    return led


def _drain(scopes, items=None):
    fake = Fake(scopes, items if items is not None else {P2: TWO_READY})
    view = DrainView(ref="main")
    view.refresh(fake)
    return fake, view


def test_a_drain_scope_notice_carries_the_ledgers_held_tickets():
    """Sabotage: drop `held` from `until_record._scope_notice`'s post and this fails."""
    fake, view = _drain([_scope(P2)])
    wave = Wave()
    wave.cycle = _scope_ledger()
    drain_scope_pass(fake, view, wave, view.watch, now=0)
    [notice] = fake.notices
    assert notice["drain"] == "main" and notice["outcome"] == "working"
    assert notice["held"] == wave.cycle.held()
    assert [(r["item"], r["kind"]) for r in notice["held"]] == [
        ("A", "contention"), ("B", "delegate_held")]
    assert all(r["detail"] for r in notice["held"])


def test_a_changed_held_set_is_posted_while_working_and_an_unchanged_one_is_not():
    fake, view = _drain([_scope(P2)])
    wave = Wave()
    wave.cycle = _scope_ledger()
    watch = ScopeWatch(every=0)
    drain_scope_pass(fake, view, wave, watch, now=0)
    drain_scope_pass(fake, view, wave, watch, now=1)
    assert len(fake.notices) == 1
    wave.cycle.heard("delegated", {"item": "B"})
    drain_scope_pass(fake, view, wave, watch, now=2)
    assert len(fake.notices) == 2 and fake.notices[1]["outcome"] == "working"
    assert "B" not in [r["item"] for r in fake.notices[1]["held"]]
    drain_scope_pass(fake, view, wave, watch, now=3)
    assert len(fake.notices) == 2


def test_a_drain_that_holds_nothing_posts_an_empty_set():
    fake, view = _drain([_scope(P2)])
    wave = Wave()
    for item in ("A", "B"):
        wave.cycle.heard("delegated", {"item": item})
    drain_scope_pass(fake, view, wave, view.watch, now=0)
    assert fake.notices[0]["held"] == []


def test_a_stand_in_wave_sends_no_held_field_from_a_scope():
    fake, view = _drain([_scope(P2), _scope(LINE, "line")])
    wave = Wave()
    wave.cycle = None
    drain_scope_pass(fake, view, wave, view.watch, now=0)
    assert [n.get("prd") for n in fake.notices] == [P2]
    assert "held" not in fake.notices[0]


def test_a_line_only_drain_reports_its_held_set():
    fake, view = _drain([_scope(LINE, "line")], {})
    wave = Wave()
    wave.cycle = _scope_ledger()
    drain_scope_pass(fake, view, wave, view.watch, now=0)
    [notice] = fake.notices
    assert notice["line"] == LINE and notice["outcome"] == "working"
    assert "prd" not in notice and notice["held"] == wave.cycle.held()
    assert [r["item"] for r in notice["held"]] == ["A", "B"]


def test_a_failed_post_is_sent_again():
    from gbfleet.client import ServerUnreachable

    fake, view = _drain([_scope(LINE, "line")], {})
    wave = Wave()
    wave.cycle = _scope_ledger()
    real = fake.post_drain_notice

    def down(**payload):
        raise ServerUnreachable("down")

    fake.post_drain_notice = down
    drain_scope_pass(fake, view, wave, view.watch, now=0)
    assert view.watch.held is None
    fake.post_drain_notice = real
    drain_scope_pass(fake, view, wave, view.watch, now=0, force=True)
    assert len(fake.notices) == 1
