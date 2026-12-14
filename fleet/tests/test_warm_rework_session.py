"""GRPH-2449 (P125 Warm rework, part 4) — the drain records the adapter's session.

The server half (the attempt record and the brief's `session`) is pinned in
`backend/tests/test_warm_rework_session.py`. This is the fleet half: the adapter reads its own
session id, the supervisor posts it with the last-turn time at child exit, and a drain that
restarts between the bounce and the resume reads back that exact session from the ledger.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from gbfleet import adapters
from gbfleet.supervisor import _report_exits
from gbfleet.until_delegate import session_to_resume

FIXTURES = Path(__file__).parent / "fixtures"
CLAUDE = (FIXTURES / "claude_result.json").read_text()
SESSION = "9ddf10e6-8616-4b43-bc6e-31cc7b78401a"  # what the fixture's record names


class _Ledger:
    """The server's half, faked: attempt rows by seat, and the brief's `session` per item."""

    def __init__(self, seat_items: dict[str, str]) -> None:
        self.seat_items = seat_items
        self.rows: dict[str, dict] = {}


class _Client:
    """One drain process's client. A restart is a NEW one of these on the same ledger."""

    def __init__(self, ledger: _Ledger) -> None:
        self.ledger = ledger

    def post_attempt(self, **payload):
        seat = payload["enrolment_id"]
        row = self.ledger.rows.setdefault(seat, {"item": self.ledger.seat_items[seat]})
        row.update({k: v for k, v in payload.items() if v is not None})
        return {"id": f"at_{seat}"}

    def call(self, tool, **args):
        assert tool == "get_item_details"
        rows = [r for r in self.ledger.rows.values() if r["item"] == args["id"]]
        last = rows[-1] if rows else None
        session = ({"session_id": last["session_id"], "adapter": last.get("adapter"),
                    "last_turn_at": last.get("last_turn_at")}
                   if last and last.get("session_id") else None)
        return {"brief": {"session": session}}


def _child(adapter: str, stdout: str, seat: str = "seat-1"):
    return SimpleNamespace(
        running=False, reported=False, process=SimpleNamespace(poll=lambda: 0),
        stdout_text=lambda: stdout, tail=lambda *a, **k: "", adapter=adapter, seat_id=seat,
        binary_version="",
        started_at=0.0, turn_budget=None, diff_shape=None, stopped_because=None,
        model="", branch="gb/wave-1")


def test_claude_and_codex_name_their_sessions():
    assert adapters.session_facts("claude", CLAUDE) == {"session_id": SESSION}
    # GRPH-2447: codex no longer runs --ephemeral, so its thread is kept and can be resumed.
    assert adapters.session_facts(
        "codex", '{"type":"thread.started","thread_id":"t1"}') == {"session_id": "t1"}
    assert adapters.session_facts("claude", "") == {}
    assert adapters.session_facts("claude", "not json\n") == {}
    assert adapters.session_facts("no-such-adapter", CLAUDE) == {}


def test_the_exit_post_carries_the_session_and_the_last_turn_time():
    """Sabotage: drop `**_session_post(child)` from `_report_exits` and nothing is posted."""
    ledger = _Ledger({"seat-1": "GRPH-9"})
    _report_exits([_child("claude", CLAUDE)], _Client(ledger))
    row = ledger.rows["seat-1"]
    assert row["session_id"] == SESSION
    assert row["last_turn_at"]  # an ISO timestamp, set at the reap that saw the exit


def test_an_adapter_with_no_session_posts_none():
    ledger = _Ledger({"seat-1": "GRPH-9"})
    _report_exits([_child("codex", "")], _Client(ledger))
    assert "session_id" not in ledger.rows["seat-1"]
    assert "last_turn_at" not in ledger.rows["seat-1"]


def test_a_drain_restarted_between_bounce_and_resume_resumes_that_exact_session():
    """The acceptance. The first drain reaps the child and posts; it dies. A NEW drain — a
    fresh client with no memory of the first — asks what to resume and gets the same id."""
    ledger = _Ledger({"seat-1": "GRPH-9"})
    _report_exits([_child("claude", CLAUDE)], _Client(ledger))
    restarted = _Client(ledger)
    assert session_to_resume(restarted, "GRPH-9", "claude") == SESSION


def test_no_session_another_adapter_or_an_unreadable_ledger_starts_fresh():
    ledger = _Ledger({"seat-1": "GRPH-9"})
    assert session_to_resume(_Client(ledger), "GRPH-9", "claude") is None
    _report_exits([_child("claude", CLAUDE)], _Client(ledger))
    # A session claude kept is not something another adapter can resume.
    assert session_to_resume(_Client(ledger), "GRPH-9", "codex") is None

    class _Down:
        def call(self, tool, **args):
            raise RuntimeError("server unreachable")

    assert session_to_resume(_Down(), "GRPH-9", "claude") is None
    assert session_to_resume(_Client(ledger), None, "claude") is None
