"""Review staffing and holds for `gbfleet until` (split from `until.py`, GRPH-2455).

Who may review what, the review holds the loop writes and lifts, review refusals and the
backoff after them, and handing an exited build to review.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable
from . import drain_outcome as outcome_mod
from . import observe
from .client import Graphban, NotPermitted, ServerUnreachable, ToolFailed
from . import watcher as watcher_mod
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
                          review_spawned: list | tuple = (), gate: str | None = None) -> list[str]:
    """Name what an unheld review row is waiting on (GRPH-1349, GRPH-1387). Logged once per
    row and reason, so a ten-minute wait is one line.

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
        return False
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
CI_HELD_MARK = "its NOT YETs only waited on CI"


def ci_held_line(row: dict) -> str:
    """The wait line for a row held only on CI-wait NOT YETs, naming the head (GRPH-2423)."""
    head = watcher_mod.current_head(row)[:12] or "its head"
    return (f"{row.get('id')}: review_waits_on_ci ({CI_HELD_MARK}; withheld from review "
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
    return watcher_mod.review_hold(row)[0] in ("person", "ci")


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


# Sibling `until_*` modules refer to each other, so they are imported LAST: every name
# above is bound before a sibling that is still loading asks for it (GRPH-2455).
from .until_merge import _empty_branch_reason, _no_change_needed
