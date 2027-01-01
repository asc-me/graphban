"""A wave says what it spent, and a budget ends it (GRPH-834).

Reported as O7: items resolve to a frontier model whenever the brief says so, and several did;
`until` had no budget flag and its terminal JSON reported no spend. For unattended operation
that is the number an operator most needs and least has.

**In tokens, not currency.** PRD-41 §7 already defines cost for this system as
tokens-to-sign-off. A dollar figure needs a price table per vendor and model, which goes stale
silently — and a stale price is worse than none, because it is a number somebody will act on.

Two claims are pinned here, and the second is the one that makes the first safe:

1. the numbers the vendors already print reach the wave summary — they reached the LEDGER
   already, and the summary was the one place that never saw them;
2. a wave never reports a total it did not measure, and a budget over an adapter that reports
   nothing is refused rather than accepted and quietly never enforced.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from gbfleet import spend
from gbfleet import until
from gbfleet.adapters import ADAPTERS, reports_tokens

ONE = {"gb/w-1": {"adapter": "gbagent", "tokens_in": 100, "tokens_out": 50, "turns_used": 3}}
TWO = {**ONE,
       "gb/w-2": {"adapter": "gbagent", "tokens_in": 900, "tokens_out": 40, "turns_used": 7}}


# ---- 1. the numbers arrive -----------------------------------------------------------------

def test_the_summary_carries_what_the_children_reported():
    got = spend.totals(TWO, spawned=2)

    assert got["tokens_in"] == 1000 and got["tokens_out"] == 90
    assert got["tokens"] == 1090
    assert [c["branch"] for c in got["by_child"]] == ["gb/w-1", "gb/w-2"]


def test_a_wave_that_measured_nothing_still_reports_a_block():
    """An ABSENT key reads as "this build has no spend reporting"; a zeroed block with
    `reported: 0` reads as "nobody told us", which is the true statement and the one an
    operator can act on."""
    got = spend.totals({}, spawned=4)

    assert got["tokens"] == 0
    assert got["reported"] == 0 and got["unreported"] == 4


# ---- 2. never a total it did not measure --------------------------------------------------

def test_the_children_that_said_nothing_are_counted_separately():
    """THE ONE THAT MATTERS. "1090 tokens" reads as the wave's cost. It is not the wave's cost
    if four of six children were never counted, and a summary that could not say so would
    understate every mixed-adapter wave by whatever the silent half spent.

    Sabotage: derive `unreported` from `len(by_child)` instead of from `spawned` — it becomes
    zero always, and the number above starts reading as complete."""
    got = spend.totals(TWO, spawned=6)

    assert got["reported"] == 2
    assert got["unreported"] == 4


def test_the_budget_is_compared_against_measured_tokens_only():
    """Filling in a guess for the children that said nothing would make the budget fire on
    invented numbers — a worse failure than not firing, because the wave ends and the operator
    cannot tell why."""
    assert spend.spent(TWO) == 1090
    assert spend.over(TWO, 2000) == ""
    assert "1090 measured" in spend.over(TWO, 1000)


def test_the_budget_sentence_says_how_many_reported():
    """"Over budget" is a claim the operator will check, and it is only true of the children
    that reported."""
    said = spend.over(ONE, 100)

    assert "1 child(ren) that reported" in said
    assert "Not spawning further" in said


def test_no_budget_never_ends_a_wave():
    """The control. Almost every wave runs without one."""
    assert spend.over(TWO, None) == ""
    assert spend.over(TWO, 0) == ""


# ---- the refusal that makes the flag honest -------------------------------------------------

def test_a_budget_over_an_adapter_that_reports_nothing_is_refused():
    """THE ONE THAT MAKES IT SAFE. A cap over a vendor that prints no result record is not a
    loose cap — it can never be exceeded, so it never fires, and the operator watches a wave
    run to completion believing it was bounded.

    Sabotage: return early from `check_budget_can_be_enforced` and every other test here stays
    green while `--budget 500 --adapter cursor-agent` silently means nothing. (`claude` was the
    example until GRPH-2308 gave it a reader.)"""
    with pytest.raises(until.ConfigError) as exc:
        until.check_budget_can_be_enforced("cursor-agent", 500)

    said = str(exc.value)
    assert "reports no token usage" in said
    assert "gbagent" in said, "refused without naming an adapter that works"


def test_an_adapter_that_reports_is_accepted():
    until.check_budget_can_be_enforced("gbagent", 500)


# ---- the watcher cap's unknown spend (GRPH-2713) -------------------------------------------
#
# assess is the decision; the gate and the watcher cycle that consume it are tested in
# test_watcher_spend_cap.py. Both layers matter: a correct assess nobody calls is a clean
# report wearing different clothes.

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def _attempt(i, tin, tout, hours_ago=1):
    return {"id": i, "item_id": f"GRPH-{i}", "tokens_in": tin, "tokens_out": tout,
            "reported_at": (NOW - timedelta(hours=hours_ago)).isoformat()}


def test_assess_names_unknown_spend_and_does_not_block_by_default():
    rows = [_attempt("a", 100, 50), _attempt("x", None, None)]
    got = spend.assess(rows, 300, now=NOW)
    assert got["blocked"] == "" and got["spent"] == 150
    assert got["unknown"] == [{"attempt": "x", "item": "GRPH-x"}]


def test_assess_blocks_on_unknown_spend_only_under_strict():
    rows = [_attempt("x", None, None)]
    assert spend.assess(rows, 300, now=NOW)["blocked"] == ""
    got = spend.assess(rows, 300, now=NOW, strict=True)
    assert "no token report" in got["blocked"] and got["key"] == "unreported:x"


def test_assess_counts_unknown_as_zero_toward_the_cap_not_as_a_block():
    """The cap is measured tokens only: an unknown child neither fires it nor hides it."""
    rows = [_attempt("a", 200, 100), _attempt("x", None, None)]
    got = spend.assess(rows, 300, now=NOW)
    assert "spend cap" in got["blocked"] and got["spent"] == 300
    assert got["unknown"] == [{"attempt": "x", "item": "GRPH-x"}]


def test_assess_excludes_cleared_and_out_of_window_attempts_from_unknown():
    rows = [_attempt("x", None, None), _attempt("old", None, None, hours_ago=25)]
    got = spend.assess(rows, 300, now=NOW, skip={"x"})
    assert got["unknown"] == [] and got["blocked"] == ""


def test_assess_names_every_unreported_attempt_when_several_block():
    """GRPH-2737: stopping at the first row is how the next cycle looked like a new failure."""
    rows = [_attempt("a", None, None, hours_ago=3), _attempt("b", 10, 10),
            _attempt("c", None, None, hours_ago=2), _attempt("d", None, None, hours_ago=1)]
    got = spend.assess(rows, 300, now=NOW, strict=True)
    assert "3 children" in got["blocked"] and "no token report" in got["blocked"]
    for attempt in ("a", "c", "d"):
        assert f"attempt {attempt}" in got["blocked"]
    assert "attempt b" not in got["blocked"]
    assert got["unknown"] == [{"attempt": "a", "item": "GRPH-a"},
                              {"attempt": "c", "item": "GRPH-c"},
                              {"attempt": "d", "item": "GRPH-d"}]
    assert got["spent"] == 0
    # The condition is the set, not the row order: the same three in reverse post once.
    again = spend.assess(list(reversed(rows)), 300, now=NOW, strict=True)
    assert again["key"] == got["key"]
    assert set(got["key"].removeprefix("unreported:").split(",")) == {"a", "c", "d"}


def test_a_long_hold_names_the_first_few_and_the_count_of_the_rest():
    rows = [_attempt(f"id{i:02d}", None, None) for i in range(10)]
    got = spend.assess(rows, 300, now=NOW, strict=True)
    assert "10 children" in got["blocked"] and "and 2 more" in got["blocked"]
    for i in range(spend._NOTICE_IDS):
        assert f"attempt id{i:02d}" in got["blocked"]
    assert "attempt id08" not in got["blocked"] and "attempt id09" not in got["blocked"]
    # The key still carries every id. A notice that only remembered the ones it printed
    # would not change when a hidden one was cleared.
    assert set(got["key"].removeprefix("unreported:").split(",")) == {
        f"id{i:02d}" for i in range(10)}


def test_clearing_one_of_several_still_names_the_rest(tmp_path):
    rows = [_attempt(i, None, None) for i in ("a", "b", "c")]
    spend.clear_unreported(tmp_path, "a")
    got = spend.assess(rows, 300, now=NOW, skip=spend.cleared(tmp_path), strict=True)
    assert "2 children" in got["blocked"]
    assert "attempt b" in got["blocked"] and "attempt c" in got["blocked"]
    assert "attempt a" not in got["blocked"]


def test_clearing_every_unreported_attempt_in_one_call_lifts_the_hold(tmp_path):
    rows = [_attempt(i, None, None) for i in ("a", "b", "c")]
    before = spend.assess(rows, 300, now=NOW, strict=True)
    assert "3 children" in before["blocked"]
    for attempt in ("a", "b", "c"):
        assert f"attempt {attempt}" in before["blocked"]
    written = spend.clear_unreported(tmp_path, "a", "b", "c")
    assert written == ["a", "b", "c"]
    got = spend.assess(rows, 300, now=NOW, skip=spend.cleared(tmp_path), strict=True)
    assert got["blocked"] == "" and got["unknown"] == []


def test_clear_unreported_writes_every_id_once_and_an_empty_call_writes_nothing(tmp_path):
    written = spend.clear_unreported(tmp_path, "a", "b", "a", "  c ")
    assert written == ["a", "b", "c"]
    assert spend.cleared(tmp_path) == {"a", "b", "c"}
    assert spend.clear_unreported(tmp_path) == []
    assert spend.cleared(tmp_path) == {"a", "b", "c"}
    assert spend.clear_unreported(tmp_path, "  ", "") == []
    assert spend.cleared(tmp_path) == {"a", "b", "c"}


def test_list_names_the_window_oldest_first_and_zero_is_a_count():
    rows = [_attempt("new", None, None, hours_ago=1), _attempt("measured", 10, 10),
            _attempt("old", None, None, hours_ago=5), _attempt("gone", None, None, hours_ago=30)]
    found = spend.unreported_attempts(rows, now=NOW, skip={"new"})
    assert [u["attempt"] for u in found] == ["old"]
    assert found[0]["item"] == "GRPH-old"
    text = spend.format_unreported(found, name="grph-prd")
    assert text.startswith("1 unreported attempt in the last 24 hours:")
    assert "old" in text and "GRPH-old" in text
    assert "clear them with: gbfleet service clear-spend --name grph-prd old" in text
    assert spend.format_unreported([], name="grph-prd") == (
        "0 unreported attempts in the last 24 hours")


def test_a_row_with_no_id_is_not_dropped_from_the_list():
    """Dropping a bad row would show a shorter window than the hold enforces."""
    with pytest.raises(ValueError):
        spend.unreported_attempts([{"reported_at": NOW.isoformat()}], now=NOW)


def test_reporting_is_derived_from_the_reader_not_a_second_declaration():
    """Two sources for one fact is how they drift. Adding a `result_facts` reader is what makes
    a vendor reportable, so a flag saying otherwise could only ever be wrong."""
    assert reports_tokens("gbagent") is True
    # GRPH-982 added qwen-code's reader, and this list is derived, so it moved by itself — which
    # is the property the test is for. `--budget` is refused up front for an adapter that
    # reports nothing, so this list is also exactly the set of adapters a budget can cap.
    assert reports_tokens("qwen-code") is True
    assert reports_tokens("agy") is True
    assert reports_tokens("dsh") is True
    # GRPH-2308 added claude's and grok's readers.
    # GRPH-2341 added codex's reader (turn.completed usage).
    assert reports_tokens("codex") is True
    assert reports_tokens("claude") is True
    assert reports_tokens("grok") is True
    assert [n for n in ADAPTERS if reports_tokens(n)] == [
        "agy", "claude", "codex", "dsh", "gbagent", "grok", "opencode", "qwen-code"]
    assert reports_tokens("no-such-adapter") is False
