"""Weekly sums the box pushes to the linked console (GRPH-P121).

Every row is computed afresh from the box's current data each time it is asked for: no
running tally is kept, and a row replaces the console's row with the same key. Rows are
sums per project, ISO week (UTC) and cell, never one row per item, and they carry no item
ids, titles, text or names.

A sum the box could not measure is OMITTED, never sent as 0. Its count — how many
attempts stored the value — is always sent, because that count was measured: zero
attempts reporting tokens is a fact, a token total of zero would be a guess.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AttemptTelemetry
from app.services.harness import week_of

#: The outcomes an attempt row can end in that get their own column. An attempt counts in
#: `attempts_finished` whatever its outcome is.
_OUTCOME_COLUMNS = ("signed_off", "bounced", "blocked", "released")

#: (sum key, count key) pairs. A sum is present only when its count is above zero.
_SUMS = (
    ("tokens_in", "tokens_reported"),
    ("tokens_out", "tokens_reported"),
    ("wall_seconds", "wall_seconds_reported"),
    ("claim_to_finish_seconds", "claim_to_finish_reported"),
)


def _cell(row: AttemptTelemetry) -> tuple[str, str, str, str]:
    # A row key is always sent; an unrecorded part of it is the empty string, not null.
    return (row.tier_requested or "", row.tier_source or "", row.vendor or "", row.model or "")


def attempt_rows(db: Session, project_id: str, *, since: datetime | None = None,
                 until: datetime | None = None) -> list[dict]:
    """One row per ISO week (UTC) and cell (tier_requested, tier_source, vendor, model).

    A finished attempt is a telemetry row with an outcome; its week is the week the outcome
    was derived. `since`/`until` bound the query to the push window (inclusive / exclusive)
    so a push recomputes its window, not the project's history.

    Each sum covers only the attempts that stored that value, and its count says how many.
    Tokens are one pair with one count: an attempt adds to both token sums and the count
    when it stored both, and to none of them otherwise, so the two sums always describe the
    same attempts. The box sums what `attempt_telemetry` holds; it never repairs or
    estimates a value.
    """
    q = select(AttemptTelemetry).where(
        AttemptTelemetry.project_id == project_id,
        AttemptTelemetry.outcome.is_not(None),
        AttemptTelemetry.derived_at.is_not(None))
    if since is not None:
        q = q.where(AttemptTelemetry.derived_at >= since)
    if until is not None:
        q = q.where(AttemptTelemetry.derived_at < until)

    buckets: dict[tuple, dict] = {}
    for row in db.scalars(q):
        week = week_of(row.derived_at)
        tier_requested, tier_source, vendor, model = _cell(row)
        acc = buckets.setdefault((week, tier_requested, tier_source, vendor, model), {
            "attempts_finished": 0, **{k: 0 for k in _OUTCOME_COLUMNS},
            "tokens_in": 0, "tokens_out": 0, "tokens_reported": 0,
            "wall_seconds": 0, "wall_seconds_reported": 0,
            "claim_to_finish_seconds": 0, "claim_to_finish_reported": 0,
        })
        acc["attempts_finished"] += 1
        if row.outcome in _OUTCOME_COLUMNS:
            acc[row.outcome] += 1
        if row.tokens_in is not None and row.tokens_out is not None:
            acc["tokens_in"] += int(row.tokens_in)
            acc["tokens_out"] += int(row.tokens_out)
            acc["tokens_reported"] += 1
        if row.wall_seconds is not None:
            acc["wall_seconds"] += int(row.wall_seconds)
            acc["wall_seconds_reported"] += 1
        if row.claim_to_finish_s is not None:
            acc["claim_to_finish_seconds"] += int(row.claim_to_finish_s)
            acc["claim_to_finish_reported"] += 1

    out: list[dict] = []
    for (week, tier_requested, tier_source, vendor, model), acc in sorted(buckets.items()):
        row = {"week": week, "tier_requested": tier_requested, "tier_source": tier_source,
               "vendor": vendor, "model": model}
        row.update(acc)
        for sum_key, count_key in _SUMS:
            if not acc[count_key]:
                del row[sum_key]
        out.append(row)
    return out
