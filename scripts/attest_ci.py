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
FAILED_TEST = re.compile(r"^(?:FAILED|ERROR)\s+(\S+::\S+)", re.MULTILINE)
MAX_TESTS = 5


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


def failing_tests(log: str, limit: int = MAX_TESTS) -> list[str]:
    """The first few distinct failing test ids found in a CI log."""
    out: list[str] = []
    for t in FAILED_TEST.findall(log or ""):
        if t not in out:
            out.append(t)
        if len(out) >= limit:
            break
    return out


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


#: The stack-dump watchdog's per-process line (backend/scripts/stackdump_watchdog.sh,
#: GRPH-2384): `=== pid N running: <nodeid>`, `?` when the process was between tests. In
#: `gh run view --log` output every line is prefixed `<job>\t<step>\t<timestamp> `.
WATCHDOG_RUNNING = re.compile(r"=== pid (\d+) running: (.+?)\s*$")
#: The group header each dump opens with, so "fired with no test running" is told apart
#: from "never fired".
WATCHDOG_FIRED = re.compile(r"stackdump at (\d+)s:")
MAX_RUNNING = 8


def _job_of(line: str) -> str:
    """The job a `gh run view --log` line belongs to: its first tab field, or `""`."""
    return line.split("\t", 1)[0] if "\t" in line else ""


def watchdog_running(log: str) -> dict[str, list[str]]:
    """Per job, the node ids the watchdog saw running (GRPH-2388). Node ids only, no stacks.

    A job appears once the watchdog fired in it, even with no node id (every process was
    between tests); a job absent from the result is one the watchdog never fired in. A fleet
    seat cannot read a job log, so these lines are the only way it learns which test a
    killed shard was in.
    """
    out: dict[str, list[str]] = {}
    for line in (log or "").splitlines():
        if WATCHDOG_FIRED.search(line):
            out.setdefault(_job_of(line), [])
        m = WATCHDOG_RUNNING.search(line)
        if not m:
            continue
        ids = out.setdefault(_job_of(line), [])
        node = m.group(2)
        if node != "?" and node not in ids and len(ids) < MAX_RUNNING:
            ids.append(node)
    return out


def _watchdog_note(name: str, running: dict[str, list[str]]) -> str:
    ids = running.get(name)
    if ids is None and len(running) == 1 and "" in running:
        ids = running[""]  # an unprefixed log: one job's output, read directly
    if ids is None:
        return ("the stack-dump watchdog did not fire (no `=== pid N running:` line in its "
                "log)")
    if not ids:
        return "the stack-dump watchdog fired with no test running"
    return "running when the stack-dump watchdog fired: " + ", ".join(ids)


def killed_jobs(jobs_json: str, log: str = "",
                watchdog_log: str | None = None) -> list[str]:
    """The red jobs the runner KILLED rather than a step failing (GRPH-1968).

    A job cancelled by its own `timeout-minutes` stops mid-pytest: no FAILED line, so the
    receipt used to name the job and no test, and gbfleet's bounce read "no pytest FAILED
    lines found" — a sentence that sends the reader hunting for a test failure that does not
    exist. `jobs_json` is `gh run view <id> --json jobs`; a killed job is one concluded
    `cancelled`/`timed_out`, or one whose running step was cancelled. Unreadable input yields
    nothing rather than raising, like `failing_jobs`.

    With `watchdog_log` (the killed jobs' own logs, GRPH-2388) each entry also says which
    tests the stack-dump watchdog saw running — or that it did not fire. `None` leaves the
    entry as before, for a caller that fetched no such log.
    """
    running = None if watchdog_log is None else watchdog_running(watchdog_log)
    try:
        jobs = (json.loads(jobs_json or "{}") or {}).get("jobs") or []
    except (ValueError, AttributeError):
        jobs = []
    bound = TIMEOUT_LINE.search(log or "")
    out: list[str] = []
    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, dict):
            continue
        conclusion = str(job.get("conclusion") or "").lower()
        steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
        cut = next((s for s in steps if str(s.get("conclusion") or "").lower() == "cancelled"),
                   None)
        if conclusion not in ("cancelled", "timed_out") and not (
                conclusion == "failure" and cut is not None):
            continue
        took = _minutes(str(job.get("startedAt") or ""), str(job.get("completedAt") or ""))
        where = f" in step '{cut.get('name')}'" if cut else ""
        after = f" after {took}" if took else ""
        why = (f"its {bound.group(1)}-minute timeout-minutes" if bound
               else "its timeout-minutes, or a cancel")
        name = job.get('name') or 'unnamed job'
        note = "" if running is None else " — " + _watchdog_note(name, running)
        out.append(f"{name} timed out{where}{after} — killed by {why}, not a test failure"
                   + note)
    return out


def failed_attestation(*, commit: str, branch: str, jobs: list[str], tests: list[str],
                       run_url: str = "", matched: str = "", run_attempt: str = "",
                       commits: list[str] | None = None,
                       killed: list[str] | None = None) -> dict:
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
        parts.append("first failing tests: " + ", ".join(tests))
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
    """`search_items` rows, or [] when the server cannot be asked."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "search_items", "arguments": arguments}}).encode()
    req = urllib.request.Request(
        url.rstrip("/") + "/api/mcp", data=body,
        headers={"Content-Type": "application/json", "X-API-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            payload = json.loads(resp.read().decode())
        rows = ((payload.get("result") or {}).get("structuredContent") or {}).get("results")
    except (OSError, ValueError):
        return []
    return [r for r in rows or [] if isinstance(r, dict)]


def items_on_branch(url: str, key: str, branch: str, search=None) -> list[str]:
    """Keys of items whose recorded `branch` is this run's head branch (GRPH-1409).

    Two items can share one branch and one PR, and a PR title names only one of them. The
    other then had no run that could ever attest it. Best effort: an unreachable server
    adds nothing, and the PR text still decides.
    """
    if not branch:
        return []
    search = search or _search_items  # looked up at call time, so a test can replace it
    found: list[str] = []
    for status in ("in_progress", "review", "done"):
        for row in search(url, key, status=status, fields="full", limit=10_000):
            k = str(row.get("id") or "")
            if row.get("branch") == branch and k and k not in found:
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
    ap.add_argument("--watchdog-log", default="",
                    help="the killed jobs' `gh run view --job <id> --log` output; the "
                         "receipt names the tests the stack-dump watchdog saw running "
                         "(mode failed, GRPH-2388)")
    args = ap.parse_args(argv)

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
        return 0

    keys, mentioned = bound_keys(title=args.title, body=args.body, branch=args.branch,
                                 text=args.text)
    # GRPH-1409: an `Attests:` line is a human's exact answer; without one, the items whose
    # recorded branch this is are attested too, and each one that the text did not name is
    # printed so it is never attested silently.
    if declared(args.title, args.body, args.text, args.branch) is None:
        for extra in items_on_branch(url, key, args.branch):
            if extra not in keys:
                print(f"{extra}: recorded branch is {args.branch}, not named in the PR text; "
                      "attesting it too")
                keys.append(extra)
    # GRPH-1541: said out loud, so a PR that meant to claim one of these knows to write
    # `Fixes <id>` or `Attests: <id>` rather than finding out at `done`.
    for skipped in (k for k in mentioned if k not in keys):
        print(f"{skipped}: only mentioned in the PR body, not attesting it (use `Fixes {skipped}` "
              "or an `Attests:` line to claim it)")
    if not keys:
        print("no Graphban item key in the branch or PR text — nothing to attest")
        return 0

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
        watchdog = None
        if args.watchdog_log:
            try:
                with open(args.watchdog_log, encoding="utf-8", errors="replace") as fh:
                    watchdog = fh.read()
            except OSError:
                watchdog = ""
        killed = killed_jobs(jobs_json, log, watchdog)
        receipt = failed_attestation(
            commit=args.commit, branch=args.branch, jobs=failing_jobs(args.needs_json),
            tests=failing_tests(log), run_url=args.run_url, run_attempt=args.run_attempt,
            matched=matched, commits=commits, killed=killed)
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
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
