"""The published bench snapshot (GRPH-P135 "What is published", GRPH-2646).

Each published row is one posted bench run (a `BenchBaseline`): who ran (vendor, model,
adapter), with what (harness binary version, gbfleet version), on which suite (id and
version), when, quick or full, and the per-capability rollups the server computed when the
run was posted. Rows are grouped by suite and never summed across suites: a template-suite
score and a repo-suite score are different measurements.

Read-only: building a snapshot writes nothing.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.bench import baseline_status

SCHEMA_VERSION = 1


def _cells(rollups: dict | None) -> dict:
    """Per capability: the scored `n`, `green` and the `excluded` plumbing count."""
    return {cap: {"n": int(c.get("n", 0)), "green": int(c.get("green", 0)),
                  "excluded": int(c.get("excluded", 0))}
            for cap, c in sorted((rollups or {}).items())}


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
    suites: dict[str, list[str]] = {}
    for r in out:
        suites.setdefault(r["suite_id"], []).append(r["id"])
    found = {r["id"] for r in out}
    return {"schema_version": SCHEMA_VERSION, "rows": out,
            "suites": [{"suite_id": s, "rows": ids} for s, ids in sorted(suites.items())],
            "missing": [i for i in wanted if i not in found]}
