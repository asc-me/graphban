#!/usr/bin/env python3
"""Mint a Graphban `attestation` for the items a green CI run vouches for (GRPH-551).

The completion gate (GRPH-543) refuses `done` without an attestation, and only a key
carrying the `gate` scope may write one. `fleet.sign_off` was the sole adapter, which means
a project with no running reviewer accumulates work in `review` that nothing can finish.
This is the adapter that needs neither Swamp nor a reviewer.

**Called from a STEP inside the `ci` gate job, after its result check.** Steps stop at the
first failure, so this is unreachable unless the check that decides CI is green has already
passed — there is no window for an attestation minted from a masked failure, which is the
failure mode that would make this worse than having no adapter at all.

Kept as a script rather than inline YAML because the end-to-end path needs Actions, a
configured secret and a reachable Graphban, none of which exist in a test run. What CAN be
tested is everything below: which items a message refers to, the payload, and the refusals.
Same trade `web/verify-upstream-reresolution.sh` already makes.

    GRAPHBAN_URL=... GRAPHBAN_GATE_KEY=... python scripts/attest_ci.py \
        --commit "$SHA" --branch "$REF" --text "$PR_TITLE $PR_BODY"
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

# Graphban item keys are `<PROJECT-TAG>-<number>`, and the tag is at least two letters.
#
# `\b[A-Z]+-\d+\b` is the tempting version and it is wrong: it matches `UTF-8`, `SHA-1`,
# `AES-256`, `RFC-2119` — so a PR that mentions no item at all would attest something that
# does not exist, or worse, something unrelated that does. The tag must be at least three
# characters and the whole thing anchored on a word boundary, which is what the keys this
# repo actually mints look like (GRPH-541, AL-262, CP-23).
ITEM_KEY = re.compile(r"\b([A-Z]{2,10}-\d+)\b")

# Tokens that match the shape but are never item keys. Extended rather than loosened when a
# false positive turns up: a list of known non-keys fails visibly, a looser pattern does not.
NOT_KEYS = {"UTF-8", "SHA-1", "SHA-256", "AES-256", "RFC-2119", "ISO-8601", "BASE-64",
            "HTTP-1", "TLS-1", "IPV-4", "IPV-6"}


#: An explicit declaration of what a PR is FOR, which beats scanning its prose (GRPH-799).
#:
#: Scanning cannot tell "this PR implements GRPH-797" from "GRPH-397 explains why" — there is
#: no way to REFERENCE an item without mutating it, so an explanation costs an attestation on
#: something finished months ago. This line is the escape: `Attests: GRPH-1 GRPH-2` names them
#: exactly, and `Attests: none` says a body full of ids is discussing rather than claiming.
#:
#: Opt-in. Without the line, the scan behaves as it always has, so no existing PR changes
#: meaning by this landing.
ATTESTS_LINE = re.compile(r"^[ \t]*Attests:[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)


#: A closing reference in a PR BODY: `Fixes GRPH-1`, `Closes: GRPH-2`, `resolves GRPH-3`
#: (GRPH-1541). The body is where a PR explains itself, so it names items it is NOT for —
#: "GRPH-1536 has worked examples" attested GRPH-1536 from a docs PR on another branch, and
#: that `suite_green` could satisfy `merge.done_predicates` for code that never ran. A body id
#: binds only behind one of these verbs; a bare mention is a reference, not a claim.
CLOSING_REF = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[ \t]*:?[ \t]*([A-Z]{2,10}-\d+)\b",
    re.IGNORECASE)


class OutOfScope(RuntimeError):
    """The item belongs to a project this key cannot write.

    NOT the same as a misconfigured key, though the server answers both `unauthorized`. The
    difference is decided by evidence from this same run rather than by matching the message:
    a key that is simply wrong fails on EVERY item, so nothing succeeds; a key that is right
    and meets a foreign id succeeds on its own project's items and refuses that one. See
    `main`, where the distinction is applied — and the residual gap is stated.
    """


class ItemMissing(RuntimeError):
    """The item is not on this Graphban. This run cannot attest it.

    Distinct from a refused write: unauthorized / validation still fail the step, because
    a misconfigured key that looked like success would leave the item uncompletable with
    nothing saying why. `not_found` is an answer — the key is not here — and failing the
    required CI check for it blocks a green suite over a ledger this instance does not
    hold (GRPH-611 on a LAN tracker, CI pointed at cloud.graphban.dev).
    """


def declared(*texts: str) -> list[str] | None:
    """The ids an `Attests:` line names, or `None` when no such line exists.

    An empty list is a real answer — `Attests: none` — and is why this returns `None` rather
    than `[]` for absence. Collapsing the two would make "this PR deliberately attests
    nothing" indistinguishable from "nobody said", and the fall-back would then scan the prose
    the line exists to overrule.
    """
    for text in texts:
        match = ATTESTS_LINE.search(text or "")
        if match is None:
            continue
        return [k for k in ITEM_KEY.findall(match.group(1)) if k not in NOT_KEYS]
    return None


def item_keys(*texts: str) -> list[str]:
    """Every distinct Graphban item key mentioned, in first-seen order — unless an `Attests:`
    line names them, which wins.

    Order is stable so a run attests the same items in the same sequence — a set would make
    the log a different shape every time and hide a change in what was matched.

    GRPH-992 is open on whether the PR BODY should be a source at all. Scanning cannot tell
    "this PR implements GRPH-797" from "GRPH-397 explains why", and GRPH-955 was made
    permanently undelegable by two PRs that named it only to say what they were NOT. GRPH-983
    stopped those receipts being READ as delivery; narrowing what gets WRITTEN changes what
    every contributor has to put in a PR body, so it is left as a decision rather than taken
    here. What this does carry is `matched_by`, so a receipt says how its id was found and a
    reader can weigh a prose match without the ids being wrong.
    """
    named = declared(*texts)
    if named is not None:
        out: list[str] = []
        for k in named:
            if k not in out:
                out.append(k)
        return out
    seen: list[str] = []
    for text in texts:
        for match in ITEM_KEY.findall(text or ""):
            if match not in NOT_KEYS and match not in seen:
                seen.append(match)
    return seen


def matched_by(*texts: str) -> str:
    """How `item_keys` found them, recorded on the receipt so a reader can weigh it without
    re-deriving it (GRPH-992).

    `explicit` when an `Attests:` line named them — a human said exactly this. `prose`
    otherwise, which is the weaker claim: the id was found by scanning, and scanning cannot
    tell an implementation from a reference. A reader who sees `prose` on an attestation for an
    item a PR merely mentioned now has something to go on.
    """
    return "explicit" if declared(*texts) is not None else "prose"


def attestation(*, commit: str, branch: str, run_url: str = "",
                matched: str = "", run_attempt: str = "",
                commits: list[str] | None = None) -> dict:
    """The receipt. One predicate, because CI checks exactly one thing: the suite passed.

    Naming it `suite_green` rather than something broader matters — the gate records WHICH
    predicates ran, so a later reader can see that this completion rests on a test run and
    nothing else. An adapter claiming more than it checked is how a gate quietly starts
    accepting less than it appears to.
    """
    return receipt(commit=commit, branch=branch, run_url=run_url, matched=matched,
                   run_attempt=run_attempt, commits=commits,
                   predicate={
                       "name": "suite_green",
                       "passed": True,
                       "detail": f"CI passed on {branch or 'an unnamed ref'} at {commit[:12]}",
                   })


def started_attestation(*, commit: str, branch: str, run_url: str = "", matched: str = "",
                        run_attempt: str = "") -> dict:
    """GRPH-1416. Announce that a run began, so a refusal past the cooldown can say "in progress".

    Its one predicate is `ci_in_progress`, never `suite_green`: it is not a verdict and the
    gate does not read it as one. The run's own `suite_green` receipt (pass or fail), posted
    later at the same commit, is what answers it.
    """
    return receipt(commit=commit, branch=branch, run_url=run_url, matched=matched,
                   run_attempt=run_attempt,
                   predicate={"name": "ci_in_progress", "passed": True,
                              "detail": f"CI run started on {branch or 'an unnamed ref'} "
                                        f"at {commit[:12]}"})


#: A pytest short-summary line naming a failing test, e.g. `FAILED tests/x.py::test_y - msg`.
#: Group 2 is the one-line error pytest prints after ` - ` (GRPH-2918); a line without one
#: leaves it unmatched.
FAILED_TEST = re.compile(r"^(?:FAILED|ERROR)\s+(\S+::\S+)(?:[ \t]+-[ \t]+([^\n]*))?",
                         re.MULTILINE)
MAX_TESTS = 5
#: Longest error text the receipt carries per test. The receipt is a ledger row, not a log.
MAX_MESSAGE = 200
#: What the receipt says for a test whose summary line carried no error text.
NO_MESSAGE = "(no error text on its pytest summary line)"


def failing_jobs(needs_json: str) -> list[str]:
    """Names of the gate's `needs` jobs whose result was neither success nor skipped.

    `needs_json` is `toJSON(needs)` from Actions: `{"job": {"result": "failure", ...}}`.
    Unparseable input yields no names rather than raising, so a malformed value cannot stop
    the failure from being recorded at all.
    """
    try:
        needs = json.loads(needs_json or "{}")
    except ValueError:
        return []
    if not isinstance(needs, dict):
        return []
    return sorted(n for n, v in needs.items()
                  if isinstance(v, dict) and v.get("result") not in ("success", "skipped"))


def failing_test_report(log: str, limit: int = MAX_TESTS
                        ) -> tuple[list[tuple[str, str]], int]:
    """The first few distinct failing tests with their error text, and how many failed.

    Returns `([(test_id, message), ...], total)`. `message` is the one-line error pytest
    printed after the id, whitespace-collapsed and cut to `MAX_MESSAGE`, or "" when the
    summary line had none — never invented. `total` counts every distinct failing id in
    the log, so a receipt that names only `limit` of them can say how many it left out
    (GRPH-2918: a fleet seat cannot run `gh`; the receipt is all it reads).
    """
    seen: dict[str, str] = {}
    for m in FAILED_TEST.finditer(log or ""):
        test, msg = m.group(1), " ".join((m.group(2) or "").split())
        if len(msg) > MAX_MESSAGE:
            msg = msg[:MAX_MESSAGE - 1].rstrip() + "…"
        if test not in seen or (msg and not seen[test]):
            seen[test] = msg
    named = list(seen.items())[:limit]
    return named, len(seen)


def failing_tests(log: str, limit: int = MAX_TESTS) -> list[str]:
    """The first few distinct failing test ids found in a CI log."""
    return [t for t, _ in failing_test_report(log, limit)[0]]


#: What a job killed by its own `timeout-minutes` leaves in its log (GRPH-1968).
TIMEOUT_LINE = re.compile(r"has exceeded the maximum execution time of (\d+) minutes?")


def _minutes(start: str, end: str) -> str:
    from datetime import datetime
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return ""
    return f"{(b - a).total_seconds() / 60:.1f} min"


#: A job conclusion the failed receipt has something to say about.
RED_CONCLUSIONS = ("failure", "cancelled", "timed_out")


def _red_jobs(jobs_json: str) -> list[dict]:
    """The red jobs in `gh run view <id> --json jobs`, the KILLED ones first.

    Unreadable input yields nothing rather than raising, like `failing_jobs`.
    """
    try:
        jobs = (json.loads(jobs_json or "{}") or {}).get("jobs") or []
    except (ValueError, AttributeError):
        jobs = []
    red = [j for j in (jobs if isinstance(jobs, list) else [])
           if isinstance(j, dict) and str(j.get("conclusion") or "").lower() in RED_CONCLUSIONS]
    return sorted(red, key=lambda j: not _was_killed(j))  # stable: killed first


def _cut_step(job: dict) -> dict | None:
    """The step the runner cancelled under this job, if any."""
    steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
    return next((s for s in steps if str(s.get("conclusion") or "").lower() == "cancelled"),
                None)


def _was_killed(job: dict) -> bool:
    """Concluded `cancelled`/`timed_out`, or failed with its running step cancelled."""
    conclusion = str(job.get("conclusion") or "").lower()
    return conclusion in ("cancelled", "timed_out") or (
        conclusion == "failure" and _cut_step(job) is not None)


# ---- a red job's own log (GRPH-2388) ---------------------------------------------------
#
# `gh run view --log` and `--log-failed` refuse a run that is still in progress ("logs will
# be available when it is complete"), and the step that writes the failed receipt is a step
# OF that run. The per-job REST endpoint answers for a job that has finished whatever the
# run is doing, so each red job's log is asked for by the `databaseId` the job list gave —
# never by matching a job name against a log prefix.

GH_LOG_ATTEMPTS = 2
GH_LOG_BACKOFF = 3.0
GH_LOG_TIMEOUT = 45.0
#: Wall clock for ALL the job logs of one receipt. A forge that is down must not hold the
#: failed receipt for minutes per job; what was not fetched is said, per job.
GH_LOG_BUDGET = 180.0
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
#: The timestamp Actions puts in front of every line of a job's log file.
_LOG_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?", re.MULTILINE)
_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")


def plain_log(text: str) -> str:
    """A job log without colour codes or the per-line timestamp, so a line starts where the
    program that printed it started it."""
    return _LOG_STAMP.sub("", _ANSI.sub("", (text or "").replace("\r\n", "\n")))


def job_log(repo: str, job_id, *, run=subprocess.run, sleep=time.sleep,
            attempts: int = GH_LOG_ATTEMPTS) -> tuple[str | None, str]:
    """One job's own log: `(text, "")`, or `(None, why)` when it could not be read.

    The two are never collapsed. A log that was not read says nothing about what the job
    printed, and a receipt that turned "not read" into "printed nothing" would send its
    reader after the wrong cause.
    """
    job_id = str(job_id or "").strip()
    if not job_id.isdigit():
        return None, "the run's job list gave no job id"
    if not _REPO.match(repo or ""):
        return None, "no repository was named to read it from"
    # Actions logs carry pytest colour, and `gh api` refuses such a body without this flag
    # (GRPH-1758). An older gh does not know the flag; it also did not refuse.
    cmd = ["gh", "api", f"repos/{repo}/actions/jobs/{job_id}/logs", "--allow-escape-sequences"]
    why = "it was not asked for"
    n = 0
    while n < attempts:
        try:
            done = run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=GH_LOG_TIMEOUT)
        except FileNotFoundError:
            return None, "`gh` is not installed on the runner"
        except subprocess.TimeoutExpired:
            why = f"`gh api` gave no answer in {GH_LOG_TIMEOUT:.0f}s"
        except (OSError, subprocess.SubprocessError) as e:
            why = f"`gh api` could not be run: {type(e).__name__}"
        else:
            if done.returncode == 0 and (done.stdout or "").strip():
                return done.stdout, ""
            err = " ".join((done.stderr or "").split())[:160]
            if done.returncode != 0 and "unknown flag" in err and cmd[-1].startswith("--allow"):
                cmd = cmd[:-1]
                continue  # the same attempt, asked the way this gh understands
            why = (f"`gh api` exited {done.returncode}" + (f": {err}" if err else "")
                   if done.returncode != 0 else "the job log came back empty")
        n += 1
        if n < attempts:
            sleep(GH_LOG_BACKOFF * n)
    return None, why


def red_job_logs(jobs_json: str, repo: str, *, fetch=None, clock=time.monotonic,
                 budget: float = GH_LOG_BUDGET) -> dict[str, tuple[str | None, str]]:
    """Each red job's own log, keyed by its `databaseId`: `(text, "")` or `(None, why)`.

    Killed jobs are read first, so the budget is spent on the jobs that have no FAILED line
    to go on. A job the job list gave no id for has no entry; `killed_jobs` says so.
    """
    fetch = fetch or job_log  # looked up at call time, so a test can replace it
    out: dict[str, tuple[str | None, str]] = {}
    started = clock()
    for job in _red_jobs(jobs_json):
        jid = str(job.get("databaseId") or "").strip()
        if not jid or jid in out:
            continue
        if clock() - started > budget:
            out[jid] = (None, f"the {budget:.0f}s allowed for reading job logs ran out "
                              "before it was asked for")
            continue
        out[jid] = fetch(repo, jid)
    return out


#: The stack-dump watchdog's per-process line (backend/scripts/stackdump_watchdog.sh,
#: GRPH-2384): `=== pid N running: <nodeid>`, `?` when the process was between tests.
#: Anchored at the start of a `plain_log` line: the same words inside an assertion diff or a
#: quoted fixture are indented or quoted, and must not be read as a test that was running.
WATCHDOG_RUNNING = re.compile(r"^=== pid (\d+) running: (.+?)\s*$")
#: The group header each dump opens with (`::group::` as printed, `##[group]` as stored), so
#: "fired with no test running" is told apart from "never fired".
WATCHDOG_FIRED = re.compile(r"^(?:##\[group\]|::group::)stackdump at (\d+)s:")
MAX_RUNNING = 8
MAX_NODEID = 240


def watchdog_running(log: str) -> list[str] | None:
    """The node ids the watchdog saw running in ONE job's log (GRPH-2388), no stacks.

    `None` when the watchdog never fired in it; `[]` when it fired and every process was
    between tests. A fleet seat cannot read a job log, so these lines are the only way it
    learns which test a killed shard was in.
    """
    ids: list[str] | None = None
    for line in plain_log(log).splitlines():
        if WATCHDOG_FIRED.match(line):
            ids = [] if ids is None else ids
            continue
        m = WATCHDOG_RUNNING.match(line)
        if not m:
            continue
        ids = [] if ids is None else ids
        node = m.group(2)[:MAX_NODEID]
        if node != "?" and node not in ids and len(ids) < MAX_RUNNING:
            ids.append(node)
    return ids


def _watchdog_note(job: dict, job_logs: dict[str, tuple[str | None, str]]) -> str:
    """What the receipt says about the watchdog for one killed job. Four answers, and the
    unread one is never worded as the watchdog's silence."""
    jid = str(job.get("databaseId") or "").strip()
    text, why = job_logs.get(jid) or (
        None, "it was not asked for" if jid else "the run's job list gave no job id")
    if text is None:
        return (f"its job log could not be read ({why}), so whether the stack-dump watchdog "
                "fired is not known")
    ids = watchdog_running(text)
    if ids is None:
        return "the stack-dump watchdog did not fire (its job log was read and has no dump)"
    if not ids:
        return "the stack-dump watchdog fired with no test running"
    return "running when the stack-dump watchdog fired: " + ", ".join(ids)


def killed_jobs(jobs_json: str, log: str = "",
                job_logs: dict[str, tuple[str | None, str]] | None = None) -> list[str]:
    """The red jobs the runner KILLED rather than a step failing (GRPH-1968).

    A job cancelled by its own `timeout-minutes` stops mid-pytest: no FAILED line, so the
    receipt used to name the job and no test, and gbfleet's bounce read "no pytest FAILED
    lines found" — a sentence that sends the reader hunting for a test failure that does not
    exist. `jobs_json` is `gh run view <id> --json jobs`; a killed job is one concluded
    `cancelled`/`timed_out`, or one whose running step was cancelled. Unreadable input yields
    nothing rather than raising, like `failing_jobs`.

    With `job_logs` (`red_job_logs`, GRPH-2388) each entry also says which tests the
    stack-dump watchdog saw running, that it did not fire, or that the job's log could not
    be read. `None` leaves the entry as before, for a caller that asked for no job log.
    """
    out: list[str] = []
    for job in _red_jobs(jobs_json):
        if not _was_killed(job):
            continue
        cut = _cut_step(job)
        own = (job_logs or {}).get(str(job.get("databaseId") or "").strip())
        bound = (TIMEOUT_LINE.search(own[0]) if own and own[0] else None) or \
            TIMEOUT_LINE.search(log or "")
        took = _minutes(str(job.get("startedAt") or ""), str(job.get("completedAt") or ""))
        where = f" in step '{cut.get('name')}'" if cut else ""
        after = f" after {took}" if took else ""
        why = (f"its {bound.group(1)}-minute timeout-minutes" if bound
               else "its timeout-minutes, or a cancel")
        name = job.get('name') or 'unnamed job'
        note = "" if job_logs is None else " — " + _watchdog_note(job, job_logs)
        out.append(f"{name} timed out{where}{after} — killed by {why}, not a test failure"
                   + note)
    return out


#: How the receipt opens the reasons for the red jobs it could name no test for (GRPH-3088).
#: `backend/app/services/fleet.py` looks for these words before it says the receipt gave none.
UNNAMED_PREFIX = "no failing test named: "
#: How many of the runner's own error lines a reason quotes.
MAX_ERROR_LINES = 2
#: How many of these jobs get a reason. The rest are counted.
MAX_UNNAMED = 5
#: The runner's own error line: `##[error]Process completed with exit code 1.`
_RUNNER_ERROR = re.compile(r"^##\[error\](.*\S)\s*$")


def _one_line(text: str) -> str:
    """`text` on one line, without the `; ` that separates the receipt's parts, bounded."""
    text = " ".join(text.split()).replace("; ", ", ")
    return text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE - 1].rstrip() + "…"


def _log_says(log: str) -> str:
    """The runner's first error lines and the last line printed before the first of them."""
    lines = [ln.strip() for ln in plain_log(log).splitlines() if ln.strip()]
    at = [i for i, ln in enumerate(lines) if _RUNNER_ERROR.match(ln)]
    if not at:
        return "the log has no ##[error] line"
    errors = [_one_line(_RUNNER_ERROR.match(lines[i]).group(1)) for i in at[:MAX_ERROR_LINES]]
    before = f", printed just before it: {_one_line(lines[at[0] - 1])}" if at[0] else ""
    return "the runner's error: " + " / ".join(errors) + before


def unnamed_failures(jobs_json: str,
                     job_logs: dict[str, tuple[str | None, str]] | None) -> list[str]:
    """Why each red job that names no failing test names none (GRPH-3088).

    Run 51852527978 posted `failing jobs: backend-sqlite` and nothing else. The reason went
    to the run's annotations, which a fleet seat cannot open. A log that was not read and a
    log that was read and has no FAILED line are different answers and are worded apart.
    Killed jobs are left out: `killed_jobs` already says what happened to them.
    """
    if job_logs is None:
        return ["no job log was asked for"]
    red = _red_jobs(jobs_json)
    if not red:
        return ["the run's job list could not be read or lists no red job, "
                "so no job log was asked for"]
    out: list[str] = []
    for job in red:
        if _was_killed(job):
            continue
        jid = str(job.get("databaseId") or "").strip()
        text, why = job_logs.get(jid) or (
            None, "it was not asked for" if jid else "the run's job list gave no job id")
        if text is not None and failing_test_report(plain_log(text))[1]:
            continue
        steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
        step = next((s.get("name") for s in steps
                     if str(s.get("conclusion") or "").lower() == "failure"), None)
        where = f" failed in step '{_one_line(str(step))}'" if step else ""
        said = (f"its job log could not be read ({_one_line(why)})" if text is None else
                "its job log was read and has no pytest FAILED or ERROR line, "
                + _log_says(text))
        out.append(f"{job.get('name') or 'unnamed job'}{where} — {said}")
    if len(out) > MAX_UNNAMED:
        out = out[:MAX_UNNAMED] + [f"{len(out) - MAX_UNNAMED} more red jobs name no test"]
    return out


def failed_attestation(*, commit: str, branch: str, jobs: list[str], tests: list[str],
                       run_url: str = "", matched: str = "", run_attempt: str = "",
                       commits: list[str] | None = None,
                       killed: list[str] | None = None,
                       errors: dict[str, str] | None = None,
                       total: int | None = None,
                       unnamed: list[str] | None = None) -> dict:
    """The receipt for a run that FAILED (GRPH-1410): `suite_green` with `passed: false`.

    Without it a red run and a run that never reported look the same to a reviewer — both
    read "no CI run has reported" — and the reviewer waits instead of bouncing. Naming the
    failing jobs and first failing tests gives the bounce its reason.
    """
    parts = []
    if jobs:
        parts.append("failing jobs: " + ", ".join(jobs))
    if killed:
        parts.append("timed out: " + "; ".join(killed))
    if tests:
        # The id list stays exactly as it was: readers find the ids after this prefix.
        parts.append("first failing tests: " + ", ".join(tests))
        if total is not None and total > len(tests):
            parts.append(f"{total} tests failed in total, {len(tests)} named")
        if errors is not None:
            # GRPH-2918: each named test's own error line, so a reader who cannot open the
            # run's log can still tell one cause from another.
            parts.append("errors: " + " | ".join(
                f"{t} — {errors.get(t) or NO_MESSAGE}" for t in tests))
    if unnamed:
        parts.append(UNNAMED_PREFIX + " | ".join(unnamed))
    detail = (f"CI failed on {branch or 'an unnamed ref'} at {commit[:12]}"
              + (" — " + "; ".join(parts) if parts else ""))
    return receipt(commit=commit, branch=branch, run_url=run_url, matched=matched,
                   run_attempt=run_attempt, commits=commits,
                   predicate={"name": "suite_green", "passed": False, "detail": detail})


def run_ref(run_url: str, run_attempt: str = "") -> str:
    """The run AND the attempt, e.g. `…/actions/runs/<id>/attempts/<n>` (GRPH-1113).

    `github.run_id` is the same for every re-run of a run, so a receipt naming only the run
    is identical across attempts — and `items.append_evidence` drops an identical receipt as
    a retry. For one head, pass → fail (re-run) → pass (manual re-run) then stores pass, fail:
    the third receipt equals the first and vanishes, and the latest verdict a reader sees is
    the fail. With the attempt in the ref, every attempt is a distinct receipt, in order.
    """
    attempt = (run_attempt or "").strip()
    if not run_url or not attempt:
        return run_url
    return f"{run_url.rstrip('/')}/attempts/{attempt}"


def receipt(*, commit: str, branch: str, run_url: str = "", matched: str = "",
            predicate: dict, run_attempt: str = "",
            commits: list[str] | None = None) -> dict:
    """One attestation carrying exactly ONE predicate (GRPH-1110).

    One, never several, because `valid_attestations` admits a receipt only when every
    predicate on it passed. `scans_clean` (scripts/scan_ci.py) is written by the same gate key
    as `suite_green`, and a failing scan riding on the suite's receipt would void the suite's
    pass too — every feature PR with a findings-bearing dependency would lose `suite_green`.
    Separate receipts keep each predicate answering only for what its own run checked.
    """
    # An exported Actions URL may already identify an attempt. Keep one canonical
    # join key for the drain's cost replay, including when the job is re-run.
    if run_attempt:
        run_url = re.sub(r"(/actions/runs/\d+)/attempts/\d+/?$", r"\1", run_url)
    return {
        "kind": "attestation",
        "adapter": "github-actions",
        "commit": commit,
        # GRPH-983: the ref as a FIELD, not only inside the predicate prose. A consumer that
        # has to regex `CI passed on <ref> at` is one rename away from silently reading every
        # receipt as unnamed — and "unnamed" is the believed case, so the failure would be a
        # guard quietly switching itself off.
        "branch": branch,
        # GRPH-992: how the item was matched — `explicit` or `branch`. Provenance on the
        # receipt, so a reader weighing an attestation does not have to reconstruct it.
        "matched": matched,
        "run_ref": run_ref(run_url, run_attempt),
        # GRPH-1411: every commit the run covered. A PR run vouches for all of them, but the
        # receipt lands only on the items the PR names; this lets the gate find it from an
        # item whose commit rode in another item's PR. Empty for a push run.
        "range": list(commits or []),
        "predicates": [predicate],
    }


def post_head(url: str, key: str, item_key: str, commit: str, *,
              timeout: float = 15.0) -> None:
    """Record the commit this run OBSERVED, whether or not it passed (GRPH-555).

    This is the half that makes an attestation expire. A passing run writes a receipt for
    the head; a FAILING run writes no receipt but must still move the head, or the last
    passing attestation goes on opening the gate for code that has since broken.
    """
    _call(url, key, {"id": item_key, "head_commit": commit}, timeout=timeout)


def post(url: str, key: str, item_key: str, receipt: dict, *, timeout: float = 15.0) -> None:
    """Attach the receipt to one item. Raises on anything that is not a success.

    Deliberately NOT swallowing errors. A misconfigured key that looked identical to a
    successful attestation would leave the item uncompletable with nothing saying why —
    the operator would go looking at the gate, which is working correctly.
    """
    _call(url, key, {"id": item_key, "evidence": [receipt]}, timeout=timeout)


def _call(url: str, key: str, arguments: dict, *, timeout: float = 15.0) -> None:
    """One `update_item` call. Raises on anything that is not a success."""
    call_tool(url, key, "update_item", arguments, timeout=timeout)


def call_tool(url: str, key: str, name: str, arguments: dict, *,
              timeout: float = 15.0) -> dict | None:
    """One MCP tool call. Raises on anything that is not a success.

    Returns the tool's `structuredContent` when that is an object, else None. A
    caller that only needed the raise can ignore it. `scan_ci` reads it back
    after a timed-out `update_item`: the write can commit and the response
    still never arrive (GRPH-1784).
    """
    item_key = arguments.get("id", name)
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": name, "arguments": arguments,
    }}).encode()
    req = urllib.request.Request(
        url.rstrip("/") + "/api/mcp", data=body,
        headers={"Content-Type": "application/json", "X-API-Key": key})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode())
    result = payload.get("result") or {}
    if result.get("isError") or "error" in payload:
        detail = (result.get("structuredContent") or {}).get("error") or payload.get("error")
        code = detail.get("code") if isinstance(detail, dict) else None
        if code == "not_found":
            raise ItemMissing(
                f"{item_key} is not on this Graphban, so this run did not attest it. "
                "It cannot reach `done` via CI until it exists here"
            )
        if code == "unauthorized":
            # Raised, not decided here. `main` has the run-wide evidence needed to tell a
            # foreign item from a key that is simply wrong, and this layer does not.
            raise OutOfScope(f"{item_key}: graphban refused the write: {detail}")
        raise RuntimeError(f"{item_key}: graphban refused the write: {detail}")
    content = result.get("structuredContent")
    return content if isinstance(content, dict) else None


def closing_refs(text: str) -> list[str]:
    """Ids a body names behind a closing verb, in first-seen order (GRPH-1541)."""
    out: list[str] = []
    for k in CLOSING_REF.findall(text or ""):
        k = k.upper()
        if k not in NOT_KEYS and k not in out:
            out.append(k)
    return out


def bound_keys(*, title: str = "", body: str = "", branch: str = "",
               text: str = "") -> tuple[list[str], list[str]]:
    """`(bound, mentioned)`: the ids this run vouches for, and the body ids it does NOT.

    GRPH-1541. What binds an item to a run:

    - an `Attests:` line anywhere (title, body or legacy text) — it wins outright;
    - an id in the PR TITLE (`GRPH-1: …`, `… (GRPH-1)`) — the title says what the PR is;
    - an id in the head BRANCH name;
    - a closing reference in the BODY (`Fixes GRPH-1`, `Closes GRPH-1`, `Resolves GRPH-1`).

    `main` adds items whose recorded branch IS the head branch, which is how an item's own
    PR still attaches when its body only mentions it. A bare body mention binds nothing: it
    is returned in `mentioned` so the run can say what it declined.

    `text` is the pre-GRPH-1541 single argument, which could not tell title from body. It
    keeps its old meaning — every id in it binds — for callers that never split it.
    """
    named = declared(title, body, text, branch)
    if named is not None:
        return list(dict.fromkeys(named)), []
    bound = item_keys(title, text, branch)
    for k in closing_refs(body):
        if k not in bound:
            bound.append(k)
    mentioned = [k for k in item_keys(body) if k not in bound]
    return bound, mentioned


def _search_items(url: str, key: str, **arguments) -> list[dict]:
    """`search_items` rows. Raises when the server could not be asked or refused.

    It never answers [] for a failure: that reads as "no item is on this branch"
    (GRPH-3508).
    """
    content = call_tool(url, key, "search_items", arguments)
    rows = (content or {}).get("results")
    if not isinstance(rows, list):
        raise RuntimeError("search_items: the reply carried no results list")
    return [r for r in rows if isinstance(r, dict)]


#: A server older than the `branch` filter (GRPH-3228) names it among what it does not take.
_BRANCH_REFUSED = re.compile(r"does not take [\w, ]*\bbranch\b")


def _rows_for_branch(search, url: str, key: str, branch: str, status: str) -> list[dict]:
    """One status's rows, filtered by the server where it can be (GRPH-3508)."""
    args = {"status": status, "fields": "full", "limit": 10_000}
    try:
        return search(url, key, branch=branch, **args)
    except RuntimeError as e:
        if not _BRANCH_REFUSED.search(str(e)):
            raise
    return search(url, key, **args)


#: Supervisor notes that name a commit on the item's own branch: the branch head
#: (`items.HEAD_MARKER`) and a child's commit (`items.COMMITTED_MARKER`). The strings are
#: copied, not imported: this script runs in CI with no backend on the path.
_ITEM_COMMIT_MARKERS = ("gbfleet: head is ", "gbfleet: committed ")
_NOTE_SHA = re.compile(r"\b([0-9a-f]{7,40})\b")


def recorded_commits(row: dict) -> list[str]:
    """Every commit a supervisor note on `row` names as the item's head or commit."""
    out: list[str] = []
    for e in row.get("evidence") or []:
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        for marker in _ITEM_COMMIT_MARKERS:
            if marker not in detail:
                continue
            m = _NOTE_SHA.search(detail[detail.index(marker) + len(marker):])
            if m and m.group(1) not in out:
                out.append(m.group(1))
    return out


def _git_answer(*args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None


def carries(commit: str, sha: str) -> bool | None:
    """Whether `sha` is `commit` or one of its ancestors. None when git cannot say.

    Three answers on purpose. A checkout that cannot read `commit` at all, or a shallow
    one, has not looked: an ancestor past the shallow boundary is absent from it and
    would read as "not in the history". A full checkout that has `commit` and not `sha`
    HAS looked — everything `commit` reaches is there, so `sha` is not in its history.
    """
    if not commit or not sha:
        return None
    have = _git_answer("cat-file", "-e", f"{commit}^{{commit}}")
    if have is None or have.returncode != 0:
        return None
    shallow = _git_answer("rev-parse", "--is-shallow-repository")
    if shallow is None or shallow.returncode != 0 or shallow.stdout.strip() != "false":
        return None
    there = _git_answer("cat-file", "-e", f"{sha}^{{commit}}")
    if there is None:
        return None
    if there.returncode != 0:
        return False
    got = _git_answer("merge-base", "--is-ancestor", sha, commit)
    if got is None or got.returncode not in (0, 1):
        return None
    return got.returncode == 0


def _named_in_range(item: str, base: str, commit: str) -> bool:
    """True when a commit subject in `base..commit` names `item` as a whole key."""
    if not base or not commit:
        return False
    got = _git_answer("log", "--format=%s", f"{base}..{commit}")
    if got is None or got.returncode != 0:
        return False
    want = re.compile(rf"(?<![A-Za-z0-9-]){re.escape(item)}(?![0-9])")
    return any(want.search(line) for line in got.stdout.splitlines())


def on_another_history(row: dict, commit: str, base: str = "") -> str:
    """Why `commit` is not this item's work, or "" (GRPH-2479).

    A branch NAME is not a history. Two drains in separate clones both cut `gb/wave-216`;
    one pushed, and its CI run was attested on the other clone's item too, whose commits
    were never on the remote. So an item matched by branch name alone is dropped when the
    ledger names commits for it and the attested commit carries none of them.

    "" is not "it is this item's work". It also covers an item with no commit recorded
    and a checkout that could not answer: nothing was compared, and the branch match
    stands as it did before. Only a comparison that ran and found a different history
    drops the item.
    """
    recorded = recorded_commits(row)
    if not recorded or not commit:
        return ""
    answers = [carries(commit, sha) for sha in recorded]
    if any(a is True for a in answers) or any(a is None for a in answers):
        return ""
    item = str(row.get("id") or "")
    if item and _named_in_range(item, base, commit):
        return ""
    named = ", ".join(sha[:12] for sha in recorded[-3:])
    return (f"its recorded commit(s) {named} are not in {commit[:12]}'s history: another "
            "item's work under the same branch name")


def items_on_branch(url: str, key: str, branch: str, search=None, *, commit: str = "",
                    base: str = "", dropped: list | None = None,
                    unread: list | None = None) -> list[str]:
    """Keys of items whose recorded `branch` is this run's head branch (GRPH-1409).

    Two items can share one branch and one PR, and a PR title names only one of them. The
    other then had no run that could ever attest it. Best effort: a status that cannot be
    read adds nothing and the PR text still decides, but it is printed as "branch tickets
    not read" and appended to `unread`, so it is not taken for an empty answer (GRPH-3508).

    With `commit` (GRPH-2479), an item whose recorded commits are not in that commit's
    history is left out: see `on_another_history`. Each one goes into `dropped` as
    `(key, why)` so the caller can say it rather than skip it silently.
    """
    if not branch:
        return []
    search = search or _search_items  # looked up at call time, so a test can replace it
    found: list[str] = []
    seen: set[str] = set()
    for status in ("in_progress", "review", "done"):
        try:
            rows = _rows_for_branch(search, url, key, branch, status)
        except (OSError, ValueError, RuntimeError, http.client.HTTPException) as e:
            print(f"::warning title=Branch tickets not read::branch tickets not read for "
                  f"status {status}: {_one_line(str(e) or repr(e))}")
            if unread is not None:
                unread.append(status)
            continue
        for row in rows:
            k = str(row.get("id") or "")
            if row.get("branch") != branch or not k or k in seen:
                continue
            seen.add(k)
            why = on_another_history(row, commit, base) if commit else ""
            if why:
                if dropped is not None:
                    dropped.append((k, why))
                continue
            found.append(k)
    return found


def covered_commits(base: str, head: str) -> list[str]:
    """`git rev-list base..head`, or [] when no base is given or git cannot answer."""
    if not base:
        return []
    try:
        out = subprocess.run(["git", "rev-list", f"{base}..{head}"], capture_output=True,
                             text=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


#: Attempts (and the base backoff in seconds) for a ledger that is slow or unreachable (GRPH-1590).
LEDGER_ATTEMPTS = 3
LEDGER_BACKOFF = 2.0


def is_transient(exc: BaseException) -> bool:
    """A timeout, a dropped connection or a 5xx: the ledger was not reachable, which says
    nothing about the suite. A 4xx (bad key, bad payload) is NOT transient and still fails."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    return isinstance(exc, OSError)  # URLError, TimeoutError, ConnectionError are all OSError


def with_retry(fn, *, attempts: int = LEDGER_ATTEMPTS, backoff: float = LEDGER_BACKOFF,
               sleep=time.sleep):
    """Run `fn`, retrying transient errors with exponential backoff; re-raise the last one."""
    for n in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - classified just below
            if not is_transient(e) or n == attempts - 1:
                raise
            sleep(backoff * (2 ** n))


def _replace_option(argv: list[str], name: str, value: str) -> list[str]:
    out, skip = [], False
    for i, a in enumerate(argv):
        if skip:
            skip = False
        elif a == name:
            skip = True
        elif a.startswith(name + "="):
            pass
        else:
            out.append(a)
    return out + [name, value]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--commit", required=True)
    ap.add_argument("--branch", default="")
    ap.add_argument("--text", default="",
                    help="legacy: text in which EVERY item key binds. Prefer --title/--body, "
                         "which a bare body mention cannot attest through (GRPH-1541)")
    ap.add_argument("--title", default="", help="PR title; every item key in it binds")
    ap.add_argument("--body", default="",
                    help="PR body; only `Attests:` and closing references (`Fixes GRPH-1`) bind")
    ap.add_argument("--run-url", default="")
    ap.add_argument("--run-attempt", default=os.environ.get("GITHUB_RUN_ATTEMPT", ""),
                    help="github.run_attempt; defaults to $GITHUB_RUN_ATTEMPT (GRPH-1113)")
    ap.add_argument("--base", default="",
                    help="PR base sha; the receipt records `git rev-list base..commit` "
                         "(GRPH-1411). Omit on a push run.")
    ap.add_argument("--covers", default="",
                    help="push run on main (GRPH-3551): the newest earlier commit whose CI "
                         "passed. Each commit in covers..commit, whose own run was dropped, "
                         "is attested as its own run would have attested it (mode attest).")
    ap.add_argument("--mode", choices=("attest", "head", "failed", "started"), default="attest",
                    help="`head` records the observed commit and runs even when CI failed; "
                         "`attest` writes the receipt and must not; `failed` writes a "
                         "`suite_green` receipt with passed=false and runs ONLY when CI failed.")
    ap.add_argument("--needs-json", default="",
                    help="toJSON(needs) of the gate job; names the failing jobs (mode failed)")
    ap.add_argument("--log-file", default="",
                    help="a CI log to scan for the first failing test ids (mode failed)")
    ap.add_argument("--jobs-file", default="",
                    help="`gh run view <id> --json jobs`; names the jobs that timed out "
                         "rather than failed a test (mode failed, GRPH-1968)")
    ap.add_argument("--repo", default="",
                    help="`owner/name`. When given, each red job's own log is read by job id "
                         "(`gh api repos/<repo>/actions/jobs/<id>/logs`): the receipt names "
                         "the tests the stack-dump watchdog saw running in a killed job, or "
                         "says its log could not be read (mode failed, GRPH-2388)")
    args = ap.parse_args(argv)

    covered_rc = 0
    if args.covers and args.mode == "attest":
        for sha in reversed(covered_commits(args.covers, args.commit)):
            if sha == args.commit:
                continue
            print(f"{sha[:12]}: its run was replaced by a newer push; attesting it from this run")
            rest = [a for a in (argv if argv is not None else sys.argv[1:])]
            sub = _replace_option(rest, "--commit", sha)
            sub = _replace_option(sub, "--covers", "")
            covered_rc = main(sub) or covered_rc

    url = os.environ.get("GRAPHBAN_URL", "").strip()
    key = os.environ.get("GRAPHBAN_GATE_KEY", "").strip()
    if not url or not key:
        # LOUD, and exit 0. Failing every PR because a repository secret is unset would be
        # worse than the problem this solves; skipping in silence would be the ships-inert
        # failure the PRD is about. So: say exactly what is missing and what it would do.
        missing = " and ".join(n for n, v in
                               (("GRAPHBAN_URL", url), ("GRAPHBAN_GATE_KEY", key)) if not v)
        print(f"::warning title=CI attestation skipped::{missing} is not set, so this green "
              f"run attested nothing. Items referenced by this PR cannot reach `done` until "
              f"a reviewer signs them off or the secret is configured.")
        return covered_rc

    keys, mentioned = bound_keys(title=args.title, body=args.body, branch=args.branch,
                                 text=args.text)
    # GRPH-1409: an `Attests:` line is a human's exact answer; without one, the items whose
    # recorded branch this is are attested too, and each one that the text did not name is
    # printed so it is never attested silently.
    unread: list = []
    if declared(args.title, args.body, args.text, args.branch) is None:
        dropped: list = []
        for extra in items_on_branch(url, key, args.branch, commit=args.commit,
                                     base=args.base, dropped=dropped, unread=unread):
            if extra not in keys:
                print(f"{extra}: recorded branch is {args.branch}, not named in the PR text; "
                      "attesting it too")
                keys.append(extra)
        # GRPH-2479: never silent. An item left out here gets no receipt from this run.
        for skipped, why in dropped:
            if skipped not in keys:
                print(f"{skipped}: recorded branch is {args.branch}, but {why}; "
                      "not attesting it")
    # GRPH-1541: said out loud, so a PR that meant to claim one of these knows to write
    # `Fixes <id>` or `Attests: <id>` rather than finding out at `done`.
    for skipped in (k for k in mentioned if k not in keys):
        print(f"{skipped}: only mentioned in the PR body, not attesting it (use `Fixes {skipped}` "
              "or an `Attests:` line to claim it)")
    if not keys:
        also = f" (branch tickets not read for: {', '.join(unread)})" if unread else ""
        print(f"no Graphban item key in the branch or PR text — nothing to attest{also}")
        return covered_rc

    commits = covered_commits(args.base, args.commit)
    matched = matched_by(args.title, args.body, args.text)
    if args.mode == "failed":
        log = ""
        if args.log_file:
            try:
                with open(args.log_file, encoding="utf-8", errors="replace") as fh:
                    log = fh.read()
            except OSError:
                log = ""
        jobs_json = ""
        if args.jobs_file:
            try:
                with open(args.jobs_file, encoding="utf-8", errors="replace") as fh:
                    jobs_json = fh.read()
            except OSError:
                jobs_json = ""
        # GRPH-2388: each red job's own log, asked for by job id. A log that could not be
        # read is carried as that, per job, into the receipt and the run's annotations.
        job_logs = None
        if args.repo:
            job_logs = red_job_logs(jobs_json, args.repo)
            names = {str(j.get("databaseId") or ""): j.get("name") or "unnamed job"
                     for j in _red_jobs(jobs_json)}
            for jid, (text, why) in job_logs.items():
                if text is None:
                    print(f"::warning title=Job log not read::{names.get(jid, jid)}: {why}")
                else:
                    log += "\n" + plain_log(text)
        killed = killed_jobs(jobs_json, log, job_logs)
        named, total = failing_test_report(log)
        # GRPH-3088: a red job with no test named says why. With no job log asked for at all,
        # tests named from `--log-file` are the answer.
        unnamed = [] if job_logs is None and named else unnamed_failures(jobs_json, job_logs)
        receipt = failed_attestation(
            commit=args.commit, branch=args.branch, jobs=failing_jobs(args.needs_json),
            tests=[t for t, _ in named], run_url=args.run_url, run_attempt=args.run_attempt,
            matched=matched, commits=commits, killed=killed, errors=dict(named), total=total,
            unnamed=unnamed)
        summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
        if killed and summary:
            try:
                with open(summary, "a", encoding="utf-8") as fh:
                    fh.write("### Timed out, not failed\n\n"
                             + "".join(f"- {k}\n" for k in killed) + "\n")
            except OSError:
                pass
    elif args.mode == "started":
        receipt = started_attestation(commit=args.commit, branch=args.branch,
                                      run_url=args.run_url, run_attempt=args.run_attempt,
                                      matched=matched)
    else:
        receipt = attestation(commit=args.commit, branch=args.branch, run_url=args.run_url,
                              run_attempt=args.run_attempt, matched=matched,
                              commits=commits)
    failures = []
    #: Ids this key was refused. Held rather than reported immediately, because whether they
    #: are FOREIGN or evidence of a broken key is decided by whether anything else worked.
    refused: list[str] = []
    wrote = 0
    for item_key in keys:
        try:
            if args.mode == "head":
                with_retry(lambda: post_head(url, key, item_key, args.commit))
                print(f"{item_key}: head is now {args.commit[:12]}")
            else:
                with_retry(lambda: post(url, key, item_key, receipt))
                print(f"{'recorded FAILED CI for' if args.mode == 'failed' else 'attested'} "
                      f"{item_key} at {args.commit[:12]}")
            wrote += 1
        except ItemMissing as e:
            # Loud skip, same family as a missing secret. Must be caught BEFORE
            # RuntimeError — ItemMissing is one.
            print(f"::warning title=CI attestation skipped::{e}")
        except OutOfScope as e:
            refused.append(str(e))
        except OSError as e:
            if not is_transient(e):
                failures.append(f"{item_key}: {e}")
                continue
            # GRPH-1590: an unreachable or slow ledger is not a red suite. Warn and move on;
            # failing here reported passing runs as failed and reopened signed-off items.
            print(f"::warning title=CI attestation skipped::{item_key}: ledger unreachable "
                  f"after {LEDGER_ATTEMPTS} attempts ({e!r}); nothing recorded")
        except (RuntimeError, ValueError) as e:
            # Every item is attempted before anything is reported. Stopping at the first
            # failure would leave a multi-item PR half attested with no record of which half.
            failures.append(f"{item_key}: {e}")

    # A PR that MENTIONS another project's item used to turn CI red — the whole step failed on
    # an id nobody asked it to write. But an `unauthorized` on everything is what a broken key
    # looks like too, and swallowing that would restore the failure `post` exists to prevent:
    # an item left uncompletable with nothing saying why.
    #
    # The run's own evidence separates them. If this key wrote something, it works, and a
    # refusal is the id belonging elsewhere. If it wrote nothing, that is not established.
    #
    # THE GAP, STATED: a PR whose every id is foreign still fails. It is indistinguishable
    # here from a broken key, and failing loudly on an accurate message is the safer half of
    # an ambiguity. `Attests: none` is the escape.
    for message in refused:
        if wrote:
            print(f"::warning title=CI attestation skipped::{message} — this key wrote other "
                  f"items in this run, so that id belongs to another project")
        else:
            failures.append(message)

    for f in failures:
        print(f"::error title=CI attestation failed::{f}")
    return 1 if failures or covered_rc else 0


if __name__ == "__main__":
    sys.exit(main())
