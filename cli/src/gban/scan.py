"""`gban scan` — run the installed deterministic scanners at a sha and record them (GRPH-1827).

Nothing ran the scanners the server maps (vulture/knip -> deadcode, radon -> refactor, pip-audit/
bandit/pnpm audit -> security), so their Stack cells sat never_scanned or stale. This runs them in
a temporary detached worktree at the target sha and posts one `record_scan` per component x scanner.

A scanner that is not installed is `tool_missing`; one that crashes, times out or prints output we
cannot read is `incomplete`. Only a scanner that finished is `complete`, and only a finished scanner
with no findings is clean. Every row is independent: a later failure never rolls back an earlier row.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from gban import (codemap, output, scan_branch_protection, scan_config, scan_inventory,
                  scan_secrets)
from gban.client import TimedOut

DEFAULT_TIMEOUT = 600
#: Server-call timeouts, longer than the 30s interactive default: scans_due has been seen at 19s+.
SCANS_DUE_TIMEOUT = 120.0
RECORD_TIMEOUT = 60.0
MAX_FINDINGS = 200

# Runner: (argv, cwd, timeout) -> (returncode, stdout, stderr). Raises OSError / TimeoutExpired.
Runner = Callable[[list[str], Path, int], "tuple[int, str, str]"]


class ScanError(codemap.MapError):
    """The step itself failed (fetch, worktree, server)."""


def run_process(argv: list[str], cwd: Path, timeout: int) -> tuple[int, str, str]:
    proc = subprocess.run(argv, cwd=str(cwd), capture_output=True, timeout=timeout, check=False)
    return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")


@dataclass
class Outcome:
    result: str  # complete | incomplete
    findings: list[dict] = field(default_factory=list)
    note: str = ""


class Unreadable(Exception):
    """Output that cannot be told apart from a crash."""


class ReadNothing(Unreadable):
    """The scanner finished but did not read (all of) its input: no findings is not clean (GRPH-2165)."""


def _json(out: str):
    try:
        return json.loads(out)
    except ValueError as exc:
        raise Unreadable(f"output is not JSON: {exc}") from exc


def _cap(findings: list[dict]) -> list[dict]:
    return findings[:MAX_FINDINGS]


def parse_pip_audit(out: str, rc: int) -> list[dict]:
    data = _json(out)
    deps = data.get("dependencies", []) if isinstance(data, dict) else data
    found = []
    for dep in deps or []:
        for vuln in dep.get("vulns") or []:
            fixes = vuln.get("fix_versions") or []
            row = {"summary": f"{dep.get('name')} {dep.get('version')}: {vuln.get('id')}",
                   "advisory_id": vuln.get("id"), "dependency": "direct", "severity": "high"}
            if fixes:
                row["fixed_version"] = fixes[0]
            found.append(row)
    return _cap(found)


def parse_bandit(out: str, rc: int) -> list[dict]:
    data = _json(out)
    # bandit exits 0 with `errors` (e.g. a syntax error) and no results for the files it could
    # not parse: those files were not scanned, so the row cannot be clean.
    errors = data.get("errors") or []
    if errors:
        paths = [str(e.get("filename", "?")) if isinstance(e, dict) else str(e) for e in errors]
        more = f" (+{len(paths) - 3} more)" if len(paths) > 3 else ""
        raise ReadNothing(f"bandit could not scan {len(paths)} file(s): {', '.join(paths[:3])}{more}")
    found = []
    for r in data.get("results", []):
        found.append({"summary": f"{r.get('test_id')}: {r.get('issue_text')}",
                      "path": f"{r.get('filename')}:{r.get('line_number')}",
                      "severity": str(r.get("issue_severity", "low")).lower()})
    return _cap(found)


def parse_pnpm_audit(out: str, rc: int) -> list[dict]:
    data = _json(out)
    advisories = data.get("advisories")
    if not isinstance(advisories, dict):
        raise Unreadable("no advisories object")
    found = []
    for key, adv in advisories.items():
        row = {"summary": f"{adv.get('module_name')}: {adv.get('title')}",
               "advisory_id": str(adv.get("github_advisory_id") or adv.get("id") or key),
               "severity": str(adv.get("severity", "low")).lower(),
               "dependency": "direct"}
        patched = adv.get("patched_versions")
        if patched and patched != "<0.0.0":
            row["fixed_version"] = patched
        found.append(row)
    return _cap(found)


def parse_npm_audit(out: str, rc: int) -> list[dict]:
    """npm v7+ `npm audit --json`: a `vulnerabilities` object keyed by package name."""
    data = _json(out)
    vulns = data.get("vulnerabilities")
    if not isinstance(vulns, dict):
        raise Unreadable("no vulnerabilities object")
    found = []
    for key, v in vulns.items():
        name = v.get("name") or key
        titles = [x.get("title") for x in v.get("via", []) if isinstance(x, dict) and x.get("title")]
        # record_scan's `dependency` is direct|transitive, never a package name: the name
        # lives in the summary.
        row = {"summary": f"{name}: {titles[0] if titles else 'vulnerable dependency'}",
               "dependency": "direct" if v.get("isDirect") else "transitive",
               "severity": str(v.get("severity", "low")).lower()}
        fix = v.get("fixAvailable")
        # fixAvailable can name a different package (the parent to bump); its version is
        # only this package's fixed version when the names match.
        if isinstance(fix, dict) and fix.get("version") and fix.get("name") == name:
            row["fixed_version"] = str(fix["version"])
        found.append(row)
    return _cap(found)


_VULTURE = re.compile(r"^(?P<file>.+?):(?P<line>\d+): (?P<what>.+?) \((?P<conf>\d+)% confidence\)\s*$")


def parse_vulture(out: str, rc: int) -> list[dict]:
    found = []
    for line in out.splitlines():
        m = _VULTURE.match(line.strip())
        if m:
            found.append({"summary": m["what"], "path": f"{m['file']}:{m['line']}", "severity": "low"})
        elif line.strip():
            raise Unreadable(f"unexpected vulture line: {line.strip()[:120]}")
    return _cap(found)


def parse_knip(out: str, rc: int) -> list[dict]:
    data = _json(out)
    issues = data.get("issues") if isinstance(data, dict) else None
    if issues is None:
        raise Unreadable("no issues list")
    exports = types = 0
    found = []
    for issue in issues:
        path = issue.get("file", "")
        exports += len(issue.get("exports") or [])
        types += len(issue.get("types") or [])
        if issue.get("files"):
            found.append({"summary": "unused file", "path": path, "severity": "low"})
        for dep in issue.get("unlisted") or issue.get("dependencies") or []:
            name = dep.get("name") if isinstance(dep, dict) else str(dep)
            found.append({"summary": f"undeclared or unused dependency {name}", "path": path,
                          "severity": "low"})
    if exports:
        found.append({"summary": f"{exports} unused exports", "kind": "unused_export",
                      "count": exports, "severity": "info"})
    if types:
        found.append({"summary": f"{types} unused types", "kind": "unused_type",
                      "count": types, "severity": "info"})
    return _cap(found)


def parse_radon(out: str, rc: int) -> list[dict]:
    data = _json(out)
    found = []
    for path, blocks in data.items():
        if not isinstance(blocks, list):
            raise Unreadable(f"radon error for {path}")
        for b in blocks:
            found.append({"summary": f"{b.get('name')}: complexity {b.get('complexity')} (rank {b.get('rank')})",
                          "path": f"{path}:{b.get('lineno')}", "severity": "med"})
    return _cap(found)


#: radon -n C flags rank C and worse, i.e. cyclomatic complexity above 10; lizard matches that.
LIZARD_CCN = 10


def parse_lizard(out: str, rc: int) -> list[dict]:
    """lizard --csv: NLOC,CCN,token,PARAM,length,location,file,function,long_name,start,end."""
    found = []
    seen = 0
    for row in csv.reader(io.StringIO(out)):
        if not row:
            continue
        if len(row) < 10:
            raise Unreadable(f"unexpected lizard row: {','.join(row)[:120]}")
        try:
            ccn, start = int(row[1]), int(row[9])
        except ValueError as exc:
            raise Unreadable(f"unexpected lizard row: {','.join(row)[:120]}") from exc
        seen += 1
        if ccn > LIZARD_CCN:
            found.append({"summary": f"{row[7]}: complexity {ccn}", "path": f"{row[6]}:{start}",
                          "severity": "med"})
    if not out.strip():
        # lizard recognised no file (or no function in one): nothing was read, so not clean.
        raise ReadNothing("no file was read: lizard listed no functions")
    if not seen:
        raise Unreadable("no lizard rows")
    return _cap(found)


_OSV_SEVERITY = {"critical": "critical", "high": "high", "moderate": "med", "medium": "med", "low": "low"}


def _osv_fixed(vuln: dict, name: str) -> str | None:
    for aff in vuln.get("affected") or []:
        if (aff.get("package") or {}).get("name") not in (None, name):
            continue
        for rng in aff.get("ranges") or []:
            for ev in rng.get("events") or []:
                if ev.get("fixed"):
                    return str(ev["fixed"])
    return None


def parse_osv_scanner(out: str, rc: int) -> list[dict]:
    """`osv-scanner --format json`: one shared dependency finding per vulnerable package x advisory.

    The advisory id (GHSA preferred, else the OSV id) is the primary key; CVE and other ids are
    carried as aliases. The producing tool, package and installed version ride on every finding.
    Records osv-scanner groups as one advisory (Go reports GO-… and GHSA-… for the same flaw), so
    a group is one finding, not one per record.
    """
    data = _json(out)
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise Unreadable("no results list")
    found = []
    for res in results:
        for pkg in res.get("packages") or []:
            info = pkg.get("package") or {}
            name, version = str(info.get("name")), str(info.get("version"))
            vulns = {str(v.get("id")): v for v in pkg.get("vulnerabilities") or []}
            grouped = [[str(i) for i in g.get("ids") or [] if str(i) in vulns] for g in pkg.get("groups") or []]
            seen = {i for g in grouped for i in g}
            groups = [g for g in grouped if g] + [[i] for i in vulns if i not in seen]
            for group in groups:
                members = [vulns[i] for i in group]
                ids: list[str] = []
                for vuln in members:
                    for i in [str(vuln.get("id"))] + [str(a) for a in vuln.get("aliases") or []]:
                        if i not in ids:
                            ids.append(i)
                primary = next((i for i in ids if i.startswith("GHSA-")), ids[0])
                aliases = [i for i in ids if i != primary]
                sev = next((str((v.get("database_specific") or {}).get("severity")).lower()
                            for v in members if (v.get("database_specific") or {}).get("severity")), "")
                text = next((v.get("summary") for v in members if v.get("summary")), "")
                row = {"summary": f"{name} {version}: {primary} {text}".strip(),
                       "advisory_id": primary, "aliases": aliases, "package": name,
                       "installed_version": version, "tool": "osv-scanner",
                       "severity": _OSV_SEVERITY.get(sev, "med")}
                fixed = next((f for f in (_osv_fixed(v, name) for v in members) if f), None)
                if fixed:
                    row["fixed_version"] = fixed
                found.append(row)
    return _cap(found)


_SEMGREP_SEVERITY = {"ERROR": "high", "WARNING": "med", "INFO": "low"}


def parse_semgrep(out: str, rc: int) -> list[dict] | Outcome:
    """`semgrep --json`: the bandit record shape, `<rule id>: <message>` at `file:line`.

    A rule id is a rule id, never an advisory id (owner decision 2026-12-04)."""
    data = _json(out)
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise Unreadable("no results list")
    errors = data.get("errors") or []
    # A warning-level PartialParsing error still scanned the file, only not all of it: the row is
    # complete with its findings, and the note names every such file so the row never reads as a
    # clean scan of them (GRPH-2275, owner decision 2026-12-06). Any other error is not read.
    if any(not _semgrep_partial_parse(e) for e in errors):
        raise ReadNothing(f"semgrep could not scan part of the component ({len(errors)} error(s))")
    found = []
    for r in results:
        extra = r.get("extra") or {}
        found.append({"summary": f"{r.get('check_id')}: {extra.get('message')}",
                      "path": f"{r.get('path')}:{(r.get('start') or {}).get('line')}",
                      "severity": _SEMGREP_SEVERITY.get(str(extra.get("severity", "")).upper(), "low"),
                      "tool": "semgrep"})
    if not errors:
        return _cap(found)
    paths = sorted({_semgrep_error_path(e) for e in errors})
    return Outcome("complete", _cap(found),
                   note=f"semgrep only partially parsed {len(paths)} file(s); code it could not parse "
                        f"was not scanned: {', '.join(paths)}")


def _semgrep_partial_parse(error) -> bool:
    """A `level: warn` PartialParsing entry (`type` is `"PartialParsing"` or `["PartialParsing", ...]`)."""
    if not isinstance(error, dict) or error.get("level") != "warn":
        return False
    kind = error.get("type")
    if isinstance(kind, list) and kind:
        kind = kind[0]
    return kind == "PartialParsing"


def _semgrep_error_path(error: dict) -> str:
    path = error.get("path")
    if not path:
        spans = error.get("spans") or []
        path = spans[0].get("file") if spans and isinstance(spans[0], dict) else None
    return str(path or "?")


def parse_staticcheck(out: str, rc: int) -> list[dict]:
    """staticcheck -f json: one JSON object per line. Empty output is a finished, clean run.

    `-fail` defaults to all, so every real finding carries `"severity": "error"`: severity says
    nothing about a load failure. A package that would not load is reported under code `compile`."""
    found = []
    for line in out.splitlines():
        if not line.strip():
            continue
        row = _json(line)
        if not isinstance(row, dict):
            raise Unreadable("unexpected staticcheck line")
        if row.get("code") == "compile":
            raise ReadNothing(f"staticcheck could not load the packages: {str(row.get('message'))[:120]}")
        loc = row.get("location") or {}
        found.append({"summary": f"{row.get('code')}: {row.get('message')}",
                      "path": f"{loc.get('file')}:{loc.get('line')}", "severity": "low"})
    return _cap(found)


@dataclass(frozen=True)
class Scanner:
    id: str
    category: str
    kind: str  # python | pydeps | pnpm | npm | yarn | php | ruby | js | go | gosum
    argv: tuple[str, ...]
    binary: str
    ok_codes: tuple[int, ...]
    parse: Callable[[str, int], list[dict] | Outcome]


_LIZARD_ARGV = ("lizard", "--csv", "-x", "*/node_modules/*", "-x", "*/dist/*",
                "-x", "*/build/*", "-x", "*/target/*", "-x", "*/vendor/*", ".")
#: Every semgrep row shares one argv and one set of exit codes: a component that is several kinds
#: (Go + Rust, yarn + JVM) runs semgrep once, so the command must not depend on which kind's row
#: comes first in SCANNERS. Without --error semgrep exits 0 whether or not it found anything.
_SEMGREP_ARGV = ("semgrep", "scan", "--config", "auto", "--json", "--quiet")

#: Several kinds can share one scanner id (osv-scanner and semgrep for yarn and jvm, complexity for
#: js and jvm). A component runs each id once: two runs under one (scanner_id, path) at one sha would
#: let the later row overwrite the earlier one's findings (GRPH-2188). The run covers every kind.
SCANNERS = (
    # pydeps: only a component with a Python dependency manifest; pip-audit has nothing to read otherwise.
    Scanner("pip-audit", "security", "pydeps", ("pip-audit", "-f", "json", "--progress-spinner", "off"),
            "pip-audit", (0, 1), parse_pip_audit),
    Scanner("bandit", "security", "python", ("bandit", "-r", ".", "-f", "json", "-q"),
            "bandit", (0, 1), parse_bandit),
    # Same id as scripts/scan_ci.py records for pnpm audit, so CI and nightly rows share a history.
    Scanner("npm-audit", "security", "pnpm", ("pnpm", "audit", "--json"), "pnpm", (0, 1), parse_pnpm_audit),
    # package-lock.json components (no pnpm lockfile). Same id as the pnpm row: one history per component.
    Scanner("npm-audit", "security", "npm", ("npm", "audit", "--json"), "npm", (0, 1), parse_npm_audit),
    # yarn.lock components: osv-scanner is the one dependency audit (GRPH-2185); semgrep is static security.
    Scanner("osv-scanner", "security", "yarn", ("osv-scanner", "scan", "source", "--format", "json"),
            "osv-scanner", (0, 1), parse_osv_scanner),
    Scanner("semgrep", "security", "yarn", _SEMGREP_ARGV, "semgrep", (0, ), parse_semgrep),
    # Java/Kotlin (gradle.lockfile / pom.xml / a Gradle build): osv-scanner reads the lockfiles, nothing
    # runs Maven or Gradle. A Gradle build with no gradle.lockfile still runs semgrep and lizard.
    Scanner("osv-scanner", "security", "jvm", ("osv-scanner", "scan", "source", "--format", "json"),
            "osv-scanner", (0, 1), parse_osv_scanner),
    Scanner("semgrep", "security", "jvm", _SEMGREP_ARGV, "semgrep", (0, ), parse_semgrep),
    # Rust (Cargo.lock): osv-scanner reads the lockfile, nothing runs cargo. semgrep covers Rust only
    # where its community rules do. Dead code (cargo-udeps) needs a build, so it stays a named gap.
    Scanner("osv-scanner", "security", "rust", ("osv-scanner", "scan", "source", "--format", "json"),
            "osv-scanner", (0, 1), parse_osv_scanner),
    Scanner("semgrep", "security", "rust", _SEMGREP_ARGV, "semgrep", (0, ), parse_semgrep),
    # composer components: osv-scanner reads composer.lock; semgrep is static security (GRPH-2190).
    Scanner("osv-scanner", "security", "php", ("osv-scanner", "scan", "source", "--format", "json"),
            "osv-scanner", (0, 1), parse_osv_scanner),
    Scanner("semgrep", "security", "php", _SEMGREP_ARGV, "semgrep", (0, ), parse_semgrep),
    # Ruby (Gemfile.lock): osv-scanner reads the lockfile, nothing runs bundler (GRPH-2189).
    Scanner("osv-scanner", "security", "ruby", ("osv-scanner", "scan", "source", "--format", "json"),
            "osv-scanner", (0, 1), parse_osv_scanner),
    Scanner("semgrep", "security", "ruby", _SEMGREP_ARGV, "semgrep", (0, ), parse_semgrep),
    Scanner("vulture", "deadcode", "python", ("vulture", ".", "--min-confidence", "80"),
            "vulture", (0, 3), parse_vulture),
    Scanner("knip", "deadcode", "js", ("knip", "--reporter", "json"), "knip", (0, 1), parse_knip),
    Scanner("radon", "refactor", "python", ("radon", "cc", "-j", "-n", "C", "."),
            "radon", (0, ), parse_radon),
    # radon is Python-only: lizard covers JS/TS components. Same id the server maps to refactor.
    # One lizard run per component (GRPH-2188): a JS + JVM component excludes both build trees.
    Scanner("complexity", "refactor", "js", _LIZARD_ARGV, "lizard", (0, ), parse_lizard),
    Scanner("complexity", "refactor", "jvm", _LIZARD_ARGV, "lizard", (0, ), parse_lizard),
    # Go (GRPH-2186). osv-scanner is the one dependency audit; osv_lockfiles adds go.mod to the
    # component's one run (osv-scanner 2.x has no go.sum extractor: it exits 127, GRPH-2271).
    # semgrep is the user's own install (never bundled) and its absence is tool_missing for static
    # security.
    Scanner("osv-scanner", "security", "gosum", ("osv-scanner", "scan", "source", "--format", "json"),
            "osv-scanner", (0, 1), parse_osv_scanner),
    Scanner("semgrep", "security", "go", _SEMGREP_ARGV, "semgrep", (0, ), parse_semgrep),
    Scanner("staticcheck", "deadcode", "go", ("staticcheck", "-f", "json", "-checks", "U1000", "./..."),
            "staticcheck", (0, 1), parse_staticcheck),
    Scanner("complexity", "refactor", "go", _LIZARD_ARGV, "lizard", (0, ), parse_lizard),
    Scanner("complexity", "refactor", "rust", _LIZARD_ARGV, "lizard", (0, ), parse_lizard),
    Scanner("complexity", "refactor", "php", _LIZARD_ARGV, "lizard", (0, ), parse_lizard),
    Scanner("complexity", "refactor", "ruby", _LIZARD_ARGV, "lizard", (0, ), parse_lizard),
    # .NET (*.csproj): osv-scanner reads packages.lock.json, nothing runs dotnet restore (GRPH-2192).
    # No dead-code tool, so deadcode stays an explicit gap.
    Scanner("osv-scanner", "security", "dotnet", ("osv-scanner", "scan", "source", "--format", "json"),
            "osv-scanner", (0, 1), parse_osv_scanner),
    Scanner("semgrep", "security", "dotnet", _SEMGREP_ARGV, "semgrep", (0, ), parse_semgrep),
    Scanner("complexity", "refactor", "dotnet", _LIZARD_ARGV, "lizard", (0, ), parse_lizard),
)

JVM_DEP_FILES = ("gradle.lockfile", "pom.xml")
#: A Gradle build with no committed lockfile is still a JVM component: semgrep and lizard read the
#: sources and need no lockfile. Only osv-scanner needs gradle.lockfile, and with none it records
#: the no-lockfile row, never clean (GRPH-2274).
JVM_MARKERS = (*JVM_DEP_FILES, "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
RUST_MARKERS = ("Cargo.lock", "Cargo.toml")


def component_kinds(root: Path, path: str) -> set[str]:
    """Which scanner kinds apply to a component directory."""
    comp = root / path
    kinds: set[str] = set()
    if not comp.is_dir():
        return kinds
    has_manifest = any((comp / m).exists() for m in ("pyproject.toml", "setup.py", "uv.lock")) \
        or any(comp.glob("requirements*.txt"))
    if has_manifest or any(comp.rglob("*.py")):
        kinds.add("python")
    if has_manifest:
        kinds.add("pydeps")
    if (comp / "package.json").exists():
        kinds.add("js")
        if (comp / "pnpm-lock.yaml").exists() or (root / "pnpm-lock.yaml").exists():
            kinds.add("pnpm")
        elif (comp / "package-lock.json").exists():
            kinds.add("npm")
        if _yarn_lock(comp, root) is not None:
            kinds.add("yarn")
    if (comp / "go.mod").exists():
        kinds.add("go")
        if (comp / "go.sum").exists():
            kinds.add("gosum")
    if any((comp / f).is_file() for f in JVM_MARKERS):
        kinds.add("jvm")
    if any((comp / f).is_file() for f in RUST_MARKERS):
        kinds.add("rust")
    if (comp / "composer.json").exists() or (comp / "composer.lock").exists():
        kinds.add("php")
    if (comp / "Gemfile.lock").exists() or (comp / "Gemfile").exists():
        kinds.add("ruby")
    if next(comp.glob("*.csproj"), None) is not None:
        kinds.add("dotnet")
    return kinds


def _yarn_lock(comp: Path, root: Path) -> Path | None:
    """The component's yarn.lock, else the workspace root's (workspaces share one lockfile)."""
    for base in (comp, root):
        if (base / "yarn.lock").is_file():
            return base / "yarn.lock"
    return None


#: Ecosystems a component can hold, told apart by lockfile/manifest at the component root (GRPH-2166).
#: (name, file names, globs). `python` and `js` are the code languages SCANNERS read; the rest name
#: dependency or code ecosystems with no scanner for some category.
ECOSYSTEM_MARKERS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("python", ("pyproject.toml", "setup.py", "uv.lock"), ("requirements*.txt", "*.py")),
    ("js", ("package.json", ), ()),
    ("npm", ("package-lock.json", "pnpm-lock.yaml"), ()),
    ("yarn", ("yarn.lock", ), ()),
    ("go", ("go.mod", ), ()),
    ("rust", ("Cargo.lock", "Cargo.toml"), ()),
    ("ruby", ("Gemfile.lock", "Gemfile"), ()),
    ("php", ("composer.lock", "composer.json"), ()),
    ("java", JVM_MARKERS, ()),
    ("dotnet", (), ("*.csproj", )),
)

#: ecosystem -> category -> the scanner kinds that cover it. An empty set: no scanner exists, so
#: one finished scanner for another ecosystem must not make the category read clean. A category
#: absent for an ecosystem is not claimed by it (JS code security is not modelled; see GRPH-1827).
ECOSYSTEM_COVERAGE: dict[str, dict[str, frozenset[str]]] = {
    "python": {"security": frozenset({"python"}), "deadcode": frozenset({"python"}),
               "refactor": frozenset({"python"})},
    "js": {"deadcode": frozenset({"js"}), "refactor": frozenset({"js"})},
    "npm": {"security": frozenset({"pnpm", "npm"})},
    "yarn": {"security": frozenset({"yarn"})},
    "go": {"security": frozenset({"go"}), "deadcode": frozenset({"go"}),
           "refactor": frozenset({"go"})},
    # Java/Kotlin: dead code has no tool, so it stays a named gap.
    "java": {"security": frozenset({"jvm"}), "deadcode": frozenset(), "refactor": frozenset({"jvm"})},
    # Rust: cargo-udeps needs a build, so dead code stays a named gap.
    "rust": {"security": frozenset({"rust"}), "deadcode": frozenset(), "refactor": frozenset({"rust"})},
    # php: osv-scanner + semgrep + lizard; no dead-code tool, so deadcode stays an explicit gap.
    "php": {"security": frozenset({"php"}), "deadcode": frozenset(), "refactor": frozenset({"php"})},
    # ruby: osv-scanner + semgrep + lizard; no dead-code tool, so deadcode stays an explicit gap.
    "ruby": {"security": frozenset({"ruby"}), "deadcode": frozenset(), "refactor": frozenset({"ruby"})},
    # .NET: osv-scanner + semgrep + lizard; no dead-code tool, so deadcode stays an explicit gap.
    "dotnet": {"security": frozenset({"dotnet"}), "deadcode": frozenset(), "refactor": frozenset({"dotnet"})},
}

GAP_PREFIX = "ecosystem-gap-"


def gap_scanner_id(category: str) -> str:
    """The row an uncovered ecosystem is recorded under: one per category per component."""
    return GAP_PREFIX + category


def component_ecosystems(root: Path, path: str) -> set[str]:
    """Every ecosystem present in a component, by lockfile/manifest at its root."""
    comp = root / path
    if not comp.is_dir():
        return set()
    found: set[str] = set()
    for eco, names, globs in ECOSYSTEM_MARKERS:
        if any((comp / n).exists() for n in names) or any(next(comp.glob(g), None) for g in globs):
            found.add(eco)
    if "python" not in found and any(comp.rglob("*.py")):
        found.add("python")  # same rule as component_kinds: nested Python is still Python
    if "js" in found and (root / "pnpm-lock.yaml").exists():
        found.add("npm")  # a workspace lockfile at the repo root covers the component
    if "js" in found and (root / "yarn.lock").exists():
        found.add("yarn")  # a yarn workspace member shares the root lockfile
    return found


def uncovered(root: Path, path: str) -> dict[str, list[str]]:
    """category -> the ecosystems in the component that no planned scanner kind covers."""
    kinds = component_kinds(root, path)
    gaps: dict[str, list[str]] = {}
    for eco in sorted(component_ecosystems(root, path)):
        for category, covering in ECOSYSTEM_COVERAGE.get(eco, {}).items():
            if not covering & kinds:
                gaps.setdefault(category, []).append(eco)
    return gaps


def plan_gaps(root: Path, components: list[dict], *, only_due: bool = True) -> list[dict]:
    """One row per component x category with an uncovered ecosystem: {path, component, category, ecosystems}.

    `only_due` keeps the categories due at the component; False lists every open gap.
    """
    rows = []
    for comp in components:
        path = comp["path"]
        due = due_categories(comp)
        for category, ecos in sorted(uncovered(root, path).items()):
            if only_due and category not in due:
                continue
            rows.append({"component": comp.get("component") or path, "path": path,
                         "category": category, "ecosystems": ecos})
    return rows


def record_gap(call, sha: str, row: dict) -> None:
    """`tool_missing` naming each ecosystem: the merged category cannot read clean (GRPH-2166)."""
    names = ", ".join(row["ecosystems"])
    call("record_scan", {"scanner_id": gap_scanner_id(row["category"]), "path": row["path"],
                         "scanned_sha": sha, "category": row["category"], "result": "tool_missing",
                         "note": f"no {row['category']} scanner for {names} in {row['path']}: "
                                 f"that part of the component was not scanned"},
                 timeout=RECORD_TIMEOUT)


def resolve_argv(scanner: Scanner, comp: Path) -> list[str] | None:
    """The command to run, or None when the scanner is not installed (or, for osv-scanner, has no
    lockfile to read: `execute` names that via osv_no_lockfile_note, never as tool_missing)."""
    if scanner.id == "knip":
        bin_dir = comp / "node_modules" / ".bin"
        # On Windows the runnable shim is knip.cmd; the bare `knip` is a sh script.
        names = ("knip.cmd", "knip") if os.name == "nt" else ("knip",)
        for name in names:
            local = bin_dir / name
            if local.exists():
                return [str(local), *scanner.argv[1:]]
        return None  # needs node_modules; absent -> tool_missing
    if shutil.which(scanner.binary) is None:
        return None
    argv = list(scanner.argv)
    if scanner.id == "osv-scanner":
        files = osv_lockfiles(comp)
        if not files:
            return None
        for f in files:
            argv += ["--lockfile", str(f)]
    elif scanner.id == "semgrep":
        argv.append(".")
    if scanner.id == "pip-audit":
        # A bare `pip-audit` audits the environment it is installed in (gban's own venv), not the
        # component: a clean row from it would describe the wrong thing. Mirror scripts/scan_ci.py.
        if uses_uv_lock(comp):
            if shutil.which("uv") is None:
                return None  # cannot export the lockfile -> tool_missing, never a bare audit
            argv += ["--disable-pip", "--no-deps", "-r", UV_EXPORT_PLACEHOLDER]
        else:
            argv.append(".")  # local-project mode reads the component's manifest
    return argv


def osv_lockfiles(comp: Path) -> list[Path]:
    """Every lockfile the component's one osv-scanner run reads: its yarn.lock (a JS component's own,
    else the nearest workspace root's), its gradle.lockfile / pom.xml, its Cargo.lock (a crate's
    own, else its Cargo workspace root's), its go.mod (never go.sum: osv-scanner 2.x has no
    extractor for it and exits 127), its composer.lock (a PHP component's own,
    else the nearest ancestor's) and its Gemfile.lock."""
    files: list[Path] = []
    if (comp / "package.json").exists():
        lock = next((p / "yarn.lock" for p in (comp, *comp.parents) if (p / "yarn.lock").is_file()), None)
        if lock is not None:
            files.append(lock)
    files += [comp / f for f in JVM_DEP_FILES if (comp / f).is_file()]
    if any((comp / f).is_file() for f in RUST_MARKERS):
        lock = cargo_lock(comp)
        if lock is not None:
            files.append(lock)
    if (comp / "go.mod").is_file() and (comp / "go.sum").is_file():
        files.append(comp / "go.mod")
    if (comp / "composer.json").exists() or (comp / "composer.lock").exists():
        lock = next((p / "composer.lock" for p in (comp, *comp.parents) if (p / "composer.lock").is_file()),
                    None)
        if lock is not None:
            files.append(lock)
    if next(comp.glob("*.csproj"), None) is not None:
        for p in (comp, *comp.parents):
            if (p / "packages.lock.json").is_file():
                files.append(p / "packages.lock.json")
                break
            if (p / ".git").exists():
                break
    if (comp / "Gemfile.lock").exists() or (comp / "Gemfile").exists():
        for p in (comp, *comp.parents):
            if (p / "Gemfile.lock").is_file():
                files.append(p / "Gemfile.lock")
                break
            if (p / ".git").exists():
                break
    return files


#: manifest (file name or glob) -> the lockfile osv-scanner would read for it. A component whose
#: manifests have none of these committed has nothing for osv-scanner to read (GRPH-2273).
OSV_WANTED_LOCKFILES: tuple[tuple[str, str], ...] = (
    ("package.json", "yarn.lock"),
    ("build.gradle", "gradle.lockfile"),
    ("build.gradle.kts", "gradle.lockfile"),
    ("settings.gradle", "gradle.lockfile"),
    ("settings.gradle.kts", "gradle.lockfile"),
    ("Cargo.toml", "Cargo.lock"),
    ("go.mod", "go.mod with its go.sum"),
    ("composer.json", "composer.lock"),
    ("Gemfile", "Gemfile.lock"),
    ("*.csproj", "packages.lock.json"),
)


def osv_no_lockfile_note(sc: Scanner, comp: Path) -> str | None:
    """The note for an installed osv-scanner with no lockfile to read at `comp`, else None.

    The tool is there, so the row is not `tool_missing`; nothing was read, so it is never clean:
    the note names the lockfile(s) the component would need (GRPH-2273)."""
    if sc.id != "osv-scanner" or shutil.which(sc.binary) is None or osv_lockfiles(comp):
        return None
    wanted: list[str] = []
    for manifest, lock in OSV_WANTED_LOCKFILES:
        present = next(comp.glob(manifest), None) is not None if "*" in manifest \
            else (comp / manifest).exists()
        if present and lock not in wanted:
            wanted.append(lock)
    if not wanted:
        wanted = list(dict.fromkeys(lock for _, lock in OSV_WANTED_LOCKFILES))
    return (f"osv-scanner is installed but found no lockfile to read: commit "
            f"{' or '.join(wanted)} to scan this component's dependencies")


def cargo_lock(comp: Path) -> Path | None:
    """The crate's Cargo.lock: its own, else the nearest Cargo workspace root's (a member crate has
    none of its own). The walk stops at the repo root, so a lockfile outside the repo is never read."""
    for p in (comp, *comp.parents):
        if (p / "Cargo.lock").is_file():
            return p / "Cargo.lock"
        if (p / ".git").exists():
            return None
    return None


UV_EXPORT_PLACEHOLDER = "<uv.lock export>"


def uses_uv_lock(comp: Path) -> bool:
    return (comp / "uv.lock").is_file()


def uv_export_argv(out: Path) -> list[str]:
    return ["uv", "export", "--frozen", "--no-hashes", "--no-emit-project",
            "--format", "requirements-txt", "-o", str(out)]


#: The categories `gban scan` can record. Any other due category (tests, stub, coverage, work)
#: has another producer, so it never makes a component due for `gban scan` (GRPH-2169).
PRODUCED_CATEGORIES = frozenset(sc.category for sc in SCANNERS) | {
    scan_secrets.CATEGORY, scan_inventory.CATEGORY, scan_config.CATEGORY,
    scan_branch_protection.CATEGORY}


def due_categories(comp: dict) -> frozenset[str]:
    """The categories this run should rescan at a component. A component the server named
    without categories (an older server) is due for all of them."""
    due = comp.get("due")
    return PRODUCED_CATEGORIES if due is None else frozenset(due) & PRODUCED_CATEGORIES


def applicable(root: Path, components: list[dict]) -> list[dict]:
    """One row per component x applicable scanner, due or not: {path, component, scanner, installed}."""
    rows = []
    for comp in components:
        path = comp["path"]
        kinds = component_kinds(root, path)
        seen: set[str] = set()
        for sc in SCANNERS:
            if sc.kind in kinds and sc.id not in seen:
                seen.add(sc.id)
                no_lock = osv_no_lockfile_note(sc, root / path)
                rows.append({"component": comp.get("component") or path, "path": path, "scanner": sc,
                             "installed": no_lock is not None or resolve_argv(sc, root / path) is not None,
                             "no_lockfile": no_lock is not None})
    return rows


def plan(root: Path, components: list[dict]) -> list[dict]:
    """The applicable scanners whose category is due at their component (GRPH-2169).

    A scanner whose category is current is not rerun: one due category never reruns them all.
    """
    due = {c["path"]: due_categories(c) for c in components}
    return [r for r in applicable(root, components) if r["scanner"].category in due[r["path"]]]


def execute(sc: Scanner, comp: Path, run: Runner, timeout: int) -> tuple[str, Outcome | None]:
    """('tool_missing'|'complete'|'incomplete', outcome). Never clean unless it finished."""
    no_lock = osv_no_lockfile_note(sc, comp)
    if no_lock is not None:
        # Installed, nothing to read: not tool_missing, and never clean (GRPH-2273).
        return "incomplete", Outcome("incomplete", note=no_lock)
    argv = resolve_argv(sc, comp)
    if argv is None:
        return "tool_missing", None
    if UV_EXPORT_PLACEHOLDER in argv:
        with tempfile.TemporaryDirectory(prefix="gban-scan-reqs-") as tmp:
            reqs = Path(tmp) / "requirements.txt"
            try:
                rc, out, err = run(uv_export_argv(reqs), comp, timeout)
            except subprocess.TimeoutExpired:
                return "incomplete", Outcome("incomplete", note=f"uv export timed out after {timeout}s")
            except FileNotFoundError:
                return "tool_missing", None
            except OSError as exc:
                return "incomplete", Outcome("incomplete", note=f"uv export could not run: {exc}")
            if rc != 0 or not reqs.is_file():
                return "incomplete", Outcome(
                    "incomplete", note=f"uv export failed ({rc}): {(err or out).strip()[:200]}")
            argv = [str(reqs) if a == UV_EXPORT_PLACEHOLDER else a for a in argv]
            return _finish(sc, argv, comp, run, timeout)
    return _finish(sc, argv, comp, run, timeout)


_UNREACHABLE = re.compile(r"dial tcp|no such host|connection refused|timeout|rate limit|\b429\b|"
                          r"network is unreachable|failed to (fetch|download)|could not resolve", re.I)


def _finish(sc: Scanner, argv: list[str], comp: Path, run: Runner, timeout: int) -> tuple[str, Outcome | None]:
    try:
        rc, out, err = run(argv, comp, timeout)
    except subprocess.TimeoutExpired:
        return "incomplete", Outcome("incomplete", note=f"{sc.id} timed out after {timeout}s")
    except FileNotFoundError:
        return "tool_missing", None
    except OSError as exc:
        return "incomplete", Outcome("incomplete", note=f"{sc.id} could not run: {exc}")
    if rc not in sc.ok_codes:
        if sc.id == "osv-scanner" and _UNREACHABLE.search(f"{err}\n{out}"):
            return "incomplete", Outcome("incomplete", note="advisory database unreachable")
        return "incomplete", Outcome("incomplete", note=f"{sc.id} exited {rc}: {(err or out).strip()[:200]}")
    try:
        findings = sc.parse(out, rc)
        if isinstance(findings, Outcome):  # a parser that must say what its findings do not cover
            return findings.result, findings
    except ReadNothing as exc:
        return "incomplete", Outcome("incomplete", note=f"{sc.id} did not read its input: {exc}")
    except (Unreadable, AttributeError, TypeError, KeyError) as exc:
        return "incomplete", Outcome("incomplete", note=f"{sc.id} output unreadable: {exc}")
    return "complete", Outcome("complete", findings)


class Worktree:
    """A detached worktree at `sha`, removed on exit (also on failure)."""

    def __init__(self, repo: Path, sha: str):
        self.repo, self.sha, self.path = repo, sha, None
        self.links: list[Path] = []

    def __enter__(self) -> Path:
        base = tempfile.mkdtemp(prefix="gban-scan-")
        self.path = Path(base) / "wt"
        try:
            codemap._git(self.repo, "worktree", "add", "--detach", str(self.path), self.sha)
        except codemap.MapError as exc:
            shutil.rmtree(base, ignore_errors=True)
            self.path = None
            raise ScanError(f"worktree: {exc}") from exc
        return self.path

    def link_node_modules(self, comp_path: str) -> bool:
        """Symlink the source checkout's `<comp>/node_modules` into the worktree component.

        A fresh worktree never has node_modules, so knip could not resolve. Returns True when linked.
        """
        if self.path is None:
            return False
        src = self.repo / comp_path / "node_modules"
        dst = self.path / comp_path / "node_modules"
        if not src.is_dir() or not dst.parent.is_dir() or dst.is_symlink() or dst.exists():
            return False
        try:
            dst.symlink_to(src.resolve(), target_is_directory=True)
        except OSError:
            if os.name != "nt":
                return False
            try:  # unprivileged Windows cannot symlink; a directory junction needs no privilege
                import _winapi
                _winapi.CreateJunction(str(src.resolve()), str(dst))
            except (ImportError, OSError):
                return False
        self.links.append(dst)
        return True

    def __exit__(self, *exc) -> None:
        if self.path is None:
            return
        # Remove the links first so no cleanup step can ever follow them into the source checkout.
        for link in self.links:
            try:
                link.unlink()
            except OSError:
                try:  # a Windows directory symlink or junction is removed as a directory entry
                    os.rmdir(link)
                except OSError:
                    pass
        self.links = []
        try:
            codemap._git(self.repo, "worktree", "remove", "--force", str(self.path))
        except codemap.MapError:
            pass
        shutil.rmtree(self.path.parent, ignore_errors=True)
        try:
            codemap._git(self.repo, "worktree", "prune")
        except codemap.MapError:
            pass


#: The local empty reason: the server named due cells, but none in a category `gban scan` records.
NOTHING_PRODUCED_DUE = "nothing_gban_scan_produces_is_due"

EMPTY_REASON_WORDS = {
    "unmapped": "the project has no stack record, so there are no components to scan "
                "(run `gban stack map`)",
    "has_findings": "every due cell already holds findings at this sha; none is due a rescan",
    "coverage_not_computable": "the only cells left are coverage the server cannot compute",
    "all_clean_or_not_applicable": "every component is clean or not applicable at this sha",
    NOTHING_PRODUCED_DUE: "the only due categories are ones `gban scan` does not record "
                          "(tests, stub, coverage, work); every security, deadcode, "
                          "refactor, secrets, inventory, config and branch_protection cell is "
                          "current",
}


def empty_reason_words(reason: str | None) -> str:
    """The server's `empty_reason` for an empty `scans_due`, in words. Never blank (GRPH-2168)."""
    if not reason:
        return "the server named no components and gave no reason"
    return f"{EMPTY_REASON_WORDS.get(reason, reason)} ({reason})"


def components_from_server(call, sha: str) -> list[dict]:
    """Distinct Stack component paths, from the cells the server says it keys on."""
    return _components_and_reason(call, sha)[0]


def _components_and_reason(call, sha: str) -> tuple[list[dict], str | None]:
    """The components, and the server's `empty_reason` when it named none."""
    try:
        due = call("scans_due", {"head_sha": sha}, timeout=SCANS_DUE_TIMEOUT)
    except TimedOut:
        # One retry: the first call warms the server's cells.
        try:
            due = call("scans_due", {"head_sha": sha}, timeout=SCANS_DUE_TIMEOUT)
        except TimedOut as exc:
            raise ScanError(f"scans_due timed out after {exc.timeout:g}s (retried once)") from exc
    seen: dict[str, dict] = {}
    for row in due.get("due", []):
        if not row.get("path"):
            continue
        comp = seen.setdefault(row["path"], {"component": row.get("component"), "path": row["path"],
                                             "due": set()})
        cat = row.get("category")
        if cat is None:
            comp["due"] = None  # an older server names no category: every category is due
        elif comp["due"] is not None:
            comp["due"] |= {cat}
    # A component due only in categories another producer records is not due for us (GRPH-2169).
    picked = [c for c in seen.values() if due_categories(c)]
    if picked:
        return picked, None
    if seen:
        return [], NOTHING_PRODUCED_DUE
    return [], (due.get("empty_reason") or "")


def record(call, sha: str, row: dict, status: str, outcome: Outcome | None) -> None:
    sc: Scanner = row["scanner"]
    args = {"scanner_id": sc.id, "path": row["path"], "scanned_sha": sha, "category": sc.category,
            "result": status}
    if status == "complete":
        args["findings"] = outcome.findings
        if outcome.note:  # e.g. files semgrep only partially parsed (GRPH-2275)
            args["note"] = outcome.note
    elif outcome is not None:
        findings = list(outcome.findings)
        if status == "incomplete" and not findings:
            # The server refuses an incomplete record with no findings: name the failure in one.
            findings = [{"summary": f"{sc.id} did not finish: {outcome.note or 'no reason given'}",
                         "severity": "info"}]
        args["findings"] = findings
        args["note"] = outcome.note
    call("record_scan", args, timeout=RECORD_TIMEOUT)


def secrets_planned(components: list[dict]) -> bool:
    """True when the repository cell (`.`) is due for `secrets` (GRPH-3185)."""
    return any(c["path"] == scan_secrets.PATH and scan_secrets.CATEGORY in due_categories(c)
               for c in components)


def run_secrets(call, root: Path, sha: str, run: Runner, timeout: int, counts: dict,
                out: Callable[[str], None]) -> None:
    """One gitleaks record at `.`: its own row, independent of every other (GRPH-3185)."""
    result, _ = scan_secrets.scan(root, sha, call, run, timeout, RECORD_TIMEOUT)
    try:
        scan_secrets.record(call, sha, result, RECORD_TIMEOUT)
    except (codemap.MapError, TimedOut) as exc:
        counts["failed"] += 1
        out(f"{scan_secrets.PATH}\t{scan_secrets.SCANNER_ID}\trecord failed: {exc}")
        return
    counts["recorded"] += 1
    if result.status in ("tool_missing", "incomplete"):
        counts[result.status] += 1


def inventory_planned(components: list[dict]) -> bool:
    """True when the repository cell (`.`) is due for `inventory` (GRPH-3186)."""
    return any(c["path"] == scan_inventory.PATH and scan_inventory.CATEGORY in due_categories(c)
               for c in components)


def run_inventory(call, root: Path, sha: str, run: Runner, timeout: int, counts: dict,
                  out: Callable[[str], None]) -> None:
    """One syft record at `.`: its own row, independent of every other (GRPH-3186)."""
    result = scan_inventory.scan(root, run, timeout)
    try:
        scan_inventory.record(call, sha, result, RECORD_TIMEOUT)
    except (codemap.MapError, TimedOut) as exc:
        counts["failed"] += 1
        out(f"{scan_inventory.PATH}\t{scan_inventory.SCANNER_ID}\trecord failed: {exc}")
        return
    counts["recorded"] += 1
    if result.status in ("tool_missing", "incomplete"):
        counts[result.status] += 1


def config_planned(components: list[dict]) -> bool:
    """True when the repository cell (`.`) is due for `config` (GRPH-3187)."""
    return any(c["path"] == scan_config.PATH and scan_config.CATEGORY in due_categories(c)
               for c in components)


def run_config(call, root: Path, sha: str, run: Runner, timeout: int, counts: dict,
               out: Callable[[str], None]) -> None:
    """One checkov record at `.` with its three sub-results (GRPH-3187)."""
    result = scan_config.scan(root, run, timeout)
    try:
        scan_config.record(call, sha, result, RECORD_TIMEOUT)
    except (codemap.MapError, TimedOut) as exc:
        counts["failed"] += 1
        out(f"{scan_config.PATH}\t{scan_config.SCANNER_ID}\trecord failed: {exc}")
        return
    counts["recorded"] += 1
    if result.status in ("tool_missing", "incomplete"):
        counts[result.status] += 1


def branch_protection_planned(components: list[dict]) -> bool:
    """True when the repository cell (`.`) is due for `branch_protection` (GRPH-3188)."""
    return any(c["path"] == scan_branch_protection.PATH
               and scan_branch_protection.CATEGORY in due_categories(c) for c in components)


def run_branch_protection(call, sha: str, counts: dict, out: Callable[[str], None]) -> None:
    """Ask the box to read the remote's default-branch protection and record it (GRPH-3188)."""
    try:
        result = scan_branch_protection.scan(call, sha, RECORD_TIMEOUT)
    except (codemap.MapError, TimedOut) as exc:
        counts["failed"] += 1
        out(f"{scan_branch_protection.PATH}\t{scan_branch_protection.SCANNER_ID}\t"
            f"record failed: {exc}")
        return
    counts["recorded"] += 1
    if result.status in ("tool_missing", "incomplete"):
        counts[result.status] += 1
        out(f"{scan_branch_protection.PATH}\t{scan_branch_protection.SCANNER_ID}\t"
            f"{result.status}: {result.reason}")


def retire_unplanned(call, sha: str, components: list[dict], rows: list[dict],
                     out: Callable[[str], None], gaps: list[dict] = ()) -> int:
    """Retire each scanner with a current row at a component path that no longer applies there.

    `rows`/`gaps` are every scanner and gap that applies, not only the due ones: a scanner
    skipped because its category is current keeps its row (GRPH-2169).

    A scanner that no longer applies (a component dropped Python, a scanner left SCANNERS)
    would otherwise hold the cell at its last row forever (GRPH-1846). A planned scanner that
    failed is never retired: it is in `rows`, whatever its outcome. Only scanners in
    SCANNERS are retired; another producer's row (stubscan) is left alone (GRPH-1851).
    """
    planned = {(r["path"], r["scanner"].id) for r in rows}
    planned |= {(g["path"], gap_scanner_id(g["category"])) for g in gaps}
    own = {sc.id for sc in SCANNERS}  # another producer's rows are never ours to retire
    retired = 0
    for comp in components:
        path = comp["path"]
        try:
            status = call("scan_status", {"path": path, "head_sha": sha}, timeout=RECORD_TIMEOUT)
            seen: set[str] = set()
            for s in status.get("scans", []):
                sid = s.get("scanner_id")
                if (sid and sid.startswith(GAP_PREFIX) and s.get("current") and sid not in seen
                        and (path, sid) not in planned and s.get("scan_id")):
                    # The server retires only SCANNERS ids: a closed gap is re-recorded
                    # not_applicable at this sha every run, so it neither blocks nor goes stale.
                    seen.add(sid)
                    args = {"scanner_id": sid, "path": path, "scanned_sha": sha,
                            "result": "not_applicable",
                            "note": f"every ecosystem in {path} has a {sid[len(GAP_PREFIX):]} scanner"}
                    if s.get("category"):
                        args["category"] = s["category"]
                    call("record_scan", args, timeout=RECORD_TIMEOUT)
                    out(f"{path}\t{sid}\tnot_applicable")
                    continue
                if (not s.get("current") or not sid or sid in seen or (path, sid) in planned
                        or sid not in own
                        or s.get("result") == "retired" or not s.get("scan_id")):
                    continue
                seen.add(sid)
                args = {"scanner_id": sid, "path": path, "scanned_sha": sha,
                        "result": "retired", "note": f"{sid} no longer applies to {path}"}
                if s.get("category"):
                    args["category"] = s["category"]
                call("record_scan", args, timeout=RECORD_TIMEOUT)
                retired += 1
                out(f"{path}\t{sid}\tretired")
        except (codemap.MapError, TimedOut) as exc:
            out(f"{path}\tretire check failed: {exc}")
    return retired


def _owner_name(normalized: str) -> str:
    """`owner/name` of a `host/owner/name` remote: the host is dropped, so an ssh alias
    (`github.com-work`) or an https remote of the same repo still match."""
    return normalized.split("/", 1)[1] if "/" in normalized else normalized


def origin_remote(repo: Path) -> str:
    """The checkout's origin URL, normalized (`host/owner/name`). "" when there is none."""
    from gban.setup import normalize_remote  # setup pulls in the rest of the CLI; only this needs it
    try:
        return normalize_remote(codemap._git(repo, "remote", "get-url", "origin").decode())
    except codemap.MapError:
        return ""


def _note(text: str) -> None:
    output.progress(text, sys.stdout)


def check_repo(repo: Path, call, *, project_named: bool = False,
               out: Callable[[str], None] = _note) -> None:
    """Refuse to scan a checkout that is not the configured project's repository (GRPH-2167).

    The plan comes from the project's `scans_due`, not from the repo, so scanning another
    codebase would record its `backend/` as this project's component. A `--project` named for
    this run is the person saying the pairing is right, and it is let through with a note.
    A project with no `repo_url` cannot be checked: the scan goes ahead and says so.
    """
    ctx = call("get_context", {}, timeout=RECORD_TIMEOUT)
    project = ctx.get("project_id") or "the configured project"
    want = (ctx.get("repo_url") or "").strip().lower()
    if not want:
        why = ("the server does not report repo_url" if "repo_url" not in ctx
               else "the project has no repo_url")
        out(f"could not confirm {repo} belongs to project {project}: {why}")
        return
    have = origin_remote(repo)
    if have and _owner_name(have) == _owner_name(want):
        return
    seen = f"origin {have}" if have else "no origin remote"
    if project_named:
        out(f"{repo} has {seen}, not project {project}'s {want}; scanning it anyway because "
            f"--project was named")
        return
    raise ScanError(f"{repo} has {seen}, but project {project} is {want}: refusing to scan "
                    f"another repository onto it. Pass --project to scan it there anyway.")


def run_scan(repo: Path, sha: str | None, call, *, dry_run: bool = False, run: Runner = run_process,
             timeout: int = DEFAULT_TIMEOUT, out: Callable[[str], None] = _note,
             project_named: bool = False) -> dict:
    """Plan and run every scanner at `sha`. Returns counts; raises ScanError/MapError when components or the worktree fail."""
    check_repo(repo, call, project_named=project_named, out=out)
    if sha:
        target = codemap.head(repo, sha)
    else:
        _, target = codemap.default_target(repo)
    try:
        components, empty_reason = _components_and_reason(call, target)
    except codemap.MapError as exc:
        raise ScanError(f"server: {exc}") from exc
    counts = {"recorded": 0, "tool_missing": 0, "incomplete": 0, "failed": 0, "sha": target}
    if not components:
        # Nothing planned is not success: say why, and let the caller refuse (GRPH-2168).
        counts["empty_reason"] = empty_reason or ""
        if dry_run:
            counts["dry_run"] = True
        return counts
    wt = Worktree(repo, target)
    with wt as root:
        for comp in components:
            wt.link_node_modules(comp["path"])
        rows = plan(root, components)
        gaps = plan_gaps(root, components)
        secrets_due = secrets_planned(components)
        inventory_due = inventory_planned(components)
        config_due = config_planned(components)
        branch_protection_due = branch_protection_planned(components)
        # The retire pass keeps every scanner and gap that still applies, due or current:
        # a scanner skipped because its category is current is not retired (GRPH-2169).
        keep_rows = applicable(root, components)
        keep_gaps = plan_gaps(root, components, only_due=False)
        if dry_run:
            for r in rows:
                state = "installed, no lockfile" if r.get("no_lockfile") else \
                    "installed" if r["installed"] else "not installed"
                out(f"{r['path']}\t{r['scanner'].id}\t{state}")
            for g in gaps:
                out(f"{g['path']}\t{gap_scanner_id(g['category'])}\tno scanner for {', '.join(g['ecosystems'])}")
            if secrets_due:
                state = "installed" if scan_secrets.installed() else "not installed"
                out(f"{scan_secrets.PATH}\t{scan_secrets.SCANNER_ID}\t{state}")
            if inventory_due:
                state = "installed" if scan_inventory.installed() else "not installed"
                out(f"{scan_inventory.PATH}\t{scan_inventory.SCANNER_ID}\t{state}")
            if config_due:
                state = "installed" if scan_config.installed() else "not installed"
                out(f"{scan_config.PATH}\t{scan_config.SCANNER_ID}\t{state}")
            if branch_protection_due:
                out(f"{scan_branch_protection.PATH}\t{scan_branch_protection.SCANNER_ID}\t"
                    "read by the box")
            return {**counts, "dry_run": True}
        for r in rows:
            status, outcome = execute(r["scanner"], root / r["path"], run, timeout)
            try:
                record(call, target, r, status, outcome)
            except codemap.MapError as exc:
                # One refused row never stops the rest: every row is independent.
                counts["failed"] += 1
                out(f"{r['path']}\t{r['scanner'].id}\trecord failed: {exc}")
                continue
            counts["recorded"] += 1
            if status in ("tool_missing", "incomplete"):
                counts[status] += 1
        for g in gaps:
            try:
                record_gap(call, target, g)
            except codemap.MapError as exc:
                counts["failed"] += 1
                out(f"{g['path']}\t{gap_scanner_id(g['category'])}\trecord failed: {exc}")
                continue
            counts["recorded"] += 1
            counts["tool_missing"] += 1
        if secrets_due:
            run_secrets(call, root, target, run, timeout, counts, out)
        if inventory_due:
            run_inventory(call, root, target, run, timeout, counts, out)
        if config_due:
            run_config(call, root, target, run, timeout, counts, out)
        if branch_protection_due:
            run_branch_protection(call, target, counts, out)
        counts["retired"] = retire_unplanned(call, target, components, keep_rows, out, keep_gaps)
    return counts
