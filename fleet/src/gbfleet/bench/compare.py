"""Side-by-side comparison of two baseline runs (GRPH-P98 section 7). Pure: no I/O."""

from __future__ import annotations

from .planner import SCORE_KEYS
from .score import PLUMBING, trust_only

#: The rollup key the server stores planner averages under. It is no capability leaf.
PLANNER_CELL = "planner"


def _planner_cell(roll: dict | None, key: str) -> str:
    got = (roll or {}).get(key)
    return "-" if got is None else f"{100 * got:.0f}% of {roll.get('runs', 0)} run(s)"


class CompareRefused(Exception):
    """The two runs are not comparable."""


def find_run(results: list[dict], ref: str) -> dict:
    """The baseline record whose `run_id` or `id` is `ref`."""
    for r in results:
        if ref in (r.get("run_id"), r.get("id")):
            return r
    raise CompareRefused(f"no baseline run {ref!r}")


def suite_label(suite_id: object, suite_version: object) -> str:
    """`<suite_id> v<version>` (GRPH-2258). The box stores `suite_version` as
    `<suite id>@<version>`; that prefix is dropped and one `v` added, never `vv`."""
    parts = []
    for part in str(suite_version if suite_version is not None else "-").split("+"):
        ver = part.split("@", 1)[1] if "@" in part else part
        parts.append(ver[1:] if ver[:1] in ("v", "V") and ver[1:2].isdigit() else ver)
    return f"{suite_id} v{'+'.join(parts)}"


def _label(r: dict) -> str:
    return f"{r.get('vendor')}:{r.get('model')}@{r.get('binary_version') or '-'}"


def _status(r: dict) -> str:
    return r.get("status") or "full"


def _describe(r: dict) -> str:
    ref = r.get("run_id") or r.get("id")
    if _status(r) == "quick":
        return f"{ref} is a quick baseline"
    return f"{ref} is partial ({r.get('label') or 'incomplete'})"


def refuse_incomplete(results: list[dict], a: dict, b: dict) -> None:
    """Compare only complete full baselines (GRPH-2250). Read-only: names, never writes."""
    bad = [r for r in (a, b) if _status(r) != "full"]
    if not bad:
        return
    msg = "; ".join(_describe(r) for r in bad) + ": the results are incomplete, not a full baseline"
    pair = {(r.get("vendor"), r.get("model")) for r in bad}
    full = [r for r in results if _status(r) == "full" and (r.get("vendor"), r.get("model")) in pair]
    if full:
        msg += "; complete full baseline: " + ", ".join(str(r.get("run_id") or r.get("id")) for r in full)
    else:
        msg += "; no full baseline exists for this pair"
    raise CompareRefused(msg)


def compare(a: dict, b: dict) -> list[str]:
    """Lines comparing `a` with `b`, per task and per capability.

    Refuses when the suite id or suite version differ, naming both.
    """
    if (a.get("suite_id"), a.get("suite_version")) != (b.get("suite_id"), b.get("suite_version")):
        raise CompareRefused(
            f"suites differ: {suite_label(a.get('suite_id'), a.get('suite_version'))} vs "
            f"{suite_label(b.get('suite_id'), b.get('suite_version'))}; runs are comparable only on the "
            "same suite id and version")
    out = [f"suite {suite_label(a['suite_id'], a['suite_version'])}", f"A {_label(a)}", f"B {_label(b)}",
           "", "per task (passes/runs)"]
    ta, tb = _per_task(a), _per_task(b)
    for tid in sorted(set(ta) | set(tb)):
        x, y = ta.get(tid, "-"), tb.get(tid, "-")
        out.append(f"  {tid}: {x} | {y}" + ("" if x == y else "  *"))
    out += ["", "per size (passes/runs)"]
    out += _by_group(a, b, lambda o: [o.get("size_band") or "?"])
    out += ["", "per capability (passes/runs)"]
    ra, rb = a.get("rollups") or {}, b.get("rollups") or {}
    out += [f"  {cap}: {_cell(ra.get(cap))} | {_cell(rb.get(cap))}"
            for cap in sorted(set(ra) | set(rb)) if cap != PLANNER_CELL]
    if PLANNER_CELL in ra or PLANNER_CELL in rb:
        out += ["", "planner (average of each number over scored plans; never added together)"]
        for key in SCORE_KEYS:
            out.append(f"  {key}: {_planner_cell(ra.get(PLANNER_CELL), key)} | "
                       f"{_planner_cell(rb.get(PLANNER_CELL), key)}")
    gap = _sonnet_gap(a, b)
    if gap:
        out += ["", *gap]
    return out


def _passed(o: dict) -> bool | None:
    """Whether one run of a task passed; None when the run is not scored.

    A build task passes on its held-out check and a review task on the expected verdict. A task
    that claims only Trust leaves (a G3 task) is never a build failure (`score.trust_only`): it
    passes on its own leaf verdicts, and a run whose leaves were all excluded is not a run."""
    if o.get("outcome") in PLUMBING:
        return None
    if o.get("kind") == "review":
        return o.get("outcome") == o.get("expect")
    if o.get("kind") == "planner":
        return None
    caps = o.get("capabilities") or ()
    if trust_only(caps):
        verdicts = [v.get("verdict") for leaf, v in (o.get("leaves") or {}).items() if leaf in caps]
        verdicts = [v for v in verdicts if v != "excluded"]
        return all(v == "pass" for v in verdicts) if verdicts else None
    return o.get("outcome") == "check_green"


def _per_task(r: dict) -> dict[str, str]:
    """task id -> `passes/runs` over every run of the task, not only its last one.

    A task run once also shows that run's outcome. Runs that were not scored are named."""
    runs: dict[str, list[dict]] = {}
    for o in r.get("outcomes") or []:
        runs.setdefault(o["task_id"], []).append(o)
    out: dict[str, str] = {}
    for tid, outs in runs.items():
        if outs[0].get("kind") == "planner":
            out[tid] = _planner_task(outs)
            continue
        scored = [p for p in map(_passed, outs) if p is not None]
        cell = f"{sum(scored)}/{len(scored)}"
        if len(outs) == 1:
            cell += f" {outs[0].get('outcome')}"
        elif len(scored) < len(outs):
            cell += f" ({len(outs) - len(scored)} not scored)"
        out[tid] = cell
    return out


def _planner_task(outs: list[dict]) -> str:
    """A planner task shows its four numbers (the average over its runs), not passes."""
    got = [o["planner"] for o in outs if o.get("outcome") not in PLUMBING and o.get("planner")]
    if not got:
        return "not scored"
    return " ".join(f"{k} {100 * sum(g[k] for g in got) / len(got):.0f}%" for k in SCORE_KEYS)


def _build(o: dict) -> bool:
    """A scored run of a build task: not plumbing, not a review, and not a task that claims only
    Trust leaves, which is never a build failure (the same rule as `score.trust_only`)."""
    return (o.get("outcome") not in PLUMBING and o.get("kind") not in ("review", "planner")
            and not trust_only(o.get("capabilities") or ()))


def _cell(roll: dict | None) -> str:
    """`passes/runs` of one capability, from the rollup the server stored on the record.

    The server is the one scorer: it scores a capability on its own leaf verdict, leaves an
    excluded or missing leaf out of the runs, and passes a review task when its verdict is
    the expected one. Counting outcomes here gave other numbers than the record's own rollup
    (GRPH-3701). A cell stored before repeats has no `runs` and is one run per task.
    """
    if not roll:
        return "-"
    runs = roll["runs"] if "runs" in roll else roll.get("n", 0)
    return f"{roll.get('green', 0)}/{runs}"


def _tally(r: dict, keys) -> dict[str, list[int]]:
    """group -> [passes, runs] over the run's scored build outcomes, by the held-out check.

    Plumbing is not a run. Review tasks have no size and are left out, and so is a G3 task,
    which is scored on its list of guesses and never as a build failure; the per-capability
    section reads the server's rollups instead, which do count them."""
    got: dict[str, list[int]] = {}
    for o in r.get("outcomes") or []:
        if not _build(o):
            continue
        for k in keys(o):
            cell = got.setdefault(k, [0, 0])
            cell[1] += 1
            cell[0] += o.get("outcome") == "check_green"
    return got


def _by_group(a: dict, b: dict, keys) -> list[str]:
    ta, tb = _tally(a, keys), _tally(b, keys)

    def fmt(c: list[int] | None) -> str:
        return f"{c[0]}/{c[1]}" if c else "-"
    return [f"  {k}: {fmt(ta.get(k))} | {fmt(tb.get(k))}" for k in sorted(set(ta) | set(tb))]


def _pct(c: list[int]) -> float:
    return 100.0 * c[0] / c[1] if c[1] else 0.0


def _sonnet_gap(a: dict, b: dict) -> list[str]:
    """Points the other run is below or above Sonnet on the build tasks both ran (D4)."""
    sides = [(r, str(r.get("model") or "").lower()) for r in (a, b)]
    son = [r for r, m in sides if "sonnet" in m]
    if len(son) != 1:
        return []
    ref = son[0]
    other = b if ref is a else a

    def scored(r: dict) -> set:
        """Build tasks with a run that was scored; a task one side never ran is not shared."""
        return {o["task_id"] for o in r.get("outcomes") or [] if _build(o)}
    both = scored(ref) & scored(other)

    def total(r: dict) -> list[int]:
        cells = _tally({"outcomes": [o for o in r.get("outcomes") or [] if o.get("task_id") in both]},
                       lambda o: ["all"])
        return cells.get("all", [0, 0])
    x, y = total(other), total(ref)
    if not x[1] or not y[1]:
        return []
    diff = _pct(x) - _pct(y)
    word = "below" if diff < 0 else "above" if diff > 0 else "level with"
    return ["vs Sonnet (same build tasks)",
            f"  {_label(other)}: {x[0]}/{x[1]} | Sonnet: {y[0]}/{y[1]}",
            f"  {abs(diff):.1f} points {word} Sonnet" if diff else "  level with Sonnet"]
