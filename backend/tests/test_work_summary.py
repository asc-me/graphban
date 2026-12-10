"""GRPH-P121 Work summary v1 — attempt rows.

One row per ISO week (UTC) and cell (tier_requested, tier_source, vendor, model). A sum
covers only the attempts that stored its value, its count says how many, and a sum no
attempt stored is omitted rather than sent as 0.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import AttemptTelemetry, Project
from app.services import work_summary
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
    assert (c1["tokens_in"], c1["tokens_out"], c1["tokens_reported"]) == (300, 30, 2)
    assert (c1["wall_seconds"], c1["wall_seconds_reported"]) == (90, 2)
    assert (c1["claim_to_finish_seconds"], c1["claim_to_finish_reported"]) == (130, 2)

    f1 = got[(w1, "frontier", "holdout", "openai", "gpt")]
    assert f1["attempts_finished"] == 1 and f1["blocked"] == 1
    assert (f1["tokens_in"], f1["tokens_out"], f1["tokens_reported"]) == (5, 1, 1)
    # Measured as "no attempt reported timing": counts sent as 0, sums omitted.
    assert f1["wall_seconds_reported"] == 0 and "wall_seconds" not in f1
    assert f1["claim_to_finish_reported"] == 0 and "claim_to_finish_seconds" not in f1

    c2 = got[(w2, "cheap", "decider", "anthropic", "haiku")]
    assert c2["attempts_finished"] == 1
    assert c2["tokens_reported"] == 0
    assert "tokens_in" not in c2 and "tokens_out" not in c2
    assert (c2["wall_seconds"], c2["wall_seconds_reported"]) == (7, 1)

    f2 = got[(w2, "frontier", "holdout", "openai", "gpt")]
    assert (f2["signed_off"], f2["bounced"], f2["attempts_finished"]) == (1, 1, 2)
    assert (f2["tokens_in"], f2["tokens_out"], f2["tokens_reported"]) == (1003, 102, 2)
    assert (f2["claim_to_finish_seconds"], f2["claim_to_finish_reported"]) == (15, 2)


def test_unreported_tokens_are_omitted_never_sent_as_zero(db, proj):
    _attempt(db, at=W1, cell=CHEAP)
    _attempt(db, at=W1, cell=CHEAP)
    db.commit()
    (row,) = work_summary.attempt_rows(db, proj)
    assert row["attempts_finished"] == 2
    assert row["tokens_reported"] == 0
    assert "tokens_in" not in row and "tokens_out" not in row


def test_measured_zero_is_sent_as_zero(db, proj):
    _attempt(db, at=W1, cell=CHEAP, tokens=(0, 0), wall=0)
    db.commit()
    (row,) = work_summary.attempt_rows(db, proj)
    assert (row["tokens_in"], row["tokens_out"], row["tokens_reported"]) == (0, 0, 1)
    assert (row["wall_seconds"], row["wall_seconds_reported"]) == (0, 1)
    assert row["bounced"] == 0


def test_half_a_token_report_adds_to_neither_sum(db, proj):
    # The pair shares one count, so it only ever describes attempts that stored both.
    _attempt(db, at=W1, cell=CHEAP, tokens=(50, 5))
    db.add(AttemptTelemetry(id="at-ws-half", project_id="ws", outcome="signed_off",
                            derived_at=W1, tokens_in=999, **CHEAP))
    db.commit()
    (row,) = work_summary.attempt_rows(db, proj)
    assert row["attempts_finished"] == 2
    assert (row["tokens_in"], row["tokens_out"], row["tokens_reported"]) == (50, 5, 1)


def test_window_bounds_the_rows(db, proj):
    _attempt(db, at=W1, cell=CHEAP)
    _attempt(db, at=W2, cell=CHEAP)
    db.commit()
    rows = work_summary.attempt_rows(db, proj, since=W2 - timedelta(days=1))
    assert [r["week"] for r in rows] == [week_of(W2)]
    rows = work_summary.attempt_rows(db, proj, until=W2 - timedelta(days=1))
    assert [r["week"] for r in rows] == [week_of(W1)]


def test_unrecorded_cell_parts_key_as_empty_and_rows_carry_no_ids(db, proj):
    db.add(AttemptTelemetry(id="at-ws-bare", project_id="ws", outcome="bounced",
                            derived_at=W1))
    db.commit()
    (row,) = work_summary.attempt_rows(db, proj)
    assert (row["tier_requested"], row["tier_source"], row["vendor"], row["model"]) == \
        ("", "", "", "")
    assert set(row) == {
        "week", "tier_requested", "tier_source", "vendor", "model", "attempts_finished",
        "signed_off", "bounced", "blocked", "released", "tokens_reported",
        "wall_seconds_reported", "claim_to_finish_reported"}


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
