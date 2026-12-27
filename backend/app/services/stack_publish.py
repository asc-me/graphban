"""The stack report the box sends to the cloud console (GRPH-P155 S1).

One document per project, `{topology, health}`, built from the scan health the box already
computes (`scans.component_health`). Only states, counts, scanned commits, times and
component ids and directories leave the box: the document is built from fixed lists of
allowed fields, so finding text, a finding's path, rule ids, notes and reporter names are
never copied, and a field added to the scan health later is not sent until it is named here.

The console accepts four scan states and refuses a whole report with `422` on any other, so a
category whose worst row is in another state (`tool_missing`, `incomplete`,
`not_applicable`, `not_computable`) is left out. The console then reads it as having no
scanner, which is not clean.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.services import scan_topology as topo_svc
from app.services import scans as scans_svc

#: The scan states the console accepts (graphban-control `stack-routes.ts` SCAN_STATES).
ACCEPTED_STATES = ("has_findings", "clean_at_sha", "never_scanned", "stale")

#: The categories the console's signals read today. `work` lists tracker items and is not a
#: scan. GRPH-P152 S3 adds its categories here.
SENT_CATEGORIES = ("security", "tests", "refactor", "stub", "deadcode", "coverage")

#: Worst first. Anything not accepted ranks between findings and stale, so a clean or stale
#: row never hides a blocked one.
_UNACCEPTED = "_unaccepted"
_RANK = {
    "has_findings": 0,
    _UNACCEPTED: 1,
    "stale": 2,
    "never_scanned": 3,
    "clean_at_sha": 4,
}

#: The only fields a category carries in the document.
CATEGORY_FIELDS = ("state", "scanned_sha", "scanned_at", "counts")
#: The only fields a health component carries.
COMPONENT_FIELDS = ("id", "path", "head_sha", "categories")
#: Severities counted, as the box normalises them.
COUNT_SEVERITIES = scans_svc._SEV_ORDER


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _rank(state: object) -> int:
    if state in ACCEPTED_STATES:
        return _RANK[state]  # type: ignore[index]
    return _RANK[_UNACCEPTED]


def _counts(cells: list[dict]) -> dict[str, int]:
    out = {s: 0 for s in COUNT_SEVERITIES}
    for cell in cells:
        if cell.get("state") != "has_findings":
            continue
        for f in cell.get("findings") or []:
            sev = scans_svc._norm_sev(str((f.get("severity") if isinstance(f, dict) else "") or "med"))
            if sev in out:
                out[sev] += 1
    return out


def _fold_category(cells: list[dict]) -> dict | None:
    """One category from a component's rows: the worst state wins. `None` when that worst
    state is not one the console accepts — the category is then left out."""
    if not cells:
        return None
    worst = min(_rank(c.get("state")) for c in cells)
    winners = [c for c in cells if _rank(c.get("state")) == worst]
    state = winners[0].get("state")
    if state not in ACCEPTED_STATES:
        return None
    latest = max(winners, key=lambda c: str(c.get("scanned_at") or ""))
    out = {
        "state": state,
        "scanned_sha": latest.get("scanned_sha") or None,
        "scanned_at": latest.get("scanned_at") or None,
        "counts": _counts(winners),
    }
    return {k: out[k] for k in CATEGORY_FIELDS}


def _labels(record) -> dict[str, str]:
    out: dict[str, str] = {}
    for comp in list(getattr(record, "components", None) or []):
        if not isinstance(comp, dict):
            continue
        cid = str(comp.get("id") or "").strip()
        label = comp.get("label")
        if cid and isinstance(label, str) and label.strip():
            out[cid] = label.strip()
    return out


def _is_directory_cell(comp: dict) -> bool:
    cid = str(comp.get("id") or "")
    return not (
        cid.startswith("sec:") or cid.startswith("cov:") or cid.startswith("_coverage:")
        or cid == topo_svc.REPO_CELL_ID
    )


def _owner(path: str, dirs: list[dict]) -> dict | None:
    """The deepest directory component whose directory contains `path`."""
    best: dict | None = None
    best_len = -1
    for d in dirs:
        prefix = d["path"]
        if topo_svc._under(prefix, path):
            depth = 0 if topo_svc.is_root(prefix) else len(prefix.rstrip("/"))
            if depth > best_len:
                best, best_len = d, depth
    return best


def build_report(db: Session, project_id: str, *, head_sha: str = "") -> dict | None:
    """The `{topology, health}` document for one project, or `None` when there is nothing
    true to send: no posted app topology, one that cannot be read, or no components."""
    from app.services import stack as stack_svc

    record, unreadable = stack_svc._load_app_record(db, project_id)
    if unreadable or record is None:
        return None
    health = scans_svc.component_health(db, project_id, head_sha=head_sha)
    rows = [c for c in health.get("components") or [] if isinstance(c, dict)]

    # Directory components own their lockfile and coverage rows.
    dirs = [c for c in rows if _is_directory_cell(c)]
    entries: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def entry(cid: str, path: str, head: object) -> dict[str, Any]:
        if cid not in entries:
            entries[cid] = {"id": cid, "path": path, "head_sha": head, "cells": {}}
            order.append(cid)
        return entries[cid]

    def add(target: dict[str, Any], row: dict) -> None:
        for cat, cell in (row.get("categories") or {}).items():
            if cat in SENT_CATEGORIES and isinstance(cell, dict):
                target["cells"].setdefault(cat, []).append(cell)

    for d in dirs:
        add(entry(str(d["id"]), d["path"], d.get("head_sha")), d)
    taken = {str(d["id"]) for d in dirs}
    for row in rows:
        if _is_directory_cell(row):
            continue
        cid = str(row.get("id") or "")
        if cid.startswith("_coverage:") or cid == topo_svc.REPO_CELL_ID:
            continue  # not a component: no-graph coverage and the repo-wide compliance cell
        owner = _owner(str(row.get("path") or ""), dirs)
        if owner is not None:
            add(entries[str(owner["id"])], row)
        elif cid.startswith("sec:"):
            # A lockfile outside every component's directory keeps its own entry.
            own = cid.removeprefix("sec:")
            if not own or own in taken:
                own = cid
            taken.add(own)
            add(entry(own, str(row.get("path") or ""), row.get("head_sha")), row)

    if not order:
        return None

    labels = _labels(record)
    components = []
    for cid in order:
        e = entries[cid]
        cats = {}
        for cat in SENT_CATEGORIES:
            folded = _fold_category(e["cells"].get(cat) or [])
            if folded is not None:
                cats[cat] = folded
        comp = {"id": e["id"], "path": e["path"], "head_sha": e["head_sha"], "categories": cats}
        components.append({k: comp[k] for k in COMPONENT_FIELDS})

    generated = _utcnow().isoformat()
    nodes = [
        {"id": c["id"], "label": labels.get(c["id"]) or c["id"], "kind": "deployable"}
        for c in components
    ]
    return {
        "topology": {
            "generated_at": generated,
            "hosts": [],
            "nodes": nodes,
            "edges": [],
            "empties": [],
        },
        "health": {
            "generated_at": generated,
            "components": components,
        },
    }
