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


def _seed(project_id: str, *, source: str, n: int, tokens_in: int, tokens_out: int, wall: int,
          tier: str = "cheap", model: str = "sonnet"):
    from app.db import SessionLocal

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
                wall_seconds=wall, derived_at=datetime.now(timezone.utc) - timedelta(days=1)))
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


def test_savings_report_prices_the_saving_from_the_boxs_one_table(client, auth):
    """Cost saved is the token saving at `llm_meter.PRICES` list prices, and every money
    figure carries that table's version."""
    from app.providers import llm_meter

    project = client.post("/api/projects", json={"name": f"HS{uuid.uuid4().hex[:6]}"},
                          headers=auth).json()["id"]
    _seed(project, source="item", n=25, tokens_in=80, tokens_out=20, wall=50)
    _seed(project, source="holdout", n=25, tokens_in=240, tokens_out=60, wall=150)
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

    weeks = out["weekly_tokens_saved"]
    assert weeks and weeks[-1]["this_week_so_far"] is True
    assert sum(1 for w in weeks if w["this_week_so_far"]) == 1
    # A week with no figure is None with its reason, never 0.
    for w in weeks:
        assert w["tokens"] is not None or w["reason"]

    done = out["created_to_done_by_week"]
    assert sum(w["items_done"] for w in done) == 50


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
