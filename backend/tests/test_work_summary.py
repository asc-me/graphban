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
