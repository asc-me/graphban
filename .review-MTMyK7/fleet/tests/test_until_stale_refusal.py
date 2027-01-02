"""A refusal must not outlive its item's ready state (GRPH-3323).

Found on the ms-s1-ubt line drain: a pass ended `reason: stalled, exit: 1` although it had
merged its refused items and had nothing ready. `_finish` turns `idle` into `stalled` whenever
`wave.delegate_refused` is non-empty (GRPH-1643), and an entry was only removed when a later
delegation of the same item succeeded in the same pass. An item that left the ready set another
way — merged, moved to review, claimed, or parked on a person — kept its old refusal to the end
of the pass. Now `_finish` re-reads each refused item and drops the refusals of those no longer
ready to delegate; an unreadable item keeps its refusal, and the dropped ones stay on the report
as `past_refused`.

The re-read is `client.item_now`. `planner.call` answers `get_item_details` from this pass's
earlier read, so an item primed while it was still `next` would stay a stall after it merged.
A JSON-RPC result with no `structuredContent` is `ProtocolError` and keeps the refusal.
"""
from __future__ import annotations

import json

import httpx

from gbfleet import until as until_mod
from gbfleet.client import Graphban, NotPermitted, ServerUnreachable, ToolFailed
from gbfleet.until import PLANNER_TOOLS, Wave

from conftest import telemetry_ack  # noqa: E402

ACCEPT = "Fix it.\n\n## Acceptance\n- [ ] works"
PRD = "GRPH-P92"


class FakeServer:
    """search_items + get_item_details, and the server's notice rule (identical -> unchanged)."""

    def __init__(self, items: list[dict], details: dict | None = None):
        self.items = items
        self.details = details or {}
        self.last = None
        self.notices: list[tuple] = []
        self.detail_calls: list[str] = []

    def call(self, tool, /, **kw):
        if tool == "search_items":
            return {"results": list(self.items)}
        if tool == "get_item_details":
            self.detail_calls.append(str(kw.get("id")))
            return self.details.get(kw.get("id"), {})
        return {}

    def post_drain_notice(self, **p):
        key = (p["outcome"], tuple((o["item"], o["reason"]) for o in p["open_items"]))
        if p["outcome"] == "working":
            changed, self.last = self.last is not None, None
        else:
            changed, self.last = key != self.last, key
        if changed and p["outcome"] != "working":
            self.notices.append(key)
        return {"changed": changed}


def _item(i, status="done", **kw):
    return {"id": i, "status": status, "tags": [], "description": ACCEPT,
            "touchpoints": ["a.py"], **kw}


def _wave_refused(item: str, reason: str) -> Wave:
    wave = Wave()
    wave.delegate_refused = [{"item": item, "reason": reason}]
    return wave


def _exit(server, wave, reason="idle", waits=None, prd=PRD, line=None):
    return until_mod._finish(wave, reason, 0, 0, server, review=[],
                             waits=list(waits or []), outside=[], prd=prd, line=line)


# ---- acceptance 1: a refused item that merged is not a stall ---------------------------------

def test_a_refused_item_that_merged_ends_idle_with_nothing_else_ready():
    server = FakeServer([_item("GRPH-M"), _item("GRPH-DONE")],
                        details={"GRPH-M": {"id": "GRPH-M", "status": "done"}})
    wave = _wave_refused("GRPH-M", "bound_seat_refused: already has an open delegation, 1s old")
    report = _exit(server, wave)
    assert report.reason == "idle" and report.exit == 0 and report.ok is True
    assert "GRPH-M" in server.detail_calls, "the refused item's current state was re-read"
    body = report.as_json()
    assert body["refused"] == [], "the stale refusal no longer makes the exit a stall"
    assert body["past_refused"] == [
        {"item": "GRPH-M", "reason": "bound_seat_refused: already has an open delegation, 1s old"}
    ], "the dropped refusal is still visible as a past refusal"


def test_a_refused_item_that_merged_ends_idle_on_a_line_drain_too():
    server = FakeServer([_item("GRPH-M")],
                        details={"GRPH-M": {"id": "GRPH-M", "status": "done"}})
    wave = _wave_refused("GRPH-M", "bound_seat_refused: already has an open delegation, 1s old")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason == "idle" and report.exit == 0 and report.ok is True
    assert report.as_json()["refused"] == []
    assert report.as_json()["past_refused"][0]["item"] == "GRPH-M"


# ---- acceptance 2: a refused item parked on a person is a wait, not a stall ------------------

def test_a_refused_item_blocked_on_a_person_ends_idle_with_waits_naming_the_wait():
    server = FakeServer(
        [_item("GRPH-B", "blocked", tags=["wait:decision"], blocker="which schema")],
        details={"GRPH-B": {"id": "GRPH-B", "status": "blocked"}})
    wave = _wave_refused("GRPH-B", "delegate_refused: moved: changed on the server after this pass listed it")
    wait = "GRPH-B: wait:decision which schema"
    report = _exit(server, wave, reason="idle-with-waits", waits=[wait])
    assert report.reason == "idle-with-waits" and report.exit == 0 and report.ok is True
    assert wait in report.waits, "the wait is named"
    body = report.as_json()
    assert body["refused"] == []
    assert body["past_refused"][0]["item"] == "GRPH-B"


def test_a_linked_decision_after_the_last_listing_names_the_wait_item():
    server = FakeServer([], details={
        "GRPH-3309": _item("GRPH-3309", "blocked", blocker="GRPH-3320"),
        "GRPH-3320": _item("GRPH-3320", "blocked", tags=["wait:decision"]),
    })
    wave = _wave_refused("GRPH-3309", "delegate_refused: moved")
    report = _exit(server, wave, prd=None, line="GRPH-L1", waits=[])

    assert report.reason == "idle-with-waits" and report.exit == 0 and report.ok is True
    assert server.detail_calls == ["GRPH-3309", "GRPH-3320"]
    body = report.as_json()
    assert body["waits"] == ["GRPH-3320: wait:decision"]
    assert body["refused"] == []
    assert body["past_refused"] == [{"item": "GRPH-3309", "reason": "delegate_refused: moved"}]


def test_a_prd_with_a_refused_item_blocked_on_a_linked_decision_ends_idle_with_waits():
    rows = {
        "GRPH-3309": _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320"),
        "GRPH-3320": _item("GRPH-3320", "blocked", prd_id=PRD, tags=["wait:decision"]),
    }
    server = FakeServer(list(rows.values()), rows)
    wave = _wave_refused("GRPH-3309", "delegate_refused: moved")
    report = _exit(server, wave, prd=PRD, waits=[])

    assert server.detail_calls == ["GRPH-3309", "GRPH-3320"]
    body = report.as_json()
    assert body["waits"] == ["GRPH-3320: wait:decision"]
    assert body["refused"] == []
    assert body["past_refused"] == [{"item": "GRPH-3309", "reason": "delegate_refused: moved"}]
    assert report.reason == "idle-with-waits" and report.exit == 0 and report.ok is True
    assert report.stuck is None


def test_a_prd_still_names_ordinary_blockers_alongside_a_linked_decision():
    rows = {
        "GRPH-3320": _item("GRPH-3320", "blocked", prd_id=PRD, tags=["wait:decision"]),
        "GRPH-3309": _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320"),
        "GRPH-3310": _item("GRPH-3310", "blocked", prd_id=PRD, blocker="GRPH-3311"),
        "GRPH-3311": _item("GRPH-3311", "blocked", prd_id=PRD, blocker="waiting on CI"),
    }
    server = FakeServer(list(rows.values()), rows)
    report = _exit(server, _wave_refused("GRPH-3309", "delegate_refused: moved"), prd=PRD)

    assert report.reason == "stuck" and report.exit == 1
    assert report.waits == ["GRPH-3320: wait:decision"]
    assert {row["item"] for row in report.stuck} == {"GRPH-3310", "GRPH-3311"}


# ---- GRPH-3325: a decision wait outside the PRD still parks its dependent -------------------

def test_a_prd_item_blocked_on_a_decision_outside_the_prd_ends_idle_with_waits():
    """The wait has no prd_id, so the listing is only the dependent. `_finish` already
    holds the wait id."""
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320")
    server = FakeServer([row], {
        "GRPH-3309": row,
        "GRPH-3320": _item("GRPH-3320", "blocked", tags=["wait:decision"]),
    })
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320"])

    assert report.reason == "idle-with-waits" and report.exit == 0 and report.ok is True
    assert report.stuck is None
    assert "GRPH-3320" in report.waits


def test_a_stale_refusal_on_an_outside_decision_names_the_wait_and_is_not_stuck():
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320")
    server = FakeServer([row], {
        "GRPH-3309": row,
        "GRPH-3320": _item("GRPH-3320", "blocked", tags=["wait:decision"]),
    })
    wave = _wave_refused("GRPH-3309", "delegate_refused: moved")
    report = _exit(server, wave, prd=PRD, waits=[])

    assert report.reason == "idle-with-waits" and report.exit == 0 and report.ok is True
    assert report.stuck is None
    assert any(w.startswith("GRPH-3320") for w in report.waits)
    body = report.as_json()
    assert body["refused"] == []
    assert body["past_refused"] == [{"item": "GRPH-3309", "reason": "delegate_refused: moved"}]


def test_a_prd_item_blocked_on_a_non_wait_item_stays_stuck():
    rows = {
        "GRPH-3309": _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3311"),
        "GRPH-3311": _item("GRPH-3311", "blocked", prd_id=PRD, blocker="waiting on CI"),
    }
    server = FakeServer(list(rows.values()), rows)
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320"])

    assert report.reason == "stuck" and report.exit == 1
    assert {row["item"] for row in report.stuck} == {"GRPH-3309", "GRPH-3311"}


def test_a_prd_item_with_a_free_text_blocker_stays_stuck():
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="waiting on CI")
    server = FakeServer([row], {"GRPH-3309": row})
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320"])

    assert report.reason == "stuck" and report.exit == 1
    assert report.stuck == [
        {"item": "GRPH-3309", "reason": "not ready: blocked: waiting on CI"}]


def test_a_review_wait_line_does_not_park_the_item_it_names():
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3311")
    server = FakeServer([row], {"GRPH-3309": row})
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD,
                   waits=["GRPH-3311: review waits on CI"])

    assert report.reason == "stuck" and report.exit == 1
    assert report.stuck[0]["item"] == "GRPH-3309"


def test_a_listed_merge_wait_id_does_not_park_its_dependent():
    """The listing's own row says it is a merge wait: no read, and no parking."""
    rows = {
        "GRPH-3309": _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3399"),
        "GRPH-3399": _item("GRPH-3399", "blocked", prd_id=PRD, tags=["wait:merge"]),
    }
    server = FakeServer(list(rows.values()), rows)
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3399"])

    assert report.reason == "stuck" and report.exit == 1
    assert "GRPH-3309" in {row["item"] for row in report.stuck}
    assert "GRPH-3399" not in server.detail_calls, "a listed wait is judged by its row"


def test_a_merge_wait_outside_the_prd_does_not_park_its_dependent():
    """`wait_mod.ids` returns a bare id for every wait tag, `wait:merge` included, so the
    id being among the open waits says nothing about a person. The blocker is read."""
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3399")
    server = FakeServer([row], {
        "GRPH-3309": row,
        "GRPH-3399": _item("GRPH-3399", "blocked", tags=["wait:merge"]),
    })
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3399"])

    assert report.reason == "stuck" and report.exit == 1
    assert report.stuck == [{"item": "GRPH-3309", "reason": "not ready: blocked: GRPH-3399"}]
    assert server.detail_calls.count("GRPH-3399") == 1


def test_an_answered_decision_outside_the_prd_does_not_park_its_dependent():
    """An answered decision is no longer waiting on a person: the dependent is stuck."""
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320")
    server = FakeServer([row], {
        "GRPH-3309": row,
        "GRPH-3320": _item("GRPH-3320", "blocked", tags=["wait:decision"],
                           decision={"answer": "use the v2 schema"}),
    })
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320"])

    assert report.reason == "stuck" and report.exit == 1
    assert report.stuck[0]["item"] == "GRPH-3309"


def test_a_closed_wait_outside_the_prd_does_not_park_its_dependent():
    """The caller's wait ids were listed earlier in the pass. The read is the current state."""
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320")
    server = FakeServer([row], {
        "GRPH-3309": row,
        "GRPH-3320": _item("GRPH-3320", "done", tags=["wait:decision"]),
    })
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320"])

    assert report.reason == "stuck" and report.exit == 1
    assert report.stuck[0]["item"] == "GRPH-3309"


def test_two_dependents_of_one_outside_decision_cost_one_read():
    rows = [_item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320"),
            _item("GRPH-3310", "blocked", prd_id=PRD, blocker="GRPH-3320")]
    server = FakeServer(rows, {
        "GRPH-3320": _item("GRPH-3320", "blocked", tags=["wait:decision"])})
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320"])

    assert report.reason == "idle-with-waits" and report.exit == 0
    assert report.stuck is None
    assert server.detail_calls.count("GRPH-3320") == 1


def test_an_open_wait_no_prd_item_is_blocked_on_is_not_read():
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="waiting on CI")
    server = FakeServer([row], {"GRPH-3309": row})
    _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320", "GRPH-3399"])

    assert server.detail_calls == []


class _WaitReadFails(FakeServer):
    """The listing answers; the read of one wait does not."""

    def __init__(self, items, details, wait: str, error: Exception):
        super().__init__(items, details)
        self.wait, self.error = wait, error

    def call(self, tool, /, **kw):
        if tool == "get_item_details" and kw.get("id") == self.wait:
            self.detail_calls.append(self.wait)
            raise self.error
        return super().call(tool, **kw)


def test_an_outside_wait_the_server_refused_to_show_does_not_park_its_dependent():
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320")
    server = _WaitReadFails([row], {"GRPH-3309": row}, "GRPH-3320",
                            ToolFailed("get_item_details", "not_found", "no such item"))
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320"])

    assert report.reason == "stuck" and report.exit == 1
    assert report.stuck == [{"item": "GRPH-3309", "reason": "not ready: blocked: GRPH-3320"}]


def test_an_outside_wait_the_server_never_answered_for_is_unread_not_stuck():
    """No answer is not "a merge wait". The exit names the read it is missing."""
    row = _item("GRPH-3309", "blocked", prd_id=PRD, blocker="GRPH-3320")
    server = _WaitReadFails([row], {"GRPH-3309": row}, "GRPH-3320",
                            ServerUnreachable("timed out"))
    report = _exit(server, Wave(), reason="idle-with-waits", prd=PRD, waits=["GRPH-3320"])

    assert report.reason == "server_unreachable" and report.exit == 1
    assert report.stuck is None
    body = json.dumps(report.as_json())
    assert "get_item_details(GRPH-3320)" in body and "GRPH-3309" in body


def test_a_listed_decision_needs_no_second_lookup_or_duplicate_entry():
    server = FakeServer([], details={
        "GRPH-3309": _item("GRPH-3309", "blocked", blocker="GRPH-3320"),
    })
    wave = _wave_refused("GRPH-3309", "delegate_refused: moved")
    report = _exit(server, wave, reason="idle-with-waits", waits=["GRPH-3320"],
                   prd=None, line="GRPH-L1")

    assert server.detail_calls == ["GRPH-3309"]
    assert report.waits == ["GRPH-3320"]
    assert report.reason == "idle-with-waits" and report.exit == 0


def test_a_blocked_dependency_without_a_person_wait_stays_idle():
    server = FakeServer([], details={
        "GRPH-3309": _item("GRPH-3309", "blocked", blocker="GRPH-3320"),
        "GRPH-3320": _item("GRPH-3320", "blocked", blocker="waiting on CI"),
    })
    wave = _wave_refused("GRPH-3309", "delegate_refused: moved")
    report = _exit(server, wave, prd=None, line="GRPH-L1", waits=[])

    assert report.reason == "idle" and report.exit == 0
    assert report.waits == []
    assert report.as_json()["refused"] == []


# ---- acceptance 3: a still-ready, still-refused item is a stall, as today --------------------

def test_a_refused_item_still_next_and_unclaimed_ends_stalled():
    server = FakeServer([_item("GRPH-R", "next")],
                        details={"GRPH-R": {"id": "GRPH-R", "status": "next"}})
    wave = _wave_refused("GRPH-R", "bound_seat_refused: areas are reserved by GRPH-A9")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason == "stalled" and report.exit == 1 and report.ok is False
    body = report.as_json()
    assert body["refused"] == [
        {"item": "GRPH-R", "reason": "bound_seat_refused: areas are reserved by GRPH-A9"}]
    assert "past_refused" not in body, "a standing refusal is not a past one"


def test_a_refused_item_still_next_and_unclaimed_ends_stalled_on_a_prd_drain():
    server = FakeServer([_item("GRPH-R", "next")],
                        details={"GRPH-R": {"id": "GRPH-R", "status": "next"}})
    wave = _wave_refused("GRPH-R", "bound_seat_refused: areas are reserved by GRPH-A9")
    report = _exit(server, wave)
    assert report.reason == "stalled" and report.exit == 1 and report.ok is False
    assert report.as_json()["refused"][0]["item"] == "GRPH-R"


# ---- acceptance 4: an unreadable item keeps its refusal --------------------------------------

def test_an_unreadable_refused_item_keeps_its_refusal_and_ends_stalled():
    class Down(FakeServer):
        def call(self, tool, /, **kw):
            if tool == "get_item_details":
                raise ToolFailed("get_item_details", "error", "down")
            return super().call(tool, **kw)

    server = Down([_item("GRPH-U", "next")])
    wave = _wave_refused("GRPH-U", "bound_seat_refused: areas are reserved by GRPH-A9")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason == "stalled" and report.exit == 1 and report.ok is False
    assert report.as_json()["refused"][0]["item"] == "GRPH-U"
    assert "past_refused" not in report.as_json()


def test_a_refused_item_whose_row_carries_no_status_keeps_its_refusal():
    # An empty answer is not "done": absence must not read as a clean result.
    server = FakeServer([_item("GRPH-U", "next")], details={"GRPH-U": {}})
    wave = _wave_refused("GRPH-U", "bound_seat_refused: areas are reserved by GRPH-A9")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason == "stalled" and report.exit == 1
    assert report.as_json()["refused"][0]["item"] == "GRPH-U"


# ---- acceptance 5: a reach-refused item keeps its current outcome (GRPH-2727) ----------------

def test_a_reach_refused_item_still_ready_keeps_the_reach_refused_exit():
    server = FakeServer([_item("GRPH-RE", "next")],
                        details={"GRPH-RE": {"id": "GRPH-RE", "status": "next"}})
    wave = _wave_refused("GRPH-RE", "bound_seat_refused (reach)")
    report = _exit(server, wave)
    assert report.reason == "reach-refused" and report.exit == 0 and report.ok is True
    body = report.as_json()
    assert body["refused"] == [{"item": "GRPH-RE", "reason": "bound_seat_refused (reach)"}]
    assert "past_refused" not in body


# ---- the other ways an item leaves the ready set ---------------------------------------------

def test_a_refused_item_now_in_review_is_not_a_stall():
    server = FakeServer([_item("GRPH-V", "review")],
                        details={"GRPH-V": {"id": "GRPH-V", "status": "review"}})
    wave = _wave_refused("GRPH-V", "bound_seat_refused: already has an open delegation, 1s old")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason in ("idle", "idle-with-waits") and report.exit == 0
    assert report.as_json()["refused"] == []
    assert report.as_json()["past_refused"][0]["item"] == "GRPH-V"


def test_a_refused_item_now_claimed_by_a_live_child_is_not_a_stall():
    server = FakeServer(
        [_item("GRPH-C", "in_progress", claimed_by="GRPH-A1")],
        details={"GRPH-C": {"id": "GRPH-C", "status": "in_progress", "claimed_by": "GRPH-A1"}})
    wave = _wave_refused("GRPH-C", "bound_seat_refused: already has an open delegation, 1s old")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason in ("idle", "idle-with-waits") and report.exit == 0
    assert report.as_json()["refused"] == []
    assert report.as_json()["past_refused"][0]["item"] == "GRPH-C"


def test_a_next_item_held_by_a_live_claim_is_not_ready_to_delegate():
    # Status still `next`, but a live child holds it: the refusal is stale.
    server = FakeServer(
        [_item("GRPH-H", "next", claimed_by="GRPH-A1")],
        details={"GRPH-H": {"id": "GRPH-H", "status": "next", "claimed_by": "GRPH-A1"}})
    wave = _wave_refused("GRPH-H", "bound_seat_refused: already has an open delegation, 1s old")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason == "idle" and report.exit == 0
    assert report.as_json()["refused"] == []
    assert report.as_json()["past_refused"][0]["item"] == "GRPH-H"


def test_one_merged_and_one_still_ready_refusal_is_still_a_stall():
    server = FakeServer(
        [_item("GRPH-M"), _item("GRPH-R", "next")],
        details={"GRPH-M": {"id": "GRPH-M", "status": "done"},
                 "GRPH-R": {"id": "GRPH-R", "status": "next"}})
    wave = Wave()
    wave.delegate_refused = [
        {"item": "GRPH-M", "reason": "bound_seat_refused: already has an open delegation, 1s old"},
        {"item": "GRPH-R", "reason": "bound_seat_refused: areas are reserved by GRPH-A9"},
    ]
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason == "stalled" and report.exit == 1
    body = report.as_json()
    assert body["refused"] == [
        {"item": "GRPH-R", "reason": "bound_seat_refused: areas are reserved by GRPH-A9"}]
    assert body["past_refused"] == [
        {"item": "GRPH-M", "reason": "bound_seat_refused: already has an open delegation, 1s old"}]


def test_no_refusal_means_no_re_read_and_no_past_refused():
    server = FakeServer([_item("GRPH-DONE")])
    report = _exit(server, Wave())
    assert report.reason == "idle" and report.exit == 0
    assert server.detail_calls == [], "nothing refused, nothing re-read"
    assert "past_refused" not in report.as_json()


def test_an_unreachable_server_keeps_the_refusal():
    class Unreachable(FakeServer):
        def call(self, tool, /, **kw):
            if tool == "get_item_details":
                raise ServerUnreachable("down")
            return super().call(tool, **kw)

    server = Unreachable([_item("GRPH-U", "next")])
    wave = _wave_refused("GRPH-U", "bound_seat_refused: areas are reserved by GRPH-A9")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason == "stalled" and report.exit == 1
    assert report.as_json()["refused"][0]["item"] == "GRPH-U"


def test_a_refusal_the_key_may_not_read_keeps_the_refusal():
    class Forbidden(FakeServer):
        def call(self, tool, /, **kw):
            if tool == "get_item_details":
                raise NotPermitted("get_item_details")
            return super().call(tool, **kw)

    server = Forbidden([_item("GRPH-U", "next")])
    wave = _wave_refused("GRPH-U", "bound_seat_refused: areas are reserved by GRPH-A9")
    report = _exit(server, wave, prd=None, line="GRPH-L1")
    assert report.reason == "stalled" and report.exit == 1
    assert report.as_json()["refused"][0]["item"] == "GRPH-U"


# ---- the real client: a pass-local answer is not the item at the end of the pass ------------

REFUSAL = "bound_seat_refused: already has an open delegation, 1s old"


def _mcp(payload, *, id_):
    return httpx.Response(
        200,
        json={"jsonrpc": "2.0", "id": id_, "result": {"structuredContent": payload}},
    )


def _real_client(detail_payloads: list) -> tuple[Graphban, list[str]]:
    """A planner client whose `get_item_details` replies are `detail_payloads`, in order.

    Each entry is a structured-content dict, or None for a JSON-RPC result `{}` with no
    `structuredContent` (the reply that raises `ProtocolError`). Every other tool answers
    an empty object, which `_finish` on a line drain also asks for.
    """
    sent: list[str] = []
    details = list(detail_payloads)

    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        name = body["params"]["name"]
        if name == "get_item_details":
            sent.append(str((body["params"].get("arguments") or {}).get("id")))
            payload = details.pop(0) if details else None
            if payload is None:
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
            return _mcp(payload, id_=body["id"])
        return _mcp({}, id_=body["id"])

    client = Graphban("http://graphban.invalid", "gbk_planner", allowed=PLANNER_TOOLS,
                      transport=httpx.MockTransport(handler))
    return client, sent


def _primed_line_finish(first: dict, second):
    """Begin a pass, prime `get_item_details` for GRPH-X, then finish a line drain.

    One refusal, idle, no waits. `first` is the answer the pass already holds; `second`
    is what the server says when the finish re-reads the item.
    """
    client, sent = _real_client([first, second])
    client.reads.begin()
    primed = client.call("get_item_details", id="GRPH-X")
    assert primed["status"] == first["status"]
    assert sent == ["GRPH-X"], "the prime is the only detail read so far"
    wave = _wave_refused("GRPH-X", REFUSAL)
    report = _exit(client, wave, prd=None, line="GRPH-L1", waits=[])
    return report, sent


def test_a_decision_wait_after_the_last_listing_is_named_at_exit():
    client, sent = _real_client([
        _item("GRPH-B", "blocked", tags=["wait:decision"], blocker="which schema")])
    client.reads.begin()
    wave = _wave_refused("GRPH-B", "delegate_refused: moved")
    report = _exit(client, wave, prd=None, line="GRPH-L1", waits=[])

    assert sent == ["GRPH-B"]
    assert report.reason == "idle-with-waits" and report.exit == 0 and report.ok is True
    body = report.as_json()
    assert body["waits"] == ["GRPH-B: wait:decision which schema"]
    assert body["refused"] == []
    assert body["past_refused"] == [{"item": "GRPH-B", "reason": "delegate_refused: moved"}]


def test_a_cached_next_then_a_fresh_done_ends_idle():
    # The pass read GRPH-X while it was still next. It has since merged. Reusing the
    # pass-local answer reports stalled/1 and sends no second detail request.
    report, sent = _primed_line_finish(
        {"id": "GRPH-X", "status": "next"}, {"id": "GRPH-X", "status": "done"})
    assert sent == ["GRPH-X", "GRPH-X"], "the finish re-read the item; it did not reuse the prime"
    assert report.reason == "idle" and report.exit == 0 and report.ok is True
    body = report.as_json()
    assert body["refused"] == []
    assert body["past_refused"] == [{"item": "GRPH-X", "reason": REFUSAL}]


def test_a_cached_done_then_a_fresh_next_ends_stalled():
    # The opposite order. A cached `done` would end idle/0 and hide an item that is
    # next again. The fresh read is still ready, so the refusal stands.
    report, sent = _primed_line_finish(
        {"id": "GRPH-X", "status": "done"}, {"id": "GRPH-X", "status": "next"})
    assert sent == ["GRPH-X", "GRPH-X"]
    assert report.reason == "stalled" and report.exit == 1 and report.ok is False
    body = report.as_json()
    assert body["refused"] == [{"item": "GRPH-X", "reason": REFUSAL}]
    assert "past_refused" not in body


def test_a_detail_reply_without_structured_content_keeps_the_refusal():
    # JSON-RPC result {} has no structuredContent. That is ProtocolError at the client,
    # and it must not escape _finish: the refusal stands and the pass ends stalled/1.
    client, sent = _real_client([None])
    client.reads.begin()
    wave = _wave_refused("GRPH-X", REFUSAL)
    report = _exit(client, wave, prd=None, line="GRPH-L1", waits=[])
    assert sent == ["GRPH-X"], "the unreadable reply was the finish re-read"
    assert report.reason == "stalled" and report.exit == 1 and report.ok is False
    body = report.as_json()
    assert body["refused"] == [{"item": "GRPH-X", "reason": REFUSAL}]
    assert "past_refused" not in body
