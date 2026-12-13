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
from datetime import date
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


def test_the_route_sums_the_box_rows_to_the_fixture_result(client, auth, project, monkeypatch):
    """The fixture's rows as the box's row functions return them, through the loader and the
    route: the console's figures come back."""
    week = "2026-W49"  # Monday 2026-11-30, the fixture's week
    gate_rows = [{"week": week, "source": g["gate_source"], "rule_id": g["rule_id"],
                  "level": g["rule_level"], "risk_class": g["risk_class"],
                  **{k: g[k] for k in ("refusals", "refusals_then_changed",
                                       "refusals_then_unchanged") if g[k] is not None}}
                 for g in GATES]
    line = {"week": week, **{k: v for k, v in FIXTURE["line"].items()}}
    attention = {"week": week, "waits_opened": 0, "waits_answered": 0, "wait_count": 0,
                 "signed_off_items": 200}
    monkeypatch.setattr(ws, "gate_rows", lambda *a, **k: [dict(r) for r in gate_rows])
    monkeypatch.setattr(ws, "line_rows", lambda *a, **k: [dict(line)])
    monkeypatch.setattr(ws, "attention_rows", lambda *a, **k: [dict(attention)])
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
    r = client.get(f"/api/harness/impact?project_id={project}", headers=auth)
    assert r.status_code == 200, r.text
    out = r.json()
    cbm = out["caught_before_merge"]
    assert cbm["status"] == "unavailable" and cbm["reason"] in (
        "needs_work_summary_v2", "no_rows_reported")
    assert "catches" not in cbm
    for g in ("rule_effect", "fixed_without_you", "delivery", "human_attention"):
        assert out[g]["status"] == "unavailable" and out[g]["reason"]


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
