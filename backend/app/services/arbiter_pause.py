"""Pause the arbiter when its model is out of quota or signed out (GRPH-3429, GRPH-P163).

A start can end `out_of_quota` or `signed_out`. That ending adds no try: it closes the start and
pauses the machine it ran on. A paused machine is refused starts (a 409, never a 403, so an
installed watcher retires the seat and looks again) until the reset time the child reported, or
`DEFAULT_PAUSE_SECONDS` when it gave none, a past one, or one more than `MAX_AHEAD_DAYS` ahead.
After that one start is allowed; if it fails the same way the machine pauses again.

The arbiter as a whole is paused only when every machine that checked in recently is paused.
That moment posts ONE alert to the server's admins (`ALERT_KIND`, one row per admin, as
`alerts.post_rate_limit_notice` does for a drain); it is cleared when a start succeeds. The
person's alert about the question itself is written by `waits.hand_to_person` and is untouched.
"""
# area: fleet
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Alert, ArbiterPause, ArbiterStart, ArbiterWatcherReport, utcnow

PAUSE_ENDINGS = ("out_of_quota", "signed_out")
DEFAULT_PAUSE_SECONDS = 30 * 60
MAX_AHEAD_DAYS = 8
PAUSED_RULE = "arbiter.paused"
ALERT_KIND = "arbiter_paused"
ALERT_KEY = "arbiter"
_WHY = {"out_of_quota": "out of quota", "signed_out": "signed out"}


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_reset(value, now: datetime) -> datetime | None:
    """The reset time a child reported, or None when it is missing, unreadable, in the past or
    more than `MAX_AHEAD_DAYS` ahead: a bad value must not pause the arbiter for good."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = _aware(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except ValueError:
        return None
    if dt <= now or dt > now + timedelta(days=MAX_AHEAD_DAYS):
        return None
    return dt


def is_paused(db: Session, machine: str, now: datetime | None = None) -> ArbiterPause | None:
    """The machine's pause row while it still refuses starts, else None. Once the reset time
    has passed, one start is allowed: a second is refused while that one has no ending."""
    now = now or utcnow()
    row = db.scalars(select(ArbiterPause).where(ArbiterPause.machine == machine)).first()
    if row is None:
        return None
    if _aware(row.resume_at) > now:
        return row
    running = db.scalars(select(ArbiterStart.id).where(
        ArbiterStart.machine == machine, ArbiterStart.open_slot.is_not(None)).limit(1)).first()
    return row if running is not None else None


def _recent_machines(db: Session, now: datetime) -> set[str]:
    out = set()
    for r in db.scalars(select(ArbiterWatcherReport)).all():
        window = max(3 * (r.check_every_seconds or 0), 600)
        if _aware(r.last_checked_at) >= now - timedelta(seconds=window):
            out.add(r.machine)
    return out


def read(db: Session, now: datetime | None = None) -> dict:
    """The pause as the Arbiter page and Triage read it: whether the arbiter as a whole is
    paused, why, on which machine and when it tries again, and each paused machine."""
    now = now or utcnow()
    rows = db.scalars(select(ArbiterPause).order_by(ArbiterPause.paused_at)).all()
    live = [r for r in rows if _aware(r.resume_at) > now]
    recent = _recent_machines(db, now)
    paused_names = {r.machine for r in live}
    whole = bool(recent) and recent <= paused_names
    mine = [r for r in live if r.machine in recent] or live
    first = min(mine, key=lambda r: _aware(r.resume_at)) if (whole and mine) else None
    return {
        "paused": whole,
        "reason": first.reason if first else None,
        "machine": first.machine if first else None,
        "resume_at": _aware(first.resume_at) if first else None,
        "machines": [{"machine": r.machine, "reason": r.reason, "model": r.model,
                      "paused_at": r.paused_at, "resume_at": r.resume_at,
                      "reset_known": r.reset_known} for r in live]}


def admin_user_ids(db: Session) -> list[str]:
    """The server's admins: the platform operators when hosted, else whoever may change the
    arbiter setting (`code_sync.is_box_admin`)."""
    from app.models import User
    from app.services import code_sync

    return [u.id for u in db.scalars(select(User).order_by(User.created_at, User.id)).all()
            if code_sync.is_box_admin(db, u)]


def _live_alerts(db: Session) -> list[Alert]:
    return list(db.scalars(select(Alert).where(
        Alert.kind == ALERT_KIND, Alert.item_id == ALERT_KEY, Alert.cleared_at.is_(None))))


def _sync_alert(db: Session, now: datetime) -> None:
    """Post the one alert when the arbiter as a whole is paused and none is live."""
    state = read(db, now)
    if not state["paused"] or _live_alerts(db):
        return
    at = state["resume_at"].strftime("%Y-%m-%d %H:%M UTC")
    title = "The arbiter is paused"
    body = (f"The arbiter's model is {_WHY.get(state['reason'], state['reason'])} on "
            f"{state['machine']}. It tries again at {at}.")
    for uid in dict.fromkeys(admin_user_ids(db)):
        db.add(Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id="",
                     kind=ALERT_KIND, item_id=ALERT_KEY, title=title, body=body, pushed_at=now))


def pause(db: Session, machine: str, reason: str, *, reset_at=None, model: str = "",
          now: datetime | None = None) -> ArbiterPause:
    """Pause the machine and, if that pauses the arbiter as a whole, post the one alert.
    In the caller's transaction (not committed here)."""
    now = now or utcnow()
    reset = parse_reset(reset_at, now)
    resume = reset or now + timedelta(seconds=DEFAULT_PAUSE_SECONDS)
    row = db.scalars(select(ArbiterPause).where(ArbiterPause.machine == machine)).first()
    if row is None:
        row = ArbiterPause(machine=machine, reason=reason, paused_at=now, resume_at=resume)
        db.add(row)
    row.reason, row.model, row.paused_at = reason, (model or "")[:200], now
    row.resume_at, row.reset_known = resume, reset is not None
    db.flush()
    _sync_alert(db, now)
    return row


def succeeded(db: Session, machine: str, now: datetime | None = None) -> None:
    """A start on the machine ran: the pause on it ends and the alert is cleared.
    In the caller's transaction (not committed here)."""
    now = now or utcnow()
    row = db.scalars(select(ArbiterPause).where(ArbiterPause.machine == machine)).first()
    if row is not None:
        db.delete(row)
    for a in _live_alerts(db):
        a.cleared_at = now
