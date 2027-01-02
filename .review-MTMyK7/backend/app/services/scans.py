"""Code-health scans — agent-reported findings for the Stack overlay (GRPH-1035).

Producer = agent-with-repo (MCP `record_scan`), same shape as `describe_code`. The server
stores + serves; it never runs the scanner. A health badge NEVER defaults to green:

  clean_at_sha  — a scan exists, zero findings, scanned_sha matches head, result complete
  has_findings  — a scan exists with findings (at head, or head unknown)
  never_scanned — no scan for this category × component
  stale         — a scan exists but scanned_sha ≠ head (result does not cover what's running)
  tool_missing  — scanner not on the machine (producer result, not never_scanned)
  not_applicable — scanner does not apply at this path
  incomplete    — scanner ran but did not finish (findings may be present)
  not_computable — coverage when the project has no code-graph nodes (server-derived)

Ship security end-to-end first. Coverage and open-work are derived from the code graph /
tracker (built-in, no agent producer required). Refactor, stub and tests stay never_scanned
until their own scanners report.

Tests (GRPH-1061) is one result per component path at a commit from a test runner (pytest,
vitest, jest, any JUnit producer). It must carry `tests={passed, failed, skipped}`: without
counts an empty findings list cannot be told apart from a suite that collected nothing. Each
failing test is a finding; a run that executed zero tests is stored WITH a finding, never as
clean; skips are written into the note rather than folded into the passes. The counts live
in the note, not a column — a reader sees them where the scan's other context already is.

History (GRPH-1128): a report never deletes an earlier one. Every report is a row; a cell
reads the newest row per (scanner, path), and `scan_status` for a path returns every row
newest first, each naming what cleared and what is new against the row before it.
"""
# area: knowledge
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from app import tagging
from app.models import CodeRef, CodeScan, Item, Project, ScanFinding
from app.services import code_graph as code_svc
from app.services import scan_inventory as inventory_svc
from app.services import scan_topology as topo_svc
from app.services.clustering import _match

logger = logging.getLogger("graphban.scans")

# Overlay categories — match docs/design/Stack.dc.html CAT list.
# The last four (GRPH-3159, P152 S1) evidence compliance controls; they are repo-wide, so
# their cell is the repository root (scan_topology.REPO_CELL_CATEGORIES).
CATEGORIES = (
    "security", "refactor", "stub", "deadcode", "coverage", "tests", "work",
    "secrets", "inventory", "config", "branch_protection",
)
CATEGORY_LABELS = {
    "security": "Security",
    "refactor": "Refactoring · complexity",
    "stub": "Partial implementation",
    "deadcode": "Dead code · unused",
    "coverage": "Coverage · graph staleness",
    "tests": "Tests",
    "work": "Open work",
    "secrets": "Secrets",
    "inventory": "Dependency inventory",
    "config": "Configuration · encryption · logging",
    "branch_protection": "Branch protection",
}

SEVERITIES = ("crit", "critical", "high", "med", "medium", "low", "info")
_SEV_NORM = {
    "crit": "crit", "critical": "crit",
    "high": "high",
    "med": "med", "medium": "med",
    "low": "low",
    "info": "info",
}
_SEV_ORDER = ("crit", "high", "med", "low", "info")
_DEPENDENCY_VALUES = frozenset({"direct", "transitive"})

# Stack deployable id → repo path prefix (ticket paths; api owns backend/, not "api/").
COMPONENT_PATHS: dict[str, str] = {
    "web": "web/",
    "api": "backend/",
    "fleet": "fleet/",
    "cli": "cli/",
}

# Scanners that roll into the security category when `category` is omitted.
_SECURITY_SCANNERS = frozenset({
    "security", "pip-audit", "bandit", "npm-audit", "osv-scanner", "osv", "semgrep",
    "safety", "trivy",
})

# Unused functions, exports and files (GRPH-1060): vulture for Python, knip/ts-prune for TS/JS.
_DEADCODE_SCANNERS = frozenset({"deadcode", "vulture", "knip", "ts-prune"})
# Test runners that roll into the tests category when `category` is omitted.
_TEST_SCANNERS = frozenset({"pytest", "vitest", "jest", "junit", "tests"})
_REFACTOR_SCANNERS = frozenset({"radon", "complexity", "eslint-complexity", "refactor"})
_STUB_SCANNERS = frozenset({"stubscan", "stub", "partial"})
_COVERAGE_SCANNERS = frozenset({"graphcheck", "coverage", "code-graph"})
# Compliance categories (GRPH-3159). Each id names one established tool, or the category.
_SECRETS_SCANNERS = frozenset({"secrets", "gitleaks", "trufflehog", "detect-secrets"})
_INVENTORY_SCANNERS = frozenset({"inventory", "syft", "cdxgen", "cyclonedx"})
_CONFIG_SCANNERS = frozenset({"config", "checkov", "kics"})
_BRANCH_PROTECTION_SCANNERS = frozenset({"branch_protection", "branch-protection"})

# A `config` record reads three things at once, each with its own state (GRPH-3159): a
# control mapped to `encryption` is never evidenced by a clean `settings`.
CONFIG = "config"
CONFIG_SUB_RESULTS = ("settings", "encryption", "logging")
# A sub-result the record did not name and has no finding in. Never clean.
NOT_READ = "not_read"
_SUB_PRODUCER_RESULTS = frozenset({"complete", "not_applicable", "incomplete", "tool_missing"})
# How many files a config run read (GRPH-3187, P152 S2). Sent inside `sub_results`, stored
# with them, and shown on the cell; None when the record does not say (never read as zero).
FILES_READ = "files_read"
# What the scanned repository chose to leave out of a config run (GRPH-3510): the paths it
# skips and the checks it turns off. Sent and stored with `sub_results`, shown on the cell,
# and never published to the console.
DISCLOSED = ("skipped_paths", "skipped_checks")
_MAX_DISCLOSED = 500
_MAX_DISCLOSED_LEN = 500

# What a complete `secrets` run read (GRPH-3185, P152 S2): the next run reads only the commits
# added since `last_commit` when the tool, its version and its rules hash are unchanged.
SECRETS = "secrets"
SCAN_STATE_KEYS = ("tool", "version", "rules_hash", "last_commit")

# scanner_id → category when `category` is omitted. There is no fallback: an unknown
# scanner with no category is refused, because any default category lets one empty row
# paint that cell clean at head (GRPH-1108).
_INFERRED_CATEGORY: tuple[tuple[str, frozenset[str]], ...] = (
    ("security", _SECURITY_SCANNERS),
    ("refactor", _REFACTOR_SCANNERS),
    ("stub", _STUB_SCANNERS),
    ("deadcode", _DEADCODE_SCANNERS),
    ("coverage", _COVERAGE_SCANNERS),
    ("tests", _TEST_SCANNERS),
    ("secrets", _SECRETS_SCANNERS),
    ("inventory", _INVENTORY_SCANNERS),
    ("config", _CONFIG_SCANNERS),
    ("branch_protection", _BRANCH_PROTECTION_SCANNERS),
)
_TEST_COUNTS = ("passed", "failed", "skipped")

# Categories `scans_due` may name. `work` is live tracker state, not a scan to schedule.
_SCANS_DUE_CATEGORIES = frozenset({
    "security", "coverage", "refactor", "stub", "deadcode", "tests",
    "secrets", "inventory", "config", "branch_protection",
})
# States that mean someone should run or finish a scan (GRPH-1126 / PRD-P58 First-time due).
_SCANS_DUE_STATES = frozenset({
    "never_scanned", "stale", "tool_missing", "incomplete",
})
# Producer `result` values stored on CodeScan (GRPH-1125). `not_computable` is server-only.
PRODUCER_RESULTS = frozenset({
    "complete", "tool_missing", "not_applicable", "incomplete", "retired",
})
# A scanner that no longer applies at a path (GRPH-1846). The row stays in history; the cell
# ignores it, and a later row from the same scanner un-retires it.
RETIRED = "retired"
# `scan_status(path=...)` returns the newest rows only (GRPH-2170): history grows with every
# scan, and a caller polling one path must not pay for all of it.
SCAN_STATUS_DEFAULT_LIMIT = 50
SCAN_STATUS_MAX_LIMIT = 500
# Only `gban scan` retires, and only its own scanners (GRPH-1851). Keep in step with
# `SCANNERS` in cli/src/gban/scan.py. Another producer's row is never retired.
GBAN_SCAN_IDS = frozenset({
    "pip-audit", "bandit", "npm-audit", "vulture", "knip", "radon", "complexity",
})
_EMPTY_FINDINGS_REFUSAL = (
    "result is required when findings is empty — use 'complete' for a clean scan, or "
    "'tool_missing' / 'not_applicable' when the scanner did not run; nothing was stored"
)
_EMPTY_INCOMPLETE = (
    "result 'incomplete' requires findings; nothing was stored"
)


# Tag prefix on an item filed from the overlay (a finding's Defrag, a stale/never-run CTA).
# The tag is how the overlay knows the work was already filed — without it a reload offers
# the same button again and the second click files a duplicate (GRPH-1044).
FILED_TAG_PREFIX = "stack-filed:"


def filed_key(*parts: str) -> str:
    """Stable tag for one overlay offer: same finding (or same gap) → same key."""
    raw = "|".join((p or "").strip() for p in parts)
    return FILED_TAG_PREFIX + hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _norm_path(path: str) -> str:
    # removeprefix, not lstrip: lstrip("./") eats any leading '.' or '/' chars, so
    # '.github/workflows/ci.yml' becomes 'github/workflows/ci.yml'.
    p = (path or "").strip().removeprefix("./")
    if not p:
        raise ValueError("path is required")
    return p


def _norm_sev(raw: str) -> str:
    key = (raw or "medium").strip().lower()
    return _SEV_NORM.get(key, "med")


def _optional_str(raw: object) -> str:
    return str(raw or "").strip()


def _optional_count(raw: object) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError("count must be a non-negative integer")
    return raw


def _validate_finding_extra(i: int, raw: dict) -> None:
    dep = _optional_str(raw.get("dependency"))
    if dep and dep not in _DEPENDENCY_VALUES:
        raise ValueError(
            f"findings[{i}].dependency must be direct or transitive (got {dep!r})"
        )
    _optional_count(raw.get("count"))


def _finding_row(
    *,
    scan_id: str,
    project_id: str,
    path_n: str,
    raw: dict,
    default_sev: str,
) -> ScanFinding:
    summary = _optional_str(raw.get("summary"))
    dep = _optional_str(raw.get("dependency"))
    fixed = _optional_str(raw.get("fixed_version"))
    kind = _optional_str(raw.get("kind"))
    advisory = _optional_str(raw.get("advisory_id"))
    count = _optional_count(raw.get("count"))
    return ScanFinding(
        scan_id=scan_id,
        project_id=project_id,
        path=_optional_str(raw.get("path")) or path_n,
        severity=_norm_sev(str(raw.get("severity") or default_sev)),
        summary=summary,
        link_kind=_optional_str(raw.get("link_kind")),
        link_ref=_optional_str(raw.get("link_ref")),
        advisory_id=advisory,
        dependency=dep,
        fixed_version=fixed,
        kind=kind,
        count=count,
        sub_result=_optional_str(raw.get("sub_result")),
    )


def _finding_dict(f: ScanFinding) -> dict:
    out = {
        "severity": f.severity,
        "summary": f.summary,
        "path": f.path,
        "link_kind": f.link_kind or None,
        "link_ref": f.link_ref or None,
    }
    if f.advisory_id:
        out["advisory_id"] = f.advisory_id
    if f.dependency:
        out["dependency"] = f.dependency
    if f.fixed_version:
        out["fixed_version"] = f.fixed_version
    if f.kind:
        out["kind"] = f.kind
    if f.count is not None:
        out["count"] = f.count
    if f.sub_result:
        out["sub_result"] = f.sub_result
    return out


def _informational_rollup(finding: dict) -> bool:
    """Knip-style rollups (kind + count) are not offered as tracker items."""
    return bool(_optional_str(finding.get("kind"))) and finding.get("count") is not None


def _infer_category(scanner_id: str, category: str | None) -> str:
    if category:
        c = category.strip().lower()
        if c not in CATEGORIES:
            raise ValueError(f"category must be one of {list(CATEGORIES)}")
        return c
    sid = (scanner_id or "").strip().lower()
    for cat, scanners in _INFERRED_CATEGORY:
        if sid in scanners:
            return cat
    known = "; ".join(f"{cat}: {', '.join(sorted(ids))}" for cat, ids in _INFERRED_CATEGORY)
    raise ValueError(
        f"category is required for scanner_id {scanner_id!r} — it is not a known scanner, "
        f"so its category cannot be inferred. Pass category, one of {list(CATEGORIES)}. "
        f"Known scanners ({known})."
    )


def _under(prefix: str, path: str) -> bool:
    """Is `path` inside component prefix `prefix`? Every path is inside the repo root."""
    if topo_svc.is_root(prefix):
        return True
    pref = prefix.rstrip("/")
    p = path.removeprefix("./")
    return p == pref or p.startswith(pref + "/") or _match(pref + "/**", p) or _match(prefix, p)


def _covers_component_root(scan_path: str, prefix: str) -> bool:
    """True when a scan covers the whole component, not only a nested file.

    `clean_at_sha` for a component requires a clean result at the component root
    (path == prefix) or a parent of it. A clean nested path (one file under backend/)
    says nothing about the rest of the tree — that must not roll up as CLEAN.
    """
    pref = prefix.rstrip("/")
    sp = (scan_path or "").strip().removeprefix("./").rstrip("/")
    if not sp:
        # Repo-root scan covers every component.
        return True
    if sp == pref:
        return True
    # Parent of the component root (e.g. scan path "" already handled; "backend" vs "backend/app").
    return pref.startswith(sp + "/")


def _test_counts(raw: object) -> dict[str, int]:
    """Validate a tests scan's {passed, failed, skipped}. Every count is required.

    A missing `skipped` defaulted to 0 would fold skips into a clean run, and a missing
    `passed` cannot be told from zero executed — so nothing here has a default.
    """
    if not isinstance(raw, dict):
        raise ValueError(
            "a tests scan requires tests={passed, failed, skipped} — without counts an "
            "empty findings list cannot be told apart from a suite that ran nothing"
        )
    out: dict[str, int] = {}
    for k in _TEST_COUNTS:
        v = raw.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError(f"tests.{k} must be a non-negative integer (got {v!r})")
        out[k] = v
    return out


def _config_sub_results(
    raw: object, rows: list[dict], result: str | None,
) -> tuple[dict[str, str], str, int | None, dict[str, list[str]]]:
    """`(sub_results, outcome, files_read, disclosed)` for a `config` record (GRPH-3159, P152 S1).

    Each of settings / encryption / logging carries its own producer result. One the caller
    did not name is `complete` when it has a finding (it was read) and `not_read` otherwise —
    never clean. With no `sub_results` at all, `result='tool_missing'|'not_applicable'`
    applies to all three (no tool; no recognised file). The record's own result is derived
    from the three, and a `result` that disagrees with them is refused.
    `sub_results.files_read` (GRPH-3187) is how many files the run read: a non-negative
    integer, or absent when the record does not say. `sub_results.skipped_paths` and
    `.skipped_checks` (GRPH-3510) are lists of strings; `disclosed` holds the non-empty ones.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(
            f"sub_results must be an object naming {list(CONFIG_SUB_RESULTS)}; nothing was stored"
        )
    raw = dict(raw)
    files_read = raw.pop(FILES_READ, None)
    if files_read is not None and (
        isinstance(files_read, bool) or not isinstance(files_read, int) or files_read < 0
    ):
        raise ValueError(
            f"sub_results.{FILES_READ} must be a non-negative integer (got {files_read!r}); "
            "nothing was stored"
        )
    disclosed: dict[str, list[str]] = {}
    for key in DISCLOSED:
        v = raw.pop(key, None)
        if v is None:
            continue
        if not isinstance(v, list) or len(v) > _MAX_DISCLOSED or not all(
            isinstance(x, str) and x.strip() and len(x) <= _MAX_DISCLOSED_LEN for x in v
        ):
            raise ValueError(
                f"sub_results.{key} must be a list of at most {_MAX_DISCLOSED} non-empty "
                f"strings of at most {_MAX_DISCLOSED_LEN} characters; nothing was stored"
            )
        if v:
            disclosed[key] = v
    unknown = sorted(set(raw) - set(CONFIG_SUB_RESULTS))
    if unknown:
        raise ValueError(
            f"sub_results names {unknown}; a config record has only "
            f"{list(CONFIG_SUB_RESULTS)}; nothing was stored"
        )
    given = (result or "").strip()
    with_findings = {str(r.get("sub_result") or "").strip() for r in rows}
    subs: dict[str, str] = {}
    for name in CONFIG_SUB_RESULTS:
        v = raw.get(name)
        if v is None:
            if not raw and given in ("tool_missing", "not_applicable"):
                v = given
            elif name in with_findings:
                v = "complete"
            else:
                v = NOT_READ
        else:
            v = str(v).strip()
            if v not in _SUB_PRODUCER_RESULTS:
                raise ValueError(
                    f"sub_results.{name} must be one of {sorted(_SUB_PRODUCER_RESULTS)} "
                    f"(got {v!r}); nothing was stored"
                )
        if v in ("tool_missing", "not_applicable") and name in with_findings:
            raise ValueError(
                f"sub_results.{name} is {v!r} but findings name it; nothing was stored"
            )
        subs[name] = v
    vals = set(subs.values())
    if vals == {"not_applicable"}:
        derived = "not_applicable"
    elif vals == {"tool_missing"}:
        derived = "tool_missing"
    elif vals & {NOT_READ, "incomplete", "tool_missing"}:
        derived = "incomplete"
    else:
        derived = "complete"
    if given and given != derived:
        raise ValueError(
            f"result {given!r} disagrees with the config sub-results {subs}, which read "
            f"{derived!r} — a sub-result that was not read is never clean. Name each of "
            f"{list(CONFIG_SUB_RESULTS)} in sub_results; nothing was stored"
        )
    return subs, derived, files_read, disclosed


def record_scan(
    db: Session,
    *,
    project_id: str,
    scanner_id: str,
    path: str,
    scanned_sha: str,
    findings: list[dict] | None = None,
    scanner_version: str = "",
    category: str | None = None,
    note: str = "",
    reported_by: str = "",
    tests: dict | None = None,
    result: str | None = None,
    sub_results: dict | None = None,
    scan_state: dict | None = None,
    inventory: dict | None = None,
) -> dict:
    """Record a scanner's report for `path` at `scanned_sha`.

    Empty `findings` requires `result='complete'` — nothing else is stored. Other producer
    results (`tool_missing`, `not_applicable`, `incomplete`) name blocked or partial runs.
    Prior rows for the same (project, scanner_id, path) are kept: the newest is the
    cell, the older ones are its history (GRPH-1128).
    A tests-category scan also needs `tests` counts (see the module docstring).
    A `config` scan carries `sub_results` and each finding names its `sub_result`
    (see `_config_sub_results`).
    A complete `secrets` scan may carry `scan_state` (see `_secrets_scan_state`).
    A complete `inventory` scan at `.` carries its `inventory` and no findings: the findings
    (one per component with no licence) and the two totals are derived from it, and it
    replaces the project's kept inventory (see `scan_inventory`).
    """
    sid = (scanner_id or "").strip()
    if not sid:
        raise ValueError("scanner_id is required")
    path_n = _norm_path(path)
    sha = (scanned_sha or "").strip()
    if not sha:
        raise ValueError(
            "scanned_sha is required — a clean result without a revision cannot be told "
            "apart from a stale one when head moves"
        )
    cat = _infer_category(sid, category)
    rows = list(findings or [])
    inv_doc = _inventory_doc(cat, inventory, rows, result, path_n)
    if inv_doc is not None:
        rows = inventory_svc.findings(inv_doc)
        result = "complete"

    # Validate every finding before any write. Silently skipping a summary-less
    # (or non-dict) entry and then counting the scan clean turns a mis-keyed
    # adapter payload into a green cell — absence must never read as clean.
    for i, raw in enumerate(rows):
        if not isinstance(raw, dict):
            raise ValueError(
                f"findings[{i}] must be an object with a non-empty summary; "
                f"got {type(raw).__name__}"
            )
        summary = str(raw.get("summary") or "").strip()
        if not summary:
            raise ValueError(
                f"findings[{i}] requires a non-empty summary "
                f"(got keys {sorted(raw.keys())})"
            )
        _validate_finding_extra(i, raw)
        sub = str(raw.get("sub_result") or "").strip()
        if cat == CONFIG and sub not in CONFIG_SUB_RESULTS:
            raise ValueError(
                f"findings[{i}].sub_result must be one of {list(CONFIG_SUB_RESULTS)} on a "
                f"config record (got {sub!r}); nothing was stored"
            )
        if cat != CONFIG and sub:
            raise ValueError(
                f"findings[{i}].sub_result is only for the config category, not {cat}"
            )

    counts: dict[str, int] | None = None
    default_sev = "medium"
    if cat == "tests":
        counts = _test_counts(tests)
        if len(rows) < counts["failed"]:
            # A dropped failure would leave fewer findings than failures — at the limit,
            # failed=3 with no findings stores as a clean run.
            raise ValueError(
                f"tests.failed is {counts['failed']} but only {len(rows)} finding(s) were "
                "given — every failing test must be a finding (summary = test id, path = file)"
            )
        if counts["passed"] + counts["failed"] == 0:
            # Green with nothing in it is the absence-reads-as-clean defect: record the
            # empty run as a finding so the cell cannot render clean.
            rows.append({
                "severity": "high",
                "summary": (
                    f"0 tests executed ({counts['skipped']} skipped) — an empty run is not a pass"
                ),
                "path": path_n,
            })
        tally = (
            f"{counts['passed']} passed · {counts['failed']} failed · "
            f"{counts['skipped']} skipped"
        )
        note = f"{tally}. {note.strip()}" if (note or "").strip() else tally
        default_sev = "high"
    elif tests is not None:
        raise ValueError(f"tests counts are only for the tests category, not {cat}")

    subs: dict[str, str] | None = None
    files_read: int | None = None
    disclosed: dict[str, list[str]] = {}
    if cat == CONFIG:
        subs, outcome, files_read, disclosed = _config_sub_results(sub_results, rows, result)
    elif sub_results is not None:
        raise ValueError(f"sub_results are only for the config category, not {cat}")
    else:
        outcome = (result or "").strip()
    if subs is not None:
        pass  # derived from the three sub-results above, already checked against rows
    elif not rows:
        if not outcome:
            raise ValueError(_EMPTY_FINDINGS_REFUSAL)
        if outcome == "incomplete":
            raise ValueError(_EMPTY_INCOMPLETE)
        if outcome not in PRODUCER_RESULTS:
            raise ValueError(
                f"result must be one of {sorted(PRODUCER_RESULTS)} (got {outcome!r}); "
                "nothing was stored"
            )
    elif not outcome:
        outcome = "complete"
    elif outcome not in PRODUCER_RESULTS:
        raise ValueError(
            f"result must be one of {sorted(PRODUCER_RESULTS)} (got {outcome!r})"
        )
    elif outcome in ("tool_missing", "not_applicable", RETIRED) and rows:
        raise ValueError(
            f"result '{outcome}' cannot be stored with findings; nothing was stored"
        )

    state_json = _secrets_scan_state(scan_state, cat, outcome, sha)

    if outcome == RETIRED and sid not in GBAN_SCAN_IDS:
        raise ValueError(
            f"scanner {sid!r} is not one of gban scan's scanners; only gban scan's own "
            "scanners can be retired; nothing was stored"
        )

    scan = CodeScan(
        id="cs_" + uuid.uuid4().hex[:12],
        project_id=project_id,
        category=cat,
        scanner_id=sid,
        scanner_version=(scanner_version or "").strip(),
        path=path_n,
        scanned_sha=sha,
        scanned_at=_utcnow(),
        reported_by=(reported_by or "").strip(),
        note=(note or "").strip(),
        result=outcome,
        sub_results=json.dumps(
            {**subs, **({FILES_READ: files_read} if files_read is not None else {}), **disclosed},
            sort_keys=True,
        ) if subs is not None else "",
        scan_state=state_json,
        inventory_components=inv_doc["totals"]["components"] if inv_doc else None,
        inventory_no_licence=inv_doc["totals"]["no_licence"] if inv_doc else None,
    )
    db.add(scan)
    if inv_doc is not None:
        inventory_svc.keep(db, project_id, scan, inv_doc)
    stored = 0
    for raw in rows:
        db.add(_finding_row(
            scan_id=scan.id,
            project_id=project_id,
            path_n=path_n,
            raw=raw,
            default_sev=default_sev,
        ))
        stored += 1
    db.commit()
    db.refresh(scan)
    return {
        "scan_id": scan.id,
        "scanner_id": scan.scanner_id,
        "scanner_version": scan.scanner_version,
        "category": scan.category,
        "path": scan.path,
        "scanned_sha": scan.scanned_sha,
        "findings_recorded": stored,
        "clean": stored == 0 and outcome == "complete",
        "result": outcome,
        "tests": counts,
        "reported_by": scan.reported_by,
        "scanned_at": scan.scanned_at.isoformat(),
        **({"inventory": inv_doc["totals"]} if inv_doc is not None else {}),
        **({"sub_results": _sub_states(scan, [
            {"severity": _norm_sev(str(r.get("severity") or default_sev)),
             "sub_result": str(r.get("sub_result") or "").strip()} for r in rows
        ], sha), FILES_READ: files_read, **disclosed} if subs is not None else {}),
    }


def _inventory_doc(cat: str, inventory, rows: list, result: str | None,
                   path_n: str) -> dict | None:
    """The checked inventory a complete `inventory` record brings, or None for any other.

    A complete inventory record must bring its inventory, at `.`, and no findings of its
    own; a record that did not complete brings none and leaves the kept one in place."""
    if cat != inventory_svc.CATEGORY:
        if inventory is not None:
            raise ValueError(f"inventory is only for the inventory category, not {cat}")
        return None
    outcome = (result or "").strip() or ("complete" if inventory is not None else "")
    if outcome != "complete":
        if inventory is not None:
            raise ValueError(
                f"inventory is only for a complete run, not {outcome!r}: an unfinished run "
                "leaves the kept inventory in place; nothing was stored"
            )
        return None
    if inventory is None:
        raise ValueError(
            "a complete inventory record carries its inventory (the components it read); "
            "nothing was stored"
        )
    if path_n != inventory_svc.PATH:
        raise ValueError(
            f"an inventory record is for the repository ({inventory_svc.PATH!r}), not "
            f"{path_n!r}; nothing was stored"
        )
    if rows:
        raise ValueError(
            "a complete inventory record takes no findings: they are derived from its "
            "inventory; nothing was stored"
        )
    return inventory_svc.normalize(inventory)


def _secrets_scan_state(state, cat: str, outcome: str, sha: str) -> str:
    """The stored JSON for a `secrets` record's `scan_state`, or "" when none was given.

    Only a complete `secrets` run read what the state says it read, so only it may carry one;
    `last_commit` must be the commit this record scanned. A refused state stores nothing.
    """
    if state is None:
        return ""
    if cat != SECRETS:
        raise ValueError(f"scan_state is only for the secrets category, not {cat}; nothing was stored")
    if outcome != "complete":
        raise ValueError(
            f"scan_state is only for a complete secrets run, not {outcome!r}: an unfinished "
            "run did not read what it would claim; nothing was stored"
        )
    if not isinstance(state, dict) or set(state) != set(SCAN_STATE_KEYS):
        raise ValueError(
            f"scan_state must be an object naming exactly {list(SCAN_STATE_KEYS)}; nothing was stored"
        )
    clean = {k: str(state[k] or "").strip() for k in SCAN_STATE_KEYS}
    missing = [k for k in SCAN_STATE_KEYS if not clean[k]]
    if missing:
        raise ValueError(f"scan_state.{missing[0]} is empty; nothing was stored")
    if clean["last_commit"] != sha:
        raise ValueError(
            "scan_state.last_commit must be the scanned_sha: the last commit fully scanned is "
            "the one this run read; nothing was stored"
        )
    return json.dumps(clean, sort_keys=True)


def _stored_scan_state(scan: CodeScan) -> dict | None:
    """A row's scan state, or None when it has none or it cannot be read (= a full run)."""
    try:
        raw = json.loads(getattr(scan, "scan_state", "") or "null")
    except ValueError:
        return None
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) and raw.get(k)
                                            for k in SCAN_STATE_KEYS):
        return None
    return {k: raw[k] for k in SCAN_STATE_KEYS}


def _findings_by_scan(db: Session, scan_ids) -> dict[str, list[dict]]:
    """Findings for many scans in ONE query (GRPH-2170), keyed by scan id. A scan with no
    findings has no key — read with `.get(id, [])`."""
    ids = list(dict.fromkeys(i for i in scan_ids if i))
    out: dict[str, list[dict]] = {}
    if not ids:
        return out
    rows = db.scalars(
        select(ScanFinding).where(ScanFinding.scan_id.in_(ids))
        .order_by(ScanFinding.scan_id, ScanFinding.id.asc())
    ).all()
    for f in rows:
        out.setdefault(f.scan_id, []).append(_finding_dict(f))
    return out


def _stored_result(scan: CodeScan) -> str:
    r = (getattr(scan, "result", None) or "").strip()
    return r if r in PRODUCER_RESULTS else "complete"


def _stale_note(scan: CodeScan, head: str, prefix: str = "") -> str:
    if not head or scan.scanned_sha == head:
        return ""
    return (
        f"Recorded at {scan.scanned_sha[:12]}; head is {head[:12]}, so that "
        "result does not cover what is running."
    )


def _same_finding(a: dict, b: dict) -> bool:
    """Is `b` the same finding as `a`? The advisory id when BOTH carry one, else the exact
    summary and the exact path. One-sided ids are not an advisory match, and the missing id
    is never treated as a wildcard. No fuzzy match: a reworded summary is another finding."""
    aa = str(a.get("advisory_id") or "").strip()
    ba = str(b.get("advisory_id") or "").strip()
    if aa and ba:
        return aa == ba
    return a.get("summary") == b.get("summary") and a.get("path") == b.get("path")


def finding_diff(earlier: list[dict], later: list[dict]) -> dict:
    """What cleared between two rows of one scanner+path, and what is new.

    One-to-one: two identical findings on the earlier row and one on the later leaves one
    cleared, not zero."""
    remaining = list(earlier)
    new: list[dict] = []
    for f in later:
        idx = next((i for i, e in enumerate(remaining) if _same_finding(e, f)), None)
        if idx is None:
            new.append(f)
        else:
            remaining.pop(idx)
    return {"cleared": remaining, "new": new}


def _newest_per_scanner_path(scans: list[CodeScan]) -> list[CodeScan]:
    """The newest row per (scanner_id, path) — the cell. `scans` must be newest first.

    A scanner whose newest row is `retired` no longer applies there (GRPH-1846): it makes up
    no part of the cell, and retirement alone never reads clean — a cell left with no rows is
    `never_scanned`. A later row from the same scanner is newest, so it un-retires it.
    """
    seen: set[tuple[str, str]] = set()
    out: list[CodeScan] = []
    for s in scans:
        # A retired row for a scanner gban scan does not run is ignored (GRPH-1851): the
        # newest earlier row for that scanner and path is current again.
        if _stored_result(s) == RETIRED and s.scanner_id not in GBAN_SCAN_IDS:
            continue
        k = (s.scanner_id, s.path)
        if k not in seen:
            seen.add(k)
            if _stored_result(s) != RETIRED:
                out.append(s)
    return out


def _stored_sub_results(scan: CodeScan) -> dict[str, str]:
    """A config row's sub-results; one that is missing or unreadable is `not_read`."""
    try:
        raw = json.loads(getattr(scan, "sub_results", "") or "{}")
    except (TypeError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    out = {}
    for name in CONFIG_SUB_RESULTS:
        v = raw.get(name)
        out[name] = v if v in _SUB_PRODUCER_RESULTS else NOT_READ
    return out


def _stored_files_read(scan: CodeScan) -> int | None:
    """How many files a config row read, or None when it did not say (GRPH-3187)."""
    try:
        raw = json.loads(getattr(scan, "sub_results", "") or "{}")
    except (TypeError, ValueError):
        return None
    v = raw.get(FILES_READ) if isinstance(raw, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _stored_disclosed(scan: CodeScan) -> dict[str, list[str]]:
    """The skipped paths and turned-off checks a config row names; absent ones are left out."""
    try:
        raw = json.loads(getattr(scan, "sub_results", "") or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: raw[k] for k in DISCLOSED if isinstance(raw.get(k), list) and raw[k]}


def _sub_states(scan: CodeScan, findings: list[dict], head_sha: str) -> dict[str, dict]:
    """Each config sub-result's own state and counts by severity (GRPH-3159).

    Same states as a cell; `not_read` for one the record did not read. A clean `settings`
    never stands in for `encryption` or `logging`.
    """
    head = (head_sha or "").strip()
    stale = bool(head and scan.scanned_sha != head)
    out: dict[str, dict] = {}
    for name, result in _stored_sub_results(scan).items():
        mine = [f for f in findings if f.get("sub_result") == name]
        counts = {sev: 0 for sev in _SEV_ORDER}
        for f in mine:
            sev = _norm_sev(str(f.get("severity") or ""))
            counts[sev] += 1
        if result == NOT_READ:
            state = NOT_READ
        elif stale or (result == "complete" and not mine and not head):
            state = "stale"
        elif result != "complete":
            state = result
        else:
            state = "has_findings" if mine else "clean_at_sha"
        out[name] = {"state": state, "result": result, "findings": len(mine), "counts": counts}
    return out


# Worst first: how several config rows in one cell roll into one sub-result state.
_SUB_STATE_ORDER = (
    NOT_READ, "incomplete", "tool_missing", "stale", "has_findings", "not_applicable",
    "clean_at_sha",
)


def _merge_sub_states(per_row: list[dict[str, dict]]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for name in CONFIG_SUB_RESULTS:
        cells = [r[name] for r in per_row if name in r]
        if not cells:
            continue
        worst = min(cells, key=lambda c: _SUB_STATE_ORDER.index(c["state"]))
        counts = {sev: sum(c["counts"][sev] for c in cells) for sev in _SEV_ORDER}
        out[name] = {
            "state": worst["state"], "result": worst["result"],
            "findings": sum(c["findings"] for c in cells), "counts": counts,
        }
    return out


def _state_for_scan(scan: CodeScan | None, findings: list[dict], head_sha: str) -> dict:
    """Overlay cell state. Never defaults to clean. A config row also names its sub-results;
    a secrets row names its scan state (None when it has none)."""
    out = _scan_state(scan, findings, head_sha)
    if scan is not None and scan.category == CONFIG:
        out["sub_results"] = _sub_states(scan, findings, head_sha)
        out[FILES_READ] = _stored_files_read(scan)
        out.update(_stored_disclosed(scan))
    if scan is not None and scan.category == SECRETS:
        out["scan_state"] = _stored_scan_state(scan)
    if scan is not None and scan.category == inventory_svc.CATEGORY:
        # The record's own two totals (None when it did not complete). Whether its document
        # is still kept is `scan_status`'s to say (GRPH-3186).
        out["inventory"] = inventory_svc.record_totals(scan)
    return out


def _scan_state(scan: CodeScan | None, findings: list[dict], head_sha: str) -> dict:
    if scan is None:
        return {
            "state": "never_scanned",
            "scanner": None,
            "scanner_version": None,
            "scanned_sha": None,
            "scanned_at": None,
            "findings": [],
            "note": "Nothing has scanned this path. Until something does, its state is unknown.",
            "result": None,
        }
    label = scan.scanner_id + (f" {scan.scanner_version}" if scan.scanner_version else "")
    outcome = _stored_result(scan)
    base = {
        "scanner": label,
        "scanner_version": scan.scanner_version or None,
        "scanned_sha": scan.scanned_sha,
        "scanned_at": scan.scanned_at.isoformat() if scan.scanned_at else None,
        "reported_by": scan.reported_by or None,
        "findings": findings,
        "note": scan.note or None,
        "result": outcome,
    }
    head = (head_sha or "").strip()
    stale = bool(head and scan.scanned_sha != head)

    if outcome == RETIRED:
        # Absence of a scanner, never a clean result, at any head (GRPH-1851).
        return {**base, "state": "not_applicable"}

    if outcome == "not_applicable":
        if stale:
            return {**base, "state": "stale", "note": _stale_note(scan, head) or base["note"]}
        return {**base, "state": "not_applicable"}

    if outcome == "tool_missing":
        if stale:
            return {**base, "state": "stale", "note": _stale_note(scan, head)}
        return {**base, "state": "tool_missing"}

    if outcome == "incomplete":
        note = base["note"]
        if stale:
            extra = _stale_note(scan, head)
            note = f"{note} {extra}".strip() if note else extra
            return {**base, "state": "stale", "note": note}
        return {**base, "state": "incomplete"}

    if findings:
        note = base["note"]
        if stale:
            extra = _stale_note(scan, head)
            note = f"{note} {extra}".strip() if note else extra
        return {**base, "state": "has_findings", "note": note}
    if not head:
        return {
            **base,
            "state": "stale",
            "note": (base["note"] or "") + (
                " Head revision unknown — a clean result cannot be confirmed at head."
            ).strip(),
        }
    if stale:
        return {
            **base,
            "state": "stale",
            "note": (
                f"0 findings at {scan.scanned_sha[:12]}. Head is {head[:12]}, so that "
                "result does not cover what is running."
            ),
        }
    return {**base, "state": "clean_at_sha"}


def _current_scans(
    db: Session, project_id: str, *, path: str | None = None, scanner_id: str | None = None,
) -> list[CodeScan]:
    """The newest row per (scanner_id, path), read in ONE query whatever the history length
    (GRPH-2170) — the same cell `_newest_per_scanner_path` picks from a full history.

    A `retired` row of a scanner `gban scan` does not run is skipped before ranking, so the
    newest earlier row of that scanner is current again (GRPH-1851). A `retired` row of a gban
    scanner still ranks newest and is then dropped, leaving the cell unscanned (GRPH-1846).
    Newest first."""
    q = select(
        CodeScan.id.label("id"),
        func.row_number().over(
            partition_by=(CodeScan.scanner_id, CodeScan.path),
            order_by=(CodeScan.scanned_at.desc(), CodeScan.id.desc()),
        ).label("rn"),
    ).where(
        CodeScan.project_id == project_id,
        or_(
            CodeScan.result.is_(None),
            CodeScan.result != RETIRED,
            CodeScan.scanner_id.in_(sorted(GBAN_SCAN_IDS)),
        ),
    )
    if path is not None:
        q = q.where(CodeScan.path == path)
    if scanner_id:
        q = q.where(CodeScan.scanner_id == scanner_id)
    ranked = q.subquery()
    rows = db.scalars(
        select(CodeScan).join(ranked, ranked.c.id == CodeScan.id)
        .where(ranked.c.rn == 1)
        .order_by(CodeScan.scanned_at.desc(), CodeScan.id.desc())
    ).all()
    return _newest_per_scanner_path(list(rows))


def _scans_for_exact_path(
    db: Session, project_id: str, path: str, *, current: list[CodeScan] | None = None,
) -> list[CodeScan]:
    """The newest row per scanner recorded at exactly this path (security lockfile cells).

    Older rows are history, not the cell (GRPH-1128) — the same rule as `_scans_for_prefix`.
    `current` is the project's already-read current rows; without it they are read here.
    """
    path_n = path.strip().removeprefix("./")
    if current is None:
        return _current_scans(db, project_id, path=path_n)
    return [s for s in current if s.path == path_n]


def _scans_for_prefix(
    db: Session, project_id: str, prefix: str, *, current: list[CodeScan] | None = None,
) -> list[CodeScan]:
    """The newest row per (scanner_id, path) whose path is under or equal to the prefix.

    Older rows of the same scanner+path are history, not the cell (GRPH-1128). Do not
    collapse further to the latest per scanner: a clean nested-path scan must not hide
    findings recorded on a parent. `current` is the project's already-read current rows.
    """
    all_scans = current if current is not None else _current_scans(db, project_id)
    pref = prefix.rstrip("/")
    out: list[CodeScan] = []
    for s in all_scans:
        if not (s.path == pref or s.path == prefix or s.path.startswith(pref + "/")
                or pref.startswith(s.path.rstrip("/") + "/") or s.path.rstrip("/") == pref):
            # Also accept a scan whose path is exactly the component root with/without slash.
            sp = s.path.rstrip("/")
            if sp != pref and not _under(prefix, s.path) and not _under(s.path, pref):
                continue
        out.append(s)
    return out


def _coverage_not_computable() -> dict:
    return {
        "state": "not_computable",
        "scanner": "code-graph health",
        "scanner_version": None,
        "scanned_sha": None,
        "scanned_at": None,
        "findings": [],
        "note": (
            "This project has no code-graph nodes — coverage is not computable per component."
        ),
        "result": None,
    }


def _coverage_category(
    db: Session, project_id: str, prefix: str, head_sha: str, *,
    nodes: list | None = None, claims: dict | None = None,
) -> dict:
    """Built-in: code-graph health rolled to this component path.

    `nodes` (`code_graph.node_facts`) and `claims` (`_graph_claims`) are the project's, the
    same for every component; without them they are read here."""
    if nodes is None:
        nodes = code_svc.node_facts(db, project_id)
    if claims is None:
        claims = _graph_claims(nodes, _open(_overlay_items(db, project_id)))
    findings: list[dict] = []
    if not nodes:
        return {
            "state": "never_scanned",
            "scanner": "code-graph health",
            "scanner_version": None,
            "scanned_sha": None,
            "scanned_at": None,
            "findings": [],
            "note": "No describe_code pass has run — coverage cannot be judged.",
        }
    for row in claims["stale_but_claimed"]:
        paths = [p for p in (row.get("paths") or []) if _under(prefix, p)]
        if paths or _under(prefix, row.get("area") or ""):
            findings.append({
                "severity": "med",
                "summary": (
                    f"{row.get('item')}: open work still claims stale paths "
                    f"{', '.join(paths or [row.get('area') or ''])}"
                ),
                "path": (paths[0] if paths else row.get("area")) or prefix,
                "link_kind": "item",
                "link_ref": row.get("item"),
            })
    for row in claims["unresolvable"]:
        area = row.get("area") or ""
        if _under(prefix, area) or any(_under(prefix, a) for a in [area]):
            findings.append({
                "severity": "low",
                "summary": (
                    f"Touchpoint {area!r} resolves to no described node "
                    f"(items: {', '.join(row.get('items') or [])})"
                ),
                "path": area or prefix,
                "link_kind": "item",
                "link_ref": (row.get("items") or [None])[0],
            })
    # Freshness of described nodes under this prefix.
    nodes = [n for n in nodes if _under(prefix, n.path)]
    if not nodes:
        return {
            "state": "never_scanned",
            "scanner": "code-graph health",
            "scanner_version": None,
            "scanned_sha": None,
            "scanned_at": None,
            "findings": [],
            "note": f"No code-graph nodes under {prefix}.",
        }
    # Synthetic scan sha = the shared revision when every described node agrees.
    # Mixed revisions are partly stale — must not substitute head_sha (that reads
    # as clean_at_sha while a uniformly-old graph correctly reads stale).
    revs = [n.revision for n in nodes if n.revision]
    if revs and all(r == revs[0] for r in revs):
        synth_sha = revs[0]
    elif revs:
        synth_sha = next((r for r in revs if r != (head_sha or "")), revs[0])
    else:
        synth_sha = ""
    synth = CodeScan(
        id="derived",
        project_id=project_id,
        category="coverage",
        scanner_id="code-graph",
        scanner_version="",
        path=prefix,
        scanned_sha=synth_sha,
        scanned_at=_utcnow(),
        reported_by="derived",
        note="",
    )
    return _state_for_scan(synth, findings, head_sha)


def _touches_component(touchpoint: str, prefix: str) -> bool:
    """Does a free-text touchpoint area intersect this component prefix?

    Path-boundary aware: 'backendish/x' does not touch 'backend/', and a bare
    'w' does not touch 'web/' — bare startswith would over-report both.
    """
    tp = (touchpoint or "").strip().removeprefix("./")
    if not tp:
        return False
    if _under(prefix, tp):
        return True
    # Glob / directory touchpoints: backend/app/** covers backend/
    pref = prefix.rstrip("/")
    if _match(tp, pref) or _match(tp, prefix):
        return True
    tp_n = tp.rstrip("/")
    # Touchpoint is the component, or a parent directory that covers it.
    if tp_n == pref or pref.startswith(tp_n + "/"):
        return True
    return False


def _code_refs(db: Session, project_id: str) -> list:
    """The project's code refs, in the order of their unique key so a cell lists them the
    same way on every read and engine."""
    return list(db.execute(
        select(CodeRef.ref_type, CodeRef.ref_id, CodeRef.path, CodeRef.relation)
        .where(CodeRef.project_id == project_id)
        .order_by(CodeRef.ref_type, CodeRef.ref_id, CodeRef.path, CodeRef.relation)
    ).all())


def _work_category(prefix: str, refs: list, open_items: dict[str, OverlayItem]) -> dict:
    """Built-in: open CodeRefs + open items whose touchpoints hit this component."""
    findings: list[dict] = []
    seen: set[str] = set()
    for ref in refs:
        if not _under(prefix, ref.path):
            continue
        it = open_items.get(ref.ref_id) if ref.ref_type == "item" else None
        if ref.ref_type == "item" and ref.ref_id not in open_items:
            continue
        sev = "high" if ref.relation == "fixes" else "low"
        status = it.status if it else "open"
        findings.append({
            "severity": sev,
            "summary": (
                f"{'Defect' if ref.relation == 'fixes' else 'In flight'} "
                f"({ref.relation}): {ref.ref_id}"
                + (f" [{status}]" if it else "")
            ),
            "path": ref.path,
            "link_kind": "item" if ref.ref_type == "item" else "code",
            "link_ref": ref.ref_id,
        })
        seen.add(ref.ref_id)
    for it in open_items.values():
        if it.key in seen:
            continue
        hit = next((tp for tp in (it.touchpoints or []) if _touches_component(tp, prefix)), None)
        if not hit:
            continue
        findings.append({
            "severity": "low",
            "summary": f"In flight: {it.key} ({it.status}) touches {hit}",
            "path": hit,
            "link_kind": "item",
            "link_ref": it.key,
        })
    if not findings:
        return {
            "state": "clean_at_sha",
            "scanner": "tracker",
            "scanner_version": None,
            "scanned_sha": None,
            "scanned_at": None,
            "findings": [],
            "note": f"No open defects or in-flight items mapped to {prefix}.",
            "live": True,
        }
    return {
        "state": "has_findings",
        "scanner": "tracker",
        "scanner_version": None,
        "scanned_sha": None,
        "scanned_at": None,
        "findings": findings,
        "note": None,
        "live": True,
    }


@dataclass(frozen=True)
class OverlayItem:
    """What the overlay reads of an item (GRPH-3196): not its text, and evidence only where
    `recency` is set."""

    key: str
    status: str
    tags: list | None
    touchpoints: list | None
    updated_at: datetime | None
    evidence: list | None
    #: 1 = the most recently updated done item. None outside the newest `KNOWN_COMMIT_ITEMS`.
    recency: int | None


def _overlay_items(db: Session, project_id: str) -> list[OverlayItem]:
    """Every item of the project in tracker order, in one read.

    Evidence is most of an item's size, and only the newest done items' is used (the commits
    seen on the default branch), so the query leaves the rest out."""
    from app.services import stack as stack_svc

    rank = func.row_number().over(
        partition_by=Item.status, order_by=Item.updated_at.desc())
    recent = and_(Item.status == "done", rank <= stack_svc.KNOWN_COMMIT_ITEMS)
    rows = db.execute(
        select(
            Item.number, Item.status, Item.tags, Item.touchpoints, Item.updated_at,
            case((recent, Item.evidence)).label("evidence"),
            case((recent, rank)).label("recency"),
            Project.tag,
        ).join(Project, Project.id == Item.project_id)
        .where(Item.project_id == project_id)
        .order_by(Item.sort_order.asc(), Item.created_at.desc())
    ).all()
    return [
        OverlayItem(
            key=tagging.render(r.tag, "item", r.number), status=r.status, tags=r.tags,
            touchpoints=r.touchpoints, updated_at=r.updated_at, evidence=r.evidence,
            recency=r.recency,
        )
        for r in rows
    ]


def _open(items: list[OverlayItem]) -> list[OverlayItem]:
    return [it for it in items if it.status != "done"]


#: Rows of each kind of graph claim the coverage cells consider.
_CLAIM_ROWS = 80


def _graph_claims(nodes: list, open_items: list[OverlayItem]) -> dict:
    """The stale and unresolvable touchpoints of open work, over the whole project."""
    claims = code_svc.touchpoint_health(nodes, open_items)
    return {k: claims[k][:_CLAIM_ROWS] for k in ("stale_but_claimed", "unresolvable")}


def scan_status(
    db: Session,
    project_id: str,
    *,
    path: str | None = None,
    scanner_id: str | None = None,
    head_sha: str = "",
    limit: int = SCAN_STATUS_DEFAULT_LIMIT,
) -> dict:
    """Read scan state for one path or the whole project.

    When `path` is a component prefix (or omitted), returns the overlay-shaped payload.
    With `path`, the newest `limit` rows for it are returned newest first — older rows of a
    scanner are `current: false` history — and each row with an earlier one of the same
    scanner names what `cleared` and what is `new` against that earlier row (GRPH-1128).
    `more` says older rows exist past the page. The query count does not grow with history
    or with the page: rows, the earlier row each page-end scanner compares to, current rows
    and every finding are one query each (GRPH-2170).
    """
    head = (head_sha or "").strip()
    if path:
        if not head:
            from app.services import stack as stack_svc

            head = stack_svc.project_head_sha(db, project_id) or ""
        path_n = _norm_path(path)
        sid = (scanner_id or "").strip()
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = SCAN_STATUS_DEFAULT_LIMIT
        limit = max(1, min(limit, SCAN_STATUS_MAX_LIMIT))
        q = select(CodeScan).where(
            CodeScan.project_id == project_id,
            CodeScan.path == path_n,
        )
        if sid:
            q = q.where(CodeScan.scanner_id == sid)
        page = list(db.scalars(
            q.order_by(CodeScan.scanned_at.desc(), CodeScan.id.desc()).limit(limit + 1)
        ).all())
        more = len(page) > limit
        scans = page[:limit]
        # The earlier row each scanner's oldest row on the page compares to, when it fell
        # past the page: the newest off-page row of that scanner, in one ranked query.
        prev_of: dict[str, CodeScan | None] = {}
        for i, s in enumerate(scans):
            prev_of[s.id] = next(
                (o for o in scans[i + 1:] if o.scanner_id == s.scanner_id), None,
            )
        off_page: dict[str, CodeScan] = {}
        if more:
            need = sorted({s.scanner_id for s in scans if prev_of[s.id] is None})
            if need:
                ranked = select(
                    CodeScan.id.label("id"),
                    func.row_number().over(
                        partition_by=CodeScan.scanner_id,
                        order_by=(CodeScan.scanned_at.desc(), CodeScan.id.desc()),
                    ).label("rn"),
                ).where(
                    CodeScan.project_id == project_id,
                    CodeScan.path == path_n,
                    CodeScan.scanner_id.in_(need),
                    CodeScan.id.notin_([s.id for s in scans]),
                ).subquery()
                for o in db.scalars(
                    select(CodeScan).join(ranked, ranked.c.id == CodeScan.id)
                    .where(ranked.c.rn == 1)
                ).all():
                    off_page[o.scanner_id] = o
            for s in scans:
                if prev_of[s.id] is None and s.scanner_id in off_page:
                    prev_of[s.id] = off_page.pop(s.scanner_id)
        found = _findings_by_scan(
            db, [s.id for s in scans] + [p.id for p in prev_of.values() if p is not None],
        )
        # Current is decided over the whole history, not the page: a skipped retired row
        # can make an off-page row current (GRPH-1851).
        current = (
            {s.id for s in _current_scans(db, project_id, path=path_n, scanner_id=sid or None)}
            if scans else set()
        )
        kept = (inventory_svc.kept_scan_id(db, project_id)
                if any(s.category == inventory_svc.CATEGORY for s in scans) else None)
        out = []
        for s in scans:
            prev = prev_of[s.id]
            history = None
            if prev is not None:
                history = {"compared_to": prev.id, "compared_sha": prev.scanned_sha}
                history |= finding_diff(found.get(prev.id, []), found.get(s.id, []))
            out.append(_state_for_scan(s, found.get(s.id, []), head) | {
                "path": s.path,
                "category": s.category,
                "scanner_id": s.scanner_id,
                "scan_id": s.id,
                "current": s.id in current,
                "history": history,
                **({"inventory": inventory_svc.record_view(s, kept, project_id)}
                   if s.category == inventory_svc.CATEGORY else {}),
            })
        if scanner_id and not out:
            return {
                "project_id": project_id,
                "path": path_n,
                "head_sha": head or None,
                "scans": [_state_for_scan(None, [], head) | {
                    "path": path_n, "category": None, "scanner_id": scanner_id,
                }],
            }
        return {
            "project_id": project_id,
            "path": path_n,
            "head_sha": head or None,
            "scans": out,
            "limit": limit,
            "more": more,
        }

    return component_health(db, project_id, head_sha=head)


def _scans_due_empty_reason(health: dict) -> str | None:
    """Why `due` is empty — not interchangeable with all-clean (GRPH-1126)."""
    mapping = health.get("mapping") or {}
    if mapping.get("state") == "unmapped":
        return "unmapped"
    components = health.get("components") or []
    if not components:
        return "unmapped"
    saw_not_computable_coverage = False
    saw_findings = False
    for comp in components:
        for cat_key, cat in (comp.get("categories") or {}).items():
            if cat_key not in _SCANS_DUE_CATEGORIES:
                continue
            st = cat.get("state") or "never_scanned"
            if st in _SCANS_DUE_STATES:
                return None
            if cat_key == "coverage" and st == "not_computable":
                saw_not_computable_coverage = True
            if st == "has_findings":
                saw_findings = True
    # Findings at head are not due, but they are not clean either: name them first.
    if saw_findings:
        return "has_findings"
    if saw_not_computable_coverage:
        return "coverage_not_computable"
    return "all_clean_or_not_applicable"


def scans_due(db: Session, project_id: str, *, head_sha: str = "") -> dict:
    """Which component × category pairs need a (re)scan.

    Names every real cell in ``never_scanned``, ``stale``, ``tool_missing``, or ``incomplete``
    for security, coverage, stub, dead code, refactor, tests, secrets, inventory, config, and
    branch protection — including first-time
    never_scanned on stub/deadcode/refactor/tests. ``not_applicable``, ``clean_at_sha``,
    ``has_findings``, and ``not_computable`` coverage are not due.
    """
    health = component_health(db, project_id, head_sha=head_sha)
    mapping = health.get("mapping") or {}
    if mapping.get("state") == "unmapped":
        return {
            "head_sha": health.get("head_sha"),
            "mapping": mapping,
            "due": [],
            "due_count": 0,
            "empty_reason": "unmapped",
        }
    due = []
    for comp in health["components"]:
        for cat_key, cat in (comp.get("categories") or {}).items():
            if cat_key not in _SCANS_DUE_CATEGORIES:
                continue
            st = cat.get("state") or "never_scanned"
            if st in _SCANS_DUE_STATES:
                due.append({
                    "component": comp["id"],
                    "path": comp["path"],
                    "category": cat_key,
                    "state": st,
                    "scanned_sha": cat.get("scanned_sha"),
                    "head_sha": health.get("head_sha"),
                })
    empty_reason = _scans_due_empty_reason(health) if not due else None
    return {
        "head_sha": health.get("head_sha"),
        "due": due,
        "due_count": len(due),
        "empty_reason": empty_reason,
    }


def _merge_category_scans(
    db: Session, scans: list[CodeScan], category: str, head_sha: str,
    *, prefix: str, found: dict[str, list[dict]] | None = None,
) -> dict:
    """One overlay cell for a category; a config cell also carries its sub-results."""
    mine = [s for s in scans if s.category == category]
    if found is None:
        found = _findings_by_scan(db, [s.id for s in mine])
    cell = _merge_rows(db, mine, category, head_sha, prefix=prefix, found=found)
    if category == CONFIG and mine:
        cell["sub_results"] = _merge_sub_states(
            [_sub_states(s, found.get(s.id, []), head_sha) for s in mine])
        said = [n for n in map(_stored_files_read, mine) if n is not None]
        cell[FILES_READ] = sum(said) if said else None
        rows = [_stored_disclosed(s) for s in mine]
        for key in DISCLOSED:
            # `cell` may be one row's own state, so the union replaces what it carried.
            merged = list(dict.fromkeys(x for r in rows for x in r.get(key, [])))
            if merged:
                cell[key] = merged
    return cell


def _merge_rows(
    db: Session, scans: list[CodeScan], category: str, head_sha: str,
    *, prefix: str, found: dict[str, list[dict]] | None = None,
) -> dict:
    """Roll several scanner rows in one category into one overlay cell.

    `clean_at_sha` only when at least one clean scan at head covers the component
    root (or a parent of it). Nested-only cleans are partial coverage → stale.
    """
    mine = [s for s in scans if s.category == category]
    if not mine:
        return _state_for_scan(None, [], head_sha)
    if found is None:
        found = _findings_by_scan(db, [s.id for s in mine])
    # Prefer the worst state: findings > stale > clean. Merge every live row under the prefix.
    findings: list[dict] = []
    labels: list[str] = []
    shas: set[str] = set()
    latest = max(mine, key=lambda s: s.scanned_at or datetime.min.replace(tzinfo=timezone.utc))
    any_stale = False
    any_blocked = False
    any_incomplete = False
    root_clean_at_head = False
    for s in mine:
        labels.append(s.scanner_id + (f" {s.scanner_version}" if s.scanner_version else ""))
        shas.add(s.scanned_sha)
        fs = found.get(s.id, [])
        findings.extend(fs)
        st = _state_for_scan(s, fs, head_sha)
        cell_st = st["state"]
        if cell_st == "stale":
            any_stale = True
        if cell_st == "tool_missing":
            any_blocked = True
        if cell_st == "incomplete":
            any_incomplete = True
        if (
            not fs
            and _stored_result(s) == "complete"
            and head_sha
            and s.scanned_sha == head_sha
            and _covers_component_root(s.path, prefix)
        ):
            root_clean_at_head = True
    label = " · ".join(dict.fromkeys(labels))
    if any_incomplete and not findings:
        return _state_for_scan(
            next(s for s in mine if _stored_result(s) == "incomplete"), [], head_sha,
        ) | {"scanner": label}
    if any_incomplete:
        return {
            "state": "incomplete",
            "scanner": label,
            "scanner_version": None,
            "scanned_sha": latest.scanned_sha,
            "scanned_at": latest.scanned_at.isoformat() if latest.scanned_at else None,
            "reported_by": latest.reported_by or None,
            "findings": findings,
            "note": latest.note or None,
            "result": "incomplete",
        }
    if any_blocked:
        blocked = next(
            s for s in mine if _state_for_scan(s, found.get(s.id, []), head_sha)["state"]
            in ("tool_missing", "stale") and _stored_result(s) == "tool_missing"
        )
        return _state_for_scan(blocked, [], head_sha) | {"scanner": label, "findings": findings}
    if findings:
        return {
            "state": "has_findings",
            "scanner": label,
            "scanner_version": None,
            "scanned_sha": latest.scanned_sha,
            "scanned_at": latest.scanned_at.isoformat() if latest.scanned_at else None,
            "reported_by": latest.reported_by or None,
            "findings": findings,
            "note": latest.note or None,
        }
    if any_stale or (head_sha and any(s.scanned_sha != head_sha for s in mine)):
        return _state_for_scan(latest, [], head_sha) | {"scanner": label}
    if (
        not findings
        and not any_blocked
        and not any_incomplete
        and all(_stored_result(s) == "not_applicable" for s in mine)
    ):
        return _state_for_scan(mine[0], [], head_sha) | {"scanner": label}
    if not root_clean_at_head:
        # Nested cleans at head without a root-covering scan: partial coverage ≠ CLEAN.
        note = (
            f"Scans under {prefix.rstrip('/')}/ do not cover the component root — "
            "partial coverage is not clean_at_sha."
        )
        return {
            "state": "stale",
            "scanner": label,
            "scanner_version": None,
            "scanned_sha": latest.scanned_sha,
            "scanned_at": latest.scanned_at.isoformat() if latest.scanned_at else None,
            "reported_by": latest.reported_by or None,
            "findings": [],
            "note": note,
        }
    return _state_for_scan(latest, [], head_sha) | {"scanner": label}


def _roll_component(
    categories: dict[str, dict], path: str, head_sha: str, *, keys: tuple[str, ...] = CATEGORIES,
) -> dict:
    """Per-box footer: FINDINGS / STALE / NOT SCANNED / CLEAN — never invent a score."""
    states = {k: (categories[k].get("state") or "never_scanned") for k in keys}
    findings = []
    for k in keys:
        if states[k] == "has_findings":
            findings.extend(categories[k].get("findings") or [])
    sev_counts: dict[str, int] = {}
    for f in findings:
        sev_counts[f.get("severity") or "med"] = sev_counts.get(f.get("severity") or "med", 0) + 1
    sev_badges = [
        {"severity": s, "count": sev_counts[s]}
        for s in _SEV_ORDER if sev_counts.get(s)
    ]
    stale_n = sum(1 for s in states.values() if s == "stale")
    nr_n = sum(
        1 for s in states.values()
        if s in ("never_scanned", "not_computable")
    )
    blocked_n = sum(1 for s in states.values() if s in ("tool_missing", "incomplete"))
    gaps = " · ".join(filter(None, [
        f"{stale_n} stale" if stale_n else "",
        f"{nr_n} not run" if nr_n else "",
        f"{blocked_n} blocked" if blocked_n else "",
    ]))
    if findings:
        worst = next(s for s in _SEV_ORDER if sev_counts.get(s))
        return {
            "label": "FINDINGS",
            "state": "has_findings",
            "worst_severity": worst,
            "severity_badges": sev_badges,
            "meta": gaps or (f"@{head_sha[:7]}" if head_sha else ""),
            "finding_count": len(findings),
        }
    if stale_n:
        return {
            "label": "STALE",
            "state": "stale",
            "worst_severity": None,
            "severity_badges": [],
            "meta": gaps,
            "finding_count": 0,
        }
    if nr_n:
        return {
            "label": "NOT SCANNED",
            "state": "never_scanned",
            "worst_severity": None,
            "severity_badges": [],
            "meta": f"{nr_n} of {len(keys)} never run",
            "finding_count": 0,
        }
    return {
        "label": "CLEAN",
        "state": "clean_at_sha",
        "worst_severity": None,
        "severity_badges": [],
        "meta": f"@{head_sha[:7]} = head" if head_sha else "@?",
        "finding_count": 0,
    }


def _filed_items(items: list[OverlayItem]) -> dict[str, str]:
    """filed-key tag → item key, for every item the overlay has already filed."""
    out: dict[str, str] = {}
    for it in items:
        for t in it.tags or []:
            if isinstance(t, str) and t.startswith(FILED_TAG_PREFIX):
                out.setdefault(t, it.key)
    return out


def _attach_offers(
    categories: dict[str, dict], component: str, prefix: str, filed: dict[str, str],
) -> None:
    """Give each finding and each stale/never-run cell the key its offer files under.

    A finding gets `filed_key` (+ `filed_item` once filed) so the UI can offer Defrag. A
    stale cell offers "re-run at head", a never-scanned one "add a scanner"; the stale
    key carries the scanned sha, so the next time the cell goes stale it is offered again.
    Open-work findings ARE tracker items already — filing an item about an item is noise,
    so they get no key.
    """
    for cat, cell in categories.items():
        if cat != "work":
            for f in cell.get("findings") or []:
                if _informational_rollup(f):
                    continue
                k = filed_key(component, cat, f.get("path") or "", f.get("summary") or "")
                f["filed_key"] = k
                f["filed_item"] = filed.get(k)
        st = cell.get("state")
        if cell.get("live") or st not in ("stale", "never_scanned", "tool_missing", "incomplete"):
            cell["cta"] = None
            continue
        kind = "rerun" if st in ("stale", "tool_missing", "incomplete") else "add_scanner"
        k = filed_key(component, cat, kind, cell.get("scanned_sha") or "")
        cell["cta"] = {"kind": kind, "path": prefix, "filed_key": k, "filed_item": filed.get(k)}


def component_health(db: Session, project_id: str, *, head_sha: str = "") -> dict:
    """Stack overlay payload: one entry per scan cell from the posted app topology.

    The code nodes and the items are read once here and passed down, so neither the queries
    nor the graph's share of the work grows with the components (GRPH-3196). No cell uses an
    edge, so none is read."""
    nodes = code_svc.node_facts(db, project_id)
    items = _overlay_items(db, project_id)
    head = (head_sha or "").strip()
    if not head:
        from app.services import stack as stack_svc

        head = stack_svc.project_head_sha(db, project_id, nodes=nodes) or ""
    filed = _filed_items(items)
    done = sorted((it for it in items if it.recency is not None), key=lambda it: it.recency)
    mapping, cells = topo_svc.scan_cells(db, project_id, nodes=nodes, done=done)
    open_items = _open(items)
    claims = _graph_claims(nodes, open_items) if cells else None
    refs = _code_refs(db, project_id) if cells else []
    open_by_key = {it.key: it for it in open_items}
    # Read once per call, not per cell, and only the current row per scanner+path — the
    # cost does not grow with history (GRPH-2170).
    current = _current_scans(db, project_id) if cells else []
    found = _findings_by_scan(db, [s.id for s in current])
    components = []
    for cell in cells:
        prefix = cell.path
        scans = (
            _scans_for_exact_path(db, project_id, prefix, current=current)
            if cell.exact_path
            else _scans_for_prefix(db, project_id, prefix, current=current)
        )
        cats: dict[str, dict] = {}
        security_scans = scans
        if "security" in cell.categories and not cell.exact_path:
            # Directory cell: security rows at this directory's exact path only.
            security_scans = _scans_for_exact_path(db, project_id, prefix, current=current) + (
                _scans_for_exact_path(db, project_id, prefix.rstrip("/"), current=current)
                if prefix.rstrip("/") != prefix else []
            )
        for cat in cell.categories:
            if cat == "security" and not cell.exact_path:
                cats[cat] = _merge_category_scans(
                    db, security_scans, cat, head, prefix=prefix, found=found)
            elif cat == "coverage":
                if cell.id == "_coverage:not_computable":
                    cats[cat] = _coverage_not_computable()
                else:
                    cats[cat] = _coverage_category(
                        db, project_id, prefix, head, nodes=nodes, claims=claims)
            elif cat == "work":
                cats[cat] = _work_category(prefix, refs, open_by_key)
            else:
                cats[cat] = _merge_category_scans(
                    db, scans, cat, head, prefix=prefix, found=found)
        _attach_offers(cats, cell.id, prefix, filed)
        keys = tuple(cell.categories)
        roll = _roll_component(cats, prefix, head, keys=keys)
        components.append({
            "id": cell.id,
            "path": prefix,
            "head_sha": head or None,
            "rollup": roll,
            "categories": {
                k: {**cats[k], "label": CATEGORY_LABELS[k]} for k in keys
            },
        })
    return {
        "project_id": project_id,
        "head_sha": head or None,
        "generated_at": _utcnow().isoformat(),
        "mapping": mapping,
        "components": components,
        # Explicit: no single health score is fabricated.
        "scored": False,
    }


def category_state(db: Session, project_id: str, category: str, head_sha: str) -> str | None:
    """One word for a scan category at `head_sha` (GRPH-3462): `clean`, `findings`, `stale`
    (never run, behind head, or did not complete), or None when nothing has scanned it.
    Reads stored rows only. A row behind the head is `stale` even when that run had
    findings: S5 / D5 never report a stale source as a pass or a failure. Stack overlay
    cells still keep those findings visible via `_scan_state`."""
    rows = [s for s in _current_scans(db, project_id) if s.category == category]
    if not rows:
        return None
    found = _findings_by_scan(db, [s.id for s in rows])
    head = (head_sha or "").strip()
    states = []
    for s in rows:
        if head and s.scanned_sha != head:
            states.append("stale")
        else:
            states.append(_scan_state(s, found.get(s.id, []), head_sha)["state"])
    if "has_findings" in states:
        return "findings"
    return "clean" if all(s == "clean_at_sha" for s in states) else "stale"
