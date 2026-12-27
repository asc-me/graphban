"""The `secrets` scanner (GRPH-3185, P152 S2): gitleaks over the working tree and the history.

The tool is gitleaks (https://github.com/gitleaks/gitleaks, v8.19 or later for its `git` and
`dir` commands). The operator installs it; nothing here bundles it. One record per run, at the
repository cell (`.`), under scanner id `gitleaks`, category `secrets`.

What a run reads:

- The working tree at the scanned commit (`gitleaks dir`), every run.
- The history (`gitleaks git`). The first run reads every commit reachable from the scanned
  one. A later run reads only `<last>..<scanned>`: every commit reachable from the scanned
  commit and not from the last commit fully scanned, so commits a merge brings in are read.
  It is a full run again when the tool, its version or the hash of its rules changed, when
  the stored state is missing or cannot be read, or when the last commit is no longer an
  ancestor of the scanned one (history was rewritten).

The state lives on the box, on the complete record (`scan_state`: tool, version, rules hash,
last commit). An incremental run carries the history findings of the last complete record
forward, so its record still covers the whole history; tree findings are read afresh. A
secret both in the tree and in a commit counts once in each: the counts are occurrences.

Builder's choices (recorded on the item): gitleaks reports no severity, so every finding is
`high`. The rules hash covers `.gitleaks.toml` and `.gitleaksignore` at the scanned commit and
the file `GITLEAKS_CONFIG` names; gitleaks' built-in rules are covered by its version. Every
run passes `--redact`, so gitleaks never hands a secret's value to this process, and a note
never quotes the tool's own output: a record, a log line or an error names the rule, the
commit, the file and the line, never the value.

Absence is not clean: gitleaks not installed is `tool_missing`; a run that crashed, timed out
or printed a report that cannot be read is `incomplete` and stores no state.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from gban import codemap
from gban.client import TimedOut

SCANNER_ID = "gitleaks"
CATEGORY = "secrets"
PATH = "."
SEVERITY = "high"
RULE_FILES = (".gitleaks.toml", ".gitleaksignore")
HISTORY_PREFIX = "history: "
TREE_PREFIX = "working tree: "
_COMMON = ("--report-format", "json", "--redact", "--no-banner", "--exit-code", "0")
_VERSION = re.compile(r"\bv?(\d+\.\d+\.\d+)\b")

Runner = Callable[[list[str], Path, int], "tuple[int, str, str]"]


class Unreadable(Exception):
    """gitleaks ran but what it printed cannot be read. Never quotes the output."""


@dataclass
class Plan:
    """Which history a run reads: `full` (every ancestor), `since` (`<last>..<sha>`) or `none`."""
    mode: str
    reason: str
    last: str = ""


@dataclass
class Result:
    status: str  # complete | incomplete | tool_missing
    findings: list[dict] = field(default_factory=list)
    note: str = ""
    version: str = ""
    state: dict | None = None


def installed() -> bool:
    return shutil.which(SCANNER_ID) is not None


def rules_hash(root: Path, env: dict | None = None) -> str:
    """sha256 over the rule files at the scanned commit and the file GITLEAKS_CONFIG names.

    Raises Unreadable when GITLEAKS_CONFIG names a file that cannot be read: rules we cannot
    hash cannot be compared, and an incremental run on them would be a guess.
    """
    env = os.environ if env is None else env
    h = hashlib.sha256()
    for name in RULE_FILES:
        p = root / name
        h.update(name.encode() + b"\0")
        h.update(p.read_bytes() if p.is_file() else b"<absent>")
        h.update(b"\0")
    cfg = (env.get("GITLEAKS_CONFIG") or "").strip()
    h.update(b"GITLEAKS_CONFIG\0")
    if cfg:
        try:
            h.update(Path(cfg).read_bytes())
        except OSError as exc:
            raise Unreadable(f"GITLEAKS_CONFIG names a file that cannot be read ({exc.strerror})") from exc
    else:
        h.update(b"<unset>")
    return h.hexdigest()


def _is_ancestor(repo: Path, older: str, newer: str) -> bool:
    proc = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=str(repo),
                          capture_output=True, check=False)
    return proc.returncode == 0  # 1 = not an ancestor; anything else = unknown commit: not one


def _count(repo: Path, rev_range: str) -> int:
    out = codemap._git(repo, "rev-list", "--count", rev_range).decode().strip()
    return int(out or 0)


def plan(repo: Path, sha: str, prior: dict | None, now: dict) -> Plan:
    """Full unless the stored state matches the tool, version and rules, and its commit is an
    ancestor of `sha`."""
    if not prior:
        return Plan("full", "no scan state from a complete run")
    for key in ("tool", "version", "rules_hash"):
        if prior.get(key) != now[key]:
            return Plan("full", f"the {key.replace('_', ' ')} changed since the last complete run")
    last = prior.get("last_commit") or ""
    if last == sha:
        return Plan("none", "this commit was already fully scanned", last)
    if not last or not _is_ancestor(repo, last, sha):
        return Plan("full", f"{last[:12] or 'the last commit'} is not an ancestor of {sha[:12]} "
                            "(history was rewritten)")
    return Plan("since", f"commits since {last[:12]}", last)


def prior_complete(call, sha: str, timeout: float) -> tuple[dict | None, list[dict]]:
    """(scan state, findings) of the newest complete gitleaks record at `.`, or (None, [])."""
    status = call("scan_status", {"path": PATH, "scanner_id": SCANNER_ID, "head_sha": sha},
                  timeout=timeout)
    for row in status.get("scans") or []:
        if row.get("scanner_id") not in (None, SCANNER_ID) or row.get("result") != "complete":
            continue
        state = row.get("scan_state")
        if not isinstance(state, dict):
            return None, []
        return state, list(row.get("findings") or [])
    return None, []


def _report(run: Runner, argv: list[str], cwd: Path, timeout: int, what: str) -> list[dict]:
    """Run one gitleaks command that writes its JSON report to a temp file; its findings."""
    with tempfile.TemporaryDirectory(prefix="gban-gitleaks-") as tmp:
        out = Path(tmp) / "report.json"
        rc, _stdout, _stderr = run([*argv, "--report-path", str(out)], cwd, timeout)
        if rc != 0:
            # The tool's own output is never quoted: it could carry what it matched.
            raise _Failed(f"gitleaks {what} exited {rc}")
        try:
            data = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Unreadable(f"gitleaks {what} wrote no readable report ({type(exc).__name__})") from exc
    if not isinstance(data, list):
        raise Unreadable(f"gitleaks {what} report is not a list")
    rows = []
    for i, f in enumerate(data):
        if not isinstance(f, dict) or not isinstance(f.get("RuleID"), str) or not f["RuleID"] \
                or not isinstance(f.get("File"), str) or not f["File"]:
            raise Unreadable(f"gitleaks {what} report entry {i} names no rule or file")
        rows.append(f)
    return rows


class _Failed(Exception):
    pass


def _tree_finding(f: dict) -> dict:
    return {"severity": SEVERITY, "path": f["File"],
            "summary": f"{TREE_PREFIX}{f['RuleID']} at {f['File']}:{f.get('StartLine', '?')}"}


def _history_finding(f: dict) -> dict:
    commit = str(f.get("Commit") or "")[:12] or "?"
    return {"severity": SEVERITY, "path": f["File"],
            "summary": f"{HISTORY_PREFIX}{f['RuleID']} in {commit} {f['File']}:{f.get('StartLine', '?')}"}


def _carried(findings: list[dict]) -> list[dict]:
    """The history findings of the last complete record, as a record takes them."""
    out = []
    for f in findings:
        summary = str(f.get("summary") or "")
        if summary.startswith(HISTORY_PREFIX):
            out.append({"severity": f.get("severity") or SEVERITY, "summary": summary,
                        **({"path": f["path"]} if f.get("path") else {})})
    return out


def version(run: Runner, cwd: Path, timeout: int) -> str:
    rc, out, _err = run([SCANNER_ID, "version"], cwd, timeout)
    m = _VERSION.search(out or "")
    if rc != 0 or not m:
        raise Unreadable("gitleaks version printed no version")
    return m.group(1)


def scan(root: Path, sha: str, call, run: Runner, timeout: int, status_timeout: float,
         env: dict | None = None) -> tuple[Result, Plan | None]:
    """Run gitleaks in the worktree `root` at `sha`. Never clean unless both reads finished."""
    if not installed():
        return Result("tool_missing", note="gitleaks is not installed"), None
    try:
        ver = version(run, root, timeout)
        now = {"tool": SCANNER_ID, "version": ver, "rules_hash": rules_hash(root, env),
               "last_commit": sha}
        prior, prior_findings = prior_complete(call, sha, status_timeout)
        p = plan(root, sha, prior, now)
        tree = _report(run, [SCANNER_ID, "dir", *_COMMON, "."], root, timeout, "dir")
        history: list[dict] = []
        if p.mode != "none":
            opts = sha if p.mode == "full" else f"{p.last}..{sha}"
            history = _report(run, [SCANNER_ID, "git", f"--log-opts={opts}", *_COMMON, "."],
                              root, timeout, "git")
            read = _count(root, opts)
        else:
            read = 0
    except subprocess.TimeoutExpired:
        return Result("incomplete", note=f"gitleaks timed out after {timeout}s"), None
    except FileNotFoundError:
        return Result("tool_missing", note="gitleaks is not installed"), None
    except (Unreadable, _Failed) as exc:
        return Result("incomplete", note=str(exc)), None
    except (OSError, codemap.MapError, TimedOut) as exc:
        return Result("incomplete", note=f"gitleaks could not run ({type(exc).__name__})"), None
    findings = [_tree_finding(f) for f in tree]
    if p.mode != "full":
        findings += _carried(prior_findings)
    findings += [_history_finding(f) for f in history]
    findings = list({f["summary"]: f for f in findings}.values())  # one row per occurrence
    what = {"full": "full history", "since": p.reason, "none": "no new commits"}[p.mode]
    note = f"{what}: {read} commit(s) read; working tree read"
    if p.mode == "full":
        note += f" ({p.reason})"
    return Result("complete", findings, note, ver, now), p


def record(call, sha: str, result: Result, timeout: float) -> None:
    args = {"scanner_id": SCANNER_ID, "path": PATH, "scanned_sha": sha, "category": CATEGORY,
            "result": result.status, "note": result.note}
    if result.version:
        args["scanner_version"] = result.version
    if result.status == "complete":
        args["findings"] = result.findings
        args["scan_state"] = result.state
    elif result.status == "incomplete":
        # The server refuses an incomplete record with no findings: name the failure in one.
        args["findings"] = [{"summary": f"gitleaks did not finish: {result.note}", "severity": "info"}]
    call("record_scan", args, timeout=timeout)
