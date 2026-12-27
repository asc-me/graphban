"""The `branch_protection` scanner (GRPH-3188, P152 S2): asked of the box, which holds the credential.

The tool is the forge's REST API, read by the box through the forge credential it already uses
for the repository (`backend/app/services/branch_protection.py` says what each answer
records). This machine holds no forge credential, so the run is one request to the box
(`POST /api/platform/stack/branch-protection`, routed by `codemap.mcp_caller`), and the box
writes the row at the repository cell (`.`) itself.

A box that does not serve the reader (an older box: 404 or 405) has no tool to run it, so this
records `tool_missing` through `record_scan` — never clean. Nothing here sees a token.
"""
from __future__ import annotations

from dataclasses import dataclass

SCANNER_ID = "branch_protection"
CATEGORY = "branch_protection"
PATH = "."
#: Routed by `codemap.mcp_caller` to POST /api/platform/stack/branch-protection.
TOOL = "scan_branch_protection"
NOT_SERVED = "this box does not serve the branch protection reader (upgrade the box)"


class NotServed(Exception):
    """The box answered 404/405 for the reader."""


@dataclass
class Result:
    status: str
    reason: str = ""
    findings: int = 0


def scan(call, sha: str, timeout: float) -> Result:
    """Ask the box to read and record. An older box gets a `tool_missing` row from here."""
    try:
        rec = call(TOOL, {"scanned_sha": sha}, timeout=timeout)
    except NotServed:
        call("record_scan", {"scanner_id": SCANNER_ID, "category": CATEGORY, "path": PATH,
                             "scanned_sha": sha, "result": "tool_missing", "findings": [],
                             "note": NOT_SERVED}, timeout=timeout)
        return Result("tool_missing", NOT_SERVED)
    status = str(rec.get("result") or "")
    return Result(status, str(rec.get("reason") or ""), int(rec.get("findings_recorded") or 0))
