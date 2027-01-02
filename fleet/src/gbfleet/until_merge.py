"""Merge, the pull request and CI for `gbfleet until` (split from `until.py`, GRPH-2455).

Whether an item's work is already in the base, the pull request that carries it, the CI
verdict on its head, red-run reopen and bounce, external checks, and a branch that is gone.
"""

from __future__ import annotations

import os
import re
import subprocess
import json
import math
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from . import deps
from . import drain_outcome as outcome_mod
from . import worktree as wt_mod
from . import observe
from . import waits as wait_mod
from . import warm as warm_mod
from . import watchdog as watchdog_mod
from . import watcher as watcher_mod
from .client import Graphban, NotPermitted, ServerUnreachable, ToolFailed
from .client import moved as listed_row_moved
from .state import repo_key, repo_root, state_root
from .supervisor import Wave, ci_wait

def verified_merges_path(repo: Path | str, state: Path | str | None = None) -> Path:
    """Where GRPH-1645's merge receipts persist between `until` processes.

    GRPH-2320: the CLI and the service never pass `state`, and this used to answer None
    for that case — so the receipts lived in memory only, and a line drain restarted every
    poll interval re-emitted `already merged and recorded` for every long-merged item on
    every cycle. With no `state` the file lives in the default state root beside the lock
    and the children roster, keyed per repository like them.
    """
    if state:
        return Path(state) / "verified-merges.json"
    return state_root() / f"{repo_key(repo_root(repo))}.verified-merges.json"


def _attested_here(entry: dict, branch: str) -> bool:
    """Is this evidence entry about `branch`? (GRPH-983, reading 2)

    A CI attestation records the ref it ran on in its predicate detail — `CI passed on <branch>
    at <sha>` — so an attestation naming a DIFFERENT branch is about a different PR and says
    nothing about this item. An entry that names no branch is believed: receipts written before
    the ref was recorded are still good evidence, and refusing them would trade one false
    reading for another.
    """
    if not branch:
        return True
    named = str(entry.get("branch") or "").strip()
    if not named:
        # Receipts written before the field existed carry the ref only in the predicate prose.
        # Read as a fallback, never as the primary: a consumer that depended on this regex
        # would read every receipt as unnamed after a wording change, and unnamed is the
        # BELIEVED case — the guard would switch itself off silently.
        for pred in entry.get("predicates") or []:
            if not isinstance(pred, dict):
                continue
            found = re.search(r"CI passed on (\S+) at ", str(pred.get("detail") or ""))
            if found:
                named = found.group(1)
                break
    return not named or named == branch


def _tip(repo: Path, ref: str) -> str:
    """The commit `ref` names in this clone, or "" when git cannot say."""
    if not ref:
        return ""
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            cwd=str(repo), capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def _names_token(text: str, token: str) -> bool:
    """True when `token` appears as its own token, not as a prefix of a longer key."""
    if not token:
        return False
    return re.search(rf"(?<![\w/.-]){re.escape(token)}(?![\w/.-])", text) is not None


def _url_text_names_item(entry: dict, details: dict, propose_mod) -> bool:
    """Does this url receipt's own text say it is about this item?

    The supervisor writes "draft PR opened by gbfleet for <branch>". A receipt that
    names another item's key — "opened PR #803 for GRPH-891" on GRPH-890 — does not.
    """
    detail = str(entry.get("detail") or "")
    branch = str(details.get("branch") or "").strip()
    key = str(details.get("id") or "").strip()
    if branch and propose_mod._receipt_branch(detail) == branch:
        return True
    return _names_token(detail, key) or _names_token(detail, branch)


def _pr_text_names_item(pr: dict, item_id: str) -> bool:
    """Does the forge's title or body name this item, as its own token?

    A branch lookup returns the PR whose head is that branch. On a shared branch
    that PR is another item's merge: GRPH-890's branch `gb/p45-followups` resolves
    to PR #920, which names GRPH-990/995/996 and not GRPH-890. The head equalling
    the branch is how the forge found the PR, not proof it is this item's. An
    empty title and body names nothing, and that is not a match.
    """
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    return _names_token(text, item_id)


def _pr_label(pr: dict, selector: str) -> str:
    number = pr.get("number")
    if isinstance(number, int) or (isinstance(number, str) and str(number).isdigit()):
        return f"#{int(number)}"
    found = re.search(r"/pull/(\d+)", selector or str(pr.get("url") or ""))
    return f"#{found.group(1)}" if found else (selector or "PR")


def _merge_sha(pr: dict) -> str:
    got = pr.get("mergeCommit")
    if isinstance(got, dict) and str(got.get("oid") or "").strip():
        return str(got["oid"]).strip()
    return str(pr.get("headRefOid") or "").strip()


def _merged_line(pr: dict, selector: str, carrier: str) -> str:
    """"PR #900 (a url receipt) is MERGED at c0ffee000000" — carrier and sha, named."""
    sha = _merge_sha(pr)
    at = f" at {sha}" if sha else ""
    return f"PR {_pr_label(pr, selector)} ({carrier}) is MERGED{at}"


def _merged_pr_of(details: dict, repo: Path) -> str:
    """Why this item's own PR is MERGED, or "".

    Candidates, in order: the item's `pr` field (its own, by declaration), every
    `/pull/` url receipt, then the item's branch. A url receipt is believed only
    when its text names this item's key or its branch, or the forge reports
    `headRefName` equal to that branch. A PR found by the branch name is believed
    only when its title or body names this item — the head match is the lookup.
    A MERGED PR that fails its check gets `in_base_ignored` and is skipped, so a
    sibling receipt, or a sibling PR that shares the branch, cannot hide this
    item's own PR and cannot hold the item.

    The receipt stays. Evidence only appends, so an item already poisoned this way
    (GRPH-890, and any sibling of it) becomes delegable by not believing the
    receipt — there is nothing to retract.

    A declared `pr` is the only candidate when it is set. That is the PR the item
    named, and a url beside it is not a second opinion, the same rule `pr_selector`
    already uses. Only a definitive MERGED counts; an open PR or an unreachable
    forge is "".
    """
    from . import propose as propose_mod

    branch = str(details.get("branch") or "").strip()
    declared = str(details.get("pr") or "").strip()
    candidates: list[tuple[str, str, dict | None]] = []
    if declared:
        candidates.append((declared, "the item's pr", None))
    else:
        for entry in details.get("evidence") or []:
            if not isinstance(entry, dict) or entry.get("kind") != "url":
                continue
            url = str(entry.get("url") or "").strip()
            if "/pull/" not in url:
                continue
            candidates.append((url, "a url receipt", entry))
        if branch:
            candidates.append((branch, "the item's branch", None))

    item_id = str(details.get("id") or "")
    for selector, carrier, entry in candidates:
        pr, _err = propose_mod.view(repo, selector)
        if not isinstance(pr, dict):
            continue
        merged = str(pr.get("state") or "").upper() == "MERGED"
        if entry is not None:
            ours = _url_text_names_item(entry, details, propose_mod)
            head = str(pr.get("headRefName") or "").strip()
            # About this item only. `if False` here believes every url receipt.
            if not ours and not (branch and head == branch):
                if merged:
                    observe.emit(
                        "in_base_ignored", item=item_id,
                        detail=_merged_line(pr, selector, carrier),
                    )
                continue
        # About this item only. `if False` here believes every PR the branch names.
        # The head equalling the branch is how the forge found the PR, not proof.
        if carrier == "the item's branch" and not _pr_text_names_item(pr, item_id):
            if merged:
                observe.emit(
                    "in_base_ignored", item=item_id,
                    detail=_merged_line(pr, selector, carrier),
                )
            continue
        if merged:
            return _merged_line(pr, selector, carrier)
        if entry is None and carrier == "the item's pr":
            return ""
    return ""


def _in_base_reason(details: dict, repo: Path | None, base: str) -> str:
    """Why this item's work is already in `base`, or "" when it is not.

    The string names the signal that matched and what it believed (GRPH-1024), and
    for a forge match the carrier and the sha (GRPH-1023), so a hold can be read
    without the source. "" is "not in the base". No repo or no base is also "", and
    that is not a hold: a clone that cannot look must not read as merged. Empty also
    covers "this clone cannot tell" (`reaches` is None). `_already_in_base` is this
    answer as a bool.

    A git-merged item still `next` (waiting on sign-off) is not a new build.

    GRPH-930: a squash merge rewrites the SHA, so `reaches` returns False for a commit
    whose work IS in the base via the squash. When the forge says the PR is MERGED, the
    work is carried by the squash SHA — same fallback as `deps.check` (GRPH-868). Without
    it, a squash-merged item still `next` would be re-delegated and rebuilt for nothing.

    GRPH-983 closes two ways this said "delivered" about work that did not exist. Both cost
    real items, and both presented as a supervisor exiting `idle, spawned 0` with ready work
    on the board — the failure looking exactly like having nothing to do.

    1. **An empty branch.** A branch cut from the base and never committed to still points AT
       the base, so it is trivially an ancestor and `reaches` says True. A child that produced
       nothing marked its item delivered. Counting the branch's own commits does NOT separate
       the two — once a branch merges, `rev-list base..branch` is 0 for the same reason — so
       the branch's ancestry is treated as necessary and never sufficient: it needs a receipt
       that work existed. Wave p48a left GRPH-982/983/984/985 undelegable this way in one wave.

    2. **A sibling PR's attestation.** An attestation says CI ran green on a sha, not that the
       sha implements this item, and CI attaches receipts by scanning a PR body for item keys —
       so a PR that merely MENTIONS an id, including to say "this is not that item", leaves a
       merged sha here. GRPH-955 was made permanently undelegable by two of my own PRs that
       way, and evidence only appends, so it could not be undone: the work had to be re-filed
       as GRPH-981 and the item's bounce history was lost. An attestation that NAMES a branch
       is therefore only believed about that branch. One with no branch recorded is still
       believed, because refusing it would drop the receipts written before that was recorded.

    3. **A sibling PR's url, and a sibling PR that shares the branch (GRPH-1023).**
       GRPH-983 hardened the attestation. The url carrier was the same hole, and so is
       the branch lookup behind it: `gh pr view <branch>` returns whichever PR has that
       head. GRPH-890 carried one url whose text says it belongs to GRPH-891 (PR #803,
       head `fix/release-notes-squash`). Ignoring that url still left the branch
       `gb/p45-followups`, whose merged PR #920 names GRPH-990/995/996 and not GRPH-890.
       Believing it held the item and the wave exited idle. `_merged_pr_of` believes a
       url about this item only, and a branch-found PR only when its title or body names
       this item. The poisoned receipt stays and is not believed.
    """
    if not base or repo is None:
        return ""
    from .worktree import reaches as wt_reaches

    branch = str(details.get("branch") or "").strip()
    # COMMIT-BEARING only. A plain `note`, or a `test` receipt with no commit, says nothing
    # about whether a revision exists — and an item accumulates notes as a matter of course, so
    # "has evidence" was satisfied by any item anyone had written on. GRPH-983 itself carries
    # two notes, which would have held its own empty branch gb/p48a-1 under the first version
    # of this fix.
    usable = [e for e in (details.get("evidence") or [])
              if isinstance(e, dict) and str(e.get("commit") or "").strip()
              and _attested_here(e, branch)]

    # Ancestry is necessary, not sufficient (1): an empty branch is an ancestor too. A receipt
    # that work existed — a commit recorded for this branch, or this item's PR — is the second
    # signal, and git cannot supply it. The sentence names what was believed (GRPH-1024) and,
    # when this clone can name it, the tip sha (GRPH-1023).
    if branch and wt_reaches(repo, base, branch) is True:
        commits: list[str] = []
        for entry in usable:
            commit = str(entry.get("commit") or "").strip()
            if commit and commit not in commits:
                commits.append(commit)
        pr = str(details.get("pr") or "").strip()
        if commits or pr:
            believed: list[str] = []
            if commits:
                shown = ", ".join(commits[:3])
                if len(commits) > 3:
                    shown += f" (+{len(commits) - 3} more)"
                believed.append(f"commit receipt {shown}")
            if pr:
                believed.append(f"pr {pr}")
            sha = _tip(repo, branch)
            at = f" at {sha}" if sha else ""
            return (f"branch {branch} reaches {base}{at}; "
                    f"believed {' and '.join(believed)} says work existed")
    seen: list[str] = []
    for entry in usable:
        commit = str(entry.get("commit") or "").strip()
        if not commit or commit in seen:
            continue
        seen.append(commit)
        if wt_reaches(repo, base, commit) is True:
            kind = str(entry.get("kind") or "receipt")
            about = f" about {branch}" if branch else ""
            return (f"commit {commit} reaches {base}; "
                    f"believed a {kind} receipt{about}")
    # GRPH-930 / GRPH-1023. SHA ancestry says "not in base", but a squash merge rewrites
    # the SHA. Ask the forge about this item's own PR only — a sibling url, and a merged
    # PR found by the branch name that does not name this item, are not it. The carrier
    # and the sha come from `_merged_pr_of`; "believed the forge" names the signal
    # (GRPH-1024) so an operator can tell it from an ancestry hold.
    merged_line = _merged_pr_of(details, repo)
    if merged_line:
        return (f"{merged_line}; believed the forge, "
                f"because ancestry did not find the work in {base}")
    return ""


def _already_in_base(details: dict, repo: Path | None, base: str) -> bool:
    """True when `_in_base_reason` names a signal. The reason names the carrier."""
    return bool(_in_base_reason(details, repo, base))


def _ci_end(row: dict, repo: Path, branch: str) -> tuple[str, str]:
    """`(head, why)` when this row's CI wait is red or past its limit, else `("", "")`.

    The same sentences `_settle_exited` writes for a child that is still `in_progress`.
    A pass is not an ending: the drain moves that item to review.
    """
    from . import propose
    from .heartbeat import _same_commit

    wait = ci_wait(row)
    if not wait:
        return "", ""
    holder = str(row.get("claimed_by") or "")
    if holder not in ("", wait["holder"]):
        return "", ""
    tip = _tip(repo, branch)
    over = time.time() >= wait["until"]
    red = next((c for c in propose.red_commits(row)
                if _same_commit(wait["head"], c)), "")
    green = bool(tip) and any(_same_commit(tip, c) for c in propose.green_commits(row))
    if red:
        return wait["head"], (
            f"CI red: suite_green failed at {red[:12]}: {_failing_jobs(row, red)}")
    if over and not green:
        return wait["head"], (
            f"waiting on CI at {wait['head'][:12]} passed its limit with no verdict")
    return "", ""


def _ci_end_recorded(row: dict, why: str) -> bool:
    """Whether `why` is already on the row, so a second settle does not write it again.

    The timeout needle is `passed its limit`. The wait note itself says `waiting on CI`,
    and matching that would treat the open note as the ending.
    """
    needle = "passed its limit" if "passed its limit" in why else why.rsplit(": ", 1)[-1]
    if not needle:
        return False
    if needle in str(row.get("bounce_reason") or ""):
        return True
    for ev in row.get("evidence") or []:
        if isinstance(ev, dict) and needle in str(ev.get("detail") or ""):
            return True
    return False


def _note_swept_ci_end(planner: Graphban, item: str, row: dict, why: str,
                       agent_id: str) -> bool:
    """Record `why` on a row the sweep already took out of `in_progress`.

    A holder who is still on the row is released, which writes the handback and
    `bounce_reason`. Once the sweep has cleared the claim, `release_item` is not the
    holder's, so the note is what the next builder reads. True when a write landed.
    """
    holder = str(row.get("claimed_by") or "")
    if holder and _offer_again(planner, item, holder, why):
        return True
    args: dict = {"id": item, "evidence": [{"kind": "note", "detail": f"gbfleet: {why}"}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("ci_wait_release_refused", item=item,
                     detail=f"{item}: naming the CI wait after the sweep was refused: {exc}")
        return False
    return True


#: GRPH-3693: once-per-head guard for the PR `_settle_exited` records for passed work.
_PR_FOR_PASSED_LOGGED: set = set()


def _settle_exited(planner: Graphban, exited: dict[str, dict], wave: Wave, repo: Path,
                   agent_id: str) -> tuple[list[str], bool]:
    """GRPH-1919. `(wait lines, CI still running)` for items an exited child left in_progress.

    - Not `in_progress` any more: a `next` or `backlog` row whose CI wait ended red or past
      its limit gets that reason, when the sweep did not already record it. Review, done,
      or any other move is forgotten.
    - Its branch was not proposed (the touchpoint gate, a mixed branch, ...): a wait that
      names the item under the gate's reason. The cycle is not `idle`.
    - An open PR whose head carries a passing `suite_green`: moved to `review` with a note
      naming the child and the head. That is the hand-off the child never made.
    - An open PR whose CI has not attested yet: a wait. While a run is in progress the
      cycle stays open, as it does for a review row whose CI is running (GRPH-1417).
    - No PR and no gate: nothing for the drain to hand off; the server's lease lapse is
      the answer. Forgotten, with one observe line.

    An unreadable item is kept: unknown is not settled.
    """
    from . import propose
    from .heartbeat import _same_commit

    lines: list[str] = []
    pending = False
    for item, seen in list(exited.items()):
        try:
            row = planner.call("get_item_details", id=item)
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            watchdog_mod.current.retry("get_item_details(exited)", exc)
            continue
        if not isinstance(row, dict):
            exited.pop(item, None)
            continue
        branch = str(row.get("branch") or "").strip() or seen["branch"]
        # GRPH-3581. `fleet_status` can sweep the lapsed claim to `next` before this loop
        # runs. Dropping every row that is no longer in_progress there threw away the red
        # job and the timeout. A review or done row was moved on purpose and stays forgotten.
        if row.get("status") != "in_progress":
            head, why = ("", "")
            if row.get("status") in ("next", "backlog"):
                head, why = _ci_end(row, repo, branch)
            if why and not _ci_end_recorded(row, why) and _note_swept_ci_end(
                    planner, item, row, why, agent_id):
                observe.emit("ci_wait_over", item=item, commit=head,
                             detail=f"{item}: {why}; offered again")
                lines.append(f"{item}: {why}; offered again")
            exited.pop(item, None)
            continue
        gate = wave.unproposed.get(branch) or wave.unproposed.get(seen["branch"])
        if gate:
            lines.append(f"{item}: in_progress after its child {seen['child']} exited; "
                         f"{branch} not proposed — {gate}")
            continue
        url = _linked_pr(row)
        wait = ci_wait(row)
        holder = str(row.get("claimed_by") or "")
        if wait and holder not in ("", wait["holder"]):
            wait = None  # claimed again since: that builder's own run, not this wait
        if wait:
            tip = _tip(repo, branch)
            over = time.time() >= wait["until"]
            green = tip and any(_same_commit(tip, c) for c in propose.green_commits(row))
            ended_head, why = _ci_end(row, repo, branch)
            if why:
                if _offer_again(planner, item, holder, why):
                    exited.pop(item, None)
                    observe.emit("ci_wait_over", item=item, commit=ended_head,
                                 detail=f"{item}: {why}; offered again")
                    lines.append(f"{item}: {why}; offered again")
                    continue
            if green and not url:
                # GRPH-3693. CI passed and no PR is recorded: find the branch's open PR,
                # or open one, and record it. Without a link the row waits forever.
                if _open_pr_for_uncovered_head(repo, row, branch, tip, "", planner,
                                               _PR_FOR_PASSED_LOGGED):
                    url = _linked_pr(row)
            if not (green and url):
                pending = pending or not over
                lines.append(f"{item}: in_progress after its child {seen['child']} exited; "
                             f"waits on CI at {wait['head'][:12]}")
                continue
        if not url:
            exited.pop(item, None)
            observe.emit("exited_in_progress", item=item,
                         detail=f"{item}: in_progress after {seen['child']} exited, with no "
                                "PR to hand to review")
            continue
        head = _tip(repo, branch)
        if head and any(_same_commit(head, c) for c in propose.green_commits(row)):
            if _hand_exited_to_review(planner, item, seen, head, url, agent_id):
                exited.pop(item, None)
                continue
            lines.append(f"{item}: in_progress after its child {seen['child']} exited; "
                         f"{head[:12]} carries suite_green but moving it to review was refused")
            continue
        if head and any(_same_commit(head, c) for c in propose.red_commits(row)):
            lines.append(f"{item}: in_progress after its child {seen['child']} exited; "
                         f"CI is red at {head[:12]} ({url})")
            continue
        state, _ci_head, _job = ci_verdict(repo, branch)
        if state == "pending":
            pending = True
        lines.append(f"{item}: in_progress after its child {seen['child']} exited; waits on "
                     f"suite_green at {head[:12] or 'an unread head'} ({url})")
    return lines, pending


def _failing_jobs(row: dict, commit: str) -> str:
    """What the failed `suite_green` at `commit` says failed, newest first."""
    for ev in reversed(row.get("evidence") or []):
        if not isinstance(ev, dict) or str(ev.get("commit") or "") != commit:
            continue
        for p in ev.get("predicates") or []:
            if isinstance(p, dict) and p.get("name") == "suite_green" and not p.get("passed"):
                return str(p.get("detail") or ev.get("detail") or "no job named")
    return "no job named"


def _offer_again(planner: Graphban, item: str, holder: str, why: str) -> bool:
    """Release an item whose CI wait is over. True when it is back in the queue."""
    if not holder:
        return True
    try:
        planner.call("release_item", id=item, agent_id=holder, reason=f"gbfleet: {why}")
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("ci_wait_release_refused", item=item,
                     detail=f"{item}: release after its CI wait was refused: {exc}")
        return False
    return True


def _adopt_ci_waits(planner: Graphban, exited: dict[str, dict], *, prd: str | None = None,
                    line: str | None = None, drain=None) -> None:
    """GRPH-3581. After a restart, pick the CI waits up from the ledger.

    One listing carries the evidence, so no item is read by name to find them: a scoped run
    must not name another scope's items (GRPH-2615).
    """
    args: dict = {"status": "in_progress", "fields": "full", "limit": 10_000}
    # A single-scope run may have joined a wider record. Only --drain reads the union,
    # including [] for an empty record. Omitting scopes would search the whole project.
    if prd or line:
        drain = None
    if prd:
        args["prd_id"] = prd
    elif drain is not None:
        args["scopes"] = _drain_scopes(drain)
    try:
        got = planner.call("search_items", **args)
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return
    for row in (got.get("results") or []) if isinstance(got, dict) else []:
        if drain is not None and not drain.owns(row):
            continue
        if line and row.get("line_id") != line:
            continue
        wait = ci_wait(row) if row.get("status") == "in_progress" else None
        # Only the claim the note names. A builder who took the item since is at work, and
        # adopting its row would hand an old green head to review under it.
        if wait and str(row.get("claimed_by") or "") == wait["holder"]:
            exited.setdefault(str(row["id"]), {"child": "from an earlier run",
                                               "branch": str(row.get("branch") or "")})


_REFUSED_AT_DONE = "refused at `done` ("


def _attests_suite(ev: dict) -> bool:
    """An attestation row that carries a `suite_green` predicate, passed or failed."""
    if ev.get("kind") != "attestation":
        return False
    return any(isinstance(p, dict) and p.get("name") == "suite_green"
               for p in ev.get("predicates") or [])


def _latest_refusal(row: dict) -> str:
    """The newest `done` refusal, or "" when CI has attested `suite_green` since it.

    A passing attestation lets the next sign_off through; a failing one is a red run a
    reviewer can bounce on. Either way the refusal no longer describes the row's gate.
    """
    for ev in reversed(row.get("evidence") or []):
        if not isinstance(ev, dict):
            continue
        if _attests_suite(ev):
            return ""
        detail = str(ev.get("detail") or "")
        if detail.startswith(_REFUSED_AT_DONE):
            return detail
    return ""


def ci_unattestable(row: dict) -> bool:
    """GRPH-1409. The newest `done` refusal on this row is `pr_ci_not_green` after the cooldown,
    or the row is held by a branch mismatch that leaves no reviewer able to read it.

    Silence from CI past the cooldown does not change on its own, so another reviewer would
    only be refused the same way. Only that wording counts: a CI run that FAILED is a bounce
    a reviewer can make, so it keeps its reviewer. A branch mismatch note naming the row's
    current branch holds review while the disagreement persists.
    """
    if branch_mismatch_note(row):
        return True
    detail = _latest_refusal(row)
    return (detail.startswith(_REFUSED_AT_DONE + "pr_ci_not_green)")
            and "cooldown over" in detail)


def ci_run_in_progress(repo: Path, row: dict, logged: set | None = None) -> str:
    """GRPH-1417. A description of a CI run for this row's head that is queued or in progress,
    or "". Asks the forge (`gh run list`); any failure to ask reads as "none", so an
    unreachable forge falls back to the GRPH-1409 exit rather than waiting forever.

    The branch is `review_ci_branch` (GRPH-1770): the reviewer's CI check reads the
    recorded PR's head when that head is another branch descending from `item.branch`.
    A run at that PR head counts, not only a run of the commit the refusal named.
    """
    import subprocess
    m = re.search(r"commit ([0-9a-f]{7,40})", _latest_refusal(row))
    branch, pr_head = review_ci_branch(repo, row, logged)
    if not m or not branch:
        return ""
    wanted = [m.group(1)]
    if pr_head and pr_head not in wanted:
        wanted.append(pr_head)
    try:
        from . import propose
        done = propose._gh(repo, "run", "list", "--branch", branch, "--limit", "50",
                           "--json", "databaseId,status,name,headSha")
        if done.returncode != 0:
            return ""
        runs = json.loads(done.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    for run in runs:
        head_sha = str(run.get("headSha") or "")
        if (any(head_sha.startswith(sha) for sha in wanted)
                and run.get("status") in ("queued", "in_progress", "waiting", "pending", "requested")):
            return f"run {run.get('databaseId')} {run.get('name') or ''} {run.get('status')}".replace("  ", " ")
    return ""


def _name_ci_stuck(report: Report, ci_stuck: list[dict]) -> Report:
    """GRPH-1409: a `review-unsigned` exit also names the rows no reviewer was spawned for."""
    if ci_stuck:
        stuck = "; ".join(ci_stuck_detail(r) for r in ci_stuck)
        report.detail = f"{report.detail}; {stuck}" if report.detail else stuck
    return report


def ci_stuck_detail(row: dict) -> str:
    note = branch_mismatch_note(row)
    if note:
        reason = note[len(BRANCH_MISMATCH_MARKER):].strip()
        return f"{row.get('id')}: review branch mismatch: {reason[:500]}"
    detail = _latest_refusal(row).split("): ", 1)[-1]
    return (f"{row.get('id')}: sign_off refused pr_ci_not_green ({detail[:300]}); another "
            "reviewer cannot clear it — needs a CI attestation or an owner close")


def _done_refusals(row: dict) -> list[str]:
    """Every `refused at done` note on the row, oldest first."""
    found: list[str] = []
    for ev in row.get("evidence") or []:
        if not isinstance(ev, dict):
            continue
        detail = str(ev.get("detail") or "")
        if detail.startswith("refused at `done` ("):
            found.append(detail)
    return found


def _pr_missing_is_the_only_refusal(row: dict) -> bool:
    """True when nothing but `pr_missing` has refused this row, including no refusal yet.

    A different refusal is a verdict a reviewer can clear, so this gate leaves that row
    spawnable. No refusal yet is the same gate: the first spawn is the one that used to
    walk into `pr_missing` on a branch nobody had proposed.
    """
    return all(d.startswith("refused at `done` (pr_missing)") for d in _done_refusals(row))


def _is_pr_url(url: str) -> bool:
    low = (url or "").lower()
    return "/pull/" in low or "/merge_requests/" in low


def _linked_pr(row: dict) -> str:
    """A PR url already on the row, or "".

    `sign_off` refuses `pr_missing` until one is linked. Evidence is what a review
    listing carries; `github_url` is read when a fuller record has it.
    """
    direct = str(row.get("github_url") or "")
    if _is_pr_url(direct):
        return direct
    pr = row.get("pr")
    if isinstance(pr, dict) and _is_pr_url(str(pr.get("url") or "")):
        return str(pr["url"])
    # The newest link wins (GRPH-1881): a rebuilt item's later PR supersedes the first.
    for ev in reversed(row.get("evidence") or []):
        if isinstance(ev, dict) and _is_pr_url(str(ev.get("url") or "")):
            return str(ev["url"])
    return ""


def _recorded_pr_url(row: dict) -> str:
    """The row's PR url, including a string `pr` field `_linked_pr` does not read."""
    found = _linked_pr(row)
    if found:
        return found
    pr = row.get("pr")
    return pr.strip() if isinstance(pr, str) and _is_pr_url(pr) else ""


def _stamp_link(row: dict, branch: str, url: str) -> None:
    """Remember the link on this poll's copy, so the same pass does not open it twice."""
    evidence = list(row.get("evidence") or [])
    evidence.append({
        "kind": "url",
        "url": url,
        "detail": f"draft PR opened by gbfleet for {branch}",
    })
    row["evidence"] = evidence


#: GRPH-3741. Why the last `pr_opened` post for an item was refused, and how many cycles
#: the item has waited on it. Process-local: a restart starts the count again.
_LINK_REFUSED: dict[str, str] = {}
_LINK_WAIT_CYCLES: dict[str, int] = {}

#: Cycles in this wait before the drain says so once.
LINK_WAIT_NOTICE_AFTER = 3
_LINK_NOTICED: set[str] = set()


def _record_pr(planner, item: str, branch: str, url: str) -> bool:
    """Link `url` on the item. False when it did not land — `sign_off` would still refuse."""
    if planner is None or not item or not url:
        return False
    try:
        planner.post_observation(item_id=item, kind="pr_opened", branch=branch, url=url)
    except Exception as exc:  # noqa: BLE001 — a lost link is a wait, not a spawn
        why = str(exc).strip() or type(exc).__name__
        _LINK_REFUSED[item] = f"PR {url} opened but its link was not recorded: {why}"
        observe.emit("pr_link_refused", item=item, url=url, detail=f"{item}: {_LINK_REFUSED[item]}")
        return False
    _LINK_REFUSED.pop(item, None)
    _LINK_WAIT_CYCLES.pop(item, None)
    return True


#: Builder evidence that the empty branch was a choice, not a failed push (GRPH-1843).
#: Bouncing that loops the same item back onto the same builder. A planner decides
#: duplicate or superseded instead.
_NO_CHANGE_PHRASES = (
    "nothing to commit",
    "no change was needed",
    "no change needed",
    "identical to base",
    "nothing to change",
    "branch is identical",
)


def _evidence_text(row: dict) -> str:
    parts: list[str] = []
    for ev in row.get("evidence") or []:
        if isinstance(ev, dict):
            parts.append(str(ev.get("detail") or ""))
        else:
            parts.append(str(ev))
    return "\n".join(parts).lower()


def _no_change_needed(row: dict) -> bool:
    text = _evidence_text(row)
    return any(phrase in text for phrase in _NO_CHANGE_PHRASES)


#: Phrases GitHub adds when it could not resolve the head ref at all (GRPH-2819). The
#: same reply also says "No commits between", which is then not evidence of an empty
#: branch: the push may not be visible yet. Such a failure is a PR wait, not a release.
_UNRESOLVED_HEAD_PHRASES = (
    "head sha can't be blank",
    "head ref must be a branch",
)


def _no_commits_between(reason: str) -> bool:
    text = (reason or "").lower()
    if any(phrase in text for phrase in _UNRESOLVED_HEAD_PHRASES):
        return False
    return "no commits between" in text


def _ref_readable(repo: Path, ref: str) -> bool:
    done = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=str(repo), capture_output=True, text=True,
    )
    return done.returncode == 0 and bool((done.stdout or "").strip())


#: Where a supervisor note names the branch head (GRPH-2429). The build-outcome
#: receipt is `gbfleet: build outcome: committed — …; gbfleet: head is <sha>` and
#: carries no `commit` field, so `_work_receipt` does not see it. The same spelling
#: as `items.HEAD_MARKER`. Fleet does not import the backend, so the marker is repeated.
_HEAD_IS = re.compile(r"gbfleet: head is ([0-9a-f]{7,40})\b")


def _noted_heads(row: dict) -> list[str]:
    """Shas a `gbfleet: head is` note names, in the order the evidence lists them."""
    found: list[str] = []
    for entry in row.get("evidence") or []:
        if not isinstance(entry, dict):
            continue
        detail = str(entry.get("detail") or "").lower()
        found.extend(_HEAD_IS.findall(detail))
    return found


def _same_tip(a: str, b: str) -> bool:
    """True when two sha spellings name one commit. A short form is a prefix."""
    left, right = (a or "").lower(), (b or "").lower()
    if not left or not right:
        return False
    if left == right:
        return True
    short, long = (left, right) if len(left) <= len(right) else (right, left)
    return len(short) >= 7 and long.startswith(short)


def _commits_beyond(repo: Path, sha: str, base: str) -> int | None:
    """Commits `sha` has that `base` does not, or None when git cannot say.

    `commits_beyond_base` turns a failed rev-list into 0. That 0 is a bounce, so a
    failure here stays None.
    """
    done = subprocess.run(
        ["git", "rev-list", "--count", f"{base}..{sha}"],
        cwd=str(repo), capture_output=True, text=True,
    )
    if done.returncode != 0:
        return None
    text = (done.stdout or "").strip()
    return int(text) if text.isdigit() else None


def _fetch_remote_branch(repo: Path, remote: str, branch: str) -> bool:
    """Bring `remote`'s `branch` into the object store. No local ref is moved.

    The refspec has a source and no destination, so git writes FETCH_HEAD only.
    A timeout or a refusal leaves the objects absent; the caller reads that as
    unknown, not as zero commits.
    """
    if not remote or not branch:
        return False
    proc = wt_mod._bounded_git(
        ["git", "fetch", "--no-tags", remote, f"refs/heads/{branch}"], repo,
    )
    return proc.returncode == 0


def _head_note_disagrees(row: dict, repo: Path, branch: str) -> bool:
    """The newest `gbfleet: head is` sha is not this clone's tip of `branch`.

    The local ref is then not the branch the supervisor recorded. An empty count
    of it does not say the item's branch is empty (GRPH-2566).
    """
    heads = _noted_heads(row)
    if not heads:
        return False
    local = _tip(repo, f"refs/heads/{branch}")
    if not local:
        return True
    return not _same_tip(heads[-1], local)


def _remote_is_ahead(repo: Path, branch: str, base: str) -> bool | None:
    """Whether the remote's `branch` is a different commit ahead of `base`.

    False when that is known not to be so: no remote, the name is absent, the
    remote head is this clone's tip, or the commit is here and counts 0 beyond
    `base`. None when the remote did not answer, or it named a commit this clone
    cannot measure. None is not empty (GRPH-2566).
    """
    answer = wt_mod.remote_name(repo, branch)
    if not answer.known:
        return None
    if not answer.exists:
        return False
    remote_sha = (answer.sha or "").strip().lower()
    if not remote_sha:
        return None
    local = _tip(repo, f"refs/heads/{branch}")
    if local and _same_tip(remote_sha, local):
        return False
    if not _ref_readable(repo, remote_sha):
        if not _fetch_remote_branch(repo, answer.remote, branch):
            return None
        if not _ref_readable(repo, remote_sha):
            return None
    count = _commits_beyond(repo, remote_sha, base)
    if count is None:
        return None
    return count > 0


def _empty_branch_reason(row: dict, repo: Path, base: str) -> str:
    """Why this review row's branch has nothing ahead of `base`, or "".

    A ref this checkout cannot see is not empty. `commits_beyond_base` returns 0
    when the rev-list fails, and that 0 would bounce work the supervisor has not
    fetched yet.

    A local branch of this name with nothing beyond the base is not the item's
    branch when the remote head is a different commit ahead of the base, or when
    a `gbfleet: head is` note names a different tip (GRPH-2566). `gb/<wave>-<n>`
    is cut again by each clone. Counting `base..branch` on the local ref bounces
    the remote's work. A remote that cannot be asked is not empty either.
    """
    branch = str(row.get("branch") or "").strip()
    item = str(row.get("id") or "")
    if not branch or not item:
        return ""
    if not wt_mod.branch_exists(repo, branch):
        return ""
    trunk = (base or "").strip() or "HEAD"
    if trunk != "HEAD" and not _ref_readable(repo, trunk):
        return ""
    if wt_mod.commits_beyond_base(repo, branch, trunk) > 0:
        return ""
    # 0 beyond the base is also what a MERGED branch counts (GRPH-983 point 1), and
    # GRPH-1408 puts a git-merged, unsigned item in review on purpose. Ancestry is
    # necessary, not sufficient: a receipt that work existed on this branch keeps it.
    if _work_receipt(row, repo, branch):
        return ""
    if _head_note_disagrees(row, repo, branch):
        return ""
    ahead = _remote_is_ahead(repo, branch, trunk)
    if ahead is None or ahead:
        return ""
    return f"{item}: {branch} has no commits beyond {trunk}"


def _work_receipt(row: dict, repo: Path, branch: str) -> str:
    """The receipt that says `branch` carried work, or "" when there is none (GRPH-1843).

    The item's PR, or a commit-bearing receipt about this branch whose commit is in
    the branch's history. A receipt left by an earlier attempt on a branch that was
    cut again from the base is not in its history, so it does not hold the new,
    empty branch.
    """
    pr = str(row.get("pr") or "").strip()
    if pr:
        return f"pr {pr}"
    for entry in row.get("evidence") or []:
        if not isinstance(entry, dict):
            continue
        commit = str(entry.get("commit") or "").strip()
        if not commit or not _attested_here(entry, branch):
            continue
        if wt_mod.is_ancestor(repo, commit, branch):
            return f"commit receipt {commit}"
    return ""


#: The receipt prefix the server reads as "this branch is gone" (GRPH-1010) —
#: `fleet.BRANCH_GONE_PREFIX`. The branch is the token after it.
BRANCH_GONE_PREFIX = "gbfleet: branch gone:"
#: How long a branch seen on the remote is trusted before `ls-remote` is asked again.
GONE_RECHECK_SECONDS = 120
_ITEM_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]*-\d+")


def _branch_gone(row: dict, repo: Path, seen: dict, now: float) -> str:
    """The remote `row`'s branch is gone from, or "" (GRPH-1010).

    Only a row with a PR: a branch that was never pushed is `publish_pending`, not gone.
    No remote, or an `ls-remote` that failed, is unknown — never gone. A branch seen on
    the remote is not asked about again for GONE_RECHECK_SECONDS; one found gone stays gone.
    """
    branch = str(row.get("branch") or "").strip()
    item = str(row.get("id") or "")
    if not branch or not item or not str(row.get("pr") or "").strip():
        return ""
    key = (item, branch)
    cached = seen.get(key)
    if isinstance(cached, str):
        return cached
    if isinstance(cached, float) and now - cached < GONE_RECHECK_SECONDS:
        return ""
    answer = wt_mod.remote_name(repo, branch)
    if not answer.known or not answer.remote:
        return ""
    if answer.exists:
        seen[key] = now
        return ""
    seen[key] = answer.remote
    return answer.remote


def _merge_commit_for(row: dict, repo: Path, base: str) -> str:
    """The commit in `base` that carries `row`'s work, or "" (GRPH-1010).

    The gbfleet Merger's own receipt first. Then the squash subject GitHub writes,
    `... (#<pr>)`, and the `<KEY>: ...` subject this repository uses.
    """
    for e in row.get("evidence") or []:
        if (isinstance(e, dict) and e.get("kind") == "url"
                and str(e.get("commit") or "").strip()
                and str(e.get("detail") or "").startswith("merged by gbfleet")):
            return str(e["commit"]).strip()
    trunk = (base or "").strip() or "HEAD"
    patterns = []
    pr = re.search(r"/pull/(\d+)", str(row.get("pr") or ""))
    if pr:
        patterns.append(rf"\(#{pr.group(1)}\)$")
    item = str(row.get("id") or "")
    if _ITEM_KEY.fullmatch(item):
        patterns.append(rf"^{item}[:( ]")
    for pattern in patterns:
        proc = subprocess.run(
            ["git", "log", "-n", "1", "--format=%H", "-E", f"--grep={pattern}", trunk],
            cwd=str(repo), capture_output=True, text=True)
        sha = proc.stdout.strip() if proc.returncode == 0 else ""
        if sha:
            return sha
    return ""


def _record_branch_gone(planner, row: dict, branch: str, remote: str, commit: str,
                        base: str, agent_id: str) -> None:
    """Put the absence on the item, once, naming the branch (GRPH-1010).

    With the merge commit it is a `url` receipt carrying `commit`: the server then offers
    the row and tells the reviewer to read that commit. Without one it is a note, and the
    server withholds the row as `branch_gone`. A refused write is reported; the loop still
    keeps a row with nothing to read away from a reviewer.
    """
    item = str(row.get("id") or "")
    head = f"{BRANCH_GONE_PREFIX} {branch} is not on {remote}"
    for e in row.get("evidence") or []:
        if not isinstance(e, dict) or not str(e.get("detail") or "").startswith(head):
            continue
        if not commit or str(e.get("commit") or "").strip() == commit:
            return
    trunk = (base or "").strip() or "HEAD"
    if commit:
        receipt = {"kind": "url", "url": str(row.get("pr") or ""), "commit": commit,
                   "detail": f"{head}; its work is in {trunk} as {commit[:12]} — review that "
                             "commit (GRPH-1010)"}
    else:
        receipt = {"kind": "note",
                   "detail": f"{head}, and no merge commit for it was found in {trunk}; "
                             "nothing for a reviewer to read (GRPH-1010)"}
    args: dict = {"id": item, "evidence": [receipt]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_branch_gone_unrecorded", item=item,
                     detail=f"{item}: {head}; recording it was refused: {exc}")
        return
    observe.emit("review_branch_gone", item=item, detail=receipt["detail"])


def _gone_branches(planner, rows: list[dict], repo: Path, base: str, seen: dict,
                   agent_id: str, now: float | None = None) -> tuple[list[dict], list[str]]:
    """(rows a reviewer can read, wait lines for the rest) — GRPH-1010.

    A row whose branch is gone and whose merge commit is in the base stays: that commit is
    what gets reviewed. A row whose branch is gone with no merge commit found leaves the
    rows that can spawn a reviewer, and its wait line names the branch. Restoring
    `kept.append(row)` for it spawns a reviewer into nothing again.
    """
    now = time.monotonic() if now is None else now
    kept: list[dict] = []
    waits: list[str] = []
    for row in rows:
        remote = _branch_gone(row, repo, seen, now)
        if not remote:
            kept.append(row)
            continue
        branch = str(row.get("branch") or "").strip()
        commit = _merge_commit_for(row, repo, base)
        _record_branch_gone(planner, row, branch, remote, commit, base, agent_id)
        if commit:
            kept.append(row)
            continue
        trunk = (base or "").strip() or "HEAD"
        waits.append(f"{row.get('id')}: branch {branch} is gone from {remote} and no merge "
                     f"commit for it is in {trunk}; nothing for a reviewer to read")
    return kept, waits


def gh_merge_failure(reason: str) -> bool:
    """A merge that failed because `gh` could not run or is not logged in.

    This host, not the item (GRPH-2598): not "no PR", and not a reason to leave
    `done`. A `gh` failure is never read as a fault in the work. The caller is
    `Merger._attempt`; a test that only calls this function does not pin that.
    """
    text = reason or ""
    if wt_mod.gh_not_authenticated(text):
        return True
    low = text.lower()
    return "gh could not run" in low or "gh is not installed" in low


def _note_pr_wait(logged: set, item: str, reason: str, *, head: str = "") -> None:
    # GRPH-2559. `gh` with no credential ends its refusal on its own GH_TOKEN setup line,
    # which says nothing about why a box whose deploy key just pushed cannot open a PR.
    if wt_mod.gh_not_authenticated(reason):
        reason = wt_mod.GH_NOT_LOGGED_IN
    key = ("review_waits_on_pr", item, head or (reason or "")[:200])
    if key in logged:
        return
    logged.add(key)
    fields: dict = {"item": item, "detail": f"{item}: {reason}"}
    if head:
        fields["commit"] = head
    observe.emit("review_waits_on_pr", **fields)


def _review_branch_tip(repo: Path, branch: str) -> str:
    """Compare PR heads against the ticket branch even in a clone with only main."""
    tip = _tip(repo, branch)
    if tip or not (Path(repo) / ".git").exists():
        return tip
    try:
        return _tip(repo, wt_mod.branch_ref(repo, branch))
    except (OSError, subprocess.SubprocessError, wt_mod.GitError):
        return ""


def _linked_pr_is_superseded(repo: Path, row: dict, branch: str) -> bool:
    """The row's recorded PR heads another branch than `item.branch` and does not carry it (GRPH-1881).

    A rebuilt item keeps the first child's draft PR as its only link, so no PR is ever
    opened for the new branch and the drain logs `review_branch_mismatch` forever. A PR
    on a branch that descends from `item.branch` is still that item's PR (GRPH-1770).
    """
    url = _linked_pr(row)
    if not url or not branch:
        return False
    from . import propose
    try:
        pr, _err = propose.view(repo, url)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if not isinstance(pr, dict):
        return False
    pr_branch = str(pr.get("headRefName") or "").strip()
    if not pr_branch or pr_branch == branch:
        return False
    item_head = _review_branch_tip(repo, branch)
    pr_head = str(pr.get("headRefOid") or "").strip()
    if item_head and pr_head and wt_mod.is_ancestor(repo, item_head, pr_head):
        return False
    return True


#: The ticket note recording a review branch that disagrees with its pull request, or is
#: gone. A row left without a reviewer for this reason is counted as stuck, with this text.
BRANCH_MISMATCH_MARKER = "gbfleet: review branch mismatch: "
#: The ticket note written when the branch is corrected to an open drain pull request's head.
BRANCH_CORRECTED_MARKER = "gbfleet: branch corrected: "


def _branch_exists_on_remote_or_local(repo: Path, branch: str) -> str:
    """`exists`, `missing` or `unknown` for `branch` in this clone and its remote.

    A branch only on the remote exists: the review reads it through `branch_ref`. A branch
    on neither, with the remote answering, is missing. A repo that is not a checkout, git
    that raises, a checkout with no remote, or a remote that could not be asked is
    `unknown`, never missing: an absent answer is not evidence the branch never existed.
    """
    if not branch:
        return "missing"
    try:
        root = Path(repo)
        # Not the top of a checkout. Do not ask git: it walks up to a parent checkout,
        # and `branch_exists` plus a remote that was never configured then report every
        # branch missing (GRPH-3775). A linked worktree's `.git` is a file, so either
        # kind counts. Comparing `rev-parse --show-toplevel` is the same question asked
        # as a subprocess, which a rate-limited host must not spend, and a path spelling
        # git prints on Windows does not match `Path.resolve`.
        if not root.is_dir() or not (root / ".git").exists():
            return "unknown"
        if wt_mod.branch_exists(root, branch):
            return "exists"
        named = wt_mod.remote_name(root, branch)
    except (OSError, subprocess.SubprocessError, wt_mod.GitError):
        return "unknown"
    # No remote was asked. `remote_name` calls that a known absence so a cut can reuse
    # the name; here it is not an answer that the branch a reviewer would read is gone.
    if not named.known or not named.remote:
        return "unknown"
    return "exists" if named.exists else "missing"


def branch_mismatch_note(row: dict) -> str:
    """The newest unresolved branch-mismatch note naming this row's CURRENT branch, or "".

    A newer drain PR receipt naming the current branch supersedes an older mismatch note:
    that is the new PR the drain opened for a rebuilt item's branch, and the disagreement
    it recorded against the old PR is no longer this row's gate.
    """
    branch = str(row.get("branch") or "").strip()
    for entry in reversed(row.get("evidence") or []):
        if not isinstance(entry, dict):
            continue
        detail = str(entry.get("detail") or "")
        if entry.get("kind") == "url" and branch:
            from . import propose as propose_mod
            if propose_mod._receipt_branch(detail) == branch:
                return ""
            continue
        if entry.get("kind") != "note" or not detail.startswith(BRANCH_MISMATCH_MARKER):
            continue
        named = re.search(r"item\.branch `([^`]+)`", detail)
        if branch and named and named.group(1) != branch:
            continue
        if detail == row.get("_resolved_branch_mismatch"):
            return ""
        return detail
    return ""


def _pr_is_open(pr: dict) -> bool:
    state = str(pr.get("state") or "").strip().upper()
    return state in ("", "OPEN")


def _pr_made_by_drain(row: dict, url: str, pr: dict, propose_mod) -> bool:
    """Whether `pr` is a pull request gbfleet opened for this item.

    The supervisor's receipt says `draft PR opened by gbfleet for <branch>`; the PR body
    `Opened by \\`gbfleet\\`` with the item named is the other form. A PR linked without
    either is not known to be the drain's, and is left for a person to resolve.
    """
    for entry in row.get("evidence") or []:
        if not isinstance(entry, dict) or entry.get("kind") != "url":
            continue
        if str(entry.get("url") or "").strip() != url:
            continue
        detail = str(entry.get("detail") or "")
        if "gbfleet" in detail.lower() or propose_mod._receipt_branch(detail):
            return True
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    if "gbfleet" not in text.lower():
        return False
    item = str(row.get("id") or "").strip()
    return _pr_text_names_item(pr, item) or (bool(item) and _names_token(text, item))


def _post_item_note(planner, agent_id: str, row: dict, detail: str,
                    key: tuple | None = None, logged: set | None = None) -> bool:
    """Record one evidence note on the ticket. True when this call posted it.

    The in-memory row carries the note too, so the same pass reads the reason that the
    next server listing will carry. A note already in the row's evidence is not posted
    again.
    """
    item = str(row.get("id") or "").strip()
    call = getattr(planner, "call", None)
    if planner is None or not callable(call) or not item:
        return False
    existing = [
        str(entry.get("detail") or "") for entry in row.get("evidence") or []
        if isinstance(entry, dict)
    ]
    if detail in existing:
        return False
    if key is not None and logged is not None and key in logged:
        return False
    args: dict = {"id": item, "evidence": [{"kind": "note", "detail": detail}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_branch_note_refused", item=item, detail=f"{item}: {detail}; {exc}")
        return False
    evidence = list(row.get("evidence") or [])
    evidence.append({"kind": "note", "detail": detail})
    row["evidence"] = evidence
    if key is not None and logged is not None:
        logged.add(key)
    return True


def _correct_review_branch(planner, agent_id: str, row: dict, old_branch: str,
                           pr_branch: str, url: str, why: str, logged: set | None) -> bool:
    """Point the ticket's `branch` at `pr_branch`. True when the write landed."""
    item = str(row.get("id") or "").strip()
    call = getattr(planner, "call", None)
    if planner is None or not callable(call) or not item or not pr_branch:
        return False
    key = ("review_branch_corrected", item, old_branch, pr_branch)
    if logged is not None and key in logged:
        row["branch"] = pr_branch
        return True
    detail = (f"{BRANCH_CORRECTED_MARKER}item.branch `{old_branch}` {why}; "
              f"pull request {url} is on `{pr_branch}` — ticket branch set to `{pr_branch}`.")
    args: dict = {
        "id": item,
        "branch": pr_branch,
        "evidence": [{"kind": "note", "detail": detail}],
    }
    if agent_id:
        args["agent_id"] = agent_id
    try:
        call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_branch_correct_refused", item=item, branch=old_branch,
                     detail=f"{item}: could not point branch `{old_branch}` at `{pr_branch}`: {exc}")
        return False
    row["branch"] = pr_branch
    evidence = list(row.get("evidence") or [])
    evidence.append({"kind": "note", "detail": detail})
    row["evidence"] = evidence
    if logged is not None:
        logged.add(key)
    observe.emit("review_branch_corrected", item=item, branch=old_branch,
                 pr_branch=pr_branch,
                 detail=f"{item}: branch corrected from {old_branch} to {pr_branch}; {why}")
    return True


def _note_branch_mismatch_on_ticket(planner, agent_id: str, row: dict, item_branch: str,
                                    item_head: str, pr_branch: str, pr_head: str,
                                    url: str, logged: set | None) -> None:
    """Post the disagreement and remedy on the ticket once per pair of heads."""
    item = str(row.get("id") or "").strip()
    detail = (
        f"{BRANCH_MISMATCH_MARKER}item.branch `{item_branch}` exists and differs from "
        f"pull request {url} on `{pr_branch}`@{(pr_head or '?')[:12]}; nothing changed. "
        f"Point the ticket at `{pr_branch}` or move the pull request back to `{item_branch}`."
    )
    key = ("review_branch_mismatch_note", item,
           f"{item_branch}@{item_head[:12]}|{pr_branch}@{pr_head[:12]}")
    if _post_item_note(planner, agent_id, row, detail, key, logged):
        observe.emit("review_branch_mismatch_ticket", item=item, branch=item_branch,
                     pr_branch=pr_branch, detail=detail)


def _note_missing_branch_on_ticket(planner, agent_id: str, row: dict, item_branch: str,
                                   url: str, pr_branch: str, logged: set | None) -> None:
    """Post why a missing branch left the review without a reviewer."""
    item = str(row.get("id") or "").strip()
    if pr_branch:
        reason = (
            f"item.branch `{item_branch}` is not on the remote while the linked pull request "
            f"{url} is on `{pr_branch}`; no reviewer can read it. Correct the ticket's branch "
            f"to `{pr_branch}` or restore `{item_branch}`."
        )
    else:
        reason = (
            f"item.branch `{item_branch}` is not on the remote and no open drain pull request "
            f"gives another branch; no reviewer can read it. Correct the ticket's branch or "
            f"reopen its pull request."
        )
    detail = BRANCH_MISMATCH_MARKER + reason
    key = ("review_branch_missing_note", item, f"{item_branch}|{url}|{pr_branch}")
    if _post_item_note(planner, agent_id, row, detail, key, logged):
        observe.emit("review_branch_missing_ticket", item=item, branch=item_branch,
                     pr_branch=pr_branch, detail=detail)


def reconcile_review_branch(repo: Path, row: dict, *, planner=None, agent_id: str = "",
                            logged: set | None = None) -> bool:
    """Correct or annotate a review row whose branch disagrees with its pull request.

    - When the ticket's branch does not exist here or on the remote, or is named after a
      worktree folder whose checkout is on another branch, and an open pull request the
      drain opened for this item is on another branch: the ticket's branch is corrected to
      the PR branch, and the row follows so the review gate reads it and a reviewer starts.
    - When the ticket's branch exists and differs from the PR head that does not descend
      from it: nothing is changed; the ticket gets a note naming both branches and what to
      do, and the row is counted as stuck with that reason.
    - A branch named after a rework folder (`gb/<wave>-<slot>-bounce`) is not accepted
      from a child whose worktree is on another branch (GRPH-3775).
    """
    item_branch = str(row.get("branch") or "").strip()
    item = str(row.get("id") or "").strip()
    if not item or not item_branch:
        return False
    # Evidence is append-only. Ignore a resolved note on this row, but check it again
    # on the next pass: the same branch can disappear or diverge a second time.
    row.pop("_resolved_branch_mismatch", None)
    try:
        folder_branch = wt_mod.worktree_folder_branch(repo, item_branch)
    except (OSError, subprocess.SubprocessError, wt_mod.GitError):
        folder_branch = ""
    folder_named = bool(folder_branch and folder_branch != item_branch)
    state = _branch_exists_on_remote_or_local(repo, item_branch)
    if state == "unknown" and not folder_named:
        return False
    absent = state == "missing" or folder_named
    note = branch_mismatch_note(row)
    if not absent and " is not on the remote" in note:
        row["_resolved_branch_mismatch"] = note
    url = _recorded_pr_url(row)
    if not url:
        if absent:
            _note_missing_branch_on_ticket(planner, agent_id, row, item_branch, "", "", logged)
        return False
    from . import propose as propose_mod
    try:
        pr, _err = propose_mod.view(repo, url)
    except (OSError, subprocess.SubprocessError, ValueError):
        pr = None
    if not isinstance(pr, dict):
        if absent:
            _note_missing_branch_on_ticket(planner, agent_id, row, item_branch, url, "", logged)
        return False
    pr_branch = str(pr.get("headRefName") or "").strip()
    pr_head = str(pr.get("headRefOid") or "").strip()
    open_pr = _pr_is_open(pr)
    if absent:
        if (open_pr and pr_branch and pr_branch != item_branch
                and _pr_made_by_drain(row, url, pr, propose_mod)):
            why = (
                f"names the worktree folder of `{folder_branch}`, not a branch"
                if folder_named else "is not on the remote"
            )
            return _correct_review_branch(
                planner, agent_id, row, item_branch, pr_branch, url, why, logged)
        _note_missing_branch_on_ticket(
            planner, agent_id, row, item_branch, url, pr_branch if open_pr else "", logged)
        return False
    if not pr_branch or not open_pr:
        return False
    item_head = _review_branch_tip(repo, item_branch) if pr_branch != item_branch else ""
    if pr_branch == item_branch or (
            item_head and pr_head and wt_mod.is_ancestor(repo, item_head, pr_head)):
        if note:
            row["_resolved_branch_mismatch"] = note
        return False
    _note_branch_mismatch_on_ticket(
        planner, agent_id, row, item_branch, item_head, pr_branch, pr_head, url, logged)
    return False


#: Tail of the blocker `block_unpushable` writes (GRPH-2824). The server reads it too
#: (`delegation.PUSH_HOLD_MARK`): this block is about the drain's token, so it does not end
#: the builder's attempt as a failure.
PUSH_HOLD_MARK = "[gbfleet push hold]"

#: What the server's `unpushed` note says (`fleet._observation_receipt`).
_UNPUSHED_NOTE = "was never pushed and the push failed"


def push_hold_text(detail: str, remedy: str) -> str:
    """The blocker a person reads when the token may not push the branch."""
    return f"needs a person: {detail}; {remedy} {PUSH_HOLD_MARK}"


def block_unpushable(client, item: str, branch: str, reason: str, agent_id: str = "") -> bool:
    """Block `item` when `reason` is a push refused for workflow scope (GRPH-2824).

    True when the block landed. The token is refused the same way on every retry, so a PR
    wait never ends and a bounce sends back work that is not at fault. False for any other
    refusal, and when the write was refused: the caller then reports it as before.
    """
    from . import doctor
    probe = doctor.explain_push(1, reason)
    if probe.cause != doctor.PUSH_WORKFLOW_SCOPE or client is None or not item:
        return False
    args: dict = {
        "id": item,
        "status": "blocked",
        "blocker": push_hold_text(probe.detail, probe.remedy),
        "evidence": [{"kind": "note", "detail": (
            f"gbfleet: blocked, `{branch}` could not be pushed ({probe.cause}): "
            f"{probe.detail}; {probe.remedy}. Not returned to the author.")}],
    }
    if agent_id:
        args["agent_id"] = agent_id
    try:
        client.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("push_refused_unrecorded", item=item, branch=branch,
                     detail=f"{item}: {probe.detail}; block refused: {exc}")
        return False
    observe.emit("push_refused_blocked", item=item, branch=branch, cause=probe.cause,
                 detail=f"{item}: {branch} not pushed: {probe.detail}; {probe.remedy}")
    return True


def _refused_before(row: dict, branch: str) -> bool:
    """Whether the row carries an `unpushed` note for `branch`, from this drain or another."""
    return any(f"`{branch}` {_UNPUSHED_NOTE}" in str(entry.get("detail") or "")
               for entry in row.get("evidence") or [] if isinstance(entry, dict))


def _publish_if_local_only(repo: Path, branch: str, base: str, item: str, planner,
                           logged: set, rows_moved: dict | None = None,
                           refused: bool = False) -> str:
    """Push `branch` when it exists only in this clone (GRPH-1891). "" when fine, else why not.

    `gh pr create` on an unpushed branch dies with `Head ref must be a branch`, and the
    drain used to wait on that forever. Unknown remote state is not a refusal: the open
    below reports whatever is really wrong.

    A failed push is said on the item ONCE per (item, branch) for the life of `logged`.
    `_pr_opened` runs every poll and the server appends every observation, so an
    unguarded post grew a stuck item's evidence by one note per cycle. The kind is
    `unpushed`, not `withheld`: the server renders `withheld` as "pushed `{branch}`".

    A push the remote refuses because the name carries another item's commits (GRPH-2479)
    is moved to a free name, the item's branch is pointed there, and the new name is put
    in `rows_moved[item]` so the caller proposes it instead of the other item's ref.

    `refused` says an earlier push of this branch was refused. Until the remote is seen to
    have the branch, that stands: a remote that did not answer, or a clone without the
    branch, is not a reason to run `gh pr create` on it (GRPH-2824).
    """
    if rows_moved is None:
        rows_moved = {}
    attempt_key = ("push_refused", item, branch)
    refused = refused or attempt_key in logged
    standing = (f"branch {branch} is not known to be on the remote and its last push was "
                "refused") if refused else ""
    pushed = None
    try:
        here = wt_mod.branch_exists(repo, branch)
        if not here and not refused:
            return ""
        remote = wt_mod.remote_name(repo, branch)
        if not remote.known:
            return standing
        if not here:
            return "" if remote.exists else standing
        # GRPH-2479. A name on the remote is not the same as this branch on the remote:
        # `create` reserves the name at the base, and another clone may have pushed its
        # own item under it. Only a remote tip that IS this tip needs no push.
        if remote.exists and remote.sha == _tip(repo, branch):
            logged.discard(attempt_key)
            return ""
        pushed = wt_mod.push_branch(repo, branch, base)
        if pushed.rejected and item:
            moved = wt_mod.move_to_free_name(repo, branch, item)
            if moved.ok:
                if moved.moved_from:
                    _record_moved(planner, item, branch, moved, repo, logged)
                    rows_moved[item] = moved.branch
                return ""
            if wt_mod.needs_workflow_scope(moved.reason):
                pushed = moved
    except (OSError, subprocess.SubprocessError, wt_mod.GitError):
        # A push that was refused stays refused when the move to a free name raised.
        if pushed is None:
            return standing
    if pushed.ok or pushed.skipped:
        logged.discard(attempt_key)
        return ""
    logged.add(attempt_key)
    why = (pushed.reason or "").strip() or "the push failed"
    key = ("unpushed", item, branch)
    if planner is not None and item and key not in logged:
        logged.add(key)
        try:
            planner.post_observation(item_id=item, kind="unpushed", branch=branch,
                                     reason=why)
        except Exception as exc:  # noqa: BLE001 — reported, never fatal
            observe.emit("unpushed_note_lost", item=item,
                         detail=f"{item}: unpushed note not recorded: {exc}")
    return f"branch {branch} was never pushed and the push failed: {why}"


def _record_moved(planner, item: str, branch: str, moved, repo: Path, logged: set) -> None:
    """Point `item`'s branch at the name its tip was moved to (GRPH-2479). Never fatal."""
    reason = (f"{branch} on {moved.remote} carries another item's commits (the push was "
              f"refused as non-fast-forward); pushed as {moved.branch}")
    observe.emit("branch_moved", item=item, branch=branch, detail=f"{item}: {reason}")
    key = ("moved", item, moved.branch)
    if planner is None or key in logged:
        return
    logged.add(key)
    try:
        planner.post_observation(item_id=item, kind="moved", branch=moved.branch,
                                 commit=_tip(repo, moved.branch) or None, reason=reason)
    except Exception as exc:  # noqa: BLE001 — reported, never fatal
        observe.emit("moved_note_lost", item=item,
                     detail=f"{item}: branch move not recorded: {exc}")


def _pr_opened(rows: list[dict], repo: Path, base: str, logged: set, *,
               planner=None, agent_id: str = "",
               eligibility_shortcut: bool = True) -> tuple[list[dict], list[dict]]:
    """Split unheld review rows into (has a linked PR, waiting for one) (GRPH-1730).

    A reviewer's `sign_off` is refused `pr_missing` for a branch with no linked PR, so a
    spawn for one is wasted: nine reviewers passed the same head on GRPH-1727 after
    `gh pr create` hit the GraphQL rate limit once and was never tried again. The PR is
    opened HERE, each poll, before a reviewer is spawned. A rate limit falls back to the
    REST pulls endpoint inside `propose` (GRPH-1752); this is the retry of that failure,
    and of any other transient `gh` error, on the next poll.

    A row whose open failed is held back. A `skipped` answer (no gh, no base) does not
    hold a row: a repo that cannot propose must not wedge its review queue.

    `eligibility_shortcut` (the default) is reviewer eligibility, not proposal: a row
    that already carries some other `done` refusal keeps its reviewer and is not opened
    here. The proposal pass turns it off (GRPH-3527). That refusal is not a pull request.
    Leaving the row ready opens nothing and logs nothing.
    """
    from . import propose
    from .supervisor import _branch_head

    ready: list[dict] = []
    waiting: list[dict] = []
    for row in rows:
        item = str(row.get("id") or "")
        reconcile_review_branch(repo, row, planner=planner, agent_id=agent_id, logged=logged)
        branch = str(row.get("branch") or "")
        superseded = bool(branch and _linked_pr(row)
                          and _linked_pr_is_superseded(repo, row, branch))
        # The third clause is the reviewer shortcut. The proposal pass does not use it:
        # an earlier refusal that is not `pr_missing` still leaves the row with no PR.
        if not branch or (_linked_pr(row) and not superseded) or (
                eligibility_shortcut and not superseded
                and not _pr_missing_is_the_only_refusal(row)):
            ready.append(row)
            continue
        moved: dict = {}
        unpushed = _publish_if_local_only(repo, branch, base, item, planner, logged, moved,
                                          refused=_refused_before(row, branch))
        if unpushed:
            # GRPH-2824. Out of `review`, so neither a wait nor a reviewer: a person acts.
            if block_unpushable(planner, item, branch, unpushed, agent_id):
                continue
            _note_pr_wait(logged, item, unpushed)
            waiting.append(row)
            continue
        if moved.get(item):
            branch = moved[item]
            row["branch"] = branch
        try:
            subject = propose.title_subject(repo, branch, base)
            title, body = propose.describe(branch, [item] if item else [], subject)
            got = propose.propose(
                repo, branch, base, title=title, body=body,
                head=_branch_head(repo, branch),
                items=[item] if item else ())
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            got = propose.Proposed(branch=branch, reason=f"gh could not run: {exc}")
        if got.url:
            # An existing PR and a PR this call just opened are the same fact: until the
            # url is on the item, the next sign_off is still `pr_missing`.
            if _record_pr(planner, item, branch, got.url):
                _stamp_link(row, branch, got.url)
                if superseded and item:
                    try:
                        propose.close_item_prs(
                            repo, item, got.url,
                            comment=f"Superseded by {got.url} (item rebuilt on {branch})",
                            older_drafts_only=True)
                    except (OSError, subprocess.SubprocessError):
                        pass
                ready.append(row)
                continue
            _note_pr_wait(logged, item, _LINK_REFUSED.get(item)
                          or got.reason or "PR opened but not recorded on the item")
            _count_link_wait(item, got.url)
            waiting.append(row)
            continue
        if got.skipped:
            ready.append(row)
            continue
        reason = got.reason or "no PR"
        # GRPH-1843. "No commits between" is not a retry: the branch has nothing
        # to propose, and parking it here renewed the review hold every cycle.
        if _no_commits_between(reason) and _release_empty_review(
                planner, row, reason, agent_id):
            continue
        _note_pr_wait(logged, item, reason)
        waiting.append(row)
    return ready, waiting


def ci_verdict(repo: Path, branch: str) -> tuple[str, str, str]:
    """(state, head, failing_job) for `branch`'s PR (GRPH-1392): `propose.ci_rollup`.

    `unknown` (no gh, no PR, no checks, unreadable) does not hold a reviewer: a repo without
    CI must not wedge its review queue.
    """
    from . import propose
    return propose.ci_rollup(repo, branch)


#: How many times the same head may show only an external check red before it is held
#: (GRPH-1757). Below this the head stays reviewable. A bounce is never one of the exits.
EXTERNAL_RED_HOLD_AFTER = 3

#: Tail of the blocker `_hold_external_red` writes. Not the dependency hold mark: that
#: lift clears only its own sentence, and this one is not a missing commit.
EXTERNAL_HOLD_MARK = "[gbfleet external check hold]"


def external_hold_text(checks: str) -> str:
    """The blocker a person reads when an external check stays red (GRPH-1757).

    Names the check. Avoids the words the builder-CI sweep treats as "the author blocked
    on a missing local engine", so that sweep does not reopen this hold into a rebuild.
    """
    shown = checks.strip() or "unknown check"
    return (f"external check still red: {shown}. "
            f"Repo actions passed; not returned to the author. {EXTERNAL_HOLD_MARK}")


def _lift_external_hold(planner: Graphban, item: str, agent_id: str) -> None:
    """Clear the external-check hold once the head is actually green."""
    args: dict = {"id": item, "blocker": ""}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("ci_red_external_unlifted", item=item, detail=str(exc))
        return
    observe.emit("ci_red_external_lifted", item=item,
                 detail=f"{item}: external check hold cleared; the head is green")


def _external_cycles(logged: set, item: str, head: str) -> int:
    n = 0
    while ("ci_red_external_cycle", item, f"{head}#{n + 1}") in logged:
        n += 1
    return n


def _hold_external_red(planner: Graphban, item: str, checks: str, head: str,
                       agent_id: str) -> bool:
    """Write the named hold. False when the write was refused — the caller then waits
    and retries, and does not bounce."""
    note = (f"gbfleet: external check still red after {EXTERNAL_RED_HOLD_AFTER} reads "
            f"at {head[:12]}: {checks}. Not returned to the author.")
    args: dict = {
        "id": item,
        "blocker": external_hold_text(checks),
        "evidence": [{"kind": "note", "detail": note}],
    }
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("ci_red_external_unrecorded", item=item, detail=str(exc))
        return False
    observe.emit("ci_red_external_hold", item=item, commit=head, job=checks,
                 detail=f"{item}: held on {checks} at {head[:12]}")
    return True


def _take_external_red(row: dict, item: str, head: str, job: str, logged: set,
                       planner: Graphban | None, agent_id: str,
                       ready: list[dict], waiting: list[dict], _blocked: list[dict]) -> None:
    """Do not bounce. Log `ci_red_external` once, review until the hold, then hold.

    The hold stays in `waiting`, not `blocked`. `blocked` is a row that left `review`
    (a bounce). This row is still in review: dropping it there lets the drain exit
    idle while the item sits unsigned, which reads as a clear queue.
    """
    if EXTERNAL_HOLD_MARK in str(row.get("blocker") or ""):
        waiting.append(row)
        return
    n = _external_cycles(logged, item, head) + 1
    logged.add(("ci_red_external_cycle", item, f"{head}#{n}"))
    log_key = ("ci_red_external", item, head)
    if log_key not in logged:
        logged.add(log_key)
        from . import propose
        unread = str(getattr(propose.ci_rollup, "required_note", "") or "")
        statuses = str(getattr(propose.ci_rollup, "statuses_note", "") or "")
        extra_bits = [bit for bit in (unread, statuses) if bit]
        extra = f" ({'; '.join(extra_bits)})" if extra_bits else ""
        observe.emit(
            "ci_red_external", item=item, commit=head, job=job,
            detail=f"{item}: external check red at {head[:12]}: {job}{extra}")
    if n >= EXTERNAL_RED_HOLD_AFTER:
        hold_key = ("ci_red_external_hold", item, head)
        if hold_key not in logged:
            if planner is not None and _hold_external_red(planner, item, job, head, agent_id):
                logged.add(hold_key)
        waiting.append(row)
        return
    ready.append(row)


def _tip(repo: Path, branch: str) -> str:
    """`branch`'s commit, or "" when this clone cannot name it."""
    if not branch:
        return ""
    try:
        return wt_mod._git(repo, "rev-parse", branch).strip()
    except (OSError, wt_mod.GitError):
        return ""


def _note_branch_mismatch(logged: set | None, row: dict, item_branch: str, item_head: str,
                          pr_branch: str, pr_head: str) -> None:
    """One `review_branch_mismatch` for this pair of heads. A repeat poll says nothing."""
    item = str(row.get("id") or "")
    key = ("review_branch_mismatch", item,
           f"{item_branch}@{item_head}|{pr_branch}@{pr_head}")
    if logged is not None and key in logged:
        return
    if logged is not None:
        logged.add(key)
    detail = (f"{item}: review_branch_mismatch item.branch {item_branch}"
              f"@{item_head[:12] or '?'} pr {pr_branch}@{pr_head[:12] or '?'}")
    observe.emit("review_branch_mismatch", item=item, branch=item_branch,
                 pr_branch=pr_branch, commit=item_head, pr_head=pr_head, detail=detail)


def review_ci_branch(repo: Path, row: dict, logged: set | None = None) -> tuple[str, str]:
    """`(branch, pr_head)` the review gate and the reviewer's CI check read (GRPH-1770).

    `item.branch` and "" unless the item's recorded PR has its head on another branch
    that descends from `item.branch`. That PR head is where CI ran: GRPH-1715 sat in
    review for two hours because `gb/line-17` was red while PR #1878 on `gb/line-12`
    was green, and every check asked `gh` about `item.branch`.

    A different head that does not descend is not that PR. The drain emits one
    `review_branch_mismatch` naming both branches and both heads, and the checks stay
    on `item.branch`. Looking only at `item.branch` and saying nothing is how the row
    waited. No recorded PR, or a PR that cannot be read, is not a mismatch: there are
    not two heads to name, and the checks stay on `item.branch`.
    """
    item_branch = str(row.get("branch") or "").strip()
    url = _recorded_pr_url(row)
    if not item_branch or not url:
        return item_branch, ""
    from . import propose
    try:
        pr, _err = propose.view(repo, url)
    except (OSError, subprocess.SubprocessError, ValueError):
        pr = None
    if not isinstance(pr, dict):
        return item_branch, ""
    pr_branch = str(pr.get("headRefName") or "").strip()
    pr_head = str(pr.get("headRefOid") or "").strip()
    if not pr_branch or pr_branch == item_branch:
        return item_branch, ""
    item_head = _review_branch_tip(repo, item_branch)
    if item_head and pr_head and wt_mod.is_ancestor(repo, item_head, pr_head):
        return pr_branch, pr_head
    _note_branch_mismatch(logged, row, item_branch, item_head, pr_branch, pr_head)
    return item_branch, ""


_LEDGER_JOBS = re.compile(r"failing jobs: ([^;]+)")


def _forge_remote(repo: Path) -> bool:
    """Whether `repo` has an origin URL a PR could be opened against."""
    try:
        done = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(repo), capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool((done.stdout or "").strip())


def _open_pr_for_uncovered_head(repo: Path, row: dict, branch: str, head: str,
                                base: str, planner, logged: set) -> bool:
    """Open a PR for `branch` so CI can run on `head`. False when this box cannot.

    A missing `gh`, a missing login, or a repo with no origin cannot open one.
    That wait is `review_waits_on_pr`, not a reopen onto an older red head
    (GRPH-2581). True once a URL comes back, including a PR that was already open.
    """
    from . import propose
    from .supervisor import _branch_head
    if not branch or not _forge_remote(repo) or not propose.find():
        return False
    # A confirmed login is cached for the run; a refusal or an unread probe asks
    # again, so one blip does not refuse this opener for the rest of the drain
    # (GRPH-2635).
    if wt_mod.gh_logged_in(repo) is not True:
        return False
    base = (base or "").strip()
    if not base or base == "origin/HEAD":
        # The forge needs a branch name, even though Git can read origin/HEAD.
        base = ""
        for ref in (wt_mod.default_ref(repo, "origin"), "origin/main", "main"):
            if ref and _ref_readable(repo, ref):
                base = ref
                break
    if not base:
        return False
    item = str(row.get("id") or "")
    try:
        subject = propose.title_subject(repo, branch, base)
        title, body = propose.describe(branch, [item] if item else [], subject)
        got = propose.propose(
            repo, branch, base, title=title, body=body,
            head=head or _branch_head(repo, branch),
            items=[item] if item else ())
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if not got.url:
        return False
    # Once per head for the life of this process. propose returns the same URL
    # on every later poll, and an unguarded post would append one note per cycle.
    key = ("pr_for_uncovered", item, head)
    if key not in logged and _record_pr(planner, item, branch, got.url):
        logged.add(key)
        _stamp_link(row, branch, got.url)
    return True


def _uncovered_wait(repo: Path) -> str:
    """Why no PR could be opened for an uncovered head: the GitHub limit with its reset
    when that is what stopped it, else that this box cannot open one (GRPH-3143)."""
    held = ""
    if _forge_remote(repo):
        held = wt_mod.gh_hold(repo, limit="rest")
        if not held and wt_mod.gh_logged_in(repo) is None:
            held = wt_mod.gh_hold(repo)
    return held or "this box cannot open one"


#: The notes that record a head on the item: a build outcome or a merge before a resume
#: (`gbfleet: head is`), and the builder's hand-off (`gbfleet: committed`).
_RECORDED_HEAD = re.compile(r"gbfleet: (?:head is|committed) ([0-9a-f]{7,40})\b")


def _recorded_heads(row: dict) -> tuple[list[str], str]:
    """`(heads, newest)`: the row's heads in the order they were first recorded, and the
    head its newest head note names (GRPH-3199). Evidence rows carry no time; they are
    append-only, so their order is the order. A CI attestation places the head it judged."""
    heads: list[str] = []
    newest = ""
    for entry in row.get("evidence") or []:
        if not isinstance(entry, dict):
            continue
        named = _RECORDED_HEAD.findall(str(entry.get("detail") or "").lower())
        if named:
            newest = named[-1]
        if entry.get("kind") == "attestation":
            named = [str(entry.get("commit") or "").strip().lower()]
        for sha in named:
            if sha and not any(_same_tip(sha, seen) for seen in heads):
                heads.append(sha)
    return heads, newest


def _recorded_head_past(repo: Path, row: dict, head: str) -> str:
    """The newest head recorded on the item when it came after `head`, else "" (GRPH-3199).

    A drain in another clone cannot read a rework that is not pushed, and may never have
    fetched the branch at all, so its own branch tip says nothing. The item still names the
    rework. When this clone has both commits, ancestry decides. When it does not, the
    record's order does: `head` was recorded first, and the newest head after it. A `head`
    the item never recorded is a push from elsewhere, and its red is the item's.
    """
    heads, newest = _recorded_heads(row)
    if not newest or _same_tip(newest, head):
        return ""
    if _tip(repo, f"{head}^{{commit}}") and _tip(repo, f"{newest}^{{commit}}"):
        if wt_mod.is_ancestor(repo, head, newest):
            return newest
        if wt_mod.is_ancestor(repo, newest, head):
            return ""  # `head` descends from the newest recorded head: it is the later one
        # GRPH-3659. A rebase replaces a head: the old one is not an ancestor of the new
        # one. The record's order still says which came later, so a red (or cancelled) run
        # on the replaced head is not charged to the item.
    at = [i for i, sha in enumerate(heads) if _same_tip(sha, head)]
    new = [i for i, sha in enumerate(heads) if _same_tip(sha, newest)]
    return newest if at and new and at[0] < new[0] else ""


def _unpushed_tip_past(repo: Path | None, branch: str, head: str,
                       row: dict | None = None) -> str:
    """The head under review when it is past `head`, else "" (GRPH-2777, GRPH-2920).

    That is this clone's branch tip when it descends strictly past `head`: a rework the
    builder committed and handed back unpushed, or the supervisor's merge of the base
    before it proposes. With `row`, it is else the newer head the item records, which is
    all a drain in another clone can see (GRPH-3199). A CI verdict on `head` is the older
    head's, never the newer one's.
    """
    head = (head or "").strip()
    if repo is None or not branch or not head:
        return ""
    tip = _tip(repo, branch)
    if tip and not _same_tip(tip, head) and wt_mod.is_ancestor(repo, head, tip):
        return tip
    return _recorded_head_past(repo, row, head) if row else ""


def _compared_heads(repo: Path | None, branch: str, row: dict) -> str:
    """What a red head was compared with, for the note that charges it (GRPH-3199)."""
    tip = _tip(repo, branch) if repo is not None else ""
    newest = _recorded_heads(row)[1]
    return (f"Compared with: branch tip {tip[:12] or 'not in this clone'}, "
            f"newest head recorded on the item {newest[:12] or 'none'}.")


def _wait_on_unpushed_tip(item: str, tip: str, red_head: str, job: str,
                          logged: set) -> None:
    """Log once per tip that a red on an older head is not charged to the tip (GRPH-2920)."""
    key = ("review_waits_on_ci", item, tip)
    if key in logged:
        return
    logged.add(key)
    observe.emit("review_waits_on_ci", item=item, commit=tip, detail=(
        f"{item}: the head under review, {tip[:12]}, is past {red_head[:12]}, the head CI failed at "
        f"({job or 'unknown check'}); that red is the old head's and is not charged to "
        "this item — no reopen and no reviewer until the tip is pushed and CI answers it"))


def _ledger_gate(row: dict, item: str, state: str, head: str, job: str,
                 logged: set, *, repo: Path | None = None, branch: str = "",
                 planner: Graphban | None = None,
                 base: str = "",
                 agent_id: str = "") -> tuple[str, str, str]:
    """Narrow a `green` / `unknown` rollup by the ledger's `suite_green` (GRPH-2486).

    Returns the `(state, head, job)` `_ci_attested` acts on:
    - a passing `suite_green` on the head, or a row with no CI attestation at all: as given;
    - a failing one and no passing one: `red`, naming the jobs it names, so the item goes
      back to its builder and no reviewer starts;
    - nothing yet on the head: `pending`, so the row waits on CI, logged once per head as
      `review_waits_on_ci` naming what GitHub read;
    - `pending` too when the local branch has moved past the head GitHub names
      (GRPH-2777): after a bounce, that head's `suite_green` is the bounced build's
      attestation, and the rework (or the supervisor's merge before proposing) is
      local-only. The wait names the tip; nothing is opened or bounced here, because
      the rework's supervisor is still proposing;
    - `needs_pr`: GitHub named no head, the branch tip (or the newest build-outcome
      note) is a commit no attestation covers, and this box cannot open a PR for it.
      Logged once per head as `review_waits_on_pr`. The item is not reopened.
    - `bounced`: the PR now exists and CI will not run on this head. The bounce is
      already recorded. The caller does not log a CI wait.

    GitHub naming no head is not the newest attested commit (GRPH-2581). The head
    asked about is the branch tip, else the newest build-outcome note, else
    `head_commit`. A failed `suite_green` on a head the branch has moved past is
    not `red`.

    The CI wait has no release until a PR exists for the head: `sign_off` is refused
    without `suite_green` on it. On a box that can open one, the PR is opened before
    the row is waited on. The row is reviewable when CI answers.
    """
    github_head = (head or "").strip()
    ledger, detail = ledger_ci(row, github_head, repo=repo, branch=branch)
    tip = _tip(repo, branch) if repo is not None and branch else ""
    if not github_head:
        head = watcher_mod.review_head(row, tip=tip)
    if ledger == "red":
        m = _LEDGER_JOBS.search(detail)
        jobs = (m.group(1).strip() if m else "") or job or "suite_green"
        # GRPH-2920. The red is on the head GitHub names; a tip past it is a rework the
        # remote does not carry yet. Reopening now charges the old head's red to it.
        past = _unpushed_tip_past(repo, branch, github_head, row)
        if past:
            _wait_on_unpushed_tip(item, past, github_head, jobs, logged)
            return "pending", past, jobs
        return "red", head, jobs
    if (ledger == "green" and github_head and tip
            and not _same_tip(tip, github_head)
            and wt_mod.is_ancestor(repo, github_head, tip)):
        # GRPH-2777. The branch descends past the head GitHub names: a bounce's rework,
        # or the supervisor's merge before proposing, is local-only. The green is the
        # old head's attestation and never answers for this work. Wait for the tip to
        # be pushed and attested; opening a PR or bouncing here would race the rework's
        # supervisor, which is still proposing.
        key = ("review_waits_on_ci", item, tip)
        if key not in logged:
            logged.add(key)
            observe.emit("review_waits_on_ci", item=item, commit=tip, detail=(
                f"{item}: branch tip {tip[:12]} is ahead of the attested head "
                f"{github_head[:12]}; that suite_green is the old head's — no reviewer "
                "until the tip is pushed and CI attests it"))
        return "pending", tip, job
    if ledger != "waiting":
        return state, head, job
    # A head_commit with no tip is the row's own head (a push GitHub has not named
    # yet). Only a tip, or a build-outcome note standing in for one, is a head no
    # PR carries (GRPH-2581).
    noted = watcher_mod.review_head(row)
    from_tip = bool(tip) and _same_tip(tip, head)
    from_note = (not from_tip and bool(noted) and _same_tip(noted, head)
                 and not _same_tip(str(row.get("head_commit") or ""), head))
    if ((from_tip or from_note) and head and not head_seen_by_ci(row, head)
            and repo is not None):
        if not _open_pr_for_uncovered_head(
                repo, row, branch, head, base, planner, logged):
            _note_pr_wait(
                logged, item,
                f"no pull request for {head[:12]}; {_uncovered_wait(repo)}",
                head=head)
            return "needs_pr", head, job
        # The PR exists now. Read it before the wait. A `gh pr view` before this
        # open names a pull request that was not there yet (GRPH-2591).
        if _release_if_ci_will_not_run(
                repo, row, branch=branch, head=head, logged=logged,
                planner=planner, agent_id=agent_id,
                allow_no_run=True, run_open=False):
            return "bounced", head, job
    key = ("review_waits_on_ci", item, head)
    if key not in logged:
        logged.add(key)
        observe.emit("review_waits_on_ci", item=item, commit=head, detail=(
            f"{item}: no suite_green recorded at {head[:12] or 'its head'} yet "
            f"(GitHub rollup: {state}); no reviewer until CI attests it"))
    return "pending", head, job


#: How long a review head may have no check run before it is bounced (GRPH-2591).
#: Waiting is only right while a run is queued or in progress. Override with
#: `GBFLEET_CI_NEVER_RAN_AFTER` (seconds). A non-positive or unreadable value
#: keeps the default: a bad setting must not bounce every row on the first pass.
CI_NEVER_RAN_AFTER = 15 * 60
CI_NEVER_RAN_AFTER_ENV = "GBFLEET_CI_NEVER_RAN_AFTER"


def ci_never_ran_after() -> float:
    """Seconds after the push with no registered run before a review row bounces."""
    raw = os.environ.get(CI_NEVER_RAN_AFTER_ENV, "").strip()
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        value = 0.0
    return value if value > 0 else float(CI_NEVER_RAN_AFTER)


def _bounce_review(planner, item: str, head: str, reason: str, agent_id: str,
                   logged: set, *, event: str) -> bool:
    """Bounce `item` to its builder. False when the write did not land.

    The event is logged once per head after a bounce that landed. A refused
    write is not logged as done, so the next pass tries again.
    """
    if planner is None or not item:
        return False
    # Absent kind is stored as NULL and left out of the review gate rows (GRPH-2369).
    args: dict = {"id": item, "reason": reason, "kind": "defect",
                  "failure_class": "delivery"}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("bounce", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit(f"{event}_unrecorded", item=item, commit=head, detail=str(exc))
        return False
    key = (event, item, head)
    if key not in logged:
        logged.add(key)
        observe.emit(event, item=item, commit=head, detail=reason)
    return True


def _release_if_ci_will_not_run(
    repo: Path, row: dict, *, branch: str, head: str, logged: set,
    planner, agent_id: str = "", allow_no_run: bool = False, run_open: bool = False,
) -> bool:
    """Bounce a review row whose CI will not attest this head (GRPH-2591).

    True when the bounce landed. The caller then does not wait on the row.

    A conflict (`DIRTY` or `CONFLICTING`) bounces on this pass, through the
    same sentence the trunk merge uses: behind the base with conflicts; the
    child resolves them first, naming the files when git can. A clean PR with
    no check run registered, past `ci_never_ran_after`, bounces with its own
    event (`review_ci_never_ran`), saying no CI ran for the head and since when.

    A live review claim is left to that reviewer. An unreadable PR stays a
    wait: not seeing the merge state is not a conflict, and not seeing the
    runs is not "no run". `allow_no_run` is false when this row is not waiting
    on CI (a repo with no CI must stay reviewable). `run_open` is a rollup
    already read as queued or running.
    """
    from .until_review import review_held
    if review_held(row):
        return False
    item = str(row.get("id") or "")
    if not item or not branch:
        return False
    from . import propose
    try:
        pr = propose.pr_head_state(repo, branch)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if not pr.readable:
        return False
    at = pr.head or head
    if propose.pr_conflicts(pr):
        base_ref = f"origin/{pr.base}" if pr.base else "origin/HEAD"
        try:
            files = propose.rebase_conflicts(repo, base_ref, at)
        except (OSError, subprocess.SubprocessError):
            files = []
        reason = propose.review_conflict_reason(branch, pr.base, files)
        return _bounce_review(
            planner, item, at, reason, agent_id, logged, event="review_pr_conflict")
    if not allow_no_run:
        return False
    if not propose.no_ci_expired(
            pr, now=time.time(), window=ci_never_ran_after(), run_open=run_open):
        return False
    started, source = propose.no_ci_clock(pr)
    reason = propose.no_ci_reason(at, float(started or 0), source=source)
    return _bounce_review(
        planner, item, at, reason, agent_id, logged, event="review_ci_never_ran")


#: Alembic's own words for two heads (GRPH-3528). A red job that names no failed test has
#: to print them; a test's name is not a diagnostic.
_CLASH_LOG = re.compile(r"Multiple head revisions are present|Multiple heads are present"
                        r"|The script directory has multiple heads")
#: The exceptions Alembic raises for it, as pytest prints one after ` - `, with or without
#: the module. Whole words only: CI prints the message uncut, and `CommandError: Mul...`
#: could be the start of some other message.
_CLASH_ERROR = re.compile(
    r"^(?:[\w.]+\.)?(?:CommandError: (?:Multiple head revisions are present"
    r"|Multiple heads are present|The script directory has multiple heads)"
    r"|MultipleHeads: Multiple heads are present)")
#: An assertion whose left side is a list or tuple of quoted values: `assert ['0359', '0359'] ==`.
_HEADS_ASSERT = re.compile(
    r"""^(?:AssertionError:\s*)?assert\s+\(*[\[(]\s*((?:'[^']*'|"[^"]*")(?:\s*,\s*(?:'[^']*'|"[^"]*"))+)""")
#: `FAILED <node id> - <message>`: the message only. A node id has no ` - ` outside a parameter.
_OUTCOME_MESSAGE = re.compile(r"^(?:FAILED|ERROR)\s+\S+\s+-\s+(.*)$")


def _clash_explains(revisions: frozenset[str]) -> Callable[[str], bool]:
    """Whether a failed pytest line's own message is this migration clash (GRPH-3528).

    Two messages are: Alembic's two-heads error, and an assertion that lists two or more
    heads which are all in `revisions` (the base's head and the branch's new revisions).
    The test's name decides nothing. `test_revision_is_the_single_head_after_0220` failing
    with `wrong parent` is another failure, and so is a line with no message.
    """
    def explains(line: str) -> bool:
        m = _OUTCOME_MESSAGE.match(line.strip())
        if not m:
            return False
        message = m.group(1).strip()
        if _CLASH_ERROR.match(message):
            return True
        listed = _HEADS_ASSERT.match(message)
        if not listed or not revisions:
            return False
        heads = re.findall(r"""['"]([^'"]*)['"]""", listed.group(1))
        return len(heads) > 1 and all(h in revisions for h in heads)
    return explains


#: In every wait line for a row behind another's renumber. Old ones are dropped each pass.
MIGRATION_WAIT = "waiting for the migration turn"


@dataclass
class MigrationTurns:
    """What one pass decided about review rows that add migrations (GRPH-3528).

    `held` rows are not staffed, read for CI or sent back on this pass. `poll` names those
    whose new head CI has not answered for. `base` is the commit a renumber chains off.
    `migration` is that commit's Alembic head. `item` keeps the turn after it is signed
    off and leaves the review rows, until `migration` changes or the turn lapses. A
    commit that does not move the Alembic head does not clear `item`.
    """

    base: str = ""
    migration: str = ""
    item: str = ""
    held: list[dict] = field(default_factory=list)
    waits: list[str] = field(default_factory=list)
    poll: list[str] = field(default_factory=list)
    #: GRPH-3573. Failed renumbers per (item, head, main's migration head).
    failures: dict = field(default_factory=dict)
    #: Keys that failed `MIGRATION_GIVE_UP_AFTER` times: not tried again, and no turn kept.
    gave_up: dict = field(default_factory=dict)
    #: Rows whose current head still matches a failed renumber on this pass.
    gave_up_this_pass: set[str] = field(default_factory=set)


#: A renumber that fails this many passes in a row for one head gives up the turn.
MIGRATION_GIVE_UP_AFTER = 3


def _remote_heads(repo: Path, remote: str) -> dict[str, str]:
    """`{branch: sha}` on `remote`, or {} when it did not answer."""
    proc = wt_mod._bounded_git(["git", "ls-remote", "--heads", remote], repo)
    if proc.returncode != 0:
        return {}
    heads: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            heads[ref[len("refs/heads/"):]] = sha
    return heads


def _migration_head(files: dict[str, str]) -> str:
    """Alembic heads at one tree, joined so two heads are not read as one.

    The same revisions on two commits are the same head. A README commit does not
    release a migration turn (GRPH-3528).
    """
    from . import migration_renumber
    return ",".join(migration_renumber.heads_of(files))


def _versions_of(repo: Path, remote: str, branch: str, sha: str) -> dict[str, str] | None:
    """The migrations at `sha`, fetching `branch` when the commit is not here yet."""
    from . import migration_renumber
    files = migration_renumber.versions_at(repo, sha)
    if files is None:
        wt_mod._bounded_git(["git", "fetch", "--no-tags", remote, f"refs/heads/{branch}"], repo)
        files = migration_renumber.versions_at(repo, sha)
    return files


def _turn_lapsed(planner, repo: Path, item: str, row: dict | None) -> bool:
    """Whether the item holding the turn was sent back, closed or blocked."""
    from . import propose
    from .until_review import review_needs_person
    if row is None:
        try:
            row = planner.call("get_item_details", id=item)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            return False
        if not isinstance(row, dict):
            return False
        # `done` is signed off and not merged yet: main has not moved, so it keeps the turn.
        if str(row.get("status") or "") not in ("review", "done"):
            return True
    if row.get("blocker") or review_needs_person(row):
        return True
    url = _recorded_pr_url(row)
    if url:
        try:
            pr, _err = propose.view(repo, url)
        except (OSError, subprocess.SubprocessError, ValueError):
            pr = None
        if isinstance(pr, dict) and str(pr.get("state") or "").upper() == "CLOSED":
            return True
    return False


def _clash_revisions(base_files: dict[str, str], files: dict[str, str],
                     fork: dict[str, str] | None) -> frozenset[str]:
    """The heads a merge of this branch into the base can show: the base's, and the branch's own."""
    from . import migration_renumber
    revs = set(migration_renumber.heads_of(base_files))
    for path in migration_renumber.new_on_branch(base_files, files, fork):
        match = migration_renumber._REV.search(files[path])
        if match:
            revs.add(match.group(1))
    return frozenset(revs)


def migration_turns(planner, repo: Path, base: str, remote: str, rows: list[dict], *,
                    turns: MigrationTurns, live: list, under_review: set[str],
                    review_spawn_open: bool, stopped, logged: set,
                    agent_id: str = "") -> MigrationTurns:
    """Renumber at most one review branch onto main's current migration head (GRPH-3528).

    CI tests a PR merged with main, so a taken migration number turns it red before it can
    be signed off, and the merger's renumber is never reached. `rows` are in the drain's
    review order. A row already fitting main's head has the turn; else the first clashing
    one is renumbered. The other clashing rows wait until main's head moves. A row with a
    live builder or reviewer is never rewritten, and a red run with any other failure is
    left to the ordinary send-back: each failed test's message has to show the two heads.
    """
    from . import migration_renumber
    from .until_review import _live_on, review_held
    turns.held, turns.waits, turns.poll = [], [], []
    turns.gave_up_this_pass.clear()
    if not rows or not remote or not base.startswith(remote + "/") or not Path(repo).is_dir():
        return turns
    heads = _remote_heads(repo, remote)
    main = base[len(remote) + 1:]
    base_sha = heads.get(main, "")
    if not base_sha:
        return turns
    base_files = _versions_of(repo, remote, main, base_sha)
    if base_files is None:
        return turns
    # The turn follows the Alembic head, not the commit a renumber chains off.
    # Clearing on any new base SHA drops a signed-off holder that is no longer
    # in `rows`, and the next clashing PR is renumbered onto the same head.
    head = _migration_head(base_files)
    if turns.migration != head:
        turns.item = ""
        turns.migration = head
        turns.failures.clear()
        turns.gave_up.clear()
    turns.base = base_sha
    by_id = {str(r.get("id") or ""): r for r in rows}
    if turns.item and _turn_lapsed(planner, repo, turns.item, by_id.get(turns.item)):
        turns.item = ""

    fits: list[str] = []
    clashing: list[tuple[dict, str, str, str, object]] = []
    for row in rows:
        item = str(row.get("id") or "")
        branch, _ = review_ci_branch(repo, row, logged)
        sha = heads.get(branch, "")
        if not item or not sha or item in stopped:
            continue
        files = _versions_of(repo, remote, branch, sha)
        if files is None:
            continue
        # The merge-base tells a file both sides added at one path from an edit of an old one.
        fork = migration_renumber.fork_versions(repo, base_sha, sha, base_files, files)
        where, planned = migration_renumber.standing(base_files, files, fork)
        if where in ("none", "unknown") or _turn_lapsed(planner, repo, item, row):
            continue
        state, at, _job = ci_verdict(repo, branch)
        if where == "fits":
            fits.append(item)
            if state == "red" and at and at != sha:
                # The red is on the head before the renumber. CI has not answered for this one.
                turns.held.append(row)
                turns.poll.append(item)
            continue
        if state == "red" and at == sha and not _red_jobs_matching(
                repo, branch, _CLASH_LOG, stderr_ok=False, skip=_GATE_LINE,
                tolerate=_clash_explains(_clash_revisions(base_files, files, fork))):
            continue
        clashing.append((row, item, branch, sha, planned))

    if not turns.item and fits:
        turns.item = fits[0]
    for row, item, branch, sha, planned in clashing:
        busy = (review_spawn_open or review_held(row) or item in under_review
                or _live_on(live, item, branch))
        refused = bool(getattr(planned, "refused", ""))
        # GRPH-3573. Before the holder check. A row that already gave up is not put
        # back into the queue behind whoever took the turn on the pass after.
        fail_key = (item, sha, turns.migration)
        if fail_key in turns.gave_up:
            turns.gave_up_this_pass.add(item)
            if turns.item == item:
                turns.item = ""
            continue
        holder = turns.item if turns.item != item else ""
        if holder and not refused:
            url = _recorded_pr_url(by_id.get(holder) or {})
            named = f"{holder} ({url})" if url else holder
            line = f"{item}: {MIGRATION_WAIT}; {named} has it"
            turns.waits.append(line)
            turns.held.append(row)
            key = ("migration_turn_wait", item, f"{holder}@{base_sha}")
            if key not in logged:
                logged.add(key)
                observe.emit("review_migration_waits", item=item, commit=sha, detail=line)
            continue
        if busy:
            # Not rewritten under somebody. It keeps its place in the order.
            turns.item = turns.item or ("" if refused else item)
            turns.held.append(row)
            continue
        attempt = migration_renumber.renumber_for_merge(Path(repo), base_sha, sha, branch)
        if attempt.action == "refused":
            if _bounce_review(planner, item, sha, attempt.reason, agent_id, logged,
                              event="review_migration_refused"):
                turns.held.append(row)
                if turns.item == item:
                    turns.item = ""
            continue
        if attempt.action == "none":
            continue
        if attempt.action == "held":
            count = turns.failures.get(fail_key, 0) + 1
            turns.failures[fail_key] = count
            if count >= MIGRATION_GIVE_UP_AFTER:
                line = (f"{item}: migration renumber failed {count} times for this head "
                        f"and main's migration head; not retried until one moves: "
                        f"{attempt.reason}")
                turns.gave_up[fail_key] = line
                turns.gave_up_this_pass.add(item)
                # Named on this pass, which is the one the drain can stall on. Later
                # passes hit `gave_up` above and do not say it again.
                turns.waits.append(line)
                observe.emit("review_migration_gave_up", item=item, commit=sha, detail=line)
                if turns.item == item:
                    turns.item = ""
                continue
        else:
            for key in [k for k in turns.failures if k[0] == item]:
                del turns.failures[key]
        turns.item = item
        turns.held.append(row)
        turns.poll.append(item)
        if attempt.action == "pushed":
            observe.emit("review_migration_renumbered", item=item, commit=attempt.sha,
                         detail=f"{item}: migration renumbered onto {base_sha[:12]}")
        else:
            observe.emit("review_migration_held", item=item, commit=sha, detail=attempt.reason)
    return turns


def _ci_attested(rows: list[dict], repo: Path, logged: set, *,
                 planner: Graphban | None = None,
                 agent_id: str = "",
                 base: str = "",
                 observed: dict[str, tuple[str, str]] | None = None) -> tuple[list[dict], list[dict], list[dict]]:
    """Split unheld review rows into (spawnable, waiting on CI, blocked on red CI) (GRPH-1392).

    A reviewer cannot `sign_off` until CI has attested the head, so a spawn against pending
    CI is wasted: those rows are held back, logged once per head as `review_waits_on_ci`, and
    returned second so the loop keeps polling for them instead of reading them as unsigned.

    A `green` or `unknown` rollup is narrowed by the ledger (GRPH-2486, `_ledger_gate`): a
    row CI attests is spawnable only with a passing `suite_green` on its head, waits as CI
    while none has landed, and goes back to its builder on a failing one.

    An `external` row — every Actions job passed, and only a third-party or non-required
    check is red — is not bounced (GRPH-1757). It stays reviewable and logs
    `ci_red_external` naming the check. The same head still external after
    `EXTERNAL_RED_HOLD_AFTER` reads is a named hold, never a bounce.

    A red row is bounced to its author ONCE (GRPH-1472), the reason naming the failing job
    and tests, and no reviewer is spawned for it. A later red head on a row already bounced
    by this path is reopened to `next` with the blocker cleared (GRPH-1471): parking
    `blocked` with a prose blocker is not claimable, which is how a red review sits until a
    person moves it. If either write is refused the row stays spawnable, so a reviewer is
    still the fallback, never a wedged row. A returned or reopened row has left `review`,
    so the loop drops it rather than reading it as unsigned work.

    Before a row is treated as waiting on CI (GRPH-2591), the PR is read. A head
    GitHub already named is a PR, so that read is first. An empty head has no PR
    yet: the open path runs, and the read is after the PR exists. A conflicted
    head never gets a run and is bounced on this pass. A clean head the ledger is waiting
    on, with no run registered past `ci_never_ran_after`, is bounced as its own event.
    A queued or running rollup still waits. Green does not read the merge state.
    """
    from . import propose
    ready: list[dict] = []
    waiting: list[dict] = []
    blocked: list[dict] = []
    for row in rows:
        item = str(row.get("id") or "")
        reconcile_review_branch(repo, row, planner=planner, agent_id=agent_id, logged=logged)
        stuck_note = branch_mismatch_note(row)
        if stuck_note and (" is not on the remote" in stuck_note
                           or "names the worktree folder" in stuck_note):
            # The branch a reviewer would read does not exist. It waits (and the next
            # listing counts it as stuck through `ci_unattestable`) rather than spawning
            # a reviewer who can only report it unreadable.
            waiting.append(row)
            continue
        # GRPH-1770: CI for a recorded PR whose head is another branch is that head's,
        # not `item.branch`. A head that does not descend stays on `item.branch` and
        # is named; it is not skipped in silence.
        branch, _pr_head = review_ci_branch(repo, row, logged)
        # A stubbed verdict does not write the note. Clear it first so a previous
        # rollup's sentence is not reported as this row's.
        propose.ci_rollup.statuses_note = ""
        state, head, job = ci_verdict(repo, branch)
        statuses_note = str(getattr(propose.ci_rollup, "statuses_note", "") or "")
        if statuses_note:
            key = ("statuses_unread", item, head)
            if key not in logged:
                logged.add(key)
                observe.emit(
                    "statuses_unread", item=item, commit=head,
                    detail=f"{item}: {statuses_note}")
        # A rollup already queued or running. The ledger can also turn `unknown`
        # into `pending` when nothing has attested this head; that is not a run.
        github_pending = state == "pending"
        # GRPH-2591. A head GitHub named is a PR: read it before `_ledger_gate`
        # logs `review_waits_on_ci`. An empty head is not a PR yet — `gh pr view`
        # here would run before the open, on a branch with nothing to view.
        # A conflict bounces whether or not the ledger is waiting. A clean PR
        # with no run bounces only when the ledger would wait (a repo with no
        # CI stays reviewable) and GitHub has not already opened a run.
        if state in ("pending", "unknown") and (github_pending or (head or "").strip()):
            ledger_state, _detail = ledger_ci(row, head, repo=repo, branch=branch)
            if _release_if_ci_will_not_run(
                    repo, row, branch=branch, head=head, logged=logged,
                    planner=planner, agent_id=agent_id,
                    allow_no_run=ledger_state == "waiting" and not github_pending,
                    run_open=github_pending):
                if observed is not None and item in observed:
                    observed[item] = ("blocked", head)
                blocked.append(row)
                continue
        if state in ("green", "unknown"):
            # GRPH-2486. GitHub's rollup is not the gate a reviewer meets: `sign_off`
            # needs a passing `suite_green` in the ledger on the head. Spawning before
            # it lands is a reviewer that says NOT YET and exits.
            # GRPH-2581. An empty GitHub head is the branch tip, not the newest
            # attested commit. A tip no PR carries is opened here when this box can,
            # and waited on by name when it cannot — never reopened off the old red.
            state, head, job = _ledger_gate(
                row, item, state, head, job, logged,
                repo=repo, branch=branch, planner=planner, base=base,
                agent_id=agent_id)
        # Reuse the exact result after the ledger gate, for the original
        # scope only. A staff-every-row addition must not join this queue.
        if observed is not None and item in observed:
            observed[item] = (state, head)
        if state == "bounced":
            blocked.append(row)
            continue
        if state == "needs_pr":
            waiting.append(row)
            continue
        if state == "pending":
            key = ("review_waits_on_ci", item, head)
            if key not in logged:
                logged.add(key)
                detail = f"{item}: CI has not finished at {head[:12]}"
                if statuses_note:
                    held = (f"; required check {job} is not in the rollup" if job else "")
                    detail = f"{item}: {statuses_note}{held} at {head[:12]}"
                observe.emit("review_waits_on_ci", item=item, commit=head, detail=detail)
            waiting.append(row)
            continue
        if state == "external":
            # GRPH-1757. A third-party status (Unkey preview, Vercel, …) is not an Actions
            # failure. Bouncing here sends the author to rebuild code that already passed,
            # and the next attempt escalates off the cheap tier. Below the hold the head is
            # reviewable; the same red head N times is a named hold, never a bounce.
            _take_external_red(row, item, head, job, logged, planner, agent_id,
                               ready, waiting, blocked)
            continue
        if state == "red" and (past := _unpushed_tip_past(repo, branch, head, row)):
            # GRPH-2920. GitHub's red is on the remote head; the item reached review on a
            # newer local tip nobody has pushed yet. Wait for that tip by name: only a red
            # on the head under review sends the item back.
            _wait_on_unpushed_tip(item, past, head, job, logged)
            waiting.append(row)
            continue
        if state == "red":
            key = ("review_ci_red", item, head)
            if key not in logged:
                logged.add(key)
                observe.emit("review_ci_red", item=item, commit=head, job=job,
                             detail=f"{item}: CI failed at {head[:12]}: {job}")
            job_logs: dict = {}  # read each job's log once across both probes below
            if planner is not None and _take_attestation_failure(
                    planner, repo, branch, item, head, logged, job_logs, agent_id):
                # GRPH-3025: scans passed, the box refused the receipt. Not the branch's fault.
                # Asked first: its `Bad Gateway` also reads as a transport flake.
                waiting.append(row)
                continue
            killed_rerun = _rerun_killed_jobs(planner, repo, branch, item, head, logged,
                                              job_logs, agent_id) if planner is not None else ""
            if killed_rerun == RERUN_WAITS:
                # GRPH-3209: every red job was stopped before it could fail a test.
                waiting.append(row)
                continue
            # A head that had that one rerun gets no second one, whatever is red now.
            if planner is not None and not killed_rerun and _rerun_transport_flake(
                    repo, branch, item, head, logged, job_logs):
                # GRPH-1501: the check could not run; it was rerun, so wait for it.
                waiting.append(row)
                continue
            if planner is not None and not review_held(row) \
                    and listed_row_moved(planner, row):
                # GRPH-3202. Somebody else wrote the item after this pass listed it: it
                # is not bounced from that row, and no reviewer is started on it either.
                waiting.append(row)
                continue
            if planner is not None and _return_or_block_ci_red(
                    planner, row, head, job, agent_id,
                    repo=repo, branch=branch, rerun=killed_rerun):
                blocked.append(row)
                continue
        if (state == "green" and planner is not None
                and EXTERNAL_HOLD_MARK in str(row.get("blocker") or "")):
            _lift_external_hold(planner, item, agent_id)
        ready.append(row)
    # GRPH-3211. The server still withholds a killed-only hold from `claim_review`, so a
    # reviewer started for it could only exit. It waits, and is read again on the next poll.
    held = [r for r in ready if watcher_mod.review_hold(r)[0] == "rerun"]
    return [r for r in ready if r not in held], waiting + held, blocked


_TRANSPORT_ERROR = re.compile(
    r"ConnectionResetError|ConnectionRefusedError|Connection refused|Connection reset"
    r"|Errno 104|Errno 111|RemoteDisconnected|Bad Gateway|Service Unavailable"
    r"|\b50[234]\b.{0,40}(?:Server Error|Gateway|Unavailable)", re.I)


#: The first gh whose `api` takes `--allow-escape-sequences` (GHSA-3m3g-3wcr-px46, v2.97.0).
#: From that release on, `gh api` refuses a body carrying terminal escapes without it.
GH_ESCAPE_FLAG_VERSION = (2, 97, 0)


def _flag_unknown(stderr: str) -> bool:
    text = stderr or ""
    return "unknown flag" in text and "--allow-escape-sequences" in text


def read_job_log(repo: Path, job_id: str) -> subprocess.CompletedProcess:
    """`gh api .../actions/jobs/<id>/logs`, raw, on any gh (GRPH-1758, GRPH-2606).

    A gh from v2.97.0 on refuses an Actions log with pytest colour unless
    `--allow-escape-sequences` is passed. An older gh (Ubuntu packages 2.46) does not know
    the flag and refuses the call, so red CI named no tests on that host. When the flag is
    what was refused, the log is read again without it: an older gh prints the escapes as
    they are, and every caller strips them with `_ANSI` before parsing.
    """
    from . import propose
    path = f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}/logs"
    got = propose._gh(repo, "api", path, "--allow-escape-sequences")
    if got.returncode != 0 and _flag_unknown(got.stderr):
        got = propose._gh(repo, "api", path)
    return got


#: The step's own message when the scanners passed and only the attestation write failed
#: (`scan_ci._attest_error`, GRPH-3025). It is the box that failed, not the branch.
#: Matches the message body: the job log prints `##[error]<message>` and drops the `title=`.
#: `scans were clean;` is required. The step prints the rest of the line for a run whose scans
#: did NOT pass too, and exits before it names the finding.
_ATTEST_WRITE_FAILURE = re.compile(
    r"scans were clean; the attestation write to the box .*This is not a scan finding")
#: Reruns of an attestation-write failure per head before the item is held, not bounced.
ATTEST_RERUN_LIMIT = 3


#: The aggregate gate job's own line (`ci` in .github/workflows/ci.yml): it is red because a job
#: it needs is red. It ran no test, so beside a red job it says nothing new (GRPH-3209,
#: GRPH-3212). Whole line only: the log also echoes the step's script, which holds the same words
#: with `$r` in them.
_GATE_LINE = re.compile(r"^(?:\d{4}-\d\d-\d\dT[\d:.]+Z\s+)?a required job reported "
                        r"'(?:failure|cancelled)'\s*$", re.M)


def transport_flake_jobs(repo: Path, branch: str, logs: dict | None = None,
                         names: dict | None = None) -> list[str]:
    """Job ids of failed checks whose log shows a transport error and no test failure.

    GRPH-1501: a check that could not talk to the server did not run, which is not a fail.
    A log with any pytest `FAILED` or `ERROR <nodeid>` line is a real failure and is never listed.
    The gate job that is red because of a listed job is not listed: GitHub reruns it with the
    job it needs (GRPH-3212). `names`, when given, is filled with each listed id's `check_name`.
    """
    return _red_jobs_matching(repo, branch, _TRANSPORT_ERROR, logs=logs, names=names,
                              skip=_GATE_LINE)


def check_name(check: dict) -> str:
    """A check's name as it stays across run attempts: workflow and job name (GRPH-3028).

    A rerun opens a new run attempt, and that attempt lists every job, rerun or carried,
    under a new job id, so an id does not name the same job from one attempt to the next.
    """
    return f"{check.get('workflowName') or ''}/{check.get('name') or check.get('context') or ''}"


def _red_jobs_matching(repo: Path, branch: str, pattern: re.Pattern, *,
                       stderr_ok: bool = True, logs: dict | None = None,
                       names: dict | None = None,
                       skip: re.Pattern | None = None,
                       tolerate: Callable[[str], bool] | None = None) -> list[str]:
    """Job ids of the failed checks when EVERY one matches `pattern`, else [].

    `stderr_ok` lets a failed log read match on gh's own error. `logs` caches reads by job id.
    A job whose log matches `skip` and names no failed test is left out and decides nothing.
    A failed pytest line `tolerate` accepts does not count as a failed test, and a job whose
    failed lines are all accepted matches without `pattern` (GRPH-3528).
    """
    from . import propose
    logs = {} if logs is None else logs
    not_failed = propose._PASSING | propose._RUNNING
    try:
        done = propose._pr_view(repo, branch, "statusCheckRollup")
        if done.returncode != 0:
            return []
        rollup = json.loads(done.stdout or "{}").get("statusCheckRollup") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    jobs: list[str] = []
    for check in rollup:
        verdict = str(check.get("conclusion") or check.get("state") or "").upper()
        if verdict in not_failed:
            continue
        m = _JOB_ID.search(str(check.get("detailsUrl") or check.get("targetUrl") or ""))
        if not m:
            return []
        try:
            # Actions logs carry pytest colour. `gh api` refuses that body unless
            # this flag is set, and the CI-red note then names no tests (GRPH-1758).
            got = logs.get(m.group(1)) or read_job_log(repo, m.group(1))
            logs[m.group(1)] = got
        except (OSError, subprocess.SubprocessError):
            return []
        if got.returncode != 0:
            if not stderr_ok or not pattern.search(got.stderr or ""):
                return []
        else:
            log = _ANSI.sub("", got.stdout or "")
            explained = _explained_failures(log, tolerate)
            if explained is None:
                return []
            if skip is not None and skip.search(log):
                continue
            if not explained and not pattern.search(log):
                return []
        jobs.append(m.group(1))
        if names is not None:
            names[m.group(1)] = check_name(check)
    return jobs


def _explained_failures(log: str, tolerate: Callable[[str], bool] | None) -> int | None:
    """How many failed pytest lines `tolerate` accepts, or None when `log` names any other failure."""
    if tolerate is None:
        return None if _failed_tests_from_log(log) else 0
    lines = log.replace("\r", "").splitlines()
    failed = [m.group(1) for line in lines if (m := _FAILED_LINE.match(line))]
    if not all(tolerate(line) for line in failed):
        return None
    if _vitest_and_tsc_from_log([_LOG_STAMP.sub("", line) for line in lines], 1):
        return None
    return len(failed)


def _take_attestation_failure(planner: Graphban, repo: Path, branch: str, item: str, head: str,
                              logged: set, logs: dict, agent_id: str) -> bool:
    """True when the red is only a failed attestation write after clean scans (GRPH-3025).

    The job's own log says the scans were clean and the box did not take the write. That is not
    a branch defect, so it is never bounced and never counts an attempt. The item's record gets
    one note per head saying so. The job is rerun up to `ATTEST_RERUN_LIMIT` times per head;
    after that the item waits in review until a person or the box acts. A rerun GitHub
    refused reran nothing and is not one of them (GRPH-3027).
    """
    if not branch:
        return False
    jobs = _red_jobs_matching(repo, branch, _ATTEST_WRITE_FAILURE,
                              stderr_ok=False, logs=logs)
    if not jobs:
        return False
    note_key = ("ci_attest_note", item, head)
    if note_key not in logged and _note_attestation_failure(planner, item, head, jobs, agent_id):
        logged.add(note_key)
    n = 0
    while ("ci_attest_rerun", item, f"{head}#{n + 1}") in logged:
        n += 1
    refused = _refused_reruns(logged, item, head)
    if n >= ATTEST_RERUN_LIMIT or refused >= RERUN_REFUSED_LIMIT:
        key = ("ci_attest_held", item, head)
        if key not in logged:
            logged.add(key)
            why = (f"after {ATTEST_RERUN_LIMIT} reruns" if n >= ATTEST_RERUN_LIMIT else
                   f"and GitHub refused its rerun {refused} times with every job finished")
            observe.emit("review_ci_attestation_held", item=item, commit=head,
                         detail=f"{item}: attestation write to the box still failing at "
                                f"{head[:12]} {why}; scans were clean. Held in review, not "
                                "bounced.")
        return True
    taken, refusal = _rerun_jobs(repo, jobs)
    if not taken:
        # GRPH-3027: nothing was rerun, so nothing is counted. A later pass asks again.
        _rerun_refused(repo, branch, item, head, logged, jobs, refusal,
                       "review_ci_attestation_rerun_refused")
        return True
    logged.add(("ci_attest_rerun", item, f"{head}#{n + 1}"))
    observe.emit("review_ci_attestation_rerun", item=item, commit=head,
                 detail=f"{item}: attestation-write failure, not a scan finding, at "
                        f"{head[:12]}; rerun {','.join(taken)} ({n + 1}/{ATTEST_RERUN_LIMIT})")
    return True


#: Refused reruns of one head, counted only with every Actions job finished, before the drain
#: stops asking GitHub. A refusal while a job is still running is not counted at all.
RERUN_REFUSED_LIMIT = 3


def _rerun_jobs(repo: Path, jobs: list[str]) -> tuple[list[str], str]:
    """`gh run rerun --job` for each job: the ids GitHub took, and its first refusal.

    GRPH-3027: gh exits non-zero when GitHub refuses, and a refused rerun reran nothing.
    `ci_rollup` reads red on the first failed job, so the ask can come while the job's run
    is still in progress.
    """
    from . import propose
    taken: list[str] = []
    refusal = ""
    for job in jobs:
        try:
            done = propose._gh(repo, "run", "rerun", "--job", job)
        except (OSError, subprocess.SubprocessError) as exc:
            refusal = refusal or f"{type(exc).__name__}: {exc}"
            break
        if done.returncode == 0:
            taken.append(job)
            continue
        said = [ln.strip() for ln in propose._gh_text(done).splitlines() if ln.strip()]
        refusal = refusal or (said[0] if said else f"gh exited {done.returncode}")
    return taken, refusal


def _refused_reruns(logged: set, item: str, head: str) -> int:
    n = 0
    while ("ci_rerun_refused", item, f"{head}#{n + 1}") in logged:
        n += 1
    return n


def _actions_jobs(repo: Path, branch: str) -> list[dict]:
    """Actions jobs on the branch's PR, or an empty list when the rollup is unreadable."""
    from . import propose
    try:
        done = propose._pr_view(repo, branch, "statusCheckRollup")
        if done.returncode != 0:
            return []
        rollup = json.loads(done.stdout or "{}").get("statusCheckRollup") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    if not isinstance(rollup, list):
        return []
    return [check for check in rollup if isinstance(check, dict) and propose.is_actions_job(check)]


def _actions_running(jobs: list[dict]) -> bool:
    from . import propose
    return any(propose._check_verdict(check) in propose._RUNNING for check in jobs)


def _rerun_refused(repo: Path, branch: str, item: str, head: str, logged: set,
                   jobs: list[str], refusal: str, event: str) -> bool:
    """Record a rerun GitHub refused (GRPH-3027). True while a later pass should ask again.

    A refusal while an Actions job of the head is still running is not counted: the run
    finishes by itself and the next ask is a new question. With every job finished, the
    head gets `RERUN_REFUSED_LIMIT` refusals before the drain stops asking. A refusal never
    counts as a rerun.
    """
    running = _actions_running(_actions_jobs(repo, branch))
    n = _refused_reruns(logged, item, head)
    if not running:
        n += 1
        logged.add(("ci_rerun_refused", item, f"{head}#{n}"))
    again = running or n < RERUN_REFUSED_LIMIT
    key = ("ci_rerun_refused_said", item, head, running, again)
    if key not in logged:
        logged.add(key)
        if running:
            then = "a job of the run is still in progress, asked again on a later pass"
        elif again:
            then = f"asked again on a later pass ({n}/{RERUN_REFUSED_LIMIT} refusals)"
        else:
            then = f"refused {n} times with every job finished, not asked again"
        observe.emit(event, item=item, commit=head,
                     detail=f"{item}: GitHub refused the rerun of {','.join(jobs)} at "
                            f"{head[:12]}: {refusal}. Not counted as a rerun; {then}")
    return again


def _note_attestation_failure(planner: Graphban, item: str, head: str, jobs: list[str],
                              agent_id: str) -> bool:
    """Name the run on the item's record. False when the write was refused: retried next read."""
    args: dict = {"id": item, "evidence": [{"kind": "note", "detail": (
        f"gbfleet: CI red at {head[:12]} is an attestation-write failure, not a scan finding: "
        f"the scans were clean and the box did not take the write (job {', '.join(jobs)}). "
        f"Rerun up to {ATTEST_RERUN_LIMIT} times, then held in review. Not returned to the "
        "author; no attempt counted.")}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_ci_attestation_unrecorded", item=item, detail=str(exc))
        return False
    return True


def _rerun_transport_flake(repo: Path, branch: str, item: str, head: str, logged: set,
                           logs: dict | None = None) -> bool:
    """Rerun a red head's jobs ONCE when every failure was a transport error (GRPH-1501).

    The once is a rerun GitHub took. One it refused is asked again on a later pass (GRPH-3027).
    """
    key = ("ci_flake_rerun", item, head)
    if not branch:
        return False
    names: dict = {}
    jobs = transport_flake_jobs(repo, branch, logs, names)
    if not jobs:
        return False
    if key in logged:
        # GRPH-3028: a job whose rerun GitHub took and which is red again is a real red.
        # A job GitHub refused beside a taken one is still owed its rerun. Both are known by
        # check name: the run attempt the taken rerun opened lists every job under a new id.
        # The rerun is asked by the id the rollup shows now.
        if any(("ci_flake_taken", item, head, names[j]) in logged for j in jobs):
            return False
        jobs = [j for j in jobs if ("ci_flake_pending", item, head, names[j]) in logged]
        if not jobs:
            return False
    taken, refusal = _rerun_jobs(repo, jobs)
    if not taken:
        # GRPH-3027: a refused rerun does not use up the head's one rerun. The item waits
        # and a later pass asks again; refused past the limit, the red is handled as a red.
        if _rerun_refused(repo, branch, item, head, logged, jobs, refusal,
                          "review_ci_flake_rerun_refused"):
            return True
        logged.add(key)
        return False
    logged.add(key)
    for job in taken:
        logged.add(("ci_flake_taken", item, head, names[job]))
        logged.discard(("ci_flake_pending", item, head, names[job]))
    observe.emit("review_ci_flake_rerun", item=item, commit=head,
                 detail=f"{item}: CI died on a transport error at {head[:12]}; rerun {','.join(taken)}")
    left = [j for j in jobs if j not in taken]
    if left:
        # GRPH-3028: GitHub took some and refused the rest, usually because the run is now in
        # progress. Not spent: waited on, and rerun once the run has finished.
        for job in left:
            logged.add(("ci_flake_pending", item, head, names[job]))
        observe.emit("review_ci_flake_rerun_refused", item=item, commit=head,
                     detail=f"{item}: GitHub refused the rerun of {','.join(left)} at "
                            f"{head[:12]}: {refusal}. Taken: {','.join(taken)}; rerun {','.join(left)} "
                            "once the run has finished")
    return True


#: `_rerun_killed_jobs`: the head waits. Any other non-empty answer is the bounce's sentence.
RERUN_WAITS = "waits"

#: How long a recorded killed-job rerun may leave the OLD attempt's job ids listed, with no
#: Actions job running, before the drain acts (GRPH-3340). The note is written before GitHub is
#: asked, so a drain that died between the two would otherwise wait for ever. Override with
#: `GBFLEET_KILLED_RERUN_APPEAR_AFTER` (seconds); a non-positive, non-finite (`inf`, `nan`,
#: `1e999`) or unreadable value keeps the default. `inf > 0` is true, and `int(inf // 60)`
#: raises ValueError on the wait notice (`inf // 60` is NaN), which crashes the restarted
#: drain instead of recovering. A confirmed rerun gets one more window for the rollup to
#: catch up. Both deadlines are measured from the saved ask, even after a restart.
KILLED_RERUN_APPEAR_AFTER = 15 * 60
KILLED_RERUN_APPEAR_AFTER_ENV = "GBFLEET_KILLED_RERUN_APPEAR_AFTER"


def killed_rerun_appear_after() -> float:
    """Seconds the old attempt may stay listed after a recorded rerun before the drain acts."""
    raw = os.environ.get(KILLED_RERUN_APPEAR_AFTER_ENV, "").strip()
    try:
        value = float(raw) if raw else 0.0
    except (ValueError, OverflowError):
        value = 0.0
    # `inf > 0` is true. Reject it here so the wait notice's `int(window // 60)` stays finite.
    if not math.isfinite(value) or value <= 0:
        return float(KILLED_RERUN_APPEAR_AFTER)
    return value
_STEP_STOPPED_LINE = re.compile(r"##\[error\]The action '.*' has timed out after \d+ minutes?")
_STEP_EXIT_LINE = re.compile(r"##\[error\]Process completed with exit code [1-9]")
#: The rerun record on the item. The server keeps evidence, so a restarted drain reads it back.
#: The optional ` jobs {name: id}` suffix (GRPH-3333) names the job executions the rerun asked
#: for, so a later pass can tell the old attempt still listed from the rerun's own attempt.
#: The optional ` since <epoch>` suffix (GRPH-3340) is when the ask was recorded, so the wait
#: for the rerun's own attempt has a limit that survives a restart. Notes written before either
#: suffix still match.
_KILLED_RERUN_NOTE = re.compile(
    r"^gbfleet: killed CI job rerun (\d+) (asked|refused) at ([0-9a-f]+): (\[.*\])"
    r"(?: jobs (\{.*\}))?(?: since ([0-9]+(?:\.[0-9]+)?))?$", re.M)


def _was_killed(log: str, verdict: str) -> bool:
    """True when a red job's log, already read, shows it was stopped and names no failed test.

    A job GitHub calls failed can hold a step that failed by itself and a later step that was
    stopped. The first one is the failure, so that job was not killed.
    """
    log = _ANSI.sub("", log or "")
    if not log.strip() or _failed_tests_from_log(log):
        return False
    if verdict in ("CANCELLED", "TIMED_OUT"):
        return True
    ends = [m.start() for m in (_TIMEOUT_LINE.search(log), _CANCELED_LINE.search(log),
                                _STEP_STOPPED_LINE.search(log)) if m]
    failed = _STEP_EXIT_LINE.search(log)
    return bool(ends) and not (failed and failed.start() < min(ends))


def killed_red_jobs(repo: Path, branch: str, logs: dict | None = None, *,
                    checks: list[dict] | None = None) -> dict[str, str]:
    """`{job id: check_name}` of the killed jobs when nothing else is red, else {} (GRPH-3209).

    The gate job is red with them and is left out: GitHub reruns it after the job it needs. A
    log that could not be read is not a killed job, whatever GitHub's conclusion says. A
    third-party status is not a job and is not looked at.
    """
    from . import propose
    logs = {} if logs is None else logs
    killed: dict[str, str] = {}
    if checks is None:
        checks = _actions_jobs(repo, branch)
    for check in checks:
        verdict = propose._check_verdict(check)
        if verdict in propose._PASSING | propose._RUNNING:
            continue
        m = _JOB_ID.search(str(check.get("detailsUrl") or check.get("targetUrl") or ""))
        if not m:
            return {}
        try:
            got = logs.get(m.group(1)) or read_job_log(repo, m.group(1))
        except (OSError, subprocess.SubprocessError):
            return {}
        logs[m.group(1)] = got
        if got.returncode != 0:
            return {}
        if _was_killed(got.stdout or "", verdict):
            killed[m.group(1)] = check_name(check)
        elif (_failed_tests_from_log(got.stdout or "")
              or not _GATE_LINE.search(_ANSI.sub("", got.stdout or ""))):
            return {}
    return killed


def _killed_rerun_record(
        planner: Graphban, item: str, head: str, logged: set
) -> tuple[int, set[str], set[str], dict[str, str], float | None] | None:
    """(asks so far, checks rerun, checks GitHub refused, {check: job id rerun}, asked at) at `head`.

    None if unreadable. The job ids are the executions the rerun asked for and GitHub took;
    a note without them (written before GRPH-3333) leaves its checks out of the map. `asked at`
    is the latest asked note's `since` epoch (GRPH-3340), or None for a note written before it.
    """
    try:
        details = planner.call("get_item_details", id=item)
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return None
    if not isinstance(details, dict):
        return None
    asks = 0
    taken: set[str] = set()
    refused: set[str] = set()
    rerun_ids: dict[str, str] = {}
    asked_at: float | None = None
    for ev in details.get("evidence") or []:
        m = _KILLED_RERUN_NOTE.search(str(ev.get("detail") or "")) if isinstance(ev, dict) else None
        if not m or m.group(3) != head:
            continue
        try:
            names = {str(n) for n in json.loads(m.group(4))}
            ids = ({str(k): str(v) for k, v in json.loads(m.group(5)).items()}
                   if m.group(5) else {})
        except (ValueError, AttributeError):
            continue
        if m.group(2) == "asked":
            asks = max(asks, int(m.group(1)))
            asked_at = float(m.group(6)) if m.group(6) else None
            # A refusal whose note the server did not take is remembered by this process.
            lost = {n for n in names
                    if ("ci_killed_refused", item, head, int(m.group(1)), n) in logged}
            taken |= names - lost
            refused = (refused - names) | lost
            for n in names - lost:
                if n in ids:
                    rerun_ids[n] = ids[n]
            for n in lost:
                rerun_ids.pop(n, None)
        else:
            taken -= names
            refused |= names
            for n in names:
                rerun_ids.pop(n, None)
    return asks, taken, refused, rerun_ids, asked_at


def _listed_old_attempt(checks: list[dict], rerun_ids: dict[str, str]) -> dict[str, str]:
    """`{job id: check name}` of the recorded rerun's jobs the check list still shows (GRPH-3333).

    These are the old attempt's executions: a rerun GitHub took lists every job under a new id,
    so an id still matching the record is the attempt the rerun was asked to replace.
    """
    from . import propose
    listed: dict[str, str] = {}
    for check in checks:
        if propose._check_verdict(check) in propose._PASSING:
            continue
        m = _JOB_ID.search(str(check.get("detailsUrl") or check.get("targetUrl") or ""))
        name = check_name(check)
        if m and m.group(1) == rerun_ids.get(name):
            listed[m.group(1)] = name
    return listed


def _recorded_rerun_still_open(checks: list[dict], rerun_ids: dict[str, str]) -> bool:
    """A running job or a red job from the old attempt prevents a second red (GRPH-3333)."""
    return _actions_running(checks) or bool(_listed_old_attempt(checks, rerun_ids))


def _attempt_has_job(repo: Path, run_id: int, number: int, name: str, old_id: str) -> bool | None:
    """Check all pages before treating an absent job as a refusal."""
    from . import propose
    path = f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/attempts/{number}/jobs"
    page = 1
    seen: set[str] = set()
    while True:
        got = propose._gh(repo, "api", f"{path}?per_page=100&page={page}")
        if got.returncode != 0:
            return None
        data = json.loads(got.stdout or "{}")
        jobs = data.get("jobs")
        if not isinstance(jobs, list) or not jobs:
            return None
        for job in jobs:
            jid = str(job.get("id") or "")
            if not job.get("name") or not jid or jid in seen:
                return None
            if job["name"] == name and jid != old_id:
                return True
            seen.add(jid)
        if len(seen) == data.get("total_count"):
            return False
        if len(jobs) < 100:
            return None
        page += 1


def _rerun_attempt_newer(repo: Path, job_id: str) -> bool | None:
    """Whether a newer attempt contains this job under a new id (GRPH-3340).

    A sibling alone can advance the run. Look back through intervening attempts too, since
    another rerun may have followed this job's. An incomplete listing cannot rule one out.
    """
    from . import propose
    try:
        got = propose._gh(repo, "api", f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}")
        if got.returncode != 0:
            return None
        job = json.loads(got.stdout or "{}")
        run_id, attempt = job.get("run_id"), job.get("run_attempt")
        if not run_id or attempt is None:
            return None
        got = propose._gh(repo, "api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}")
        if got.returncode != 0:
            return None
        latest = json.loads(got.stdout or "{}").get("run_attempt")
        if latest is None:
            return None
        name = job.get("name")
        if int(latest) < int(attempt):
            return None
        for number in range(int(latest), int(attempt), -1):
            if not name:
                return None
            found = _attempt_has_job(repo, run_id, number, name, job_id)
            if found is not False:
                return found
        return False
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return None


def _note_killed_rerun(planner: Graphban, item: str, head: str, n: int, what: str,
                       names: list[str], prose: str, agent_id: str,
                       ids: dict[str, str] | None = None) -> None:
    line = f"gbfleet: killed CI job rerun {n} {what} at {head}: {json.dumps(sorted(names))}"
    if ids:
        line += f" jobs {json.dumps(ids, sort_keys=True)}"
    if what == "asked":
        # GRPH-3340: stamp the ask so the wait for its attempt has a limit across a restart.
        line += f" since {time.time():.3f}"
    args: dict = {"id": item, "evidence": [{"kind": "note", "detail": f"{line}\n{prose}"}]}
    if agent_id:
        args["agent_id"] = agent_id
    planner.call("update_item", **args)


def _ask_killed_reruns(planner: Graphban, repo: Path, item: str, head: str, n: int,
                       jobs: dict[str, str], logged: set, agent_id: str
                       ) -> tuple[list[str], list[str], str]:
    """Record refusals for both the first ask and recovery, even when a sibling was taken.

    A newer run attempt can belong to that sibling. Leaving a refused job in the asked
    record would make a restarted drain wait for a rerun GitHub never took.
    """
    took, refusal = _rerun_jobs(repo, list(jobs))
    left = [j for j in jobs if j not in took]
    if left:
        for job in left:
            logged.add(("ci_killed_refused", item, head, n, jobs[job]))
        try:
            _note_killed_rerun(planner, item, head, n, "refused", [jobs[j] for j in left],
                               f"GitHub did not take this rerun: {refusal}. Not counted as one.",
                               agent_id, ids={jobs[j]: j for j in left})
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            observe.emit("review_ci_killed_unrecorded", item=item, detail=str(exc))
    return took, left, refusal


def _rerun_killed_jobs(planner: Graphban, repo: Path, branch: str, item: str, head: str,
                       logged: set, logs: dict, agent_id: str) -> str:
    """Rerun a red head's jobs ONCE when each was killed and none names a failed test (GRPH-3209).

    `RERUN_WAITS` while the head should wait. A sentence for the bounce when this head already
    had its rerun. "" when the red is not a killed job, or could not be rerun: handled as a red.

    The rerun is recorded on the item BEFORE GitHub is asked, so a drain that restarts between
    the two does not ask again right away. A job GitHub refused was not rerun and is asked again
    later. While the check list still shows the job ids the rerun asked for, the head waits: that
    is the old attempt, not a second red (GRPH-3333). A missing log does not hide those ids, and
    a job still running is not a finished second red either — including the rerun, while the
    gate from the attempt it replaced is still red. That wait has a limit: past
    `killed_rerun_appear_after` with the old ids still listed and nothing running, the drain asks
    GitHub again or bounces, never waits for ever (GRPH-3340, `_killed_rerun_wait`).
    """
    if not branch:
        return ""
    checks = _actions_jobs(repo, branch)
    jobs = killed_red_jobs(repo, branch, logs, checks=checks)
    record = _killed_rerun_record(planner, item, head, logged)
    if record is None:
        if not jobs:
            return ""
        _say_once(logged, "review_ci_killed_waits", item, head,
                  f"{item}: CI was stopped at {head[:12]} and the item's record could not be "
                  "read, so whether it was already rerun is unknown; asked again on a later pass")
        return RERUN_WAITS
    asks, taken, refused, rerun_ids, asked_at = record
    names = set(jobs.values())
    if not taken and jobs:
        # The transport rerun of this same head was its one rerun.
        taken = {k[3] for k in logged if k[:3] == ("ci_flake_taken", item, head)}
    spent = (f"The failed CI job was already rerun once at this head ({', '.join(sorted(taken))}), "
             "and the head is red again.") if taken else ""
    if not jobs or (taken and not names <= refused):
        # Check the whole rollup even when a log 404s or one job has already finished red.
        if spent and _recorded_rerun_still_open(checks, rerun_ids):
            return _killed_rerun_wait(planner, repo, item, head, logged, checks, rerun_ids,
                                      asks, asked_at, agent_id)
        return spent
    if _refused_reruns(logged, item, head) >= RERUN_REFUSED_LIMIT:
        return spent
    if _actions_running(checks):
        # GitHub refuses a rerun in a run still in progress, and a job still running can yet
        # name a failed test.
        _say_once(logged, "review_ci_killed_waits", item, head,
                  f"{item}: CI job {', '.join(sorted(names))} was stopped at {head[:12]}; other "
                  "jobs are still running, so it is rerun when they finish")
        return RERUN_WAITS
    n = asks + 1
    try:
        _note_killed_rerun(planner, item, head, n, "asked", list(names),
                           "The job was stopped before it finished and its log names no failed "
                           "test. Rerun once; red again, the item goes back to its author.",
                           agent_id, ids={name: jid for jid, name in jobs.items()})
    except ServerUnreachable:
        return RERUN_WAITS
    except (ToolFailed, NotPermitted) as exc:
        observe.emit("review_ci_killed_unrecorded", item=item, detail=str(exc))
        return spent
    took, left, refusal = _ask_killed_reruns(planner, repo, item, head, n, jobs, logged, agent_id)
    if not took:
        again = _rerun_refused(repo, branch, item, head, logged, left, refusal,
                               "review_ci_killed_rerun_refused")
        return RERUN_WAITS if again else spent
    observe.emit("review_ci_killed_rerun", item=item, commit=head,
                 detail=f"{item}: CI was stopped at {head[:12]} with no failed test named; rerun "
                        f"{', '.join(jobs[j] for j in took)}"
                        + (f"; {', '.join(jobs[j] for j in left)} refused ({refusal}), asked "
                           "again once the run has finished" if left else ""))
    return RERUN_WAITS


def _killed_rerun_wait(planner: Graphban, repo: Path, item: str, head: str, logged: set,
                       checks: list[dict], rerun_ids: dict[str, str], asks: int,
                       asked_at: float | None, agent_id: str) -> str:
    """Wait for the recorded rerun's own attempt, with a limit (GRPH-3333, GRPH-3340).

    A running job is waited for: it finishes by itself, and a rerun slow to finish is not a
    second red. The old attempt's ids still listed with nothing running is the wedge GRPH-3340
    names — the note is written before GitHub is asked, so a drain that died between the two
    left them listed for ever. Past `killed_rerun_appear_after`, the drain reads whether GitHub
    took the ask for each job. Give a confirmed rerun one more window to appear, then bounce
    if the rollup is still stale. No rerun found, ask again. GitHub unreadable, bounce.
    `RERUN_WAITS` while the head waits, else the bounce's sentence.
    """
    if _actions_running(checks):
        _say_once(logged, "review_ci_killed_waits", item, head,
                  f"{item}: the rerun asked at {head[:12]} has not finished; an Actions job is "
                  "still running, so the head waits")
        return RERUN_WAITS
    listed = _listed_old_attempt(checks, rerun_ids)
    window = killed_rerun_appear_after()
    if asked_at is None:
        # A note written before the wait was timed (GRPH-3333). Start its clock now so the
        # window runs from here; a failed write just restarts the clock on the next read.
        try:
            _note_killed_rerun(planner, item, head, asks, "asked", list(rerun_ids),
                               "The rerun was recorded before this wait was timed; the window "
                               "starts now.", agent_id, ids=rerun_ids)
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            observe.emit("review_ci_killed_unrecorded", item=item, detail=str(exc))
        asked_at = time.time()
    waited = max(0.0, time.time() - asked_at)
    mins, limit = int(waited // 60), int(window // 60)
    if waited < window:
        _say_once(logged, "review_ci_killed_waits", item, head,
                  f"{item}: the rerun asked at {head[:12]} has not finished; the check list still "
                  f"shows the old job id. Waited {mins} min of {limit}; then GitHub is asked "
                  "again or the item bounces")
        return RERUN_WAITS
    newer = {name: _rerun_attempt_newer(repo, job) for job, name in listed.items()}
    confirmed = [name for name, found in newer.items() if found]
    if confirmed:
        # Never re-ask a confirmed job while its old id is still in the rollup.
        names = ", ".join(confirmed)
        deadline = window * 2
        if waited >= deadline:
            return (f"GitHub reran {names} at {head[:12]}, but the check list still shows the "
                    f"old job after {mins} min. The rollup never showed the new job id. "
                    "Check the workflow run or push a new head.")
        _say_once(logged, "review_ci_killed_waits", item, head,
                  f"{item}: GitHub lists a newer job for {names} at {head[:12]}, but the check "
                  f"list still shows the old job id. Waited {mins} min of {int(deadline // 60)}; "
                  "the item bounces if the new id is still missing")
        return RERUN_WAITS
    if any(v is None for v in newer.values()):
        return (f"The rerun recorded at {head[:12]} waited {mins} min and its own attempt never "
                "appeared, and GitHub could not be read to say whether the rerun was taken. "
                "Rerun the failed job or push a new head.")
    # No newer attempt: the recorded ask never reached GitHub (the drain died between the note
    # and the request, or the refusal note was lost). Ask again — this is the head's one rerun.
    took, left, refusal = _ask_killed_reruns(
        planner, repo, item, head, asks, listed, logged, agent_id)
    if took:
        try:
            _note_killed_rerun(planner, item, head, asks, "asked", [listed[j] for j in took],
                               "The first ask was recorded but GitHub never took it (the drain "
                               "died between the two). Asked again; this is the head's one rerun.",
                               agent_id, ids={listed[j]: j for j in took})
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            observe.emit("review_ci_killed_unrecorded", item=item, detail=str(exc))
        observe.emit("review_ci_killed_rerun_reasked", item=item, commit=head,
                     detail=f"{item}: the rerun recorded at {head[:12]} never reached GitHub; "
                            f"waited {mins} min, asked again for "
                            f"{', '.join(listed[j] for j in took)}"
                            + (f"; {', '.join(listed[j] for j in left)} refused ({refusal}), "
                               "asked again once the run has finished" if left else ""))
        return RERUN_WAITS
    return (f"The rerun recorded at {head[:12]} waited {mins} min and its own attempt never "
            f"appeared; GitHub was asked again and refused: {refusal}. Rerun the failed job or "
            "push a new head.")


def _say_once(logged: set, event: str, item: str, head: str, detail: str) -> None:
    key = (event, item, head, detail)
    if key not in logged:
        logged.add(key)
        observe.emit(event, item=item, commit=head, detail=detail)


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_JOB_ID = re.compile(r"/job/(\d+)")
#: A pytest short-summary outcome line. `ERROR <nodeid>` is how pytest reports a failure in a
#: fixture's setup or teardown — a pytest-timeout hit there, a DB error in a fixture — and it
#: names the test as plainly as `FAILED` does (GRPH-2389). The ERROR form must name a test file
#: (`path.py` or `path.py::id`), so a captured `ERROR    app.mod:file.py:12 ...` log record or a
#: bare `ERROR:` message is not taken for one.
_FAILED_LINE = re.compile(
    r"^\s*(?:\d{4}-\d\d-\d\dT[\d:.]+Z\s+)?"
    r"(FAILED\s+\S.*|ERROR\s+\S*\.py(?:::\S+)?(?:\s.*)?)$")
#: The tally: `N failed` or `N error(s)` anywhere in pytest's counts, so `41 passed, 1 error
#: in 4.23s` is kept as well as `2 failed, 40 passed` (GRPH-2389).
_TALLY_COUNTS = r"(?:\d+ [a-z]+, )*\d+ (?:failed|errors?)\b"
_TALLY_LINE = re.compile(rf"=+\s*({_TALLY_COUNTS}.*?)\s*=+\s*$|^(\d+ failed, .*)$"
                         rf"|^({_TALLY_COUNTS}.* in [\d.]+s\b.*)$")


#: What an Actions log says when the runner killed the job rather than a step failing: the
#: `timeout-minutes` message, and the `##[error]The operation was canceled.` the running step
#: ends on (GRPH-1968: the SQLite job's log ended at pytest 99% with exactly that).
_TIMEOUT_LINE = re.compile(r"has exceeded the maximum execution time of (\d+) minutes?")
_CANCELED_LINE = re.compile(r"##\[error\]The operation was cancell?ed\.")


def job_killed(log: str, verdict: str = "") -> str:
    """Why a red job has no FAILED line because it never got to fail one, or "" (GRPH-1968).

    A job cancelled by its own `timeout-minutes` ends mid-pytest: no FAILED line and no
    tally, which used to read as "log read, no pytest FAILED lines found" — a sentence that
    sends the reader hunting for a test failure that does not exist. The bound is named when
    the log carries it; a cancel with no stated bound says it may be either.
    """
    m = _TIMEOUT_LINE.search(log or "")
    if m:
        return (f"timed out — the job hit its {m.group(1)}-minute timeout-minutes and was "
                "cancelled before pytest finished; the job ran out of time")
    if verdict.upper() == "TIMED_OUT":
        return ("timed out — the job hit its timeout-minutes and was cancelled before pytest "
                "finished; the job ran out of time")
    if _CANCELED_LINE.search(log or "") or verdict.upper() == "CANCELLED":
        return ("cancelled before pytest finished (`The operation was canceled.`) — a "
                "timeout-minutes kill or a manual/superseding cancel, not a step that failed")
    return ""


#: An Actions log line's leading timestamp, stripped before a vitest or tsc line is matched.
_LOG_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s?")
#: A vitest failure: ` FAIL  <file> > <suite> > <test>`, or ` FAIL  <file>` alone when the
#: whole file failed to load (GRPH-2471). The file must look like a JS/TS source, so a prose
#: line that happens to start with FAIL is not taken for one.
_VITEST_FAIL = re.compile(r"^\s*FAIL\s+(\S+\.[cm]?[jt]sx?)(?:\s+>\s+(.+?))?\s*(?:\[.*\])?\s*$")
#: The first error line vitest prints under a FAIL heading: `AssertionError: expected ...`,
#: `TypeError: ...`, `Error: ...`.
_VITEST_ERROR = re.compile(r"^\s*((?:[A-Z]\w*)?Error\b:?.*)$")
#: vitest's tally: `Tests  1 failed | 120 passed (121)`.
_VITEST_TALLY = re.compile(r"^\s*Tests\s+(\d+ failed\b.*?)\s*$")
#: A TypeScript compiler error, in tsc's plain `file(line,col): error TSnnnn: msg` form or its
#: `--pretty` `file:line:col - error TSnnnn: msg` form (GRPH-2471).
_TSC_ERROR = re.compile(
    r"^\s*(\S+?)(?:\((\d+),\d+\)|:(\d+):\d+\s+-)\s*:?\s*error\s+(TS\d+):\s*(.*?)\s*$")
#: The formats the reader looks for, named in the note when it finds none of them.
_FORMATS_LOOKED_FOR = ("pytest FAILED/ERROR, vitest FAIL, tsc `error TS`")


def _vitest_and_tsc_from_log(lines: list[str], max_lines: int = 10) -> list[str]:
    """vitest `FAIL` tests (each with its first error line) and tsc errors (GRPH-2471).

    A frontend job's log carries neither pytest form, so before this the note said "no pytest
    FAILED or ERROR lines found" for a vitest failure that named its test plainly.
    """
    vitest: list[str] = []
    tsc: list[str] = []
    tally = ""
    for i, line in enumerate(lines):
        m = _VITEST_FAIL.match(line)
        if m:
            entry = f"FAIL {m.group(1)}" + (f" > {m.group(2)}" if m.group(2) else "")
            for nxt in lines[i + 1:i + 12]:
                if _VITEST_FAIL.match(nxt):
                    break
                e = _VITEST_ERROR.match(nxt)
                if e:
                    entry += f" - {e.group(1).strip()}"
                    break
            if entry not in vitest:
                vitest.append(entry)
            continue
        t = _TSC_ERROR.match(line)
        if t:
            entry = f"{t.group(1)}:{t.group(2) or t.group(3)} error {t.group(4)}: {t.group(5)}"
            if entry not in tsc:
                tsc.append(entry)
            continue
        v = _VITEST_TALLY.match(line)
        if v:
            tally = f"vitest: {v.group(1)}"
    out = vitest[:max_lines]
    if tally:
        out.append(tally)
    return out + tsc[:max_lines]


def _failed_tests_from_log(log: str, max_lines: int = 10, max_bytes: int = 2048) -> str:
    """The failures a job log names: pytest `FAILED`/`ERROR <nodeid> - <message>` lines plus its
    last tally line, then vitest `FAIL` tests and tsc `error TS` lines (GRPH-2471)."""
    log = _ANSI.sub("", log).replace("\r", "")
    failed: list[str] = []
    tally = ""
    for line in log.splitlines():
        m = _FAILED_LINE.match(line)
        if m and m.group(1).strip() not in failed:
            failed.append(m.group(1).strip())
        t = _TALLY_LINE.search(re.sub(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s+", "", line.strip()))
        if t:
            tally = (t.group(1) or t.group(2) or t.group(3) or "").strip()
    out = failed[:max_lines]
    if tally:
        out.append(tally)
    out += _vitest_and_tsc_from_log([_LOG_STAMP.sub("", ln) for ln in log.splitlines()],
                                    max_lines)
    return "\n".join(out).encode("utf-8")[:max_bytes].decode("utf-8", "ignore")


#: Where an Actions job log opens a step: `##[group]Run <command or action>`.
_STEP_START = re.compile(r"^##\[group\]Run\s+(.*\S)\s*$")
#: Where the runner's own post-job phase begins; nothing after it is the failed step's output.
_JOB_EPILOGUE = re.compile(r"^(?:Post job cleanup\.|Cleaning up orphan processes)\s*$")
#: Lines of the failed step's output the note carries, and the width of each.
_STEP_TAIL_LINES = 30
_STEP_LINE_WIDTH = 240
#: Later steps that reported an `##[error]` of their own, and the output lines kept from each.
_LATER_STEPS = 3
_LATER_STEP_LINES = 12


def _step_errors_and_output(body: list[str], named: bool) -> tuple[list[str], list[str]]:
    """One step's `##[error]` messages and its output lines. A `named` step opens on its
    `##[group]Run` line; that header, up to its `##[endgroup]`, is the command and not output."""
    errors: list[str] = []
    output: list[str] = []
    in_header = named
    for ln in body[1:] if named else body:
        text = ln.strip()
        if in_header:
            if text.startswith("##[endgroup]"):
                in_header = False
            continue
        if text.startswith("##[error]"):
            msg = text[len("##[error]"):].strip()[:_STEP_LINE_WIDTH]
            if msg and msg not in errors:
                errors.append(msg)
            continue
        if text.startswith(("##[group]", "##[endgroup]")) or not text:
            continue
        output.append(ln.rstrip()[:_STEP_LINE_WIDTH])
    return errors, output


def _failed_step_from_log(log: str, tail: int = _STEP_TAIL_LINES,
                          max_bytes: int = 3072) -> str:
    """What a red job's log says when it names no failing test (GRPH-2483).

    A step can end non-zero with no pytest/vitest/tsc line — an install step, a collection
    crash, an `INTERNALERROR`, a killed interpreter. A fleet child has no `gh`, so this note
    is the only copy of the log it will see: the failed step's `Run` line, its `##[error]`
    lines, and the last `tail` lines of its output. The failed step is the one holding the
    first `##[error]`; with none, the last step that ran. "" when the log is empty.

    A step that ran AFTER the failed one and reported an `##[error]` of its own is carried
    too, with its last lines: that is where a workflow's `if: failure()` step says what the
    failed step could not (the Windows fleet leg names the exit code and the tests still
    running when pytest was ended from outside, GRPH-2484). A later step with no `##[error]`
    is an upload or a cleanup and is left out.
    """
    lines = [_LOG_STAMP.sub("", ln) for ln in _ANSI.sub("", log or "").replace("\r", "")
             .splitlines()]
    epilogue = next((i for i, ln in enumerate(lines) if _JOB_EPILOGUE.match(ln.strip())),
                    len(lines))
    starts = [(i, m.group(1)) for i, ln in enumerate(lines[:epilogue])
              if (m := _STEP_START.match(ln.strip()))]
    first_error = next((i for i, ln in enumerate(lines[:epilogue])
                        if ln.lstrip().startswith("##[error]")), None)
    if first_error is None:
        first_error = next((i for i, ln in enumerate(lines)
                            if ln.lstrip().startswith("##[error]")), None)
    anchor = first_error if first_error is not None else epilogue - 1
    begin, step = 0, ""
    for i, name in starts:
        if i <= anchor:
            begin, step = i, name
    end = next((i for i, _ in starts if i > begin), epilogue)
    if first_error is not None and first_error >= end:
        end = first_error + 1
    errors, output = _step_errors_and_output(lines[begin:end], bool(step))
    later: list[str] = []
    carried = 0
    after = [(i, name) for i, name in starts if i >= end]
    for n, (i, name) in enumerate(after):
        stop = after[n + 1][0] if n + 1 < len(after) else epilogue
        said, printed = _step_errors_and_output(lines[i:stop], True)
        if not said or carried >= _LATER_STEPS:
            continue
        carried += 1
        later.append(f"a later step also reported an error: Run {name[:_STEP_LINE_WIDTH]}")
        later += [f"##[error]{e}" for e in said[:5]]
        later += [f"  {ln}" for ln in printed[-_LATER_STEP_LINES:]]
    if not (step or errors or output):
        return ""
    head = [f"failed step: Run {step[:_STEP_LINE_WIDTH]}" if step else
            "failed step: not named in the log (no `##[group]Run` line before the error)"]
    head += [f"##[error]{e}" for e in errors[:10]]
    kept = [f"  {ln}" for ln in output[-tail:]]

    def _render() -> str:
        lines_out = head + ([f"last {len(kept)} line(s) of the step's output:"] + kept
                            if kept else []) + later
        return "\n".join(lines_out)

    # Over the byte cap, drop the OLDEST tail lines first: the end is where the cause is.
    while kept and len(_render().encode("utf-8")) > max_bytes:
        kept.pop(0)
    return _render().encode("utf-8")[:max_bytes].decode("utf-8", "ignore")


#: What the runner prints when a STEP, not the job, hits its own `timeout-minutes` (GRPH-3177).
_STEP_TIMEOUT_LINE = re.compile(
    r"^##\[error\]The action '(.*)' has timed out after (\d+) minutes?")
#: One line of `pytest -q` progress: outcome letters, then the percentage unless the line was
#: still being filled when the run was stopped.
_PROGRESS_LINE = re.compile(r"^([.FEsxX]*)\s*\[\s*(\d{1,3})%\]$|^([.FEsxX]+)$")
#: Progress letters pytest had printed on the line the watchdog then wrote to. Both share one
#: stream, so a dump's header can start mid-line: `....F::group::stackdump at 540s: ...`.
_PROGRESS_PREFIX = re.compile(
    r"^([.FEsxX]+)(?=::|##\[|=== pid |Stack \(most|--- all threads|Thread 0x|Current thread 0x"
    r"|  File \")")
#: pytest's own report sections, where an `E` starts a line of an assertion, not a progress line.
_PYTEST_REPORT = re.compile(r"^=+ (?:FAILURES|ERRORS) =+$")
#: The format backend/scripts/stackdump_watchdog.sh and backend/tests/stackdump.py print.
_DUMP_START = re.compile(r"^(?:##\[group\]|::group::)stackdump at (\d+)s:")
_DUMP_END = re.compile(r"^(?:##\[endgroup\]|::endgroup::|##\[error\])")
_DUMP_PID = re.compile(r"^=== pid (\d+) running: (.+?)\s*$")
_DUMP_ANSWER = "Stack (most recent call first):"
_DUMP_THREAD = re.compile(r"^(?:Current thread|Thread) 0x[0-9a-f]+.*\(most recent call first\):")
_DUMP_FRAME = re.compile(r'^\s*File "(.+?)", line (\d+) in (.+?)\s*$')
_TEST_PATH = re.compile(r"(?:^|/)((?:backend|fleet)/tests/.+\.py)$")
#: The dump's own signal handler: the top frame of every main thread, and never the test.
_DUMPER = "backend/tests/stackdump.py"
_DUMP_MAX_PIDS = 8
_DUMP_MAX_THREADS = 4


def _dump_threads(answer: list[str]) -> list[str]:
    """The first test frame of each thread in one process's answer to one dump, "" for a
    thread with none.

    An answer is the interrupted thread's stack, then every thread's. The second part covers
    the first, and is missing when the interpreter was stuck in C code.
    """
    threads: list[list[str]] = [[]]
    for ln in answer:
        if _DUMP_THREAD.match(ln):
            threads.append([])
        else:
            threads[-1].append(ln)
    found: list[str] = []
    for frames in threads[1:] or threads:
        at = ""
        for ln in frames:
            m = _DUMP_FRAME.match(ln)
            path = _TEST_PATH.search(m.group(1)) if m else None
            if path and path.group(1) != _DUMPER:
                at = f"{path.group(1)}:{m.group(2)} in {m.group(3)}"
                break
        found.append(at)
    return found


def _dump_report(lines: list[str], seen: dict[str, int]) -> list[str]:
    """What each process in one stack dump was doing, one line each (GRPH-3177).

    `seen` carries how many answers each pid had at the dumps before this one. The watchdog
    prints a process's whole file every time, so a later dump repeats the earlier answers: only
    the last is this dump's, and a pid with no more than before did not answer this one.
    """
    pids: list[tuple[str, str, list[list[str]]]] = []
    for ln in lines:
        m = _DUMP_PID.match(ln)
        if m:
            pids.append((m.group(1), m.group(2), []))
        elif pids and ln.strip() == _DUMP_ANSWER:
            pids[-1][2].append([])
        elif pids and pids[-1][2]:
            pids[-1][2][-1].append(ln)
    named: list[str] = []
    silent: list[str] = []
    unnamed: list[str] = []
    for pid, running, answers in pids:
        before, seen[pid] = seen.get(pid, 0), len(answers)
        if len(answers) <= before:
            silent.append(pid)
            continue
        threads = _dump_threads(answers[-1])
        frames = [t for t in threads if t]
        if frames:
            more = len(frames) - _DUMP_MAX_THREADS
            text = "; ".join(frames[:_DUMP_MAX_THREADS]) + (f"; +{more} more" if more > 0 else "")
            bare = len(threads) - len(frames)
            named.append(f"  pid {pid} running {running}: {text}"
                         + (f" ({bare} other thread(s) with no test frame)" if bare else ""))
        elif any("/xdist/dsession.py" in ln for ln in answers[-1]):
            # The controller's "running" is the last test any worker STARTED, not its own.
            unnamed.append(f"{pid} (the xdist controller)")
        else:
            unnamed.append(f"{pid} (running {running})")
    out = [ln[:2 * _STEP_LINE_WIDTH] for ln in named[:_DUMP_MAX_PIDS]]
    if len(named) > _DUMP_MAX_PIDS:
        out.append(f"  +{len(named) - _DUMP_MAX_PIDS} more process(es) in a test")
    if not named:
        out.append("  the dump holds no test frame")
    for label, rows in (("no test frame in pid", unnamed), ("no new stack from pid", silent)):
        if rows:
            out.append(f"  {label} {', '.join(rows[:_DUMP_MAX_PIDS])}"[:2 * _STEP_LINE_WIDTH])
    return out


def _unfinished_run_from_log(log: str) -> str:
    """How far a pytest run got before a time bound stopped it, and what it was in (GRPH-3177).

    A run killed at its bound never prints the summary that names a failed test, and the end of
    its log is the bottom of a stack dump: xdist and pytest frames, not the test. This reads
    the killed step's progress lines and every dump the stack-dump watchdog left in it.
    """
    lines = [_LOG_STAMP.sub("", ln) for ln in _ANSI.sub("", log or "").replace("\r", "")
             .splitlines()]
    stop = next((i for i, ln in enumerate(lines) if _STEP_TIMEOUT_LINE.match(ln)
                 or _TIMEOUT_LINE.search(ln) or _CANCELED_LINE.search(ln)), len(lines))
    start = max((i for i, ln in enumerate(lines[:stop]) if _STEP_START.match(ln.strip())),
                default=0)
    percent = ""
    letters = ""
    reporting = False
    dump: list[str] | None = None
    dumps: list[tuple[str, str, list[str]]] = []
    for ln in lines[start:stop]:
        glued = _PROGRESS_PREFIX.match(ln)
        if glued:
            letters += glued.group(1)
            ln = ln[glued.end():]
        reporting = reporting or bool(_PYTEST_REPORT.match(ln))
        m = None if reporting else _PROGRESS_LINE.match(ln.rstrip())
        if m:
            letters += m.group(1) or m.group(3) or ""
            percent = m.group(2) or percent
            continue
        m = _DUMP_START.match(ln)
        if m:
            dump = []
            dumps.append((m.group(1), percent, dump))
        elif _DUMP_END.match(ln):
            dump = None
        elif dump is not None:
            dump.append(ln)
    if not (percent or letters or dumps):
        return "no pytest progress line and no stack dump in the step's output"
    if not (percent or letters):
        out = ["progress: no pytest progress line in the step's output"]
    else:
        failed, errored = letters.count("F"), letters.count("E")
        got = f"last at {percent}%" if percent else "stopped before the first percentage"
        out = [f"progress: {got}; " + (
            f"the progress lines hold {failed} F and {errored} E, so a test did fail; the "
            "summary that names it was never printed" if failed or errored else
            "the progress lines hold no F or E, so no finished test had failed")]
    if not dumps:
        out.append("no stack dump in the step's output")
    seen: dict[str, int] = {}
    for at, reached, body in dumps:
        out.append(f"stack dump at {at}s, progress "
                   + (f"{reached}%:" if reached else "before the first percentage:"))
        out += _dump_report(body, seen)
    return "\n".join(out)


def _step_timed_out(log: str) -> str:
    """The opening of the note for a step stopped at its own `timeout-minutes`, or ""."""
    for ln in _ANSI.sub("", log or "").splitlines():
        m = _STEP_TIMEOUT_LINE.match(_LOG_STAMP.sub("", ln))
        if m:
            return (f"timed out — the step '{m.group(1)[:_STEP_LINE_WIDTH]}' hit its "
                    f"{m.group(2)}-minute timeout-minutes and was stopped; no pytest FAILED or "
                    "ERROR lines, which are printed only when a run ends")
    return ""


#: A summary line that names a test: pytest `FAILED`/`ERROR`, or vitest `FAIL`. A tally or a
#: tsc `error TS` line does not.
_NAMES_A_TEST = re.compile(r"^(?:FAILED|ERROR|FAIL)\s+\S", re.M)


#: The header `web/e2e/harness-test.ts` prints for each failed browser test (GRPH-3033).
_HARNESS_PAGE = "[harness page] "
#: Where the list reporter's own output resumes. It is indented like a block's lines are.
_REPORTER_LINE = re.compile(
    r"^  (?:(?:\u2713|\u2718|\u00d7|\u00b1|-|ok|x)\s+\d+ |\d+(?:\) | (?:failed|passed|flaky|skipped|did not run|interrupted)\b))")
_HARNESS_BLOCKS = 5
#: Lines kept from each end of a long block: console errors come first, and what was asked
#: for and never answered (what a blank page is made of) comes last.
_HARNESS_HEAD_LINES = 8
_HARNESS_TAIL_LINES = 4


def _harness_pages_from_log(log: str, max_bytes: int = 3072) -> str:
    """The `[harness page]` blocks of a failed browser step (GRPH-3380), or "".

    The list reporter prints one beside its test, far above the end of the step, so the
    step's tail never holds it. A block is its header and the indented lines under it. What
    the caps drop is counted, so a cut note does not read as the whole of it.
    """
    lines = [_LOG_STAMP.sub("", ln) for ln in _ANSI.sub("", log or "").replace("\r", "")
             .splitlines()]
    blocks: list[list[str]] = []
    for i, line in enumerate(lines):
        if not line.startswith(_HARNESS_PAGE):
            continue
        block = [line]
        for ln in lines[i + 1:]:
            if not ln.startswith("  ") or _REPORTER_LINE.match(ln):
                break
            block.append(ln)
        if block not in blocks:
            blocks.append(block)
    out: list[str] = []
    used = shown = 0
    for block in blocks[:_HARNESS_BLOCKS]:
        rows = block[1:]
        cut = len(rows) - _HARNESS_HEAD_LINES - _HARNESS_TAIL_LINES
        if cut > 0:
            rows = (rows[:_HARNESS_HEAD_LINES] + [f"  ... {cut} line(s) cut ..."]
                    + rows[-_HARNESS_TAIL_LINES:])
        text = "\n".join(ln[:_STEP_LINE_WIDTH] for ln in [block[0], *rows])
        size = len(text.encode("utf-8")) + 1
        if used + size > max_bytes:
            break
        used += size
        shown += 1
        out.append(text)
    if len(blocks) > shown:
        out.append(f"{len(blocks) - shown} more [harness page] block(s) cut; "
                   "they are in the job log")
    return "\n".join(out)


def failed_test_summary(repo: Path, branch: str, named: list[str] | None = None) -> str:
    """The failing tests of `branch`'s red CI jobs, or why they could not be read (GRPH-1458).

    `gh` works here (the planner's machine) and not in a child's sandbox, so the cause is read
    once, now, and travels in the note. A bare job name is never the whole answer: when the
    log cannot be read the summary says so.

    `named`, when given, is filled with each job that ran to its end and named a failing test
    (GRPH-3210). A job that was killed or hit a time limit is left out whatever it printed.
    """
    from . import propose
    not_failed = propose._PASSING | propose._RUNNING
    try:
        done = propose._pr_view(repo, branch, "statusCheckRollup")
        if done.returncode != 0:
            return ("failing test names unavailable: the PR's checks could not be read "
                    f"({(done.stderr or '').strip()[:200]})")
        rollup = json.loads(done.stdout or "{}").get("statusCheckRollup") or []
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return f"failing test names unavailable: could not read the check rollup ({exc})"
    parts: list[str] = []
    for check in rollup:
        verdict = str(check.get("conclusion") or check.get("state") or "").upper()
        if verdict in not_failed:
            continue
        name = str(check.get("name") or check.get("context") or "unknown job")
        m = _JOB_ID.search(str(check.get("detailsUrl") or check.get("targetUrl") or ""))
        if not m:
            parts.append(f"{name}: log could not be read (no job id in the check URL)")
            continue
        try:
            got = read_job_log(repo, m.group(1))
        except (OSError, subprocess.SubprocessError) as exc:
            parts.append(f"{name}: log could not be read ({exc})")
            continue
        if got.returncode != 0:
            parts.append(f"{name}: log could not be read "
                         f"(gh api: {(got.stderr or '').strip()[:200]})")
            continue
        body = _failed_tests_from_log(got.stdout or "")
        killed = job_killed(_ANSI.sub("", got.stdout or ""), verdict)
        bounded = _step_timed_out(got.stdout or "")
        if body:
            parts.append(f"{name}:\n{body}")
            if named is not None and not killed and not bounded and _NAMES_A_TEST.search(body):
                named.append(name)
        elif bounded:
            # GRPH-3177: where the run was stuck comes before the tail, which seldom says.
            step = _failed_step_from_log(got.stdout or "")
            parts.append(f"{name}: {bounded}\n{_unfinished_run_from_log(got.stdout or '')}"
                         + (f"\n{step}" if step else ""))
        elif killed:
            parts.append(f"{name}: {killed}\n{_unfinished_run_from_log(got.stdout or '')}")
        else:
            # GRPH-2483: the step failed for a reason the log states but no test line names;
            # carry what the log says, since the builder cannot read it.
            step = _failed_step_from_log(got.stdout or "")
            parts.append(f"{name}: log read, no pytest FAILED or ERROR lines found "
                         f"(looked for {_FORMATS_LOOKED_FOR})" + (f"\n{step}" if step else ""))
        pages = _harness_pages_from_log(got.stdout or "")
        if pages:
            parts.append(f"{name}: what the browser reported:\n{pages}")
    return "\n".join(parts) or "failing test names unavailable: no failed check in the rollup"


#: The prefix `merge.reopen_on_red` writes on `bounce_reason` (backend/app/services/fleet.py).
REOPEN_ON_RED = "merge.reopen_on_red"
_REOPEN_HEAD = re.compile(r"signed-off head ([0-9a-f]{7,40})")
#: The server's own bounce of a head reviewers held for CI (`fleet.bounce_on_red_hold`). It is
#: written from CI's receipt, never from the job logs, so the drain reads those (GRPH-3088).
#: The drain's bounce opens with the same prefix but not these words, and names its tests.
_RED_HOLD_HEAD = re.compile(
    r"^gbfleet CI red: suite_green failed at ([0-9a-f]{7,40}), the head reviewers held for CI")


def red_tests_note_marker(head: str) -> str:
    return f"gbfleet: failing tests at reopened head {head or 'unknown'}"


def name_red_tests(planner: Graphban, repo: Path, item_id: str, agent_id: str = "") -> str | None:
    """Name the failing tests on an item the SERVER sent back for red CI: a signed-off head
    `merge.reopen_on_red` reopened (GRPH-1458), or a head reviewers held for CI (GRPH-3088).

    The server reopens with the failing JOB names only ("failing jobs: fleet, windows"), and
    the resumed child cannot read the log — its sandbox refuses `gh`, and should. `until`
    runs where `gh` works, so before the next child is spawned on the item it reads the red
    jobs' logs and appends their pytest FAILED lines as an evidence note, which the child
    reads in `get_item_details`. Once per reopened head: the note is the record, so a
    restarted loop does not write it twice. Returns the note written, else None.
    """
    try:
        details = planner.call("get_item_details", id=item_id)
    except Exception:  # noqa: BLE001 - a read failure is silence, as in `_item_brief`
        return None
    if not isinstance(details, dict):
        return None
    reason = str(details.get("bounce_reason") or "")
    held = _RED_HOLD_HEAD.match(reason)
    if not held and not reason.startswith(REOPEN_ON_RED):
        return None
    if held and "first failing tests: " in reason:
        return None  # CI's receipt already named them
    m = held or _REOPEN_HEAD.search(reason)
    marker = red_tests_note_marker(m.group(1) if m else "")
    for ev in details.get("evidence") or []:
        if isinstance(ev, dict) and str(ev.get("detail") or "").startswith(marker):
            return None
    branch = str(details.get("branch") or "").strip()
    tests = (failed_test_summary(repo, branch) if branch else
             "failing test names unavailable: the item records no branch to read CI for")
    note = f"{marker} (read by gbfleet from the CI job logs; gh is not needed):\n{tests}"
    args: dict = {"id": item_id, "evidence": [{"kind": "note", "detail": note}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("red_tests_refused", item=item_id,
                     detail=f"{item_id}: could not record the failing tests: {exc}")
        return None
    observe.emit("red_tests_named", item=item_id, detail=note[:400])
    return note


REVIEW_CI_RED = "gbfleet.review_ci_red"


def red_head_mark(head: str) -> str:
    """The mark the server counts towards the next tier up (GRPH-3210).

    `delegation.RED_HEAD_MARK` in the backend reads this exact text on the note's first line.
    """
    return f"[gbfleet red head {head[:12]} names a failing test]"


def ci_red_reopen_note(head: str, job: str, tests: str = "", *, standing: str = "",
                       compared: str = "", rerun: str = "", named: bool = False) -> str:
    """Evidence on a review row whose CI failed, sent back to its builder (GRPH-1471).

    `standing` is the item's bounce reason when this note is a hold and not a bounce
    (GRPH-2920). The note then names it (`warm.hold_mark`), before the test names so a cut
    note keeps it: the next spawn reads from that whether the hold or the bounce came last.
    `compared` names the heads the red one was compared with (`_compared_heads`).
    `rerun` says the head's killed job already had its one rerun (GRPH-3209).
    `named` says a job that ran to its end named a failing test, so the head is marked.
    """
    lead = (f"{REVIEW_CI_RED}: CI red at {head[:12]} — failing check: {job}. "
            "gbfleet held review until the branch is green; fix on the branch, then move "
            "back to review.")
    if compared:
        lead = f"{lead} {compared}"
    if rerun:
        lead = f"{lead} {rerun}"
    if standing:
        lead = f"{lead} {warm_mod.hold_mark(standing)}"
    if named and head:
        lead = f"{lead} {red_head_mark(head)}"
    if tests:
        return f"{lead}\nFailing tests:\n{tests}"
    return lead


def ci_red_blocker(head: str, job: str, tests: str = "", *, compared: str = "",
                   rerun: str = "", named: bool = False) -> str:
    """Legacy name for the prose in a red-CI reopen note (GRPH-1392, GRPH-1471)."""
    return ci_red_reopen_note(head, job, tests, compared=compared, rerun=rerun, named=named)


#: The prefix `bounce_reason` carries when `_return_or_block_ci_red` sent the row back.
CI_RED_BOUNCE = "gbfleet CI red:"


def _return_or_block_ci_red(planner: Graphban, row: dict, head: str, job: str, agent_id: str,
                            *, repo: Path | None = None, branch: str = "",
                            rerun: str = "") -> bool:
    """Bounce a red review row to its author once; reopen a later red head to `next`.

    False when the write was refused (the row then falls back to a reviewer).
    A second red head is not parked `blocked`: that status is not claimable.
    """
    item = str(row.get("id") or "")
    if review_held(row):
        # GRPH-1501: a live review claim decides first; a rework would race its sign-off.
        return False
    if listed_row_moved(planner, row):
        # GRPH-3202: the row is the pass's shared listing and the item is not it any more.
        return False
    reason = row.get("bounce_reason")
    if reason is None:
        try:
            details = planner.call("get_item_details", id=item)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            details = None
        reason = details.get("bounce_reason") if isinstance(details, dict) else ""
    compared = _compared_heads(repo, branch, row)
    if str(reason or "").startswith(CI_RED_BOUNCE):
        return _block_ci_red(planner, item, head, job, agent_id, repo=repo, branch=branch,
                             standing=str(reason), compared=compared, rerun=rerun)
    named: list[str] = []
    tests = failed_test_summary(repo, branch, named) if repo is not None and branch else ""
    blocker = ci_red_blocker(head, job, tests, compared=compared, rerun=rerun,
                             named=bool(named))
    args: dict = {"id": item, "reason": f"{CI_RED_BOUNCE} {blocker}",
                  "failure_class": "delivery"}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("bounce", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_ci_red_unrecorded", item=item, detail=str(exc))
        return False
    observe.emit("review_ci_red_bounced", item=item, commit=head, job=job,
                 detail=f"{item}: returned to its author on {job} at {head[:12]}")
    return True


def _block_ci_red(planner: Graphban, item: str, head: str, job: str, agent_id: str,
                  *, repo: Path | None = None, branch: str = "",
                  standing: str = "", compared: str = "", rerun: str = "") -> bool:
    """Reopen a review row to `next` when its CI is red. False when the write was refused.

    GRPH-1471: a free-text `blocked` blocker is not claimable — the builder must get the item
    back with the failing tests named, not a sentence that nothing hands out.

    `standing` is the bounce reason the item carried when this hold was decided
    (GRPH-2920); the note names it so the next spawn is told the hold, not that bounce.
    """
    named: list[str] = []
    tests = failed_test_summary(repo, branch, named) if repo is not None and branch else ""
    note = ci_red_reopen_note(head, job, tests, standing=standing, compared=compared,
                              rerun=rerun, named=bool(named))
    args: dict = {
        "id": item,
        "status": "next",
        "blocker": "",
        "evidence": [{"kind": "note", "detail": note}],
    }
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_ci_red_unrecorded", item=item, detail=str(exc))
        return False
    observe.emit("review_ci_red_reopened", item=item, commit=head, job=job,
                 detail=f"{item}: reopened on {job} at {head[:12]}")
    return True


#: Statuses a builder's blocker leaves its item in (GRPH-1708). One read each per poll.
_BUILDER_CI_STATUSES = ("blocked", "next")
_BUILDER_CI_LIMIT = 200

#: A builder blocker that is about CI or a missing local engine, not a person (GRPH-1708).
_BUILDER_CI_BLOCKER = re.compile(
    r"\b(?:ci|postgres(?:ql)?|suite_green|engine_evidence|github actions|gh)\b",
    re.IGNORECASE,
)


def _in_wave_scope(row: dict, prd: str | None, line: str | None) -> bool:
    """Only the drain's own PRD or line. An unscoped drain matches nothing here."""
    if line:
        return row.get("line_id") == line
    if prd:
        return str(row.get("prd_id") or "") == prd
    return False


#: One combined signed-off read per cycle. A reply with `has_more` is truncated, never
#: treated as the whole board (GRPH-3612).
_TRIAL_LIMIT = 10_000


def _merge_recorded(row: dict) -> bool:
    """A recorded merge, so this PR is no longer an open pull request."""
    from .propose import merge_receipt
    return bool(merge_receipt(row))


#: What the server's CI pull writes when GitHub says a pull request merged or closed
#: (GRPH-3237). It is a note, not the drain's merge receipt, so `merge_receipt` ignores it.
_FORGE_NOTE = re.compile(
    r"^forge: pull request #(\d+) (?:merged|closed without merging) on GitHub at \S+")
_PR_URL_REF = re.compile(
    r"https?://(\S+?)/(?:-/)?(?:pull|pull-request[s]|merge_request[s])/(\d+)", re.IGNORECASE)


def _pr_url_ref(url: str) -> tuple[str, str] | None:
    """`(host/owner/repo, number)` of a pull request url, lower-cased; None otherwise."""
    m = _PR_URL_REF.search(str(url or ""))
    return (m.group(1).lower(), m.group(2)) if m else None


def _pr_for_forge_note(row: dict) -> str:
    """The pull request this row records now, skipping `forge:` notes about older ones."""
    direct = str(row.get("github_url") or "").strip()
    if _is_pr_url(direct):
        return direct
    pr = row.get("pr")
    if isinstance(pr, str) and _is_pr_url(pr):
        return pr.strip()
    if isinstance(pr, dict) and _is_pr_url(str(pr.get("url") or "")):
        return str(pr["url"]).strip()
    for entry in reversed(row.get("evidence") or []):
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") == "note" and _FORGE_NOTE.match(
                str(entry.get("detail") or "")):
            continue
        url = str(entry.get("url") or "").strip()
        if _is_pr_url(url):
            return url
    return ""


def _forge_pr_ended(row: dict) -> bool:
    """Whether a `forge:` note about the row's current PR says it merged or closed."""
    current = _pr_url_ref(_pr_for_forge_note(row))
    ended = False
    for entry in row.get("evidence") or []:
        if not isinstance(entry, dict) or entry.get("kind") != "note":
            continue
        detail = str(entry.get("detail") or "")
        m = _FORGE_NOTE.match(detail)
        if m is None:
            continue
        if current is not None:
            noted = _pr_url_ref(str(entry.get("url") or ""))
            if m.group(1) != current[1] or (noted is not None and noted[0] != current[0]):
                continue
        ended = True
    return ended


def _pr_closed_or_merged(row: dict) -> bool:
    state = str(row.get("pr_state") or row.get("pull_state") or "").strip().upper()
    return state in {"MERGED", "CLOSED"} or _forge_pr_ended(row)


def signed_off_scope_read(
    planner: Graphban, prd: str | None, line: str | None,
    *, inside: Callable[[dict], bool] | None = None, rows: list[dict] | None = None,
    scopes: list[dict] | None = None,
) -> dict:
    """Signed-off items with an open pull request, in this drain's own scope (GRPH-3612).

    `--prd` and `--line` read their own tasks; `--drain` passes `inside` and `scopes`, the
    combined scope of its PRDs and lines, each task once. `rows` are rows the cycle already
    read and are reused with no call. With none, the `search_items` read is scoped
    (`prd_id` / `line_id` / `scopes`) and `merge_unrecorded`. A reply with `has_more` is
    `truncated: True`, never a silent miss. An unscoped drain
    matches nothing. Merged or closed PRs are left out."""
    empty = {"rows": [], "truncated": False, "calls": 0, "dropped": {}}
    if not prd and not line and inside is None and not scopes:
        return empty
    in_scope = inside if inside is not None else (lambda r: _in_wave_scope(r, prd, line))
    calls = 0
    truncated = False
    if rows is None:
        args: dict = {"status": "done", "fields": "full", "limit": _TRIAL_LIMIT,
                      "merge_unrecorded": True}
        if scopes:
            args["scopes"] = scopes
        elif line:
            args["line_id"] = line
        elif prd:
            args["prd_id"] = prd
        got = planner.call("search_items", **args)
        calls = 1
        page = got.get("results") if isinstance(got, dict) else None
        if not isinstance(page, list):
            raise ToolFailed("search_items", "error", "done listing carried no results list")
        truncated = bool(got.get("has_more")) if isinstance(got, dict) else False
        rows = [row for row in page if isinstance(row, dict)]
    out: list[dict] = []
    dropped: dict[str, str] = {}
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        item_id = str(row.get("id") or "")
        if not item_id or item_id in seen or not in_scope(row):
            continue
        if str(row.get("status") or "") != "done" or not str(row.get("reviewed_by") or "").strip():
            continue
        # search_items fields=full is item_dict: no `pr` field. The URL lives in evidence.
        if not _recorded_pr_url(row):
            dropped[item_id] = "no pull request"
            continue
        if not str(row.get("branch") or "").strip():
            dropped[item_id] = "no branch"
            continue
        if _merge_recorded(row) or _pr_closed_or_merged(row):
            dropped[item_id] = "merged or closed"
            continue
        seen.add(item_id)
        out.append(row)
    return {"rows": out, "truncated": truncated, "calls": calls, "dropped": dropped}


def signed_off_scope_rows(
    planner: Graphban, prd: str | None, line: str | None,
    *, inside: Callable[[dict], bool] | None = None, rows: list[dict] | None = None,
    scopes: list[dict] | None = None,
) -> list[dict]:
    """The rows of `signed_off_scope_read` (GRPH-3612)."""
    return signed_off_scope_read(
        planner, prd, line, inside=inside, rows=rows, scopes=scopes)["rows"]


def _has_wait_tag(row: dict) -> bool:
    tags = row.get("tags") or []
    return any(str(t) in wait_mod.WAIT_TAGS for t in tags if t)


def is_builder_ci_blocker(blocker: str) -> bool:
    """Whether a free-text blocker names CI / Postgres / gh / suite_green (GRPH-1708)."""
    text = str(blocker or "").strip()
    if not text or deps.is_hold(text):
        return False
    if outcome_mod.is_no_progress_blocker(text):
        # GRPH-2428. The stop quotes what the children were told, and that may name CI. It
        # waits on a person; it is not a builder mistaking a missing local CI for a wait.
        return False
    return bool(_BUILDER_CI_BLOCKER.search(text))


def _builder_ci_misblocked_rows(
    planner: Graphban, prd: str | None, line: str | None,
    *, inside: Callable[[dict], bool] | None = None,
) -> list[dict]:
    """Items a builder blocked mistaking missing local CI for a human wait (GRPH-1708).

    Narrow on purpose: the row is in this drain's PRD or line, was built (`built_by`) on a
    pushed `branch`, carries NO typed `wait:*` tag (a typed wait is a person's, P30 D11), and
    its blocker text is about CI / Postgres / gh / suite_green — not a dependency hold, not a
    decision. Anything else is left exactly as the wait read found it.
    """
    if not prd and not line and inside is None:
        return []
    # GRPH-2395: a `--drain` run names its rows with `inside` (the record's scopes).
    in_scope = inside if inside is not None else (lambda r: _in_wave_scope(r, prd, line))
    out: list[dict] = []
    seen: set[str] = set()
    for status in _BUILDER_CI_STATUSES:
        got = planner.call("search_items", status=status, fields="full",
                           limit=_BUILDER_CI_LIMIT)
        rows = got.get("results") if isinstance(got, dict) else None
        if not isinstance(rows, list):
            raise ToolFailed("search_items", "error",
                             f"{status} listing carried no results list")
        for row in rows:
            if not isinstance(row, dict):
                continue
            item_id = str(row.get("id") or "")
            if not item_id or item_id in seen:
                continue
            if not in_scope(row):
                continue
            if _has_wait_tag(row):
                continue
            if not str(row.get("built_by") or "").strip():
                continue
            if not str(row.get("branch") or "").strip():
                continue
            if not is_builder_ci_blocker(str(row.get("blocker") or "")):
                continue
            seen.add(item_id)
            out.append(row)
    return out


def _apply_builder_ci_blockers(
    planner: Graphban,
    rows: list[dict],
    repo: Path,
    waits: list[str],
    logged: set[tuple[str, str, str]],
    *,
    agent_id: str = "",
) -> tuple[list[str], bool, bool]:
    """Name builder CI waits and reopen a finished red head. Returns (waits, pending, reopened).

    An id leaves `waits` only when it is reported here as CI pending or CI red. Green or
    unknown CI leaves the row — and every typed wait — exactly as it was.
    """
    pending = False
    reopened = False
    waits = list(waits)
    for row in rows:
        item_id = str(row["id"])
        branch = str(row.get("branch") or "")
        state, head, job = ci_verdict(repo, branch)
        if state not in ("red", "pending"):
            continue
        if state == "red" and ("builder_ci_red", item_id, head) not in logged \
                and listed_row_moved(planner, row):
            # GRPH-3202. About to reopen it from a listed row, and the item is not that row
            # any more (another host claimed it, a person rewrote the blocker). Left alone,
            # before anything is logged against its head.
            continue
        waits = [w for w in waits if w != item_id]
        if state == "red":
            # One reopen per red head: a child that blocks again on the same red head is
            # named, not re-delegated in a loop.
            key = ("builder_ci_red", item_id, head)
            first = key not in logged
            rerun = ""
            if first:
                # GRPH-3213: the review gate's one rerun of a head whose jobs were only killed
                # (GRPH-3209) or died on a transport error (GRPH-1501) is owed here too, and
                # is waited on like CI pending. A head that had it is reopened, saying so.
                job_logs: dict = {}
                rerun = _rerun_killed_jobs(planner, repo, branch, item_id, head, logged,
                                           job_logs, agent_id)
                if rerun == RERUN_WAITS or (not rerun and _rerun_transport_flake(
                        repo, branch, item_id, head, logged, job_logs)):
                    pending = True
                    wait_line = f"{item_id}: CI rerun at {head[:12]}"
                    if wait_line not in waits:
                        waits.append(wait_line)
                    continue
            if first:
                logged.add(key)
                observe.emit(
                    "builder_ci_red", item=item_id, commit=head, job=job,
                    detail=f"{item_id}: builder blocked on missing local CI; "
                           f"CI red at {head[:12]}: {job}",
                )
            if first and _block_ci_red(planner, item_id, head, job, agent_id,
                                       repo=repo, branch=branch,
                                       compared=_compared_heads(repo, branch, row),
                                       rerun=rerun):
                reopened = True
            else:
                wait_line = f"{item_id}: CI red ({job})"
                if wait_line not in waits:
                    waits.append(wait_line)
            continue
        pending = True
        key = ("builder_ci_pending", item_id, head)
        if key not in logged:
            logged.add(key)
            observe.emit(
                "builder_ci_pending", item=item_id, commit=head,
                detail=f"{item_id}: builder blocked; CI pending at {head[:12]}",
            )
        wait_line = f"{item_id}: CI pending at {head[:12]}"
        if wait_line not in waits:
            waits.append(wait_line)
    return waits, pending, reopened


def advance_stable_backport(repo, item, *, green, main_commit: str = "", hold=None):
    """Cherry-pick a merged fix onto `stable` (GRPH-2622). See `propose.advance_backport`."""
    from .propose import advance_backport
    return advance_backport(repo, item, green=green, main_commit=main_commit, hold=hold)


# ---------------------------------------------------------------------------------------------
# Grouped full-run trial on the drain cycle (GRPH-3612). Shadow only: never merge, approve,
# or record suite_green. A failure or a hang here must not delay the drain.
# ---------------------------------------------------------------------------------------------

#: Off until a person turns it on for one drain. `1`, `true`, `on` or `yes` enable it.
GROUP_TRIAL_ENV = "GB_GROUP_TRIAL"

#: Workflow the drain dispatches. It merges on the runner and calls ci.yml.
GROUP_TRIAL_WORKFLOW = "group-trial.yml"

#: How many in-progress runs one spare-runner read may open for queued jobs.
_TRIAL_JOB_READ_CAP = 8

#: Suites run on runners labelled graphban-ci (docs/ci-runners.md). A full trial fans
#: out to about 15 jobs; 12 idle graphban-ci runners is the minimum that can take that
#: wave without treating one leftover ledger runner as spare capacity.
TRIAL_RUNNER_LABEL = "graphban-ci"
TRIAL_MIN_IDLE_RUNNERS = 12

#: A normal full CI run has taken 51–57 minutes; 90 minutes covers that plus queueing.
TRIAL_TIMEOUT_SECONDS = 5400.0

#: How often the verifier asks GitHub whether the trial run has finished.
TRIAL_POLL_SECONDS = 60.0

#: How often the verifier re-reads queued jobs while a trial is in flight.
TRIAL_WAIT_CHECK_SECONDS = 120.0

#: Attempts per base-and-heads set before the group is given up.
TRIAL_MAX_ATTEMPTS = 2

#: In-flight trial threads, keyed by repository. The cycle never joins them.
_TRIAL_RUNNING: dict[str, threading.Thread] = {}
_TRIAL_LOCK = threading.Lock()


def group_trial_enabled() -> bool:
    raw = str(os.environ.get(GROUP_TRIAL_ENV, "")).strip().lower()
    return raw in {"1", "true", "on", "yes"}


def group_trial_path(repo: Path | str, state: Path | str | None = None) -> Path:
    """Where trial results persist across drain restarts (GRPH-3612)."""
    if state:
        return Path(state) / "group-trial.json"
    return state_root() / f"{repo_key(repo_root(repo))}.group-trial.json"


def load_group_trial(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"cycles": 0, "main_moved": 0, "results": [], "ungrouped": {},
                "truncated": False, "report": None, "tested": [], "attempts": {},
                "given_up": [], "dropped": {}}
    if not isinstance(data, dict):
        return {"cycles": 0, "main_moved": 0, "results": [], "ungrouped": {},
                "truncated": False, "report": None, "tested": [], "attempts": {},
                "given_up": [], "dropped": {}}
    data.setdefault("cycles", 0)
    data.setdefault("main_moved", 0)
    data.setdefault("results", [])
    data.setdefault("ungrouped", {})
    data.setdefault("truncated", False)
    data.setdefault("tested", [])
    data.setdefault("attempts", {})
    data.setdefault("given_up", [])
    data.setdefault("dropped", {})
    return data


def save_group_trial(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _gh_json(repo: Path | str, *args: str, timeout: float = 8.0):
    """A `gh` call parsed as JSON, or None when the answer cannot be read."""
    try:
        from . import propose
        done = propose._gh(Path(repo), *args, timeout=timeout)
        if done.returncode != 0:
            return None
        return json.loads(done.stdout or "null")
    except (OSError, ValueError, subprocess.SubprocessError, TypeError):
        return None


def _origin_slug(repo: Path | str) -> str:
    url = _git_out(repo, "remote", "get-url", "origin")
    if not url:
        return ""
    text = url.strip()
    if text.endswith(".git"):
        text = text[:-4]
    if text.startswith("git@") and ":" in text:
        return text.split(":", 1)[1]
    marker = "github.com/"
    if marker in text:
        return text.split(marker, 1)[1].strip("/")
    return ""


def queued_job_count(repo: Path | str, *, exclude_run_id: str = "") -> int | None:
    """Queued Actions jobs, including jobs still queued inside an in-progress run.

    `gh run list --status queued` misses that second case. None when the count cannot
    be read, or when more in-progress runs exist than one cycle may open.
    `exclude_run_id` leaves the trial's own run out while it is in flight."""
    slug = _origin_slug(repo)
    if not slug:
        return None
    queued = _gh_json(repo, "api", f"repos/{slug}/actions/runs?status=queued&per_page=20")
    running = _gh_json(repo, "api", f"repos/{slug}/actions/runs?status=in_progress&per_page=20")
    if not isinstance(queued, dict) or not isinstance(running, dict):
        return None
    q_runs = queued.get("workflow_runs")
    r_runs = running.get("workflow_runs")
    if not isinstance(q_runs, list) or not isinstance(r_runs, list):
        return None
    skip = str(exclude_run_id or "")
    q_runs = [run for run in q_runs if not (isinstance(run, dict) and str(run.get("id") or "") == skip)]
    r_runs = [run for run in r_runs if not (isinstance(run, dict) and str(run.get("id") or "") == skip)]
    if len(r_runs) > _TRIAL_JOB_READ_CAP or len(q_runs) > _TRIAL_JOB_READ_CAP:
        return None
    count = 0
    for run in q_runs:
        if not isinstance(run, dict) or not run.get("id"):
            return None
        jobs = _gh_json(repo, "api", f"repos/{slug}/actions/runs/{run['id']}/jobs?per_page=100")
        if not isinstance(jobs, dict) or not isinstance(jobs.get("jobs"), list):
            # A queued run whose jobs are not listed yet is still waiting work.
            count += 1
            continue
        waiting = [j for j in jobs["jobs"] if isinstance(j, dict)
                   and str(j.get("status") or "") in {"queued", "waiting", "pending"}]
        count += len(waiting) if waiting else 1
    for run in r_runs:
        if not isinstance(run, dict) or not run.get("id"):
            return None
        jobs = _gh_json(repo, "api", f"repos/{slug}/actions/runs/{run['id']}/jobs?per_page=100")
        if not isinstance(jobs, dict) or not isinstance(jobs.get("jobs"), list):
            return None
        count += sum(1 for j in jobs["jobs"] if isinstance(j, dict)
                     and str(j.get("status") or "") in {"queued", "waiting", "pending"})
    return count


def _runner_payload(repo: Path | str, slug: str) -> dict | None:
    payload = _gh_json(repo, "api", f"repos/{slug}/actions/runners?per_page=100")
    if isinstance(payload, dict) and isinstance(payload.get("runners"), list) and payload["runners"]:
        return payload
    owner = slug.split("/", 1)[0]
    org = _gh_json(repo, "api", f"orgs/{owner}/actions/runners?per_page=100")
    if isinstance(org, dict) and isinstance(org.get("runners"), list):
        return org
    if isinstance(payload, dict) and isinstance(payload.get("runners"), list):
        return payload
    return None


def _runner_has_label(runner: dict, label: str) -> bool:
    labels = runner.get("labels")
    if not isinstance(labels, list):
        return False
    for entry in labels:
        name = entry.get("name") if isinstance(entry, dict) else entry
        if str(name or "") == label:
            return True
    return False


def idle_online_runners(repo: Path | str) -> int | None:
    """Idle online runners that carry the suite label. None when the pool cannot be read."""
    slug = _origin_slug(repo)
    if not slug:
        return None
    payload = _runner_payload(repo, slug)
    if payload is None:
        return None
    idle = 0
    for runner in payload["runners"]:
        if not isinstance(runner, dict):
            return None
        if (str(runner.get("status") or "") == "online" and runner.get("busy") is False
                and _runner_has_label(runner, TRIAL_RUNNER_LABEL)):
            idle += 1
    return idle


def required_check_waiting(repo: Path | str, *, exclude_run_id: str = "") -> bool | None:
    """True when a required job is queued, False when none is, None when unread."""
    queued = queued_job_count(repo, exclude_run_id=exclude_run_id)
    if queued is None:
        return None
    return queued > 0


def _git_out(repo: Path | str, *args: str) -> str:
    try:
        done = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True)
    except OSError:
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def _independent_review_passed(att: dict) -> bool:
    for pred in att.get("predicates") or []:
        if (isinstance(pred, dict) and pred.get("name") == "independent_review"
                and pred.get("passed") is True):
            return True
    return False


def _signed_off_head(row: dict) -> str:
    """The commit of the newest `fleet.sign_off` whose independent_review passed.

    item_dict does not serve `head_commit`. CI attestations land at unreviewed heads,
    so the newest attestation of any kind is the wrong commit.
    """
    from .propose import SIGN_OFF_ADAPTER
    found = ""
    for entry in row.get("evidence") or []:
        if not isinstance(entry, dict) or entry.get("kind") != "attestation":
            continue
        if str(entry.get("adapter") or "") != SIGN_OFF_ADAPTER:
            continue
        if not _independent_review_passed(entry):
            continue
        commit = str(entry.get("commit") or "").strip()
        if commit:
            found = commit
    return found


def _row_head_drop(repo: Path | str, row: dict) -> tuple[str, str]:
    """`(origin head, "")` when it is the signed-off head, else `("", reason)`."""
    branch = str(row.get("branch") or "").strip()
    signed = _signed_off_head(row)
    if not signed:
        return "", "no signed-off head"
    if not branch:
        return "", "no branch"
    sha = _git_out(repo, "rev-parse", "--verify", "--quiet", f"origin/{branch}^{{commit}}")
    if not sha:
        return "", "origin head unread"
    if sha == signed or sha.startswith(signed) or signed.startswith(sha):
        return sha, ""
    return "", "origin head differs"


def _row_head(repo: Path | str, row: dict) -> str:
    """The pushed origin head, and only when it is the head that was signed off."""
    head, _reason = _row_head_drop(repo, row)
    return head


def _row_paths(repo: Path | str, base: str, head: str, row: dict) -> tuple[str, ...] | None:
    """Changed files from the real diff. Declared touchpoints are not the diff."""
    del row
    if not head or not base:
        return None
    try:
        done = subprocess.run(
            ["git", "diff", "--name-only", f"{base}...{head}"],
            cwd=str(repo), capture_output=True, text=True)
    except OSError:
        return None
    if done.returncode != 0:
        return None
    return tuple(p for p in done.stdout.splitlines() if p.strip())


def _row_depends(row: dict) -> tuple[str, ...] | None:
    """The item's dependency links. None means unknown, and unknown is excluded."""
    if "depends_on" in row:
        raw = row.get("depends_on")
        if raw is None:
            return None
        if isinstance(raw, (list, tuple)):
            return tuple(str(x) for x in raw if str(x).strip())
        return None
    links = row.get("links")
    if not isinstance(links, list):
        return None
    item = str(row.get("id") or "")
    deps = []
    for link in links:
        if not isinstance(link, dict) or str(link.get("type") or "") != "dependency":
            continue
        if str(link.get("a") or "") == item:
            far = str(link.get("b") or "").strip()
            if far:
                deps.append(far)
    return tuple(deps)


def _already_on_base(repo: Path | str, base: str, head: str) -> bool:
    if not base or not head:
        return False
    try:
        done = subprocess.run(
            ["git", "merge-base", "--is-ancestor", head, base],
            cwd=str(repo), capture_output=True, text=True)
    except OSError:
        return False
    return done.returncode == 0


def _replay_members(repo: Path | str, commit: str) -> tuple[str, tuple[str, ...]] | None:
    """Base sha and member heads encoded in a local `replay_group` commit."""
    heads: list[str] = []
    current = commit
    for _ in range(8):
        subject = _git_out(repo, "log", "-1", "--format=%s", current)
        if subject != "gbfleet shadow replay (no ref)":
            break
        parents = _git_out(repo, "rev-parse", f"{current}^@").split()
        if len(parents) != 2:
            return None
        heads.append(parents[1])
        current = parents[0]
    if not heads or not current:
        return None
    return current, tuple(reversed(heads))


def _dispatch_ref(repo: Path | str) -> str:
    ref = _git_out(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    prefix = "refs/remotes/origin/"
    if ref.startswith(prefix):
        return ref[len(prefix):]
    return "main"


def _map_trial_conclusion(conclusion: str) -> bool | None:
    if conclusion == "success":
        return True
    if conclusion == "failure":
        return False
    return None


def _parse_gh_time(value) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        from datetime import datetime
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _job_times(jobs: list) -> dict:
    """Queue mean/max and runner minutes from one completed run's jobs.

    A run's startedAt equals its createdAt, so run-level timestamps always report
    queue 0. Each job's wait is started_at minus created_at. Runner minutes are the
    sum of job durations, which is what the trial compares.
    """
    waits: list[float] = []
    durations: list[float] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        created = _parse_gh_time(job.get("created_at") or job.get("createdAt"))
        started = _parse_gh_time(job.get("started_at") or job.get("startedAt"))
        completed = _parse_gh_time(job.get("completed_at") or job.get("completedAt"))
        if created is not None and started is not None:
            waits.append(max(0.0, started - created))
        if started is not None and completed is not None:
            durations.append(max(0.0, completed - started))
    out: dict = {}
    if waits:
        out["queue_seconds_mean"] = sum(waits) / len(waits)
        out["queue_seconds_max"] = max(waits)
    if durations:
        out["runner_minutes"] = sum(durations) / 60.0
    return out


def _read_completed_job_times(repo: Path | str, run_id: str) -> dict:
    """One jobs read after the run completes. Empty when the jobs cannot be read."""
    slug = _origin_slug(repo)
    if not slug or not run_id:
        return {}
    payload = _gh_json(repo, "api", f"repos/{slug}/actions/runs/{run_id}/jobs?per_page=100")
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        return {}
    return _job_times(payload["jobs"])


def _suite_verify(repo: Path | str, timeout: float = TRIAL_TIMEOUT_SECONDS, *,
                  poll: float = TRIAL_POLL_SECONDS, sleep=time.sleep):
    """Dispatch `group-trial.yml` for the replayed group. Never runs a suite here.

    The workflow merges `base_sha` and `heads` on the runner and calls `ci.yml`.
    Passed is True, failed is False, and cancelled, timed out, or unread is None.
    If a required job starts waiting while the run is in flight, the run is cancelled.
    The trial's own queued jobs are not treated as required work."""
    root = Path(repo)
    state = {"conclusion": "", "run_id": "", "cancelled_for_required": False,
             "base_sha": "", "heads": (), "queue_seconds_mean": None,
             "queue_seconds_max": None, "runner_minutes": None}

    def verify(commit: str):
        members = _replay_members(root, commit)
        if members is None:
            state["conclusion"] = "unread"
            return None
        base_sha, heads = members
        state["base_sha"] = base_sha
        state["heads"] = heads
        nonce = f"{base_sha[:12]}-{heads[0][:12]}-{int(time.time())}"
        from . import propose
        dispatched = propose._gh(
            root, "workflow", "run", GROUP_TRIAL_WORKFLOW,
            "--ref", _dispatch_ref(root),
            "-f", f"base_sha={base_sha}",
            "-f", f"heads={','.join(heads)}",
            "-f", f"nonce={nonce}",
            timeout=30.0)
        if dispatched.returncode != 0:
            state["conclusion"] = "unread"
            return None
        deadline = time.monotonic() + timeout
        run_id = ""
        last_wait_check = 0.0
        wait_every = TRIAL_WAIT_CHECK_SECONDS if poll >= 1.0 else max(poll, 0.0)
        while time.monotonic() < deadline:
            if not run_id:
                listed = _gh_json(
                    root, "run", "list", "--workflow", GROUP_TRIAL_WORKFLOW,
                    "--limit", "10", "--json", "databaseId,displayTitle,status,conclusion")
                if isinstance(listed, list):
                    for row in listed:
                        if isinstance(row, dict) and nonce in str(row.get("displayTitle") or ""):
                            run_id = str(row.get("databaseId") or "")
                            state["run_id"] = run_id
                            break
            if run_id:
                now_mono = time.monotonic()
                if last_wait_check == 0.0 or now_mono - last_wait_check >= wait_every:
                    last_wait_check = now_mono
                    waiting = required_check_waiting(root, exclude_run_id=run_id)
                    if waiting is True:
                        propose._gh(root, "run", "cancel", run_id, timeout=15.0)
                        state["cancelled_for_required"] = True
                        state["conclusion"] = "cancelled"
                        return None
                viewed = _gh_json(root, "run", "view", run_id, "--json",
                                  "status,conclusion")
                if isinstance(viewed, dict) and str(viewed.get("status") or "") == "completed":
                    conclusion = str(viewed.get("conclusion") or "")
                    state["conclusion"] = conclusion or "unread"
                    times = _read_completed_job_times(root, run_id)
                    if times.get("queue_seconds_mean") is not None:
                        state["queue_seconds_mean"] = times["queue_seconds_mean"]
                    if times.get("queue_seconds_max") is not None:
                        state["queue_seconds_max"] = times["queue_seconds_max"]
                    if times.get("runner_minutes") is not None:
                        state["runner_minutes"] = times["runner_minutes"]
                    return _map_trial_conclusion(conclusion)
            sleep(poll)
        if run_id:
            propose._gh(root, "run", "cancel", run_id, timeout=15.0)
        state["conclusion"] = "timed_out"
        return None

    verify.state = state  # type: ignore[attr-defined]
    return verify


def _trial_inputs(repo: Path | str, base: str, rows: list[dict]) -> tuple[list, dict]:
    from .scheduler import ShadowInput
    out = []
    dropped: dict[str, str] = {}
    for row in rows:
        item = str(row.get("id") or "")
        if not item:
            continue
        head, reason = _row_head_drop(repo, row)
        if not head:
            dropped[item] = reason or "no signed-off head"
            continue
        if _already_on_base(repo, base, head):
            dropped[item] = "already on base"
            continue
        paths = _row_paths(repo, base, head, row)
        out.append(ShadowInput(item, head, paths, _row_depends(row)))
    return out, dropped


def _tested_key(base: str, heads: list[str] | tuple[str, ...]) -> str:
    return base + " " + " ".join(sorted(heads))


def _resolve_base(repo: Path | str, base: str) -> str:
    return _git_out(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")


def _drain_scopes(drain) -> list[dict] | None:
    if drain is None:
        return None
    scopes = getattr(drain, "scopes", None) or []
    payload = [{"kind": s.kind, "scope": s.key} for s in scopes if getattr(s, "key", None)]
    return payload


def trial_cycle(
    planner: Graphban, repo: Path | str, base: str, *,
    prd: str | None = None, line: str | None = None, drain=None,
    rows: list[dict] | None = None, state: Path | str | None = None,
    required_waiting=None, free_runners=None, verify=None,
    background: bool = True, now: float | None = None,
) -> dict:
    """One drain cycle of the grouped full-run trial (GRPH-3612).

    `--prd`, `--line` and `--drain` each read only signed-off open PRs in that scope, with
    at most one extra combined search and none per task. A group starts only when two or
    more such PRs are waiting and no required check waits for a runner. The result is
    written to `group_trial_path` so a restart can still read it. Nothing here merges,
    approves, or records `suite_green`."""
    from . import scheduler
    from .worktree import group_merges_cleanly

    report = {"started": 0, "skipped": "", "calls": 0, "truncated": False,
              "groups": [], "ungrouped": {}}
    if not group_trial_enabled():
        report["skipped"] = "off"
        return report
    if not base:
        report["skipped"] = "no base"
        return report
    resolved = _resolve_base(repo, base)
    if not resolved:
        report["skipped"] = "no base"
        return report
    base = resolved

    path = group_trial_path(repo, state)
    stored = load_group_trial(path)
    stored["cycles"] = int(stored.get("cycles") or 0) + 1

    # `--prd` / `--line` stay on that one scope even when the run joined a drain record.
    if prd or line:
        inside, scopes = None, None
    else:
        inside = drain.owns if drain is not None and hasattr(drain, "owns") else None
        scopes = _drain_scopes(drain)
    try:
        read = signed_off_scope_read(
            planner, prd, line, inside=inside, rows=rows, scopes=scopes)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        stored["last_error"] = str(exc)[:200]
        save_group_trial(path, stored)
        report["skipped"] = "unread"
        return report
    report["calls"] = read["calls"]
    report["truncated"] = read["truncated"]
    stored["truncated"] = read["truncated"]

    inputs, dropped = _trial_inputs(repo, base, read["rows"])
    dropped = {**(read.get("dropped") or {}), **dropped}
    stored["dropped"] = dropped
    report["dropped"] = dropped
    plan = scheduler.shadow_trial_plan(
        inputs, merges_cleanly=lambda heads: group_merges_cleanly(repo, base, heads))
    stored["ungrouped"] = dict(plan.get("ungrouped") or {})
    report["ungrouped"] = stored["ungrouped"]
    planned = list(plan.get("groups") or []) + list(plan.get("shared_groups") or [])
    report["groups"] = [[m.item for m in g] for g in planned]
    tested = set(stored.get("tested") or [])
    attempts = dict(stored.get("attempts") or {})
    given_up = set(stored.get("given_up") or [])
    groups = []
    for planned_group in planned:
        group_key = _tested_key(base, [m.head for m in planned_group])
        if group_key in tested or group_key in given_up:
            continue
        if int(attempts.get(group_key) or 0) >= TRIAL_MAX_ATTEMPTS:
            given_up.add(group_key)
            continue
        groups.append(planned_group)
    stored["given_up"] = sorted(given_up)

    key = str(Path(repo).resolve())
    with _TRIAL_LOCK:
        live = _TRIAL_RUNNING.get(key)
        busy = live is not None and live.is_alive()
    if busy:
        report["skipped"] = "already running"
        save_group_trial(path, stored)
        return report
    if not groups:
        if planned and all(_tested_key(base, [m.head for m in g]) in tested for g in planned):
            report["skipped"] = "already tested"
        elif planned and any(
                _tested_key(base, [m.head for m in g]) in given_up
                or int(attempts.get(_tested_key(base, [m.head for m in g])) or 0) >= TRIAL_MAX_ATTEMPTS
                for g in planned):
            report["skipped"] = "given up"
        else:
            report["skipped"] = "no group"
        stored["report"] = scheduler.trial_report(
            stored.get("results") or [], plan,
            shared=[[m.item for m in g] for g in (plan.get("shared_groups") or [])],
            main_moved=int(stored.get("main_moved") or 0),
            cycles=int(stored.get("cycles") or 0))
        save_group_trial(path, stored)
        return report

    # Spare-runner reads cost several GitHub calls; spend them only when a group exists.
    waiting = required_check_waiting(repo) if required_waiting is None else required_waiting
    if free_runners is None:
        runners = idle_online_runners(repo)
    else:
        runners = free_runners
    spare = runners if isinstance(runners, int) and runners >= TRIAL_MIN_IDLE_RUNNERS else 0
    may = scheduler.trial_may_start(
        required_waiting=waiting, free_runners=spare if runners is not None else 0,
        required_demand=0, max_runs=1)
    if may < 1:
        if waiting is not False:
            report["skipped"] = "required check waiting"
        elif runners is None:
            report["skipped"] = "runners unread"
        else:
            report["skipped"] = "no spare runner"
        stored["report"] = scheduler.trial_report(
            stored.get("results") or [], plan,
            shared=[[m.item for m in g] for g in (plan.get("shared_groups") or [])],
            main_moved=int(stored.get("main_moved") or 0),
            cycles=int(stored.get("cycles") or 0))
        save_group_trial(path, stored)
        return report

    group = groups[0]
    shared = [[m.item for m in g] for g in (plan.get("shared_groups") or [])]
    checker = verify if verify is not None else _suite_verify(repo)
    heads = {m.item: m.head for m in group}

    def read_head(item: str) -> str:
        for row in read["rows"]:
            if str(row.get("id") or "") == item:
                return _row_head(repo, row)
        return ""

    def run() -> None:
        try:
            out = scheduler.evaluate_group(
                repo, base, group, verify=checker, read_head=read_head, budget=3,
                read_base=lambda: _git_out(repo, "rev-parse", "--verify", "--quiet",
                                           f"{base}^{{commit}}") or base,
                now=now)
            if out.get("outcome") == "stale" and "main" in (out.get("moved") or []):
                stored["main_moved"] = int(stored.get("main_moved") or 0) + 1
            checker_state = getattr(checker, "state", None)
            group_key = _tested_key(base, [m.head for m in group])
            if isinstance(checker_state, dict):
                if checker_state.get("cancelled_for_required"):
                    out["cancelled_for_required"] = True
                    stored["cancelled_for_required"] = int(stored.get("cancelled_for_required") or 0) + 1
                if checker_state.get("queue_seconds_mean") is not None:
                    out["queue_seconds_mean"] = checker_state["queue_seconds_mean"]
                if checker_state.get("queue_seconds_max") is not None:
                    out["queue_seconds_max"] = checker_state["queue_seconds_max"]
                if checker_state.get("runner_minutes") is not None:
                    out["runner_minutes"] = checker_state["runner_minutes"]
            stored.setdefault("attempts", {})
            stored["attempts"][group_key] = int(stored["attempts"].get(group_key) or 0) + 1
            if out.get("outcome") in {"passed", "failed"}:
                stored.setdefault("tested", []).append(group_key)
            elif stored["attempts"][group_key] >= TRIAL_MAX_ATTEMPTS:
                stored.setdefault("given_up", [])
                if group_key not in stored["given_up"]:
                    stored["given_up"].append(group_key)
                out["given_up"] = True
            stored.setdefault("results", []).append(out)
            stored["report"] = scheduler.trial_report(
                stored.get("results") or [], plan, shared=shared,
                main_moved=int(stored.get("main_moved") or 0),
                cycles=int(stored.get("cycles") or 0))
            save_group_trial(path, stored)
        except Exception as exc:  # noqa: BLE001 — a trial fault is evidence, not a drain stop
            stored["last_error"] = str(exc)[:200]
            try:
                save_group_trial(path, stored)
            except OSError:
                pass
        finally:
            with _TRIAL_LOCK:
                if _TRIAL_RUNNING.get(key) is threading.current_thread():
                    _TRIAL_RUNNING.pop(key, None)

    report["started"] = 1
    if background:
        thread = threading.Thread(target=run, name="gbfleet-group-trial", daemon=True)
        with _TRIAL_LOCK:
            _TRIAL_RUNNING[key] = thread
        thread.start()
        save_group_trial(path, stored)
        return report
    run()
    return report


def trial_cycle_safe(*args, **kwargs) -> dict:
    """`trial_cycle`, swallowing every fault so the drain's own work continues."""
    try:
        return trial_cycle(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        observe.emit("group_trial_failed", detail=str(exc)[:200])
        return {"started": 0, "skipped": "error", "calls": 0, "truncated": False,
                "groups": [], "ungrouped": {}}


_TRIAL_CYCLE_BUSY: set[str] = set()


def trial_cycle_async(planner, repo, *args, **kwargs) -> None:
    """Start `trial_cycle_safe` off the drain's thread so a hang cannot delay the cycle."""
    key = str(Path(repo).resolve())
    with _TRIAL_LOCK:
        if key in _TRIAL_CYCLE_BUSY:
            return
        _TRIAL_CYCLE_BUSY.add(key)
    kwargs.setdefault("background", False)

    def run() -> None:
        try:
            trial_cycle_safe(planner, repo, *args, **kwargs)
        finally:
            with _TRIAL_LOCK:
                _TRIAL_CYCLE_BUSY.discard(key)

    thread = threading.Thread(target=run, name="gbfleet-group-trial-cycle", daemon=True)
    thread.start()


# Sibling `until_*` modules refer to each other, so they are imported LAST: every name
# above is bound before a sibling that is still loading asks for it (GRPH-2455).
from .until_notices import Report
from .until_review import _hand_exited_to_review, _release_empty_review, review_held
from .until_review import ledger_ci, head_seen_by_ci


def _count_link_wait(item: str, url: str) -> None:
    """A ticket waiting on an unrecorded PR link for more than three cycles is said once (GRPH-3741)."""
    if not item:
        return
    n = _LINK_WAIT_CYCLES.get(item, 0) + 1
    _LINK_WAIT_CYCLES[item] = n
    if n > LINK_WAIT_NOTICE_AFTER and item not in _LINK_NOTICED:
        _LINK_NOTICED.add(item)
        observe.emit(
            "drain_notice", item=item, url=url,
            detail=(f"{item}: waiting {n} cycles for a reviewer; {url} is open but its link "
                    f"is not on the item — "
                    f"{_LINK_REFUSED.get(item) or 'the server did not record it'}"))
