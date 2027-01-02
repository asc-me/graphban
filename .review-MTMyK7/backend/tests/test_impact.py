"""GRPH-2463 (GRPH-P126 "Behaviour") — the Impact read on the box.

The read model is graphban-control's `server/src/impact.ts`, ported. `fixtures/impact-fixture.json`
is the console's own fixture (its header names the commit it was copied from), and the cases
below are the console's `impact.test.ts` cases on it: the box must return what the console
returns for the same rows. The route cases run on whichever engine the suite runs on; CI runs
both.
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.services import impact as imp
from app.services import work_summary as ws

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "impact-fixture.json").read_text())
COV = {"deployments_reported": 1, "weeks_reported": 1}
GATES = FIXTURE["gates"]


def _match(actual, expected, path="$"):
    """Vitest's `toMatchObject`: every key in `expected` is in `actual` with that value; lists
    match element for element and must be the same length."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path}: {actual!r} is not an object"
        for k, v in expected.items():
            assert k in actual, f"{path}.{k} missing from {actual!r}"
            _match(actual[k], v, f"{path}.{k}")
    elif isinstance(expected, list):
        assert isinstance(actual, list) and len(actual) == len(expected), f"{path}: {actual!r}"
        for i, (a, e) in enumerate(zip(actual, expected)):
            _match(a, e, f"{path}[{i}]")
    else:
        assert actual == expected and type(actual) is type(expected) or (
            isinstance(expected, float) and actual == expected), f"{path}: {actual!r} != {expected!r}"


def _line_of(r: dict, **over) -> dict:
    """One line row as the loader sums it: every pair over the same single row."""
    return {
        "coverage": COV, "fixes_done": r["fixes_done"],
        "fixes_found_by_agent": r["fixes_found_by_agent"], "fixes_refixed": r["fixes_refixed"],
        "blocking_fixes_done": r["blocking_fixes_done"],
        "found": (r["fixes_found_by_agent"], r["fixes_done"]),
        "refixed": (r["fixes_refixed"], r["fixes_done"]),
        "blocked": (r["blocked_seconds"], r["blocked_count"]),
        "tokens": (r["line_tokens_in"] + r["line_tokens_out"], r["fixes_done"]),
        **over,
    }


LINE = _line_of(FIXTURE["line"])


def _gate(**o) -> dict:
    return {**GATES[0], **o}


EMPTY = dict(gates=[], gates_coverage=None, rule_window=[],
             window=imp.rule_effect_window(date(2026, 12, 9)), line=None, attention=None,
             delivery=None, v1_items=None, deployments=[], person_time=None)


# ---- the console's fixture cases -------------------------------------------------------------

def test_fixture_caught_before_merge_matches_the_console():
    """58 refusals, 17 unchanged -> 41 catches, 9 high risk, 17 friction."""
    r = imp.caught_before_merge(GATES, COV, 200)
    _match(r, {
        "status": "available", "refusals": 58, "catches": 41, "high_risk_catches": 9,
        "friction": 17, "high_risk_partial": False, "unclassified_catches": 0,
        "catches_per_100_signed_off": {"status": "available", "value": 20.5, "numerator": 41,
                                       "denominator": 200},
        "rule_gates": {"status": "available", "refusals": 52, "catches": 37,
                       "high_risk_catches": 9, "friction": 15},
        "review": {"status": "available", "refusals": 6, "catches": 4, "high_risk_catches": 0,
                   "friction": 2},
        # The fixture reports no would-refuse count: it stays unreported, never 0.
        "per_rule": [
            {"rule_id": "security.no_secrets", "level": "enforce", "risk_class": "high",
             "refusals": 12, "catches": 9, "high_risk_catches": 9, "friction": 3,
             "would_refuse": None},
            {"rule_id": "tests.before_review", "level": "enforce", "risk_class": "standard",
             "refusals": 40, "catches": 28, "high_risk_catches": 0, "friction": 12,
             "would_refuse": None},
        ],
    })
    assert r["per_rule"][0]["would_refuse"] is None


def test_fixture_fixed_without_you_matches_the_console():
    """37 done, 26 found by an agent, 3 refixed -> 37, 70%, 92%, each with its two numbers."""
    _match(imp.fixed_without_you(LINE, 100, None), {
        "status": "available", "fixes_merged": 37, "fixes_found_by_fleet": 26, "fixes_refixed": 3,
        "blocking_fixes_closed": 5,
        "found_by_fleet_pct": {"status": "available", "value": 70, "numerator": 26, "denominator": 37},
        "stuck_pct": {"status": "available", "value": 92, "numerator": 34, "denominator": 37},
        "tokens_per_fix": {"value": 15000, "numerator": 555000, "denominator": 37},
        "mean_seconds_blocked": {"value": 1800, "numerator": 7200, "denominator": 4},
        "share_of_signed_off_pct": {"value": 37, "numerator": 37, "denominator": 100},
        "person_time": {"status": "unavailable", "reason": "person_time_not_available"},
    })


def test_a_catch_row_with_no_risk_class_is_left_out_of_the_high_risk_count():
    r = imp.caught_before_merge([*GATES, _gate(rule_id="x", risk_class=None, refusals_then_changed=5,
                                               refusals_then_unchanged=0)], COV, None)
    _match(r, {"catches": 46, "high_risk_catches": 9, "high_risk_partial": True,
               "unclassified_catches": 5,
               "catches_per_100_signed_off": {"status": "unavailable",
                                              "reason": "signed_off_not_reported"}})
    r = imp.caught_before_merge([_gate(risk_class=None)], COV, 200)
    _match(r, {"catches": 9, "high_risk_catches": None, "high_risk_partial": True,
               "unclassified_catches": 9})


def test_per_rule_order_and_newest_level():
    r = imp.caught_before_merge([*GATES, _gate(rule_id="process.link", risk_class="standard",
                                               refusals=5, refusals_then_changed=0,
                                               refusals_then_unchanged=5)], COV, 200)
    assert [x["rule_id"] for x in r["per_rule"]] == [
        "security.no_secrets", "tests.before_review", "process.link"]
    r = imp.caught_before_merge([
        _gate(rule_id="r", rule_level="observe", risk_class=None, last_week="2026-10-05",
              refusals=None, refusals_then_changed=None, refusals_then_unchanged=None,
              would_refuse=7),
        _gate(rule_id="r", rule_level="enforce", risk_class="high", last_week="2026-11-30",
              refusals=4, refusals_then_changed=3, refusals_then_unchanged=1),
    ], COV, None)
    _match(r["per_rule"], [{"rule_id": "r", "level": "enforce", "risk_class": "high",
                            "would_refuse": 7, "catches": 3}])


def test_a_catch_carries_no_money_token_time_or_person():
    text = json.dumps(imp.caught_before_merge(GATES, COV, 200))
    for word in ("usd", "token", "seconds", "hours", "agent", "user"):
        assert word not in text


def test_no_gate_rows_is_unavailable_never_zero():
    assert imp.caught_before_merge([], None, 10) == imp.NEEDS_V2
    assert imp.caught_before_merge([], None, 10, True) == {"status": "unavailable",
                                                          "reason": "no_rows_reported"}
    assert imp.caught_before_merge([_gate(refusals_then_changed=None)], COV, 10) == {
        "status": "unavailable", "reason": "not_reported"}


# ---- rule effect -----------------------------------------------------------------------------

def _w(level, items, fixes, **o):
    return {"rule_id": "r", "rule_level": level, "rows": 1, "signed_off_items": items,
            "fixes_after_signoff": fixes, "rows_without_fixes": 0, **o}


def test_rule_effect_cases():
    assert imp.rule_effect([_w("observe", 25, 5), _w("enforce", 25, 2)])[0] == {
        "rule_id": "r", "status": "available",
        "observing": {"signed_off_items": 25, "fixes_after_signoff": 5, "fixes_per_100_items": 20},
        "enforcing": {"signed_off_items": 25, "fixes_after_signoff": 2, "fixes_per_100_items": 8},
    }
    _match(imp.rule_effect([_w("observe", 19, 5), _w("enforce", 25, 2)])[0],
           {"status": "not_enough_data", "floor": 20})
    _match(imp.rule_effect([_w("observe", 20, 5), _w("enforce", 20, 2)])[0], {"status": "available"})
    assert imp.rule_effect([_w("enforce", 40, 2)])[0] == {
        "rule_id": "r", "status": "no_comparison_period", "observing": None,
        "enforcing": {"signed_off_items": 40, "fixes_after_signoff": 2}}
    assert imp.rule_effect([_w("observe", 40, 2)])[0] == {
        "rule_id": "r", "status": "not_enough_data", "floor": 20,
        "observing": {"signed_off_items": 40, "fixes_after_signoff": 2}, "enforcing": None}
    _match(imp.rule_effect([_w("observe", 25, None), _w("enforce", 25, 2)])[0],
           {"status": "unavailable", "reason": "fixes_not_reported"})
    _match(imp.rule_effect([_w("observe", 25, 5, rows_without_fixes=1), _w("enforce", 25, 2)])[0],
           {"status": "unavailable", "reason": "fixes_partially_reported"})
    _match(imp.rule_effect([_w("observe", None, None), _w("enforce", 25, 2)])[0],
           {"status": "unavailable", "reason": "signed_off_not_reported",
            "observing": {"signed_off_items": None}})
    _match(imp.rule_effect([_w("observe", 25, 3), _w("enforce", 25, 0)])[0],
           {"status": "available", "enforcing": {"fixes_per_100_items": 0}})
    assert imp.rule_effect_window(date(2026, 12, 9)) == {"from": "2026-06-11", "to": "2026-12-09"}


# ---- fixed without you, delivery, attention ---------------------------------------------------

def test_line_ratios_refuse_a_share_over_its_whole_and_a_ratio_of_nothing():
    _match(imp.fixed_without_you(LINE, 10, None),
           {"share_of_signed_off_pct": {"status": "unavailable", "reason": "inconsistent_counts"}})
    _match(imp.fixed_without_you(LINE, None, None),
           {"share_of_signed_off_pct": {"status": "unavailable",
                                        "reason": "signed_off_not_reported"}})
    partial = imp.fixed_without_you(_line_of(FIXTURE["line"], found=(20, 30), refixed=(None, None)),
                                    100, None)
    _match(partial, {"fixes_merged": 37,
                     "found_by_fleet_pct": {"value": 67, "numerator": 20, "denominator": 30},
                     "stuck_pct": {"status": "unavailable", "reason": "not_reported"}})
    none = (0, 0)
    _match(imp.fixed_without_you(_line_of(FIXTURE["line"], fixes_done=0, found=none, refixed=none,
                                          tokens=none, blocked=none), 100, None), {
        "fixes_merged": 0,
        "found_by_fleet_pct": {"status": "unavailable", "reason": "no_fixes_done"},
        "stuck_pct": {"status": "unavailable", "reason": "no_fixes_done"},
        "tokens_per_fix": {"status": "unavailable", "reason": "no_fixes_done"},
        "mean_seconds_blocked": {"status": "unavailable", "reason": "no_blocking_fixes"}})
    assert imp.fixed_without_you(None, 10, None) == imp.NEEDS_V2
    assert imp.fixed_without_you(None, 10, None, True) == {"status": "unavailable",
                                                          "reason": "no_line_rows"}


def _b(**o):
    return {**{k: 0 for k in imp.BUCKETS}, **o}


def test_delivery_buckets_and_the_v1_mean():
    total = _b(under_1h=4, **{"4h_to_24h": 6, "1d_to_3d": 8}, over_7d=2)
    d = {"coverage": COV, "total": total, "rows_left_out": 1,
         "weeks": [{"week_start": "2026-11-23", "buckets": None},
                   {"week_start": "2026-11-30", "buckets": total}]}
    v1 = {"coverage": COV, "items_done": 10, "created_to_done": (36000, 10),
          "weeks": [{"week_start": "2026-11-30", "items_done": 10}]}
    _match(imp.delivery_speed(d, v1), {
        "status": "available", "kind": "buckets", "items_done": 20,
        "median_bucket": {"status": "available", "value": "4h_to_24h"},
        "share_within_24h_pct": {"value": 50, "numerator": 10, "denominator": 20},
        "per_week": [{"week_start": "2026-11-23", "items_done": None},
                     {"week_start": "2026-11-30", "items_done": 20}],
        "rows_left_out": 1, "partial": True})
    _match(imp.delivery_speed({**d, "total": _b(over_7d=3, under_1h=2)}, None),
           {"median_bucket": {"value": "over_7d"}, "share_within_24h_pct": {"value": 40}})
    _match(imp.delivery_speed({**d, "total": _b()}, None), {
        "items_done": 0, "median_bucket": {"status": "unavailable", "reason": "no_items_done"}})
    out = imp.build_impact(**{**EMPTY, "v1_items": v1,
                              "deployments": [{"deployment_id": "d", "label": "box", "v1": True,
                                               "v2": False}]})
    _match(out["delivery"], {"kind": "mean", "is_mean": True, "needs": "work_summary_v2",
                             "mean_seconds_created_to_done": {"value": 3600}})
    for g in ("caught_before_merge", "rule_effect", "fixed_without_you", "human_attention"):
        assert out[g] == imp.NEEDS_V2
    assert imp.delivery_speed({**d, "total": None}, None) == {
        "status": "unavailable", "reason": "buckets_partially_reported"}


def test_attention_rates():
    week = {"waits_opened": 7, "signed_off_items": 48, "decisions": (7, 48), "waited": (3000, 5)}
    a = {"coverage": COV, **week, "weeks": [{"week_start": "2026-11-30", **week}]}
    _match(imp.human_attention(a), {
        "decisions_per_100_signed_off": {"value": 14.6, "numerator": 7, "denominator": 48},
        "mean_seconds_waited": {"value": 600, "numerator": 3000, "denominator": 5},
        "per_week": [{"week_start": "2026-11-30", "decisions_per_100_signed_off": {"value": 14.6}}]})
    blank = (None, None)
    assert imp.human_attention({**a, "waits_opened": None, "decisions": blank, "waited": blank}) == {
        "status": "unavailable", "reason": "not_reported"}
    assert imp.human_attention(None, True) == {"status": "unavailable", "reason": "no_rows_reported"}


# ---- the route ---------------------------------------------------------------------------------

@pytest.fixture()
def project(client, auth):
    return client.post("/api/projects", json={"name": f"Imp{uuid.uuid4().hex[:6]}"},
                       headers=auth).json()["id"]


#: The range the loader cases read. Both ends are Wednesdays, so neither is a week's start: the
#: weeks whose Monday is inside it are 2026-11-09 … 2026-12-07.
FROM, TO = date(2026, 11, 4), date(2026, 12, 9)
Q = f"from={FROM}&to={TO}"
#: Inside the range's dates, in the week of Monday 2026-11-02, which is before `from`: left out.
BEFORE = "2026-11-05"
#: After `to`, in the week of Monday 2026-12-07, which is inside the range: counted.
LATE = "2026-12-11"
#: The Monday after the last week: left out.
AFTER = "2026-12-14"


def _at(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc)


def _feed(monkeypatch, **rows):
    """Stand-ins for the box's row functions that honour `since`/`until` as the real ones do:
    a row dated `at` is returned when `at` is in [since, until), under the ISO week of `at`."""
    def fn(mine):
        def read(db, project_id, *, since=None, until=None):
            out = []
            for r in mine:
                at = _at(r["at"])
                if (since is None or at >= since) and (until is None or at < until):
                    year, week, _ = at.isocalendar()
                    out.append({**{k: v for k, v in r.items() if k != "at"},
                                "week": f"{year}-W{week:02d}"})
            return out
        return read
    for name in ("gate_rows", "line_rows", "attention_rows", "delivery_rows", "item_rows"):
        monkeypatch.setattr(ws, name, fn(rows.get(name, [])))


def test_the_route_sums_the_box_rows_to_the_fixture_result(client, auth, project, monkeypatch):
    """The fixture's rows as the box's row functions return them, through the loader and the
    route: the console's figures come back."""
    day = "2026-12-02"  # in the week of Monday 2026-11-30, the fixture's week
    gate_rows = [{"at": day, "source": g["gate_source"], "rule_id": g["rule_id"],
                  "level": g["rule_level"], "risk_class": g["risk_class"],
                  **{k: g[k] for k in ("refusals", "refusals_then_changed",
                                       "refusals_then_unchanged") if g[k] is not None}}
                 for g in GATES]
    line = {"at": day, **{k: v for k, v in FIXTURE["line"].items()}}
    attention = {"at": day, "waits_opened": 0, "waits_answered": 0, "wait_count": 0,
                 "signed_off_items": 200}
    _feed(monkeypatch, gate_rows=gate_rows, line_rows=[line], attention_rows=[attention])
    r = client.get(f"/api/harness/impact?project_id={project}&from=2026-11-01&to=2026-12-09",
                   headers=auth)
    assert r.status_code == 200, r.text
    out = r.json()
    _match(out["caught_before_merge"], {
        "status": "available", "coverage": COV, "refusals": 58, "catches": 41,
        "high_risk_catches": 9, "friction": 17,
        "catches_per_100_signed_off": {"value": 20.5, "numerator": 41, "denominator": 200}})
    _match(out["fixed_without_you"], {
        "fixes_merged": 37,
        "found_by_fleet_pct": {"value": 70, "numerator": 26, "denominator": 37},
        "stuck_pct": {"value": 92, "numerator": 34, "denominator": 37},
        "tokens_per_fix": {"value": 15000}, "mean_seconds_blocked": {"value": 1800}})
    _match(out["human_attention"], {"mean_seconds_waited": {"status": "unavailable",
                                                            "reason": "not_reported"}})
    assert out["coverage"]["has_v2"] is True and out["coverage"]["deployments_v1_only"] == []
    assert "agent" not in json.dumps(out["caught_before_merge"])


def test_a_project_with_no_gate_rows_says_why_and_never_zero(client, auth, project):
    """Nothing stored: every group is unavailable because no row was reported. The box computes
    every kind of row itself, so it never answers `needs_work_summary_v2`."""
    r = client.get(f"/api/harness/impact?project_id={project}", headers=auth)
    assert r.status_code == 200, r.text
    out = r.json()
    none = {"status": "unavailable", "reason": "no_rows_reported"}
    assert out["caught_before_merge"] == none
    assert out["rule_effect"] == none
    assert out["fixed_without_you"] == {"status": "unavailable", "reason": "no_line_rows"}
    assert out["delivery"] == none
    assert out["human_attention"] == none
    assert out["coverage"] == {"deployments_reporting_v2": 1, "deployments_v1_only": [],
                               "partial": False, "has_v2": True}
    assert "needs_work_summary_v2" not in r.text
    # No range named: the 12 weeks to today.
    rng = out["range"]
    assert date.fromisoformat(rng["to"]) - date.fromisoformat(rng["from"]) == timedelta(weeks=12)


# ---- the loader: the box's rows into the groups' inputs -----------------------------------------

def test_the_loader_takes_the_weeks_whose_monday_is_in_the_range(client, auth, project,
                                                                 monkeypatch):
    """A week counts when its Monday is in [from, to]: the week `from` falls in the middle of
    is out, the whole week holding `to` is in, and each week is named by its Monday and keeps
    its own rates."""
    huge = {"waits_opened": 500, "signed_off_items": 1000, "wait_seconds": 99999, "wait_count": 1}
    _feed(monkeypatch, attention_rows=[
        {"at": BEFORE, **huge},
        {"at": "2026-11-10", "waits_opened": 2, "signed_off_items": 40, "wait_seconds": 600,
         "wait_count": 2},
        # No wait answered this week: the row carries no `wait_seconds`.
        {"at": LATE, "waits_opened": 3, "signed_off_items": 10, "wait_count": 0},
        {"at": AFTER, **huge},
    ])
    r = client.get(f"/api/harness/impact?project_id={project}&{Q}", headers=auth)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["range"] == {"from": "2026-11-04", "to": "2026-12-09"}
    assert out["human_attention"] == {
        "status": "available", "coverage": {"deployments_reported": 1, "weeks_reported": 2},
        "decisions_per_100_signed_off": {"status": "available", "value": 10, "numerator": 5,
                                         "denominator": 50},
        "mean_seconds_waited": {"status": "available", "value": 300, "numerator": 600,
                                "denominator": 2},
        "per_week": [
            {"week_start": "2026-11-09",
             "decisions_per_100_signed_off": {"status": "available", "value": 5, "numerator": 2,
                                              "denominator": 40},
             "mean_seconds_waited": {"status": "available", "value": 300, "numerator": 600,
                                     "denominator": 2}},
            {"week_start": "2026-12-07",
             "decisions_per_100_signed_off": {"status": "available", "value": 30, "numerator": 3,
                                              "denominator": 10},
             "mean_seconds_waited": {"status": "unavailable", "reason": "not_reported"}},
        ]}


def test_the_loader_leaves_an_incomplete_bucket_row_out_and_says_so(client, auth, project,
                                                                    monkeypatch):
    """A delivery row missing a bucket is in no total. It is counted as left out, and its week
    has no item count, never the sum of the buckets it did carry."""
    full = {k: 0 for k in imp.BUCKETS}
    short = {k: v for k, v in {**full, "under_1h": 9}.items() if k != "over_7d"}
    _feed(monkeypatch, delivery_rows=[
        {"at": "2026-11-10", **full, "under_1h": 4, "4h_to_24h": 6},
        {"at": "2026-12-01", **short},
    ])
    out = client.get(f"/api/harness/impact?project_id={project}&{Q}", headers=auth).json()
    assert out["delivery"] == {
        "status": "available", "kind": "buckets",
        "coverage": {"deployments_reported": 1, "weeks_reported": 2},
        "items_done": 10, "buckets": {**full, "under_1h": 4, "4h_to_24h": 6},
        "median_bucket": {"status": "available", "value": "4h_to_24h"},
        "share_within_24h_pct": {"status": "available", "value": 100, "numerator": 10,
                                 "denominator": 10},
        "per_week": [{"week_start": "2026-11-09", "items_done": 10},
                     {"week_start": "2026-11-30", "items_done": None}],
        "rows_left_out": 1, "partial": True}


def _rule(day, rule_id, level, risk="standard", **counts):
    return {"at": day, "source": "rule", "rule_id": rule_id, "level": level, "risk_class": risk,
            **counts}


def test_the_loader_builds_rule_effect_from_the_26_weeks_and_the_rule_rows_only(
        client, auth, project, monkeypatch):
    """Rule effect reads the 26 weeks to `to`, whatever `from` is, and only rule rows. A row
    with sign-offs and no fix count makes its side partly reported; a row with no sign-off
    count is not 0 sign-offs."""
    _feed(monkeypatch, gate_rows=[
        # r.old observed before `from` and inside the 26 weeks; the row older than that is out.
        _rule("2026-06-12", "r.old", "observe", would_refuse=900, signed_off_items=1000,
              fixes_after_signoff=1000),
        _rule("2026-08-12", "r.old", "observe", would_refuse=7, signed_off_items=30,
              fixes_after_signoff=6),
        _rule("2026-12-02", "r.old", "enforce", refusals=2, refusals_then_changed=2,
              refusals_then_unchanged=0, signed_off_items=30, fixes_after_signoff=3),
        # r.partial: one observing week has sign-offs and no fix count.
        _rule("2026-11-10", "r.partial", "observe", "high", would_refuse=3, signed_off_items=25,
              fixes_after_signoff=5),
        _rule("2026-11-17", "r.partial", "observe", "high", would_refuse=0, signed_off_items=5),
        _rule("2026-12-01", "r.partial", "enforce", "high", refusals=4, refusals_then_changed=3,
              refusals_then_unchanged=1, signed_off_items=25, fixes_after_signoff=2),
        # r.unplaced: its enforcing week holds a sign-off that could not be placed, so the row
        # has no sign-off counts at all.
        _rule("2026-11-10", "r.unplaced", "observe", would_refuse=0, signed_off_items=25,
              fixes_after_signoff=1),
        _rule("2026-11-24", "r.unplaced", "enforce", refusals=1),
        # The review gate is not a rule.
        {"at": "2026-11-10", "source": "review", "rule_id": "", "level": "enforce",
         "risk_class": "standard", "refusals": 6, "refusals_then_changed": 4,
         "refusals_then_unchanged": 2},
    ])
    r = client.get(f"/api/harness/impact?project_id={project}&{Q}", headers=auth)
    assert r.status_code == 200, r.text
    out = r.json()
    effect = out["rule_effect"]
    assert effect["window"] == {"from": "2026-06-11", "to": "2026-12-09"}
    assert effect["rules"] == [
        {"rule_id": "r.old", "status": "available",
         "observing": {"signed_off_items": 30, "fixes_after_signoff": 6,
                       "fixes_per_100_items": 20},
         "enforcing": {"signed_off_items": 30, "fixes_after_signoff": 3,
                       "fixes_per_100_items": 10}},
        {"rule_id": "r.partial", "status": "unavailable", "reason": "fixes_partially_reported",
         "observing": {"signed_off_items": 30, "fixes_after_signoff": 5},
         "enforcing": {"signed_off_items": 25, "fixes_after_signoff": 2}},
        {"rule_id": "r.unplaced", "status": "unavailable", "reason": "signed_off_not_reported",
         "observing": {"signed_off_items": 25, "fixes_after_signoff": 1},
         "enforcing": {"signed_off_items": None, "fixes_after_signoff": None}},
    ]
    # Caught before merge is the range's rows only: r.old's observing weeks are before `from`,
    # so its would-refuse count is unreported here, not 7 and not 0.
    cbm = out["caught_before_merge"]
    _match(cbm, {"status": "available", "refusals": 13, "catches": 9, "friction": 3,
                 "high_risk_catches": 3,
                 "catches_per_100_signed_off": {"status": "unavailable",
                                                "reason": "signed_off_not_reported"},
                 "rule_gates": {"refusals": 7, "catches": 5, "friction": 1},
                 "review": {"refusals": 6, "catches": 4, "friction": 2}})
    assert cbm["coverage"] == {"deployments_reported": 1, "weeks_reported": 4}
    per_rule = {x["rule_id"]: x for x in cbm["per_rule"]}
    assert sorted(per_rule) == ["r.old", "r.partial", "r.unplaced"]
    _match(per_rule["r.old"], {"level": "enforce", "catches": 2, "would_refuse": None})
    _match(per_rule["r.partial"], {"level": "enforce", "risk_class": "high", "catches": 3,
                                   "would_refuse": 3})
    _match(per_rule["r.unplaced"], {"level": "enforce", "refusals": 1, "catches": None,
                                    "friction": None, "would_refuse": 0})


# ---- the loader over stored items: the real row functions ---------------------------------------

@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _fix(db, n: int, *, created: datetime, done: datetime, tokens: tuple | None = None) -> None:
    from app.models import AttemptTelemetry, Item

    db.add(Item(id=f"it-imp-{n}", project_id="imp", number=n, title="a fix", kind="fix",
                status="done", created_at=created))
    db.flush()
    db.get(Item, f"it-imp-{n}").done_at = done
    if tokens:
        db.add(AttemptTelemetry(
            id=f"at-imp-{n}", project_id="imp", item_id=f"it-imp-{n}", outcome="signed_off",
            derived_at=done, tokens_in=tokens[0], tokens_out=tokens[1], tier_requested="cheap",
            tier_source="decider", vendor="anthropic", model="haiku"))
    db.commit()


def test_stored_fixes_come_back_by_week_and_a_ratio_keeps_to_the_weeks_that_reported_both(db):
    """Stored items through `work_summary`'s own row functions. Three fixes are done in the
    range, in two weeks; only the first week's fix reported tokens, so tokens per fix is that
    week's tokens over that week's one fix, never over all three."""
    from app.models import Project

    db.add(Project(id="imp", name="Impact", tag="IMP"))
    db.commit()
    hour = timedelta(hours=1)
    # The week before the range's first Monday, tokens and all: left out.
    _fix(db, 1, created=_at(BEFORE), done=_at(BEFORE) + hour / 2, tokens=(100000, 0))
    _fix(db, 2, created=_at("2026-11-10"), done=_at("2026-11-10") + 2 * hour,
         tokens=(6000, 2000))
    # Done after `to`, in the week holding it; no attempt on either reported tokens.
    _fix(db, 3, created=_at("2026-12-08"), done=_at(LATE))
    _fix(db, 4, created=_at(LATE), done=_at(LATE) + hour / 2)
    _fix(db, 5, created=_at(AFTER), done=_at(AFTER) + hour)

    out = imp.impact(db, "imp", start=FROM, end=TO)

    line = out["fixed_without_you"]
    _match(line, {
        "status": "available", "coverage": {"deployments_reported": 1, "weeks_reported": 2},
        "fixes_merged": 3, "fixes_found_by_fleet": 0, "fixes_refixed": 0,
        "blocking_fixes_closed": 0,
        "tokens_per_fix": {"status": "available", "value": 8000, "numerator": 8000,
                           "denominator": 1},
        "found_by_fleet_pct": {"status": "available", "value": 0, "numerator": 0,
                               "denominator": 3},
        "stuck_pct": {"status": "available", "value": 100, "numerator": 3, "denominator": 3},
        # No blocking fix: the rows carry no blocked time, so there is no pair to divide.
        "mean_seconds_blocked": {"status": "unavailable", "reason": "not_reported"},
        "share_of_signed_off_pct": {"status": "unavailable", "reason": "signed_off_not_reported"},
    })
    assert out["delivery"] == {
        "status": "available", "kind": "buckets",
        "coverage": {"deployments_reported": 1, "weeks_reported": 2},
        "items_done": 3,
        "buckets": {"under_1h": 1, "1h_to_4h": 1, "4h_to_24h": 0, "1d_to_3d": 0, "3d_to_7d": 1,
                    "over_7d": 0},
        "median_bucket": {"status": "available", "value": "1h_to_4h"},
        "share_within_24h_pct": {"status": "available", "value": 67, "numerator": 2,
                                 "denominator": 3},
        "per_week": [{"week_start": "2026-11-09", "items_done": 1},
                     {"week_start": "2026-12-07", "items_done": 2}],
        "rows_left_out": 0, "partial": False}
    # Nothing refused, signed off or asked: those groups have no rows, which is not 0.
    none = {"status": "unavailable", "reason": "no_rows_reported"}
    assert out["caught_before_merge"] == none
    assert out["rule_effect"] == none
    assert out["human_attention"] == none


def test_the_route_refuses_a_caller_without_read_access(client, auth, project):
    r = client.post("/api/auth/register", json={
        "accept_license": True, "name": "Eve", "email": "eve-impact@example.com",
        "handle": "eveimpact", "password": "pw-eve-12345"})
    assert r.status_code == 201, r.text
    eve = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.get(f"/api/harness/impact?project_id={project}", headers=eve).status_code == 404
    assert client.get(f"/api/harness/impact?project_id={project}").status_code == 401
    assert client.get(f"/api/harness/impact?project_id={project}&from=2026-12-09&to=2026-12-01",
                      headers=auth).status_code == 422


# ---- one gate read per page load (GRPH-2490) ------------------------------------------------

def _two_read_reference(start: date, end: date) -> dict:
    """What `impact()` answered when it read the gate rows twice: once over the range and once
    over the rule-effect window. Every other row function is fed nothing here."""
    window = imp.rule_effect_window(end)
    gates = imp._rows(ws.gate_rows, None, "p", start, end)
    win = imp._rows(ws.gate_rows, None, "p", date.fromisoformat(window["from"]), end)
    return imp.build_impact(
        gates=imp._gate_aggs(gates), gates_coverage=imp._coverage(gates) if gates else None,
        rule_window=imp._rule_window_aggs(win), window=window, line=imp.line_agg([]),
        attention=imp.attention_agg([]), delivery=imp.delivery_agg([]),
        v1_items=imp.v1_items_agg([]),
        deployments=[{"deployment_id": "this_box", "label": "this box", "v1": False,
                      "v2": True}],
        person_time=None, has_v2=True)


@pytest.mark.parametrize("days", [7, 90, 365])
def test_one_read_reads_the_gate_rows_once_and_answers_as_two_reads_did(monkeypatch, days):
    """The range and the 26-week rule-effect window share their last day, so one gate read over
    both spans serves both. It is one call however long the range, and the caught-before-merge
    and rule-effect figures are the ones the two separate reads gave."""
    gate_rows = []
    day = date(2025, 11, 5)
    n = 0
    while day <= date(2026, 12, 13):
        level = "observe" if n % 3 else "enforce"
        counts = ({"would_refuse": n % 5} if level == "observe" else
                  {"refusals": 3, "refusals_then_changed": 2, "refusals_then_unchanged": 1})
        gate_rows.append(_rule(day.isoformat(), f"r.{n % 4}", level,
                               "high" if n % 2 else "standard", signed_off_items=10 + n % 7,
                               fixes_after_signoff=n % 3, **counts))
        gate_rows.append({"at": day.isoformat(), "source": "review", "rule_id": "",
                          "level": "enforce", "risk_class": "standard", "refusals": 2,
                          "refusals_then_changed": 1, "refusals_then_unchanged": 1})
        day += timedelta(days=5)
        n += 1
    _feed(monkeypatch, gate_rows=gate_rows)
    end = date(2026, 12, 9)
    start = end - timedelta(days=days - 1)
    expected = _two_read_reference(start, end)

    real, calls = ws.gate_rows, []

    def spy(db, project_id, *, since=None, until=None):
        calls.append((since, until))
        return real(db, project_id, since=since, until=until)

    monkeypatch.setattr(ws, "gate_rows", spy)
    out = imp.impact(None, "p", start=start, end=end)
    assert len(calls) == 1, calls
    assert out["caught_before_merge"]["status"] == "available"
    assert out["rule_effect"]["status"] == "available"
    assert out["caught_before_merge"] == expected["caught_before_merge"]
    assert out["rule_effect"] == expected["rule_effect"]
