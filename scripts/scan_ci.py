#!/usr/bin/env python3
"""Run the security scanners at a pull request's head and attest `scans_clean` (GRPH-P57 S3).

A release merge (GRPH-P57 D6) requires a passing `scans_clean` naming the PR head. This is
the only writer of that predicate, and it attests ONLY from output this process produced:

- it recomputes which components the diff touches, every run, from
  `git diff --name-status <merge-base>..<head>` — nothing is cached from an earlier run, so a
  rebase that brings a component in brings its scan in too;
- it runs each mapped tool on the WHOLE component root, never on the changed files, so a
  vulnerable pin in an untouched lockfile is still seen;
- it asks every tool for JSON and parses it. Exit codes are never read as the verdict:
  `pip-audit`, `bandit` and `npm audit` all exit nonzero when they find something, and a
  network timeout exits nonzero too.

Every required (tool, component) lands in exactly one of four states, and the three failures
are different strings because they ask different people for different things:

- **never-run** — no output, a crash, a timeout, unparseable output, a diff that could not be
  computed, or a file no component covers. "Run it again" or "map the file".
- **failed check** — parseable output with findings. "Fix the code".
- **stale** — the checkout is not `pull_request.head.sha` (GitHub's default PR checkout is the
  merge commit). "This run scanned something else".
- **clean** — parseable output, no findings.

`scans_clean` passes only when every required tool on every touched component is clean. It is
posted on its OWN receipt (`attest_ci.receipt`), never beside `suite_green`, and with
`head_commit` on every run, pass or fail, so an older pass stops covering a head that failed.
A read timeout, a connection reset, a connect-time URLError (connection refused,
GRPH-2783), or an HTTP 502/503/504 on that post is retried, then reported as an
attestation failure. It is not an uncaught traceback, and it is not a scan finding. A
timeout whose receipt is already on the item — the write committed and the response never
arrived — is not a failure (GRPH-1784). A timeout when the item has no such receipt still
fails, and the message says the scans were clean. A connection refused never reached the
box, so it is not confirmed that way: the job stays red once the attempts are spent. Each
502/503/504 answer is followed by that same receipt read before any retry, so a write the
gateway committed is not posted twice; every other HTTP status stays fatal (GRPH-2676).

The scan rows are also recorded (`record_scan`, explicit `category`) so the Stack overlay can
show them. The attestation never depends on those rows: a failed post is logged and changes
nothing, and nothing here ever READS the ledger's scan cells — a clean row some other
credential wrote is not evidence this run checked anything.

    GRAPHBAN_URL=... GRAPHBAN_GATE_KEY=... python scripts/scan_ci.py \
        --base "$BASE_SHA" --head "$HEAD_SHA" --branch "$REF" --title "$PR_TITLE" --body "$PR_BODY"

The separate --fleet-plan mode prints a proposed set of backend test files for a shadow
comparison. It runs no scans or tests and writes no attestation. Required CI stays in force.

The backend selection (GRPH-3610) has its own modes, none of which scans or attests:
--backend-plan prints the tests a diff selects, --backend-history replays that on recent
commits, and --map-due, --shard-map and --record-map are the three steps of
`.github/workflows/backend-test-map.yml`, which records the file->tests map the plan reads.
"""
from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
from dataclasses import dataclass, field

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import attest_ci  # noqa: E402

PREDICATE = "scans_clean"

#: Component prefixes — `COMPONENT_PATHS` in backend/app/services/scans.py. Repeated rather
#: than imported because this runs on a bare `python3` with no backend installed;
#: `test_scan_ci` asserts the two agree.
COMPONENTS = ("web/", "backend/", "fleet/", "cli/")

#: Which security tools run on which component (PRD D3). Only these run — not all six. A new
#: component or tool is a code change here, never a config file: an editable list is how a
#: tool that checks nothing gets declared as security.
TOOLS: dict[str, tuple[str, ...]] = {
    "backend/": ("pip-audit", "bandit"),
    "fleet/": ("pip-audit", "bandit"),
    "cli/": ("pip-audit", "bandit"),
    "web/": ("npm-audit",),
}

#: Files outside the four prefixes that touch a component, mirroring CI's `paths-filter`
#: (`.github/workflows/ci.yml`, the `backend`, `fleet` and `cli` filters). Shared with the tests on purpose.
MAPPED: tuple[tuple[str, str], ...] = (
    (".github/workflows/ci.yml", "backend/"),
    # Runs shell on our self-hosted runners; scanned like ci.yml (docs/ci-runners.md).
    (".github/workflows/stale-base.yml", "backend/"),
    # Records the backend test map on our runners; test_ci_shape.py reads it (GRPH-3610).
    (".github/workflows/backend-test-map.yml", "backend/"),
    # Same self-hosted merge-and-call path as stale-base; scanned with ci.yml.
    (".github/workflows/group-trial.yml", "backend/"),
    # The release workflows run scripts/graphban_release.py (GRPH-2518) — scanned with it.
    (".github/workflows/release-*.yml", "backend/"),
    ("scripts/**", "backend/"),
    ("docs/**", "backend/"),
    ("AGENTS.md", "backend/"),
    # Cursor hook scripts: Python the backend suite runs (test_cursor_hooks).
    (".cursor/hooks/**", "backend/"),
    # The hook wiring test_cursor_hooks reads: Cursor's event map and Grok's matcher groups.
    (".cursor/hooks.json", "backend/"),
    (".grok/hooks/**", "backend/"),
    # GRPH-2967: the lint config CI's `changes` job runs ruff with; test_ci_shape reads it.
    ("ruff.toml", "backend/"),
    # GRPH-2991: the commands gbfleet runs in a child's worktree. The fleet suite reads it
    # (test_worktree_setup), so CI's `fleet` filter names it too.
    (".gbagent.toml", "fleet/"),
    # GRPH-3510: what `gban scan` skips here. The cli suite reads it (test_scan_config), so CI's
    # `cli` filter names it too.
    (".checkov.yaml", "cli/"),
)

#: Files that touch nothing. Anything else outside the prefixes is never-run "no component
#: covers <path>", so a new code directory blocks the release until it is mapped instead of
#: passing unscanned. Hardcoded beside `TOOLS`, for the same reason.
NOT_CODE: tuple[str, ...] = (
    "*.md",  # outside docs/ — `docs/**` and AGENTS.md are matched by MAPPED first
    # Editor-agent instructions generated from AGENTS.md by scripts/gen_subagents.py: prose in
    # another wrapper, like the `.claude/agents/*.md` files `*.md` already covers.
    ".codex/agents/*.toml", ".cursor/rules/*.mdc",
    ".gitignore", "*/.gitignore",
    ".gitattributes", "*/.gitattributes",
    ".editorconfig",
    ".gbfleet/servers",  # MCP server names for gbfleet drains, not code
    "docker-compose.yml",  # deployment wiring (service env/ports), not scanned code
    "start.sh",  # deployment wiring (launcher script), not scanned code
    ".env.example",  # the Compose .env template (commented settings), not scanned code
    "LICENSE", "LICENSE.*", "COPYING", "NOTICE",
)

#: Seconds before a tool counts as hung. A timeout is never-run, never clean.
TOOL_TIMEOUT = 900.0

NEVER_RUN, FAILED, STALE, CLEAN = "never-run", "failed check", "stale", "clean"


class DiffError(RuntimeError):
    """The touched set could not be computed. Never-run, with its own detail."""


@dataclass
class Touched:
    #: prefix -> files that made it count (a file outside the prefix shows as the reason).
    components: dict[str, list[str]] = field(default_factory=dict)
    #: Files outside every prefix that no mapping and no not-code rule covers.
    uncovered: list[str] = field(default_factory=list)
    #: Every file considered, in diff order.
    considered: list[str] = field(default_factory=list)

    def describe(self) -> str:
        if not self.components:
            return f"none (considered: {', '.join(self.considered) or 'no files'})"
        parts = []
        for prefix in COMPONENTS:
            files = self.components.get(prefix)
            if files is None:
                continue
            via = [f for f in files if not f.startswith(prefix)]
            direct = [f for f in files if f.startswith(prefix)]
            parts.append(prefix if direct or not via else f"{prefix} (via {', '.join(via)})")
        return ", ".join(parts)


@dataclass
class Result:
    tool: str
    prefix: str
    state: str
    reason: str = ""
    findings: list[dict] = field(default_factory=list)

    def line(self) -> str:
        head = " ".join(x for x in (self.state, self.tool, self.prefix) if x)
        return f"{head}: {self.reason}" if self.reason else head


# ---- the diff ---------------------------------------------------------------------------

def _git(repo: pathlib.Path, *args: str) -> str:
    try:
        out = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                             timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DiffError(f"git {' '.join(args)}: {e}") from e
    if out.returncode != 0:
        raise DiffError(f"git {' '.join(args)}: {_tail(out.stderr or out.stdout)}")
    return out.stdout


def changed_files(repo: pathlib.Path, base: str, head: str) -> list[str]:
    """Every path the diff names, both sides of a rename or copy, deletions included.

    `--name-status` rather than `--name-only` because a rename's OLD side is a real change to
    the component it left — and a deletion-only PR (a removed lockfile pin, a removed check) is
    a change that still needs the component scanned.
    """
    if not base or not head:
        raise DiffError("no base or head commit given")
    merge_base = _git(repo, "merge-base", base, head).strip()
    raw = _git(repo, "diff", "--name-status", "-M", "-z", f"{merge_base}..{head}")
    fields = raw.split("\0")
    out: list[str] = []
    i = 0
    while i < len(fields):
        status = fields[i]
        if not status:
            i += 1
            continue
        n = 2 if status[0] in "RC" else 1
        for path in fields[i + 1:i + 1 + n]:
            if path and path not in out:
                out.append(path)
        i += 1 + n
    return out


def touched(files: list[str]) -> Touched:
    """Which components `files` touch, and why. Prefix match, no exclusion for tests."""
    t = Touched(considered=list(files))
    for path in files:
        prefix = next((p for p in COMPONENTS if path.startswith(p)), None)
        if prefix is None:
            prefix = next((p for pat, p in MAPPED if fnmatch.fnmatch(path, pat)), None)
        if prefix is not None:
            t.components.setdefault(prefix, []).append(path)
        elif not any(fnmatch.fnmatch(path, pat) for pat in NOT_CODE):
            t.uncovered.append(path)
    return t


# ---- fleet-only shadow comparison (GRPH-2952) -------------------------------------------

# The MCP snapshot reads all Python sources. The four runtime readers import the checkout's
# supervisor/client, scheduler, touchpoints and start-up preflight respectively. Include them for the whole package
# so moving an import, including a lazy import, cannot silently narrow the selection.
_RUNTIME = ("fleet_observations", "reservation_shrink", "glob_collides_by_match",
            "prd_key_observation_probe")
_SOURCE = ("mcp_contract_snapshot", *_RUNTIME)
# Reads every gbfleet source file for the fixed words a drain notice sends (GRPH-3534).
_GBFLEET = (*_SOURCE, "prd_key_machine_notices")
# A real `search_items` row through the drain's group trial (GRPH-3612). Named on every
# file whose functions that test runs, measured by profiling it.
_GROUP_TRIAL = ("group_trial_search_row",)
FLEET_READERS = {
    "fleet/src/gbfleet/*.py": (*_GBFLEET, "fleet_blocker_contract"),
    "fleet/src/gbfleet/adapters/*.py": _GBFLEET,
    "fleet/src/gbfleet/bench/*.py": _GBFLEET,
    "fleet/src/gbagent/*.py": _SOURCE,
    # Additional direct readers. A path takes the union of every matching row.
    "fleet/src/gbfleet/block.py": ("blocks",),
    "fleet/src/gbfleet/until.py": ("runs", "runs_lifecycle"),
    # `outside_review`: the watcher's seat and seat-key mint against the real server (GRPH-3053).
    # `rulings`: the ruling-wanted watcher's whole start against the real server (GRPH-3110).
    # `red_hold_bounce`: the real server's held row through the drain's CI gate (GRPH-3211).
    # `arbiter_model`: the server's grant-harness copy against the watcher's (GRPH-3428).
    "fleet/src/gbfleet/watcher.py": ("deploy_docs", "outside_review", "rulings",
                                     "red_hold_bounce", "arbiter_model"),
    "fleet/src/gbfleet/until_merge.py": ("red_hold_bounce", *_GROUP_TRIAL),
    "fleet/src/gbfleet/until_review.py": ("red_hold_bounce",),
    # `until_merge.trial_cycle` plans with the scheduler, replays heads through worktree's
    # git calls (which take their credentials from the two token modules) and reads the
    # sign-off adapter's name from propose (GRPH-3612).
    "fleet/src/gbfleet/scheduler.py": _GROUP_TRIAL,
    "fleet/src/gbfleet/worktree.py": _GROUP_TRIAL,
    "fleet/src/gbfleet/propose.py": _GROUP_TRIAL,
    "fleet/src/gbfleet/github_token.py": _GROUP_TRIAL,
    "fleet/src/gbfleet/gitlab_remote.py": _GROUP_TRIAL,
    "fleet/src/gbagent/coord.py": ("agent_calls",),
    # A review-seat key's start-up through the real supervisor, client and seat (GRPH-3087).
    "fleet/src/gbfleet/supervisor.py": ("review_seat_key", "item_kind"),
    "fleet/src/gbfleet/client.py": ("review_seat_key", "outside_review", "rulings", "item_kind"),
    "fleet/src/gbfleet/seat.py": ("review_seat_key",),
    # The box's mirrored matrix, release stamp, version and locked test dependencies.
    "fleet/src/gbfleet/matrix.toml": ("fleet_matrix", *_RUNTIME),
    "fleet/src/gbfleet/server_compat.py": ("graphban_release",),
    "fleet/pyproject.toml": ("mcp_contract_snapshot", "release_cut", "ci_shape",
                             "graphban_release"),
    "fleet/uv.lock": ("ci_shape", "graphban_release"),
    # Already exercised by the fleet job. A test-only diff has no backend run to compare.
    "fleet/tests/test_*.py": (),
}

# Drift guard for new readers using the repo's import, Path and release-helper idioms.
# This is deliberately conservative. A match is a reason to inspect a new consumer, never
# proof that an arbitrary new input has no readers.
_FLEET_READ = re.compile(
    r"""^\s*(?:from|import)\s+gb(?:fleet|agent)\b|import_module\(\s*["']gb(?:fleet|agent)\b"""
    r"""|(?:/\s*|\b(?:Path|open|joinpath)\(\s*)["']fleet(?:/|["']\s*/\s*["'](?:src|pyproject|uv\.lock))"""
    r"""|\b(?:REPO|ROOT)\s*/\s*rel\.(?:FLEET|SERVER_COMPAT)""", re.MULTILINE)


def _full_plan(reason: str) -> dict:
    return {"mode": "full", "tests": [], "reasons": [reason], "cost": "unmeasured"}


def fleet_plan(repo: pathlib.Path, files: list[str]) -> dict:
    """Propose only known, fleet-only diffs. Planning never counts as a timed execution."""
    changes = touched(files)
    fleet = changes.components.get("fleet/", [])
    tests: set[str] = set()
    reasons = []
    for path in changes.considered:  # includes non-code and both sides of renames
        if path not in fleet:
            return _full_plan(f"outside fleet: {path}")
        # fnmatch '*' crosses slashes. A new subpackage is an unknown input.
        matches = [readers for pattern, readers in FLEET_READERS.items()
                   if pattern.count("/") == path.count("/") and fnmatch.fnmatchcase(path, pattern)]
        if not matches:
            return _full_plan(f"unclassified fleet input: {path}")
        readers = sorted({name for row in matches for name in row})
        tests.update(f"backend/tests/test_{name}.py" for name in readers)
        reasons.append(f"{path} -> {', '.join(readers) or 'fleet suite'}")
    if not tests:
        return _full_plan("no backend comparison for these changes: " + (", ".join(files) or "empty diff"))

    declared = {f"backend/tests/test_{name}.py" for row in FLEET_READERS.values() for name in row}
    for test in sorted(declared):
        if not (repo / test).is_file():
            return _full_plan(f"missing fleet reader: {test}")
    try:
        for test in (repo / "backend/tests").rglob("*.py"):
            name = test.relative_to(repo).as_posix()
            if name not in declared and _FLEET_READ.search(test.read_text(encoding="utf-8")):
                return _full_plan(f"unmapped fleet reader: {name}")
    except (OSError, UnicodeError) as e:
        return _full_plan(f"cannot check fleet readers: {e}")
    return {"mode": "shadow", "tests": sorted(tests), "reasons": reasons, "cost": "unmeasured"}


def fleet_diff_plan(repo: pathlib.Path, *, base: str, head: str) -> dict:
    try:
        if _git(repo, "rev-parse", "HEAD").strip() != head:
            return _full_plan(f"checkout does not match head {head}")
        return fleet_plan(repo, changed_files(repo, base, head))
    except DiffError as e:
        return _full_plan(f"diff not computed: {e}")


# ---- backend selection (GRPH-3610, spec GRPH-P172) --------------------------------------
# Selection only. It does not change which tests a PR runs; the full run on the group still
# catches a miss before anything merges.

BACKEND_ENGINES = ["sqlite", "postgres"]
MAP_MAX_AGE_DAYS = 7
# A test that walks a list of everything. `PROJECT_GUARD_FILES` in conftest must name it.
# Routes, tables, migrations, tools, locks, docs and generated files — the kinds GRPH-P172
# names. A new test of any of those kinds that lacks the marker fails `unmarked_guards`.
GUARD_SHAPE = re.compile(
    r"for \w+ in [^:]*\.routes\b|\.routes\)|sorted_tables|for \w+ in [^:]*metadata\.tables"
    r"|\.metadata\.tables\b.*(?:for|sorted|set\()|versions.*(?:glob|iterdir)"
    r"|for \w+ in TOOLS\b|LIVE_TOOL_COUNT|TOOL_HANDLERS"
    r"|uv\.lock"
    r"|docs/completeness-baseline|Path\([\"']docs[\"']\)|[\"']docs[\"']\s*/"
    r"|docs\.glob|docs.*(?:listdir|iterdir|rglob)"
    r"|gen_playbooks\.py|gen_subagents\.py")
_FULL_RULES = (  # (rule, predicate on a repo path)
    ("migration", lambda p: p.startswith("backend/alembic/") or p == "backend/alembic.ini"),
    ("dependencies", lambda p: pathlib.PurePosixPath(p).name in (
        "pyproject.toml", "uv.lock", "package.json", "package-lock.json")),
    ("shared test setup", lambda p: p.startswith("backend/tests/")
        and not pathlib.PurePosixPath(p).name.startswith("test_")),
    ("selection", lambda p: p in ("scripts/scan_ci.py", "backend/tests/test_scan_ci.py")),
    ("ci workflow", lambda p: p.startswith(".github/workflows/")),
)


def _backend_full(rule: str, detail: str) -> dict:
    return {"mode": "full", "rule": rule, "tests": [], "reasons": [f"{rule}: {detail}"]}


def guard_files(repo: pathlib.Path) -> set[str]:
    """`PROJECT_GUARD_FILES` read from conftest.py as a literal, no import."""
    tree = ast.parse((repo / "backend/tests/conftest.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "PROJECT_GUARD_FILES" for t in node.targets):
            return set(ast.literal_eval(node.value.args[0])) if node.value.args else set()
    raise DiffError("PROJECT_GUARD_FILES not found in backend/tests/conftest.py")


def unmarked_guards(repo: pathlib.Path) -> list[str]:
    """Project-wide-shaped test files the guard marker does not cover."""
    marked = guard_files(repo)
    return sorted(
        t.name for t in (repo / "backend/tests").glob("test_*.py")
        if t.name not in marked and t.name != "test_scan_ci.py" and GUARD_SHAPE.search(t.read_text(encoding="utf-8")))


def _module_name(rel: str) -> str:
    parts = pathlib.PurePosixPath(rel).with_suffix("").parts[1:]  # drop 'backend'
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def import_graph(repo: pathlib.Path) -> dict[str, set[str]]:
    """file -> repo files it imports (any import, lazy ones included), for app and tests."""
    files = {}
    for sub in ("app", "tests"):
        for f in (repo / "backend" / sub).rglob("*.py"):
            rel = f.relative_to(repo).as_posix()
            files[_module_name(rel)] = rel
    graph: dict[str, set[str]] = {}
    for mod, rel in files.items():
        try:
            tree = ast.parse((repo / rel).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, SyntaxError):
            graph[rel] = set()
            continue
        pkg = mod if rel.endswith("__init__.py") else mod.rpartition(".")[0]
        names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    up = pkg.split(".")
                    up = up[:len(up) - (node.level - 1)]
                    base = ".".join([*up, *([base] if base else [])])
                names.add(base)
                names.update(f"{base}.{a.name}" for a in node.names)
        graph[rel] = {files[n] for n in names if n in files and files[n] != rel}
    return graph


def importers(graph: dict[str, set[str]], target: str) -> set[str]:
    """Every file that reaches `target` through imports, however many modules apart."""
    reverse: dict[str, set[str]] = {}
    for src, dsts in graph.items():
        for d in dsts:
            reverse.setdefault(d, set()).add(src)
    seen: set[str] = set()
    todo = [target]
    while todo:
        for src in reverse.get(todo.pop(), ()):
            if src not in seen:
                seen.add(src)
                todo.append(src)
    return seen


# pytest-cov `--cov-context=test` writes `tests/test_foo.py::test_bar|setup` (and `|run`,
# `|teardown`). That mode switches context at the start of the test item, so fixture setup
# and teardown are credited to the test. coverage's `dynamic_context=test_function` does not.
_COV_PHASE = re.compile(r"\|(?:setup|run|teardown)$")


def _app_rel(path: str) -> str | None:
    """Repo path of a measured app file, or None when it is not backend app code."""
    rel = pathlib.PurePath(path).as_posix()
    if "backend/app/" in rel:
        return "backend/app/" + rel.split("backend/app/", 1)[1]
    if "/app/" in rel:
        return "backend/app/" + rel.split("/app/", 1)[1]
    if rel.startswith("app/"):
        return "backend/" + rel
    return None


def test_path_from_context(ctx: str) -> str:
    """The backend test file a pytest-cov context names. Raises if it cannot be resolved."""
    node = _COV_PHASE.sub("", ctx.replace("\\", "/"))
    head = node.split("::", 1)[0]
    if head.startswith("backend/tests/") and pathlib.PurePosixPath(head).name.startswith("test_"):
        return head
    if head.startswith("tests/") and pathlib.PurePosixPath(head).name.startswith("test_"):
        return "backend/" + head
    raise DiffError(f"coverage context {ctx!r} does not resolve to a test file")


def _coverage_tests(data_file: str) -> dict[str, set[str]]:
    """App file -> test files, read from one pytest-cov data file (`--cov-context=test`).

    Empty contexts are import-time execution, not a test, and are skipped. Any other
    context that does not resolve to a test file is an error: dropping it would be a
    silent miss.
    """
    import coverage  # only the recording run has it
    # coverage reads a missing file as empty data, with no error.
    if not pathlib.Path(data_file).is_file():
        raise DiffError(f"coverage data file {data_file} does not exist")
    data = coverage.CoverageData(basename=data_file)
    data.read()
    files: dict[str, set[str]] = {}
    unresolved: set[str] = set()
    resolved: dict[str, str] = {}
    for f in data.measured_files():
        rel = _app_rel(f)
        if rel is None:
            continue
        seen: set[str] = set()
        for cs in data.contexts_by_lineno(f).values():
            seen.update(cs)
        tests: set[str] = set()
        for ctx in seen:
            if not ctx:
                continue
            if ctx not in resolved:
                try:
                    resolved[ctx] = test_path_from_context(ctx)
                except DiffError:
                    unresolved.add(ctx)
                    continue
            tests.add(resolved[ctx])
        files[rel] = tests
    if unresolved:
        sample = ", ".join(sorted(unresolved)[:5])
        raise DiffError(f"coverage context does not resolve to a test file: {sample}")
    return files


def _shard_of(shard: str) -> tuple[int, int]:
    """`2/3` -> (2, 3), the form `GRAPHBAN_TEST_SHARD` takes."""
    m = re.fullmatch(r"(\d+)/(\d+)", shard.strip())
    if not m or not 1 <= int(m.group(1)) <= int(m.group(2)):
        raise DiffError(f"shard {shard!r} is not N/M with 1 <= N <= M")
    return int(m.group(1)), int(m.group(2))


def map_from_coverage(data_file: str, *, commit: str, engine: str, shard: str) -> dict:
    """One shard's part of the map, from the coverage data of a pytest run that PASSED.

    The caller runs this only after pytest exits 0: a shard that failed, timed out or lost
    a worker has partial coverage, and its part must not exist. A shard that names no test
    is refused here, because coverage that recorded nothing reads as "no test ran this
    file" for every file.
    """
    if engine not in BACKEND_ENGINES:
        raise DiffError(f"engine {engine!r} is not one of {BACKEND_ENGINES}")
    n, of = _shard_of(shard)
    files = _coverage_tests(data_file)
    tests = set().union(*files.values()) if files else set()
    if not tests:
        raise DiffError(f"{engine} shard {n}/{of} recorded no test in {data_file}")
    return {"commit": commit, "engine": engine, "shard": n, "of": of, "tests": len(tests),
            "files": {k: sorted(v) for k, v in sorted(files.items())}}


def write_shard_map(data_file: str, out: str, *, commit: str, engine: str,
                    shard: str) -> dict:
    part = map_from_coverage(data_file, commit=commit, engine=engine, shard=shard)
    path = pathlib.Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(part) + "\n", encoding="utf-8")
    return part


def combine_shards(shard_dir: str, *, commit: str, recorded_at: float | None = None) -> dict:
    """The whole map from the shard parts under `shard_dir`, or a `DiffError` naming what
    is missing.

    Complete means: for each engine in `BACKEND_ENGINES`, parts 1..M of the M that engine's
    parts declare, all recorded at `commit`. A shard whose pytest step failed uploaded no
    part, so it is missing here and no map is written; the plan then runs everything.
    """
    parts: dict[str, dict[int, dict]] = {}
    for path in sorted(pathlib.Path(shard_dir).rglob("*.json")):
        try:
            part = json.loads(path.read_text(encoding="utf-8"))
            engine, n, of = part["engine"], int(part["shard"]), int(part["of"])
            files = part["files"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise DiffError(f"shard part {path.name} cannot be read: {e}") from e
        if part.get("commit") != commit:
            raise DiffError(f"{engine} shard {n}/{of} was recorded at "
                            f"{str(part.get('commit'))[:9]}, not {commit[:9]}")
        if not isinstance(files, dict) or not part.get("tests") or not 1 <= n <= of:
            raise DiffError(f"{engine} shard {n}/{of} names no test or is not a shard")
        if n in parts.setdefault(engine, {}):
            raise DiffError(f"{engine} shard {n}/{of} is there twice")
        parts[engine][n] = part
    missing = []
    counts: dict[str, int] = {}
    for engine in BACKEND_ENGINES:
        got = parts.get(engine) or {}
        totals = {p["of"] for p in got.values()}
        if not got:
            missing.append(f"every {engine} shard")
            continue
        if len(totals) != 1:
            raise DiffError(f"{engine} shards disagree on how many there are: {sorted(totals)}")
        of = totals.pop()
        missing += [f"{engine} {n}/{of}" for n in range(1, of + 1) if n not in got]
        counts[engine] = of
    unexpected = sorted(set(parts) - set(BACKEND_ENGINES))
    if unexpected:
        raise DiffError(f"shard parts for an engine the selection does not run: {unexpected}")
    if missing:
        raise DiffError("the map needs every shard to have passed; missing: "
                        + ", ".join(missing))
    files: dict[str, set[str]] = {}
    for got in parts.values():
        for part in got.values():
            for rel, tests in part["files"].items():
                files.setdefault(rel, set()).update(tests)
    return {"commit": commit, "recorded_at": recorded_at or time.time(),
            "engines": counts, "shards": sum(counts.values()),
            "files": {k: sorted(v) for k, v in sorted(files.items())}}


def record_map(shard_dir: str, out: str, *, commit: str,
               recorded_at: float | None = None) -> dict:
    """Write the map a later plan can fetch. Writes nothing unless every shard is there."""
    recorded = combine_shards(shard_dir, commit=commit, recorded_at=recorded_at)
    path = pathlib.Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")
    return recorded


# The daily recording refreshes a map this long before a plan would refuse it for age, so a
# quiet week does not end with every plan running everything.
MAP_REFRESH_DAYS = MAP_MAX_AGE_DAYS - 2


def map_due(repo: pathlib.Path, *, last_commit: str, last_recorded_at: float,
            head: str = "HEAD", now: float | None = None, force: bool = False) -> dict:
    """Whether the scheduled run should record a new map, and why.

    A recording is the whole backend suite again with coverage, so it is skipped when the
    last map is still right: nothing under `backend/` changed since its commit and it is
    not near the age a plan refuses. Anything that cannot be read answers "due".
    """
    now = time.time() if now is None else now
    if force:
        return {"due": True, "reason": "forced by whoever started the run"}
    if not last_commit:
        return {"due": True, "reason": "no earlier map was found"}
    age = (now - last_recorded_at) / 86400
    if age > MAP_REFRESH_DAYS:
        return {"due": True, "reason": f"the map of {last_commit[:9]} is {age:.1f} days old; "
                                       f"a plan refuses it after {MAP_MAX_AGE_DAYS}"}
    try:
        _git(repo, "merge-base", "--is-ancestor", last_commit, head)
        changed = [p for p in _git(repo, "diff", "--name-only", last_commit, head, "--",
                                   "backend/").splitlines() if p]
    except DiffError as e:
        return {"due": True, "reason": f"the map of {last_commit[:9]} cannot be compared "
                                       f"with {head[:9]}: {e}"}
    if changed:
        return {"due": True, "reason": f"{len(changed)} file(s) under backend/ changed since "
                                       f"the map of {last_commit[:9]}"}
    return {"due": False, "reason": f"nothing under backend/ changed since the map of "
                                    f"{last_commit[:9]}, recorded {age:.1f} days ago"}


def _epoch(text: str) -> float:
    """Seconds since the epoch from a number or an ISO 8601 time (`2026-12-31T04:23:00Z`)."""
    text = text.strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        import datetime
        when = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        return when.timestamp()


def map_of_app_files(repo: pathlib.Path, commit: str, *,
                     recorded_at: float | None = None) -> dict:
    """A map that knows every app file and names no tests. For history replay when no
    recorded map is given: unknown-file then fires only for paths outside `backend/app/`."""
    files = {}
    root = repo / "backend" / "app"
    if root.is_dir():
        for f in root.rglob("*.py"):
            files[f.relative_to(repo).as_posix()] = []
    return {"commit": commit, "recorded_at": recorded_at or time.time(),
            "engines": {e: 1 for e in BACKEND_ENGINES}, "shards": len(BACKEND_ENGINES),
            "files": files}


def backend_history(repo: pathlib.Path, *, limit: int = 150, test_map: dict | None = None,
                    ref: str = "HEAD", now: float | None = None) -> dict:
    """Replay `backend_plan` on the last `limit` commits of `ref`.

    The reviewer of GRPH-3610 ran this on main with a map that knows every app file.
    Pass a recorded map to repeat it with real coverage data. Does not change the
    import rule or the unknown-file rule.
    """
    now = time.time() if now is None else now
    shas = [s for s in _git(repo, "log", f"-n{limit}", "--format=%H", ref).splitlines() if s]
    n_tests = len(list((repo / "backend/tests").glob("test_*.py")))
    graph = import_graph(repo)
    rows = []
    full = unknown = unknown_docs = migrations = selected = 0
    backend_full = backend_unknown = backend_unknown_docs = backend_selected = 0
    selected_counts: list[int] = []
    backend_selected_counts: list[int] = []
    # Tests selected for a reason other than imports: changed, ran the file, or a guard.
    not_only_imports: list[int] = []
    touched_backend = 0
    for sha in shas:
        try:
            parent = _git(repo, "rev-parse", f"{sha}^").strip()
            files = changed_files(repo, parent, sha)
        except DiffError:
            try:
                files = [p for p in _git(repo, "diff-tree", "--no-commit-id", "--name-only",
                                         "-r", "--root", sha).splitlines() if p]
            except DiffError:
                continue
        backend_touch = any(p.startswith("backend/") for p in files)
        if backend_touch:
            touched_backend += 1
        head_map = test_map if test_map is not None else map_of_app_files(
            repo, sha, recorded_at=now)
        # History replay asks what the selection WOULD do on that commit's tree. The
        # map's commit is rewritten to this sha so the ancestor check does not force
        # a full run for every older commit.
        replay_map = {**head_map, "commit": sha, "recorded_at": now}
        plan = backend_plan(repo, files, test_map=replay_map, head=sha, now=now, graph=graph)
        row = {"commit": sha, "mode": plan["mode"], "rule": plan.get("rule") or "",
               "files": files, "n_tests": len(plan.get("tests") or [])}
        rows.append(row)
        if plan["mode"] == "full":
            full += 1
            rule = plan.get("rule") or ""
            if rule == "unknown file":
                unknown += 1
                if any(p.startswith("docs/") for p in files):
                    unknown_docs += 1
            if rule == "migration":
                migrations += 1
            if backend_touch:
                backend_full += 1
                if rule == "unknown file":
                    backend_unknown += 1
                    if any(p.startswith("docs/") for p in files):
                        backend_unknown_docs += 1
        else:
            selected += 1
            selected_counts.append(len(plan["tests"]))
            not_only_imports.append(sum(
                1 for t in plan["tests"]
                if any(not r.startswith("imports ") for r in t["reasons"])))
            if backend_touch:
                backend_selected += 1
                backend_selected_counts.append(len(plan["tests"]))
    selected_counts.sort()
    backend_selected_counts.sort()
    median = selected_counts[len(selected_counts) // 2] if selected_counts else 0
    not_only_imports.sort()
    median_other = not_only_imports[len(not_only_imports) // 2] if not_only_imports else 0
    backend_median = (backend_selected_counts[len(backend_selected_counts) // 2]
                      if backend_selected_counts else 0)
    return {"ref": ref, "limit": limit, "commits": len(rows),
            # Which map the replay used: a recorded one, or the stand-in that names no test.
            "map": "recorded" if test_map is not None else "app files only",
            "map_commit": (test_map or {}).get("commit", ""),
            "map_files": len((test_map or {}).get("files") or {}),
            "touched_backend": touched_backend, "full": full, "selected": selected,
            "unknown_file": unknown, "unknown_docs": unknown_docs,
            "migrations": migrations, "median_selected": median,
            # The same plans counted without the tests that are there only through imports.
            # A measurement for the owner's question; the import rule itself is unchanged.
            "median_selected_not_only_imports": median_other,
            "backend_full": backend_full, "backend_selected": backend_selected,
            "backend_unknown_file": backend_unknown,
            "backend_unknown_docs": backend_unknown_docs,
            "backend_median_selected": backend_median,
            "test_files": n_tests, "rows": rows}


def _map_problem(repo: pathlib.Path, test_map: dict | None, head: str, now: float) -> str:
    if not test_map or not isinstance(test_map.get("files"), dict) or not test_map.get("commit"):
        return "no test map from a full run on main"
    # A map is written only when every shard of both engines passed (`combine_shards`). One
    # that does not say so may hold partial coverage, which names too few tests.
    engines = test_map.get("engines")
    if (not isinstance(engines, dict)
            or any(type(engines.get(e)) is not int or engines[e] < 1 for e in BACKEND_ENGINES)
            or test_map.get("shards") != sum(engines[e] for e in BACKEND_ENGINES)):
        return (f"map from {test_map['commit'][:9]} does not say every shard of "
                f"{' and '.join(BACKEND_ENGINES)} passed")
    age = now - float(test_map.get("recorded_at") or 0)
    if age > MAP_MAX_AGE_DAYS * 86400:
        return f"map from {test_map['commit'][:9]} is {age / 86400:.0f} days old (limit {MAP_MAX_AGE_DAYS})"
    try:
        _git(repo, "merge-base", "--is-ancestor", test_map["commit"], head)
    except DiffError:
        return f"map commit {test_map['commit'][:9]} is not an ancestor of {head[:9]}"
    return ""


def backend_plan(repo: pathlib.Path, files: list[str], *, test_map: dict | None,
                 head: str = "HEAD", now: float | None = None,
                 graph: dict[str, set[str]] | None = None) -> dict:
    """The backend tests to run for a diff, each with the reasons it is there and the engines.

    `mode` is `select` or `full`; a full plan names the `rule` that applied. By file, not by
    line: a test that ran any code in a changed file is selected.
    """
    now = time.time() if now is None else now
    for rule, hit in _FULL_RULES:
        for path in files:
            if hit(path):
                return _backend_full(rule, path)
    problem = _map_problem(repo, test_map, head, now)
    if problem:
        return _backend_full("stale or missing map", problem)

    picked: dict[str, list[str]] = {}

    def add(test: str, reason: str) -> None:
        if (repo / test).is_file():
            reasons = picked.setdefault(test, [])
            if reason not in reasons:
                reasons.append(reason)

    graph = import_graph(repo) if graph is None else graph
    for path in files:
        if path.startswith("backend/tests/") and pathlib.PurePosixPath(path).name.startswith("test_"):
            add(path, "changed in this diff")
            continue
        known = test_map["files"].get(path)
        if known is None:
            return _backend_full("unknown file", f"{path} is not in the map")
        for test in known:
            if not (repo / test).is_file():
                return _backend_full(
                    "unresolved map context",
                    f"{test} from the map of {path} is not a test file")
            add(test, f"ran code in {path} in the full run on {test_map['commit'][:9]}")
        for src in sorted(importers(graph, path)):
            if src.startswith("backend/tests/") and pathlib.PurePosixPath(src).name.startswith("test_"):
                add(src, f"imports {path}, directly or through other modules")
    for name in sorted(guard_files(repo)):
        add(f"backend/tests/{name}", "project-wide guard, always selected")
    return {"mode": "select", "rule": "", "engines": BACKEND_ENGINES,
            "tests": [{"path": t, "engines": BACKEND_ENGINES, "reasons": r}
                      for t, r in sorted(picked.items())],
            "reasons": [f"{t}: {'; '.join(r)}" for t, r in sorted(picked.items())]}


# ---- the tools --------------------------------------------------------------------------

def _tail(text: str, limit: int = 300) -> str:
    flat = " ".join((text or "").split())
    return flat[-limit:] if flat else "(no output)"


@dataclass
class Run:
    code: int | str  # exit status, or "timeout" / "not found"
    stdout: str
    stderr: str


def _exec(argv: list[str], cwd: pathlib.Path, timeout: float) -> Run:
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return Run("not found", "", f"{argv[0]} is not on PATH")
    except subprocess.TimeoutExpired as e:
        err = e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")
        return Run("timeout", "", f"no result after {timeout:.0f}s {err}")
    return Run(p.returncode, p.stdout, p.stderr)


def _pip_audit(root: pathlib.Path, timeout: float) -> Run:
    """Audit the component's pinned dependency set.

    With a `uv.lock`, that is the lockfile exported to requirements — the set that actually
    installs, transitive pins included. Without one, pip-audit's local-project mode reads the
    manifest. Either way it is the whole component, never a file list from the diff.
    """
    if (root / "uv.lock").is_file():
        with tempfile.TemporaryDirectory() as tmp:
            reqs = pathlib.Path(tmp) / "requirements.txt"
            export = _exec(["uv", "export", "--frozen", "--no-hashes", "--no-emit-project",
                            "--format", "requirements-txt", "-o", str(reqs)], root, timeout)
            if export.code != 0 or not reqs.is_file():
                return Run(export.code if export.code != 0 else 1, "",
                           f"uv export failed: {export.stderr or export.stdout}")
            return _exec(["pip-audit", "-f", "json", "--progress-spinner", "off",
                          "--disable-pip", "--no-deps", "-r", str(reqs)], root, timeout)
    return _exec(["pip-audit", "-f", "json", "--progress-spinner", "off", "."], root, timeout)


def _bandit(root: pathlib.Path, timeout: float) -> Run:
    argv = ["bandit", "-r", ".", "-f", "json", "-q"]
    pyproject = root / "pyproject.toml"
    if pyproject.is_file() and "[tool.bandit" in pyproject.read_text(encoding="utf-8"):
        argv[1:1] = ["-c", "pyproject.toml"]
    return _exec(argv, root, timeout)


def _npm_audit(root: pathlib.Path, timeout: float) -> Run:
    # The lockfile decides the client: `npm audit` cannot read a pnpm lockfile.
    client = "pnpm" if (root / "pnpm-lock.yaml").is_file() else "npm"
    return _exec([client, "audit", "--json"], root, timeout)


def _parse_pip_audit(data: object) -> list[dict]:
    deps = data.get("dependencies") if isinstance(data, dict) else data
    if not isinstance(deps, list):
        raise ValueError("no `dependencies` list")
    out = []
    for d in deps:
        if not isinstance(d, dict):
            raise ValueError("dependency entry is not an object")
        for v in d.get("vulns") or []:
            fix = ", ".join(v.get("fix_versions") or []) or "no fix"
            out.append({"severity": "high", "path": "",
                        "summary": f"{d.get('name')} {d.get('version')}: {v.get('id')} "
                                   f"(fix: {fix})"})
    return out


def _parse_bandit(data: object) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("no `results` list")
    out = [{"severity": str(r.get("issue_severity") or "medium").lower(),
            "path": str(r.get("filename") or "").removeprefix("./"),
            "summary": f"{r.get('test_id')}: {r.get('issue_text')} "
                       f"({str(r.get('filename') or '').removeprefix('./')}:"
                       f"{r.get('line_number')})"}
           for r in data["results"]]
    if not out and data.get("errors"):
        # Files bandit could not read were not scanned. That is not clean.
        raise ValueError(f"bandit could not scan {len(data['errors'])} file(s): "
                         f"{data['errors'][0]}")
    return out


def _parse_npm_audit(data: object) -> list[dict]:
    if not isinstance(data, dict):
        raise ValueError("not an object")
    if "error" in data:
        raise ValueError(f"audit error: {data['error']}")
    if isinstance(data.get("advisories"), dict):  # pnpm / npm v6
        items = [(a.get("module_name"), a.get("severity"), a.get("title"))
                 for a in data["advisories"].values()]
    elif isinstance(data.get("vulnerabilities"), dict):  # npm v7+
        items = [(name, v.get("severity"), "vulnerable")
                 for name, v in data["vulnerabilities"].items()]
    else:
        raise ValueError("neither `advisories` nor `vulnerabilities`")
    return [{"severity": str(sev or "medium"), "path": "",
             "summary": f"{name}: {title} ({sev})"} for name, sev, title in items]


RUNNERS = {
    "pip-audit": (_pip_audit, _parse_pip_audit),
    "bandit": (_bandit, _parse_bandit),
    "npm-audit": (_npm_audit, _parse_npm_audit),
}


def scan(tool: str, prefix: str, repo: pathlib.Path, *, timeout: float = TOOL_TIMEOUT) -> Result:
    """Run one tool on one component root and classify its OWN output. Exit code is context."""
    run, parse = RUNNERS[tool]
    root = repo / prefix
    if not root.is_dir():
        # A deletion-only PR that removed the whole component: nothing left to scan is not a
        # clean scan of something.
        return Result(tool, prefix, NEVER_RUN, f"tool error: {tool} exit n/a: "
                                                f"{prefix} does not exist at this head")
    r = run(root, timeout)
    if not (r.stdout or "").strip():
        if r.code == 0:
            return Result(tool, prefix, NEVER_RUN, "no output from this run")
        return Result(tool, prefix, NEVER_RUN,
                      f"tool error: {tool} exit {r.code}: {_tail(r.stderr)}")
    try:
        findings = parse(json.loads(r.stdout))
    except (ValueError, TypeError, AttributeError) as e:
        return Result(tool, prefix, NEVER_RUN,
                      f"tool error: {tool} exit {r.code}: unparseable output ({e}): "
                      f"{_tail(r.stderr or r.stdout)}")
    if findings:
        shown = "; ".join(f["summary"] for f in findings[:3])
        more = f" (+{len(findings) - 3} more)" if len(findings) > 3 else ""
        return Result(tool, prefix, FAILED, f"{len(findings)} finding(s): {shown}{more}",
                      findings)
    return Result(tool, prefix, CLEAN)


# ---- the verdict ------------------------------------------------------------------------

@dataclass
class Verdict:
    passed: bool
    detail: str
    results: list[Result]
    touched: Touched | None


def _scan_touched(repo: pathlib.Path, t: Touched, head: str, timeout: float,
                  what: str) -> list[Result]:
    """Every required tool on every component in `t`, or stale if HEAD is not `head`."""
    results: list[Result] = []
    try:
        actual = _git(repo, "rev-parse", "HEAD").strip()
    except DiffError as e:
        actual = f"unknown ({e})"
    for prefix in COMPONENTS:
        if prefix not in t.components:
            continue
        for tool in TOOLS[prefix]:
            if actual != head:
                results.append(Result(tool, prefix, STALE,
                                      f"checked out {actual[:12]}, {what} is {head[:12]}"))
            else:
                results.append(scan(tool, prefix, repo, timeout=timeout))
    if actual != head and not any(r.state == STALE for r in results):
        # Nothing touched needed a tool, but this run still did not look at the head.
        results.append(Result("", "", STALE, f"checked out {actual[:12]}, {what} is "
                                             f"{head[:12]}"))
    return results


def _verdict(results: list[Result], t: Touched | None, head: str) -> Verdict:
    failures = [r for r in results if r.state != CLEAN]
    passed = not failures
    ran = [f"{r.tool} {r.prefix} {r.state}" for r in results if r.tool and r.state != STALE]
    parts = [f"scans_clean {'passed' if passed else 'FAILED'} at {head[:12] or '?'}",
             f"touched: {t.describe() if t else 'unknown'}",
             f"ran: {', '.join(ran) or 'nothing'}"]
    if failures:
        parts.append("failures: " + "; ".join(r.line() for r in failures))
    return Verdict(passed, ". ".join(parts), results, t)


def evaluate(repo: pathlib.Path, *, base: str, head: str,
             timeout: float = TOOL_TIMEOUT) -> Verdict:
    """Everything this run checked, at `head`. Reads nothing but git and its own tools."""
    results: list[Result] = []
    t: Touched | None = None
    try:
        t = touched(changed_files(repo, base, head))
    except DiffError as e:
        results.append(Result("", "", NEVER_RUN,
                              f"diff not computed: {e} (shallow clone? needs fetch-depth: 0)"))

    if t is not None:
        for path in t.uncovered:
            results.append(Result("", "", NEVER_RUN, f"no component covers {path}"))
        results.extend(_scan_touched(repo, t, head, timeout, "pull request head"))
    return _verdict(results, t, head)


def evaluate_tree(repo: pathlib.Path, *, head: str,
                  timeout: float = TOOL_TIMEOUT) -> Verdict:
    """`scans_clean` for a whole tree at `head`: every component, no diff (GRPH-1114).

    A release ships every component, so the touched set is all of them rather than a diff
    against some base. `repo` must be checked out at `head` — the release script hands this a
    detached worktree of the exact commit it packs — and anything else is stale, as in
    `evaluate`.
    """
    t = Touched(components={p: [p] for p in COMPONENTS}, considered=list(COMPONENTS))
    return _verdict(_scan_touched(repo, t, head, timeout, "release commit"), t, head)


def _scan_rows(verdict: Verdict, head: str) -> list[dict]:
    """`record_scan` arguments for what this run actually measured. Never-run and stale
    results record nothing — absence is the honest row for a scan that did not happen."""
    return [{"scanner_id": r.tool, "path": r.prefix, "scanned_sha": head,
             "category": "security", "findings": r.findings, "result": "complete",
             "note": f"Security scans job ({r.state})"}
            for r in verdict.results if r.tool and r.state in (CLEAN, FAILED)]


#: A read timeout or a connection reset while the response is being read, or a connect-time
#: URLError such as connection refused (GRPH-2783). urllib wraps OSError as URLError only
#: around `h.request`; `getresponse` (where `_read_status` calls `recv_into`) sits outside
#: that handler, so the first two are not URLError (GRPH-1731). Named here, not inherited
#: from OSError: an except that only lists URLError lets a read-phase TimeoutError kill the
#: job after the scans have already passed. HTTPError subclasses URLError, so every catch of
#: this tuple comes after an HTTPError handler — a 4xx or a non-retry 5xx must not retry
#: just because it is a URLError.
ATTEST_TRANSIENT = (TimeoutError, ConnectionResetError, urllib.error.URLError)

#: HTTP statuses on the attestation write that retry like the transient errors (GRPH-2676,
#: the project owner's decision 2026-12-21): a bad gateway, an unavailable service, a
#: gateway timeout. Each answer is confirmed with `_receipt_landed` before any retry — the
#: gateway can commit the write and still answer 503. Every other 5xx and every 4xx stays
#: fatal: `attest_ci.is_transient` would retry all 5xx, which is not this decision.
ATTEST_RETRY_HTTP = (502, 503, 504)


def _retry_backoff(seconds: float) -> None:
    """Wait before the next attestation write.

    This is the only sleep the retry owns. A test records this call. Replacing
    ``time.sleep`` would also record the sleeps Postgres takes in the same process.
    """
    time.sleep(seconds)


def _evidence_has_receipt(item, receipt: dict) -> bool:
    """True when `item` already carries the attestation this run tried to post.

    Identity is the run reference, the commit, and the predicate we sent — name and
    `passed`. The server rebuilds the stored row (it adds `detail` and `schema_version`),
    so equality on the whole dict would miss a write that landed. An empty `run_ref`
    matches only another empty one: a different run that named its own ref does not.
    """
    if not isinstance(item, dict):
        return False
    evidence = item.get("evidence")
    if not isinstance(evidence, list):
        return False
    want_ref = str(receipt.get("run_ref") or "")
    want_commit = str(receipt.get("commit") or "")
    preds = receipt.get("predicates") or []
    if not preds or not isinstance(preds[0], dict):
        return False
    want_name = preds[0].get("name")
    want_passed = preds[0].get("passed")
    if not want_name or not isinstance(want_passed, bool):
        return False
    for row in evidence:
        if not isinstance(row, dict) or row.get("kind") != "attestation":
            continue
        if str(row.get("commit") or "") != want_commit:
            continue
        if str(row.get("run_ref") or "") != want_ref:
            continue
        for pred in row.get("predicates") or []:
            if (isinstance(pred, dict) and pred.get("name") == want_name
                    and pred.get("passed") is want_passed):
                return True
    return False


def _receipt_landed(url: str, key: str, item_key: str, receipt: dict) -> bool:
    """Whether the ledger already stored this run's receipt.

    A timed-out response is not proof either way: the write can commit and the
    client still see `TimeoutError`. Reading the item is the confirmation. A read
    that fails, times out, or returns nothing is not a stored receipt — absence
    is not success, and the job stays red.
    """
    try:
        item = attest_ci.call_tool(url, key, "get_item_details", {"id": item_key})
    except Exception:  # noqa: BLE001 — a read we cannot finish is not a stored receipt
        return False
    return _evidence_has_receipt(item, receipt)


def _write_attestation(url: str, key: str, item_key: str, head: str, receipt: dict) -> None:
    """Post one item's receipt. Retry a read timeout, reset, URLError or HTTP 502/503/504.

    Not `attest_ci.with_retry`: that treats every OSError and every 5xx as transient, and
    this catch has to name TimeoutError and URLError so dropping either from
    `ATTEST_TRANSIENT` is a visible failure — and only 502/503/504 retry, not every 5xx
    (GRPH-2676).

    After the retries, a `TimeoutError` whose receipt is already on the item returns.
    The response was lost; the write was not. A timeout with no such receipt still
    raises, and so does a connection reset or a connection refused — neither is this
    confirmation. A refused connection never reached the box (GRPH-2783).

    A 502/503/504 is confirmed with `_receipt_landed` after EVERY failed attempt, before
    any retry: the gateway can answer 503 for a write that committed, and posting it twice
    is what the confirmation exists to prevent (GRPH-2676). HTTPError is caught before
    `ATTEST_TRANSIENT` because it subclasses URLError. Any other HTTP status raises
    at once — a bad key or a refused payload is not something backoff fixes.
    """
    last: BaseException | None = None
    for n in range(attest_ci.LEDGER_ATTEMPTS):
        try:
            attest_ci.call_tool(url, key, "update_item",
                                {"id": item_key, "head_commit": head, "evidence": [receipt]})
            return
        except urllib.error.HTTPError as exc:
            if exc.code not in ATTEST_RETRY_HTTP:
                raise
            last = exc
            if _receipt_landed(url, key, item_key, receipt):
                return
        except ATTEST_TRANSIENT as exc:
            last = exc
        if n == attest_ci.LEDGER_ATTEMPTS - 1:
            break
        _retry_backoff(attest_ci.LEDGER_BACKOFF * (2 ** n))
    if isinstance(last, TimeoutError) and _receipt_landed(url, key, item_key, receipt):
        return
    assert last is not None
    raise last


def _attest_error(item_key: str, exc: BaseException, *, scans_passed: bool) -> str:
    """What a bounce should read when the write failed and the scanners did not."""
    if isinstance(exc, urllib.error.HTTPError):
        what = f"answered HTTP {exc.code}"
    elif isinstance(exc, TimeoutError):
        what = "timed out"
    elif isinstance(exc, urllib.error.URLError):
        what = "failed"
    else:
        what = "hit a connection reset"
    clean = "scans were clean; " if scans_passed else ""
    return (f"{item_key}: {clean}the attestation write to the box {what} after "
            f"{attest_ci.LEDGER_ATTEMPTS} attempts ({type(exc).__name__}: {exc}). "
            f"This is not a scan finding.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="", help="pull_request.base.sha")
    ap.add_argument("--head", default="", help="pull_request.head.sha")
    ap.add_argument("--branch", default="")
    ap.add_argument("--text", default="",
                    help="legacy: text in which EVERY item key binds (see attest_ci.bound_keys)")
    ap.add_argument("--title", default="", help="PR title; every item key in it binds")
    ap.add_argument("--body", default="",
                    help="PR body; only `Attests:` and closing references bind (GRPH-1541)")
    ap.add_argument("--run-url", default="")
    # Every re-run of a run shares its run_id; the attempt is what keeps a manual re-run's
    # receipt from being dropped as identical to an earlier one (GRPH-1113).
    ap.add_argument("--run-attempt", default=os.environ.get("GITHUB_RUN_ATTEMPT", ""),
                    help="github.run_attempt; defaults to $GITHUB_RUN_ATTEMPT")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--fleet-plan", action="store_true",
                    help="print shadow selection JSON only, without scanning or attesting")
    ap.add_argument("--backend-plan", action="store_true",
                    help="print the backend selection JSON only, using --test-map")
    ap.add_argument("--test-map", default="", help="JSON map recorded by a full run on main")
    ap.add_argument("--shard-map", action="store_true",
                    help="write one passed shard's part of the map from its coverage data")
    ap.add_argument("--coverage-data", default=".coverage",
                    help="coverage data file written by pytest-cov --cov-context=test")
    ap.add_argument("--engine", default="", help="sqlite or postgres, with --shard-map")
    ap.add_argument("--shard", default="", help="N/M as in GRAPHBAN_TEST_SHARD, with --shard-map")
    ap.add_argument("--record-map", action="store_true",
                    help="write the file->tests map from every shard's part, or nothing")
    ap.add_argument("--shard-dir", default="", help="directory holding the shard parts")
    ap.add_argument("--map-out", default="",
                    help="where --shard-map or --record-map writes its JSON")
    ap.add_argument("--map-due", action="store_true",
                    help="say whether the scheduled run should record a new map")
    ap.add_argument("--last-commit", default="", help="commit of the last recorded map")
    ap.add_argument("--last-recorded", default="",
                    help="when the last map was recorded: epoch seconds or ISO 8601")
    ap.add_argument("--force", action="store_true", help="with --map-due: record anyway")
    ap.add_argument("--backend-history", action="store_true",
                    help="replay backend_plan on recent commits and print the summary")
    ap.add_argument("--history-limit", type=int, default=150)
    ap.add_argument("--history-ref", default="HEAD")
    ap.add_argument("--timeout", type=float, default=TOOL_TIMEOUT)
    args = ap.parse_args(argv)

    if args.shard_map or args.record_map:
        if not args.map_out or not args.head:
            print("--shard-map and --record-map need --map-out and --head", file=sys.stderr)
            return 2
        try:
            if args.shard_map:
                part = write_shard_map(args.coverage_data, args.map_out, commit=args.head,
                                       engine=args.engine, shard=args.shard)
                print(json.dumps({k: part[k] for k in ("commit", "engine", "shard", "of", "tests")}
                                 | {"files": len(part["files"])}))
                return 0
            recorded = record_map(args.shard_dir, args.map_out, commit=args.head)
        except (DiffError, OSError, ValueError) as e:
            # Exit 1 and no file: a later plan finds no map and runs everything.
            print(f"map not recorded: {e}", file=sys.stderr)
            return 1
        print(json.dumps({k: recorded[k] for k in ("commit", "recorded_at", "engines", "shards")}
                         | {"files": len(recorded["files"])}))
        return 0

    if args.map_due:
        try:
            answer = map_due(pathlib.Path(args.repo).resolve(), last_commit=args.last_commit,
                             last_recorded_at=_epoch(args.last_recorded),
                             head=args.head or "HEAD", force=args.force)
        except ValueError as e:
            answer = {"due": True, "reason": f"the last map's time cannot be read: {e}"}
        # One line each: `$GITHUB_OUTPUT` reads a newline as the end of the value.
        lines = [f"due={'true' if answer['due'] else 'false'}",
                 f"reason={' '.join(str(answer['reason']).split())}"]
        print("\n".join(lines))
        gh = os.environ.get("GITHUB_OUTPUT")
        if gh:
            with open(gh, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        return 0

    if args.backend_history:
        repo = pathlib.Path(args.repo).resolve()
        tmap = json.loads(pathlib.Path(args.test_map).read_text()) if args.test_map else None
        summary = backend_history(repo, limit=args.history_limit, test_map=tmap,
                                  ref=args.history_ref)
        summary.pop("rows", None)
        print(json.dumps(summary))
        return 0

    if args.backend_plan:
        repo = pathlib.Path(args.repo).resolve()
        try:
            tmap = json.loads(pathlib.Path(args.test_map).read_text()) if args.test_map else None
            plan = backend_plan(repo, changed_files(repo, args.base, args.head),
                                test_map=tmap, head=args.head)
        except (DiffError, OSError, ValueError) as e:
            plan = _backend_full("stale or missing map", f"cannot plan: {e}")
        print(json.dumps(plan))
        return 0

    if args.fleet_plan:
        print(json.dumps(fleet_diff_plan(pathlib.Path(args.repo).resolve(),
                                         base=args.base, head=args.head)))
        return 0

    if not args.head:
        print("--head is required to scan and attest", file=sys.stderr)
        return 2

    verdict = evaluate(pathlib.Path(args.repo).resolve(), base=args.base, head=args.head,
                       timeout=args.timeout)
    print(verdict.detail)
    summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"## Security scans: `{PREDICATE}` "
                     f"{'passed' if verdict.passed else 'FAILED'}\n\n")
            fh.write(f"{verdict.detail}\n\n")
            for r in verdict.results:
                fh.write(f"- {r.line()}\n")

    url = os.environ.get("GRAPHBAN_URL", "").strip()
    key = os.environ.get("GRAPHBAN_GATE_KEY", "").strip()
    # GRPH-1541: a bare mention in the body binds nothing — the same rule as suite_green.
    keys, mentioned = attest_ci.bound_keys(title=args.title, body=args.body,
                                           branch=args.branch, text=args.text)
    # The item's own PR still attaches when its body only mentions it: its recorded branch
    # is this head branch (GRPH-1409's lookup, which scans lacked until GRPH-1541).
    if url and key and attest_ci.declared(args.title, args.body, args.text, args.branch) is None:
        dropped: list = []
        for extra in attest_ci.items_on_branch(url, key, args.branch, commit=args.head,
                                               base=args.base, dropped=dropped):
            if extra not in keys:
                print(f"{extra}: recorded branch is {args.branch}; attesting it too")
                keys.append(extra)
        # GRPH-2479: a branch name shared with another item's history attests nothing.
        for skipped, why in dropped:
            if skipped not in keys:
                print(f"{skipped}: recorded branch is {args.branch}, but {why}; "
                      "not attesting it")
    for skipped in (k for k in mentioned if k not in keys):
        print(f"{skipped}: only mentioned in the PR body, not attesting it")
    if not url or not key:
        print("::warning title=scans_clean not attested::GRAPHBAN_URL or GRAPHBAN_GATE_KEY is "
              "not set, so this scan attested nothing.")
    elif not keys:
        print("no Graphban item key in the branch or PR text — nothing to attest")
    else:
        # Rows first, for the overlay. A failed post is logged and changes nothing: the
        # attestation stands on this process's output, not on a row.
        for row in _scan_rows(verdict, args.head):
            try:
                attest_ci.call_tool(url, key, "record_scan", row)
            except ATTEST_TRANSIENT + (urllib.error.URLError, RuntimeError, ValueError) as e:
                # A failed row post changes nothing. The same read timeout that used to
                # escape here killed the job before the attestation retry could run.
                print(f"::warning title=scan row not recorded::{row['scanner_id']} "
                      f"{row['path']}: {e}")
        receipt = attest_ci.receipt(
            commit=args.head, branch=args.branch, run_url=args.run_url,
            run_attempt=args.run_attempt, matched=attest_ci.matched_by(args.title, args.body, args.text),
            predicate={"name": PREDICATE, "passed": verdict.passed,
                       "detail": verdict.detail})
        errors = []
        #: Ids this key was refused, decided after the loop exactly as `attest_ci.main`
        #: decides them: a PR that MENTIONS another project's item (an `SA-1095` quoted from
        #: an item description) is not a failed scan, unless nothing at all was written —
        #: which is also what a broken key looks like.
        refused: list[str] = []
        wrote = 0
        for item_key in keys:
            try:
                # `head_commit` on every run, pass or fail: an older pass must stop covering
                # a head that has since failed. A read timeout is retried; it is not a finding.
                _write_attestation(url, key, item_key, args.head, receipt)
                print(f"{item_key}: {PREDICATE} "
                      f"{'passed' if verdict.passed else 'failed'} at {args.head[:12]}")
                wrote += 1
            except attest_ci.ItemMissing as e:
                print(f"::warning title=scans_clean not attested::{e}")
            except attest_ci.OutOfScope as e:
                refused.append(str(e))
            except urllib.error.HTTPError as e:
                # Before ATTEST_TRANSIENT: HTTPError subclasses URLError, and only the
                # retried statuses read as a retry. Any other status was fatal on the
                # first answer and must not claim attempts that never happened.
                if e.code in ATTEST_RETRY_HTTP:
                    errors.append(_attest_error(item_key, e, scans_passed=verdict.passed))
                else:
                    errors.append(f"{item_key}: {e}")
            except ATTEST_TRANSIENT as e:
                errors.append(_attest_error(item_key, e, scans_passed=verdict.passed))
            except (urllib.error.URLError, RuntimeError, ValueError) as e:
                errors.append(f"{item_key}: {e}")
        for message in refused:
            if wrote:
                print(f"::warning title=scans_clean not attested::{message} — this key wrote "
                      f"other items in this run, so that id belongs to another project")
            else:
                errors.append(message)
        for e in errors:
            print(f"::error title=scans_clean attestation failed::{e}")
        if errors:
            return 1

    if not verdict.passed:
        print(f"::error title=scans_clean failed::{verdict.detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
