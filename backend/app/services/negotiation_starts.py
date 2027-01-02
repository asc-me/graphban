"""Starting an agent on a turn of a contract negotiation (GRPH-3675, GRPH-P174 "Running the
agents").

The arbiter's watcher asks, the server chooses. `waiting_turns` lists every `running`
negotiation whose current turn has no agent on it, oldest first. `start_one` records the start
and makes the seat and the side's negotiation key in one transaction, as
`arbiter_starts.start_one` does for a question. `record_end` is how an agent ended.

Rules:
- One limit: arbiter starts and negotiation starts count together (`arbiter_starts.
  shared_open_count`) under the arbiter's lock. A start is refused while any arbiter question
  is waiting and could start, and uses the arbiter's model and its frontier-or-S check.
- A start with no ending is given up `GIVE_UP_SECONDS` (20 minutes) after it began. A turn
  already stored counts as finished (`taken`) whatever the process did, so a dead agent
  leaves the earlier turns saved and the turn open for another agent.
- Two failures on one turn tell a person once: a question in the linking project, shown in
  both projects' Triage (as `negotiation_questions` does), offering `Try again`.
- A pause (`arbiter_pause`) stops these starts too and uses up no try.
- A refused or failed start leaves no seat, key or start record; a refusal is a 409.
- The arbiter being off for a project does not matter here.
"""
# area: fleet
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import String, cast, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (ContractNegotiation, Item, NegotiationStart, Project, ProjectLink,
                        utcnow)
from app.services import arbiter_config, arbiter_pause, arbiter_starts
from app.services import negotiation_questions as nq

GIVE_UP_SECONDS = arbiter_starts.GIVE_UP_SECONDS
GAVE_UP = "gave_up"
TAKEN = "taken"
FAILURES = ("exited", "timed_out", "failed_to_start", GAVE_UP)
REPORTABLE = FAILURES[:3] + arbiter_pause.PAUSE_ENDINGS
MAX_FAILURES = 2
ONE_START_RULE = "negotiation.one_start_per_turn"
NOT_TURN_RULE = "negotiation.not_this_turn"
BEHIND_ARBITER_RULE = "negotiation.behind_arbiter"
NEEDS_PERSON_RULE = "negotiation.needs_person"
CAUSE = "agent_failed"


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _slot(neg_id: str, side: str, rnd: int) -> str:
    return f"{neg_id}:{side}:{rnd}"


def open_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(NegotiationStart).where(
        NegotiationStart.open_slot.is_not(None))) or 0


def open_start(db: Session, neg: ContractNegotiation) -> NegotiationStart | None:
    if neg.turn_side is None:
        return None
    return db.scalars(select(NegotiationStart).where(
        NegotiationStart.open_slot == _slot(neg.id, neg.turn_side, neg.rounds))).first()


def _turn_is_open(neg: ContractNegotiation | None, row: NegotiationStart) -> bool:
    from app.services.negotiations import TURN_STATES

    return (neg is not None and neg.state in TURN_STATES and neg.turn_side == row.side
            and neg.rounds == row.round)


# ── Person questions ──────────────────────────────────────────────────────────────────

def _questions(db: Session, neg_id: str, rnd: int) -> list[Item]:
    """Every question this module filed for the turn, answered or not."""
    out = []
    for it in db.scalars(select(Item).where(
            Item.decision.isnot(None), cast(Item.tags, String).like('%"contract-clause"%'),
            cast(Item.decision, String).like(f'%"{CAUSE}"%'))):
        info = (it.decision or {}).get("negotiation") if isinstance(it.decision, dict) else None
        if isinstance(info, dict) and info.get("id") == neg_id and info.get("round") == rnd \
                and info.get("cause") == CAUSE:
            out.append(it)
    return out


def _answered(it: Item) -> bool:
    return it.status == "done" or bool((it.decision or {}).get("answer"))


def _answered_at(it: Item) -> datetime | None:
    """When the person answered this question, from the stored answer, never `updated_at`
    (a later edit to the answered ticket must not move the clock)."""
    answer = (it.decision or {}).get("answer")
    if not isinstance(answer, dict):
        return None
    # A system close (negotiation stopped, or the turn was taken) is not a person
    # clearing the failures with `Try again`.
    if answer.get("closed") or (answer.get("choice") or "") != "Try again":
        return None
    iso = answer.get("at_iso")
    if isinstance(iso, str) and iso:
        try:
            return _aware(datetime.fromisoformat(iso))
        except ValueError:
            pass
    at = answer.get("at")
    if isinstance(at, (int, float)):
        return datetime.fromtimestamp(at, tz=timezone.utc)
    return None


def failures_on_turn(db: Session, neg_id: str, rnd: int) -> int:
    """Failed starts on the turn that a person has not yet cleared with `Try again`."""
    since = None
    for it in _questions(db, neg_id, rnd):
        at = _answered_at(it)
        if at is not None and (since is None or at > since):
            since = at
    rows = db.scalars(select(NegotiationStart).where(
        NegotiationStart.negotiation_id == neg_id, NegotiationStart.round == rnd,
        NegotiationStart.ending.in_(FAILURES)))
    return sum(1 for r in rows
               if since is None or (r.ended_at is not None and _aware(r.ended_at) > since))


def needs_person(db: Session, neg: ContractNegotiation) -> bool:
    return failures_on_turn(db, neg.id, neg.rounds) >= MAX_FAILURES


def _tell_person(db: Session, neg: ContractNegotiation, row: NegotiationStart) -> bool:
    """File the one question, in the linking project; no commit. Not again while one is open.
    Returns whether it filed one."""
    if any(not _answered(q) for q in _questions(db, neg.id, row.round)):
        return False
    link = db.get(ProjectLink, neg.link_id)
    lines = [f"The {row.side} side's agent failed twice on turn {row.round + 1} of the contract "
             "negotiation, so no further agent is started.", ""]
    for r in db.scalars(select(NegotiationStart).where(
            NegotiationStart.negotiation_id == neg.id, NegotiationStart.round == row.round,
            NegotiationStart.ending.in_(FAILURES)).order_by(NegotiationStart.started_at)):
        lines.append(f"- {r.ending}" + (f": {r.detail}" if r.detail else ""))
    nq.ask_agent_failed(db, neg, link, row.side, row.round, "\n".join(lines))
    return True


# ── Settling ──────────────────────────────────────────────────────────────────────────

def settle(db: Session, now: datetime | None = None, defer=None) -> int:
    """Close every start with no ending whose turn was stored (`taken`, no try) and give up
    those past `GIVE_UP_SECONDS` (one failure). In the caller's transaction; returns how many
    were closed."""
    now = now or utcnow()
    cutoff = now - timedelta(seconds=GIVE_UP_SECONDS)
    n = 0
    for row in db.scalars(select(NegotiationStart).where(
            NegotiationStart.open_slot.is_not(None))).all():
        neg = db.get(ContractNegotiation, row.negotiation_id)
        if not _turn_is_open(neg, row):
            ending = TAKEN
        elif _aware(row.started_at) <= cutoff:
            ending = GAVE_UP
            row.detail = row.detail or f"no ending {GIVE_UP_SECONDS // 60} minutes after it started"
        else:
            continue
        row.ending, row.ended_at, row.open_slot = ending, now, None
        db.flush()
        n += 1
        if ending == TAKEN and neg is not None:
            nq.close_agent_failed(db, neg.id, reason="the turn was taken",
                                  side=row.side, round=row.round, defer=defer)
        elif ending == GAVE_UP and failures_on_turn(db, neg.id, row.round) >= MAX_FAILURES:
            _tell_person(db, neg, row)
    return n


# ── Why nothing is running ────────────────────────────────────────────────────────────

def _behind_arbiter(db: Session) -> int:
    """Arbiter questions waiting that an arbiter could start now."""
    from app.services import arbiter_queue, rulings

    projects = arbiter_queue.covered_projects(db)
    if not projects:
        return 0
    running = set(db.scalars(select(arbiter_starts.ArbiterStart.question_id).where(
        arbiter_starts.ArbiterStart.open_slot.is_not(None))))
    return sum(1 for item, _row in rulings.wanted_rows(db, [p.id for p in projects])
               if item.id not in running)


def idle_reason(db: Session, now: datetime | None = None) -> dict | None:
    """Why no negotiation agent can start, for the whole server, in words; None when one can.
    `{reason, text, resume_at, machine}`. `reason`: no_model, no_machine, out_of_quota,
    signed_out, behind_arbiter."""
    from app.services import arbiter_status

    now = now or utcnow()
    problem = None
    stored = arbiter_config.read(db)["model"]
    if not stored.strip():
        problem = ("no_model", "No agent is coming: no arbiter model is chosen for the server")
    elif arbiter_config.model_problem(stored) is not None:
        problem = ("no_model", "No agent is coming: the arbiter's model is not at frontier or S")
    if problem:
        return {"reason": problem[0], "text": problem[1], "resume_at": None, "machine": None}
    whole = arbiter_status.watcher_state(db, now)
    if whole["state"] == arbiter_status.NOT_SET_UP:
        return {"reason": "no_machine", "resume_at": None, "machine": None,
                "text": "No agent is coming: no machine is set up to run agents"}
    if whole["state"] == arbiter_status.NOT_CHECKING_IN:
        return {"reason": "no_machine", "resume_at": None, "machine": None,
                "text": "No agent is coming: no machine has checked in lately"}
    if whole["state"] == arbiter_status.PAUSED:
        why = whole["reason"]
        at = _aware(whole["resume_at"]).strftime("%Y-%m-%d %H:%M UTC")
        what = ("out of quota until " + at if why == "out_of_quota"
                else f"signed out on {whole['machine']}; it tries again at {at}")
        return {"reason": why, "resume_at": whole["resume_at"], "machine": whole["machine"],
                "text": f"No agent is coming: the arbiter's model is {what}"}
    waiting = _behind_arbiter(db)
    if waiting:
        return {"reason": "behind_arbiter", "resume_at": None, "machine": None,
                "text": f"No agent is coming yet: {waiting} arbiter question"
                        f"{'s are' if waiting != 1 else ' is'} waiting to start first"}
    return None


def why_not_running(db: Session, neg: ContractNegotiation,
                    now: datetime | None = None) -> dict | None:
    """Why a negotiation has no agent running, or None when one is (or nobody is to answer:
    `needs_person`, `ready_to_sign`, signed and stopped say so in their own state)."""
    if neg.state == "waiting_for_work":
        return {"reason": "waiting_for_work", "resume_at": None, "machine": None,
                "text": "Waiting for work shared by both projects"}
    if neg.state != "running" or neg.turn_side is None:
        return None
    if open_start(db, neg) is not None:
        return None
    if needs_person(db, neg):
        return {"reason": "needs_person", "resume_at": None, "machine": None,
                "text": "The agent failed twice on this turn; a person has been asked"}
    return idle_reason(db, now)


def waiting_turns(db: Session, now: datetime | None = None, defer=None) -> list[dict]:
    """Running negotiations with no agent on the current turn, oldest first."""
    now = now or utcnow()
    settle(db, now, defer=defer)
    db.commit()
    started = {r.open_slot for r in db.scalars(select(NegotiationStart).where(
        NegotiationStart.open_slot.is_not(None)))}
    idle = idle_reason(db, now)
    out = []
    for neg in db.scalars(select(ContractNegotiation).where(
            ContractNegotiation.state == "running",
            ContractNegotiation.turn_side.is_not(None)).order_by(
            ContractNegotiation.updated_at, ContractNegotiation.id)):
        if _slot(neg.id, neg.turn_side, neg.rounds) in started:
            continue
        link = db.get(ProjectLink, neg.link_id)
        why = ({"reason": "needs_person", "resume_at": None, "machine": None,
                "text": "The agent failed twice on this turn; a person has been asked"}
               if needs_person(db, neg) else idle)
        out.append({
            "negotiation_id": neg.id, "link_id": neg.link_id, "side": neg.turn_side,
            "round": neg.rounds, "project_id": (link.from_project_id if neg.turn_side == "from"
                                                else link.to_project_id),
            "waiting_since": _aware(neg.updated_at), "can_start": why is None, "why": why})
    return out


# ── Starting ──────────────────────────────────────────────────────────────────────────

def start_one(db: Session, *, user_id: str, negotiation_id: str, side: str, round: int,
              machine: str = "", model: str = "", harness: str = "", defer=None) -> dict:
    """Start an agent on one turn in ONE transaction: check the shared limit under the
    arbiter's lock, record the start, make the seat and the side's negotiation key, commit.
    Any refusal or failure rolls all of it back: no seat, key or start is left, no try is used."""
    from app.errors import NotFound, Refused
    from app.services import fleet as fleet_svc, negotiations as neg_svc

    try:
        arbiter_starts._lock_starts(db)
        settle(db, defer=defer)
        db.commit()
        arbiter_starts._lock_starts(db)  # the lock lasts one transaction
        neg = db.get(ContractNegotiation, negotiation_id)
        if neg is None:
            raise NotFound(f"no negotiation {negotiation_id}")
        db.refresh(neg)  # the advisory lock above serialises starts; read what was committed
        if not _turn_is_open(neg, NegotiationStart(side=side, round=round)):
            raise Refused(409, f"it is no longer the {side} side's turn {round} of "
                          f"{neg.id}; no key was minted", rule_id=NOT_TURN_RULE,
                          hint="read the turns again; no try was used")
        if needs_person(db, neg):
            raise Refused(409, "the agent failed twice on this turn and a person has been asked; "
                          "no key was minted", rule_id=NEEDS_PERSON_RULE,
                          hint="a person answers Try again in Triage")
        if open_start(db, neg) is not None:
            raise Refused(409, "an agent is already on this turn; one start at a time",
                          rule_id=ONE_START_RULE, hint="read the turns again; no try was used")
        link = db.get(ProjectLink, neg.link_id)
        if link is None or link.removed_at is not None:
            raise Refused(409, "the link was removed; no key was minted", rule_id=NOT_TURN_RULE)
        if machine and (paused := arbiter_pause.is_paused(db, machine)) is not None:
            raise Refused(409, f"the arbiter is paused on {machine}: its model is "
                          f"{paused.reason.replace('_', ' ')}; no key was minted",
                          rule_id=arbiter_pause.PAUSED_RULE,
                          hint="it may start again at "
                          f"{arbiter_pause._aware(paused.resume_at).isoformat()}; no try was used")
        arbiter_starts._check_model(db, model, harness)
        waiting = _behind_arbiter(db)
        if waiting:
            raise Refused(409, f"{waiting} arbiter question(s) are waiting to start first; "
                          "no key was minted", rule_id=BEHIND_ARBITER_RULE,
                          hint="ask again when they are running; no try was used")
        limit = arbiter_config.read(db)["max_running"]
        if arbiter_starts.shared_open_count(db) >= limit:
            raise Refused(409, f"{limit} agents are already running; no key was minted",
                          rule_id=arbiter_starts.AT_LIMIT_RULE,
                          hint="ask again when one has ended; no try was used")
        project_id = neg_svc.side_project(link, side)
        seat, code = fleet_svc.issue_enrolment(
            db, project_id=project_id, role="worker", wave="negotiation", issued_by=user_id,
            review_only=True, commit=False)
        key, plaintext = neg_svc.mint_key(
            db, negotiation_id=neg.id, side=side, user_id=user_id, commit=False)
        row = NegotiationStart(
            negotiation_id=neg.id, side=side, round=neg.rounds, seat_id=seat.id, key_id=key.id,
            machine=(machine or "")[:200], model=(model or "")[:200],
            harness=(harness or "")[:200], started_at=utcnow(),
            open_slot=_slot(neg.id, side, neg.rounds))
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError as e:
            raise Refused(409, "an agent is already on this turn; one start at a time",
                          rule_id=ONE_START_RULE,
                          hint="read the turns again; no try was used") from e
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return {"start_id": row.id, "model": arbiter_config.read(db)["model"],
            "negotiation_id": neg.id, "side": side, "round": row.round,
            "project_id": project_id, "seat_id": seat.id, "enrolment_code": code,
            "key": plaintext, "key_id": key.id, "expires_at": key.expires_at}


# ── How an agent ended ────────────────────────────────────────────────────────────────

def record_end(db: Session, *, start_id: str, ended: str, detail: str = "",
               reset_at: str = "", defer=None) -> dict:
    """End a start. A stored turn closes it `taken` whatever was reported and adds no try.
    `out_of_quota` / `signed_out` pause the machine and add no try. Any other ending is one
    failure; the second on a turn tells a person once."""
    from app.errors import NotFound, Validation

    if ended not in REPORTABLE:
        raise Validation(f"ended is one of {', '.join(REPORTABLE)}")
    arbiter_starts._lock_starts(db)  # two endings of one start count one failure
    row = db.get(NegotiationStart, start_id)
    if row is None:
        raise NotFound("no such start")
    db.refresh(row)
    if row.open_slot is None:
        return {"start_id": row.id, "ending": row.ending, "counted": False, "late": True,
                "told_person": False}
    neg = db.get(ContractNegotiation, row.negotiation_id)
    db.refresh(neg)
    now = utcnow()
    told = False
    if not _turn_is_open(neg, row):
        row.ending, counted = TAKEN, False
        if row.machine:
            arbiter_pause.succeeded(db, row.machine, now)
    elif ended in arbiter_pause.PAUSE_ENDINGS:
        row.ending, counted = ended, False
        if row.machine:
            arbiter_pause.pause(db, row.machine, ended, reset_at=reset_at, model=row.model,
                                now=now)
    else:
        row.ending, counted = ended, True
        row.detail = (detail or "")[:2000]
    row.ended_at, row.open_slot = now, None
    db.flush()
    if row.ending == TAKEN:
        nq.close_agent_failed(db, neg.id, reason="the turn was taken",
                              side=row.side, round=row.round, defer=defer)
    if counted and failures_on_turn(db, neg.id, row.round) >= MAX_FAILURES:
        told = _tell_person(db, neg, row)
    db.commit()
    return {"start_id": row.id, "ending": row.ending, "counted": counted, "late": False,
            "told_person": told}
