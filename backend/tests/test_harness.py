"""GRPH-P121 "Shared savings fixture" — the box states the routing saving the console does.

`fixtures/routing-saving.json` is a copy of the console's `server/src/fixtures/routing-saving.json`
(GBC-449). Both sides run every case in it. Refresh the copy when the console changes it; never
edit a case here.

Money (`usd`, `saving_usd`, `usd_*`) is the console's alone: the box carries no list-price
table (PRD-41 D19), so those keys are not compared.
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
    and in length. Money keys are skipped (see the module docstring)."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{where}: {actual!r} is not an object"
        for key, want in expected.items():
            if _is_money(key):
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


def _seed(project_id: str, *, source: str, n: int, tokens_in: int, tokens_out: int, wall: int):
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
                tier_source=source, tier_requested="cheap", vendor="anthropic", model="sonnet",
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
