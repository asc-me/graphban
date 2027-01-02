"""What the Arbiter page reads (GRPH-3433, GRPH-P163): the machines that run the watcher, the
projects the reader may see, how often people agreed, and the last failure in words.

One read, and a statement count that does not grow with the projects: the reports, the pauses,
the projects, the preambles, the watcher starts, the wanted questions and the rulings are each
read once for all of them. The agreement numbers are `rulings.summary_many` (the same figures
as `GET /api/projects/{id}/rulings/summary`) added up, never a second calculation.

States of the watcher (`state`): `not_set_up` (no machine has ever reported), `running`,
`not_checking_in` (no machine has checked in lately) and `paused` (every machine that is
checking in is paused). A machine is late after three missed checks at the interval it
reported (`arbiter_pause._recent_machines` uses the same window).

Machine names, the server's totals and the last failure are for server admins; anyone else gets
the state and the rows of the projects they can read.
"""
# area: fleet
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (ApiKey, ArbiterPause, ArbiterStart, ArbiterWatcherReport, Document,
                        Project, utcnow)
from app.services import arbiter_config, arbiter_pause, arbiter_starts, rulings

NOT_SET_UP = "not_set_up"
RUNNING = "running"
NOT_CHECKING_IN = "not_checking_in"
PAUSED = "paused"
#: A per-project watcher is recognised by starts this recent that its own key made.
OWN_WATCHER_DAYS = 7
_WHY = {"out_of_quota": "out of quota", "signed_out": "signed out"}
_OUTCOMES = ("accepted", "answered_differently", "passed_on")


def _aware(dt: datetime) -> datetime:
    return arbiter_pause._aware(dt)


def _late_after(report: ArbiterWatcherReport) -> timedelta:
    return timedelta(seconds=max(3 * (report.check_every_seconds or 0), 600))


def _machines(db: Session, now: datetime) -> list[dict]:
    pauses = {p.machine: p for p in db.scalars(select(ArbiterPause)).all()
              if _aware(p.resume_at) > now}
    out = []
    for r in db.scalars(select(ArbiterWatcherReport).order_by(
            ArbiterWatcherReport.machine, ArbiterWatcherReport.key_id)).all():
        late = _aware(r.last_checked_at) < now - _late_after(r)
        pause = pauses.get(r.machine)
        row = {"machine": r.machine, "model": r.model,
               "last_checked_at": _aware(r.last_checked_at),
               "check_every_seconds": r.check_every_seconds, "paused_reason": None,
               "resume_at": None}
        if late:
            row["state"] = NOT_CHECKING_IN
        elif pause is not None:
            row["state"] = PAUSED
            row.update(paused_reason=pause.reason, resume_at=_aware(pause.resume_at))
        else:
            row["state"] = RUNNING
        out.append(row)
    return out


def _overall(machines: list[dict]) -> dict:
    """The watcher as a whole: running when any machine runs, else paused when a machine that
    checks in is paused (and when it tries again: the earliest), else not checking in."""
    if not machines:
        return {"state": NOT_SET_UP, "reason": None, "resume_at": None, "machine": None}
    if any(m["state"] == RUNNING for m in machines):
        return {"state": RUNNING, "reason": None, "resume_at": None, "machine": None}
    paused = [m for m in machines if m["state"] == PAUSED]
    if paused:
        first = min(paused, key=lambda m: _aware(m["resume_at"]))
        return {"state": PAUSED, "reason": first["paused_reason"],
                "resume_at": first["resume_at"], "machine": first["machine"]}
    return {"state": NOT_CHECKING_IN, "reason": None, "resume_at": None, "machine": None}


def watcher_state(db: Session, now: datetime | None = None) -> dict:
    """`{state, reason, resume_at, machine}` of the watcher as a whole."""
    return _overall(_machines(db, now or utcnow()))


def not_coming(db: Session, project: Project | None, now: datetime | None = None) -> dict | None:
    """Why no recommendation is coming for `project` while the arbiter is on for it, for the
    Triage feed: `{state, text, resume_at, last_checked_at}` (the latter the newest check-in of
    any machine, only when `not_checking_in`). None when the arbiter is off for the project or
    the watcher is running. Never names a machine."""
    if project is None or not arbiter_config.arbiter_is_on(db, project):
        return None
    now = now or utcnow()
    machines = _machines(db, now)
    whole = _overall(machines)
    last = None
    if whole["state"] == RUNNING:
        return None
    if whole["state"] == NOT_SET_UP:
        text = "No recommendation is coming: no arbiter machine is set up"
    elif whole["state"] == NOT_CHECKING_IN:
        last = max(m["last_checked_at"] for m in machines)
        text = "No recommendation is coming: no arbiter machine has checked in lately"
    else:
        at = _aware(whole["resume_at"]).strftime("%Y-%m-%d %H:%M UTC")
        text = (f"No recommendation is coming: the arbiter's model is "
                f"{_WHY.get(whole['reason'], whole['reason'])}; it tries again at {at}")
    return {"state": whole["state"], "text": text, "resume_at": whole["resume_at"],
            "last_checked_at": last}


def _last_failure(db: Session, whole: dict) -> dict | None:
    """The last failure in words, and what to do about it: the model the server refused, else
    the pause. None when there is none."""
    refused = arbiter_config.last_failure(db)
    if refused:
        return {"what": refused,
                "do": "Choose a different arbiter model at PUT /api/settings/arbiter."}
    if whole["state"] == PAUSED:
        at = _aware(whole["resume_at"]).strftime("%Y-%m-%d %H:%M UTC")
        why = _WHY.get(whole["reason"], whole["reason"])
        return {"what": f"The arbiter's model is {why} on {whole['machine']}; it tries again "
                        f"at {at}.",
                "do": "Sign in to the model there" if whole["reason"] == "signed_out"
                else "Wait for the quota to reset, or choose another model"}
    return None


def _totals(summaries) -> dict:
    out = {"recommendations": 0, "accepted": 0, "answered_differently": 0, "passed_on": 0}
    for s in summaries:
        for k in s["kinds"]:
            out["recommendations"] += k["recommendations"]
            for o in _OUTCOMES:
                out[o] += k[o]
    out["agreement"] = rulings._share(out["accepted"], out["answered_differently"])
    return out


def _looking_into(db: Session, project_ids: list[str], now: datetime) -> set[str]:
    """Questions an arbiter is on now: a start with no ending that has not run past
    `arbiter_starts.GIVE_UP_SECONDS` (an expired one is not yet settled, and not looked at)."""
    if not project_ids:
        return set()
    cutoff = now - timedelta(seconds=arbiter_starts.GIVE_UP_SECONDS)
    return {q for q, at in db.execute(select(
        ArbiterStart.question_id, ArbiterStart.started_at).where(
        ArbiterStart.project_id.in_(project_ids), ArbiterStart.open_slot.is_not(None)))
        if _aware(at) > cutoff}


def _own_watchers(db: Session, project_ids: list[str], now: datetime) -> set[str]:
    """Projects with a recent start that did not come from the whole-server key: the key made
    for such a start has an owner copied from the key that asked, the server's has none."""
    if not project_ids:
        return set()
    since = now - timedelta(days=OWN_WATCHER_DAYS)
    return set(db.scalars(select(ArbiterStart.project_id).join(
        ApiKey, ApiKey.arbiter_seat_id == ArbiterStart.seat_id).where(
        ArbiterStart.project_id.in_(project_ids), ArbiterStart.started_at >= since,
        ApiKey.owner_kind.is_not(None)).distinct()))


def status(db: Session, user, *, is_admin: bool, readable_ids: list[str],
           now: datetime | None = None) -> dict:
    """The Arbiter page's read for `user`. An admin also gets the machines, the server's
    totals and the last failure; everyone gets the rows of the projects they can read."""
    now = now or utcnow()
    machines = _machines(db, now)
    whole = _overall(machines)
    shown = set(readable_ids)
    if is_admin:
        projects = list(db.scalars(select(Project).where(Project.archived_at.is_(None))
                                   .order_by(Project.name, Project.id)).all())
    else:
        projects = list(db.scalars(select(Project).where(
            Project.archived_at.is_(None), Project.id.in_(shown or {""}))
            .order_by(Project.name, Project.id)).all())
    ids = [p.id for p in projects]
    summaries = rulings.summary_many(db, ids)
    server_on = arbiter_config.read(db)["on"]

    def on(p):  # the stored mode, the server setting read once (arbiter_config.arbiter_is_on)
        return server_on if p.arbiter_mode not in ("on", "off") else p.arbiter_mode == "on"

    covered = [p for p in projects if on(p)]
    waiting: dict[str, int] = {}
    wanted = rulings.wanted_rows(db, [p.id for p in covered])
    for item, _row in wanted:
        waiting[item.project_id] = waiting.get(item.project_id, 0) + 1
    preambles = set(db.scalars(select(Document.project_id).where(
        Document.project_id.in_(ids), Document.kind == "preamble", Document.set_id == "",
        Document.governing.is_(True)))) if ids else set()
    own = _own_watchers(db, ids, now)
    rows = [{"id": p.id, "name": p.name, "setting": p.arbiter_mode,
             "on": on(p), "has_preamble": p.id in preambles,
             "waiting": waiting.get(p.id, 0), "own_watcher": p.id in own,
             "agreement": _totals([summaries[p.id]])}
            for p in projects if p.id in shown]
    out = {"state": whole["state"], "projects": rows, "machines": None, "server": None,
           "last_failure": None}
    if is_admin:
        out["machines"] = machines
        looking = _looking_into(db, ids, now)
        out["server"] = {**arbiter_config.read(db), "agreement": _totals(summaries.values()),
                         "looking_into": len(looking),
                         "waiting": sum(item.id not in looking for item, _row in wanted),
                         "resume_at": whole["resume_at"]}
        out["last_failure"] = _last_failure(db, whole)
    return out
