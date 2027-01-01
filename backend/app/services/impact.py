"""The Impact read on the box (GRPH-P126 "Behaviour", GRPH-2463).

For one project and a date range, the console's five impact groups: caught before merge, rule
effect against observe mode, fixed without you, delivery speed and human attention. The rows
are the ones the box already pushes in the weekly work summary (`work_summary.py`), computed
afresh at read time; the rules are graphban-control's `server/src/impact.ts`, ported here so
the box and the console agree on the same data. `tests/fixtures/impact-fixture.json` is the
console's own fixture and `tests/test_impact.py` holds this port to it.

Invariants (the console's, kept word for word in behaviour):
 - A value nobody reported is `unavailable` with a reason, never 0.
 - A ratio is taken over the rows that reported both of its numbers and carries those two
   numbers. It is never one sum over a wider set of rows than the other.
 - A share larger than its whole is refused as `inconsistent_counts`, never clamped to 100.
 - There is no per-person or per-agent value, and no dollar, token or time figure on a catch.

Estimated person time is the console's (it rests on the org's hours-per-item assumption), so
the line's `person_time` is always unavailable here; the box shows measured figures only.

The range covers the ISO weeks whose Monday falls inside [`from`, `to`], as the console's
`week_start BETWEEN from AND to` does. Nothing is cached.
"""
# area: core
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable

from sqlalchemy.orm import Session

from app.services import work_summary as ws

RULE_EFFECT_FLOOR = 20
RULE_EFFECT_WEEKS = 26
V1_ONLY_NOTE = "sends the first summary only"

#: The box sends no row of any v2 kind for this scope.
NEEDS_V2 = {"status": "unavailable", "reason": "needs_work_summary_v2", "needs": "work_summary_v2"}
#: There are v2 rows, and none of this group's kind.
NO_ROWS = {"status": "unavailable", "reason": "no_rows_reported"}
#: The group's rows exist and none carries the count the group is about.
NOT_REPORTED = {"status": "unavailable", "reason": "not_reported"}

BUCKETS = ("under_1h", "1h_to_4h", "4h_to_24h", "1d_to_3d", "3d_to_7d", "over_7d")
_WITHIN_24H = ("under_1h", "1h_to_4h", "4h_to_24h")


def _absent(has_v2: bool) -> dict:
    return dict(NO_ROWS) if has_v2 else dict(NEEDS_V2)


def _round(x: float) -> int:
    """JavaScript's `Math.round`: half rounds up, not to even."""
    return math.floor(x + 0.5)


def _sum(xs) -> int | None:
    """The sum of the reported values; None when none was reported. Never 0 for nothing."""
    seen = [x for x in xs if x is not None]
    return sum(seen) if seen else None


def pct(num: float, den: float) -> int:
    return _round(num / den * 100)


def per100(num: float, den: float) -> float | int:
    """One decimal place. A whole value is an int, so it serialises as the console's does
    (`20`, not `20.0`)."""
    v = _round(num / den * 1000) / 10
    return int(v) if v.is_integer() else v


def mean(num: float, den: float) -> int:
    return _round(num / den)


def ratio(pair: tuple, calc: Callable, zero: str, *, share: bool = False,
          missing: str = "not_reported") -> dict:
    """`calc` over a (numerator, denominator) pair, or the reason there is none."""
    num, den = pair
    if num is None or den is None:
        return {"status": "unavailable", "reason": missing}
    if den == 0:
        return {"status": "unavailable", "reason": zero}
    if share and num > den:
        return {"status": "unavailable", "reason": "inconsistent_counts"}
    return {"status": "available", "value": calc(num, den), "numerator": num, "denominator": den}


# ---- caught before merge ---------------------------------------------------------------------

def _changed(rows: list[dict]) -> int | None:
    return _sum(r.get("refusals_then_changed") for r in rows)


def catch_counts(rows: list[dict]) -> dict:
    """Catches are refusals that changed the work; friction, refusals after which the same work
    passed. A catch on a row with no risk class is unclassified and left out of the high-risk
    count, which is then partial; with no classified catch at all that count is None."""
    classified = _changed([r for r in rows if r.get("risk_class") is not None])
    unclassified = _changed([r for r in rows if r.get("risk_class") is None]) or 0
    high = _changed([r for r in rows if r.get("risk_class") == "high"])
    return {
        "refusals": _sum(r.get("refusals") for r in rows),
        "catches": _changed(rows),
        "friction": _sum(r.get("refusals_then_unchanged") for r in rows),
        "high_risk_catches": None if classified is None else (high if high is not None else 0),
        "unclassified_catches": unclassified,
        "high_risk_partial": unclassified > 0,
    }


def catch_totals(rows: list[dict], signed_off: int | None) -> dict:
    c = catch_counts(rows)
    c["catches_per_100_signed_off"] = ratio(
        (c["catches"], signed_off), per100, "no_signed_off_items",
        missing="not_reported" if c["catches"] is None else "signed_off_not_reported")
    return c


_LEVEL_ORDER = {"enforce": 0, "observe": 1}


def _risk_order(r: str | None) -> int:
    return 0 if r == "high" else 1 if r == "standard" else 2


def _desc_key(v: int | None) -> int:
    return -(v if v is not None else -1)


def rule_rows(gates: list[dict]) -> list[dict]:
    rules = [g for g in gates if g["gate_source"] == "rule"]
    ids = list(dict.fromkeys(g["rule_id"] for g in rules))
    out = []
    for rule_id in ids:
        rows = [g for g in rules if g["rule_id"] == rule_id]
        # The newest row: latest week, then enforce before observe, then high before standard.
        newest = sorted(rows, key=lambda g: (_LEVEL_ORDER[g["rule_level"]],
                                             _risk_order(g.get("risk_class"))))
        newest = sorted(newest, key=lambda g: g["last_week"], reverse=True)[0]
        out.append({"rule_id": rule_id, "level": newest["rule_level"],
                    "risk_class": newest.get("risk_class"), **catch_counts(rows),
                    "would_refuse": _sum(r.get("would_refuse") for r in rows)})
    out.sort(key=lambda r: r["rule_id"])
    out.sort(key=lambda r: (_desc_key(r["high_risk_catches"]), _desc_key(r["catches"])))
    return out


def caught_before_merge(gates: list[dict], coverage: dict | None, signed_off: int | None,
                        has_v2: bool | None = None) -> dict:
    """`signed_off` is the signed-off items the attention rows report for the same scope."""
    if has_v2 is None:
        has_v2 = len(gates) > 0
    if not gates or not coverage:
        return _absent(has_v2)
    total = catch_totals(gates, signed_off)
    if total["catches"] is None:
        return dict(NOT_REPORTED)

    def part(rows: list[dict]) -> dict:
        return dict(NO_ROWS) if not rows else {"status": "available", **catch_totals(rows, signed_off)}

    return {
        "status": "available", "coverage": coverage, **total,
        "rule_gates": part([g for g in gates if g["gate_source"] == "rule"]),
        "review": part([g for g in gates if g["gate_source"] == "review"]),
        "per_rule": rule_rows(gates),
    }


# ---- rule effect -----------------------------------------------------------------------------

def rule_effect(window: list[dict]) -> list[dict]:
    """Per rule: fixes after sign-off per 100 items, observing against enforcing. A rate of 0 is
    only ever a measured 0."""
    out = []
    for rule_id in sorted({w["rule_id"] for w in window}):
        def side(level: str):
            rows = [w for w in window if w["rule_id"] == rule_id and w["rule_level"] == level
                    and w["rows"] > 0]
            if not rows:
                return None
            return {"signed_off_items": _sum(r["signed_off_items"] for r in rows),
                    "fixes_after_signoff": _sum(r["fixes_after_signoff"] for r in rows),
                    "gaps": sum(r["rows_without_fixes"] for r in rows)}

        def count(s: dict) -> dict:
            return {"signed_off_items": s["signed_off_items"],
                    "fixes_after_signoff": s["fixes_after_signoff"]}

        o, e = side("observe"), side("enforce")
        if o is None:
            out.append({"rule_id": rule_id, "status": "no_comparison_period", "observing": None,
                        "enforcing": count(e) if e else None})
            continue
        if e is None:
            out.append({"rule_id": rule_id, "status": "not_enough_data", "floor": RULE_EFFECT_FLOOR,
                        "observing": count(o), "enforcing": None})
            continue
        both = {"observing": count(o), "enforcing": count(e)}
        if o["signed_off_items"] is None or e["signed_off_items"] is None:
            out.append({"rule_id": rule_id, "status": "unavailable",
                        "reason": "signed_off_not_reported", **both})
        elif o["signed_off_items"] < RULE_EFFECT_FLOOR or e["signed_off_items"] < RULE_EFFECT_FLOOR:
            out.append({"rule_id": rule_id, "status": "not_enough_data",
                        "floor": RULE_EFFECT_FLOOR, **both})
        elif o["fixes_after_signoff"] is None or e["fixes_after_signoff"] is None:
            out.append({"rule_id": rule_id, "status": "unavailable",
                        "reason": "fixes_not_reported", **both})
        elif o["gaps"] > 0 or e["gaps"] > 0:
            out.append({"rule_id": rule_id, "status": "unavailable",
                        "reason": "fixes_partially_reported", **both})
        else:
            def rate(s: dict) -> dict:
                return {"signed_off_items": s["signed_off_items"],
                        "fixes_after_signoff": s["fixes_after_signoff"],
                        "fixes_per_100_items": per100(s["fixes_after_signoff"], s["signed_off_items"])}
            out.append({"rule_id": rule_id, "status": "available",
                        "observing": rate(o), "enforcing": rate(e)})
    return out


# ---- fixed without you -----------------------------------------------------------------------

def _line_person_time(done: int, person_time: dict | None) -> dict:
    if not person_time:
        return {"status": "unavailable", "reason": "person_time_not_available"}
    if person_time.get("status") != "available":
        return {"status": "unavailable", "reason": person_time.get("reason")}
    hours_by_kind = person_time.get("hours_by_kind") or {}
    hours_per_fix = hours_by_kind.get("fix")
    if hours_per_fix is None:
        hours_per_fix = person_time["hours_per_item"]
    line_hours = done * hours_per_fix
    if line_hours > person_time["hours"]:
        return {"status": "unavailable", "reason": "fixes_exceed_signed_off"}
    return {"status": "available", "part_of_total": True, "basis": person_time["basis"],
            "fixes": done, "hours_per_fix": hours_per_fix, "line_hours": line_hours,
            "total_hours": person_time["hours"],
            "share_pct": ratio((line_hours, person_time["hours"]), pct, "no_person_time",
                               share=True)}


def fixed_without_you(line: dict | None, signed_off: int | None, person_time: dict | None = None,
                      has_v2: bool | None = None) -> dict:
    """`line` is the line rows summed: counts, and each pair summed over the rows that
    reported both of its numbers (`found`, `refixed`, `blocked`, `tokens`)."""
    if has_v2 is None:
        has_v2 = line is not None
    if line is None:
        return {"status": "unavailable", "reason": "no_line_rows"} if has_v2 else dict(NEEDS_V2)
    done = line["fixes_done"]
    if done is None:
        return dict(NOT_REPORTED)
    stuck = ratio(line["refixed"], lambda refixed, den: pct(den - refixed, den), "no_fixes_done",
                  share=True)
    if stuck["status"] == "available":
        stuck = {**stuck, "numerator": stuck["denominator"] - stuck["numerator"]}
    return {
        "status": "available", "coverage": line["coverage"],
        "fixes_merged": done,
        "fixes_found_by_fleet": line["fixes_found_by_agent"],
        "fixes_refixed": line["fixes_refixed"],
        "blocking_fixes_closed": line["blocking_fixes_done"],
        "found_by_fleet_pct": ratio(line["found"], pct, "no_fixes_done", share=True),
        "stuck_pct": stuck,
        "mean_seconds_blocked": ratio(line["blocked"], mean, "no_blocking_fixes"),
        "tokens_per_fix": ratio(line["tokens"], mean, "no_fixes_done"),
        "share_of_signed_off_pct": ratio((done, signed_off), pct, "no_signed_off_items",
                                         share=True, missing="signed_off_not_reported"),
        "person_time": _line_person_time(done, person_time),
    }


# ---- delivery speed --------------------------------------------------------------------------

def _bucket_total(b: dict) -> int:
    return sum(b[k] for k in BUCKETS)


def delivery_speed(delivery: dict | None, v1: dict | None, has_v2: bool | None = None) -> dict:
    if has_v2 is None:
        has_v2 = delivery is not None
    if delivery and delivery.get("total"):
        b = delivery["total"]
        total = _bucket_total(b)
        median, cum = None, 0
        for k in BUCKETS:
            cum += b[k]
            if total > 0 and cum * 2 >= total:
                median = k
                break
        return {
            "status": "available", "kind": "buckets", "coverage": delivery["coverage"],
            "items_done": total, "buckets": b,
            "median_bucket": ({"status": "available", "value": median} if median
                              else {"status": "unavailable", "reason": "no_items_done"}),
            "share_within_24h_pct": ratio((sum(b[k] for k in _WITHIN_24H), total), pct,
                                          "no_items_done", share=True),
            "per_week": [{"week_start": w["week_start"],
                          "items_done": _bucket_total(w["buckets"]) if w["buckets"] else None}
                         for w in delivery["weeks"]],
            "rows_left_out": delivery["rows_left_out"],
            "partial": delivery["rows_left_out"] > 0,
        }
    # No bucket row: the mean of created-to-done, flagged as a mean. It is not a median.
    m = ratio(v1["created_to_done"], mean, "no_items_done") if v1 else None
    if v1 and m and m["status"] == "available":
        return {"status": "available", "kind": "mean", "is_mean": True, "needs": "work_summary_v2",
                "coverage": v1["coverage"], "items_done": v1["items_done"],
                "mean_seconds_created_to_done": m, "per_week": v1["weeks"]}
    if delivery:
        return {"status": "unavailable", "reason": "buckets_partially_reported"}
    return _absent(has_v2)


# ---- human attention -------------------------------------------------------------------------

def _attention_rates(a: dict) -> dict:
    return {"decisions_per_100_signed_off": ratio(a["decisions"], per100, "no_signed_off_items"),
            "mean_seconds_waited": ratio(a["waited"], mean, "no_waits")}


def human_attention(a: dict | None, has_v2: bool | None = None) -> dict:
    if has_v2 is None:
        has_v2 = a is not None
    if a is None:
        return _absent(has_v2)
    if a["waits_opened"] is None and a["waited"][0] is None:
        return dict(NOT_REPORTED)
    return {"status": "available", "coverage": a["coverage"], **_attention_rates(a),
            "per_week": [{"week_start": w["week_start"], **_attention_rates(w)}
                         for w in a["weeks"]]}


# ---- the whole read model --------------------------------------------------------------------

def build_impact(*, gates: list[dict], gates_coverage: dict | None, rule_window: list[dict],
                 window: dict, line: dict | None, attention: dict | None, delivery: dict | None,
                 v1_items: dict | None, deployments: list[dict] | None = None,
                 person_time: dict | None = None, has_v2: bool | None = None) -> dict:
    """`has_v2` None reads it from the rows, as the console does for a scope that may hold
    boxes sending only the first summary. The box passes True: see `impact`."""
    deployments = deployments or []
    v1_only = [d for d in deployments if d["v1"] and not d["v2"]]
    if has_v2 is None:
        has_v2 = bool(gates or rule_window or line is not None or attention is not None
                      or delivery is not None)
    signed_off = attention.get("signed_off_items") if attention else None
    return {
        "coverage": {
            "deployments_reporting_v2": sum(1 for d in deployments if d["v2"]),
            "deployments_v1_only": [{"deployment_id": d["deployment_id"], "label": d["label"],
                                     "note": V1_ONLY_NOTE} for d in v1_only],
            "partial": bool(v1_only),
            "has_v2": has_v2,
        },
        "caught_before_merge": caught_before_merge(gates, gates_coverage, signed_off, has_v2),
        "rule_effect": ({"status": "available", "floor": RULE_EFFECT_FLOOR,
                         "weeks": RULE_EFFECT_WEEKS, "window": window,
                         "rules": rule_effect(rule_window)}
                        if rule_window else _absent(has_v2)),
        "fixed_without_you": fixed_without_you(line, signed_off, person_time, has_v2),
        "delivery": delivery_speed(delivery, v1_items, has_v2),
        "human_attention": human_attention(attention, has_v2),
    }


def rule_effect_window(to: date) -> dict:
    """The 26 weeks whose start is on or before `to`, whatever the range's start."""
    start = to - timedelta(days=RULE_EFFECT_WEEKS * 7 - 1)
    return {"from": start.isoformat(), "to": to.isoformat()}


# ---- loading from the box's rows -------------------------------------------------------------

def _monday(week: str) -> str:
    """`2026-W48` -> `2026-11-23`: the console names a week by its start date."""
    year, w = week.split("-W")
    return date.fromisocalendar(int(year), int(w), 1).isoformat()


def _span(start: date, end: date) -> tuple[datetime, datetime]:
    """[since, until) covering exactly the ISO weeks whose Monday is in [start, end]."""
    first = start + timedelta(days=(7 - start.weekday()) % 7)
    last = end - timedelta(days=end.weekday())
    since = datetime.combine(first, time(), tzinfo=timezone.utc)
    until = datetime.combine(last + timedelta(days=7), time(), tzinfo=timezone.utc)
    return since, max(since, until)


def _rows(fn, db: Session, project_id: str, start: date, end: date) -> list[dict]:
    since, until = _span(start, end)
    if since >= until:
        return []
    return [{**r, "week_start": _monday(r["week"])} for r in fn(db, project_id, since=since,
                                                                 until=until)]


def _within(rows: list[dict], start: date, end: date) -> list[dict]:
    """The rows `_rows` would have read over [`start`, `end`]: those of the weeks in its span."""
    since, until = _span(start, end)
    lo, hi = since.date().isoformat(), until.date().isoformat()
    return [r for r in rows if lo <= r["week_start"] < hi]


def _coverage(rows: list[dict]) -> dict:
    return {"deployments_reported": 1 if rows else 0,
            "weeks_reported": len({r["week_start"] for r in rows})}


def _pair(rows: list[dict], num: Callable, den: Callable) -> tuple:
    """Each side summed over the rows where the other side is reported too."""
    both = [r for r in rows if num(r) is not None and den(r) is not None]
    return (_sum(num(r) for r in both), _sum(den(r) for r in both))


def _by_week(rows: list[dict]) -> list[tuple[str, list[dict]]]:
    weeks: dict[str, list[dict]] = {}
    for r in rows:
        weeks.setdefault(r["week_start"], []).append(r)
    return sorted(weeks.items())


def _gate_aggs(rows: list[dict]) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["source"], r["rule_id"], r["level"], r.get("risk_class")), []).append(r)
    out = []
    for (source, rule_id, level, risk), rs in groups.items():
        out.append({"gate_source": source, "rule_id": rule_id, "rule_level": level,
                    "risk_class": risk, "last_week": max(r["week_start"] for r in rs),
                    **{k: _sum(r.get(k) for r in rs) for k in (
                        "refusals", "refusals_then_changed", "refusals_then_unchanged",
                        "would_refuse")}})
    return out


def _rule_window_aggs(rows: list[dict]) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        if r["source"] == "rule":
            groups.setdefault((r["rule_id"], r["level"]), []).append(r)
    out = []
    for (rule_id, level), rs in groups.items():
        reported = [r for r in rs if r.get("signed_off_items") is not None]
        out.append({"rule_id": rule_id, "rule_level": level, "rows": len(rs),
                    "signed_off_items": _sum(r.get("signed_off_items") for r in rs),
                    "fixes_after_signoff": _sum(r.get("fixes_after_signoff") for r in reported),
                    "rows_without_fixes": sum(1 for r in reported
                                              if r.get("fixes_after_signoff") is None)})
    return out


def _line_tokens(r: dict) -> int | None:
    tin, tout = r.get("line_tokens_in"), r.get("line_tokens_out")
    if tin is None and tout is None:
        return None
    return (tin or 0) + (tout or 0)


def line_agg(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    g = lambda k: (lambda r: r.get(k))  # noqa: E731
    return {
        "coverage": _coverage(rows),
        **{k: _sum(r.get(k) for r in rows) for k in (
            "fixes_done", "fixes_found_by_agent", "fixes_refixed", "blocking_fixes_done")},
        "found": _pair(rows, g("fixes_found_by_agent"), g("fixes_done")),
        "refixed": _pair(rows, g("fixes_refixed"), g("fixes_done")),
        "blocked": _pair(rows, g("blocked_seconds"), g("blocked_count")),
        "tokens": _pair(rows, _line_tokens, g("fixes_done")),
    }


def _attention_counts(rows: list[dict]) -> dict:
    g = lambda k: (lambda r: r.get(k))  # noqa: E731
    return {"waits_opened": _sum(r.get("waits_opened") for r in rows),
            "signed_off_items": _sum(r.get("signed_off_items") for r in rows),
            "decisions": _pair(rows, g("waits_opened"), g("signed_off_items")),
            "waited": _pair(rows, g("wait_seconds"), g("wait_count"))}


def attention_agg(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    return {"coverage": _coverage(rows), **_attention_counts(rows),
            "weeks": [{"week_start": w, **_attention_counts(rs)} for w, rs in _by_week(rows)]}


def _complete(r: dict) -> bool:
    return all(r.get(k) is not None for k in BUCKETS)


def _buckets(rows: list[dict]) -> dict | None:
    full = [r for r in rows if _complete(r)]
    return {k: sum(r[k] for r in full) for k in BUCKETS} if full else None


def delivery_agg(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    return {"coverage": _coverage(rows), "total": _buckets(rows),
            "rows_left_out": sum(1 for r in rows if not _complete(r)),
            "weeks": [{"week_start": w, "buckets": _buckets(rs)} for w, rs in _by_week(rows)]}


def v1_items_agg(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    return {"coverage": _coverage(rows),
            "items_done": _sum(r.get("items_done") for r in rows),
            "created_to_done": _pair(rows, lambda r: r.get("created_to_done_seconds"),
                                     lambda r: r.get("created_to_done_count")),
            "weeks": [{"week_start": w, "items_done": _sum(r.get("items_done") for r in rs)}
                      for w, rs in _by_week(rows)]}


def impact(db: Session, project_id: str, *, start: date, end: date) -> dict:
    """The five groups for one project over the weeks whose Monday is in [`start`, `end`].

    Live: every row is computed from the stored data at the moment of the read.
    """
    window = rule_effect_window(end)
    win_start = date.fromisoformat(window["from"])
    # One gate read over the weeks of both the range and the rule-effect window (they share
    # `end`, so they overlap): each is that read's rows in its own weeks. A gate row belongs to
    # one week and is counted from that week's events only, so slicing the wider read gives
    # the same rows as reading each span on its own (GRPH-2490).
    both = _rows(ws.gate_rows, db, project_id, min(start, win_start), end)
    gates = _within(both, start, end)
    win = _within(both, win_start, end)
    line = _rows(ws.line_rows, db, project_id, start, end)
    attention = _rows(ws.attention_rows, db, project_id, start, end)
    delivery = _rows(ws.delivery_rows, db, project_id, start, end)
    items = _rows(ws.item_rows, db, project_id, start, end)
    # One deployment, this box. It computes every v2 kind itself, so it is never "first summary
    # only" and `needs_work_summary_v2` is never true of it: a group with no rows here is
    # `no_rows_reported` (`no_line_rows` for the line), which is what `has_v2=True` gives.
    deployments = [{"deployment_id": "this_box", "label": "this box", "v1": bool(items),
                    "v2": True}]
    out = build_impact(
        gates=_gate_aggs(gates),
        gates_coverage=_coverage(gates) if gates else None,
        rule_window=_rule_window_aggs(win),
        window=window,
        line=line_agg(line),
        attention=attention_agg(attention),
        delivery=delivery_agg(delivery),
        v1_items=v1_items_agg(items),
        deployments=deployments,
        person_time=None,
        has_v2=True,
    )
    out["range"] = {"from": start.isoformat(), "to": end.isoformat()}
    return out
