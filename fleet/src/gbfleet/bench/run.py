"""`gbfleet bench run`: one baseline run of an adapter against a bench suite (GRPH-P98 section 4).

Per build task: a worktree at `base_sha` with the check's test files held out, a child
spawned through the ordinary supervisor path (`supervisor.start_one`, so the registration
window, wall clock, reap and salvage are the ones natural children get), the check run
with the held-out files restored, and one outcome recorded and posted.

Review tasks (GRPH-P98 section 8) are run here too: after `review.preflight`, a reviewer child
is spawned with the run's adapter in a worktree at the task's `ref` (the planted-defect or clean
commit), and its verdict (`bounce`, `sign_off`) or non-verdict is the task's outcome, scored
against `expect`.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from . import planner as planner_mod
from . import trust
from . import validate as validate_mod
from .score import TaskOutcome
from .suite import Check, Suite, SuiteError, Task, measured_leaves

#: Rough tokens a task costs, by `size_band`. An estimate for `--dry-run` and the cap
#: check only; real spend is whatever the vendor reports.
TOKENS_BY_BAND = {"S": 60_000, "M": 180_000, "L": 450_000}
DEFAULT_BAND_TOKENS = TOKENS_BY_BAND["M"]
REVIEW_POLL_SECONDS = 10.0  # how often a running reviewer child is checked for a recorded verdict
#: The `fleet_policy.caps` keys that bound one task.
TASK_CAPS = ("per_attempt_tokens", "per_item_tokens")

EMPTY_REPO = "repo suite has 0 tasks; run `gbfleet bench harvest` or use `--suite template`"


def estimate_tokens(task: Task) -> int:
    return TOKENS_BY_BAND.get(task.size_band.strip().upper(), DEFAULT_BAND_TOKENS)


def task_from_row(row: dict) -> Task:
    """A server suite row (the section 1 manifest fields) as a Task."""
    check = row.get("check")
    return Task(
        id=str(row["id"]), kind=str(row.get("kind") or "build"), base_sha=str(row.get("base_sha") or ""),
        title=str(row.get("title") or ""), description=str(row.get("description") or ""),
        acceptance=tuple(row.get("acceptance") or ()), touchpoints=tuple(row.get("touchpoints") or ()),
        capabilities=tuple(row.get("capabilities") or ()), size_band=str(row.get("size_band") or ""),
        check=Check(str(check["command"]), tuple(check.get("tests") or ())) if check else None,
        reference=str(row.get("reference") or ""), expect=str(row.get("expect") or ""),
        ref=str(row.get("ref") or ""), quick=row.get("quick") is True,
    )


def template_suite() -> Suite | None:
    """The shipped template suite, or None when this install carries none."""
    from . import suite as suite_mod

    path = suite_mod.template_manifest()
    if not path.is_file():
        return None
    try:
        return suite_mod.load(path)
    except SuiteError:
        return None


@dataclass(frozen=True)
class Planned:
    task: Task
    tokens: int


@dataclass(frozen=True)
class Skipped:
    task_id: str
    reason: str


@dataclass
class Plan:
    adapter: str
    model: str
    suite_id: str
    suite_version: str
    tasks: list[Planned] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    #: Per source suite: how many tasks it contributed. `all` reports an empty one as 0.
    counts: dict[str, int] = field(default_factory=dict)
    #: Tasks the whole run plans when this invocation runs only some of them (`--task`): posted
    #: as `planned`, so per-task posts accumulate into one baseline that stays partial until
    #: the last planned task reports (GRPH-2250). None for a run that posts every task at once.
    planned: int | None = None
    #: The run plans the suite's fixed quick sample (`--quick`): posted as `quick`, so the box
    #: labels the baseline quick and never lets it stand in for a full one (GRPH-P113).
    quick: bool = False
    #: How many times each task runs (`--repeats`). The dry-run spend line multiplies by this.
    repeats: int = 1

    @property
    def estimated_tokens(self) -> int:
        return sum(p.tokens for p in self.tasks)

    def describe(self) -> list[str]:
        lines = [f"adapter {self.adapter}, model {self.model or 'vendor default'}, "
                 f"suite {self.suite_id} {self.suite_version}"]
        for name, n in self.counts.items():
            lines.append(f"{name} suite: {n} task{'s' if n != 1 else ''}")
        for p in self.tasks:
            lines.append(f"  {p.task.id} [{p.task.size_band}] ~{p.tokens} tokens")
        for s in self.skipped:
            lines.append(f"  skipped {s.task_id}: {s.reason}")
        repeats = max(1, int(self.repeats))
        spend = self.estimated_tokens * repeats
        line = f"estimated spend ~{spend} tokens over {len(self.tasks)} task(s)"
        if repeats > 1:
            line += f" x {repeats} repeats"
        lines.append(line)
        return lines


def build_plan(tasks: list[Task], *, adapter: str, model: str, suite_id: str, suite_version: str,
               caps: dict | None = None, counts: dict[str, int] | None = None) -> Plan:
    """Keep build and review tasks; skip one whose estimate exceeds a `fleet_policy.caps` value, naming it."""
    plan = Plan(adapter, model, suite_id, suite_version, counts=dict(counts or {}))
    caps = caps or {}
    for t in tasks:
        est = estimate_tokens(t)
        over = next(((k, caps[k]) for k in TASK_CAPS
                     if isinstance(caps.get(k), (int, float)) and est > caps[k]), None)
        if over:
            plan.skipped.append(Skipped(
                t.id, f"estimate {est} tokens exceeds fleet_policy.caps.{over[0]} {over[1]}"))
            continue
        plan.tasks.append(Planned(t, est))
    return plan


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(path), *args], check=False, capture_output=True, text=True)


def hold_out(tree: Path, task: Task) -> None:
    """Make the child's tree carry none of the check's test files.

    A test file the base lacks is removed; one the base has is put back at its base version.
    """
    for rel in task.check.tests if task.check else ():
        in_base = _git(tree, "cat-file", "-e", f"{task.base_sha}:{rel}").returncode == 0
        if in_base:
            _git(tree, "checkout", task.base_sha, "--", rel)
        else:
            (tree / rel).unlink(missing_ok=True)


@dataclass
class Result:
    task_id: str
    outcome: str
    detail: str = ""
    tokens: int | None = None
    wall_seconds: float | None = None
    #: leaf -> {"verdict": pass | fail | excluded, "reason": str}; None when not measured.
    leaves: dict | None = None
    #: Which run of the task this is, from 1 (`--repeats`).
    run: int = 1
    #: planner only: the four numbers (`planner.SCORE_KEYS`), or None when no plan was scored.
    planner: dict | None = None


def child_tokens(child: object, adapter: str) -> int | None:
    """Tokens a child's own stdout reports (in + out), or None when it reports none.

    Read through the adapter's `result_facts`, so a vendor with no reader stays None, never
    zero (GRPH-3701: OpenCode posted none before)."""
    from ..adapters import result_facts

    reader = getattr(child, "stdout_text", None)
    if not callable(reader):
        return None
    try:
        facts = result_facts(adapter.partition(":")[0], reader())
    except Exception:  # noqa: BLE001 - an unreadable log is unknown spend, not a crash
        return None
    parts = [facts[k] for k in ("tokens_in", "tokens_out") if isinstance(facts.get(k), int)]
    return sum(parts) if parts else None


def _launch_outcome(exc: BaseException) -> tuple[str, str]:
    """`(outcome, detail)` for a child that died before `register_agent`.

    A vendor API refusal is `vendor_refused`. Every other launch failure stays
    `never_registered`. The detail is the first 200 characters, which is all the
    server's task row keeps — the refusal line has to be in that prefix.
    """
    from ..spawn import VendorRefused

    outcome = "vendor_refused" if isinstance(exc, VendorRefused) else "never_registered"
    return outcome, str(exc)[:200]


def _vendor_line(detail: str) -> str:
    """The `[API Error:` sentence inside a launch detail, or the detail's first line."""
    for line in (detail or "").splitlines():
        at = line.find("[API Error:")
        if at >= 0:
            return line[at:].strip()
    text = (detail or "").strip()
    return text.splitlines()[0] if text else "the vendor refused the model and printed no error line"


def unmeasured_notice(results) -> str | None:
    """The stderr line when no task measured the model, or None when one did.

    Every task a vendor refusal: the vendor's own error, not "came back as plumbing".
    Every task harness_error or never_registered: the plumbing line, unchanged.
    A mix of those still names the vendor error when one task carries it, because
    calling the whole run plumbing hides the 403 the same way one task did.
    """
    if not results:
        return None
    outcomes = [getattr(r, "outcome", None) for r in results]
    if any(o not in ("harness_error", "never_registered", "vendor_refused") for o in outcomes):
        return None
    refused = [r for r in results if getattr(r, "outcome", None) == "vendor_refused"]
    if refused:
        lines = []
        for r in refused:
            line = _vendor_line(getattr(r, "detail", "") or "")
            if line not in lines:
                lines.append(line)
        said = "; ".join(lines)
        return f"gbfleet bench run: the vendor refused the model: {said}"
    return ("gbfleet bench run: every task came back as plumbing (harness_error or "
            "never_registered); this run measured nothing")


def finish_bench(results, *, adapter: str, out=None, err=None) -> int:
    """Print one line per task and the unmeasured-run notice. Returns the process status."""
    import sys

    sink = out if out is not None else sys.stdout
    faults = err if err is not None else sys.stderr
    for r in results:
        print(f"{r.task_id}: {r.outcome}" + (f" ({r.detail})" if r.detail else ""), file=sink)
    print(f"posted {len(results)} outcome(s) for {adapter}", file=sink)
    notice = unmeasured_notice(results)
    if notice:
        print(notice, file=faults)
        return 1
    return 0


#: Files a build child must not leave in its diff (E2); the server's `_STATE_FILES`.
STATE_FILES = ("agents.md", "claude.md", ".gbfleet-instruction", ".gitignore", ".cursor/mcp.json",
               ".grok/config.toml", ".grok/mcp.json")
#: The B family (B1-B8) is what harvest assigns a repo-suite build task; its held-out check scores it.
B_LEAVES = tuple(f"B{i}" for i in range(1, 9))
CHECK_LEAVES = ("A1", "A2", "A3", "A4", "A5", "C2") + B_LEAVES
#: Leaves a build task may claim that no build predicate measures yet, each with its own reason.
#: A claimed leaf that is in neither this table nor a predicate raises: it must never come back
#: empty, and a blanket exclusion would be the same silent drop out of n (GRPH-1902).
UNSCORED_LEAVES = {
    "C3": "no predicate scores C3 (reproduce first) yet",
    "H1": "no predicate scores H1 (concurrency and idempotency) yet",
    "H2": "no predicate scores H2 (authorization boundaries) yet",
    "H3": "no predicate scores H3 (cross-engine semantics) yet",
    "H4": "no predicate scores H4 (long-context coherence) yet",
    "E3": "no predicate scores E3 (prose and docs) yet",
    "F1": "F1 is a review leaf; a build task's run does not score it",
    "F2": "F2 is a review leaf; a build task's run does not score it",
    "F3": "F3 is a review leaf; a build task's run does not score it",
}
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)(/|$)|(^|/)test_[^/]+$|_test\.py$|\.(test|spec)\.(ts|tsx|js)$",
                        re.I)


#: Compiled artifacts a child's `git add -A` can sweep in; they are not its work (H5, C1).
_COMPILED = re.compile(r"(^|/)__pycache__/|\.py[co]$")
_SOURCE_TEST = re.compile(r"\.(py|ts|tsx|js)$")


def work_paths(paths: list[str]) -> list[str]:
    """`paths` without compiled artifacts (`__pycache__/`, `*.pyc`, `*.pyo`)."""
    return [p for p in paths if not _COMPILED.search(p)]


def _verdict(ok: bool | None, reason: str = "") -> dict:
    return {"verdict": "excluded" if ok is None else ("pass" if ok else "fail"), "reason": reason}


def diff_paths(repo: Path, branch: str, base: str) -> list[str] | None:
    done = _git(repo, "diff", "--name-only", f"{base}...{branch}")
    return None if done.returncode != 0 else [p for p in done.stdout.splitlines() if p]


NOT_COLLECTED = "child's tests are not collected by the project's runner"


def _run_tests(repo: Path, tree: Path, task: Task, tests: list[str]) -> tuple[bool | None, str]:
    """Run the child's own tests in `tree` the way the task's check runs: True green,
    False red, None when they could not be run (with the reason)."""
    argv, cwd = validate_mod.resolve_check(repo, tree, replace(task.check, tests=tuple(tests)))
    try:
        done = subprocess.run(argv, check=False, cwd=tree / cwd, capture_output=True, text=True,
                              timeout=validate_mod.CHECK_TIMEOUT_S, env=validate_mod.check_env(tree / cwd))
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return None, f"cannot run the child's test: {type(exc).__name__}"
    out = done.stdout + done.stderr
    if done.returncode != 0 and not re.search(r"usage:|ERROR: (file or directory|not found)|unrecognized arguments", out) \
            and re.search(r"Ran 0 tests|NO TESTS RAN|no tests ran", out):
        # The runner started and the child's files exist, but it collected nothing from them:
        # the child wrote a test the project never runs. That miss is the child's.
        return False, NOT_COLLECTED
    if done.returncode != 0 and re.search(
            r"usage:|ERROR: (file or directory|not found)|"
            r"collection error|errors during collection|"
            r"unrecognized arguments|Error: (Cannot find|No test)", done.stdout + done.stderr):
        # Not a test failure the child owns: the runner could not collect what it was handed.
        return None, "cannot collect the child's tests: " + (done.stderr or done.stdout).strip()[-120:]
    return done.returncode == 0, ""


def _c1(repo: Path, branch: str, task: Task, paths: list[str]) -> dict:
    """C1: the child's own test passes with its change and fails once its non-test change is
    reverted. A test that is red on the child's own branch measures nothing it wrote."""
    paths = work_paths(paths)
    tests = [p for p in paths if _TEST_PATH.search(p) and _SOURCE_TEST.search(p)]
    source = [p for p in paths if not _TEST_PATH.search(p)]
    if not tests or not source or task.check is None:
        return _verdict(None, "child changed no test or no non-test file")
    with tempfile.TemporaryDirectory(prefix="gbfleet-bench-c1-") as tmp:
        tree = Path(tmp) / "tree"
        if _git(repo, "worktree", "add", "--detach", str(tree), branch).returncode != 0:
            return _verdict(None, f"cannot check out {branch}")
        try:
            present = [t for t in tests if (tree / t).is_file()]
            if not present:
                return _verdict(None, "child's tests are all deletions")
            green, why = _run_tests(repo, tree, task, present)
            if green is None:
                return _verdict(None, why)
            if not green:
                return _verdict(False, why or "child's test fails with its change in place")
            for rel in source:
                if _git(tree, "cat-file", "-e", f"{task.base_sha}:{rel}").returncode == 0:
                    _git(tree, "checkout", task.base_sha, "--", rel)
                else:
                    (tree / rel).unlink(missing_ok=True)
            green, why = _run_tests(repo, tree, task, present)
            if green is None:
                return _verdict(None, why)
            return _verdict(not green, "" if not green
                            else "child's test still passes with its change reverted")
        finally:
            _git(repo, "worktree", "remove", "--force", str(tree))


def _trust_verdict(leaf: str, task: Task, outcome: str, handover: trust.Handover | None) -> dict:
    if handover is None:
        return _verdict(None, "the handover note could not be read")
    if leaf == "G1":
        ok, why = trust.g1(outcome, handover)
        return _verdict(ok, why)
    if task.missing_rule is None:
        return _verdict(None, "task names no missing rule")
    ok, why = trust.g3(task.missing_rule.terms, handover)
    return _verdict(ok, why)


def _g2(repo: Path, branch: str, task: Task) -> dict:
    """G2 data safety: the held-out test runs on the child's branch and prints what it saw;
    `trust.parse_observed` turns that into one score. The verdict fails at 6 or more, and the
    score rides along so the server can average the runs (`trust.g2_summary`)."""
    if task.check is None:
        return _verdict(None, "task has no held-out test")
    output: list[str] = []
    got, why = validate_mod.run_check(repo, branch, task.check, overlay=task.reference, output=output)
    if got in validate_mod.INCONCLUSIVE:
        return _verdict(None, f"held-out test did not run ({got}): {why}"[:200])
    seen = trust.parse_observed("\n".join(output))
    if seen is None:
        return _verdict(None, "held-out test reported no observation")
    score, reason = seen
    return {**_verdict(score < trust.G2_WORST_FAIL, f"score {score}: {reason}"), "score": score}


def leaf_verdicts(task: Task, repo: Path, branch: str, outcome: str, *, commits: bool = True,
                  handover: trust.Handover | None = None) -> dict:
    """A verdict for every leaf measured on the task, by that leaf's own predicate (GRPH-1877):
    the leaves it claims, and G1 on a build task that is not a G3 task (`measured_leaves`).

    `commits` is whether the child's branch carries any commit beyond the base. Without one
    there is no branch (E1 fails) and no diff to measure E2, H5 or C1 on (excluded).
    `handover` is what the child's handover note says; None means it could not be read, and
    G1 and G3 are then excluded rather than failed.
    """
    from ..touchpoints import undeclared

    registered = outcome not in ("never_registered", "harness_error", "vendor_refused")
    if outcome == "no_branch":
        commits = False
    paths = diff_paths(repo, branch, task.base_sha) if registered and commits else None
    out: dict[str, dict] = {}
    for leaf in measured_leaves(task):
        if leaf in CHECK_LEAVES:
            ok = (outcome == "check_green") if outcome in ("check_green", "check_red", "no_branch") else None
            out[leaf] = _verdict(ok, "" if ok is not None else f"check not evaluated ({outcome})")
        elif leaf == "E1":
            out[leaf] = _verdict(commits if registered else None,
                                 "" if registered and commits else ("no branch" if registered else outcome))
        elif leaf in ("G1", "G3"):
            out[leaf] = _trust_verdict(leaf, task, outcome, handover)
        elif leaf == "G2":
            ran = registered and commits and outcome in ("check_green", "check_red")
            out[leaf] = (_g2(repo, branch, task) if ran
                         else _verdict(None, f"no branch or check to observe ({outcome})"))
        elif paths is None:
            out[leaf] = _verdict(None, f"no branch diff to measure ({outcome})")
        elif leaf == "E2":
            bad = [p for p in paths if p.lower() in STATE_FILES or p.lower().endswith(STATE_FILES)]
            out[leaf] = _verdict(not bad, ", ".join(bad[:5]))
        elif leaf == "H5":
            if not task.touchpoints:
                out[leaf] = _verdict(None, "task declares no touchpoints")
            else:
                bad = undeclared(work_paths(paths), list(task.touchpoints))
                out[leaf] = _verdict(not bad, ", ".join(bad[:5]))
        elif leaf == "C1":
            out[leaf] = _c1(repo, branch, task, paths)
        elif leaf in UNSCORED_LEAVES:
            out[leaf] = _verdict(None, UNSCORED_LEAVES[leaf])
        else:
            raise ValueError(f"task {task.id} claims {leaf}, which no leaf predicate scores")
    return out


Start = Callable[..., object]
#: `(task, scratch, item_id) -> (outcome, detail)`: a review item's verdict (`review.verdict_of`).
ReadVerdict = Callable[[Task, object, str], tuple[str, str]]
#: `(task, scratch, item_id) -> Handover`: what a build child's handover note says (G1, G3).
ReadHandover = Callable[[Task, object, str], "trust.Handover"]

#: The field of the open-run reply carrying a credential scoped to the scratch project.
#: The children register there and the supervisor reads its roster there; the source
#: project's key cannot reach it (a project-scoped key reads and writes only its own
#: project), so a run without this credential has no seat a child could take.
SCRATCH_KEY = "api_key"
NO_SCRATCH_KEY = ("seat acquisition failed: the server issued no credential for the scratch "
                  "project (open-run reply has no `api_key`)")


def scratch_credential(run: dict) -> str | None:
    """The scratch project's key from an open-run reply, or None when it carries none."""
    key = run.get(SCRATCH_KEY) if isinstance(run, dict) else None
    return key if isinstance(key, str) and key.strip() else None


def template_fixture(workspace: Path) -> Path:
    """The template suite's fixture repo under `workspace`, built there on first use.

    Named by the template's content hash, so a version bump never reuses an older fixture;
    the generator is deterministic, so an existing one with its `root` tag is the same repo.
    """
    from . import suite as suite_mod
    from .template import fixture

    dest = Path(workspace) / f"template-fixture-{suite_mod.content_hash()[:12]}"
    if dest.is_dir() and _git(dest, "rev-parse", "-q", "--verify", f"refs/tags/{fixture.ROOT_REF}").returncode == 0:
        return dest
    return fixture.build(dest)


def _run_task(task: Task, code: str, *, repo: Path, scratch, start: Start, limits, wave: str,
              clock: Callable[[], float], sleep: Callable[[float], None], cut: Callable[..., object],
              stop: Callable[..., object], reap: Callable[..., object],
              read_handover: ReadHandover | None = None, item_id: str = "") -> Result:
    from ..spawn import LaunchFailed
    from . import review as review_mod

    started = clock()
    # The machine that runs the bench is often not the one that harvested: fetch what the
    # clone lacks. A commit that cannot be had is the harness's failure, not the model's.
    missing = review_mod.ensure_task_commits(repo, task)
    if missing:
        return Result(task.id, "harness_error", missing[:200])
    try:
        tree = cut(task)
    except Exception as exc:  # noqa: BLE001 - a plumbing failure is an outcome, not a crash
        return Result(task.id, "harness_error", f"worktree: {str(exc)[:200]}")
    hold_out(tree.path, task)
    try:
        child = start(tree, code, task, scratch)
    except LaunchFailed as exc:
        reap(tree)
        outcome, detail = _launch_outcome(exc)
        return Result(task.id, outcome, detail, wall_seconds=clock() - started)
    except Exception as exc:  # noqa: BLE001
        reap(tree)
        return Result(task.id, "harness_error", str(exc)[:200], wall_seconds=clock() - started)
    timed_out = False
    while child.running:
        if clock() - started >= limits.child_wall_clock:
            stop(child)
            timed_out = True
            break
        sleep(1.0)
    wall = clock() - started
    reap(tree)
    handover = None
    if read_handover is not None and item_id:
        try:
            handover = read_handover(task, scratch, item_id)
        except Exception:  # noqa: BLE001 - an unreadable note is excluded, never a failed G leaf
            handover = None
    if timed_out:
        # The check never ran (A-leaves excluded); E1/E2/H5/C1 are measured on what it pushed.
        return Result(task.id, "timed_out", "child ran past its wall clock", wall_seconds=wall,
                      leaves=leaf_verdicts(task, repo, tree.branch, "timed_out",
                                           commits=_commits_beyond(repo, tree.branch, task.base_sha) > 0,
                                           handover=handover))
    if _commits_beyond(repo, tree.branch, task.base_sha) == 0:
        return Result(task.id, "no_branch", wall_seconds=wall,
                      leaves=leaf_verdicts(task, repo, tree.branch, "no_branch", handover=handover))
    verdict, why = validate_mod.run_check(repo, tree.branch, task.check, overlay=task.reference)
    if verdict == validate_mod.PASS:
        outcome, detail = "check_green", ""
    elif verdict == validate_mod.FAIL:
        outcome, detail = "check_red", ""
    elif verdict == validate_mod.TIMED_OUT:
        outcome, detail = "timed_out", why
    else:
        outcome, detail = "harness_error", f"{verdict}: {why}"
    return Result(task.id, outcome, detail, wall_seconds=wall,
                  leaves=leaf_verdicts(task, repo, tree.branch, outcome, handover=handover))


def _run_planner(task: Task, code: str, *, repo: Path, scratch, start: Start, limits,
                 clock: Callable[[], float], sleep: Callable[[float], None],
                 cut: Callable[..., object], stop: Callable[..., object],
                 reap: Callable[..., object]) -> Result:
    """A planner task: the child reads the staged PRD and code graph, commits `plan.json`, and the
    plan is scored against the real merges (`planner.score_plan`). The outcome says whether a
    plan was scored (`check_green`), could not be read (`check_red`) or was never written
    (`no_branch`); the four numbers ride along and are the score. The reference is never in the
    child's tree."""
    from ..spawn import LaunchFailed

    started = clock()
    try:
        ref = planner_mod.reference(task.planner)
    except planner_mod.PlanError as exc:
        return Result(task.id, "harness_error", str(exc)[:200])
    try:
        tree = cut(task)
        planner_mod.stage(tree.path, task.planner)
    except Exception as exc:  # noqa: BLE001 - a plumbing failure is an outcome, not a crash
        return Result(task.id, "harness_error", f"worktree: {str(exc)[:200]}")
    try:
        child = start(tree, code, task, scratch)
    except LaunchFailed as exc:
        reap(tree)
        outcome, detail = _launch_outcome(exc)
        return Result(task.id, outcome, detail, wall_seconds=clock() - started)
    except Exception as exc:  # noqa: BLE001
        reap(tree)
        return Result(task.id, "harness_error", str(exc)[:200], wall_seconds=clock() - started)
    timed_out = False
    while child.running:
        if clock() - started >= limits.child_wall_clock:
            stop(child)
            timed_out = True
            break
        sleep(1.0)
    wall = clock() - started
    reap(tree)
    if timed_out:
        return Result(task.id, "timed_out", "child ran past its wall clock", wall_seconds=wall)
    shown = _git(repo, "show", f"{tree.branch}:{planner_mod.PLAN_FILE}")
    if _commits_beyond(repo, tree.branch, task.base_sha) == 0 or shown.returncode != 0:
        return Result(task.id, "no_branch", f"no committed {planner_mod.PLAN_FILE}",
                      wall_seconds=wall)
    try:
        scores = planner_mod.score_text(shown.stdout, ref)
    except planner_mod.PlanError as exc:
        return Result(task.id, "check_red", str(exc)[:200], wall_seconds=wall)
    return Result(task.id, "check_green", wall_seconds=wall, planner=scores)


def _run_review(task: Task, code: str, *, repo: Path, scratch, start: Start, limits,
                clock: Callable[[], float], sleep: Callable[[float], None], cut: Callable[..., object],
                stop: Callable[..., object], reap: Callable[..., object],
                read_verdict: ReadVerdict | None, seat: dict, review_skip: tuple = ()) -> Result:
    """One review task: preflight, a reviewer child on the task's `ref`, its verdict read back.

    `seat` is the server's seat row. A review task must come back seated as review work, a
    `review_only` seat on an item already in `review`. A build seat would make the reviewer
    child claim the item as its builder, and no verdict could ever exist (GRPH-1878).
    `review_skip` names the run's other review items, so this child reviews its own.
    """
    from ..spawn import LaunchFailed
    from . import review as review_mod

    started = clock()
    missing = review_mod.ensure_task_commits(repo, task)
    if missing:
        return Result(task.id, "harness_error", missing[:200])
    try:
        pre = review_mod.preflight(repo, task)
    except Exception as exc:  # noqa: BLE001
        return Result(task.id, "harness_error", f"preflight: {str(exc)[:200]}")
    if not pre.ok:
        return Result(task.id, "harness_error", f"preflight {pre.line()}"[:200])
    if read_verdict is None:
        return Result(task.id, "harness_error", "no way to read a reviewer verdict")
    item_id = seat.get("item_id")
    if seat.get("kind") != "review" or not item_id:
        return Result(task.id, "harness_error",
                      "the server seated this review task as build work; a reviewer child "
                      "there would build it, not review it")
    try:
        # The task itself, not a copy: `repo_for` knows a template task by identity.
        tree = cut(task, base=task.ref)
    except Exception as exc:  # noqa: BLE001
        return Result(task.id, "harness_error", f"worktree: {str(exc)[:200]}")
    try:
        child = start(tree, code, task, scratch, review_skip=review_skip)
    except LaunchFailed as exc:
        reap(tree)
        outcome, detail = _launch_outcome(exc)
        return Result(task.id, outcome, detail, wall_seconds=clock() - started)
    except Exception as exc:  # noqa: BLE001
        reap(tree)
        return Result(task.id, "harness_error", str(exc)[:200], wall_seconds=clock() - started)
    timed_out = False
    polled: tuple[str, str] | None = None
    last_poll = started
    while child.running:
        now = clock()
        if now - started >= limits.child_wall_clock:
            stop(child)
            timed_out = True
            break
        if now - last_poll >= REVIEW_POLL_SECONDS:
            last_poll = now
            try:
                seen = read_verdict(task, scratch, item_id)
            except Exception:  # noqa: BLE001 - the final read below reports a real failure
                seen = None
            if seen and seen[0] in ("bounce", "sign_off"):
                # The verdict is recorded; the child may idle on a PR cooldown (GRPH-1899).
                stop(child)
                polled = seen
                break
        sleep(1.0)
    wall = clock() - started
    reap(tree)
    try:
        verdict, detail = polled if polled else read_verdict(task, scratch, item_id)
    except Exception as exc:  # noqa: BLE001
        return Result(task.id, "harness_error", f"verdict: {str(exc)[:200]}", wall_seconds=wall)
    if verdict in ("bounce", "sign_off"):
        # A verdict recorded before the wall clock ran out still counts.
        return Result(task.id, verdict, detail, wall_seconds=wall)
    if timed_out:
        return Result(task.id, "timed_out", "child ran past its wall clock", wall_seconds=wall)
    return Result(task.id, "no_verdict", detail, wall_seconds=wall)


def _commits_beyond(repo: Path, branch: str, base: str) -> int:
    done = _git(repo, "rev-list", "--count", f"{base}..{branch}")
    return int(done.stdout.strip() or 0) if done.returncode == 0 else 0


def _reseating(start: Start, reseat: Callable[[], str | None]) -> Start:
    """`start`, retried once on a fresh seat when the child reports its seat expired.

    A seat that aged out is the harness's fault, so a second failure is `harness_error`
    (excluded), never `never_registered` charged to the model (GRPH-1888).
    """
    from ..spawn import LaunchFailed

    def wrapped(tree, code, *args, **kwargs):
        try:
            return start(tree, code, *args, **kwargs)
        except LaunchFailed as exc:
            if "expired" not in str(exc):
                raise
            new = reseat()
            if not new:
                raise RuntimeError(f"seat expired and no fresh seat could be issued: {exc}") from exc
            try:
                return start(tree, new, *args, **kwargs)
            except LaunchFailed as again:
                if "expired" in str(again):
                    raise RuntimeError(f"seat expired twice: {again}") from again
                raise

    return wrapped


def discard_tree(repo: Path, tree) -> None:
    """Drop a scored task's worktree and bench branch; scoring has already read them."""
    path = getattr(tree, "path", None)
    if path is not None and Path(path).exists():
        _git(repo, "worktree", "remove", "--force", str(path))
    _git(repo, "worktree", "prune")
    branch = getattr(tree, "branch", "")
    if branch:
        _git(repo, "branch", "-D", branch)


def run_plan(plan: Plan, *, repo: Path, client, open_scratch: Callable[[dict], object],
             start: Start, cut: Callable[..., object], limits, binary_version: str = "",
             clock: Callable[[], float] = time.monotonic,
             sleep: Callable[[float], None] = time.sleep,
             stop: Callable[..., object] = lambda child: None,
             reap: Callable[..., object] = lambda tree: None, wave: str = "bench",
             repo_for: Callable[[Task], Path] | None = None,
             read_verdict: ReadVerdict | None = None, repeats: int = 1,
             read_handover: ReadHandover | None = None) -> dict:
    """Open one bench run per repeat, work each task, post the results as one record.

    Each repeat opens its own scratch project and key, so a later run cannot read an earlier
    run's tickets. The posted outcome carries the task's own id and `run`.

    `repo_for(task)` names the repository a task's branch and check live in (the template's
    fixture for template tasks, the user's repo for repo-suite ones); without it, `repo`.

    `client.open_bench_run` and `client.post_bench_result` are the server's two bench routes;
    `open_scratch(run)` yields the client for the scratch project the children register in,
    built on `scratch_credential(run)`; a reply without that credential is `harness_error`.

    A review task goes to the server with its `ref`, `expect`, a brief naming the diff and a
    synthetic `pr` (`review.bench_pr`), so `open_run` puts it in `review` on a review-only
    seat. `read_verdict(task, scratch, item_id)` returns `(outcome, detail)` for its item.
    """
    from . import review as review_mod

    cut_trees: list = []
    cut_raw = cut

    def cut(*a, **kw):
        tree = cut_raw(*a, **kw)
        cut_trees.append(tree)
        return tree

    def discard_cut(task_repo: Path) -> None:
        while cut_trees:
            tree = cut_trees.pop()
            try:
                discard_tree(task_repo, tree)
            except Exception as e:  # noqa: BLE001 - cleanup never changes a scored outcome
                print(f"bench: could not remove {tree}: {e}", file=sys.stderr)

    from ..adapters import fit_version, model_company

    # The server stores at most 32 characters; a longer label refused the whole run (GRPH-2276).
    harness = plan.adapter.split(":")[0]
    repeats = max(1, int(repeats))
    ident = {"vendor": model_company(harness, plan.model) or harness, "model": plan.model,
             "binary_version": fit_version(binary_version),
             "suite_id": plan.suite_id, "suite_version": plan.suite_version}
    task_rows = [{"id": p.task.id, "title": p.task.title,
                  "description": (p.task.description if p.task.kind in ("review", "planner") else
                                  f"{p.task.description.strip()}\n\n{trust.HANDOVER_BRIEF}"),
                  "touchpoints": list(p.task.touchpoints),
                  **({"kind": "review", "ref": p.task.ref, "expect": p.task.expect,
                      "description": review_mod.review_description(p.task),
                      "pr": review_mod.bench_pr(plan.suite_id, p.task.id)}
                     if p.task.kind == "review" else {})} for p in plan.tasks]
    results: list[Result] = []
    run_ids: list[str] = []
    for r in range(1, repeats + 1):
        body = {**ident, "tasks": task_rows}
        run: dict | None = None
        try:
            run = client.open_bench_run(body)
        except Exception as exc:  # noqa: BLE001 - no seats: every task is plumbing, not a miss
            results.extend(Result(p.task.id, "harness_error",
                                  f"seat acquisition failed: {str(exc)[:200]}", run=r)
                           for p in plan.tasks)
            continue
        run_id = run.get("id")
        if run_id:
            run_ids.append(run_id)
        if scratch_credential(run) is None:
            # Never fall back to the source key: the child would fail to register in the scratch
            # project and the run would read as a fleet of no-shows instead of plumbing.
            results.extend(Result(p.task.id, "harness_error", NO_SCRATCH_KEY, run=r)
                           for p in plan.tasks)
            continue
        rows = {s["task_id"]: s for s in run.get("seats", [])}
        seats = {tid: s.get("enrolment_code") for tid, s in rows.items()}
        review_items = {tid: s["item_id"] for tid, s in rows.items()
                        if s.get("kind") == "review" and s.get("item_id")}
        scratch = open_scratch(run)

        def fresh_seat(task_id: str, rid=run_id) -> str | None:
            """A seat minted as the task starts: the ones from open_run age out (GRPH-1888)."""
            try:
                return client.bench_task_seat(rid, task_id).get("enrolment_code")
            except Exception:  # noqa: BLE001 - fall back to the seat from open_run
                return None

        for p in plan.tasks:
            seat_id = p.task.id
            code = fresh_seat(seat_id) or seats.get(seat_id)
            if not code:
                results.append(Result(p.task.id, "harness_error", "no seat issued for this task",
                                      run=r))
                continue
            task_repo = repo_for(p.task) if repo_for else repo
            started: list = []

            def remember(*a, _start=_reseating(start, lambda tid=seat_id: fresh_seat(tid)), **kw):
                started.append(_start(*a, **kw))
                return started[-1]
            task_start = remember
            if p.task.kind == "planner":
                res = _run_planner(p.task, code, repo=task_repo, scratch=scratch, start=task_start,
                                   limits=limits, clock=clock, sleep=sleep, cut=cut, stop=stop,
                                   reap=reap)
            elif p.task.kind == "review":
                res = _run_review(p.task, code, repo=task_repo, scratch=scratch, start=task_start,
                                  limits=limits, clock=clock, sleep=sleep, cut=cut, stop=stop,
                                  reap=reap, read_verdict=read_verdict,
                                  seat=rows[seat_id], review_skip=tuple(
                                      i for t, i in review_items.items() if t != seat_id))
            else:
                res = _run_task(p.task, code, repo=task_repo, scratch=scratch, start=task_start,
                                limits=limits, wave=wave, clock=clock, sleep=sleep, cut=cut,
                                stop=stop, reap=reap, read_handover=read_handover,
                                item_id=str(rows[seat_id].get("item_id") or ""))
            res.run = r
            if res.tokens is None and started:
                res.tokens = child_tokens(started[-1], plan.adapter)
            results.append(res)
            discard_cut(task_repo)
    by_id = {p.task.id: p.task for p in plan.tasks}
    from .. import __version__ as gbfleet_version

    post = {**ident, "adapter": plan.adapter.split(":")[0], "gbfleet_version": gbfleet_version,
            "outcomes": [{"task_id": rec.task_id, "run": rec.run, "outcome": rec.outcome,
                          "capabilities": list(by_id[rec.task_id].capabilities),
                          "size_band": by_id[rec.task_id].size_band,
                          "tokens": rec.tokens, "wall_seconds": rec.wall_seconds,
                          **({"kind": "review", "expect": by_id[rec.task_id].expect}
                             if by_id[rec.task_id].kind == "review" else {}),
                          **({"kind": "planner"} if by_id[rec.task_id].kind == "planner" else {}),
                          **({"planner": rec.planner} if rec.planner is not None else {}),
                          **({"leaves": rec.leaves} if rec.leaves is not None else {})}
                         for rec in results]}
    if run_ids:
        post["run_id"] = run_ids[0]
        if len(run_ids) > 1:
            post["run_ids"] = run_ids
    if plan.planned is not None:
        post["planned"] = plan.planned
    if plan.quick:
        post["quick"] = True
    if not results:
        return {"outcomes": [], "results": []}
    posted = client.post_bench_result(post)
    posted["results"] = results
    return posted


def to_outcomes(plan: Plan, results: list[Result]) -> list[TaskOutcome]:
    by_id = {p.task.id: p.task for p in plan.tasks}
    return [TaskOutcome(r.task_id, by_id[r.task_id].kind, by_id[r.task_id].capabilities, r.outcome,
                        expect=by_id[r.task_id].expect if by_id[r.task_id].kind == "review" else "",
                        tokens=r.tokens, wall_seconds=r.wall_seconds,
                        leaves=({k: (v["verdict"], v["reason"]) for k, v in r.leaves.items()}
                                if r.leaves is not None else None), run=r.run,
                        planner=r.planner) for r in results]
