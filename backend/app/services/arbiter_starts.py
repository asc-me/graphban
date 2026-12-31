"""A stored record of each arbiter start (GRPH-3425, GRPH-P163).

The start is written in the transaction that mints the arbiter's key (`fleet.mint_fleet_key`
with an `arbiter_seat`), so two callers asking for the same question at the same moment get
one key between them: `arbiter_starts.open_slot` is unique while a start has no ending.

A refusal here is a 409, never a 403. An installed watcher treats a 403 on the key as final and
leaves the question to the person for good (`watcher.cycle_rulings`, GRPH-3214); on a 409 it
retires the seat and looks again next cycle. Neither refusal uses up a try.

A start with no ending is given up `GIVE_UP_SECONDS` after it began, and that counts as one of
the question's `rulings.MAX_TRIES` tries. It is settled when the wanted list is read, when a
start is asked for, or when an ending is reported: no background job.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import ArbiterStart, Item, utcnow
from app.services import arbiter_config

#: How long a start with no ending stands before it is given up. The watcher stops its own
#: child at `rulings.WORKING_SECONDS` (15 minutes) and its report can arrive late, so this
#: leaves a margin after that.
GIVE_UP_SECONDS = 20 * 60
GAVE_UP = "gave_up"
ONE_START_RULE = "arbiter.one_start_per_question"
TURNED_OFF_RULE = "arbiter.turned_off"


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _slot(question_id: str, version: str) -> str:
    return f"{question_id}:{version}"


def open_start(db: Session, question_id: str, version: str) -> ArbiterStart | None:
    return db.scalars(select(ArbiterStart).where(
        ArbiterStart.open_slot == _slot(question_id, version))).first()


def open_question_ids(db: Session, project_id: str) -> set[str]:
    """Ids of the questions in the project with a start that has no ending yet."""
    return set(db.scalars(select(ArbiterStart.question_id).where(
        ArbiterStart.project_id == project_id, ArbiterStart.open_slot.is_not(None))))


def settle(db: Session, *, project_id: str | None = None, question: Item | None = None,
           now: datetime | None = None) -> int:
    """Give up every start with no ending that began more than `GIVE_UP_SECONDS` ago, for one
    project or one question. Each is closed as `gave_up` and counts as one try on its version
    (`rulings.record_try`, ended `timed_out`). Returns how many were given up."""
    from app.services import rulings

    now = now or utcnow()
    cutoff = now - timedelta(seconds=GIVE_UP_SECONDS)
    q = select(ArbiterStart).where(ArbiterStart.open_slot.is_not(None))
    if question is not None:
        q = q.where(ArbiterStart.question_id == question.id)
    elif project_id is not None:
        q = q.where(ArbiterStart.project_id == project_id)
    stale = [s for s in db.scalars(q).all() if _aware(s.started_at) <= cutoff]
    for s in stale:
        s.ending, s.ended_at, s.open_slot = GAVE_UP, now, None
        db.flush()
        item = db.get(Item, s.question_id)
        try:
            if item is None:
                raise rulings.ArbiterTryRefused("question gone")
            rulings.record_try(
                db, s.project_id, item.key, model=s.model, harness=s.harness, ended="timed_out",
                detail=f"no ending {GIVE_UP_SECONDS // 60} minutes after it started; given up",
                question_version=s.question_version, seat=s.seat_id, _gave_up=True)
        except rulings.ArbiterTryRefused:
            db.commit()
    return len(stale)


def begin(db: Session, *, project, question: Item, seat_id: str, machine: str = "",
          model: str = "", harness: str = "") -> ArbiterStart:
    """Record a start on the question's current version, in the caller's transaction (not
    committed here). Refused with a 409, and nothing written, when the arbiter is no longer on
    for the project or the question version already has a start with no ending."""
    from app.errors import Refused
    from app.services import rulings

    if not arbiter_config.arbiter_is_on(db, project):
        raise Refused(409, "the arbiter is turned off for this project (or for the server it "
                      "follows); no arbiter key was minted", rule_id="arbiter.turned_off",
                      hint="the watcher retires this seat and looks again next cycle")
    settle(db, question=question)
    version = rulings.question_version(question)
    if open_start(db, question.id, version) is not None:
        raise Refused(409, f"{question.key} already has an arbiter running on this version of "
                      "the question; one start at a time", rule_id="arbiter.one_start_per_question",
                      hint="the watcher retires this seat and looks again next cycle")
    row = ArbiterStart(project_id=project.id, question_id=question.id, question_version=version,
                       seat_id=seat_id, machine=(machine or "")[:200], model=(model or "")[:200],
                       harness=(harness or "")[:200], started_at=utcnow(),
                       open_slot=_slot(question.id, version))
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError as e:
        # The race: another caller's start landed between the check and the insert.
        raise Refused(409, f"{question.key} already has an arbiter running on this version of "
                      "the question; one start at a time", rule_id="arbiter.one_start_per_question",
                      hint="the watcher retires this seat and looks again next cycle") from e
    return row


def note_launch(db: Session, question_id: str, version: str, seat: str, *, model: str,
                harness: str) -> None:
    """The watcher's `started` report: fill the open start's model and harness when empty."""
    row = open_start(db, question_id, version)
    if row is None or (seat and row.seat_id != seat):
        return
    if model and not row.model:
        row.model = model[:200]
    if harness and not row.harness:
        row.harness = harness[:200]


def close(db: Session, question_id: str, version: str, *, seat: str = "", ending: str,
          gave_up: bool = False) -> str:
    """End the start an ending belongs to. Returns `closed`, `late` (that seat's start was
    already given up: the ending adds no try and touches no other start) or `none` (no start
    recorded, as with an older watcher).

    An ending that names its seat closes only that seat's start, never a newer one."""
    if seat:
        row = db.scalars(select(ArbiterStart).where(
            ArbiterStart.question_id == question_id, ArbiterStart.question_version == version,
            ArbiterStart.seat_id == seat)).first()
        if row is None:
            return "none"
        if row.open_slot is None:
            return "late" if row.ending == GAVE_UP and not gave_up else "none"
    else:
        row = open_start(db, question_id, version)
        if row is None:
            return "none"
    row.ending, row.ended_at, row.open_slot = ending, utcnow(), None
    return "closed"
