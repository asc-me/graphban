"""A multi-scope drain's spend gate (GRPH-2400, P122 "Spend").

The server computes the spend block on the drain record (per scope, over a rolling 24 hours,
against the lowest of the deployment's, org's and drain's limits). The supervisor decides from
it which scopes may mint a new seat. What these tests pin:

- the acceptance: when the shared cap is reached the drain mints nothing more, for any scope,
  and reports spend per scope;
- a scope's own ceiling stops only that scope;
- a failed read keeps the last value read and mints nothing new until a read succeeds;
- running seats are never counted down: the gate only decides NEW seats.
"""
from __future__ import annotations

import logging
from pathlib import Path

from gbfleet import spend, until
from gbfleet.scheduler import Scope
from tests.test_drain_scheduler import _detail, _Server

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
