"""The `inventory` scanner (GRPH-3186, P152 S2): syft over the checkout, with licences.

The tool is syft (https://github.com/anchore/syft, v1.0 or later for `syft scan` and its
`syft-json` output). The operator installs it; nothing here bundles it. One record per run,
at the repository cell (`.`), under scanner id `syft`, category `inventory`.

What a run reads: `syft scan dir:<checkout> -o syft-json=<file>`, every package syft's own
catalogers find in the checkout at the scanned commit (lockfiles and manifests, so transitive
dependencies are included). `node_modules` directories are excluded: `gban scan` links the
main checkout's installed packages into its worktree, and they describe that install, not
the scanned commit.

What a record carries: the components (`type`, `name`, `version`, `licences`) go to the box
with the complete record, which keeps them as the project's downloadable inventory and
derives the totals and findings (see `backend/app/services/scan_inventory.py`). A component
is a unique type, name and version. A syft type this module does not know is still sent and
counted, and named in the note. An entry with no version is sent with an empty one. An entry
with no name makes the run `incomplete`: nothing is dropped silently.

Builder's choices (recorded on the item): a licence is any non-empty `value` (or
`spdxExpression`) syft reports for a package, or a plain string from an older syft. A package
syft reports no licence for is a component with no licence recorded.

Absence is not clean: syft not installed is `tool_missing`; a run that exited non-zero, timed
out or wrote a report that cannot be read is `incomplete` and leaves the box's kept inventory
in place. The tool's own output is never quoted into a record, a log line or an error.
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

SCANNER_ID = "syft"
CATEGORY = "inventory"
PATH = "."
EXCLUDES = ("./**/node_modules/**",)
#: syft package types this module knows (syft `pkg.Type`). Others are counted and named.
KNOWN_TYPES = frozenset({
    "alpm", "apk", "binary", "bitnami", "cocoapods", "conan", "dart-pub", "deb", "dotnet",
    "erlang-otp", "gem", "github-action", "github-action-workflow", "go-module", "graalvm-native-image",
    "hackage", "hex", "java-archive", "jenkins-plugin", "kb", "linux-kernel",
    "linux-kernel-module", "lua-rocks", "nix", "npm", "opam", "php-composer", "php-pear",
    "php-pecl", "portage", "python", "R-package", "rpm", "rust-crate", "swift", "swiplpack",
    "terraform", "wordpress-plugin",
})
_VERSION = re.compile(r"\bv?(\d+\.\d+\.\d+)\b")

Runner = Callable[[list[str], Path, int], "tuple[int, str, str]"]


class Unreadable(Exception):
    """syft ran but what it wrote cannot be read. Never quotes the output."""


class _Failed(Exception):
    pass


@dataclass
class Result:
    status: str  # complete | incomplete | tool_missing
    components: list[dict] = field(default_factory=list)
    note: str = ""
    version: str = ""


def installed() -> bool:
    return shutil.which(SCANNER_ID) is not None


def version(run: Runner, cwd: Path, timeout: int) -> str:
    rc, out, _err = run([SCANNER_ID, "version"], cwd, timeout)
    m = _VERSION.search(out or "")
    if rc != 0 or not m:
        raise Unreadable("syft version printed no version")
    return m.group(1)


def _licences(raw: object, i: int) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise Unreadable(f"syft report artifact {i} has licenses that are not a list")
    out = []
    for lic in raw:
        if isinstance(lic, str):
            val = lic
        elif isinstance(lic, dict):
            val = lic.get("value") or lic.get("spdxExpression") or ""
            if not isinstance(val, str):
                raise Unreadable(f"syft report artifact {i} has a licence that is not text")
        else:
            raise Unreadable(f"syft report artifact {i} has a licence that is not text")
        if val.strip():
            out.append(val.strip())
    return out


def parse(data: object) -> tuple[list[dict], list[str]]:
    """(components, unrecognised types) from a syft-json report. Raises Unreadable for a
    report that is not one, or for an entry with no name (the run is then incomplete)."""
    if not isinstance(data, dict) or not isinstance(data.get("artifacts"), list):
        raise Unreadable("syft report has no artifacts list")
    components, odd = [], set()
    for i, a in enumerate(data["artifacts"]):
        if not isinstance(a, dict):
            raise Unreadable(f"syft report artifact {i} is not an object")
        name = a.get("name")
        if not isinstance(name, str) or not name.strip():
            raise Unreadable(f"syft report artifact {i} has no name")
        kind = a.get("type")
        kind = kind.strip() if isinstance(kind, str) and kind.strip() else "unknown"
        ver = a.get("version")
        ver = ver.strip() if isinstance(ver, str) else ""
        if kind not in KNOWN_TYPES:
            odd.add(kind)
        components.append({"type": kind, "name": name.strip(), "version": ver,
                           "licences": _licences(a.get("licenses"), i)})
    return components, sorted(odd)


def _report(run: Runner, root: Path, timeout: int) -> object:
    with tempfile.TemporaryDirectory(prefix="gban-syft-") as tmp:
        out = Path(tmp) / "sbom.json"
        argv = [SCANNER_ID, "scan", f"dir:{root}", "-q", "-o", f"syft-json={out}"]
        for pattern in EXCLUDES:
            argv += ["--exclude", pattern]
        rc, _stdout, _stderr = run(argv, root, timeout)
        if rc != 0:
            raise _Failed(f"syft exited {rc}")
        try:
            return json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Unreadable(f"syft wrote no readable report ({type(exc).__name__})") from exc


def scan(root: Path, run: Runner, timeout: int) -> Result:
    """Run syft in the worktree `root`. Complete only when it exited 0 and its report parsed."""
    if not installed():
        return Result("tool_missing", note="syft is not installed")
    try:
        ver = version(run, root, timeout)
        components, odd = parse(_report(run, root, timeout))
    except subprocess.TimeoutExpired:
        return Result("incomplete", note=f"syft timed out after {timeout}s")
    except FileNotFoundError:
        return Result("tool_missing", note="syft is not installed")
    except (Unreadable, _Failed) as exc:
        return Result("incomplete", note=str(exc))
    except OSError as exc:
        return Result("incomplete", note=f"syft could not run ({type(exc).__name__})")
    unique = {(c["type"], c["name"], c["version"]) for c in components}
    note = f"{len(components)} package entr{'y' if len(components) == 1 else 'ies'} read, " \
           f"{len(unique)} unique component(s)"
    if odd:
        note += f"; counted under a type this scanner does not recognise: {', '.join(odd)}"
    return Result("complete", components, note, ver)


def record(call, sha: str, result: Result, timeout: float) -> dict:
    args = {"scanner_id": SCANNER_ID, "path": PATH, "scanned_sha": sha, "category": CATEGORY,
            "result": result.status, "note": result.note}
    if result.version:
        args["scanner_version"] = result.version
    if result.status == "complete":
        args["inventory"] = {"tool": SCANNER_ID, "tool_version": result.version,
                             "components": result.components}
    elif result.status == "incomplete":
        # The server refuses an incomplete record with no findings: name the failure in one.
        args["findings"] = [{"summary": f"syft did not finish: {result.note}", "severity": "info"}]
    return call("record_scan", args, timeout=timeout)

