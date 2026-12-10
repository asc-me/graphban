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
