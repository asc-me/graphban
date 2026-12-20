"""The published bench snapshot (GRPH-P135 "What is published", GRPH-2646).

Each published row is one posted bench run (a `BenchBaseline`): who ran (vendor, model,
adapter), with what (harness binary version, gbfleet version), on which suite (id and
version), when, quick or full, and the per-capability rollups the server computed when the
run was posted. Rows are grouped by suite and never summed across suites: a template-suite
score and a repo-suite score are different measurements.

Task validity (GRPH-P135 "Task validity guard", GRPH-2649): a task `gbfleet bench validate`
found invalid (it does not discriminate, or its brief does not state what its held-out tests
check) is passed in with its reason; its outcomes are dropped from every row's rollups and the
task is listed under `invalid` with that reason. A task every chosen run scored red is listed
under `flagged` with those run ids for a person to look at; it is not dropped.

A cell is read the way the bench view reads one (GRPH-2647): below `FLOOR` scored tasks it is
"not enough data", never a percentage. Plumbing outcomes (`PLUMBING`: harness_error,
never_registered, vendor_refused) never reach `n` — the server's rollup counts them as
`excluded`, so a vendor 403 is not a failure of the model. A quick or partial run is grouped
apart from full runs on the same suite, so it is never shown beside them as if comparable.

Every row shows its run date and the snapshot shows its own date (`snapshot_date`). Nothing
expires: there is no SLA and no row is dropped for age. A row whose suite version or harness
version is older than the newest one in the snapshot for that suite and adapter is labelled
"older suite version" (GRPH-2648) — it stays published, but a reader sees it was superseded.

Vendor terms (GRPH-2651): before a vendor's rows are first published, a person records that
its terms allow it, with a link to those terms (`record_vendor_terms`). A snapshot omits every
row of a vendor with no such record and lists the vendor under `withheld`; the approved
vendors and their terms links are listed under `vendor_terms`.

Task pins (GRPH-2651): each row lists the tasks it ran under `tasks`, each pinned to the row's
suite id and version and, for a repo suite, the task's `base_sha` and brief (`title`, `brief`)
from the project's suite manifest. The manifest keeps only its current version, so a row also
names the `manifest_version` the pins were read from; a task not in the manifest (or a
template-suite task, whose manifest lives with gbfleet) pins null rather than a guess.

Building a snapshot writes nothing; recording vendor terms is the one write here.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.bench import PLUMBING, _is_green, _rollups, baseline_status
from app.services.harness import FLOOR, AttemptRefused

SCHEMA_VERSION = 1

#: What a cell below the floor shows in place of a rate.
NOT_ENOUGH_DATA = "not enough data"

#: The label on a row run on a superseded suite or harness version.
OLDER_SUITE_VERSION = "older suite version"


def _version_key(v: str) -> tuple:
    """A sortable key for a version string: numeric runs compare as numbers ("0.10.0" is
    newer than "0.9.1", "10" newer than "7"), anything else as text."""
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p)
                 for p in re.findall(r"\d+|[^\d.\-+_]+", v))


def _label_older(rows: list[dict]) -> None:
    """Label each row whose suite or harness version is older than the newest in `rows` for
    its suite and adapter. An unreported version is never older and never the newest."""
    newest: dict[tuple, dict[str, tuple]] = {}
    for r in rows:
        best = newest.setdefault((r["suite_id"], r["adapter"]), {})
        for f in ("suite_version", "harness_version"):
            if r[f]:
                k = _version_key(r[f])
                if f not in best or k > best[f]:
                    best[f] = k
    for r in rows:
        best = newest[(r["suite_id"], r["adapter"])]
        older = any(r[f] and _version_key(r[f]) < best[f]
                    for f in ("suite_version", "harness_version"))
        r["label"] = OLDER_SUITE_VERSION if older else None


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


def _invalid_index(invalid) -> dict[tuple[str, str], str]:
    """(suite_id, task_id) -> reason, from [{suite_id, task_id, reason}]."""
    out: dict[tuple[str, str], str] = {}
    for t in invalid or []:
        reason = str(t.get("reason") or "").strip()
        if not reason:
            raise ValueError(f"invalid task {t.get('task_id')!r} needs a reason")
        out[(str(t["suite_id"]), str(t["task_id"]))] = reason
    return out


def snapshot_row(row, dropped: set[str] = frozenset()) -> dict:
    """One published row. Unreported provenance is null, never a guessed value. Outcomes of
    the `dropped` (invalid) task ids are taken out of the rollups."""
    rollups = row.rollups
    if dropped and any(o["task_id"] in dropped for o in row.outcomes or []):
        rollups = _rollups([o for o in row.outcomes or [] if o["task_id"] not in dropped])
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
        "capabilities": _cells(rollups),
        "label": None,
    }


REPO_SUITE_PREFIX = "repo:"


def record_vendor_terms(db: Session, *, project_id: str, user_id: str, body: dict) -> dict:
    """Record (or replace) a person's approval that `vendor`'s terms allow publication."""
    from app.models import BenchVendorTerms
    from app.services.fleet import canonical_vendor

    vendor = body.get("vendor")
    url = body.get("terms_url")
    if not isinstance(vendor, str) or not vendor.strip():
        raise AttemptRefused("name the vendor whose terms allow publication", status=422)
    if not isinstance(url, str) or not re.match(r"^https?://\S+$", url.strip()) \
            or len(url.strip()) > 512:
        raise AttemptRefused("terms_url must be an http(s) link to the vendor's terms",
                             status=422)
    vendor = canonical_vendor(vendor.strip())
    row = db.get(BenchVendorTerms, (project_id, vendor))
    if row is None:
        row = BenchVendorTerms(project_id=project_id, vendor=vendor)
        db.add(row)
    row.terms_url = url.strip()
    row.recorded_by = user_id
    row.recorded_at = datetime.now(timezone.utc)
    db.flush()
    return _terms_view(row)


def _terms_view(row) -> dict:
    return {"vendor": row.vendor, "terms_url": row.terms_url,
            "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None}


def list_vendor_terms(db: Session, project_id: str) -> list[dict]:
    from app.models import BenchVendorTerms

    return [_terms_view(r) for r in db.scalars(select(BenchVendorTerms).where(
        BenchVendorTerms.project_id == project_id).order_by(BenchVendorTerms.vendor))]


def _pin_tasks(db: Session, project_id: str, rows: list, out: list[dict]) -> None:
    """Pin each row's tasks to its suite id and version, and for a repo suite to the
    manifest's base sha and brief."""
    from app.models import BenchSuite, BenchSuiteTask

    manifest: dict[str, object] = {}
    manifest_version = None
    if any(r.suite_id.startswith(REPO_SUITE_PREFIX) for r in rows):
        suite = db.get(BenchSuite, project_id)
        manifest_version = suite.version if suite else None
        manifest = {t.task_id: t for t in db.scalars(select(BenchSuiteTask).where(
            BenchSuiteTask.project_id == project_id))}
    by_id = {r.id: r for r in rows}
    for o in out:
        src = by_id[o["id"]]
        repo = src.suite_id.startswith(REPO_SUITE_PREFIX)
        o["manifest_version"] = manifest_version if repo else None
        tasks = []
        for tid in dict.fromkeys(x.get("task_id") for x in (src.outcomes or [])
                                 if x.get("task_id")):
            t = manifest.get(tid) if repo else None
            tasks.append({"task_id": tid, "suite_id": src.suite_id,
                          "suite_version": src.suite_version,
                          "base_sha": t.base_sha if t else None,
                          "title": t.title if t else None,
                          "brief": t.description if t else None})
        o["tasks"] = tasks


def _flagged(rows, invalid: dict[tuple[str, str], str]) -> list[dict]:
    """Tasks red in every chosen run that scored them (plumbing is not a score), per suite."""
    seen: dict[tuple[str, str], dict] = {}
    for r in rows:
        for o in r.outcomes or []:
            key = (r.suite_id, o["task_id"])
            if key in invalid or o["outcome"] in PLUMBING:
                continue
            cell = seen.setdefault(key, {"runs": [], "green": False})
            cell["green"] = cell["green"] or _is_green(o)
            if r.id not in cell["runs"]:
                cell["runs"].append(r.id)
    return [{"suite_id": s, "task_id": t, "runs": sorted(c["runs"])}
            for (s, t), c in sorted(seen.items()) if not c["green"]]


def build_snapshot(db: Session, project_id: str, run_ids: list[str],
                   now: datetime | None = None,
                   invalid: list[dict] | None = None) -> dict:
    """The snapshot of the named runs on `project_id`. A run not named is absent.

    `invalid`: [{suite_id, task_id, reason}] from `gbfleet bench validate`. Each is dropped
    from the rollups of its suite's rows and listed with its reason and the rows it left."""
    from app.models import BenchBaseline

    wanted = list(dict.fromkeys(run_ids))
    named = db.scalars(select(BenchBaseline).where(
        BenchBaseline.source_project_id == project_id,
        BenchBaseline.id.in_(wanted))).all() if wanted else []
    terms = {t["vendor"]: t for t in list_vendor_terms(db, project_id)}
    withheld: dict[str, list[str]] = {}
    rows = []
    for r in named:
        if r.vendor in terms:
            rows.append(r)
        else:
            withheld.setdefault(r.vendor, []).append(r.id)
    bad = _invalid_index(invalid)
    drop: dict[str, set[str]] = {}
    for suite_id, task_id in bad:
        drop.setdefault(suite_id, set()).add(task_id)
    out = sorted((snapshot_row(r, drop.get(r.suite_id, set())) for r in rows),
                 key=lambda r: (r["suite_id"], r["vendor"], r["model"], r["run_date"], r["id"]))
    _label_older(out)
    _pin_tasks(db, project_id, rows, out)
    # One group per suite AND mode: a quick run is never listed beside full ones.
    groups: dict[tuple[str, str], list[str]] = {}
    for r in out:
        groups.setdefault((r["suite_id"], r["mode"]), []).append(r["id"])
    found = {r.id for r in named}
    listed = [{"suite_id": s, "task_id": t, "reason": why,
               "rows": sorted(r.id for r in rows if r.suite_id == s
                              and any(o["task_id"] == t for o in r.outcomes or []))}
              for (s, t), why in sorted(bad.items())]
    snapshot_date = (now or datetime.now(timezone.utc)).date().isoformat()
    return {"schema_version": SCHEMA_VERSION, "snapshot_date": snapshot_date,
            "floor": FLOOR, "rows": out,
            "suites": [{"suite_id": s, "mode": m, "rows": ids}
                       for (s, m), ids in sorted(groups.items())],
            "missing": [i for i in wanted if i not in found],
            "invalid": listed, "flagged": _flagged(rows, bad),
            # Vendors whose terms no person has approved: their rows are not published.
            "withheld": [{"vendor": v, "rows": sorted(ids)} for v, ids in sorted(withheld.items())],
            "vendor_terms": [{"vendor": v, "terms_url": terms[v]["terms_url"]}
                             for v in sorted({r["vendor"] for r in out})]}
