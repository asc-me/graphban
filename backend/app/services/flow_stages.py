"""The stage record: where an item's time goes, one row per stage (GRPH-2976, P146 "Stage record").

The server writes one row when an item enters a stage and closes it when the item leaves. An
item is in one stage at a time, so its stage times add up to its total.

ONE RECORDER. `record()` is the only writer of live rows, and it is reached from a session
`before_flush` hook (`_on_flush`): any flush that changes an item's status, build claim,
review claim or evidence, or that opens or closes a delegation on it, records the item's
stage. That is how "every service that changes an item's status or claim goes through one
recorder" holds for a path written next year: an ORM write cannot reach the database without
flushing. The one way past a flush is a raw `UPDATE items` statement; each of those calls
`record()` itself, and `test_flow_stages.py` fails on a raw status/claim update that does not.

The stage is DERIVED from what the item holds at the moment of the write (`stage_for`), the
same way `live_stage.derive_stage` derives the board's stage. Rewriting an item into the
stage it is already in writes nothing, so a repeated update is not a second row.

`backfill()` rebuilds rows from the event log for history written before the recorder
existed. Those rows are marked `derived`, and a second run writes nothing new. The app runs
it once per box at boot (`backfill_once`), and until that has finished `coverage` reports the
time before the first live row as not measured.

RETENTION (GRPH-2978). A closed row is kept `flow_stage_retention_days` (180) after it ends,
then `purge_expired()` deletes it and writes the horizon it purged to into the event log. A
period that starts before the record's horizon (`coverage`) reports not measured: before the
retention horizon its rows are gone, and before the first event the log holds there was
nothing to backfill from. Neither is a zero.

MERGED OUTSIDE THE DRAIN (GRPH-3035). `waiting_to_merge` used to end only on a drain merge
receipt or an owner close, so a pull request merged on GitHub by a person, by auto-merge or by
a script left its row open forever. The CI pull now asks GitHub about done items with an open
`waiting_to_merge` row and records what it answered as a `forge:` note on the item
(`forge_note`) — never a merge receipt, so `fleet.merge_landed` does not read it. That note
ends the stage at the time GitHub gives (`merged_at`, or `closed_at` for a PR closed without
merging). An item whose PR GitHub would not show is not a merge wait anybody measured: the
pull stores why under `merge_note_key`, and the Flow read leaves its waiting hours out and says
how many it left out (`unread_merges`).

A `forge:` note is about ONE pull request. Evidence only grows, so the note outlives a reopen:
an item sent back and delivered again on a second pull request still carries what GitHub said
about its first. `forge_outcome` therefore reads only the notes that name the pull request the
item records now (`waited_pr_url`), by number and, when the note carries its url, by
repository — two repositories can share a number. The CI pull asks about that same pull
request, so what it writes is always read back.
"""
# area: fleet
from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import JSON, Text, and_, case, cast, delete, event, func, inspect, or_, select
from sqlalchemy.orm import Session

from app import tagging
from app.config import settings
from app.models import (CiPullNote, Delegation, Enrolment, Event, FlowStage, Item, Project,
                        ProjectTagHistory, utcnow)

READY = "ready"
STARTING = "starting"
BUILDING = "building"
WAITING_FOR_REVIEW = "waiting_for_review"
REVIEWING = "reviewing"
WAITING_FOR_REWORK = "waiting_for_rework"
BLOCKED = "blocked"
WAITING_TO_MERGE = "waiting_to_merge"

STAGES = (READY, STARTING, BUILDING, WAITING_FOR_REVIEW, REVIEWING, WAITING_FOR_REWORK,
          BLOCKED, WAITING_TO_MERGE)

#: Item columns whose change can move the item to another stage. `evidence` carries the merge
#: receipt and the PR url (`fleet.merge_landed` / `fleet.pr_recorded`), so a merge recorded
#: only as evidence still closes `waiting_to_merge`.
WATCHED = ("status", "claimed_by", "review_claimed_by", "evidence", "pr")


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite hands datetimes back naive; every stored time here is UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


# ---- what the forge said about the pull request (GRPH-3035) -------------------------------

#: The two answers that end `waiting_to_merge` without a drain receipt.
FORGE_MERGED = "merged"
FORGE_CLOSED = "closed"
_FORGE_WORDS = {FORGE_MERGED: "merged", FORGE_CLOSED: "closed without merging"}
_FORGE_NOTE = re.compile(
    r"^forge: pull request #(\d+) (merged|closed without merging) on GitHub at (\S+)")
#: A pull or merge request url: what comes before the marker names the repository.
_PR_REF = re.compile(
    r"https?://(\S+?)/(?:-/)?(?:pull|pull-requests|merge_requests)/(\d+)", re.IGNORECASE)
#: `CiPullNote` key prefix for an item whose pull request GitHub would not show.
MERGE_NOTE_PREFIX = "merge/"


_FORGE_COMMIT = re.compile(r" — merge commit ([0-9a-fA-F]{7,64}) \(GitHub's answer\)")


def forge_note(number: str, state: str, at: datetime, commit: str = "") -> str:
    """The note the CI pull writes when GitHub says a recorded PR merged or closed."""
    when = _aware(at).astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")
    sha = str(commit or "").strip()
    named = (f" — merge commit {sha} (GitHub's answer)"
             if state == FORGE_MERGED and re.fullmatch(r"[0-9a-fA-F]{7,64}", sha) else "")
    return (f"forge: pull request #{number} {_FORGE_WORDS[state]} on GitHub at {when}{named} — "
            "read from GitHub, not a drain merge receipt")


def _is_forge_note(entry) -> bool:
    return (isinstance(entry, dict) and entry.get("kind") == "note"
            and _FORGE_NOTE.match(str(entry.get("detail") or "")) is not None)


def waited_pr_url(item) -> str:
    """The pull request `item` is waiting on now, or "".

    The url stored on the item (`items.recorded_pr_url`), else the NEWEST pull request url in
    its evidence: an item delivered a second time records its second PR after its first. A
    `forge:` note is what GitHub said about a PR, not a record of one, so it never names the
    PR — a note written late about the old PR must not make the old PR current again.
    `item` is anything carrying `evidence`, `github_url` and `pr`.
    """
    from app.services import items as items_svc

    recorded = items_svc.recorded_pr_url(item)
    if recorded:
        return recorded
    found = ""
    for e in getattr(item, "evidence", None) or []:
        if not isinstance(e, dict) or _is_forge_note(e):
            continue
        url = str(e.get("url") or "").strip()
        if items_svc.is_pr_url(url):
            found = url
    return found


def _pr_ref(url) -> tuple[str, str] | None:
    """`(host/owner/repo, number)` of a pull request url, lower-cased; None for anything else."""
    m = _PR_REF.search(str(url or ""))
    return (m.group(1).lower(), m.group(2)) if m else None


def forge_outcome(item) -> tuple[str, datetime] | None:
    found = _forge_match(item)
    return None if found is None else (found[0], found[1])


def forge_commit(item) -> str:
    """The merge commit GitHub gave with the newest matching `forge: ... merged` note, or "".

    Only a merged answer carries one, and only the commit GitHub itself sent is read.
    """
    found = _forge_match(item)
    if found is None or found[0] != FORGE_MERGED:
        return ""
    m = _FORGE_COMMIT.search(str(found[2].get("detail") or ""))
    return m.group(1).lower() if m else ""


def _forge_match(item):
    """`(merged|closed, when, note)` from the newest `forge:` note about the pull request `item`
    records now, or None.

    A note about another pull request — the one the item had before it was reopened — says
    nothing about this one. The number must match, and so must the repository when the note
    carries its url. An item with no pull request left on the record but the note's own keeps
    the note: there is no other PR for it to be confused with.
    """
    current = _pr_ref(waited_pr_url(item))
    found = None
    for e in getattr(item, "evidence", None) or []:
        if not isinstance(e, dict) or e.get("kind") != "note":
            continue
        m = _FORGE_NOTE.match(str(e.get("detail") or ""))
        if m is None:
            continue
        if current is not None:
            noted = _pr_ref(e.get("url"))
            if m.group(1) != current[1] or (noted is not None and noted[0] != current[0]):
                continue
        text = m.group(3)
        try:
            when = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        except ValueError:
            continue
        found = (FORGE_MERGED if m.group(2) == "merged" else FORGE_CLOSED, _aware(when), e)
    return found


def merge_note_key(item_id: str) -> str:
    return f"{MERGE_NOTE_PREFIX}{item_id}"


def unread_merges(db: Session, ids) -> dict[str, str]:
    """item id -> why its pull request could not be read, for those of `ids` that have one."""
    ids = list(ids or ())
    if not ids:
        return {}
    out: dict[str, str] = {}
    for at in range(0, len(ids), _CHUNK):
        keys = [merge_note_key(i) for i in ids[at:at + _CHUNK]]
        for key, body in db.execute(select(CiPullNote.key, CiPullNote.body)
                                    .where(CiPullNote.key.in_(keys))):
            out[key[len(MERGE_NOTE_PREFIX):]] = body or "the pull request could not be read"
    return out


def _left_merge_wait_at(item: Item, started: datetime | None) -> datetime | None:
    """When GitHub says `item`'s PR merged or closed, never before the stage started."""
    seen = forge_outcome(item)
    if seen is None:
        return None
    return seen[1] if started is None or seen[1] >= started else started


def _seat_open(e: Enrolment, item_id: str, now: datetime) -> bool:
    """A seat bound to the item that nobody has registered on yet, still redeemable."""
    expires = _aware(e.expires_at)
    return (e.item_id == item_id and e.consumed_at is None and not e.revoked
            and (expires is None or expires > now))


def _handed_out(db: Session, item: Item) -> bool:
    """The item is handed to an agent that has not claimed it yet (GRPH-2977).

    A handout is either way a drain or planner gives an item to an agent before the agent
    holds it: an unlinked delegation (`delegate`), or a worker seat bound to the item that
    nobody has registered on (`mint_enrolment item=` / `delegate seat=`). Either one is the
    STARTING stage; a direct claim has neither, so it goes from ready straight to building.

    Read from the session's pending objects too, because the hook runs before the flush that
    inserts the delegation or seat that made it so.
    """
    now = utcnow()

    def unlinked(d: Delegation) -> bool:
        return (d.item_id == item.id and not d.agent_id and not d.closed_reason
                and not d.outcome)

    for o in db.new:
        if isinstance(o, Delegation) and unlinked(o):
            return True
        if isinstance(o, Enrolment) and _seat_open(o, item.id, now):
            return True
    rows = db.scalars(select(Delegation).where(
        Delegation.item_id == item.id, Delegation.agent_id.is_(None),
        Delegation.closed_reason.is_(None), Delegation.outcome.is_(None))).all()
    if any(unlinked(d) for d in rows):
        return True
    seats = db.scalars(select(Enrolment).where(
        Enrolment.item_id == item.id, Enrolment.consumed_at.is_(None),
        Enrolment.revoked.is_(False))).all()
    return any(_seat_open(e, item.id, now) for e in seats)


def _built_before(db: Session, item: Item) -> bool:
    """Has this item been in flow past the claim? Then a return to ready is rework."""
    if item.bounce_pinned_to or (item.bounce_reason or "").strip():
        return True
    return db.scalar(select(FlowStage.id).where(
        FlowStage.item_id == item.id,
        FlowStage.stage.in_((BUILDING, WAITING_FOR_REVIEW, REVIEWING))).limit(1)) is not None


def stage_for(db: Session, item: Item) -> str | None:
    """The stage `item` is in now, or None when it is in none.

    None is before flow (a `backlog` item never built) or after it (a `done` item whose merge
    landed, or that has no pull request on the record to wait for).
    """
    from app.services import fleet as fleet_svc

    status = item.status or "backlog"
    if status == "in_progress":
        return BUILDING
    if status == "review":
        return REVIEWING if item.review_claimed_by else WAITING_FOR_REVIEW
    if status == "blocked":
        return BLOCKED
    if status == "done":
        if (fleet_svc.pr_recorded(item) and not fleet_svc.merge_landed(item)
                and forge_outcome(item) is None):
            return WAITING_TO_MERGE
        return None
    # backlog / next: not held by anybody.
    if _handed_out(db, item):
        return STARTING
    if _built_before(db, item):
        return WAITING_FOR_REWORK
    return READY if status == "next" else None


def _open_row(db: Session, item_id: str) -> FlowStage | None:
    for o in db.new:
        if isinstance(o, FlowStage) and o.item_id == item_id and o.ended_at is None:
            return o
    return db.scalars(select(FlowStage).where(
        FlowStage.item_id == item_id, FlowStage.ended_at.is_(None))
        .order_by(FlowStage.started_at.desc(), FlowStage.id.desc())).first()


def record(db: Session, item: Item, *, at: datetime | None = None) -> FlowStage | None:
    """THE recorder. Close the item's open stage and open the one it is in now.

    Idempotent per stage: an item already in the stage it would enter writes nothing. Does not
    commit; the caller's transaction (or the flush that called it) carries the rows.
    Returns the open row after the call, or None when the item is in no stage.
    """
    if item is None or not item.id or not item.project_id:
        return None
    at = at or utcnow()
    stage = stage_for(db, item)
    current = _open_row(db, item.id)
    if current is not None and current.stage == stage:
        return current
    if current is not None:
        # Never before it started: a clock read out of order must not write a negative stage.
        started = _aware(current.started_at)
        current.ended_at = at if started is None or at >= started else started
        if current.stage == WAITING_TO_MERGE and stage is None:
            # GRPH-3035. GitHub said when the PR merged or closed; the stage ended then, not
            # when the pull got round to asking.
            current.ended_at = _left_merge_wait_at(item, started) or current.ended_at
    if stage is None:
        return None
    row = FlowStage(project_id=item.project_id, item_id=item.id, stage=stage, started_at=at,
                    derived=False)
    db.add(row)
    return row


def _changed(item: Item) -> bool:
    state = inspect(item)
    if state.pending or state.transient:
        return True
    return any(state.attrs[name].history.has_changes() for name in WATCHED)


def _on_flush(session: Session, _ctx, _instances) -> None:
    """Route every item status/claim change in this flush through `record()`."""
    targets: dict[str, Item] = {}
    for obj in list(session.new) + list(session.dirty):
        if isinstance(obj, Item) and obj.id and _changed(obj):
            targets[obj.id] = obj
        elif isinstance(obj, Delegation) and obj.item_id:
            st = inspect(obj)
            if st.pending or any(st.attrs[n].history.has_changes()
                                 for n in ("agent_id", "closed_reason", "outcome")):
                item = session.get(Item, obj.item_id)
                if item is not None:
                    targets.setdefault(item.id, item)
        elif isinstance(obj, Enrolment) and obj.item_id:
            # A seat bound to the item is a handout when minted and stops being one when
            # revoked. Its consumption is NOT watched: the bound claim that follows the
            # registration moves the item to building, and recording the gap between the
            # two commits would write a spurious return to ready.
            st = inspect(obj)
            if st.pending or st.attrs["revoked"].history.has_changes():
                item = session.get(Item, obj.item_id)
                if item is not None:
                    targets.setdefault(item.id, item)
    if not targets:
        return
    with session.no_autoflush:
        for item in targets.values():
            if item in session.deleted:
                continue
            record(session, item)


event.listen(Session, "before_flush", _on_flush)


# ---- reading -----------------------------------------------------------------------------

def rows_for(db: Session, item_id: str) -> list[FlowStage]:
    return list(db.scalars(select(FlowStage).where(FlowStage.item_id == item_id)
                           .order_by(FlowStage.started_at, FlowStage.id)).all())


#: `db.info` key of the map `batched_review_since` warms: item id -> start of its stay.
_REVIEW_SINCE = "gb_review_since"
_REVIEW_STAGES = (WAITING_FOR_REVIEW, REVIEWING)
_CHUNK = 500


def _stay_start(rows: list[FlowStage]) -> datetime | None:
    """The start of the unbroken run of review stages that ends `rows` (oldest first)."""
    since = None
    for row in reversed(rows):
        if row.stage not in _REVIEW_STAGES:
            break
        since = row.started_at
    return _aware(since)


def review_since(db: Session, item: Item) -> datetime | None:
    """When `item` entered its CURRENT stay in review, or None when the record cannot say.

    A stay in review is an unbroken run of `waiting_for_review` and `reviewing` rows: a
    reviewer claiming the item, or a claim lapsing, moves it between the two and does not
    restart the stay. A bounce and a rebuild do. None for an item that is not in review, and
    for one that entered review before the recorder existed and has no row for it: that age
    is unknown, and the caller must not read it as "just arrived" (GRPH-2955).
    """
    if item is None or item.status != "review":
        return None
    warmed = db.info.get(_REVIEW_SINCE)
    if warmed is not None and item.id in warmed:
        return warmed[item.id]
    return _stay_start(rows_for(db, item.id))


@contextmanager
def batched_review_since(db: Session, items: list[Item]):
    """Answer `review_since` for a page of rows from one read per chunk, not one per row.

    The review listing a drain polls renders every row in review; a statement per row is the
    N+1 `items.batched_row_lookups` exists to stop. The map is dropped on exit, like
    `waits.batched`, so no later read is served a time from rows that have since changed.
    """
    ids = [i.id for i in items if i.status == "review"]
    found: dict[str, list[FlowStage]] = {i: [] for i in ids}
    for at in range(0, len(ids), _CHUNK):
        for row in db.scalars(select(FlowStage)
                              .where(FlowStage.item_id.in_(ids[at:at + _CHUNK]))
                              .order_by(FlowStage.started_at, FlowStage.id)):
            found[row.item_id].append(row)
    db.info[_REVIEW_SINCE] = {i: _stay_start(rows) for i, rows in found.items()}
    try:
        yield
    finally:
        db.info.pop(_REVIEW_SINCE, None)


def item_timeline(db: Session, item: Item, *, now: datetime | None = None) -> dict:
    """An item's stages, each with its hours, and the totals they add up to.

    `ready_to_merged_hours` runs from the first stage's start to the last stage's end and is
    None while a stage is still open: an item still in flow has no total yet, which is not
    zero. `handout_to_merged_hours` starts at the handout and is None for the same reason.

    THE HANDOUT (GRPH-2977) is whichever comes first: a drain or planner hands the item to
    an agent (the first `starting` row) or somebody claims it directly (the first `building`
    row). It is the start of the first row past ready, so a block or a withdrawn handout
    before it does not move it, and an item that went straight to building has its handout
    at the claim. `handout_at` is None for an item never handed out, and so is
    `handout_to_merged_hours`: no handout is not a zero-hour one.
    """
    rows = rows_for(db, item.id)
    now = now or utcnow()
    stages = []
    for r in rows:
        start, end = _aware(r.started_at), _aware(r.ended_at)
        stages.append({
            "stage": r.stage, "started_at": start.isoformat() if start else None,
            "ended_at": end.isoformat() if end else None,
            "hours": ((end or now) - start).total_seconds() / 3600 if start else None,
            "open": end is None, "derived": bool(r.derived),
        })
    closed = bool(rows) and all(r.ended_at is not None for r in rows)
    handout_at = handout_of(rows)
    total = handout = None
    if closed:
        first, last = _aware(rows[0].started_at), _aware(rows[-1].ended_at)
        total = (last - first).total_seconds() / 3600
        if handout_at is not None:
            handout = (last - handout_at).total_seconds() / 3600
    return {"item": item.key, "stages": stages, "ready_to_merged_hours": total,
            "handout_at": handout_at.isoformat() if handout_at else None,
            "handout_to_merged_hours": handout, "measured": bool(rows)}


#: The stages an item can only be in once it has been handed out or claimed.
_PAST_HANDOUT = (STARTING, BUILDING, WAITING_FOR_REVIEW, REVIEWING, WAITING_FOR_REWORK,
                 WAITING_TO_MERGE)


def handout_of(rows: list[FlowStage]) -> datetime | None:
    """When the item was handed out: the start of its first row past ready, or None."""
    return next((_aware(r.started_at) for r in rows if r.stage in _PAST_HANDOUT), None)


# ---- backfill ----------------------------------------------------------------------------

#: The audit actions that say which stage an item went into, for history older than the
#: recorder. `update_item` and `release_item` say it through the status they carry.
_ACTION_STAGE = {
    "claim_next": BUILDING, "claim_item": BUILDING, "claim_cluster": BUILDING,
    "next_cluster": BUILDING,
    "claim_review": REVIEWING,
    "bounce": WAITING_FOR_REWORK,
    "claim_requeued_offline": WAITING_FOR_REWORK,
    "delegate": STARTING,
}
_STATUS_STAGE = {"in_progress": BUILDING, "review": WAITING_FOR_REVIEW, "blocked": BLOCKED,
                 "next": READY}


def _event_stage(action: str, status: str | None) -> str | None:
    """The stage an audit row put its item in. `status` is the row's `meta.status`, if any."""
    if action in _ACTION_STAGE:
        return _ACTION_STAGE[action]
    if action == "sign_off" or status == "done":
        return "done"
    if action in ("update_item", "release_item") and status in _STATUS_STAGE:
        return _STATUS_STAGE[status]
    if action == "release_item":
        return READY
    return None


def _status_of(db: Session):
    """`meta.status` as SQL text, without sending `meta` to the app.

    On Postgres `->>` decodes every escape it passes, and raises on one with no text form (a
    NUL or half a surrogate pair in a pasted receipt). One such row would fail the backfill at
    every boot, so the escapes are neutralised first. A status is plain ASCII and has none.
    """
    if db.get_bind().dialect.name != "postgresql":
        return Event.meta["status"].as_string()
    return cast(func.replace(cast(Event.meta, Text), "\\u", "\\/"), JSON)["status"].as_string()


def _read_log(db: Session, refs: dict[str, str]) -> dict[str, list[tuple[datetime, str]]]:
    """Item id -> its (time, stage) steps in log order, for the items `refs` names.

    ONE pass over the log, however many items there are: `events.target_id` has no index, so
    each filtered read is a full scan. Only rows that can name a stage are read, and of those
    only four short columns. `meta` carries an item's whole evidence on each row, gigabytes
    on a busy box, and this runs at boot.
    """
    status = _status_of(db)
    rows = db.execute(
        select(Event.target_id, Event.ts, Event.action,
               case((Event.action.in_(("update_item", "release_item")), status))
               .label("status"))
        .where(or_(Event.action.in_((*_ACTION_STAGE, "sign_off", "release_item")),
                   and_(Event.action == "update_item", status.in_((*_STATUS_STAGE, "done")))))
        .order_by(Event.ts, Event.id))
    out: dict[str, list[tuple[datetime, str]]] = {}
    for target, ts, action, value in rows:
        item_id = refs.get(target)
        stage = _event_stage(action, value) if item_id else None
        if stage is not None:
            out.setdefault(item_id, []).append((_aware(ts), stage))
    return out


def backfill(db: Session, *, project_id: str | None = None) -> int:
    """Rebuild stage rows from the event log, marked `derived`. Returns rows written.

    Once per item: an item that already has a derived row is skipped, so a second run writes
    nothing. History stops where the live record starts — the first live row's start — so the
    two never overlap. An item the log says nothing about gets nothing, not an invented
    stage.

    Reads the log once (`_read_log`), then writes and commits a chunk of items at a time. A
    run that dies part way keeps the chunks it finished, and the next run skips them.
    """
    stmt = select(Item.id, Item.number, Item.project_id).order_by(Item.id)
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    horizon = retention_horizon(db)
    items = db.execute(stmt).all()
    # The log names an item by its key at the time, which a tag change makes different from
    # the stored id. A tag is never reused, so every tag the project has held is safe to match.
    tags: dict[str, list[str]] = {}
    for model, column in ((ProjectTagHistory, ProjectTagHistory.project_id), (Project, Project.id)):
        for pid, tag in db.execute(select(column, model.tag)):
            tags.setdefault(pid, []).append(tag)
    refs = {tagging.render(tag, "item", number): item_id
            for item_id, number, pid in items for tag in tags[pid]}
    refs.update({item_id: item_id for item_id, _number, _pid in items})
    log = _read_log(db, refs)
    ids = [item_id for item_id, _number, _pid in items if item_id in log]
    written = 0
    for at in range(0, len(ids), _CHUNK):
        written += _backfill_chunk(db, ids[at:at + _CHUNK], log, horizon)
        db.commit()
    return written


def _backfill_chunk(db: Session, ids: list[str], log: dict[str, list[tuple[datetime, str]]],
                    horizon: datetime | None) -> int:
    from app.services import fleet as fleet_svc

    rows_by: dict[str, list[FlowStage]] = {i: [] for i in ids}
    for row in db.scalars(select(FlowStage).where(FlowStage.item_id.in_(ids))
                          .order_by(FlowStage.started_at, FlowStage.id)):
        rows_by[row.item_id].append(row)
    written = 0
    for item in db.scalars(select(Item).where(Item.id.in_(ids))).all():
        rows = rows_by[item.id]
        if any(r.derived for r in rows):
            continue
        cutoff = _aware(rows[0].started_at) if rows else None
        steps: list[tuple[datetime, str | None]] = []
        built = False
        for ts, stage in log[item.id]:
            if cutoff is not None and ts >= cutoff:
                break
            if stage == "done":
                stage = (WAITING_TO_MERGE if fleet_svc.pr_recorded(item) else None)
            elif stage == READY and built:
                stage = WAITING_FOR_REWORK
            if stage in (BUILDING, WAITING_FOR_REVIEW, REVIEWING):
                built = True
            if steps and steps[-1][1] == stage:
                continue
            steps.append((ts, stage))
        if not steps:
            continue
        new_rows = []
        for i, (ts, stage) in enumerate(steps):
            if stage is None:
                continue
            end = steps[i + 1][0] if i + 1 < len(steps) else cutoff
            if horizon is not None and end is not None and end < horizon:
                # Past retention: the purge would delete it, so writing it would only bring
                # back a row the record already reports as not measured.
                continue
            new_rows.append(FlowStage(project_id=item.project_id, item_id=item.id,
                                      stage=stage, started_at=ts, ended_at=end, derived=True))
        if new_rows and new_rows[-1].ended_at is None and cutoff is None:
            # The last derived stage is still open. Leave it open only if the item is still
            # in it; otherwise it ended when the item was last written.
            if stage_for(db, item) != new_rows[-1].stage:
                last = _aware(item.updated_at) or utcnow()
                started = _aware(new_rows[-1].started_at)
                forge = (_left_merge_wait_at(item, started)
                         if new_rows[-1].stage == WAITING_TO_MERGE else None)
                new_rows[-1].ended_at = forge or max(last, started)
        for r in new_rows:
            db.add(r)
        written += len(new_rows)
    return written


#: The audit action that says this box's history has been backfilled, start to finish.
BACKFILLED = "flow_stages_backfilled"


def backfill_complete(db: Session) -> bool:
    return db.scalar(select(Event.id).where(Event.action == BACKFILLED).limit(1)) is not None


def backfill_once(db: Session) -> int | None:
    """Backfill the whole box the first time, and record that it finished. Commits.

    Returns the rows written, or None when an earlier run already finished. The marker is
    written only after every item was read, so a run that fails is tried again at the next
    boot and `coverage` keeps saying the older period is not measured until one succeeds.
    """
    if backfill_complete(db):
        return None
    written = backfill(db)
    db.add(Event(actor_type="system", actor_label="flow_stages", surface="system",
                 action=BACKFILLED, target_type="flow_stages", meta={"written": written}))
    db.commit()
    return written


# ---- retention ---------------------------------------------------------------------------

#: The audit action the purge writes. Its `meta.horizon` is the instant before which rows
#: were deleted, so raising the setting later cannot make a purged period read as measured.
PURGED = "flow_stages_purged"


def retention_days() -> int:
    return int(getattr(settings, "flow_stage_retention_days", 180))


def _retention_cutoff(now: datetime | None = None) -> datetime | None:
    days = retention_days()
    if days <= 0:
        return None
    return (now or utcnow()) - timedelta(days=days)


def _purged_horizon(db: Session) -> datetime | None:
    """The latest horizon a purge recorded, or None if no row was ever purged."""
    best = None
    for meta in db.scalars(select(Event.meta).where(Event.action == PURGED)).all():
        raw = meta.get("horizon") if isinstance(meta, dict) else None
        if not raw:
            continue
        try:
            at = _aware(datetime.fromisoformat(raw))
        except (TypeError, ValueError):
            continue
        if best is None or at > best:
            best = at
    return best


def retention_horizon(db: Session, *, now: datetime | None = None) -> datetime | None:
    """Before this instant the record no longer holds every row: the later of the current
    setting's cutoff and the latest horizon a purge actually deleted to. None: nothing lost."""
    marks = [m for m in (_retention_cutoff(now), _purged_horizon(db)) if m is not None]
    return max(marks) if marks else None


def purge_expired(db: Session, *, now: datetime | None = None) -> int:
    """Delete closed stage rows that ended before the retention cutoff. Returns rows deleted.

    An open row is never deleted: the item is still in that stage. When anything is deleted
    the horizon is written to the event log, so `coverage` keeps reporting the period as not
    measured even if the setting is raised afterwards. Commits.
    """
    cutoff = _retention_cutoff(now)
    if cutoff is None:
        return 0
    res = db.execute(delete(FlowStage).where(FlowStage.ended_at.is_not(None),
                                             FlowStage.ended_at < cutoff))
    deleted = int(res.rowcount or 0)
    if deleted:
        db.add(Event(actor_type="system", actor_label="flow_stages", surface="system",
                     action=PURGED, target_type="flow_stages",
                     meta={"horizon": cutoff.isoformat(), "deleted": deleted,
                           "retention_days": retention_days()}))
    db.commit()
    return deleted


def coverage(db: Session, project_id: str, start: datetime, end: datetime | None = None, *,
             now: datetime | None = None) -> dict:
    """Whether the stage record measures the period `[start, end)` for a project.

    `measured_from` is the later of the retention horizon and the start of what the record
    could ever know: the first event the log holds for the project or its first stage row,
    whichever is earlier. A period starting before it is not measured, and `reason` says why
    (`retention`: its rows were deleted; `log`: the log no longer covers it; `backfill`: the
    log may cover it, but `backfill_once` has not finished, so only time from the first live
    row on is measured). A reader shows such a period as not measured, never as zero hours.
    """
    first_event = db.scalar(select(func.min(Event.ts)).where(Event.project_id == project_id))
    first_row = db.scalar(select(func.min(FlowStage.started_at))
                          .where(FlowStage.project_id == project_id))
    known = [t for t in (_aware(first_event), _aware(first_row)) if t is not None]
    log_from = min(known) if known else None
    horizon = retention_horizon(db, now=now)
    start = _aware(start)
    measured_from, reason = log_from, "log"
    if horizon is not None and log_from is not None and horizon > log_from:
        measured_from, reason = horizon, "retention"
    if log_from is not None and not backfill_complete(db):
        # The log's start is only the record's start once the log has been read. A derived
        # row does not count here: an unfinished run has written some items' and not others'.
        live_from = _aware(db.scalar(select(func.min(FlowStage.started_at)).where(
            FlowStage.project_id == project_id, FlowStage.derived.is_(False))))
        if live_from is None or live_from > measured_from:
            measured_from, reason = live_from, "backfill"
    measured = measured_from is not None and start >= measured_from
    return {"measured": measured,
            "measured_from": measured_from.isoformat() if measured_from else None,
            "reason": None if measured else reason,
            "start": start.isoformat(), "end": _aware(end).isoformat() if end else None}
