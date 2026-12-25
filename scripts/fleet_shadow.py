#!/usr/bin/env python3
"""Compare the fleet-only shadow selection with the full gate on one run (GRPH-2953).

GRPH-2952's `scan_ci.py --fleet-plan` proposes a small set of backend test files for a
fleet-only diff. The `fleet-shadow` job in .github/workflows/ci.yml runs that selection
beside the existing workflow and calls this script to record, for the run:

  - the verdict: whether the selection and the full backend gate agreed;
  - whether the run blocks promotion of the cheaper plan;
  - the net runner cost, including the shadow job's own checkout and install overhead.

This is an experiment and nothing else. It writes a JSON record and a job summary. It never
attests, never reads or holds the gate key, and the job that runs it is outside `ci.needs`
with `continue-on-error`, so the required `CI` verdict cannot depend on it. The job runs on
trunk pushes only: the fleet reads a pull request head through one check rollup that would
count a queued, running or failed advisory job, so on a PR the job is skipped. Changing a
required gate is a separate owner decision.

Rules, conservative in every direction:
  - Mixed changes and diffs with no backend comparison are not eligible: recorded, not counted.
  - Any other full-path reason (an unclassified fleet input, an unmapped or missing reader,
    an uncomputed diff) blocks promotion: the map is incomplete.
  - A missing result, from the shadow run or any job it is compared with, is `unresolved`
    and blocks promotion. A missing measurement is unknown, never a pass.
  - The record names the tree each side ran on. Two different trees, or a tree that was not
    recorded, are `unresolved`: a pass and a failure on different commits disagree about
    nothing.
  - A full-gate failure the selection did not see is `missed` and blocks promotion. Reproduce
    the named failure on the same head and engine. No automatic revert, no flake waiver.
  - A selection failure the full gate did not see is `extra`: the full gate stays
    authoritative, and the mismatch is unresolved pending investigation.

The existing fleet and Windows checks are part of BOTH plans, so they are listed and
required to have a result but do not enter the net cost.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys

# The full backend path the selection would replace, by job id, with the display-name prefix
# GitHub reports for each (matrix legs share the prefix).
FULL_JOBS = {
    "backend-sqlite": "Backend tests (SQLite)",
    "backend-sqlite-ratchet": "Backend every-tool ratchet",
    "backend-postgres": "Backend tests (Postgres",
    "backend-packaging": "Backend wheel installs",
}
# Kept in the cheaper plan unchanged.
COMMON_JOBS = {
    "fleet": "Fleet supervisor tests",
    "windows-fleet": "Fleet tests (Windows)",
    "windows-shard-check": "Windows shards cover the whole fleet suite",
}
# Full-path reasons that only say the diff is not a fleet-only diff. Every other full-path
# reason means the selection could not classify its input.
NOT_ELIGIBLE = ("outside fleet:", "no backend comparison")
ENGINE = "sqlite"
REPRODUCE = ("Keep the full gate authoritative. Reproduce the named failure on the same head "
             "and engine; no automatic revert or flake waiver.")


def _parse_time(value: str | None) -> _dt.datetime | None:
    if not value or value.startswith("0001-"):
        return None
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _job_seconds(jobs: list[dict], prefix: str) -> float | None:
    """Summed runner seconds of every job named `prefix…`, or None if any is unmeasured."""
    rows = [j for j in jobs if str(j.get("name", "")).startswith(prefix)]
    if not rows:
        return None
    total = 0.0
    for row in rows:
        start, end = _parse_time(row.get("startedAt")), _parse_time(row.get("completedAt"))
        if start is None or end is None or end < start:
            return None
        total += (end - start).total_seconds()
    return total


def cost(jobs: list[dict], shadow_seconds: float | None) -> dict:
    full = {name: _job_seconds(jobs, prefix) for name, prefix in FULL_JOBS.items()}
    common = {name: _job_seconds(jobs, prefix) for name, prefix in COMMON_JOBS.items()}
    record = {"full_seconds": full, "common_seconds": common, "shadow_seconds": shadow_seconds,
              "includes": "shadow job checkout, venv and install overhead"}
    if shadow_seconds is None or any(v is None for v in full.values()):
        record["net_seconds"] = "unmeasured"
    else:
        # Positive means the selection would have spent fewer runner-seconds than the full path.
        record["net_seconds"] = round(sum(full.values()) - shadow_seconds, 1)
    return record


def compare(plan: dict, needs: dict, shadow: str, *, jobs: list[dict] | None = None,
            shadow_seconds: float | None = None, shadow_tree: str = "",
            full_tree: str = "") -> dict:
    """The record for one run. `shadow` is `success`, `failure` or anything else (not run).

    `shadow_tree` is the commit the selection ran on, `full_tree` the one the compared jobs
    ran on.
    """
    reasons = list(plan.get("reasons") or [])
    record = {"plan": plan.get("mode", "unknown"), "tests": plan.get("tests", []),
              "engine": ENGINE, "reasons": reasons, "shadow": shadow,
              "results": {n: (needs.get(n) or {}).get("result", "missing")
                          for n in (*FULL_JOBS, *COMMON_JOBS)},
              "tree": {"shadow": shadow_tree or "unrecorded", "full": full_tree or "unrecorded"},
              "suite_green": "never emitted by this experiment"}
    record["cost"] = cost(jobs or [], shadow_seconds if plan.get("mode") == "shadow" else None)

    def done(verdict: str, blocks: bool, why: str) -> dict:
        record.update(verdict=verdict, blocks_promotion=blocks,
                      counts_toward_promotion=verdict == "agree", why=why)
        return record

    if plan.get("mode") != "shadow":
        why = reasons[0] if reasons else "no plan"
        if why.startswith(NOT_ELIGIBLE):
            return done("full_path", False, f"not a fleet-only change: {why}")
        return done("full_path", True, f"selection could not classify its input: {why}")

    if not shadow_tree or not full_tree or shadow_tree != full_tree:
        return done("unresolved", True,
                    f"the two sides did not run one recorded tree: the selection on "
                    f"{record['tree']['shadow']}, the full gate on {record['tree']['full']}")
    missing = sorted(n for n, r in record["results"].items() if r not in ("success", "failure"))
    if missing:
        return done("unresolved", True,
                    "no result to compare from " + ", ".join(
                        f"{n} ({record['results'][n]})" for n in missing))
    if shadow not in ("success", "failure"):
        return done("unresolved", True, f"the shadow selection has no result ({shadow})")

    full_failed = sorted(n for n in FULL_JOBS if record["results"][n] == "failure")
    if full_failed and shadow == "success":
        return done("missed", True,
                    f"failure seen only by the full suite: {', '.join(full_failed)}. {REPRODUCE}")
    if shadow == "failure" and not full_failed:
        return done("extra", True,
                    f"the selection failed where the full suite passed. {REPRODUCE} "
                    "A failure that does not reproduce stays unresolved pending investigation.")
    return done("agree", False, "the selection and the full gate reached the same result")


def _summary(record: dict) -> str:
    lines = [f"## Fleet-only shadow selection: `{record['verdict']}` (advisory)", "",
             "Not a required check. Emits no `suite_green`; the `CI` gate decides this run.", "",
             f"- plan: {record['plan']} ({record['engine']}), shadow result: {record['shadow']}",
             f"- tree: selection on {record['tree']['shadow']}, full gate on "
             f"{record['tree']['full']}",
             f"- blocks promotion: {record['blocks_promotion']}",
             f"- why: {record['why']}",
             f"- net runner seconds: {record['cost']['net_seconds']}"]
    lines += [f"- selected: `{t}`" for t in record["tests"]]
    lines += [f"- {r}" for r in record["reasons"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--plan-file", required=True)
    ap.add_argument("--needs-json", required=True)
    ap.add_argument("--shadow", default="not-run")
    ap.add_argument("--shadow-tree", default="", help="commit the selection ran on")
    ap.add_argument("--full-tree", default="", help="commit the compared jobs ran on")
    ap.add_argument("--jobs-file", default="")
    ap.add_argument("--started", default="", help="epoch seconds the shadow job started")
    ap.add_argument("--finished", default="", help="epoch seconds the selection finished")
    ap.add_argument("--out", default="")
    ap.add_argument("--summary", default="")
    args = ap.parse_args(argv)

    try:
        with open(args.plan_file, encoding="utf-8") as fh:
            plan = json.load(fh)
    except (OSError, ValueError) as e:
        plan = {"mode": "full", "reasons": [f"plan not readable: {e}"]}
    try:
        needs = json.loads(args.needs_json or "{}")
    except ValueError:
        needs = {}
    jobs: list[dict] = []
    if args.jobs_file:
        try:
            with open(args.jobs_file, encoding="utf-8") as fh:
                jobs = json.load(fh).get("jobs") or []
        except (OSError, ValueError, AttributeError):
            jobs = []
    try:
        seconds = float(args.finished) - float(args.started)
    except ValueError:
        seconds = None

    record = compare(plan, needs, args.shadow, jobs=jobs, shadow_seconds=seconds,
                     shadow_tree=args.shadow_tree.strip(), full_tree=args.full_tree.strip())
    text = json.dumps(record, indent=2, sort_keys=True)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(_summary(record))
    return 0  # advisory: the record is the output, never the exit code


if __name__ == "__main__":
    sys.exit(main())
