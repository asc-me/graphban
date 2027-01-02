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

The four repository-wide categories (GRPH-P152 S3: `secrets`, `inventory`, `config`,
`branch_protection`) are sent once per project in `health.repository`, never on a component,
and each only after a box-push receipt has advertised its `scan_<category>` capability. There
`tool_missing`, `incomplete` and `not_applicable` are sent as they are; a category with no
record is omitted, never sent as null.

`health.design` (GRPH-3463, GRPH-3478) holds `approval`, `currency`, `match`, `labels`,
`rules` and `security_review`, each only after its own capability (`design_<name>`) has
been advertised. `approval`, `currency`, `match`, `rules` and `security_review` carry a
status and, when measured, nest fixed counts under `counts`. `labels` is sent flat
(`{status, labelled, unprotected, …}`, the GRPH-3547 shape). No spec slug, title, box,
Stack id, difference, reason, finding text, rule or person is copied. With no live
architecture spec a P160 result is `no_design`. A project with no security review sends
`security_review` as `not reviewed` with no counts.

`inventory` is the exception to counts by severity (GRPH-3186, P152 S2 decision 11): its
`counts` are two fixed totals, `components` and `no_licence`, of the latest complete
inventory record the state describes; a `tool_missing` or `incomplete` state is sent
with no `counts`. A change in what either means needs a
new advertised capability.
"""
# area: cloud
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.services import scan_inventory as inventory_svc
from app.services import scan_topology as topo_svc
from app.services import scans as scans_svc

#: The scan states the console accepts (graphban-control `stack-routes.ts` SCAN_STATES).
ACCEPTED_STATES = ("has_findings", "clean_at_sha", "never_scanned", "stale")

#: The categories the console's signals read today. `work` lists tracker items and is not a
#: scan. The GRPH-P152 S3 categories go in `health.repository` (`REPOSITORY_CATEGORIES`).
SENT_CATEGORIES = ("security", "tests", "refactor", "stub", "deadcode", "coverage")

#: The repository-wide categories, sent in `health.repository` (GRPH-P152 S3).
REPOSITORY_CATEGORIES = ("secrets", "inventory", "config", "branch_protection")
#: The states a repository category (or a `config` sub-result) is sent with. `never_scanned`
#: is not one: a category with no record is omitted.
REPOSITORY_STATES = (
    "has_findings", "clean_at_sha", "stale", "tool_missing", "incomplete", "not_applicable",
    "not_read",
)
#: The only fields `health.repository` carries.
REPOSITORY_FIELDS = ("head_sha", "categories")
#: The only fields a `config` sub-result carries.
SUB_RESULT_FIELDS = ("state", "counts")
#: The `config` sub-results, in the order the box records them.
CONFIG_SUB_RESULTS = tuple(scans_svc.CONFIG_SUB_RESULTS)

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


def _sub_counts(raw: object) -> dict[str, int]:
    src = raw if isinstance(raw, dict) else {}
    out = {}
    for sev in COUNT_SEVERITIES:
        v = src.get(sev)
        out[sev] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
    return out


def _repository_category(cat: str, cell: object) -> dict | None:
    """One repository-wide category from the repo cell, or `None` when there is no record."""
    if not isinstance(cell, dict) or cell.get("state") in (None, "never_scanned"):
        return None
    base = {
        "scanned_sha": cell.get("scanned_sha") or None,
        "scanned_at": cell.get("scanned_at") or None,
    }
    if cat == scans_svc.CONFIG:
        raw = cell.get("sub_results")
        if not isinstance(raw, dict):
            return None
        subs = {}
        for name in CONFIG_SUB_RESULTS:
            sub = raw.get(name)
            if not isinstance(sub, dict) or sub.get("state") not in REPOSITORY_STATES:
                continue
            item = {"state": sub["state"], "counts": _sub_counts(sub.get("counts"))}
            subs[name] = {k: item[k] for k in SUB_RESULT_FIELDS}
        if not subs:
            return None
        return {**base, "sub_results": subs}
    state = cell.get("state")
    if state not in REPOSITORY_STATES or state == "not_read":
        return None
    out = {"state": state, **base, "counts": _counts([cell])}
    return {k: out[k] for k in CATEGORY_FIELDS}


def _repository(rows: list[dict], advertised: frozenset[str],
                inventory_totals=None) -> dict | None:
    """`health.repository` from the repository root cell: each advertised category the box
    has a record for. `None` when there is nothing to send."""
    repo = next((r for r in rows if str(r.get("id") or "") == topo_svc.REPO_CELL_ID), None)
    if repo is None:
        return None
    cells = repo.get("categories") or {}
    cats = {}
    for cat in REPOSITORY_CATEGORIES:
        if cat not in advertised:
            continue
        folded = _repository_category(cat, cells.get(cat))
        if folded is not None:
            if cat == inventory_svc.CATEGORY:
                # Totals only from the complete record the state describes; none otherwise.
                totals = (inventory_totals(folded.get("scanned_sha"))
                          if callable(inventory_totals) else None)
                if folded["state"] in ("has_findings", "clean_at_sha", "stale") and totals:
                    folded["counts"] = {k: int(totals.get(k) or 0) for k in inventory_svc.TOTALS}
                else:
                    folded.pop("counts", None)
            cats[cat] = folded
    if not cats:
        return None
    out = {"head_sha": repo.get("head_sha") or None, "categories": cats}
    return {k: out[k] for k in REPOSITORY_FIELDS}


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


def build_report(
    db: Session, project_id: str, *, head_sha: str = "",
    advertised: frozenset[str] | None = None,
) -> dict | None:
    """The `{topology, health}` document for one project, or `None` when there is nothing
    true to send: no posted app topology, one that cannot be read, or no components.

    `advertised` names the repository-wide categories the console has advertised; by default
    the ones the latest box-push receipt listed (`box_push.scan_categories_seen`)."""
    from app.services import box_push
    from app.services import stack as stack_svc

    if advertised is None:
        advertised = box_push.scan_categories_seen(db)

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
    health_doc: dict[str, Any] = {"generated_at": generated, "components": components}
    repository = _repository(rows, frozenset(advertised),
                             lambda sha: inventory_svc.latest_totals(db, project_id, sha))
    if repository is not None:
        health_doc["repository"] = repository
    # GRPH-3463 (GRPH-3547 for labels): each design result is sent only once the console
    # has listed its own capability. Until then the report is unchanged. No name leaves.
    from app.services import spec_evidence as evidence_svc
    wanted = [k for k, cap in evidence_svc.DESIGN_CAPABILITIES.items() if cap in advertised]
    if wanted:
        health_doc["design"] = evidence_svc.design_sent(db, project_id, wanted)
    return {
        "topology": {
            "generated_at": generated,
            "hosts": [],
            "nodes": nodes,
            "edges": [],
            "empties": [],
        },
        "health": health_doc,
    }


# ---- sending it on the normal sync (GRPH-P155 S2) ----------------------------------------

#: The console's body limit for `POST /api/sync/stack`. A report over it is never cut to fit.
MAX_BYTES = 1024 * 1024
STACK_PATH = "/api/sync/stack"
_TIMEOUT = 15.0


def encode_report(doc: dict) -> bytes:
    """The exact bytes sent, so the size checked is the size the console receives."""
    import json

    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


#: The longest wait the console's `Retry-After` can ask for.
MAX_RETRY_SECONDS = 3600


def _retry_after(raw: object) -> float | None:
    """The console's `Retry-After` in seconds, at most an hour; `None` when it is not a finite
    number of seconds that is zero or more (`inf`, `nan`, a negative, text)."""
    import math

    try:
        v = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v < 0:
        return None
    return min(v, float(MAX_RETRY_SECONDS))


def _wait(wait: list[float]) -> dict:
    return {"retry_after": wait[0]} if wait else {}


def send_report(db: Session, base: str, headers: dict, project_id: str,
                doc: dict | None = None) -> dict:
    """Send one project's report and say what happened. Never raises.

    `sent` · `off` (the project's switch is off, or the box is not linked) · `nothing`
    (no report to build) · `too_large` (over 1 MiB: not sent, never cut) · `not_served`
    (the console answered `404`: it does not serve the route — not an error) · `refused` /
    `unknown` with the console's reason, sent again on the next sync.

    `doc` is a report already built (and its switch already read) by the caller, so the body
    sent is the one it measured. When the session carries `RELEASE_BEFORE_REQUEST` (the
    running sync's pass sets it), the read transaction is ended before the request, so the
    connection is never `idle in transaction` while it waits on the console (GRPH-2797).
    """
    import httpx

    from app.services import box_push, code_sync
    from app.services.project_sync_client import RELEASE_BEFORE_REQUEST

    out: dict[str, Any] = {"project_id": project_id}
    wait: list[float] = []  # the console's Retry-After, when it sent one
    try:
        if doc is None:
            if not box_push.publish_enabled(db, project_id, "stack_health"):
                return {**out, "status": "off"}
            doc = build_report(db, project_id)
            if doc is None:
                return {**out, "status": "nothing"}
        body = encode_report(doc)
        if len(body) > MAX_BYTES:
            return {**out, "status": "too_large", "bytes": len(body), "limit": MAX_BYTES}
        if db.info.get(RELEASE_BEFORE_REQUEST):
            # Every read above ran on this session; left open, that transaction would sit
            # `idle in transaction` for the whole request, up to _TIMEOUT (GRPH-2797).
            db.commit()
        try:
            resp = httpx.post(f"{base.rstrip('/')}{STACK_PATH}", content=body,
                              headers={**headers, "Content-Type": "application/json"},
                              timeout=_TIMEOUT)
        except (httpx.HTTPError, OSError) as e:
            raise code_sync.ConsoleUnknown(
                f"could not reach {base.rstrip('/')}: {e.__class__.__name__}")
        if resp.status_code == 404:
            return {**out, "status": "not_served"}
        if resp.status_code >= 400:
            seconds = _retry_after(resp.headers.get("Retry-After"))
            if seconds is not None:
                wait.append(seconds)
        code_sync._classify(resp)
        return {**out, "status": "sent"}
    except code_sync.ConsoleRefused as e:
        db.rollback()
        return {**out, "status": "refused", "reason": e.reason, **_wait(wait)}
    except code_sync.ConsoleUnknown as e:
        db.rollback()
        return {**out, "status": "unknown", "reason": e.reason, **_wait(wait)}
    except Exception as e:  # noqa: BLE001 — never fails the rest of the sync
        db.rollback()
        return {**out, "status": "error", "reason": f"{type(e).__name__}: {e}"}


def send_reports(db: Session, base: str, auth: dict, rows: list) -> list[dict]:
    """One report per mapped project, each with that project's `X-Cloud-Project` (the
    header every per-project push uses; none when the mapping has no cloud project)."""
    results = []
    for row in sorted(rows, key=lambda m: m.local_project_id):
        headers = ({**auth, "X-Cloud-Project": row.cloud_project_id}
                   if row.cloud_project_id else dict(auth))
        results.append(send_report(db, base, headers, row.local_project_id))
    return results


# ---- sending it from the box's running sync (GRPH-3193) ----------------------------------

#: Send an unchanged report this often, so the console's "last reported" time stays true.
RESEND_SECONDS = 3600
#: Wait at least this long after a refused or failed send (the console's Retry-After if longer).
RETRY_SECONDS = 300


#: Build a project's report at most this often, whatever changed (GRPH-3195).
BUILD_SECONDS = 300


class _Sent:
    """What the running sync last did for each project: `{project_id: {digest, sent_at,
    not_before, marker, built_at}}`. In memory: a restart sends once, which is the safe side."""

    def __init__(self) -> None:
        self.by_project: dict[str, dict] = {}


_PROCESS = _Sent()


def _marker(db: Session, project_id: str, scan_categories: tuple = ()) -> tuple:
    """A small stand-in for the report's inputs: the newest scan record, the app topology
    record and the code map's head. Three queries that load no code node or edge, so asking
    whether a report may be due costs nothing next to building it."""
    from sqlalchemy import func, select

    from app.models import AppTopology, CodeNode, CodeScan

    scan = db.execute(
        select(CodeScan.id, CodeScan.scanned_at).where(CodeScan.project_id == project_id)
        .order_by(CodeScan.scanned_at.desc(), CodeScan.id.desc()).limit(1)).first()
    topo = db.execute(
        select(AppTopology.mapped_sha, AppTopology.mapped_at)
        .where(AppTopology.project_id == project_id)).first()
    head = db.execute(
        select(func.count(CodeNode.id), func.max(CodeNode.updated_at), func.max(CodeNode.revision))
        .where(CodeNode.project_id == project_id)).first()
    return (tuple(scan) if scan else None, tuple(topo) if topo else None,
            tuple(head) if head else None, scan_categories)


def _digest(doc: dict) -> str:
    """The report without its `generated_at` stamps, so a clock tick is not a change."""
    import copy
    import hashlib

    d = copy.deepcopy(doc)
    for part in ("topology", "health"):
        if isinstance(d.get(part), dict):
            d[part].pop("generated_at", None)
    return hashlib.sha256(encode_report(d)).hexdigest()


def send_due(db: Session, now: datetime | None = None, state: _Sent | None = None) -> list[dict]:
    """The stack report from the running sync (GRPH-3193): for each mapped project with the
    `stack_health` switch on, send when the report changed since the last send, else once an
    hour. After a refused or failed send, wait five minutes or the console's `Retry-After`.
    Sends nothing else (no code graph, specs or digests). Never raises."""
    import logging

    from app.services.project_sync_client import RELEASE_BEFORE_REQUEST

    log = logging.getLogger(__name__)
    state = _PROCESS if state is None else state
    now = now or _utcnow()
    had = db.info.get(RELEASE_BEFORE_REQUEST)
    db.info[RELEASE_BEFORE_REQUEST] = True
    try:
        return _send_due(db, now, state, log)
    finally:
        if had is None:
            db.info.pop(RELEASE_BEFORE_REQUEST, None)
        else:
            db.info[RELEASE_BEFORE_REQUEST] = had


def _send_due(db: Session, now: datetime, state: _Sent, log) -> list[dict]:
    from datetime import timedelta

    from app.services import box_push, code_sync, link_device

    try:
        base, auth = code_sync._console_auth(db)
        # Plain ids, read before the first request: the commit ahead of it expires the rows.
        rows = sorted((m.local_project_id, m.cloud_project_id)
                      for m in link_device.mappings(db).values())
    except code_sync.NotLinked:
        return []
    except Exception:  # noqa: BLE001 — never fails the rest of the sync
        db.rollback()
        log.warning("stack report: could not read the link", exc_info=True)
        return []
    results = []
    advertised = tuple(sorted(box_push.scan_categories_seen(db)))
    for pid, cloud in rows:
        last = state.by_project.get(pid)
        try:
            if not box_push.publish_enabled(db, pid, "stack_health"):
                continue
            if last and last["not_before"] is not None and now < last["not_before"]:
                continue
            marker = _marker(db, pid, advertised)
            if last and last["built_at"] is not None:
                moved = marker != last["marker"]
                if now < last["built_at"] + timedelta(seconds=BUILD_SECONDS):
                    continue  # whatever is due waits for the five minutes to end (GRPH-3197)
                since = last["sent_at"] or last["built_at"]
                if not moved and now < since + timedelta(seconds=RESEND_SECONDS):
                    continue
            doc = build_report(db, pid)
            entry = {"digest": last["digest"] if last else None,
                     "sent_at": last["sent_at"] if last else None,
                     "not_before": None, "marker": marker, "built_at": now}
            if doc is None:
                state.by_project[pid] = entry
                continue
            digest = _digest(doc)
            if (last and last["digest"] == digest and last["sent_at"] is not None
                    and now < last["sent_at"] + timedelta(seconds=RESEND_SECONDS)):
                state.by_project[pid] = entry
                continue
        except Exception:  # noqa: BLE001
            db.rollback()
            log.warning("stack report for %s: could not build it", pid, exc_info=True)
            state.by_project[pid] = {
                "digest": last["digest"] if last else None,
                "sent_at": last["sent_at"] if last else None,
                "not_before": None, "marker": last["marker"] if last else None,
                "built_at": now}
            continue
        headers = {**auth, "X-Cloud-Project": cloud} if cloud else dict(auth)
        out = send_report(db, base, headers, pid, doc=doc)
        results.append(out)
        status = out.get("status")
        try:
            if status in ("sent", "not_served"):
                state.by_project[pid] = {**entry, "digest": digest, "sent_at": now}
            elif status == "too_large":
                # Not built again until the marker moves or an hour passes.
                state.by_project[pid] = {**entry, "digest": digest, "sent_at": now}
                log.warning("stack report for %s is %s bytes, over the %s limit: not sent",
                            pid, out.get("bytes"), out.get("limit"))
            elif status in ("refused", "unknown", "error"):
                gap = max(RETRY_SECONDS, min(float(out.get("retry_after") or 0),
                                             float(MAX_RETRY_SECONDS)))
                # The old marker stays, so the change is still pending when the wait ends.
                state.by_project[pid] = {
                    **entry, "marker": last["marker"] if last else None,
                    "not_before": now + timedelta(seconds=gap)}
                log.warning("stack report for %s not sent (%s): %s", pid, status,
                            out.get("reason"))
        except Exception:  # noqa: BLE001
            log.warning("stack report for %s: could not record the send", pid, exc_info=True)
    return results
