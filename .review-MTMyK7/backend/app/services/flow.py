"""The Flow page: one period's build flow, and its comparison with another (GRPH-2984,
P146 "Flow page" part 1).

The page is assembled here from what the three flow services already measure, so the REST
route (and later the agent tool) read one answer:

- the HEADLINE: items merged in the period, the median and 90th percentile time from ready
  to merged, and the share merged without a bounce;
- the STAGE BAR, the item count and the findings, from `flow_findings.summary` (the bar's
  parts add up to its total);
- the CI PANEL, from `flow_ci.summary`. CI overlaps review, so it is shown beside the bar
  and never added to the total;
- the SLOWEST ITEMS, the top of the summary's item table. Each opens to its own timeline
  (`item_view`).

MERGED. An item counts as merged in the period when it is `done`, none of its stage rows is
still open, and its last row ended in the period: the moment the stage record says it left
flow. Its time from ready to merged is the first row's start to the last row's end, the
same span `flow_stages.item_timeline` reports. A pull request GitHub says was closed without
merging ends the stage too, and is not merged (GRPH-3035). A bounce is a `bounce` in the log or a
bounced attempt record on the item.

FILTERS. PRD, line and kind narrow every part of the page, the CI panel included. The PRD
and line filters take a key or the stored id.

COMPARISON. `previous` compares with the period of the same length just before; `date` and
`release` with the period of the same length ending at the given moment, so the selected
period is the "after" side. The ledger keeps no record of releases, so a release is named
by the person with the time it shipped; the label is carried back for the page to show.
Every compared value carries both sides, the difference, and both item counts.

NOT MEASURED IS NOT ZERO. A period with no merged item has no median, no 90th percentile and
no share (None), not zeros; a comparison difference is None when either side is.
"""
# area: fleet
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from statistics import median

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import tagging
from app.errors import NotFound, Validation
from app.models import Delegation, Event, FlowStage, Item, Line, Prd, Project, utcnow
from app.services import flow_ci
from app.services import flow_findings as ff
from app.services import flow_stages as fs
from app.services import keys
from app.services.items import KINDS

#: How many of the slowest items the table shows.
SLOWEST = 10
#: The longest period one read may ask for.
MAX_PERIOD_DAYS = 366
#: The period read when none is given.
DEFAULT_PERIOD_DAYS = 7
#: What a period can be compared with.
COMPARE_MODES = ("previous", "date", "release")
#: The headline values a comparison carries, each with both sides and the difference.
COMPARED = ("items_merged", "median_hours", "p90_hours", "no_bounce_share", "total_hours",
            "item_count")


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def parse_moment(value: str | None, name: str) -> datetime | None:
    """`2026-12-01` or `2026-12-01T10:00:00Z` as an aware datetime; None for None."""
    if value is None or value == "":
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return _aware(datetime.fromisoformat(text))
    except ValueError:
        raise Validation(f"{name} is not a date or time: {value!r}",
                         hint="use 2026-12-01 or 2026-12-01T10:00:00Z") from None


@dataclass(frozen=True)
class Filters:
    prd: str | None = None
    line: str | None = None
    kind: str | None = None

    def any(self) -> bool:
        return bool(self.prd or self.line or self.kind)


def _resolve_filters(db: Session, project_id: str, f: Filters) -> Filters:
    """The PRD and line filters as stored ids; a key that resolves to nothing is kept as typed,
    so it matches an item holding that id and nothing else."""
    if f.kind and f.kind not in KINDS:
        raise Validation(f"kind must be one of {', '.join(KINDS)}", hint=f"got {f.kind!r}")
    prd = (keys.resolve_prd_in(db, f.prd, project_id) or f.prd) if f.prd else None
    line = (keys.resolve_line(db, f.line) or f.line) if f.line else None
    return Filters(prd=prd, line=line, kind=f.kind or None)


def _keep(item: _Row, f: Filters) -> bool:
    if f.kind and (item.kind or "") != f.kind:
        return False
    if f.prd and item.prd_id != f.prd:
        return False
    if f.line and item.line_id != f.line:
        return False
    return True


@dataclass(frozen=True)
class _Row:
    """The fields of an item the summary reads, and nothing it does not."""
    id: str
    key: str
    status: str
    kind: str | None
    prd_id: str | None
    line_id: str | None


def _items_in(db: Session, project_id: str, start: datetime, end: datetime) -> list[_Row]:
    """Every item with stage time in `[start, end)`: the same rows `facts_for` clips.

    Plain columns, not ORM rows (GRPH-2987): building 3,000 `Item`s, each decoding every JSON
    column it carries, was most of the read's second."""
    ids = select(FlowStage.item_id).distinct().where(
        FlowStage.project_id == project_id, FlowStage.started_at < end,
        (FlowStage.ended_at.is_(None)) | (FlowStage.ended_at > start))
    return [_Row(id=i, key=tagging.render(tag, "item", number), status=status, kind=kind,
                 prd_id=prd, line_id=line)
            for i, number, tag, status, kind, prd, line in db.execute(
                select(Item.id, Item.number, Project.tag, Item.status, Item.kind, Item.prd_id,
                       Item.line_id)
                .join(Project, Project.id == Item.project_id).where(Item.id.in_(ids)))]


def _keys_of(db: Session, model, ids: set[str], kind: str) -> list[str]:
    """The rendered keys of the PRDs or lines `ids` name, in one statement (GRPH-2987) —
    `Item.prd_key` is a lookup per distinct PRD. Same answer as that property: an id no row
    holds, or one two projects share, stays as stored rather than guessing a project."""
    if not ids:
        return []
    found: dict[str, list[str]] = {}
    for stored, number, tag in db.execute(
            select(model.id, model.number, Project.tag)
            .join(Project, Project.id == model.project_id).where(model.id.in_(ids))):
        found.setdefault(stored, []).append(tagging.render(tag, kind, number))
    return sorted(rows[0] if rows is not None and len(rows) == 1 else stored
                  for stored in ids for rows in [found.get(stored)])


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile: the smallest value with at least `q` of the values at or
    below it. None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def _merged(db: Session, items: list[_Row], start: datetime, end: datetime) -> list[dict]:
    """The items that left flow in the period, with their time from ready to merged."""
    done = {i.id: i for i in items if i.status == "done"}
    if not done:
        return []
    spans = db.execute(
        select(FlowStage.item_id, func.min(FlowStage.started_at), func.max(FlowStage.ended_at),
               func.count(FlowStage.id) - func.count(FlowStage.ended_at))
        .where(FlowStage.item_id.in_(set(done))).group_by(FlowStage.item_id)).all()
    merged = {}
    for item_id, first, last, still_open in spans:
        first, last = _aware(first), _aware(last)
        if still_open or last is None or not (start <= last < end):
            continue
        merged[item_id] = (last - first).total_seconds() / 3600
    if merged:
        # GRPH-3035. A PR closed without merging left flow, but nothing merged. Only the PR
        # the item records now counts (a reopened item still carries the note about its old
        # one), and a drain merge receipt or an owner close says it merged whatever a note says.
        from app.services import fleet as fleet_svc
        for row in db.execute(
                select(Item.id, Item.evidence, Item.github_url, Item.pr)
                .where(Item.id.in_(set(merged)))):
            seen = fs.forge_outcome(row)
            if (seen is not None and seen[0] == fs.FORGE_CLOSED
                    and not fleet_svc.merge_landed(row)):
                merged.pop(row.id, None)
    if not merged:
        return []
    refs = {i: i for i in merged} | {done[i].key: i for i in merged}
    bounced = {refs[t] for (t,) in db.execute(
        select(Event.target_id).where(Event.action == "bounce",
                                      Event.target_id.in_(set(refs))))}
    bounced |= set(db.scalars(select(Delegation.item_id).where(
        Delegation.item_id.in_(set(merged)), Delegation.outcome == "bounced")))
    return sorted(({"item": done[i].key, "ready_to_merged_hours": round(h, 2),
                    "bounced": i in bounced} for i, h in merged.items()),
                  key=lambda r: r["item"])


def headline(merged: list[dict]) -> dict:
    hours = [m["ready_to_merged_hours"] for m in merged]
    n = len(merged)
    p50, p90 = (median(hours) if hours else None), percentile(hours, 0.9)
    return {
        "items_merged": n,
        "median_hours": None if p50 is None else round(p50, 2),
        "p90_hours": None if p90 is None else round(p90, 2),
        "no_bounce_share": round(sum(1 for m in merged if not m["bounced"]) / n, 3) if n else None,
    }


def period(db: Session, project_id: str, start: datetime, end: datetime,
           filters: Filters = Filters(), *, now: datetime | None = None) -> dict:
    """One period as the page draws it. `filters` must already be resolved."""
    start, end = _aware(start), _aware(end)
    items = _items_in(db, project_id, start, end)
    kept = [i for i in items if _keep(i, filters)]
    facts = ff.facts_for(db, project_id, start, end, now=now)
    if filters.any():
        keys_kept = {i.key for i in kept}
        facts = replace(facts, items=tuple(it for it in facts.items if it.key in keys_kept),
                        ci_runs=tuple(r for r in facts.ci_runs if r.item in keys_kept),
                        merge_unread=tuple(u for u in facts.merge_unread if u[0] in keys_kept))
    summary = ff.summary(facts)
    merged = _merged(db, kept, start, end)
    ci = flow_ci.summary(db, project_id, start, end,
                         item_ids={i.id for i in kept} if filters.any() else None)
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "coverage": fs.coverage(db, project_id, start, end, now=now),
        "headline": headline(merged),
        "item_count": summary["item_count"],
        "total": summary["total"],
        "stage_bar": summary["stage_bar"],
        "ci": ci,
        "findings": summary["findings"],
        "findings_held": summary["findings_held"],
        "merge_wait_left_out": summary["merge_wait_left_out"],
        "slowest": summary["items"][:SLOWEST],
        "merged": merged,
        "available_filters": {
            "prds": _keys_of(db, Prd, {i.prd_id for i in items if i.prd_id}, "prd"),
            "lines": _keys_of(db, Line, {i.line_id for i in items if i.line_id}, "line"),
            "kinds": list(KINDS),
        },
    }


def _values(p: dict) -> dict:
    return {**p["headline"], "total_hours": p["total"]["hours"], "item_count": p["item_count"]}


def _diff(a, b):
    return None if a is None or b is None else round(a - b, 3)


def compare(current: dict, baseline: dict) -> dict:
    """Both sides of every compared value, and current minus baseline."""
    cur, base = _values(current), _values(baseline)
    return {k: {"current": cur[k], "baseline": base[k], "difference": _diff(cur[k], base[k])}
            for k in COMPARED}


def _baseline_window(mode: str, start: datetime, end: datetime,
                     at: datetime | None) -> tuple[datetime, datetime]:
    length = end - start
    if mode == "previous":
        return start - length, start
    if at is None:
        raise Validation(f"compare={mode} needs `at`, the moment to compare before",
                         hint="pass at=2026-12-01 (a release's ship time, or a date)")
    if at >= end:
        raise Validation("`at` must fall before the period's end: nothing would be after it",
                         hint="pick an `at` inside or before the period")
    return at - length, at


def page(db: Session, project_id: str, *, start: datetime | None = None,
         end: datetime | None = None, filters: Filters = Filters(), compare_with: str | None = None,
         at: datetime | None = None, label: str | None = None,
         now: datetime | None = None) -> dict:
    """The Flow page for one project: the period, and its comparison when one is asked for."""
    now = _aware(now) or utcnow()
    end = _aware(end) or now
    start = _aware(start) or end - timedelta(days=DEFAULT_PERIOD_DAYS)
    if start >= end:
        raise Validation("the period's start must be before its end")
    if end - start > timedelta(days=MAX_PERIOD_DAYS):
        raise Validation(f"a period is at most {MAX_PERIOD_DAYS} days")
    if compare_with and compare_with not in COMPARE_MODES:
        raise Validation(f"compare must be one of {', '.join(COMPARE_MODES)}",
                         hint=f"got {compare_with!r}")
    if compare_with in ("date", "release") and at is not None and start < _aware(at) < end:
        # `at` inside the period: the "after" side is [at, end], the "before" side the same length
        # ending at `at`, so the two never overlap.
        start = _aware(at)
    resolved = _resolve_filters(db, project_id, filters)
    current = period(db, project_id, start, end, resolved, now=now)
    comparison = None
    if compare_with:
        b_start, b_end = _baseline_window(compare_with, start, end, _aware(at))
        baseline = period(db, project_id, b_start, b_end, resolved, now=now)
        comparison = {
            "mode": compare_with,
            "label": (label or "").strip() or None,
            "at": _aware(at).isoformat() if at else None,
            "baseline": {k: baseline[k] for k in ("start", "end", "coverage", "headline",
                                                  "item_count", "total")},
            "values": compare(current, baseline),
        }
    return {"project_id": project_id,
            "filters": {"prd": filters.prd, "line": filters.line, "kind": filters.kind},
            **current, "comparison": comparison}


def item_view(db: Session, project_id: str, item_ref: str, *,
              now: datetime | None = None) -> dict:
    """One item's timeline as the slowest-items table opens it: its stage bar and CI panel."""
    item = db.get(Item, keys.resolve_item(db, item_ref) or item_ref)
    if item is None or item.project_id != project_id:
        raise NotFound(f"item {item_ref} not found")
    return flow_ci.item_view(db, item, now=now)
