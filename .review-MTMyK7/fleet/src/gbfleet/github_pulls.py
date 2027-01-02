"""PR status reads over REST, reused within one cycle (GRPH-2828).

Every `gh pr view`, `gh pr list` and `gh pr checks` is a GraphQL call, and the GraphQL
allowance (5,000 points an hour) is shared by every drain on every host acting as the same
identity, the owner's own `gh`, and any agent session. On 2026-12-24 at 05:20Z it ran out:
the capability probe read nothing, a host declared no `gh`, the server refused it the merger
lease, and two signed-off, CI-green items sat unmerged for half an hour. The REST `core`
bucket is a separate 5,000 an hour and was mostly unused at the same moment.

So the reads the drain repeats every cycle — find a branch's PR, read its state, head,
draft flag, mergeability and checks — go to `gh api repos/{owner}/{repo}/...` here, and come
back in the JSON shape `gh pr view --json` / `gh pr list --json` print, so the callers parse
exactly what they parsed before. Writes that need GraphQL (`gh pr ready`, `gh pr merge`)
stay where they are.

A read is reused within one cycle: `github_budget.begin_cycle` drops the reuse, a write
through `propose._gh` drops it (the PR it changed must not read stale), and an entry is
never older than `REUSE_S` even in a process that never starts a cycle.

Past that reuse a read is conditional (GRPH-3384): it sends the last ETag, and a 304, which
GitHub does not charge, answers with the body `github_etags` kept.

`run(*args, timeout=...)` is `propose._gh`, so the GRPH-2633 gate, the rate event and the
call count apply to these reads as to any other `gh` call.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import github_budget, github_etags

#: The longest one read is reused, for a process that never calls `begin_cycle`.
REUSE_S = 20.0
#: What one branch lookup lists. A branch name is reused rarely; 30 covers it.
HEAD_PAGE = 30

Run = Callable[..., subprocess.CompletedProcess]

_reuse: dict[tuple[str, str, str], tuple[float, subprocess.CompletedProcess]] = {}
#: Tests replace this.
_clock = time.monotonic

#: Fields the list endpoint already carries. Asking only for these on a branch costs one
#: call; `mergeable`/`mergeStateStatus` need the PR's own endpoint.
_LIST_FIELDS = frozenset({
    "number", "url", "title", "body", "state", "isDraft", "headRefOid", "headRefName",
    "baseRefName", "isCrossRepository", "mergeCommit", "updatedAt", "createdAt",
})

_MERGE_STATE = {
    "clean": "CLEAN", "dirty": "DIRTY", "blocked": "BLOCKED", "behind": "BEHIND",
    "unstable": "UNSTABLE", "has_hooks": "HAS_HOOKS", "unknown": "UNKNOWN", "draft": "DRAFT",
}


def clear() -> None:
    """Forget every reused read. The next read asks GitHub."""
    _reuse.clear()


def _repo_key(repo: Path | str) -> str:
    try:
        return str(Path(repo).resolve())
    except OSError:
        return str(repo)


def _is_pull(row) -> bool:
    return (isinstance(row, dict) and type(row.get("number")) is int
            and isinstance(row.get("head"), dict))


def _is_answer(data, endpoint: str) -> bool:
    """Whether `data` is the JSON that endpoint returns, as far as its readers look."""
    parts = endpoint.split("?", 1)[0].rstrip("/").split("/")
    last = parts[-1]
    if last == "pulls":  # the collection is a list; every other read here is an object
        return isinstance(data, list) and all(_is_pull(row) for row in data)
    if not isinstance(data, dict):
        return False
    if parts[-2:-1] == ["pulls"]:
        return _is_pull(data) and str(data["number"]) == last
    for name, key in (("check-runs", "check_runs"), ("status", "statuses"),
                      ("runs", "workflow_runs")):
        if last == name:
            return isinstance(data.get(key), list)
    if parts[-2:-1] == ["commits"]:
        return isinstance(data.get("commit"), dict)
    return True


def _conditional_body(stored, endpoint: str) -> str | None:
    """The stored body worth an `If-None-Match`, or None.

    A 304 is answered with this body and is not fetched again, so it has to already be
    the JSON that endpoint returns. '{' kept beside a live ETag is not one: sending the
    tag would come back 304 and the caller would report a bad payload instead of reading.
    The same holds for `{}` under `pulls/7`, or pull 8 under it. An ETag that cannot be
    a header is not sent either."""
    if not (isinstance(stored, dict) and github_etags.usable_etag(stored.get("etag"))
            and isinstance(stored.get("body"), str) and stored["body"]):
        return None
    try:
        data = json.loads(stored["body"])
    except (ValueError, TypeError, RecursionError):
        return None
    return stored["body"] if _is_answer(data, endpoint) else None


def _get(repo: Path | str, endpoint: str, run: Run, timeout: float) -> subprocess.CompletedProcess:
    """One REST GET, reused within the cycle. Only an answer is reused: a failure is
    asked again, and a rate limit is already held off by the gate in `run`.

    A read that is not reused always asks GitHub, with the stored ETag when the stored
    body is the JSON that endpoint returns. Anything else is a full read."""
    key = (github_etags.identity(), _repo_key(repo), endpoint)
    hit = _reuse.get(key)
    now = _clock()
    if hit is not None and now - hit[0] <= REUSE_S:
        return hit[1]
    stored = github_etags.load(repo, endpoint)
    body = _conditional_body(stored, endpoint)
    argv = ["api", "--include", "--method", "GET"]
    if body is not None:
        argv.extend(["-H", f"If-None-Match: {stored['etag']}"])
    done = run(repo, *argv, endpoint, timeout=timeout)
    stdout = github_budget._clean(done.stdout or "")
    status, headers, body_text, bare = github_budget._split_http(stdout)
    if body is not None and github_budget._not_modified(status, done):
        done = subprocess.CompletedProcess(done.args, 0, body, "")
    elif done.returncode == 0:
        etag = headers.get("etag", "")
        done = subprocess.CompletedProcess(
            done.args, 0, stdout if bare else body_text, done.stderr)
        kept = github_etags.without_tokens(done.stdout) if etag else ""
        if kept and _json(done) is not None:
            github_etags.save(repo, endpoint, {"etag": etag, "body": kept})
        else:
            github_etags.drop(repo, endpoint)
    else:
        # The headers were for the gate in `run`; callers quote the last line of the body.
        return subprocess.CompletedProcess(done.args, done.returncode, body_text, done.stderr)
    _reuse[key] = (now, done)
    return done


def _json(done: subprocess.CompletedProcess):
    try:
        return json.loads(done.stdout or "null")
    except (ValueError, TypeError):
        return None


def _failed(text: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["gh"], 1, "", text)


def _encode(value: str) -> str:
    from .propose import _branch_path
    return _branch_path(value)


def number_of(selector: str) -> int:
    """The PR number a selector names (`123`, `#123`, a `/pull/123` URL), or 0 for a branch."""
    s = (selector or "").strip()
    if "/pull/" in s:
        tail = s.split("/pull/", 1)[1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        return int(tail) if tail.isdigit() else 0
    s = s.lstrip("#")
    return int(s) if s.isdigit() else 0


def _head_endpoint(branch: str) -> str:
    return (f"repos/{{owner}}/{{repo}}/pulls?state=all&head={{owner}}:{_encode(branch)}"
            f"&per_page={HEAD_PAGE}&sort=created&direction=desc")


def head_rows(repo: Path | str, branch: str, run: Run, *,
              timeout: float = 60.0) -> tuple[list[dict] | None, subprocess.CompletedProcess]:
    """`(rows, done)`: every PR from `branch` in any state, newest first, as REST rows.
    None when the listing was not read; `done` then says why."""
    done = _get(repo, _head_endpoint(branch), run, timeout)
    if done.returncode != 0:
        return None, done
    data = _json(done)
    if not isinstance(data, list):
        return None, _failed(f"gh api pulls?head={branch} returned something that was not a list")
    want = branch.strip()
    rows = [r for r in data if isinstance(r, dict)
            and str((r.get("head") or {}).get("ref") or "") == want]
    return rows, done


def _state(row: dict) -> str:
    if row.get("merged_at") or row.get("merged") is True:
        return "MERGED"
    return str(row.get("state") or "").upper()


def _mergeable(value) -> str:
    if value is True:
        return "MERGEABLE"
    if value is False:
        return "CONFLICTING"
    return "UNKNOWN"


def shaped(row: dict) -> dict:
    """A REST pull as the `gh pr view --json` fields it can answer."""
    head = row.get("head") if isinstance(row.get("head"), dict) else {}
    base = row.get("base") if isinstance(row.get("base"), dict) else {}
    head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
    base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else {}
    merge_sha = row.get("merge_commit_sha") if _state(row) == "MERGED" else None
    out = {
        "number": row.get("number"),
        "url": row.get("html_url") or "",
        "title": row.get("title") or "",
        "body": row.get("body") or "",
        "state": _state(row),
        "isDraft": bool(row.get("draft")),
        "headRefOid": head.get("sha") or "",
        "headRefName": head.get("ref") or "",
        "baseRefName": base.get("ref") or "",
        "isCrossRepository": github_budget.cross_repository(head, base),
        "mergeCommit": {"oid": merge_sha} if merge_sha else None,
        "updatedAt": row.get("updated_at") or "",
        "createdAt": row.get("created_at") or "",
    }
    if "mergeable" in row:
        out["mergeable"] = _mergeable(row.get("mergeable"))
    if "mergeable_state" in row:
        out["mergeStateStatus"] = _MERGE_STATE.get(str(row.get("mergeable_state") or "").lower(),
                                                   "UNKNOWN")
    return out


def _check_run(run: dict) -> dict:
    """A REST check run as the CheckRun entry `gh pr view --json statusCheckRollup` writes.

    REST names no workflow. An Actions job is the `github-actions` app, and its details URL
    is the job page, which `propose.is_actions_job` reads either way; a third-party check
    run keeps the key with an empty value, as gh writes it.
    """
    app = run.get("app") if isinstance(run.get("app"), dict) else {}
    actions = str(app.get("slug") or "") == "github-actions"
    return {
        "__typename": "CheckRun",
        "name": run.get("name") or "",
        "status": str(run.get("status") or "").upper(),
        "conclusion": str(run.get("conclusion") or "").upper(),
        "workflowName": "github-actions" if actions else "",
        "detailsUrl": run.get("details_url") or run.get("html_url") or "",
        "startedAt": run.get("started_at") or "",
        "completedAt": run.get("completed_at") or "",
    }


def _status(status: dict) -> dict:
    return {
        "__typename": "StatusContext",
        "context": status.get("context") or "",
        "state": str(status.get("state") or "").upper(),
        "targetUrl": status.get("target_url") or "",
        "startedAt": status.get("created_at") or "",
    }


_RUN_ID = re.compile(r"/actions/runs/(\d+)")
#: GitHub answered and will answer the same next time: this credential cannot list runs.
_RUNS_REFUSED = re.compile(r"\bHTTP (?:403|404)\b")


def _run_id(check: dict) -> int:
    """The Actions run a rollup entry belongs to, or 0 for anything that is not a job."""
    m = _RUN_ID.search(str(check.get("detailsUrl") or ""))
    return int(m.group(1)) if m else 0


def _when(stamp) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(stamp or ""))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _was_cancelled(wf_run: dict, checks: list[dict]) -> bool:
    """True when the whole run was cancelled, not only a job of it.

    The run's own conclusion says so, but only once the run has ended, and a gate job with
    `if: always()` still runs after the cancel: the run reads `queued` or `in_progress` until
    that job ends, and a gate that ends `failure` may turn the conclusion into a failure. So
    the run's jobs are read too, whatever the run's status:

    - cancelled jobs, and no job that failed before the cancel. A job that failed first is a
      real failure whatever the other jobs are called (GRPH-3232), and that run failed. A
      failed job that started only after the first cancelled job ended is the gate reading
      the cancel (GRPH-3234). A failed job with a time missing counts as having failed first. A job stopped by
      its own time limit reads the same as a cancel here, and a real test may start after it,
      so a newer run that is over has to have run every job that failed (GRPH-3236, see
      `_newer_ran`);
    - when no job carries a time, a cancelled job still carrying its unexpanded matrix name:
      see `_untimed_gate`.
    """
    run_cancelled = (str(wf_run.get("status") or "").lower() == "completed"
                     and str(wf_run.get("conclusion") or "").lower() == "cancelled")
    cancelled, failed = _cancelled_and_failed(checks)
    # GRPH-3230: a run concluded `cancelled` is read by its jobs too; a job that failed
    # before the cancel is a real failure the cancel does not take back.
    if not cancelled:
        return run_cancelled and not failed
    if not failed or _untimed_gate(checks):
        return True
    ended = [_when(c.get("completedAt")) for c in cancelled]
    began = [_when(c.get("startedAt")) for c in failed]
    broke = [_when(c.get("completedAt")) for c in failed]
    if None in ended or None in began or None in broke:
        return False
    # GRPH-3234: no job is cancelled before the cancel, so it had come by the FIRST cancelled
    # job's end, and after it only an `if: always()` job starts. Every job that started before
    # the cancel, a real failure among them, started before that first end. The last
    # cancelled job is no mark: one the gate does not wait for may still be stopping when the
    # gate starts and fails.
    return min(began) >= min(ended)


def _cancelled_and_failed(checks: list[dict]) -> tuple[list[dict], list[dict]]:
    from . import propose
    settled = propose._PASSING | propose._RUNNING | {"CANCELLED"}
    return ([c for c in checks if c["conclusion"] == "CANCELLED"],
            [c for c in checks if propose._check_verdict(c) not in settled])


def _untimed_gate(checks: list[dict]) -> bool:
    """True when the one failed job of a run whose jobs carry no times is taken for its gate.

    A matrix name never expanded is left only by a cancelled run, but it does not say that the
    failed job came after the cancel. With no time to place it, the job is taken for the gate
    only while the newer run goes on, or once the newer run ran a job of that name (GRPH-3232).
    """
    cancelled, failed = _cancelled_and_failed(checks)
    return (len(failed) == 1 and any("${{" in c["name"] for c in cancelled)
            and not any(c.get(key) for c in cancelled + failed
                        for key in ("startedAt", "completedAt")))


def _newer_ran(last: dict, own: list[dict], older: list[dict]) -> bool:
    """False when the newer run is over and did not run what the older one has to have re-run.

    GRPH-3230: a run whose jobs were all skipped says nothing about the head. A run still
    going stands in (the head is pending). One that is over must have run every job that
    failed in the `older` run: a failure it skipped or never listed stands (GRPH-3236).
    """
    if str(last.get("status") or "").lower() != "completed":
        return True
    if str(last.get("conclusion") or "").lower() == "skipped":
        return False
    ran = {c["name"] for c in own if str(c.get("conclusion") or "").upper() != "SKIPPED"}
    _, failed = _cancelled_and_failed(older)
    return bool(ran) and {c["name"] for c in failed} <= ran


def _without_replaced_runs(checks: list[dict], wf_runs: list[dict]) -> list[dict]:
    """`checks` less the jobs of every cancelled run a newer run of its workflow replaced.

    GRPH-3226: GitHub can start one workflow twice for one head and cancel the first. The
    commit then carries both runs' jobs, and the cancelled ones read as a failure while the
    real run is still going. Job names cannot pair the two, so the runs are compared. The
    newer run alone decides, so when its entries do not yet say that it is unfinished (its
    jobs may not be registered), one entry for the run itself does.
    """
    from . import propose
    by_run: dict[int, list[dict]] = {}
    for c in checks:
        by_run.setdefault(_run_id(c), []).append(c)
    newest: dict[object, dict] = {}
    for r in wf_runs:
        have = newest.get(r.get("workflow_id"))
        if have is None or _run_order(r) > _run_order(have):
            newest[r.get("workflow_id")] = r
    replaced: set[int] = set()
    deciding: dict[int, dict] = {}
    for r in wf_runs:
        last = newest[r.get("workflow_id")]
        if (r["id"] != last["id"] and r["id"] in by_run
                and _was_cancelled(r, by_run[r["id"]])
                and _newer_ran(last, by_run.get(last["id"], []), by_run[r["id"]])):
            replaced.add(r["id"])
            deciding[last["id"]] = last
    out = [c for c in checks if _run_id(c) not in replaced]
    for rid, r in deciding.items():
        own = by_run.get(rid, [])
        done = str(r.get("status") or "").lower() == "completed"
        if own and (done or any(propose._check_verdict(c) in propose._RUNNING for c in own)):
            continue
        name = str(r.get("name") or "workflow run")
        out.append({
            "__typename": "CheckRun", "name": name, "workflowName": name,
            "status": str(r.get("status") or "").upper(),
            "conclusion": str(r.get("conclusion") or "").upper() if done else "",
            "detailsUrl": r.get("html_url") or "",
            "startedAt": r.get("run_started_at") or "", "completedAt": "",
        })
    return out


def _run_order(wf_run: dict) -> tuple[int, int]:
    return int(wf_run.get("run_number") or 0), wf_run["id"]


def _deciding_checks(repo, sha: str, checks: list[dict], run: Run, timeout: float
                     ) -> tuple[list[dict] | None, subprocess.CompletedProcess | None]:
    """The checks that count at `sha`. Every reader of the rollup gets this one list.

    Asks for the head's runs only when an Actions job is red. A listing this credential may
    not read leaves the checks as they are; one that failed for a passing reason fails the
    read, as a failed check-run listing does, because a guess here bounces the item.
    """
    from . import propose
    settled = propose._PASSING | propose._RUNNING
    if not any(_run_id(c) and propose._check_verdict(c) not in settled for c in checks):
        return checks, None
    done = _get(repo, f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={sha}&per_page=100",
                run, timeout)
    if done.returncode != 0:
        said = f"{done.stdout or ''}\n{done.stderr or ''}"
        if _RUNS_REFUSED.search(said) and not propose._read_rate_limited(done):
            return checks, None
        return None, done
    data = _json(done)
    rows = data.get("workflow_runs") if isinstance(data, dict) else None
    wf_runs = [r for r in rows or [] if isinstance(r, dict) and isinstance(r.get("id"), int)]
    return _without_replaced_runs(checks, wf_runs), None


def _rollup(repo, sha: str, run: Run, timeout: float
            ) -> tuple[list[dict] | None, subprocess.CompletedProcess, bool]:
    """`(checks, last answer, statuses_unread)`.

    GRPH-3382: a commit-status read the credential is refused (403/404, not a rate limit;
    a private repo without Commit statuses: Read) leaves the check-runs standing and sets
    `statuses_unread`. A required check that is only a commit status is then missing from
    the rollup, so it still holds the merge."""
    runs = _get(repo, f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?per_page=100",
                run, timeout)
    if runs.returncode != 0:
        return None, runs, False
    statuses = _get(repo, f"repos/{{owner}}/{{repo}}/commits/{sha}/status?per_page=100",
                    run, timeout)
    statuses_unread = False
    if statuses.returncode != 0:
        from . import propose
        said = f"{statuses.stdout or ''}\n{statuses.stderr or ''}"
        if _RUNS_REFUSED.search(said) and not propose._read_rate_limited(statuses):
            statuses_unread = True
        else:
            return None, statuses, False
    got_runs = _json(runs)
    got_status = None if statuses_unread else _json(statuses)
    check_runs = got_runs.get("check_runs") if isinstance(got_runs, dict) else None
    commit_statuses = got_status.get("statuses") if isinstance(got_status, dict) else None
    if statuses_unread:
        commit_statuses = []
    if not isinstance(check_runs, list) or not all(isinstance(r, dict) for r in check_runs):
        return None, _failed("could not read check runs"), False
    if not isinstance(commit_statuses, list) or not all(isinstance(s, dict) for s in commit_statuses):
        return None, _failed("could not read commit statuses"), False
    out = [_check_run(r) for r in check_runs]
    out.extend(_status(s) for s in commit_statuses)
    kept, failed = _deciding_checks(repo, sha, out, run, timeout)
    if kept is None and failed is not None:
        return None, failed, False
    return kept, runs, statuses_unread


def _commits(repo, sha: str, run: Run, timeout: float) -> tuple[list[dict] | None,
                                                                subprocess.CompletedProcess]:
    done = _get(repo, f"repos/{{owner}}/{{repo}}/commits/{sha}", run, timeout)
    if done.returncode != 0:
        return None, done
    data = _json(done)
    commit = data.get("commit") if isinstance(data, dict) else None
    committer = commit.get("committer") if isinstance(commit, dict) else None
    when = committer.get("date") if isinstance(committer, dict) else ""
    return [{"oid": sha, "committedDate": when or ""}], done


def _wanted(fields: str) -> list[str]:
    return [f.strip() for f in (fields or "").split(",") if f.strip()]


def view(repo: Path | str, selector: str, fields: str, run: Run, *,
         timeout: float = 60.0) -> subprocess.CompletedProcess:
    """What `gh pr view <selector> --json <fields>` prints, read over REST.

    A branch resolves to its OPEN PR, newest first, as `gh pr view <branch>` does; a branch
    with none answers "no open pull request found", gh's miss, so `propose.view` falls back to the
    any-state listing exactly as before. A failed REST call (no credential, a rate limit,
    a 404) is passed through as it came back.
    """
    wanted = _wanted(fields)
    number = number_of(selector)
    row: dict | None = None
    if not number:
        branch = (selector or "").strip()
        rows, done = head_rows(repo, branch, run, timeout=timeout)
        if rows is None:
            return done
        open_rows = [r for r in rows if _state(r) == "OPEN"]
        if not open_rows:
            return _failed(f'no open pull request found for branch "{branch}"')
        row = open_rows[0]
        number = int(row.get("number") or 0)
        if wanted and set(wanted) <= _LIST_FIELDS:
            return _answer(shaped(row), wanted)
    done = _get(repo, f"repos/{{owner}}/{{repo}}/pulls/{number}", run, timeout)
    if done.returncode != 0:
        return done
    data = _json(done)
    if not isinstance(data, dict):
        return _failed(f"gh api pulls/{number} returned something that was not an object")
    pr = shaped(data)
    sha = pr.get("headRefOid") or ""
    if "statusCheckRollup" in wanted:
        if not sha:
            pr["statusCheckRollup"] = []
        else:
            rollup, failed, statuses_unread = _rollup(repo, sha, run, timeout)
            if rollup is None:
                return failed
            pr["statusCheckRollup"] = rollup
            if statuses_unread:
                pr["statusesUnread"] = ("commit statuses could not be read "
                                        "(Commit statuses: Read)")
    if "commits" in wanted:
        if not sha:
            pr["commits"] = []
        else:
            commits, failed = _commits(repo, sha, run, timeout)
            if commits is None:
                return failed
            pr["commits"] = commits
    return _answer(pr, wanted)


def _answer(pr: dict, wanted: list[str]) -> subprocess.CompletedProcess:
    body = {k: pr.get(k) for k in wanted} if wanted else pr
    if pr.get("statusesUnread"):
        body["statusesUnread"] = pr["statusesUnread"]
    return subprocess.CompletedProcess(["gh"], 0, json.dumps(body), "")


def list_head(repo: Path | str, branch: str, fields: str, run: Run, *,
              limit: int = 20, timeout: float = 60.0) -> subprocess.CompletedProcess:
    """What `gh pr list --head <branch> --state all --json <fields>` prints, over REST."""
    rows, done = head_rows(repo, branch, run, timeout=timeout)
    if rows is None:
        return done
    wanted = _wanted(fields)
    out = [{k: shaped(r).get(k) for k in wanted} if wanted else shaped(r)
           for r in rows[:limit]]
    return subprocess.CompletedProcess(["gh"], 0, json.dumps(out), "")


def is_write(args) -> bool:
    """True when this `gh` argv may change a PR, so reused reads must be dropped."""
    argv = [str(a) for a in args]
    if not argv:
        return False
    if argv[0] == "api":
        for flag in ("-X", "--method"):
            if flag in argv:
                i = argv.index(flag)
                if i + 1 < len(argv) and argv[i + 1].upper() != "GET":
                    return True
        return any(a.startswith(("-f", "-F", "--field", "--raw-field", "--input"))
                   for a in argv[1:]) and "--method" not in argv and "-X" not in argv
    if argv[0] == "pr" and len(argv) > 1:
        return argv[1] not in ("view", "list", "checks", "diff", "status")
    return False
