"""Weekly sums the box pushes to the linked console (GRPH-P121).

Every row is computed afresh from the box's current data each time it is asked for: no
running tally is kept, and a row replaces the console's row with the same key. Rows are
sums per project, ISO week (UTC) and cell, never one row per item, and they carry no item
ids, titles, text or names.

A sum the box could not measure is OMITTED, never sent as 0. Its count — how many
attempts stored the value — is always sent, because that count was measured: zero
attempts reporting tokens is a fact, a token total of zero would be a guess.

Field names are the console's (`docs/contract.md` there, "The weekly work summary"): it
refuses a whole push over one name it does not know, so a count is spelled here exactly
as its intake spells it.

An attempt with an unrecorded cell part (tier_requested, tier_source, vendor or model NULL,
empty, or longer than the console's 128 characters) is LEFT OUT of the attempt rows. The
console refuses a whole push over one empty cell key, and the box must not invent a word
for "unrecorded" that would then show up as a cell in the console's report.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import AttemptTelemetry, Event, Item
from app.services import keys
from app.services.harness import week_of
from app.services.waits import wait_tags_on

#: The outcomes an attempt row can end in that get their own column. An attempt counts in
#: `attempts_finished` whatever its outcome is.
_OUTCOME_COLUMNS = ("signed_off", "bounced", "blocked", "released")

#: (sum key, count key) pairs. A sum is present only when its count is above zero.
_SUMS = (
    ("tokens_in", "tokens_attempts"),
    ("tokens_out", "tokens_attempts"),
    ("wall_seconds", "wall_attempts"),
    ("claim_to_finish_seconds", "claim_to_finish_attempts"),
)


def _cell(row: AttemptTelemetry) -> tuple[str, str, str, str] | None:
    # None when any part is unrecorded: such an attempt is left out, never keyed as "".
    parts = (row.tier_requested, row.tier_source, row.vendor, row.model)
    if any(not p or len(p) > 128 for p in parts):
        return None
    return parts  # type: ignore[return-value]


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
        cell = _cell(row)
        if cell is None:
            continue
        tier_requested, tier_source, vendor, model = cell
        acc = buckets.setdefault((week, tier_requested, tier_source, vendor, model), {
            "attempts_finished": 0, **{k: 0 for k in _OUTCOME_COLUMNS},
            "tokens_in": 0, "tokens_out": 0, "tokens_attempts": 0,
            "wall_seconds": 0, "wall_attempts": 0,
            "claim_to_finish_seconds": 0, "claim_to_finish_attempts": 0,
        })
        acc["attempts_finished"] += 1
        if row.outcome in _OUTCOME_COLUMNS:
            acc[row.outcome] += 1
        if row.tokens_in is not None and row.tokens_out is not None:
            acc["tokens_in"] += int(row.tokens_in)
            acc["tokens_out"] += int(row.tokens_out)
            acc["tokens_attempts"] += 1
        if row.wall_seconds is not None:
            acc["wall_seconds"] += int(row.wall_seconds)
            acc["wall_attempts"] += 1
        if row.claim_to_finish_s is not None:
            acc["claim_to_finish_seconds"] += int(row.claim_to_finish_s)
            acc["claim_to_finish_attempts"] += 1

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


def item_rows(db: Session, project_id: str, *, since: datetime | None = None,
              until: datetime | None = None) -> list[dict]:
    """One row per ISO week (UTC): `items_created`, `items_done`, and the sum and count of
    created-to-done seconds for the items done that week.

    An item counts as created in the week of its `created_at` and as done in the week of
    its `done_at`, so one item can add to two rows. `done_at` is the time the item last
    arrived at `done` and is NULL on anything not done: an item reopened after a push
    leaves its week's `items_done` on the next one, which is the recompute the console
    expects. Every item of the project counts, whatever its kind or how it was closed.

    `since`/`until` bound both timestamps to the push window (inclusive / exclusive). A
    week inside the window with no item created and none done has no row. Both counts are
    always sent in a row that exists, 0 included. `created_to_done_count` says how many of
    the week's done items the sum covers, and the sum is omitted when it covers none. An
    item recorded as done a second or more before it was created has no duration the box
    can state: it counts in `items_done` and adds to neither the sum nor its count, and
    the sum the console requires to be non-negative stays so.
    """
    def window(col):
        clauses = [Item.project_id == project_id, col.is_not(None)]
        if since is not None:
            clauses.append(col >= since)
        if until is not None:
            clauses.append(col < until)
        return clauses

    buckets: dict[str, dict] = {}

    def bucket(when: datetime) -> dict:
        return buckets.setdefault(week_of(when), {
            "items_created": 0, "items_done": 0,
            "created_to_done_seconds": 0, "created_to_done_count": 0})

    for (created_at,) in db.execute(select(Item.created_at).where(*window(Item.created_at))):
        bucket(created_at)["items_created"] += 1
    done = select(Item.created_at, Item.done_at).where(*window(Item.done_at))
    for created_at, done_at in db.execute(done):
        acc = bucket(done_at)
        acc["items_done"] += 1
        # Both come from one row, so both are naive (SQLite) or both aware (Postgres).
        # Truncation toward zero keeps an item created already done at 0 seconds: its
        # `done_at` is stamped a few microseconds before its `created_at` default.
        seconds = int((done_at - created_at).total_seconds())
        if seconds >= 0:
            acc["created_to_done_seconds"] += seconds
            acc["created_to_done_count"] += 1

    out: list[dict] = []
    for week, acc in sorted(buckets.items()):
        row = {"week": week, **acc}
        if not acc["created_to_done_count"]:
            del row["created_to_done_seconds"]
        out.append(row)
    return out


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _in(when: datetime, since: datetime | None, until: datetime | None) -> bool:
    when = _aware(when)
    return ((since is None or when >= _aware(since))
            and (until is None or when < _aware(until)))


def first_signoffs(db: Session, project_id: str, *, since: datetime | None = None,
                   until: datetime | None = None) -> dict[str, datetime]:
    """Item id -> its FIRST sign-off time, for the items whose first sign-off falls in
    [`since`, `until`). Read from the audit ledger (`events`, action `sign_off`), the same
    source `rule_measure` reads: the item row keeps no sign-off time, and `reviewed_by` is
    rewritten by a later sign-off.

    A sign-off event is matched on its action, project and target alone. The MCP audit is
    the only writer of one and stamps it with an EMPTY `target_type` (`sign_off` is not in
    `mcp_server._ITEM_WRITE_TOOLS`), so a filter on `target_type == "item"` reads zero
    sign-offs from real data. The target names the item by the key it had then; it is
    resolved to the item id, so a retag does not split one item in two, and a target that
    resolves to no item is not counted. An item signed off before `since` and again
    inside the window is not counted again: a later sign-off never moves the first
    (GRPH-P121 "First sign-off anchors the window"). The lookback for that is bounded to the
    items signed off inside the window, not a scan of the project's history.
    """
    q = select(Event.target_id, Event.ts).where(
        Event.project_id == project_id, Event.action == "sign_off")
    if until is not None:
        q = q.where(Event.ts < until)
    if since is not None:
        q = q.where(Event.ts >= since)
    resolved: dict[str, str | None] = {}

    def item_of(target: str) -> str | None:
        if target not in resolved:
            resolved[target] = keys.resolve_item(db, target) if target else None
        return resolved[target]

    first: dict[str, datetime] = {}
    for target, ts in db.execute(q.order_by(Event.ts, Event.id)):
        item_id = item_of(target)
        if item_id is not None:
            first.setdefault(item_id, _aware(ts))
    if since is not None and first:
        # Signed off before the window under the raw key or the item's current key.
        names = set(resolved) | set(first)
        names |= {it.key for it in db.scalars(select(Item).where(Item.id.in_(list(first))))}
        for target, _ts in db.execute(select(Event.target_id, Event.ts).where(
                Event.project_id == project_id, Event.action == "sign_off",
                Event.ts < since, Event.target_id.in_(sorted(names)))):
            first.pop(item_of(target) or "", None)
    return first


def _is_wait(item: Item) -> bool:
    """A typed wait (`wait:*` tag) or an item that asked a decision. An item that asked its
    own question loses `wait:decision` once answered; its `decision` payload stays, so it
    is still read as the wait it was."""
    return bool(wait_tags_on(item)) or bool(item.decision)


def _answered_at(item: Item) -> datetime | None:
    """When a wait was answered: the stored decision answer's time, else the time a wait
    with no stored answer (a merge, secret, access or deploy wait) reached `done`. None while
    it is open — and for a decision answered before answers were timestamped, which the box
    cannot place in a week."""
    decision = item.decision if isinstance(item.decision, dict) else {}
    answer = decision.get("answer")
    if isinstance(answer, dict) and answer:
        at = answer.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            return datetime.fromtimestamp(at, tz=timezone.utc)
        return None
    if item.status == "done" and item.done_at is not None:
        return _aware(item.done_at)
    return None


#: The item kinds a signed-off item is split by. An item with no kind (or another value)
#: counts in `signed_off_items` and in none of the three.
_SIGNED_OFF_KINDS = ("fix", "feature", "chore")


def attention_rows(db: Session, project_id: str, *, since: datetime | None = None,
                   until: datetime | None = None) -> list[dict]:
    """One row per ISO week (UTC): `waits_opened`, `waits_answered`, the sum and count of
    `wait_seconds` for the waits answered that week, `signed_off_items`, and
    `signed_off_fix`, `signed_off_feature`, `signed_off_chore` (GRPH-P121 "Attention rows").

    A wait opens in the week it was filed (`created_at`): a decision is only ever asked by
    the call that files the item. It is answered in the week its answer was recorded, or —
    for a typed wait that carries no answer — the week it reached `done`. One wait can add
    to two rows. `wait_seconds` is the opened-to-answered time of the week's answered waits,
    `wait_count` how many the sum covers; the sum is omitted when it covers none, and a wait
    answered before it was filed adds to neither.

    A signed-off item counts once, in the week of its FIRST sign-off (`first_signoffs`), and
    in the column of its kind.

    `since`/`until` bound every timestamp to the push window (inclusive / exclusive). A week
    with nothing in any column has no row; every count of a row that exists is sent, 0
    included.
    """
    buckets: dict[str, dict] = {}

    def bucket(when: datetime) -> dict:
        return buckets.setdefault(week_of(when), {
            "waits_opened": 0, "waits_answered": 0, "wait_seconds": 0, "wait_count": 0,
            "signed_off_items": 0, **{f"signed_off_{k}": 0 for k in _SIGNED_OFF_KINDS}})

    # Opened in the window, or possibly answered in it: an answered wait is either not done
    # (it asked its own question) or done no earlier than its answer.
    q = select(Item).where(Item.project_id == project_id)
    if until is not None:
        q = q.where(Item.created_at < until)
    if since is not None:
        q = q.where(or_(Item.created_at >= since, Item.done_at.is_(None),
                        Item.done_at >= since))
    for item in db.scalars(q):
        if not _is_wait(item):
            continue
        opened = _aware(item.created_at)
        if _in(opened, since, until):
            bucket(opened)["waits_opened"] += 1
        answered = _answered_at(item)
        if answered is None or not _in(answered, since, until):
            continue
        acc = bucket(answered)
        acc["waits_answered"] += 1
        seconds = int((answered - opened).total_seconds())
        if seconds >= 0:
            acc["wait_seconds"] += seconds
            acc["wait_count"] += 1

    signed = first_signoffs(db, project_id, since=since, until=until)
    kinds = dict(db.execute(select(Item.id, Item.kind).where(Item.id.in_(list(signed)))).all()) \
        if signed else {}
    for item_id, at in signed.items():
        acc = bucket(at)
        acc["signed_off_items"] += 1
        kind = kinds.get(item_id) or ""
        if kind in _SIGNED_OFF_KINDS:
            acc[f"signed_off_{kind}"] += 1

    out: list[dict] = []
    for week, acc in sorted(buckets.items()):
        row = {"week": week, **acc}
        if not acc["wait_count"]:
            del row["wait_seconds"]
        out.append(row)
    return out


#: Weeks every push re-sends: the current week and the 8 before it (GRPH-P121).
RECENT_WEEKS = 9
#: Weeks the first push for a project may cover.
FIRST_WEEKS = 52

_ITEM_COUNTS_ZERO = {"items_created": 0, "items_done": 0, "created_to_done_count": 0}


def week_start(now: datetime) -> datetime:
    """Monday 00:00 UTC of the ISO week `now` falls in."""
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


def weekly_bodies(db: Session, project_id: str, *, now: datetime, weeks: int) -> list[dict]:
    """The `POST /api/sync/work-summary` bodies for one project: one per week, oldest first.

    The console takes one week per request and replaces that week's rows whole (its
    contract, "The weekly work summary"), so each body carries every attempt cell and the
    item counts of its week. The window is the current week and the `weeks - 1` before it,
    recomputed now; nothing is carried over from an earlier push.

    Each of the newest `RECENT_WEEKS` weeks is always sent, so a week whose counts fell to
    nothing still reaches the console: its item counts arrive as measured zeros and its
    attempt cells, omitted, are cleared. An older week (only a first push reaches back that
    far) is sent only when it has a row: an empty week there would say nothing new.
    """
    start = week_start(now)
    since = start - timedelta(weeks=weeks - 1)
    until = start + timedelta(weeks=1)
    attempts: dict[str, list[dict]] = {}
    for row in attempt_rows(db, project_id, since=since, until=until):
        cell = dict(row)
        attempts.setdefault(cell.pop("week"), []).append(cell)
    items: dict[str, dict] = {}
    for row in item_rows(db, project_id, since=since, until=until):
        counts = dict(row)
        items[counts.pop("week")] = counts

    out: list[dict] = []
    for back in range(weeks - 1, -1, -1):
        week = week_of(start - timedelta(weeks=back))
        recent = back < RECENT_WEEKS
        if not recent and week not in attempts and week not in items:
            continue
        body: dict = {"record": "work_summary", "week": week}
        if week in attempts:
            body["attempts"] = attempts[week]
        body["item_counts"] = items.get(week) or dict(_ITEM_COUNTS_ZERO)
        out.append(body)
    return out
