"""GRPH-P121 "Shared savings fixture" — the box states the routing saving the console does.

`fixtures/routing-saving.json` is a copy of the console's `server/src/fixtures/routing-saving.json`
(GBC-449). Both sides run every case in it. Refresh the copy when the console changes it; never
edit a case here.

Money (`usd`, `saving_usd`, `usd_*`) is priced on each side from its own list-price table
(the box's is `llm_meter.PRICES`, GRPH-P126), so a priced AMOUNT is not compared; whether money
is available, and the reason it is not, are.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.models import AttemptTelemetry, Item
from app.services import harness as harness_svc

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "routing-saving.json").read_text())


def _is_money(key: str) -> bool:
    return key == "usd" or key.startswith("usd_") or key.endswith("_usd")


def _matches(actual, expected, where: str = "") -> None:
    """The console's `toMatchObject`: every expected key matches; arrays match element-wise
    and in length. A priced money amount is skipped (see the module docstring)."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{where}: {actual!r} is not an object"
        for key, want in expected.items():
            if _is_money(key) and isinstance(want, (int, float)) \
                    and not isinstance(want, bool):
                continue
            assert key in actual, f"{where}.{key} missing from {actual!r}"
            _matches(actual[key], want, f"{where}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list) and len(actual) == len(expected), \
            f"{where}: {actual!r} != {expected!r}"
        for i, (a, e) in enumerate(zip(actual, expected)):
            _matches(a, e, f"{where}[{i}]")
    elif isinstance(expected, (int, float)) and not isinstance(expected, bool) \
            and expected is not None:
        assert actual == pytest.approx(expected), f"{where}: {actual!r} != {expected!r}"
    else:
        assert actual == expected, f"{where}: {actual!r} != {expected!r}"


def test_floor_is_the_consoles():
    assert harness_svc.ROUTING_SAVING_FLOOR == FIXTURE["floor"]


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=[c["name"] for c in FIXTURE["cases"]])
def test_routing_saving_states_the_console_fixture(case):
    out = harness_svc.routing_saving(case["groups"])
    _matches(out, case["expected"], case["name"])
    if out["status"] == "unavailable":
        assert out["floor"] == FIXTURE["floor"]


def test_an_unmeasurable_saving_is_never_zero():
    out = harness_svc.routing_saving([{"tier_requested": "cheap", "tier_source": "item",
                                       "signed_off": 40, "attempts_finished": 40}])
    assert out["status"] == "unavailable"
    assert "tokens" not in out and "seconds" not in out


def test_sign_offs_are_never_summed_across_left_out_cells():
    out = harness_svc.routing_saving([
        {"tier_requested": "a", "tier_source": "item", "signed_off": 30, "attempts_finished": 30},
        {"tier_requested": "b", "tier_source": "item", "signed_off": 40, "attempts_finished": 40},
    ])
    assert out["reason"] == "no_holdout"
    assert "routed_signed_off" not in out
    assert [c["routed_signed_off"] for c in out["cells"]] == [30, 40]


def _seed(project_id: str, *, source: str, n: int, tokens_in: int | None,
          tokens_out: int | None, wall: int, tier: str = "cheap", model: str = "sonnet",
          when: datetime | None = None):
    """`n` signed-off attempts derived at `when` (yesterday by default). `tokens_in` and
    `tokens_out` of None are attempts that reported no tokens."""
    from app.db import SessionLocal

    when = when or datetime.now(timezone.utc) - timedelta(days=1)
    s = SessionLocal()
    try:
        for i in range(n):
            item = Item(id=f"hs{uuid.uuid4().hex[:10]}", project_id=project_id,
                        number=int(uuid.uuid4().int % 10**8), title=f"t{i}", status="done")
            s.add(item)
            s.flush()
            s.add(AttemptTelemetry(
                id=f"at_{uuid.uuid4().hex[:12]}", project_id=project_id, item_id=item.id,
                tier_source=source, tier_requested=tier, vendor="anthropic", model=model,
                outcome="signed_off", tokens_in=tokens_in, tokens_out=tokens_out,
                wall_seconds=wall, derived_at=when))
        s.commit()
    finally:
        s.close()


def test_harness_savings_carries_the_saving_the_pushed_rows_give(client, auth):
    """`harness.savings` computes the fixture's first case from real attempt telemetry: the
    same rows the work summary pushes, so the console reads the same number."""
    project = client.post("/api/projects", json={"name": f"HS{uuid.uuid4().hex[:6]}"},
                          headers=auth).json()["id"]
    case = FIXTURE["cases"][0]
    # 25 routed and 25 holdout sign-offs; per attempt the fixture's group sums / 25.
    _seed(project, source="item", n=25, tokens_in=80, tokens_out=20, wall=50)
    _seed(project, source="holdout", n=25, tokens_in=240, tokens_out=60, wall=150)

    from app.db import SessionLocal

    s = SessionLocal()
    try:
        out = harness_svc.savings(s, project)
    finally:
        s.close()
    _matches(out["routing_saving"], case["expected"], case["name"])
    assert out["routing_saving"]["tokens"] == 5000
    assert out["routing_saving"]["seconds"] == 2500


def test_routing_row_reads_attempt_counts_by_the_console_names():
    from app.services.harness import _routing_row

    new = _routing_row({"tokens_attempts": 3, "wall_attempts": 2})
    assert (new["tokens_attempts"], new["wall_attempts"]) == (3, 2)
    old = _routing_row({"tokens_reported": 4, "wall_seconds_reported": 5})
    assert (old["tokens_attempts"], old["wall_attempts"]) == (4, 5)


def test_a_cell_below_the_floor_is_left_out_and_not_in_the_total():
    """GRPH-2466: each `tier_requested` is its own cell. A qualifying cell's saving is the
    total; a cell below the floor is listed as left out with its own counts and adds nothing,
    even though pooling the two would clear the floor in both groups."""
    def _row(tier, source, signed_off, tokens, wall):
        return {"tier_requested": tier, "tier_source": source, "signed_off": signed_off,
                "attempts_finished": signed_off, "tokens_in": tokens, "tokens_out": 0,
                "tokens_attempts": signed_off, "wall_seconds": wall, "wall_attempts": signed_off}

    out = harness_svc.routing_saving([
        _row("cheap", "item", 25, 2500, 1250),
        _row("cheap", "holdout", 25, 7500, 3750),
        # 19 + 25 routed and 5 + 25 holdout would clear the floor if pooled.
        _row("frontier", "item", 19, 100, 10),
        _row("frontier", "holdout", 5, 90000, 9000),
    ])
    assert out["status"] == "available"
    assert [c["tier_requested"] for c in out["cells"]] == ["cheap"]
    assert out["tokens"] == 5000
    assert out["seconds"] == 2500
    assert out["partial"] is True
    assert out["cells_left_out"]["count"] == 1
    assert out["cells_left_out"]["holdout_too_small"] == 1
    assert out["cells_left_out"]["cells"] == [{
        "tier_requested": "frontier", "reason": "holdout_too_small",
        "routed_signed_off": 19, "holdout_signed_off": 5}]


def test_harness_savings_reports_per_tier_cells_and_keeps_the_pooled_figures(client, auth):
    """`harness.savings` from real telemetry: the cheap cell qualifies, the frontier cell has
    no holdout and is left out of the total; the pooled per-scorer figures stay."""
    project = client.post("/api/projects", json={"name": f"HS{uuid.uuid4().hex[:6]}"},
                          headers=auth).json()["id"]
    _seed(project, source="item", n=25, tokens_in=80, tokens_out=20, wall=50)
    _seed(project, source="holdout", n=25, tokens_in=240, tokens_out=60, wall=150)
    _seed(project, source="item", n=30, tokens_in=1000, tokens_out=0, wall=500, tier="frontier")

    from app.db import SessionLocal

    s = SessionLocal()
    try:
        out = harness_svc.savings(s, project)
    finally:
        s.close()
    rs = out["routing_saving"]
    assert rs["status"] == "available"
    assert [c["tier_requested"] for c in rs["cells"]] == ["cheap"]
    assert (rs["tokens"], rs["seconds"]) == (5000, 2500)
    assert rs["cells_left_out"]["cells"] == [{
        "tier_requested": "frontier", "reason": "no_holdout",
        "routed_signed_off": 30, "holdout_signed_off": 0}]
    # The pooled comparison readers already use is still in the response.
    assert out["per_scorer"] is True and out["scorers"]
    assert {"routed", "holdout", "saved_per_sign_off"} <= set(out["scorers"][0])


# ---- the savings report (GRPH-2467) -----------------------------------------------------------

def _savings(project: str) -> dict:
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        return harness_svc.savings(s, project)
    finally:
        s.close()


@pytest.fixture
def frozen_now(monkeypatch) -> datetime:
    """The read's clock held at the moment the test started, so the weeks a test names are
    the weeks the read computes, whatever second the suite runs in."""
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(harness_svc, "_now", lambda: now)
    return now


def _project(client, auth) -> str:
    return client.post("/api/projects", json={"name": f"HS{uuid.uuid4().hex[:6]}"},
                       headers=auth).json()["id"]


def test_savings_report_prices_the_saving_from_the_boxs_one_table(client, auth, frozen_now):
    """Cost saved is the token saving at `llm_meter.PRICES` list prices, and every money
    figure carries that table's version."""
    from app.providers import llm_meter

    now = frozen_now
    project = client.post("/api/projects", json={"name": f"HS{uuid.uuid4().hex[:6]}"},
                          headers=auth).json()["id"]
    yesterday = now - timedelta(days=1)
    _seed(project, source="item", n=25, tokens_in=80, tokens_out=20, wall=50, when=yesterday)
    _seed(project, source="holdout", n=25, tokens_in=240, tokens_out=60, wall=150,
          when=yesterday)
    out = _savings(project)

    version = llm_meter.PRICES_VERSION
    assert out["prices"] == {"table": "llm_meter.PRICES", "version": version,
                             "basis": "list_price"}
    per = lambda tin, tout: llm_meter.estimate_cost("anthropic", "sonnet", tin, tout)  # noqa: E731
    want = per(25 * 240, 25 * 60) - per(25 * 80, 25 * 20)
    assert want > 0
    rs = out["routing_saving"]
    assert rs["usd"] == pytest.approx(want) and rs["usd_partial"] is False
    assert rs["price_version"] == version and rs["cells"][0]["price_version"] == version
    assert out["tokens_saved"] == {"tokens": 5000, "partial": False}
    assert out["cost_saved"]["usd"] == pytest.approx(want)
    assert out["cost_saved"]["price_version"] == version

    by_model = out["tokens_by_model_and_tier"]
    assert by_model["price_version"] == version
    [row] = by_model["rows"]
    assert (row["tier_requested"], row["model"], row["tokens"]) == ("cheap", "sonnet", 10000)
    assert row["usd"] == pytest.approx(per(25 * 320, 25 * 80))

    # The weekly series, by value: the seeded week carries the whole saving, and every other
    # week of the window has no figure, which is None with its reason and never 0.
    weeks = out["weekly_tokens_saved"]
    names = [w["week"] for w in weeks]
    assert names == sorted(set(names))
    assert names[0] == harness_svc.week_of(now - timedelta(days=harness_svc.WINDOW_DAYS))
    assert names[-1] == harness_svc.week_of(now) and len(names) in (13, 14)
    assert [w["this_week_so_far"] for w in weeks] == [False] * (len(weeks) - 1) + [True]
    seeded = harness_svc.week_of(now - timedelta(days=1))
    by_week = {w["week"]: w for w in weeks}
    assert by_week[seeded] == {"week": seeded, "this_week_so_far": seeded == names[-1],
                               "tokens": 5000, "partial": False}
    for w in weeks:
        if w["week"] != seeded:
            w = {k: v for k, v in w.items() if k != "partial_from"}  # the cut first week
            assert w == {"week": w["week"], "this_week_so_far": w["week"] == names[-1],
                         "tokens": None, "reason": "nothing_reported"}

    done = out["created_to_done_by_week"]
    assert sum(w["items_done"] for w in done) == 50


def test_a_week_the_window_start_cuts_is_flagged_partial_in_both_weekly_views(
        client, auth, monkeypatch):
    """A 7-day window ending on Sunday 2026-12-13 starts on Sunday 12-06, partway through
    W49: that week is `partial_from` Dec 6 in both views, and a whole week carries no flag."""
    now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(harness_svc, "_now", lambda: now)
    project = _project(client, auth)
    _seed(project, source="item", n=25, tokens_in=80, tokens_out=20, wall=50,
          when=now - timedelta(days=1))
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        out = harness_svc.savings(s, project, window_days=7)
    finally:
        s.close()
    first = out["weekly_tokens_saved"][0]
    assert first["week"] == "2026-W49" and first["partial_from"] == "2026-12-06"

    since = now - timedelta(days=7)
    rows = [{"week": "2026-W49", "items_created": 1, "items_done": 1,
             "created_to_done_count": 1, "created_to_done_seconds": 60},
            {"week": "2026-W50", "items_created": 1, "items_done": 0}]
    done = harness_svc._created_to_done_by_week(rows, "2026-W50", since)
    assert done[0]["partial_from"] == "2026-12-06" and "partial_from" not in done[1]

    # A window that starts at the very start of a week cuts nothing.
    monday = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc)
    assert harness_svc._cut_week(monday) is None


def test_an_unpriced_model_makes_cost_unavailable_never_zero(client, auth):
    """A model `llm_meter.PRICES` cannot price leaves the tokens saved standing and the cost
    unavailable with `no_list_price`, not $0."""
    project = client.post("/api/projects", json={"name": f"HS{uuid.uuid4().hex[:6]}"},
                          headers=auth).json()["id"]
    _seed(project, source="item", n=25, tokens_in=80, tokens_out=20, wall=50,
          model="no-such-model")
    _seed(project, source="holdout", n=25, tokens_in=240, tokens_out=60, wall=150)
    out = _savings(project)

    rs = out["routing_saving"]
    assert rs["tokens"] == 5000
    [cell] = rs["cells"]
    assert cell["saving_usd"] is None and cell["usd_reason"] == "no_list_price"
    assert cell["unpriced_models"] == ["no-such-model"]
    assert rs["usd"] is None and rs["usd_partial"] is True
    assert out["cost_saved"]["usd"] is None
    assert out["cost_saved"]["reason"] == "no_list_price"
    rows = {r["model"]: r for r in out["tokens_by_model_and_tier"]["rows"]}
    assert rows["no-such-model"]["usd"] is None
    assert rows["no-such-model"]["usd_reason"] == "no_list_price"
    assert rows["sonnet"]["usd"] is not None


def test_cost_is_not_priced_when_the_token_saving_is_missing():
    out = harness_svc.routing_saving(FIXTURE["cases"][4]["groups"])
    [cell] = out["cells"]
    assert cell["saving_usd"] is None
    assert cell["usd_reason"] == "tokens_partially_reported"


def test_a_week_with_no_items_done_states_why():
    out = harness_svc._created_to_done_by_week(
        [{"week": "2026-W01", "items_created": 3, "items_done": 0, "created_to_done_count": 0}],
        "2026-W02")
    assert out == [{"week": "2026-W01", "this_week_so_far": False, "items_created": 3,
                    "items_done": 0, "created_to_done_count": 0,
                    "created_to_done_seconds": None, "mean_seconds": None,
                    "reason": "none_done"}]


def test_a_week_with_measured_items_states_their_mean():
    """The mean is the week's seconds over the items they cover, not over every item done."""
    out = harness_svc._created_to_done_by_week([
        {"week": "2026-W01", "items_created": 2, "items_done": 4,
         "created_to_done_seconds": 600, "created_to_done_count": 3},
        {"week": "2026-W02", "items_created": 0, "items_done": 2, "created_to_done_count": 0},
    ], "2026-W02")
    assert out == [
        {"week": "2026-W01", "this_week_so_far": False, "items_created": 2, "items_done": 4,
         "created_to_done_count": 3, "created_to_done_seconds": 600, "mean_seconds": 200.0},
        # Items were done, and none of them has a duration the box can state.
        {"week": "2026-W02", "this_week_so_far": True, "items_created": 0, "items_done": 2,
         "created_to_done_count": 0, "created_to_done_seconds": None, "mean_seconds": None,
         "reason": "not_measured"},
    ]


def test_savings_states_created_to_done_from_stored_items_and_no_saving_without_attempts(
        client, auth, frozen_now):
    """Three items done 100, 200 and 300 seconds after they were created give a 200 second
    mean for their week. With no attempt reported, the saving is unavailable with its
    reason, and the money still names the price table it would have used."""
    from app.db import SessionLocal
    from app.providers import llm_meter

    project = _project(client, auth)
    created = (frozen_now - timedelta(days=1)).replace(hour=12, minute=0, second=0,
                                                       microsecond=0)
    s = SessionLocal()
    try:
        for seconds in (100, 200, 300):
            item = Item(id=f"hs{uuid.uuid4().hex[:10]}", project_id=project,
                        number=int(uuid.uuid4().int % 10**8), title="t", status="done",
                        created_at=created)
            item.done_at = created + timedelta(seconds=seconds)
            s.add(item)
        s.commit()
    finally:
        s.close()
    out = _savings(project)

    week = harness_svc.week_of(created)
    assert out["created_to_done_by_week"] == [{
        "week": week, "this_week_so_far": week == harness_svc.week_of(frozen_now),
        "items_created": 3, "items_done": 3, "created_to_done_count": 3,
        "created_to_done_seconds": 600, "mean_seconds": 200.0}]
    assert out["tokens_saved"] == {"tokens": None, "reason": "nothing_reported"}
    assert out["cost_saved"] == {"usd": None, "reason": "nothing_reported",
                                 "price_version": llm_meter.PRICES_VERSION,
                                 "basis": "list_price"}
    assert out["tokens_by_model_and_tier"]["rows"] == []
    assert {w["tokens"] for w in out["weekly_tokens_saved"]} == {None}
    assert {w["reason"] for w in out["weekly_tokens_saved"]} == {"nothing_reported"}


def test_tokens_nobody_reported_are_unavailable_never_zero(client, auth, frozen_now):
    """Tokens by model and tier: a model whose attempts reported no tokens has no token
    figure and no cost, each with its reason; a model that reported for only some of its
    attempts states what it has and says it is partial."""
    from app.providers import llm_meter

    project = _project(client, auth)
    when = frozen_now - timedelta(days=1)
    _seed(project, source="item", n=4, tokens_in=None, tokens_out=None, wall=50,
          tier="frontier", model="opus", when=when)
    _seed(project, source="item", n=3, tokens_in=100, tokens_out=50, wall=50, model="haiku",
          when=when)
    _seed(project, source="item", n=2, tokens_in=None, tokens_out=None, wall=50,
          model="haiku", when=when)
    rows = {r["model"]: r for r in _savings(project)["tokens_by_model_and_tier"]["rows"]}

    assert rows["opus"] == {
        "tier_requested": "frontier", "vendor": "anthropic", "model": "opus",
        "attempts_finished": 4, "tokens_attempts": 0, "tokens_in": None, "tokens_out": None,
        "tokens": None, "tokens_partial": True, "tokens_reason": "not_reported", "usd": None,
        "usd_reason": "tokens_not_reported"}
    haiku = rows["haiku"]
    assert (haiku["attempts_finished"], haiku["tokens_attempts"]) == (5, 3)
    assert (haiku["tokens_in"], haiku["tokens_out"], haiku["tokens"]) == (300, 150, 450)
    assert haiku["tokens_partial"] is True and "tokens_reason" not in haiku
    assert haiku["usd"] == pytest.approx(
        llm_meter.estimate_cost("anthropic", "haiku", 300, 150))


def _cell_rows(tier: str, *, routed_tokens: int | None, holdout_tokens: int | None,
               model: str = "sonnet") -> list[dict]:
    """A cell of 25 routed and 25 holdout sign-offs. Tokens of None were never reported."""
    def row(source: str, tokens: int | None) -> dict:
        out = {"tier_requested": tier, "tier_source": source, "vendor": "anthropic",
               "model": model, "signed_off": 25, "attempts_finished": 25}
        if tokens is not None:
            out.update(tokens_in=tokens, tokens_out=0, tokens_attempts=25)
        return out
    return [row("item", routed_tokens), row("holdout", holdout_tokens)]


def test_a_headline_that_sums_only_some_cells_says_it_is_partial():
    """`partial` is True when a cell was left out below the floor, and when a qualifying
    cell has no figure for the measure. Either way the total is not the whole saving."""
    whole = _cell_rows("cheap", routed_tokens=2500, holdout_tokens=7500)
    rs = harness_svc.routing_saving(whole)
    assert harness_svc._headline(rs, "tokens") == {"tokens": 5000, "partial": False}
    assert harness_svc._headline(rs, "usd")["partial"] is False

    # A cell left out below the floor: every measure's headline is partial.
    left_out = harness_svc.routing_saving(whole + [
        {"tier_requested": "frontier", "tier_source": "item", "signed_off": 30,
         "attempts_finished": 30, "tokens_in": 9, "tokens_out": 0, "tokens_attempts": 30}])
    assert left_out["partial"] is True and left_out["tokens_partial"] is False
    assert harness_svc._headline(left_out, "tokens") == {"tokens": 5000, "partial": True}
    assert harness_svc._headline(left_out, "usd")["partial"] is True

    # A qualifying cell that reported no tokens: nothing is left out, the sum is still partial.
    unreported = harness_svc.routing_saving(
        whole + _cell_rows("frontier", routed_tokens=None, holdout_tokens=None))
    assert unreported["partial"] is False and unreported["tokens_partial"] is True
    assert harness_svc._headline(unreported, "tokens") == {"tokens": 5000, "partial": True}

    # A qualifying cell on a model with no list price: tokens are whole, money is partial.
    unpriced = harness_svc.routing_saving(whole + _cell_rows(
        "frontier", routed_tokens=2500, holdout_tokens=7500, model="no-such-model"))
    assert harness_svc._headline(unpriced, "tokens") == {"tokens": 10000, "partial": False}
    money = harness_svc._headline(unpriced, "usd")
    assert money["partial"] is True and money["usd"] == pytest.approx(rs["usd"])

    # No cell has the measure: no figure, the cells' one reason, and still partial.
    none = harness_svc.routing_saving(
        _cell_rows("cheap", routed_tokens=None, holdout_tokens=7500))
    assert harness_svc._headline(none, "tokens") == {
        "tokens": None, "partial": True, "reason": "not_reported"}


def test_each_week_of_the_series_meets_the_floor_on_its_own(client, auth, frozen_now):
    """The weekly series is the routing saving of each week's rows alone, floor included.
    30 routed and 30 holdout sign-offs spread over three weeks qualify as a window, so the
    headline has a figure; no single week has 20 in each group, so each of those weeks has
    no figure and says `holdout_too_small`. It is never a share of the window's total."""
    project = _project(client, auth)
    stamps = [frozen_now - timedelta(days=d) for d in (15, 8, 1)]
    for when in stamps:
        _seed(project, source="item", n=10, tokens_in=80, tokens_out=20, wall=50, when=when)
        _seed(project, source="holdout", n=10, tokens_in=240, tokens_out=60, wall=150,
              when=when)
    out = _savings(project)

    assert out["tokens_saved"] == {"tokens": 6000, "partial": False}
    seeded = {harness_svc.week_of(w) for w in stamps}
    assert len(seeded) == 3
    for w in out["weekly_tokens_saved"]:
        assert w["tokens"] is None
        assert w["reason"] == ("holdout_too_small" if w["week"] in seeded
                               else "nothing_reported")
