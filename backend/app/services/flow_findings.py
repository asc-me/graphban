"""Findings: the largest losses in a period, named by fixed rules (GRPH-2982, P146 "Findings").

The server turns the stage record (`flow_stages`), the CI timings (`flow_ci`) and the
attempt records into a short ranked list. Each finding names the stage, the hours lost in
the period, its share, the items behind it and one thing to try.

FIXED RULES, NOT A MODEL. Every rule is a threshold over numbers the ledger already holds,
and the list is sorted by hours, then by the rule's place in `RULES`, and every list inside a
finding is sorted too. The same data therefore gives the same findings in the same order.

TWO HALVES. `facts_for()` reads the database into a `FlowFacts`; `findings()` is a pure
function of that value. The rules are tested on hand-built facts, and the loader on rows.

WHAT A SHARE IS OF. A stage finding's share is of the period's hours from handout on: time
spent `ready` (the backlog) is left out of the denominator, as it was in the baseline P146
measured, so a long backlog does not hide a loss. A CI finding's share is of CI time, which
overlaps review and is never part of the stage total (`flow_ci`). The setup finding's share
is of building time, over the items whose setup was measured.

FEW ITEMS HOLD THE FINDINGS BACK (GRPH-2983). `summary()` is the period as the page draws
it: the total, the stage bar and the item table with the item count always, and the findings
only from `MIN_ITEMS` measured items on; below that a line says why they are held back.

A MERGE WAIT NOBODY COULD READ IS LEFT OUT (GRPH-3035). An item whose pull request GitHub
would not show (no token, 403, 404, not a GitHub PR) may have merged long ago, so its open
`waiting_to_merge` row is not hours anybody waited. `facts_for` drops those hours, and
`summary` says how many items it left out and why (`merge_wait_left_out`).

NOT MEASURED IS NOT A FINDING. A rule whose inputs are absent (no CI run read, no setup
split reported) yields nothing; it is never evaluated against zeros.
"""
# area: fleet
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import tagging
from app.models import (AttemptTelemetry, Delegation, Event, FlowCiJob, FlowStage, Item, Project,
                        utcnow)
from app.services import flow_ci
from app.services import flow_stages as fs

# ---- thresholds: a finding appears when its number reaches the threshold ------------------

#: Waiting for rework is at least this share of the hours from handout on.
REWORK_SHARE = 0.20
#: Waiting for a reviewer is at least this share.
REVIEW_WAIT_SHARE = 0.15
#: Blocked with no recorded reason is at least this share.
UNEXPLAINED_BLOCKED_SHARE = 0.05
#: Signed off and waiting to merge is at least this share.
MERGE_WAIT_SHARE = 0.10
#: Preparing the worktree is at least this share of building.
SETUP_SHARE = 0.25
#: CI jobs waited for a runner longer than they ran: wait / running is ABOVE this ratio.
RUNNER_WAIT_RATIO = 1.0
#: One job is the longest in MORE than this share of the runs that had two or more jobs.
DECIDING_JOB_SHARE = 0.5

#: How many bounce reasons the rework finding names.
TOP_REASONS = 3
#: A bounce reason is grouped by its first line, cut to this many characters.
REASON_CHARS = 80

# Rule ids, in tie-break order.
REWORK = "rework"
REVIEW_WAIT = "review_wait"
RUNNER_WAIT = "ci_runner_wait"
DECIDING_JOB = "ci_deciding_job"
SETUP = "worktree_setup"
UNEXPLAINED_BLOCKED = "blocked_no_reason"
MERGE_WAIT = "merge_wait"

RULES = (REWORK, REVIEW_WAIT, RUNNER_WAIT, DECIDING_JOB, SETUP, UNEXPLAINED_BLOCKED, MERGE_WAIT)

#: The shipped `gban` skill each finding names as the one to run for it (GRPH-2988). Every
#: value must be a skill under cli/src/gban/skills/; cli/tests/test_flow_skills.py fails if not.
SKILLS = {
    REWORK: "graphban-slowdowns",
    REVIEW_WAIT: "graphban-slowdowns",
    RUNNER_WAIT: "graphban-ci-speed",
    DECIDING_JOB: "graphban-ci-speed",
    SETUP: "graphban-slowdowns",
    UNEXPLAINED_BLOCKED: "graphban-slowdowns",
    MERGE_WAIT: "graphban-slowdowns",
}

#: The stage a CI finding is shown against: CI runs while the item is in review.
CI_STAGE = "ci"


# ---- the facts the rules read -------------------------------------------------------------

@dataclass(frozen=True)
class ItemFacts:
    """One item's part of the period."""

    key: str
    #: Hours in each stage, clipped to the period.
    stage_hours: Mapping[str, float]
    #: The reasons it was bounced in the period, one per bounce.
    bounce_reasons: tuple[str, ...] = ()
    #: Whether the ledger holds a reason for its blocks.
    blocked_reason_recorded: bool = False
    #: Hours spent preparing its worktree; None when not reported (GRPH-2981).
    setup_hours: float | None = None


@dataclass(frozen=True)
class CiJobFacts:
    name: str
    running_hours: float
    runner_wait_hours: float | None = None


@dataclass(frozen=True)
class CiRunFacts:
    """One measured CI run: every job has a start and an end time."""

    item: str
    jobs: tuple[CiJobFacts, ...]


@dataclass(frozen=True)
class FlowFacts:
    items: tuple[ItemFacts, ...] = ()
    ci_runs: tuple[CiRunFacts, ...] = ()
    #: Distinct reviewers who claimed, signed off or bounced in the period; None when the
    #: log holds none of those, which is not a count of zero reviewers.
    reviewers_live: int | None = None
    #: (item key, reason) for each item whose merge wait was left out: its PR was unreadable.
    merge_unread: tuple[tuple[str, str], ...] = ()


# ---- the rules ----------------------------------------------------------------------------

def _r(value: float, places: int) -> float:
    return round(value + 0.0, places)


def _finding(rule: str, stage: str, title: str, hours: float, share: float,
             contributions: Mapping[str, float], try_: str, **detail) -> dict:
    items = sorted((k for k, v in contributions.items() if v > 0),
                   key=lambda k: (-contributions[k], k))
    return {"rule": rule, "stage": stage, "title": title, "hours": _r(hours, 2),
            "share": _r(share, 3), "items": items, "try": try_,
            "skill": SKILLS[rule], **detail}


def _handout_hours(facts: FlowFacts) -> float:
    return sum(h for it in facts.items for s, h in it.stage_hours.items() if s != fs.READY)


def _stage(facts: FlowFacts, stage: str, keep=lambda it: True) -> dict[str, float]:
    return {it.key: it.stage_hours.get(stage, 0.0) for it in facts.items if keep(it)}


def reason_group(reason: str) -> str:
    """The text a bounce reason is counted under: its first line, spaces collapsed, cut short."""
    lines = (reason or "").strip().splitlines()
    first = " ".join(lines[0].split()) if lines else ""
    return first if len(first) <= REASON_CHARS else first[:REASON_CHARS - 1].rstrip() + "…"


def _rework(facts: FlowFacts, total: float) -> dict | None:
    per = _stage(facts, fs.WAITING_FOR_REWORK)
    hours = sum(per.values())
    if total <= 0 or hours / total < REWORK_SHARE:
        return None
    counts = Counter(g for it in facts.items for g in map(reason_group, it.bounce_reasons) if g)
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_REASONS]
    reasons = [{"reason": r, "count": n} for r, n in top]
    if reasons:
        named = "; ".join(f"\"{r['reason']}\" ({r['count']})" for r in reasons)
        try_ = f"Fix what reviewers bounce for most: {named}."
    else:
        try_ = "No bounce reason was recorded; open the items and read why they came back."
    return _finding(REWORK, fs.WAITING_FOR_REWORK, "Rework takes a large share of the time",
                    hours, hours / total, per, try_, reasons=reasons)


def _review_wait(facts: FlowFacts, total: float) -> dict | None:
    per = _stage(facts, fs.WAITING_FOR_REVIEW)
    hours = sum(per.values())
    if total <= 0 or hours / total < REVIEW_WAIT_SHARE:
        return None
    live = facts.reviewers_live
    waiting = sum(1 for v in per.values() if v > 0)
    if live is None:
        seen = "no reviewer activity was recorded in the period"
    else:
        seen = f"{live} reviewer{'s' if live != 1 else ''} reviewed in the period"
    try_ = (f"{waiting} item{'s' if waiting != 1 else ''} waited for a reviewer while {seen}. "
            "Run more reviewers, or have builders take a review after each build.")
    return _finding(REVIEW_WAIT, fs.WAITING_FOR_REVIEW, "Items wait long for a reviewer",
                    hours, hours / total, per, try_, reviewers_live=live)


def _unexplained_blocked(facts: FlowFacts, total: float) -> dict | None:
    per = _stage(facts, fs.BLOCKED, keep=lambda it: not it.blocked_reason_recorded)
    hours = sum(per.values())
    if total <= 0 or hours / total < UNEXPLAINED_BLOCKED_SHARE:
        return None
    return _finding(UNEXPLAINED_BLOCKED, fs.BLOCKED, "Items stay blocked with no recorded reason",
                    hours, hours / total, per,
                    "Record why each item is blocked and what clears it, so somebody can act.")


def _merge_wait(facts: FlowFacts, total: float) -> dict | None:
    per = _stage(facts, fs.WAITING_TO_MERGE)
    hours = sum(per.values())
    if total <= 0 or hours / total < MERGE_WAIT_SHARE:
        return None
    return _finding(MERGE_WAIT, fs.WAITING_TO_MERGE, "Signed-off items wait long to merge",
                    hours, hours / total, per,
                    "Merge signed-off changes sooner: turn on auto-merge or let the drain merge "
                    "on green.")


def setup_gap(facts: FlowFacts) -> tuple[int, int]:
    """`(items lacking the setup and test split, measured items)` (GRPH-2981).

    Over half lacking means the setup finding is held back: a share worked out from a minority
    of the items would read as the whole period's.
    """
    items = [it for it in facts.items
             if any(h > 0 for s, h in it.stage_hours.items() if s != fs.READY)]
    return sum(1 for it in items if it.setup_hours is None), len(items)


def setup_notice(facts: FlowFacts) -> dict | None:
    """The notice shown in place of the setup finding, or None when it can appear."""
    missing, total = setup_gap(facts)
    if not total or missing * 2 <= total:
        return None
    return {"missing": missing, "item_count": total,
            "reason": (f"The worktree setup finding is held back: {missing} of {total} items "
                       "have no setup and test timings. They come from `gbfleet`; update it "
                       "(an agent not started by `gbfleet` reports none). Total building time "
                       "is still shown.")}


def _setup(facts: FlowFacts, _total: float) -> dict | None:
    if setup_notice(facts) is not None:
        return None
    measured = [it for it in facts.items if it.setup_hours is not None]
    building = sum(it.stage_hours.get(fs.BUILDING, 0.0) for it in measured)
    per = {it.key: float(it.setup_hours) for it in measured}
    hours = sum(per.values())
    if building <= 0 or hours / building < SETUP_SHARE:
        return None
    return _finding(SETUP, fs.BUILDING, "Preparing the worktree takes a large share of building",
                    hours, hours / building, per,
                    "Make worktree setup cheaper: reuse installed dependencies and caches "
                    "instead of installing them for every item.")


def _runner_wait(facts: FlowFacts, _total: float) -> dict | None:
    wait = running = 0.0
    per: dict[str, float] = {}
    for run in facts.ci_runs:
        for job in run.jobs:
            running += job.running_hours
            if job.runner_wait_hours is not None:
                wait += job.runner_wait_hours
                per[run.item] = per.get(run.item, 0.0) + job.runner_wait_hours
    if running <= 0 or wait / running <= RUNNER_WAIT_RATIO:
        return None
    return _finding(RUNNER_WAIT, CI_STAGE, "CI jobs wait for a runner longer than they run",
                    wait, wait / (wait + running), per,
                    "Shorten the wait, not the tests: cancel superseded runs on a branch, or "
                    "add runners.", running_hours=_r(running, 2))


def _deciding_job(facts: FlowFacts, _total: float) -> dict | None:
    longest: Counter[str] = Counter()
    hours_by: dict[str, dict[str, float]] = {}
    runs = 0
    for run in facts.ci_runs:
        if len(run.jobs) < 2:
            continue
        runs += 1
        job = min(run.jobs, key=lambda j: (-j.running_hours, j.name))
        longest[job.name] += 1
        by_item = hours_by.setdefault(job.name, {})
        by_item[run.item] = by_item.get(run.item, 0.0) + job.running_hours
    if not runs:
        return None
    name, n = min(longest.items(), key=lambda kv: (-kv[1], kv[0]))
    if n / runs <= DECIDING_JOB_SHARE:
        return None
    per = hours_by[name]
    return _finding(DECIDING_JOB, CI_STAGE, f"One CI job decides how long most runs take: {name}",
                    sum(per.values()), n / runs, per,
                    f"Split \"{name}\" by measured time, or start it first, so the other jobs "
                    "finish in its shadow.", job=name, runs_decided=n, runs=runs)


_RULE_FN = {REWORK: _rework, REVIEW_WAIT: _review_wait, RUNNER_WAIT: _runner_wait,
            DECIDING_JOB: _deciding_job, SETUP: _setup, UNEXPLAINED_BLOCKED: _unexplained_blocked,
            MERGE_WAIT: _merge_wait}


def findings(facts: FlowFacts) -> list[dict]:
    """The findings the facts meet, largest loss first; ties keep the order of `RULES`."""
    total = _handout_hours(facts)
    found = [(i, f) for i, rule in enumerate(RULES) if (f := _RULE_FN[rule](facts, total))]
    found.sort(key=lambda pair: (-pair[1]["hours"], pair[0]))
    return [f for _, f in found]


# ---- reading the facts from the ledger ----------------------------------------------------

def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


#: The evidence note `items.update_item` writes when an item leaves blocked with a blocker.
_CLEARED_BLOCKER = "blocker cleared on leaving blocked:"


def _blocker_recorded(item) -> bool:
    if (item.blocker or "").strip():
        return True
    return any(isinstance(e, dict) and str(e.get("detail") or "").startswith(_CLEARED_BLOCKER)
               for e in (item.evidence or []))


@dataclass(frozen=True)
class _ItemRow:
    """What `facts_for` reads of an item. Plain columns rather than `Item` (GRPH-2987):
    building thousands of ORM rows, each decoding every JSON column, cost most of a read."""
    key: str
    blocker: str | None
    evidence: list | None
    bounce_reason: str | None


def _item_rows(db: Session, ids: set[str]) -> dict[str, _ItemRow]:
    if not ids:
        return {}
    return {i: _ItemRow(key=tagging.render(tag, "item", number), blocker=blocker,
                        evidence=evidence, bounce_reason=reason)
            for i, number, tag, blocker, evidence, reason in db.execute(
                select(Item.id, Item.number, Project.tag, Item.blocker, Item.evidence,
                       Item.bounce_reason)
                .join(Project, Project.id == Item.project_id).where(Item.id.in_(ids)))}


def facts_for(db: Session, project_id: str, start: datetime, end: datetime, *,
              now: datetime | None = None) -> FlowFacts:
    """The facts for one project over `[start, end)`.

    Stage hours are each row clipped to the period (an open row runs to `now`). Bounce
    reasons come from the attempt records (`Delegation.bounce_reason`) that finished in the
    period; an item with rework and no attempt record falls back to its last bounce reason.
    A block counts as explained when the item holds a blocker or the note `update_item`
    writes when one is cleared. Setup hours are the sum of the item's attempts' reported
    `setup_seconds`; None when no attempt reported one (not measured, never zero).
    """
    start, end = _aware(start), _aware(end)
    now = _aware(now) or utcnow()
    stop = min(end, now)
    rows = db.execute(
        select(FlowStage.item_id, FlowStage.stage, FlowStage.started_at, FlowStage.ended_at)
        .where(FlowStage.project_id == project_id, FlowStage.started_at < end,
               (FlowStage.ended_at.is_(None)) | (FlowStage.ended_at > start))).all()
    hours: dict[str, dict[str, float]] = {}
    for item_id, stage, s, e in rows:
        a, b = max(_aware(s), start), min(_aware(e) or stop, stop)
        if b > a:
            per = hours.setdefault(item_id, {})
            per[stage] = per.get(stage, 0.0) + (b - a).total_seconds() / 3600

    ci = _ci_runs(db, project_id, start, end)
    ids = set(hours) | {item_id for item_id, _ in ci}
    items = _item_rows(db, ids)

    unread = fs.unread_merges(db, [i for i, per in hours.items() if fs.WAITING_TO_MERGE in per])
    left_out = []
    for item_id, reason in unread.items():
        hours[item_id].pop(fs.WAITING_TO_MERGE, None)
        if not hours[item_id]:
            del hours[item_id]
        if item_id in items:
            left_out.append((items[item_id].key, reason))

    reasons: dict[str, list[str]] = {}
    if hours:
        for item_id, reason in db.execute(
                select(Delegation.item_id, Delegation.bounce_reason)
                .where(Delegation.item_id.in_(set(hours)), Delegation.outcome == "bounced",
                       Delegation.bounce_reason != "", Delegation.finished_at >= start,
                       Delegation.finished_at < end)
                .order_by(Delegation.finished_at, Delegation.id)):
            reasons.setdefault(item_id, []).append(reason)

    setup: dict[str, float] = {}
    if hours:
        for item_id, secs in db.execute(
                select(AttemptTelemetry.item_id, func.sum(AttemptTelemetry.setup_seconds))
                .where(AttemptTelemetry.item_id.in_(set(hours)),
                       AttemptTelemetry.setup_seconds.is_not(None))
                .group_by(AttemptTelemetry.item_id)):
            setup[item_id] = float(secs) / 3600

    out = []
    for item_id, per in hours.items():
        item = items.get(item_id)
        if item is None:
            continue
        said = reasons.get(item_id) or (
            [item.bounce_reason] if per.get(fs.WAITING_FOR_REWORK) and item.bounce_reason else [])
        out.append(ItemFacts(key=item.key, stage_hours=per, bounce_reasons=tuple(said),
                             blocked_reason_recorded=_blocker_recorded(item),
                             setup_hours=setup.get(item_id)))
    out.sort(key=lambda it: it.key)

    runs = tuple(sorted(
        (CiRunFacts(item=items[item_id].key, jobs=jobs) for item_id, jobs in ci
         if item_id in items),
        key=lambda r: (r.item, tuple(j.name for j in r.jobs))))

    reviewers = db.scalar(
        select(func.count(func.distinct(Event.actor_id)))
        .where(Event.project_id == project_id,
               Event.action.in_(("claim_review", "sign_off", "bounce")),
               Event.ts >= start, Event.ts < end, Event.actor_id != ""))
    return FlowFacts(items=tuple(out), ci_runs=runs, reviewers_live=reviewers or None,
                     merge_unread=tuple(sorted(left_out)))


def _ci_runs(db: Session, project_id: str, start: datetime,
             end: datetime) -> list[tuple[str, tuple[CiJobFacts, ...]]]:
    """Measured runs that finished in the period, as (item id, jobs)."""
    # Only the runs with a job that ended in the period, so the read is bounded by it.
    keys = db.execute(select(FlowCiJob.item_id, FlowCiJob.run_key).distinct().where(
        FlowCiJob.project_id == project_id, FlowCiJob.completed_at >= start,
        FlowCiJob.completed_at < end)).all()
    if not keys:
        return []
    item_ids = {k[0] for k in keys}
    wanted = set(keys)
    jobs = [j for j in db.scalars(select(FlowCiJob).where(
        FlowCiJob.project_id == project_id, FlowCiJob.item_id.in_(item_ids))
        .order_by(FlowCiJob.id)) if (j.item_id, j.run_key) in wanted]
    out = []
    for run in flow_ci._group(jobs):
        ends = [_aware(j.completed_at) for j in run if j.completed_at is not None]
        if not ends or not (start <= max(ends) < end):
            continue
        timing = flow_ci.run_timing(run)
        if not timing["measured"]:
            continue
        out.append((timing["item_id"], tuple(
            CiJobFacts(name=j["name"], running_hours=j["running_seconds"] / 3600,
                       runner_wait_hours=(None if j["runner_wait_seconds"] is None
                                          else j["runner_wait_seconds"] / 3600))
            for j in timing["jobs"])))
    return out


def for_period(db: Session, project_id: str, start: datetime, end: datetime, *,
               now: datetime | None = None) -> list[dict]:
    """The findings for one project over `[start, end)`."""
    return findings(facts_for(db, project_id, start, end, now=now))


# ---- the period view: total, stage bar, item table, and the findings or why they wait -----

#: Findings are shown only from this many measured items on. A simple cutoff, not a
#: statistical test: below it the page still shows the total, the stage bar and the table.
MIN_ITEMS = 10

#: The stages of the bar, in order: every stage from handout on (`ready` is the backlog,
#: left out as it is from a finding's share).
BAR_STAGES = tuple(s for s in fs.STAGES if s != fs.READY)


def _held_reason(count: int) -> str:
    noun = "item was" if count == 1 else "items were"
    return (f"Findings are held back: only {count} {noun} measured in this period, and "
            f"findings are shown from {MIN_ITEMS} on. {MIN_ITEMS} is a simple cutoff, "
            "not a statistical test.")


def measured_items(facts: FlowFacts) -> tuple[ItemFacts, ...]:
    """The items with time from handout on in the period; an item only in `ready` is not one."""
    return tuple(it for it in facts.items
                 if any(h > 0 for s, h in it.stage_hours.items() if s != fs.READY))


#: How many of the left-out items are named; `count` is all of them.
LEFT_OUT_LISTED = 20


def merge_wait_left_out(facts: FlowFacts) -> dict | None:
    """How many items' merge wait was left out, and why; None when none was."""
    if not facts.merge_unread:
        return None
    count = len(facts.merge_unread)
    reasons = Counter(reason for _key, reason in facts.merge_unread)
    noun = "item is" if count == 1 else "items are"
    return {
        "count": count,
        "reasons": [{"reason": r, "count": n}
                    for r, n in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))],
        "items": [key for key, _reason in facts.merge_unread][:LEFT_OUT_LISTED],
        "sentence": (f"{count} {noun} left out of Waiting to merge: the box could not read "
                     "whether their pull request merged."),
    }


def summary(facts: FlowFacts) -> dict:
    """The period as the Flow page draws it.

    Always: `item_count`, the `total` hours from handout on, the `stage_bar` (its parts add
    up to the total) and the `items` table. With at least `MIN_ITEMS` measured items,
    `findings` is the ranked list and `findings_held` is None; below it `findings` is None
    and `findings_held` says why — never an empty list, which would read as "no losses".
    """
    measured = measured_items(facts)
    count = len(measured)
    bar_hours = {s: sum(it.stage_hours.get(s, 0.0) for it in measured) for s in BAR_STAGES}
    total = sum(bar_hours.values())
    table = sorted(
        ({"item": it.key,
          "hours": _r(sum(it.stage_hours.get(s, 0.0) for s in BAR_STAGES), 2),
          "stages": {s: _r(it.stage_hours[s], 2) for s in BAR_STAGES
                     if it.stage_hours.get(s, 0.0) > 0}}
         for it in measured),
        key=lambda row: (-row["hours"], row["item"]))
    held = count < MIN_ITEMS
    return {
        "item_count": count,
        "total": {"hours": _r(total, 2)},
        "stage_bar": {
            "total_hours": _r(total, 2),
            "stages": [{"stage": s, "hours": _r(h, 2),
                        "share": _r(h / total, 3) if total else None}
                       for s, h in bar_hours.items()],
        },
        "items": table,
        "findings": None if held else findings(facts),
        "setup_notice": setup_notice(facts),
        "merge_wait_left_out": merge_wait_left_out(facts),
        "findings_held": {"reason": _held_reason(count), "min_items": MIN_ITEMS,
                          "item_count": count} if held else None,
    }


def summary_for_period(db: Session, project_id: str, start: datetime, end: datetime, *,
                       now: datetime | None = None) -> dict:
    """`summary` for one project over `[start, end)`."""
    return summary(facts_for(db, project_id, start, end, now=now))
