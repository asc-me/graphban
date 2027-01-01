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
# area: core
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


# ---- v2 gate rows (GRPH-2370) ---------------------------------------------------------------

#: A gate row's key fields, in order.
GATE_KEY = ("week", "source", "rule_id", "level", "risk_class")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _rule_risk(db: Session, rule_id: str, project_id: str, cache: dict) -> str | None:
    """The rule's risk class: the library's mark, or an org's own rule's (standard unless
    marked high). None when nothing marks it — such a rule's events are left out, never put
    in a guessed class."""
    if rule_id not in cache:
        from app.services import custom_rules, rules

        risk = None
        if custom_rules.is_custom(rule_id):
            try:
                risk = custom_rules.risk_of(custom_rules.get(db, rule_id, project_id))
            except Exception:  # noqa: BLE001 — a rule no longer held has no mark to read
                risk = None
        else:
            risk = rules.risk_of(rule_id)
        cache[rule_id] = risk if risk in ("high", "standard") else None
    return cache[rule_id]


def _judge(refused_mark, pass_mark) -> str | None:
    """`changed` (a catch), `unchanged` (friction), or None when the refusal is unresolved:
    no pass yet, or either side recorded no work mark, so the box cannot say which."""
    if not isinstance(refused_mark, dict) or not isinstance(pass_mark, dict):
        return None
    same = all(refused_mark.get(part) == pass_mark.get(part)
               for part in ("commit", "evidence", "digest"))
    return "unchanged" if same else "changed"


def _pass_recorded_rules() -> frozenset[str]:
    """The rules whose PASS the box records, so a refusal of theirs can be judged: the ones a
    gate hands to `observations.on_rules_passed` — a sign-off (`fleet.SIGN_OFF_RULES`) and the
    move to review (`items.ENGINE_EVIDENCE_RULE`). Every other rule's refusal is recorded and
    its pass is not, so whether the work changed before it passed is unmeasured."""
    from app.services import fleet, items

    return frozenset((*fleet.SIGN_OFF_RULES, items.ENGINE_EVIDENCE_RULE))


def _next_pass(passes: list[tuple[datetime, int, dict | None]], at: datetime):
    """The first pass at or after `at` (passes sorted by time, then id), or None. Its mark
    may be None: the gate let the item past and recorded no work, which `_judge` leaves
    unresolved."""
    for when, _, mark in passes:
        if when >= at:
            return (when, mark)
    return None


def gate_rows(db: Session, project_id: str, *, since: datetime | None = None,
              until: datetime | None = None) -> list[dict]:
    """One row per ISO week (UTC), gate source, rule id, rule level and risk class.

    **Rule gates.** An `enforce` row counts the rule's typed refusals (the `refusal`
    observations, each naming its rule); an `observe` row counts the `would_refuse` rows the
    rule wrote to `rule_observations` while it observed. A refusal is only ever recorded while
    the rule enforced and a would-refuse only while it observed, so each event counts at the
    level the rule had when it fired, in exactly one row: a rule switched observe, enforce,
    observe in one week has one `observe` and one `enforce` row. An `observe` row carries
    `would_refuse` and no refusal counts; an `enforce` row carries the refusal counts and no
    `would_refuse`.

    **Review gate.** `source` `review`, `rule_id` "", level `enforce`: each review bounce
    whose reviewer recorded a kind, in the risk class that kind reads back as
    (`rules.bounce_risk_class`). A bounce without a kind is in no row.

    **Catch and friction.** Each refusal is judged on its own against the item's NEXT pass
    and nothing later — for a rule, the next time that rule's hold on the item closed; for
    review, the item's next sign-off. Both marks are the work as that gate read it
    (`observations.work_mark`): the refusal's is the stored record plus what the refused call
    brought, the pass's the stored record plus what the passing call brought, so the same
    call refused and then let through is the same work. If the commit or the evidence differs
    between the two, it is `refusals_then_changed` (a catch); if both are the same,
    `refusals_then_unchanged` (friction). A refusal with no pass yet counts in `refusals` and
    in neither split. So does one whose next close carries no mark — a person switching the
    rule off closes the hold as an override, which is not the work passing the rule, and a
    record written before GRPH-2370 has none — and it stays there: a later pass belongs to a
    later refusal and never resolves it.

    **A rule whose pass is not recorded sends no split.** Only the rules in
    `_pass_recorded_rules` ever close a hold. A refusal by any other rule can never be
    resolved, so its row carries `refusals` and omits both splits: a 0 there would read as
    "none of these was a catch", which nobody measured. For a rule in that set, and for
    review, both splits are measured counts and are sent, 0 included.

    **Sign-offs.** A rule row carries `signed_off_items` and `fixes_after_signoff` (GRPH-P121
    "Sign-offs on gate rows"). An item counts once, in the week of its FIRST sign-off, in the
    row of every rule that applied to its project at that moment, at the level the rule had
    then — read from the `rules` the sign-off kept beside its audit row
    (`rules.levels_in_force`), never rebuilt from toggle history. The fixes filed against it
    within 30 days of that first sign-off (`links.fixes_after_signoff`) count in the same
    rows, in the sign-off week. A week with sign-offs has a row for each rule they named,
    whether or not the rule fired that week. Review rows carry neither count: a sign-off of
    an item that was never bounced has no risk class.

    A sign-off that kept no `rules` (one made before they were kept, or whose read failed)
    cannot be placed in a row. A week holding one has NO sign-off counts on its rule rows: a
    count of only the sign-offs that could be placed would read as all of them. In every
    other week both counts are measured and sent on each rule row, 0 included — a week with
    no sign-off at all is a measured 0.

    **Not sent.** `passes` is not measured and is omitted, never sent as 0 (GRPH-P121 "Passes
    not sent"): the box records a pass only where it ends a hold the rule set, so a rule that
    never refused an item has no recorded pass for it.

    A row that only sign-offs made carries its level's event count as 0 (`refusals`, with the
    splits for a rule whose pass is recorded, or `would_refuse`), except for a rule nothing
    can measure a refusal of (`rule_observations.UNMEASURED_RULES`), which omits it.

    A refusal's row is the week of the refusal. Rows are recomputed from current data: a
    refusal resolved by a later pass moves into its split on the next computation.
    """
    from app.models import Event, Observation
    from app.services import links, rule_observations
    from app.services.rule_measure import HELD_KIND
    from app.services.rules import GATE_LEVELS, bounce_risk_class

    def window(col):
        clauses = []
        if since is not None:
            clauses.append(col >= since)
        if until is not None:
            clauses.append(col < until)
        return clauses

    risks: dict = {}
    buckets: dict[tuple, dict] = {}

    judged_rules = _pass_recorded_rules()

    def enforce(key: tuple, verdict: str | None, judged: bool = True) -> None:
        acc = buckets.setdefault(key, {"refusals": 0, **(
            {"refusals_then_changed": 0, "refusals_then_unchanged": 0} if judged else {})})
        acc["refusals"] += 1
        if judged and verdict is not None:
            acc[f"refusals_then_{verdict}"] += 1

    # Rule refusals, and the rule's passes of the items it refused.
    refusals = list(db.execute(select(
        Observation.item_id, Observation.rule_id, Observation.occurred_at, Observation.ref)
        .where(Observation.project_id == project_id, Observation.kind == "refusal",
               Observation.rule_id.is_not(None), *window(Observation.occurred_at))))
    refused_items = {i for i, _, _, _ in refusals if i}
    rule_passes: dict[tuple[str, str], list] = {}
    if refused_items:
        for item_id, rule_id, at, oid, ref in db.execute(select(
                Observation.item_id, Observation.rule_id, Observation.occurred_at,
                Observation.id, Observation.ref).where(
                Observation.project_id == project_id, Observation.kind == HELD_KIND,
                Observation.item_id.in_(refused_items))):
            # A close with no mark (an override, or one from before marks were kept) is
            # kept: it ends the refusals before it, unresolved, so a later pass cannot
            # reach back over it.
            rule_passes.setdefault((item_id, rule_id), []).append(
                (_aware(at), oid, (ref or {}).get("work")))
        for passes in rule_passes.values():
            passes.sort(key=lambda p: (p[0], p[1]))
    for item_id, rule_id, at, ref in refusals:
        risk = _rule_risk(db, rule_id, project_id, risks)
        if risk is None:
            continue
        at = _aware(at)
        nxt = _next_pass(rule_passes.get((item_id, rule_id), []), at) if item_id else None
        verdict = _judge((ref or {}).get("work"), nxt[1]) if nxt else None
        enforce((week_of(at), "rule", rule_id, "enforce", risk), verdict,
                judged=rule_id in judged_rules)

    # Review bounces with a recorded kind, and the item's next sign-off. Both are the MCP
    # audit rows, whose `target_id` is the item; they are written with no `target_type`
    # (`mcp_server._ITEM_WRITE_TOOLS` does not list them), so it is not filtered on.
    bounces = []
    for target, at, meta in db.execute(select(Event.target_id, Event.ts, Event.meta).where(
            Event.project_id == project_id, Event.action == "bounce", *window(Event.ts))):
        risk = bounce_risk_class((meta or {}).get("bounce_kind"))
        if risk is not None and target:
            bounces.append((target, _aware(at), (meta or {}).get("work"), risk))
    signoffs: dict[str, list] = {}
    if bounces:
        for target, at, eid, meta in db.execute(select(
                Event.target_id, Event.ts, Event.id, Event.meta).where(
                Event.project_id == project_id, Event.action == "sign_off",
                Event.target_id.in_({b[0] for b in bounces}))):
            signoffs.setdefault(target, []).append((_aware(at), eid, (meta or {}).get("work")))
        for passes in signoffs.values():
            passes.sort(key=lambda p: (p[0], p[1]))
    for target, at, mark, risk in bounces:
        nxt = _next_pass(signoffs.get(target, []), at)
        verdict = _judge(mark, nxt[1]) if nxt else None
        enforce((week_of(at), "review", "", "enforce", risk), verdict)

    # Observe level: what an observing rule would have refused.
    for rule_id, at in rule_observations.would_refuse_events(db, project_id, since=since,
                                                             until=until):
        risk = _rule_risk(db, rule_id, project_id, risks)
        if risk is None:
            continue
        acc = buckets.setdefault((week_of(_aware(at)), "rule", rule_id, "observe", risk),
                                 {"would_refuse": 0})
        acc["would_refuse"] += 1

    # Sign-offs and the fixes after them, on the row of each rule in force at the sign-off.
    signed = _first_signoff_events(db, project_id, since=since, until=until)
    placed = {item_id: (at, meta["rules"]) for item_id, (at, meta) in signed.items()
              if isinstance(meta.get("rules"), dict)}
    unplaced_weeks = {week_of(at) for item_id, (at, _) in signed.items() if item_id not in placed}
    fixes = links.fixes_after_signoff(db, {i: at for i, (at, _) in placed.items()})
    for item_id, (at, levels) in placed.items():
        week = week_of(at)
        if week in unplaced_weeks:
            continue
        for rule_id, level in levels.items():
            risk = _rule_risk(db, rule_id, project_id, risks)
            if risk is None or level not in GATE_LEVELS:
                continue
            key = (week, "rule", rule_id, level, risk)
            if key not in buckets:
                buckets[key] = {} if rule_id in rule_observations.UNMEASURED_RULES else (
                    {"would_refuse": 0} if level == "observe" else {"refusals": 0, **(
                        {"refusals_then_changed": 0, "refusals_then_unchanged": 0}
                        if rule_id in judged_rules else {})})
            acc = buckets[key]
            acc["signed_off_items"] = acc.get("signed_off_items", 0) + 1
            acc["fixes_after_signoff"] = acc.get("fixes_after_signoff", 0) + fixes[item_id]
    for (week, source, *_), acc in buckets.items():
        if source == "rule" and week not in unplaced_weeks:
            acc.setdefault("signed_off_items", 0)
            acc.setdefault("fixes_after_signoff", 0)

    return [{**dict(zip(GATE_KEY, key)), **acc} for key, acc in sorted(buckets.items())]


# ---- v2 attention rows (GRPH-2374) ----------------------------------------------------------

def _in(when: datetime, since: datetime | None, until: datetime | None) -> bool:
    when = _aware(when)
    return ((since is None or when >= _aware(since))
            and (until is None or when < _aware(until)))


def first_signoffs(db: Session, project_id: str, *, since: datetime | None = None,
                   until: datetime | None = None) -> dict[str, datetime]:
    """Item id -> its FIRST sign-off time (`_first_signoff_events`, without the event's meta)."""
    return {item_id: at for item_id, (at, _) in _first_signoff_events(
        db, project_id, since=since, until=until).items()}


def _first_signoff_events(db: Session, project_id: str, *, since: datetime | None = None,
                          until: datetime | None = None) -> dict[str, tuple[datetime, dict]]:
    """Item id -> (time, meta) of its FIRST sign-off, for the items whose first sign-off
    falls in [`since`, `until`). The meta is the audit row's own, `{}` when it kept none;
    its `rules` are the rule levels at that moment (GRPH-2386). Read from the audit ledger
    (`events`, action `sign_off`), the same source `rule_measure` reads: the item row keeps
    no sign-off time, and `reviewed_by` is rewritten by a later sign-off.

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
    q = select(Event.target_id, Event.ts, Event.meta).where(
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

    first: dict[str, tuple[datetime, dict]] = {}
    for target, ts, meta in db.execute(q.order_by(Event.ts, Event.id)):
        item_id = item_of(target)
        if item_id is not None:
            first.setdefault(item_id, (_aware(ts), meta if isinstance(meta, dict) else {}))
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
#: counts in `signed_off_items` and in none of the three. A `performance` item (GRPH-3485)
#: is one of those: it has no column of its own yet, so it counts in `signed_off_items` only.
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


# ---- v2 line and delivery rows (GRPH-2375) ---------------------------------------------------

#: Created-to-done buckets of a delivery row: (column, lower bound s inclusive, upper bound s
#: exclusive). An edge falls in the higher bucket: exactly 1 hour is `1h_to_4h`.
DELIVERY_BUCKETS = (
    ("under_1h", 0, 3600),
    ("1h_to_4h", 3600, 4 * 3600),
    ("4h_to_24h", 4 * 3600, 24 * 3600),
    ("1d_to_3d", 24 * 3600, 3 * 86400),
    ("3d_to_7d", 3 * 86400, 7 * 86400),
    ("over_7d", 7 * 86400, None),
)


def delivery_rows(db: Session, project_id: str, *, since: datetime | None = None,
                  until: datetime | None = None) -> list[dict]:
    """One row per ISO week (UTC) of the items done that week, counted into created-to-done
    buckets. Every bucket of a row that exists is sent, 0 included. An item recorded as done
    before it was created has no duration and is in no bucket; a week with no item in any
    bucket has no row."""
    q = select(Item.created_at, Item.done_at).where(
        Item.project_id == project_id, Item.done_at.is_not(None))
    if since is not None:
        q = q.where(Item.done_at >= since)
    if until is not None:
        q = q.where(Item.done_at < until)
    buckets: dict[str, dict] = {}
    for created, done in db.execute(q):
        seconds = int((_aware(done) - _aware(created)).total_seconds())
        if seconds < 0:
            continue
        acc = buckets.setdefault(week_of(done), {name: 0 for name, _, _ in DELIVERY_BUCKETS})
        for name, low, high in DELIVERY_BUCKETS:
            if seconds >= low and (high is None or seconds < high):
                acc[name] += 1
                break
    return [{"week": week, **acc} for week, acc in sorted(buckets.items())]


def line_rows(db: Session, project_id: str, *, since: datetime | None = None,
              until: datetime | None = None) -> list[dict]:
    """One row per ISO week (UTC) of the project's fixes (`kind` `fix`): `fixes_created`
    (week of `created_at`), `fixes_done` (week of `done_at`), `fixes_found_by_agent` (created
    that week with a `found_during` link: filed while an agent held an item),
    `blocking_fixes_done` (done that week with an item depending on it by the blocking-fix
    link), `blocked_seconds` with `blocked_count` (the created-to-done time of those blocking
    fixes: how long the blocked item had a fix in front of it), `fixes_refixed` (counted in
    the week the ORIGINAL fix was done, see `links.fixes_refixed`) and `line_tokens_in` /
    `line_tokens_out` (tokens of attempts on fix items, in the attempt's week).

    A sum with nothing behind it is omitted, never 0: `blocked_seconds` when no blocking fix
    was done, the token sums when no attempt reported tokens. A week with nothing in any
    column has no row."""
    from app.models import Link
    from app.services import links as links_svc
    from app.services.items import BLOCKING_FIX_REASON

    def span(col):
        clauses = []
        if since is not None:
            clauses.append(col >= since)
        if until is not None:
            clauses.append(col < until)
        return clauses

    buckets: dict[str, dict] = {}

    def bucket(when: datetime) -> dict:
        return buckets.setdefault(week_of(when), {
            "fixes_created": 0, "fixes_done": 0, "fixes_found_by_agent": 0,
            "blocking_fixes_done": 0, "blocked_seconds": 0, "blocked_count": 0,
            "fixes_refixed": 0, "line_tokens_in": 0, "line_tokens_out": 0, "_tokens": 0})

    base = (Item.project_id == project_id, Item.kind == "fix")
    created = list(db.execute(select(Item.id, Item.created_at).where(
        *base, *span(Item.created_at))))
    found = set(db.scalars(select(Link.a).where(
        Link.type == "found_during", Link.a.in_([i for i, _ in created])))) if created else set()
    for item_id, at in created:
        acc = bucket(at)
        acc["fixes_created"] += 1
        if item_id in found:
            acc["fixes_found_by_agent"] += 1

    done = {i: (c, d) for i, c, d in db.execute(select(
        Item.id, Item.created_at, Item.done_at).where(
        *base, Item.done_at.is_not(None), *span(Item.done_at)))}
    blocking = set(db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.reason == BLOCKING_FIX_REASON,
        Link.b.in_(list(done))))) if done else set()
    for item_id, (made, at) in done.items():
        acc = bucket(at)
        acc["fixes_done"] += 1
        if item_id in blocking:
            acc["blocking_fixes_done"] += 1
            seconds = int((_aware(at) - _aware(made)).total_seconds())
            if seconds >= 0:
                acc["blocked_seconds"] += seconds
                acc["blocked_count"] += 1
    for item_id in links_svc.fixes_refixed(db, {i: _aware(d) for i, (_, d) in done.items()}):
        bucket(done[item_id][1])["fixes_refixed"] += 1

    tq = select(AttemptTelemetry.derived_at, AttemptTelemetry.tokens_in,
                AttemptTelemetry.tokens_out).join(Item, Item.id == AttemptTelemetry.item_id).where(
        AttemptTelemetry.project_id == project_id, Item.kind == "fix",
        AttemptTelemetry.tokens_in.is_not(None), AttemptTelemetry.tokens_out.is_not(None),
        *span(AttemptTelemetry.derived_at))
    for at, tin, tout in db.execute(tq):
        acc = bucket(at)
        acc["line_tokens_in"] += int(tin)
        acc["line_tokens_out"] += int(tout)
        acc["_tokens"] += 1

    out: list[dict] = []
    for week, acc in sorted(buckets.items()):
        row = {"week": week, **acc}
        if not row.pop("_tokens"):
            del row["line_tokens_in"], row["line_tokens_out"]
        if not acc["blocked_count"]:
            del row["blocked_seconds"]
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


#: The v2 row kinds of a body: body key -> the function that reads them (GRPH-2375).
V2_KINDS = {"gate_rows": "gate_rows", "line_rows": "line_rows",
            "attention_rows": "attention_rows", "delivery_rows": "delivery_rows"}


def weekly_bodies(db: Session, project_id: str, *, now: datetime, weeks: int,
                  v2: bool = False) -> list[dict]:
    """The `POST /api/sync/work-summary` bodies for one project: one per week, oldest first.

    The console takes one week per request and replaces that week's rows whole (its
    contract, "The weekly work summary"), so each body carries every attempt cell and the
    item counts of its week. The window is the current week and the `weeks - 1` before it,
    recomputed now; nothing is carried over from an earlier push.

    Each of the newest `RECENT_WEEKS` weeks is always sent, so a week whose counts fell to
    nothing still reaches the console: its item counts arrive as measured zeros and its
    attempt cells, omitted, are cleared. An older week (only a first push reaches back that
    far) is sent only when it has a row: an empty week there would say nothing new.

    With `v2` (the console advertises `work_summary_v2`) every v1 part stays and the body
    also carries `gate_rows`, `line_rows`, `attention_rows` and `delivery_rows`: the week's
    rows of each kind, a list that is empty when the week has none. Rows are never made up to
    fill the shape.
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

    v2_rows: dict[str, dict[str, list[dict]]] = {}
    if v2:
        for kind, fn in V2_KINDS.items():
            by_week: dict[str, list[dict]] = {}
            for row in globals()[fn](db, project_id, since=since, until=until):
                cell = dict(row)
                by_week.setdefault(cell.pop("week"), []).append(cell)
            v2_rows[kind] = by_week

    out: list[dict] = []
    for back in range(weeks - 1, -1, -1):
        week = week_of(start - timedelta(weeks=back))
        recent = back < RECENT_WEEKS
        if not recent and week not in attempts and week not in items and not any(
                week in by_week for by_week in v2_rows.values()):
            continue
        body: dict = {"record": "work_summary", "week": week}
        if week in attempts:
            body["attempts"] = attempts[week]
        body["item_counts"] = items.get(week) or dict(_ITEM_COUNTS_ZERO)
        for kind, by_week in v2_rows.items():
            body[kind] = by_week.get(week, [])
        out.append(body)
    return out
