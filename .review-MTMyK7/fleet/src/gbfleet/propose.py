"""Propose a pushed branch for merge (GRPH-804, GRPH-2758).

The other half of "done does not mean merged". GRPH-798 made the supervisor HOLD an item whose
dependency's commit is not in the base; this is what makes that hold clear on its own, because
nothing in the loop ever proposed the merge.

The same draft is opened when a running child pushes its own branch while it still holds
the claim (GRPH-2758). CI runs on a pull request, so waiting until reap left a migration
item unable to collect `suite_green` until the child had already exited. Reap still
proposes a child that never pushed, and a branch this already opened reads "already
proposed" rather than a sibling.

Reported from super-arc: SA-417 reached `done` with its commit only on `origin/gb/p11-m1-4`,
while SA-416 — which only reached `review` — did have a PR. **The more complete item is the one
that went missing**, which is the wrong way round and is what makes this worth automating
rather than remembering.

A DRAFT, deliberately. The supervisor knows the work exists and is pushed; it does not know
whether anybody wants it reviewed, and opening a review request nobody asked for is a claim on
a person's attention. A draft proposes without demanding.

Shells out to `gh` rather than speaking to an API: `gbfleet` holds no forge credential and
should not start. `gh` is the operator's own login, so the PR is opened as the human who ran
the wave — which is also the honest attribution.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

INSTALL = "brew install gh   # or see https://cli.github.com"


@dataclass(frozen=True)
class Proposed:
    """What became of the attempt to propose a branch.

    `skipped` is a real outcome and is not `ok`, the same distinction `Pushed` makes and for
    the same reason: a branch that already has a PR and a branch nobody could propose must not
    look alike.
    """

    branch: str
    url: str = ""
    ok: bool = False
    skipped: bool = False
    reason: str = ""
    #: GRPH-2834. Set when this PR was opened for a branch whose earlier PR had already
    #: MERGED: "#<number> (<url>)" of that merged PR. Rework pushed after a bounce that
    #: landed once the PR merged is the case it names: the reviewed work is on the trunk,
    #: and this PR carries only what came after it.
    merged_before: str = ""
    #: GRPH-3487. Which labels the PR is missing and why; "" when it carries them all.
    #: Never a reason the PR did not open.
    labels_note: str = ""
    #: GRPH-3739. The update PR this proposal found had been closed by a person and was
    #: left closed rather than reopened; callers wait for a person instead of opening a
    #: sibling or merging the declined update.
    declined: bool = False


def find() -> str:
    return shutil.which("gh") or ""


def _call_limit(args: tuple[str, ...]) -> str:
    """Which GitHub budget a `gh` argv draws on (GRPH-2633). `gh api` on a REST path, `run`
    and `auth` are the REST core quota; `gh api graphql` and the pr commands speak GraphQL
    (GRPH-1752's rule for the pr commands). The two allowances are separate: a spent
    GraphQL side must not hold the REST create fallback, and a spent REST side must not
    hold a GraphQL read.
    """
    if args and args[0] == "api":
        return "graphql" if any(a in ("graphql", "/graphql") for a in args[1:]) else "rest"
    if args and args[0] in ("run", "auth"):
        return "rest"
    return "graphql"


#: GRPH-2872 (P136 Origin). A repository whose remote is on this host named Origin as its
#: source of truth. Neither GitHub nor `gh` is called for it; with no Origin installation the
#: call fails here, before `gh`. A mirror whose remote is still on github.com stays on `gh`.
ORIGIN_HOST = "cursor.com"
ORIGIN_NO_INSTALLATION = "origin_no_installation"


def _git_config(repo: Path) -> Path | None:
    """The config file of the repository at `repo`, read off disk (no `git` call, so a
    stubbed `subprocess.run` sees only the `gh` argv it expects). A worktree's `.git` is a
    file naming its gitdir; that gitdir's `commondir` holds the shared config."""
    dot = Path(repo) / ".git"
    try:
        if dot.is_file():
            text = dot.read_text(encoding="utf-8", errors="replace").strip()
            if not text.startswith("gitdir:"):
                return None
            gitdir = Path(text[len("gitdir:"):].strip())
            if not gitdir.is_absolute():
                gitdir = (Path(repo) / gitdir).resolve()
            common = gitdir / "commondir"
            if common.is_file():
                rel = common.read_text(encoding="utf-8", errors="replace").strip()
                gitdir = (gitdir / rel).resolve() if rel else gitdir
            config = gitdir / "config"
        elif dot.is_dir():
            config = dot / "config"
        else:
            return None
        return config if config.is_file() else None
    except OSError:
        return None


def remote_url(repo: Path, remote: str = "origin") -> str:
    """`remote`'s url in the repository at `repo`, read off disk; "" when unknown."""
    config = _git_config(repo)
    if config is None:
        return ""
    try:
        lines = config.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    section = ""
    want = f'[remote "{remote}"]'
    for raw in lines:
        line = raw.strip()
        if line.startswith("["):
            section = line
            continue
        if section != want or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip().lower() == "url":
            return value.strip()
    return ""


def remote_host(repo: Path, remote: str = "origin") -> str:
    """The host of `remote`'s url in the repository at `repo`, lowercased; "" when unknown.

    `https://cursor.com/codebase/x`, `git@cursor.com:codebase/x` and
    `ssh://git@cursor.com:22/codebase/x` all answer `cursor.com`.
    """
    config = _git_config(repo)
    if config is None:
        return ""
    try:
        lines = config.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    section = ""
    want = f'[remote "{remote}"]'
    for raw in lines:
        line = raw.strip()
        if line.startswith("["):
            section = line
            continue
        if section != want or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip().lower() != "url":
            continue
        m = re.match(r"^(?:[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)|(?:[^@/]*@)?([^/:]+):)",
                     value.strip(), re.IGNORECASE)
        return (m.group(1) or m.group(2)).lower() if m else ""
    return ""


def on_gitlab(repo: Path) -> bool:
    """True when `repo`'s remote is on a GitLab host (GRPH-2862). The forge calls of the
    merge path ask this and go to `gitlab_remote` instead of `gh`; every gate around them
    is the same code for both forges."""
    from . import gitlab_remote
    return gitlab_remote.remote(repo) is not None


def origin_refusal(repo: Path) -> subprocess.CompletedProcess | None:
    """A failed answer, made without running `gh`, when `repo` is an Origin repository.

    This box has no Origin client and holds no Origin installation, so the call cannot be
    made; it is never handed to `gh`, which would fail inside GitHub with a misleading
    error. None for any other remote — a GitHub mirror of an Origin repository included."""
    if remote_host(repo) != ORIGIN_HOST:
        return None
    return subprocess.CompletedProcess(
        ["gh"], 1, "",
        f"{ORIGIN_NO_INSTALLATION}: this repository's remote is on {ORIGIN_HOST} (Origin); "
        "no Origin installation is held, so neither GitHub nor gh was called\n")


def _gh(repo: Path, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
    # GRPH-2633. The identity's budget gates every gh call: while a rate limit holds the
    # budget this call draws on, no real call is made before the reset — the answer reads
    # as the same limit, so the caller waits exactly as it would on a real one. A call that
    # dies on the limit records one event naming the limit, the identity and the reset.
    from . import github_budget, github_rate, github_token
    # GRPH-2872. Origin is refused first: the rate gate may itself ask `gh` who it is.
    refused = origin_refusal(repo)
    if refused is not None:
        return refused
    # GRPH-2862. A GitLab remote is never `gh`'s: each MR goes through the GitLab
    # connector with the installation holder's token (`gitlab_remote`).
    from . import gitlab_remote
    refused = gitlab_remote.refusal(repo)
    if refused is not None:
        return refused
    # GRPH-2874. A GitHub holder that gave no token is not replaced by the person's login:
    # the call answers the holder's refusal without running (before the rate gate, which
    # may itself ask `gh` who it is).
    refused = github_token.refused_gh(args)
    if refused is not None:
        return refused
    blocked = github_rate.gate(repo, limit=_call_limit(args))
    if blocked is not None:
        return blocked
    # GRPH-2632. While the box's App token is in use it is the credential this call acts
    # as (GH_TOKEN outranks the host's stored gh login); None keeps the person's login.
    done = subprocess.run(["gh", *args], cwd=str(repo), capture_output=True, text=True,
                          timeout=timeout, env=github_token.env())
    github_rate.note(done, repo=repo)
    github_budget.note_call(args)
    github_budget.note_result(done)
    from . import github_pulls
    if github_pulls.is_write(args):
        # GRPH-2828. A write may have moved the PR a reused read describes.
        github_pulls.clear()
    return done


def _pr_view(repo: Path, selector: str, fields: str,
             timeout: float = 60.0) -> subprocess.CompletedProcess:
    """`gh pr view <selector> --json <fields>`, read over REST (GRPH-2828).

    The same JSON, from the REST `core` quota instead of the shared GraphQL allowance,
    and reused within one cycle.
    """
    from . import github_pulls
    return github_pulls.view(repo, selector, fields, _gh, timeout=timeout)


def _pr_list_head(repo: Path, branch: str, fields: str, limit: int = 20,
                  timeout: float = 60.0) -> subprocess.CompletedProcess:
    """`gh pr list --head <branch> --state all --json <fields>`, over REST (GRPH-2828)."""
    from . import github_pulls
    return github_pulls.list_head(repo, branch, fields, _gh, limit=limit, timeout=timeout)


def _read_rate_limited(done: subprocess.CompletedProcess) -> bool:
    """True when a read died on a GitHub rate limit, GraphQL or REST (GRPH-2828).

    The reads moved to REST, whose limit line is `API rate limit exceeded for ...`; the
    GraphQL sentence alone no longer covers them. Not "no such PR" either way.
    """
    if done.returncode == 0:
        return False
    return _graphql_rate_limited(done) or rest_rate_limited(_gh_text(done))


def rest_rate_limited(text: str) -> bool:
    """True when the text carries REST's primary or secondary limit sentence."""
    for line in (text or "").splitlines():
        low = line.lower()
        if "api rate limit exceeded" in low or "secondary rate limit" in low:
            return True
    return False


def _gh_text(done: subprocess.CompletedProcess) -> str:
    return f"{done.stderr or ''}\n{done.stdout or ''}"


def _graphql_rate_limited(done: subprocess.CompletedProcess) -> bool:
    """True when `gh` died on a GraphQL rate-limit line.

    `gh pr create` and the lookups before it speak GraphQL. A secondary limit there leaves
    the REST quota intact (GRPH-1752). A nonzero exit with that text is not "no such PR":
    reading it as empty is how a branch that already has a PR gets a sibling, and how a
    create that only the GraphQL side refused never gets opened.
    """
    if done.returncode == 0:
        return False
    for line in _gh_text(done).splitlines():
        low = line.lower()
        if "graphql" in low and "rate limit" in low:
            return True
    return False


#: How a merge hold for a spent GitHub limit starts (GRPH-2636). Not "no PR" and not
#: "done without a PR": those markers take a signed-off item out of `done`.
GH_RATE_LIMITED = "gh rate limited"

_RESET_HEADER = re.compile(
    r"(?:x-)?ratelimit-reset\s*[:=]\s*(\d{9,12})\b",
    re.IGNORECASE,
)
_RESET_AT_ISO = re.compile(
    r"reset(?:At|_at)?\s*[:=]\s*\"?"
    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?|\d{9,12})\"?",
    re.IGNORECASE,
)
_RETRY_AFTER = re.compile(r"\bretry-after\s*[:=]\s*(\d{1,6})\b", re.IGNORECASE)
_RESET_CLAUSE = re.compile(r"\(resets at ([^)]+)\)")


def github_rate_limited(text: str) -> bool:
    """True when `gh` died because GitHub's own limit is exhausted (GRPH-2636).

    The sentence gh prints is `GraphQL: API rate limit already exceeded`, with or
    without the `GraphQL:` prefix. A REST 403 that only says `rate limit exceeded`
    is not this: that stays a create failure, and the REST fallback (GRPH-1752)
    still runs only for the GraphQL sentence.
    """
    if not text:
        return False
    for line in text.splitlines():
        low = line.lower()
        if "api rate limit already exceeded" in low:
            return True
        if "graphql" in low and "rate limit" in low:
            return True
    return False


def _parse_epoch(token: str) -> float | None:
    token = (token or "").strip().strip('"')
    if token.isdigit():
        return float(token)
    try:
        dt = datetime.fromisoformat(token.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def rate_limit_reset_epoch(text: str) -> float | None:
    """Unix time GitHub named for the reset, or None when the text names none."""
    if not text:
        return None
    for pattern in (_RESET_HEADER, _RESET_AT_ISO):
        match = pattern.search(text)
        if match:
            epoch = _parse_epoch(match.group(1))
            if epoch is not None:
                return epoch
    match = _RETRY_AFTER.search(text)
    if match:
        return time.time() + float(match.group(1))
    match = _RESET_CLAUSE.search(text)
    if match:
        return _parse_epoch(match.group(1))
    return None


def _reset_clause(epoch: float | None) -> str:
    if epoch is None:
        return ""
    shown = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f" (resets at {shown})"


def rate_limit_reason(what: str, text: str) -> str:
    """The hold sentence: the limit line, and the reset when GitHub gave one."""
    line = ""
    for raw in (text or "").splitlines():
        if github_rate_limited(raw) or "rate limit" in raw.lower():
            line = raw.strip()
            break
    line = (line or "GitHub rate limit")[:200]
    return f"{GH_RATE_LIMITED}: {what}: {line}{_reset_clause(rate_limit_reset_epoch(text))}"


def _rest_also_limited(text: str) -> bool:
    """True when the REST fallback died on the same kind of limit, not a refusal."""
    if not text:
        return False
    low = text.lower()
    if "validation" in low or "422" in low:
        return False
    return github_rate_limited(text) or "rate limit" in low or rate_limit_reset_epoch(text) is not None


def is_rate_limit_hold(text: str) -> bool:
    """True when this outcome is only a GitHub rate limit (GRPH-2636).

    A validation failure after the REST fallback is not one: the limit sentence
    is absent and the detail names a different refusal. Both quotas spent — the
    REST detail still says rate limit — is still the limit.
    """
    if not text:
        return False
    # The sentence, not the prefix. A prefix check would stay true after
    # `github_rate_limited` was gutted, and the item would not be blocked.
    if github_rate_limited(text):
        return True
    # GRPH-2828: the status reads are REST now, and their limit says it in REST's words.
    if text.startswith(GH_RATE_LIMITED) and rest_rate_limited(text):
        return True
    low = text.lower()
    if "rest create failed:" in low:
        detail = low.split("rest create failed:", 1)[1]
        # The GraphQL side was already spent. REST naming the limit, or only the
        # reset header (the sentence was the line above, and a last-line slice
        # keeps the header), is still that limit. A validation detail is not.
        if "rate limit" in detail or "ratelimit-reset" in detail:
            return True
    return False


def rate_limit_wait_seconds(text: str) -> float | None:
    """Seconds until the reset named in `text`, or None when none is named.

    Negative once that moment has passed: the next cycle is already due.
    """
    epoch = rate_limit_reset_epoch(text)
    if epoch is None:
        return None
    return epoch - time.time()


def _rate_limit_line(done: subprocess.CompletedProcess) -> str:
    """The limit line plus any reset GitHub put on its own line.

    Keeping only the line that says "rate limit" drops `X-RateLimit-Reset`, and
    the merger then cannot wait for the reset it was given (GRPH-2636).
    """
    kept: list[str] = []
    for line in _gh_text(done).splitlines():
        low = line.lower()
        if ("rate limit" in low or _RESET_HEADER.search(line)
                or _RESET_AT_ISO.search(line) or _RETRY_AFTER.search(line)):
            kept.append(line.strip())
    if not kept:
        return "GraphQL rate limit"
    return " | ".join(kept)[:400]


def _limited(branch: str, what: str, line: str) -> Proposed:
    """A lookup that died on the rate limit. Not ok, and not a reason to open a PR."""
    return Proposed(branch=branch, reason=rate_limit_reason(what, line))


def existing(repo: Path, branch: str) -> str:
    """The URL of a PR already open for this branch, or "".

    Asked FIRST, every time. `gh pr create` on a branch that already has one fails, and a
    failure there would read as "could not propose" for work that was proposed perfectly well
    an hour ago — the wave would report a problem that is not one.
    """
    return _existing(repo, branch)[0]


def _existing(repo: Path, branch: str) -> tuple[str, str]:
    """`(url, rate-limit line)`. The line is set only for a GraphQL rate limit.

    Any other failure is `("", "")` — the "no open PR" `existing` has always returned.
    `propose` must not treat the rate-limit line as that (GRPH-1752).

    Only an OPEN PR is an answer (GRPH-2834). `gh pr view <branch>` falls back to the
    branch's closed or merged PR when none is open, and reading that as "already
    proposed" left rework pushed after a merge with no PR and no CI. A row that does not
    say its state is the pre-GRPH-2834 answer and still counts.
    """
    done = _pr_view(repo, branch, "url,state")
    if _read_rate_limited(done):
        return "", _rate_limit_line(done)
    if done.returncode != 0:
        return "", ""
    try:
        row = json.loads(done.stdout or "{}")
    except ValueError:
        return "", ""
    if not isinstance(row, dict):
        return "", ""
    state = str(row.get("state") or "").upper()
    if state and state != "OPEN":
        return "", ""
    return str(row.get("url") or ""), ""


#: A check-rollup entry that counts as passing. Anything else (pending, failed, cancelled)
#: is not green, and a PR with no checks at all is not green either (GRPH-1391).
_PASSING = {"SUCCESS", "SKIPPED", "NEUTRAL"}


#: A check-rollup entry still running. Anything neither passing nor this is a failure.
_RUNNING = {"", "PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED", "WAITING", "REQUESTED"}


def is_actions_job(check: dict) -> bool:
    """True when this rollup entry is a GitHub Actions job (GRPH-1757).

    `gh pr view --json statusCheckRollup` (cli/cli `api/export_pr.go`) writes a CheckRun
    with `workflowName` taken from the Actions workflow, and a StatusContext with
    `context`/`state`/`targetUrl` and no `workflowName` key. A third-party check run
    still has the key, and the value is empty. An entry that only has `name` — the shape
    this repo's own tests and older callers use for an Actions job — has no
    `workflowName` key at all, so a missing key stays an Actions job. An empty string is
    the third-party check run, unless its URL is an Actions job page.
    """
    if not isinstance(check, dict):
        return False
    if "workflowName" in check:
        if str(check.get("workflowName") or "").strip():
            return True
        url = str(check.get("detailsUrl") or "")
        return "/actions/runs/" in url or "/actions/jobs/" in url
    if str(check.get("__typename") or "") == "StatusContext":
        return False
    if check.get("context") and not check.get("name"):
        return False
    return bool(check.get("name"))


def _check_verdict(check: dict) -> str:
    return str(check.get("conclusion") or check.get("state") or "").upper()


def _checks_still_running(pr: dict) -> bool:
    """True when the rollup still has a check that has not finished.

    GitHub reports ``mergeStateStatus`` ``BLOCKED`` both for a missing review and
    for a required check that is still pending. The required check here is the
    job named CI, and that job posts ``suite_green`` before it exits, so a green
    ledger and a ``BLOCKED`` pull request are the same moment. A check whose
    ``status`` is ``COMPLETED`` has finished even when its conclusion is empty.
    An empty rollup is not "still running": there is no check to wait for, and
    ``BLOCKED`` stays branch protection.
    """
    rollup = pr.get("statusCheckRollup") or []
    if not isinstance(rollup, list):
        return False
    for check in rollup:
        if not isinstance(check, dict):
            continue
        if str(check.get("status") or "").upper() == "COMPLETED":
            continue
        if _check_verdict(check) in _RUNNING:
            return True
    return False


def _check_name(check: dict) -> str:
    return str(check.get("name") or check.get("context") or "unknown check")


def _branch_path(base: str) -> str:
    """Percent-encode a branch name for one `gh api` path segment.

    Unreserved characters (RFC 3986) stay as themselves. A slash in
    `release/2026.11.30` becomes `%2F`, which is what the rules route expects.
    The encoding lives here: this module may not import a network library, and
    the path parser that would do it sits in one (`test_only_the_named_doors_make_requests`).
    """
    out: list[str] = []
    for byte in base.encode("utf-8"):
        if (48 <= byte <= 57 or 65 <= byte <= 90 or 97 <= byte <= 122
                or byte in b"-._~"):
            out.append(chr(byte))
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def required_contexts(repo: Path, base: str) -> set[str] | None:
    """Status-check contexts the base branch requires, or None when the read failed.

    An empty set means the rules endpoint answered and none are configured. None means
    nobody could look — a 404, a non-JSON body, a missing base — and must not be read as
    "nothing is required". `gh api repos/{owner}/{repo}/rules/branches/{base}` is the
    aggregated rules view (classic protection and rulesets). `base` is percent-encoded
    so a slash in the branch name stays one path segment.
    """
    if not base or not find():
        return None
    try:
        done = _gh(repo, "api", f"repos/{{owner}}/{{repo}}/rules/branches/{_branch_path(base)}")
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        rules = json.loads(done.stdout or "")
    except ValueError:
        return None
    if not isinstance(rules, list):
        return None
    names: set[str] = set()
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
            continue
        params = rule.get("parameters") or {}
        checks = params.get("required_status_checks") if isinstance(params, dict) else None
        if not isinstance(checks, list):
            continue
        for entry in checks:
            if isinstance(entry, str) and entry:
                names.add(entry)
            elif isinstance(entry, dict) and entry.get("context"):
                names.add(str(entry["context"]))
    return names


def ci_rollup(repo: Path, branch: str, *, for_update: bool = False) -> tuple[str, str, str]:
    """(state, head, failing_job) for `branch`'s PR — the one reading of its check rollup.

    state is `green` (every check passed), `pending` (no repo-CI failure, some still
    running), `red` (an Actions job failed, or a required check failed — `failing_job`
    names it), `external` (every Actions job passed and the only failures are third-party
    statuses or other non-required checks — `failing_job` names those; GRPH-1757), or
    `unknown`: no `gh`, no PR, an unreadable answer, or a PR with NO checks. No checks is
    unknown rather than pending (GRPH-1392): a repo without CI would otherwise wait on it
    forever. A row that is not a dict also makes it `unknown` unless an Actions job failed
    (GRPH-3730): a malformed or truncated rollup is not a pass.
    With `for_update`, only a successfully read empty rollup returns `no_checks`.
    The watcher needs that distinction before it can run a local command instead of CI.

    `external` is not green. `ci_green` stays false while a third-party check is red.
    `ci_rollup.required_note` is "" after a read that could see the required set, and
    `required checks unread` when that read failed — an empty note is not "we looked and
    none are required" unless the rules call itself succeeded.
    `ci_rollup.statuses_note` is "" when commit statuses were read, and the view's
    `statusesUnread` sentence when they were not (GRPH-3382). A required context that
    is missing from that rollup is `pending`, not `green`: the drain does not treat the
    head as merge-ready on its own. `unknown` would not hold a reviewer.
    """
    ci_rollup.required_note = ""
    ci_rollup.statuses_note = ""
    # Every failed check name from THIS read, in order (the return keeps its one-name
    # contract for existing callers; the update watcher names all failed jobs).
    ci_rollup.failing_names = []
    if not branch or not find():
        return "unknown", "", ""
    try:
        done = _pr_view(repo, branch, "headRefOid,baseRefName,statusCheckRollup")
    except (OSError, subprocess.SubprocessError):
        return "unknown", "", ""
    if done.returncode != 0:
        return "unknown", "", ""
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        return "unknown", "", ""
    if not isinstance(data, dict):
        return "unknown", "", ""
    head = str(data.get("headRefOid") or "")
    rollup = data.get("statusCheckRollup")
    statuses_note = str(data.get("statusesUnread") or "").strip()
    if statuses_note:
        ci_rollup.statuses_note = statuses_note
    if not head or not isinstance(rollup, list) or (for_update and statuses_note):
        return "unknown", head, ""
    # No checks is unknown, not pending (GRPH-1392), unless the empty list is an
    # unread status rollup that still has to be compared with the required set.
    if not rollup and not statuses_note:
        return ("no_checks" if for_update else "unknown"), head, ""
    actions_failed: list[str] = []
    actions_running = False
    external_failed: list[str] = []
    external_running = False
    malformed = False
    for check in rollup:
        if not isinstance(check, dict):
            malformed = True
            continue
        verdict = _check_verdict(check)
        name = _check_name(check)
        if is_actions_job(check):
            if verdict in _PASSING:
                continue
            if verdict in _RUNNING:
                actions_running = True
                continue
            actions_failed.append(name)
            continue
        if verdict in _PASSING:
            continue
        if verdict in _RUNNING:
            external_running = True
            continue
        external_failed.append(name)
    if actions_failed:
        ci_rollup.failing_names = list(actions_failed)
        return "red", head, actions_failed[0]
    if malformed:
        return "unknown", head, ""
    required: set[str] | None = None
    if external_failed or statuses_note:
        required = required_contexts(repo, str(data.get("baseRefName") or ""))
    if external_failed:
        if required is None:
            # Looked and could not tell. Do not promote the external failure into repo CI:
            # that is the bounce GRPH-1757 removes. The note says the set was unread.
            ci_rollup.required_note = "required checks unread"
        else:
            required_hit = [name for name in external_failed if name in required]
            if required_hit:
                ci_rollup.failing_names = list(required_hit)
                return "red", head, required_hit[0]
    if statuses_note and required:
        present = {_check_name(c) for c in rollup if isinstance(c, dict)}
        missing = sorted(name for name in required if name not in present)
        if missing:
            # GRPH-3382. The context is absent because commit statuses were not read.
            # Pending holds the merge. Green would not, and unknown would not hold
            # a reviewer.
            return "pending", head, missing[0]
    if not rollup:
        return "unknown", head, ""
    if actions_running or (external_running and not external_failed):
        return "pending", head, ""
    if external_failed:
        ci_rollup.failing_names = list(external_failed)
        return "external", head, ", ".join(external_failed)
    return "green", head, ""


ci_rollup.required_note = ""
ci_rollup.statuses_note = ""
ci_rollup.failing_names = []


def ci_green(repo: Path, branch: str, head: str) -> bool:
    """True when `branch` has a PR whose head is `head` and every check on it passed.

    The full-suite receipt: CI already carries the SQLite and Postgres shards. Fails closed:
    no `gh`, no PR, a different head, no checks, or any check not passing all answer False.
    """
    if not head:
        return False
    state, at, _ = ci_rollup(repo, branch)
    return state == "green" and at == head


@dataclass(frozen=True)
class PrHead:
    """Mergeability and the check runs on a review PR's head (GRPH-2591).

    `readable` is False when `gh` could not be asked. That is not "clean" and not
    "no runs": a caller that cannot see the PR must not bounce it.
    """

    readable: bool
    mergeable: str = ""
    status: str = ""
    head: str = ""
    base: str = ""
    runs: tuple[dict, ...] = ()
    # Head commit's committedDate. Not the push: a commit can be old when it is pushed.
    pushed_at: float | None = None
    # PR updatedAt. A push moves it, so it floors the no-run window above.
    updated_at: float | None = None


def _commit_epoch(text: str) -> float | None:
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _head_pushed_at(commits: object, head: str) -> float | None:
    """Committer time of the head, or of the last listed commit when the oid is absent."""
    if not isinstance(commits, list) or not commits:
        return None
    wanted = (head or "").strip().lower()
    chosen = None
    for entry in commits:
        if not isinstance(entry, dict):
            continue
        oid = str(entry.get("oid") or "").strip().lower()
        if wanted and oid and (oid == wanted or oid.startswith(wanted) or wanted.startswith(oid)):
            chosen = entry
    if chosen is None and isinstance(commits[-1], dict):
        chosen = commits[-1]
    if not isinstance(chosen, dict):
        return None
    return _commit_epoch(str(chosen.get("committedDate") or ""))


def pr_head_state(repo: Path, branch: str) -> PrHead:
    """`mergeable`, `mergeStateStatus`, and the check runs on `branch`'s PR head.

    Unreadable (no `gh`, no PR, a non-JSON answer) is `readable=False`. An empty
    rollup is a readable PR on which GitHub registered no run for the head.
    """
    if not branch or not find():
        return PrHead(False)
    try:
        done = _pr_view(repo, branch,
                        "mergeable,mergeStateStatus,headRefOid,baseRefName,"
                        "statusCheckRollup,commits,updatedAt")
    except (OSError, subprocess.SubprocessError):
        return PrHead(False)
    if done.returncode != 0:
        return PrHead(False)
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        return PrHead(False)
    if not isinstance(data, dict):
        return PrHead(False)
    rollup = data.get("statusCheckRollup") or []
    runs = tuple(c for c in rollup if isinstance(c, dict)) if isinstance(rollup, list) else ()
    head = str(data.get("headRefOid") or "")
    return PrHead(
        True,
        mergeable=str(data.get("mergeable") or "").upper(),
        status=str(data.get("mergeStateStatus") or "").upper(),
        head=head,
        base=str(data.get("baseRefName") or "").strip(),
        runs=runs,
        pushed_at=_head_pushed_at(data.get("commits"), head),
        updated_at=_commit_epoch(str(data.get("updatedAt") or "")),
    )


def pr_conflicts(pr: PrHead) -> bool:
    """Whether GitHub reports the PR conflicted with its base (GRPH-2591).

    `DIRTY` is `mergeStateStatus`; `CONFLICTING` is `mergeable`. Either one means
    `pull_request` CI does not run. An unreadable PR is not conflicted.
    """
    if not pr.readable:
        return False
    return pr.mergeable == "CONFLICTING" or pr.status == "DIRTY"


def review_conflict_reason(branch: str, base: str, files: list[str]) -> str:
    """The sentence a builder is bounced with, plus the files when git can name them.

    Same words as the trunk-merge note: behind `origin/<base>` with conflicts; the
    child resolves them first.
    """
    ref = f"origin/{base}" if base else "origin/main"
    lead = f"{branch} is behind {ref} with conflicts; the child resolves them first"
    named = [f for f in files if f]
    if named:
        return f"{lead} ({', '.join(named)})"
    return lead


def no_ci_clock(pr: PrHead) -> tuple[float | None, str]:
    """`(start, source)` for the no-run window.

    `commit` is the head's committedDate. It is not a push time: an old commit
    pushed late is already past the window if that is the only clock. `updated`
    is the PR's updatedAt when that is later — a push moves it — and the window
    starts at the later of the two. No timestamp is `(None, "")`.
    """
    commit_at = pr.pushed_at
    updated = pr.updated_at
    if updated is not None and (commit_at is None or updated >= commit_at):
        return updated, "updated"
    if commit_at is not None:
        return commit_at, "commit"
    return None, ""


def no_ci_reason(head: str, at: float, *, source: str = "commit") -> str:
    """Why a review row went back: no check run on this head since `at`.

    `source="commit"` names that the time is the head's commit time, not the
    push. A builder reading an old commit date is not told it was the push.
    """
    when = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    short = (head or "its head")[:12]
    if source == "commit":
        return f"no CI ran for {short} since {when} (commit time, not push time)"
    return f"no CI ran for {short} since {when}"


def no_ci_expired(pr: PrHead, *, now: float, window: float, run_open: bool) -> bool:
    """Whether no check run is registered and the clock is older than `window`.

    A queued, running, or finished run counts (`pr.runs`). `run_open` is the
    rollup already read as still in progress. Either one is not "no run".
    The clock is `no_ci_clock`: the later of the head's commit time and the
    PR's updatedAt. An unknown time is not expired.
    """
    if run_open or not pr.readable or pr.runs:
        return False
    started, _source = no_ci_clock(pr)
    if started is None:
        return False
    return now - started >= window


def existing_any(repo: Path, branch: str) -> dict:
    """The newest PR for this branch in any state, or {}.

    `gh pr view <branch>` only finds OPEN PRs. After a bounce the PR is often closed, and
    creating a sibling for the same head is how GRPH-1031's reported waves grew #639 then
    #643 for one item. A closed or merged PR is still this branch's PR: update it, or say
    why not — do not open another.
    """
    if on_gitlab(repo):
        from . import gitlab_remote
        return gitlab_remote.existing_any(repo, branch)
    return _existing_any(repo, branch)[0]


def _history_ref(repo: Path, branch: str, head: str) -> str:
    """The local ref that stands for this branch's history, or "" when none resolves.

    A known `head` is the only answer: a local branch of the same name may be the pruned
    name's OLD branch (GRPH-2239), and asking it would call the old PR this branch's.
    """
    for ref in ([head] if head else [branch, f"origin/{branch}"]):
        if not ref:
            continue
        if _resolves(repo, ref):
            return ref
    return ""


def _resolves(repo: Path, ref: str) -> bool:
    try:
        done = subprocess.run(["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
                              cwd=str(repo), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _is_ancestor(repo: Path, oid: str, ref: str) -> bool | None:
    """True/False when local git can say whether `oid` is in `ref`'s history; None if not."""
    try:
        done = subprocess.run(["git", "merge-base", "--is-ancestor", oid, ref],
                              cwd=str(repo), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    # 0: an ancestor. 1: not one. 128: the commit is not here at all — and every commit in
    # `ref`'s history is, because `ref` resolved — so it is not in this history either.
    if done.returncode == 0:
        return True
    if done.returncode in (1, 128):
        return False
    return None


def _forge_contains(repo: Path, oid: str, target: str) -> bool | None:
    """Ask the forge whether `oid` is in `target`'s history, or None when it cannot say.

    GRPH-2239: the local clone is not always where the head lives — the branch was pruned,
    or the head was pushed from a worktree of another clone — and "cannot read the history
    here" used to mean "the name's old PR is this branch's". The forge has both commits.
    """
    if not oid or not target:
        return None
    try:
        done = _gh(repo, "api", f"repos/{{owner}}/{{repo}}/compare/{oid}...{target}",
                   "--jq", ".status")
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    status = (done.stdout or "").strip().strip('"').lower()
    if status in ("identical", "ahead"):
        return True
    if status in ("behind", "diverged"):
        return False
    return None


def _not_this_branch(repo: Path, row: dict, ref: str, *, branch: str = "", head: str = "",
                     base: str = "") -> bool:
    """True when a CLOSED or MERGED row's head is not on this branch's line of work.

    GRPH-2221: wave numbers restart per clone and per drain, so `gb/wave-21` can come back
    and `gh pr list --head gb/wave-21` then answers with a PR merged months ago from another
    branch of that name. That PR is not this branch's, and reusing it means no PR — and no
    CI — for the new head. A closed or merged PR whose head IS in this history is still this
    branch's (GRPH-1031). An OPEN PR follows the ref and is always this branch's.

    GRPH-2239: the row's head must be this head, or an ancestor of it that the base does not
    already carry — an old head merged into the base with a merge commit is an ancestor of
    every branch cut since, which is not the same line of work. When the local clone cannot
    answer, the forge is asked. When `head` is known and nobody can answer, the row is not
    this branch's: a sibling PR is visible and closable, a reused name's PR is no CI at all.
    Without a `head` (the read-only lookups) unknown keeps the old answer.
    """
    state = str(row.get("state") or "").upper()
    if state not in ("CLOSED", "MERGED"):
        return False
    oid = _oid(str(row.get("headRefOid") or ""))
    if not oid:
        return False
    head_oid = _oid(head)
    if head_oid and same_commit(oid, head_oid):
        return False
    if base and _resolves(repo, base) and _is_ancestor(repo, oid, base):
        # Already in the base, and not this head: a landed piece of the trunk, not this
        # branch's own PR.
        return True
    known = _is_ancestor(repo, oid, ref) if ref else None
    if known is None:
        known = _forge_contains(repo, oid, head_oid or branch)
    if known is None:
        return bool(head_oid)
    return not known


def _existing_any(repo: Path, branch: str, head: str = "",
                  base: str = "") -> tuple[dict, str]:
    """`(pr, rate-limit line)`. The line is set only for a GraphQL rate limit (GRPH-1752).

    Any other failure is `({}, "")`, which is what `existing_any` has always returned
    when `gh` did not exit zero. `propose` must not open a PR on the rate-limit line.

    A closed or merged PR from an earlier branch that only shares this name is skipped
    (GRPH-2221, GRPH-2239); see `_not_this_branch`.
    """
    done = _pr_list_head(repo, branch, "url,state,number,headRefOid", limit=20)
    if _read_rate_limited(done):
        return {}, _rate_limit_line(done)
    if done.returncode != 0:
        return {}, ""
    try:
        rows = json.loads(done.stdout or "[]")
    except ValueError:
        return {}, ""
    if not isinstance(rows, list):
        return {}, ""
    return _pick_prior(repo, rows, branch, head, base), ""


def _pick_prior(repo: Path, rows: list, branch: str, head: str, base: str) -> dict:
    """The one of `rows` that is this branch's PR (open, then closed, then merged), or {}."""
    found = [r for r in rows if isinstance(r, dict) and r.get("url")]
    if not found:
        return {}
    if any(_oid(str(r.get("headRefOid") or "")) and str(r.get("state") or "").upper()
           in ("CLOSED", "MERGED") for r in found):
        ref = _history_ref(repo, branch, head)
        found = [r for r in found
                 if not _not_this_branch(repo, r, ref, branch=branch, head=head, base=base)]
        if not found:
            return {}
    order = {"OPEN": 0, "CLOSED": 1, "MERGED": 2}
    found.sort(key=lambda r: order.get(str(r.get("state") or "").upper(), 9))
    row = found[0]
    return {
        "url": str(row.get("url") or ""),
        "state": str(row.get("state") or "").upper(),
        "number": row.get("number"),
        # The merged head, so a branch that has moved past it can open a new PR
        # instead of treating the merged one as this head's (GRPH-2776).
        "head": str(row.get("headRefOid") or ""),
    }


def lookup_pr(repo: Path, branch: str, head: str = "", base: str = "") -> tuple[dict, str]:
    """`(pr, why the forge could not be asked)` (GRPH-3527).

    `existing_any` answers {} both for "no PR" and for "could not look". A caller that
    opens a PR on {} needs the two apart: the second opens nothing.
    """
    try:
        if on_gitlab(repo):
            from . import gitlab_remote
            pr, err = gitlab_remote.view(repo, branch)
            if pr is None and not str(err).startswith("no PR for"):
                return {}, str(err) or "the merge request could not be read"
            return pr or {}, ""
        done = _pr_list_head(repo, branch, "url,state,number,headRefOid", limit=20)
        if _read_rate_limited(done):
            return {}, rate_limit_reason("pr list", _rate_limit_line(done))
        if done.returncode != 0:
            tail = _gh_text(done).strip().splitlines()
            return {}, tail[-1][:200] if tail else f"gh exited {done.returncode}"
        rows = json.loads(done.stdout or "[]")
        if not isinstance(rows, list):
            return {}, "the PR listing was not a list"
        return _pick_prior(repo, rows, branch, head, base), ""
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {}, str(exc)[:200]


def _listed(repo: Path, state: str, fields: str) -> list[dict]:
    """`gh pr list --state <state>` rows, or [] when it cannot be read."""
    return _listed_checked(repo, state, fields)[0]


def _listed_checked(repo: Path, state: str, fields: str) -> tuple[list[dict], str]:
    """`(rows, rate-limit line)`. [] on any other unreadable answer (GRPH-1752).

    A listing that cannot be read still answers [] to callers of `open_prs` /
    `merged_prs`. The line is how `propose` tells "GitHub said nothing" from "GitHub
    refused to say", and only the second one stops a create.

    The merged listing is the one every cycle re-read in full over GraphQL (GRPH-2635).
    It is a conditional REST GET: a 304 costs no quota and returns the rows already read.
    """
    if state in ("merged", "open"):
        # GRPH-2828: the open listing too. Both are conditional REST GETs.
        from . import github_budget

        def _run(argv, timeout=120.0):
            return _gh(repo, *argv[1:], timeout=timeout)

        rows, line = github_budget.listing(repo, state, fields, 200, run=_run)
        if line:
            return [], line
        return rows or [], ""
    done = _gh(repo, "pr", "list", "--state", state, "--limit", "200", "--json", fields)
    if _graphql_rate_limited(done):
        return [], _rate_limit_line(done)
    if done.returncode != 0:
        return [], ""
    try:
        rows = json.loads(done.stdout or "[]")
    except ValueError:
        return [], ""
    return ([r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []), ""


#: What an open-PR listing is asked for. `baseRefName` and `isCrossRepository` are how a
#: caller tells a PR this repository opened from one a fork opened with the same words
#: (GRPH-3562). A row that does not carry them cannot make that call.
_OPEN_PR_FIELDS = (
    "number,url,headRefName,headRefOid,baseRefName,isCrossRepository,"
    "isDraft,title,body,labels"
)


def open_prs_read(repo: Path, *, limit: int | None = None) -> tuple[list[dict] | None, str]:
    """`(rows, why unread)`.

    By default the watcher needs every open PR. A failed or incomplete read returns
    None so a missing update on the first pages cannot trigger a second PR (GRPH-3562).
    Only callers that can work with a partial view should supply a limit.
    """
    try:
        from . import github_budget

        def _run(argv, timeout=120.0):
            return _gh(repo, *argv[1:], timeout=timeout)

        rows, line = github_budget.listing(repo, "open", _OPEN_PR_FIELDS, limit, run=_run)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, f"the open PR listing could not be read: {exc}"[:200]
    if rows is None:
        return None, (line or "the open PR listing could not be read")[:200]
    return rows, ""


def open_prs(repo: Path) -> list[dict]:
    """The 200 most recently updated open PRs, or [] when the listing cannot be read."""
    rows, _why = open_prs_read(repo, limit=200)
    return rows or []


_CLOSED_PR_FIELDS = (
    "number,url,state,body,headRefName,headRefOid,baseRefName,isCrossRepository"
)
CLOSED_UPDATE_LIMIT = 100


def closed_prs_read(repo: Path, base: str) -> tuple[list[dict] | None, str]:
    """Search closed, unmerged update PRs for this base (GRPH-3739).

    A full page can prove a decline but cannot prove its absence. The caller checks
    for the target commit before deciding whether the search was complete.
    """
    from .upstream_sync import UPDATE_BRANCH_PREFIX

    unread = "the closed update PR search could not be read"
    try:
        done = _gh(repo, "pr", "list", "--state", "closed", "--base", base,
                   "--search", f"head:{UPDATE_BRANCH_PREFIX} is:unmerged sort:updated-desc",
                   "--limit", str(CLOSED_UPDATE_LIMIT), "--json", _CLOSED_PR_FIELDS)
        if done.returncode:
            return None, f"{unread}: {done.stderr.strip() or 'gh pr list failed'}"[:200]
        rows = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, f"{unread}: {exc}"[:200]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None, f"{unread}: expected a list of PRs"
    return rows, ""


def open_prs_stored(repo: Path) -> tuple[list[dict], str]:
    """`(rows, version)`: the open PRs as this host's drains last read them (GRPH-3488).

    Calls nothing. The label pass works from this: it may not spend a GitHub call to find
    out that nothing needs to change. [] when no open listing is stored."""
    from . import github_budget

    rows, version = github_budget.stored(repo, "open", _OPEN_PR_FIELDS)
    return rows or [], version


def open_prs_for_item(repo: Path, item_id: str) -> list[str]:
    """URLs of open PRs that declare `item_id`, or [] when the list cannot be read.

    `pr_receipts` is only what the ledger wrote down. A conflict rework opens a second PR
    and leaves `item.pr` on the first; the second is still open on the forge, and a merge
    that never asks the forge keeps retrying the conflicted one (GRPH-2593). Unreadable is
    [] — the receipts already in hand — not "the item has no other PR".
    """
    urls: list[str] = []
    if on_gitlab(repo):
        from . import gitlab_remote
        rows = gitlab_remote.open_requests(repo)
    else:
        rows = open_prs(repo)
    for pr in rows:
        if not _carries_item(pr, item_id):
            continue
        url = str(pr.get("url") or "").strip()
        if url and url not in urls:
            urls.append(url)
    return urls


def merged_prs(repo: Path) -> list[dict]:
    """Every MERGED PR with the head that landed, or [] when it cannot be read (GRPH-1709).

    Keyed on the COMMIT where `existing_any` is keyed on the BRANCH. That is the difference
    this exists for: `existing` is OPEN-only and `existing_any` answers {} for ANY `gh` that
    did not exit zero — which is what one rate limit shared by every drain on the account
    produces — so both can say "nothing here" about a head that landed an hour ago. A
    listing that cannot be read answers [] rather than "nothing merged", so this only ever
    narrows what `propose` is willing to open; it never widens it.
    """
    return _listed(repo, "merged", "number,url,headRefName,headRefOid")


def _pr_number(url: str) -> int:
    tail = (url or "").rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def _ownership_lines(body: str) -> list[str]:
    """`Items:` / `Attests:` lines. Empty when the body does not declare ownership."""
    return [line for line in str(body or "").splitlines()
            if line.startswith(("Items:", "Attests:"))]


def _carries_item(pr: dict, item: str) -> bool:
    """Whether the PR is `item`'s.

    An `Items:` or `Attests:` line is the declared ownership, and it outranks the title
    (GRPH-1452). A merge title "Merge origin/main (A) into B" names A without being A's
    PR; closing it when A merges drops B's only open PR. The title counts only when the
    body has no such line. A passing mention elsewhere in the body is not ownership.
    """
    lines = _ownership_lines(str(pr.get("body") or ""))
    if lines:
        return any(_names(line, item) for line in lines)
    return _names(str(pr.get("title") or ""), item)


def _commit_of(repo: Path, ref: str) -> str:
    """The commit `ref` names, or "" when this clone cannot resolve it."""
    if not ref:
        return ""
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
            cwd=str(repo), capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    return (done.stdout or "").strip()


def _moved_past_merged(repo: Path, branch: str, prior: dict, head: str) -> bool:
    """True when this branch's tip is a different commit from the merged PR's head.

    GRPH-2776. A merged PR whose head is this tip is still that head's PR: another
    PR for the same commit is the defect (GRPH-1031, GRPH-1709). A branch that
    continued after the merge — new commits on the same name — has no PR for the
    new tip, and treating the merged one as its PR is how the item sat in review
    with nothing for CI to run on.
    """
    merged = _oid(str(prior.get("head") or ""))
    # No recorded head: this is the pre-GRPH-2776 answer (the merged PR stands).
    # Do not ask git first — a lookup with nothing to compare against is not
    # "the tip moved", and callers that stub `gh` do not answer `git`.
    if not merged:
        return False
    tip = _oid(head) or _oid(_commit_of(repo, branch))
    if not tip:
        return False
    return not same_commit(merged, tip)


def _oid(value: str) -> str:
    """A hex commit id, or "". Anything else must not be interpolated into a compare URL."""
    text = str(value or "").strip().lower()
    if len(text) < COMMIT_MIN or len(text) > 40:
        return ""
    if not all(c in "0123456789abcdef" for c in text):
        return ""
    return text


def _keeper_head(repo: Path, number: int) -> str:
    """The keeper PR's head commit, or "" when it cannot be read.

    Unreadable is not "this other branch is contained". Callers treat "" as "could not
    look", and only a compared `ahead_by` above zero refuses the close.
    """
    if not number:
        return ""
    try:
        done = _pr_view(repo, str(number), "headRefOid")
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    return _oid(str(data.get("headRefOid") or ""))


def _commits_outside_keeper(repo: Path, other_oid: str, keeper_oid: str) -> bool:
    """True only when `other_oid` has commits `keeper_oid` does not (GRPH-1452).

    False when the other head is the keeper, when it is contained (`ahead_by` 0), or
    when the compare could not be read. The last of those is "nobody looked", so it does
    not by itself spare the PR — an older draft whose `Items:` line names the merged
    item is still closed, which is the case the compare could not decide.
    """
    other, keeper = _oid(other_oid), _oid(keeper_oid)
    if not other or not keeper or same_commit(other, keeper):
        return False
    try:
        done = _gh(repo, "api",
                   f"repos/{{owner}}/{{repo}}/compare/{keeper}...{other}")
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        return False
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    ahead = data.get("ahead_by")
    return isinstance(ahead, int) and not isinstance(ahead, bool) and ahead > 0


def close_item_prs(repo: Path, item: str, keeper_url: str, *, comment: str,
                   older_drafts_only: bool = False) -> tuple[str, ...]:
    """Close every other open `gb/*` PR of `item` with `comment` (GRPH-1396).

    `older_drafts_only` is the newer-attempt case: only drafts opened before the keeper are
    superseded. After a merge every other open PR of the item is, whatever its age. Best
    effort: a PR that cannot be closed stays open and nothing raises.

    A PR whose declared items do not include `item` stays open (GRPH-1452): the title is
    not ownership once the body has an `Items:` or `Attests:` line. So does one whose
    branch has commits the keeper does not — closing that throws away work the merge
    never carried. A compare that cannot be read does not invent that fact.
    """
    keeper = _pr_number(keeper_url)
    closed: list[str] = []
    keeper_head = ""
    looked = False
    try:
        rows = open_prs(repo)
        for pr in rows:
            url = str(pr.get("url") or "")
            if not url or url == keeper_url or not _carries_item(pr, item):
                continue
            if not str(pr.get("headRefName") or "").startswith("gb/"):
                continue
            number = pr.get("number") or _pr_number(url)
            if older_drafts_only and not (pr.get("isDraft") and keeper
                                          and int(number or 0) < keeper):
                continue
            if not looked:
                looked = True
                keeper_head = _keeper_head(repo, keeper)
            other = str(pr.get("headRefOid") or "")
            if keeper_head and _commits_outside_keeper(repo, other, keeper_head):
                continue
            done = _gh(repo, "pr", "close", str(number), "--comment", comment)
            if done.returncode == 0:
                closed.append(f"#{number}")
    except (OSError, subprocess.SubprocessError):
        pass
    return tuple(closed)


def _reopen(repo: Path, number) -> bool:
    """Reopen a closed PR. True when gh accepted it."""
    if not number:
        return False
    done = _gh(repo, "pr", "reopen", str(number))
    return done.returncode == 0


def _html_url(done: subprocess.CompletedProcess) -> str:
    """The `html_url` of a REST pull-request response, or ""."""
    try:
        data = json.loads(done.stdout or "")
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("html_url") or "")


def _opened(repo: Path, branch: str, url: str,
            items: tuple[str, ...] | list[str], merged_before: str = "",
            tasks: tuple[dict, ...] | list[dict] = ()) -> Proposed:
    """A PR exists at `url`. Older drafts of the same item are superseded (GRPH-1396)."""
    by = f"#{_pr_number(url)}" if _pr_number(url) else url
    for item in items:
        close_item_prs(repo, item, url, comment=f"Superseded by {by}",
                       older_drafts_only=True)
    reason = (f"opened for commits beyond merged PR {merged_before}"
              if merged_before else "")
    note = ""
    if tasks:
        from . import pr_labels
        note = pr_labels.apply(lambda *a: _gh(repo, *a), _pr_number(url),
                               pr_labels.labels_for(tasks))
    return Proposed(branch=branch, url=url, ok=True, reason=reason,
                    merged_before=merged_before, labels_note=note)


def propose(repo: Path, branch: str, base: str, *, title: str, body: str,
            head: str = "", items: tuple[str, ...] | list[str] = (),
            tasks: tuple[dict, ...] | list[dict] = (), draft: bool = True) -> Proposed:
    """Open a PR for `branch` against `base`, or say why not.

    Draft by default. A contribution update PR (GRPH-3562) is opened ready for its
    tests and merge, with `draft=False`.

    Never raises and never fails a wave. The work is committed and pushed by the time this
    runs; a PR that could not be opened is a thing for a person to finish, not a reason to
    call the wave broken.

    A branch whose head already has a PR — open, closed, or merged — is not given a
    sibling (GRPH-1031). Open: the push already updated it. Closed: reopen, or say why
    not. Merged at this tip: say so; another PR for the same head is the defect. Merged
    at an earlier tip, with new commits on the branch: open a PR for the new tip
    (GRPH-2776). The merged half is asked twice, by branch and then by COMMIT
    (GRPH-1709): a branch-keyed answer is "" whenever `gh` did not exit zero, and which
    head landed is a fact about a commit, not about a ref.

    A GraphQL rate limit is not "no PR" (GRPH-1752). A lookup that dies on that text
    returns not-ok and does not create. `gh pr create` dying on it opens the same draft
    through the REST pulls endpoint. Any other create failure is reported as before.
    """
    refused = origin_refusal(repo)
    if refused is not None:
        # GRPH-2872. Origin before `gh`: a missing `gh` is not why an Origin branch was
        # not proposed, and `gh` is never the client for it.
        return Proposed(branch=branch, skipped=True,
                        reason=f"nothing proposed {branch}: {refused.stderr.strip()}")
    from . import gitlab_remote
    if gitlab_remote.remote(repo) is not None:
        # GRPH-2862. GitLab before `gh`: the holder's token opens or updates the merge
        # request, and a missing token is named, not handed to `gh`.
        return gitlab_remote.propose(repo, branch, base, title=title, body=body)
    if not find():
        return Proposed(branch=branch, skipped=True,
                        reason=f"gh is not installed, so nothing proposed {branch}. {INSTALL}")
    if not base:
        return Proposed(branch=branch, skipped=True,
                        reason="no base branch to propose against")
    from .upstream_sync import UPDATE_BRANCH_PREFIX

    # Update bases are already bare branch names, even for origin/release.
    # Ordinary worktrees can pass a remote-tracking ref such as origin/main.
    update = branch.startswith(UPDATE_BRANCH_PREFIX)
    if not update:
        base = base.removeprefix("origin/")
    merged_before = ""
    try:
        already, limited = _existing(repo, branch)
        if limited:
            return _limited(branch, "pr view", limited)
        if already:
            return Proposed(branch=branch, url=already, skipped=True,
                            reason="already proposed")
        prior, limited = _existing_any(repo, branch, head, base)
        if limited:
            return _limited(branch, "pr list", limited)
        if prior:
            state = prior.get("state") or ""
            url = prior.get("url") or ""
            number = prior.get("number")
            # GRPH-2776. The merged PR covers this tip only when the tip IS that
            # head. New commits on the branch need their own PR.
            moved = state == "MERGED" and _moved_past_merged(repo, branch, prior, head)
            if state == "MERGED" and not moved:
                return Proposed(
                    branch=branch, url=url, skipped=True,
                    reason=f"head already merged as PR #{number}; not opening a sibling",
                )
            if state == "CLOSED":
                if update:
                    pr, why = read_update_pr(repo, url, branch=branch, base=base, head=head)
                    if pr is None or pr.get("state") != "CLOSED" or pr.get("number") != number:
                        return Proposed(branch=branch, reason=why or "update PR changed")
                    # A person closed the update PR, declining this target commit. Do not
                    # reopen it and auto-merge what they closed (GRPH-3739).
                    return Proposed(
                        branch=branch, url=url, skipped=True,
                        reason=f"update PR #{number} was closed; waiting for a person",
                        declined=True,
                    )
                # GRPH-1452: a PR closed as superseded, whose branch has since moved,
                # is reopened here. Leaving it closed is "already has closed PR; not
                # opening a sibling", and the item then sits in review with no PR.
                if _reopen(repo, number):
                    return Proposed(
                        branch=branch, url=url, ok=True,
                        reason=f"reopened existing PR #{number}",
                    )
                return Proposed(
                    branch=branch, url=url, skipped=True,
                    reason=f"branch already has closed PR #{number}; not opening a sibling",
                )
            if url and state == "OPEN":
                return Proposed(branch=branch, url=url, skipped=True,
                                reason="already proposed")
            # `moved`: the merged PR is an earlier tip. Fall through and open one
            # for the commits it does not carry, and say which PR merged before it
            # (GRPH-2834).
            if moved:
                merged_before = f"#{number} ({url})" if number else url
        if head:
            # GRPH-1396: another branch whose open PR already carries this commit (a salvage
            # of a stopped child, a re-reap). A second PR for the same commit is the defect.
            opened, limited = _listed_checked(
                repo, "open", "number,url,headRefName,headRefOid,isDraft,title,body")
            if limited:
                return _limited(branch, "pr list", limited)
            for pr in opened:
                if (pr.get("headRefName") != branch and pr.get("url")
                        and same_commit(str(pr.get("headRefOid") or ""), head)):
                    return Proposed(
                        branch=branch, url=str(pr["url"]), skipped=True,
                        reason=f"commit already carried by open PR #{pr.get('number')} "
                               f"({pr.get('headRefName')}); not opening a second")
            # GRPH-1709: or a PR that already MERGED it — this branch's own included, which
            # the lookups above answer by ref and so can miss. Reaping gb/p86-56 after #1846
            # had landed opened #1847 for one and the same head, and the merge loop went on
            # proposing that duplicate on every later cycle.
            landed, limited = _listed_checked(
                repo, "merged", "number,url,headRefName,headRefOid")
            if limited:
                return _limited(branch, "pr list", limited)
            for pr in landed:
                if (pr.get("url")
                        and same_commit(str(pr.get("headRefOid") or ""), head)):
                    return Proposed(
                        branch=branch, url=str(pr["url"]), skipped=True,
                        reason=f"head already merged as PR #{pr.get('number')} "
                               f"({pr.get('headRefName')}); not opening a second")
        create_args = ["pr", "create"]
        if draft:
            create_args.append("--draft")
        create_args += ["--head", branch,
                        "--base", base, "--title", title, "--body", body]
        done = _gh(repo, *create_args)
    except (OSError, subprocess.SubprocessError) as exc:
        return Proposed(branch=branch, reason=f"gh could not run: {exc}")
    if done.returncode != 0:
        if _graphql_rate_limited(done):
            # GraphQL is spent; REST is a different quota. The draft is the same request
            # `gh pr create --draft` would have sent (GRPH-1752). `-F` so draft is a
            # boolean, not the string "true".
            try:
                rest_args = [
                    "api", "-X", "POST", "repos/{owner}/{repo}/pulls",
                    "-f", f"title={title}",
                    "-f", f"head={branch}",
                    "-f", f"base={base}",
                    "-f", f"body={body}",
                ]
                if draft:
                    rest_args += ["-F", "draft=true"]
                rest = _gh(repo, *rest_args)
            except (OSError, subprocess.SubprocessError) as exc:
                return Proposed(branch=branch, reason=f"gh could not run: {exc}")
            if rest.returncode == 0:
                url = _html_url(rest)
                if url:
                    return _opened(repo, branch, url, items, merged_before, tasks)
                return Proposed(
                    branch=branch,
                    reason="gh pr create rate limited; REST create reported success without a URL")
            rest_text = _gh_text(rest)
            if _rest_also_limited(rest_text):
                # Both quotas spent. Keep the whole answer: the reset is often
                # the line under the sentence, and a last-line slice drops one
                # of them (GRPH-2636).
                return Proposed(
                    branch=branch,
                    reason=rate_limit_reason("pr create", _gh_text(done) + "\n" + rest_text),
                )
            tail = rest_text.strip().splitlines()
            detail = tail[-1][:200] if tail else rest.returncode
            return Proposed(
                branch=branch,
                reason=f"gh pr create rate limited; REST create failed: {detail}")
        if gh_unauthenticated(_gh_text(done)):
            # GRPH-2588: a host fact, not a refusal of this branch.
            return Proposed(branch=branch,
                            reason=_unauthenticated_reason(f"a PR for {branch}", done))
        tail = (done.stderr or done.stdout or "").strip().splitlines()
        return Proposed(branch=branch,
                        reason=f"gh pr create failed: {tail[-1][:200] if tail else done.returncode}")
    url = next((line.strip() for line in (done.stdout or "").splitlines()
                if line.strip().startswith("http")), "")
    if url:
        # GRPH-1396: this attempt replaces older drafts of the same item.
        return _opened(repo, branch, url, items, merged_before, tasks)
    return Proposed(branch=branch, reason="gh reported success without a URL")


def edit_pr_body(repo: Path, selector: str, *, body: str = "",
                 title: str = "") -> tuple[bool, str]:
    """Rewrite a PR's body (and optionally title), and say whether GitHub took it.

    A contribution update PR records its target commit and test result in its body
    (GRPH-3562): the watcher rewrites that body when the target moves or a test run ends.
    """
    args = ["pr", "edit", selector]
    if title:
        args += ["--title", title]
    if body:
        args += ["--body", body]
    if len(args) == 3:
        return True, ""
    try:
        done = _gh(repo, *args)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"gh could not run: {exc}"
    if done.returncode == 0:
        return True, ""
    tail = (done.stderr or done.stdout or "").strip().splitlines()
    return False, f"gh pr edit failed: {tail[-1][:200] if tail else done.returncode}"


def read_update_pr(repo: Path, selector: str, *, branch: str, base: str,
                   head: str) -> tuple[dict | None, str]:
    """Read the exact PR in origin before a write, including after a long test run."""
    from . import github_pulls
    from .upstream_sync import is_our_update_pr

    if not _pr_number(selector):
        return None, "update PR has no numbered URL"
    # A retarget can happen between the body edit, marking ready and merging.
    github_pulls.clear()
    pr, err = view(repo, selector, fields="number,url,state,isDraft,headRefOid,headRefName,"
                                          "baseRefName,isCrossRepository,mergeCommit")
    if pr is None:
        return None, err
    if (pr.get("url") != selector or not is_our_update_pr(pr, base)
            or pr.get("headRefName") != branch):
        return None, f"update PR does not match this repository's {branch} into {base}"
    pr_head = str(pr.get("headRefOid") or "")
    if not head or pr_head != head:
        return None, f"PR head {pr_head[:12]} is not the tested commit {head[:12]}"
    return pr, ""


def merge_update(repo: Path, selector: str, *, branch: str, base: str, head: str,
                 item_id: str = "target update") -> Merged:
    """Merge one contribution update PR with a real merge commit (GRPH-3562, GRPH-3564).

    Only the exact tested `head` is merged: a PR that moved since the test result is left
    open for the next watcher pass to add and test the new commits. The PR is marked ready
    when it is a draft. GitHub refusing merge commits names the setting to change instead
    of retrying the same merge forever.
    """
    checked: list[str] = []
    if on_gitlab(repo):
        return Merged(item=item_id, selector=selector, skipped=True,
                      checked=tuple(checked),
                      reason="contribution update PRs are GitHub-only in this version")
    if not find():
        return Merged(item=item_id, selector=selector, skipped=True,
                      reason=f"gh is not installed, so nothing merged {item_id}. {INSTALL}")
    if not selector:
        return Merged(item=item_id, selector=selector, skipped=True,
                      reason="the update PR names no PR and no branch")
    pr, err = read_update_pr(repo, selector, branch=branch, base=base, head=head)
    if pr is None:
        return Merged(item=item_id, selector=selector, skipped=True, reason=err)
    url = str(pr.get("url") or "")
    state = str(pr.get("state") or "").upper()
    if state == "MERGED":
        commit = _merge_commit(pr)
        return Merged(item=item_id, selector=selector, url=url, commit=commit, ok=bool(commit),
                      checked=("state=MERGED",),
                      reason="" if commit else "merged, but gh reported no merge commit")
    if state != "OPEN":
        return Merged(item=item_id, selector=selector, url=url, skipped=True,
                      checked=tuple(checked),
                      reason=f"PR is {state or 'in an unknown state'}, not open")
    checked.append("open")
    if pr.get("isDraft"):
        try:
            ready = _gh(repo, "pr", "ready", selector)
        except (OSError, subprocess.SubprocessError) as exc:
            return Merged(item=item_id, selector=selector, url=url,
                          checked=tuple(checked), reason=f"gh could not run: {exc}")
        if ready.returncode != 0:
            tail = (ready.stderr or ready.stdout or "").strip().splitlines()
            return Merged(item=item_id, selector=selector, url=url, skipped=True,
                          checked=tuple(checked),
                          reason=f"gh pr ready failed: {tail[-1][:200] if tail else ready.returncode}")
        checked.append("marked-ready")
        pr, err = read_update_pr(repo, selector, branch=branch, base=base, head=head)
        if pr is None:
            return Merged(item=item_id, selector=selector, url=url, skipped=True,
                          checked=tuple(checked), reason=err)
        if pr.get("state") != "OPEN":
            return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                          reason="update PR is no longer open")
    try:
        done = _gh(repo, "pr", "merge", selector, f"--{UPDATE_MERGE_METHOD}",
                   "--match-head-commit", head,
                   timeout=120.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"gh could not run: {exc}")
    if done.returncode != 0:
        again, _ = read_update_pr(repo, selector, branch=branch, base=base, head=head)
        if again is not None and str(again.get("state") or "").upper() == "MERGED":
            commit = _merge_commit(again)
            return Merged(item=item_id, selector=selector, url=url, commit=commit, ok=bool(commit),
                          checked=tuple(checked) + ("merged",),
                          reason="" if commit else "merged, but gh reported no merge commit")
        if merge_commits_forbidden(_gh_text(done)):
            return _merge_commits_forbidden(item_id, selector, url, checked)
        tail = (done.stderr or done.stdout or "").strip().splitlines()
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"gh pr merge failed: {tail[-1][:200] if tail else done.returncode}")
    after, err = read_update_pr(repo, selector, branch=branch, base=base, head=head)
    if after is not None and str(after.get("state") or "").upper() == "MERGED":
        commit = _merge_commit(after)
        return Merged(item=item_id, selector=selector, url=url, commit=commit, ok=bool(commit),
                      checked=tuple(checked) + ("merged",),
                      reason="" if commit else "merged, but gh reported no merge commit")
    return Merged(item=item_id, selector=selector, url=url, pending=True,
                  checked=tuple(checked) + ("merge-requested",),
                  reason="merge requested; waiting for GitHub to report it merged"
                         + (f" ({err})" if err else ""))


def subject(repo: Path, branch: str, base: str) -> str:
    """The last commit subject on `branch` beyond `base` — what the WORKER called its work.

    Preferred over anything this module can compose, because the worker knows what it did and
    the supervisor does not. Empty when it cannot be read, which the caller treats as "fall
    back", never as an empty title.
    """
    if not base:
        return ""
    done = subprocess.run(["git", "log", "-1", "--format=%s", f"{base}..{branch}"],
                          cwd=str(repo), capture_output=True, text=True)
    return (done.stdout or "").strip().splitlines()[0].strip() if done.returncode == 0 and done.stdout.strip() else ""


def title_subject(repo: Path, branch: str, base: str) -> str:
    """The subject to TITLE a PR with: the branch's FIRST non-merge commit beyond `base`.

    The newest commit is the smallest follow-up fix on a branch with a bounce or a merge
    of main, and the squash commit would land on main named after it (GRPH-1419). The
    oldest non-merge commit is the build. Empty when unreadable; the caller falls back.
    """
    if not base:
        return ""
    done = subprocess.run(["git", "log", "--reverse", "--no-merges", "--format=%s",
                           f"{base}..{branch}"], cwd=str(repo), capture_output=True, text=True)
    if done.returncode != 0:
        return ""
    for line in (done.stdout or "").splitlines():
        # GRPH-1022: a resumed salvage under the build is not the build. Titled after it,
        # the PR reads `WIP: salvaged by gbfleet`, the title GRPH-926 exists to keep off main.
        if line.strip() and not line.strip().startswith("WIP: salvaged by gbfleet"):
            return line.strip()
    return ""


def _names(subject: str, item: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(item)}(?![A-Za-z0-9_])", subject or "") is not None


def split_by_item(repo: Path, branch: str, base: str,
                  items: list[str]) -> tuple[list[tuple[str, list[str]]], str]:
    """The commits that belong to each item, oldest first: `[(item, [sha, ...])]` in
    the order the items first appear, or `([], why)` when they cannot be separated
    (GRPH-948, GRPH-1086).

    Read from the worker's own commit subjects. A commit naming one of `items` belongs
    to it. A commit naming none, or naming more than one, cannot be put on one item's
    PR — the reason names that commit. Commits for one item need not be contiguous:
    each item is cut from the base, not stacked on the previous item, so an earlier
    item's commit is not an ancestor of the next item's branch.
    """
    if not base:
        return [], "there is no base to split it against"
    done = subprocess.run(["git", "log", "--reverse", "--format=%H%x09%s", f"{base}..{branch}"],
                          cwd=str(repo), capture_output=True, text=True)
    if done.returncode != 0:
        return [], "its commits could not be read"
    blocks: list[list] = []  # [item, [sha, ...]]
    for line in (done.stdout or "").splitlines():
        sha, _, subj = line.partition("\t")
        named = [i for i in items if _names(subj, i)]
        if len(named) > 1:
            return [], f"commit {sha[:12]} names {', '.join(named)}"
        if not named:
            # Not the previous item's. Folding it in is how a commit that names nothing
            # rides into a PR and gets attested as that item (GRPH-1086).
            return [], f"commit {sha[:12]} names no item"
        item = named[0]
        owned = next((b for b in blocks if b[0] == item), None)
        if owned is None:
            blocks.append([item, [sha]])
        else:
            owned[1].append(sha)
    missing = [i for i in items if not any(b[0] == i for b in blocks)]
    if missing:
        return [], f"no commit names {', '.join(missing)}"
    return [(b[0], list(b[1])) for b in blocks], ""


def _patch_does_not_apply(proc: subprocess.CompletedProcess) -> bool:
    """Whether git refused because the patch does not apply (GRPH-1093).

    A conflict says CONFLICT, or that the commit could not be applied. A missing
    committer identity also leaves CHERRY_PICK_HEAD — the patch is applied and the
    commit is what fails — so that marker is not a conflict. Treating it as one
    reports every other failure as a dependency.
    """
    text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    return "CONFLICT" in text or "could not apply" in text


def _git_last_line(proc: subprocess.CompletedProcess) -> str:
    """The last non-empty line git printed, stderr before stdout."""
    for blob in (proc.stderr, proc.stdout):
        lines = [ln.strip() for ln in (blob or "").splitlines() if ln.strip()]
        if lines:
            return lines[-1][:160]
    return str(proc.returncode)


def replay_onto(repo: Path, base: str, commits: list[str], *,
                item: str = "") -> tuple[str, str]:
    """Replay `commits` onto `base`. `(sha, "")`, or `("", why)` (GRPH-1086, GRPH-1093).

    Done in a throwaway worktree so the caller's checkout stays where it is. A commit
    whose parent is the current tip fast-forwards, which keeps the original sha for a
    prefix of the branch. Anything else is cherry-picked, so the result contains those
    commits and not the other item's. A patch that needs the other item's tree does not
    apply; that is the refusal, and the branch is left uncut.

    Any other failure — no committer identity, a signing hook, a lock — is git's own
    last line, `could not cut <item>: …`. Reporting it as a dependency points at the
    history when the cause is the environment.
    """
    if not commits:
        return "", "there are no commits to cut"
    base_read = subprocess.run(
        ["git", "rev-parse", "--verify", f"{base}^{{commit}}"],
        cwd=str(repo), capture_output=True, text=True)
    if base_read.returncode != 0 or not (base_read.stdout or "").strip():
        return "", "there is no base to cut it from"
    base_sha = base_read.stdout.strip()
    parent = Path(tempfile.mkdtemp(prefix="gb-split-"))
    wt = parent / "wt"
    env = {**os.environ, "GIT_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0"}
    try:
        added = subprocess.run(
            ["git", "worktree", "add", "--detach", "-q", str(wt), base_sha],
            cwd=str(repo), capture_output=True, text=True, env=env)
        if added.returncode != 0:
            tail = (added.stderr or added.stdout or "").strip().splitlines()
            return "", (f"could not cut from {base_sha[:12]}: "
                        f"{tail[-1][:160] if tail else added.returncode}")
        for sha in commits:
            picked = subprocess.run(
                ["git", "-c", "commit.gpgsign=false", "cherry-pick", "--ff", "--allow-empty",
                 sha],
                cwd=str(wt), capture_output=True, text=True, env=env)
            if picked.returncode != 0:
                subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(wt),
                               capture_output=True, text=True, env=env)
                if _patch_does_not_apply(picked):
                    return "", f"commit {sha[:12]} depends on an earlier item's commit"
                who = item or sha[:12]
                return "", f"could not cut {who}: {_git_last_line(picked)}"
        tip = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True)
        if tip.returncode != 0 or not (tip.stdout or "").strip():
            return "", "the cut branch has no commit"
        return tip.stdout.strip(), ""
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)],
                       cwd=str(repo), capture_output=True, text=True)
        shutil.rmtree(parent, ignore_errors=True)


def describe(branch: str, items: list[str], commit_subject: str = "", *,
             attest: bool = False) -> tuple[str, str]:
    """Title and body for work a wave produced — for ONE item, or none (GRPH-948).

    THE WORKER'S OWN SUBJECT LEADS (GRPH-817). The first version always composed
    `<items> (from <branch>)`, which put a branch name in front of a reviewer where a
    sentence about the work should be — and read as inconsistent beside the PRs children
    opened for themselves with `gh`, which use the commit subject. Two openers, two styles,
    on the same wave.

    The item id stays, prefixed: it is the one thing the subject usually omits and the one a
    reviewer needs to find the evidence. Branch goes to the body, where it belongs.

    Still nothing invented. The supervisor did not do the work and cannot summarise it; a
    generated paragraph claiming to is the kind of confident filler a reviewer learns to skip,
    and then skips on the PR that needed reading.
    """
    if len(items) > 1:
        # GRPH-948. A title naming several items is a PR carrying several items — the reported
        # one was "SA-583, SA-581, SA-580: …", 19 files, merged before review. The caller
        # splits the branch first (`split_by_item`) or does not propose it.
        raise ValueError(f"a PR carries one item, not {len(items)}: {list(items)}")
    named = items[0] if items else ""
    if commit_subject and named and _names(commit_subject, named):
        # Already named by the worker; prefixing it again read `SA-580: SA-580: …`.
        title = commit_subject
    elif commit_subject and named:
        title = f"{named}: {commit_subject}"
    elif commit_subject:
        title = commit_subject
    else:
        title = f"{named or branch} (from {branch})"
    body = (
        f"Opened by `gbfleet` after reaping `{branch}`.\n\n"
        + ("Items: " + ", ".join(items) + "\n\n" if items else "")
        + "A **draft**: the work is committed and pushed, and whether it is ready for review "
          "is a judgement the supervisor did not make. The ledger holds the evidence — read "
          "the item before this description, which is generated and knows nothing.\n"
    )
    # Only when the caller asks. A single-item branch keeps the body it had: CI still
    # finds the id in the prose. A split PR must say `Attests:` so a body that mentions
    # the branch, or the other item, cannot attest both (GRPH-1086). `attest` stays off
    # the single-item path.
    if attest and named:
        body += f"Attests: {named}\n"
    return title, body


# ---- finishing the merge after sign-off (GRPH-846) --------------------------------------------
#
# `done` is a ledger state, not a git state. After `sign_off` the PR sits as a draft until a
# person merges it, and every item `until` HOLDS on that PR (GRPH-798) is idle fleet time
# spent waiting for a click — the one step in the loop with no model and no timer behind it.
#
# OPT-IN, and every precondition is stated rather than assumed, because this is the one act
# in the package that changes the trunk. Branch protection stays the backstop; nothing here
# bypasses it, and a merge the forge refuses is `skipped`, never `ok`.

#: The adapter `sign_off` writes its attestation under (`backend/app/services/fleet.py`).
SIGN_OFF_ADAPTER = "fleet.sign_off"
#: The predicate CI attests (`scripts/attest_ci.py`). Named exactly: an adapter claiming
#: more than it checked is how a gate quietly starts accepting less than it appears to.
CI_PREDICATE = "suite_green"
#: The predicate CI attests after running the named security tools at a PR head (GRPH-P57
#: D2). Required only on a merge into the release ref, and only against the ACTUAL head.
SCANS_PREDICATE = "scans_clean"
#: What `gh pr view --json` is asked for. `mergeCommit` is null until the PR is merged.
#: `title` and `body` tell a branch lookup apart from this item's PR: `gh pr view
#: <branch>` returns whichever PR has that head, and on a shared branch that is
#: another item's merge (GRPH-1023). The head name is the lookup, not proof.
_PR_FIELDS = ("number,url,title,body,state,isDraft,mergeable,mergeStateStatus,"
              "headRefOid,headRefName,baseRefName,isCrossRepository,mergeCommit,"
              "statusCheckRollup")

#: `gh` output that says GitHub failed, not that it refused (GRPH-1920). A `gh pr ready`
#: that fails with one of these is retried next tick; anything else — `HTTP 403`,
#: "Resource not accessible by integration", a validation refusal — stays terminal.
_FORGE_TRANSIENT = re.compile(
    r"something went wrong while executing your query"
    r"|\bHTTP 5\d\d\b"
    r"|\b5\d\d (?:Internal Server Error|Bad Gateway|Service Unavailable|Gateway Time-?out)\b"
    r"|\btimed out\b|\btimeout\b|i/o timeout"
    r"|connection reset|ECONNRESET|unexpected EOF",
    re.IGNORECASE,
)


def forge_transient(text: str) -> bool:
    """True when `gh`'s output names a GitHub-side failure worth retrying, not a refusal."""
    return bool(text) and _FORGE_TRANSIENT.search(text) is not None


#: `gh` output that says this machine holds no usable GitHub credential (GRPH-2588): not
#: logged in, no `GH_TOKEN`, or a token GitHub rejects. A fact about the HOST, never about
#: the PR — reading it as "no PR for …" is how a drain reopened four signed-off items whose
#: open PRs were recorded on them, and rebuilt finished work.
_GH_UNAUTHENTICATED = re.compile(
    r"gh auth login"
    r"|populate the GH_TOKEN"
    r"|not logged in(?:to)? (?:to )?any (?:GitHub )?hosts?"
    r"|\bBad credentials\b"
    r"|\bHTTP 401\b"
    r"|authentication required",
    re.IGNORECASE,
)

#: How every reason for an unauthenticated `gh` starts, so a caller can tell it from "no PR".
GH_UNAUTHENTICATED = "gh is not authenticated"

#: Why a host that measured no `gh` left the pull request unopened (GRPH-2599).
#: The build outcome carries this sentence, and a host of the same record that
#: declares `gh` opens the PR when it sees it. The marker is the first clause.
NO_GH_HANDOFF = (
    "this host has no gh; a host of this record that declares gh opens the PR"
)


def opens_prs(capabilities: list[str] | None) -> bool:
    """Whether this host opens a pull request (GRPH-2599).

    None is not a routed drain host: nobody measured a list, and opening stays
    as it was. An explicit list opens only when it names ``gh``.
    Stay singular: ``test_only_the_named_doors_make_requests`` matches the
    library name as a whole word, including in prose.
    """
    if capabilities is None:
        return True
    return "gh" in capabilities

#: What a person does about it, said once in the drain notice.
GH_AUTH_FIX = "run `gh auth login` or set GH_TOKEN for the account that runs the drain"


def gh_unauthenticated(text: str) -> bool:
    """True when `gh`'s output says it holds no usable credential (GRPH-2588)."""
    return bool(text) and _GH_UNAUTHENTICATED.search(text) is not None


def _unauthenticated_reason(what: str, done: subprocess.CompletedProcess) -> str:
    line = next((ln.strip() for ln in _gh_text(done).splitlines()
                 if _GH_UNAUTHENTICATED.search(ln)), "")
    return f"{GH_UNAUTHENTICATED}, so {what} could not be asked: {line[:200]}"


@dataclass(frozen=True)
class Merged:
    """What became of the attempt to finish one item's merge.

    Four outcomes, and they are not two. `ok` is a merge commit on the trunk. `pending` is
    auto-merge armed on a PR the forge will merge when its own requirements are met — real
    progress, not a merge. `skipped` is a merge this process cannot perform (no `gh`, branch
    protection, a fork, no PR at all), the same distinction `Proposed` makes and for the
    same reason. The rest is a PRECONDITION MISS: the item was left alone, and `reason`
    names which check failed — a head that moved after review is the case this exists to
    catch, and it must read differently from "could not merge".
    """

    item: str
    selector: str = ""
    url: str = ""
    commit: str = ""
    ok: bool = False
    pending: bool = False
    skipped: bool = False
    reason: str = ""
    #: The preconditions that HELD, in the order they were asked. Reported beside the miss
    #: so "head moved" cannot be mistaken for "nothing was checked".
    checked: tuple[str, ...] = ()
    #: Which release ref this attempt used, as a phrase for the MERGE line (GRPH-P57 D1):
    #: "release ref main (project setting)" or "release ref unset, scans_clean not
    #: required". Every line names it, so drift between boxes shows in the log.
    release: str = ""
    #: Other open PRs of the item closed as "Superseded by #n" after this merge (GRPH-1219).
    closed: tuple[str, ...] = ()
    #: Files a rebase onto the base could not reconcile (GRPH-1389). Non-empty means the item
    #: is to be bounced, naming these, rather than left as a PR that can never run CI.
    conflicts: tuple[str, ...] = ()
    #: The PR head is a different commit from the sign-off, and the item's own files changed.
    #: The Merger bounces it. Leaving it `done` is how an unreviewed head gets merged.
    rereview: bool = False
    #: GRPH-2511: the PR is MERGED, at a head the sign-off does not cover. Final, and the
    #: Merger writes it on the item once (`uncovered_merge`) so no later pass asks again.
    uncovered: bool = False
    #: GRPH-3727: undeclared files the project's `build.generated_files` rule let through
    #: this merge (the hold applies the same rule). Named in the merge receipt too.
    generated: tuple[str, ...] = ()

    @property
    def final(self) -> bool:
        """True when re-asking cannot change the answer this wave: merged, or unperformable."""
        return self.ok or self.skipped


def reviewed_commit(item: dict) -> str:
    """The commit the LAST `fleet.sign_off` attestation vouches for, or "".

    The latest, because evidence appends: an item bounced and re-signed carries both, and
    the merge must compare against the review that stands. A branch name is never the
    answer here — a head that moved after review has the same branch name and a different
    commit, which is exactly the case the check exists to catch.
    """
    found = ""
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "attestation":
            continue
        if str(e.get("adapter") or "") != SIGN_OFF_ADAPTER:
            continue
        commit = str(e.get("commit") or "").strip()
        if commit:
            found = commit
    return found


#: The words in the supervisor's note that it left a CI-green head behind the trunk
#: (GRPH-3582). Written by `supervisor._keep_green_head`, read by `kept_green`.
KEPT_GREEN = "kept at its green head"


def kept_green(item: dict) -> bool:
    """Whether this item's branch was left behind the trunk to keep its `suite_green`."""
    return any(
        isinstance(e, dict) and e.get("kind") == "note"
        and str(e.get("detail") or "").startswith("gbfleet: ")
        and KEPT_GREEN in str(e.get("detail") or "")
        for e in item.get("evidence") or [])


def green_commits(item: dict) -> set[str]:
    """Every commit some attestation reports `suite_green` PASSED on.

    A failing predicate on the same receipt does not count — the same rule
    `valid_attestations` applies on the server, restated here because this reader has no
    server to ask and must not be laxer than the gate it stands beside.
    """
    out: set[str] = set()
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "attestation":
            continue
        commit = str(e.get("commit") or "").strip()
        preds = e.get("predicates") or []
        if not commit or not isinstance(preds, list):
            continue
        rows = [p for p in preds if isinstance(p, dict)]
        if not rows or any(not p.get("passed") for p in rows):
            continue
        if any(str(p.get("name") or "") == CI_PREDICATE for p in rows):
            out.add(commit)
    return out


def red_commits(item: dict) -> set[str]:
    """Every commit some attestation reports `suite_green` FAILED on (GRPH-1415).

    The counterpart of `green_commits`: a red CI run at the vouched commit blocks the merge in
    every `build.test_scope` mode, so local receipts can stand in for a MISSING attestation but
    never overrule a present failure. A commit that ALSO has a passing `suite_green` (a rerun
    at the same commit that went green) is not red: one green run was always enough."""
    out: set[str] = set()
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "attestation":
            continue
        commit = str(e.get("commit") or "").strip()
        preds = e.get("predicates") or []
        if not commit or not isinstance(preds, list):
            continue
        if any(isinstance(p, dict) and str(p.get("name") or "") == CI_PREDICATE
               and not p.get("passed") for p in preds):
            out.add(commit)
    return out - green_commits(item)


#: The engines a full local run must have covered for `agent_full` to stand in for CI.
LOCAL_ENGINES = ("postgres", "sqlite")


def _full_passing(e: object) -> bool:
    return (isinstance(e, dict) and e.get("kind") == "test"
            and str(e.get("scope") or "").lower() == "full"
            and int(e.get("failed") or 0) == 0 and int(e.get("passed") or 0) > 0)


def any_full_local_receipt(item: dict) -> bool:
    """True when the item carries at least one passing `scope=full` `test` receipt, on any
    engine — the cheap check before reading which engines the project needs (GRPH-1429)."""
    return any(_full_passing(e) for e in item.get("evidence") or [])


def full_local_receipts(item: dict, engines: tuple[str, ...] | list[str] | None = None) -> bool:
    """True when the item carries a passing `test` receipt with `scope=full` on EACH of
    `engines` (GRPH-1415; default Postgres and SQLite, else the project's `engines`, GRPH-1429).
    A partial run, a failing run, or a missing engine is not it."""
    need = tuple(e.lower() for e in engines) if engines else LOCAL_ENGINES
    seen: set[str] = set()
    for e in item.get("evidence") or []:
        if not _full_passing(e):
            continue
        engine = str(e.get("engine") or "").lower()
        for name in need:
            if name in engine:
                seen.add(name)
    return all(n in seen for n in need)


@dataclass(frozen=True)
class ScanVerdict:
    """One `scans_clean` predicate as the ledger recorded it: the commit its attestation
    names, whether it passed, and the predicate's detail (kind, tool, prefix on a failure)."""

    commit: str
    passed: bool
    detail: str = ""


def scans_clean_verdicts(item: dict) -> list[ScanVerdict]:
    """Every `scans_clean` predicate on the item, in the order the ledger returns evidence.

    That order is the server's insertion order — evidence is an append-only list
    (`items.append_evidence`) — and it is the only order this trusts: the latest verdict
    for a head wins, so a rerun's pass unblocks a merge and a later failure blocks it. A
    runner timestamp is never consulted. Deliberately NOT `green_commits`' shape: a union of
    passes would read pass-then-fail on one head as passed (GRPH-P57 D6).

    Only the `scans_clean` predicate is read, not the receipt's other predicates: whether
    the scan passed is that predicate's answer alone.
    """
    out: list[ScanVerdict] = []
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "attestation":
            continue
        commit = str(e.get("commit") or "").strip()
        preds = e.get("predicates") or []
        if not commit or not isinstance(preds, list):
            continue
        for p in preds:
            if isinstance(p, dict) and str(p.get("name") or "") == SCANS_PREDICATE:
                out.append(ScanVerdict(commit=commit, passed=p.get("passed") is True,
                                       detail=str(p.get("detail") or "").strip()))
    return out


def release_ref(roster: dict | None) -> str:
    """The project's release ref from a `fleet_status` payload, or "" when it is unset.

    Only `source == "project"` names a ref (GRPH-1109). `unmeasured`, `unknown`, and a
    server that predates the field are all "unset": nothing here infers `main`, the remote's
    default, or `gitops.base_branch` — an unset ref means the rule does not exist.
    """
    got = (roster or {}).get("release_ref") if isinstance(roster, dict) else None
    if not isinstance(got, dict) or got.get("source") != "project":
        return ""
    return str(got.get("ref") or "").strip()


MERGE_METHODS = ("squash", "merge", "rebase")
#: What a contribution update PR always merges with (GRPH-3564): a real merge commit, never
#: squash or rebase, whatever `gitops.merge_method` says.
UPDATE_MERGE_METHOD = "merge"

#: GRPH-3529. The `checked` entries of a merge held for the PRD's "Watcher may merge" box.
WATCHER_MERGE_OFF = "watcher-merge-off"
WATCHER_MERGE_UNREAD = "watcher-merge-unread"
MergeHold = Callable[[], tuple[str, str] | None]


def merge_method(ctx: dict | None, *, update: bool = False) -> str:
    """The `gitops.merge_method` from a `get_context` payload (GRPH-1428) — read where the
    base branch is read, so a linked box gets the cloud's rule, not a stale local row.

    Anything unreadable — a server that predates the field, an unknown word — is `squash`,
    which is what the supervisor always did. It never picks a flag the project did not name.

    `update` is a contribution update PR (GRPH-3564): it is always merged with a merge
    commit, so the target's commits stay in the history. The project's merge method is
    ignored — a squash drops that fact and the same conflicts return at the next update."""
    if update:
        return UPDATE_MERGE_METHOD
    gitops = ctx.get("gitops") if isinstance(ctx, dict) else None
    got = gitops.get("merge_method") if isinstance(gitops, dict) else None
    method = str(got.get("value") or "").strip() if isinstance(got, dict) else ""
    return method if method in MERGE_METHODS else "squash"


def release_phrase(ref: str) -> str:
    """How every MERGE line names the release ref it used (GRPH-P57 D1)."""
    if not ref:
        return f"release ref unset, {SCANS_PREDICATE} not required"
    return f"release ref {ref} (project setting)"


def _scans_refusal(head: str, ref: str, scans) -> str:
    """Why `head` may not merge into the release ref, or "" when it may.

    Keyed strictly by commit, and the LATEST verdict for the head wins. An attestation on
    an older commit neither passes nor blocks this head; the latest older pass is named
    only so the reader knows CI has run, just not here.
    """
    mine = [v for v in scans or () if same_commit(head, v.commit)]
    if mine:
        last = mine[-1]
        if last.passed:
            return ""
        return (f"{SCANS_PREDICATE} failed on {head[:12]} (release ref {ref}): "
                f"{last.detail or 'the predicate recorded no detail'}")
    older = [v for v in scans or () if v.passed]
    tail = f"; latest pass names {older[-1].commit[:12]}" if older else ""
    return f"CI has not attested {SCANS_PREDICATE} on {head[:12] or '?'} (release ref {ref}){tail}"


def _receipt_branch(detail: str) -> str:
    """The branch a `pr_opened` receipt names, or "". The server writes the detail as
    "draft PR opened by gbfleet for <branch>" (services/fleet.py `_observation_receipt`)."""
    head, sep, tail = (detail or "").rpartition(" for ")
    if not sep or "PR opened" not in head:
        return ""
    return tail.strip().strip("`")


def _pr_field_url(pr) -> str:
    """A pull-request URL stored on `item.pr`, or "".

    The column is JSON. Fleet tests and some writers store a URL string; the server and
    the UI also store a `{url}` dict (`recorded_pr_url`). A dict that is ignored is how a
    recorded PR disappears and the merge step reads a different receipt as if the field
    were empty.
    """
    if isinstance(pr, str) and pr.strip():
        return pr.strip()
    if isinstance(pr, dict):
        url = str(pr.get("url") or "").strip()
        if "/pull/" in url or "/merge_requests/" in url:
            return url
    return ""


def _is_pr_url(url: str) -> bool:
    """A pull request URL (GitHub) or a merge request URL (GitLab, GRPH-2862)."""
    return "/pull/" in url or "/-/merge_requests/" in url


def pr_selector(item: dict) -> str:
    """What to hand `gh pr view`: the item's PR if it names one, else the PR receipt the
    supervisor wrote when it proposed the item's branch, else the LATEST PR receipt, else
    the branch itself.

    A signed-off item's `branch` is routinely empty, which is why the receipt is consulted
    before it — the URL `propose_branch` recorded is the one thing that reliably survives.

    Evidence only appends. An item reworked on a new branch gets a second receipt for its
    new PR while the first still names the old one, and taking the first match checked the
    stale PR forever (GRPH-1218). So the receipt for `branch` wins, and without one the
    newest receipt does.

    One branch can also carry several receipts: a bounce reuses the branch and a fresh PR
    replaces the closed one. The LAST receipt for `branch` is the live PR; the first named
    a closed PR and held every dependent forever (GRPH-1687).

    The field winning here is not the merge. A conflict rework leaves `pr` on the older,
    conflicted PR while a newer draft carries the signed-off commit (GRPH-2593). `merge`
    looks at every open PR of the item and merges the one at that commit.
    """
    recorded = _pr_field_url(item.get("pr"))
    if recorded:
        return recorded
    branch = str(item.get("branch") or "").strip()
    latest = ""
    for_branch = ""
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "url":
            continue
        url = str(e.get("url") or "").strip()
        if not _is_pr_url(url):
            continue
        latest = url
        if branch and _receipt_branch(str(e.get("detail") or "")) == branch:
            for_branch = url
    return for_branch or latest or branch


def pr_receipts(item: dict) -> list[str]:
    """Every PR the item names — its `pr` field, then each `/pull/` receipt — once each, in
    ledger order. What `merge` checks when the PR `pr_selector` chose is not at the reviewed
    commit, and what it closes as superseded once one of them lands (GRPH-1219)."""
    urls: list[str] = []
    recorded = _pr_field_url(item.get("pr"))
    if recorded:
        urls.append(recorded)
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "url":
            continue
        url = str(e.get("url") or "").strip()
        if _is_pr_url(url) and url not in urls:
            urls.append(url)
    return urls


#: The `detail` prefix of the receipt `supervisor.Merger._record` writes when a squash lands.
#: Spelled a second time here because fleet is a separate distribution and cannot import the
#: server's `MERGE_RECEIPT_PREFIX`. Both copies are pinned by a test that writes the literal
#: rather than the constant — backend/tests/test_merge_receipt.py on the server's side,
#: fleet/tests/test_merged_head_is_not_reproposed.py on this one — so a drift reddens one.
MERGE_RECEIPT_PREFIX = "merged by gbfleet"


#: GRPH-2511: the `note` the Merger writes when a PR was MERGED at a head the sign-off does
#: not cover. A note and not a `url` receipt: nothing here claims the merge is reviewed, so
#: `merge_receipt` (and the dependency check reading it) never counts it as one.
UNCOVERED_MERGE_PREFIX = "merge skipped by gbfleet:"


def uncovered_merge(item: dict) -> str:
    """The reason the last recorded uncovered-merge skip names, or "" (GRPH-2511).

    Present means a PR of this item was found MERGED at an unreviewed head and that was
    written down: re-asking GitHub cannot change it, so the Merger reads it from the row
    instead. It is never a merge receipt.
    """
    found = ""
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "note":
            continue
        detail = str(e.get("detail") or "")
        if detail.startswith(UNCOVERED_MERGE_PREFIX):
            found = detail[len(UNCOVERED_MERGE_PREFIX):].strip()
    return found


def merge_receipt(item: dict) -> str:
    """What this item's recorded merge names — its PR URL, else the merge commit — or ""
    (GRPH-1709).

    The Merger writes a `url` row carrying the MERGE COMMIT, and its presence means the merge
    landed AND was written down. Reading it is what stops the loop going back to GitHub about
    an item that is finished: the calls it would make share one rate limit with every other
    drain on the account, and a `gh` that fails under that limit reads as "no PR", which is
    how a merged item got a second one. Evidence only appends, so the last such row is the
    merge; an item with none answers "", which is "not recorded", never "not merged".
    """
    found = ""
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "url":
            continue
        commit = str(e.get("commit") or "").strip()
        if not commit:
            continue
        if not str(e.get("detail") or "").startswith(MERGE_RECEIPT_PREFIX):
            continue
        found = str(e.get("url") or "").strip() or commit
    return found


def _pr_ref(pr: dict | None, fallback: str) -> str:
    """`#9` when the forge gave a number or the URL ends in one, else `fallback`."""
    url = str((pr or {}).get("url") or fallback or "")
    lab = re.search(r"/-/merge_requests/(\d+)", url)
    if lab:
        return f"!{lab.group(1)}"  # GitLab's own spelling of a merge request (GRPH-2862)
    number = (pr or {}).get("number")
    if isinstance(number, int):
        return f"#{number}"
    m = re.search(r"/pull/(\d+)", url)
    return f"#{m.group(1)}" if m else (fallback or "?")


def _url_for_ref(repo: Path, selector: str) -> str:
    """Any-state PR URL for a branch ref, or "".

    `gh pr view <branch>` only finds OPEN PRs. After a GitHub merge the PR is MERGED and that
    lookup used to read as "no PR", so merged-dependency detection fell through to matching
    a commit subject `{TAG}-{N}:` — which a default "Merge pull request #…" never is
    (GRPH-1032). URLs and numbers are already selectors; do not re-list those.
    """
    s = (selector or "").strip()
    if not s or s.startswith("http") or "/pull/" in s or s.lstrip("#").isdigit():
        return ""
    return str(existing_any(repo, s).get("url") or "")


def view(repo: Path, selector: str, *, fields: str = _PR_FIELDS) -> tuple[dict | None, str]:
    """`(pr, error)`. `pr` is None when there is no PR for `selector` or `gh` could not say.

    Two Nones with different `error`s, on purpose: "no PR found for that branch" is a fact about
    the branch and ends the attempt as `skipped`; a `gh` that could not run is a fact about
    this machine and reads the same way, but the reason must say which.

    A branch whose PR is MERGED or CLOSED still resolves: `pr view` is OPEN-only, so a miss
    is retried against `pr list --state all` (GRPH-1032).

    A GitLab repository's merge request comes back under the same field names
    (`gitlab_remote.as_pr`), read with the holder's token; `gh` is not asked (GRPH-2862).
    """
    if on_gitlab(repo):
        from . import gitlab_remote
        return gitlab_remote.view(repo, selector)
    try:
        done = _pr_view(repo, selector, fields)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"gh could not run: {exc}"
    if done.returncode != 0:
        text = _gh_text(done)
        if gh_unauthenticated(text):
            # GRPH-2588: gh could not be asked. That is not "no PR", and every fallback
            # lookup below needs the same credential, so none is tried.
            return None, _unauthenticated_reason(f"the PR for {selector}", done)
        if github_rate_limited(text) or rest_rate_limited(text):
            # GRPH-2636. A spent limit is not "no PR". The listings below share it,
            # and reading the miss as "no PR" is what blocked a signed-off item.
            return None, rate_limit_reason("pr view", text)
        other = _url_for_ref(repo, selector)
        if other:
            return view(repo, other, fields=fields)
        tail = (done.stderr or done.stdout or "").strip().splitlines()
        return None, f"no PR for {selector}: {tail[-1][:200] if tail else done.returncode}"
    try:
        payload = json.loads(done.stdout or "{}")
    except ValueError:
        return None, "the PR read returned something that was not JSON"
    return (payload if isinstance(payload, dict) else None), ""


def _merge_commit(pr: dict) -> str:
    got = pr.get("mergeCommit")
    return str(got.get("oid") or "") if isinstance(got, dict) else ""


#: The shortest commit id `same_commit` will treat as naming one commit. Git's own default
#: abbreviation is 7; anything shorter is a prefix that could name several commits, and a
#: check that exists to refuse the wrong commit must not accept a fragment that matches many.
COMMIT_MIN = 7


def same_commit(a: str, b: str) -> bool:
    """Whether two commit ids name the same commit, when one may be abbreviated.

    The first version compared with `!=`. A reviewer's sign-off carries whatever the reviewer
    wrote — `git rev-parse --short` gives 7 to 12 characters — while the forge reports the
    full 40, so on 2026-09-23 a signed-off, CI-green, mergeable PR was refused with
    "PR head d565a6835398 is not the reviewed commit d565a683": the same commit, twice. The
    comparison is prefix-based in either direction, on hex only, never below `COMMIT_MIN`,
    and never on an empty side — an empty reviewed commit is "nothing to compare", handled
    before this is asked, and must not become a match for everything.
    """
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if len(a) < COMMIT_MIN or len(b) < COMMIT_MIN:
        return False
    if not all(c in "0123456789abcdef" for c in a + b):
        return False
    return a.startswith(b) or b.startswith(a)


_VERSIONS = "backend/alembic/versions"
_REV = re.compile(r"""^revision(?:\s*:\s*[^=]+)?\s*=\s*['"]([^'"]+)['"]""", re.M)
_DOWN = re.compile(r"""^down_revision(?:\s*:\s*[^=]+)?\s*=\s*(.+)$""", re.M)


def heads_of(files: dict[str, str]) -> list[str]:
    """Alembic heads of {path: source}: revisions no other revision names as its parent."""
    revs: set[str] = set()
    parents: set[str] = set()
    for src in files.values():
        m = _REV.search(src)
        if not m:
            continue
        revs.add(m.group(1))
        d = _DOWN.search(src)
        if d:
            parents.update(re.findall(r"""['"]([^'"]+)['"]""", d.group(1)))
    return sorted(revs - parents)


def merged_alembic_heads(repo: Path, base: str, head: str) -> list[str] | None:
    """Alembic heads of the tree merging `head` into `base` would produce; None when git
    could not say (then the check is reported as unchecked, never as passed)."""
    def git(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *a], cwd=str(repo), capture_output=True, text=True)

    if not Path(repo).is_dir():
        return None
    try:
        tree = git("merge-tree", "--write-tree", base, head)
        if tree.returncode != 0 or not tree.stdout.strip():
            return None
        tree_id = tree.stdout.strip().splitlines()[0]
        names = git("ls-tree", "-r", "--name-only", tree_id, "--", _VERSIONS + "/")
        if names.returncode != 0:
            return None
        files: dict[str, str] = {}
        for name in names.stdout.split():
            if not name.endswith(".py"):
                continue
            blob = git("show", f"{tree_id}:{name}")
            if blob.returncode == 0:
                files[name] = blob.stdout
        return heads_of(files) if files else []
    except (OSError, subprocess.SubprocessError):
        return None


#: What `merge` records in `checked` when the PR head is the signed-off commit replayed
#: onto a newer trunk with no conflict and nothing added (GRPH-2843).
CLEAN_REBASE = "clean-rebase"


def rebase_conflicts(repo: Path, base: str, head: str) -> list[str]:
    """Files a merge of `head` onto `base` would conflict on (empty when none or unknown)."""
    if not Path(repo).is_dir():
        return []
    try:
        out = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", base, head],
                             cwd=str(repo), capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode == 0:
        return []
    lines = out.stdout.splitlines()[1:]
    names = []
    for ln in lines:
        if not ln.strip():
            break
        names.append(ln.strip())
    return names


def replays_clean(repo: Path, reviewed: str, head: str, base: str, *,
                  branch: str = "") -> bool:
    """True when `head` is exactly what git makes of `reviewed` on the trunk it sits on.

    GRPH-2843 (P143 "Re-review of conflicted hunks", item 4): a clean rebase of a signed-off
    item needs a new `suite_green` on its head and no new review. Clean is asked of git, not
    read off a note: `reviewed` is merged onto the `base` commit `head` sits on, and the
    tree that gives must be `head`'s tree, byte for byte. A conflict, an edit made after
    the rebase, or a resolution a child wrote all give a different tree, and those are a
    review. Any command that cannot answer is False: unread is not clean.

    `branch` is the PR's head branch. A rebase the forge made (`gh pr update-branch`) is on
    the remote only, so a `head` this clone has not got is fetched once before the answer.
    """
    if not (reviewed or "").strip() or not (head or "").strip() or not Path(repo).is_dir():
        return False

    def git(*args: str, timeout: float = 60.0) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                                  text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None

    def out(*args: str) -> str:
        got = git(*args)
        return (got.stdout or "").strip() if got is not None and got.returncode == 0 else ""

    if branch and not _commit_here(repo, head):
        git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            timeout=120.0)
    if not _commit_here(repo, reviewed) or not _commit_here(repo, head):
        return False
    onto = out("merge-base", head, base)
    want = out("rev-parse", "--verify", "-q", f"{head}^{{tree}}")
    if not onto or not want:
        return False
    replay = git("merge-tree", "--write-tree", "--no-messages", onto, reviewed)
    if replay is None or replay.returncode != 0:
        return False
    made = (replay.stdout or "").strip().splitlines()
    return bool(made) and made[0].strip() == want


def _untested_overlap(repo: Path, base_ref: str, branch: str,
                      head: str) -> tuple[list[str], str]:
    """(files `head` and the base commits it lacks both change, why it could not be asked).

    GRPH-3582. The same test that would have merged the trunk in before the proposal
    (`supervisor._classify_behind`), asked against the base as it is now. A question git
    cannot answer is a reason, never "no overlap".
    """
    from .worktree import changed_paths

    base = f"origin/{base_ref}" if base_ref else "origin/HEAD"
    unread = f"cannot tell whether {head[:12] or 'the head'} has been tested against {base}"

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True,
                              timeout=120)

    try:
        if not head or not Path(repo).is_dir():
            return [], unread
        wanted = [f"+refs/heads/{n}:refs/remotes/origin/{n}" for n in (base_ref,) if n]
        if git("fetch", "-q", "origin", *wanted).returncode != 0:
            return [], f"{unread}: fetch failed"
        if branch and not _commit_here(repo, head):
            git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        if _contains(repo, head, base):
            return [], ""
        fork = git("merge-base", head, base)
        if fork.returncode != 0:
            return [], unread
        missed = changed_paths(repo, fork.stdout.strip(), base)
        own = changed_paths(repo, fork.stdout.strip(), head)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"{unread}: {exc}"
    if missed is None or own is None:
        return [], unread
    return sorted(set(missed) & set(own)), ""


def _update_branch(repo: Path, item_id: str, selector: str, url: str, base_ref: str, head: str,
                   checked: list[str], method: str = "squash") -> Merged:
    """A PR behind its base is rebased and left for CI to run at the new head (GRPH-1389).

    Merging waits for green at the NEW head: the next tick finds a head that moved with the
    item's own files unchanged, and CI has not attested it yet. A rebase the forge cannot do
    is a conflict, and the item is bounced naming the files instead of left as a PR that can
    never run CI."""
    base = f"origin/{base_ref}" if base_ref else "origin/HEAD"
    lab = on_gitlab(repo)
    try:
        if Path(repo).is_dir():
            # GRPH-3331: an explicit destination refspec, not the bare branch name. In a
            # single-branch clone a bare-name fetch lands in FETCH_HEAD only, so the
            # `origin/<base_ref>` the conflict prediction reads below would stay stale or
            # absent for a non-default base (a backport PR's `stable`).
            subprocess.run(
                ["git", "fetch", "origin",
                 f"+refs/heads/{base_ref}:refs/remotes/origin/{base_ref}"] if base_ref
                else ["git", "fetch"],
                cwd=str(repo), capture_output=True, text=True, timeout=120)
        # `--rebase` under squash/rebase (today's behaviour); a merge update under merge.
        # GitLab has one call, a rebase (GRPH-2862).
        if lab:
            from . import gitlab_remote
            done = gitlab_remote.update_branch(repo, selector)
        else:
            update = (["pr", "update-branch", selector]
                      + ([] if method == "merge" else ["--rebase"]))
            done = _gh(repo, *update, timeout=120.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"gh could not run: {exc}")
    if done.returncode != 0:
        files = rebase_conflicts(repo, base, head)
        tail = (done.stderr or done.stdout or "").strip().splitlines()
        # GitLab's rebase is queued, so a refusal of the call is never a file conflict —
        # its `409 Conflict` is "a rebase is already running". Only git's own answer is.
        if files or (not lab and any("conflict" in t.lower() for t in tail)):
            return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                          conflicts=tuple(files) or ("(files not reported)",),
                          reason="rebase onto the base conflicts in "
                                 + (", ".join(files) or "files the forge did not name"))
        said = tail[-1][:200] if tail else done.returncode
        return Merged(item=item_id, selector=selector, url=url, skipped=True,
                      checked=tuple(checked),
                      reason=(f"GitLab did not rebase the merge request: {said}" if lab
                              else f"gh pr update-branch failed: {said}"))
    return Merged(item=item_id, selector=selector, url=url, pending=True,
                  checked=tuple(checked) + ("rebased",),
                  reason="PR was behind its base and has been rebased; waiting for CI "
                         "to attest the new head before merging")


def _pushed_head(repo: Path, branch: str) -> str:
    """Remote tip of `branch` after a renumber push, or "" when git cannot say.

    The push updates the remote ref. The local branch can still name the commit the
    rewrite was made on, and a rebase-conflict listing has to read the commit CI will
    see, which is the one that was pushed.
    """
    if not branch or not Path(repo).is_dir():
        return ""
    try:
        done = subprocess.run(
            ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
            cwd=str(repo), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    parts = (done.stdout or "").split()
    return parts[0] if parts else ""


def _contains(repo: Path, head: str, base: str) -> bool:
    """True only when git says `base` is an ancestor of `head`."""
    try:
        done = subprocess.run(["git", "merge-base", "--is-ancestor", base, head],
                              cwd=str(repo), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _renumber_before_merge(repo: Path, item_id: str, selector: str, url: str, pr: dict,
                           head: str, checked: list[str], branch: str) -> Merged | None:
    """Rewrite a stale migration chain onto the base head, or None to keep going (GRPH-2608).

    None means there was nothing to rewrite, or git could not say — the single-head
    check still runs. A named refusal bounces, the way a rebase conflict does. A push
    is the same wait as a rebase: CI on the old head is not reused. A push that did
    not land is held and retried, not bounced.
    """
    from . import migration_renumber

    base_name = str(pr.get("baseRefName") or "").strip()
    base_rev = f"origin/{base_name}" if base_name else "origin/HEAD"
    name = str(pr.get("headRefName") or branch or "").strip()
    attempt = migration_renumber.renumber_for_merge(Path(repo), base_rev, head, name)
    if attempt.action == "none":
        return None
    if attempt.action == "refused":
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      conflicts=(attempt.migration or "(migration)",), reason=attempt.reason)
    if attempt.action == "pushed":
        return Merged(item=item_id, selector=selector, url=url, pending=True,
                      checked=tuple(checked) + ("migration-renumbered",),
                      reason="migration renumbered onto the base head; waiting for CI "
                             "to attest the new head before merging")
    return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                  reason=attempt.reason)


def merge(repo: Path, item_id: str, selector: str, *, reviewed: str,
          green: set[str], paths: list[str] | tuple[str, ...] | None = None,
          release: str = "", method: str = "squash",
          scans: list[ScanVerdict] | tuple[ScanVerdict, ...] = (),
          siblings: list[str] | tuple[str, ...] = (),
          covering=(), local_full: bool = False,
          red: set[str] | frozenset[str] = frozenset(),
          branch: str = "",
          hold: MergeHold | None = None,
          keep_current: bool = False,
          update: bool = False,
          client=None) -> Merged:
    """Finish one item's merge, or say exactly which precondition stopped it.

    `reviewed` is the commit the sign-off attestation names; `green` is every commit CI has
    attested `suite_green` on. Both come from the ledger and neither is derived here, so a
    caller cannot pass a branch name for either — the comparison is commit to commit.

    `paths` are the item's own files. A head that moved only because main was merged in —
    those paths byte-identical to `reviewed` — is not a new review (GRPH-1032). Empty `paths`
    cannot prove that, so the head must still match.

    A head that is `reviewed` replayed onto a newer trunk with no conflict and nothing added
    (`replays_clean`) is not a new review either, though the trunk changed the item's own
    files (GRPH-2843). `suite_green` is then required on that head, as for unchanged paths.

    A reviewed commit that the remote branch does not contain, but this clone does, and
    that fast-forwards the PR head, is pushed and then held for CI on that commit
    (GRPH-1412). One that is present locally and is not a descendant of the PR head is
    refused, naming both commits. A head that already contains the reviewed commit is
    the older "branch moved after sign-off" refusal — pushing would rewind it.

    `release` is the project's release ref ("" when unset) and `scans` the item's
    `scans_clean` verdicts in ledger order, both read by the caller (GRPH-P57 D6). A PR
    whose base is the release ref also needs the latest verdict on the ACTUAL head to pass —
    never the reviewed commit, and with no GRPH-1032 exemption: merging main brings in the
    code the scan exists to check. Any other base, or an unset ref, skips it. Nothing here
    calls `scan_status` or reads Stack.

    `keep_current` is `kept_green`: gbfleet left this branch behind the trunk to keep its
    CI pass (GRPH-3582), so a head missing trunk commits that change its files is treated as
    BEHIND here, whatever the forge says. This repository's forge does not require a PR to be
    up to date, and would otherwise merge a result nothing has tested.

    `siblings` are the item's other PRs (`pr_receipts`). When the selected PR's head is not
    the reviewed commit, the one sibling at that commit (already MERGED first, else OPEN)
    is merged or recorded instead, also when the selected PR is closed; none or several is
    a hold naming every PR checked and its head (GRPH-1219). That lookup happens before
    paths-unchanged: a conflicted PR whose copy of the item's files still matches the
    signed-off commit is not merged in place of the PR at that commit (GRPH-2593). When
    the files do match and no receipt is at the commit, open PRs of the item on the forge
    are asked too — receipts are not every open PR. After a merge, any other sibling still
    open is closed as superseded — best effort, never a failed merge.

    `covering` is the touchpoints of every OTHER item on this branch that is signed off at the
    reviewed commit (GRPH-1408). A PR's changed files must all sit inside `paths` plus
    `covering`, or be a generated file the project's `build.generated_files` rule allows
    (GRPH-3727); a file in neither is work nobody reviewed under this sign-off, and the merge is
    refused naming it. Empty `paths` declares nothing to compare against, so it does not gate.
    It may be a zero-argument callable: it is then called only when some changed file lies
    outside `paths`, so the common merge does not pay for the lookup. `client` reads that rule
    the same way the PR-time hold does; without one the built-in generated list applies.

    `local_full` is True only when the project's `build.test_scope` is `agent_full` AND the item
    carries full local receipts on both engines (`full_local_receipts`) — the caller decides
    both (GRPH-1415). Then a MISSING `suite_green` no longer blocks the merge. `red` is every
    commit with a FAILING `suite_green`; one at the vouched commit blocks in every mode.

    `branch` is the item's branch. When `selector` is a URL or number `view` cannot resolve,
    the PR for `branch` is used instead of giving up (GRPH-1348). Empty, or equal to
    `selector`, leaves the lookup `view` already does for a branch name.

    A repository on GitLab is held to every rule above (GRPH-2862). Its merge request is read,
    marked ready, rebased, merged and closed with the installation holder's token through
    `gitlab_remote`, and `gh` is never asked; nothing else differs.

    `hold` is asked once a PR is found OPEN, before anything touches it, and again
    immediately before each forge merge: the `--auto` write and the plain retry when
    auto-merge is disallowed (GRPH-3529). It returns None to go on, or `(check, reason)`
    to leave the PR as it is. A PR somebody else merged is read and recorded without
    asking. The callback stays a callback: a sibling lookup's reason is a separate value,
    and writing it over `hold` drops the policy on a hit.

    `update` marks a contribution update PR (GRPH-3564): it is merged with a merge commit
    regardless of `method`, so the target commits it carries stay in the history instead of
    being squashed away and conflicting again at the next update. When GitHub refuses
    because the repository forbids merge commits, the attempt stops and names the setting
    to change.

    Never raises and never fails a wave. Every path returns a `Merged` that says what it did,
    and names the release ref it used.
    """
    if update:
        method = UPDATE_MERGE_METHOD
    # GRPH-2862. A GitLab merge request goes through `_merge` too: every gate above is the
    # same code, and only the forge calls inside it go to `gitlab_remote` (`on_gitlab`).
    got = _merge(repo, item_id, selector, reviewed=reviewed, green=green, paths=paths,
                 release=release, method=method, scans=scans, siblings=tuple(siblings or ()),
                 covering=covering if callable(covering) else tuple(covering or ()),
                 local_full=local_full, red=frozenset(red), branch=branch, hold=hold,
                 keep_current=keep_current, client=client)
    generated: tuple[str, ...] = ()
    for entry in got.checked:
        if entry.startswith(GENERATED_ALLOWED_PREFIX):
            generated = tuple(p for p in entry[len(GENERATED_ALLOWED_PREFIX):].split(", ") if p)
            break
    if generated:
        got = replace(got, generated=generated)
    if got.ok and siblings:
        got = replace(got, closed=_close_superseded(repo, got, siblings))
    return replace(got, release=release_phrase(release))


def held_merge(item_id: str, selector: str, url: str, held: tuple[str, str],
               checked: list[str] | tuple[str, ...] = ()) -> "Merged":
    """A merge `hold` stopped (GRPH-3529). Pending: the item stays `done` and is asked again."""
    check, reason = held
    return Merged(item=item_id, selector=selector, url=url, pending=True, reason=reason,
                  checked=tuple(checked) + (check,))


def _ask_hold(hold, item_id: str, selector: str, url: str,
              checked: list[str]) -> Merged | None:
    """What `hold` says now, or None to go on (GRPH-3529).

    Only a callable is a policy. The sibling lookup returns a reason string from the same
    slot; treating that string as the callback dropped the policy whenever a sibling hit
    (the reason is "" on a hit, which then read as "nothing is holding the merge").
    """
    if not callable(hold):
        return None
    held = hold()
    if not held:
        return None
    return held_merge(item_id, selector, url, held, checked)


def close_after_merge(repo: Path, got: "Merged") -> "Merged":
    """GRPH-1396: close every other open `gb/*` PR of the merged item, named by `got.url`,
    whether or not an item receipt lists it. Best effort; returns `got` with `closed` extended."""
    if not (got.ok and got.url):
        return got
    more = close_item_prs(repo, got.item, got.url,
                          comment=f"Superseded by {_pr_ref(None, got.url)}")
    return replace(got, closed=got.closed + tuple(m for m in more if m not in got.closed))


def _close_superseded(repo: Path, got: Merged, siblings) -> tuple[str, ...]:
    """Close each other OPEN PR in `siblings` with "Superseded by #n". Best effort: a PR
    that cannot be read or closed is left open, and the merge stays a merge (GRPH-1219)."""
    by = _pr_ref(None, got.url)
    closed: list[str] = []
    for s in siblings:
        if s in (got.url, got.selector):
            continue
        try:
            pr, _ = view(repo, s)
            if pr is None or str(pr.get("state") or "").upper() != "OPEN":
                continue
            if str(pr.get("url") or "") == got.url:
                continue
            if on_gitlab(repo):
                from . import gitlab_remote
                done = gitlab_remote.close(repo, s, f"Superseded by {by}")
            else:
                done = _gh(repo, "pr", "close", s, "--comment", f"Superseded by {by}")
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            closed.append(_pr_ref(pr, s))
    return tuple(closed)


def _sibling_at(repo: Path, item_id: str, selector: str, url: str, head: str, reviewed: str,
                siblings) -> tuple[str, str, bool]:
    """`(sibling, hold)`: the one other PR of the item whose head is `reviewed` — merged
    first, else open — or the reason none can stand in, naming every PR checked with its
    head (GRPH-1219).

    Wave p61b held four signed-off, green PRs with "the branch moved after sign-off" when the
    selector had simply picked the item's other PR; the hold named only that one."""
    seen = [f"{_pr_ref({'url': url}, selector)} head {head[:12] or '?'}"]
    hits: list[str] = []
    merged: list[str] = []
    for s in siblings:
        if s in (selector, url):
            continue
        pr, err = view(repo, s)
        if pr is None:
            seen.append(f"{s} unreadable ({err})")
            continue
        if str(pr.get("url") or "") == url:
            continue
        other = str(pr.get("headRefOid") or "")
        state = str(pr.get("state") or "").upper()
        seen.append(f"{_pr_ref(pr, s)} head {other[:12] or '?'}"
                    + ("" if state == "OPEN" else f" ({state.lower() or 'unknown state'})"))
        if state in ("OPEN", "MERGED") and same_commit(other, reviewed):
            (merged if state == "MERGED" else hits).append(s)
    # A sibling the forge already merged at the reviewed commit is the answer, not a hold:
    # its own auto-merge armed on an earlier tick landed, and the ledger still needs it.
    if len(merged) == 1:
        return merged[0], "", False
    if not merged and len(hits) == 1:
        return hits[0], "", False
    hits += merged
    checked_prs = "; ".join(seen)
    if hits:
        return "", (f"no single PR to merge: {len(hits)} PRs of {item_id} are at the "
                    f"reviewed commit {reviewed[:12]} (checked {checked_prs})"), False
    return "", (f"PR head {head[:12] or '?'} is not the reviewed commit {reviewed[:12]}, and "
                f"no other open or merged PR of {item_id} is (checked {checked_prs}) — the branch "
                "moved after sign-off or the reviewed PR is gone; it needs review again, "
                "not a merge"), True


def _no_pr_at_reviewed(got: Merged) -> bool:
    """True when `got` is the hold that names every PR and says none is at the commit.

    Any other hold — two PRs at the commit, a sibling that is not yet green — is an
    answer. Treating it as "keep going with the selected PR" is how a conflicted PR
    gets merged in place of the signed-off one.
    """
    return (not got.ok and not got.pending
            and "no other open or merged PR" in (got.reason or ""))


def _via_sibling(repo: Path, item_id: str, selector: str, pr: dict, *, reviewed: str,
                 green: set[str], paths, release: str, scans, siblings: tuple[str, ...],
                 method: str = "squash", covering=(), local_full: bool = False,
                 red: frozenset[str] = frozenset(),
                 checked: list[str], miss: Merged | None = None, hold=None,
                 keep_current: bool = False, client=None) -> Merged:
    """Merge the item's sibling PR at `reviewed` in place of the selected `pr`, or hold
    naming every PR checked (`miss` instead, when given). The recursion gets no siblings,
    so it cannot loop (GRPH-1219)."""
    url = str(pr.get("url") or "")
    head = str(pr.get("headRefOid") or "")
    # `why` is the lookup's reason. It must stay off `hold`: that parameter is the policy
    # callback, and "" on a hit used to replace it, so the sibling merged with the box off.
    sibling, why, rereview = _sibling_at(repo, item_id, selector, url, head, reviewed, siblings)
    if not sibling:
        if miss is not None:
            return miss
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      rereview=rereview, reason=why)
    got = _merge(repo, item_id, sibling, reviewed=reviewed, green=green, paths=paths,
                 covering=covering, local_full=local_full, red=red,
                 release=release, scans=scans, method=method, hold=hold,
                 keep_current=keep_current, client=client)
    # The selected PR is the one we are leaving. Say so whether its head moved or it is
    # simply closed: a closed PR at the reviewed commit still yields to the open sibling.
    why = (f"sibling={sibling} (selected {_pr_ref(pr, selector)} head {head[:12] or '?'}"
           + (" is closed)" if same_commit(head, reviewed)
              else " is not the reviewed commit)"))
    return replace(got, checked=tuple(checked) + (why,) + got.checked)


#: GRPH-3727. The `checked` entry naming undeclared files the project's generated-file rule
#: lets through a merge. The same rule the PR-time hold applies (`supervisor.split_generated`).
GENERATED_ALLOWED_PREFIX = "generated-files-allowed: "


def _outside_files(repo: Path, selector: str, paths, covering,
                   client=None) -> tuple[list[str], str, list[str]]:
    """`(files, error, generated)`: the PR's changed files covered by neither `paths` nor
    `covering`, minus the generated files the project's rule lets through.

    No declared `paths` means nothing to compare against: `([], "", [])`, as
    `touchpoints.undeclared`. A diff that cannot be read is an error, not a pass.
    `generated` names the allowed files, and the held `files` excludes them so a refusal
    names only the files still outside every declaration."""
    from . import touchpoints as tp_mod

    if not (paths or []):
        return [], "", []
    if on_gitlab(repo):
        # GRPH-2862. The merge request's own diff, every page of it; a listing GitLab cut
        # short is an error there too.
        from . import gitlab_remote
        files, why = gitlab_remote.changed_files(repo, selector)
        if why:
            return [], why, []
    else:
        try:
            done = _gh(repo, "pr", "diff", selector, "--name-only")
        except (OSError, subprocess.SubprocessError) as exc:
            return [], f"could not read the PR's changed files: {exc}", []
        if done.returncode != 0:
            tail = (done.stderr or done.stdout or "").strip().splitlines()
            return [], ("could not read the PR's changed files: "
                        f"{tail[-1][:200] if tail else done.returncode}"), []
        files = [f.strip() for f in (done.stdout or "").splitlines() if f.strip()]
    own = [p for p in paths if isinstance(p, str) and p.strip()]
    outside = tp_mod.undeclared(files, own)
    if not outside:
        return [], "", []
    others = covering() if callable(covering) else covering
    declared = own + [p for p in (others or []) if isinstance(p, str) and p.strip()]
    outside = tp_mod.undeclared(outside, declared)
    if not outside:
        return [], "", []
    # GRPH-3727. Apply the same generated-file rule the PR-time hold applies, read from the
    # same client and by the same function, so the hold cannot let a file through that the
    # merge then refuses (or the reverse).
    from .supervisor import split_generated
    kept, generated, _would = split_generated(outside, client)
    return kept, "", generated


def _commit_here(repo: Path, sha: str) -> bool:
    """True when this clone can resolve `sha` to a commit. A missing object is not a
    failed ancestry check — those two answers must not share a branch."""
    if not (sha or "").strip() or not Path(repo).is_dir():
        return False
    from .worktree import _commit_sha

    try:
        return bool(_commit_sha(repo, sha))
    except (OSError, subprocess.SubprocessError):
        return False


def _push_unpushed_descendant(repo: Path, item_id: str, selector: str, url: str, pr: dict,
                              head: str, reviewed: str) -> tuple[str, Merged | None]:
    """`("pushed", None)` when `reviewed` was pushed onto the PR branch (GRPH-1412).

    `("stop", merged)` when the commit is in this clone, missing from the PR head, and
    either is not a fast-forward or the push did not land. `("skip", None)` when this
    is not that case: the commit is not here, or the PR head already contains it.

    The caller keeps going after a push and still requires CI on `reviewed`. Pushing
    the signed-off commit is what makes that attestation possible; it is not one.
    """
    if not _commit_here(repo, reviewed) or not _commit_here(repo, head):
        return "skip", None
    from .worktree import is_ancestor, push_commit

    # Already on the remote branch. Pushing `reviewed` would move the tip backwards
    # when the head has moved past the sign-off, which is a new review, not a publish.
    if is_ancestor(repo, reviewed, head):
        return "skip", None
    if not is_ancestor(repo, head, reviewed):
        return "stop", Merged(
            item=item_id, selector=selector, url=url, rereview=True,
            reason=f"reviewed commit {reviewed[:12]} is not a descendant of PR head "
                   f"{head[:12] or '?'} — not a fast-forward, so it was not pushed")
    branch = str(pr.get("headRefName") or "").strip()
    if not branch:
        return "stop", Merged(
            item=item_id, selector=selector, url=url,
            reason=f"reviewed commit {reviewed[:12]} fast-forwards PR head {head[:12] or '?'} "
                   "but the PR names no branch to push it to")
    pushed = push_commit(repo, reviewed, branch)
    if not pushed.ok:
        return "stop", Merged(
            item=item_id, selector=selector, url=url,
            reason=f"reviewed commit {reviewed[:12]} fast-forwards PR head {head[:12] or '?'} "
                   f"but was not pushed: {pushed.reason}")
    return "pushed", None


def _merge(repo: Path, item_id: str, selector: str, *, reviewed: str, green: set[str],
           paths, release: str, scans, siblings: tuple[str, ...] = (),
           method: str = "squash", covering=(), local_full: bool = False,
           red: frozenset[str] = frozenset(), branch: str = "", hold=None,
           keep_current: bool = False, client=None) -> Merged:
    checked: list[str] = []
    from . import gitlab_remote
    lab = on_gitlab(repo)
    if lab:
        if not gitlab_remote.find():
            # This host, not the item: held (not skipped), as a `gh` that cannot run is.
            return Merged(item=item_id, selector=selector,
                          reason=f"glab (GitLab's CLI) is not installed on this host, so "
                                 f"nothing merged {item_id}; gh was not tried")
    elif not find():
        return Merged(item=item_id, selector=selector, skipped=True,
                      reason=f"gh is not installed, so nothing merged {item_id}. {INSTALL}")
    if not reviewed:
        return Merged(item=item_id, selector=selector,
                      reason=f"no {SIGN_OFF_ADAPTER} attestation names a commit — nothing to "
                             "compare the PR head against")
    if not selector:
        return Merged(item=item_id, skipped=True,
                      reason="the item names no PR and no branch")

    # GRPH-3384. The head and checks a merge acts on are asked for now, never reused from
    # earlier in the cycle. Unchanged ones are a 304 and cost nothing.
    from . import github_pulls
    github_pulls.clear()
    pr, err = view(repo, selector)
    # GRPH-1348. `view` retries a branch selector against `pr list`. A recorded URL that
    # 404s does not: the item's `pr` field points at a PR that is gone while the branch
    # still has one. Look the branch up before giving up. The selector stays the URL when
    # the branch has nothing, so the reason still names what was asked.
    if pr is None and err.startswith(GH_UNAUTHENTICATED):
        # GRPH-2588: neither skipped nor terminal. The item is left as it is — `done`, with
        # its PR recorded — and stays watched until gh holds a credential again.
        return Merged(item=item_id, selector=selector, reason=err)
    if pr is None and err.startswith(GH_RATE_LIMITED):
        # GRPH-2636. Same shape as the unauthenticated hold: not skipped, so the merger
        # keeps watching, and not a leave-done marker, so the item is not blocked.
        # The reset, when GitHub named one, is in the reason.
        return Merged(item=item_id, selector=selector, reason=err)
    if pr is None and err.startswith((gitlab_remote.TOKEN_MISSING, gitlab_remote.UNREADABLE)):
        # GRPH-2862. The holder gave no token, or GitLab did not answer. Neither is "no
        # merge request": the item stays `done` and is asked about again, and the reason
        # names the holder. Nothing is proposed in its place and `gh` is not tried.
        return Merged(item=item_id, selector=selector, reason=err)
    if pr is None and branch and branch != selector:
        found = existing_any(repo, branch)
        url = str(found.get("url") or "")
        if url:
            pr, err = view(repo, url)
            if pr is not None:
                selector = url
    if pr is None:
        return Merged(item=item_id, selector=selector, skipped=True, reason=err)
    url = str(pr.get("url") or "")
    state = str(pr.get("state") or "").upper()
    from .worktree import paths_unchanged
    from . import migration_renumber

    base_name = str(pr.get("baseRefName") or "").strip()
    base_rev = f"origin/{base_name}" if base_name else "origin/HEAD"

    if state == "MERGED":
        # Merged by somebody, or by the auto-merge this armed on an earlier tick.
        # A squash rewrites the merge commit, so the commit the sign-off can cover is the
        # PR head, not the squash SHA. Recording every MERGED PR is how #1505 landed: the
        # head had moved after sign-off, a person merged that head, and the next tick wrote
        # a merge receipt for a commit the review never saw.
        commit = _merge_commit(pr)
        head = str(pr.get("headRefOid") or "")
        # A renumber is a new commit on the branch, the same shape as a rebase (GRPH-2608).
        # The sign-off still covers it when the migration bodies are unchanged. Checked
        # only when the paths themselves differ, so the common merge does not pay for it.
        unchanged = paths_unchanged(repo, reviewed, head, paths)
        renumbered = (not unchanged and not same_commit(head, reviewed)
                      and migration_renumber.renumber_only(repo, reviewed, head, paths, base_rev))
        # GRPH-2843: a head that is the signed-off commit replayed clean is covered too.
        replayed = (not unchanged and not renumbered and not same_commit(head, reviewed)
                    and replays_clean(repo, reviewed, head, base_rev,
                                      branch=str(pr.get("headRefName") or "").strip()))
        if same_commit(head, reviewed) or unchanged or renumbered or replayed:
            checked_merged = ["state=MERGED"]
            if head and not same_commit(head, reviewed):
                checked_merged.append("paths-unchanged" if unchanged else
                                      "migration-renumbered" if renumbered else CLEAN_REBASE)
            return Merged(item=item_id, selector=selector, url=url, commit=commit,
                          ok=bool(commit), checked=tuple(checked_merged),
                          reason="" if commit else "merged, but gh reported no merge commit")
        uncovered = (f"PR merged at head {head[:12] or '?'} which is not the reviewed "
                     f"commit {reviewed[:12]} — the sign-off does not cover it")
        if siblings:
            # A sibling still at the reviewed commit can be merged or recorded. Anything
            # else already landed at the wrong head: do not bounce it back onto the trunk.
            got = _via_sibling(repo, item_id, selector, pr, reviewed=reviewed, green=green,
                               paths=paths, release=release, scans=scans, method=method,
                               siblings=siblings, covering=covering, checked=checked,
                               local_full=local_full, red=red, hold=hold,
                  keep_current=keep_current, client=client)
            if got.ok or got.pending:
                return got
            return replace(got, rereview=False, skipped=True, ok=False, reason=uncovered,
                           uncovered=True, url=got.url or url)
        return Merged(item=item_id, selector=selector, url=url, commit=commit, skipped=True,
                      checked=("state=MERGED",), reason=uncovered, uncovered=True)
    if state != "OPEN":
        not_open = Merged(item=item_id, selector=selector, url=url, skipped=True,
                          reason=f"PR is {state or 'in an unknown state'}, not open")
        # GRPH-1219, GRPH-1577. A closed selection is the superseded PR — the first URL in
        # the evidence, or a `pr` field left on an abandoned branch — even when that closed
        # head happens to equal the reviewed commit and an open sibling is the one still to
        # merge. The first URL is never the merge target by itself. Without a sibling at the
        # reviewed commit, the skip stands (`miss`).
        if siblings:
            return _via_sibling(repo, item_id, selector, pr, reviewed=reviewed, green=green,
                                paths=paths, release=release, scans=scans, method=method,
                                siblings=siblings, covering=covering, checked=checked, miss=not_open,
                                local_full=local_full, red=red, hold=hold,
                  keep_current=keep_current, client=client)
        return not_open
    checked.append("open")
    if pr.get("isCrossRepository"):
        return Merged(item=item_id, selector=selector, url=url, skipped=True,
                      reason="PR comes from a fork; the supervisor merges only branches of "
                             "this repository", checked=tuple(checked))
    checked.append("same-repo")

    # GRPH-3529. Asked here, before a push, a rebase, a bounce or the merge itself, and on
    # every attempt. Asked again at the forge write below: this read is before the checks,
    # and a box unticked while those run must still stop the write.
    stopped = _ask_hold(hold, item_id, selector, url, checked)
    if stopped is not None:
        return stopped

    # THE CHECK THIS EXISTS FOR. Commit against commit, never branch against branch: a push
    # after review keeps the branch name and changes the head, and a comparison on names
    # would merge code nobody reviewed under a sign-off that vouches for something else.
    #
    # GRPH-1032: merging main into a signed branch moves the head while leaving the item's
    # own files byte-identical. That is not a new review — the attested tree is still there.
    # A real edit of those paths still needs review again. Empty `paths` cannot prove the
    # first case, so it stays the refusal.
    #
    # GRPH-1412: a rebuild signed off at a commit this clone has and the remote branch
    # does not. When that commit fast-forwards the PR head, push it and wait for CI on
    # it. Refusing here is what left the PR open forever after the item was already done.
    head = str(pr.get("headRefOid") or "")
    if not same_commit(head, reviewed):
        # GRPH-2593. The PR at the signed-off commit is the one to merge, before
        # paths-unchanged and before publishing onto this branch. A conflict rework
        # leaves `item.pr` open and DIRTY while the item's own files still match the
        # new commit, so the paths-unchanged branch retried that conflicted PR and
        # the newer draft — green, at the signed-off head — stayed a draft.
        # GRPH-1219. The recursion gets no siblings, so it cannot loop. "no other …
        # PR" is the hold that means none of them is at the commit.
        kw = dict(reviewed=reviewed, green=green, paths=paths, release=release,
                  scans=scans, method=method, covering=covering, checked=checked,
                  local_full=local_full, red=red, hold=hold,
                  keep_current=keep_current, client=client)
        known = tuple(siblings)
        sibling_hold = (_via_sibling(repo, item_id, selector, pr, siblings=known, **kw)
                        if known else None)
        if sibling_hold is not None and not _no_pr_at_reviewed(sibling_hold):
            return sibling_hold
        if paths_unchanged(repo, reviewed, head, paths):
            # Receipts are not every open PR. This is the only place a moved head
            # would be merged anyway (GRPH-1032), and it is where a conflict rework
            # hides: the item's files match, so the conflicted PR was retried and
            # the draft at the signed-off commit was never asked (GRPH-2593).
            # [] means the list could not be read; the receipts already tried stand.
            extra = tuple(u for u in open_prs_for_item(repo, item_id)
                          if u not in known and u not in (selector, url))
            if extra:
                sibling_hold = _via_sibling(
                    repo, item_id, selector, pr, siblings=known + extra, **kw)
                if not _no_pr_at_reviewed(sibling_hold):
                    return sibling_hold
            checked.append("paths-unchanged")
        elif migration_renumber.renumber_only(repo, reviewed, head, paths, base_rev):
            # The head moved because the merger renumbered migrations (GRPH-2608), the
            # same exemption as a rebase: the bodies signed off are still the bodies here.
            checked.append("migration-renumbered")
        elif replays_clean(repo, reviewed, head, base_rev,
                           branch=str(pr.get("headRefName") or "").strip()):
            # GRPH-2843. The head moved because the branch was rebased onto a trunk that
            # changed one of this item's own files, so the paths are not byte-identical.
            # git replayed the signed-off commit with no conflict and nothing was added:
            # no new review, and `suite_green` on this head below, as after any push.
            checked.append(CLEAN_REBASE)
        else:
            # A sibling already at the reviewed commit was returned above. What is
            # left is publishing the signed-off commit onto THIS branch when no
            # other PR carries it (GRPH-1412), or the hold that names every PR.
            kind, stopped = _push_unpushed_descendant(
                repo, item_id, selector, url, pr, head, reviewed)
            if kind == "pushed":
                # The remote tip is the signed-off commit now. CI still has to attest
                # it; the checks below are that wait, and the merge when it has.
                head = reviewed
                checked.append("pushed-reviewed")
            elif stopped is not None:
                return replace(stopped, checked=tuple(checked))
            elif sibling_hold is not None:
                return sibling_hold
            else:
                return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                              rereview=True,
                              reason=f"PR head {head[:12] or '?'} is not the reviewed commit "
                                     f"{reviewed[:12]} — the branch moved after sign-off; it needs "
                                     "review again, not a merge")
    if same_commit(head, reviewed):
        checked.append("head=reviewed")
    # CI runs on the commit the forge would merge. When the head is still the reviewed
    # commit, that is `reviewed`. When the head moved and this item's paths did not
    # (GRPH-1032), the suite that matters is the one on `head`: the reviewed commit can
    # stay red forever while the follow-up commit is the one CI attested.
    vouched = (head if ("paths-unchanged" in checked or "migration-renumbered" in checked
                        or CLEAN_REBASE in checked)
               else reviewed)
    # Green first: CI reruns at the same commit (`attempts/N`), and one passing run there was
    # always enough to merge. A flaky red attempt a later green rerun overturned must not hold
    # the PR for ever — that was the regression this order fixes (GRPH-1415 bounce).
    if any(same_commit(vouched, g) for g in green):
        checked.append(f"ci={CI_PREDICATE}")
    elif any(same_commit(vouched, r) for r in red):
        # A failing run with no passing one is CI's answer, in every mode; local receipts
        # never overrule it.
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"CI attested {CI_PREDICATE} FAILED on {vouched[:12]}")
    elif local_full:
        # GRPH-1415: `agent_full` — the builder's full runs on both engines stand in for a
        # CI attestation that never came, as the server's done gate does.
        checked.append("local-full-receipts(agent_full)")
    else:
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"CI has not attested {CI_PREDICATE} on {vouched[:12]}")

    # GRPH-1408. The sign-off vouches for THIS item's files. A PR that also carries another
    # item's unreviewed work (#1388 landed GRPH-1359 under GRPH-1399's sign-off) is not
    # covered by it. Read from the forge's own diff, which is against the base's merge-base.
    outside, why_out, generated_files = _outside_files(repo, selector, paths, covering,
                                                       client=client)
    if why_out:
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=why_out)
    if generated_files:
        # GRPH-3727: name the files the generated-file rule let through, in the merge record.
        checked.append(GENERATED_ALLOWED_PREFIX + ", ".join(generated_files))
        from . import observe
        observe.emit("generated_files_allowed", branch=branch or selector,
                     detail=", ".join(generated_files))
    if outside:
        shown = ", ".join(outside[:8]) + (f" (+{len(outside) - 8} more)" if len(outside) > 8 else "")
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"PR changes {len(outside)} file(s) outside {item_id}'s touchpoints "
                             f"and every other signed-off item's on this branch: {shown} — "
                             "work nobody signed off; review it, not merge it")
    if paths:
        checked.append("files-within-touchpoints")

    # GRPH-P57 D6. Against `head`, not `reviewed`: the paths-unchanged pass above vouches
    # for the item's own files, and says nothing about what main brought in with it. A PR
    # whose base the forge did not report is treated as into the release ref — not knowing
    # is not an exemption.
    base_ref = str(pr.get("baseRefName") or "").strip()
    if release and (not base_ref or base_ref == release):
        refused = _scans_refusal(head, release, scans)
        if refused:
            return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                          reason=refused)
        checked.append(f"{SCANS_PREDICATE}=head")

    if pr.get("isDraft"):
        try:
            done = (gitlab_remote.ready(repo, selector) if lab
                    else _gh(repo, "pr", "ready", selector))
        except (OSError, subprocess.SubprocessError) as exc:
            return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                          reason=f"gh could not run: {exc}")
        if done.returncode != 0:
            text = (done.stderr or done.stdout or "").strip()
            tail = text.splitlines()
            last = tail[-1][:200] if tail else str(done.returncode)
            if forge_transient(text):
                # GRPH-1920: GitHub's own blip, not a refusal. Neither skipped nor a
                # leave-done marker, so the item stays `done` and the next tick retries.
                return Merged(item=item_id, selector=selector, url=url,
                              checked=tuple(checked),
                              reason=f"{'GitLab' if lab else 'gh pr ready'} hit a forge "
                                     f"transient; retried next tick: {last}")
            return Merged(item=item_id, selector=selector, url=url, skipped=True,
                          checked=tuple(checked),
                          reason=(f"{gitlab_remote.READY_FAILED}: {last}" if lab
                                  else f"gh pr ready failed: {last}"))
        checked.append("marked-ready")
        # Re-read: the forge recomputes mergeability once a draft is ready, and the answer
        # a moment ago was about a draft.
        pr, err = view(repo, selector)
        if pr is None:
            return Merged(item=item_id, selector=selector, url=url, skipped=True,
                          checked=tuple(checked), reason=err)
        # GRPH-2008. The head was checked against the sign-off before `pr ready`. A push in
        # between is a head nobody reviewed; neither skipped nor final, so the next tick
        # reads the PR afresh and takes the moved-head path above.
        moved = str(pr.get("headRefOid") or "")
        if moved and head and not same_commit(moved, head):
            return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                          reason=f"PR head moved to {moved[:12]} while it was marked ready "
                                 f"(checked {head[:12]}); re-read next tick")

    mergeable = str(pr.get("mergeable") or "").upper()
    status = str(pr.get("mergeStateStatus") or "").upper()
    base_ref = str(pr.get("baseRefName") or "").strip()
    # GitLab's own word for the state, when the forge is GitLab (`as_pr`): the reason a
    # person reads should name `not_approved`, not only the GitHub word it was mapped to.
    its_word = str(pr.get("mergeStatusDetail") or "").strip()
    its_word = f"; GitLab says {its_word}" if its_word else ""
    if (keep_current and status not in ("BEHIND", "DIRTY") and mergeable != "CONFLICTING"):
        untested, why = _untested_overlap(repo, base_ref, str(pr.get("headRefName") or branch),
                                          head)
        if why:
            return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                          reason=why)
        if untested:
            status = "BEHIND"
    if status == "BEHIND":
        # GRPH-2608. A stale migration has to be rewritten and pushed BEFORE
        # `pr update-branch`. Rebasing first replays the branch's file beside the
        # base's, both declaring the same revision. Alembic refuses `head`, CI
        # goes red, and the red check above returns before the rewrite. A refusal
        # or a push that did not land is returned as itself: rebasing that tree
        # does not fix it. A pushed rewrite is then rebased in this same pass.
        # Waiting for CI on the rewrite alone would attest a head whose
        # down_revision is not in the branch; the rebased head is the one that
        # contains both the base migration and the rewritten chain.
        renumbered = _renumber_before_merge(
            repo, item_id, selector, url, pr, head, checked, branch)
        if renumbered is not None and not (
                renumbered.pending and "migration-renumbered" in renumbered.checked):
            return renumbered
        rebase_head = head
        rebase_checked = checked
        if renumbered is not None:
            rebase_checked = list(renumbered.checked)
            tip = _pushed_head(repo, str(pr.get("headRefName") or branch or "").strip())
            if tip:
                rebase_head = tip
                # GRPH-3511: the renumber had to merge the base in to restate the range,
                # so there is nothing left to rebase.
                if base_ref and _contains(repo, tip, f"origin/{base_ref}"):
                    return renumbered
        got = _update_branch(repo, item_id, selector, url, base_ref, rebase_head,
                             rebase_checked, method=method)
        if renumbered is not None and got.pending:
            got = replace(
                got, reason="migration renumbered onto the base head and the PR was "
                            "rebased; waiting for CI to attest the new head before merging")
        return got
    if mergeable == "CONFLICTING" or status == "DIRTY":
        files = rebase_conflicts(repo, f"origin/{base_ref}" if base_ref else "origin/HEAD", head)
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      conflicts=tuple(files) or ("(files not reported)",),
                      reason="conflicts with the base in " + (", ".join(files) or
                                                              "files the forge did not name"))
    if mergeable != "MERGEABLE" or status != "CLEAN":
        if status == "BLOCKED":
            # A required check still running is the CI job that just posted
            # suite_green and has not exited. GitHub says BLOCKED for that and for
            # a missing review with the same word. Only the second is the backstop.
            if _checks_still_running(pr):
                return Merged(item=item_id, selector=selector, url=url,
                              checked=tuple(checked),
                              reason="not mergeable yet: a required check is still "
                                     f"running (mergeStateStatus BLOCKED{its_word})")
            return Merged(item=item_id, selector=selector, url=url, skipped=True,
                          checked=tuple(checked),
                          reason="branch protection blocks it (mergeStateStatus "
                                 f"BLOCKED{its_word})")
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"not mergeable yet: mergeable={mergeable or '?'}, "
                             f"mergeStateStatus={status or '?'}{its_word}")
    checked.append("mergeable=CLEAN")

    # GRPH-2608. A chain whose down_revision is no longer this base's head — or whose
    # revision id or numbered filename collides with it — is rewritten onto the head and
    # pushed. Merging waits for CI on that new commit. The single-head check below still
    # refuses a tree this could not rewrite.
    renumbered = _renumber_before_merge(repo, item_id, selector, url, pr, head, checked, branch)
    if renumbered is not None:
        return renumbered

    # Backstop: two migrations both merge cleanly and leave two heads, which git cannot see.
    heads = merged_alembic_heads(repo, f"origin/{base_ref}" if base_ref else "origin/HEAD", head)
    if heads is not None and len(heads) > 1:
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"merging would leave {len(heads)} alembic heads "
                             f"({', '.join(heads)}); refused — rebase and re-chain the migration")
    # No versions directory in the merged tree is `none`: a check that looked at nothing must
    # not read as a pass (GRPH-1423).
    checked.append("alembic-heads=unchecked" if heads is None
                   else "alembic-heads=none" if not heads else "alembic-heads=1")

    # `--auto` is the honest verb for a supervisor: it says "merge when your requirements
    # are met", and `gh` merges immediately when a PR is already CLEAN. The flag is the
    # project's `gitops.merge_method` (GRPH-1428), `--squash` when unset; whichever it is, the
    # PR head being merged is the reviewed commit checked above.
    # GRPH-2008: pinned to the head checked above. Without it a push between that check and
    # this call merges a head the sign-off does not cover; with it `gh` refuses instead.
    pin = ["--match-head-commit", head] if head else []
    # GRPH-3529. The read above is before the checks. This one is the forge write: a box
    # unticked while alembic, a renumber or CI was being read still stops the merge.
    stopped = _ask_hold(hold, item_id, selector, url, checked)
    if stopped is not None:
        return stopped
    try:
        if lab:
            # The same pin as `--match-head-commit`: GitLab's `sha`. The request is CLEAN
            # here, so there is nothing to arm — it merges now or GitLab refuses.
            done = gitlab_remote.merge(
                repo, selector, head=head,
                method=method if method in MERGE_METHODS else "squash")
        else:
            done = _gh(repo, "pr", "merge", selector,
                       f"--{method if method in MERGE_METHODS else 'squash'}", "--auto", *pin,
                       timeout=120.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return Merged(item=item_id, selector=selector, url=url, checked=tuple(checked),
                      reason=f"gh could not run: {exc}")
    if done.returncode != 0:
        # GRPH-2113: "Merge already in progress" exits non-zero while the merge lands anyway.
        # Re-read the PR before calling it a failure; a MERGED PR is the success path's answer.
        again, _ = view(repo, selector)
        if again is not None and str(again.get("state") or "").upper() == "MERGED":
            commit = _merge_commit(again)
            return Merged(item=item_id, selector=selector, url=url, commit=commit,
                          ok=bool(commit), checked=tuple(checked) + ("merged",),
                          reason="" if commit else "merged, but gh reported no merge commit")
        tail = (done.stderr or done.stdout or "").strip().splitlines()
        if not lab and merge_commits_forbidden(_gh_text(done)):
            return _merge_commits_forbidden(item_id, selector, url, checked)
        if not lab and auto_merge_not_allowed(_gh_text(done)):
            # GRPH-3032. A repository with "Allow auto-merge" off refuses `--auto` whenever
            # GitHub does not see the PR as mergeable this instant. That is a setting, not a
            # defect in the item: ask once more as a plain merge, still pinned to the
            # reviewed head, and if the forge is not ready either, hold for a later tick.
            return _merge_without_auto(
                repo, item_id, selector, url, method, pin, checked, hold=hold)
        said = tail[-1][:200] if tail else done.returncode
        return Merged(item=item_id, selector=selector, url=url, skipped=True,
                      checked=tuple(checked),
                      reason=(f"{gitlab_remote.MERGE_FAILED}: {said}" if lab
                              else f"gh pr merge failed: {said}"))
    after, err = view(repo, selector)
    if after is not None and str(after.get("state") or "").upper() == "MERGED":
        commit = _merge_commit(after)
        return Merged(item=item_id, selector=selector, url=url, commit=commit, ok=bool(commit),
                      checked=tuple(checked) + ("merged",),
                      reason="" if commit else "merged, but gh reported no merge commit")
    if lab:
        # GitLab took the pinned merge and the request does not read merged yet. The next
        # tick reads it again, and a MERGED request is checked against the sign-off there.
        return Merged(item=item_id, selector=selector, url=url, pending=True,
                      checked=tuple(checked) + ("merge-accepted",),
                      reason="GitLab accepted the merge pinned to the checked head; waiting "
                             "for the merge request to read merged" + (f" ({err})" if err else ""))
    return Merged(item=item_id, selector=selector, url=url, pending=True,
                  checked=tuple(checked) + ("auto-merge-armed",),
                  reason="auto-merge enabled; the forge merges when its requirements are met"
                         + (f" ({err})" if err else ""))


#: GitHub's refusal when `--auto` is asked of a repository with "Allow auto-merge" off:
#: `GraphQL: Auto merge is not allowed for this repository (enablePullRequestAutoMerge)`.
_AUTO_MERGE_NOT_ALLOWED = re.compile(
    r"auto[- ]?merge is not allowed|enablePullRequestAutoMerge", re.IGNORECASE)


def auto_merge_not_allowed(text: str) -> bool:
    """True when `gh pr merge --auto` failed because the repository disallows auto-merge."""
    return bool(_AUTO_MERGE_NOT_ALLOWED.search(text or ""))


#: GitHub's refusal when a merge commit was asked of a repository whose settings forbid
#: merge commits (GRPH-3564). GraphQL says `Merge commits are not allowed on this
#: repository`; REST can name the `allow_merge_commit` flag. Matched as substrings.
_MERGE_COMMITS_FORBIDDEN = re.compile(
    r"merge commits? (?:are|is) not allowed"
    r"|merge commits? (?:are|is) disabled"
    r"|merge method ['\"]?merge['\"]? is not allowed"
    r"|allow_merge_commit",
    re.IGNORECASE,
)

#: The repository setting to change when a merge commit is refused (GRPH-3564).
MERGE_COMMITS_SETTING = "Allow merge commits"


def merge_commits_forbidden(text: str) -> bool:
    """True when GitHub refused a merge because the repository forbids merge commits."""
    return bool(_MERGE_COMMITS_FORBIDDEN.search(text or ""))


def _merge_commits_forbidden(item_id: str, selector: str, url: str,
                             checked: list[str]) -> Merged:
    """The update stops and names the setting to change (GRPH-3564).

    Skipped: the repository setting will not change between ticks, so retrying the same
    merge commit is pointless until a person enables `Allow merge commits`.

    The path is ``Settings → General → PRs``. Spell that last segment ``PRs``: the
    door guard matches the HTTP client library's name as a whole word in any fleet
    source, including this string, so the GitHub label for this page cannot be
    written out here.
    """
    return Merged(
        item=item_id, selector=selector, url=url, skipped=True,
        checked=tuple(checked) + ("merge-commit-forbidden",),
        reason=("the repository forbids merge commits, so the update cannot be merged "
                f"as a merge commit; enable '{MERGE_COMMITS_SETTING}' in the repository's "
                "GitHub settings (Settings → General → PRs)"),
    )


def _merge_without_auto(repo: Path, item_id: str, selector: str, url: str, method: str,
                        pin: list[str], checked: list[str], *, hold=None) -> Merged:
    """Merge with no `--auto`, pinned like the first try; a refusal is a hold (GRPH-3032).

    Neither `skipped` nor a leave-done marker: the item keeps its sign-off and no builder is
    handed a repository setting. The next tick asks again, and merges once the PR is ready.
    The forge's own words are not quoted into the reason, so none of them can read as a
    leave-done marker.

    `hold` is asked again here, at this write. The read before `--auto` is not this write:
    a box unticked while that call ran must still stop the plain retry (GRPH-3529).
    """
    stopped = _ask_hold(hold, item_id, selector, url, checked)
    if stopped is not None:
        return stopped
    again = ("the repository does not allow auto-merge, and the PR is not mergeable at once; "
             "the merge is tried again on a later tick")
    try:
        done = _gh(repo, "pr", "merge", selector,
                   f"--{method if method in MERGE_METHODS else 'squash'}", *pin, timeout=120.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return Merged(item=item_id, selector=selector, url=url,
                      checked=tuple(checked) + ("auto-merge=disallowed",),
                      reason=f"{again} (gh could not run: {exc})")
    if done.returncode != 0 and merge_commits_forbidden(_gh_text(done)):
        return _merge_commits_forbidden(item_id, selector, url,
                                        checked + ["auto-merge=disallowed"])
    after, _ = view(repo, selector)
    if after is not None and str(after.get("state") or "").upper() == "MERGED":
        commit = _merge_commit(after)
        return Merged(item=item_id, selector=selector, url=url, commit=commit, ok=bool(commit),
                      checked=tuple(checked) + ("auto-merge=disallowed", "merged"),
                      reason="" if commit else "merged, but gh reported no merge commit")
    return Merged(item=item_id, selector=selector, url=url,
                  checked=tuple(checked) + ("auto-merge=disallowed",), reason=again)


# --- backport onto stable (GRPH-2622) -----------------------------------------------------------

#: The tag a person or a planner sets. Spelled here because fleet cannot import
#: the server's models. The service refuses a worker setting the same string.
BACKPORT_TAG = "backport: stable"
#: The one long-lived line fixes are cherry-picked onto. GRPH-2621 creates it.
STABLE_BRANCH = "stable"

#: Receipt detail for a stable land. Must NOT start with `merged by gbfleet:` —
#: that prefix is the main-branch receipt, and a second one would make the merger
#: treat the stable land as another main merge.
BACKPORT_MERGED_DETAIL = "backport merged to stable by gbfleet as"


def marked_for_stable(item: dict) -> bool:
    """True when a person or a planner asked for this fix on `stable`."""
    tags = item.get("tags") or []
    if any(isinstance(t, str) and t.strip() == BACKPORT_TAG for t in tags):
        return True
    column = item.get("backport")
    return isinstance(column, dict) and bool(column)


def backport_outstanding(item: dict) -> bool:
    """True when the fix is marked for stable and is not recorded there yet.

    A missing column is outstanding (`marked`), never on stable.
    """
    if not marked_for_stable(item):
        return False
    column = item.get("backport")
    state = str(column.get("state") or "marked") if isinstance(column, dict) else "marked"
    return state != "on_stable"


def main_squash(item: dict) -> str:
    """The squash commit the main merge receipt names, or ""."""
    found = ""
    for entry in item.get("evidence") or []:
        if not isinstance(entry, dict) or entry.get("kind") != "url":
            continue
        if not str(entry.get("detail") or "").startswith(MERGE_RECEIPT_PREFIX):
            continue
        commit = str(entry.get("commit") or "").strip()
        if commit:
            found = commit
    return found


def backport_branch(item_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._/-]", "-", (item_id or "").strip()) or "item"
    return f"backport/{safe}"


@dataclass
class Backport:
    """What one attempt to land a fix on `stable` decided.

    `write` false is a hold: say nothing on the item, and ask again later.
    `reopen` sends the same item back to a builder (`status=next`). It is not
    a bounce — a done item whose main merge has landed cannot be bounced.
    """

    state: str = "marked"
    pr: str = ""
    branch: str = ""
    main_commit: str = ""
    stable_commit: str = ""
    needs_signoff: bool = False
    reopen: bool = False
    reason: str = ""
    write: bool = True
    held: tuple[str, str] | None = None

    def column(self) -> dict:
        return {
            "target": STABLE_BRANCH,
            "state": self.state,
            "pr": self.pr,
            "main_commit": self.main_commit,
            "stable_commit": self.stable_commit,
            "branch": self.branch,
            "needs_signoff": self.needs_signoff,
        }


def stable_rev(repo: Path) -> str:
    """The commit `stable` points at, preferring the remote-tracking ref. "" if absent."""
    for ref in ("origin/stable", "refs/remotes/origin/stable", "stable", "refs/heads/stable"):
        done = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            cwd=str(repo), capture_output=True, text=True,
        )
        sha = (done.stdout or "").strip()
        if done.returncode == 0 and sha:
            return sha
    return ""


def _git_text(done: subprocess.CompletedProcess) -> str:
    return f"{done.stderr or ''}\n{done.stdout or ''}"


def cherry_pick_onto(repo: Path, commit: str, onto: str) -> tuple[str, str]:
    """Cherry-pick `commit` onto `onto` in a detached worktree.

    Returns `(sha, how)`. `how` is "" when a new commit was made, "already"
    when the change is already on `onto`, "conflict" when it did not apply,
    or another short reason when the pick could not be attempted. The fleet
    checkout is not moved.
    """
    parent = Path(tempfile.mkdtemp(prefix="gb-backport-"))
    wt = parent / "wt"
    try:
        add = subprocess.run(
            ["git", "worktree", "add", "--detach", str(wt), onto],
            cwd=str(repo), capture_output=True, text=True,
        )
        if add.returncode != 0:
            detail = (add.stderr or add.stdout or "").strip().splitlines()
            return "", (f"could not check out stable: {detail[-1][:180]}"
                        if detail else "could not check out stable")
        pick = _run_cherry_pick(wt, commit, ())
        text = _git_text(pick)
        if pick.returncode != 0 and "is a merge but no -m option" in text:
            subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(wt),
                           capture_output=True, text=True)
            pick = _run_cherry_pick(wt, commit, ("-m", "1"))
            text = _git_text(pick)
        if pick.returncode != 0:
            subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(wt),
                           capture_output=True, text=True)
            low = text.lower()
            if ("now empty" in low or "cherry-pick is empty" in low
                    or "nothing to commit" in low):
                return onto, "already"
            if "conflict" in low or "could not apply" in low:
                return "", "conflict"
            detail = text.strip().splitlines()
            return "", (detail[-1][:180] if detail else "cherry-pick failed")
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True)
        got = (sha.stdout or "").strip()
        if sha.returncode != 0 or not got:
            return "", "cherry-pick left no commit"
        return got, ""
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt)],
            cwd=str(repo), capture_output=True, text=True,
        )
        subprocess.run(
            ["git", "worktree", "prune"], cwd=str(repo), capture_output=True, text=True,
        )
        shutil.rmtree(parent, ignore_errors=True)


def _run_cherry_pick(wt: Path, commit: str,
                     extra: tuple[str, ...]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "cherry-pick", *extra, commit],
        cwd=str(wt), capture_output=True, text=True,
    )


def patch_id(repo: Path, commit: str) -> str:
    """Stable patch-id of `commit`, or "" when it cannot be read."""
    if not (commit or "").strip():
        return ""
    show = subprocess.run(
        ["git", "show", "--format=", "--find-renames", commit],
        cwd=str(repo), capture_output=True, text=True,
    )
    if show.returncode != 0 or not (show.stdout or "").strip():
        return ""
    done = subprocess.run(
        ["git", "patch-id", "--stable"],
        cwd=str(repo), input=show.stdout, capture_output=True, text=True,
    )
    parts = (done.stdout or "").split()
    if done.returncode != 0 or not parts:
        return ""
    return parts[0]


def patch_ids_match(repo: Path, left: str, right: str) -> bool | None:
    """Whether two commits are the same change.

    None when either diff cannot be read. That is not a mismatch: an unreadable
    diff must not auto-merge and must not be sent back as a conflict.
    """
    a, b = patch_id(repo, left), patch_id(repo, right)
    if not a or not b:
        return None
    return a == b


def _is_green(green: set[str], head: str) -> bool:
    return any(same_commit(head, commit) for commit in green)


def _point_branch(repo: Path, branch: str, sha: str) -> None:
    """Point a local branch at `sha` and publish it when this clone has a remote."""
    subprocess.run(
        ["git", "branch", "-f", branch, sha],
        cwd=str(repo), capture_output=True, text=True,
    )
    from . import worktree as wt_mod
    wt_mod.push_commit(repo, sha, branch)


def _backport_body(item_id: str, main: str) -> str:
    return (
        f"Items: {item_id}\n\n"
        f"Cherry-pick of {main} onto stable.\n"
        "The sign-off on main covers this change when the diff matches.\n"
    )


def _column(item: dict) -> dict:
    raw = item.get("backport")
    return raw if isinstance(raw, dict) else {}


def _load_pr(repo: Path, selector: str) -> tuple[dict | None, str]:
    if not selector:
        return None, ""
    return view(repo, selector)


def _open_stable_pr(repo: Path, item_id: str, branch: str) -> dict | None:
    """An open PR into `stable` that names this item, or None.

    Read from the open REST listing (GRPH-2828), which holds every base, so the base is
    compared here rather than asked of GitHub.
    """
    try:
        rows, _line = _listed_checked(
            repo, "open", "number,url,headRefName,headRefOid,baseRefName,title,body,state,isDraft")
    except (OSError, subprocess.SubprocessError):
        return None
    for pr in rows:
        if not isinstance(pr, dict):
            continue
        if str(pr.get("baseRefName") or "") not in ("", STABLE_BRANCH):
            continue
        title = str(pr.get("title") or "")
        body = str(pr.get("body") or "")
        head = str(pr.get("headRefName") or "")
        if item_id and (item_id in title or item_id in body or head == branch):
            return pr
    return None


def _land_clean(repo: Path, *, state_fields: Backport, selector: str, head: str,
                hold: MergeHold | None) -> Backport:
    """Mark the stable PR ready and squash-merge it. No new sign-off.

    The caller has already checked that the diff matches and CI is green.
    A forge that has not landed yet is a hold, not a conflict.
    """
    try:
        _gh(repo, "pr", "ready", selector)
        # The PRD can change while the forge marks the stable PR ready.
        if hold is not None and (held := hold()):
            return replace(state_fields, write=False, reason=held[1], held=held)
        done = _gh(
            repo, "pr", "merge", selector, "--squash", "--auto",
            "--match-head-commit", head,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Backport(
            state=state_fields.state, pr=state_fields.pr, branch=state_fields.branch,
            main_commit=state_fields.main_commit, stable_commit=head,
            needs_signoff=state_fields.needs_signoff, write=False,
            reason=f"stable merge waiting: {exc}",
        )
    if done.returncode != 0:
        detail = _git_text(done).strip().splitlines()
        return Backport(
            state=state_fields.state, pr=state_fields.pr, branch=state_fields.branch,
            main_commit=state_fields.main_commit, stable_commit=head,
            needs_signoff=state_fields.needs_signoff, write=False,
            reason="stable merge waiting: "
                   + (detail[-1][:160] if detail else str(done.returncode)),
        )
    pr, err = view(repo, selector)
    if pr is not None and str(pr.get("state") or "").upper() == "MERGED":
        commit = _merge_commit(pr) or head
        return Backport(
            state="on_stable", pr=str(pr.get("url") or state_fields.pr),
            branch=str(pr.get("headRefName") or state_fields.branch),
            main_commit=state_fields.main_commit, stable_commit=commit,
            needs_signoff=False, write=True,
            reason="cherry-pick merged to stable",
        )
    return Backport(
        state=state_fields.state, pr=state_fields.pr, branch=state_fields.branch,
        main_commit=state_fields.main_commit, stable_commit=head,
        needs_signoff=state_fields.needs_signoff, write=False,
        reason="auto-merge armed on the stable PR" + (f" ({err})" if err else ""),
    )


def _finish_signed(repo: Path, item: dict, green: set[str], main: str,
                   branch: str, pr_url: str, hold: MergeHold | None) -> Backport:
    """A conflict (or a diff that did not match) waits on an independent sign-off.

    When the latest sign-off names the stable PR's head and that head is green,
    merge it. Until then, hold — do not send the item back on every tick.
    """
    item_id = str(item.get("id") or "")
    pr, err = _load_pr(repo, pr_url)
    if pr is None:
        pr = _open_stable_pr(repo, item_id, branch)
        err = err or "backport conflict waits on a stable PR and a sign-off"
    if pr is None:
        return Backport(
            state="conflict", pr=pr_url, branch=branch, main_commit=main,
            needs_signoff=True, write=False, reason=err,
        )
    head = str(pr.get("headRefOid") or "")
    url = str(pr.get("url") or pr_url)
    name = str(pr.get("headRefName") or branch)
    reviewed = reviewed_commit(item)
    waiting = Backport(
        state="conflict", pr=url, branch=name, main_commit=main, stable_commit=head,
        needs_signoff=True, write=False,
        reason="backport conflict waits on an independent sign-off and green CI",
    )
    if not head or not reviewed or not same_commit(reviewed, head) or not _is_green(green, head):
        return waiting
    if str(pr.get("state") or "").upper() == "MERGED":
        return Backport(
            state="on_stable", pr=url, branch=name, main_commit=main,
            stable_commit=_merge_commit(pr) or head, needs_signoff=False, write=True,
            reason="signed-off backport is on stable",
        )
    return _land_clean(
        repo, state_fields=waiting, selector=url or pr_url or name, head=head, hold=hold,
    )


def _open_cherry_pick(repo: Path, item: dict, main: str, branch: str) -> Backport:
    onto = stable_rev(repo)
    if not onto:
        return Backport(
            state="marked", main_commit=main, branch=branch, write=False,
            reason="stable is not in this clone",
        )
    if not main:
        return Backport(
            state="marked", branch=branch, write=False,
            reason="no main squash commit to cherry-pick",
        )
    sha, how = cherry_pick_onto(repo, main, onto)
    if how == "conflict":
        # The builder's seat is this branch, cut from stable. Leaving it
        # uncreated is how the next spawn checked out main and opened a PR
        # there, which the merger will not land while the main receipt stands.
        _point_branch(repo, branch, onto)
        return Backport(
            state="conflict", main_commit=main, branch=branch, needs_signoff=True,
            reopen=True,
            reason="cherry-pick onto stable conflicted; a builder resolves it",
        )
    if how == "already":
        return Backport(
            state="on_stable", main_commit=main, stable_commit=sha or onto,
            branch=branch, reason="the change is already on stable",
        )
    if how:
        return Backport(
            state="marked", main_commit=main, branch=branch, write=False, reason=how,
        )
    matched = patch_ids_match(repo, main, sha)
    if matched is None:
        return Backport(
            state="marked", main_commit=main, stable_commit=sha, branch=branch,
            write=False,
            reason="could not compare the cherry-pick diff to the merged change",
        )
    item_id = str(item.get("id") or "")
    _point_branch(repo, branch, sha)
    opened = propose(
        repo, branch, STABLE_BRANCH,
        title=f"{item_id}: backport to stable",
        body=_backport_body(item_id, main),
        head=sha,
    )
    if matched is False:
        return Backport(
            state="conflict", pr=opened.url, branch=branch, main_commit=main,
            stable_commit=sha, needs_signoff=True, reopen=True,
            reason="cherry-pick applied but its diff does not match the merged change; "
                   "it needs an independent sign-off",
        )
    if not opened.url:
        return Backport(
            state="marked", main_commit=main, stable_commit=sha, branch=branch,
            write=False, reason=opened.reason or "could not open the stable PR",
        )
    return Backport(
        state="pending", pr=opened.url, branch=branch, main_commit=main,
        stable_commit=sha, reason="cherry-pick applied cleanly; waiting on CI",
    )


def _advance_pending(repo: Path, item: dict, green: set[str], main: str,
                     branch: str, pr_url: str, hold: MergeHold | None) -> Backport:
    pr, err = _load_pr(repo, pr_url)
    if pr is None:
        return Backport(
            state="pending", pr=pr_url, branch=branch, main_commit=main, write=False,
            reason=err or "stable PR not readable",
        )
    head = str(pr.get("headRefOid") or "")
    url = str(pr.get("url") or pr_url)
    name = str(pr.get("headRefName") or branch)
    state = str(pr.get("state") or "").upper()
    matched = patch_ids_match(repo, main, head) if head else None
    if matched is None:
        return Backport(
            state="pending", pr=url, branch=name, main_commit=main, stable_commit=head,
            write=False, reason="could not compare the stable diff to the merged change",
        )
    if matched is False:
        return Backport(
            state="conflict", pr=url, branch=name, main_commit=main, stable_commit=head,
            needs_signoff=True, reopen=True,
            reason="stable PR diff does not match the merged change",
        )
    if state == "MERGED":
        return Backport(
            state="on_stable", pr=url, branch=name, main_commit=main,
            stable_commit=_merge_commit(pr) or head,
            reason="stable PR merged",
        )
    if not _is_green(green, head):
        return Backport(
            state="pending", pr=url, branch=name, main_commit=main, stable_commit=head,
            write=False, reason="waiting on CI",
        )
    current = Backport(
        state="pending", pr=url, branch=name, main_commit=main, stable_commit=head,
    )
    return _land_clean(repo, state_fields=current, selector=url or name, head=head, hold=hold)


def advance_backport(repo: Path, item: dict, *, green: set[str],
                     main_commit: str = "", hold: MergeHold | None = None) -> Backport | None:
    """Move one marked item toward `stable`. None when it is not a backport.

    A clean cherry-pick whose patch-id matches the squash is opened against
    `stable` and merged once `green` contains that head — the sign-off on main
    covers the content. A conflict, or a diff that does not match, sets
    `reopen` so the same item goes back to a builder and that PR needs its own
    sign-off. `stable` missing from this clone is a hold, not a success.
    """
    if not marked_for_stable(item):
        return None
    column = _column(item)
    state = str(column.get("state") or "marked")
    if state == "on_stable":
        return None
    item_id = str(item.get("id") or "")
    main = (main_commit or str(column.get("main_commit") or "") or main_squash(item)).strip()
    branch = str(column.get("branch") or "") or backport_branch(item_id)
    pr_url = str(column.get("pr") or "")
    if state == "conflict":
        return _finish_signed(repo, item, green, main, branch, pr_url, hold)
    if state == "pending" and pr_url:
        return _advance_pending(repo, item, green, main, branch, pr_url, hold)
    return _open_cherry_pick(repo, item, main, branch)
