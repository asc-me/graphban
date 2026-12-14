"""A multi-scope drain's spend gate (GRPH-2400, P122 "Spend").

The server computes the spend block on the drain record (per scope, over a rolling 24 hours,
against the lowest of the deployment's, org's and drain's limits). The supervisor decides from
it which scopes may mint a new seat. What these tests pin:

- the acceptance: when the shared cap is reached the drain mints nothing more, for any scope,
  and reports spend per scope;
- a scope's own ceiling stops only that scope;
- a failed read keeps the last value read and mints nothing new until a read succeeds;
- running seats are never counted down: the gate only decides NEW seats;
- the `--drain` loop (GRPH-2395) reads the block with the record every cycle and obeys it:
  a drain at its shared cap exits `spend_cap` having minted nothing more, with spend per
  scope in the summary; a scope at its own ceiling is seated and reviewed no more while the
  others run on; a server whose record has no block is refused, never read as "no limit".
"""
from __future__ import annotations

import logging
from pathlib import Path

from gbfleet import spend, until
from gbfleet.scheduler import Scope
from tests.test_drain_scheduler import _detail, _Server
from tests.test_until_drain_record import Board, Ledger, _go, _scope

A, B = "GRPH-P1", "GRPH-P2"
SCOPES = [Scope(A, "prd"), Scope(B, "prd")]
CLUSTERS = [{"items": ["A-1"], "areas": ["svc/a.py"]}, {"items": ["B-1"], "areas": ["web/b.tsx"]}]
ITEMS = {"A-1": {"prd_id": A}, "B-1": {"prd_id": B}}


def _block(a=0, b=0, *, cap=None, cap_from="drain", ceiling_b=None):
    spent = a + b
    return {
        "window_hours": 24, "unit": "tokens", "spent": spent, "reported": 2, "unreported": 0,
        "cap": cap, "cap_from": cap_from if cap is not None else None,
        "reached": cap is not None and spent >= cap,
        "over_by": max(0, spent - cap) if cap is not None else 0,
        "by_scope": [
            {"scope": A, "tokens": a, "reported": 1, "unreported": 0, "ceiling": None,
             "reached": False},
            {"scope": B, "tokens": b, "reported": 1, "unreported": 0, "ceiling": ceiling_b,
             "reached": ceiling_b is not None and b >= ceiling_b},
        ],
    }


def _verdict(block):
    got = spend.DrainSpend()
    got.read({"id": "drn_1", "scopes": [], "spend": block})
    return got.verdict()


def _wanted(server, verdict, *, live_n=0, max_workers=4):
    return until._wanted_workers(server, server, live_n=live_n, max_workers=max_workers,
                                 scopes=SCOPES, ours=set(), spend=verdict)


# ---- the acceptance -----------------------------------------------------------------------

def test_the_shared_cap_reached_mints_nothing_and_reports_spend_per_scope(caplog):
    """Both scopes are under any ceiling of their own; the shared cap stops them both.
    Sabotage: make `allowed` ignore `stop_all` and two seats are wanted."""
    verdict = _verdict(_block(700, 400, cap=1000))
    with caplog.at_level(logging.INFO):
        assert _wanted(_Server(CLUSTERS, ITEMS), verdict) == 0
    said = [r for r in caplog.records if r.getMessage() == "drain_spend"]
    assert said, "the stop is reported"
    detail = said[-1].gbfleet["detail"]
    assert "drain spend cap 1000" in detail and "100 over" in detail
    assert f"{A} 700" in detail and f"{B} 400" in detail, "spend is reported per scope"


def test_nothing_is_delegated_once_the_shared_cap_is_reached(tmp_path: Path):
    server = _Server(CLUSTERS, ITEMS, {"A-1": _detail("A-1"), "B-1": _detail("B-1")})
    seed, _c, _w = until._delegate_next(server, "GRPH-A1", "w", set(), None, repo=tmp_path,
                                        base="", scopes=SCOPES, ours=set(),
                                        spend=_verdict(_block(1000, 0, cap=1000)))
    assert seed is None and server.delegated == []


def test_under_the_cap_every_scope_mints():
    assert _wanted(_Server(CLUSTERS, ITEMS), _verdict(_block(100, 100, cap=1000))) == 2


# ---- the scope ceiling --------------------------------------------------------------------

def test_a_scope_ceiling_stops_that_scope_only(tmp_path: Path):
    """Sabotage: treat a scope's `reached` as the drain's and nothing is seated."""
    verdict = _verdict(_block(10, 120, cap=1000, ceiling_b=100))
    assert verdict["stop_all"] == "" and set(verdict["stopped"]) == {B}
    assert _wanted(_Server(CLUSTERS, ITEMS), verdict) == 1
    server = _Server(CLUSTERS, ITEMS, {"A-1": _detail("A-1"), "B-1": _detail("B-1")})
    server.clusters = list(reversed(CLUSTERS))  # B's cluster first in the server's order
    seed, _c, _w = until._delegate_next(server, "GRPH-A1", "w", set(), None, repo=tmp_path,
                                        base="", scopes=SCOPES, ours=set(), spend=verdict)
    assert seed == "A-1"


# ---- the read -----------------------------------------------------------------------------

def test_a_failed_read_keeps_the_last_value_and_mints_nothing():
    """Sabotage: let a failed read fall back to "no limit" and two seats are wanted."""
    holder = spend.DrainSpend()
    holder.read({"spend": _block(100, 50, cap=1000)})
    assert holder.verdict()["stop_all"] == ""
    holder.read(None, error="fleet_status timed out")
    got = holder.verdict()
    assert "fleet_status timed out" in got["stop_all"]
    assert holder.last["spent"] == 150 and f"{A} 100" in got["report"], "last value kept"
    assert _wanted(_Server(CLUSTERS, ITEMS), got) == 0
    holder.read({"spend": _block(100, 50, cap=1000)})
    assert holder.verdict()["stop_all"] == "", "a successful read lifts it"


def test_nothing_is_minted_before_the_first_read_or_without_a_spend_block():
    holder = spend.DrainSpend()
    assert holder.verdict()["stop_all"], "limits nobody read are not 'no limit'"
    holder.read({"id": "drn_1", "scopes": []})  # a server that computes no spend
    assert "no spend block" in holder.verdict()["stop_all"]


def test_running_seats_are_not_counted_down():
    """The gate decides new seats only: with live seats at the cap, the answer is 0, never a
    negative that something could read as 'stop some'."""
    assert _wanted(_Server(CLUSTERS, ITEMS), _verdict(_block(900, 300, cap=1000)),
                   live_n=3) == 0


def test_no_cap_stated_is_reported_as_such():
    line = spend.report_line(_block(5, 7))
    assert line.endswith("12, no cap stated")
    assert spend.allowed(SCOPES, None) == SCOPES, "no verdict passed: the drain is ungated"


# ---- the `--drain` loop obeys the block it reads with the record ----------------------------

def _board(block, *, items=None):
    ledger = Ledger([_scope(A), _scope(B)])
    ledger.spend["main"] = block
    return ledger, Board(ledger, {"GRPH-1": {"prd_id": A}, "GRPH-2": {"prd_id": B}}
                         if items is None else items)


def test_a_drain_at_its_shared_cap_mints_nothing_and_reports_spend_per_scope(
        git_repo, tmp_path, scripts, state):
    """The acceptance, through `run(drain=...)`. Both scopes have a ready item and neither has
    a ceiling of its own; the record says the shared cap is reached. Nothing is delegated,
    nothing is minted, and the exit is the cap's own, never `idle`.

    Sabotage: drop both `_spend_cap_reached` calls and the `spend` key from `_drain_args`;
    GRPH-1 and GRPH-2 are delegated and the run ends `idle`.
    """
    _ledger, board = _board(_block(700, 400, cap=1000, cap_from="org"))
    delegations: list[dict] = []
    mints: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations,
                 minted_args=mints, max_workers=2)
    out = result.as_json()
    assert (out["ok"], out["reason"], out["exit"]) == (False, "spend_cap", 1), out
    assert delegations == [] and mints == [] and out["spawned"] == 0 and out["minted"] == 0
    assert "drain spend cap 1000" in out["detail"] and "the org limit binds" in out["detail"]
    assert f"{A} 700" in out["detail"] and f"{B} 400" in out["detail"]
    got = out["drain_spend"]
    assert (got["spent"], got["cap"], got["cap_from"], got["reached"], got["over_by"]) == (
        1100, 1000, "org", True, 100)
    assert {r["scope"]: r["tokens"] for r in got["by_scope"]} == {A: 700, B: 400}
    assert got["stopped"] and got["unread"] == ""


def test_the_cap_reached_mid_run_lets_the_running_seat_finish_and_mints_no_other(
        git_repo, tmp_path, scripts, state):
    """One seat is minted under the cap; its spend takes the drain to the cap. The next
    cycle's read stops every scope: B, under any ceiling of its own, is never seated, and the
    run waits for the running seat before it exits.

    Sabotage: drop the `_spend_cap_reached(drain)` call in `_loop` and pass no `spend` to the
    scheduler; GRPH-2 is delegated after GRPH-1.
    """
    ledger, board = _board(_block(100, 0, cap=1000))
    board.on_delegate = lambda args: ledger.spend.update(main=_block(1000, 0, cap=1000))
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    out = result.as_json()
    assert [d["id"] for d in delegations] == ["GRPH-1"]
    assert (out["reason"], out["exit"], out["spawned"]) == ("spend_cap", 1, 1), out
    assert out["drain_spend"]["reached"] is True


def test_a_drain_under_its_cap_runs_as_before_and_still_reports_spend_per_scope(
        git_repo, tmp_path, scripts, state):
    _ledger, board = _board(_block(100, 50, cap=1000))
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations,
                 max_workers=2)
    out = result.as_json()
    assert sorted(d["id"] for d in delegations) == ["GRPH-1", "GRPH-2"]
    assert out["reason"] == "idle" and out["drain_spend"]["stopped"] == ""
    assert {r["scope"]: r["tokens"] for r in out["drain_spend"]["by_scope"]} == {A: 100, B: 50}


def test_a_scope_at_its_own_ceiling_is_not_seated_while_the_other_scope_runs_on(
        git_repo, tmp_path, scripts, state):
    """B's ceiling is reached, the shared cap is not: A's item is seated, B's never is, and
    the exit names the ceiling instead of reading `idle` over B's ready work.

    Sabotage: drop `"spend"` from `_drain_args`; GRPH-2 is delegated too.
    """
    _ledger, board = _board(_block(10, 120, cap=1000, ceiling_b=100))
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations,
                 max_workers=2)
    out = result.as_json()
    assert [(d["id"], d.get("scope")) for d in delegations] == [("GRPH-1", A)]
    assert out["reason"] == "idle-with-waits", out
    assert any(f"{B}'s own spend ceiling 100" in w for w in out["waits"]), out["waits"]
    assert set(out["drain_spend"]["stopped_scopes"]) == {B}
    assert out["drain_spend"]["stopped"] == ""


def test_a_scope_at_its_own_ceiling_gets_no_reviewer_seat_either(
        git_repo, tmp_path, scripts, state):
    """A reviewer's seat is a seat. B's review row waits for the window; nothing is minted
    for it, and the row is still named as unsigned.

    Sabotage: drop the `_ceilinged` filter on `unheld_review`; a review-only seat scoped to B
    is minted.
    """
    review = [{"id": "GRPH-5", "status": "review", "claimed_by": "GRPH-A1",
               "review_claimed_by": "", "prd_id": B}]
    _ledger, board = _board(_block(10, 120, cap=1000, ceiling_b=100), items={})
    mints: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, review=review, minted_args=mints)
    out = result.as_json()
    assert mints == [] and out["spawned"] == 0, out
    assert out["reason"] == "review-unsigned" and out["review"] == ["GRPH-5"]
    assert any(f"{B}'s own spend ceiling" in w for w in out["waits"])


def test_a_record_with_no_spend_block_is_refused_before_anything_is_minted(
        git_repo, tmp_path, scripts, state):
    """A server that computes no block states no limits; that is not "no limit".

    Sabotage: let `DrainView.refresh` accept the record; both items are delegated uncapped.
    """
    _ledger, board = _board(None)
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    out = result.as_json()
    assert (out["ok"], out["reason"], out["exit"]) == (False, "config", 2), out
    assert "`spend` block" in out["detail"] and delegations == []


def test_a_failed_record_read_is_a_failed_spend_read():
    """One call reads both. The view keeps the last block for the report and its verdict
    stops every scope until a read succeeds."""
    ledger = Ledger([_scope(A), _scope(B)])
    ledger.spend["main"] = _block(100, 50, cap=1000)
    view = until.DrainView(ref="main")
    view.refresh(ledger)
    assert view.spend.verdict()["stop_all"] == ""
    ledger.fail_reads = "connection refused"
    view.refresh(ledger)
    got = view.spend.verdict()
    assert "connection refused" in got["stop_all"] and view.spend.last["spent"] == 150
    assert spend.allowed(view.scopes, got) == []
    assert view.spend.summary()["unread"] == "connection refused"
    ledger.fail_reads = None
    view.refresh(ledger)
    assert view.spend.verdict()["stop_all"] == ""


def test_the_exit_says_by_how_much_the_drain_ended_over_its_cap():
    """Running seats finish after the cap is reached and their spend counts. The exit reads
    the record once more and reports the overshoot; a read that fails says the figure is
    unread and keeps the sentence from the last good read."""
    ledger = Ledger([_scope(A), _scope(B)])
    ledger.spend["main"] = _block(1000, 0, cap=1000)
    view = until.DrainView(ref="main")
    view.refresh(ledger)
    first = "reached at the cap [waited for 1 live child(ren) to finish]"
    ledger.spend["main"] = _block(1000, 180, cap=1000)
    said = until._spend_cap_final(view, ledger, first)
    assert "180 over" in said and f"{B} 180" in said and "[waited for 1 live" in said
    assert view.spend.summary()["over_by"] == 180
    ledger.fail_reads = "timed out"
    said = until._spend_cap_final(view, ledger, first)
    assert said.startswith(first) and "could not be read: timed out" in said
