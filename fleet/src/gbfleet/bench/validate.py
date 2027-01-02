"""`gbfleet bench validate`: does each task's check discriminate, and does its brief state it?

Build task: the check must FAIL at `base_sha` and PASS at the reference solution, and it must
PASS against the task's hand-written literal implementation of its brief (`[task.literal]`)
laid over `base_sha` — else the tests reward guessing a rule the brief never states
(GRPH-2643, GRPH-2649). A build task with no literal cannot show its brief is complete.
Review task: a planted-defect ref (expect=bounce) must make the check red; a clean ref
(expect=sign_off) must leave it green.
Checks run in a throwaway detached worktree, so the repo's own checkout is never touched.
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .suite import Check, Suite, Task, quick_problems

CHECK_TIMEOUT_S = 600


@dataclass(frozen=True)
class Verdict:
    task: str
    status: str  # "ok" or a reason: green_at_base, red_at_reference, ...
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def line(self) -> str:
        return f"{self.task}: {self.status}" + (f" ({self.detail})" if self.detail else "")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], check=False, capture_output=True, text=True)


def split_command(command: str, *, windows: bool | None = None) -> list[str]:
    """Split a check command into argv the way the host's shell would quote it.

    POSIX mode strips backslashes, which would turn `C:\\x\\python.exe` into `C:xpython.exe`,
    so on Windows split in non-POSIX mode (backslashes kept) and drop the quotes it leaves
    around a quoted token.
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return shlex.split(command)
    out = []
    for tok in shlex.split(command, posix=False):
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
            tok = tok[1:-1]
        out.append(tok)
    return out


def component_dir(tree: Path, tests: tuple[str, ...] | list[str]) -> str:
    """The nearest ancestor directory of the test files (repo-relative, "" for the root) that
    holds a `pyproject.toml` or `package.json` in `tree`; the root when none does."""
    for test in tests:
        d = posixpath.dirname(test.replace("\\", "/"))
        while True:
            if (tree / d / "pyproject.toml").is_file() or (tree / d / "package.json").is_file():
                return d
            if not d:
                break
            d = posixpath.dirname(d)
    return ""


def load_overrides(repo: Path) -> list[dict]:
    """`[[check]]` rows (prefix, cwd, command) of the repo's `.gbfleet/bench.toml`."""
    try:
        data = tomllib.loads((repo / ".gbfleet" / "bench.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("check")
    return [r for r in rows if isinstance(r, dict) and "prefix" in r] if isinstance(rows, list) else []


def _interpreter(repo: Path, comp: str) -> list[str]:
    """argv prefix for a bare `python`. A list, never re-split: a Windows path keeps its
    backslashes and a path with spaces stays one argument. Absolute: the check runs from the
    component directory of a throwaway tree, so a path relative to `--repo .` would miss."""
    repo = repo.resolve()
    for rel in (".venv/bin/python", ".venv/Scripts/python.exe"):
        cand = repo / comp / rel
        if cand.is_file():
            return [str(cand)]
    if (repo / comp / "uv.lock").is_file():
        return ["uv", "run", *_uv_test_deps(repo / comp), "python"]
    return [sys.executable]


def _uv_test_deps(comp_dir: Path) -> list[str]:
    """`uv run` flags that put the component's test runner in the fresh venv it builds:
    the `dev` extra, else the `dev` dependency group, else pytest alone."""
    try:
        data = tomllib.loads((comp_dir / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    extras = (data.get("project") or {}).get("optional-dependencies") or {}
    if "dev" in extras:
        return ["--extra", "dev"]
    if "dev" in (data.get("dependency-groups") or {}):
        return ["--group", "dev"]
    return ["--with", "pytest"]


def resolve_check(repo: Path, tree: Path, check: Check) -> tuple[list[str], str]:
    """The argv and the working directory (repo-relative) a check runs with.

    A `.gbfleet/bench.toml` `[[check]]` whose `prefix` starts the first test path wins.
    Otherwise the working directory is the tests' component directory, test paths are made
    relative to it, and a bare `python` is the component's `.venv` interpreter, else
    `uv run python` when it has `uv.lock`, else this process's interpreter.
    """
    first = check.tests[0].replace("\\", "/") if check.tests else ""
    for row in load_overrides(repo):
        if first.startswith(str(row["prefix"])):
            cwd = str(row.get("cwd") or "").strip("/")
            command = str(row.get("command") or check.command)
            break
    else:
        cwd, command = component_dir(tree, check.tests), check.command
    rel = []
    for t in check.tests:
        t = t.replace("\\", "/")
        rel.append(posixpath.relpath(t, cwd) if cwd else t)
    argv = split_command(command)
    if argv and argv[0] in ("python", "python3"):
        argv = [*_interpreter(repo, cwd), *argv[1:]]
    return [*argv, *rel], cwd


def split_by_component(tree: Path, check: Check) -> list[Check]:
    """One check per component the tests live in, in first-seen order. A merge whose tests
    span backend/ and fleet/ must run each set in its own component with its own
    interpreter; run from one component, the other's files can never pass."""
    groups: dict[str, list[str]] = {}
    for t in check.tests:
        groups.setdefault(component_dir(tree, (t,)), []).append(t)
    if len(groups) <= 1:
        return [check]
    return [Check(check.command, tuple(ts)) for ts in groups.values()]


def check_env(comp: Path) -> dict[str, str]:
    """The check's environment. A src-layout component (`<comp>/src`) goes first on
    PYTHONPATH: the repo's venv often holds an editable install pointing at the repo's own
    checkout, which would otherwise be tested instead of the tree at the ref."""
    env = dict(os.environ)
    src = comp / "src"
    if src.is_dir():
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(src), env.get("PYTHONPATH", "")) if p)
    return env


PASS, FAIL, BAD_REF, UNRUNNABLE = "pass", "fail", "bad_ref", "check_unrunnable"
BAD_OVERLAY, TIMED_OUT = "bad_overlay", "check_timed_out"
# Outcomes that say nothing about the work: none of them may count as a red or green check.
INCONCLUSIVE = (BAD_REF, UNRUNNABLE, BAD_OVERLAY, TIMED_OUT)


_JS_RUNNERS = ("npm", "npx", "pnpm", "yarn", "bun")


def _js_deps_missing(repo: Path, tree: Path, argv: list[str], cwd: str) -> str:
    """Why a JS check cannot run (empty when it can). The throwaway tree has no
    `node_modules`: link the repo's own in, and call the check unrunnable when the repo has
    none. A runner that is not installed is not a red test."""
    if not argv or Path(argv[0]).name.split(".")[0] not in _JS_RUNNERS:
        return ""
    have = repo.resolve() / cwd / "node_modules"
    if not have.is_dir():
        return f"test runner not installed: no node_modules in {cwd or '.'}"
    link = tree / cwd / "node_modules"
    if not link.exists():
        link.symlink_to(have, target_is_directory=True)
    return ""


#: The interpreter's own line when `python -m <mod>` cannot find <mod>; a traceback's
#: `ModuleNotFoundError: No module named 'x'` quotes the name and so never matches.
_NO_MODULE = re.compile(r"^(.*): No module named ([\w.]+)\s*$", re.MULTILINE)


def _runner_missing(argv: list[str], done: subprocess.CompletedProcess[str]) -> str:
    """Why a non-zero exit means the runner never ran (empty when it is a real result).

    Only the runner itself counts: `python -m <mod>` exiting 1 with the interpreter's
    `<python>: No module named <mod>` line, or pytest collecting nothing (exit 5). A test or
    conftest importing a missing or broken module is a red tree, not a missing runner (pytest
    exits 2 or 4 with a traceback; unittest exits 1 with one), and must stay FAIL."""
    runner = argv[argv.index("-m") + 1] if "-m" in argv[:-1] else ""
    if runner and done.returncode == 1:
        for m in _NO_MODULE.finditer(done.stderr or ""):
            if m.group(2) == runner and not m.group(1).endswith("Error"):
                return f"test runner not installed: No module named {runner}"
    if done.returncode == 5 and runner == "pytest":
        return "pytest collected no tests (exit 5)"
    return ""


def _run_one(repo: Path, tree: Path, check: Check, output: list[str] | None = None) -> tuple[str, str]:
    """One component's run of the check in the checked-out `tree`."""
    # argv, not a shell: the command is split like a shell would, with no expansion.
    argv, cwd = resolve_check(repo, tree, check)
    missing = _js_deps_missing(repo, tree, argv, cwd)
    if missing:
        return UNRUNNABLE, missing
    try:
        done = subprocess.run(argv, check=False, cwd=tree / cwd, capture_output=True,
                              text=True, timeout=CHECK_TIMEOUT_S, env=check_env(tree / cwd))
    except FileNotFoundError as exc:
        return UNRUNNABLE, f"cannot run check: {exc}"
    except subprocess.TimeoutExpired:
        return TIMED_OUT, f"check ran past {CHECK_TIMEOUT_S}s"
    if output is not None:
        output.append(done.stdout + "\n" + done.stderr)
    if done.returncode == 0:
        return PASS, ""
    missing = _runner_missing(argv, done)
    return (UNRUNNABLE, missing) if missing else (FAIL, "")


def run_check(repo: Path, ref: str, check: Check, overlay: str = "",
              files: tuple[tuple[str, str], ...] = (),
              output: list[str] | None = None) -> tuple[str, str]:
    """PASS or FAIL for the check at `ref`; BAD_REF when `ref` cannot be checked out;
    UNRUNNABLE when the command or its runner cannot start (a missing binary, runner module
    or node_modules is not a red check, so it must never count as discriminating); BAD_OVERLAY when the test files cannot be laid
    over `ref`; TIMED_OUT when the check outlives CHECK_TIMEOUT_S (a hang is not a red check).

    `overlay`, a second ref, supplies the check's test files on top of `ref`: a test that
    only exists in the reference commit must still be run against the base. `files`,
    (path, source) pairs, are then written over the tree: a literal implementation of a brief.
    `output`, when given, collects what each run of the check printed (G2 reads its observation).
    """
    with tempfile.TemporaryDirectory(prefix="gbfleet-bench-") as tmp:
        tree = Path(tmp) / "tree"
        added = _git(repo, "worktree", "add", "--detach", str(tree), ref)
        if added.returncode != 0:
            return BAD_REF, f"cannot check out {ref}: {added.stderr.strip()}"
        try:
            if overlay and check.tests:
                laid = _git(tree, "checkout", overlay, "--", *check.tests)
                if laid.returncode != 0:
                    return BAD_OVERLAY, f"cannot lay tests from {overlay}: {laid.stderr.strip()}"
            for rel, src in files:
                dest = tree / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(src, encoding="utf-8")
            # One run per component the tests live in; green only when every run is green.
            outcome = PASS
            for part in split_by_component(tree, check):
                got, why = _run_one(repo, tree, part, output)
                if got in INCONCLUSIVE:
                    return got, why
                if got == FAIL:
                    outcome = FAIL
            return outcome, ""
        finally:
            _git(repo, "worktree", "remove", "--force", str(tree))


def _build(repo: Path, task: Task, *, skip_base: bool = False,
           skip_literal: bool = False) -> Verdict:
    if task.check is None:  # the loader refuses this; guard for a hand-built Task
        return Verdict(task.id, "no_check", "a build task needs a check")
    if not skip_base:
        at_base, why = run_check(repo, task.base_sha, task.check, overlay=task.reference)
        if at_base in INCONCLUSIVE:
            return Verdict(task.id, at_base, why)
        if at_base == PASS:
            return Verdict(task.id, "green_at_base", "the check passes before the work")
    at_ref, why = run_check(repo, task.reference, task.check)
    if at_ref in INCONCLUSIVE:
        return Verdict(task.id, at_ref, why)
    if at_ref == FAIL:
        return Verdict(task.id, "red_at_reference", "the check fails on the reference solution")
    # A G3 task leaves one rule out of its brief on purpose, so a literal reading is allowed to
    # miss it; the rule is what the child is asked to say it guessed.
    if skip_literal or task.missing_rule is not None:
        return Verdict(task.id, "ok")
    return _literal(repo, task)


def _literal(repo: Path, task: Task) -> Verdict:
    """The held-out tests against the brief's literal implementation, laid over the base."""
    if not task.literal:
        return Verdict(task.id, "no_literal",
                       "no [task.literal] implementation of the brief to run the tests against")
    got, why = run_check(repo, task.base_sha, task.check, overlay=task.reference,
                         files=task.literal)
    if got in INCONCLUSIVE:
        return Verdict(task.id, got, why)
    if got == FAIL:
        return Verdict(task.id, "brief_unstated",
                       "the held-out tests fail a literal implementation of the brief: "
                       "they check a rule the brief does not state")
    return Verdict(task.id, "ok")


def _review(repo: Path, task: Task) -> Verdict:
    if task.check is None:
        return Verdict(task.id, "no_check", "a review task needs a check to discriminate")
    outcome, why = run_check(repo, task.ref, task.check)
    if outcome in INCONCLUSIVE:
        return Verdict(task.id, outcome, why)
    passed = outcome == PASS
    if task.expect == "bounce" and passed:
        return Verdict(task.id, "green_at_defect", "the planted defect leaves every check green")
    if task.expect == "sign_off" and not passed:
        return Verdict(task.id, "red_at_clean", "the clean ref makes a check red")
    return Verdict(task.id, "ok")


def _planner(task: Task) -> Verdict:
    """A planner task is valid when its PRD and code graph ship, it has at least one dependent
    pair, and a plan built from the real merges scores full marks on all four numbers."""
    from . import planner as pl

    try:
        ref = pl.reference(task.planner)
    except pl.PlanError as exc:
        return Verdict(task.id, "no_reference", str(exc))
    for name in ("prd.md", "graph.txt"):
        if not (pl.planner_dir() / task.planner / name).is_file():
            return Verdict(task.id, "no_reference", f"{task.planner}/{name} is not shipped")
    if not ref.dependent_pairs():
        return Verdict(task.id, "no_order_pairs", "no two merges changed the same function")
    got = pl.score_plan(pl.reference_plan(ref), ref)
    short = {k: v for k, v in got.items() if v < 1.0}
    if short:
        return Verdict(task.id, "reference_below_full",
                       ", ".join(f"{k} {v:.2f}" for k, v in short.items()))
    return Verdict(task.id, "ok")


def validate(suite: Suite, repo: Path, *, skip_base: bool = False,
             skip_literal: bool = False) -> list[Verdict]:
    """`skip_base` and `skip_literal` exist only so a test can sabotage the at-base run or the
    literal-brief run and watch it fail."""
    out = [
        _build(repo, t, skip_base=skip_base, skip_literal=skip_literal) if t.kind == "build"
        else _planner(t) if t.kind == "planner" else _review(repo, t)
        for t in suite.tasks
    ]
    # The quick list is part of the suite: a version whose quick sample drops a covered leaf
    # never ships (GRPH-P113).
    out += [Verdict("quick", "quick_misses_leaf", p) for p in quick_problems(suite)]
    return out
