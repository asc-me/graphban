"""Sign-in sessions (GRPH-P137 Sessions, GRPH-2719).

One row per sign-in — `gban login` (password or `--pair`) and browser sign-ins alike. The
refresh token carries the row's id (`sid`), stable across refreshes: the CLI keeps
presenting its ORIGINAL refresh token (`gban/client.py` never writes the rotated one
back), so a refresh that named a new session would orphan the stored token's sign-in.
A sid-bearing refresh token carries no JWT `exp`; `check_refresh` is the idle gate.

Three revocation levers, deliberately distinct:
- `revoke` — one session (`gban logout`, Settings' Sign out on a row).
- `revoke_all` — every session a person has, called wherever `token_version` bumps
  (logout-everywhere, password change, password reset). `token_version` stays the
  sign-out-everywhere epoch; the rows make the act visible and let a refresh of a
  revoked session be refused even before the JWT's own expiry.
- maximum age — a browser sign-in ends `settings.browser_session_max_days` after it
  started (GRPH-P167); a refresh never moves that date.
- idle expiry — no activity by the session OR by any live key it owns for the refresh
  lifetime (`settings.refresh_token_days`). A drain that uses its key every day keeps
  its session alive without a `gban` command on that machine.

Key ownership at mint and owner-validation on the key lookup are GRPH-2720 (Key owners);
this module only reads `ApiKey.session_id` for activity and the per-session live count.
"""
# area: accounts
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ApiKey, Machine, utcnow
from app.models import Session as SessionRow

#: The two sign-in surfaces. A `cli` session names the machine `gban` reports from.
KINDS = ("cli", "browser")

_FIELD_MAX = 80


class SessionDead(Exception):
    """A refresh token's session cannot be renewed. `reason` is the one word the 401 says:
    `revoked` (signed out), `expired` (idle past the refresh lifetime), `max_age` (a browser sign-in past
    `settings.browser_session_max_days`), `unknown` (no such
    row, or another person's — the two are indistinguishable on purpose)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def ends_at(row: SessionRow) -> datetime | None:
    """When a browser sign-in ends however active it is (GRPH-P167); None for a `gban` one.
    Counted from `created_at`, which a refresh never moves."""
    if row.kind != "browser":
        return None
    return _aware(row.created_at) + timedelta(days=settings.browser_session_max_days)


def past_max_age(row: SessionRow, now: datetime) -> bool:
    end = ends_at(row)
    return end is not None and end <= now


def start(db: Session, user, *, kind: str, machine_id: str | None = None,
          label: str = "") -> SessionRow:
    """Write the sign-in row. Commits: `get_db` closes without committing, and a sign-in
    that rolled back on close would hand out tokens naming a session nobody can find."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of: {', '.join(KINDS)}")
    row = SessionRow(
        id="ses_" + uuid.uuid4().hex[:12],
        user_id=user.id,
        kind=kind,
        machine_id=(machine_id or "").strip()[:_FIELD_MAX] or None,
        label=(label or "").strip()[:_FIELD_MAX],
    )
    db.add(row)
    db.commit()
    return row


def touch(db: Session, row: SessionRow) -> None:
    """A refresh is activity by the session itself."""
    row.last_active_at = utcnow()
    db.commit()


def revoke(db: Session, row: SessionRow) -> None:
    if row.revoked_at is None:
        row.revoked_at = utcnow()
        from app.security.apikey import revoke_keys_of_session

        revoke_keys_of_session(db, row.id, act="sign_out", commit=False)
        db.commit()


def revoke_all(db: Session, user_id: str) -> None:
    """Every live session of one person — the row-side of a `token_version` bump."""
    live_ids = list(db.scalars(
        select(SessionRow.id).where(
            SessionRow.user_id == user_id, SessionRow.revoked_at.is_(None))))
    db.execute(
        update(SessionRow)
        .where(SessionRow.user_id == user_id, SessionRow.revoked_at.is_(None))
        .values(revoked_at=utcnow())
        .execution_options(synchronize_session=False))
    from app.security.apikey import revoke_keys_of_sessions

    revoke_keys_of_sessions(db, live_ids, act="sign_out", commit=False)
    db.commit()


def get_for_user(db: Session, user, sid: str) -> SessionRow | None:
    row = db.get(SessionRow, sid)
    return row if row is not None and row.user_id == user.id else None


def _live_key_filter(entity=ApiKey):
    """A live key: not revoked, not past its own expiry. The same definition the per-session
    count uses, so 'live keys under this session' and 'keys whose activity keeps it alive'
    never disagree. `entity` lets the key-lookup join apply it to an alias of ApiKey."""
    now = utcnow()
    return (entity.revoked.is_(False),
            (entity.expires_at.is_(None)) | (entity.expires_at > now))


def activity_from(row: SessionRow, key_last: datetime | None) -> datetime:
    """The freshest of the session's own activity and a live key's last use, pure.
    `last_activity` reads `key_last` itself; the key-lookup join arrives with it already
    read (GRPH-2781), so both paths share this one comparison."""
    latest = _aware(row.last_active_at)
    if key_last is not None and _aware(key_last) > latest:
        return _aware(key_last)
    return latest


def last_activity(db: Session, row: SessionRow) -> datetime:
    """The freshest of the session's own activity and any live key it owns. Key use stamps
    `ApiKey.last_used` on the existing key-lookup path, so no write here is needed for a
    drain to keep its session alive."""
    return activity_from(row, db.scalar(
        select(func.max(ApiKey.last_used)).where(ApiKey.session_id == row.id, *_live_key_filter())))


def _state(row: SessionRow, activity: datetime, now: datetime) -> str:
    if row.revoked_at is not None:
        return "revoked"
    if past_max_age(row, now):
        return "max_age"
    if activity + timedelta(days=settings.refresh_token_days) <= now:
        return "expired"
    return "active"


def check_refresh(db: Session, user, sid: str) -> SessionRow:
    """The session a refresh token names, or `SessionDead` saying why it cannot renew."""
    row = db.get(SessionRow, sid)
    if row is None or row.user_id != user.id:
        raise SessionDead("unknown")
    if row.revoked_at is not None:
        raise SessionDead("revoked")
    now = utcnow()
    state = _state(row, last_activity(db, row), now)
    if state in ("expired", "max_age"):
        raise SessionDead(state)
    return row


def live_keys(db: Session, session_id: str) -> int:
    return db.scalar(
        select(func.count(ApiKey.id)).where(ApiKey.session_id == session_id, *_live_key_filter())) or 0


def _live_key_stats(db: Session, session_ids: list[str]) -> tuple[dict[str, datetime], dict[str, int]]:
    """Per-session max `last_used` and live-key count, in one grouped read.

    `list_for` used to call `last_activity` and `live_keys` per row, so GET /auth/sessions
    grew two queries per sign-in. Browser sign-ins add a row every time, so that N+1
    showed up on the Settings list."""
    if not session_ids:
        return {}, {}
    last_used: dict[str, datetime] = {}
    counts: dict[str, int] = {}
    for sid, key_last, n in db.execute(
            select(ApiKey.session_id, func.max(ApiKey.last_used), func.count(ApiKey.id))
            .where(ApiKey.session_id.in_(session_ids), *_live_key_filter())
            .group_by(ApiKey.session_id)):
        counts[sid] = n
        if key_last is not None:
            last_used[sid] = _aware(key_last)
    return last_used, counts


def list_for(db: Session, user, current_sid: str | None = None) -> list[dict]:
    """The person's sessions, newest sign-in first, with the machine's current label where
    one reported (the sign-in's own label otherwise), the last activity INCLUDING key use,
    the live-key count, and which row is the caller's own sign-in."""
    rows = db.scalars(
        select(SessionRow).where(SessionRow.user_id == user.id)
        .order_by(SessionRow.created_at.desc())).all()
    labels = {m.machine_id: m.label for m in
              db.scalars(select(Machine).where(Machine.user_id == user.id))}
    key_last, key_counts = _live_key_stats(db, [row.id for row in rows])
    now = utcnow()
    out = []
    for row in rows:
        activity = _aware(row.last_active_at)
        used = key_last.get(row.id)
        if used is not None and used > activity:
            activity = used
        out.append({
            "id": row.id,
            "kind": row.kind,
            "machine_id": row.machine_id,
            "machine": (labels.get(row.machine_id) or row.label or row.machine_id)
                       if row.machine_id else None,
            "label": row.label,
            "created_at": row.created_at.isoformat(),
            "last_active_at": row.last_active_at.isoformat(),
            "last_activity_at": activity.isoformat(),
            "revoked": row.revoked_at is not None,
            "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
            "ends_at": ends_at(row).isoformat() if ends_at(row) else None,
            "live_keys": key_counts.get(row.id, 0),
            "state": _state(row, activity, now),
            "current": row.id == current_sid,
        })
    return out
