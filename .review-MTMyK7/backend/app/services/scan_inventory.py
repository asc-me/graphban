"""The dependency inventory a complete `inventory` scan stores on the box (GRPH-3186, P152 S2).

A producer (`gban scan`, wrapping syft) sends the components it read with a complete
`inventory` record. This module checks them, counts them, keeps the document and serves it.

- A component is a unique package type, name and version, transitive dependencies included,
  counted once per project. An entry of a type nobody here recognises is counted under its
  type; one with no version is counted once under its type and name. An entry with no name
  is refused, and nothing is stored: a producer records such a run `incomplete`.
- A component has a licence when any entry with its type, name and version named one.
  Each component with none is a low-severity finding on the record, so a record with
  unlicensed components has findings and one with none is clean at its commit.
- Only the latest complete inventory per project is kept (`ScanInventory`), replaced in the
  same transaction as the record that brought the new one. A record that did not complete
  never touches it. A replaced document is gone: its record keeps its two totals and reads
  "inventory no longer kept", and a link to it is refused, never answered with another
  commit's file.
- The kept inventory is stale when a later `inventory` record did not complete, or when the
  project's head has moved past its commit. A stale inventory still downloads.
- The console gets two totals only: `components` and `no_licence` (decision 11). A change in
  what either means needs a new advertised capability, not a new field here.
"""
# area: knowledge
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CodeScan, ScanInventory

CATEGORY = "inventory"
PATH = "."
#: The two totals the console gets, and the only ones (decision 11).
TOTALS = ("components", "no_licence")
NO_LONGER_KEPT = "inventory no longer kept"
FINDING_SEVERITY = "low"
FINDING_PREFIX = "no licence recorded: "
#: A bound on one document: a run past it is refused rather than stored in part.
MAX_COMPONENTS = 100_000
_FIELD_MAX = 512


class NoLongerKept(LookupError):
    """The inventory asked for was replaced by a later complete run, or never existed."""


def _text(raw: object, what: str, i: int) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        raise ValueError(f"inventory.components[{i}].{what} must be a string; nothing was stored")
    return str(raw).strip()[:_FIELD_MAX]


def normalize(inventory: object) -> dict:
    """Check a producer's inventory and fold it into unique components.

    Returns `{tool, tool_version, components: [{type, name, version, licences}], totals}`,
    components sorted by (type, name, version). Raises `ValueError` naming the first bad
    entry; nothing is stored then.
    """
    if not isinstance(inventory, dict):
        raise ValueError("inventory must be an object with a components list; nothing was stored")
    raw = inventory.get("components")
    if not isinstance(raw, list):
        raise ValueError("inventory.components must be a list; nothing was stored")
    if len(raw) > MAX_COMPONENTS:
        raise ValueError(
            f"inventory has {len(raw)} entries, over the {MAX_COMPONENTS} a record holds; "
            "nothing was stored"
        )
    merged: dict[tuple[str, str, str], set[str]] = {}
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"inventory.components[{i}] must be an object; nothing was stored")
        name = _text(entry.get("name"), "name", i)
        if not name:
            raise ValueError(
                f"inventory.components[{i}] has no name: a run with a nameless entry is "
                "incomplete; nothing was stored"
            )
        kind = _text(entry.get("type"), "type", i) or "unknown"
        version = _text(entry.get("version"), "version", i)
        lic_raw = entry.get("licences")
        if lic_raw is None:
            lic_raw = []
        if not isinstance(lic_raw, list):
            raise ValueError(
                f"inventory.components[{i}].licences must be a list; nothing was stored"
            )
        lics = {_text(x, "licences[]", i) for x in lic_raw} - {""}
        merged.setdefault((kind, name, version), set()).update(lics)
    components = [
        {"type": k[0], "name": k[1], "version": k[2], "licences": sorted(v)}
        for k, v in sorted(merged.items())
    ]
    totals = {
        "components": len(components),
        "no_licence": sum(1 for c in components if not c["licences"]),
    }
    return {
        "tool": _text(inventory.get("tool"), "tool", -1) if inventory.get("tool") else "",
        "tool_version": (
            _text(inventory.get("tool_version"), "tool_version", -1)
            if inventory.get("tool_version") else ""
        ),
        "components": components,
        "totals": totals,
    }


def label(c: dict) -> str:
    return f"{c['type']}/{c['name']}" + (f"@{c['version']}" if c["version"] else "")


def findings(doc: dict) -> list[dict]:
    """One low-severity finding per component with no licence recorded."""
    return [
        {"severity": FINDING_SEVERITY, "summary": FINDING_PREFIX + label(c)}
        for c in doc["components"] if not c["licences"]
    ]


def keep(db: Session, project_id: str, scan: CodeScan, doc: dict) -> None:
    """Replace the project's kept inventory with `doc` unless the kept one is newer, from the complete record `scan`.

    Adds to the session; the caller commits with the record, so a refused record never
    replaces anything."""
    body = json.dumps(
        {"tool": doc["tool"], "tool_version": doc["tool_version"],
         "components": doc["components"]},
        sort_keys=True, separators=(",", ":"),
    )
    row = db.get(ScanInventory, project_id)
    if row is None:
        row = ScanInventory(project_id=project_id)
        db.add(row)
    elif _aware(scan.scanned_at) < _aware(row.scanned_at):
        # A late or replayed report: its record is stored, the newer inventory stays.
        return
    row.scan_id = scan.id
    row.scanned_sha = scan.scanned_sha
    row.scanned_at = scan.scanned_at
    row.components = doc["totals"]["components"]
    row.no_licence = doc["totals"]["no_licence"]
    row.document = body


def kept_scan_id(db: Session, project_id: str) -> str | None:
    row = db.get(ScanInventory, project_id)
    return row.scan_id if row is not None else None


def record_totals(scan: CodeScan) -> dict | None:
    """A record's two totals, or None when it has none (not a complete inventory record)."""
    if scan.category != CATEGORY or scan.inventory_components is None:
        return None
    return {"components": scan.inventory_components,
            "no_licence": scan.inventory_no_licence or 0}


def record_view(scan: CodeScan, kept: str | None, project_id: str) -> dict | None:
    """What a record says about its inventory: totals, whether its document is still kept,
    and the link while it is."""
    totals = record_totals(scan)
    if totals is None:
        return None
    if scan.id == kept:
        return {**totals, "kept": True, "download_url": download_url(project_id, scan.id)}
    return {**totals, "kept": False, "note": NO_LONGER_KEPT}


def download_url(project_id: str, scan_id: str) -> str:
    return f"/api/platform/stack/inventory/{scan_id}?project_id={project_id}"


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def status(db: Session, project_id: str, *, head_sha: str = "") -> dict:
    """The kept inventory: its commit, time, totals, link and stale mark.

    `kept: false` when no complete run was ever stored. `stale_reasons` names why it is
    stale; a stale inventory still downloads."""
    row = db.get(ScanInventory, project_id)
    head = (head_sha or "").strip()
    if row is None:
        return {"project_id": project_id, "kept": False, "head_sha": head or None,
                "note": "no complete inventory run has been recorded"}
    reasons = []
    later = db.scalars(
        select(CodeScan).where(
            CodeScan.project_id == project_id,
            CodeScan.category == CATEGORY,
            CodeScan.path == PATH,
            CodeScan.scanned_at > row.scanned_at,
            CodeScan.result != "complete",
        ).order_by(CodeScan.scanned_at.desc()).limit(1)
    ).first()
    if later is not None:
        reasons.append(
            f"a later run did not complete ({later.result} at {later.scanned_sha[:12]})"
        )
    if head and head != row.scanned_sha:
        reasons.append(f"the project's head moved to {head[:12]}")
    scanned_at = _aware(row.scanned_at)
    return {
        "project_id": project_id,
        "kept": True,
        "scan_id": row.scan_id,
        "scanned_sha": row.scanned_sha,
        "scanned_at": scanned_at.isoformat() if scanned_at else None,
        "components": row.components,
        "no_licence": row.no_licence,
        "head_sha": head or None,
        "stale": bool(reasons),
        "stale_reasons": reasons,
        "download_url": download_url(project_id, row.scan_id),
    }


def download(db: Session, project_id: str, scan_id: str, *, head_sha: str = "") -> dict:
    """The kept inventory's document when `scan_id` names it. Raises `NoLongerKept` for any
    other id: a replaced inventory is never answered with another commit's file."""
    row = db.get(ScanInventory, project_id)
    if row is None or row.scan_id != (scan_id or "").strip():
        raise NoLongerKept(NO_LONGER_KEPT)
    meta = status(db, project_id, head_sha=head_sha)
    body = json.loads(row.document or "{}")
    return {
        "format": "graphban-dependency-inventory/1",
        "project_id": project_id,
        "scan_id": row.scan_id,
        "scanned_sha": row.scanned_sha,
        "scanned_at": meta["scanned_at"],
        "stale": meta["stale"],
        "stale_reasons": meta["stale_reasons"],
        "tool": body.get("tool") or "",
        "tool_version": body.get("tool_version") or "",
        "totals": {"components": row.components, "no_licence": row.no_licence},
        "components": body.get("components") or [],
    }


def latest_totals(db: Session, project_id: str, scanned_sha: str | None) -> dict | None:
    """The two totals of the newest inventory record at `scanned_sha` when that record is a
    complete one, else None: a run that did not complete has no totals to send, even when an
    earlier complete run at the same commit had some."""
    sha = (scanned_sha or "").strip()
    if not sha:
        return None
    scan = db.scalars(
        select(CodeScan).where(
            CodeScan.project_id == project_id,
            CodeScan.category == CATEGORY,
            CodeScan.path == PATH,
            CodeScan.scanned_sha == sha,
        ).order_by(CodeScan.scanned_at.desc()).limit(1)
    ).first()
    if scan is None or scan.result != "complete":
        return None
    return record_totals(scan)


_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def safe_name_part(raw: object, limit: int = 64) -> str:
    """`raw` cut to letters, digits, dots, dashes and underscores, for a filename."""
    return _SAFE.sub("", str(raw or ""))[:limit] or "unknown"
