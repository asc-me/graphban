"""Review staffing and holds for `gbfleet until` (split from `until.py`, GRPH-2455).

Who may review what, the review holds the loop writes and lifts, review refusals and the
backoff after them, and handing an exited build to review.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable
from . import block as block_mod
from . import drain_outcome as outcome_mod
from . import observe
from .client import Graphban, NotPermitted, ServerUnreachable, ToolFailed
from .client import moved as listed_row_moved
from . import watcher as watcher_mod
from . import worktree as wt_mod
from .state import repo_key, repo_root, state_root
from .supervisor import Wave
from .until_record import _Repeats

#: The library rule that widens review staffing past `--prd` (GRPH-1273). Level `checked`:
#: the server refuses nothing here, this loop is the only thing that honours it.
STAFF_EVERY_ROW = "review.staff_every_row"
#: GRPH-2426. After a reviewer exits holding nothing, the next reviewer waits this long,
#: doubled for each further failure in the run (capped below). Respawning at the poll
#: interval is how one unreleasable row was handed to three reviewers a pass for hours.
REVIEW_RETRY_BACKOFF_S = 30.0
REVIEW_RETRY_BACKOFF_MAX_S = 300.0


#: GRPH-3050. The tag `request_review` files an outside item with: a pull request built
#: somewhere else, handed in for review only. Mirrors `items.OUTSIDE_TAG` on the server.
OUTSIDE_TAG = "outside-review"


def outside_item(row: object) -> bool:
    """Was this row built somewhere else (GRPH-P149)? Read from the tags the row already
    carries, so telling one apart costs no call. `gbfleet` never rebases its branch, pushes
    to it, marks its pull request ready or merges it, whatever the drain's merge setting:
    its owner merges it. A `--prd`, `--line` or `--drain` run leaves it to the review watcher."""
    if not isinstance(row, dict):
        return False
    return OUTSIDE_TAG in (row.get("tags") or [])


def drop_outside(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """`(rows built here, outside rows)`, in their order."""
    return ([r for r in rows if not outside_item(r)], [r for r in rows if outside_item(r)])


#: A review hold whose item has left `review` (a bounce sends it to `next`): it holds nothing.
HOLD_GONE = "gone"
#: A review hold whose item is in review with no live reviewer and no review claim. Its areas
#: stay occupied, but nobody is working it: the wait is for a reviewer the review branch
#: staffs, not contention on another agent.
HOLD_UNSTAFFED = "unstaffed"
#: A review hold whose item the server withholds from EVERY reviewer for a stated reason (an
#: unfinished dependency, GRPH-2426). No reviewer can move it until that reason changes, so
#: its occupation is lifted for builders: on GBC-P24 the held row's dependency was itself
#: work its hold kept from being built.
HOLD_WITHHELD = "withheld"

#: Reported once per change, not every poll (the GRPH-817 rule).
_stale_holds = _Repeats()

#: The caller did not pass a row. Distinct from None, which is a batch that was read and
#: does not contain this item: that stays held and does not fall through to one
#: `get_item_details` per missing id (GRPH-2639). That fallback is the loop this exists
#: to remove.
_UNREAD_ROW = object()


class ReviewBlockers:
    """`blocked_by` for the rows in review, read at most once and only if a row needs it.

    `review_refusal` needs the unfinished dependencies of a row nobody is reviewing. They
    used to come with the row's brief, which builds the whole measured matrix for one list
    (GRPH-2791). One `search_items(hold=true)` page carries the same list for every review
    row. A server that does not answer that page, or leaves a row out of it, is asked for
    that row's brief: a list nobody read is not "no blockers", and reading it as that starts
    a reviewer the server will refuse (GRPH-2426).
    """

    def __init__(self, planner: Graphban) -> None:
        self._planner = planner
        self._rows: dict[str, dict] | None = None

    def _page(self) -> dict[str, dict]:
        if self._rows is None:
            try:
                got = self._planner.call(
                    "search_items", status="review", hold=True, limit=10_000)
            except (ToolFailed, NotPermitted, ServerUnreachable):
                got = None
            self._rows = {
                str(r["id"]): r for r in (got or {}).get("results") or []
                if isinstance(r, dict) and r.get("id") and isinstance(r.get("blocked_by"), list)}
        return self._rows

    def onto(self, row: object) -> object:
        """`row` with its `blocked_by`, or `row` itself when nothing would read the list."""
        if not isinstance(row, dict) or str(row.get("status") or "") != "review" \
                or review_held(row) or row.get("review_refused") \
                or "blocked_by" in row or isinstance(row.get("brief"), dict):
            return row
        item = str(row.get("id") or "")
        light = self._page().get(item)
        if light is not None:
            return {**row, "blocked_by": light["blocked_by"]}
        try:
            full = self._planner.call("get_item_details", id=item, include_brief=True)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            return row
        return full if isinstance(full, dict) and full.get("status") else row


def _stale_review_hold(planner: Graphban, hold: dict, row: object = _UNREAD_ROW,
                       blockers: ReviewBlockers | None = None) -> tuple[str, str]:
    """(kind, why) for a review hold no live agent owns, or ("", "") when it is held (GRPH-1832).

    A hold the server names a live reviewer for is held. Otherwise the holding item is read
    again — the hold is the server's answer about a row that may have moved since. One that
    has left `review` is HOLD_GONE; one still in review that nobody has claimed is
    HOLD_UNSTAFFED. A hold that names no item, or whose item cannot be read, stays held:
    unknown is not free.

    `row` is that read when the caller already made it (one `search_items` for a `--line`
    cycle, GRPH-2639). `_UNREAD_ROW` is the old path: one `get_item_details` per hold, which
    the callers that lift a cluster without a batch still use. A batch that simply lacks
    this id passes None and stays held — it does not open the per-item loop.
    """
    if hold.get("live_holder"):
        return "", ""
    item = str(hold.get("by") or "").strip()
    if not item:
        return "", ""
    if row is _UNREAD_ROW:
        try:
            row = planner.call("get_item_details", id=item)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            return "", ""
        row = (blockers or ReviewBlockers(planner)).onto(row)
    if not isinstance(row, dict) or not row.get("status"):
        return "", ""
    status = str(row.get("status"))
    if status != "review":
        return HOLD_GONE, f"{item} is {status}, no longer in review"
    why = review_refusal(row)
    if why:
        return HOLD_WITHHELD, f"{item} is withheld from every reviewer ({why})"
    if not review_held(row):
        return HOLD_UNSTAFFED, f"{item} is in review with no live reviewer and no review claim"
    return "", ""


def _lift_stale_review_holds(planner: Graphban, got, rows: dict | None = None):
    """Re-read every review hold no live agent owns, each cycle (GRPH-1832).

    `rows`, when passed, is the one items read for this cycle (GRPH-2639): id to the light
    hold row. A hold whose id is not in it stays held and is not opened with
    `get_item_details`. Omit `rows` and each hold is still read on its own — the callers
    that lift a cluster they were handed, with no batch, keep that path.

    The supervisor sized its wave off the server's `held_by: ["review"]` and never asked
    whether the review was still there. A reviewer bounced GRPH-1828 to `next`, the cluster
    kept reading `held by no live reviewer`, and 49 cycles logged contention without
    delegating the rebuild. A hold no live agent owns is not a hold:

    - every review hold on a review-only cluster GONE: the cluster is offered like any
      other, with the holder and the siblings its hold stripped back in `items`.
      `_delegate_next` reads each member's own status, so it seeds from fresh rows.
    - every one gone or UNSTAFFED, at least one unstaffed: still held (the review row
      occupies its areas, and the review branch staffs it), but flagged
      `review_unstaffed` so `_wanted_workers` does not report it as contention.

    A cluster held by any reservation other than review is left as the server sent it, and so
    is one whose WITHHELD item keeps siblings on a `hard` hold (GRPH-2841).
    """
    if not isinstance(got, dict):
        return got
    out: list = []
    changed = False
    notes: list[str] = []
    blockers = ReviewBlockers(planner)
    for cluster in got.get("clusters") or []:
        holders = cluster.get("held_by") if isinstance(cluster, dict) else None
        if not holders or set(holders) != {"review"}:
            out.append(cluster)
            continue
        reviews = [h for h in cluster.get("held_because") or []
                   if isinstance(h, dict) and h.get("reserved") == "review"]
        if rows is None:
            read = [_stale_review_hold(planner, h, blockers=blockers) for h in reviews]
        else:
            # A missing id is None, not unread: the batch was the read. Do not call
            # get_item_details once per gap — that is the loop a --line cycle spent
            # ~7.5s on, per hold (GRPH-2639).
            read = [_stale_review_hold(
                planner, h, rows.get(str(h.get("by") or "").strip())) for h in reviews]
        kinds = {k for k, _ in read}
        if not reviews or "" in kinds:
            out.append(cluster)
            continue
        if any(k == HOLD_WITHHELD and h.get("hard") and h.get("held")
               for h, (k, _) in zip(reviews, read)):
            # GRPH-2841. The server holds these siblings on a path git cannot merge, until the
            # item leaves review. That no reviewer may take it now does not end the hold.
            out.append(cluster)
            continue
        notes.extend(w for _, w in read)
        changed = True
        if not kinds <= {HOLD_GONE, HOLD_WITHHELD}:
            out.append({**cluster, "review_unstaffed": True})
            continue
        # GRPH-2426. A WITHHELD holder is still in review: it is not build work, so it leaves
        # `items` and only the siblings its hold stripped come back.
        withheld_ids = {str(h.get("by")) for h, (k, _) in zip(reviews, read)
                        if k == HOLD_WITHHELD}
        items = [i for i in cluster.get("items") or [] if str(i) not in withheld_ids]
        for h, (kind, _) in zip(reviews, read):
            keys = [*(h.get("held") or [])]
            if kind == HOLD_GONE:
                keys.insert(0, h.get("by"))
            for key in keys:
                if key and str(key) not in items and str(key) not in withheld_ids:
                    items.append(str(key))
        if not items:
            # Only the withheld row was in it: nothing to build, and nothing held.
            continue
        freed = {k: v for k, v in cluster.items() if k not in ("held_by", "free_in")}
        freed["items"] = items
        freed["held_because"] = [h for h in cluster.get("held_because") or []
                                 if h not in reviews]
        out.append(freed)
    if notes and _stale_holds.changed("; ".join(sorted(notes))):
        observe.emit("review_hold_stale", detail="review hold not held: " + "; ".join(notes))
    elif not notes:
        _stale_holds.clear()
    return {**got, "clusters": out} if changed else got


def _review_waits_on_live(wave: Wave, unheld: list, live: list, *,
                          review_spawned: list | tuple = (), gate: str | None = None,
                          can_take=None) -> list[str]:
    """Name what an unheld review row is waiting on (GRPH-1349, GRPH-1387). Logged once per
    row and reason, so a ten-minute wait is one line.

    `can_take(child, row)` (GRPH-3540) says whether that reviewer's seat can take the row; a
    row is never said to wait on a reviewer whose seat is scoped to another PRD or line.

    Since GRPH-1374 a live builder does not hold a review spawn, so only two things do, and
    only those are named: a review spawn of ours that has not claimed yet ("reviewer pid N
    not yet claimed"), and the memory gate (`gate`, its reason). A child that is reviewing
    the row, or that built it and is still finishing, is never what the row waits on.
    """
    out: list[str] = []

    def _say(rid: str, line: str, pid, item: str) -> None:
        out.append(line)
        if line not in wave.review_waits:
            wave.review_waits.append(line)
            observe.emit("review_waits_on_live_child", review=rid,
                         pid=pid, item=item, gate=gate or "")

    live = [c for c in live if not _exited(c)]
    for row in unheld:
        rid = str(row["id"])
        named = False
        for child in live:
            if child not in review_spawned or _child_touches(child, rid):
                continue
            if can_take is not None and not can_take(child, row):
                continue
            if _has_claimed(child):
                continue
            pid = getattr(getattr(child, "process", None), "pid", None)
            _say(rid, f"{rid}: review waits on reviewer pid {pid} not yet claimed",
                 pid, "no item yet")
            named = True
        if gate and not named:
            _say(rid, f"{rid}: review waits on the memory gate ({gate})", None, "")
    return out


def _review_busy(live: list, review_spawned: list | tuple) -> bool:
    """A review spawn of ours that has not claimed yet blocks another (GRPH-1374): it has
    not said which rows it is taking, so a second would stack reviewers on the same rows.

    One that HAS claimed does not (GRPH-1413). It holds its rows, `review_held` keeps them
    out of the next spawn's reach, and the rows nobody holds should not wait the 15-30
    minutes its review takes. The memory gate and child cap still apply to every spawn.
    """
    return any(c in review_spawned and not _has_claimed(c) and not _exited(c) for c in live)


def _exited(child) -> bool:
    """Polled now: the child's process has exited (GRPH-2494). `live` is read at the top of
    a pass and the review branch runs many server reads later, so a reviewer that died in
    between, or one adopted as a zombie, must not hold the rows it never claimed. The next
    pass's `finished` reaps it and records its outcome."""
    poll = getattr(getattr(child, "process", None), "poll", None)
    return callable(poll) and poll() is not None


def _has_claimed(child) -> bool:
    """A reviewer's claims are `review_items`; `held_items` is build leases only, which a
    review-only seat never has (GRPH-1413 bounce). A builder's `held_items` still counts."""
    return any(i for i in (list(getattr(child, "review_items", None) or [])
                           + list(getattr(child, "held_items", None) or [])))


def _child_touches(child, item_id: str) -> bool:
    """Whether `child` holds, held, or was bound to `item_id`: its reviewer or its builder."""
    seen = list(getattr(child, "held_items", None) or [])
    seen += list(getattr(child, "ever_held", None) or [])
    got = getattr(child, "assigned", None)
    if isinstance(got, dict) and got.get("item"):
        seen.append(got["item"])
    return item_id in {str(i) for i in seen if i}


#: How often a running wave re-asks whether a held item's dependency has merged. The check is
#: a `related_work` read and, for an unmerged commit, one `gh pr view` per held item.
HOLD_RECHECK_SECONDS = 60


def _offer_merged_for_review(planner: Graphban, item_id: str, details: dict, base: str) -> bool:
    """Move a git-merged, unsigned item to `review` so the drain staffs a reviewer (GRPH-1408).

    The work is already in `base`, so there is nothing to build — only a review to do,
    against what the base carries. True when the server accepted the move. A refusal is
    reported and False returned, and the caller holds the item as before: a hold is the
    honest fallback, never a silent drop.
    """
    branch = str(details.get("branch") or "").strip()
    where = f" (branch {branch})" if branch else ""
    note = (f"gbfleet: already in {base}{where} but unsigned — offered for review against the "
            f"merge in {base}, not rebuilt (GRPH-1408)")
    try:
        planner.call("update_item", id=item_id, status="review",
                     evidence=[{"kind": "note", "detail": note}])
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_offer_refused", item=item_id,
                     detail=f"{item_id} is git-merged and unsigned; moving it to review was "
                            f"refused: {exc}")
        return False
    observe.emit("review_offered", item=item_id, detail=note)
    return True


def _exited_build_items(child) -> list[str]:
    """Items a child built or was bound to build. Review claims are not its build work."""
    seen = list(getattr(child, "held_items", None) or [])
    seen += list(getattr(child, "ever_held", None) or [])
    got = getattr(child, "assigned", None)
    if isinstance(got, dict) and got.get("state") == "claimed" and got.get("item"):
        seen.append(got["item"])
    reviews = {str(i) for i in (getattr(child, "review_items", None) or []) if i}
    out: list[str] = []
    for item in seen:
        item = str(item or "")
        if item and item not in reviews and item not in out:
            out.append(item)
    return out


def _track_exits(exited: dict[str, dict], finished: list) -> None:
    """GRPH-1919. Remember what each exited child built, so the drain can settle it.

    A child that exits without its status call leaves its item `in_progress` with nobody
    holding it. Every later poll read that as an empty board and the item sat for hours.
    """
    for child in finished:
        label = f"{child.adapter} pid {child.pid} ({child.agent_id or 'unregistered'})"
        for item in _exited_build_items(child):
            exited.setdefault(item, {"child": label, "branch": str(child.branch or "")})


#: GRPH-3693: `item -> (refusal text, first seen)`. The same refusal for this long goes to a person.
_HANDOFF_REFUSALS: dict[str, tuple[str, float]] = {}
HANDOFF_REFUSAL_LIMIT = 3600.0


def _note_handoff_refusal(planner: Graphban, item: str, said: str, agent_id: str) -> None:
    """Write the server's refusal on the task; after an hour of the same one, block it.

    A new refusal text restarts the hour. The block carries the server's own words, so
    the task shows on Triage instead of only in the drain's log.
    """
    now = time.time()
    prior = _HANDOFF_REFUSALS.get(item)
    if prior is None or prior[0] != said:
        _HANDOFF_REFUSALS[item] = (said, now)
        args: dict = {"id": item, "evidence": [{"kind": "note", "detail": (
            f"gbfleet: moving {item} to review was refused: {said}")}]}
    elif now - prior[1] >= HANDOFF_REFUSAL_LIMIT:
        args = {"id": item, "status": "blocked",
                "blocker": f"needs a person: the move to review was refused for an hour: {said}",
                "evidence": [{"kind": "note", "detail": (
                    f"gbfleet: the move to review was refused for an hour with the same "
                    f"answer, handed to a person: {said}")}]}
    else:
        return
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("exited_handoff_note_refused", item=item,
                     detail=f"{item}: recording the refusal was refused: {exc}")
        return
    if args.get("status") == "blocked":
        _HANDOFF_REFUSALS.pop(item, None)


def _hand_exited_to_review(planner: Graphban, item: str, seen: dict, head: str, url: str,
                           agent_id: str) -> bool:
    """Move an exited child's green item to `review`. False when the server refused."""
    note = (f"gbfleet: child {seen['child']} exited with {item} still in_progress; "
            f"its PR {url} head {head[:12]} carries suite_green, so the drain moved it to "
            "review (GRPH-1919)")
    args: dict = {"id": item, "status": "review",
                  "evidence": [{"kind": "note", "detail": note, "url": url}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("exited_handoff_refused", item=item,
                     detail=f"{item}: moving it to review after {seen['child']} exited was "
                            f"refused: {exc}")
        _note_handoff_refusal(planner, item, str(exc), agent_id)
        return False
    _HANDOFF_REFUSALS.pop(item, None)
    observe.emit("exited_handoff", item=item, commit=head, detail=note)
    return True


def _renew_review_hold(row: dict, repo: Path, base: str) -> bool:
    """Whether this review row keeps occupying its areas for another cycle.

    An empty branch does not: nothing for a reviewer to read, and no PR can be
    opened, so the hold keeps every colliding item out of the pool. Restoring
    `return True` here renews the hold unconditionally and the empty-branch
    test fails.
    """
    if _empty_branch_reason(row, repo, base):
        return False
    return True


def _release_empty_review(planner, row: dict, reason: str, agent_id: str) -> bool:
    """Take an empty-branch review row out of review. False when the write was refused.

    Bounce, unless the builder's evidence says no change was needed: that is a
    planner decision (duplicate or superseded), not another failed attempt.
    Either way the row leaves `review`, so its areas stop being held. The event
    detail names the item and "no commits".
    """
    item = str(row.get("id") or "")
    if not item or planner is None:
        return False
    if listed_row_moved(planner, row):
        # GRPH-3202: listed in review by this pass, and no longer that row on the server
        # (signed off or sent back elsewhere). Not bounced or blocked from the listing.
        return False
    detail = reason if "no commits" in (reason or "").lower() else f"{item}: no commits. {reason}"
    if item not in detail:
        detail = f"{item}: {detail}"
    if _no_change_needed(row):
        args: dict = {
            "id": item,
            "status": "blocked",
            "blocker": f"planner decision: duplicate or superseded — {detail}",
            "evidence": [{"kind": "note", "detail": (
                f"{item}: no commits on its branch; planner decision "
                f"(duplicate or superseded), not a bounce. {reason}"
            )}],
        }
        call = "update_item"
    else:
        args = {"id": item, "reason": detail, "failure_class": "delivery"}
        call = "bounce"
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call(call, **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_empty_branch_unrecorded", item=item,
                     detail=f"{item}: no commits; release refused: {exc}")
        return False
    observe.emit("review_empty_branch", item=item, detail=detail)
    return True


def _release_empty_branches(planner, rows: list[dict], repo: Path, base: str,
                            agent_id: str) -> list[dict]:
    """Drop review rows whose branch has no commits. A refused write stays in review."""
    kept: list[dict] = []
    for row in rows:
        if _renew_review_hold(row, repo, base):
            kept.append(row)
            continue
        reason = _empty_branch_reason(row, repo, base)
        if not _release_empty_review(planner, row, reason, agent_id):
            kept.append(row)
    return kept


def review_held(row: dict) -> bool:
    """Whether somebody is reviewing this row RIGHT NOW (GRPH-1254, GRPH-1290).

    A current server puts a holder in `review_claimed_by` only while `review_claim_holder`
    says the claim is live, and sends `review_claim_lapse` once it is not. Reading the raw
    column as "held" kept a wave idle: `held by review; no expiry reported` while the holder
    was already gone and `claim_review` would have handed the item on.

    An older server sends the raw column and no lapse field. That still reads as held — the
    server has not said otherwise.
    """
    return bool(row.get("review_claimed_by")) and not row.get("review_claim_lapse")


def review_needs_person(row: dict) -> str:
    """The server's reason no agent review can move this row on, or "" (GRPH-1830).

    `review_needs_person` on the row: a blocker is set, or two reviewers said NOT YET on the
    same head and acceptance. `claim_review` withholds it, so spawning a reviewer for it is a
    seat that can only exit. An older server sends nothing, and the row reads as reviewable.

    GRPH-2423: only a person's hold. NOT YETs that only waited on CI (`review_waits_on_ci`,
    see `review_held_for_ci`) and a hold naming a head the row has moved past are not.

    GRPH-2487: a hold that is only the no-progress backstop's own blocker reads as
    `review-no-progress: ...`, not the server's "blocked by a person-only step": nothing on
    the item needs a person's act beyond clearing that blocker. An item that really has a
    person-only step (`human-only`, or an open person wait) keeps the server's wording.
    """
    why = watcher_mod.needs_person(row)
    if why and no_progress_hold(row):
        return f"{REVIEW_NO_PROGRESS}: {' '.join(str(row.get('blocker') or '').split())}"
    return why


#: GRPH-2487. The label on a review row held only by the no-progress backstop's blocker.
REVIEW_NO_PROGRESS = "review-no-progress"
#: The tag that marks an item whose step only a person can take.
HUMAN_ONLY_TAG = "human-only"


def person_only_step(row: dict) -> str:
    """The person-only step this row really has, or "": the `human-only` tag, or an open
    person wait (`wait:decision` unanswered, `wait:merge`, ...)."""
    tags = {str(t).lower() for t in row.get("tags") or []}
    if HUMAN_ONLY_TAG in tags:
        return HUMAN_ONLY_TAG
    return watcher_mod.person_wait(row)


def no_progress_hold(row: dict) -> bool:
    """Whether this row's blocker is the no-progress backstop's own, on an item with no
    person-only step of its own (GRPH-2487)."""
    return (outcome_mod.is_no_progress_blocker(str(row.get("blocker") or ""))
            and not person_only_step(row))


def review_held_for_ci(row: dict) -> bool:
    """Whether the server holds this row only on NOT YETs that waited on CI (GRPH-2423).

    It is still withheld from `claim_review`, so it starts no reviewer; but it waits on CI,
    not a person, and the server releases it when `suite_green` lands on its head.
    """
    return watcher_mod.review_hold(row)[0] == "ci"


#: What a CI-wait hold's wait line carries (GRPH-2423), so a released one can be dropped.
CI_HELD_MARK = "server review hold"


def ci_held_line(row: dict) -> str:
    """Name a pending independent pass separately from a pair of CI-only NOT YETs."""
    if row.get("review_wait"):
        return f"{row.get('id')}: review_waits_on_ci ({CI_HELD_MARK}, {watcher_mod.review_hold(row)[1]})"
    head = watcher_mod.current_head(row)[:12] or "its head"
    return (f"{row.get('id')}: review_waits_on_ci ({CI_HELD_MARK}, its NOT YETs only waited on CI; "
            "withheld from review "
            f"until suite_green lands on {head})")


#: GRPH-2776. Distinct from CI_HELD_MARK so a CI hold and a missing pull request
#: are dropped on their own when the row moves on.
MISSING_PR_MARK = "missing pull request"


def missing_pr_line(row: dict) -> str:
    """The wait line for a review row that has no pull request (GRPH-2776).

    Not a CI wait. Nothing attests ``suite_green`` until a pull request exists,
    and reporting the row as waiting on CI is how GRPH-2768 sat for hours with
    ``pr`` null. The branch is in the line: that is the pull request that is missing.
    """
    branch = str(row.get("branch") or "").strip() or "its branch"
    return (f"{row.get('id')}: review_waits_on_pr ({MISSING_PR_MARK} for {branch}; "
            f"not waiting on CI)")


def _ci_attestations(row: dict) -> list[dict]:
    """The row's CI attestations: a commit, and a `suite_green` or `ci_in_progress`
    predicate. A sign-off receipt is the reviewer's, not CI's."""
    out = []
    for e in row.get("evidence") or []:
        if (not isinstance(e, dict) or e.get("kind") != "attestation"
                or e.get("adapter") == "fleet.sign_off"
                or not str(e.get("commit") or "").strip()):
            continue
        names = {p.get("name") for p in e.get("predicates") or [] if isinstance(p, dict)}
        if names & {"suite_green", "ci_in_progress"}:
            out.append(e)
    return out


def ledger_ci(row: dict, head: str = "", *, repo: Path | None = None,
              branch: str = "") -> tuple[str, str]:
    """`(state, detail)` for the ledger's `suite_green` at the row's head (GRPH-2486).

    `head` is the PR head GitHub named. When GitHub named none, the head asked about
    is the branch tip, else the newest build-outcome note, else `head_commit`
    (GRPH-2581) — not the newest attestation commit. state is:
    - "green": a passing `suite_green` covers the head (one green run is enough);
    - "red": a failing one covers it and none passes; detail is that predicate's detail;
    - "waiting": CI attests this row (some CI attestation is on it) and nothing has
      answered on this head yet, either still running or not started;
    - "": the row carries no CI attestation at all. Nothing here says CI attests this
      repo, so the GitHub rollup alone decides, as before.
    """
    atts = _ci_attestations(row)
    if not atts:
        # GRPH-2871. On a Cursor Origin remote GitHub's rollup is not CI: its green does
        # not attest the head, so the row waits for an attestation the ledger carries.
        from .propose import ORIGIN_HOST, remote_host
        if repo is not None and remote_host(Path(repo)) == ORIGIN_HOST:
            return "waiting", (f"this repository is hosted on Cursor Origin ({ORIGIN_HOST}), "
                               "not GitHub: GitHub's rollup does not attest its head, so it "
                               "waits for an Origin check-run attestation on the ledger")
        return "", ""
    named = (head or "").strip().lower()
    if not named:
        tip = ""
        if repo is not None and branch:
            # Imported at call time: until_merge imports this function at the bottom
            # of its module, so a top-level import here would cycle.
            from .until_merge import _tip
            tip = _tip(repo, branch)
        named = watcher_mod.review_head(row, tip=tip)
    if not named:
        return "waiting", ""
    green, failed = False, ""
    for e in atts:
        if not watcher_mod._covers(e, named):
            continue
        verdict = watcher_mod._suite_verdict(e)
        if verdict is True:
            green = True
        elif verdict is False:
            for p in e.get("predicates") or []:
                if (isinstance(p, dict) and p.get("name") == "suite_green"
                        and p.get("passed") is False):
                    failed = str(p.get("detail") or "") or "failed"
    if green:
        return "green", ""
    if failed:
        return "red", failed
    return "waiting", ""


def head_seen_by_ci(row: dict, head: str) -> bool:
    """Whether a CI attestation on the row covers `head` (GRPH-2581).

    A failed `suite_green` on an earlier commit does not. The gate uses that to
    tell a head CI has not run on from one it is still answering.
    """
    if not (head or "").strip():
        return False
    return any(watcher_mod._covers(e, head) for e in _ci_attestations(row))


def review_hold_withheld(row: dict) -> bool:
    """Whether the server's `review_needs_person` withholds this row from `claim_review`
    right now, whoever it waits on (GRPH-1830). An old head's hold is not counted."""
    return watcher_mod.review_hold(row)[0] in ("person", "ci", "rerun")


def review_held_for_rerun(row: dict) -> bool:
    """Whether this withheld row's newest CI answer is red on killed jobs only (GRPH-3211).

    `claim_review` hands it to nobody, but `_ci_attested` has to see it: that is where the
    killed job gets its one rerun, and where a head red again goes back to its author.
    """
    return watcher_mod.review_hold(row)[0] == "rerun"


def needs_person_line(row: dict) -> str:
    """The wait line for a row waiting on a person: `review-needs-person: <item>: <reason>`."""
    return f"review-needs-person: {row.get('id')}: {review_needs_person(row)[:400]}"


#: `claim_review`'s rule name for a row whose dependency is not done (`WITHHELD_DEPENDENCY`).
REVIEW_REFUSED_DEPENDENCY = "dependencies_open"


#: GRPH-2499. A row `claim_review` refuses every seat on this credential, as not independent
#: of its builder. The pass records `review_refused: <id>: not independent of <author>`.
REVIEW_REFUSED = "review_refused"


def forget_review_reads(memo: dict) -> None:
    """Drop every remembered `review_refusal` read, so the next cycle asks again (GRPH-2499).

    Called when a reviewer exits holding nothing. Its refusal may be the server's answer that
    the read made before it was spawned did not yet carry, and the memo would otherwise let
    the next reviewer start inside HOLD_RECHECK_SECONDS on the old, empty answer.
    """
    memo.clear()


def review_refusal(details: dict) -> str:
    """Why `claim_review` withholds this in-review row from EVERY reviewer, or "" (GRPH-2426).

    Read from the row's `blocked_by` (`ReviewBlockers.onto`), or `brief.blocked_by` on a
    full `get_item_details`: the server's unfinished-dependency read, the same one `claim_review` withholds on
    (`dependencies_open`). On GBC-P24 the drain never asked: GBC-405 depended on GBC-485
    (`backlog`), every reviewer was answered `claimed=false`, and each pass spent all three
    slots on reviewers for it while nine ready items waited. A row somebody is reviewing,
    a row not in review, or a row that does not say, reads as reviewable.
    """
    if not isinstance(details, dict) or str(details.get("status") or "") != "review":
        return ""
    if review_held(details):
        return ""
    # GRPH-2499. The server's answer to "would a review seat on this drain's credential be
    # refused this row as not independent of its builder?". Every reviewer this drain starts
    # is such a seat, so each would call `claim_review` once and exit: GRPH-2408 was handed
    # to eight of them in one pass.
    refused = " ".join(str(details.get("review_refused") or "").split())
    if refused:
        return f"{REVIEW_REFUSED}: {details.get('id') or '(item)'}: {refused}"
    # A full `get_item_details` carries `brief.blocked_by`. The light hold row (GRPH-2639)
    # carries `blocked_by` on the row itself and has no brief. A brief that is present wins,
    # including an empty one: that read looked. A row with no brief and no `blocked_by` key
    # did not look, and is not "no blockers" — it stays reviewable here, so the lift keeps
    # the cluster held (unstaffed) rather than freeing siblings on a field nobody sent.
    brief = details.get("brief")
    if isinstance(brief, dict):
        src = brief.get("blocked_by") or []
    elif "blocked_by" in details:
        src = details.get("blocked_by") or []
    else:
        src = []
    deps = [str(d).strip() for d in src if str(d or "").strip()]
    if deps:
        return (f"{REVIEW_REFUSED_DEPENDENCY}: depends on {', '.join(deps)}, which "
                f"{'is' if len(deps) == 1 else 'are'} not done")
    return ""


def withheld_line(item: str, why: str) -> str:
    """The wait line for a review row the server withholds: `<item>: review withheld (...)`.

    Starts with the id, so `drain_outcome` names it as that item's reason in a notice."""
    return f"{item}: review withheld by the server ({why[:400]})"


#: Reported once per change of reason, not every poll (the GRPH-817 rule).
_refusals_said = _Repeats()


def _review_refused_rows(planner: Graphban, rows: list[dict],
                         memo: dict[str, tuple[str, float]],
                         *, now: Callable[[], float] = time.monotonic) -> dict[str, str]:
    """`{id: reason}` for the review rows `claim_review` withholds from every reviewer.

    Each row is read once, then again every HOLD_RECHECK_SECONDS: the reason is recorded
    with when it was read, and a recorded row gets no reviewer until a re-read finds the
    reason gone or changed. A row somebody holds is not read. A read that fails keeps the
    last answer; with none, the row is reviewable, as it was before this check.
    """
    out: dict[str, str] = {}
    t = now()
    present = set()
    blockers = ReviewBlockers(planner)
    for row in rows:
        rid = str(row.get("id") or "")
        if not rid or review_held(row):
            continue
        present.add(rid)
        known = memo.get(rid)
        if known is not None and t - known[1] < HOLD_RECHECK_SECONDS:
            why = known[0]
        else:
            try:
                details = planner.call("get_item_details", id=rid)
            except (ToolFailed, NotPermitted, ServerUnreachable):
                details = None
            if isinstance(details, dict):
                why = review_refusal(blockers.onto(details))
                memo[rid] = (why, t)
            else:
                why = known[0] if known is not None else ""
        if why:
            out[rid] = why
    for gone in [k for k in memo if k not in present]:
        memo.pop(gone, None)
    key = "; ".join(f"{k}={v}" for k, v in sorted(out.items()))
    if out and _refusals_said.changed(key):
        observe.emit("review_withheld", detail="no reviewer for: " + "; ".join(
            f"{k} ({v})" for k, v in sorted(out.items())))
    elif not out:
        _refusals_said.clear()
    return out


def review_retry_backoff(fails: int) -> float:
    """Seconds before the next reviewer after `fails` reviewers exited holding nothing."""
    if fails <= 0:
        return 0.0
    return min(REVIEW_RETRY_BACKOFF_S * 2 ** (fails - 1), REVIEW_RETRY_BACKOFF_MAX_S)


def _review_rows(planner: Graphban) -> list[dict]:
    """Raises on a failed read. An empty list means looked and found none."""
    payload = planner.call("search_items", status="review", fields="full", limit=10_000)
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ToolFailed("search_items", "error", "review listing carried no results list")
    return [r for r in rows if isinstance(r, dict) and r.get("id")]


def _review_ref(repo: Path, branch: str) -> str:
    """The ref that holds `branch` here, fetched from origin when only origin has it."""
    for ref in (branch, f"origin/{branch}"):
        if _sha(repo, ref):
            return ref
    _g(repo, "fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    return f"origin/{branch}" if _sha(repo, f"origin/{branch}") else ""


def propose_unlinked_reviews(planner: Graphban, wave: Wave, rows: list[dict], repo: Path,
                             base: str, live: list, logged: set, waits: list[str], *,
                             agent_id: str = "") -> set[str]:
    """Open the PR for every review row that has none and no child building it (GRPH-3527).

    A PR was proposed when its builder was reaped, or just before a reviewer was spawned.
    A branch held for undeclared files and declared after its builder exited passed neither:
    a run with ready work, or at its child limit, never reached the second. This reads only
    the row and the repository, so a new run sees it too.

    Returns the ids for which nothing may be opened now, each named in the log with why.

    An earlier refusal that is not `pr_missing` does not skip the open. That shortcut
    decides whether a reviewer may still be spawned; it is not a reason to leave this
    row with no PR. A failed open is named here the same way as any other.
    """
    from . import propose
    from . import touchpoints as tp_mod
    from .supervisor import (
        _declared_now, _hold_undeclared, _undeclared_mode, _undeclared_on, _warn_undeclared)
    from .until_merge import _forge_remote, _note_pr_wait, _pr_opened, _recorded_pr_url

    blocked: set[str] = set()
    ready: list[dict] = []
    for row in rows:
        item = str(row.get("id") or "")
        branch = str(row.get("branch") or "")
        if not item or _recorded_pr_url(row) or _live_on(live, item, branch):
            continue

        def _say(why: str, *, block: bool = True) -> None:
            _note_pr_wait(logged, item, why)
            if block:
                blocked.add(item)

        if not branch:
            _say("in review with no PR and no branch recorded", block=False)
            continue
        if not base or not _forge_remote(repo):
            _say(f"no PR can be opened for {branch}: no base branch or no origin remote",
                 block=False)
            continue
        if not propose.on_gitlab(repo) and not propose.find():
            _say(f"no PR can be opened for {branch}: gh is not installed", block=False)
            continue
        ref = _review_ref(repo, branch)
        if not ref:
            _say(f"no PR opened: branch {branch} is not in this clone or on origin")
            continue
        head = _sha(repo, ref)
        prior, unread = propose.lookup_pr(repo, branch, head, base)
        if unread:
            _say(f"no PR opened for {branch}: the forge could not be asked whether one "
                 f"exists ({unread})")
            continue
        state = str(prior.get("state") or "")
        if state == "CLOSED" or (
                state == "MERGED" and not _same_head(str(prior.get("head") or head), head)):
            _say(f"no PR opened: {branch} already has a {state.lower()} PR "
                 f"#{prior.get('number')} ({prior.get('url')})")
            continue
        if wt_mod.is_salvage_subject(propose.subject(repo, ref, base)):
            _say(f"no PR opened: the tip of {branch} is a salvage commit")
            continue

        # The declaration of every item sharing the branch, read as it stands now.
        items = [str(r.get("id")) for r in rows if str(r.get("branch") or "") == branch]
        declared: list[str] = []
        unreadable = ""
        for other in rows:
            if str(other.get("id")) not in items:
                continue
            now, why = _declared_now(planner, str(other.get("id")))
            if now is None and "touchpoints" in other:
                now = list(other.get("touchpoints") or [])
            if now is None:
                unreadable = why
                break
            declared += now
        if unreadable:
            _say(f"no PR opened for {branch}: its declared files could not be read "
                 f"({unreadable})")
            continue
        refused_key = ("undeclared_refused", branch, head, tuple(sorted(declared)))
        if refused_key in logged:
            blocked.add(item)
            continue
        if declared:
            try:
                measured = tp_mod.measure(
                    wt_mod.Worktree(path=repo, branch=ref, repo=repo, base=base))
            except (ValueError, OSError) as exc:
                _say(f"no PR opened for {branch}: changed files not measured ({exc})")
                continue
            wave.undeclared.pop(branch, None)
            missing = _undeclared_on(
                wave, planner, SimpleNamespace(branch=branch, worktree=None), branch,
                measured, declared, items)
            if missing and _undeclared_mode(planner) != "warn":
                _hold_undeclared(wave, planner, items, branch, missing, in_review=set(items))
                if branch in wave.undeclared_hold_refused:
                    logged.add(refused_key)
                _say(f"no PR opened: {branch} changed undeclared file(s): "
                     f"{', '.join(missing[:8])}")
                continue
            if missing:
                _warn_undeclared(wave, planner, items, branch)
        ready.append(row)

    if ready:
        kept = _return_unfinished_blocks(planner, ready, repo, waits, agent_id)
        blocked |= {str(r.get("id")) for r in ready} - {str(r.get("id")) for r in kept}
        _, waiting = _pr_opened(
            kept, repo, base, logged, planner=planner, agent_id=agent_id,
            eligibility_shortcut=False)
        blocked |= {str(r.get("id")) for r in waiting}
    return blocked


def _return_unfinished_blocks(planner: Graphban, rows: list[dict], repo: Path,
                              waits: list[str], agent_id: str = "") -> list[dict]:
    """`rows` without the blocks that are not finished, which go back to `next` (GRPH-2839).

    The supervisor holds a block its own child moved to review too early. A row whose child
    is gone, or that another host built, reaches the drain with no such check, and the next
    step here opens its PR. A branch that cannot be read is left in: nothing says it is
    unfinished, and the review path already names an unreadable branch. A bounce, not the
    supervisor's `block_held`: the server takes that only for an item this wave seated, and
    this row may be another host's. It is a delivery bounce, not a verdict. One the server
    refused is added to `waits`: the row is still in review and nobody is staffed for it.
    """
    kept = []
    for row in rows:
        item, branch = str(row.get("id") or ""), str(row.get("branch") or "").strip()
        why = ""
        if not branch:
            kept.append(row)
            continue
        try:
            block = block_mod.block_of(row)
            if block is not None:
                ref = wt_mod.branch_ref(repo, branch)
                if block_mod.done_pieces(repo, item, block, ref) is not None:
                    why = block_mod.unfinished_reason(repo, item, block, ref)
        except block_mod.BlockUnreadable as exc:
            why = f"{item}'s block record cannot be read ({exc})"
        except wt_mod.GitError as exc:
            observe.emit("block_unread", item=item, branch=branch,
                         detail=f"{item}: its block's finished pieces were not read: {exc}")
        if not why:
            kept.append(row)
            continue
        if listed_row_moved(planner, row):
            # GRPH-3202: the item changed after this pass listed it. Not sent back from
            # that row; it stays in for this pass and is listed again by the next.
            kept.append(row)
            continue
        args = {"id": item, "reason": why, "failure_class": "delivery"}
        if agent_id:
            args["agent_id"] = agent_id
        try:
            planner.call("bounce", **args)
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            observe.emit("block_hold_refused", item=item, branch=branch,
                         detail=f"{item}: {why}; sending it back was refused: {exc}")
            if why not in waits:
                waits.append(why)
            continue
        observe.emit("block_held", item=item, branch=branch, detail=why)
    return kept


def _staff_every_row(planner: Graphban) -> bool:
    """Whether `review.staff_every_row` is effectively on (GRPH-1273). Read each cycle from the
    server's S2a resolution. A server that does not answer, or does not know the rule, is off:
    the narrower scope is the one this loop always had."""
    try:
        got = planner.call("get_rule_toggles")
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return False
    for t in (got or {}).get("toggles") or []:
        if t.get("rule_id") == STAFF_EVERY_ROW:
            if t.get("state") == "observing":
                # GRPH-1778: observing, not applied. Staffing widens to rows this wave did not
                # cut, which the observations route cannot record, so the rules read says
                # UNMEASURED for it, never 0.
                return False
            on = t.get("on")
            return bool(on.get("value") if isinstance(on, dict) else on)
    return False


# ---- GRPH-2842: rebase the siblings of an item that merged ----------------------------------
#
# An item in review no longer stops a sibling that shares its files from being built
# (GRPH-2841). When the reviewed item merges first, every open sibling branch that shares a
# file with it is rebased onto the new trunk by this drain, before its next CI run.
#
# Owner decisions (2026-12-23) this follows:
# - Never over a live worktree. A sibling with a live child is left to that child, which
#   brings its own branch up to date before its next push.
# - Only in this drain's own repo, pushed with `--force-with-lease` against the head the
#   drain last recorded. A remote that moved is named and left alone.
# - Clean is git replaying every commit with no conflict. Nothing else is checked: logical
#   breakage is `suite_green` on the new head, which merging already requires.
# - A conflict is not pushed. The branch stays at its last good head and the item goes to a
#   child, at its own tier, with the files, the hunks and both items' acceptance. A conflict
#   already handed off at the same head is not handed off again: that is the retry loop the
#   PRD rules out.

#: Statuses whose branch is still open. A `done` row merges on its own head.
SIBLING_STATUSES = ("review", "in_progress", "next")
#: Outcomes of one sibling's rebase.
REBASE_CLEAN = "clean"
REBASE_CURRENT = "current"
REBASE_CONFLICT = "conflict"
REBASE_HANDED = "handed_off"
REBASE_MOVED = "moved"
REBASE_LIVE = "live"
REBASE_FAILED = "failed"
#: Hunks quoted in the handoff, so one huge conflict does not fill the item's evidence.
HUNK_CAP = 6000
#: The marker a handoff note carries, so a later pass (or a restarted drain) sees it.
REBASE_CONFLICT_MARK = "gbfleet: rebase conflict"
#: The marker of the note a rebase that could not be attempted or pushed leaves on the item.
REBASE_FAILED_MARK = "gbfleet: rebase not done"
#: Before the full sha a conflict handoff started from (GRPH-2843).
PRE_REBASE_MARK = "Pre-rebase head: "


@dataclass
class RebaseState:
    """What one drain run remembers about the sibling rebases it has made.

    Held by the loop across ticks. A row is read from the server once per pass and its notes
    can be older than what this run did a moment ago, so what this run did is kept here.
    """

    #: Merged items whose siblings were all read. A branch cut later already carries the merge.
    read: set = field(default_factory=set)
    #: `(merged, sibling)` pairs that are settled: rebased, handed off, or left on purpose.
    acted: set = field(default_factory=set)
    #: `(merged, sibling)` pairs whose rebase failed. They are tried again on the next pass.
    retry: set = field(default_factory=set)
    #: `(merged, sibling, head)` failures already noted on the item, so a retry that fails
    #: the same way does not write the note again.
    noted: set = field(default_factory=set)
    #: Branch to the head this run last pushed to it. A branch standing there was moved by
    #: this drain, whatever the row's older `gbfleet: head is` note says.
    pushed: dict = field(default_factory=dict)
    #: `(merged, sibling)` to the `OwedWrite` the server did not take. Such a pair is not
    #: settled: `settle_owed` makes the write again on every pass until it is taken, or
    #: until the branch or the item has moved past it.
    owed: dict = field(default_factory=dict)
    #: `(item, detail)` refusals already in the drain log, so a write refused the same way
    #: on every pass is logged once.
    said: set = field(default_factory=set)


@dataclass(frozen=True)
class SiblingRebase:
    """What became of rebasing one sibling branch after `merged` landed."""

    item: str
    branch: str
    merged: str
    outcome: str
    #: The head the drain recorded before the rebase (the lease), and the head after it.
    old: str = ""
    head: str = ""
    #: Files both the merged item and this branch changed: why it is a sibling.
    shared: tuple[str, ...] = ()
    #: Files the replay could not reconcile, and their hunks.
    files: tuple[str, ...] = ()
    hunks: str = ""
    reason: str = ""


@dataclass(frozen=True)
class OwedWrite:
    """The item write a clean or conflicted rebase still owes, and the rows it is made from."""

    got: SiblingRebase
    row: dict
    #: The merged item, or None when it could not be read either.
    merged_row: dict | None = None


def _g(cwd: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          env=env)


def _sha(cwd: Path, ref: str) -> str:
    got = _g(cwd, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    return (got.stdout or "").strip() if got.returncode == 0 else ""


def _names(proc: subprocess.CompletedProcess) -> list[str]:
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]


def _same_head(a: str, b: str) -> bool:
    left, right = (a or "").lower(), (b or "").lower()
    return bool(left and right) and (left.startswith(right) or right.startswith(left))


def merged_files(repo: Path, commit: str) -> list[str]:
    """Files the merge commit `commit` changed against its first parent. [] when unread."""
    if not commit:
        return []
    return _names(_g(repo, "diff", "--name-only", f"{commit}^1", commit))


def branch_files(repo: Path, head: str, base: str) -> list[str]:
    """Files `head` changed since it left `base`. [] when unread."""
    if not head or not base:
        return []
    return _names(_g(repo, "diff", "--name-only", f"{base}...{head}"))


def recorded_head(row: dict, fetched: str) -> str:
    """The head the drain last recorded for `row`: its latest `gbfleet: head is` note.

    A row with no note has only the tip just fetched, which is what a push replaces.
    """
    noted = _noted_heads(row)
    return noted[-1] if noted else fetched


_ACCEPTANCE_WORD = r"acceptance(?:[ \t]+criteria)?(?:[ \t]*\([^)\n]{1,60}\))?"
#: The line that opens an item's acceptance, in the shapes the server's sign-off gate reads.
#: The first one found is used: a heading, a bold or colon label, then a `Tests` heading.
_ACCEPTANCE_AT = tuple(re.compile(shape, re.IGNORECASE | re.MULTILINE) for shape in (
    rf"^[ \t]*#{{2,6}}[ \t]*[*_]*{_ACCEPTANCE_WORD}[*_]*[ \t]*[:.]?[*_]*",
    rf"^[ \t]*(?:[*_]+{_ACCEPTANCE_WORD}[ \t]*[:.]?[*_]+[ \t]*[:.]?"
    rf"|{_ACCEPTANCE_WORD}[ \t]*[:.])",
    r"^[ \t]*#{2,6}[ \t]*tests[ \t]*:?[ \t]*$",
))
#: What the handoff says of an item whose full record has no acceptance, and of one whose
#: full record could not be read. The second is not the first (GRPH-3216).
ACCEPTANCE_NONE = "(none written)"
ACCEPTANCE_UNREAD = ("(not read: the item could not be read in full. Read it with "
                     "`get_item_details` before resolving the conflict)")


def acceptance_of(row: dict) -> str:
    """The acceptance block of an item's description, or "" when it has none."""
    text = str((row or {}).get("description") or "")
    found = next((m for m in (shape.search(text) for shape in _ACCEPTANCE_AT) if m), None)
    if not found:
        return ""
    rest = text[found.end():]
    for stop in ("\n## ", "\n---"):
        cut = rest.find(stop)
        if cut >= 0:
            rest = rest[:cut]
    return rest.strip()


def _acceptance_said(full: dict | None) -> str:
    """An item's acceptance as the handoff prints it. `full` is its `get_item_details`
    answer. No answer, or one with no `description` (a listing row has none), was not read."""
    if not full or "description" not in full:
        return ACCEPTANCE_UNREAD
    return acceptance_of(full) or ACCEPTANCE_NONE


def _live_on(live: list, item: str, branch: str) -> bool:
    """A live child is BUILDING on this sibling: its worktree is the branch, or it holds the
    item's build lease. A live reviewer is not one: a sibling in review is rebased."""
    for child in live or []:
        if _exited(child):
            continue
        if branch and getattr(child, "branch", None) == branch:
            return True
        if item in {str(i) for i in (getattr(child, "held_items", None) or []) if i}:
            return True
    return False


def _merges_hold_changes(repo: Path, onto: str, head: str) -> bool:
    """True when a merge commit `head` has and `onto` has not differs from what git makes
    of that merge on its own: a resolution, or an edit, that a replay drops. Merge commits
    that could not be read are taken to hold one."""
    merges = _g(repo, "rev-list", "--merges", f"{onto}..{head}")
    if merges.returncode == 0 and not (merges.stdout or "").strip():
        return False
    made = _g(repo, "log", "--merges", "--remerge-diff", "--format=", f"{onto}..{head}")
    return made.returncode != 0 or bool((made.stdout or "").strip())


#: `git rerere` off for the replay and the merge (`worktree.NO_RERERE`).
_NO_RERERE = wt_mod.NO_RERERE


def _merge_trunk(tree: Path, branch: str, onto: str, onto_sha: str, lease: str,
                 env: dict) -> tuple[tuple[str, ...], str, str]:
    """Merge the trunk into `lease` in the detached `tree`: `(files, hunks, failure)`.

    All empty when the merge is clean, and `HEAD` is then the merge commit. `files` are the
    conflicting ones. `--no-verify`: the repository's own hooks are not run on it.
    """
    back = _g(tree, "checkout", "-q", "-f", "--detach", lease)
    if back.returncode != 0:
        return (), "", f"could not return to {lease[:12]} to merge {onto}"
    proc = _g(tree, *_NO_RERERE, "merge", "--no-ff", "--no-edit", "--no-verify", "-m",
              f"Merge {onto} into {branch}", onto_sha, env=env)
    if proc.returncode == 0:
        return (), "", ""
    files = tuple(_names(_g(tree, "diff", "--name-only", "--diff-filter=U")))
    hunks = (_g(tree, "diff").stdout or "")[:HUNK_CAP] if files else ""
    _g(tree, "merge", "--abort")
    if files:
        return files, hunks, ""
    said = (proc.stderr or proc.stdout or "no reason given").strip()[:200]
    return (), "", f"merging {onto} failed: {said}"


def rebase_branch(repo: Path, branch: str, onto: str, lease: str, *,
                  remote: str = "origin") -> tuple[str, str, tuple[str, ...], str, str]:
    """Bring `lease` (the recorded head of `branch`) up to date with `onto` and push it.

    Returns `(outcome, head, conflicting files, hunks, reason)`. The work runs in a
    detached worktree of `repo`, so no checkout anybody holds is touched.

    The branch is replayed onto `onto`. `git rebase` drops merge commits, so a conflict a
    child resolved by merging the trunk conflicts again on every replay, and a change made
    only in a merge commit is lost by a replay that reports no conflict (GRPH-3216). In
    either case `onto` is merged into `lease` instead, and a clean merge is what is pushed:
    `reason` then says so. Its tree is what `propose.replays_clean` computes for `lease` on
    that trunk, so a sign-off carries over by the same test as for a clean replay.

    A merge that conflicts too aborts and pushes nothing: the branch stays at `lease`. The
    files and hunks returned are then the merge's, so a conflict the branch has already
    resolved is not named. The push is `--force-with-lease` against `lease`, for a merge as
    well, where it is also a fast-forward; a remote that is no longer there refuses it and
    the branch is named as moved. A local branch of that name still at `lease`, checked out
    nowhere, follows the push.
    """
    import shutil
    import tempfile

    repo = Path(repo)
    onto_sha = _sha(repo, onto)
    if not onto_sha or not lease:
        return REBASE_FAILED, "", (), "", f"could not resolve {onto} or the head of {branch}"
    if _g(repo, "merge-base", "--is-ancestor", onto_sha, lease).returncode == 0:
        return REBASE_CURRENT, lease, (), "", f"{branch} already contains {onto}"
    tmp = Path(tempfile.mkdtemp(prefix="gbfleet-sibling-rebase-"))
    tree = tmp / "tree"
    added = _g(repo, "worktree", "add", "-q", "--detach", str(tree), lease)
    if added.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        why = (added.stderr or added.stdout or "").strip()[:200]
        return REBASE_FAILED, "", (), "", f"could not check out {lease[:12]} ({why})"
    env = wt_mod._identity_env(tree)
    env["GIT_EDITOR"] = "true"
    env["GIT_SEQUENCE_EDITOR"] = "true"
    try:
        proc = _g(tree, *_NO_RERERE, "rebase", onto_sha, env=env)
        unfit = ""
        if proc.returncode != 0:
            files = _names(_g(tree, "diff", "--name-only", "--diff-filter=U"))
            _g(tree, "rebase", "--abort")
            if not files:
                why = (proc.stderr or proc.stdout or "rebase failed").strip()[:200]
                return REBASE_FAILED, "", (), "", why
            unfit = f"rebase onto {onto} conflicts in {', '.join(files[:5])}"
        elif _merges_hold_changes(repo, onto_sha, lease):
            unfit = f"rebase onto {onto} drops changes made in {branch}'s merge commits"
        if unfit:
            files, hunks, why = _merge_trunk(tree, branch, onto, onto_sha, lease, env)
            if files:
                return (REBASE_CONFLICT, lease, files, hunks,
                        f"{unfit}; merging {onto} conflicts in {', '.join(files[:5])}")
            if why:
                return REBASE_FAILED, "", (), "", f"{unfit}; {why}"
        head = _sha(tree, "HEAD")
        if not head:
            return REBASE_FAILED, "", (), "", "rebase finished but its head could not be read"
        ref = f"refs/heads/{branch}"
        pushed = _g(repo, "push", "-q", f"--force-with-lease={ref}:{lease}", remote,
                    f"{head}:{ref}")
        if pushed.returncode != 0:
            text = (pushed.stderr or pushed.stdout or "").strip()
            # Asked of the remote, not read off git's wording: a hook or a protected branch
            # also says "rejected", and that is a refusal, not somebody else's push.
            there = _g(repo, "ls-remote", remote, ref)
            tip = (there.stdout or "").split()[0] if (there.stdout or "").strip() else ""
            if there.returncode == 0 and not _same_head(tip, lease):
                return (REBASE_MOVED, lease, (), "",
                        f"{remote}/{branch} is no longer at {lease[:12]}; moved by someone "
                        "else, not pushed")
            return REBASE_FAILED, "", (), "", f"push refused: {text[:200]}"
        if _sha(repo, ref) == lease and wt_mod._checkout_of(repo, branch) is None:
            _g(repo, "update-ref", ref, head, lease)
        _g(repo, "update-ref", f"refs/remotes/{remote}/{branch}", head)
        return (REBASE_CLEAN, head, (), "",
                f"{unfit}; {onto} merged into the branch with no conflict" if unfit else "")
    finally:
        _g(repo, "worktree", "remove", "--force", str(tree))
        shutil.rmtree(tmp, ignore_errors=True)


def _handed_off(row: dict, merged: str, lease: str) -> bool:
    """True when this drain already handed this conflict, at this head, to a child."""
    want = f"{REBASE_CONFLICT_MARK} after {merged} merged"
    for entry in row.get("evidence") or []:
        detail = str(entry.get("detail") or "") if isinstance(entry, dict) else ""
        if want in detail and lease[:12] in detail:
            return True
    return False


def conflict_handoff(full: dict | None, merged_full: dict | None, got: SiblingRebase,
                     base: str) -> str:
    """The note a resolving child reads: files, hunks and both items' intent.

    `full` and `merged_full` are the two items as `get_item_details` gives them, or None
    for one that could not be read. A listing row does not stand in for either.
    """
    item, merged = got.item, got.merged
    lines = [
        f"{REBASE_CONFLICT_MARK} after {merged} merged: {item}'s branch {got.branch} at "
        f"{got.old[:12]} does not replay onto {base}, and merging {base} into it conflicts "
        "too. The branch was left at that head, its last good one, and nothing was pushed.",
        f"Conflicting files: {', '.join(got.files) or 'none named'}.",
        # GRPH-2843. In full: the recheck of the resolved head is computed against it.
        f"{PRE_REBASE_MARK}{got.old}.",
        "To the child resolving it: start from that head, bring it up to date with the trunk "
        "keeping both sides' intent, and push. If it already holds a merge of the trunk, "
        "merge again: a rebase drops what that commit resolved. If it cannot be resolved, say why in your evidence, "
        "name the conflicting files and hunks, leave your partial attempt on a salvage "
        "branch and link it, and move the item to `next`.",
        f"{item}'s acceptance:\n{_acceptance_said(full)}",
        f"{merged}'s acceptance:\n{_acceptance_said(merged_full)}",
    ]
    if got.hunks:
        lines.append("Conflicting hunks:\n" + got.hunks)
    return "\n\n".join(lines)


def _say_unrecorded(got: SiblingRebase, detail: str, said: set | None) -> None:
    """Log a refused item write, once per distinct refusal when `said` is given."""
    if said is not None:
        if (got.item, detail) in said:
            return
        said.add((got.item, detail))
    observe.emit("sibling_rebase_unrecorded", item=got.item, branch=got.branch, detail=detail)


def _hand_to_child(planner: Graphban, full: dict | None, merged_full: dict | None,
                   got: SiblingRebase, base: str, agent_id: str,
                   said: set | None = None) -> bool:
    """Put the conflicted sibling in `next` with the handoff, for a child at its tier.

    `next` is what the drain spawns from, and the next build of this item is seated at the
    tier its last attempt ran at (the brief's `previous`). Its branch is still the last good
    head, so that child starts there, reads this note and brings it up to date first.
    `full` and `merged_full` are as `conflict_handoff` takes them.
    """
    args: dict = {"id": got.item, "status": "next",
                  "evidence": [{"kind": "note",
                                "detail": conflict_handoff(full, merged_full, got, base)}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        _say_unrecorded(got, f"{got.item}: rebase conflict not handed off: {exc}", said)
        return False
    return True


def _note_clean(planner: Graphban, got: SiblingRebase, base: str, agent_id: str,
                said: set | None = None) -> bool:
    """Record a clean rebase. Nothing else about the item changes: no status, no claim."""
    how = got.reason or "every commit replayed with no conflict"
    did = (f"merged {base} into {got.branch}" if got.reason
           else f"rebased {got.branch} onto {base}")
    detail = (f"gbfleet: {did} after {got.merged} merged; {how}; was {got.old}; "
              f"gbfleet: head is {got.head}. Review claim and evidence kept; CI runs on the new head.")
    args: dict = {"id": got.item, "evidence": [{"kind": "note", "detail": detail}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        _say_unrecorded(got, f"{got.item}: rebased to {got.head[:12]}; note refused: {exc}",
                        said)
        return False
    return True


def _failure_noted(row: dict, merged: str, head: str) -> bool:
    """True when the item already carries the note for this failure at this head."""
    want = f"{REBASE_FAILED_MARK} after {merged} merged"
    for entry in row.get("evidence") or []:
        detail = str(entry.get("detail") or "") if isinstance(entry, dict) else ""
        if want in detail and head[:12] in detail:
            return True
    return False


def _note_failed(planner: Graphban, got: SiblingRebase, base: str, agent_id: str) -> bool:
    """Record a rebase that was not done, so the item says so and not only the drain log."""
    detail = (f"{REBASE_FAILED_MARK} after {got.merged} merged: {got.branch} at "
              f"{got.old[:12]} was not rebased onto {base}: {got.reason or 'no reason given'}. "
              "The branch is unchanged and nothing was pushed. This drain tries again when "
              "the next merge lands.")
    args: dict = {"id": got.item, "evidence": [{"kind": "note", "detail": detail}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("sibling_rebase_unrecorded", item=got.item, branch=got.branch,
                     detail=f"{got.item}: rebase not done; note refused: {exc}")
        return False
    return True


def _read_item(planner: Graphban, item: str) -> dict | None:
    """The item as the server has it now, or None when it could not be read."""
    try:
        return planner.call("get_item_details", id=item) or {}
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return None


def settle_owed(planner: Graphban, repo: Path, base: str, state: RebaseState, *,
                live: list | None = None, remote: str = "origin",
                agent_id: str = "") -> None:
    """Make again each item write a rebase owes because the server did not take it.

    The rebase itself is not run again. The item and the remote branch are read first, so
    nothing is written twice when only the reply was lost, and nothing out of date is
    written: a branch that has left the head the write describes, a `done` item, and a
    conflict whose item now has a live child all drop the write. An item or a remote that
    could not be read leaves it owed.
    """
    for pair, owed in list(state.owed.items()):
        got = owed.got
        clean = got.outcome == REBASE_CLEAN
        fresh = _read_item(planner, got.item)
        if fresh is None:
            continue
        row = {**owed.row, **fresh}
        status = str(row.get("status") or "")
        head = got.head if clean else got.old
        there = _g(Path(repo), "ls-remote", remote, f"refs/heads/{got.branch}")
        if there.returncode != 0:
            continue
        tip = (there.stdout or "").split()[0] if (there.stdout or "").strip() else ""
        if clean:
            recorded = any(_same_head(h, head) for h in _noted_heads(row))
        else:
            recorded = _handed_off(row, got.merged, head)
        past = (status == "done" or not _same_head(tip, head)
                or (not clean and _live_on(live or [], got.item, got.branch)))
        if not recorded and not past:
            if clean:
                if not _note_clean(planner, got, base, agent_id, state.said):
                    continue
            else:
                if status not in SIBLING_STATUSES:
                    # Held on something else (`blocked`): moving it to `next` would lift
                    # that hold. Handed off once it is open again.
                    continue
                merged_row = owed.merged_row or _read_item(planner, got.merged)
                if not _hand_to_child(planner, fresh, merged_row, got, base, agent_id,
                                      state.said):
                    continue
        del state.owed[pair]
        state.acted.add(pair)


def _sibling_rows(planner: Graphban) -> tuple[list[dict], list[str]]:
    """Open rows with a branch, and the statuses whose read failed.

    A status that could not be read is named, not read as empty: the caller does not treat
    the merge as looked at until every status answered.
    """
    rows: list[dict] = []
    unread: list[str] = []
    for status in SIBLING_STATUSES:
        try:
            got = planner.call("search_items", status=status, fields="full", limit=10_000)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            unread.append(status)
            continue
        rows.extend(r for r in (got or {}).get("results") or []
                    if isinstance(r, dict) and r.get("id") and r.get("branch"))
    return rows, unread


def rebase_siblings(planner: Graphban, repo: Path, base: str, merged: dict, *,
                    live: list | None = None, remote: str = "origin",
                    rows: list[dict] | None = None,
                    owns: Callable[[dict], bool] | None = None,
                    agent_id: str = "",
                    state: RebaseState | None = None) -> list[SiblingRebase]:
    """Rebase every open sibling branch that shares a file with an item that just merged.

    `base` is the trunk ref exactly as the loop holds it, `wave_base.ref`: already
    remote-qualified (`origin/main`), the form `Merger` and `refresh_ref` take. It is used
    as it is; the remote is not put in front of it again. `merged` is item id to its
    `Merged`; only an `ok` one with a merge commit counts. `owns` is this drain's scope: a
    sibling another drain owns is that drain's to rebase. `state` is what this run already
    did, so one merge is acted on once per sibling, a failed rebase is tried again and an
    item write the server refused is made again.
    """
    repo = Path(repo)
    state = state if state is not None else RebaseState()
    settle_owed(planner, repo, base, state, live=live, remote=remote, agent_id=agent_id)
    out: list[SiblingRebase] = []
    landed = {k: got for k, got in (merged or {}).items()
              if getattr(got, "ok", False) and getattr(got, "commit", "")}
    if not landed or not base:
        return out
    todo = [k for k in landed
            if k not in state.read or any(pair[0] == k for pair in state.retry)]
    if not todo:
        return out
    if not _sha(repo, base):
        # Nothing is marked as looked at: the next pass asks again.
        observe.emit("sibling_rebase_unresolved", merged=todo,
                     detail=f"{base} does not resolve in {repo}; the siblings of "
                            f"{', '.join(todo)} were not rebased")
        return out
    unread: list[str] = []
    for merged_id in todo:
        got = landed[merged_id]
        changed = set(merged_files(repo, got.commit))
        if not changed:
            continue
        if rows is None:
            rows, unread = _sibling_rows(planner)
            if unread:
                observe.emit("sibling_rebase_unread", merged=todo,
                             detail=f"items in {', '.join(unread)} could not be read; their "
                                    "branches are not known to be rebased and are read "
                                    "again on the next pass")
        seen = merged_id in state.read
        failing: set = set()
        merged_row: dict | None = None
        for row in rows:
            item = str(row.get("id") or "")
            branch = str(row.get("branch") or "")
            pair = (merged_id, item)
            if not branch or item == merged_id or pair in state.acted:
                continue
            if pair in state.owed:
                # Rebased already; only its write is missing, and `settle_owed` makes it.
                continue
            if seen and pair not in state.retry:
                continue
            if str(row.get("status") or "") not in SIBLING_STATUSES:
                continue
            if outside_item(row):
                # GRPH-3050: its owner keeps its branch up to date; nothing is pushed to it.
                continue
            if owns is not None and not owns(row):
                continue
            _g(repo, "fetch", "-q", remote,
               f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}")
            fetched = _sha(repo, f"{remote}/{branch}")
            if not fetched:
                continue
            if _g(repo, "merge-base", "--is-ancestor", got.commit, fetched).returncode == 0:
                # Cut or rebased after this merge: it already carries it.
                state.acted.add(pair)
                state.retry.discard(pair)
                continue
            shared = tuple(sorted(changed & set(branch_files(repo, fetched, f"{got.commit}^1"))))
            if not shared:
                continue
            lease = recorded_head(row, fetched)
            if state.pushed.get(branch) == fetched:
                # This run pushed that head; the row's note is the older one.
                lease = fetched
            known = dict(item=item, branch=branch, merged=merged_id, shared=shared)
            if _live_on(live or [], item, branch):
                res = SiblingRebase(**known, outcome=REBASE_LIVE, old=lease,
                                    reason=f"{item} has a live child on {branch}; it brings "
                                           "its own branch up to date before its next push")
            elif not _same_head(fetched, lease):
                res = SiblingRebase(**known, outcome=REBASE_MOVED, old=lease,
                                    reason=f"{remote}/{branch} is at {fetched[:12]}, not the "
                                           f"recorded {lease[:12]}; moved by someone else")
            elif _handed_off(row, merged_id, fetched):
                res = SiblingRebase(**known, outcome=REBASE_HANDED, old=fetched,
                                    reason="this conflict was already handed to a child at "
                                           "this head")
            else:
                outcome, head, files, hunks, why = rebase_branch(
                    repo, branch, base, fetched, remote=remote)
                res = SiblingRebase(**known, outcome=outcome, old=fetched, head=head,
                                    files=files, hunks=hunks, reason=why)
                if outcome == REBASE_CLEAN:
                    state.pushed[branch] = head
                    if not _note_clean(planner, res, base, agent_id, state.said):
                        state.owed[pair] = OwedWrite(res, row)
                elif outcome == REBASE_CONFLICT:
                    if merged_row is None:
                        merged_row = _read_item(planner, merged_id)
                    # The board's rows carry no description: the item is read in full.
                    if not _hand_to_child(planner, _read_item(planner, item), merged_row, res,
                                          base, agent_id, state.said):
                        state.owed[pair] = OwedWrite(res, row, merged_row or None)
            if res.outcome == REBASE_FAILED:
                # Not settled: said on the item once, and tried again on the next pass.
                failing.add(pair)
                key = (merged_id, item, fetched)
                if key not in state.noted and (
                        _failure_noted(row, merged_id, fetched)
                        or _note_failed(planner, res, base, agent_id)):
                    state.noted.add(key)
            else:
                if pair not in state.owed:
                    state.acted.add(pair)
                state.retry.discard(pair)
            observe.emit("sibling_rebase", item=item, branch=branch, merged=merged_id,
                         outcome=res.outcome, commit=res.head, files=list(res.files),
                         detail=f"{item}: {res.outcome} after {merged_id} merged "
                                f"(shares {', '.join(shared[:5])})"
                                + (f"; {res.reason}" if res.reason else ""))
            out.append(res)
        state.retry |= failing
        if not unread:
            # A branch cut after this merge already carries it, so the merge is read once.
            state.read.add(merged_id)
            # A failed sibling that is no longer an open row sharing a file has nothing
            # left to try.
            state.retry = {p for p in state.retry if p[0] != merged_id or p in failing}
    return out


# ---- GRPH-2843: recheck only the hunks a conflicted rebase changed --------------------------
#
# P143 "Re-review of conflicted hunks". A sibling whose rebase conflicted is resolved by a
# child and comes back to review on a new head. The drain then records which hunks the
# resolution changed, so a reviewer rechecks those and not the whole item.
#
# Owner decisions (2026-12-23) this follows:
# - The record is a `recheck` evidence entry: the new head commit and a list of
#   {path, start_line, end_line}. The reviewer's brief carries the same list (the server
#   builds it from the entry), and the drain posts it as a comment on the branch's open PR.
# - The entry and the comment also carry the resolution as a unified diff, from the
#   pre-rebase head to the resolved head, limited to those hunks.
# - Line ranges are read against the commit the entry records. A branch that moves again
#   gets a new entry for its own head.
# - The review never stalls on this. What could not be computed is said on the item, and
#   the review of that head is a full one.
#
# "The hunks the resolution changed" is asked of git, not of the child: the lines of the
# resolved head that differ from what git makes of the pre-rebase head on the trunk commit
# the resolved head sits on. A conflict leaves markers in that mechanical result, so every
# conflicted region differs; so does anything else the child wrote while resolving. What
# git replays on its own is in neither list, which is the part the earlier sign-off covers.
# One narrowing: a conflict resolved by keeping the trunk's lines whole and adding one run
# beside them (two items appending at the same place) lists the run, not the trunk's lines.
# Measured on this repository: without it a 3-line append conflicting with GRPH-2842's
# section was one 467-line hunk of code that had already merged.

RECHECK_KIND = "recheck"
#: The resolution diff quoted in the entry and the PR comment is cut here.
RECHECK_DIFF_CAP = 8000
#: Lines of the diff kept either side of a listed range, as `git diff` keeps by default.
RECHECK_DIFF_CONTEXT = 3
#: The note left once the PR comment for a head is posted, so a restarted drain does not
#: post it again.
RECHECK_COMMENT_MARK = "gbfleet: recheck hunks posted"
#: The note left when the hunks of a head could not be computed.
RECHECK_UNREAD_MARK = "gbfleet: recheck not computed"
#: A branch with no head noted since its conflict is fetched at most this often.
RECHECK_FETCH_SECONDS = 60.0
#: A PR comment that fails is tried this many times per head, then named and left.
RECHECK_COMMENT_TRIES = 3
#: What the Merger's bounce of a signed-off item says when its PR conflicts (`propose._merge`).
MERGE_CONFLICT_PHRASES = ("conflicts with the base in", "rebase onto the base conflicts in")
MERGER_REOPEN_MARK = "gbfleet: reopened to next"

_PRE_REBASE = re.compile(re.escape(PRE_REBASE_MARK) + r"([0-9a-f]{7,40})\b")
_HANDOFF_AT = re.compile(r" at ([0-9a-f]{7,40}) does not replay onto ")
_HUNK_AT = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class RecheckState:
    """What one drain run remembers about the recheck entries it wrote."""

    #: `(item, head)` whose entry is on the item, written by this run or found there.
    recorded: set = field(default_factory=set)
    #: `(item, head)` whose PR comment is posted.
    commented: set = field(default_factory=set)
    #: `(item, head)` to the number of PR comments that failed.
    comment_fails: dict = field(default_factory=dict)
    #: `(item, head)` already said to be unreadable, so a poll does not repeat it.
    unread: set = field(default_factory=set)
    #: Item to when its branch was last fetched for want of a noted head.
    fetched: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Recheck:
    """What the recheck pass did for one review row."""

    item: str
    branch: str
    head: str
    old: str
    #: `recorded`, `unread` (the hunks could not be computed) or `commented`.
    outcome: str
    hunks: tuple = ()
    reason: str = ""


def hunk_label(hunk: dict) -> str:
    """How a hunk is named, in prose and in a sign-off: `path:start-end`."""
    return f"{hunk['path']}:{hunk['start_line']}-{hunk['end_line']}"


def conflicted_from(row: dict) -> tuple[str, int]:
    """`(head, index)`: the head the row's open conflicted rebase started from, and where
    in its evidence the conflict is recorded. `("", -1)` when it has none.

    Two records open one. A sibling rebase that conflicted leaves the handoff note, which
    names the head. The Merger's bounce of a signed-off item whose PR conflicts names
    none: that head is the commit the sign-off before it attests. A sign-off stored after
    either one answered it.
    """
    old, at, signed = "", -1, ""
    for index, entry in enumerate(row.get("evidence") or []):
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") == "attestation":
            if str(entry.get("adapter") or "") == SIGN_OFF_ADAPTER:
                signed = str(entry.get("commit") or "").strip()
                old, at = "", -1
            continue
        detail = str(entry.get("detail") or "")
        if REBASE_CONFLICT_MARK in detail:
            found = _PRE_REBASE.search(detail) or _HANDOFF_AT.search(detail)
            if found:
                old, at = found.group(1), index
        elif (detail.startswith(MERGER_REOPEN_MARK) and signed
              and any(phrase in detail for phrase in MERGE_CONFLICT_PHRASES)):
            old, at = signed, index
    return old, at


def _head_after(row: dict, index: int) -> str:
    """The last head a `gbfleet: head is` note names after evidence position `index`."""
    later = {"evidence": (row.get("evidence") or [])[index + 1:]}
    heads = _noted_heads(later)
    return heads[-1] if heads else ""


def _diff_files(text: str) -> dict[str, dict]:
    """A unified diff as `{path: {"head": [lines], "hunks": [(o, oc, n, nc, [lines])],
    "removed": bool}}`, in the order the diff lists the files."""
    files: dict[str, dict] = {}
    cur: dict | None = None
    for line in (text or "").splitlines():
        if line.startswith("diff --git "):
            rest = line[len("diff --git "):]
            # `a/<path> b/<path>` with renames off: both halves are the same path.
            path = rest[2:2 + max((len(rest) - 5) // 2, 0)]
            cur = files.setdefault(path, {"head": [], "hunks": [], "removed": False})
            cur["head"].append(line)
            continue
        if cur is None:
            continue
        found = _HUNK_AT.match(line)
        if found:
            o, oc, n, nc = (int(found.group(1)), int(found.group(2) or 1),
                            int(found.group(3)), int(found.group(4) or 1))
            cur["hunks"].append((o, oc, n, nc, [line]))
        elif cur["hunks"]:
            cur["hunks"][-1][4].append(line)
        else:
            if line.startswith("+++ /dev/null"):
                cur["removed"] = True
            cur["head"].append(line)
    return files


def _conflict_blocks(text: str) -> list[tuple[int, int, list[str]]]:
    """`(first, last, ours)` for each conflict block git left in a merged file: its 1-based
    inclusive line span, and the lines of its first side (the trunk's, as the replay is
    asked)."""
    blocks: list[tuple[int, int, list[str]]] = []
    start = 0
    ours: list[str] = []
    in_ours = False
    for number, line in enumerate((text or "").splitlines(), 1):
        if line.startswith("<<<<<<< ") and not start:
            start, ours, in_ours = number, [], True
        elif start and in_ours and (line == "=======" or line.startswith("||||||| ")):
            in_ours = False
        elif line.startswith(">>>>>>> ") and start:
            blocks.append((start, number, ours))
            start = 0
        elif start and in_ours:
            ours.append(line)
    return blocks


def _inserted_run(ours: list[str], got: list[str]) -> tuple[int, int] | None:
    """Where `got` is `ours` with ONE run of lines put into it: that run's 0-based inclusive
    span in `got`. None when `ours` is not all there in order, or more than one run was added.

    Both sides appending at the same place is the usual conflict, and its resolution keeps
    the trunk's lines whole and puts the branch's beside them. The trunk's lines were
    reviewed with the item that merged them, so only the run that was added is new. A
    resolution that drops or edits a trunk line, weaves the two sides together, or adds
    nothing (it took the trunk's side and dropped the branch's) is read whole.
    """
    if len(got) <= len(ours):
        return None
    head = 0
    while head < len(ours) and got[head] == ours[head]:
        head += 1
    tail = 0
    while tail < len(ours) - head and got[-1 - tail] == ours[-1 - tail]:
        tail += 1
    if head + tail != len(ours):
        return None
    return head, len(got) - tail - 1


def _changed_ranges(hunks: list[tuple], blocks: list[tuple],
                    resolved: list[str] | None = None) -> list[tuple[int, int]]:
    """New-side line ranges a zero-context diff changed, each conflict block as ONE range.

    `hunks` are `(old start, old count, new start, new count)` of a diff from the merged
    file git wrote (markers and all) to the resolved file. A resolution that keeps lines
    from either side breaks one conflict into several small hunks, and the reviewer has to
    read the block whole, so a block is mapped to the span it became. With `resolved` (the
    resolved file's lines), a block that is the trunk's side with one run added is narrowed
    to that run (`_inserted_run`). A hunk outside any block is its own range. A pure
    deletion has no new line: it points at the line before.
    """
    # Half-open intervals: old [o0, o1) became new [n0, n1).
    spans = []
    for o, oc, n, nc in hunks:
        o0 = o if oc else o + 1
        n0 = n if nc else n + 1
        spans.append((o0, o0 + oc, n0, n0 + nc))

    def shift(upto: int, *, closing: bool) -> int:
        moved = 0
        for o0, o1, n0, n1 in spans:
            inserted_here = o0 == o1 == upto
            if o1 <= upto and not (closing and inserted_here):
                moved += (n1 - n0) - (o1 - o0)
        return moved

    ranges: list[tuple[int, int]] = []
    absorbed: set[int] = set()
    for first, last, *side in blocks:
        a, b = first, last + 1
        for i, (o0, o1, _n0, _n1) in enumerate(spans):
            if (o0 < o1 and a <= o0 and o1 <= b) or (o0 == o1 and a < o0 < b):
                absorbed.add(i)
        start, end = a + shift(a, closing=False), b + shift(b, closing=True)
        run = (_inserted_run(side[0], resolved[start - 1:end - 1])
               if side and resolved is not None and end > start else None)
        if run is not None:
            ranges.append((start + run[0], start + run[1]))
        else:
            ranges.append((start, end - 1) if end > start else (max(start - 1, 1),) * 2)
    for i, (_o0, _o1, n0, n1) in enumerate(spans):
        if i in absorbed:
            continue
        ranges.append((n0, n1 - 1) if n1 > n0 else (max(n0 - 1, 1),) * 2)
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(ranges):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def resolution_hunks(repo: Path, old: str, new: str, trunk: str) -> tuple[list[dict], str, str]:
    """`(hunks, diff, why)`: the hunks of `new` that resolving `old`'s rebase changed.

    `hunks` are `{path, start_line, end_line}` on `new`: where it differs from what git
    makes of `old` on the trunk commit `new` sits on. `diff` is the unified diff from `old`
    to `new`, cut down to the hunks that touch them. `why` is set, and the other two are
    empty, when that could not be computed: an unread answer, never "no hunks". A file with
    no line to point at (removed, or binary) is listed with lines 0-0.
    """
    repo = Path(repo)
    old_sha, new_sha = _sha(repo, old), _sha(repo, new)
    if not old_sha or not new_sha:
        missing = old if not old_sha else new
        return [], "", f"commit {missing[:12]} is not in this clone"
    onto = (_g(repo, "merge-base", new_sha, trunk).stdout or "").strip()
    if not onto:
        return [], "", f"{new_sha[:12]} shares no history with {trunk}"
    was_on = (_g(repo, "merge-base", old_sha, trunk).stdout or "").strip()
    if onto == was_on:
        return [], "", (f"{new_sha[:12]} sits on the same {trunk} commit as {old_sha[:12]} "
                        f"({onto[:12]}), so it is not a rebase of it")
    replay = _g(repo, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                onto, old_sha)
    out = (replay.stdout or "").splitlines()
    if replay.returncode not in (0, 1) or not out or not out[0].strip():
        why = (replay.stderr or replay.stdout or "").strip()[:200]
        return [], "", f"git could not replay {old_sha[:12]} onto {onto[:12]} ({why})"
    tree = out[0].strip()
    conflicted = {name.strip() for name in out[1:] if name.strip()}
    quiet = ("-c", "core.quotePath=false", "diff", "--no-color", "--no-renames",
             "--no-ext-diff")
    delta = _g(repo, *quiet, "--unified=0", tree, new_sha)
    if delta.returncode != 0:
        why = (delta.stderr or "").strip()[:200]
        return [], "", f"git could not compare the replay with {new_sha[:12]} ({why})"
    hunks: list[dict] = []
    for path, parts in _diff_files(delta.stdout).items():
        rows = [h[:4] for h in parts["hunks"]]
        if parts["removed"] or not rows:
            hunks.append({"path": path, "start_line": 0, "end_line": 0})
            continue
        blocks: list[tuple] = []
        resolved: list[str] | None = None
        if path in conflicted:
            blocks = _conflict_blocks(_g(repo, "show", f"{tree}:{path}").stdout or "")
            shown = _g(repo, "show", f"{new_sha}:{path}")
            resolved = (shown.stdout or "").splitlines() if shown.returncode == 0 else None
        for lo, hi in _changed_ranges(rows, blocks, resolved):
            hunks.append({"path": path, "start_line": lo, "end_line": hi})
    return hunks, _resolution_diff(repo, old_sha, new_sha, hunks), ""


def _clip_hunk(o: int, n: int, body: list[str], spans: list[tuple[int, int]]) -> list[str]:
    """One diff hunk cut down to the lines within `RECHECK_DIFF_CONTEXT` of a listed range.

    A diff from the pre-rebase head carries everything the trunk brought in, and git joins
    that to a listed range next to it as one hunk: three lines a branch appended after a
    section that merged came with all of that section. Each piece kept gets its own `@@`
    header, so the line numbers still read against the two commits.
    """
    rows: list[tuple[int, int, str]] = []
    old_no, new_no = o, n
    for line in body[1:]:
        rows.append((old_no, new_no, line))
        mark = line[:1]
        if mark == "\\":
            continue
        if mark != "+":
            old_no += 1
        if mark != "-":
            new_no += 1
    keep = [any(lo - RECHECK_DIFF_CONTEXT <= at <= hi + RECHECK_DIFF_CONTEXT
                for lo, hi in spans) for _old, at, _line in rows]
    if all(keep):
        return body
    out: list[str] = []
    i = 0
    while i < len(rows):
        if not keep[i]:
            i += 1
            continue
        j = i
        while j < len(rows) and keep[j]:
            j += 1
        part = rows[i:j]
        oc = sum(1 for _o, _n, line in part if line[:1] not in ("+", "\\"))
        nc = sum(1 for _o, _n, line in part if line[:1] not in ("-", "\\"))
        # A side with no line is written the way git writes it: the line before.
        out.append(f"@@ -{part[0][0] if oc else part[0][0] - 1},{oc} "
                   f"+{part[0][1] if nc else part[0][1] - 1},{nc} @@")
        out.extend(line for _o, _n, line in part)
        i = j
    return out


def _resolution_diff(repo: Path, old: str, new: str, hunks: list[dict]) -> str:
    """The unified diff from `old` to `new`, limited to the lines around `hunks`."""
    if not hunks:
        return ""
    wanted: dict[str, list[tuple[int, int]]] = {}
    for h in hunks:
        wanted.setdefault(h["path"], []).append((h["start_line"], h["end_line"]))
    full = _g(repo, "-c", "core.quotePath=false", "diff", "--no-color", "--no-renames",
              "--no-ext-diff", old, new, "--", *sorted(wanted))
    if full.returncode != 0:
        return ""
    files = _diff_files(full.stdout)
    lines: list[str] = []
    for path in sorted(wanted):
        parts = files.get(path)
        spans = wanted[path]
        if parts is None:
            lines.append(f"# {path}: unchanged from {old[:12]}; the resolution kept the "
                         "branch's own side")
            continue
        whole = any(lo == 0 for lo, _hi in spans)
        kept: list[str] = []
        shown: set[tuple[int, int]] = set()
        for _o, _oc, n, nc, body in parts["hunks"]:
            last = n + max(nc, 1) - 1
            touching = {(lo, hi) for lo, hi in spans if lo <= last and n <= hi}
            if whole:
                kept.extend(body)
            elif touching:
                kept.extend(_clip_hunk(_o, n, body, sorted(touching)))
                shown |= touching
        lines.extend(parts["head"])
        lines.extend(kept)
        for lo, hi in spans:
            if lo and (lo, hi) not in shown:
                lines.append(f"# {path}:{lo}-{hi}: unchanged from {old[:12]}; the "
                             "resolution kept the branch's own side")
    text = "\n".join(lines)
    if len(text) > RECHECK_DIFF_CAP:
        text = (text[:RECHECK_DIFF_CAP]
                + f"\n# cut at {RECHECK_DIFF_CAP} characters; `git diff {old[:12]} "
                  f"{new[:12]} -- {' '.join(sorted(wanted))}` shows the rest")
    return text


def recheck_entry(row: dict, old: str, head: str, base: str, hunks: list[dict],
                  diff: str) -> dict:
    """The `recheck` evidence entry: the contract the server, the brief and the reviewer read."""
    item, branch = str(row.get("id") or ""), str(row.get("branch") or "")
    listed = ", ".join(hunk_label(h) for h in hunks)
    lines = [
        f"gbfleet: recheck after a conflicted rebase: {item}'s branch {branch} went from "
        f"{old[:12]} to {head} onto {base}. "
        + (f"{len(hunks)} hunk(s) of that head differ from what git replays on its own: "
           f"{listed}."
           if hunks else "That head is exactly what git replays on its own: no hunk to recheck.")
        + f" Line ranges are read against {head[:12]}, not a later head.",
    ]
    if diff:
        lines.append(f"Resolution diff, {old[:12]}..{head[:12]}, limited to those hunks:\n{diff}")
    return {"kind": RECHECK_KIND, "commit": head, "from_commit": old,
            "hunks": [dict(h) for h in hunks], "detail": "\n\n".join(lines)}


def _recheck_recorded(row: dict, head: str) -> dict | None:
    """The row's `recheck` entry for `head`, or None."""
    for entry in reversed(row.get("evidence") or []):
        if (isinstance(entry, dict) and entry.get("kind") == RECHECK_KIND
                and _same_head(str(entry.get("commit") or ""), head)):
            return entry
    return None


def _noted(row: dict, mark: str, head: str) -> bool:
    for entry in row.get("evidence") or []:
        detail = str(entry.get("detail") or "") if isinstance(entry, dict) else ""
        if mark in detail and head[:12] in detail:
            return True
    return False


def recheck_comment(item: str, entry: dict) -> str:
    """The PR comment that lists the hunks to recheck, from the entry itself."""
    head = str(entry.get("commit") or "")
    hunks = entry.get("hunks") or []
    detail = str(entry.get("detail") or "")
    prose, _, diff = detail.partition("\n\n")
    lines = [f"**{item}: recheck after a conflicted rebase** (head `{head[:12]}`)", "", prose, ""]
    lines += [f"- `{hunk_label(h)}`" for h in hunks] or ["- no hunk to recheck"]
    if diff:
        title, _, patch = diff.partition("\n")
        lines += ["", title, "", "```diff", patch, "```"]
    return "\n".join(lines)


def _gh_comment(repo: Path, selector: str, body: str) -> tuple[bool, str]:
    """Post `body` on the PR `selector`. `(posted, why not)`."""
    from . import propose as propose_mod

    try:
        done = propose_mod._gh(repo, "pr", "comment", selector, "--body", body)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"gh could not run: {exc}"
    if done.returncode != 0:
        tail = (done.stderr or done.stdout or "").strip().splitlines()
        return False, tail[-1][:200] if tail else f"gh exited {done.returncode}"
    return True, ""


def _write_evidence(planner: Graphban, item: str, entry: dict, agent_id: str,
                    what: str) -> bool:
    args: dict = {"id": item, "evidence": [entry]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("recheck_unrecorded", item=item,
                     detail=f"{item}: {what} was not recorded: {exc}")
        return False
    return True


def record_rechecks(planner: Graphban, repo: Path, base: str, rows: list[dict], *,
                    remote: str = "origin", agent_id: str = "",
                    state: RecheckState | None = None,
                    comment: Callable[[Path, str, str], tuple[bool, str]] | None = None,
                    ) -> list[Recheck]:
    """Write the `recheck` entry of every review row that came back from a conflicted rebase.

    `rows` are the rows in `review` this pass read. One whose latest conflict (a sibling
    rebase handed to a child, or the Merger's bounce of a signed-off PR) has no sign-off
    after it, and whose branch now sits on a newer trunk commit, gets one entry for its
    head: the hunks the resolution changed and the resolution diff. The same list is
    posted once on the branch's open PR. Nothing here moves an item or holds a review:
    when the hunks cannot be computed, the item says so and its review is a full one.
    """
    repo = Path(repo)
    state = state if state is not None else RecheckState()
    post = comment or _gh_comment
    out: list[Recheck] = []
    for row in rows or []:
        item, branch = str(row.get("id") or ""), str(row.get("branch") or "")
        if not item or not branch or str(row.get("status") or "review") != "review":
            continue
        old, at = conflicted_from(row)
        if not old:
            continue
        head = _head_after(row, at)
        if not head or not _sha(repo, head):
            # No head noted since the conflict, or one this clone has not got: ask the
            # remote, and not on every poll.
            now = time.monotonic()
            if now - state.fetched.get(item, float("-inf")) >= RECHECK_FETCH_SECONDS:
                state.fetched[item] = now
                _g(repo, "fetch", "-q", remote,
                   f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}")
            head = (_sha(repo, head) if head else "") or _sha(repo, f"{remote}/{branch}")
        else:
            head = _sha(repo, head)
        if not head or _same_head(head, old):
            continue
        key = (item, head)
        entry = _recheck_recorded(row, head)
        if entry is None and key not in state.recorded and key not in state.unread:
            if not _sha(repo, old):
                _g(repo, "fetch", "-q", remote, old)
            hunks, diff, why = resolution_hunks(repo, old, head, base)
            known = dict(item=item, branch=branch, head=head, old=old)
            if why:
                state.unread.add(key)
                if not _noted(row, RECHECK_UNREAD_MARK, head):
                    _write_evidence(planner, item, {
                        "kind": "note",
                        "detail": f"{RECHECK_UNREAD_MARK} for {head[:12]}: {why}. No hunk "
                                  "list narrows this review: it is a full review of that "
                                  "head."}, agent_id, "the unread recheck")
                observe.emit("recheck", item=item, branch=branch, commit=head,
                             outcome="unread",
                             detail=f"{item}: the hunks its conflicted rebase changed were "
                                    f"not computed: {why}")
                out.append(Recheck(**known, outcome="unread", reason=why))
                continue
            entry = recheck_entry(row, old, head, base, hunks, diff)
            if not _write_evidence(planner, item, entry, agent_id, "the recheck entry"):
                continue
            state.recorded.add(key)
            observe.emit("recheck", item=item, branch=branch, commit=head,
                         outcome="recorded", hunks=[hunk_label(h) for h in hunks],
                         detail=f"{item}: {len(hunks)} hunk(s) to recheck at {head[:12]} "
                                f"after its conflicted rebase from {old[:12]}")
            out.append(Recheck(**known, outcome="recorded",
                               hunks=tuple(hunk_label(h) for h in hunks)))
        if entry is None:
            continue
        state.recorded.add(key)
        # The comment goes on this branch's own open PR. The merged item's PR gets nothing.
        if key in state.commented or _noted(row, RECHECK_COMMENT_MARK, head):
            state.commented.add(key)
            continue
        url = _recorded_pr_url(row)
        if not url or state.comment_fails.get(key, 0) >= RECHECK_COMMENT_TRIES:
            continue
        posted, why = post(repo, url, recheck_comment(item, entry))
        if not posted:
            fails = state.comment_fails.get(key, 0) + 1
            state.comment_fails[key] = fails
            observe.emit("recheck", item=item, branch=branch, commit=head,
                         outcome="comment_failed",
                         detail=f"{item}: the recheck comment was not posted on {url} "
                                f"({why})"
                                + ("; not tried again" if fails >= RECHECK_COMMENT_TRIES
                                   else ""))
            continue
        state.commented.add(key)
        _write_evidence(planner, item, {
            "kind": "note",
            "detail": f"{RECHECK_COMMENT_MARK} for {head[:12]} as a comment on {url}"},
            agent_id, "the recheck comment note")
        out.append(Recheck(item=item, branch=branch, head=head, old=old, outcome="commented"))
    return out


# ---- GRPH-2844: the per-merge rebase counts in the drain log --------------------------------

def merge_rebases_path(repo: Path | str, state: Path | str | None = None, *,
                       scope: str = "") -> Path:
    """Where the per-merge rebase counts of this repository and scope persist. The child that
    resolves a conflict usually comes back in a later run than the one that logged it."""
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(scope or "")) or "all"
    if state:
        return Path(state) / f"merge-rebases.{tag}.json"
    return state_root() / f"{repo_key(repo_root(repo))}.merge-rebases.{tag}.json"


class MergeRebases:
    """Logs `merge_rebases` once per merge, and again whenever its counts change.

    `drain_outcome` holds the arithmetic. This keeps the record on disk (`path`; None keeps
    it in memory) and reads git for whether a conflicted sibling came back resolved. A
    record that cannot be written costs the count across a restart, never the run.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.record: dict = {}
        if path is not None:
            try:
                got = json.loads(path.read_text())
                merges = got.get("merges") if isinstance(got, dict) else None
                if isinstance(merges, dict):
                    self.record = outcome_mod.trim_rebases(
                        {"merges": {k: v for k, v in merges.items() if isinstance(v, dict)}})
            except (OSError, ValueError):
                pass

    def landed(self, merged: dict, results: list[SiblingRebase], state: RebaseState) -> None:
        """Count one `rebase_siblings` pass. A merge whose siblings were not all read (no
        merge commit, an unreadable trunk or board) is logged as not known, never as 0."""
        for item, got in (merged or {}).items():
            if not getattr(got, "ok", False):
                continue
            self.record = outcome_mod.note_rebases(
                self.record, item, str(getattr(got, "commit", "") or ""),
                [r for r in results if r.merged == item], read=item in state.read)
        self._merged_since(merged)
        self._log()

    def resolved(self, repo: Path, rows: list[dict], merged: dict, *,
                 remote: str = "origin") -> None:
        """Count each conflicted sibling whose branch now carries the merge it conflicted
        with: back in review on such a head, or merged itself."""
        self._merged_since(merged)
        waiting = outcome_mod.open_conflicts(self.record)
        in_review = {str(r.get("id") or ""): r for r in rows or []
                     if str(r.get("status") or "review") == "review"}
        for merge, item, entry in waiting:
            head = self._head_with(Path(repo), in_review.get(item), entry, remote)
            if head:
                self.record = outcome_mod.note_resolved(self.record, merge, item, head)
        self._log()

    def _merged_since(self, merged: dict) -> None:
        """A conflicted sibling that has itself merged was resolved."""
        for merge, item, _entry in outcome_mod.open_conflicts(self.record):
            done = (merged or {}).get(item)
            if getattr(done, "ok", False):
                self.record = outcome_mod.note_resolved(
                    self.record, merge, item, str(getattr(done, "commit", "") or ""))

    @staticmethod
    def _head_with(repo: Path, row: dict | None, entry: dict, remote: str) -> str:
        """The head of `row`'s branch when it contains the merge, else ""."""
        commit = str(entry.get("commit") or "")
        if not row or not commit:
            return ""
        noted = _noted_heads(row)
        for ref in (noted[-1] if noted else "", f"{remote}/{row.get('branch') or ''}"):
            head = _sha(repo, ref) if ref else ""
            if head and _g(repo, "merge-base", "--is-ancestor", commit, head).returncode == 0:
                return head
        return ""

    def _log(self) -> None:
        self.record, changed = outcome_mod.unlogged_rebases(self.record)
        for merged, counts in changed:
            observe.emit("merge_rebases", merged=merged, **counts,
                         detail=outcome_mod.rebase_counts_line(merged, counts))
        if changed and self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps(self.record))
            except OSError as exc:
                observe.emit("merge_rebases_unrecorded", detail=str(exc))


# Sibling `until_*` modules refer to each other, so they are imported LAST: every name
# above is bound before a sibling that is still loading asks for it (GRPH-2455).
from .until_merge import (  # noqa: E402
    _empty_branch_reason, _no_change_needed, _noted_heads, _recorded_pr_url,
)
from .propose import SIGN_OFF_ADAPTER  # noqa: E402


def _count_reviewer_exit(fails: dict[str, int], scope: str, *, reviewed: bool | None,
                         scope_unheld: bool, held: bool) -> None:
    """Update the per-scope failed-reviewer count for one exited child (GRPH-3540).

    A reviewer that signed off, bounced or passed an item (`reviewed`) is not a failure,
    whatever it holds when it exits. A real failure, exiting with nothing reviewed while a
    row in ITS scope is still unheld, counts against that scope alone. `reviewed=None` is
    "cannot be told": the count is left as it was, neither reset nor raised.
    """
    if reviewed or held:
        fails[scope] = 0
    elif reviewed is None:
        return
    elif scope_unheld:
        fails[scope] = fails.get(scope, 0) + 1


def _rows_still_reviewable(rows: list, fails: dict[str, int], row_scope, limit: int) -> list:
    """The unheld rows whose scope has not used up `limit` failed reviewers (GRPH-3540).
    A scope past the limit stops getting reviewers; other scopes' rows are unaffected."""
    return [r for r in rows if fails.get(row_scope(r), 0) < limit]


@dataclass
class ReviewerRun:
    """What the drain saw of ONE reviewer it started (GRPH-3540).

    A review outcome is credited to the reviewer that made it, never to whichever reviewer
    exits next. A sign-off and a pass name their reviewer on the item. A bounce names
    nobody, so it is credited from what was seen: who held the row's review claim, and
    whether any other reviewer could have made it.
    """
    #: The scope its seat was minted for.
    scope: str
    #: Rows of that scope nobody was reviewing when it started, each with the bounce reason
    #: the row carried then. A row another reviewer already held is not one of them.
    offered: dict[str, str] = field(default_factory=dict)
    #: Review receipts already on each row when offered or first seen held. A previous
    #: pass on a CI hold can still be there when the hold lifts.
    prior_reviews: dict[str, Counter[str]] = field(default_factory=dict)
    #: Rows it was seen holding a review claim on, each with the bounce reason the row
    #: carried when first seen (None when no row was read with it).
    held: dict[str, str | None] = field(default_factory=dict)
    #: Rows somebody else was seen holding a review claim on while it ran.
    others: set[str] = field(default_factory=set)
    #: No other reviewer of this run that could take its rows ran while it did. A reviewer
    #: some other run started is known here only through `others`: one of those that bounced
    #: a row without ever being seen holding it cannot be told from this reviewer, because
    #: the server records no reviewer on a bounce.
    alone: bool = True


def _start_reviewer_run(runs: dict[int, ReviewerRun], child, scope: str, offered: list,
                        live: list) -> ReviewerRun:
    """Record a reviewer this run just started for `scope`, offered the unheld `offered` rows.
    A reviewer of the same scope that is still running overlaps it, and both are marked."""
    run = ReviewerRun(scope=scope, offered={
        str(r["id"]): str(r.get("bounce_reason") or "") for r in offered if r.get("id")})
    run.prior_reviews = {str(r["id"]): _review_names(r) for r in offered if r.get("id")}
    for other in live:
        seen = runs.get(id(other))
        if other is child or seen is None or seen.scope != scope or _exited(other):
            continue
        seen.alone = run.alone = False
    runs[id(child)] = run
    return run


def _note_review_holds(runs: dict[int, ReviewerRun], children: list, rows: list) -> None:
    """Record who holds which review claim this poll, per reviewer of this run (GRPH-3540).

    Read from the review rows (`review_claimed_by`) and from each child's roster reading
    (`review_items`). A reviewer's own holds go to `held`, everybody else's to `others`.
    """
    if not runs:
        return
    holders: dict[str, set[str]] = {}
    by_id: dict[str, dict] = {}
    for row in rows:
        rid = str(row.get("id") or "")
        if not rid:
            continue
        by_id[rid] = row
        holder = str(row.get("review_claimed_by") or "")
        if holder and review_held(row):
            holders.setdefault(holder, set()).add(rid)
    for child in children:
        aid = str(getattr(child, "agent_id", None) or "")
        for rid in getattr(child, "review_items", None) or []:
            if aid and rid:
                holders.setdefault(aid, set()).add(str(rid))
    for child in children:
        run = runs.get(id(child))
        if run is None:
            continue
        aid = str(getattr(child, "agent_id", None) or "")
        for holder, ids in holders.items():
            if aid and holder == aid:
                for rid in ids:
                    row = by_id.get(rid)
                    if row is not None and rid not in run.prior_reviews:
                        run.prior_reviews[rid] = _review_names(row)
                    reason = str(row.get("bounce_reason") or "") if row else run.offered.get(rid)
                    run.held.setdefault(rid, reason)
            else:
                run.others |= ids


#: The texts the server writes that name a reviewer. Sign-offs: the receipt's
#: `independent_review` predicate and the danger-mode note. Others: the note a review
#: hand-back writes, and a held review's change request.
_SIGNED_BY = re.compile(r"^(?:signed off|self-reviewed) by (\S+) ")
_PASSED_BY = re.compile(r"^(?:NOT YET \(([^)\s]+)\):|(\S+) requested changes\.)")


def _review_names(details: dict, *, signed_only: bool = False) -> Counter[str]:
    """Count each reviewer's appearances in `reviewed_by` and the evidence above.
    `signed_only` counts only sign-offs."""
    names: Counter[str] = Counter()
    if details.get("reviewed_by"):
        names[str(details["reviewed_by"])] += 1
    for entry in details.get("evidence") or []:
        if not isinstance(entry, dict):
            continue
        texts = [str(entry.get("detail") or "")]
        if entry.get("adapter") == SIGN_OFF_ADAPTER:
            texts += [str(p.get("detail") or "") for p in entry.get("predicates") or []
                      if isinstance(p, dict)]
        for text in texts:
            for pattern in (_SIGNED_BY,) if signed_only else (_SIGNED_BY, _PASSED_BY):
                match = pattern.match(text)
                if match:
                    names.update(g for g in match.groups() if g)
    return names


def _program_bounce(details: dict, reason: str) -> bool:
    """Whether the item's bounce was made by a program, not a reviewer (GRPH-3540): gbfleet's
    own returns (red CI, a gone branch) and the server's red-CI hold. Read from the reason's
    `gbfleet` lead and from the attempt's stored `delivery` class."""
    if reason.lower().startswith("gbfleet"):
        return True
    brief = details.get("brief")
    attempts = brief.get("attempts") if isinstance(brief, dict) else None
    for attempt in reversed(attempts or []):
        if isinstance(attempt, dict) and attempt.get("outcome") == "bounced":
            return (attempt.get("failure_class") == "delivery"
                    and str(attempt.get("bounce_reason") or "").startswith(reason))
    return False


def _reviewer_bounce(details: dict, before: str | None) -> bool:
    """Whether a reviewer bounced this item since `before`, the bounce reason it carried when
    the reviewer was first given or seen with it (GRPH-3540). `bounce_reason` outlasts the
    bounce, so an unchanged one is an earlier review's, not this one's."""
    status = str(details.get("status") or "")
    if status in ("", "review", "done"):
        return False
    reason = str(details.get("bounce_reason") or "").strip()
    if not reason or (before is not None and reason == before.strip()):
        return False
    return not _program_bounce(details, reason)


def _reviewer_reviewed(planner: Graphban, run: ReviewerRun, agent_id: str,
                       in_review: dict[str, dict]) -> bool | None:
    """Whether THIS reviewer signed off, bounced or passed an item (GRPH-3540).

    True when it did, False when it did not, None when that cannot be told. `in_review` is
    the review rows as just read, by id; an item that has left review is read by itself.

    - The item has a new sign-off, pass or change request naming the reviewer: it reviewed,
      wherever the item is now. Earlier receipts and other reviewers' names give no credit.
    - A reviewer's bounce names nobody. It is this reviewer's when only it was seen holding
      the row, or when nobody was seen holding it, no other reviewer that could take the row
      ran at the same time, and nobody else's sign-off is on it. Seen held only by somebody
      else, it is theirs.
    - A bounce a program made (red CI, a gone branch) is not a review.
    - Otherwise it is not known whose it was, and nothing is concluded from it.

    `ever_claimed` and `review_items` are roster readings and a claim is not a disposition: a
    reviewer that claims and bounces between two polls has neither, so the items are read.
    """
    unknown = False
    for item in dict.fromkeys([*run.held, *run.offered]):
        row = in_review.get(item)
        details = row if row is not None else _read_item(planner, item)
        if not isinstance(details, dict) or not details:
            unknown = True  # unread: nobody looked, so nothing is said either way
            continue
        prior = run.prior_reviews.get(item, Counter())
        if agent_id and _review_names(details)[agent_id] > prior[agent_id]:
            return True
        if row is not None:
            continue  # still in review, and nothing on it names this reviewer
        before = run.held[item] if item in run.held else run.offered.get(item)
        if not _reviewer_bounce(details, before):
            continue
        mine, theirs = item in run.held, item in run.others
        if theirs and not mine:
            continue
        if mine and not theirs:
            return True
        if not mine and run.alone and not _review_names(details, signed_only=True).keys() - {agent_id}:
            # Nobody was seen with it and nobody else could have taken it. Somebody else's
            # sign-off on it would make this the return of THEIR sign-off (a merge that did
            # not land), which names no reviewer either.
            return True
        unknown = True
    return None if unknown else False
