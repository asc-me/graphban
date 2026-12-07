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
