"""The published bench snapshot (GRPH-P135 "What is published", GRPH-2646).

Each published row is one posted bench run (a `BenchBaseline`): who ran (vendor, model,
adapter), with what (harness binary version, gbfleet version), on which suite (id and
version), when, quick or full, and the per-capability rollups the server computed when the
run was posted. Rows are grouped by suite and never summed across suites: a template-suite
score and a repo-suite score are different measurements.

A cell is read the way the bench view reads one (GRPH-2647): below `FLOOR` scored tasks it is
"not enough data", never a percentage. Plumbing outcomes (`PLUMBING`: harness_error,
never_registered, vendor_refused) never reach `n` — the server's rollup counts them as
`excluded`, so a vendor 403 is not a failure of the model. A quick or partial run is grouped
apart from full runs on the same suite, so it is never shown beside them as if comparable.

Read-only: building a snapshot writes nothing.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.bench import baseline_status
from app.services.harness import FLOOR

SCHEMA_VERSION = 1

#: What a cell below the floor shows in place of a rate.
NOT_ENOUGH_DATA = "not enough data"


def _cell(c: dict) -> dict:
    """One capability cell: scored `n`, `green`, the `excluded` plumbing count, and what is
    shown — a rate only at `n >= FLOOR`, else "not enough data" with `rate` null."""
    n, green = int(c.get("n", 0)), int(c.get("green", 0))
    enough = n >= FLOOR
    rate = round(green / n, 3) if enough else None
    return {"n": n, "green": green, "excluded": int(c.get("excluded", 0)), "rate": rate,
            "shown": f"{round(100 * green / n)}%" if enough else NOT_ENOUGH_DATA}


def _cells(rollups: dict | None) -> dict:
    return {cap: _cell(c) for cap, c in sorted((rollups or {}).items())}


def snapshot_row(row) -> dict:
    """One published row. Unreported provenance is null, never a guessed value."""
    return {
        "id": row.id,
        "vendor": row.vendor,
        "model": row.model,
        "adapter": row.adapter or None,
        "harness_version": row.binary_version or None,
        "gbfleet_version": row.gbfleet_version or None,
        "suite_id": row.suite_id,
        "suite_version": row.suite_version,
        "run_date": row.posted_at.date().isoformat(),
        "mode": baseline_status(row),
        "capabilities": _cells(row.rollups),
    }


def build_snapshot(db: Session, project_id: str, run_ids: list[str]) -> dict:
    """The snapshot of the named runs on `project_id`. A run not named is absent."""
    from app.models import BenchBaseline

    wanted = list(dict.fromkeys(run_ids))
    rows = db.scalars(select(BenchBaseline).where(
        BenchBaseline.source_project_id == project_id,
        BenchBaseline.id.in_(wanted))).all() if wanted else []
    out = sorted((snapshot_row(r) for r in rows),
                 key=lambda r: (r["suite_id"], r["vendor"], r["model"], r["run_date"], r["id"]))
    # One group per suite AND mode: a quick run is never listed beside full ones.
    groups: dict[tuple[str, str], list[str]] = {}
    for r in out:
        groups.setdefault((r["suite_id"], r["mode"]), []).append(r["id"])
    found = {r["id"] for r in out}
    return {"schema_version": SCHEMA_VERSION, "floor": FLOOR, "rows": out,
            "suites": [{"suite_id": s, "mode": m, "rows": ids}
                       for (s, m), ids in sorted(groups.items())],
            "missing": [i for i in wanted if i not in found]}
