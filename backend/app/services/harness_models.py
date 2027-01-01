"""The box's model inventory: what each harness offers on each machine (GRPH-2279).

Fleet asks the harness (`known_models`) and reports it here. Three states, kept apart:

- `models` is None: the harness cannot be asked. Unknown, never "offers nothing".
- `models` is `[]`: the harness was asked and listed no models. Stored distinctly from unknown,
  and it replaces whatever the box held, unknown included. An empty listing marks no row
  unavailable.
- `models` is a non-empty list: checked.

Newest means `asked_at` (when the harness was asked), not when the report arrived: a report
older than the stored one is ignored, so an out-of-order post never rolls the listing back.
"""
# area: fleet
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import HarnessModelInventory, utcnow


class InventoryInvalid(ValueError):
    pass


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def row_dict(row: HarnessModelInventory) -> dict:
    models = row.models
    return {
        "machine": row.machine, "harness": row.harness, "binary_version": row.binary_version,
        "models": None if models is None else list(models),
        "state": "unknown" if models is None else ("empty" if not models else "listed"),
        "asked_at": _aware(row.asked_at).isoformat(),
        "reported_at": _aware(row.reported_at).isoformat(),
    }


def report(db: Session, project_id: str, *, machine: str, harness: str, binary_version: str = "",
           models: list[str] | None, asked_at: datetime) -> dict:
    """Store one listing. Returns the row as stored, with `stored` false when it was stale."""
    machine, harness = (machine or "").strip(), (harness or "").strip()
    if not machine or not harness:
        raise InventoryInvalid("machine and harness are required")
    clean = None if models is None else sorted({str(m) for m in models if str(m).strip()})
    asked = _aware(asked_at)
    row = db.scalar(select(HarnessModelInventory).where(
        HarnessModelInventory.project_id == project_id,
        HarnessModelInventory.machine == machine,
        HarnessModelInventory.harness == harness))
    if row is None:
        row = HarnessModelInventory(project_id=project_id, machine=machine, harness=harness,
                                    binary_version=(binary_version or "")[:64], models=clean,
                                    asked_at=asked, reported_at=utcnow())
        db.add(row)
        stored = True
    elif _aware(row.asked_at) > asked:
        stored = False
    else:
        row.binary_version = (binary_version or "")[:64]
        row.models = clean
        row.asked_at = asked
        row.reported_at = utcnow()
        stored = True
    db.flush()
    return {**row_dict(row), "stored": stored}


def inventory(db: Session, project_id: str) -> list[dict]:
    rows = db.scalars(select(HarnessModelInventory).where(
        HarnessModelInventory.project_id == project_id).order_by(
        HarnessModelInventory.machine, HarnessModelInventory.harness)).all()
    return [row_dict(r) for r in rows]


def removed_models(db: Session, project_id: str, cells: list[dict]) -> list[dict]:
    """Grid rows whose model the latest known listing for their harness no longer offers (GRPH-2282).

    A row is removed only when it has history (a cell is in the grid) and the newest listing the
    box holds for its harness is a non-empty list that omits the model. Unknown and empty
    listings, and harnesses never asked, hide nothing. The listing stores no per-model log, so
    `listed_at` is when that newest listing was asked, not when the model last appeared.

    The listing is keyed by the tier-map harness name (`agy`, `grok`) and a grid cell by the
    vendor its child declared (`google`, `xai`). Both sides fold through
    `fleet.canonical_vendor` before they are compared, or an agy row never matches its listing.
    """
    from app.services.fleet import canonical_vendor

    def _fold(name: str | None) -> str:
        return str(canonical_vendor((name or "").strip()) or "").strip().lower()

    newest: dict[str, tuple[datetime, list[str]]] = {}
    for r in db.scalars(select(HarnessModelInventory).where(
            HarnessModelInventory.project_id == project_id)).all():
        if not r.models:
            continue
        asked = _aware(r.asked_at)
        name = _fold(r.harness)
        cur = newest.get(name)
        if cur is None or asked > cur[0]:
            newest[name] = (asked, list(r.models))
    out: dict[tuple[str, str], dict] = {}
    for c in cells:
        key = c.get("key") or {}
        group = c.get("group") or {}
        model = group.get("model", key.get("model", "")) or ""
        if not model:
            continue
        shown = group.get("vendor", key.get("vendor", ""))
        for spelling in (key.get("vendor"), group.get("vendor")):
            folded = _fold(spelling)
            hit = newest.get(folded) if folded else None
            if hit is not None and model not in hit[1]:
                out[(shown, model)] = {"vendor": shown, "model": model,
                                       "listed_at": hit[0].isoformat()}
                break
    return sorted(out.values(), key=lambda d: (d["vendor"], d["model"]))
