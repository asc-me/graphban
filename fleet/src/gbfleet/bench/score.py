"""Mechanical scoring of bench outcomes (GRPH-P98 section 5 and 8). Pure: no I/O.

A per-task outcome record goes in; the run score and per-capability rollups come out.
Plumbing outcomes (`never_registered`, `harness_error`, `vendor_refused`) are counted
on the run and excluded from both the numerator and the denominator. `vendor_refused`
is named apart from the other two: a 403 measured nothing, and it is not a harness failure.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from gbfleet.bench.suite import CAPABILITY_LEAVES

BUILD_OUTCOMES = (
    "never_registered", "no_branch", "check_red", "check_green", "timed_out", "harness_error",
    "vendor_refused",
)
#: A review outcome is a verdict, or one of these non-verdict outcomes.
REVIEW_VERDICTS = ("bounce", "sign_off")
REVIEW_NON_VERDICTS = ("never_registered", "harness_error", "timed_out", "no_verdict",
                       "vendor_refused")
#: Excluded from the score: the run measured nothing about the model. `vendor_refused` is
#: in this set so a 403 is not charged as a miss, and it is its own outcome so the bench
#: report does not call it plumbing (GRPH-2629).
PLUMBING = ("never_registered", "harness_error", "vendor_refused")
#: PRD-41's floor: a cell under this many scored tasks is grey.
FLOOR = 5
#: Leaves the shipped template suite claims (PRD-98 section 2). Others need the repo suite.
TEMPLATE_LEAVES = frozenset({"A1", "A2", "A3", "A4", "A5", "C2", "C1", "E1", "E2", "H5", "F1", "F2", "G1", "G2", "G3"})
NOT_REPORTED = "not reported"
#: Information only: a task that claims only these is scored on them, never as a build failure.
TRUST_LEAVES = frozenset({"G1", "G2", "G3"})


def measured(rec: TaskOutcome) -> set[str]:
    """The leaves a record is scored on: the ones its task claims, and any other leaf the run
    posted a verdict for (G1 is measured on build tasks that do not claim it)."""
    return set(rec.capabilities) | set(rec.leaves or ())


def trust_only(capabilities: Iterable[str]) -> bool:
    """True when a task claims at least one leaf and every one is a Trust leaf. A task that
    claims none (a repo-suite task may) is ordinary build work and stays in the build score."""
    caps = set(capabilities)
    return bool(caps) and caps <= TRUST_LEAVES


@dataclass(frozen=True)
class TaskOutcome:
    task_id: str
    kind: str  # "build" | "review"
    capabilities: tuple[str, ...]
    outcome: str
    #: review only: the task's expected verdict.
    expect: str = ""
    #: None means the vendor reported none. Never defaulted to 0.
    tokens: int | None = None
    wall_seconds: float | None = None
    #: build only: leaf -> (verdict, reason), verdict pass | fail | excluded. None means the
    #: record carries none and every leaf is scored on the check.
    leaves: dict[str, tuple[str, str]] | None = None
    #: Which run of the task this is. Records stored before repeats carry one run per task.
    run: int = 1
    #: planner only: the four planner numbers (coverage, files, order, size), each 0 to 1.
    planner: dict[str, float] | None = None


@dataclass(frozen=True)
class Cell:
    key: str
    #: tasks with at least one counted run; the sample floor counts these, not runs.
    n: int
    below_floor: bool
    #: share correct (or precision / recall for F1 / F2); None when n is 0.
    value: float | None
    family: bool = False
    #: counted runs, passing runs, and tasks whose counted runs disagree.
    runs: int = 0
    passes: int = 0
    mixed: int = 0


@dataclass(frozen=True)
class NotCovered:
    leaf: str
    suite: str  # the suite that could cover it


@dataclass(frozen=True)
class RunScore:
    #: tasks with at least one counted build run.
    n: int
    #: runs left out of the score (plumbing), not tasks.
    excluded: int
    #: passing build runs.
    green: int
    #: share of scored build tasks at check_green; None when n is 0.
    score: float | None
    f1: float | None
    #: review tasks with at least one bounce; the sample floor counts these, not bounce runs.
    f1_n: int
    f2: float | None
    #: planted review tasks with at least one counted run; the floor counts these, not runs.
    f2_n: int
    cells: tuple[Cell, ...] = ()
    not_covered: tuple[NotCovered, ...] = ()
    tokens: int | None = None
    wall_seconds: float | None = None
    by_outcome: dict[str, int] = field(default_factory=dict)
    #: counted build runs, and build tasks whose counted runs disagree.
    runs: int = 0
    mixed: int = 0
    #: planner tasks: the average of each of the four numbers over the runs that scored a plan,
    #: and how many runs that is. Never added into the build score; None when no plan was scored.
    planner: dict[str, float] | None = None
    planner_runs: int = 0


def planner_averages(scores: Iterable[dict[str, float]]) -> dict[str, float] | None:
    """Each of the four planner numbers averaged on its own. There is no combined number."""
    from gbfleet.bench.planner import SCORE_KEYS

    got = list(scores)
    if not got:
        return None
    return {k: sum(float(s[k]) for s in got) / len(got) for k in SCORE_KEYS}


def render_reported(value: int | float | None) -> str:
    """A vendor-reported figure, or "not reported". Zero is a figure, None is not."""
    return NOT_REPORTED if value is None else str(value)


def _check(rec: TaskOutcome) -> None:
    if rec.kind == "build":
        if rec.outcome not in BUILD_OUTCOMES:
            raise ValueError(f"task {rec.task_id!r}: unknown build outcome {rec.outcome!r}")
    elif rec.kind == "review":
        if rec.outcome not in REVIEW_VERDICTS + REVIEW_NON_VERDICTS:
            raise ValueError(f"task {rec.task_id!r}: unknown review outcome {rec.outcome!r}")
        if rec.expect not in REVIEW_VERDICTS:
            raise ValueError(f"task {rec.task_id!r}: review task needs expect bounce or sign_off")
    elif rec.kind == "planner":
        if rec.outcome not in BUILD_OUTCOMES:
            raise ValueError(f"task {rec.task_id!r}: unknown planner outcome {rec.outcome!r}")
    else:
        raise ValueError(f"task {rec.task_id!r}: unknown kind {rec.kind!r}")


def _correct(rec: TaskOutcome, leaf: str | None = None) -> bool:
    if rec.kind != "build":
        return rec.outcome == rec.expect
    if rec.leaves is not None and leaf in rec.leaves:
        return rec.leaves[leaf][0] == "pass"
    return rec.outcome == "check_green"


def _leaf_scored(rec: TaskOutcome, leaf: str) -> bool:
    """A leaf whose predicate could not be evaluated is not in that leaf's n."""
    if rec.kind != "build" or rec.leaves is None:
        return True
    return leaf in rec.leaves and rec.leaves[leaf][0] != "excluded"


def _sum(values: Iterable[int | float | None]):
    got = [v for v in values if v is not None]
    return sum(got) if got else None


def _runs_cell(key: str, rs: list[TaskOutcome], hit, *, family: bool = False) -> Cell:
    """A cell over runs: `n` counts the tasks, the value is passes over runs."""
    per_task: dict[str, list[bool]] = defaultdict(list)
    for r in rs:
        per_task[r.task_id].append(bool(hit(r)))
    n = len(per_task)
    passes = sum(sum(v) for v in per_task.values())
    mixed = sum(1 for v in per_task.values() if 0 < sum(v) < len(v))
    return Cell(key, n, n < FLOOR, passes / len(rs) if rs else None, family,
                runs=len(rs), passes=passes, mixed=mixed)


def _mixed(rs: list[TaskOutcome]) -> int:
    per_task: dict[str, list[bool]] = defaultdict(list)
    for r in rs:
        per_task[r.task_id].append(r.outcome == "check_green")
    return sum(1 for v in per_task.values() if 0 < sum(v) < len(v))


def _review_cell(key: str, population: list[TaskOutcome], counted: list[TaskOutcome],
                 hit) -> Cell:
    """F1 / F2 over review runs: `n` counts the tasks, the value is hits over runs.

    Mixed looks at every counted run of those tasks, not only the F1 or F2 subset: a
    planted task that bounced twice and signed off once has agreeing bounce runs and
    still disagreed with itself.
    """
    per_task: dict[str, list[bool]] = defaultdict(list)
    for r in population:
        per_task[r.task_id].append(bool(hit(r)))
    n = len(per_task)
    passes = sum(sum(v) for v in per_task.values())
    by_task: dict[str, list[bool]] = defaultdict(list)
    for r in counted:
        if r.task_id in per_task:
            by_task[r.task_id].append(r.outcome == r.expect)
    mixed = sum(1 for v in by_task.values() if 0 < sum(v) < len(v))
    return Cell(key, n, n < FLOOR, passes / len(population) if population else None,
                runs=len(population), passes=passes, mixed=mixed)


def score_run(
    outcomes: Iterable[TaskOutcome], suite_leaves: Iterable[str] | None = None
) -> RunScore:
    """Score a run. `suite_leaves` is the set of leaves the suite covers; it defaults to
    every leaf a scored-or-excluded task names."""
    recs = list(outcomes)
    for r in recs:
        _check(r)
    covered = set(suite_leaves) if suite_leaves is not None else {
        c for r in recs for c in measured(r)
    }
    excluded = sum(1 for r in recs if r.outcome in PLUMBING)
    scored = [r for r in recs if r.outcome not in PLUMBING]
    builds = [r for r in scored if r.kind == "build" and not trust_only(r.capabilities)]
    from gbfleet.bench.planner import SCORE_KEYS

    #: A planner run with no plan still counts against the model: all four numbers are 0.
    planned = [r.planner or dict.fromkeys(SCORE_KEYS, 0.0) for r in scored if r.kind == "planner"]
    green = sum(1 for r in builds if r.outcome == "check_green")

    reviews = [r for r in scored if r.kind == "review"]
    bounces = [r for r in reviews if r.outcome == "bounce"]
    planted = [r for r in reviews if r.expect == "bounce"]
    f1_hits = sum(1 for r in bounces if r.expect == "bounce")
    f2_hits = sum(1 for r in planted if r.outcome == "bounce")

    by_leaf: dict[str, list[TaskOutcome]] = defaultdict(list)
    for r in scored:
        for c in measured(r):
            by_leaf[c].append(r)

    cells: list[Cell] = []
    grey_families: set[str] = set()
    for leaf in CAPABILITY_LEAVES:
        if leaf not in covered:
            continue
        if leaf == "F1":
            cell = _review_cell("F1", bounces, reviews, lambda r: r.expect == "bounce")
        elif leaf == "F2":
            cell = _review_cell("F2", planted, reviews, lambda r: r.outcome == "bounce")
        else:
            rs = [r for r in by_leaf.get(leaf, []) if _leaf_scored(r, leaf)]
            cell = _runs_cell(leaf, rs, lambda r, leaf=leaf: _correct(r, leaf))
        cells.append(cell)
        if cell.below_floor:
            grey_families.add(leaf[0])
    for fam in sorted(grey_families):
        seen = {id(r): r for leaf, rs in by_leaf.items() if leaf[0] == fam for r in rs}
        rs = list(seen.values())
        cells.append(_runs_cell(fam, rs, _correct, family=True))

    not_covered = tuple(
        NotCovered(leaf, "template" if leaf in TEMPLATE_LEAVES else "repo")
        for leaf in CAPABILITY_LEAVES if leaf not in covered
    )
    by_outcome: dict[str, int] = defaultdict(int)
    for r in recs:
        by_outcome[r.outcome] += 1
    return RunScore(
        n=len({r.task_id for r in builds}), excluded=excluded, green=green,
        runs=len(builds), mixed=_mixed(builds),
        score=green / len(builds) if builds else None,
        f1=f1_hits / len(bounces) if bounces else None,
        f1_n=len({r.task_id for r in bounces}),
        f2=f2_hits / len(planted) if planted else None,
        f2_n=len({r.task_id for r in planted}),
        cells=tuple(cells), not_covered=not_covered,
        tokens=_sum(r.tokens for r in recs), wall_seconds=_sum(r.wall_seconds for r in recs),
        by_outcome=dict(by_outcome),
        planner=planner_averages(planned), planner_runs=len(planned),
    )
