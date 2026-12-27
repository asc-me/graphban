"""The `config` scanner (GRPH-3187, P152 S2): checkov over the infrastructure and container files.

The tool is checkov (https://github.com/bridgecrewio/checkov, v3 or later). The operator
installs it; nothing here bundles it. One record per run, at the repository cell (`.`), under
scanner id `checkov`, category `config`, with three sub-results: `settings`, `encryption` and
`logging`.

What a run reads: `checkov -d <checkout>` limited to the infrastructure and container
frameworks in `FRAMEWORKS`, once, with `node_modules` skipped (it describes the main
checkout's install, not the scanned commit). Which files those are is checkov's own detection.
checkov's `secrets` and package (SCA) frameworks are never run: secrets are the `secrets`
category's, and SCA needs a vendor account.

Builder's choices (recorded on the item):

- Sub-result: a check whose name or id reads as encryption (encrypt, TLS, SSL, HTTPS, KMS,
  CMK, cipher, certificate, in transit, at rest) is `encryption`; else one that reads as
  logging (log, logs, logging, audit, CloudTrail, trail) is `logging`; every other check is
  `settings`. A sub-result is `not_applicable` when no check of its kind ran on any file
  (nothing relevant declared); `settings` is `not_applicable` only when no file was read.
- Explicitly off versus not declared (encryption and logging only): a failed check whose
  evaluated keys appear in the resource's own lines was set by the file, and is a finding at
  checkov's severity. One whose evaluated keys appear nowhere in the resource was left out:
  a `low` finding worded "not declared" (a provider default may still cover it). When checkov
  names no evaluated key, or gives no lines, the finding stays at checkov's severity — the
  more severe reading, never the quieter one.
- Severity: checkov's own (`CRITICAL`..`INFO`). Open-source checkov without a vendor key
  gives none; such a finding is `medium`.
- Files read: the distinct files that any check (passed, failed or skipped) ran on. A file
  checkov reports a parsing error for was not read: all three sub-results are then
  `incomplete`, with the findings from the files that were read kept.

Absence is not clean: checkov not installed is `tool_missing`; a run that exited non-zero,
timed out or wrote a report that cannot be read is `incomplete`. Nothing from the resource's
lines is ever written into a record, a log line or an error: they are only searched, so a
secret in a configuration file never leaves the process. The tool's own console output is
never quoted.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SCANNER_ID = "checkov"
CATEGORY = "config"
PATH = "."
SUB_RESULTS = ("settings", "encryption", "logging")
#: checkov frameworks for infrastructure and container files. Never `secrets` or `sca_*`.
FRAMEWORKS = (
    "terraform", "cloudformation", "kubernetes", "helm", "kustomize", "dockerfile",
    "serverless", "arm", "bicep", "ansible",
)
SKIP_PATHS = ("node_modules",)
REPORT_NAME = "results_json.json"
NOT_DECLARED = "not declared"
DEFAULT_SEVERITY = "medium"
_SEVERITIES = {"critical": "critical", "high": "high", "medium": "medium", "low": "low",
               "info": "info"}
_ENCRYPTION = re.compile(
    r"encrypt|\btls\b|\bssl\b|https|\bkms\b|\bcmk\b|cipher|certificate|in[ -]transit|at[ -]rest",
    re.I)
_LOGGING = re.compile(r"\blog(s|ging|ged)?\b|audit|cloudtrail|\btrail\b", re.I)
_INDEX = re.compile(r"^(\[\d*\]|\[\?\]|\*|\d+)$")
_VERSION = re.compile(r"\bv?(\d+\.\d+\.\d+)\b")

Runner = Callable[[list[str], Path, int], "tuple[int, str, str]"]


class Unreadable(Exception):
    """checkov ran but what it wrote cannot be read. Never quotes the output."""


class _Failed(Exception):
    pass


@dataclass
class Result:
    status: str  # complete | incomplete | tool_missing | not_applicable
    findings: list[dict] = field(default_factory=list)
    sub_results: dict[str, str] = field(default_factory=dict)
    files_read: int | None = None
    note: str = ""
    version: str = ""


def installed() -> bool:
    return shutil.which(SCANNER_ID) is not None


def version(run: Runner, cwd: Path, timeout: int) -> str:
    rc, out, _err = run([SCANNER_ID, "--version"], cwd, timeout)
    m = _VERSION.search(out or "")
    if rc != 0 or not m:
        raise Unreadable("checkov --version printed no version")
    return m.group(1)


def sub_result_of(check: dict) -> str:
    """Which of settings / encryption / logging a check counts under."""
    text = f"{check.get('check_name') or ''} {check.get('check_id') or ''}"
    if _ENCRYPTION.search(text):
        return "encryption"
    if _LOGGING.search(text):
        return "logging"
    return "settings"


def _leaf(key: str) -> str:
    parts = [p.strip().strip("'\"") for p in str(key).split("/")]
    parts = [p for p in parts if p and not _INDEX.match(p)]
    return parts[-1] if parts else ""


def declared(check: dict) -> bool | None:
    """True when the resource's own lines name a key the check evaluated (the file set it),
    False when none of them appears (left out), None when checkov gave too little to tell."""
    keys = (check.get("check_result") or {}).get("evaluated_keys") if isinstance(
        check.get("check_result"), dict) else None
    block = check.get("code_block")
    if not isinstance(keys, list) or not isinstance(block, list) or not block:
        return None
    leaves = {_leaf(k) for k in keys if isinstance(k, str)} - {""}
    if not leaves:
        return None
    text = "\n".join(str(line[1]) if isinstance(line, (list, tuple)) and len(line) > 1
                     else str(line) for line in block)
    return any(re.search(rf"(?<![\w-]){re.escape(leaf)}(?![\w-])", text) for leaf in leaves)


def _severity(raw: object) -> str:
    return _SEVERITIES.get(str(raw or "").strip().lower(), DEFAULT_SEVERITY)


def _rel(path: str) -> str:
    return path.replace("\\", "/").lstrip("/").removeprefix("./") or path


def _under(path: str, root: Path | None) -> str:
    """A path checkov printed (parsing errors are absolute), relative to the checkout."""
    path = path.replace("\\", "/")
    if root is not None:
        for base in {str(root), str(root.resolve())}:
            base = base.replace("\\", "/").rstrip("/") + "/"
            if path.startswith(base):
                return path[len(base):]
    return _rel(path)


def _where(check: dict) -> str:
    path = _rel(check["file_path"])
    lines = check.get("file_line_range")
    line = lines[0] if isinstance(lines, list) and lines and isinstance(lines[0], int) else "?"
    return f"{path}:{line}"


def finding(check: dict) -> dict:
    """One record finding for a failed check. Carries no line of the file."""
    sub = sub_result_of(check)
    name = str(check.get("check_name") or "").strip() or check["check_id"]
    resource = str(check.get("resource") or "").strip()
    on = f" — {resource}" if resource else ""
    if sub != "settings" and declared(check) is False:
        return {"severity": "low", "path": _rel(check["file_path"]), "sub_result": sub,
                "summary": f"{check['check_id']} {NOT_DECLARED}: {name}{on} at {_where(check)}"}
    return {"severity": _severity(check.get("severity")), "path": _rel(check["file_path"]),
            "sub_result": sub, "summary": f"{check['check_id']} {name}{on} at {_where(check)}"}


def _checks(results: dict, key: str, i: int) -> list[dict]:
    rows = results.get(key)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise Unreadable(f"checkov report {i} has {key} that is not a list")
    for j, c in enumerate(rows):
        if not isinstance(c, dict) or not isinstance(c.get("check_id"), str) or not c["check_id"] \
                or not isinstance(c.get("file_path"), str) or not c["file_path"]:
            raise Unreadable(f"checkov report {i} {key} entry {j} names no check or file")
    return rows


@dataclass
class Parsed:
    failed: list[dict] = field(default_factory=list)
    ran: list[dict] = field(default_factory=list)  # passed, failed and skipped
    unparsed: list[str] = field(default_factory=list)
    resources: int = 0


def parse(data: object, root: Path | None = None) -> Parsed:
    """The checks in a checkov JSON report: one framework's object, a list of them, or the
    bare summary checkov writes when it found no file. Raises Unreadable for anything else."""
    reports = data if isinstance(data, list) else [data]
    out = Parsed()
    for i, rep in enumerate(reports):
        if not isinstance(rep, dict):
            raise Unreadable(f"checkov report {i} is not an object")
        if "results" not in rep:
            # The summary-only object: nothing found for any framework.
            if not all(isinstance(rep.get(k), int) for k in ("passed", "failed", "parsing_errors")):
                raise Unreadable(f"checkov report {i} has no results and no summary")
            if rep["passed"] or rep["failed"]:
                raise Unreadable(f"checkov report {i} counts checks but lists none")
            continue
        results = rep["results"]
        if not isinstance(results, dict):
            raise Unreadable(f"checkov report {i} results is not an object")
        failed = _checks(results, "failed_checks", i)
        out.failed += failed
        out.ran += _checks(results, "passed_checks", i) + failed + \
            _checks(results, "skipped_checks", i)
        errors = results.get("parsing_errors") or []
        if not isinstance(errors, list):
            raise Unreadable(f"checkov report {i} parsing_errors is not a list")
        out.unparsed += [_under(str(e), root) for e in errors]
        summary = rep.get("summary") if isinstance(rep.get("summary"), dict) else {}
        count = summary.get("resource_count")
        out.resources += count if isinstance(count, int) and not isinstance(count, bool) else 0
    return out


def _report(run: Runner, root: Path, timeout: int) -> object:
    with tempfile.TemporaryDirectory(prefix="gban-checkov-") as tmp:
        argv = [SCANNER_ID, "-d", str(root), "-o", "json", "--output-file-path", tmp,
                "--soft-fail", "--skip-download", "--framework", *FRAMEWORKS]
        for p in SKIP_PATHS:
            argv += ["--skip-path", p]
        rc, _stdout, _stderr = run(argv, root, timeout)
        if rc != 0:
            raise _Failed(f"checkov exited {rc}")
        try:
            return json.loads((Path(tmp) / REPORT_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Unreadable(f"checkov wrote no readable report ({type(exc).__name__})") from exc


def evaluate(parsed: Parsed) -> Result:
    """The record a parsed report makes (status complete or incomplete, or not_applicable)."""
    files = {_rel(c["file_path"]) for c in parsed.ran} - set(parsed.unparsed)
    findings = list({f["summary"]: f for f in map(finding, parsed.failed)}.values())
    if not files and not parsed.unparsed and not parsed.resources:
        return Result("not_applicable", sub_results={s: "not_applicable" for s in SUB_RESULTS},
                      files_read=0, note="no infrastructure or container file recognised; "
                                         "0 file(s) read")
    kinds = {sub_result_of(c) for c in parsed.ran}
    if parsed.unparsed:
        subs = {s: "incomplete" for s in SUB_RESULTS}
    else:
        subs = {s: ("complete" if s in kinds else "not_applicable") for s in SUB_RESULTS}
        subs["settings"] = "complete"  # files were read: no rule hit there is clean
    note = f"{len(files)} file(s) read"
    if parsed.unparsed:
        shown = ", ".join(sorted(set(parsed.unparsed))[:5])
        note += f"; {len(set(parsed.unparsed))} file(s) could not be read: {shown}"
    na = [s for s in SUB_RESULTS if subs[s] == "not_applicable"]
    if na:
        note += f"; nothing declared for {', '.join(na)}"
    status = "incomplete" if parsed.unparsed else "complete"
    return Result(status, findings, subs, len(files), note)


def scan(root: Path, run: Runner, timeout: int) -> Result:
    """Run checkov in the worktree `root`. Clean only when it exited 0 and its report parsed."""
    if not installed():
        return Result("tool_missing", note="checkov is not installed")
    try:
        ver = version(run, root, timeout)
        res = evaluate(parse(_report(run, root, timeout), root))
    except subprocess.TimeoutExpired:
        return _incomplete(f"checkov timed out after {timeout}s")
    except FileNotFoundError:
        return Result("tool_missing", note="checkov is not installed")
    except (Unreadable, _Failed) as exc:
        return _incomplete(str(exc))
    except OSError as exc:
        return _incomplete(f"checkov could not run ({type(exc).__name__})")
    res.version = ver
    return res


def _incomplete(note: str) -> Result:
    return Result("incomplete", sub_results={s: "incomplete" for s in SUB_RESULTS}, note=note)


def record(call, sha: str, result: Result, timeout: float) -> dict:
    args = {"scanner_id": SCANNER_ID, "path": PATH, "scanned_sha": sha, "category": CATEGORY,
            "result": result.status, "note": result.note}
    if result.version:
        args["scanner_version"] = result.version
    if result.status != "tool_missing":
        subs: dict = dict(result.sub_results)
        if result.files_read is not None:
            subs["files_read"] = result.files_read
        args["sub_results"] = subs
        args["findings"] = result.findings
    return call("record_scan", args, timeout=timeout)
