"""Pull GitHub CI results onto a box the internet cannot reach (GRPH-1822).

A ledger behind NAT never receives the push CI uses to post `suite_green`, so
an item with a linked pull request can never reach `done`. This loop reads
`GET /repos/{owner}/{repo}/commits/{sha}/check-runs` and writes the attestation
itself. Nothing accepts an inbound callback, and no key is minted: the `gate`
scope is enforced at the HTTP boundary, and this process is that authority.

Check-runs is not a route every token can read. GitHub offers no Checks
permission on a fine-grained personal access token, so one answers 403 with
`x-accepted-github-permissions: checks=read` no matter what it was granted, and
the only token that reads it is a classic one with `repo` — write access to
every private repo the owner has (GRPH-1921). So a 403 that is not a rate limit
falls through to `GET /actions/runs?head_sha={sha}` and each run's `/jobs`,
which Actions: Read does cover. Both routes write the same attestation under the
same adapter; a 403 on both names the missing permission rather than going quiet.

A pull request whose head the server was never told is polled all the same
(GRPH-1925): `_head` answers "" for it, so the loop asks GitHub instead of
dropping the item. `GET /pulls/{n}` answers `head.sha` and wants Pull requests:
Read, which a fine-grained token need not have, so a 403 or a 404 there falls
through to `GET /actions/runs?event=pull_request` and the newest run whose
`pull_requests[]` lists that PR number — Actions: Read covers that route too.
The head is looked up again on every poll gap, so a push after a red run is
seen. A head that cannot be found is a sentence naming the PR it was looking
for, on the done refusal and on `/health`: an item the loop will never poll must
not read as one waiting for CI.

The entries a head shows are not the entries it owes (GRPH-3031): a small workflow
can finish before the main one has created a job, and the head then shows one
completed check-run. So a pass is written only after `_owed` has read what is
missing — the base branch's required checks, each of which has to be present and
finished, and the head's workflow runs, each of which has to have completed.

Zero check-runs is not a green suite. A missing token, a 401 and a 404 are
not silence — `last_error` is what `/health` reports, and `refusal_clause` is
what the done gate appends. A head is polled at most every 60 seconds, less
often when `ci_pull_seconds` is higher, and not at all once a pass is on the
item. A failure is not that answer: GitHub re-runs the same head, and the
later attempt is polled on the same gap until one of them passes.

A pull request GitHub refuses (a 403 that is not a rate limit, a 404, a 410 or a 451) is asked
about less often each time (GRPH-3144): an hour after the first refusal, then twice as long
after each one, at most a day (`_Waits`). Those waits are stored, so a restart, another worker
or a new leader keeps them (GRPH-3383). A new head, pull request or branch on the item, or a
changed token or installation for the repository, makes it due again at once. The stored
sentence stays while it waits, and names the pull request without a query string or fragment.

A pull request merged outside the drain (GRPH-3035) is learned here too: `_poll_merges`
asks `GET /pulls/{n}` for done items whose `waiting_to_merge` row is still open, at most
`MERGE_READS_PER_PASS` requests a pass, under the same token and the same rate-limit
backoff. The item never asked goes first, then the one asked longest ago (`_merge_queue`),
so rows that never resolve do not keep the reads from the rows behind them; an item that
costs no request (no token, not a GitHub PR) is noted without spending one. A merged or closed PR becomes a `forge:` note on the item, which ends
the stage at GitHub's time (`flow_stages.forge_outcome`); it is not a drain merge receipt.
A PR GitHub would not show is stored as a `merge/{item}` note naming why, and the Flow page
leaves that item's waiting time out and counts it.

The loop runs in the leader process. `/health` and the done refusal run on
whichever worker the request hits, and a module global is true in one process
of N (`leader.leader_lock_held` can say "not this worker" and cannot carry the
sentence). The sentences live in `ci_pull_notes`. Poll timing stays in this
process: only the leader polls, and a successor that takes the lock starts
from a fresh clock.
"""
# area: cloud
from __future__ import annotations

import json
import hashlib
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Callable
from urllib.parse import quote, urljoin, urlsplit

import httpx
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (CiPullNote, FlowCiJob, FlowStage, Installation, InstallationGrant, Item,
                        Project, utcnow)
from app.services import flow_ci
from app.services import flow_stages as fs
from app.services import items as items_svc

logger = logging.getLogger("graphban.ci_pull")

ADAPTER = "github-checks"
#: Planner's floor. `ci_pull_seconds` may only make the loop slower or turn it off.
POLL_FLOOR_SECONDS = 60
MAX_PAGES = 10
_PAGE_SIZE = 100
_FETCH_TIMEOUT = 10.0
_GH_PR = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)",
    re.IGNORECASE,
)
_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")
#: GRPH-2871. A pull request on Cursor Origin: `cursor.com/codebase/{owner}/{repo}/pull/{n}`.
_ORIGIN_PR = re.compile(
    r"https?://(?:www\.)?cursor\.com/(?:codebase/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pulls?/(\d+)",
    re.IGNORECASE,
)
#: The host a normalized `repo_url` names when the repository lives on Cursor Origin.
ORIGIN_HOST = "cursor.com"
#: Drains and this loop call Origin here for pull requests, commits and checks (GRPH-P136).
ORIGIN_API = "https://api.cursor.com/v1/origin"
ORIGIN_ADAPTER = "origin-checks"
#: GRPH-2862. The adapter a `suite_green` read from GitLab pipelines is written under.
GITLAB_ADAPTER = "gitlab"
#: Conclusions that are a finished red run. `startup_failure` is GitHub's name for
#: a job that died before it could report `failure`; leaving it out would record
#: that job as a pass.
FAIL_CONCLUSIONS = frozenset({
    "failure", "cancelled", "timed_out", "action_required", "startup_failure",
})

_lock = threading.Lock()
#: Poll clock for THIS process. The leader is the only writer; a new leader
#: starts from zero, which polls early rather than waiting out a dead clock.
_backoff_until = 0.0
_next_poll: dict[str, float] = {}
#: One row, not a sentence about a head. Missing row: no pass has finished.
#: A row whose body is "" : the last pass read what it needed. Those two are
#: different, and an empty string must not be the only answer.
LAST_ERROR_KEY = "__last_error__"
_UNREADABLE = "the box could not read the stored CI pull observation"
#: Rows for a pull request whose head the loop could not find (GRPH-1925). They
#: carry no commit, so they are keyed by the PR and not by a head, and
#: `refusal_clause` reads them for an item that has no head of its own to match.
PULL_KEY_PREFIX = "pull/"
HEAD_NOT_FOUND = "the box could not find the pull request's head commit"
#: GRPH-3036. A head whose `suite_green` the project's own workflow posted through the CI gate
#: is answered before this loop looks, so the verdict read never happens and neither does the
#: timing store riding on it. Such heads get a timing-only read: at most this many per pass,
#: once per head, never writing an attestation.
TIMING_PER_PASS = 10
#: How long after `done` an answered head is still owed its timing read.
TIMING_DONE_WINDOW = timedelta(days=2)
#: Poll keys of the timing read, apart from the verdict read's `owner/repo@sha`.
TIMING_KEY_PREFIX = "timing:"
#: Timing keys read to a finished run that left nothing to store (no jobs at all). This
#: process only: they are not asked again until a restart.
_timing_settled: set[str] = set()
#: GRPH-3144. Seconds before a pull request GitHub refused is asked about again, doubled by
#: each further refusal up to the day. The first wait is an hour because one look costs two
#: requests (the pull request, then its branch's workflow runs).
REFUSED_FIRST_SECONDS = 3600.0
REFUSED_MAX_SECONDS = 86400.0
#: Answers that mean GitHub will not show this to the token. 410 and 451 are what a deleted or
#: blocked repository answers (GRPH-3383): left out, such a pull request was asked every gap.
REFUSED_STATUSES = (403, 404, 410, 451)
#: Poll key -> its standing refusal. On the first pass, _hydrate restores stored waits
#: so a restart keeps both the remaining delay and the previous wait for backoff.
_refused: dict[str, "_Refusal"] = {}
#: GRPH-3383. The waits are also stored (`CiPullNote` rows keyed `refusal:<poll key>`), so a
#: restart, another worker or a new leader keeps them. This process reads them once.
REFUSAL_KEY_PREFIX = "refusal:"
#: A stored wait nobody refreshed for this long is dropped when they are loaded.
REFUSAL_KEEP = timedelta(days=3)
_hydrated = False


def _wall() -> float:
    """Wall-clock seconds. Waits are stored on this clock; the loop runs on the monotonic one."""
    return time.time()
#: Poll key -> when it last read. One stray 404 on a pull request that was just readable is
#: retried on the poll gap first, not after an hour.
_read_at: dict[str, float] = {}


def last_error() -> str | None:
    """The loop's last error, as stored for every worker.

    None if no pass has finished. "" if the last pass had nothing it could not
    read. A string is why it could not. This process's memory is not the answer:
    a non-leader never ran the loop.
    """
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        row = db.get(CiPullNote, LAST_ERROR_KEY)
    except Exception:  # noqa: BLE001 — health must get a sentence, not a crash
        logger.warning("ci pull observation unreadable", exc_info=True)
        return _UNREADABLE
    finally:
        db.close()
    if row is None:
        return None
    return row.body


def refusal_clause(commits: list[str], db: Session | None = None, *,
                   item=None, evidence=None) -> str:
    """What the done gate should add when this loop has looked at `commits` and
    written no `suite_green`. Empty when it has not looked — the old sentence
    stays the whole refusal.

    An empty `commits` is the item that recorded no head at all, which is the
    item the loop had to find one for; what it could not find is the reason that
    refusal has no attestation (GRPH-1925). Only the notes for pull requests
    `item` itself carries (its recorded PR, and PR urls in its evidence or in
    `evidence`, the receipts arriving with the call) answer it: a note for some
    other item's PR is not this refusal's reason, and an item that carries no PR
    gets no clause at all (GRPH-1944).

    `db` is the caller's session. The note was committed by the leader, so any
    worker's session sees it; reading on the caller's connection is what keeps
    a SQLite write transaction from locking the lookup out.
    """
    wanted = [(c or "").strip() for c in commits if (c or "").strip()]
    pulls = set() if wanted else _carried_pull_keys(item, evidence)
    if not wanted and not pulls:
        return ""
    own = db is None
    if own:
        from app.db import SessionLocal
        db = SessionLocal()
    try:
        rows = db.scalars(
            select(CiPullNote).where(CiPullNote.key != LAST_ERROR_KEY)).all()
    except Exception:  # noqa: BLE001 — silence here is the old missing sentence
        logger.warning("ci pull observation unreadable", exc_info=True)
        return _UNREADABLE
    finally:
        if own and db is not None:
            db.close()
    if not wanted:
        # No head to match a row against, so the rows keyed by this item's own
        # pull requests are the only answer this caller can get.
        return "; ".join(dict.fromkeys(
            row.body for row in rows if row.key in pulls and row.body))
    for row in rows:
        if row.key.startswith(REFUSAL_KEY_PREFIX):
            continue  # a stored wait, not a sentence about a head (GRPH-3383)
        if row.key.startswith(flow_ci.READ_ERROR_PREFIX):
            continue  # a project's timing-read sentence, never a head's (GRPH-3036)
        sha = row.key.rsplit("@", 1)[-1]
        if any(items_svc.same_commit(sha, c) for c in wanted):
            return row.body
    return ""


def _carried_pull_keys(item, evidence=None) -> set[str]:
    """The `_pull_key`s of every GitHub PR `item` carries: its recorded PR and
    the PR urls in its evidence, plus those in `evidence` (incoming receipts)."""
    urls: list[str] = []
    if item is not None:
        urls.append(items_svc.recorded_pr_url(item) or "")
        urls.extend(str(e.get("url") or "") for e in (item.evidence or [])
                    if isinstance(e, dict))
    urls.extend(str(e.get("url") or "") for e in (evidence or []) if isinstance(e, dict))
    keys = set()
    for url in urls:
        match = _GH_PR.search(url)
        if match:
            keys.add(_pull_key(match.group(1), match.group(2), match.group(3)))
        match = _ORIGIN_PR.search(url)
        if match:
            keys.add(_origin_pull_key(match.group(1), match.group(2), match.group(3)))
    return keys


def forget_memory() -> None:
    """A fresh process: everything this one remembers, but not the stored refusal waits."""
    global _backoff_until, _hydrated
    with _lock:
        _backoff_until = 0.0
        _next_poll.clear()
        _origin_backoff.clear()
        _gitlab_backoff.clear()
        _app_tokens.clear()
        _rate_recorded.clear()
        _timing_settled.clear()
        _refused.clear()
        _read_at.clear()
        _hydrated = False


def reset_state() -> None:
    """Forget poll times and the stored sentences. Tests, and a fresh process."""
    forget_memory()
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        db.execute(delete(CiPullNote))
        db.commit()
    finally:
        db.close()


def run_once(db: Session, *, now: float | None = None) -> None:
    """One pass. Never raises: a GitHub fault must not kill the loop.

    `now` is a monotonic clock in seconds. Tests pass it; production uses
    `time.monotonic`, the same clock the poll floor and the backoff are stored on.
    """
    clock = time.monotonic() if now is None else now
    try:
        _poll(db, clock)
    except Exception as exc:  # noqa: BLE001 — silence here is the failure
        logger.warning("ci pull pass failed", exc_info=True)
        try:
            _set_last_error(db, f"the box could not read GitHub checks: {type(exc).__name__}",
                            recover=True)
        except Exception:  # noqa: BLE001 — the pass already failed; storing it must not raise
            logger.warning("ci pull could not store the error", exc_info=True)
    # GRPH-3035. Merges made outside the drain: its own pass, so a fault here leaves the CI
    # verdicts above written, and a fault there does not stop this.
    try:
        _poll_merges(db, clock)
    except Exception:  # noqa: BLE001 — a GitHub fault must not kill the loop
        logger.warning("merge state pass failed", exc_info=True)
        db.rollback()
    # GRPH-3050. Outside items' pull requests: a push after a send-back, and a merge or close
    # before a verdict. Its own pass, for the reason the merge pass gives.
    try:
        _poll_outside(db, clock)
    except Exception:  # noqa: BLE001 — a GitHub fault must not kill the loop
        logger.warning("outside review pass failed", exc_info=True)
        db.rollback()
    # GRPH-3051. Outside-review verdicts whose post to the pull request failed are posted
    # again here; the verdict itself already stands.
    try:
        from app.services import pr_verdict
        pr_verdict.retry_failed(db)
    except Exception:  # noqa: BLE001 — a GitHub fault must not kill the loop
        logger.warning("verdict post retry pass failed", exc_info=True)
        db.rollback()
    # GRPH-2871. Origin heads are their own pass: no GitHub token, backoff or fault
    # holds them, and nothing in it asks GitHub.
    try:
        _poll_origin(db, clock)
    except Exception as exc:  # noqa: BLE001 — silence here is the failure
        logger.warning("origin ci pull pass failed", exc_info=True)
        try:
            _set_last_error(db, f"the box could not read Origin checks: {type(exc).__name__}",
                            recover=True)
        except Exception:  # noqa: BLE001 — the pass already failed; storing it must not raise
            logger.warning("ci pull could not store the error", exc_info=True)
    # GRPH-2862. GitLab heads are their own pass too: pipelines read with the holder's
    # token, never GitHub and never `gh`.
    try:
        _poll_gitlab(db, clock)
    except Exception as exc:  # noqa: BLE001 — silence here is the failure
        logger.warning("gitlab ci pull pass failed", exc_info=True)
        try:
            _set_last_error(db, f"the box could not read GitLab pipelines: "
                                f"{type(exc).__name__}", recover=True)
        except Exception:  # noqa: BLE001 — the pass already failed; storing it must not raise
            logger.warning("ci pull could not store the error", exc_info=True)


def _poll_gap() -> float:
    """Seconds between polls of one head. Never under the floor; `0` still means
    the loop is off, which the caller in `main` honours before it gets here."""
    try:
        configured = float(settings.ci_pull_seconds or 0)
    except (TypeError, ValueError):
        configured = 0.0
    return float(POLL_FLOOR_SECONDS if configured <= 0 else max(POLL_FLOOR_SECONDS, configured))


def _poll(db: Session, clock: float) -> None:
    if clock < _read_backoff():
        return
    candidates, headless = _candidates(db)
    # GRPH-2857. One token per repository, from whoever holds the GitHub key: this box's App
    # mints, an org-held installation is pulled. Resolved at most once per pass per repository.
    holders: dict[tuple[str, str, str], _Holder] = {}

    def holder_for(item, owner: str, repo: str) -> _Holder:
        k = (str(item.project_id or ""), owner.lower(), repo.lower())
        if k not in holders:
            holders[k] = _github_token(db, k[0], owner, repo)
            if holders[k].backoff:
                _set_backoff(clock + holders[k].backoff)
                _record_rate_limit(db, f"app:{k[1]}/{k[2]}", holders[k].rate,
                                   holders[k].backoff)
        return holders[k]

    if not candidates and not headless:
        _set_last_error(db, "")
        _poll_timings(db, clock, holder_for, set())
        return

    problems: list[str] = []
    #: Sentences of what is refused and not asked about this pass: `/health` keeps naming them.
    standing: list[str] = []
    waits = _Waits(db, clock)
    looked = False
    # A PR the server was never told the head of is asked about first, so the
    # head it answers is polled in the same pass rather than the next one. Two
    # items can share one PR, so the lookup is per PR and every item on it gets
    # the head it answered — one call, not one per item.
    found: list[tuple[Item, str, str, str]] = []
    by_pull: dict[str, list[tuple]] = {}
    pull_order: list[str] = []
    for row in headless:
        key = _pull_key(row[1], row[2], row[3])
        if key not in by_pull:
            by_pull[key] = []
            pull_order.append(key)
        by_pull[key].append(row)

    def pull_held(key: str) -> str:
        rows = by_pull[key]
        return waits.held(key, [row[0] for row in rows], rows[0][1], rows[0][2])

    def behind(index: int) -> list[tuple]:
        # A refused pull request that is waiting keeps its own reason: nothing would put it
        # back until it is asked again.
        return [row for later in pull_order[index + 1:] if not pull_held(later)
                for row in by_pull[later]]

    #: The runs listings this pass has read, so pull requests that need the same one share it.
    listings: dict[tuple[str, str], tuple] = {}
    #: `owner/repo@sha` -> the pull requests whose lookup answered that head.
    via: dict[str, list[str]] = {}
    for index, key in enumerate(pull_order):
        rows = by_pull[key]
        item, owner, repo, number, _url = rows[0]
        held = pull_held(key)
        if held:
            standing.append(held)
            continue
        if not _due(key, clock):
            continue
        looked = True
        _mark_polled(key, clock)
        holder = holder_for(item, owner, repo)
        if holder.problem:
            # No token, no call: the unauthenticated budget is never the fallback.
            _blame_pulls(db, rows, holder.problem)
            problems.append(holder.problem)
            if holder.backoff:
                _blame_pulls(db, behind(index), holder.problem)
                _set_last_error(db, problems[0])
                return
            continue
        sha, fault = _lookup_head(owner, repo, number, (item.branch or "").strip(),
                                  holder.token, listings)
        if sha:
            waits.read(key)
            via.setdefault(f"{owner.lower()}/{repo.lower()}@{sha.lower()}", []).append(key)
            # The reason it once had is stale, and a head already answered stays
            # answered whatever it took to find it.
            _clear_observation(db, key)
            for row in rows:
                if not _answered(row[0], sha):
                    found.append((row[0], sha, owner, repo))
            continue
        problem = fault.problem
        if fault.status == 401:
            _forget_holder_token(db, holder)
        if fault.backoff:
            _set_backoff(clock + fault.backoff)
            _record_rate_limit(db, holder.key or _LEGACY, fault.rate, fault.backoff)
        if fault.refused:
            waits.refuse(key, [row[0] for row in rows], owner, repo, problem,
                         soon=fault.unlisted and any(_just_linked(row[0]) for row in rows))
        _blame_pulls(db, rows, problem)
        problems.append(problem)
        if fault.backoff or (fault.stop and holder.key == _LEGACY):
            # A spent budget, or the one box-wide token rejected, answers the same for every
            # PR still waiting: they get the sentence, and none of them the call. A holder's
            # 401 is that repository's token, so other repositories are still asked.
            _blame_pulls(db, behind(index), problem)
            _set_last_error(db, problems[0])
            return
    candidates = candidates + found

    groups: dict[str, list[tuple[Item, str]]] = {}
    order: list[str] = []
    repos: dict[str, tuple[str, str, str]] = {}
    for item, exact, owner, repo in candidates:
        key = f"{owner.lower()}/{repo.lower()}@{exact.lower()}"
        if key not in groups:
            groups[key] = []
            order.append(key)
            repos[key] = (owner, repo, exact.lower())
        groups[key].append((item, exact))

    def head_held(key: str) -> str:
        return waits.held(key, [item for item, _ in groups[key]], *repos[key][:2])

    def hold_lookups(key: str, problem: str) -> None:
        # Looking the head up again is a request too, and it only leads back to this head.
        for pull in via.get(key, ()):
            waits.follow(pull, key, [row[0] for row in by_pull[pull]], *repos[key][:2])
            _blame_pulls(db, by_pull[pull], problem)

    stopped: set[str] = set()
    #: Base branch -> its required checks, read once per pass whatever the number of heads.
    required: dict[tuple[str, str, str], tuple[list[str] | None, _Fetched | None]] = {}
    for key in order:
        held = head_held(key)
        if held:
            standing.append(held)
            _note_read(db, [item for item, _ in groups[key]], held)
            hold_lookups(key, held)
            continue
        if not _due(key, clock):
            continue
        looked = True
        owner, repo, sha = repos[key]
        holder = holder_for(groups[key][0][0], owner, repo)
        if holder.key in stopped:
            continue
        if holder.problem:
            _mark_polled(key, clock)
            _blame_groups(db, {key: groups[key]}, holder.problem)
            _note_read(db, [item for item, _ in groups[key]], holder.problem)
            problems.append(holder.problem)
            if holder.backoff:
                break
            continue
        fetched = _fetch(owner, repo, sha, holder.token)
        _mark_polled(key, clock)
        verdict = None
        if fetched.refused:
            waits.refuse(key, [item for item, _ in groups[key]], owner, repo, fetched.problem)
            hold_lookups(key, fetched.problem)
        if not fetched.problem:
            waits.read(key)
            verdict = judge(fetched.runs or [], noun=fetched.noun, one=fetched.one,
                            run_ref=fetched.run_ref)
            if verdict.kind == "pass":
                owed, fault = _owed(db, owner, repo, sha, holder.token, fetched,
                                    [item for item, _ in groups[key]], required)
                if fault is not None:
                    # What the head owes is part of the read: its fault is this head's.
                    fetched = fault
                elif owed is not None:
                    verdict = owed
        if fetched.backoff:
            _set_backoff(clock + fetched.backoff)
            _record_rate_limit(db, holder.key or _LEGACY, fetched.rate, fetched.backoff)
        if fetched.problem:
            # A 401 is the token, so every head still waiting on that token gets the
            # same sentence. Heads already attested in this pass are left alone.
            if fetched.stop:
                _forget_holder_token(db, holder)
                stopped.add(holder.key)
                seen = False
                targets = {}
                for later in order:
                    if later == key:
                        seen = True
                    if seen and not head_held(later) and holder_for(groups[later][0][0], *repos[later][:2]).key \
                            == holder.key:
                        targets[later] = groups[later]
            else:
                targets = {key: groups[key]}
            _blame_groups(db, targets, fetched.problem)
            _note_read(db, [item for later in targets.values() for item, _ in later],
                       fetched.problem)
            problems.append(fetched.problem)
            if fetched.backoff:
                break
            continue
        _note_read(db, [item for item, _ in groups[key]], "")
        if verdict.kind in ("pass", "fail"):
            for item, exact in groups[key]:
                _store_timings(db, item, exact, fetched.runs)
                _write(db, item, exact, verdict)
            _clear_observation(db, key)
        else:
            _blame_groups(db, {key: groups[key]}, verdict.sentence)
    if looked:
        _set_last_error(db, next(iter(problems + standing), ""))
    _poll_timings(db, clock, holder_for, stopped)


def _note_read(db: Session, items, text: str) -> None:
    """What the Flow page says about each project's CI read (GRPH-3036): the sentence, or ""
    once a read succeeded. Never in the way of the gate."""
    try:
        for project_id in dict.fromkeys(str(i.project_id or "") for i in items):
            flow_ci.note_read_error(db, project_id, text)
    except Exception:  # noqa: BLE001 - a Flow sentence must never cost a verdict
        db.rollback()
        logger.warning("ci_pull: could not note the CI read outcome", exc_info=True)


def _timing_candidates(db: Session) -> list[tuple[Item, str, str, str]]:
    """Heads already answered by a passing `suite_green` whose CI timings were never stored
    (GRPH-3036): `(item, head, owner, repo)`, newest first.

    Review items, and items done within `TIMING_DONE_WINDOW` — a workflow that posts its own
    verdict lets the item be signed off before this loop ever looks. GitHub only, the same
    filters as `_candidates`.
    """
    cutoff = utcnow() - TIMING_DONE_WINDOW
    rows = db.scalars(select(Item).where(or_(
        Item.status == "review", and_(Item.status == "done", Item.done_at >= cutoff)))
        .order_by(Item.updated_at.desc())).all()
    if not rows:
        return []
    origin = _origin_projects(db, {item.project_id for item in rows})
    projects: dict[str, str] = {}
    out: list[tuple[Item, str, str, str]] = []
    for item in rows:
        if item.project_id in origin:
            continue
        match = _GH_PR.search(_pull_url(item) or "")
        if match is None:
            continue
        sha = _head(item)
        if not sha or not _answered(item, sha):
            continue
        if origin_repo(db, item, projects):
            continue
        out.append((item, sha, match.group(1), match.group(2)))
    if not out:
        return []
    have = set(db.execute(select(FlowCiJob.item_id, FlowCiJob.head_commit).where(
        FlowCiJob.item_id.in_({item.id for item, *_ in out}))).all())
    return [row for row in out if (row[0].id, row[1]) not in have]


def _poll_timings(db: Session, clock: float, holder_for, stopped: set) -> None:
    """Read the CI timings of answered heads (GRPH-3036). Timing only.

    At most `TIMING_PER_PASS` reads a pass, each head on the poll gap. A finished run is
    stored once; a head still running is read again after the gap and stored when it is
    done. Nothing here writes an attestation or touches an item's status or evidence, and
    nothing here writes the done gate's sentences: a read that cannot be made is noted only
    for the Flow page, naming the missing permission or token.
    """
    if clock < _read_backoff():
        return
    try:
        candidates = _timing_candidates(db)
    except Exception:  # noqa: BLE001 - the verdict pass already ran; this must not undo it
        db.rollback()
        logger.warning("ci_pull: could not list heads owed a timing read", exc_info=True)
        return
    groups: dict[str, list[tuple[Item, str]]] = {}
    repos: dict[str, tuple[str, str, str]] = {}
    for item, exact, owner, repo in candidates:
        key = f"{TIMING_KEY_PREFIX}{owner.lower()}/{repo.lower()}@{exact.lower()}"
        if key not in groups:
            groups[key] = []
            repos[key] = (owner, repo, exact.lower())
        groups[key].append((item, exact))
    reads = 0
    waits = _Waits(db, clock)
    for key, members in groups.items():
        if reads >= TIMING_PER_PASS:
            break
        with _lock:
            settled = key in _timing_settled
        if settled:
            continue
        owner, repo, sha = repos[key]
        items = [item for item, _ in members]
        held = waits.held(key, items, owner, repo)
        if held:
            _note_read(db, items, held)
            continue
        if not _due(key, clock):
            continue
        holder = holder_for(items[0], owner, repo)
        if holder.key in stopped:
            continue
        _mark_polled(key, clock)
        if holder.problem:
            _note_read(db, items, holder.problem)
            if holder.backoff:
                return
            continue
        reads += 1
        fetched = _fetch(owner, repo, sha, holder.token)
        if fetched.backoff:
            _set_backoff(clock + fetched.backoff)
            _record_rate_limit(db, holder.key or _LEGACY, fetched.rate, fetched.backoff)
        if fetched.problem:
            _note_read(db, items, fetched.problem)
            if fetched.refused:
                waits.refuse(key, items, owner, repo, fetched.problem)
            if fetched.stop:
                _forget_holder_token(db, holder)
                stopped.add(holder.key)
            if fetched.backoff:
                return
            continue
        waits.read(key)
        _note_read(db, items, "")
        verdict = judge(fetched.runs or [], noun=fetched.noun, one=fetched.one)
        if verdict.kind == "wait":
            continue  # a job is still running: stored once it finishes
        for item, exact in members:
            _store_timings(db, item, exact, fetched.runs)
        if not any(flow_ci.stored(db, item.id, exact) for item, exact in members):
            with _lock:
                _timing_settled.add(key)


# ---- merges made outside the drain (GRPH-3035) ---------------------------------------------

#: The most done items one pass asks GitHub about. A box carrying a backlog of open rows
#: (the backfill writes one per old item) closes them over several passes, not in one burst.
MERGE_READS_PER_PASS = 25
#: The most done items one pass looks at. An item that costs no request (no token, a pull
#: request that is not on GitHub) is noted without spending a read, so this is what bounds
#: the pass's own writes.
MERGE_LOOKS_PER_PASS = 500
#: Seconds before the same item is asked again while its PR is open. One GitHub refuses waits
#: longer each time (`_Waits`).
MERGE_POLL_SECONDS = 600
MERGE_PREFIX = "the box could not read the pull request on GitHub"
NOT_ON_GITHUB = f"{MERGE_PREFIX}: its recorded pull request is not a GitHub pull request"


def _merge_candidates(db: Session) -> list[str]:
    """Done items with an open `waiting_to_merge` row, oldest row first."""
    return list(dict.fromkeys(db.scalars(
        select(FlowStage.item_id).join(Item, Item.id == FlowStage.item_id)
        .where(FlowStage.stage == fs.WAITING_TO_MERGE, FlowStage.ended_at.is_(None),
               Item.status == "done")
        .order_by(FlowStage.started_at, FlowStage.id))))


def _merge_queue(waiting: list[str], noted: dict[str, datetime], clock: float) -> list[str]:
    """The due items of `waiting` in the order a pass takes them: never asked first, then
    the one asked longest ago, the older row first among equals.

    Row age alone starves: a re-ask comes due after `MERGE_POLL_SECONDS`, so once more rows
    stay unresolved than the passes of one such window can read, the oldest are due again and
    take every read, and a row behind them is never asked. `_next_poll` is this process's
    memory. After a restart an item nobody asked here but which carries a `merge/{item}`
    note (`noted`: key -> when it was written) was asked by an earlier process: it goes
    behind the items with no note, the oldest note first. An item whose PR was still open
    leaves no note, so across a restart it reads as never asked.
    """
    with _lock:
        polls = {i: _next_poll.get(fs.merge_note_key(i)) for i in waiting}
    ranked = []
    for row, item_id in enumerate(waiting):
        due_at = polls[item_id]
        if due_at is not None:
            if clock < due_at:
                continue
            ranked.append(((2, due_at), row, item_id))
            continue
        note_at = noted.get(fs.merge_note_key(item_id))
        if note_at is None:
            ranked.append(((0, 0.0), row, item_id))
        else:
            ranked.append(((1, fs._aware(note_at).timestamp()), row, item_id))
    ranked.sort(key=lambda entry: entry[:2])
    return [item_id for _, _, item_id in ranked]


def _merge_reason(problem: str) -> str:
    """A token or route sentence, said about the pull request rather than its checks."""
    if problem.startswith(PREFIX):
        return MERGE_PREFIX + problem[len(PREFIX):]
    if problem.startswith(HEAD_NOT_FOUND):
        return MERGE_PREFIX + problem[len(HEAD_NOT_FOUND):]
    return problem


def _parse_time(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None


def pull_outcome(body: dict) -> tuple[str, datetime] | None:
    """`(merged|closed, when)` from a `GET /pulls/{n}` body; None for a PR still open."""
    merged = _parse_time(body.get("merged_at"))
    if merged is not None:
        return fs.FORGE_MERGED, merged
    if str(body.get("state") or "") == "closed":
        closed = _parse_time(body.get("closed_at"))
        if closed is not None:
            return fs.FORGE_CLOSED, closed
    return None


def _poll_merges(db: Session, clock: float) -> None:
    """Ask GitHub whether the recorded PRs of done, unmerged items have merged or closed."""
    if clock < _read_backoff():
        return
    waiting = _merge_candidates(db)
    # A note for an item that is no longer waiting is stale: its row closed some other way.
    keep = {fs.merge_note_key(i) for i in waiting}
    noted: dict[str, datetime] = {}
    stale: list[str] = []
    for note_key, at in db.execute(select(CiPullNote.key, CiPullNote.updated_at).where(
            CiPullNote.key.like(f"{fs.MERGE_NOTE_PREFIX}%"))):
        if note_key in keep:
            noted[note_key] = at
        else:
            stale.append(note_key)
    if stale:
        db.execute(delete(CiPullNote).where(CiPullNote.key.in_(stale)))
        db.commit()
    waits = _Waits(db, clock)
    for item_id in waiting:
        note_key = fs.merge_note_key(item_id)
        with _lock:
            standing = note_key in _refused
        item = db.get(Item, item_id) if standing else None
        if item is None:
            continue
        match = _GH_PR.search(fs.waited_pr_url(item) or "")
        if match is None:
            _forget_refusal(note_key, db)
        else:
            waits.held(note_key, [item], match.group(1), match.group(2))  # drops a stale one
    queue = _merge_queue(waiting, noted, clock)[:MERGE_LOOKS_PER_PASS]
    origin: dict[str, bool] = {}
    holders: dict[tuple[str, str, str], _Holder] = {}
    gap = max(_poll_gap(), float(MERGE_POLL_SECONDS))
    reads = 0

    def asked(note_key: str) -> None:
        with _lock:
            _next_poll[note_key] = clock + gap

    for item_id in queue:
        item = db.get(Item, item_id)
        if item is None:
            continue
        key = fs.merge_note_key(item.id)
        project_id = str(item.project_id or "")
        if project_id not in origin:
            origin[project_id] = bool(_origin_projects(db, {item.project_id}))
        # The PR the item records NOW (`flow_stages.waited_pr_url`), the one the stage record
        # reads the answer back for: a reopened item's newest PR, not the first it ever had.
        url = fs.waited_pr_url(item)
        match = _GH_PR.search(url or "")
        if match is None or origin[project_id]:
            asked(key)
            _upsert(db, key, NOT_ON_GITHUB)
            db.commit()
            continue
        owner, repo, number = match.group(1), match.group(2), match.group(3)
        hk = (project_id, owner.lower(), repo.lower())
        if hk not in holders:
            holders[hk] = _github_token(db, hk[0], owner, repo)
        holder = holders[hk]
        if holder.backoff:
            # A spent budget is not a PR nobody can read: nothing is noted, the item keeps
            # its place in the queue, and nothing more is asked until the reset.
            _set_backoff(clock + holder.backoff)
            _record_rate_limit(db, f"app:{hk[1]}/{hk[2]}", holder.rate, holder.backoff)
            return
        if holder.problem:
            asked(key)
            _upsert(db, key, _merge_reason(holder.problem))
            db.commit()
            continue
        if reads >= MERGE_READS_PER_PASS:
            # This pass's requests are spent. The item was not asked, so it stays ahead of
            # everything asked in this pass and is first in a later one.
            break
        # A redirect (a renamed repository, GRPH-3083) is a request too: it counts.
        got, fault, spent = _send_counted(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}", holder.token,
            budget=MERGE_READS_PER_PASS - reads)
        reads += spent
        if fault is not None and fault.spent_out:
            # Cut short by the budget, not answered: noted nothing, first in a later pass.
            break
        if fault is not None:
            if fault.backoff:
                _set_backoff(clock + fault.backoff)
                _record_rate_limit(db, holder.key or _LEGACY, fault.rate, fault.backoff)
                return
            asked(key)
            if fault.status == 401:
                _forget_holder_token(db, holder)
            reason = (f"{MERGE_PREFIX}: GitHub answered {fault.status}" if fault.status
                      else _merge_reason(fault.problem))
            if _cannot_read(fault):
                waits.refuse(key, [item], owner, repo, reason)
            _upsert(db, key, reason)
            db.commit()
            continue
        asked(key)
        waits.read(key)
        _clear_observation(db, key)
        seen = pull_outcome(got[0])
        if seen is None:
            continue  # still open: its waiting time counts as it does today
        state, at = seen
        # A note, not a merge receipt: the drain did not make this merge.
        # The commit is GitHub's own `merge_commit_sha` from this same answer: no extra call.
        sha = str(got[0].get("merge_commit_sha") or "")
        items_svc.update_item(db, item.id, evidence=[{
            "kind": "note", "detail": fs.forge_note(number, state, at, sha), "url": url}])


# ---- outside items (GRPH-3050, GRPH-P149 "Outside items and the drains") -------------------
#
# An item `request_review` filed for a pull request built somewhere else. Its builder fixes a
# send-back where it was built and pushes to the same pull request, so a new head there is
# what returns the item to review: no drain builds it and no tool call announces the push.
# This pass reads `GET /pulls/{n}` for every outside item not yet closed, including bounced
# ones (no longer in `review`, so `_candidates` never sees them), and the PR's state with it.

#: GitHub reads this pass makes at most, so a project with many outside items cannot spend
#: the rate limit the CI pass above shares.
OUTSIDE_READS_PER_PASS = 25
OUTSIDE_NOTE_PREFIX = "outside/"
#: The blocker an outside item carries once its send-backs reach the limit. A person clearing
#: it (or moving the item to review) is the release.
OUTSIDE_HOLD = ("outside review: sent back {n} times; a new push does not return it to "
                "review until a person releases it (clear this blocker)")
_OUTSIDE_OPEN = ("review", "next", "in_progress", "backlog", "blocked")


def _outside_candidates(db: Session) -> list[Item]:
    """Outside items with a pull request that are not closed, oldest first."""
    rows = db.scalars(select(Item).where(Item.status.in_(_OUTSIDE_OPEN),
                                         Item.github_url.isnot(None))
                      .order_by(Item.created_at, Item.id)).all()
    return [it for it in rows if items_svc.is_outside(it) and _GH_PR.search(it.github_url or "")]


def _outside_note(item: Item, detail: str) -> None:
    item.evidence = items_svc.append_evidence(item.evidence, [{
        "kind": "note", "detail": detail, "url": item.github_url or ""}])


def close_not_reviewed(db: Session, item: Item, state: str, at: datetime | None,
                       head: str = "", *, defer: Callable) -> None:
    """The pull request merged or closed before a verdict: the item closes as not reviewed.

    `done` with `resolution.kind = not_reviewed`, and no reviewer, so it never reads as
    signed off. A request after the pull request is reopened restarts the review
    (`outside_review.request_review`)."""
    pr = dict(item.pr or {})
    if head:
        pr["head"] = head
    pr["closed"] = state
    item.pr = pr
    item.reviewed_by = None
    item.reviewed_by_capabilities = None
    item.review_claimed_by = None
    item.review_claimed_at = None
    item.claimed_by = None
    item.claimed_at = None
    item.bounce_pinned_to = None
    item.bounce_pinned_until = None
    item.blocker = ""
    # Through `update_item`, the one gated writer of `done` (test_gated_completion): a
    # resolution is its closure without delivery, which needs no attestation and is never
    # a sign-off.
    # `defer` holds what closing sets off (the model calls `update_item` makes once an item
    # is done) until the pass has read every pull request and committed: run inline, they
    # can take minutes and would hold up the pass that reads CI.
    items_svc.update_item(
        db, item.id, defer=defer, status="done",
        resolution={"kind": items_svc.NOT_REVIEWED, "pr_state": state,
                    "at": at.isoformat() if at else None,
                    "reason": f"the pull request was {state} before a verdict"},
        evidence=[{"kind": "note", "url": item.github_url or "",
                   "detail": f"outside review: the pull request was {state} before a "
                             "verdict; closed as not reviewed, with no sign-off"}])


def _back_to_review(item: Item, head: str) -> None:
    pr = dict(item.pr or {})
    pr["head"] = head
    item.pr = pr
    item.status = "review"
    item.blocker = ""
    item.claimed_by = None
    item.claimed_at = None
    item.assignee = ""
    item.bounce_pinned_to = None
    item.bounce_pinned_until = None
    item.review_claimed_by = None
    item.review_claimed_at = None
    item.review_takes = 0
    _outside_note(item, f"outside review: a push to the pull request after the send-back; "
                        f"back to review, head is {head}")


def apply_outside_pull(db: Session, item: Item, *, head: str,
                       outcome: tuple[str, datetime] | None, defer: Callable) -> str:
    """Act on one read of an outside item's pull request. Returns what happened:
    `closed`, `returned`, `held`, `recorded` or `unchanged`. Does not commit."""
    if item.status == "done":
        return "unchanged"
    if outcome is not None:
        close_not_reviewed(db, item, outcome[0], outcome[1], head, defer=defer)
        return "closed"
    pr = dict(item.pr or {})
    if not head:
        return "unchanged"
    if item.status == "review":
        if pr.get("head") == head:
            return "unchanged"
        pr["head"] = head
        item.pr = pr
        return "recorded"
    # Sent back. The head it was sent back at, or the first one read after, is the baseline.
    bounced = str(pr.get("bounced_head") or "")
    if not bounced:
        pr["bounced_head"] = head
        item.pr = pr
        return "recorded"
    if head == bounced:
        return "unchanged"
    n = int(pr.get("bounces") or 0)
    if n >= items_svc.OUTSIDE_BOUNCE_LIMIT and int(pr.get("released_for") or 0) < n:
        hold = OUTSIDE_HOLD.format(n=n)
        if int(pr.get("held_for") or 0) == n and (item.blocker or "") != hold:
            # The hold was written for these send-backs and a person took it off.
            pr["released_for"] = n
            item.pr = pr
        else:
            if (item.blocker or "") != hold:
                pr["held_for"] = n
                item.pr = pr
                item.blocker = hold
                _outside_note(item, f"outside review: a push after send-back {n} waits "
                                    "for a person before it is reviewed again")
            return "held"
    _back_to_review(item, head)
    return "returned"


def _poll_outside(db: Session, clock: float) -> None:
    """Read the pull request of every open outside item; see `apply_outside_pull`.

    What a close sets off is collected and run only once the whole pass has finished and
    committed, also when it stops early for a rate limit, each job on its own: a job that
    fails is logged and neither stops the others nor undoes a close."""
    committed: list = []
    try:
        _read_outside(db, clock, committed)
    finally:
        for job in committed:
            try:
                job()
            except Exception:  # noqa: BLE001 - the close is committed; this cannot undo it
                logger.warning("outside review: work set off by a close failed", exc_info=True)


def _read_outside(db: Session, clock: float, committed: list) -> None:
    """The reads of `_poll_outside`. A close's jobs reach `committed` only after its commit."""
    if clock < _read_backoff():
        return
    holders: dict[tuple[str, str, str], _Holder] = {}
    reads = 0
    waits = _Waits(db, clock)
    for item in _outside_candidates(db):
        key = f"{OUTSIDE_NOTE_PREFIX}{item.id}"
        owner, repo, number = _GH_PR.search(item.github_url or "").groups()
        if waits.held(key, [item], owner, repo) or not _due(key, clock):
            continue
        if reads >= OUTSIDE_READS_PER_PASS:
            break
        hk = (str(item.project_id or ""), owner.lower(), repo.lower())
        if hk not in holders:
            holders[hk] = _github_token(db, hk[0], owner, repo)
        holder = holders[hk]
        if holder.backoff:
            _set_backoff(clock + holder.backoff)
            _record_rate_limit(db, f"app:{hk[1]}/{hk[2]}", holder.rate, holder.backoff)
            return
        _mark_polled(key, clock)
        if holder.problem:
            _upsert(db, key, holder.problem)
            db.commit()
            continue
        reads += 1
        got, fault = _send(f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}",
                           holder.token)
        if fault is not None:
            if fault.backoff:
                _set_backoff(clock + fault.backoff)
                _record_rate_limit(db, holder.key or _LEGACY, fault.rate, fault.backoff)
                return
            if fault.status == 401:
                _forget_holder_token(db, holder)
            reason = (f"outside review: GitHub answered {fault.status}"
                      if fault.status else fault.problem)
            if _cannot_read(fault):
                waits.refuse(key, [item], owner, repo, reason)
            _upsert(db, key, reason)
            db.commit()
            continue
        waits.read(key)
        _clear_observation(db, key)
        body = got[0] if isinstance(got[0], dict) else {}
        head = _nested_sha(body.get("head"))
        pending: list = []
        apply_outside_pull(db, item, head=head, outcome=pull_outcome(body),
                           defer=pending.append)
        db.commit()
        committed.extend(pending)


# ---- the GitHub holder (GRPH-2857, GRPH-P136 "GitHub") -------------------------------------
#
# The box mints, or pulls, a repository-scoped token valid at most one hour, and every GitHub
# call this loop makes for that repository carries it — check-runs, the Actions fallback on a
# non-rate-limit 403, and the head lookup. Who holds the key decides where the token comes from:
#
# - a `github` installation granted on the project's repository and held by this box, or this
#   box's connected App when no installation names another holder: this box mints;
# - a granted installation held by the org (or another box): the token is pulled from the
#   console (`installation_sync.forge_token`, cached until `expires_at`);
# - a box with no GitHub holder at all keeps the box-wide `GITHUB_TOKEN` it ran on before.
#
# Once any GitHub holder exists, a missing or refused token is a stated reason and no call is
# made: neither `GITHUB_TOKEN` nor the unauthenticated budget is a fallback.

PREFIX = "the box could not read GitHub checks"
NO_TOKEN = f"{PREFIX}: no token is set and no GitHub holder is installed"
GITHUB_HOST = "github.com"
_LEGACY = "legacy"
#: GitHub's ceiling for an installation token. The box keeps none longer, whatever it is told.
_APP_TOKEN_TTL = 3600.0
#: A token this close to its expiry is not handed to a call that may outlive it.
_APP_TOKEN_MARGIN = 60.0
#: Read is all this loop does: checks, the Actions runs, the pull for a head, and (contents)
#: the base branch, which names the checks it requires.
_TOKEN_PERMISSIONS = {"checks": "read", "actions": "read", "pull_requests": "read",
                      "statuses": "read", "contents": "read", "metadata": "read"}
#: Box-minted tokens by `owner/repo`: `(token, wall-clock expiry)`. This process only.
_app_tokens: dict[str, tuple[str, float]] = {}


class _Holder:
    """Where one repository's token came from, or why there is none."""

    def __init__(self, *, token: str = "", problem: str = "", key: str = "",
                 backoff: float = 0.0, installation_id: str = "", repo_url: str = "",
                 app_cache: str = "", rate: dict | None = None):
        self.rate = rate
        self.token = token
        self.problem = problem
        #: Heads sharing a key share a token, so a 401 on one is the answer for all of them.
        self.key = key
        self.backoff = backoff
        self.installation_id = installation_id
        self.repo_url = repo_url
        self.app_cache = app_cache

    def __repr__(self) -> str:  # the token is never in a repr or a log line
        return f"_Holder(key={self.key!r}, problem={self.problem!r})"


def _github_token(db: Session, project_id: str, owner: str, repo: str) -> _Holder:
    """The token for `owner/repo` on this project, or the sentence naming why there is none."""
    from app.services import github_app

    repo_url = f"{GITHUB_HOST}/{owner}/{repo}".lower()
    granted = _github_grants(db, project_id, repo_url)
    row = github_app.get_row(db)
    here = github_app.connected(row)
    seat = None
    if granted:
        from app.services.registration import deployment_id
        me = deployment_id(db)
        seat = next((i for i in granted
                     if i.holder == "box" and i.holder_deployment_id == me), None)
    others = [i for i in granted if i is not seat]
    if seat is not None or (here and not others):
        if not here:
            return _Holder(problem=(f"{PREFIX}: the holder for {owner}/{repo} is this box, "
                                    f"and it holds no GitHub App key"))
        return _mint_here(row, owner, repo)
    if others:
        return _pull_from_holder(db, others[0], owner, repo, repo_url)
    if db.scalar(select(Installation.id).where(Installation.connector == "github").limit(1)):
        return _Holder(problem=(f"{PREFIX}: no GitHub installation is granted on {owner}/{repo} "
                                f"for this project, so there is no holder to ask for a token"))
    token = (settings.github_token or "").strip()
    if not token:
        # Unauthenticated REST is 60 calls/hour shared with the update check.
        # Falling through to it would spend that budget and, on a private repo,
        # look the same as a green silence. No token is a stated reason.
        return _Holder(problem=NO_TOKEN)
    return _Holder(token=token, key=_LEGACY)


def _github_grants(db: Session, project_id: str, repo_url: str) -> list:
    """The `github` installations granted on this project's `repo_url`, oldest first."""
    rows = db.execute(
        select(Installation, InstallationGrant)
        .join(InstallationGrant, InstallationGrant.installation_id == Installation.id)
        .where(Installation.connector == "github", InstallationGrant.project_id == project_id)
        .order_by(Installation.created_at, Installation.id)).all()
    out = []
    for inst, grant in rows:
        if (grant.repo_url or "").strip().lower() == repo_url and inst not in out:
            out.append(inst)
    return out


def _holder_name(inst: Installation) -> str:
    if inst.holder == "org":
        return "the org"
    return f"deployment {inst.holder_deployment_id or 'unnamed'}"


def _pull_from_holder(db: Session, inst: Installation, owner: str, repo: str,
                      repo_url: str) -> _Holder:
    from app.services import installation_sync

    minted = installation_sync.forge_token(db, installation_id=inst.id, repo=repo_url)
    if minted.status == "ok" and minted.token:
        return _Holder(token=minted.token, key=f"ins:{inst.id}:{repo_url}",
                       installation_id=inst.id, repo_url=repo_url)
    why = minted.reason or minted.status
    if minted.detail:
        why = f"{why}: {minted.detail}"
    problem = (f"{PREFIX}: no token from the holder ({_holder_name(inst)}) for "
               f"{owner}/{repo} ({why})")
    if minted.reason == "rate_limited":
        # The holder is inside a forge backoff: no GitHub call for this identity before it.
        return _Holder(problem=problem, backoff=60.0)
    return _Holder(problem=problem)


def _mint_here(row, owner: str, repo: str) -> _Holder:
    """This box holds the App's key: one repository-scoped installation token, at most an hour."""
    from app.services import github_app

    cache = f"{owner}/{repo}".lower()
    key = f"app:{cache}"
    wall = time.time()
    with _lock:
        held = _app_tokens.get(cache)
    if held is not None and held[1] - _APP_TOKEN_MARGIN > wall:
        return _Holder(token=held[0], key=key, app_cache=cache)
    who = "the holder (this box's GitHub App)"
    try:
        jwt_token = github_app.app_jwt(row)
    except github_app.GitHubAppError as exc:
        return _Holder(problem=f"{PREFIX}: {who} cannot sign for {owner}/{repo}: {exc}")
    answer = github_app.ask_installation(jwt_token, owner, repo)
    if answer["state"] == "not_installed":
        return _Holder(problem=f"{PREFIX}: {who} is not installed on {owner}/{repo}")
    if answer["state"] != "reachable":
        detail = str(answer.get("detail") or "")
        return _Holder(problem=(f"{PREFIX}: could not ask GitHub whether {who} reaches "
                                f"{owner}/{repo}: {detail}"),
                       backoff=60.0 if "rate limited" in detail else 0.0)
    url = f"{github_app.API}/app/installations/{answer['installation_id']}/access_tokens"
    try:
        resp = httpx.post(url, headers={"Authorization": f"Bearer {jwt_token}",
                                        "Accept": "application/vnd.github+json",
                                        "User-Agent": "graphban-api"},
                          json={"repositories": [repo], "permissions": dict(_TOKEN_PERMISSIONS)},
                          timeout=_FETCH_TIMEOUT)
        if int(getattr(resp, "status_code", 0) or 0) == 422:
            # GRPH-3382: an installation without `statuses` refuses the whole mint; ask again
            # without it so the other reads still work.
            resp = httpx.post(url, headers={"Authorization": f"Bearer {jwt_token}",
                                            "Accept": "application/vnd.github+json",
                                            "User-Agent": "graphban-api"},
                              json={"repositories": [repo],
                                    "permissions": github_app.without_statuses(
                                        _TOKEN_PERMISSIONS)},
                              timeout=_FETCH_TIMEOUT)
    except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
        return _Holder(problem=f"{PREFIX}: {who} could not mint a token: {type(exc).__name__}")
    status = int(getattr(resp, "status_code", 0) or 0)
    headers = _header_map(resp)
    if _rate_limited(status, headers, resp):
        return _Holder(problem=f"{PREFIX}: {who} could not mint a token: rate limited",
                       backoff=_backoff_seconds(headers) or 60.0, rate=_rate_info(headers))
    if status not in (200, 201):
        return _Holder(problem=f"{PREFIX}: GitHub refused {who}'s token mint ({status})")
    try:
        body = resp.json()
    except (ValueError, TypeError):
        body = None
    token = str(body.get("token") or "") if isinstance(body, dict) else ""
    if not token:
        return _Holder(problem=f"{PREFIX}: GitHub's token mint for {who} carried no token")
    expires = wall + _APP_TOKEN_TTL
    raw = str(body.get("expires_at") or "")
    if raw:
        try:
            from datetime import datetime, timezone
            stated = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if stated.tzinfo is None:
                stated = stated.replace(tzinfo=timezone.utc)
            expires = min(expires, stated.timestamp())
        except ValueError:
            pass
    with _lock:
        _app_tokens[cache] = (token, expires)
    return _Holder(token=token, key=key, app_cache=cache)


def _forget_holder_token(db: Session, holder: _Holder) -> None:
    """GitHub answered 401 to a token the cache still calls live: the next pass mints."""
    if holder.app_cache:
        with _lock:
            _app_tokens.pop(holder.app_cache, None)
    elif holder.installation_id:
        from app.services import installation_sync
        installation_sync.forget_token(db, installation_id=holder.installation_id,
                                       repo=holder.repo_url)


def _rate_limited(status: int, headers: dict, resp=None) -> bool:
    """A 429, or a 403 that is GitHub's rate limit — primary (a spent `X-RateLimit-Remaining`,
    whatever its reset says), secondary (`Retry-After`), or a body that says so. Such a 403
    is a budget, not a route this token cannot read, so it never falls through to Actions."""
    if status == 429:
        return True
    if status != 403:
        return False
    if _backoff_seconds(headers) or str(headers.get("x-ratelimit-remaining") or "") == "0":
        return True
    try:
        body = resp.json() if resp is not None else None
    except (ValueError, TypeError):
        body = None
    message = str(body.get("message") or "") if isinstance(body, dict) else ""
    return "rate limit" in message.lower()


class _Fetched:
    def __init__(self, *, runs: list | None = None, problem: str = "",
                 backoff: float = 0.0, stop: bool = False, forbidden: bool = False,
                 noun: str = "check-runs", one: str = "check", run_ref: str = "",
                 status: int = 0, rate: dict | None = None,
                 workflows: list | None = None, spent_out: bool = False,
                 refused: bool = False, unlisted: bool = False):
        self.runs = runs
        #: GRPH-3144. GitHub will not show this to the token on any route (403, 404, 410 or
        #: 451, never a rate limit), so asking again soon spends the allowance on the same answer.
        self.refused = refused
        #: Refused, but the token does read the repository's workflow runs, and none of them
        #: named the pull request.
        self.unlisted = unlisted
        #: The request budget ran out mid redirect chain: nothing was learned (GRPH-3083).
        self.spent_out = spent_out
        #: The head's workflow runs when this route read them, less the replaced ones
        #: (GRPH-3227), so `_owed` need not again.
        self.workflows = workflows
        #: Set on a rate-limit answer: `{"limit", "reset"}` read off its headers.
        self.rate = rate
        self.problem = problem
        self.backoff = backoff
        self.stop = stop
        #: A 403 that is not a rate limit: the token cannot read THIS route, so
        #: the other one is worth trying. Any other status is the answer.
        self.forbidden = forbidden
        #: What the entries in `runs` are. The Actions route reads jobs, and a
        #: sentence that calls a job a check-run sends the owner to the wrong
        #: permission to fix.
        self.noun = noun
        self.one = one
        self.run_ref = run_ref
        #: What GitHub answered, 0 for a fault before any answer. The head
        #: lookup reads it to tell a wrong route (403, 404) from a spent budget.
        self.status = status


#: The one thing a fine-grained token has for a 403 on BOTH routes is a missing
#: permission, so the sentence names what to grant instead of reporting two
#: opaque statuses the owner would have to decode on api.github.com.
_BOTH_REFUSED = (
    "the box could not read GitHub checks: the token can read neither check-runs "
    "nor Actions runs (a fine-grained token needs Actions: Read on the repository)")

#: The same, for the head lookup: Pull requests: Read is the permission the
#: first route wants and the one an operator would go and grant, so the sentence
#: says that Actions: Read is enough and the other is optional.
_NO_ACTIONS_FOR_HEAD = (
    "the box could not find the pull request's head commit: the token can read "
    "neither pulls nor Actions runs (a fine-grained token needs Actions: Read on "
    "the repository; Pull requests: Read is optional)")


def _fetch(owner: str, repo: str, sha: str, token: str) -> _Fetched:
    """One head, over whichever route this token can read.

    Check-runs first, and Actions only when check-runs answers a 403 that is not
    a rate limit. Check-runs is the richer answer — it carries checks posted by
    other apps, not only this repository's own workflows — and a classic `repo`
    token reads it, so nothing that works today changes route. A fine-grained
    token has no Checks permission it could be granted, so its 403 means "wrong
    route" and not "something is wrong"; Actions: Read is the route that answers.
    A 403 that falls through is not a problem to report, so it never reaches
    `last_error` while Actions answers.
    """
    checks = _fetch_check_runs(owner, repo, sha, token)
    if not checks.forbidden:
        return _checks_without_replaced(owner, repo, sha, token, checks)
    actions = _fetch_actions(owner, repo, sha, token)
    if actions.problem:
        return _Fetched(problem=_BOTH_REFUSED if actions.forbidden else actions.problem,
                        backoff=actions.backoff, stop=actions.stop, refused=actions.refused)
    return actions


# ---- a cancelled run that a newer one replaced (GRPH-3227) ---------------------------------
# GitHub can start one workflow twice on one head and cancel the first. The commit keeps
# both runs' jobs, so the cancelled ones would fail the head for good. A newer run of the
# same workflow is what decides; a cancelled run with none newer is still a failure.


def _was_cancelled(jobs: list, run_cancelled: bool = False) -> bool:
    """Whether a run GitHub concluded `failure` was in fact cancelled, by its jobs.

    A gate job with `if: always()` still runs after a cancel and fails on what it finds, and
    that may turn the run's own conclusion into `failure`. So a run with cancelled jobs was
    cancelled when every failure in it started after the first of them had ended (GRPH-3234,
    see `_after_the_cancel`). A failure that came first, or was already running, is a real one whatever the other jobs are called
    (GRPH-3232), and so is one whose time cannot be compared. Only when no job carries a time
    does a name say it: see `_untimed_gate`.

    That a failed job came after a cancelled one ended does not prove it is the gate: a job
    stopped by its own time limit is `cancelled` too, and a real test may start after it. So
    a newer run that is over has to have run every job that failed here (GRPH-3236, see
    `_replaced_runs`).

    A run GitHub itself concluded `cancelled` (`run_cancelled`) is read the same way (GRPH-3230):
    a job that failed before the cancel is a real failure, and a cancel after it does not
    take that back.
    """
    stopped, failed = _stopped_and_failed(jobs)
    if not stopped:
        return run_cancelled and not failed
    if not failed or _untimed_gate(jobs):
        return True
    ended = [_parse_time(job.get("completed_at")) for job in stopped]
    if None in ended or any(_parse_time(job.get("completed_at")) is None for job in failed):
        return False
    return all(_after_the_cancel(job, ended) for job in failed)


def _after_the_cancel(job: dict, ended: list) -> bool:
    """Whether a failed job of a run with cancelled jobs started only once the cancel had come.

    No job is cancelled before the cancel, so the cancel came by the time the FIRST cancelled
    job ended, and after a cancel only a job with `if: always()` starts: a failed job that
    started then is the gate reading the cancel. Every job that started before the cancel,
    a real failure among them, started before that first end. The last cancelled job is not
    the mark (GRPH-3234): a job the gate does not wait for may take longer to stop than the
    gate takes to start and fail. A job with no start time is placed by its end, after the
    last cancelled job, as before.
    """
    if not job.get("started_at"):
        return _parse_time(job.get("completed_at")) > max(ended)
    began = _parse_time(job.get("started_at"))
    return began is not None and began >= min(ended)


def _stopped_and_failed(jobs: list) -> tuple[list[dict], list[dict]]:
    jobs = [job for job in jobs if isinstance(job, dict)]
    return ([job for job in jobs if _conclusion(job) == "cancelled"],
            [job for job in jobs
             if _conclusion(job) in FAIL_CONCLUSIONS and _conclusion(job) != "cancelled"])


def _untimed_gate(jobs: list) -> bool:
    """Whether the one failed job of a run whose jobs carry no times is taken for its gate.

    A matrix name never expanded is left only by a cancelled run, but it does not say that the
    failed job came after the cancel. With no time to place it, the job is taken for the gate
    only while the newer run goes on, or once the newer run ran a job of that name (GRPH-3232).
    """
    stopped, failed = _stopped_and_failed(jobs)
    return (len(failed) == 1 and any("${{" in _name(job) for job in stopped)
            and not any(job.get(key) for job in stopped + failed
                        for key in ("started_at", "completed_at")))


def _replaced_runs(owner: str, repo: str, workflows: list, token: str,
                   jobs_read: dict | None = None) -> tuple[list[tuple[dict, dict]], _Fetched | None]:
    """`(cancelled run, newest run of its workflow)` for each cancelled run a newer one replaced.

    An older run concluded `failure` is decided by its own job list, on every route: a
    commit's check-runs may no longer show the jobs a newer run repeated. Lists read are left
    in `jobs_read` by run id. A list the token cannot read leaves that run a failure; any
    other fault is returned.
    """
    def order(run: dict) -> tuple[int, int]:
        return (_as_int(run.get("run_number")) or 0, _as_int(run.get("id")) or 0)

    runs = [run for run in workflows
            if isinstance(run, dict) and run.get("workflow_id") is not None]
    newest: dict = {}
    for run in runs:
        held = newest.get(run["workflow_id"])
        if held is None or order(run) > order(held):
            newest[run["workflow_id"]] = run
    replaced: list[tuple[dict, dict]] = []
    newer_ran: dict[object, set[str]] = {}
    for run in runs:
        newer = newest[run["workflow_id"]]
        if order(newer) <= order(run) or not _settled(run):
            continue
        cancelled = False
        if _conclusion(run) in ("failure", "cancelled") and run.get("id") is not None:
            jobs, fault = _fetch_jobs(owner, repo, run["id"], token)
            if fault is not None:
                if _cannot_read(fault):
                    continue
                return [], fault
            if jobs_read is not None:
                jobs_read[run["id"]] = jobs
            cancelled = _was_cancelled(jobs or [], _conclusion(run) == "cancelled")
        if cancelled and _settled(newer):
            # A newer run that ran nothing (every job skipped) decides nothing (GRPH-3230).
            ran = newer_ran.get(newer.get("id"))
            if ran is None:
                ran = set()
                if _conclusion(newer) != "skipped" and newer.get("id") is not None:
                    njobs, fault = _fetch_jobs(owner, repo, newer["id"], token)
                    if fault is not None:
                        if not _cannot_read(fault):
                            return [], fault
                    else:
                        ran = {_name(j) for j in njobs or []
                               if isinstance(j, dict) and _conclusion(j) != "skipped"}
                newer_ran[newer.get("id")] = ran
            # Nor does one that did not run a job that failed here (GRPH-3236).
            _, failed = _stopped_and_failed(jobs or [])
            cancelled = bool(ran) and {_name(job) for job in failed} <= ran
        if cancelled:
            replaced.append((run, newer))
    return replaced, None


def _without(workflows: list, replaced: list[tuple[dict, dict]]) -> list:
    """The head's workflow runs less the replaced ones."""
    gone = {id(old) for old, _ in replaced}
    return [run for run in workflows if id(run) not in gone]


def _suite_of(entry) -> int | None:
    suite = entry.get("check_suite") if isinstance(entry, dict) else None
    return _as_int(suite.get("id")) if isinstance(suite, dict) else None


def _checks_without_replaced(owner: str, repo: str, sha: str, token: str,
                             checks: _Fetched) -> _Fetched:
    """The check-runs answer without the jobs of replaced runs.

    A check-run names its check suite and not its workflow, so the head's workflow runs are
    listed, and only when a failing entry makes it matter. A token that cannot list them
    cannot tell a replaced run from a cancelled one, so the entries stand. Any other fault
    is returned: a failure written on half an answer is not taken back.
    """
    if checks.problem or not any(
            _conclusion(run) in FAIL_CONCLUSIONS and _suite_of(run) is not None
            for run in checks.runs or [] if isinstance(run, dict)):
        return checks
    if checks.backoff:
        return _Fetched(
            problem="the box could not read GitHub checks: rate limited before the head's "
                    "workflow runs were read", backoff=checks.backoff)
    workflows, fault = _fetch_workflow_runs(owner, repo, sha, token)
    if fault is not None:
        return checks if _cannot_read(fault) else fault
    replaced, fault = _replaced_runs(owner, repo, workflows, token)
    if fault is not None:
        return fault
    checks.workflows = _without(workflows, replaced)
    gone = {_as_int(old.get("check_suite_id")) for old, _ in replaced} - {None}
    kept = [run for run in checks.runs if _suite_of(run) not in gone]
    # A newer run with no job yet has no check-run either: it stands for itself, as it
    # does on the Actions route, or a head still running would read as one with nothing on it.
    present = {_suite_of(run) for run in kept}
    for _, newer in replaced:
        suite = _as_int(newer.get("check_suite_id"))
        if suite not in present:
            present.add(suite)
            kept.append(newer)
    checks.runs = kept
    return checks


def _fetch_check_runs(owner: str, repo: str, sha: str, token: str) -> _Fetched:
    collected: list = []
    total: int | None = None
    last_headers: dict = {}
    for page in range(1, MAX_PAGES + 1):
        url = (f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}/check-runs"
               f"?per_page={_PAGE_SIZE}&page={page}")
        try:
            resp = httpx.get(url, headers=_headers(token), timeout=_FETCH_TIMEOUT)
        except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
            return _Fetched(problem=f"the box could not read GitHub checks: {type(exc).__name__}")
        headers = _header_map(resp)
        status = int(getattr(resp, "status_code", 0) or 0)
        if status == 401:
            return _Fetched(problem="the box could not read GitHub checks: GitHub answered 401",
                            stop=True)
        if status == 404:
            return _Fetched(problem="the box could not read GitHub checks: GitHub answered 404",
                            refused=True)
        if status in (410, 451):
            return _Fetched(problem=f"the box could not read GitHub checks: GitHub answered {status}",
                            refused=True, status=status)
        if status in (403, 429):
            if _rate_limited(status, headers, resp):
                return _Fetched(
                    problem="the box could not read GitHub checks: rate limited",
                    backoff=_backoff_seconds(headers) or 60.0, rate=_rate_info(headers))
            return _Fetched(
                problem=f"the box could not read GitHub checks: GitHub answered {status}",
                forbidden=status == 403)
        if status != 200:
            return _Fetched(problem=f"the box could not read GitHub checks: GitHub answered {status}")
        try:
            body = resp.json()
        except (ValueError, TypeError):
            return _Fetched(problem="the box could not read GitHub checks: bad response")
        if not isinstance(body, dict):
            return _Fetched(problem="the box could not read GitHub checks: bad response")
        batch = body.get("check_runs")
        if not isinstance(batch, list):
            return _Fetched(problem="the box could not read GitHub checks: bad response")
        if total is None and isinstance(body.get("total_count"), int) \
                and not isinstance(body.get("total_count"), bool):
            total = body["total_count"]
        collected.extend(batch)
        last_headers = headers
        if total is not None and len(collected) >= total:
            break
        if not batch:
            break
        if total is None and len(batch) < _PAGE_SIZE:
            break
    else:
        if (total is not None and len(collected) < total) or (
                total is None and len(collected) >= _PAGE_SIZE * MAX_PAGES):
            return _Fetched(
                problem="the box could not read GitHub checks: the check-run list was truncated")
    # A 200 that exhausts the budget is still an answer. The backoff only stops
    # the NEXT head, so this page is not thrown away.
    return _Fetched(runs=collected, backoff=_backoff_seconds(last_headers))


#: Redirect statuses GitHub answers a renamed or transferred repository with (GRPH-3083).
_REDIRECTS = frozenset({301, 302, 307, 308})
#: The most redirects one read follows. GitHub answers a rename with one; a longer chain is
#: a loop or something that is not GitHub's rename, and is reported, not chased.
MAX_REDIRECTS = 3
#: The only place a redirect is followed to: the token is never sent anywhere else.
_API_ORIGIN = ("https", "api.github.com")


def _send(url: str, token: str):
    """One authenticated GET: `((body, headers), None)` on a 200 carrying a JSON
    object, else `(None, _Fetched)` holding the sentence for what GitHub answered.
    A redirect to another api.github.com path is followed (see `_send_counted`)."""
    got, fault, _spent = _send_counted(url, token)
    return got, fault


def _send_counted(url: str, token: str, budget: int | None = None):
    """`_send`, also returning how many requests it spent.

    A 301/302/307/308 whose `Location` is another `https://api.github.com/` path is followed
    with the same token, at most `MAX_REDIRECTS` times. A redirect anywhere else is not
    followed — the token stays on api.github.com — and is the answer, by its status. `budget`
    caps the requests spent, the first included: a chain cut short by it returns a fault
    with `spent_out` set, which is no answer about the URL at all."""
    spent = 0
    hops = 0
    while True:
        if budget is not None and spent >= budget:
            return None, _Fetched(problem=f"{PREFIX}: this pass's requests are spent",
                                  spent_out=True), spent
        spent += 1
        got, fault, location = _send_once(url, token)
        if location is None:
            return got, fault, spent
        target = urljoin(url, location)
        parts = urlsplit(target)
        if (parts.scheme, (parts.hostname or "").lower()) != _API_ORIGIN or parts.port:
            return None, fault, spent
        if hops >= MAX_REDIRECTS:
            return None, _Fetched(
                # No status: the chain, not any one answer, is what is reported.
                problem=f"{PREFIX}: GitHub redirected more than {MAX_REDIRECTS} times"), spent
        hops += 1
        url = target


def _send_once(url: str, token: str):
    """One request. A redirect comes back as its fault plus its `Location`; else the
    location is None."""
    try:
        resp = httpx.get(url, headers=_headers(token), timeout=_FETCH_TIMEOUT)
    except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
        return None, _Fetched(
            problem=f"the box could not read GitHub checks: {type(exc).__name__}"), None
    headers = _header_map(resp)
    status = int(getattr(resp, "status_code", 0) or 0)
    if status in _REDIRECTS and headers.get("location"):
        return None, _Fetched(
            problem=f"the box could not read GitHub checks: GitHub answered {status}",
            status=status), headers["location"]
    got, fault = _answer(resp, headers, status)
    return got, fault, None


def _answer(resp, headers: dict, status: int):
    if status == 200:
        try:
            body = resp.json()
        except (ValueError, TypeError):
            return None, _Fetched(problem="the box could not read GitHub checks: bad response",
                                  status=200)
        if not isinstance(body, dict):
            return None, _Fetched(problem="the box could not read GitHub checks: bad response",
                                  status=200)
        return (body, headers), None
    if status == 401:
        return None, _Fetched(
            problem="the box could not read GitHub checks: GitHub answered 401", stop=True,
            status=401)
    if status == 404:
        return None, _Fetched(problem="the box could not read GitHub checks: GitHub answered 404",
                              status=404)
    if status in (403, 429):
        if _rate_limited(status, headers, resp):
            return None, _Fetched(
                problem="the box could not read GitHub checks: rate limited",
                backoff=_backoff_seconds(headers) or 60.0, status=status,
                rate=_rate_info(headers))
    return None, _Fetched(
        problem=f"the box could not read GitHub checks: GitHub answered {status}",
        forbidden=status == 403, status=status)


def _fetch_workflow_runs(owner: str, repo: str, sha: str,
                         token: str) -> tuple[list | None, _Fetched | None]:
    """Every workflow run at this head, or the fault that kept the list from being read."""
    base = f"https://api.github.com/repos/{owner}/{repo}/actions"
    query = f"head_sha={sha}&per_page={_PAGE_SIZE}"
    runs: list = []
    url = f"{base}/runs?{query}"
    for page in range(2, MAX_PAGES + 2):
        got, fault = _send(url, token)
        if fault is not None:
            return None, fault
        body, _ = got
        batch = body.get("workflow_runs")
        if not isinstance(batch, list):
            return None, _Fetched(
                problem="the box could not read GitHub checks: bad response")
        runs.extend(batch)
        total = body.get("total_count")
        if not batch:
            break
        if isinstance(total, int) and not isinstance(total, bool):
            # A short page is not the end while `total_count` says there is more,
            # exactly as the check-runs pagination reads it.
            if len(runs) >= total:
                break
        elif len(batch) < _PAGE_SIZE:
            break
        url = f"{base}/runs?{query}&page={page}"
    else:
        # Judging a page-worth of a longer list could miss the run that failed.
        return None, _Fetched(
            problem="the box could not read GitHub checks: the workflow-run list was truncated")
    return runs, None


def _fetch_jobs(owner: str, repo: str, run_id, token: str) -> tuple[list | None, _Fetched | None]:
    """One workflow run's jobs, every page of them, or the fault that kept the list from being read.

    A run of more than a page of jobs is read page by page (GRPH-3231). Refusing it left an
    older failed run of that size, and so the head, with no verdict; judging only its first
    page could miss the job that failed."""
    base = f"https://api.github.com/repos/{owner}/{repo}/actions/runs/{run_id}/jobs"
    query = f"per_page={_PAGE_SIZE}"
    jobs: list = []
    total = None
    url = f"{base}?{query}"
    for page in range(2, MAX_PAGES + 2):
        got, fault = _send(url, token)
        if fault is not None:
            return None, fault
        body, _ = got
        batch = body.get("jobs")
        if not isinstance(batch, list):
            return None, _Fetched(problem="the box could not read GitHub checks: bad response")
        jobs.extend(batch)
        total = body.get("total_count")
        if not isinstance(total, int) or isinstance(total, bool):
            total = None
        if not batch or (total is not None and len(jobs) >= total) or (
                total is None and len(batch) < _PAGE_SIZE):
            break
        url = f"{base}?{query}&page={page}"
    else:
        return None, _Fetched(
            problem="the box could not read GitHub checks: the job list was truncated")
    if total is not None and len(jobs) < total:
        # An empty page before `total_count` was reached: the list is short, not whole.
        return None, _Fetched(
            problem="the box could not read GitHub checks: the job list was truncated")
    return jobs, None


def _fetch_actions(owner: str, repo: str, sha: str, token: str) -> _Fetched:
    """The Actions route: the head's workflow runs, then each run's jobs.

    A job carries the same `status`, `conclusion`, `name` and `html_url` a
    check-run does, so `judge` reads the two alike — `startup_failure` included,
    which GitHub uses for a job that died before it could report `failure`.
    """
    runs, fault = _fetch_workflow_runs(owner, repo, sha, token)
    if fault is not None:
        fault.refused = _cannot_read(fault)
        return fault
    if not runs:
        # Not "no jobs": nothing ran at this head at all. The owner reads this
        # sentence on the done refusal, and the two have different fixes.
        return _Fetched(runs=[], noun="workflow runs")

    entries: list = []
    ref = ""
    jobs_read: dict = {}
    replaced, fault = _replaced_runs(owner, repo, runs, token, jobs_read)
    if fault is not None:
        return fault
    current = _without(runs, replaced)
    for run in current:
        if not isinstance(run, dict):
            continue
        batch: list = []
        run_id = run.get("id")
        if run_id is not None:
            jobs = jobs_read.get(run_id)
            if jobs is None:
                jobs, fault = _fetch_jobs(owner, repo, run_id, token)
                if fault is not None:
                    return fault
            batch = jobs or []
        if not batch:
            # A run with no job yet — queued, or an id GitHub did not return — is
            # still running. Judging the run itself keeps the head from reading
            # as an empty, and therefore green, list of jobs.
            entries.append(run)
            continue
        entries.extend(batch)
        if not ref and any(_conclusion(job) in FAIL_CONCLUSIONS for job in batch):
            ref = str(run.get("html_url") or "")
    if not ref:
        first = next((run for run in current if isinstance(run, dict)), {})
        ref = str(first.get("html_url") or "")
    return _Fetched(runs=entries, noun="jobs", one="job", run_ref=ref, workflows=current)


# ---- what a head still owes (GRPH-3031) ----------------------------------------------------

STILL_RUNNING = "GitHub checks for this head are still running"


def _owed(db: Session, owner: str, repo: str, sha: str, token: str, fetched: _Fetched,
          members: list, cache: dict) -> tuple[_Verdict | None, _Fetched | None]:
    """What stands between a green-looking head and a pass: `(None, None)` when nothing does.

    `fetched.runs` have all completed and none failed, which says nothing about a check
    that has not registered yet. Two reads do: the checks the base branch requires, and the
    head's workflow runs. A run that has not completed is owed even with no job to show.

    A token may read only one of the two, and one is enough to judge by — except a base
    branch that requires nothing, which cannot say whether anything is missing. With
    neither, nothing is written and the fault names the permission. A fault that is not a
    missing permission (a 401, a spent budget, a 5xx, a timeout) is returned as it is: the
    next poll asks again, rather than passing on half an answer.
    """
    if fetched.backoff:
        # The page that answered spent the budget. Asking on would be refused.
        return None, _Fetched(
            problem="the box could not read GitHub checks: rate limited before the head's "
                    "workflow runs and required checks were read", backoff=fetched.backoff)
    workflows = fetched.workflows
    if workflows is None:
        workflows, fault = _fetch_workflow_runs(owner, repo, sha, token)
        if fault is not None and not _cannot_read(fault):
            return None, fault
        if workflows is not None:
            replaced, fault = _replaced_runs(owner, repo, workflows, token)
            if fault is not None:
                return None, fault
            workflows = _without(workflows, replaced)
    pending = [run for run in workflows or [] if not _settled(run)]
    if pending:
        names = ", ".join(dict.fromkeys(
            f"{_name(run, 'unnamed')} ({_status(run)})" for run in pending))
        return _Verdict(
            "wait", sentence=f"{STILL_RUNNING}: waiting for workflow run {names}"), None

    needed: list[str] = []
    unread = ""
    for number in _pull_numbers(members) or [""]:
        base, fault = _base_branch(db, owner, repo, number, members[0], token,
                                   (workflows or []) + (fetched.runs or []))
        if fault is not None and not _cannot_read(fault):
            return None, fault
        if not base:
            unread = "which branch the pull request targets (Pull requests: Read)"
            continue
        key = (owner.lower(), repo.lower(), base)
        if key not in cache:
            cache[key] = _required_checks(owner, repo, base, token)
        names, fault = cache[key]
        if fault is not None and not _cannot_read(fault):
            return None, fault
        if names is None:
            unread = f"the checks {base} requires (Contents: Read)"
        else:
            needed.extend(name for name in names if name not in needed)
    if workflows is None and (unread or not needed):
        other = (f"nor {unread}" if unread
                 else "and the base branch names no required check to go by")
        return None, _Fetched(
            problem=f"the box could not read what this head still owes: the token cannot read "
                    f"the head's workflow runs (Actions: Read) {other}", status=403)

    red = [run for run in workflows or [] if _conclusion(run) in FAIL_CONCLUSIONS]
    if red:
        # A run can fail with every visible entry green: a workflow file GitHub could not
        # start has no job at all.
        return _Verdict(
            "fail", detail="failing workflow run: " + ", ".join(
                f"{_name(run, 'unnamed')} ({_conclusion(run)})" for run in red),
            run_ref=str(red[0].get("html_url") or "")), None

    present = {_name(run, "") for run in fetched.runs or []}
    missing = [name for name in needed if name not in present]
    if missing:
        return _missing_checks(owner, repo, sha, token, missing, jobs_only=fetched.noun == "jobs")
    return None, None


def _missing_checks(owner: str, repo: str, sha: str, token: str,
                    missing: list[str], *,
                    jobs_only: bool) -> tuple[_Verdict | None, _Fetched | None]:
    """Required checks no entry carries. A required context may be a commit status, which
    is on neither route `_fetch` reads, so that is looked up before the head is told to wait."""
    got, fault = _send(
        f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}/status"
        f"?per_page={_PAGE_SIZE}", token)
    if fault is not None and not _cannot_read(fault):
        return None, fault
    states: dict[str, dict] = {}
    for status in (got[0].get("statuses") or []) if got else []:
        if isinstance(status, dict):
            states.setdefault(str(status.get("context") or ""), status)
    red = [name for name in missing
           if str(states.get(name, {}).get("state") or "") in ("failure", "error")]
    waiting = [name for name in missing if name not in red
               and str(states.get(name, {}).get("state") or "") != "success"]
    if waiting:
        noun = "required check" if len(waiting) == 1 else "required checks"
        sentence = f"{STILL_RUNNING}: waiting for {noun} {', '.join(waiting)}"
        # A check this token can never see would read as one that is merely late.
        blind = []
        if jobs_only:
            blind.append("check-runs another app posts (Checks: Read)")
        if fault is not None:
            blind.append("commit statuses (Commit statuses: Read)")
        if blind:
            sentence += f"; the token cannot read {' or '.join(blind)}"
        return _Verdict("wait", sentence=sentence), None
    if red:
        return _Verdict(
            "fail", detail="failing check: " + ", ".join(
                f"{name} ({states[name]['state']})" for name in red),
            run_ref=str(states[red[0]].get("target_url") or "")), None
    return None, None


def _cannot_read(fault: _Fetched) -> bool:
    """A 403, 404, 410 or 451 that is not a rate limit: this token does not reach that route."""
    return fault.status in REFUSED_STATUSES and not fault.backoff


def _pull_numbers(members: list) -> list[str]:
    """The pull requests these items carry, each once. They share a head, not always a PR."""
    found = (_GH_PR.search(_pull_url(item) or "") for item in members)
    return list(dict.fromkeys(match.group(3) for match in found if match))


def _base_branch(db: Session, owner: str, repo: str, number: str, item, token: str,
                 entries: list) -> tuple[str, _Fetched | None]:
    """The branch pull request `number` merges into, "" when nothing readable names it.

    Workflow runs and check-runs list the pull requests they ran for, with each base, so
    that answer is free. A fork's list is empty, and then the pull request is asked. A
    token that cannot read it falls back to the base branch the project is set to use.
    """
    wanted = _as_int(number)
    for entry in entries:
        pulls = entry.get("pull_requests") if isinstance(entry, dict) else None
        for pull in pulls or []:
            if wanted is not None and isinstance(pull, dict) \
                    and _as_int(pull.get("number")) == wanted:
                ref = _base_ref(pull)
                if ref:
                    return ref, None
    if wanted is not None:
        got, fault = _send(f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}", token)
        if fault is not None and not _cannot_read(fault):
            return "", fault
        ref = _base_ref(got[0]) if got else ""
        if ref:
            return ref, None
    from app.services import gitops
    project = db.get(Project, item.project_id)
    set_to = gitops.base_branches(db, [project]).get(project.id) if project is not None else ""
    return (set_to or "").strip(), None


def _base_ref(pull: dict) -> str:
    base = pull.get("base")
    return str(base.get("ref") or "").strip() if isinstance(base, dict) else ""


def _required_checks(owner: str, repo: str, branch: str,
                     token: str) -> tuple[list[str] | None, _Fetched | None]:
    """The status checks `branch` requires: `[]` when it requires none, None when unread.

    `GET /branches/{branch}` carries them for any token that reads the repository's
    contents. `/branches/{branch}/protection` wants administration, which no holder has.
    """
    got, fault = _send(
        f"https://api.github.com/repos/{owner}/{repo}/branches/{quote(branch, safe='')}", token)
    if fault is not None:
        return None, fault
    protection = got[0].get("protection")
    if not isinstance(protection, dict):
        # GitHub sends the block for an unprotected branch too. Its absence is not "none".
        return None, None
    rules = protection.get("required_status_checks")
    if not isinstance(rules, dict):
        return [], None
    names = [str(name) for name in rules.get("contexts") or []]
    names += [str(check.get("context") or "") for check in rules.get("checks") or []
              if isinstance(check, dict)]
    return [name for name in dict.fromkeys(names) if name], None


def _status(run) -> str:
    return str(run.get("status") or "unknown") if isinstance(run, dict) else "unknown"


def _shown_pull(owner: str, repo: str, number: str) -> str:
    """The pull request named in a sentence: host and path only, never a query or fragment.

    The item's recorded URL may carry `?access_token=` or another suffix. That text must not
    land in `/health`, the done refusal, or a stored wait (GRPH-3383).
    """
    return f"https://github.com/{owner}/{repo}/pull/{number}"


def _stored_problem(problem: str) -> str:
    """A sentence with query strings, fragments and userinfo taken off every URL in it."""
    def clean(match: re.Match) -> str:
        raw = match.group(0)
        parts = urlsplit(raw)
        host = parts.hostname or ""
        if not host:
            return raw.split("?", 1)[0].split("#", 1)[0]
        netloc = host if parts.port is None else f"{host}:{parts.port}"
        return f"{parts.scheme}://{netloc}{parts.path}"
    return re.sub(r"https?://[^\s)]+", clean, problem, flags=re.IGNORECASE)


def _lookup_head(owner: str, repo: str, number: str, branch: str,
                 token: str, listings: dict) -> tuple[str, _Fetched | None]:
    """The head of pull request `number`, over whichever route this token reads.

    `GET /pulls/{n}` is one call and answers `head.sha`, but it wants Pull
    requests: Read — which a fine-grained token need not have, and answers 403
    with `x-accepted-github-permissions: pull_requests=read; contents=read`. A
    404 is the same story from a token that cannot see the PR at all. Either way
    the head is still on the route Actions: Read covers: a `pull_request`
    workflow run lists the PRs it ran for, each with its own `head.sha`.

    One page of runs is the whole search, deliberately: GitHub answers newest
    first, so a PR whose run is not among the newest hundred is old enough that
    recording its head is the fix, and ten calls a minute to find out is not.
    The sentence says how much was searched rather than claiming there is none.
    `listings` holds the pages this pass has read: every PR without a branch in one
    repository needs the same page (GRPH-3144).

    Returns `("", fault)` when there is no head to poll, and `fault.problem` is
    then the sentence for the done refusal and `/health`. It names the PR: a head
    the box could not find must not read as a head still waiting for CI.
    """
    got, fault = _send(f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}", token)
    if fault is None:
        body, _ = got
        sha = _nested_sha(body.get("head"))
        if sha:
            return sha, None
        unshown = False
        refused = f"GET /pulls/{number} answered no head sha"
    elif fault.stop or fault.backoff or fault.status not in REFUSED_STATUSES:
        # A rejected token or a spent budget is the answer, not a wrong route:
        # Actions would spend the same budget and report nothing it had read.
        return "", fault
    else:
        unshown = True
        refused = f"GitHub answered {fault.status} on GET /pulls/{number}"
    query = f"event=pull_request&per_page={_PAGE_SIZE}"
    if branch:
        # A branch name may carry `#` or `&`, which would end the query early.
        query += f"&branch={quote(branch, safe='/')}"
    page = f"https://api.github.com/repos/{owner}/{repo}/actions/runs?{query}"
    if (page, token) not in listings:
        listings[page, token] = _send(page, token)
    got, fault = listings[page, token]
    if fault is not None:
        refusal = unshown and _cannot_read(fault)
        if fault.status == 403 and not fault.backoff:
            return "", _Fetched(problem=_NO_ACTIONS_FOR_HEAD, status=403, refused=refusal)
        if refusal:
            return "", _Fetched(problem=fault.problem, status=fault.status, refused=True)
        return "", fault
    body, _ = got
    runs = body.get("workflow_runs")
    if not isinstance(runs, list):
        return "", _Fetched(problem="the box could not read GitHub checks: bad response",
                            status=200)
    wanted = _as_int(number)
    for run in runs:
        sha = _pr_run_head(run, wanted)
        if sha:
            return sha, None
    scope = f" on branch {branch}" if branch else ""
    total = body.get("total_count")
    if isinstance(total, int) and not isinstance(total, bool) and total > len(runs):
        tail = f"the newest {len(runs)} pull_request Actions runs{scope} did not list it"
    else:
        tail = f"no pull_request Actions run{scope} listed it"
    shown = _shown_pull(owner, repo, number)
    return "", _Fetched(problem=f"{HEAD_NOT_FOUND}: {refused} and {tail} ({shown})", status=200,
                        refused=unshown, unlisted=unshown)


def _pr_run_head(run, wanted: int | None) -> str:
    """The head a workflow run records for pull request `wanted`, else "".

    A run for a DIFFERENT pull request on the same branch is not this PR's head,
    so the number has to match — the branch alone is not the answer.
    """
    if wanted is None or not isinstance(run, dict):
        return ""
    for entry in run.get("pull_requests") or []:
        if not isinstance(entry, dict) or _as_int(entry.get("number")) != wanted:
            continue
        sha = _nested_sha(entry.get("head"))
        if sha:
            return sha
    return ""


def _nested_sha(value) -> str:
    """A `head` object's sha when it is one GitHub would recognise, else ""."""
    if not isinstance(value, dict):
        return ""
    sha = str(value.get("sha") or "").strip()
    return sha if _SHA.fullmatch(sha) else ""


def _as_int(value) -> int | None:
    """A PR number as an int. `True` is not 1 here: it is not a number."""
    if isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class _Verdict:
    def __init__(self, kind: str, detail: str = "", run_ref: str = "", sentence: str = ""):
        self.kind = kind
        self.detail = detail
        self.run_ref = run_ref
        self.sentence = sentence


def judge(runs: list, noun: str = "check-runs", one: str = "check",
          run_ref: str = "") -> _Verdict:
    """What one head's entries say. Both routes are judged here, alike.

    `noun` and `one` name what the entries are — check-runs, or Actions jobs —
    because the sentences they build are what an owner reads on a done refusal,
    and "no check-runs were found" would send a fine-grained token's owner back
    to a permission that does not exist. `run_ref` overrides the URL derived from
    the entries: the Actions route sets it to the workflow run, since a job's own
    `html_url` is a fragment of it.

    `absent` is zero entries. That is not a pass: a repository with no checks
    configured would otherwise sail through the done gate. An entry that has not
    completed — or a completed one with no conclusion — blocks a verdict even
    when a sibling has already failed, because the acceptance rule is that a
    still-running head writes nothing. The failure is recorded on the poll
    after every entry has finished.
    """
    if not runs:
        return _Verdict("absent", sentence=f"no {noun} were found")
    if not all(_settled(run) for run in runs):
        return _Verdict("wait", sentence=STILL_RUNNING)
    failing = [run for run in runs if _conclusion(run) in FAIL_CONCLUSIONS]
    if failing:
        detail = f"failing {one}: " + ", ".join(
            f"{_name(run, one)} ({_conclusion(run)})" for run in failing)
        ref = run_ref or next((str(run.get("html_url") or "") for run in failing
                               if str(run.get("html_url") or "")), "")
        return _Verdict("fail", detail=detail, run_ref=ref)
    ref = run_ref or (
        str((runs[0] or {}).get("html_url") or "") if isinstance(runs[0], dict) else "")
    return _Verdict("pass", detail=f"all {len(runs)} {noun} completed and none failed",
                    run_ref=ref)


def _settled(run) -> bool:
    if not isinstance(run, dict):
        return False
    return str(run.get("status") or "").lower() == "completed" and bool(_conclusion(run))


def _conclusion(run) -> str:
    return str(run.get("conclusion") or "").lower()


def _name(run, default: str = "check") -> str:
    return str(run.get("name") or default) if isinstance(run, dict) else default


def _candidates(db: Session) -> tuple[list[tuple[Item, str, str, str]], list[tuple]]:
    """Review items with a linked GitHub PR and no passing `suite_green` yet,
    split by whether the server knows the head.

    A recorded failure stays in the list. GitHub re-runs that head, and the
    later attempt is the verdict sign_off reads.

    The first list is `(item, head, owner, repo)` — what gets polled. The second
    is `(item, owner, repo, number, url)` for a PR whose head was never recorded,
    which `_lookup_head` asks GitHub about first (GRPH-1925). Dropping those was
    the defect: a PR that would never be polled looked exactly like one waiting
    for CI.
    """
    rows = db.scalars(select(Item).where(Item.status == "review")).all()
    known: list[tuple[Item, str, str, str]] = []
    unknown: list[tuple] = []
    origin = _origin_projects(db, {item.project_id for item in rows})
    projects: dict[str, str] = {}
    lab_projects: dict[str, str] = {}
    from app.services import gitlab as gitlab_svc
    lab_hosts = gitlab_svc.gitlab_hosts(db) if rows else set()
    for item in rows:
        if item.project_id in origin:
            # GRPH-2872. A project whose repo_url is on Origin named Origin as the source
            # of truth. GitHub is not asked about it, even when a mirror's PR link is on
            # the item: that link is not the repository the person chose.
            continue
        url = _pull_url(item)
        match = _GH_PR.search(url or "")
        if match is None:
            continue
        if origin_repo(db, item, projects):
            # GRPH-2871. The repository is on Cursor Origin: a green GitHub
            # Actions conclusion does not attest its head, so GitHub is not asked.
            continue
        if gitlab_repo(db, item, lab_projects, lab_hosts):
            # GRPH-2862. The repository is on GitLab: its pipelines attest its head
            # (`_poll_gitlab`), never a GitHub run on a mirror's pull request.
            continue
        sha = _head(item)
        if not sha:
            unknown.append((item, match.group(1), match.group(2), match.group(3), url))
            continue
        if _answered(item, sha):
            continue
        known.append((item, sha, match.group(1), match.group(2)))
    return known, unknown


def _origin_projects(db: Session, ids: set) -> set:
    """The ids among `ids` whose project's `repo_url` is on Origin (GRPH-2872)."""
    from app.services import projects as projects_svc
    if not ids:
        return set()
    rows = db.execute(select(Project.id, Project.repo_url).where(Project.id.in_(ids))).all()
    return {pid for pid, url in rows if projects_svc.is_origin_repo(url)}


def _pull_key(owner: str, repo: str, number: str) -> str:
    """The observation key for a PR whose head is unknown, and its poll key.

    It carries no commit, so it can never be read as one: `refusal_clause`
    matches a head row on the text after the last `@`, and this has none.
    """
    return f"{PULL_KEY_PREFIX}{owner.lower()}/{repo.lower()}#{number}"


def _pull_url(item) -> str:
    recorded = items_svc.recorded_pr_url(item)
    if _GH_PR.search(recorded or ""):
        return recorded
    for entry in item.evidence or []:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "")
        if items_svc.is_pr_url(url) and _GH_PR.search(url):
            return url
    return ""


def _head(item) -> str:
    recorded = (item.head_commit or "").strip()
    if _SHA.fullmatch(recorded):
        return recorded
    for commit in items_svc.pr_commits(item.evidence):
        if _SHA.fullmatch(commit):
            return commit
    return ""


def _suite_flag(item, sha: str) -> bool | None:
    """The newest `suite_green` `passed` flag at this head, or None.

    Evidence only grows, so the last flag is the latest attempt. `passed` has
    to be a real bool: a truthy string is not a verdict.
    """
    found: bool | None = None
    for receipt in items_svc.attestation_receipts(item.evidence):
        if str(receipt.get("commit") or "") != sha:
            continue
        for pred in receipt.get("predicates") or []:
            if not isinstance(pred, dict) or pred.get("name") != items_svc.CI_PREDICATE:
                continue
            passed = pred.get("passed")
            if passed is True or passed is False:
                found = passed
    return found


def _answered(item, sha: str) -> bool:
    """A passing `suite_green` at this head. Polling stops there.

    A failure is not an answer. GitHub re-runs the same head, and a pass on
    the later attempt is what sign_off reads. Stopping on the failure leaves
    that pass unrecorded and the item refused on the old one.
    """
    return _suite_flag(item, sha) is True


def _write(db: Session, item: Item, sha: str, verdict: _Verdict, *,
           adapter: str = ADAPTER) -> None:
    passed = verdict.kind == "pass"
    newest = _suite_flag(item, sha)
    # A pass is final. The same verdict again — a head that is still red — is
    # not appended on every gap, or a red PR would grow a receipt a minute.
    if newest is True or newest is passed:
        return
    # Direct service write, not a minted gate key and not an endpoint. The
    # boundary that demands `gate` is what stops an agent from forging this;
    # the process that enforces the gate is allowed to record what it read.
    items_svc.update_item(db, item.id, evidence=[{
        "kind": "attestation",
        "adapter": adapter,
        "commit": sha,
        "run_ref": verdict.run_ref,
        "predicates": [{
            "name": items_svc.CI_PREDICATE,
            "passed": verdict.kind == "pass",
            "detail": verdict.detail,
        }],
    }])


def _store_timings(db: Session, item: Item, sha: str, runs) -> None:
    """Keep the finished run's job times (GRPH-2979) from the read this loop already made.

    Never in the way of the gate: a timing that cannot be stored is dropped, and the
    `suite_green` write that follows still happens.
    """
    try:
        flow_ci.store(db, item, sha, runs or [])
    except Exception:  # noqa: BLE001 - a timing must never cost a verdict
        db.rollback()
        logger.warning("ci_pull: could not store CI timings for %s", item.id, exc_info=True)


def _headers(token: str) -> dict:
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": "graphban-api",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _header_map(resp) -> dict:
    raw = getattr(resp, "headers", None) or {}
    try:
        pairs = dict(raw).items()
    except (TypeError, ValueError):
        pairs = []
    return {str(key).lower(): str(value) for key, value in pairs}


def _rate_info(headers: dict) -> dict:
    """The `X-RateLimit-Limit` and the reset epoch (`Retry-After` first) a rate-limit answer
    carried. A missing figure is None, never a guess."""
    limit = reset = None
    try:
        limit = int(headers.get("x-ratelimit-limit") or "") or None
    except (TypeError, ValueError):
        pass
    wait = _backoff_seconds(headers)
    if wait > 0:
        reset = time.time() + wait
    return {"limit": limit, "reset": reset}


#: Identity -> the reset already recorded, so one rate limit is one event.
_rate_recorded: dict[str, float] = {}


def _record_rate_limit(db: Session, identity: str, rate: dict | None, backoff: float) -> None:
    """One `github_rate_limited` event per rate limit: the limit, the identity (the holder's
    key, never a token) and the reset. The backoff set beside it stops every GitHub call
    until the reset; a build that needs no GitHub call never reaches here."""
    if rate is None:
        return
    reset = rate.get("reset") or (time.time() + (backoff or 60.0))
    with _lock:
        if _rate_recorded.get(identity, 0.0) >= reset - 1.0:
            return
        _rate_recorded[identity] = reset
    from datetime import datetime, timezone
    from app.services import events as events_svc
    events_svc.record(
        db, actor_type="system", actor_label="ci_pull", surface="system",
        action="github_rate_limited", target_type="github", target_id=identity,
        meta={"limit": rate.get("limit"), "identity": identity,
              "reset_at": datetime.fromtimestamp(reset, timezone.utc).isoformat(
                  timespec="seconds").replace("+00:00", "Z")})


def _backoff_seconds(headers: dict) -> float:
    """Seconds to wait, from Retry-After or a spent `X-RateLimit-Remaining`. 0 if neither."""
    try:
        retry = float(headers.get("retry-after") or 0)
    except (TypeError, ValueError):
        retry = 0.0
    if retry > 0:
        return retry
    if str(headers.get("x-ratelimit-remaining") or "") != "0":
        return 0.0
    try:
        reset = float(headers.get("x-ratelimit-reset") or 0)
    except (TypeError, ValueError):
        return 0.0
    delay = reset - time.time()
    return delay if delay > 0 else 0.0


def _blame_all(db: Session, candidates, sentence: str) -> None:
    groups: dict[str, list] = {}
    for item, exact, owner, repo in candidates:
        key = f"{owner.lower()}/{repo.lower()}@{exact.lower()}"
        groups.setdefault(key, []).append((item, exact))
    _blame_groups(db, groups, sentence)


def _blame_pulls(db: Session, headless, sentence: str) -> None:
    """The same for a PR whose head the loop could not find: keyed by the PR,
    because there is no commit to key it by."""
    if not headless:
        return
    groups = {_pull_key(owner, repo, number): []
              for _item, owner, repo, number, _url in headless}
    _blame_groups(db, groups, sentence)


def _blame_groups(db: Session, groups: dict, sentence: str) -> None:
    for key in groups:
        _upsert(db, key, sentence)
    db.commit()


def _clear_observation(db: Session, key: str) -> None:
    row = db.get(CiPullNote, key)
    if row is not None:
        db.delete(row)
        db.commit()


def _set_last_error(db: Session, text: str, *, recover: bool = False) -> None:
    if recover:
        db.rollback()
    _upsert(db, LAST_ERROR_KEY, text)
    db.commit()


def _upsert(db: Session, key: str, body: str) -> None:
    row = db.get(CiPullNote, key)
    if row is None:
        db.add(CiPullNote(key=key, body=body, updated_at=utcnow()))
    else:
        row.body = body
        row.updated_at = utcnow()


def _read_backoff() -> float:
    with _lock:
        return _backoff_until


def _set_backoff(until: float) -> None:
    global _backoff_until
    with _lock:
        _backoff_until = max(_backoff_until, until)


def _due(key: str, clock: float) -> bool:
    with _lock:
        if clock < _backoff_until:
            return False
        return clock >= _next_poll.get(key, 0.0)


def _mark_polled(key: str, clock: float) -> None:
    with _lock:
        _next_poll[key] = clock + _poll_gap()


# ---- pull requests GitHub refuses (GRPH-3144) ----------------------------------------------

class _Refusal:
    """One poll key GitHub refused: how long it waits, and what was known when it was asked."""

    def __init__(self, *, wait: float, until: float, known: frozenset, problem: str,
                 clock: float = 0.0):
        self.clock = clock  # the pass clock it was set on; `_store` measures the wait from it
        self.wait = wait
        self.until = until
        self.known = known
        self.problem = problem


def _forget_refusal(key: str, db: Session | None = None) -> None:
    """Drop the refusal of `key` and its poll time: it is due now. With `db`, its stored
    wait goes too."""
    with _lock:
        had = _refused.pop(key, None) is not None
        _next_poll.pop(key, None)
    if had and db is not None:
        _unstore(db, key)


def _unstore(db: Session, key: str) -> None:
    try:
        db.execute(delete(CiPullNote).where(CiPullNote.key == REFUSAL_KEY_PREFIX + key))
        db.commit()
    except Exception:  # noqa: BLE001 — a wait that stays stored only costs one read
        db.rollback()
        logger.warning("ci pull could not drop a stored wait", exc_info=True)


def _store(db: Session, key: str, refusal: "_Refusal") -> None:
    """Store the wait: when it ends on the wall clock, how long it was, the digests of what
    was known, and the sentence. Never a token, and never what a token is made of."""
    left = max(refusal.until - refusal.clock, 0.0)
    body = json.dumps({"wait": refusal.wait, "until": _wall() + left,
                       "known": sorted(refusal.known),
                       "problem": _stored_problem(refusal.problem)})
    try:
        _upsert(db, REFUSAL_KEY_PREFIX + key, body)
        db.commit()
    except Exception:  # noqa: BLE001 — the wait still holds in memory
        db.rollback()
        logger.warning("ci pull could not store a wait", exc_info=True)


def _hydrate(db: Session, clock: float) -> None:
    """Load the stored waits once per process, onto this process's clock."""
    global _hydrated
    with _lock:
        if _hydrated:
            return
        _hydrated = True
    try:
        rows = db.execute(select(CiPullNote.key, CiPullNote.body, CiPullNote.updated_at).where(
            CiPullNote.key.like(f"{REFUSAL_KEY_PREFIX}%"))).all()
    except Exception:  # noqa: BLE001 — without them this pass asks again, as it used to
        db.rollback()
        logger.warning("ci pull could not load stored waits", exc_info=True)
        return
    now = _wall()
    old = utcnow() - REFUSAL_KEEP
    stale: list[str] = []
    for note_key, body, at in rows:
        key = note_key[len(REFUSAL_KEY_PREFIX):]
        try:
            data = json.loads(body)
            wait, until = float(data["wait"]), float(data["until"])
            known = frozenset(str(k) for k in data["known"])
            problem = _stored_problem(str(data["problem"]))
        except (ValueError, TypeError, KeyError):
            stale.append(note_key)
            continue
        if fs._aware(at) is not None and fs._aware(at) < old:
            stale.append(note_key)
            continue
        ends = clock + (until - now)
        with _lock:
            if key in _refused:
                continue
            _refused[key] = _Refusal(wait=wait, until=ends, known=known, problem=problem,
                                     clock=clock)
            _next_poll[key] = max(_next_poll.get(key, 0.0), ends)
    if stale:
        try:
            db.execute(delete(CiPullNote).where(CiPullNote.key.in_(stale)))
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()


def _just_linked(item) -> bool:
    """The item's pull request was linked within the first wait. Its workflow run may not have
    registered yet, and for a token with Actions: Read only that run is what names the head."""
    at = fs._aware(item.pr_linked_at)
    return at is not None and utcnow() - at < timedelta(seconds=REFUSED_FIRST_SECONDS)


class _Waits:
    """The refusals of one pass. It reads the database and never asks GitHub."""

    def __init__(self, db: Session, clock: float):
        self.db = db
        self.clock = clock
        self._access: dict[tuple[str, str, str], str] = {}
        _hydrate(db, clock)

    def held(self, key: str, items: list, owner: str, repo: str) -> str:
        """Why `key` is not asked about in this pass, or "" when no refusal holds it.

        A fact that was not there when GitHub refused (see `_facts`) ends the wait at once.
        """
        with _lock:
            refusal = _refused.get(key)
        if refusal is None:
            return ""
        if not self._facts(items, owner, repo) <= refusal.known:
            _forget_refusal(key, self.db)
            return ""
        return refusal.problem if self.clock < refusal.until else ""

    def refuse(self, key: str, items: list, owner: str, repo: str, problem: str, *,
               soon: bool = False) -> None:
        """GitHub refused `key`: wait twice as long as last time. The first wait is
        `REFUSED_FIRST_SECONDS`, or the poll gap when an answer may be about to appear
        (`soon`) or was there within that time."""
        known = self._facts(items, owner, repo)
        gap = _poll_gap()
        with _lock:
            read = _read_at.get(key)
            soon = soon or (read is not None and self.clock - read < REFUSED_FIRST_SECONDS)
            last = _refused.get(key)
            wait = max(gap, 0.0 if soon else REFUSED_FIRST_SECONDS,
                       last.wait * 2 if last is not None else 0.0)
            wait = min(wait, max(gap, REFUSED_MAX_SECONDS))
            refusal = _Refusal(wait=wait, until=self.clock + wait, known=known,
                               problem=problem, clock=self.clock)
            _refused[key] = refusal
            _next_poll[key] = self.clock + wait
        _store(self.db, key, refusal)

    def follow(self, key: str, other: str, items: list, owner: str, repo: str) -> None:
        """Hold `key` for exactly as long as `other` is held."""
        known = self._facts(items, owner, repo)
        with _lock:
            lead = _refused.get(other)
            if lead is None:
                return
            refusal = _Refusal(wait=lead.wait, until=lead.until, known=known,
                               problem=lead.problem, clock=lead.clock)
            _refused[key] = refusal
            _next_poll[key] = lead.until
        _store(self.db, key, refusal)

    def read(self, key: str) -> None:
        """GitHub answered for `key`: the next refusal starts from the first wait."""
        with _lock:
            had = _refused.pop(key, None) is not None
            _read_at[key] = self.clock
        if had:
            _unstore(self.db, key)

    def _facts(self, items: list, owner: str, repo: str) -> frozenset:
        """What could change GitHub's answer: each item's head, branch and pull requests, and
        the access its project has to the repository."""
        facts: set[tuple] = set()
        for item in items:
            facts.add(("head", item.id, _head(item)))
            facts.add(("branch", item.id, (item.branch or "").strip()))
            facts.update(("pull", item.id, pull) for pull in _carried_pull_keys(item))
            facts.add(("access", item.id, self._access_of(str(item.project_id or ""),
                                                          owner, repo)))
        return frozenset(hashlib.sha256(repr(f).encode()).hexdigest()[:16] for f in facts)

    def _access_of(self, project_id: str, owner: str, repo: str) -> str:
        """A digest of where the repository's token comes from (`_github_token`), never of a
        minted token: those rotate every hour and read the same repositories."""
        k = (project_id, owner.lower(), repo.lower())
        if k not in self._access:
            from app.services import github_app
            url = f"{GITHUB_HOST}/{k[1]}/{k[2]}"
            row = github_app.get_row(self.db)
            granted = [(i.id, i.holder, i.holder_deployment_id, i.key_fingerprint,
                        sorted(str(p) for p in i.permissions or []), i.base_hash)
                       for i in _github_grants(self.db, project_id, url)]
            # The last measured reach too: "Check" on the settings page after the App was
            # installed on the repository is the one sign of that this box is given.
            reach = [(name.lower(), answer.get("state"), answer.get("installation_id"))
                     for name, answer in ((row.reach if row is not None else None) or {}).items()
                     if name.lower() == f"{k[1]}/{k[2]}" and isinstance(answer, dict)]
            app = (row.app_id, row.key_fingerprint, str(row.key_updated_at),
                   github_app.connected(row), reach) if row is not None else None
            installed = self.db.scalar(select(Installation.id).where(
                Installation.connector == "github").limit(1)) is not None
            self._access[k] = hashlib.sha256(repr(
                (granted, app, installed, (settings.github_token or "").strip())
            ).encode()).hexdigest()
        return self._access[k]


# ---- Cursor Origin (GRPH-2871, GRPH-P136 "Origin") -------------------------------------------
#
# A repository whose `repo_url` is `cursor.com/…` is hosted on Cursor Origin. Its checks are
# read from Origin's API with a token the installation holder mints; GitHub is never asked,
# so a green GitHub Actions run cannot attest such a head. With no Origin installation
# granted on the repository the pass says so and makes no call at all.

#: Per-installation Origin backoff, on the same monotonic clock as the poll floor. While an
#: installation is inside it no Origin call is made for it (GRPH-P136: `origin_rate_limited`).
_origin_backoff: dict[str, float] = {}
ORIGIN_NOT_INSTALLED = (
    "the box could not read checks: {repo} is hosted on Cursor Origin and no Origin "
    "installation is granted on it, so GitHub is not asked and nothing attests its head")


def _origin_pull_key(owner: str, repo: str, number: str) -> str:
    return f"{PULL_KEY_PREFIX}{ORIGIN_HOST}/{owner.lower()}/{repo.lower()}#{number}"


def _is_origin(repo: str | None) -> bool:
    return (repo or "").lower().startswith(f"{ORIGIN_HOST}/")


def origin_repo(db: Session, item, projects: dict[str, str] | None = None) -> str:
    """`cursor.com/…` when `item`'s repository is hosted on Cursor Origin, else "".

    The pull request URL decides first (an Origin PR is Origin). Otherwise the item's own
    `repo`, or — when it names none — the project's `repo_url`: a person who set that to
    `cursor.com/…` named Origin as the source of truth, whatever host the PR link names.
    """
    match = _ORIGIN_PR.search(_any_pull_url(item))
    if match:
        return f"{ORIGIN_HOST}/codebase/{match.group(1)}/{match.group(2)}".lower()
    own = (getattr(item, "repo", None) or "").strip().lower()
    if own:
        return own if _is_origin(own) else ""
    cache = projects if projects is not None else {}
    pid = item.project_id
    if pid not in cache:
        project = db.get(Project, pid)
        cache[pid] = ((project.repo_url if project is not None else "") or "").strip().lower()
    return cache[pid] if _is_origin(cache[pid]) else ""


def _any_pull_url(item) -> str:
    recorded = items_svc.recorded_pr_url(item)
    if recorded:
        return recorded
    for entry in item.evidence or []:
        if isinstance(entry, dict) and items_svc.is_pr_url(str(entry.get("url") or "")):
            return str(entry.get("url") or "")
    return ""


def _origin_owner_name(repo: str) -> tuple[str, str]:
    parts = [p for p in repo.split("/") if p]
    return (parts[-2], parts[-1]) if len(parts) >= 3 else ("", "")


def _origin_candidates(db: Session):
    """Review items on an Origin repository with a linked pull request and no passing
    `suite_green` at their head: `(item, head, repo)`, and `(item, repo, pull_key)` for
    the ones whose head was never recorded."""
    rows = db.scalars(select(Item).where(Item.status == "review")).all()
    known, headless = [], []
    projects: dict[str, str] = {}
    for item in rows:
        url = _any_pull_url(item)
        if not url:
            continue
        repo = origin_repo(db, item, projects)
        if not repo:
            continue
        sha = _head(item)
        if not sha:
            match = _ORIGIN_PR.search(url) or _GH_PR.search(url)
            if match:
                key = (_origin_pull_key if _ORIGIN_PR.search(url) else _pull_key)(
                    match.group(1), match.group(2), match.group(3))
                headless.append((item, repo, key))
            continue
        if _answered(item, sha):
            continue
        known.append((item, sha, repo))
    return known, headless


def _origin_installation(db: Session, project_id: str, repo: str):
    """The Origin installation granted on this project's `repo`, or None."""
    rows = db.execute(
        select(Installation, InstallationGrant)
        .join(InstallationGrant, InstallationGrant.installation_id == Installation.id)
        .where(Installation.connector == "origin",
               InstallationGrant.project_id == project_id)
        .order_by(Installation.id)).all()
    for inst, grant in rows:
        if (grant.repo_url or "").strip().lower() == repo:
            return inst
    return None


def _poll_origin(db: Session, clock: float) -> None:
    known, headless = _origin_candidates(db)
    if not known and not headless:
        return
    problems: list[str] = []
    for item, repo, key in headless:
        sentence = (f"the box could not read Origin checks: no head commit is recorded for "
                    f"the pull request on {repo}")
        _upsert(db, key, sentence)
        problems.append(sentence)
    db.commit()

    groups: dict[str, list[tuple[Item, str]]] = {}
    meta: dict[str, tuple[str, str, str]] = {}
    for item, exact, repo in known:
        key = f"{repo}@{exact.lower()}"
        if key not in groups:
            groups[key] = []
            meta[key] = (repo, exact.lower(), item.project_id)
        groups[key].append((item, exact))

    for key, members in groups.items():
        if not _due(key, clock):
            continue
        repo, sha, project_id = meta[key]
        inst = _origin_installation(db, project_id, repo)
        if inst is None:
            # Not marked polled: an installation granted a minute from now is read at once.
            sentence = ORIGIN_NOT_INSTALLED.format(repo=repo)
            _blame_groups(db, {key: members}, sentence)
            problems.append(sentence)
            continue
        with _lock:
            until = _origin_backoff.get(inst.id, 0.0)
        if clock < until:
            continue
        _mark_polled(key, clock)
        from app.services import installation_sync
        # On demand (GRPH-2870): the cached token while it is live, a mint once it is missing
        # or past `expires_at`. A poll that outlives one 15-minute token mints on its next call.
        minted = installation_sync.forge_token(db, installation_id=inst.id, repo=repo)
        if minted.reason == "rate_limited":
            # The holder is inside a forge backoff: no Origin call for this identity before it.
            with _lock:
                _origin_backoff[inst.id] = max(_origin_backoff.get(inst.id, 0.0), clock + 60.0)
            sentence = (f"the box could not read Origin checks: origin_rate_limited until "
                        f"{minted.reset_at or 'an unstated reset'}")
            _blame_groups(db, {key: members}, sentence)
            problems.append(sentence)
            continue
        if minted.status != "ok" or not minted.token:
            why = minted.reason or minted.status
            if minted.detail:
                why = f"{why}: {minted.detail}"
            sentence = f"the box could not read Origin checks: no token for {repo} ({why})"
            _blame_groups(db, {key: members}, sentence)
            problems.append(sentence)
            continue
        owner, name = _origin_owner_name(repo)
        fetched = _fetch_origin(owner, name, sha, minted.token)
        if fetched.status == 401:
            # Origin no longer takes this token though the cache calls it live: the next
            # poll mints instead of handing the dead one out until it expires.
            installation_sync.forget_token(db, installation_id=inst.id, repo=repo)
        if fetched.backoff:
            with _lock:
                _origin_backoff[inst.id] = max(_origin_backoff.get(inst.id, 0.0),
                                               clock + fetched.backoff)
        if fetched.problem:
            _blame_groups(db, {key: members}, fetched.problem)
            problems.append(fetched.problem)
            continue
        verdict = judge(fetched.runs or [], noun="Origin check-runs", one="check")
        if verdict.kind in ("pass", "fail"):
            for item, exact in members:
                _store_timings(db, item, exact, fetched.runs)
                _write(db, item, exact, verdict, adapter=ORIGIN_ADAPTER)
            _clear_observation(db, key)
        else:
            sentence = verdict.sentence.replace("GitHub checks", "Origin checks")
            _blame_groups(db, {key: members}, sentence)
    if problems:
        row = db.get(CiPullNote, LAST_ERROR_KEY)
        if row is None or not row.body:
            _set_last_error(db, problems[0])


def _fetch_origin(owner: str, name: str, sha: str, token: str) -> _Fetched:
    """One head's check runs from Origin. Never GitHub, whatever the token."""
    url = (f"{ORIGIN_API}/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
           f"/commits/{sha}/check-runs")
    try:
        resp = httpx.get(url, headers={"Accept": "application/json",
                                       "User-Agent": "graphban-api",
                                       "Authorization": f"Bearer {token}"},
                         timeout=_FETCH_TIMEOUT)
    except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
        return _Fetched(problem=f"the box could not read Origin checks: {type(exc).__name__}")
    headers = _header_map(resp)
    status = int(getattr(resp, "status_code", 0) or 0)
    if status == 429 or (status == 403 and _backoff_seconds(headers)):
        wait = _backoff_seconds(headers) or 60.0
        reset = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + wait))
        return _Fetched(problem=f"the box could not read Origin checks: origin_rate_limited "
                                f"until {reset}", backoff=wait)
    if status != 200:
        return _Fetched(problem=f"the box could not read Origin checks: Origin answered {status}",
                        status=status)
    try:
        body = resp.json()
    except (ValueError, TypeError):
        return _Fetched(problem="the box could not read Origin checks: bad response")
    runs = body.get("check_runs") if isinstance(body, dict) else body
    if not isinstance(runs, list):
        return _Fetched(problem="the box could not read Origin checks: bad response")
    return _Fetched(runs=runs, noun="Origin check-runs")


# ---- GitLab (GRPH-2862, GRPH-P136 "GitLab") -------------------------------------------------
#
# A repository on `gitlab.com`, or on any other GitLab host a person named on an installation,
# has its pipelines read from GitLab for the head commit, with the token the installation's
# holder gives (`installation_sync.forge_token`: this box mints when it holds the service
# account's token, the org mints otherwise). The verdict is the same `suite_green`
# attestation, under the `gitlab` adapter. A missing token writes nothing and names the holder.

#: Per-installation GitLab backoff, on the poll clock. No GitLab call for it while inside.
_gitlab_backoff: dict[str, float] = {}
GITLAB_NOT_INSTALLED = (
    "the box could not read GitLab pipelines: {repo} is on GitLab and no GitLab installation "
    "is granted on it, so there is no holder to ask for a token and nothing attests its head")


def gitlab_repo(db: Session, item, projects: dict[str, str] | None = None,
                hosts: set[str] | None = None) -> str:
    """The normalized `host/group/…/project` when `item`'s repository is on GitLab, else "".

    The item's own `repo`, or its project's `repo_url` when it names none."""
    from app.services import gitlab
    from app.services import projects as projects_svc

    raw = (getattr(item, "repo", None) or "").strip()
    if not raw:
        cache = projects if projects is not None else {}
        if item.project_id not in cache:
            project = db.get(Project, item.project_id)
            cache[item.project_id] = (project.repo_url if project is not None else "") or ""
        raw = cache[item.project_id]
    try:
        repo = projects_svc.normalize_repo_url(raw) or ""
    except ValueError:
        return ""
    if hosts is None:
        hosts = gitlab.gitlab_hosts(db)
    host, _, path = repo.partition("/")
    return repo if repo and "/" in path and host in hosts else ""


def _gitlab_candidates(db: Session) -> list[tuple[Item, str, str]]:
    """Review items on a GitLab repository with a recorded head and no passing `suite_green`
    there: `(item, head, repo)`."""
    from app.services import gitlab

    rows = db.scalars(select(Item).where(Item.status == "review")).all()
    out: list[tuple[Item, str, str]] = []
    projects: dict[str, str] = {}
    hosts = gitlab.gitlab_hosts(db) if rows else set()
    for item in rows:
        repo = gitlab_repo(db, item, projects, hosts)
        if not repo:
            continue
        sha = _head(item)
        if not sha or _answered(item, sha):
            continue
        out.append((item, sha, repo))
    return out


def _poll_gitlab(db: Session, clock: float, *,
                 transport: httpx.BaseTransport | None = None) -> None:
    from app.services import gitlab, installation_sync

    known = _gitlab_candidates(db)
    if not known:
        return
    groups: dict[str, list[tuple[Item, str]]] = {}
    meta: dict[str, tuple[str, str, str]] = {}
    for item, exact, repo in known:
        key = f"{repo}@{exact.lower()}"
        if key not in groups:
            groups[key] = []
            meta[key] = (repo, exact.lower(), item.project_id)
        groups[key].append((item, exact))

    problems: list[str] = []
    for key, members in groups.items():
        if not _due(key, clock):
            continue
        repo, sha, project_id = meta[key]
        inst = gitlab.installation_for(db, project_id, repo)
        if inst is None:
            sentence = GITLAB_NOT_INSTALLED.format(repo=repo)
            _blame_groups(db, {key: members}, sentence)
            problems.append(sentence)
            continue
        with _lock:
            until = _gitlab_backoff.get(inst.id, 0.0)
        if clock < until:
            continue
        _mark_polled(key, clock)
        minted = installation_sync.forge_token(db, installation_id=inst.id, repo=repo)
        if minted.status != "ok" or not minted.token:
            # No token: nothing is read and nothing is written. The holder is named, and no
            # other credential (a stored copy, `gh`, GitHub) is tried in its place.
            if minted.reason in ("rate_limited", gitlab.RATE_LIMITED):
                with _lock:
                    _gitlab_backoff[inst.id] = max(_gitlab_backoff.get(inst.id, 0.0),
                                                   clock + 60.0)
            why = minted.reason or minted.status
            if minted.detail:
                why = f"{why}: {minted.detail}"
            sentence = (f"the box could not read GitLab pipelines: no token from the holder "
                        f"({gitlab.holder_words(db, inst)}) for {repo} ({why})")
            _blame_groups(db, {key: members}, sentence)
            problems.append(sentence)
            continue
        read = gitlab.read_pipeline(repo, sha, minted.token, transport=transport)
        if read.status == 401:
            installation_sync.forget_token(db, installation_id=inst.id, repo=repo)
        if read.unreachable:
            # GRPH-2863: the project is `unreachable` for the token, with that reason — never
            # an empty pipeline list. The grant says so and the cached token is dropped.
            installation_sync.forget_token(db, installation_id=inst.id, repo=repo)
            gitlab.mark_unreachable(db, inst, repo)
        if read.backoff:
            with _lock:
                _gitlab_backoff[inst.id] = max(_gitlab_backoff.get(inst.id, 0.0),
                                               clock + read.backoff)
        if read.jobs is None:
            _blame_groups(db, {key: members}, read.problem)
            problems.append(read.problem)
            continue
        verdict = judge(read.jobs, noun="GitLab pipeline jobs", one="job",
                        run_ref=read.run_ref)
        if verdict.kind in ("pass", "fail"):
            for item, exact in members:
                _store_timings(db, item, exact, read.jobs)
                _write(db, item, exact, verdict, adapter=GITLAB_ADAPTER)
            _clear_observation(db, key)
        else:
            sentence = verdict.sentence.replace("GitHub checks", "GitLab pipelines")
            _blame_groups(db, {key: members}, sentence)
    if problems:
        row = db.get(CiPullNote, LAST_ERROR_KEY)
        if row is None or not row.body:
            _set_last_error(db, problems[0])
