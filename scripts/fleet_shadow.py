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
expected and is not a fault.

  --small-check  records one PR run: the list, the failures, what would be left to the group.
  --collect      downloads every run's record and joins them, one per head and run.
  --replay       puts every failed backend head since 17 December in exactly one class.
  --report       estimates group failures and machine time per merged change.

Every rate in the report comes from the PR runs. The replay holds only failed heads, so its
counts are shown beside them and never added to them.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import io
import json
import os
import pathlib
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
import zipfile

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


# ---- the small backend check beside full CI (GRPH-3611) ---------------------------------

CLASSES = ("caught", "left_to_group", "host_fault", "migration_heads", "incomplete")
#: A PR run counts towards the switch only when it was decided and every backend job of it
#: finished. A run a newer push cancelled is `superseded`: its `CI` job still runs and still
#: leaves a record, but it is not a completed run.
DECIDED = ("passed", "caught", "left_to_group", "migration_heads")
SUPERSEDED = "superseded"
FINISHED = ("success", "failure")
#: One row per head. When a head has several failed runs, the head takes the first of these
#: any run reached: a real failure in one run outranks a machine fault in another.
HEAD_ORDER = ("migration_heads", "caught", "left_to_group", "host_fault", "incomplete")
SINCE = "2026-12-17"
SWITCH_DAYS = 7
SWITCH_RUNS = 100
GROUP_SIZES = (2, 3, 4, 5)
#: Groups start at 3 and the owner can raise them to 4 or 5 (GRPH-P172, decided 2027-01-01).
SWITCH_SIZES = (3, 4, 5)
#: The small check runs once on each engine, so it pays a job's setup twice.
SMALL_CHECK_JOBS = 2
WEIGHTS = "backend/tests/shard_weights.json"
ARTIFACT = "small-check"
API = "https://api.github.com"
#: One download may take this long, and all the logs of one run this long together. Both fit
#: inside the `timeout-minutes` of the CI step, so a slow download costs a log, not the record.
LOG_TIMEOUT = 45.0
LOG_BUDGET = 150.0
MAX_BYTES = 200 * 1024 * 1024
#: GitHub allows an account 5,000 requests an hour, and the owner's sessions and the fleet's
#: drains share them. A full replay takes about that many. Reading stops while this many
#: are left, and never uses more than six tenths of a smaller limit.
KEEP_REQUESTS = 2000
FAILED_TEST = re.compile(r"^(?:FAILED|ERROR)\s+(\S+?\.py(?:::\S+)?)", re.MULTILINE)
_LOG_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?", re.MULTILINE)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MIGRATION_HEADS = re.compile(
    r"Multiple head revisions are present|Multiple heads are present|"
    r"The script directory has multiple heads",
    re.IGNORECASE)
#: The machine failed under the run. Test failures beside one of these prove nothing.
HOST_FAULT = re.compile(
    r"MemoryError|Cannot allocate memory|oom[-_ ]kill|Out of memory|No space left on device|"
    r"The runner has received a shutdown signal|lost communication with the server",
    re.IGNORECASE)
#: A job or step stopped by its time limit. What ran before it is still real.
TIME_LIMIT = re.compile(
    r"has exceeded the maximum execution time|has timed out after \d+ minutes?",
    re.IGNORECASE)
#: A failed receipt says this only when the killed job's own log named its time limit
#: (scripts/attest_ci.py `killed_jobs`). Otherwise it says "its timeout-minutes, or a cancel".
RECEIPT_TIME_LIMIT = re.compile(r"killed by its \d+-minute timeout-minutes")
BACKEND_JOB = re.compile(r"^Backend tests \((SQLite|Postgres)")
BACKEND_NEEDS = ("backend-sqlite", "backend-postgres")
RED = ("failure", "cancelled", "timed_out")
TIMEOUT_CONCLUSIONS = ("cancelled", "timed_out")
_RUN_REF = re.compile(r"/actions/runs/(\d+)(?:/attempts/(\d+))?")
_TOTAL_NAMED = re.compile(r"(\d+) tests failed in total, (\d+) named")
#: scripts/attest_ci.py names at most this many tests in a failed receipt.
RECEIPT_NAMES = 5


def plain_log(text: str) -> str:
    return _LOG_STAMP.sub("", _ANSI.sub("", (text or "").replace("\r\n", "\n")))


def log_digest(text: str) -> str:
    """The lines of a job log this comparison reads, and nothing else.

    A backend job log is several megabytes. Only the failing-test lines and the lines that
    name clashing migration heads, a host fault or a time limit decide a class.
    """
    keep = []
    for line in plain_log(text).splitlines():
        if (FAILED_TEST.match(line) or MIGRATION_HEADS.search(line)
                or HOST_FAULT.search(line) or TIME_LIMIT.search(line)):
            keep.append(line[:400])
    return "\n".join(keep)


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
    return [j for j in jobs if isinstance(j, dict) and BACKEND_JOB.search(_job_name(j))]


def red_backend_jobs(jobs: list[dict]) -> list[dict]:
    return [j for j in backend_jobs(jobs) if _job_conclusion(j) in RED]


def _span(row: dict) -> float | None:
    start = _parse_time(row.get("startedAt") or row.get("started_at"))
    end = _parse_time(row.get("completedAt") or row.get("completed_at"))
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds()


def backend_durations(jobs: list[dict]) -> dict | None:
    """Runner seconds of this run's backend test jobs, and of their pytest steps.

    None when a job that ran has no measured time. `tests` is None when a job's pytest step
    was not timed, so the setup around it cannot be told apart from the tests.
    """
    rows = [j for j in backend_jobs(jobs) if _job_conclusion(j) != "skipped"]
    if not rows:
        return None
    full, tests, timed = 0.0, 0.0, True
    for row in rows:
        seconds = _span(row)
        if seconds is None:
            return None
        full += seconds
        spans = [_span(s) for s in row.get("steps") or []
                 if isinstance(s, dict) and "pytest" in str(s.get("name") or "").lower()]
        if not spans or None in spans:
            timed = False
        else:
            tests += sum(spans)
    return {"full": full, "tests": tests if timed else None, "jobs": len(rows)}


def backend_seconds(jobs: list[dict]) -> float | None:
    measured = backend_durations(jobs)
    return None if measured is None else measured["full"]


def _backend_failed(jobs: list[dict], needs: dict | None = None) -> bool:
    if red_backend_jobs(jobs):
        return True
    if needs:
        return any((needs.get(name) or {}).get("result") not in (None, "success", "skipped")
                   for name in BACKEND_NEEDS)
    return False


def backend_finished(jobs: list[dict]) -> bool:
    """Every backend test job of the run ran to its end: none cancelled, killed or unread."""
    rows = [j for j in backend_jobs(jobs) if _job_conclusion(j) != "skipped"]
    return bool(rows) and all(_job_conclusion(j) in FINISHED for j in rows)


def backend_passed(jobs: list[dict], needs: dict | None = None) -> bool:
    """The run's own results say the backend tests passed. No result is not a pass."""
    rows = [j for j in backend_jobs(jobs) if _job_conclusion(j) != "skipped"]
    if rows:
        return all(_job_conclusion(j) == "success" for j in rows)
    return bool(needs) and all((needs.get(name) or {}).get("result") == "success"
                               for name in BACKEND_NEEDS)


def _stopped(jobs: list[dict], log: str) -> bool:
    """A backend job was stopped before it finished, so its list of failures is not whole."""
    if TIME_LIMIT.search(log):
        return True
    for job in backend_jobs(jobs):
        if _job_conclusion(job) in TIMEOUT_CONCLUSIONS:
            return True
        if any(str(s.get("conclusion") or "").lower() in TIMEOUT_CONCLUSIONS
               and "pytest" in str(s.get("name") or "").lower()
               for s in job.get("steps") or [] if isinstance(s, dict)):
            return True
    return False


def classify_head(*, plan: dict | None, failed_tests: list[str], log: str = "",
                  log_complete: bool = False, recorded_total: int | None = None,
                  jobs: list[dict] | None = None, needs: dict | None = None,
                  plan_error: str = "", time_limit_proved: bool = False) -> dict:
    """Put one failed run of a head in exactly one class.

    A named test the small check selected proves `caught`. Proving `left_to_group` needs
    every failing backend test: the log of every red backend job (`log_complete`), or a
    record that named as many tests as it counted (`recorded_total`), and no job stopped
    before it finished. Anything less is `incomplete`.

    `host_fault` needs the logs too. A stopped job whose log was not read may have failed a
    test before it was stopped, so it is `incomplete`. `time_limit_proved` is a receipt that
    read the time limit in the killed job's own log. A run that a newer push cancelled is
    not a failed head at all: the caller leaves it out before it gets here.
    """
    jobs = jobs or []
    text = plain_log(log)
    given = list(failed_tests or [])
    from_log = failing_ids(text)
    tests = [t for t in from_log + [g for g in given if g not in from_log]
             if is_backend_test(t)]
    killed = _stopped(jobs, text)
    names_whole = bool(log_complete) or (
        recorded_total is not None and bool(given) and recorded_total <= len(given))
    # A time limit read in one log says nothing about a log that was not read.
    limit_seen = time_limit_proved or (names_whole and bool(TIME_LIMIT.search(text)))
    complete = names_whole and not killed
    selected = selected_files(plan or {})
    caught = [t for t in tests if test_file(t) in selected]
    left = [t for t in tests if test_file(t) not in selected]

    def done(klass: str, why: str) -> dict:
        return {"class": klass, "why": why, "failed": tests, "caught": caught,
                "left_to_group": left, "complete_names": complete}

    if MIGRATION_HEADS.search(text) or any(MIGRATION_HEADS.search(t) for t in given):
        return done("migration_heads", "clashing migration heads")
    if HOST_FAULT.search(text):
        return done("host_fault", "the host failed under the run: memory, disk or a lost runner")
    if not tests:
        if killed and limit_seen:
            return done("host_fault",
                        "a backend job was stopped by its time limit and named no failing test")
        if killed and names_whole:
            return done("host_fault",
                        "a backend job was stopped before it finished, and the logs name no "
                        "time limit and no failing test")
        if killed:
            return done("incomplete",
                        "a backend job was stopped before it finished and its log was not "
                        "read, so a failing test or a time limit cannot be told apart")
        if not _backend_failed(jobs, needs):
            return done("incomplete", "no backend test failure to compare")
        if names_whole:
            return done("host_fault", "backend jobs failed and their logs name no failing test")
        return done("incomplete",
                    "backend jobs failed and the job log was not read, so the failing tests "
                    "are unknown")
    if plan is None or plan.get("mode") != "small":
        return done("incomplete", plan_error or "the small check was not computed")
    if caught:
        return done("caught", "the small check selected a failing test")
    if complete:
        return done("left_to_group",
                    "every failing backend test was left to the group; that is expected")
    if killed:
        return done("incomplete",
                    "a backend job was stopped before it finished, so a selected test may "
                    "have failed unseen")
    return done("incomplete",
                "records keep only the first few test names and the job log was not read")


def read_weights(repo: pathlib.Path, path: str = "") -> dict:
    """Measured seconds per test file, as the shards use them. Empty when unreadable."""
    loaded = _load_json(path or str(repo / WEIGHTS), {})
    if not isinstance(loaded, dict):
        return {}
    return {k: float(v) for k, v in loaded.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0}


def backend_test_files(repo: pathlib.Path) -> list[str]:
    return sorted(f"backend/tests/{p.name}" for p in (repo / "backend/tests").glob("test_*.py"))


def weight_share(selected: list[str], all_tests: list[str], weights: dict) -> dict:
    """The selected files' share of backend test time, by the shard weights.

    A file with no weight counts as the median weight, as backend/tests/sharding.py counts
    it, and is counted here so the reader knows how much of the share is assumed.
    """
    files = sorted(set(all_tests) | set(selected))
    picked = sorted(set(selected))

    def key(path: str) -> str:
        return path[len("backend/"):] if path.startswith("backend/") else path

    known = [weights[key(f)] for f in files if key(f) in weights]
    bare_files = [f for f in files if key(f) not in weights]
    bare_picked = [f for f in picked if key(f) not in weights]
    out = {"selected_files": len(picked), "test_files": len(files),
           "unweighted_files": len(bare_files), "unweighted_selected": len(bare_picked)}
    if not known:
        share = (len(picked) / len(files)) if files else None
        return {**out, "share": None if share is None else round(share, 4),
                "share_basis": "file count: no weight could be read"}
    median = statistics.median(known)
    total = sum(weights.get(key(f), median) for f in files)
    mine = sum(weights.get(key(f), median) for f in picked)
    return {**out, "share": round(mine / total, 4) if total else None,
            "share_basis": WEIGHTS, "selected_weight": round(mine, 2),
            "total_weight": round(total, 2), "unweighted_counted_as": round(median, 2)}


def estimate_seconds(plan: dict, jobs: list[dict], *, weights: dict | None = None,
                     all_tests: list[str] | None = None) -> dict:
    """Machine time the small check would have taken on this run. It runs no test.

    The selected files' share of test time comes from the shard weights. Where the pytest
    steps were timed, that share applies to them alone and each engine's job still pays its
    setup. Otherwise the share applies to the whole of the backend jobs.
    """
    share = weight_share(sorted(selected_files(plan)), list(all_tests or []), weights or {})
    measured = backend_durations(jobs)
    out = {**share, "full_backend_seconds": None, "test_seconds": None, "setup_seconds": None,
           "backend_jobs": 0, "small_check_jobs": SMALL_CHECK_JOBS,
           "small_check_seconds": None, "estimated_machine_seconds": None}
    if measured is None:
        return {**out, "estimate_basis": "the backend jobs of this run were not timed"}
    out.update(full_backend_seconds=round(measured["full"], 1), backend_jobs=measured["jobs"])
    if share["share"] is None:
        return {**out, "estimate_basis": "no backend test file was found to take a share of"}
    if measured["tests"] is None:
        small = measured["full"] * share["share"]
        basis = "share of the whole backend jobs: their pytest steps were not timed"
    else:
        setup = measured["full"] - measured["tests"]
        small = measured["tests"] * share["share"] + setup / measured["jobs"] * SMALL_CHECK_JOBS
        out.update(test_seconds=round(measured["tests"], 1), setup_seconds=round(setup, 1))
        basis = "share of the pytest steps, plus one job's setup for each engine"
    out.update(small_check_seconds=round(small, 1), estimated_machine_seconds=round(small, 1),
               estimate_basis=basis)
    return out


def compare_small_check(plan: dict, *, failed_tests: list[str] | None = None, log: str = "",
                        jobs: list[dict] | None = None, needs: dict | None = None,
                        weights: dict | None = None, all_tests: list[str] | None = None,
                        recorded_total: int | None = None, log_complete: bool = False,
                        logs: dict | None = None, run_cancelled: bool = False) -> dict:
    """One present run: the list, the failures, and what the small check would leave.

    `run_cancelled` is the run's own state (`job.status` in the workflow). A newer push
    cancels a PR's older run, and the `CI` job still runs there. That run is `superseded`,
    whatever its jobs say: it is not a completed run and not a failure of the change.
    """
    jobs = jobs or []
    found = classify_head(plan=plan, failed_tests=list(failed_tests or []), log=log,
                          log_complete=log_complete, recorded_total=recorded_total,
                          jobs=jobs, needs=needs)
    failed = bool(found["failed"]) or _backend_failed(jobs, needs)
    if run_cancelled:
        klass, why = SUPERSEDED, ("the run was cancelled before it finished: a newer push "
                                  "supersedes it, and it is not a completed run")
    elif failed:
        klass, why = found["class"], found["why"]
    elif backend_passed(jobs, needs):
        klass, why = "passed", "the full backend results passed"
    else:
        klass, why = "incomplete", "the backend results of this run were not read"
    return {
        "list": [row["path"] if isinstance(row, dict) else row
                 for row in (plan.get("tests") or [])],
        "reasons": list(plan.get("reasons") or []),
        "left_out": plan.get("left_out") or [],
        "full_run_in_group": plan.get("full_run_in_group") or [],
        "failed": found["failed"],
        "caught": found["caught"],
        "left_to_group": found["left_to_group"],
        "left_to_group_is_fault": False,
        # A run is left to the group only when this says so. A run with one test caught and
        # one left out is `caught`: the small check stops that PR before any group.
        "class": klass,
        "why": why,
        # Only a run whose backend jobs all ran to their end is a completed run, and only
        # such a run gives the time of one full backend run.
        "backend_jobs_finished": backend_finished(jobs),
        "run_cancelled": bool(run_cancelled),
        "cost": estimate_seconds(plan, jobs, weights=weights, all_tests=all_tests),
        "logs": {k: v for k, v in (logs or {}).items() if k != "text"},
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


def _most_often(rows: list[dict], limit: int = 20) -> dict:
    """Tests of the runs that were left to the group, most frequent first."""
    seen: dict[str, int] = {}
    for row in rows:
        if row.get("class") != "left_to_group":
            continue
        for test in row.get("left_to_group") or []:
            seen[test] = seen.get(test, 0) + 1
    return dict(sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))[:limit])


def replay_heads(heads: list[dict], *, plan_for=None) -> dict:
    """Classify every recorded failed head: one row per head, each in exactly one class.

    `heads` holds one entry per failed run. Entries that name the same commit are one head.
    `plan_for(head)` returns `(backend_plan, "")`, or `(None, why)` when the list could not
    be computed, for example because the commit is not in the checkout.
    """
    # A run that a newer push cancelled is not a failed head. It is counted, not classed.
    superseded = sum(1 for head in heads if head.get("superseded"))
    heads = [head for head in heads if not head.get("superseded")]
    by_commit: dict[str, list[dict]] = {}
    for n, head in enumerate(heads):
        commit = str(head.get("commit") or head.get("head") or "")
        by_commit.setdefault(commit or f"?{n}", []).append(head)
    rows = []
    for key, runs in by_commit.items():
        plan, plan_error = None, ""
        if plan_for is not None and any(r.get("plan") is None for r in runs):
            try:
                got = plan_for(runs[0])
            except Exception as e:  # noqa: BLE001 — a missing plan is incomplete, not a crash
                got = (None, f"the small check could not be computed: {e}")
            plan, plan_error = got if isinstance(got, tuple) else (got, "")
        found = []
        for run in runs:
            mine = run.get("plan") if run.get("plan") is not None else plan
            found.append((classify_head(
                plan=mine, failed_tests=list(run.get("failed_tests") or []),
                log=str(run.get("log") or ""), log_complete=bool(run.get("log_complete")),
                recorded_total=run.get("recorded_total"), jobs=list(run.get("jobs") or []),
                needs=run.get("needs"), plan_error=plan_error,
                time_limit_proved=bool(run.get("time_limit_proved"))), mine))
        best, mine = min(found, key=lambda pair: HEAD_ORDER.index(pair[0]["class"]))
        logs = [r.get("logs") or {} for r in runs]
        rows.append({"commit": "" if key.startswith("?") else key,
                     "base": next((str(r["base"]) for r in runs if r.get("base")), ""),
                     "class": best["class"], "why": best["why"],
                     "failed": best["failed"], "caught": best["caught"],
                     "left_to_group": best["left_to_group"],
                     "complete_names": best["complete_names"],
                     "failed_runs": len(runs),
                     "run_ids": [r["run_id"] for r in runs if r.get("run_id")],
                     "sources": sorted({str(r.get("source") or "given") for r in runs}),
                     "logs_asked": sum(int(x.get("asked") or 0) for x in logs),
                     "logs_read": sum(int(x.get("read") or 0) for x in logs),
                     "selected": len(selected_files(mine or {}))})
    counts = _count_classes(rows)
    return {"since": SINCE, "heads": rows, "counts": counts,
            "superseded_runs_left_out": superseded,
            "real_failures": counts["caught"] + counts["left_to_group"],
            "logs": {"asked": sum(r["logs_asked"] for r in rows),
                     "read": sum(r["logs_read"] for r in rows)},
            "left_out_most_often": _most_often(rows)}


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def split_runs(size: int) -> int:
    """Full runs a failed group of `size` costs beyond the run that failed.

    The trial splits a failed group by running every member alone on the base: one full run
    each (`evaluate_group` in fleet/src/gbfleet/scheduler.py). A change alone has nothing to
    split.
    """
    return size if size > 1 else 0


def _trial_stats(trial: dict | None) -> dict:
    """Group sizes and failures as the grouped trial recorded them (`group-trial.json`).

    A `stale` or `unknown` result says nothing about failure and is not counted. Trial
    groups hold changes that each passed the full suite alone, so a failure here is one the
    changes cause together.
    """
    empty = {"recorded": False, "groups": 0, "failed": 0, "fail_rate": None, "sizes": {}}
    if not isinstance(trial, dict):
        return empty
    sizes: dict[str, dict] = {}
    for row in trial.get("results") or []:
        if not isinstance(row, dict):
            continue
        size = len(row.get("group") or [])
        outcome = str(row.get("outcome") or "")
        if not size or outcome not in ("passed", "failed", "conflict"):
            continue
        slot = sizes.setdefault(str(size), {"ran": 0, "failed": 0})
        slot["ran"] += 1
        slot["failed"] += outcome != "passed"
    ran = sum(s["ran"] for s in sizes.values())
    failed = sum(s["failed"] for s in sizes.values())
    return {"recorded": True, "groups": ran, "failed": failed,
            "fail_rate": round(failed / ran, 4) if ran else None,
            "sizes": dict(sorted(sizes.items(), key=lambda kv: int(kv[0])))}


def combination_rate(stats: dict, size: int) -> tuple[float, str]:
    """How often a group of `size` fails although each member passes alone, and the source.

    The trial's own rate for that size where it recorded one. Otherwise its rate per member
    across the sizes it did record, scaled to `size`. Zero, and said so, with no trial.
    """
    if size < 2:
        return 0.0, "a change alone has no partner"
    sizes = stats.get("sizes") or {}
    slot = sizes.get(str(size))
    if slot and slot["ran"]:
        return slot["failed"] / slot["ran"], f"the trial's {slot['ran']} groups of {size}"
    ran = sum(s["ran"] for s in sizes.values())
    if not ran:
        return 0.0, "the trial recorded no group: none assumed"
    failed = sum(s["failed"] for s in sizes.values())
    members = sum(int(m) * s["ran"] for m, s in sizes.items())
    per_member = 1 - (1 - failed / ran) ** (ran / members)
    return (1 - (1 - per_member) ** size,
            f"scaled from the trial's {ran} groups of sizes {', '.join(sizes)}")


def per_change(size: int, *, today: float, small: float, p_left: float,
               combination: float = 0.0) -> dict:
    """Machine seconds per merged change in groups of `size`, failed groups included.

    Every change runs the small check once. Each time it enters a group it pays its share
    of that group's full run, and its share of the split when the group fails: `split_runs`
    more full runs, divided among the members. A change in a failed group enters another, so
    it takes `1 / (1 - fail)` groups on average before one passes.
    """
    fail = 1 - (1 - p_left) ** size * (1 - combination)
    share = today / size
    split = split_runs(size) * today / size
    out = {"group_run_seconds_per_change": round(share, 1),
           "p_group_fails": round(fail, 4),
           "failed_group_runs": split_runs(size),
           "failed_group_seconds_per_change": round(split, 1),
           "groups_until_one_passes": None, "seconds": None, "share_of_today": None}
    if fail >= 1:
        return out
    rounds = 1 / (1 - fail)
    seconds = small + (share + fail * split) * rounds
    out.update(groups_until_one_passes=round(rounds, 4), seconds=round(seconds, 1),
               share_of_today=round(seconds / today, 4) if today else None)
    return out


def _unique_runs(present: list[dict]) -> list[dict]:
    """One record per head and run. A later record of the same pair replaces the earlier."""
    kept: dict[tuple, dict] = {}
    for n, row in enumerate(present):
        if not isinstance(row, dict):
            continue
        pair = (row.get("commit"), row.get("run_id"))
        kept[pair if all(pair) else ("?", n)] = row
    return list(kept.values())


def is_completed_run(row: dict) -> bool:
    """A PR run that counts towards the switch: decided, with every backend job finished.

    A run that a newer push cancelled still leaves a record, because the `CI` job runs
    there too. It is short and it is not a completed run, so it must not count towards the
    100 runs or pull the time of a full run down.
    """
    return (row.get("class") in DECIDED and row.get("backend_jobs_finished") is not False
            and not row.get("run_cancelled"))


def report(replay: dict | None, present: list[dict], *, trial: dict | None = None,
           today_seconds: float | None = None, present_partial: str = "") -> dict:
    """Days, runs, failures, group estimates, and machine time with failed groups.

    Every rate comes from the completed PR runs (`is_completed_run`). `runs`, `days` and the
    medians count those alone. Superseded, host-fault and incomplete runs are shown apart.
    The replay holds only failed heads, so it has no rate of its own; its counts are
    reported beside the PR runs and never added to them.
    """
    replay = replay or {}
    replay_counts = replay.get("counts") or _count_classes(replay.get("heads") or [])
    records = _unique_runs(present)
    runs = [r for r in records if is_completed_run(r)]
    apart = {SUPERSEDED: 0, "host_fault": 0, "incomplete": 0, "unfinished": 0, "other": 0}
    for row in records:
        if is_completed_run(row):
            continue
        klass = row.get("class")
        if row.get("run_cancelled") or klass == SUPERSEDED:
            apart[SUPERSEDED] += 1
        elif klass in DECIDED:
            apart["unfinished"] += 1  # decided, but a backend job did not run to its end
        elif klass in ("host_fault", "incomplete"):
            apart[klass] += 1
        else:
            apart["other"] += 1
    stamps = sorted(when for when in (_parse_time(str(r.get("at") or r.get("created_at") or ""))
                                      for r in runs) if when)
    days = (stamps[-1] - stamps[0]).days if stamps else 0
    classes = {name: sum(1 for r in runs if r.get("class") == name) for name in DECIDED}
    caught, left = classes["caught"], classes["left_to_group"]
    # A clash of migration heads fails a project-wide guard, which the small check runs.
    p_left = (left / len(runs)) if runs else None
    stats = _trial_stats(trial)

    def numbers(field: str) -> list[float]:
        return [r["cost"][field] for r in runs if isinstance(r.get("cost"), dict)
                and isinstance(r["cost"].get(field), (int, float))]

    today = today_seconds if today_seconds is not None else _median(
        numbers("full_backend_seconds"))
    small = _median(numbers("small_check_seconds"))
    half = None if today is None else round(today / 2, 1)
    group_fail, cost, machine = {}, {}, {}
    if p_left is not None:
        for size in (1, *GROUP_SIZES):
            rate, source = combination_rate(stats, size)
            group_fail[str(size)] = {
                "from_changes_left_to_the_group": round(1 - (1 - p_left) ** size, 4),
                "from_changes_failing_together": round(rate, 4),
                "failing_together_from": source,
                "total": round(1 - (1 - p_left) ** size * (1 - rate), 4)}
            if today is not None and small is not None:
                cost[str(size)] = per_change(size, today=today, small=small, p_left=p_left,
                                             combination=rate)
                machine[str(size)] = cost[str(size)]["seconds"]
    switch_sizes = {}
    for size in SWITCH_SIZES:
        seconds = machine.get(str(size))
        enough = days >= SWITCH_DAYS and len(runs) >= SWITCH_RUNS
        switch_sizes[str(size)] = {
            "group_size": size, "seconds": seconds,
            "half_or_less": None if seconds is None or half is None else seconds <= half,
            "ready": bool(enough and seconds is not None and half is not None
                          and seconds <= half)}
    ready_sizes = [int(k) for k, v in switch_sizes.items() if v["ready"]]
    trial_sizes = {m: s["ran"] for m, s in stats["sizes"].items() if machine.get(m) is not None}
    members = sum(int(m) * n for m, n in trial_sizes.items())
    at_trial_sizes = None if not members else round(
        sum(int(m) * n * machine[m] for m, n in trial_sizes.items()) / members, 1)
    unweighted = [r["cost"] for r in runs if isinstance(r.get("cost"), dict)]
    return {
        "days": days, "first_run": stamps[0].isoformat() if stamps else None,
        "last_run": stamps[-1].isoformat() if stamps else None,
        "runs": len(runs), "records": len(records),
        "runs_are": "completed PR runs: decided, with every backend job finished",
        "classes": classes,
        "not_counted": {**apart, "total": sum(apart.values())},
        "real_failures": caught + left + classes["migration_heads"],
        "caught": caught, "left_to_group": left,
        "migration_heads": classes["migration_heads"],
        "undecided": apart["host_fault"] + apart["incomplete"] + apart["other"],
        "superseded": apart[SUPERSEDED],
        "decided_runs": len(runs),
        "p_left_to_group": None if p_left is None else round(p_left, 4),
        "rates_come_from": "completed PR runs only; the replay holds failed heads and gives "
                           "no rate",
        "present_partial": present_partial,
        "group_fail_rate": group_fail,
        "today_machine_seconds": today, "small_check_seconds": small, "half_of_today": half,
        "machine_time_per_merged_change": machine,
        "group_cost": cost,
        "machine_time_at_the_trial_group_sizes": at_trial_sizes,
        "unweighted": {
            "runs_with_an_unweighted_selected_file": sum(
                1 for c in unweighted if (c.get("unweighted_selected") or 0) > 0),
            "most_selected_files_without_a_weight": max(
                (c.get("unweighted_selected") or 0 for c in unweighted), default=0),
            "most_test_files_without_a_weight": max(
                (c.get("unweighted_files") or 0 for c in unweighted), default=0)},
        "switch": {"days": days, "days_needed": SWITCH_DAYS, "runs": len(runs),
                   "runs_needed": SWITCH_RUNS, "half_of_today": half,
                   "sizes": switch_sizes, "ready_sizes": ready_sizes,
                   "smallest_ready_size": min(ready_sizes) if ready_sizes else None,
                   "ready": bool(ready_sizes)},
        "replay": {**replay_counts,
                   "real_failures": replay_counts.get("caught", 0)
                   + replay_counts.get("left_to_group", 0),
                   "partial": bool(replay.get("partial")),
                   "stopped": replay.get("stopped") or "",
                   "superseded_runs_left_out": replay.get("superseded_runs_left_out", 0),
                   "logs": replay.get("logs") or {},
                   "left_out_most_often": dict(replay.get("left_out_most_often") or {})},
        "left_out_most_often": _most_often(runs),
        "trial": stats,
        "left_to_group_is_fault": False,
    }


def _small_summary(record: dict) -> str:
    cost = record.get("cost") or {}
    logs = record.get("logs") or {}
    lines = ["## Small backend check beside full CI (advisory)", "",
             "Not a check of its own. Runs no test. A failure left to the group is expected.",
             "",
             f"- class: {record.get('class')} ({record.get('why')})",
             f"- run's job list: {(record.get('job_list') or {}).get('said')}",
             f"- selected: {len(record.get('list') or [])} test files, "
             f"{cost.get('share')} of backend test time by {cost.get('share_basis')}",
             f"- selected files without a weight: {cost.get('unweighted_selected')}",
             f"- failed: {', '.join(record.get('failed') or []) or 'none'}",
             f"- left to the group: {', '.join(record.get('left_to_group') or []) or 'none'}",
             f"- job logs read: {logs.get('read', 0)} of {logs.get('asked', 0)}",
             f"- estimated small-check seconds: {cost.get('small_check_seconds')} "
             f"(full backend jobs: {cost.get('full_backend_seconds')})"]
    lines += [f"- log not read: {row.get('job')}: {row.get('why')}"
              for row in logs.get("unread") or []]
    return "\n".join(lines) + "\n"


def _replay_summary(replay: dict) -> str:
    counts = replay.get("counts") or {}
    logs = replay.get("logs") or {}
    lines = ["## Small-check replay of failed heads", ""]
    if replay.get("partial"):
        lines.append(f"- PARTIAL, not the result: {replay.get('stopped')}")
    lines += [f"- heads: {counts.get('heads')}, totals add up: {counts.get('totals_add_up')}",
              f"- head dates: {replay.get('first_head_date') or 'unknown'} to "
              f"{replay.get('last_head_date') or 'unknown'} (since {replay.get('since')})",
              f"- receipts with no date and no commit here, not counted: "
              f"{((replay.get('collection') or {}).get('records') or {}).get('undated', 0)}",
              f"- superseded runs left out: {replay.get('superseded_runs_left_out', 0)}"]
    lines += [f"- {name}: {counts.get(name, 0)}" for name in CLASSES]
    lines.append(f"- job logs read: {logs.get('read', 0)} of {logs.get('asked', 0)}")
    left = replay.get("left_out_most_often") or {}
    if left:
        lines.append("- tests left to the group most often:")
        lines += [f"  - `{name}` ({n})" for name, n in list(left.items())[:10]]
    return "\n".join(lines) + "\n"


def _report_summary(record: dict) -> str:
    switch = record.get("switch") or {}
    machine = record.get("machine_time_per_merged_change") or {}
    apart = record.get("not_counted") or {}
    lines = ["## Small-check measurement", ""]
    if record.get("present_partial"):
        lines.append(f"- PARTIAL, not the result: {record.get('present_partial')}")
    lines += [f"- days: {record.get('days')} (need {SWITCH_DAYS})",
              f"- completed PR runs with backend changes: {record.get('runs')} "
              f"(need {SWITCH_RUNS}) of {record.get('records')} records",
              f"- not counted: superseded by a newer push {apart.get(SUPERSEDED)}, "
              f"host fault {apart.get('host_fault')}, incomplete {apart.get('incomplete')}, "
              f"a backend job unfinished {apart.get('unfinished')}, other {apart.get('other')}",
              f"- real failures: {record.get('real_failures')}",
              f"- caught by the small check: {record.get('caught')}",
              f"- left to the group: {record.get('left_to_group')}",
              f"- chance a change is left to the group: {record.get('p_left_to_group')}",
              f"- today, one full backend run: {record.get('today_machine_seconds')} s; "
              f"half of it: {record.get('half_of_today')} s"]
    for size in (1, *GROUP_SIZES):
        rate = (record.get("group_fail_rate") or {}).get(str(size)) or {}
        lines.append(f"- group of {size}: fails {rate.get('total')}, "
                     f"{machine.get(str(size))} s per merged change")
    for size, row in (switch.get("sizes") or {}).items():
        lines.append(f"- switch ready at group size {size}: {row.get('ready')}")
    lines.append(f"- smallest group size that is ready: {switch.get('smallest_ready_size')}")
    replay = record.get("replay") or {}
    if replay.get("heads"):
        if replay.get("partial"):
            lines.append(f"- the replay is PARTIAL: {replay.get('stopped')}")
        lines.append(f"- replay, kept apart: {replay.get('heads')} failed heads, totals add up: "
                     f"{replay.get('totals_add_up')}")
        lines += [f"- replay {name}: {replay.get(name, 0)}" for name in CLASSES]
    left = record.get("left_out_most_often") or replay.get("left_out_most_often") or {}
    if left:
        lines.append("- tests left to the group most often:")
        lines += [f"  - `{name}` ({n})" for name, n in list(left.items())[:10]]
    return "\n".join(lines) + "\n"


# ---- reading GitHub ---------------------------------------------------------------------

def _request(url: str, token: str, accept: str) -> urllib.request.Request:
    req = urllib.request.Request(url, headers={"Accept": accept,
                                               "User-Agent": "graphban-small-check"})
    if token:
        # GitHub answers a job-log or artifact download with a redirect to blob storage, and
        # storage refuses a request that carries GitHub's token (HTTP 401). An unredirected
        # header goes to the first host only.
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    return req


class Budget:
    """GitHub's request limit, as its own reply headers report it.

    `spent()` is the reason to stop asking, or "". It turns true while `keep` requests are
    still left, because the limit belongs to everything that uses the same account. A reply
    without the headers (a download from blob storage) counts as one request used.
    """

    def __init__(self, keep: int = KEEP_REQUESTS):
        self.keep, self.limit, self.remaining = keep, None, None
        self.requests, self.stopped = 0, ""

    def floor(self) -> int:
        return self.keep if self.limit is None else min(self.keep, int(self.limit * 0.4))

    def spent(self) -> str:
        if not self.stopped and self.remaining is not None and self.remaining <= self.floor():
            self.stopped = (f"GitHub's request limit: {self.remaining} of {self.limit} left "
                            f"this hour, and {self.floor()} are kept for the other users of "
                            "the account")
        return self.stopped

    def note(self, headers, code: int = 200) -> None:
        self.requests += 1
        try:
            self.remaining = int(headers.get("x-ratelimit-remaining"))
            self.limit = int(headers.get("x-ratelimit-limit"))
        except (TypeError, ValueError, AttributeError):
            if self.remaining is not None:
                self.remaining -= 1
        if code in (403, 429) and self.remaining == 0:
            self.stopped = "GitHub refused the request: the account's request limit is used up"
        elif code in (403, 429) and getattr(headers, "get", lambda key: None)("retry-after"):
            self.stopped = "GitHub refused the request and asked for a wait (retry-after)"


BUDGET = Budget()


class Cache:
    """What a replay or a collection has read, kept in a file so the next run goes on from it.

    Only answers that cannot change are kept: a finished run's jobs and logs, a log that no
    longer exists, a downloaded record. Something that was not read is never kept.
    """

    def __init__(self, path: str = ""):
        self.path, self.dirty, self.hits = path, 0, 0
        loaded = _load_json(path, None) if path else None
        self.data = loaded if isinstance(loaded, dict) else {}

    def get(self, kind: str, key):
        found = (self.data.get(kind) or {}).get(str(key))
        self.hits += found is not None
        return found

    def put(self, kind: str, key, value) -> None:
        self.data.setdefault(kind, {})[str(key)] = value
        self.dirty += 1
        if self.dirty >= 25:
            self.save()

    def save(self) -> None:
        if not self.path or not self.dirty:
            return
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh)
        os.replace(tmp, self.path)
        self.dirty = 0


def _github_bytes(url: str, token: str = "", *, accept: str = "application/vnd.github+json",
                  timeout: float = 30.0, clock=time.monotonic) -> tuple[bytes | None, str]:
    """`(body, "")`, or `(None, why)`. Not read is never the same as empty."""
    if not url.startswith(("https://", "http://127.0.0.1:")):
        return None, "not an https address"
    if BUDGET.spent():
        return None, f"not asked: {BUDGET.stopped}"
    deadline = clock() + timeout
    chunks, size = [], 0
    try:
        with urllib.request.urlopen(_request(url, token, accept), timeout=timeout) as resp:  # nosec B310 — https only, checked above
            BUDGET.note(resp.headers)
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                chunks.append(chunk)
                if size > MAX_BYTES:
                    return None, f"larger than {MAX_BYTES} bytes"
                if clock() > deadline:
                    return None, f"slower than {timeout:.0f}s"
    except urllib.error.HTTPError as e:
        BUDGET.note(e.headers, e.code)
        return None, f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, f"{type(e).__name__}: {getattr(e, 'reason', e)}"[:160]
    return b"".join(chunks), ""


def _github_json(url: str, token: str = "") -> tuple[dict | list | None, str]:
    body, why = _github_bytes(url, token)
    if body is None:
        return None, why
    try:
        return json.loads(body), ""
    except ValueError:
        return None, "the reply was not JSON"


def _fetch_log(url: str, token: str = "",
               timeout: float = LOG_TIMEOUT) -> tuple[str | None, str]:
    """One job log as text: `(text, "")`, or `(None, why)`."""
    body, why = _github_bytes(url, token, timeout=timeout)
    return (None, why) if body is None else (body.decode("utf-8", "replace"), "")


def _github_text(url: str, token: str = "", timeout: float = LOG_TIMEOUT) -> str | None:
    return _fetch_log(url, token, timeout)[0]


def _pages(url: str, token: str, key: str, *, stop=None,
           max_pages: int = 10) -> tuple[list[dict], str]:
    """Every row of a paged listing, and why it ended early when it did."""
    rows: list[dict] = []
    joiner = "&" if "?" in url else "?"
    for page in range(1, max_pages + 1):
        data, why = _github_json(f"{url}{joiner}per_page=100&page={page}", token)
        if data is None:
            return rows, why
        batch = data.get(key) if isinstance(data, dict) else data
        if not isinstance(batch, list):
            return rows, "the reply held no list"
        rows += [row for row in batch if isinstance(row, dict)]
        if len(batch) < 100 or (stop is not None and stop(batch)):
            return rows, ""
    return rows, f"more than {max_pages * 100} rows; the rest were not read"


def run_conclusion(repo: str, run_id, token: str, attempt=None) -> tuple[str, str]:
    """The run's own conclusion, or that of one attempt: `cancelled` for a superseded run."""
    url = f"{API}/repos/{repo}/actions/runs/{run_id}" + (
        f"/attempts/{attempt}" if attempt else "")
    data, why = _github_json(url, token)
    if not isinstance(data, dict):
        return "", why or "the reply was not a run"
    return str(data.get("conclusion") or ""), ""


def run_jobs(repo: str, run_id, token: str, attempt=None) -> tuple[list[dict], str]:
    """The jobs of one run, or of one attempt of it."""
    base = f"{API}/repos/{repo}/actions/runs/{run_id}"
    url = f"{base}/attempts/{attempt}/jobs" if attempt else f"{base}/jobs?filter=latest"
    return _pages(url, token, "jobs")


def _slim_jobs(jobs: list[dict]) -> list[dict]:
    """What a record keeps of the backend jobs: names, results and times."""
    keep = ("name", "conclusion", "started_at", "completed_at", "startedAt", "completedAt")
    return [{**{k: job[k] for k in ("id", "databaseId", *keep) if job.get(k)},
             "steps": [{k: s[k] for k in keep if s.get(k)}
                       for s in job.get("steps") or [] if isinstance(s, dict)]}
            for job in backend_jobs(jobs)]


def fetch_job_logs(jobs: list[dict], repo: str, token: str, *, fetch=None,
                   clock=time.monotonic, budget: float = LOG_BUDGET) -> dict:
    """The digest of every red backend job's log, and which logs were not read and why.

    `complete` is true only when every red backend job's log was read. With no red backend
    job there is nothing to read, and that is complete. An unread log is `gone` when GitHub
    says it no longer exists: asking again will not help.
    """
    fetch = fetch or _fetch_log  # looked up at call time, so a test can replace it
    out = {"asked": 0, "read": 0, "unread": [], "text": ""}
    parts: list[str] = []
    started = clock()
    for job in red_backend_jobs(jobs):
        out["asked"] += 1
        jid, why = job.get("id") or job.get("databaseId"), ""
        if not jid or not repo:
            why = "the job list gave no job id or no repository was named"
        elif not token:
            why = "no token was given to read it with"
        elif clock() - started > budget:
            why = f"the {budget:.0f}s allowed for reading job logs ran out"
        else:
            got = fetch(f"{API}/repos/{repo}/actions/jobs/{jid}/logs", token)
            text, said = got if isinstance(got, tuple) else (got, "")
            if text is None:
                why = said or "the download failed or the log no longer exists"
            else:
                parts.append(log_digest(text))
                out["read"] += 1
        if why:
            out["unread"].append({"job": _job_name(job), "why": why,
                                  "gone": why.startswith(("HTTP 404", "HTTP 410"))})
    out["text"] = "\n".join(parts)
    out["complete"] = out["read"] == out["asked"]
    return out


def _settled(logs: dict) -> bool:
    """Nothing more can be read of these logs: each was read, or no longer exists."""
    return all(row.get("gone") for row in logs.get("unread") or [])


def list_runs(repo: str, token: str, *, since: str, status: str, event: str = "",
              today: _dt.date | None = None) -> tuple[list[dict], list[str]]:
    """Every ci.yml run with `status` created on or after `since`, and what was not read.

    One listing per day: GitHub returns at most 1000 runs for one query, and a busy day here
    holds 300.
    """
    rows: list[dict] = []
    problems: list[str] = []
    try:
        day = _dt.date.fromisoformat(since[:10])
    except ValueError:
        return rows, [f"`{since}` is not a date"]
    end = today or _dt.datetime.now(_dt.timezone.utc).date()
    while day <= end:
        url = (f"{API}/repos/{repo}/actions/workflows/ci.yml/runs?status={status}"
               f"&created={day.isoformat()}" + (f"&event={event}" if event else ""))
        got, why = _pages(url, token, "workflow_runs")
        rows += got
        if why:
            problems.append(f"{status} runs of {day.isoformat()}: {why}")
            if not got:
                problems.append(f"stopped listing {status} runs at {day.isoformat()}")
                break
        day += _dt.timedelta(days=1)
    return rows, problems


def _run_head(run: dict, jobs: list[dict], logs: dict) -> dict:
    pulls = run.get("pull_requests") or [{}]
    return {"commit": run.get("head_sha") or "",
            "base": ((pulls[0] or {}).get("base") or {}).get("sha") or "",
            "run_id": run.get("id"), "run_attempt": run.get("run_attempt"),
            "created_at": run.get("created_at") or "", "event": run.get("event") or "",
            "source": "github run", "jobs": _slim_jobs(jobs), "log": logs["text"],
            "log_complete": bool(logs["complete"] and logs["asked"]),
            "logs": {k: v for k, v in logs.items() if k != "text"},
            "failed_tests": failing_ids(logs["text"])}


def _read_run(run: dict, repo: str, token: str) -> dict:
    """One listed failed run: a head, not a backend failure, or not read. `keep` to cache."""
    jobs, why = run_jobs(repo, run.get("id"), token)
    if why:
        return {"state": "unread", "why": f"jobs of run {run.get('id')}: {why}"}
    if not red_backend_jobs(jobs):
        return {"state": "not_backend", "keep": True}
    logs = fetch_job_logs(jobs, repo, token)
    return {"state": "head", "head": _run_head(run, jobs, logs), "keep": _settled(logs)}


def collect_failed_heads(repo: str, *, since: str = SINCE, limit: int = 0, token: str = "",
                         skip_runs: set | None = None, cache: Cache | None = None) -> dict:
    """Every failed CI run since `since` in which a backend test job failed.

    A failed run whose backend jobs all passed or were skipped is counted in `not_backend`
    and is not a head. A run that was cancelled (a newer push supersedes it) is counted in
    `superseded` and is not a head. A run whose jobs could not be listed is named in
    `unread`. Reading stops when GitHub's request limit is near (`BUDGET`): the runs not
    read are counted in `not_read` and the result is `partial`. What was read is kept in
    `cache`, so the next run asks only for the rest.
    """
    cache = cache if cache is not None else Cache()
    out = {"heads": [], "runs_seen": 0, "not_backend": 0, "superseded": 0, "already_read": 0,
           "from_cache": 0, "not_read": 0, "unread": [], "partial": False, "stopped": ""}
    seen = set(skip_runs or ())
    listed: list[dict] = []
    for status in ("failure", "timed_out"):
        runs, problems = list_runs(repo, token, since=since, status=status)
        listed += runs
        out["unread"] += problems
    for run in listed:
        rid = run.get("id")
        if rid in seen:
            out["already_read"] += rid in (skip_runs or ())
            continue
        seen.add(rid)
        out["runs_seen"] += 1
        if str(run.get("conclusion") or "") == "cancelled":
            out["superseded"] += 1
            continue
        if limit and len(out["heads"]) >= limit:
            out["not_read"] += 1
            continue
        key = f"{rid}/{run.get('run_attempt') or 1}"
        kept = cache.get("runs", key)
        if kept is not None:
            out["from_cache"] += 1
        elif BUDGET.spent():
            out["not_read"] += 1
            continue
        else:
            kept = _read_run(run, repo, token)
            if kept.pop("keep", False):
                cache.put("runs", key, kept)
        if kept["state"] == "head":
            out["heads"].append(kept["head"])
        elif kept["state"] == "not_backend":
            out["not_backend"] += 1
        else:
            out["unread"].append(kept["why"])
    cache.save()
    if limit and len(out["heads"]) >= limit and out["not_read"]:
        out["unread"].append(f"stopped after {limit} failed backend runs (--limit)")
    out["partial"] = bool(out["unread"] or out["not_read"])
    out["stopped"] = BUDGET.stopped or (out["unread"][0] if out["unread"] else "")
    return out


# ---- the recorded failed heads ----------------------------------------------------------

def _theirs(repo: pathlib.Path, node_id: str) -> bool:
    """A fleet or CLI test. Those are `tests/...` too; the file tells them apart."""
    path = test_file(node_id)
    if not path.startswith("backend/") or (repo / path).is_file():
        return False
    return any((repo / other / path[len("backend/"):]).is_file() for other in ("fleet", "cli"))


def _receipt_head(item: str, entry: dict, detail: str, repo: pathlib.Path | None) -> dict:
    """One failed `suite_green` receipt (scripts/attest_ci.py `failed_attestation`) as a head."""
    names: list[str] = []
    failing: list[str] = []
    killed: list[str] = []
    section = ""
    for part in detail.split("; "):
        if "failing jobs: " in part and not section:
            section = "jobs"
            failing = [j.strip() for j in part.split("failing jobs: ", 1)[1].split(",")]
        elif part.startswith("timed out: "):
            section = "killed"
            killed.append(part[len("timed out: "):])
        elif part.startswith("first failing tests: "):
            section = "tests"
            names = [t.strip() for t in part[len("first failing tests: "):].split(", ")
                     if t.strip()]
        elif part.startswith(("errors: ", "no failing test named: ")) or _TOTAL_NAMED.match(part):
            section = "rest"
        elif section == "killed":
            killed.append(part)  # the killed jobs are themselves joined with "; "
    total = _TOTAL_NAMED.search(detail)
    # Without a stated total, a receipt named every failure only when it named fewer than
    # it may, no job was killed, and no red job went without a name.
    whole = (bool(names) and len(names) < RECEIPT_NAMES and not killed
             and "no failing test named: " not in detail)
    recorded_total = int(total.group(1)) if total else (len(names) if whole else None)
    if repo is not None:
        names = [t for t in names if not _theirs(repo, t)]
    ref = _RUN_REF.search(str(entry.get("run_ref") or ""))
    return {"commit": str(entry.get("commit") or ""), "base": "",
            "run_id": int(ref.group(1)) if ref else None,
            "run_attempt": int(ref.group(2)) if ref and ref.group(2) else None,
            "created_at": str(entry.get("recorded_at") or ""),
            "source": f"receipt on {item}" if item else "receipt",
            "failed_tests": names, "recorded_total": recorded_total,
            "failing_jobs": failing,
            # The receipt read the time limit in the killed backend job's own log.
            "time_limit_proved": any(BACKEND_JOB.search(k) and RECEIPT_TIME_LIMIT.search(k)
                                     for k in killed),
            "needs": {j: {"result": "failure"} for j in failing},
            "jobs": [{"name": k, "conclusion": "cancelled"} for k in killed
                     if BACKEND_JOB.search(k)]}


def _commit_date(repo: pathlib.Path | None, commit: str) -> str:
    """The committer date (YYYY-MM-DD) of `commit` in the checkout, or "" when it is not known."""
    if repo is None or not commit:
        return ""
    import subprocess  # noqa: PLC0415
    try:
        out = subprocess.run(["git", "-C", str(repo), "show", "-s", "--format=%cI",
                              f"{commit}^{{commit}}"], capture_output=True, text=True,
                             timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip()[:10] if out.returncode == 0 else ""


def heads_from_records(data, *, since: str = SINCE,
                       repo: pathlib.Path | None = None) -> tuple[list[dict], dict]:
    """The failed heads a `--records` file holds, and what was left out of it.

    The file is the saved reply of the `search_items` tool with `fields=full` (or a list of
    its rows): each item's evidence holds the failed `suite_green` receipts of its heads.
    A row that already is a head (`commit` with `failed_tests` or `log`) is taken as it is.
    A receipt older than `since`, or one where no backend test job failed, is not a head.
    A receipt with no `recorded_at` is dated by its commit; with neither date it is `undated`
    and is not a head.
    """
    stats = {"items": 0, "failed_receipts": 0, "before_since": 0, "undated": 0,
             "not_backend": 0, "heads": 0, "first_date": "", "last_date": ""}
    if isinstance(data, dict):
        data = data.get("results") or data.get("items") or data.get("records") or []
    heads: list[dict] = []
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):
            continue
        if "evidence" not in row:
            if row.get("commit") or row.get("head"):
                heads.append({"source": "record", **row})
            continue
        stats["items"] += 1
        for entry in row.get("evidence") or []:
            if not isinstance(entry, dict) or entry.get("kind") != "attestation":
                continue
            for predicate in entry.get("predicates") or []:
                if not isinstance(predicate, dict) or predicate.get("name") != "suite_green" \
                        or predicate.get("passed") is not False:
                    continue
                stats["failed_receipts"] += 1
                day = str(entry.get("recorded_at") or "")[:10] or _commit_date(
                    repo, str(entry.get("commit") or ""))
                if not day:
                    stats["undated"] += 1
                    continue
                if day < since:
                    stats["before_since"] += 1
                    continue
                head = _receipt_head(str(row.get("id") or ""), entry,
                                     str(predicate.get("detail") or ""), repo)
                head["created_at"] = head["created_at"] or day
                failing = head["failing_jobs"]
                if failing and not any(j in BACKEND_NEEDS for j in failing):
                    stats["not_backend"] += 1
                    continue
                heads.append(head)
                stats["first_date"] = min(stats["first_date"] or day, day)
                stats["last_date"] = max(stats["last_date"], day)
    stats["heads"] = len({h.get("commit") or id(h) for h in heads})
    return heads, stats


def _read_recorded(head: dict, repo: str, token: str) -> dict:
    """What GitHub still holds of a recorded head's run. `keep` when it cannot change."""
    run_id, attempt = head["run_id"], head.get("run_attempt")
    jobs, why = run_jobs(repo, run_id, token, attempt)
    if why:
        return {"logs": {"asked": 0, "read": 0,
                         "unread": [{"job": f"run {run_id}", "why": why}]},
                "keep": why.startswith(("HTTP 404", "HTTP 410"))}
    settled = True
    if any(_job_conclusion(j) in TIMEOUT_CONCLUSIONS for j in backend_jobs(jobs)) \
            and not head.get("time_limit_proved"):
        # A stopped backend job is a time limit, or a run that a newer push cancelled. The
        # `CI` job of a cancelled run fails and posts a failed receipt, so only the run's
        # own conclusion tells the two apart.
        conclusion, why = run_conclusion(repo, run_id, token, attempt)
        if conclusion == "cancelled":
            return {"superseded": True, "keep": True}
        settled = not why
    if not red_backend_jobs(jobs):
        return {"logs": {"asked": 0, "read": 0,
                         "unread": [{"job": f"run {run_id}",
                                     "why": "the run lists no failed backend job"}]},
                "keep": settled}
    logs = fetch_job_logs(jobs, repo, token)
    return {"jobs": _slim_jobs(jobs), "log": logs["text"],
            "log_complete": bool(logs["complete"] and logs["asked"]),
            "logs": {k: v for k, v in logs.items() if k != "text"},
            "keep": settled and _settled(logs)}


def read_recorded_logs(head: dict, repo: str, token: str, cache: Cache | None = None) -> str:
    """Read the run of a recorded head, where GitHub still has it. "" or why it was not read.

    Sets `superseded` on a head whose run was cancelled. Stops, and says so, when GitHub's
    request limit is near.
    """
    if not head.get("run_id") or head.get("log"):
        return ""
    cache = cache if cache is not None else Cache()
    key = f"{head['run_id']}/{head.get('run_attempt') or 'latest'}"
    kept = cache.get("recorded", key)
    if kept is None:
        if BUDGET.spent():
            return BUDGET.stopped
        kept = _read_recorded(head, repo, token)
        if kept.pop("keep", False):
            cache.put("recorded", key, kept)
    head.update({k: v for k, v in kept.items() if k != "keep"})
    return ""


class Planner:
    """The small check for a recorded head, computed in this checkout.

    The list is the small check as this checkout defines it, applied to the files that head
    changed. A commit that is not in the checkout has no diff here, and the answer says so.
    """

    def __init__(self, repo: pathlib.Path, *, main_ref: str = "origin/main",
                 fetch_missing: bool = False):
        self.repo, self.main_ref, self.fetch_missing = repo, main_ref, fetch_missing
        self.tree = None
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
        import scan_ci  # noqa: E402
        self.scan_ci = scan_ci

    def _has(self, commit: str) -> bool:
        try:
            self.scan_ci._git(self.repo, "cat-file", "-e", f"{commit}^{{commit}}")
        except self.scan_ci.DiffError:
            return False
        return True

    def __call__(self, head: dict) -> tuple[dict | None, str]:
        git, commit = self.scan_ci._git, str(head.get("commit") or head.get("head") or "")
        if not commit:
            return None, "the record names no commit, so the small check was not computed"
        if not self._has(commit) and self.fetch_missing:
            try:
                git(self.repo, "fetch", "--no-tags", "--quiet", "origin", commit)
            except self.scan_ci.DiffError:
                pass
        if not self._has(commit):
            return None, (f"commit {commit[:12]} is not in this checkout, so the files it "
                          f"changed are unknown; fetch it (`git fetch origin {commit}`) and "
                          "replay again")
        base = str(head.get("base") or "")
        if not base or not self._has(base):
            base = self.main_ref
        try:
            if git(self.repo, "merge-base", base, commit).strip() == git(
                    self.repo, "rev-parse", f"{commit}^{{commit}}").strip():
                base = f"{commit}^"  # already on the base branch: the change is the commit
            files = self.scan_ci.changed_files(self.repo, base, commit)
        except self.scan_ci.DiffError as e:
            return None, f"the files {commit[:12]} changed could not be computed: {e}"
        if self.tree is None:
            self.tree = self.scan_ci.BackendTree.read(self.repo)
        return self.scan_ci.backend_plan(self.repo, files, tree=self.tree), ""


# ---- collecting the per-run records -----------------------------------------------------

def _record_from_zip(body: bytes) -> dict | None:
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            for info in archive.infolist():
                if info.filename.endswith(".json") and info.file_size <= 8 * 1024 * 1024:
                    record = json.loads(archive.read(info))
                    return record if isinstance(record, dict) else None
    except (zipfile.BadZipFile, ValueError, OSError, KeyError):
        return None
    return None


def collect_small_checks(repo: str, token: str, *, since: str = "",
                         today: _dt.date | None = None, cache: Cache | None = None) -> dict:
    """Download every run's `small-check` artifact and join them: one record per head and run.

    `expired` artifacts can no longer be downloaded. `missing` counts finished pull request
    runs whose backend test jobs ran and that left no artifact. A record whose run GitHub
    concluded as cancelled becomes `superseded`, whatever the step saw (`class_in_run`). Without `since`, runs are
    counted from the day of the oldest artifact. Reading stops when GitHub's request limit
    is near: what was not read is counted in `not_read`, the result is `partial`, and the
    `cache` lets the next run ask only for the rest.
    """
    cache = cache if cache is not None else Cache()
    counts = {"artifacts": 0, "expired": 0, "unreadable": 0, "duplicates": 0, "records": 0,
              "pr_runs": 0, "missing": 0, "no_backend_change": 0, "superseded": 0,
              "from_cache": 0, "not_read": 0}
    unread: list[str] = []
    artifacts, why = _pages(
        f"{API}/repos/{repo}/actions/artifacts?name={ARTIFACT}", token, "artifacts",
        stop=lambda batch: bool(since) and str(batch[-1].get("created_at") or "")[:10] < since,
        max_pages=100)
    if why:
        unread.append(f"artifact list: {why}")
    artifacts = [a for a in artifacts if not since or str(a.get("created_at") or "")[:10] >= since]
    records: dict[tuple, dict] = {}
    with_artifact = set()
    for artifact in artifacts:  # newest first, so a rerun's record wins
        run = artifact.get("workflow_run") or {}
        counts["artifacts"] += 1
        with_artifact.add(run.get("id"))
        if artifact.get("expired"):
            counts["expired"] += 1
            continue
        record = cache.get("artifacts", artifact.get("id"))
        if record is not None:
            counts["from_cache"] += 1
        elif BUDGET.spent():
            counts["not_read"] += 1
            continue
        else:
            body, why = _github_bytes(str(artifact.get("archive_download_url") or ""), token,
                                      timeout=LOG_TIMEOUT)
            record = _record_from_zip(body) if body is not None else None
            if record is None:
                counts["unreadable"] += 1
                unread.append(f"artifact {artifact.get('id')} of run {run.get('id')}: "
                              f"{why or 'not a small-check record'}")
                continue
            cache.put("artifacts", artifact.get("id"), record)
        record = dict(record)
        record["commit"] = record.get("commit") or run.get("head_sha") or ""
        record["run_id"] = record.get("run_id") or run.get("id")
        pair = (record["commit"], str(record["run_id"]))
        if pair in records:
            counts["duplicates"] += 1
            continue
        records[pair] = record
    counts["records"] = len(records)
    first = since or min((str(a.get("created_at") or "")[:10] for a in artifacts), default="")
    if first:
        # The run's own conclusion decides whether it was superseded. The step cannot always
        # see that: a `CI` job that starts after the cancel is not told about it.
        runs, problems = list_runs(repo, token, since=first, status="cancelled",
                                   event="pull_request", today=today)
        unread += problems
        cancelled = {str(run.get("id")) for run in runs}
        for record in records.values():
            if str(record.get("run_id")) in cancelled and not record.get("run_cancelled"):
                record.update({
                    "class_in_run": record.get("class"), "class": SUPERSEDED,
                    "run_cancelled": True,
                    "why": "GitHub's conclusion for this run is cancelled: a newer push "
                           "supersedes it, and it is not a completed run"})
    counts["superseded"] = sum(1 for r in records.values() if r.get("run_cancelled"))
    if first:
        for status in ("success", "failure"):
            runs, problems = list_runs(repo, token, since=first, status=status,
                                       event="pull_request", today=today)
            unread += problems
            for run in runs:
                counts["pr_runs"] += 1
                if run.get("id") in with_artifact:
                    continue
                state = cache.get("pr_runs", run.get("id"))
                if state is not None:
                    counts["from_cache"] += 1
                elif BUDGET.spent():
                    counts["not_read"] += 1
                    continue
                else:
                    jobs, why = run_jobs(repo, run.get("id"), token)
                    if why:
                        unread.append(f"jobs of run {run.get('id')}: {why}")
                        continue
                    state = "missing" if any(_job_conclusion(j) != "skipped"
                                             for j in backend_jobs(jobs)) else "no_backend_change"
                    cache.put("pr_runs", run.get("id"), state)
                counts[state] += 1
    cache.save()
    partial = bool(unread or counts["not_read"])
    return {"since": first, "counts": counts, "unread": unread, "partial": partial,
            "stopped": BUDGET.stopped or (unread[0] if unread else ""),
            "records": sorted(records.values(), key=lambda r: str(r.get("at") or ""))}


def _load_json(path: str, default):
    if not path:
        return default
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write(path: str, payload: dict, *, show: dict | None = None) -> None:
    """Write `payload` to `path`. Print it, or `show` in its place when the payload is long."""
    text = json.dumps(payload, indent=2, sort_keys=True)
    print(text if show is None else json.dumps(show, indent=2, sort_keys=True))
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")


def _token(args: argparse.Namespace) -> str:
    return args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""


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


def _cache(args: argparse.Namespace) -> Cache:
    """The cache file: `--cache`, or beside `--out`. `--cache none` keeps nothing."""
    if args.cache == "none":
        return Cache()
    return Cache(args.cache or (f"{args.out}.cache" if args.out else ""))


def _notice(record: dict) -> str:
    """One line for the run's annotations, which anyone who can see the run can read."""
    cost, logs = record.get("cost") or {}, record.get("logs") or {}
    line = (f"class {record.get('class')}; the run's job list: "
            f"{(record.get('job_list') or {}).get('said')}; job logs read "
            f"{logs.get('read', 0)} of {logs.get('asked', 0)}; full backend jobs "
            f"{cost.get('full_backend_seconds')} s, small check about "
            f"{cost.get('small_check_seconds')} s")
    return " ".join(line.replace("%", " percent ").split())


def _small_main(args: argparse.Namespace) -> int:
    plan = _load_json(args.plan_file, {})
    if not isinstance(plan, dict) or not plan:
        plan = {"mode": "unknown", "tests": [], "reasons": ["plan not readable"]}
    try:
        needs = json.loads(args.needs_json or "{}")
    except ValueError:
        needs = {}
    if not isinstance(needs, dict):
        needs = {}
    token = _token(args)
    github_repo = args.github_repo or os.environ.get("GITHUB_REPOSITORY") or ""
    cancelled = str(args.run_cancelled).strip().lower() == "true"
    jobs: list[dict] = []
    jobs_note = "not asked for: no run was named"
    if args.jobs_file:
        loaded = _load_json(args.jobs_file, {})
        jobs = loaded.get("jobs") or [] if isinstance(loaded, dict) else []
        jobs_note = "" if jobs else f"{args.jobs_file} held no jobs"
    elif args.run_id and github_repo:
        jobs, jobs_note = run_jobs(github_repo, args.run_id, token, args.run_attempt or None)
    log, logs = "", {"asked": 0, "read": 0, "unread": [], "complete": True}
    if args.log_file:
        try:
            log = log_digest(pathlib.Path(args.log_file).read_text(encoding="utf-8",
                                                                   errors="replace"))
        except OSError:
            log = ""
    if not log and not cancelled:  # a cancelled run's logs decide nothing
        logs = fetch_job_logs(jobs, github_repo, token)
        log = logs["text"]
    # Whole only when every red backend job's log was read. A red backend result with no
    # job to read (the job list failed) is not whole. A log that was read and names no test
    # is whole: the jobs failed outside their tests.
    whole = bool(logs["complete"] and logs["asked"]) or bool(args.log_file and log)
    repo = pathlib.Path(args.repo).resolve()
    record = compare_small_check(plan, log=log, jobs=_slim_jobs(jobs), needs=needs,
                                 weights=read_weights(repo, args.weights_file),
                                 all_tests=backend_test_files(repo), log_complete=whole,
                                 logs=logs, run_cancelled=cancelled)
    found = len(backend_jobs(jobs))
    record["job_list"] = {
        "read": not jobs_note, "jobs": len(jobs), "backend_jobs": found, "why": jobs_note,
        "said": f"not read ({jobs_note})" if jobs_note
        else f"read, {len(jobs)} jobs, {found} of them backend test jobs"}
    record["commit"] = args.head
    record["base"] = args.base
    record["run_id"] = args.run_id
    record["run_attempt"] = args.run_attempt
    record["at"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write(args.out, record)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::notice title=Small check beside full CI::{_notice(record)}")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(_small_summary(record))
    return 0


def _replay_main(args: argparse.Namespace) -> int:
    repo = pathlib.Path(args.repo).resolve()
    token = _token(args)
    since = args.since or SINCE
    BUDGET.keep = args.keep_requests
    cache = _cache(args)
    heads: list[dict] = []
    collection: dict = {}
    stopped = ""
    if args.records:
        data = _load_json(args.records, None)
        if data is None:
            collection["records"] = {"error": f"{args.records} could not be read"}
        else:
            heads, collection["records"] = heads_from_records(data, since=since, repo=repo)
    if args.github_repo:
        not_read = 0
        for head in heads:
            why = read_recorded_logs(head, args.github_repo, token, cache)
            not_read += bool(why)
        if "records" in collection:
            collection["records"]["runs_not_read"] = not_read
            collection["records"]["superseded"] = sum(1 for h in heads if h.get("superseded"))
        got = collect_failed_heads(args.github_repo, since=since, limit=args.limit, token=token,
                                   skip_runs={h["run_id"] for h in heads if h.get("run_id")},
                                   cache=cache)
        heads += got.pop("heads")
        collection["github"] = got
        if got["partial"] or not_read:
            stopped = got["stopped"] or BUDGET.stopped or "a recorded run was not read"
    cache.save()
    replay = replay_heads(heads, plan_for=Planner(repo, main_ref=args.main_ref,
                                                  fetch_missing=args.fetch_missing))
    replay["since"] = since
    dates = sorted(str(h.get("created_at") or "")[:10] for h in heads if h.get("created_at"))
    replay["first_head_date"] = dates[0] if dates else ""
    replay["last_head_date"] = dates[-1] if dates else ""
    replay["collection"] = collection
    # Said first and plainly: a partial replay's counts are not the result.
    replay["partial"] = bool(stopped)
    replay["stopped"] = stopped
    replay["superseded_runs_left_out"] += (collection.get("github") or {}).get("superseded", 0)
    replay["requests"] = {"made": BUDGET.requests, "left": BUDGET.remaining,
                          "kept_for_others": BUDGET.floor(), "cache": cache.path,
                          "answers_from_cache": cache.hits}
    _write(args.out, replay, show={k: v for k, v in replay.items() if k != "heads"}
           if args.out else None)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(_replay_summary(replay))
    return 0


def _collect_main(args: argparse.Namespace) -> int:
    github_repo = args.github_repo or os.environ.get("GITHUB_REPOSITORY") or ""
    if not github_repo:
        print("--collect needs --github-repo owner/name", file=sys.stderr)
        return 2
    BUDGET.keep = args.keep_requests
    cache = _cache(args)
    joined = collect_small_checks(github_repo, _token(args), since=args.since, cache=cache)
    joined["requests"] = {"made": BUDGET.requests, "left": BUDGET.remaining,
                          "kept_for_others": BUDGET.floor(), "cache": cache.path,
                          "answers_from_cache": cache.hits}
    _write(args.out, joined, show={k: v for k, v in joined.items() if k != "records"}
           if args.out else None)
    return 0


def _report_main(args: argparse.Namespace) -> int:
    replay = _load_json(args.replay_file, {}) if args.replay_file else {}
    present = _load_json(args.present_file, []) if args.present_file else []
    partial = ""
    if isinstance(present, dict):
        if present.get("partial"):
            partial = str(present.get("stopped") or "the collection did not read everything")
        present = present.get("records") or present.get("runs") or [present]
    if not isinstance(present, list):
        present = []
    trial = _load_json(args.trial_file, None) if args.trial_file else None
    record = report(replay if isinstance(replay, dict) else {}, present, trial=trial,
                    present_partial=partial)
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
    ap.add_argument("--collect", action="store_true",
                    help="download and join the per-run small-check records")
    ap.add_argument("--report", action="store_true",
                    help="estimate group failures and machine time from replay and PR runs")
    ap.add_argument("--log-file", default="")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="")
    ap.add_argument("--run-id", default="", help="the Actions run this record is for")
    ap.add_argument("--run-attempt", default="")
    ap.add_argument("--run-cancelled", default="",
                    help="`true` when the run was cancelled: the workflow's `job.status`")
    ap.add_argument("--cache", default="",
                    help="file that keeps what was read, so the next run continues; default "
                         "<out>.cache, `none` for no cache")
    ap.add_argument("--keep-requests", type=int, default=KEEP_REQUESTS,
                    help="stop reading GitHub while this many requests are left this hour")
    ap.add_argument("--weights-file", default="", help=f"default: {WEIGHTS}")
    ap.add_argument("--records", default="",
                    help="saved `search_items fields=full` reply, or a JSON list of heads")
    ap.add_argument("--github-repo", default="", help="owner/name to read runs and logs from")
    ap.add_argument("--since", default="", help=f"YYYY-MM-DD; the replay starts at {SINCE}")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop the replay after this many failed backend runs (0: all)")
    ap.add_argument("--main-ref", default="origin/main")
    ap.add_argument("--fetch-missing", action="store_true",
                    help="fetch a recorded commit that is not in the checkout")
    ap.add_argument("--token", default="")
    ap.add_argument("--replay-file", default="")
    ap.add_argument("--present-file", default="", help="the file --collect wrote")
    ap.add_argument("--trial-file", default="", help="the drain's group-trial.json")
    args = ap.parse_args(argv)

    if args.small_check:
        return _small_main(args)
    if args.replay:
        return _replay_main(args)
    if args.collect:
        return _collect_main(args)
    if args.report:
        return _report_main(args)
    if not args.plan_file:
        ap.error("--plan-file is required")
    return _fleet_main(args)


if __name__ == "__main__":
    sys.exit(main())
