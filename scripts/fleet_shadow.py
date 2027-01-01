#!/usr/bin/env python3
"""Compare a cheaper backend selection with the full gate, and measure the small check.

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

GRPH-3611 (GRPH-P172 v1.1) measures the small backend check from `scan_ci.py --backend-plan`
beside the full results CI already produced. It runs no test. On a pull request the
comparison is a step of the existing `CI` job, never a check of its own: a pending or failed
advisory job would hold the PR. A failure the small check would leave to the group is
expected and is not a fault. `--replay` classifies recorded failed heads; `--small-check`
records one run; `--report` estimates group failures and machine time.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request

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

# ---- the small backend check beside full CI (GRPH-3611) ---------------------------------

CLASSES = ("caught", "left_to_group", "host_fault", "migration_heads", "incomplete")
SINCE = "2026-12-17"
SWITCH_DAYS = 7
SWITCH_RUNS = 100
GROUP_SIZES = (2, 3, 4, 5)
FAILED_TEST = re.compile(r"^(?:FAILED|ERROR)\s+(\S+::\S+)", re.MULTILINE)
_LOG_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?", re.MULTILINE)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MIGRATION_HEADS = re.compile(
    r"Multiple head revisions are present|Multiple heads are present|"
    r"The script directory has multiple heads",
    re.IGNORECASE)
HOST_FAULT = re.compile(
    r"has exceeded the maximum execution time|killed by .*timeout|"
    r"MemoryError|Cannot allocate memory|oom_kill|Out of memory",
    re.IGNORECASE)
BACKEND_JOB = re.compile(r"^Backend tests \((SQLite|Postgres)")
TIMEOUT_CONCLUSIONS = ("cancelled", "timed_out")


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


def plain_log(text: str) -> str:
    return _LOG_STAMP.sub("", _ANSI.sub("", (text or "").replace("\r\n", "\n")))


def failing_ids(log: str) -> list[str]:
    """Every distinct pytest node id in `log`, in first-seen order."""
    seen: list[str] = []
    for match in FAILED_TEST.finditer(plain_log(log)):
        test = match.group(1)
        if test not in seen:
            seen.append(test)
    return seen


def test_file(node_id: str) -> str:
    """Repo path of the test file a pytest node id names."""
    path = (node_id or "").split("::", 1)[0].replace("\\", "/")
    if path.startswith("backend/"):
        return path
    if path.startswith("tests/"):
        return "backend/" + path
    return path


def is_backend_test(node_id: str) -> bool:
    path = test_file(node_id)
    return path.startswith("backend/tests/") and path.endswith(".py")


def selected_files(plan: dict) -> set[str]:
    out = set()
    for row in plan.get("tests") or []:
        if isinstance(row, dict) and row.get("path"):
            out.add(row["path"])
        elif isinstance(row, str):
            out.add(row)
    return out


def _job_name(job: dict) -> str:
    return str(job.get("name") or job.get("job") or "")


def _job_conclusion(job: dict) -> str:
    return str(job.get("conclusion") or job.get("result") or "").lower()


def backend_jobs(jobs: list[dict]) -> list[dict]:
    return [j for j in jobs if BACKEND_JOB.search(_job_name(j))]


def backend_seconds(jobs: list[dict]) -> float | None:
    rows = backend_jobs(jobs)
    if not rows:
        sqlite = _job_seconds(jobs, FULL_JOBS["backend-sqlite"])
        postgres = _job_seconds(jobs, FULL_JOBS["backend-postgres"])
        if sqlite is None and postgres is None:
            return None
        return (sqlite or 0.0) + (postgres or 0.0)
    total = 0.0
    for row in rows:
        start = _parse_time(row.get("startedAt") or row.get("started_at"))
        end = _parse_time(row.get("completedAt") or row.get("completed_at"))
        if start is None or end is None or end < start:
            return None
        total += (end - start).total_seconds()
    return total


def _backend_failed(jobs: list[dict], needs: dict | None = None) -> bool:
    if any(_job_conclusion(j) in ("failure", "cancelled", "timed_out") for j in backend_jobs(jobs)):
        return True
    if needs:
        return any((needs.get(name) or {}).get("result") not in (None, "success", "skipped")
                   for name in ("backend-sqlite", "backend-postgres", "backend-sqlite-ratchet"))
    return False


def _host_fault(jobs: list[dict], log: str) -> bool:
    if HOST_FAULT.search(plain_log(log)):
        return True
    for job in backend_jobs(jobs) or jobs:
        conclusion = _job_conclusion(job)
        if conclusion in TIMEOUT_CONCLUSIONS:
            return True
        steps = job.get("steps") or []
        if any(str(s.get("conclusion") or "").lower() in TIMEOUT_CONCLUSIONS
               and "pytest" in str(s.get("name") or "").lower() for s in steps):
            return True
    return False


def classify_head(*, plan: dict | None, failed_tests: list[str], log: str = "",
                  log_complete: bool = False, recorded_total: int | None = None,
                  jobs: list[dict] | None = None, needs: dict | None = None) -> dict:
    """Put one failed head in exactly one class.

    A named test the small check selected proves `caught`. Proving `left_to_group` needs
    every failing backend test, so a record that kept only the first few names, or a log
    that could not be read, is `incomplete` unless a named selected test already decides it.
    """
    jobs = jobs or []
    text = plain_log(log)
    named = [t for t in failed_tests if is_backend_test(t)]
    from_log = [t for t in failing_ids(text) if is_backend_test(t)]
    tests = from_log or named
    complete = bool(log_complete and text) or (
        recorded_total is not None and recorded_total <= len(named) and bool(named))
    if from_log and (recorded_total is None or len(from_log) >= recorded_total):
        complete = True
        tests = from_log

    def done(klass: str, why: str) -> dict:
        selected = selected_files(plan or {})
        left = [t for t in tests if test_file(t) not in selected]
        caught = [t for t in tests if test_file(t) in selected]
        return {"class": klass, "why": why, "failed": tests, "caught": caught,
                "left_to_group": left, "complete_names": complete}

    if MIGRATION_HEADS.search(text) or any(MIGRATION_HEADS.search(t) for t in failed_tests):
        return done("migration_heads", "clashing migration heads")
    if _host_fault(jobs, text):
        return done("host_fault", "host fault or time limit")
    if plan is None or plan.get("mode") != "small":
        return done("incomplete", "the small check was not computed")
    if not tests:
        if _backend_failed(jobs, needs) and not complete:
            return done("incomplete",
                        "backend jobs failed and the job log was not read, so the failing "
                        "tests are unknown")
        if _backend_failed(jobs, needs):
            return done("host_fault", "backend jobs failed with no failing test named")
        return done("incomplete", "no backend test failure to compare")
    selected = selected_files(plan)
    if any(test_file(t) in selected for t in tests):
        return done("caught", "the small check selected a failing test")
    if not complete:
        return done("incomplete",
                    "records keep only the first few test names and the job log was not read")
    return done("left_to_group",
                "every failing backend test was left to the group; that is expected")


def estimate_seconds(plan: dict, jobs: list[dict], *, test_files: int) -> dict:
    """Machine time of the small check as a share of this run's backend jobs.

    The share is selected test files over every backend test file. It is an estimate: this
    comparison runs no test.
    """
    full = backend_seconds(jobs)
    selected = len(selected_files(plan))
    share = (selected / test_files) if test_files else None
    small = None if full is None or share is None else round(full * share, 1)
    return {"full_backend_seconds": None if full is None else round(full, 1),
            "selected_files": selected, "test_files": test_files,
            "share": None if share is None else round(share, 4),
            "small_check_seconds": small,
            "estimated_machine_seconds": small}


def compare_small_check(plan: dict, *, failed_tests: list[str] | None = None, log: str = "",
                        jobs: list[dict] | None = None, needs: dict | None = None,
                        test_files: int = 0, recorded_total: int | None = None,
                        log_complete: bool = False) -> dict:
    """One present run: the list, the failures, and what the small check would leave."""
    jobs = jobs or []
    tests = list(failed_tests or []) or failing_ids(log)
    classified = classify_head(plan=plan, failed_tests=tests, log=log,
                               log_complete=log_complete or bool(log),
                               recorded_total=recorded_total, jobs=jobs, needs=needs)
    selected = selected_files(plan)
    backend_failed = [t for t in tests if is_backend_test(t)]
    left = [t for t in backend_failed if test_file(t) not in selected]
    caught = [t for t in backend_failed if test_file(t) in selected]
    cost = estimate_seconds(plan, jobs, test_files=test_files)
    return {
        "list": [row["path"] if isinstance(row, dict) else row
                 for row in (plan.get("tests") or [])],
        "reasons": list(plan.get("reasons") or []),
        "left_out": plan.get("left_out") or [],
        "full_run_in_group": plan.get("full_run_in_group") or [],
        "failed": backend_failed,
        "caught": caught,
        "left_to_group": left,
        "left_to_group_is_fault": False,
        "class": classified["class"] if backend_failed or _backend_failed(jobs, needs) else "passed",
        "why": classified["why"] if backend_failed or _backend_failed(jobs, needs)
        else "the full backend results passed",
        "cost": cost,
        "runs_no_test": True,
        "suite_green": "never emitted by this comparison",
    }


def _count_classes(rows: list[dict]) -> dict:
    counts = {name: 0 for name in CLASSES}
    for row in rows:
        klass = row.get("class")
        if klass in counts:
            counts[klass] += 1
    counts["total"] = sum(counts[name] for name in CLASSES)
    counts["heads"] = len(rows)
    counts["totals_add_up"] = counts["total"] == counts["heads"]
    return counts


def replay_heads(heads: list[dict], *, plan_for=None) -> dict:
    """Classify every recorded failed head. `plan_for(head)` returns a backend_plan dict."""
    rows = []
    for head in heads:
        plan = head.get("plan")
        if plan is None and plan_for is not None:
            try:
                plan = plan_for(head)
            except Exception as e:  # noqa: BLE001 — a missing plan is incomplete, not a crash
                plan = None
                head = {**head, "plan_error": str(e)}
        classified = classify_head(
            plan=plan, failed_tests=list(head.get("failed_tests") or []),
            log=str(head.get("log") or ""), log_complete=bool(head.get("log_complete")),
            recorded_total=head.get("recorded_total"), jobs=list(head.get("jobs") or []),
            needs=head.get("needs"))
        rows.append({"commit": head.get("commit") or head.get("head") or "",
                     "base": head.get("base") or "",
                     "class": classified["class"], "why": classified["why"],
                     "failed": classified["failed"],
                     "caught": classified["caught"],
                     "left_to_group": classified["left_to_group"],
                     "plan_tests": sorted(selected_files(plan or {})),
                     "reasons": list((plan or {}).get("reasons") or [])})
    counts = _count_classes(rows)
    left_out: dict[str, int] = {}
    for row in rows:
        for test in row["left_to_group"]:
            left_out[test] = left_out.get(test, 0) + 1
    return {"since": SINCE, "heads": rows, "counts": counts,
            "left_out_most_often": dict(sorted(left_out.items(),
                                               key=lambda kv: (-kv[1], kv[0]))[:20])}


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _trial_stats(trial: dict | None) -> dict:
    if not trial:
        return {"recorded": False, "n": 0, "fail_rate": None, "sizes": {}}
    results = list(trial.get("results") or [])
    sizes: dict[str, int] = {}
    failed = 0
    for row in results:
        size = row.get("size") or len(row.get("heads") or row.get("members") or [])
        if size:
            sizes[str(size)] = sizes.get(str(size), 0) + 1
        conclusion = str(row.get("conclusion") or row.get("result") or "").lower()
        if row.get("failed") or conclusion in ("failure", "failed"):
            failed += 1
    n = len(results)
    return {"recorded": True, "n": n, "failed": failed,
            "fail_rate": None if not n else round(failed / n, 4),
            "sizes": sizes}


def report(replay: dict | None, present: list[dict], *, trial: dict | None = None,
           today_seconds: float | None = None) -> dict:
    """Days, runs, failures, group estimates, and machine time with failed groups."""
    replay = replay or {"heads": [], "counts": _count_classes([]), "left_out_most_often": {}}
    counts = replay.get("counts") or _count_classes(replay.get("heads") or [])
    stamps = []
    for row in present:
        when = _parse_time(str(row.get("at") or row.get("created_at") or ""))
        if when:
            stamps.append(when)
    days = 0
    if stamps:
        days = max(1, (max(stamps) - min(stamps)).days + 1)
    runs = len(present)
    present_failed = [r for r in present if r.get("failed")]
    present_caught = [r for r in present_failed if r.get("caught") and not r.get("left_to_group")]
    present_left = [r for r in present if r.get("left_to_group")]
    real_failures = counts.get("caught", 0) + counts.get("left_to_group", 0) + len(present_failed)
    caught = counts.get("caught", 0) + sum(1 for r in present_failed if r.get("caught"))
    left = counts.get("left_to_group", 0) + len(present_left)
    decided = counts.get("caught", 0) + counts.get("left_to_group", 0) + len(
        [r for r in present if r.get("class") in ("caught", "left_to_group", "passed")])
    p_left = (left / runs) if runs else (
        (counts.get("left_to_group", 0) / decided) if decided else 0.0)
    group_fail = {str(n): round(1 - (1 - p_left) ** n, 4) for n in GROUP_SIZES}

    fulls = [r["cost"]["full_backend_seconds"] for r in present
             if isinstance(r.get("cost"), dict)
             and isinstance(r["cost"].get("full_backend_seconds"), (int, float))]
    smalls = [r["cost"]["small_check_seconds"] for r in present
              if isinstance(r.get("cost"), dict)
              and isinstance(r["cost"].get("small_check_seconds"), (int, float))]
    today = today_seconds if today_seconds is not None else _median(fulls)
    small = _median(smalls)
    machine = {}
    if today is not None and small is not None:
        for n in (1, *GROUP_SIZES):
            fail = 0.0 if n == 1 else group_fail[str(n)]
            # One small check per change, one full run per group, and a failed group pays
            # another full run plus one split run per member.
            per = small + (today / n) + fail * (today + today)
            machine[str(n)] = round(per, 1)
    left_out = dict(replay.get("left_out_most_often") or {})
    for row in present:
        for test in row.get("left_to_group") or []:
            left_out[test] = left_out.get(test, 0) + 1
    half = None if today is None else round(today / 2, 1)
    estimated = machine.get("4")
    ready = bool(days >= SWITCH_DAYS and runs >= SWITCH_RUNS and estimated is not None
                 and half is not None and estimated <= half)
    return {
        "days": days, "runs": runs, "real_failures": real_failures,
        "caught": caught, "left_to_group": left,
        "replay": counts,
        "present_failures": len(present_failed),
        "present_caught": len(present_caught),
        "present_left_to_group": len(present_left),
        "group_fail_rate": group_fail,
        "p_left_to_group": round(p_left, 4),
        "today_machine_seconds": today,
        "small_check_seconds": small,
        "machine_time_per_merged_change": machine,
        "half_of_today": half,
        "switch": {"days": days, "days_needed": SWITCH_DAYS, "runs": runs,
                   "runs_needed": SWITCH_RUNS, "estimated_group_4": estimated,
                   "half_of_today": half, "ready": ready},
        "left_out_most_often": dict(sorted(left_out.items(),
                                           key=lambda kv: (-kv[1], kv[0]))[:20]),
        "trial": _trial_stats(trial),
        "left_to_group_is_fault": False,
    }


def _small_summary(record: dict) -> str:
    cost = record.get("cost") or {}
    lines = ["## Small backend check beside full CI (advisory)", "",
             "Not a check of its own. Runs no test. A failure left to the group is expected.",
             "",
             f"- selected: {len(record.get('list') or [])} test files",
             f"- failed: {', '.join(record.get('failed') or []) or 'none'}",
             f"- left to the group: {', '.join(record.get('left_to_group') or []) or 'none'}",
             f"- estimated small-check seconds: {cost.get('small_check_seconds')}",
             f"- class: {record.get('class')}"]
    return "\n".join(lines) + "\n"


def _report_summary(record: dict) -> str:
    switch = record.get("switch") or {}
    lines = ["## Small-check measurement", "",
             f"- days: {record.get('days')} (need {SWITCH_DAYS})",
             f"- runs: {record.get('runs')} (need {SWITCH_RUNS})",
             f"- real failures: {record.get('real_failures')}",
             f"- caught by the small check: {record.get('caught')}",
             f"- left to the group: {record.get('left_to_group')}",
             f"- machine time per merged change (group of 4): "
             f"{(record.get('machine_time_per_merged_change') or {}).get('4')}",
             f"- half of today: {record.get('half_of_today')}",
             f"- switch ready: {switch.get('ready')}"]
    replay = record.get("replay") or {}
    if replay:
        lines.append("- replay totals add up: " + str(replay.get("totals_add_up")))
        for name in CLASSES:
            lines.append(f"- replay {name}: {replay.get(name, 0)}")
    left = record.get("left_out_most_often") or {}
    if left:
        lines.append("- tests left out most often:")
        lines += [f"  - `{name}` ({n})" for name, n in list(left.items())[:10]]
    return "\n".join(lines) + "\n"


def _github_json(url: str, token: str = "") -> dict | list | None:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "graphban-small-check"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError):
        return None


def _github_text(url: str, token: str = "") -> str | None:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "graphban-small-check"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def fetch_job_logs(jobs: list[dict], repo: str, token: str) -> tuple[str, bool]:
    """Logs of red backend jobs. `(text, complete)`; unread logs are not empty logs."""
    parts: list[str] = []
    complete = True
    asked = False
    for job in jobs:
        if _job_conclusion(job) not in ("failure", "cancelled", "timed_out"):
            continue
        if not BACKEND_JOB.search(_job_name(job)):
            continue
        asked = True
        jid = job.get("id") or job.get("databaseId")
        if not jid or not repo:
            complete = False
            continue
        text = _github_text(
            f"https://api.github.com/repos/{repo}/actions/jobs/{jid}/logs", token)
        if text is None:
            complete = False
        else:
            parts.append(text)
    if not asked:
        return "", True
    return "\n".join(parts), complete and bool(parts)


def collect_failed_heads(repo: str, *, since: str = SINCE, limit: int = 100,
                         token: str = "") -> list[dict]:
    """Failed CI heads since `since`. Logs are read when a token can fetch them."""
    heads: list[dict] = []
    page = 1
    while len(heads) < limit and page <= 10:
        data = _github_json(
            f"https://api.github.com/repos/{repo}/actions/workflows/ci.yml/runs"
            f"?status=failure&per_page=50&page={page}", token)
        if not isinstance(data, dict):
            break
        runs = data.get("workflow_runs") or []
        if not runs:
            break
        stop = False
        for run in runs:
            created = str(run.get("created_at") or "")
            if created[:10] < since:
                stop = True
                continue
            jobs_data = _github_json(
                f"https://api.github.com/repos/{repo}/actions/runs/{run['id']}/jobs"
                f"?per_page=100", token) or {}
            jobs = jobs_data.get("jobs") or [] if isinstance(jobs_data, dict) else []
            log_parts = []
            log_complete = True
            for job in jobs:
                if _job_conclusion(job) not in ("failure", "cancelled", "timed_out"):
                    continue
                if not BACKEND_JOB.search(_job_name(job)) and "CI" != _job_name(job):
                    continue
                text = _github_text(
                    f"https://api.github.com/repos/{repo}/actions/jobs/{job['id']}/logs",
                    token) if token else None
                if text is None:
                    log_complete = False
                else:
                    log_parts.append(text)
            log = "\n".join(log_parts)
            heads.append({
                "commit": run.get("head_sha") or "",
                "base": ((run.get("pull_requests") or [{}])[0] or {}).get("base", {}).get("sha")
                or "",
                "run_id": run.get("id"),
                "created_at": created,
                "event": run.get("event"),
                "jobs": jobs,
                "log": log,
                "log_complete": log_complete and bool(log_parts),
                "failed_tests": failing_ids(log),
            })
            if len(heads) >= limit:
                break
        if stop:
            break
        page += 1
    return heads


def _plan_for_head(repo: pathlib.Path, head: dict) -> dict | None:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import scan_ci  # noqa: E402
    commit, base = head.get("commit") or "", head.get("base") or ""
    if not commit:
        return None
    if not base:
        try:
            base = scan_ci._git(repo, "rev-parse", f"{commit}^").strip()
        except scan_ci.DiffError:
            return None
    try:
        files = scan_ci.changed_files(repo, base, commit)
    except scan_ci.DiffError:
        return None
    return scan_ci.backend_plan(repo, files)


def _load_json(path: str, default):
    if not path:
        return default
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write(path: str, payload: dict) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True)
    print(text)
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")


def _fleet_main(args: argparse.Namespace) -> int:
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
        loaded = _load_json(args.jobs_file, {})
        jobs = loaded.get("jobs") or [] if isinstance(loaded, dict) else []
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


def _small_main(args: argparse.Namespace) -> int:
    plan = _load_json(args.plan_file, {})
    if not isinstance(plan, dict) or not plan:
        plan = {"mode": "unknown", "tests": [], "reasons": ["plan not readable"]}
    needs = {}
    try:
        needs = json.loads(args.needs_json or "{}")
    except ValueError:
        needs = {}
    jobs_loaded = _load_json(args.jobs_file, {}) if args.jobs_file else {}
    jobs = jobs_loaded.get("jobs") or [] if isinstance(jobs_loaded, dict) else []
    log = ""
    if args.log_file:
        try:
            log = pathlib.Path(args.log_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            log = ""
    log_complete = bool(failing_ids(log) or (log and not _backend_failed(jobs, needs)))
    token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    github_repo = args.github_repo or os.environ.get("GITHUB_REPOSITORY") or ""
    if (not failing_ids(log)) and jobs and github_repo:
        fetched, complete = fetch_job_logs(jobs, github_repo, token)
        if fetched:
            log = fetched
        log_complete = complete
    repo = pathlib.Path(args.repo).resolve()
    test_files = len(list((repo / "backend/tests").glob("test_*.py")))
    record = compare_small_check(plan, log=log, jobs=jobs, needs=needs, test_files=test_files,
                                 log_complete=log_complete)
    record["commit"] = args.head
    record["base"] = args.base
    record["at"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write(args.out, record)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(_small_summary(record))
    return 0


def _replay_main(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    heads = _load_json(args.records, []) if args.records else []
    if not isinstance(heads, list):
        heads = []
    token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if args.github_repo:
        heads = collect_failed_heads(args.github_repo, since=args.since, limit=args.limit,
                                     token=token)
    replay = replay_heads(heads, plan_for=lambda head: _plan_for_head(repo, head))
    _write(args.out, replay)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(_report_summary(report(replay, [])))
    return 0


def _report_main(args: argparse.Namespace) -> int:
    replay = _load_json(args.replay_file, {}) if args.replay_file else {}
    present = _load_json(args.present_file, []) if args.present_file else []
    if isinstance(present, dict):
        present = present.get("runs") or present.get("records") or [present]
    if not isinstance(present, list):
        present = []
    trial = _load_json(args.trial_file, None) if args.trial_file else None
    record = report(replay if isinstance(replay, dict) else {}, present, trial=trial)
    _write(args.out, record)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(_report_summary(record))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--plan-file", default="")
    ap.add_argument("--needs-json", default="{}")
    ap.add_argument("--shadow", default="not-run")
    ap.add_argument("--shadow-tree", default="", help="commit the selection ran on")
    ap.add_argument("--full-tree", default="", help="commit the compared jobs ran on")
    ap.add_argument("--jobs-file", default="")
    ap.add_argument("--started", default="", help="epoch seconds the shadow job started")
    ap.add_argument("--finished", default="", help="epoch seconds the selection finished")
    ap.add_argument("--out", default="")
    ap.add_argument("--summary", default="")
    ap.add_argument("--small-check", action="store_true",
                    help="compare the small backend check with this run's full results")
    ap.add_argument("--replay", action="store_true",
                    help="classify recorded failed heads against the small check")
    ap.add_argument("--report", action="store_true",
                    help="estimate group failures and machine time from replay and present runs")
    ap.add_argument("--log-file", default="")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="")
    ap.add_argument("--records", default="", help="JSON list of failed heads to replay")
    ap.add_argument("--github-repo", default="", help="owner/name to collect failed CI heads")
    ap.add_argument("--since", default=SINCE)
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--token", default="")
    ap.add_argument("--replay-file", default="")
    ap.add_argument("--present-file", default="")
    ap.add_argument("--trial-file", default="")
    args = ap.parse_args(argv)

    if args.small_check:
        return _small_main(args)
    if args.replay:
        return _replay_main(args)
    if args.report:
        return _report_main(args)
    if not args.plan_file:
        ap.error("--plan-file is required")
    return _fleet_main(args)


if __name__ == "__main__":
    sys.exit(main())
