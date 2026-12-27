"""GRPH-P121 Work summary v1 — attempt rows and item rows.

Attempt rows: one row per ISO week (UTC) and cell (tier_requested, tier_source, vendor,
model). A sum covers only the attempts that stored its value, its count says how many,
and a sum no attempt stored is omitted rather than sent as 0.

Item rows: one row per ISO week (UTC) with items created, items done, and the sum and
count of created-to-done seconds for the items done that week.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import AttemptTelemetry, Item, Project
from app.services import observations, work_summary
from app.services.harness import week_of

# Two Mondays a week apart, both well inside their ISO week.
W1 = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
W2 = W1 + timedelta(days=7)
CHEAP = dict(tier_requested="cheap", tier_source="decider", vendor="anthropic", model="haiku")
FRONT = dict(tier_requested="frontier", tier_source="holdout", vendor="openai", model="gpt")


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(db):
    db.add(Project(id="ws", name="Work summary", tag="WS"))
    db.add(Project(id="other", name="Other", tag="OT"))
    db.commit()
    return "ws"


_n = 0


def _attempt(db, *, at, cell, outcome="signed_off", project="ws", tokens=None,
             wall=None, c2f=None):
    global _n
    _n += 1
    db.add(AttemptTelemetry(
        id=f"at-ws-{_n}", project_id=project, outcome=outcome, derived_at=at,
        tokens_in=tokens[0] if tokens else None, tokens_out=tokens[1] if tokens else None,
        wall_seconds=wall, claim_to_finish_s=c2f, **cell))


def _by_key(rows):
    return {(r["week"], r["tier_requested"], r["tier_source"], r["vendor"], r["model"]): r
            for r in rows}


def test_two_weeks_two_cells_one_row_each_with_sums_and_counts(db, proj):
    _attempt(db, at=W1, cell=CHEAP, outcome="signed_off", tokens=(100, 10), wall=60, c2f=90)
    _attempt(db, at=W1 + timedelta(hours=1), cell=CHEAP, outcome="bounced",
             tokens=(200, 20), wall=30, c2f=40)
    # No token report and no timing: counts as finished, adds to no sum and no count.
    _attempt(db, at=W1 + timedelta(hours=2), cell=CHEAP, outcome="released")
    _attempt(db, at=W1, cell=FRONT, outcome="blocked", tokens=(5, 1))
    _attempt(db, at=W2, cell=CHEAP, outcome="signed_off", wall=7)
    _attempt(db, at=W2, cell=FRONT, outcome="signed_off", tokens=(1000, 100), c2f=11)
    _attempt(db, at=W2, cell=FRONT, outcome="bounced", tokens=(3, 2), c2f=4)
    # Another project and an unfinished attempt never count here.
    _attempt(db, at=W1, cell=CHEAP, project="other", tokens=(9, 9))
    db.add(AttemptTelemetry(id="at-ws-open", project_id="ws", tokens_in=77, tokens_out=7,
                            **CHEAP))
    db.commit()

    rows = work_summary.attempt_rows(db, proj)
    got = _by_key(rows)
    w1, w2 = week_of(W1), week_of(W2)
    assert w1 != w2
    assert len(rows) == 4

    c1 = got[(w1, "cheap", "decider", "anthropic", "haiku")]
    assert c1["attempts_finished"] == 3
    assert (c1["signed_off"], c1["bounced"], c1["blocked"], c1["released"]) == (1, 1, 0, 1)
    assert (c1["tokens_in"], c1["tokens_out"], c1["tokens_attempts"]) == (300, 30, 2)
    assert (c1["wall_seconds"], c1["wall_attempts"]) == (90, 2)
    assert (c1["claim_to_finish_seconds"], c1["claim_to_finish_attempts"]) == (130, 2)

    f1 = got[(w1, "frontier", "holdout", "openai", "gpt")]
    assert f1["attempts_finished"] == 1 and f1["blocked"] == 1
    assert (f1["tokens_in"], f1["tokens_out"], f1["tokens_attempts"]) == (5, 1, 1)
    # Measured as "no attempt reported timing": counts sent as 0, sums omitted.
    assert f1["wall_attempts"] == 0 and "wall_seconds" not in f1
    assert f1["claim_to_finish_attempts"] == 0 and "claim_to_finish_seconds" not in f1

    c2 = got[(w2, "cheap", "decider", "anthropic", "haiku")]
    assert c2["attempts_finished"] == 1
    assert c2["tokens_attempts"] == 0
    assert "tokens_in" not in c2 and "tokens_out" not in c2
    assert (c2["wall_seconds"], c2["wall_attempts"]) == (7, 1)

    f2 = got[(w2, "frontier", "holdout", "openai", "gpt")]
    assert (f2["signed_off"], f2["bounced"], f2["attempts_finished"]) == (1, 1, 2)
    assert (f2["tokens_in"], f2["tokens_out"], f2["tokens_attempts"]) == (1003, 102, 2)
    assert (f2["claim_to_finish_seconds"], f2["claim_to_finish_attempts"]) == (15, 2)


def test_unreported_tokens_are_omitted_never_sent_as_zero(db, proj):
    _attempt(db, at=W1, cell=CHEAP)
    _attempt(db, at=W1, cell=CHEAP)
    db.commit()
    (row,) = work_summary.attempt_rows(db, proj)
    assert row["attempts_finished"] == 2
    assert row["tokens_attempts"] == 0
    assert "tokens_in" not in row and "tokens_out" not in row


def test_measured_zero_is_sent_as_zero(db, proj):
    _attempt(db, at=W1, cell=CHEAP, tokens=(0, 0), wall=0)
    db.commit()
    (row,) = work_summary.attempt_rows(db, proj)
    assert (row["tokens_in"], row["tokens_out"], row["tokens_attempts"]) == (0, 0, 1)
    assert (row["wall_seconds"], row["wall_attempts"]) == (0, 1)
    assert row["bounced"] == 0


def test_half_a_token_report_adds_to_neither_sum(db, proj):
    # The pair shares one count, so it only ever describes attempts that stored both.
    _attempt(db, at=W1, cell=CHEAP, tokens=(50, 5))
    db.add(AttemptTelemetry(id="at-ws-half", project_id="ws", outcome="signed_off",
                            derived_at=W1, tokens_in=999, **CHEAP))
    db.commit()
    (row,) = work_summary.attempt_rows(db, proj)
    assert row["attempts_finished"] == 2
    assert (row["tokens_in"], row["tokens_out"], row["tokens_attempts"]) == (50, 5, 1)


def test_window_bounds_the_rows(db, proj):
    _attempt(db, at=W1, cell=CHEAP)
    _attempt(db, at=W2, cell=CHEAP)
    db.commit()
    rows = work_summary.attempt_rows(db, proj, since=W2 - timedelta(days=1))
    assert [r["week"] for r in rows] == [week_of(W2)]
    rows = work_summary.attempt_rows(db, proj, until=W2 - timedelta(days=1))
    assert [r["week"] for r in rows] == [week_of(W1)]


@pytest.mark.parametrize("part", ["tier_requested", "tier_source", "vendor", "model"])
@pytest.mark.parametrize("blank", [None, ""])
def test_attempt_with_an_unrecorded_cell_part_is_left_out(db, proj, part, blank):
    _attempt(db, at=W1, cell=CHEAP)
    _attempt(db, at=W1, cell={**CHEAP, part: blank})
    db.commit()
    rows = work_summary.attempt_rows(db, proj)
    assert len(rows) == 1 and rows[0]["attempts_finished"] == 1
    for r in rows:
        for k in ("tier_requested", "tier_source", "vendor", "model"):
            assert isinstance(r[k], str) and 1 <= len(r[k]) <= 128


def test_bare_attempt_yields_no_row_and_rows_carry_no_ids(db, proj):
    db.add(AttemptTelemetry(id="at-ws-bare", project_id="ws", outcome="bounced",
                            derived_at=W1))
    _attempt(db, at=W1, cell=CHEAP)
    db.commit()
    (row,) = work_summary.attempt_rows(db, proj)
    assert set(row) == {
        "week", "tier_requested", "tier_source", "vendor", "model", "attempts_finished",
        "signed_off", "bounced", "blocked", "released", "tokens_attempts",
        "wall_attempts", "claim_to_finish_attempts"}


# --- item rows (GRPH-2363) ---------------------------------------------------------------

ITEM_KEYS = {"week", "items_created", "items_done", "created_to_done_seconds",
             "created_to_done_count"}


def _item(db, *, created, done=None, status="next", project="ws"):
    global _n
    _n += 1
    row = Item(id=f"it-ws-{_n}", project_id=project, number=_n, title=f"secret title {_n}",
               status="done" if done is not None else status, created_at=created)
    if done is not None:
        # The status event stamped "now"; the fixture needs the item done at a known time.
        row.done_at = done
    db.add(row)
    return row


def test_item_rows_match_a_fixture_of_items_across_two_weeks(db, proj):
    _item(db, created=W1, done=W1 + timedelta(hours=2))                 # 7200 s, in W1
    _item(db, created=W1 + timedelta(hours=1), done=W2)                 # done in W2
    _item(db, created=W1 + timedelta(days=2))                           # never done
    _item(db, created=W2, done=W2 + timedelta(seconds=90))              # 90 s, in W2
    _item(db, created=W2 + timedelta(days=1), status="in_progress")
    # Another project's items never count here.
    _item(db, created=W1, done=W1 + timedelta(hours=5), project="other")
    _item(db, created=W2, project="other")
    db.commit()

    rows = work_summary.item_rows(db, proj)
    w1, w2 = week_of(W1), week_of(W2)
    assert [r["week"] for r in rows] == [w1, w2]
    first, second = rows
    assert first == {"week": w1, "items_created": 3, "items_done": 1,
                     "created_to_done_seconds": 7200, "created_to_done_count": 1}
    carried = int((W2 - (W1 + timedelta(hours=1))).total_seconds())
    assert second == {"week": w2, "items_created": 2, "items_done": 2,
                      "created_to_done_seconds": carried + 90, "created_to_done_count": 2}


def test_item_row_is_one_sum_per_week_and_carries_no_item_field(db, proj):
    for n in range(5):
        _item(db, created=W1 + timedelta(hours=n), done=W1 + timedelta(hours=n, seconds=10))
    db.commit()
    (row,) = work_summary.item_rows(db, proj)
    assert set(row) == ITEM_KEYS
    assert (row["items_created"], row["items_done"]) == (5, 5)
    assert (row["created_to_done_seconds"], row["created_to_done_count"]) == (50, 5)
    assert all(isinstance(v, int) for k, v in row.items() if k != "week")


def test_item_week_with_nothing_done_sends_zero_counts_and_omits_the_sum(db, proj):
    _item(db, created=W1)
    db.commit()
    (row,) = work_summary.item_rows(db, proj)
    assert row == {"week": week_of(W1), "items_created": 1, "items_done": 0,
                   "created_to_done_count": 0}


def test_item_week_with_nothing_created_sends_created_as_zero(db, proj):
    _item(db, created=W1, done=W2)
    db.commit()
    rows = {r["week"]: r for r in work_summary.item_rows(db, proj)}
    assert rows[week_of(W2)]["items_created"] == 0
    assert rows[week_of(W2)]["items_done"] == 1
    assert rows[week_of(W1)]["items_done"] == 0


def test_reopened_item_leaves_the_done_count_on_the_next_read(db, proj):
    kept = _item(db, created=W1, done=W1 + timedelta(minutes=5))
    db.commit()
    (row,) = work_summary.item_rows(db, proj)
    assert (row["items_done"], row["created_to_done_seconds"]) == (1, 300)

    kept.status = "next"
    db.commit()
    (row,) = work_summary.item_rows(db, proj)
    # Measured and now zero: sent as 0, not left out of the row.
    assert row == {"week": week_of(W1), "items_created": 1, "items_done": 0,
                   "created_to_done_count": 0}


def test_item_window_bounds_created_and_done_alike(db, proj):
    _item(db, created=W1, done=W2)
    _item(db, created=W2 + timedelta(hours=1))
    db.commit()
    edge = W2 - timedelta(days=1)

    (late,) = work_summary.item_rows(db, proj, since=edge)
    # The first item was created before the window: it is done in it, with its whole age.
    assert late == {"week": week_of(W2), "items_created": 1, "items_done": 1,
                    "created_to_done_seconds": 7 * 86400, "created_to_done_count": 1}

    (early,) = work_summary.item_rows(db, proj, until=edge)
    assert early == {"week": week_of(W1), "items_created": 1, "items_done": 0,
                     "created_to_done_count": 0}

    # `since` is inclusive and `until` exclusive, on both timestamps.
    assert work_summary.item_rows(db, proj, since=W1, until=W2) == [early]


def test_item_done_before_it_was_created_counts_done_and_adds_to_no_sum(db, proj):
    _item(db, created=W1, done=W1 - timedelta(seconds=30))
    db.commit()
    (row,) = work_summary.item_rows(db, proj)
    assert row == {"week": week_of(W1), "items_created": 1, "items_done": 1,
                   "created_to_done_count": 0}

    _item(db, created=W1, done=W1 + timedelta(seconds=40))
    db.commit()
    (row,) = work_summary.item_rows(db, proj)
    assert (row["items_done"], row["created_to_done_seconds"],
            row["created_to_done_count"]) == (2, 40, 1)


def test_item_created_already_done_is_a_measured_zero_seconds(db, proj):
    # An item created with status done has `done_at` stamped at construction and
    # `created_at` defaulted at flush, a few microseconds later. That is 0 seconds, measured.
    _item(db, created=W1, done=W1 - timedelta(microseconds=400))
    db.commit()
    (row,) = work_summary.item_rows(db, proj)
    assert (row["items_created"], row["items_done"]) == (1, 1)
    assert (row["created_to_done_seconds"], row["created_to_done_count"]) == (0, 1)


# ---- GRPH-2372: the `fixes` link behind fixes_after_signoff and fixes_refixed ----------------

def _wsitem(db, n, *, created, kind="fix"):
    from app.models import Item
    db.add(Item(id=f"ws-fx-{n}", project_id="ws", number=1000 + n, title="t", kind=kind,
                status="next", created_at=created))
    db.commit()
    return f"ws-fx-{n}"


def test_fixes_after_signoff_counts_day_30_not_day_31_and_unlinked_never(db, proj):
    from app.services import links

    signed = _wsitem(db, 1, created=W1 - timedelta(days=3), kind="feature")
    in_window = _wsitem(db, 2, created=W1 + timedelta(days=30))
    day31 = _wsitem(db, 3, created=W1 + timedelta(days=31))
    _wsitem(db, 4, created=W1 + timedelta(days=1))  # filed with no link: counts in neither
    for f in (in_window, day31):
        links.create_link(db, a=f, b=signed, type_="fixes", project_id="ws")

    assert links.fixes_after_signoff(db, {signed: W1}) == {signed: 1}


def test_fixes_refixed_counts_the_original_within_30_days_of_done(db, proj):
    from app.services import links

    target = _wsitem(db, 10, created=W1 - timedelta(days=10), kind="feature")
    a = _wsitem(db, 11, created=W1 - timedelta(days=2))     # done at W1
    b = _wsitem(db, 12, created=W1 + timedelta(days=5))     # fixes A within 30 days
    c = _wsitem(db, 13, created=W1 + timedelta(days=50))    # fixes B, 45 days after B done
    lone = _wsitem(db, 14, created=W1 - timedelta(days=1))  # done, never refixed
    late = _wsitem(db, 15, created=W1 + timedelta(days=40))  # same target as `lone`, too late
    sib = _wsitem(db, 16, created=W1 - timedelta(days=1))   # done, a later fix hits its target
    links.create_link(db, a=a, b=target, type_="fixes", project_id="ws")
    links.create_link(db, a=b, b=a, type_="fixes", project_id="ws")
    links.create_link(db, a=c, b=b, type_="fixes", project_id="ws")
    other = _wsitem(db, 17, created=W1 - timedelta(days=9), kind="feature")
    links.create_link(db, a=lone, b=other, type_="fixes", project_id="ws")
    links.create_link(db, a=late, b=other, type_="fixes", project_id="ws")
    links.create_link(db, a=sib, b=target, type_="fixes", project_id="ws")

    done = {a: W1, b: W1 + timedelta(days=5), lone: W1, sib: W1 - timedelta(days=1)}
    # A: refixed by B. B: C came 45 days after B was done. lone: the only later fix of its
    # target is day 40. sib: A was filed before sib was done, but B? B fixes A, not `target`,
    # and no later fix of `target` exists after sib was done -> not refixed.
    assert links.fixes_refixed(db, done) == {a}

    # A later fix of the SAME target within 30 days of the original being done counts.
    d = _wsitem(db, 18, created=W1 + timedelta(days=3))
    links.create_link(db, a=d, b=target, type_="fixes", project_id="ws")
    assert links.fixes_refixed(db, done) == {a, sib}


# ---- GRPH-2370: v2 gate rows -----------------------------------------------------------------
#
# A refusal is a catch when the item's commit or evidence changed before its NEXT pass, and
# friction when the next pass came on the same work. One with no pass yet is in `refusals`
# only. Rule refusals are `refusal` observations; a rule's pass is the closed hold
# (`rule_held`) carrying a work mark. Review refusals are `bounce` events with a recorded
# kind; the review pass is the item's next `sign_off` event.

SAB = "review.sabotage_required"   # a library rule marked high
ENGINE = "build.engine_evidence"   # a library rule marked high
ADVERSARIAL = "review.adversarial_evidence"   # refuses a sign-off; its pass is recorded nowhere
RISK_OF_ADVERSARIAL = "high"
_g = 0


def _gitem(db, n=None):
    global _g
    _g += 1
    db.add(Item(id=f"ws-g-{_g}", project_id="ws", number=2000 + _g, title="t", status="review"))
    db.commit()
    return f"ws-g-{_g}"


def _mark(commit="a" * 40, evidence=1):
    return {"commit": commit, "evidence": evidence}


def _refusal(db, item, at, *, rule=SAB, work=None):
    from app.models import Observation
    global _g
    _g += 1
    ref = {"event_id": _g}
    if work is not None:
        ref["work"] = work
    db.add(Observation(project_id="ws", item_id=item, kind="refusal", stage="review",
                       rule_id=rule, dedupe_key=f"refusal:t:{_g}", ref=ref, occurred_at=at))
    db.commit()


def _held(db, item, at, *, rule=SAB, work=None):
    from app.models import Observation
    global _g
    _g += 1
    ref = {"seconds": 1}
    if work is not None:
        ref["work"] = work
    db.add(Observation(project_id="ws", item_id=item, kind="rule_held", stage="review",
                       rule_id=rule, dedupe_key=f"held:t:{_g}", ref=ref, occurred_at=at))
    db.commit()


def _event(db, action, item, at, **meta):
    from app.models import Event
    db.add(Event(ts=at, actor_type="apikey", surface="mcp", action=action, target_type="",
                 target_id=item, project_id="ws", meta=meta or None))
    db.commit()


def _gates(db, **kw):
    return {(r["week"], r["source"], r["rule_id"], r["level"], r["risk_class"]): r
            for r in work_summary.gate_rows(db, "ws", **kw)}


def _counts(row):
    return (row["refusals"], row["refusals_then_changed"], row["refusals_then_unchanged"])


def test_a_refusal_then_a_changed_commit_is_one_catch(db, proj):
    """Sabotage: make `_judge` compare nothing (always `unchanged`) and this fails."""
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark("a" * 40, 1))
    _held(db, it, W1 + timedelta(hours=2), work=_mark("b" * 40, 1))
    row = _gates(db)[(week_of(W1), "rule", SAB, "enforce", "high")]
    assert _counts(row) == (1, 1, 0)


def test_a_refusal_then_new_evidence_on_the_same_commit_is_a_catch(db, proj):
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark(evidence=1))
    _held(db, it, W1 + timedelta(hours=2), work=_mark(evidence=2))
    assert _counts(_gates(db)[(week_of(W1), "rule", SAB, "enforce", "high")]) == (1, 1, 0)


def test_a_refusal_then_an_unchanged_pass_is_one_friction(db, proj):
    """Sabotage: make `_judge` always return `changed` and this fails."""
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark())
    _held(db, it, W1 + timedelta(hours=2), work=_mark())
    assert _counts(_gates(db)[(week_of(W1), "rule", SAB, "enforce", "high")]) == (1, 0, 1)


def test_a_refusal_with_no_pass_yet_counts_in_refusals_only(db, proj):
    """Sabotage: count an unresolved refusal as friction and this fails."""
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark())
    row = _gates(db)[(week_of(W1), "rule", SAB, "enforce", "high")]
    assert _counts(row) == (1, 0, 0)
    assert "would_refuse" not in row and "passes" not in row


def test_each_refusal_is_judged_against_the_next_pass_only(db, proj):
    """Two refusals before one pass are each judged against that pass; a later pass on
    changed work does not turn them into catches, and the refusal after the first pass is
    judged against the second."""
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark(evidence=1))
    _refusal(db, it, W1 + timedelta(hours=1), work=_mark(evidence=1))
    _held(db, it, W1 + timedelta(hours=2), work=_mark(evidence=1))      # friction for both
    _refusal(db, it, W1 + timedelta(hours=3), work=_mark(evidence=1))
    _held(db, it, W1 + timedelta(hours=4), work=_mark(evidence=3))      # a catch
    assert _counts(_gates(db)[(week_of(W1), "rule", SAB, "enforce", "high")]) == (3, 1, 2)


def test_an_override_or_an_unmarked_refusal_resolves_nothing(db, proj):
    """A hold closed by a person's override carries no mark: not a pass. A refusal recorded
    before marks were kept cannot be judged. Both stay in `refusals` and in neither split."""
    overridden, old = _gitem(db), _gitem(db)
    _refusal(db, overridden, W1, work=_mark())
    _held(db, overridden, W1 + timedelta(hours=1))                     # override: no mark
    _refusal(db, old, W1)                                              # no mark
    _held(db, old, W1 + timedelta(hours=1), work=_mark())
    assert _counts(_gates(db)[(week_of(W1), "rule", SAB, "enforce", "high")]) == (2, 0, 0)


def test_a_pass_after_an_override_does_not_reach_back_over_it(db, proj):
    """`against the item's next pass and nothing later`: the override closed the first
    refusal's hold with no mark, so that refusal stays unresolved for good. The marked pass
    that follows belongs to the second refusal only. Sabotage: skip unmarked closes when
    collecting a rule's passes and the first refusal is judged against the later pass."""
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark(evidence=1))
    _held(db, it, W1 + timedelta(hours=1))                             # override: no mark
    _refusal(db, it, W1 + timedelta(hours=2), work=_mark(evidence=1))
    _held(db, it, W1 + timedelta(hours=3), work=_mark(evidence=1))      # friction for the 2nd
    assert _counts(_gates(db)[(week_of(W1), "rule", SAB, "enforce", "high")]) == (2, 0, 1)


def test_the_same_count_of_different_evidence_is_a_catch(db, proj):
    """A refused call's receipts are never stored, so `[a note]` refused and `[a sabotage]`
    passed carry the same count. The digest is what tells them apart."""
    it = _gitem(db)
    _refusal(db, it, W1, work={**_mark(evidence=2), "digest": "aaaa"})
    _held(db, it, W1 + timedelta(hours=1), work={**_mark(evidence=2), "digest": "bbbb"})
    assert _counts(_gates(db)[(week_of(W1), "rule", SAB, "enforce", "high")]) == (1, 1, 0)


def test_a_rule_whose_pass_is_never_recorded_sends_no_split(db, proj):
    """Only a sign-off's library rules and the engine-evidence rule close a hold. Any other
    rule's refusal can never be resolved, so its row says how many it refused and omits both
    splits: a 0 would read as "none was a catch", which nobody measured. Sabotage: pass
    `judged=True` for every rule in `gate_rows` and this fails."""
    assert ADVERSARIAL not in work_summary._pass_recorded_rules()
    it = _gitem(db)
    _refusal(db, it, W1, rule=ADVERSARIAL, work=_mark())
    _held(db, it, W1 + timedelta(hours=1), rule=ADVERSARIAL, work=_mark())   # never written live
    _refusal(db, it, W1, rule=SAB, work=_mark())
    rows = _gates(db)
    assert rows[(week_of(W1), "rule", ADVERSARIAL, "enforce", RISK_OF_ADVERSARIAL)] == {
        "week": week_of(W1), "source": "rule", "rule_id": ADVERSARIAL, "level": "enforce",
        "risk_class": RISK_OF_ADVERSARIAL, "refusals": 1,
        "signed_off_items": 0, "fixes_after_signoff": 0}   # no sign-off that week: a real 0
    assert _counts(rows[(week_of(W1), "rule", SAB, "enforce", "high")]) == (1, 0, 0)


def test_the_rules_a_gate_passes_are_the_rules_whose_refusals_are_judged():
    """`_pass_recorded_rules` is the set the two `on_rules_passed` callers hand over. A rule
    added to a sign-off's set is judged with no change here; one handed over by a new caller
    has to be added, and this is the reminder."""
    from pathlib import Path

    import app
    from app.services import fleet, items

    assert work_summary._pass_recorded_rules() == {*fleet.SIGN_OFF_RULES,
                                                   items.ENGINE_EVIDENCE_RULE}
    root = Path(app.__file__).parent
    callers = sorted(str(f.relative_to(root)) for f in root.rglob("*.py")
                     if ".on_rules_passed(" in f.read_text())
    assert callers == ["services/fleet.py", "services/items.py"]


def test_two_rules_on_one_item_each_count_in_their_own_row(db, proj):
    it = _gitem(db)
    _refusal(db, it, W1, rule=SAB, work=_mark())
    _refusal(db, it, W1, rule=ENGINE, work=_mark())
    _held(db, it, W1 + timedelta(hours=1), rule=SAB, work=_mark())
    _held(db, it, W1 + timedelta(hours=1), rule=ENGINE, work=_mark(evidence=2))
    rows = _gates(db)
    assert _counts(rows[(week_of(W1), "rule", SAB, "enforce", "high")]) == (1, 0, 1)
    assert _counts(rows[(week_of(W1), "rule", ENGINE, "enforce", "high")]) == (1, 1, 0)


def test_an_unmarked_rule_is_in_no_row(db, proj):
    it = _gitem(db)
    _refusal(db, it, W1, rule="no.such_rule", work=_mark())
    assert work_summary.gate_rows(db, "ws") == []


def test_a_refusal_counts_in_its_own_week_and_resolves_across_weeks(db, proj):
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark())
    _held(db, it, W2, work=_mark("c" * 40))
    rows = _gates(db)
    assert set(rows) == {(week_of(W1), "rule", SAB, "enforce", "high")}
    assert _counts(rows[(week_of(W1), "rule", SAB, "enforce", "high")]) == (1, 1, 0)
    # The push window bounds the refusals, not the pass that resolves them.
    assert work_summary.gate_rows(db, "ws", since=W2 - timedelta(days=1)) == []
    only = _gates(db, since=W1 - timedelta(days=1), until=W1 + timedelta(days=1))
    assert _counts(only[(week_of(W1), "rule", SAB, "enforce", "high")]) == (1, 1, 0)


def test_review_bounces_count_by_kind_and_a_kindless_bounce_is_in_no_row(db, proj):
    caught, friction, open_, kindless = _gitem(db), _gitem(db), _gitem(db), _gitem(db)
    _event(db, "bounce", caught, W1, bounce_kind="defect", work=_mark("a" * 40, 2))
    _event(db, "sign_off", caught, W1 + timedelta(hours=5), work=_mark("b" * 40, 4))
    _event(db, "bounce", friction, W1, bounce_kind="record", work=_mark("a" * 40, 2))
    _event(db, "sign_off", friction, W1 + timedelta(hours=5), work=_mark("a" * 40, 2))
    _event(db, "bounce", open_, W1, bounce_kind="defect", work=_mark())
    _event(db, "bounce", kindless, W1, work=_mark())
    rows = _gates(db)
    assert set(rows) == {(week_of(W1), "review", "", "enforce", "high"),
                         (week_of(W1), "review", "", "enforce", "standard")}
    assert _counts(rows[(week_of(W1), "review", "", "enforce", "high")]) == (2, 1, 0)
    assert _counts(rows[(week_of(W1), "review", "", "enforce", "standard")]) == (1, 0, 1)


def test_a_sign_off_before_the_bounce_is_not_its_pass(db, proj):
    it = _gitem(db)
    _event(db, "sign_off", it, W1 - timedelta(hours=1), work=_mark())
    _event(db, "bounce", it, W1, bounce_kind="defect", work=_mark())
    assert _counts(_gates(db)[(week_of(W1), "review", "", "enforce", "high")]) == (1, 0, 0)


def test_observe_rows_carry_would_refuse_and_enforce_rows_carry_refusals(db, proj):
    """A rule switched observe, enforce, observe in one week: one `observe` row and one
    `enforce` row, each event in exactly one. Sabotage: add `would_refuse` events into the
    enforce bucket and this fails."""
    from app.models import RuleObservation

    it = _gitem(db)
    db.add(RuleObservation(project_id="ws", rule_id=SAB, outcome="would_refuse", item_id=it,
                           at=W1))
    _refusal(db, it, W1 + timedelta(days=1), work=_mark())
    db.add(RuleObservation(project_id="ws", rule_id=SAB, outcome="would_refuse", item_id=it,
                           at=W1 + timedelta(days=2)))
    db.add(RuleObservation(project_id="ws", rule_id=SAB, outcome="would_hold", item_id=it,
                           at=W1 + timedelta(days=2)))
    db.commit()
    rows = _gates(db)
    observe = rows[(week_of(W1), "rule", SAB, "observe", "high")]
    enforce = rows[(week_of(W1), "rule", SAB, "enforce", "high")]
    assert observe == {"week": week_of(W1), "source": "rule", "rule_id": SAB,
                       "level": "observe", "risk_class": "high", "would_refuse": 2,
                       "signed_off_items": 0, "fixes_after_signoff": 0}
    assert _counts(enforce) == (1, 0, 0) and "would_refuse" not in enforce


def test_gate_rows_carry_no_item_ids_or_text(db, proj):
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark())
    _event(db, "bounce", it, W1, bounce_kind="defect", work=_mark(), reason="secret words")
    _event(db, "sign_off", db.get(Item, it).key, W1 + timedelta(hours=1), work=_mark(),
           rules={SAB: "enforce", ADVERSARIAL: "enforce"})
    allowed = set(work_summary.GATE_KEY) | {"refusals", "refusals_then_changed",
                                            "refusals_then_unchanged", "would_refuse",
                                            "signed_off_items", "fixes_after_signoff"}
    for row in work_summary.gate_rows(db, "ws"):
        assert set(row) <= allowed, row
        assert it not in {str(v) for v in row.values()}


# ---- GRPH-2370 end to end: the marks the gates write ----------------------------------------

from tests.test_fleet_adversarial_gate import (  # noqa: E402  (helpers)
    SABOTAGE, _ok, _ready_for_review, _rpc)


@pytest.fixture()
def gate_proj(client, auth):
    return client.post("/api/projects", json={"name": "Gate rows"}, headers=auth).json()["id"]


@pytest.fixture()
def gkey(client, auth, gate_proj):
    return client.post("/api/api-keys", json={"name": "gate", "project_id": gate_proj},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def sabotage_rule_on(monkeypatch):
    from app.services import rule_toggles as T
    from app.services import rules as R

    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=SAB, stage="review", title="Sabotage required", summary="s", enforcement="enforced",
        enforcer=R.Enforcer("graphban_source", "app/services/fleet.py"),
        default_on=True, default_params={"min_tests_failed": 1}))


def _live_gates(db, project_id):
    db.expire_all()
    return {(r["source"], r["rule_id"], r["level"], r["risk_class"]): r
            for r in work_summary.gate_rows(db, project_id)}


def test_a_rule_refusal_then_the_sabotage_it_asked_for_is_a_catch(client, gkey, gate_proj,
                                                                  sabotage_rule_on):
    """The live path: the rule refuses a sign-off, the reviewer brings the sabotage it asked
    for and the sign-off lands. The receipt the rule read is a change to what it refused.
    Sabotage: drop `work=` from `on_rules_passed` in `fleet.sign_off` and this fails."""
    from app.db import SessionLocal

    item, reviewer = _ready_for_review(client, gkey, effort=0)
    err = _rpc(client, gkey, "sign_off", {"id": item, "agent_id": reviewer["agent_id"]})
    assert SAB in err["structuredContent"]["error"]["message"]
    _ok(client, gkey, "sign_off",
        {"id": item, "agent_id": reviewer["agent_id"], "evidence": [SABOTAGE]})
    with SessionLocal() as db:
        row = _live_gates(db, gate_proj)[("rule", SAB, "enforce", "high")]
    assert _counts(row) == (1, 1, 0)


def _set_level(project_id, level):
    """Put SAB at `level` in the project, as a stored toggle: `observe` is on and observing,
    `enforce` is on and active (what a person's promote leaves)."""
    from app.db import SessionLocal
    from app.models import RuleToggle, utcnow

    with SessionLocal() as db:
        row = db.query(RuleToggle).filter_by(rule_id=SAB, project_id=project_id).one_or_none()
        if row is None:
            row = RuleToggle(rule_id=SAB, project_id=project_id, on=True)
            db.add(row)
        row.on = True
        row.observing_since = utcnow() if level == "observe" else None
        db.commit()


def test_observe_mode_never_blocks_and_an_observe_enforce_observe_week_keeps_both_rows(
        client, gkey, gate_proj, sabotage_rule_on):
    """GRPH-2371, the live path. The same sign-off with no sabotage, three times in one week:
    observing, the rule lets it through and writes one `would_refuse`; enforcing, it refuses;
    observing again, it lets it through and writes another. The week has one `observe` row
    (would_refuse 2, no refusal counts) and one `enforce` row (refusals 1, no would_refuse):
    each event in exactly one row, nothing deleted by the switch back.
    Sabotage: make the observing branch of `fleet.require_reviewer_sabotage` raise, or count
    `would_refuse` into the enforce bucket in `gate_rows`, and this fails."""
    from app.db import SessionLocal
    from app.models import RuleObservation

    def attempt():
        item, reviewer = _ready_for_review(client, gkey, effort=0)
        res = _rpc(client, gkey, "sign_off", {"id": item, "agent_id": reviewer["agent_id"]})
        return item, res

    _set_level(gate_proj, "observe")
    first, res = attempt()
    assert not res.get("isError"), res
    assert _ok(client, gkey, "get_item_details", {"id": first})["status"] == "done"

    _set_level(gate_proj, "enforce")
    second, res = attempt()
    assert SAB in res["structuredContent"]["error"]["message"]
    assert _ok(client, gkey, "get_item_details", {"id": second})["status"] == "review"

    _set_level(gate_proj, "observe")
    third, res = attempt()
    assert not res.get("isError"), res
    assert _ok(client, gkey, "get_item_details", {"id": third})["status"] == "done"

    with SessionLocal() as db:
        observed = {o.item_id for o in db.query(RuleObservation).filter_by(
            project_id=gate_proj, rule_id=SAB, outcome="would_refuse")}
        rows = _live_gates(db, gate_proj)
    assert len(observed) == 2 and second not in observed
    assert {k for k in rows if k[1] == SAB} == {("rule", SAB, "observe", "high"),
                                                ("rule", SAB, "enforce", "high")}
    observe, enforce = rows[("rule", SAB, "observe", "high")], rows[("rule", SAB, "enforce", "high")]
    assert observe["would_refuse"] == 2 and "refusals" not in observe
    assert enforce["refusals"] == 1 and "would_refuse" not in enforce
    assert len({observe["week"], enforce["week"]}) == 1


NOTE = {"kind": "note", "detail": "read the diff"}


def _work_marks(db, item, kind):
    """The work marks on the item's observations of `kind`, oldest first."""
    from app.models import Observation
    from sqlalchemy import select

    return [(o.ref or {}).get("work") for o in db.scalars(select(Observation).where(
        Observation.item_id == item, Observation.kind == kind)
        .order_by(Observation.occurred_at, Observation.id))]


def test_an_identical_sign_off_refused_and_then_let_through_is_friction(
        client, gkey, gate_proj, sabotage_rule_on, monkeypatch):
    """The live friction path (GRPH-2370's bounce). The rule refuses a sign-off that brings a
    receipt; the rule stops applying with no change to the item and the IDENTICAL call lands.
    The refusal's mark counts what the refused call brought, as the pass's does, so the two
    are the same work. Marked from the stored record alone, the passing call's own receipt
    was the difference and every refusal read as a catch.
    Sabotage: drop `e.work = rule_work` in `fleet.sign_off`, or `refused_work(e)` from the
    SabotageRequired mapping in `mcp_server`, and this reads (1, 1, 0)."""
    from app.db import SessionLocal
    from app.services import fleet

    item, reviewer = _ready_for_review(client, gkey, effort=0)
    call = {"id": item, "agent_id": reviewer["agent_id"], "evidence": [NOTE]}
    err = _rpc(client, gkey, "sign_off", call)
    assert SAB in err["structuredContent"]["error"]["message"]
    monkeypatch.setattr(fleet, "require_reviewer_sabotage", lambda *a, **k: None)
    _ok(client, gkey, "sign_off", call)
    with SessionLocal() as db:
        row = _live_gates(db, gate_proj)[("rule", SAB, "enforce", "high")]
        (refused,), (passed,) = (_work_marks(db, item, k) for k in ("refusal", "rule_held"))
    assert _counts(row) == (1, 0, 1)
    assert refused == passed and set(refused) == {"commit", "evidence", "digest"}


@pytest.fixture()
def gate_scoped_key(client, auth, gate_proj):
    """A key that may send an attestation: only a `gate`-scoped key can (GRPH-3179)."""
    return client.post("/api/api-keys", json={"name": "gate-scoped", "project_id": gate_proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


PROBE = {"kind": "attestation", "adapter": "tests.probe", "commit": "0" * 40,
         "predicates": [{"name": "probe", "passed": True, "detail": "probe"}]}


def test_an_identical_sign_off_with_an_attestation_refused_and_let_through_is_friction(
        client, gate_scoped_key, gate_proj, sabotage_rule_on, monkeypatch):
    """GRPH-3179: the server stamps each new attestation with `recorded_at` (GRPH-3142). A
    refused call stores nothing, so the identical call sent again is stamped at a new time.
    The stamp is not the work: the two marks are equal and the gate row reads friction.
    Sabotage: drop the `_without_recorded_at` pass in `work_mark` and this reads (1, 1, 0)."""
    import time
    from app.db import SessionLocal
    from app.services import fleet

    gkey = gate_scoped_key
    item, reviewer = _ready_for_review(client, gkey, effort=0)
    call = {"id": item, "agent_id": reviewer["agent_id"], "evidence": [PROBE]}
    err = _rpc(client, gkey, "sign_off", call)
    assert SAB in err["structuredContent"]["error"]["message"]
    time.sleep(0.01)  # a later stamp, so a digest that read it would differ
    monkeypatch.setattr(fleet, "require_reviewer_sabotage", lambda *a, **k: None)
    _ok(client, gkey, "sign_off", call)
    with SessionLocal() as db:
        row = _live_gates(db, gate_proj)[("rule", SAB, "enforce", "high")]
        (refused,), (passed,) = (_work_marks(db, item, k) for k in ("refusal", "rule_held"))
    assert _counts(row) == (1, 0, 1)
    assert refused == passed


def test_work_mark_ignores_only_an_attestations_recorded_at():
    """The stamp is left off; anything else about the attestation still changes the digest."""
    from types import SimpleNamespace

    item = SimpleNamespace(evidence=[], head_commit="")
    mark = lambda rows: observations.work_mark(item, evidence=rows)["digest"]  # noqa: E731
    base = mark([{**PROBE, "recorded_at": "2026-01-01T00:00:00"}])
    assert base == mark([{**PROBE, "recorded_at": "2026-12-27T00:00:00"}]) == mark([PROBE])
    other = {**PROBE, "predicates": [{"name": "probe", "passed": False, "detail": "probe"}]}
    assert base != mark([{**other, "recorded_at": "2026-01-01T00:00:00"}])
    assert base != mark([{**PROBE, "commit": "1" * 40}])
    # a note's own `recorded_at`, were it to carry one, is not a server stamp
    note = {**NOTE, "recorded_at": "x"}
    assert mark([note]) != mark([NOTE])


def test_a_refused_note_then_a_sabotage_alone_is_a_catch_on_the_same_count(
        client, gkey, gate_proj, sabotage_rule_on):
    """The refused call's note was never stored, so the call that passes with ONE different
    receipt carries the same evidence count. The digest makes it a catch.
    Sabotage: leave `digest` out of `_judge` and this reads (1, 0, 1)."""
    from app.db import SessionLocal

    item, reviewer = _ready_for_review(client, gkey, effort=0)
    err = _rpc(client, gkey, "sign_off",
               {"id": item, "agent_id": reviewer["agent_id"], "evidence": [NOTE]})
    assert SAB in err["structuredContent"]["error"]["message"]
    _ok(client, gkey, "sign_off",
        {"id": item, "agent_id": reviewer["agent_id"], "evidence": [SABOTAGE]})
    with SessionLocal() as db:
        row = _live_gates(db, gate_proj)[("rule", SAB, "enforce", "high")]
        (refused,), (passed,) = (_work_marks(db, item, k) for k in ("refusal", "rule_held"))
    assert refused["evidence"] == passed["evidence"] and refused["digest"] != passed["digest"]
    assert _counts(row) == (1, 1, 0)


MIGRATION = ["backend/alembic/versions/0999_x.py"]
PARTIAL = {"kind": "test", "detail": "Postgres on 4 files only: 61 passed"}
FULL = {"kind": "test", "detail": "Postgres full suite: 4210 passed"}


@pytest.fixture()
def engine_rule_on(monkeypatch):
    from app.services import rule_toggles as T
    from app.services import rules as R

    monkeypatch.setattr(T, "LIBRARY", {})
    T.register(T.LibraryRule(
        id=ENGINE, stage="build", title="Engine evidence", summary="s", enforcement="enforced",
        enforcer=R.Enforcer("graphban_source", "app/services/items.py"), default_on=True,
        default_params={"path": "alembic/versions/", "engine": "postgres"}))


def _building_a_migration(client, key):
    from tests.test_fleet_adversarial_gate import CUT_FROM

    worker = _ok(client, key, "register_agent",
                 {"branch": "gb/test", "label": "w", "capabilities": {"vendor": "anthropic"}})
    _ok(client, key, "create_item", {"title": "some work", "status": "next", "effort": 0})
    item = _ok(client, key, "claim_next", {"agent_id": worker["agent_id"]})["item"]["id"]
    _ok(client, key, "update_item",
        {"id": item, "agent_id": worker["agent_id"], "touchpoints": MIGRATION,
         "evidence": [{"kind": "note",
                       "detail": f"gbfleet: branch cut from {CUT_FROM} (`gb/test`)"}]})
    return item, worker["agent_id"]


def test_the_move_to_review_refused_then_let_through_unchanged_is_friction_changed_a_catch(
        client, gkey, gate_proj, engine_rule_on, monkeypatch):
    """The engine-evidence rule reads the stored record plus what the move to review brings,
    so its refusal and its pass are marked from that too. `same` sends one call twice;
    `fixed` is refused with a partial run and passes with a full one (the same COUNT of
    receipts, since a refused call stores nothing).
    Sabotage: drop `e.work = engine_work` in `items.update_item` and `same` reads as a
    catch."""
    from app.db import SessionLocal
    from app.services import items as items_svc

    same, fixed = (_building_a_migration(client, gkey) for _ in range(2))
    calls = {}
    for item, agent in (same, fixed):
        calls[item] = {"id": item, "status": "review", "agent_id": agent, "evidence": [PARTIAL]}
        err = _rpc(client, gkey, "update_item", calls[item])
        assert ENGINE in err["structuredContent"]["error"]["message"]
    _ok(client, gkey, "update_item", {**calls[fixed[0]], "evidence": [FULL]})
    monkeypatch.setattr(items_svc, "require_engine_evidence", lambda *a, **k: None)
    _ok(client, gkey, "update_item", calls[same[0]])
    with SessionLocal() as db:
        row = _live_gates(db, gate_proj)[("rule", ENGINE, "enforce", "high")]
        marks = {item: [_work_marks(db, item, k) for k in ("refusal", "rule_held")]
                 for item in (same[0], fixed[0])}
    assert _counts(row) == (2, 1, 1)
    (refused,), (passed,) = marks[same[0]]
    assert refused == passed and refused["evidence"] == 2      # the base note + PARTIAL
    (refused,), (passed,) = marks[fixed[0]]
    assert refused["evidence"] == passed["evidence"] == 2
    assert refused["digest"] != passed["digest"]


def test_a_rest_move_to_review_refused_carries_the_mark_the_rule_read(
        client, auth, gkey, gate_proj, engine_rule_on):
    """The REST boundary records its refusal on a session of its own, so the mark has to ride
    in the refusal's meta: stored record (1 receipt) plus the one this PATCH brought.
    Sabotage: drop `meta=` from the EvidenceRequired mapping in `routers/items.py` and the
    refusal is marked from the stored record alone (evidence 1)."""
    from app.db import SessionLocal

    item, _agent = _building_a_migration(client, gkey)
    r = client.patch(f"/api/items/{item}", headers=auth,
                     json={"status": "review", "evidence": [PARTIAL]})
    assert r.status_code == 409 and r.json()["rule_id"] == ENGINE
    with SessionLocal() as db:
        stored = len(db.get(Item, item).evidence)
        (mark,) = _work_marks(db, item, "refusal")
    assert mark["evidence"] == stored + 1


def _builder_resubmits(client, key, item, evidence=None):
    worker = _ok(client, key, "register_agent",
                 {"branch": "gb/test", "label": "w2", "capabilities": {"instance": "w2"}})
    from app.db import SessionLocal
    with SessionLocal() as db:
        row = db.get(Item, item)
        row.bounce_pinned_to = None
        row.bounce_pinned_until = None
        db.commit()
    _ok(client, key, "claim_next", {"agent_id": worker["agent_id"]})
    args = {"id": item, "status": "review", "agent_id": worker["agent_id"]}
    if evidence:
        args["evidence"] = evidence
    _ok(client, key, "update_item", args)


def test_a_review_bounce_then_unchanged_work_is_friction_and_changed_work_a_catch(
        client, gkey, gate_proj):
    """The live path through the MCP `bounce` and `sign_off`: the bounce stores the work it
    turned away, the sign-off the work the reviewer found before adding receipts of its own.
    Sabotage: drop the `work` meta from `_audit_tool` and both stay unresolved."""
    from app.db import SessionLocal

    same, changed = (_ready_for_review(client, gkey, effort=0) for _ in range(2))
    for item, reviewer, kind in ((*same, "record"), (*changed, "defect")):
        _ok(client, gkey, "bounce", {"id": item, "agent_id": reviewer["agent_id"],
                                    "reason": "not yet", "kind": kind})
    _builder_resubmits(client, gkey, same[0])
    _builder_resubmits(client, gkey, changed[0], evidence=[
        {"kind": "test", "detail": "fixed and rerun", "passed": 3, "failed": 0}])
    for item, reviewer in (same, changed):
        _ok(client, gkey, "sign_off", {"id": item, "agent_id": reviewer["agent_id"],
                                      "evidence": [{"kind": "note", "detail": "read it"}]})
    with SessionLocal() as db:
        rows = _live_gates(db, gate_proj)
    assert _counts(rows[("review", "", "enforce", "standard")]) == (1, 0, 1)
    assert _counts(rows[("review", "", "enforce", "high")]) == (1, 1, 0)


# ---- GRPH-2374: attention rows ------------------------------------------------------------

ATTENTION_KEYS = {"week", "waits_opened", "waits_answered", "wait_seconds", "wait_count",
                  "signed_off_items", "signed_off_fix", "signed_off_feature",
                  "signed_off_chore"}


def _wait(db, *, created, tag="wait:decision", answered=None, done=None, own_work=False,
          project="ws"):
    """A wait filed at `created`. A decision is answered by a stored `answer.at`; a typed
    wait without an answer is answered by reaching `done`."""
    row = _item(db, created=created, done=done, status="blocked", project=project)
    row.tags = [] if own_work and answered else [tag]
    if tag == "wait:decision":
        row.decision = {"question": "which?", "options": ["a", "b"]}
        if answered is not None:
            row.decision = {**row.decision, "answer": {
                "choice": "a", "text": "", "by": {"user": "someone"},
                "at": int(answered.timestamp())}}
            if own_work:
                row.status = "next"
    return row


def _signoff(db, item, at, *, project="ws", target_type=""):
    # The row the MCP audit writes for an accepted `sign_off`: the item's KEY as the target,
    # not its stored id, and an EMPTY target_type. `test_attention_counts_a_sign_off_made_
    # through_the_mcp_tool` holds this helper to that shape.
    from app.models import Event
    db.add(Event(ts=at, actor_type="apikey", surface="mcp", action="sign_off",
                 target_type=target_type, target_id=item.key, project_id=project))


def _kinded(db, kind, *, created=W1 - timedelta(days=1), project="ws"):
    row = _item(db, created=created, project=project)
    row.kind = kind
    return row


def test_attention_rows_match_a_fixture_of_waits_and_signoffs_across_two_weeks(db, proj):
    # W1: three waits opened. A decision answered 1 h later (W1), a merge wait done in W2,
    # a question on the work itself answered in W2 (its tag removed, its decision kept).
    _wait(db, created=W1, answered=W1 + timedelta(hours=1), done=W1 + timedelta(hours=1))
    _wait(db, created=W1 + timedelta(hours=2), tag="wait:merge", done=W2)
    _wait(db, created=W1 + timedelta(hours=3), answered=W2 + timedelta(hours=3), own_work=True)
    # W2: one opened and still open.
    _wait(db, created=W2 + timedelta(hours=1), tag="wait:secret")
    # Not waits: a plain blocked item, and another project's wait.
    _item(db, created=W1, status="blocked")
    _wait(db, created=W1, answered=W1 + timedelta(minutes=1), project="other")

    fix, feat, chore, bare = (_kinded(db, k) for k in ("fix", "feature", "chore", ""))
    late_fix = _kinded(db, "fix")
    db.flush()
    _signoff(db, fix, W1)
    _signoff(db, feat, W1 + timedelta(hours=4))
    _signoff(db, chore, W2)
    _signoff(db, bare, W2 + timedelta(hours=1))
    # Signed off twice: counts once, in the week of the first sign-off.
    _signoff(db, fix, W2 + timedelta(hours=2))
    _signoff(db, late_fix, W2 + timedelta(hours=5))
    other = _kinded(db, "fix", project="other")
    db.flush()
    _signoff(db, other, W1, project="other")
    db.commit()

    rows = work_summary.attention_rows(db, proj)
    w1, w2 = week_of(W1), week_of(W2)
    assert [r["week"] for r in rows] == [w1, w2]
    first, second = rows
    assert first == {"week": w1, "waits_opened": 3, "waits_answered": 1,
                     "wait_seconds": 3600, "wait_count": 1,
                     "signed_off_items": 2, "signed_off_fix": 1, "signed_off_feature": 1,
                     "signed_off_chore": 0}
    merge = int((W2 - (W1 + timedelta(hours=2))).total_seconds())
    asked = int((W2 + timedelta(hours=3) - (W1 + timedelta(hours=3))).total_seconds())
    assert second == {"week": w2, "waits_opened": 1, "waits_answered": 2,
                      "wait_seconds": merge + asked, "wait_count": 2,
                      "signed_off_items": 3, "signed_off_fix": 1, "signed_off_feature": 0,
                      "signed_off_chore": 1}
    for row in rows:
        assert set(row) == ATTENTION_KEYS
        assert all(isinstance(v, int) for k, v in row.items() if k != "week")


def test_attention_week_with_no_answered_wait_omits_the_sum_and_sends_zero_counts(db, proj):
    _wait(db, created=W1)
    db.commit()
    (row,) = work_summary.attention_rows(db, proj)
    assert row == {"week": week_of(W1), "waits_opened": 1, "waits_answered": 0,
                   "wait_count": 0, "signed_off_items": 0, "signed_off_fix": 0,
                   "signed_off_feature": 0, "signed_off_chore": 0}


def test_attention_window_bounds_waits_and_first_signoffs(db, proj):
    _wait(db, created=W1, answered=W2 + timedelta(hours=1), own_work=True)
    item = _kinded(db, "feature")
    db.flush()
    _signoff(db, item, W1)
    _signoff(db, item, W2)  # a later sign-off never moves the first
    db.commit()
    edge = W2 - timedelta(days=1)

    (late,) = work_summary.attention_rows(db, proj, since=edge)
    # Opened before the window, answered in it: answered with its whole wait. The item's
    # first sign-off was before the window, so the second one in it counts nowhere.
    assert late == {"week": week_of(W2), "waits_opened": 0, "waits_answered": 1,
                    "wait_seconds": 7 * 86400 + 3600, "wait_count": 1,
                    "signed_off_items": 0, "signed_off_fix": 0, "signed_off_feature": 0,
                    "signed_off_chore": 0}

    (early,) = work_summary.attention_rows(db, proj, until=edge)
    assert (early["waits_opened"], early["waits_answered"], early["signed_off_items"],
            early["signed_off_feature"]) == (1, 0, 1, 1)


def test_attention_wait_answered_before_it_was_filed_adds_to_no_sum(db, proj):
    _wait(db, created=W1, answered=W1 - timedelta(seconds=30), done=W1)
    db.commit()
    (row,) = work_summary.attention_rows(db, proj)
    assert (row["waits_opened"], row["waits_answered"], row["wait_count"]) == (1, 1, 0)
    assert "wait_seconds" not in row


def test_attention_bare_project_has_no_rows(db, proj):
    _item(db, created=W1)
    db.commit()
    assert work_summary.attention_rows(db, proj) == []


def _mcp(client, key, tool, args):
    res = client.post(
        "/api/mcp", headers={"X-API-Key": key},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args}}).json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


def test_attention_counts_a_sign_off_made_through_the_mcp_tool(client, auth, db):
    """The sign-off the fleet really makes, not a hand-written ledger row: built by one
    agent, signed off by another through `sign_off`. The audit row it leaves is the only
    sign-off record there is, and it carries no target_type."""
    from app.models import Event

    pid = client.post("/api/projects", json={"name": "Attention"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "att", "project_id": pid},
                      headers=auth).json()["plaintext"]
    worker = _mcp(client, key, "register_agent",
                  {"branch": "gb/test", "label": "w", "capabilities": {"instance": "w"}})
    _mcp(client, key, "create_item",
         {"title": "some work", "status": "next", "effort": 0, "kind": "feature"})
    item = _mcp(client, key, "claim_next", {"agent_id": worker["agent_id"]})["item"]["id"]
    _mcp(client, key, "update_item", {
        "id": item, "agent_id": worker["agent_id"], "evidence": [{
            "kind": "note", "detail": f"gbfleet: branch cut from {'0' * 40} (`gb/test`)"}]})
    _mcp(client, key, "update_item",
         {"id": item, "status": "review", "agent_id": worker["agent_id"]})
    reviewer = _mcp(client, key, "register_agent", {
        "branch": "gb/test", "label": "r", "role_hint": "reviewer",
        "capabilities": {"instance": "r"}})
    assert work_summary.attention_rows(db, pid) == []

    out = _mcp(client, key, "sign_off", {"id": item, "agent_id": reviewer["agent_id"]})
    assert out["status"] == "done"

    db.expire_all()
    (event,) = db.query(Event).filter_by(project_id=pid, action="sign_off").all()
    assert (event.target_type, event.target_id) == ("", item)
    (row,) = work_summary.attention_rows(db, pid)
    assert row == {"week": week_of(datetime.now(timezone.utc)), "waits_opened": 0,
                   "waits_answered": 0, "wait_count": 0, "signed_off_items": 1,
                   "signed_off_fix": 0, "signed_off_feature": 1, "signed_off_chore": 0}
    assert list(work_summary.first_signoffs(db, pid)) == [db.query(Item).filter_by(
        project_id=pid).one().id]


def test_attention_counts_a_sign_off_row_whatever_its_target_type(db, proj):
    # Typed "item" or not typed at all, a `sign_off` row on the item is its sign-off: the
    # first one anchors the week, and a typed row before the window still holds it there.
    item, other = _kinded(db, "chore"), _kinded(db, "fix")
    db.flush()
    _signoff(db, item, W1, target_type="item")
    _signoff(db, item, W2)
    _signoff(db, other, W2, target_type="item")
    db.commit()
    assert [(r["week"], r["signed_off_items"], r["signed_off_chore"], r["signed_off_fix"])
            for r in work_summary.attention_rows(db, proj)] == [
        (week_of(W1), 1, 1, 0), (week_of(W2), 1, 0, 1)]
    (late,) = work_summary.attention_rows(db, proj, since=W2 - timedelta(days=1))
    assert (late["signed_off_items"], late["signed_off_chore"], late["signed_off_fix"]) == (
        1, 0, 1)


def test_attention_until_is_exclusive_and_an_unresolved_sign_off_counts_nowhere(db, proj):
    from app.models import Event

    # Opened at W1 and answered exactly at `until`; a second wait filed exactly at `until`.
    _wait(db, created=W1, answered=W2, own_work=True)
    _wait(db, created=W2, tag="wait:merge")
    # A sign-off whose target names no item of the box.
    db.add(Event(ts=W1, actor_type="apikey", surface="mcp", action="sign_off",
                 target_type="", target_id="WS-99999", project_id="ws"))
    db.commit()

    (row,) = work_summary.attention_rows(db, proj, until=W2)
    assert row == {"week": week_of(W1), "waits_opened": 1, "waits_answered": 0,
                   "wait_count": 0, "signed_off_items": 0, "signed_off_fix": 0,
                   "signed_off_feature": 0, "signed_off_chore": 0}
    # The same instant as `since` is inside the next window.
    (nxt,) = work_summary.attention_rows(db, proj, since=W2)
    assert (nxt["week"], nxt["waits_opened"], nxt["waits_answered"]) == (week_of(W2), 1, 1)


# ---- v2 line and delivery rows, v2 bodies (GRPH-2375) ----------------------------------------

def _fix(db, *, created, done=None, kind="fix", n=None):
    global _n
    _n += 1
    db.add(Item(id=f"it-v2-{_n}", project_id="ws", number=900 + _n, title="SECRET-TITLE",
                kind=kind, status="done" if done else "next", created_at=created))
    db.flush()
    if done:
        db.get(Item, f"it-v2-{_n}").done_at = done
    db.commit()
    return f"it-v2-{_n}"


def test_delivery_rows_bucket_created_to_done_time(db, proj):
    for hours in (0.5, 1, 3, 5, 30, 100, 24 * 8):
        _fix(db, created=W1, done=W1 + timedelta(hours=hours), kind="feature")
    _fix(db, created=W1, kind="feature")  # not done: no bucket
    rows = work_summary.delivery_rows(db, "ws")
    total = {k: sum(r[k] for r in rows) for k in rows[0] if k != "week"}
    assert total == {"under_1h": 1, "1h_to_4h": 2, "4h_to_24h": 1, "1d_to_3d": 1,
                     "3d_to_7d": 1, "over_7d": 1}
    # Done in the week of `done_at`: the 30-hour and longer ones fall after W1's Sunday.
    assert [r["week"] for r in rows] == sorted({week_of(W1 + timedelta(hours=h))
                                                for h in (0.5, 30, 100, 192)})


def test_line_rows_count_fixes_blocking_and_refixed(db, proj):
    from app.models import Link
    from app.services.items import BLOCKING_FIX_REASON

    blocked = _fix(db, created=W1, kind="feature")
    a = _fix(db, created=W1, done=W1 + timedelta(hours=2))
    b = _fix(db, created=W1 + timedelta(days=1), done=W1 + timedelta(days=2))
    db.add(Link(project_id="ws", a=blocked, b=a, type="dependency",
                reason=BLOCKING_FIX_REASON, confidence=1.0))
    db.add(Link(project_id="ws", a=a, b=blocked, type="fixes", reason="", confidence=1.0))
    db.add(Link(project_id="ws", a=b, b=blocked, type="fixes", reason="", confidence=1.0))
    db.add(Link(project_id="ws", a=a, b=blocked, type="found_during", reason="",
                confidence=1.0))
    db.commit()
    (row,) = work_summary.line_rows(db, "ws")
    assert row == {"week": week_of(W1), "fixes_created": 2, "fixes_done": 2,
                   "fixes_found_by_agent": 1, "blocking_fixes_done": 1,
                   "blocked_seconds": 7200, "blocked_count": 1, "fixes_refixed": 1}
    # No tokens reported: the sums are omitted, never 0.
    assert "line_tokens_in" not in row


def test_line_rows_sum_tokens_of_fix_attempts(db, proj):
    fix = _fix(db, created=W1)
    feature = _fix(db, created=W1, kind="feature")
    for item, tokens in ((fix, (10, 2)), (feature, (500, 50))):
        _attempt(db, at=W1, cell=CHEAP, tokens=tokens)
        db.flush()
        db.query(AttemptTelemetry).filter(AttemptTelemetry.item_id.is_(None)).update(
            {"item_id": item})
    db.commit()
    (row,) = work_summary.line_rows(db, "ws")
    assert (row["line_tokens_in"], row["line_tokens_out"]) == (10, 2)


def test_weekly_bodies_v2_adds_the_four_kinds_and_never_names_an_item(db, proj):
    _fix(db, created=W1, done=W1 + timedelta(hours=2))
    now = W1 + timedelta(days=1)
    v1 = work_summary.weekly_bodies(db, "ws", now=now, weeks=3)
    v2 = work_summary.weekly_bodies(db, "ws", now=now, weeks=3, v2=True)
    for body in v1:
        assert not set(body) & set(work_summary.V2_KINDS)
    assert [{k: v for k, v in b.items() if k not in work_summary.V2_KINDS} for b in v2] == v1
    current = v2[-1]
    assert set(current) >= set(work_summary.V2_KINDS)
    assert current["line_rows"][0]["fixes_done"] == 1
    assert current["delivery_rows"][0]["1h_to_4h"] == 1
    assert "SECRET-TITLE" not in str(v2) and "it-v2" not in str(v2)


def test_no_row_kind_carries_an_item_id_title_text_or_a_name(db, proj):
    """Privacy schema over every v2 body: a key that names an item, title, text, person,
    agent or user fails. A sabotage that adds `title` to a row fails the key check."""
    _fix(db, created=W1, done=W1 + timedelta(hours=2))
    (body,) = work_summary.weekly_bodies(db, "ws", now=W1, weeks=1, v2=True)
    banned = ("id", "item", "title", "text", "name", "user", "agent_id", "assignee")

    def keys(node):
        if isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from keys(v)
        elif isinstance(node, list):
            for v in node:
                yield from keys(v)

    for key in keys(body):
        assert key not in banned, key
    assert "SECRET-TITLE" not in str(body) and "it-v2" not in str(body)


# ---- GRPH-2386: sign-offs and fixes after sign-off on the RULE gate rows ---------------------

def _signed(db, n, at, rules=None, **meta):
    """An item and the audit row of its sign-off at `at`. `rules` is what the sign-off kept:
    rule id -> the level it had at that moment; None is a sign-off that kept none."""
    row = _wsitem(db, n, created=W1 - timedelta(days=5), kind="feature")
    _event(db, "sign_off", db.get(Item, row).key, at,
           **({"rules": rules} if rules is not None else {}), **meta)
    return row


def test_rule_rows_carry_sign_offs_and_the_fixes_after_them_at_the_level_of_the_sign_off(
        db, proj):
    """GRPH-P121 "Sign-offs on gate rows". Each item counts once, in the week of its first
    sign-off, in the row of every rule the sign-off kept, at that rule's level then; the
    fixes filed within 30 days count in the same rows; review rows carry neither count and
    nothing sends `passes`.
    Sabotage: count the sign-offs into the review rows, key every rule at `enforce`, drop
    the `fixes_after_signoff` read, or read the LAST sign-off's rules, and this fails."""
    from app.services import links

    both = {SAB: "observe", ADVERSARIAL: "enforce"}
    a = _signed(db, 201, W1 + timedelta(hours=1), both)
    _signed(db, 202, W1 + timedelta(hours=2), {SAB: "enforce", ADVERSARIAL: "enforce",
                                             "gone.unmarked_rule": "enforce",   # no risk mark
                                             ENGINE: "advisory"})               # not a level
    # A later sign-off never moves the first, nor the rules it is counted under.
    _event(db, "sign_off", db.get(Item, a).key, W2, rules={SAB: "enforce"})
    _event(db, "bounce", db.get(Item, a).key, W1, bounce_kind="defect", work=_mark())
    fix = _wsitem(db, 204, created=W1 + timedelta(days=3))
    day31 = _wsitem(db, 205, created=W1 + timedelta(days=40))
    links.create_link(db, a=fix, b=a, type_="fixes", project_id="ws")
    links.create_link(db, a=day31, b=a, type_="fixes", project_id="ws")

    rows = _gates(db)
    w1 = week_of(W1)
    key = dict(week=w1, source="rule")
    assert set(rows) == {(w1, "rule", SAB, "observe", "high"), (w1, "rule", SAB, "enforce", "high"),
                         (w1, "rule", ADVERSARIAL, "enforce", RISK_OF_ADVERSARIAL),
                         (w1, "review", "", "enforce", "high")}
    assert rows[(w1, "rule", SAB, "observe", "high")] == {
        **key, "rule_id": SAB, "level": "observe", "risk_class": "high",
        "would_refuse": 0, "signed_off_items": 1, "fixes_after_signoff": 1}
    assert rows[(w1, "rule", SAB, "enforce", "high")] == {
        **key, "rule_id": SAB, "level": "enforce", "risk_class": "high", "refusals": 0,
        "refusals_then_changed": 0, "refusals_then_unchanged": 0,
        "signed_off_items": 1, "fixes_after_signoff": 0}
    # Both items, each once; a rule whose pass is never recorded still sends no split.
    assert rows[(w1, "rule", ADVERSARIAL, "enforce", RISK_OF_ADVERSARIAL)] == {
        **key, "rule_id": ADVERSARIAL, "level": "enforce", "risk_class": RISK_OF_ADVERSARIAL,
        "refusals": 0, "signed_off_items": 2, "fixes_after_signoff": 1}
    review = rows[(w1, "review", "", "enforce", "high")]
    assert "signed_off_items" not in review and "fixes_after_signoff" not in review
    assert all("passes" not in r for r in rows.values())

    # Recomputed from the links that exist: the fix unlinked, the count is sent as 0.
    links.delete_link(db, a=fix, b=a, type_="fixes", project_id="ws")
    after = _gates(db)[(w1, "rule", SAB, "observe", "high")]
    assert (after["signed_off_items"], after["fixes_after_signoff"]) == (1, 0)


def test_a_week_with_a_sign_off_that_kept_no_rules_sends_no_sign_off_counts(db, proj):
    """A sign-off made before its rules were kept cannot be placed in a row. Its week's rule
    rows omit both counts, rather than count only the sign-offs that could be placed; the
    next week, where every sign-off kept its rules, is measured.
    Sabotage: drop the `unplaced_weeks` check in `gate_rows` and W1 reads 1 of its 2."""
    it = _gitem(db)
    _refusal(db, it, W1, work=_mark())
    _signed(db, 211, W1 + timedelta(hours=1), {SAB: "enforce", ADVERSARIAL: "enforce"})
    _signed(db, 212, W1 + timedelta(hours=2))                     # kept no rules
    _signed(db, 213, W2, {SAB: "enforce"})
    rows = _gates(db)
    assert set(rows) == {(week_of(W1), "rule", SAB, "enforce", "high"),
                         (week_of(W2), "rule", SAB, "enforce", "high")}
    w1 = rows[(week_of(W1), "rule", SAB, "enforce", "high")]
    assert w1["refusals"] == 1
    assert "signed_off_items" not in w1 and "fixes_after_signoff" not in w1
    w2 = rows[(week_of(W2), "rule", SAB, "enforce", "high")]
    assert (w2["refusals"], w2["signed_off_items"], w2["fixes_after_signoff"]) == (0, 1, 0)


def test_a_rule_nothing_can_measure_a_refusal_of_sends_its_sign_offs_and_no_event_count(
        db, proj):
    """`build.test_scope` is applied by a brief: nothing records its refusals or would-have
    outcomes. Its rows carry the sign-offs made under it and omit the event count — a 0
    there would read as "never refused", which nobody measured."""
    from app.services import rule_observations

    scope = "build.test_scope"
    assert scope in rule_observations.UNMEASURED_RULES
    _signed(db, 221, W1, {scope: "observe"})
    _signed(db, 222, W1 + timedelta(hours=1), {scope: "enforce"})
    rows = _gates(db)
    for level in ("observe", "enforce"):
        assert rows[(week_of(W1), "rule", scope, level, "standard")] == {
            "week": week_of(W1), "source": "rule", "rule_id": scope, "level": level,
            "risk_class": "standard", "signed_off_items": 1, "fixes_after_signoff": 0}


def test_a_sign_off_keeps_the_rules_in_force_and_each_item_counts_at_that_level(
        client, gkey, gate_proj, sabotage_rule_on):
    """The live path. One item is signed off while the sabotage rule observes, a second after
    it was switched to enforce. Each sign-off's audit row keeps the rules in force and their
    level at that moment, and each item counts once: the first in the rule's `observe` row,
    the second in its `enforce` row, both in the row of a static rule that has no switch.
    Sabotage: drop the `rules` key from the sign-off audit in `mcp_server._audit_tool` and
    no row carries a sign-off count; make `rules.levels_in_force` read every rule as
    `enforce` and the observe row is empty."""
    from app.db import SessionLocal
    from app.models import Event

    _set_level(gate_proj, "observe")
    first, reviewer = _ready_for_review(client, gkey, effort=0)
    _ok(client, gkey, "sign_off", {"id": first, "agent_id": reviewer["agent_id"]})
    _set_level(gate_proj, "enforce")
    second, reviewer = _ready_for_review(client, gkey, effort=0)
    _ok(client, gkey, "sign_off",
        {"id": second, "agent_id": reviewer["agent_id"], "evidence": [SABOTAGE]})

    with SessionLocal() as db:
        kept = [e.meta["rules"] for e in db.query(Event).filter_by(
            project_id=gate_proj, action="sign_off").order_by(Event.ts, Event.id)]
        rows = _live_gates(db, gate_proj)
    assert [k[SAB] for k in kept] == ["observe", "enforce"]
    # A static rule with a refusal path is in force at `enforce`; an advisory one gates
    # nothing and has no level.
    assert kept[0]["review.not_own_work"] == "enforce" and "gitops.base_branch" not in kept[0]
    observe, enforce = rows[("rule", SAB, "observe", "high")], rows[("rule", SAB, "enforce", "high")]
    assert (observe["signed_off_items"], observe["would_refuse"]) == (1, 1)
    assert (enforce["signed_off_items"], enforce["refusals"]) == (1, 0)
    static = [r for k, r in rows.items() if k[1] == "review.not_own_work"]
    assert [(r["level"], r["signed_off_items"], r["fixes_after_signoff"]) for r in static] == [
        ("enforce", 2, 0)]
    assert not [k for k in rows if k[0] == "review"]


def test_a_sign_off_whose_rule_read_fails_keeps_its_audit_row_and_its_week_sends_no_counts(
        client, gkey, gate_proj, sabotage_rule_on, monkeypatch):
    """The stamp is a read made after the sign-off has landed. When that read fails — here on
    a statement the database refuses, which on Postgres ends the transaction it ran in — the
    sign-off still answers, its audit row is kept with everything but `rules`, and the week
    sends no sign-off counts: one of two would read as all of them.
    Sabotage: drop the `try` around the stamp in `mcp_server._audit_tool` and the sign-off
    answers 500 on both engines; drop its savepoint and on Postgres the audit row is lost
    with the stamp (SQLite keeps the transaction, so only the Postgres run sees that one)."""
    from sqlalchemy import text

    from app.db import SessionLocal
    from app.models import Event
    from app.services import rules

    first, reviewer = _ready_for_review(client, gkey, effort=0)
    _rpc(client, gkey, "sign_off", {"id": first, "agent_id": reviewer["agent_id"]})  # refused
    _ok(client, gkey, "sign_off",
        {"id": first, "agent_id": reviewer["agent_id"], "evidence": [SABOTAGE]})
    with SessionLocal() as db:
        before = _live_gates(db, gate_proj)[("rule", SAB, "enforce", "high")]
    assert (before["refusals"], before["signed_off_items"]) == (1, 1)

    def refused_by_the_database(db, project_id):
        db.execute(text("select 1 from grph_2386_no_such_table"))

    monkeypatch.setattr(rules, "levels_in_force", refused_by_the_database)
    second, reviewer = _ready_for_review(client, gkey, effort=0)
    done = _ok(client, gkey, "sign_off",
               {"id": second, "agent_id": reviewer["agent_id"], "evidence": [SABOTAGE]})
    assert done["status"] == "done"

    with SessionLocal() as db:
        kept = [e.meta for e in db.query(Event).filter_by(
            project_id=gate_proj, action="sign_off").order_by(Event.ts, Event.id)]
        row = _live_gates(db, gate_proj)[("rule", SAB, "enforce", "high")]
    assert ["rules" in m for m in kept] == [True, False]
    assert {"status", "evidence", "work"} <= set(kept[1])       # the rest of the row is kept
    assert row["refusals"] == 1
    assert "signed_off_items" not in row and "fixes_after_signoff" not in row


def test_levels_in_force_lists_what_is_on_at_its_level_and_nothing_that_is_off(
        gate_proj, sabotage_rule_on):
    """`rules.levels_in_force`: a library rule that is off is absent, an observing one of the
    org's own rules is `observe` (it resolves `on: false` while it observes, so reading `on`
    alone would drop it), an active one `enforce`."""
    from app.db import SessionLocal
    from app.models import CustomRule, RuleToggle
    from app.services import rule_pack, rules

    with SessionLocal() as db:
        assert rules.levels_in_force(db, gate_proj)[SAB] == "enforce"   # on by default
        db.add(RuleToggle(rule_id=SAB, project_id=gate_proj, on=False))
        for slug, state in (("watching", "observing"), ("holding", "active")):
            db.add(CustomRule(
                rule_id=f"custom.{slug}", project_id=gate_proj, primitive="exclusive_areas",
                primitive_api=rule_pack.PRIMITIVE_API, stage="Plan", params={"paths": ["x"]},
                title=slug, why="w", claims="enforced", state=state, author_id=None,
                reason="r"))
        db.commit()
        levels = rules.levels_in_force(db, gate_proj)
    assert SAB not in levels
    assert (levels["custom.watching"], levels["custom.holding"]) == ("observe", "enforce")
    assert set(levels.values()) <= set(rules.GATE_LEVELS)
