"""The `config` scanner (GRPH-3187, P152 S2): checkov over the infrastructure and container files.

The tool is checkov (https://github.com/bridgecrewio/checkov, v3 or later). The operator
installs it; nothing here bundles it. One record per run, at the repository cell (`.`), under
scanner id `checkov`, category `config`, with three sub-results: `settings`, `encryption` and
`logging`.

What a run reads: `checkov -d <checkout>` limited to the infrastructure and container
frameworks in `FRAMEWORKS`, once, with `node_modules` skipped (it describes the main
checkout's install, not the scanned commit) and, beyond that, only what the scanned commit's own
`.checkov.yaml` / `.checkov.yml` lists under `skip-path` (GRPH-3510). Nothing else is skipped by
default. Which files those are is checkov's own detection.

Only the scanned commit configures checkov: it is run with an empty home directory, so a
`.checkov.yaml` of whoever runs the scan changes nothing, and with none of checkov's settings
taken from the runner's environment. The scanner removes `CKV_*`, `CHECKOV_*`, `BC_*` and
`PRISMA_*` variables and the unprefixed settings in `_ENV_NAMES` (from checkov 3.4.20). It then
sets the two directory options explicitly so checkov reads hidden folders, including
`.terraform` and `.serverless`. A later checkov may add an unprefixed name that list does not hold.
The record names every path the repository skips and every check it turns off (`skip-check`,
`check`, `skip-framework` and inline `checkov:skip` comments), and only when every name fits
on the record. A list of more than 500 names, or a name longer than 500 characters, is not
shortened: the run is `incomplete` and that list is left unnamed. A config file that cannot
be read is `incomplete`.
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
import os
import re
import site
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from gban import codemap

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
CONFIG_FILES = (".checkov.yaml", ".checkov.yml")
#: The keys of a checkov config that skip files or turn checks off.
_CONFIG_KEYS = ("skip-path", "skip-check", "check", "skip-framework")
#: The most skipped paths or turned-off checks one record names; the server refuses more,
#: and refuses a name longer than `_MAX_DISCLOSED_LEN`. A list past either bound is not cut
#: down to fit — that would record a shorter set as every exclusion. The run is incomplete
#: and that list is left unnamed.
#: Strip runner settings under these prefixes before setting the scanner's own defaults.
_ENV_PREFIXES = ("CKV_", "CHECKOV_", "BC_", "PRISMA_")
#: The settings checkov 3.4.20 reads under a name without a prefix, for the frameworks run
#: here. Each changes what is read or what a check reports (`HELM_NAMESPACE` set passes the
#: default-namespace check; `CREATE_EDGES` off changes every check that follows a reference).
_ENV_NAMES = frozenset({
    "CREATE_COMPLEX_VERTICES", "CREATE_EDGES", "DOWNLOAD_EXTERNAL_MODULES",
    "ENABLE_CONFIG_FILE_VALIDATION", "ENABLE_DEFINITION_KEY", "EVAL_TF_PLAN_AFTER_UNKNOWN",
    "EXTERNAL_MODULES_DIR", "HCL_PARSE_TIMEOUT_SEC", "HELM_NAMESPACE", "MAX_WILDCARD_ARR_SIZE",
    "RAW_TF_IN_GRAPH", "RENDER_ASYNC_MAX_WORKERS", "RENDER_EDGES_DUPLICATE_ITER_COUNT",
    "RENDER_EDGES_DUPLICATE_PERCENT", "RENDER_VARIABLES_ASYNC", "TF_SPLIT_GRAPH",
})
MAX_DISCLOSED = 500
_MAX_DISCLOSED_LEN = 500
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
    skipped_paths: list[str] = field(default_factory=list)  # the repository's own choice
    skipped_checks: list[str] = field(default_factory=list)


@dataclass
class RepoConfig:
    skip_paths: list[str] = field(default_factory=list)
    skipped_checks: list[str] = field(default_factory=list)


def _scalar(text: str) -> str:
    """One YAML scalar with its trailing comment removed. Raises Unreadable for anything this
    reader does not understand: a value it might misread is worse than an incomplete run."""
    text = text.strip()
    if text[:1] in ("'", '"'):
        quote = text[0]
        m = re.fullmatch(rf"{quote}([^{quote}\\]*){quote}(\s+#.*)?", text)
        if not m:
            raise Unreadable("unsupported quoted value")
        return m.group(1)
    text = re.split(r"(?:^|\s)#", text, maxsplit=1)[0].strip()
    if text[:1] in tuple("&*|>{}[]!%@`,") or ": " in text or text.endswith(":"):
        raise Unreadable("unsupported value")
    return "" if text in ("~", "null", "Null", "NULL") else text


def _values(text: str) -> list[str]:
    """The inline value of a key: a scalar, or a one-line `[a, b]` list."""
    text = text.strip()
    if not text.startswith("["):
        one = _scalar(text)
        return [one] if one else []
    m = re.fullmatch(r"\[(.*)\](\s+#.*)?", text)
    if not m:
        raise Unreadable("unsupported list")
    body = m.group(1).strip()
    out, pos = [], 0
    item = re.compile(r"""\s*("[^"\\]*"|'[^']*'|[^,\[\]{}"']+?)\s*(,|$)""")
    while pos < len(body):
        hit = item.match(body, pos)
        if not hit:
            raise Unreadable("unsupported list")
        out.append(_scalar(hit.group(1)))
        pos = hit.end()
    return [v for v in out if v]


def parse_config(text: str) -> dict[str, list[str]]:
    """The `_CONFIG_KEYS` of one checkov config file (the CLI has no YAML library). Other keys
    are passed over. Raises Unreadable for a file that is not a plain top-level mapping, or
    whose value for one of those keys is not a scalar or a list of scalars."""
    out: dict[str, list[str]] = {}
    key: str | None = None  # the tracked key whose block list may follow
    seen_key = inline = False
    for line in text.lstrip("\ufeff").splitlines():
        body = line.strip()
        if not body or body.startswith("#"):
            continue
        if body == "---" and not seen_key:
            continue
        indented = line[0] in " \t"
        if body == "-" or body.startswith("- "):
            if not seen_key:
                raise Unreadable("the file is not a mapping")
            if key is not None:
                if inline:
                    raise Unreadable(f"{key} has both a value and a list")
                value = _scalar(body[1:])
                if value:
                    out[key].append(value)
            continue
        if indented:
            if key is not None:
                raise Unreadable(f"unsupported value for {key}")
            if not seen_key:
                raise Unreadable("the file is not a mapping")
            continue
        m = re.fullmatch(r"""("[^"]*"|'[^']*'|[^\s:#\[\]{}"'?&*!|>%@`-][^:]*?|--[^:]*?)\s*:(\s.*)?""",
                         body)
        if not m:
            raise Unreadable("the file is not a mapping")
        name = m.group(1).strip("\"'").removeprefix("--")
        if name == "<<":
            raise Unreadable("merge keys are not supported")
        # checkov accepts an unambiguous abbreviation of a long option as its key.
        name = next((k for k in _CONFIG_KEYS if name == k or
                     (len(name) >= 6 and k.startswith(name))), name)
        seen_key, key = True, name if name in _CONFIG_KEYS else None
        rest = (m.group(2) or "").strip()
        inline = bool(rest) and not rest.startswith("#")
        if key is not None:
            if key in out:
                raise Unreadable(f"{key} is given twice")
            out[key] = _values(rest) if inline else []
    return out


def repo_config(root: Path) -> RepoConfig:
    """What the scanned commit's own checkov config skips and turns off. checkov loads both
    names when both are there, so both are read."""
    cfg = RepoConfig()
    for name in CONFIG_FILES:
        path = root / name
        if not os.path.lexists(path):
            continue
        try:
            if not path.resolve().is_relative_to(root.resolve()):
                raise Unreadable(f"{name} points outside the scanned commit")
            values = parse_config(path.read_text(encoding="utf-8"))
        except Unreadable as exc:
            raise Unreadable(f"{name} cannot be read: {exc}") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise Unreadable(f"{name} cannot be read ({type(exc).__name__})") from exc
        for p in values.get("skip-path", []):
            if p.startswith("-"):
                raise Unreadable(f"{name} cannot be read: a skip-path starts with '-'")
            cfg.skip_paths.append(p)
        checks = [c.strip() for v in values.get("skip-check", []) for c in v.split(",")]
        cfg.skipped_checks += [c for c in checks if c]
        only = [c.strip() for v in values.get("check", []) for c in v.split(",") if c.strip()]
        if only:
            cfg.skipped_checks.append(f"every check except {', '.join(only)}")
        cfg.skipped_checks += [f"framework {f.strip()}" for v in values.get("skip-framework", [])
                               for f in v.split(",") if f.strip()]
    cfg.skip_paths = list(dict.fromkeys(cfg.skip_paths))
    cfg.skipped_checks = list(dict.fromkeys(cfg.skipped_checks))
    return cfg


def _representable(values: list[str]) -> bool:
    """True when the server can store every name unchanged.

    It refuses more than MAX_DISCLOSED entries, an entry longer than
    _MAX_DISCLOSED_LEN, or a blank one. A shorter stand-in is not the list.
    """
    return len(values) <= MAX_DISCLOSED and all(
        bool(v.strip()) and len(v) <= _MAX_DISCLOSED_LEN for v in values)


def _is_checkov_setting(var: str) -> bool:
    """True for an environment variable checkov takes a setting from. Names are compared in
    upper case: Windows does not tell `ckv_check` from `CKV_CHECK`."""
    name = var.upper()
    return name.startswith(_ENV_PREFIXES) or name in _ENV_NAMES


@contextmanager
def _isolated() -> Iterator[None]:
    """Run checkov with an empty home and scanner-owned settings. Preserve the launcher's
    path to checkov when it is installed under the real home."""
    saved = dict(os.environ)
    real_home = Path.home()
    with tempfile.TemporaryDirectory(prefix="gban-checkov-home-") as home:
        try:
            for var, rel in (("PYENV_ROOT", ".pyenv"), ("ASDF_DATA_DIR", ".asdf")):
                if var not in os.environ and (real_home / rel).is_dir():
                    os.environ[var] = str(real_home / rel)
            os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())
            os.environ["HOME"] = os.environ["USERPROFILE"] = home
            for var in [v for v in os.environ if _is_checkov_setting(v)]:
                del os.environ[var]
            # Checkov prunes hidden directories, .terraform and .serverless by default.
            os.environ["CKV_IGNORED_DIRECTORIES"] = ",".join(SKIP_PATHS)
            os.environ["CKV_IGNORE_HIDDEN_DIRECTORIES"] = "false"
            yield
        finally:
            os.environ.clear()
            os.environ.update(saved)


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
    skipped: list[dict] = field(default_factory=list)  # turned off by a comment in a file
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
        skipped = _checks(results, "skipped_checks", i)
        out.skipped += skipped
        out.ran += _checks(results, "passed_checks", i) + failed + skipped
        errors = results.get("parsing_errors") or []
        if not isinstance(errors, list):
            raise Unreadable(f"checkov report {i} parsing_errors is not a list")
        out.unparsed += [_under(str(e), root) for e in errors]
        summary = rep.get("summary") if isinstance(rep.get("summary"), dict) else {}
        count = summary.get("resource_count")
        out.resources += count if isinstance(count, int) and not isinstance(count, bool) else 0
    return out


def _report(run: Runner, root: Path, timeout: int, skip_paths: list[str]) -> object:
    with tempfile.TemporaryDirectory(prefix="gban-checkov-") as tmp:
        argv = [SCANNER_ID, "-d", str(root), "-o", "json", "--output-file-path", tmp,
                "--soft-fail", "--skip-download", "--framework", *FRAMEWORKS]
        for p in (*SKIP_PATHS, *skip_paths):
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
        cfg = repo_config(root)
    except Unreadable as exc:
        return _incomplete(str(exc))
    inline: list[str] = []
    try:
        with _isolated():
            ver = version(run, root, timeout)
            parsed = parse(_report(run, root, timeout, cfg.skip_paths), root)
        inline = [f"{c['check_id']} (inline in {_rel(c['file_path'])})" for c in parsed.skipped]
        res = evaluate(parsed)
        res.version = ver
    except subprocess.TimeoutExpired:
        res = _incomplete(f"checkov timed out after {timeout}s")
    except FileNotFoundError:
        return Result("tool_missing", note="checkov is not installed")
    except (Unreadable, _Failed) as exc:
        res = _incomplete(str(exc))
    except OSError as exc:
        res = _incomplete(f"checkov could not run ({type(exc).__name__})")
    paths = list(cfg.skip_paths)
    checks = list(dict.fromkeys(cfg.skipped_checks + inline))
    withheld: list[str] = []
    if _representable(paths):
        res.skipped_paths = paths
    else:
        withheld.append(f"{len(paths)} skipped path(s)")
    if _representable(checks):
        res.skipped_checks = checks
    else:
        withheld.append(f"{len(checks)} turned-off check(s)")
    if withheld:
        # Fail closed. A complete or not_applicable result whose exclusions were
        # shortened reads as every path the repository named.
        res.status = "incomplete"
        res.sub_results = {s: "incomplete" for s in SUB_RESULTS}
        clause = ("the repository's exclusions cannot be named in full ("
                  + ", ".join(withheld) + "); that list was not recorded")
        res.note = f"{res.note}; {clause}" if res.note else clause
        return res
    if res.status == "not_applicable" and res.skipped_paths:
        res.note += f"; skipped by the repository: {', '.join(res.skipped_paths)}"
    return res


def _incomplete(note: str) -> Result:
    return Result("incomplete", sub_results={s: "incomplete" for s in SUB_RESULTS}, note=note)


def record(call, sha: str, result: Result, timeout: float) -> dict:
    args = {"scanner_id": SCANNER_ID, "path": PATH, "scanned_sha": sha, "category": CATEGORY,
            "result": result.status, "note": result.note}
    if result.version:
        args["scanner_version"] = result.version
    disclosed = {k: v for k, v in (("skipped_paths", result.skipped_paths),
                                   ("skipped_checks", result.skipped_checks)) if v}
    if result.status != "tool_missing":
        subs: dict = dict(result.sub_results)
        if result.files_read is not None:
            subs["files_read"] = result.files_read
        args["sub_results"] = {**subs, **disclosed}
        args["findings"] = result.findings
    try:
        return call("record_scan", args, timeout=timeout)
    except codemap.MapError as exc:
        if not disclosed or "sub_results names" not in str(exc):
            raise
    # A server from before these fields: the record still says what was left out, in its note.
    args["sub_results"] = subs
    args["note"] = "; ".join([result.note] + [
        f"{k.replace('_', ' ')}: {', '.join(v)}" for k, v in disclosed.items()])
    return call("record_scan", args, timeout=timeout)
