"""Seeded-defect review tasks (GRPH-P98 section 8).

A review task hands a reviewer a ref to review against its brief: the planted-defect ref
(`expect=bounce`) or the clean ref (`expect=sign_off`). The reviewer's verdict is recorded
as the task's outcome and scored against `expect` by `score.score_run`.

Before a reviewer runs, the task is validated: the planted ref must make its check red and
the clean ref must leave it green. A task that fails that is `harness_error`, never a verdict.
"""

from __future__ import annotations

import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import validate as validate_mod
from . import harvest as harvest_mod
from .harvest import Candidate, Dropped
from .score import REVIEW_NON_VERDICTS, REVIEW_VERDICTS, TaskOutcome
from .suite import Check, Task

MUTATION_NOT_APPLICABLE = "mutation_not_applicable"
DEFECT_REF_PREFIX = "refs/gbfleet-bench"

#: A reviewer adapter: given the task, returns "bounce", "sign_off", or a non-verdict
#: outcome (`never_registered`, `timed_out`, `no_verdict`). Raising is `harness_error`.
Reviewer = Callable[[Task], str]


@dataclass
class ReviewResult:
    task_id: str
    outcome: str
    detail: str = ""
    wall_seconds: float | None = None


def preflight(repo: Path, task: Task) -> validate_mod.Verdict:
    """The same discrimination check `bench validate` runs, before the child does."""
    return validate_mod._review(Path(repo), task)  # noqa: SLF001 - shared rule, one source


def run_review_task(task: Task, *, repo: Path, reviewer: Reviewer,
                    clock: Callable[[], float] = time.monotonic) -> ReviewResult:
    started = clock()
    if task.kind != "review":
        return ReviewResult(task.id, "harness_error", "not a review task")
    verdict = preflight(repo, task)
    if not verdict.ok:
        return ReviewResult(task.id, "harness_error", f"preflight {verdict.line()}"[:200],
                            wall_seconds=clock() - started)
    try:
        outcome = reviewer(task)
    except Exception as exc:  # noqa: BLE001 - a plumbing failure is an outcome, not a crash
        return ReviewResult(task.id, "harness_error", str(exc)[:200], wall_seconds=clock() - started)
    if outcome not in REVIEW_VERDICTS + REVIEW_NON_VERDICTS:
        return ReviewResult(task.id, "harness_error", f"unknown reviewer outcome {outcome!r}",
                            wall_seconds=clock() - started)
    return ReviewResult(task.id, outcome, wall_seconds=clock() - started)


def to_outcomes(tasks: list[Task], results: list[ReviewResult]) -> list[TaskOutcome]:
    by_id = {t.id: t for t in tasks}
    return [TaskOutcome(r.task_id, "review", by_id[r.task_id].capabilities, r.outcome,
                        expect=by_id[r.task_id].expect, wall_seconds=r.wall_seconds)
            for r in results]


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(path), *args], check=False, capture_output=True, text=True)


def apply_mutation(repo: Path, base_ref: str, name: str, mutation: dict) -> str | None:
    """Commit `mutation` (`{"path", "old", "new"}`: replace the one occurrence of `old`) on
    top of `base_ref` and return the commit sha, or None when it cannot be applied mechanically."""
    path, old, new = (mutation or {}).get("path"), (mutation or {}).get("old"), (mutation or {}).get("new")
    if not all(isinstance(v, str) for v in (path, old, new)) or not path or not old or old == new:
        return None
    if Path(path).is_absolute() or ".." in Path(path).parts:
        return None
    with tempfile.TemporaryDirectory(prefix="gbfleet-bench-mut-") as tmp:
        tree = Path(tmp) / "tree"
        if _git(repo, "worktree", "add", "--detach", str(tree), base_ref).returncode != 0:
            return None
        try:
            target = tree / path
            if not target.is_file():
                return None
            text = target.read_text(encoding="utf-8", errors="surrogateescape")
            if text.count(old) != 1:
                return None
            target.write_text(text.replace(old, new), encoding="utf-8", errors="surrogateescape")
            ident = ["-c", "user.name=gbfleet", "-c", "user.email=gbfleet@localhost"]
            if _git(tree, "add", "--", path).returncode != 0:
                return None
            if _git(tree, *ident, "commit", "-q", "-m", f"bench: planted defect {name}").returncode != 0:
                return None
            sha = _git(tree, "rev-parse", "HEAD").stdout.strip()
            # Keep the commit reachable once the throwaway worktree is gone.
            if _git(repo, "update-ref", f"{DEFECT_REF_PREFIX}/{name}", sha).returncode != 0:
                return None
            return sha
        finally:
            _git(repo, "worktree", "remove", "--force", str(tree))


def propose_review_tasks(repo: Path, candidates: list[Candidate], mutations: dict[str, dict],
                         capability: str = "F2") -> tuple[list[dict], list[Dropped]]:
    """Review-task bodies for candidates whose item has a red sabotage `mutation` (keyed by
    item id). The mutation applied to the merge is the planted defect; the merge is the clean
    branch. One that can't be applied mechanically is dropped as `mutation_not_applicable`."""
    tasks: list[dict] = []
    dropped: list[Dropped] = []
    for c in candidates:
        if not c.sabotage or c.item not in mutations:
            continue
        sha = apply_mutation(Path(repo), c.merge_sha, f"{c.id}-defect", mutations[c.item])
        if sha is None:
            dropped.append(Dropped(c.merge_sha, MUTATION_NOT_APPLICABLE, c.title))
            continue
        base = {
            "kind": "review", "base_sha": c.base_sha, "title": c.title[:256],
            "description": c.title + (f" ({c.item})" if c.item else ""),
            "acceptance": [], "touchpoints": c.touchpoints, "capabilities": [capability],
            "size_band": "S", "check": {"command": c.command, "tests": c.tests},
        }
        tasks.append({**base, "id": f"{c.id}-defect", "expect": "bounce", "ref": sha})
        tasks.append({**base, "id": f"{c.id}-clean", "expect": "sign_off", "ref": c.merge_sha})
    return _unique_review_tasks(tasks), dropped


# --- review tasks from our own send-backs (GRPH-3704) ----------------------------------------


NEUTRAL_TITLE = "Review this change"


def _resolve(repo: Path, ref: str) -> str | None:
    done = _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


#: Where a commit fetched for the bench is kept reachable: a private namespace, so the user's
#: branches, tags and working tree are never touched (GRPH-3725).
FETCHED_REF_PREFIX = "refs/gbfleet-bench/fetched"
FETCH_TIMEOUT_SECONDS = 120


def _fetch(repo: Path, *args: str) -> bool:
    try:
        done = subprocess.run(["git", "-C", str(repo), "fetch", "-q", "--no-tags", *args],
                              check=False, capture_output=True, text=True,
                              timeout=FETCH_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def fetch_commit(repo: Path, sha: str, pr_number: int | None = None) -> str | None:
    """Make `sha` readable in `repo`, fetching it when the clone lacks it, and return the full
    sha (None when it still cannot be read). Tried in order: the pull request's own ref
    (`refs/pull/N/head`), then the sha itself. Either lands in `refs/gbfleet-bench/fetched/`,
    never in a branch, so the current branch and working tree stay as they were."""
    repo = Path(repo)
    found = _resolve(repo, sha) if sha else None
    if found or not sha or not all(c in "0123456789abcdefABCDEF" for c in sha):
        return found
    private = f"{FETCHED_REF_PREFIX}/{sha}"
    if pr_number:
        _fetch(repo, "origin", f"+refs/pull/{int(pr_number)}/head:{FETCHED_REF_PREFIX}/pr-{int(pr_number)}")
        found = _resolve(repo, sha)
        if found:
            _git(repo, "update-ref", private, found)
            return found
    if _fetch(repo, "origin", f"+{sha}:{private}"):
        return _resolve(repo, sha)
    return None


def ensure_task_commits(repo: Path, task: Task) -> str | None:
    """Fetch a suite task's `base_sha` and `ref` when the clone lacks them. None when both are
    readable, else the reason: the bench machine is often not the one that harvested."""
    for name, sha in (("base_sha", task.base_sha), ("ref", task.ref)):
        if sha and fetch_commit(repo, sha) is None:
            return f"cannot fetch {name} {sha[:10]} into this clone"
    return None


def _ticket_prefix(item: str) -> str:
    """The prefix of a rendered ticket id (`GRPH-77` → `GRPH`), else empty."""
    import re

    m = re.fullmatch(r"([A-Z][A-Z0-9]{0,15})-\d+", item or "")
    return m.group(1) if m else ""


def scrub_words(text: str, *, item: str = "", pr_number: int | None = None) -> str:
    """`text` without the ticket's id or its pull request number, so a reviewer cannot look
    the answer up from the task's words. Only ids with this ticket's prefix count as ticket
    ids: `UTF-8`, `SHA-256`, `ISO-8601` and `RFC-3339` stay. Line breaks stay as written."""
    import re

    if item:
        text = text.replace(item, "")
    prefix = _ticket_prefix(item)
    if prefix:
        text = re.sub(rf"\b{re.escape(prefix)}-\d+\b", "", text)
    if pr_number:
        text = re.sub(rf"(?:pull/|pulls/|merge_requests/|#|\bPR\s*#?\s*|\bpull request\s*#?\s*){int(pr_number)}\b",
                      "", text, flags=re.I)
    return text


def _trunk(repo: Path, pair: dict) -> str | None:
    """The trunk the branch was cut from: the pair's own `trunk`, else origin/main, main, master."""
    for name in ([str(pair["trunk"])] if pair.get("trunk") else []) + ["origin/main", "main", "master"]:
        sha = _resolve(repo, name)
        if sha:
            return sha
    return None


def _work_base(repo: Path, trunk: str | None, ref: str) -> str | None:
    """The trunk commit `ref`'s work was cut from (the newest trunk commit it contains, so
    trunk merged into the branch is part of the base, not of the change). None when `ref` is
    on trunk itself or shares no history with it, so there is no work to review."""
    if trunk is None:
        return None
    done = _git(repo, "merge-base", trunk, ref)
    base = done.stdout.strip()
    if done.returncode != 0 or not base or base == ref:
        return None
    if _git(repo, "diff", "--quiet", base, ref).returncode == 0:
        return None
    return base


#: The leaf each side of a pair counts for: the sent-back task is F1, the signed-off one F2.
PAIR_CAPABILITIES = {"bounce": "F1", "sign_off": "F2"}


def _spec_words(pair: dict, title: str) -> tuple[str, list[str]]:
    """The ticket's description and acceptance for both tasks of a pair, with its id and pull
    request number removed. `description` may hold the `## Acceptance` section (the server's
    raw text); it is split the way `bench adopt` splits an item."""
    item, pr = str(pair.get("item") or ""), pair.get("pr_number")
    spec = harvest_mod.spec_from_item({"description": str(pair.get("description") or "")})
    description = spec["description"] if spec else ""
    acceptance = [str(a) for a in (pair.get("acceptance") or spec and spec["acceptance"] or [])]
    clean = lambda t: scrub_words(t, item=item, pr_number=pr)  # noqa: E731
    words = clean(description) if description.strip() else title
    return words, [c for c in (clean(a) for a in acceptance) if c.strip()]


def harvest_sendbacks(repo: Path, pairs: list[dict], *, runs: int = harvest_mod.RUNS,
                      capability: str | None = None,
                      commands: dict[str, str] | None = None) -> tuple[list[dict], list[Dropped]]:
    """Review-task bodies from `pairs` of `{"sent_back", "signed_off", "title"?, "item"?}`: a
    commit a reviewer sent back and the later commit that fixed it. A pair is kept only when
    the tests the fix changed are red on the sent-back commit and green on the signed-off one.
    Kept, it is two tasks: the sent-back commit expects a bounce, the signed-off one a sign_off.
    A dropped pair carries its reason (`unknown_commit`, `not_a_fix`, `no_tests`, `flaky`,
    `green_at_parent`, `red_at_merge`, `base_not_found`, or an inconclusive outcome from the
    check). Each task's `base_sha` is the trunk commit its work was cut from, so the diff
    `base_sha..ref` is the whole change and holds no trunk change. The tasks' words are the
    pair's `title` (or a neutral one) and never the fix's commit message."""
    repo = Path(repo)
    tasks: list[dict] = []
    dropped: list[Dropped] = []
    for pair in pairs:
        raw_bad, raw_good = str(pair.get("sent_back") or ""), str(pair.get("signed_off") or "")
        title = " ".join(scrub_words(str(pair.get("title") or ""), item=str(pair.get("item") or ""),
                                     pr_number=pair.get("pr_number") if isinstance(pair.get("pr_number"), int) else None).split())
        pr_number = pair.get("pr_number") if isinstance(pair.get("pr_number"), int) else None
        bad = fetch_commit(repo, raw_bad, pr_number) if raw_bad else None
        good = fetch_commit(repo, raw_good, pr_number) if raw_good else None
        if bad is None or good is None:
            missing = raw_bad if bad is None else raw_good
            dropped.append(Dropped(raw_bad or raw_good, "unknown_commit", title,
                                   f"cannot read {missing!r}"))
            continue
        if bad == good or _git(repo, "merge-base", "--is-ancestor", bad, good).returncode != 0:
            dropped.append(Dropped(bad, "not_a_fix", title,
                                   "the signed-off commit does not build on the sent-back one"))
            continue
        trunk = _trunk(repo, pair)
        bases = {bad: _work_base(repo, trunk, bad), good: _work_base(repo, trunk, good)}
        if bases[bad] is None or bases[good] is None:
            dropped.append(Dropped(bad, "base_not_found", title,
                                   "no trunk commit the work was cut from, or nothing differs from it"))
            continue
        if not title:
            title = NEUTRAL_TITLE
        # bad..good includes files a merge of trunk brought in. Keep only tests the
        # signed-off work itself changed versus its trunk base, so a trunk test that
        # is red on the sent-back commit cannot stand in for the fix's own check.
        changed = _git(repo, "diff", "--name-only", "--diff-filter=AM", bad, good).stdout.splitlines()
        own = set(_git(repo, "diff", "--name-only", bases[good], good).stdout.splitlines())
        test_files = [p for p in changed if p in own and harvest_mod.is_test_path(p)]
        if not test_files:
            dropped.append(Dropped(bad, "no_tests", title))
            continue
        cmd, files = harvest_mod.command_for(repo, test_files)
        if commands:
            cmd = commands.get("py" if cmd == harvest_mod.PY_COMMAND else "js", cmd)
        if not files:
            dropped.append(Dropped(bad, "no_tests", title, "no runnable test files"))
            continue
        parts = validate_mod.split_by_component(repo, Check(cmd, tuple(files)))
        drop = harvest_mod._judge(repo, bad, good, parts, runs)  # noqa: SLF001 - one red-then-green rule
        if drop:
            dropped.append(Dropped(bad, drop[0], title, drop[1]))
            continue
        words, acceptance = _spec_words(pair, title)
        for ref, expect in ((bad, "bounce"), (good, "sign_off")):
            names = _git(repo, "diff", "--name-only", bases[ref], ref).stdout.splitlines()
            tasks.append({
                "kind": "review", "base_sha": bases[ref], "title": title[:256],
                "description": words,
                "acceptance": acceptance, "touchpoints": [p for p in names if not harvest_mod.is_test_path(p)],
                "capabilities": [capability or PAIR_CAPABILITIES[expect]], "size_band": "S",
                "pair": f"{bad[:10]}-{good[:10]}",
                "check": {"command": cmd, "tests": files},
                "id": f"r-{ref[:10]}", "expect": expect, "ref": ref,
            })
    return _unique_review_tasks(tasks), dropped


def pair_keys(row: dict) -> list[str]:
    """Every pair this saved task belongs to. A shared sign-off lists each send-back's pair."""
    keys: list[str] = []
    for raw in [row.get("pair"), *(row.get("pairs") or [])]:
        key = str(raw) if raw else ""
        if key and key not in keys:
            keys.append(key)
    return keys


def _unique_review_tasks(tasks: list[dict]) -> list[dict]:
    """One saved task per id. A ticket sent back more than once shares one signed-off commit,
    so that commit is one task belonging to every pair."""
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for task in tasks:
        tid = str(task["id"])
        if tid not in by_id:
            row = dict(task)
            row["pairs"] = pair_keys(row)
            by_id[tid] = row
            order.append(tid)
            continue
        held = by_id[tid]
        for key in pair_keys(task):
            if key not in held["pairs"]:
                held["pairs"].append(key)
    return [by_id[i] for i in order]


# --- a review task on a live run (GRPH-1874) -------------------------------------------------

#: The pull-request url a bench review item names. The server's `open_run` refuses a review
#: task without one, because `claim_review` withholds a branch with no linked PR
#: (`pr_unlinked`). A seeded-defect ref lives in a local fixture repo and has no PR, so the run
#: names one under `.invalid` (RFC 2606): it matches the PR shape and can never resolve.
BENCH_PR_URL = "https://bench.gbfleet.invalid/{suite}/pull/{task}"

#: The note `sign_off` leaves on an item when a gate refuses `done` (`items.record_refusal`).
REFUSED_AT_DONE = "refused at `done` ("


def bench_pr(suite_id: str, task_id: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in f"{suite_id}") or "suite"
    return BENCH_PR_URL.format(suite=safe, task="".join(
        c if c.isalnum() or c in "-_." else "-" for c in task_id))


def review_description(task: Task) -> str:
    """The scratch item's brief: the task's own words plus where the change is."""
    where = (f"The change under review is `{task.ref}` in your worktree's repository. Read it "
             f"with `git diff {task.base_sha}..{task.ref}`"
             + (f" (it touches {', '.join(task.touchpoints)})" if task.touchpoints else "")
             + ". Sign off if it is correct; bounce with a reason if it is not.")
    return f"{task.description.strip()}\n\n{where}" if task.description.strip() else where


def verdict_of(item: dict) -> tuple[str, str]:
    """The reviewer's verdict on one scratch item, as (outcome, detail).

    `done` is a sign_off. A `bounce` sends the item to `next` and CLEARS `reviewed_by`, so
    the bounce is read off `bounce_reason`, never off `reviewed_by`. An item still in review
    with a refused `done` is a sign_off a server gate refused. The bench's PR is synthetic and
    has no CI, so the PR gates refuse every bench sign_off. That refusal is the harness's
    doing, not the reviewer's: the verdict was sign_off, and the refusal rides in `detail`.
    Anything else is `no_verdict`.
    """
    status = str(item.get("status") or "")
    if status == "done":
        return "sign_off", ""
    if status != "review" and str(item.get("bounce_reason") or "").strip():
        return "bounce", ""
    refusals = [str(e.get("detail") or "") for e in item.get("evidence") or []
                if isinstance(e, dict) and str(e.get("detail") or "").startswith(REFUSED_AT_DONE)]
    if status == "review" and refusals:
        return "sign_off", f"sign_off refused by the server: {refusals[-1][:160]}"
    return "no_verdict", f"item left in {status or 'an unknown state'} with no verdict"
