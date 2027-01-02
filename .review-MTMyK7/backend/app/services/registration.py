"""Account registration, BOX side (GRPH-2108, GRPH-P109 "Registration").

Every account a person creates on this box is registered with Ascme Labs: name, email,
sign-up date, this box's deployment identifier and the license version accepted. The box
never talks to Google Sheets or Resend itself (D6) — it posts one JSON event per row to
the Ascme Labs intake (`settings.registration_intake_url`, `POST /api/public/registrations`,
served by `services/registration_intake.py` on that deployment).

Two halves, so sign-up never waits on the network (D7):

- `enqueue_registration` writes outbox rows in the caller's transaction. The caller commits.
- `send_due` (the leader's background loop, `main._registration_send_loop`) posts each due
  pending row and marks it `sent` on a 2xx.

Who is registered: accounts created through `POST /auth/register` (self-serve, org invite and
platform invite sign-up), and an account that was never registered when it accepts the license
at an interactive sign-in (`POST /auth/me/license`: existing accounts and the `start.sh` /
`graphban init` operator). The demo seed accounts are never registered: `bootstrap.py` does
not call this module, and they get a row only if a person signs in as one and accepts.

There is no setting that turns registration off (owner decision). An unreachable intake
keeps rows `pending` with `last_error` set; nothing is dropped.
"""
# area: accounts
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import RegistrationOutbox, SyncLink, User
from app.services import single_row

logger = logging.getLogger("graphban.registration")

#: The events the intake contract names. `registration` once per account; the opt-in
#: change events (`set_product_updates` sends the later toggles, GRPH-2109) never share a
#: row with it.
EVENTS = ("registration", "updates_opt_in", "updates_opt_out")
#: pending → sent on a 2xx; → failed on a 4xx other than 429 (the intake said the row
#: itself is wrong, so resending the same bytes cannot help).
STATUSES = ("pending", "sent", "failed")
#: Exactly what goes on the wire, and nothing else. `product_updates`, the user id and the
#: delivery bookkeeping stay on the box.
WIRE_FIELDS = ("event", "deployment_id", "email", "name", "date", "license_version")

#: Retry backoff: 1 min doubling, capped at once a day (P109 "Failure modes").
BACKOFF_BASE = timedelta(minutes=1)
BACKOFF_CAP = timedelta(days=1)
#: Rows posted per pass — a backlog drains over several ticks instead of one long pass.
BATCH = 50
_TIMEOUT = 10.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite hands back naive datetimes for timezone=True columns.
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def deployment_id(db: Session) -> str:
    """This box's registration identity: minted once, then stable.

    The box's existing instance identity is the console `deployment_id` a linked box holds
    (the one its telemetry contribution travels under). A box that is not linked has none,
    so a uuid is minted. Either way it is stored on `sync_link.instance_id` the first time
    and read from there after, so re-linking the box never splits its registrations across
    two ids. Never derived from hostname or IP. Flushes; the caller commits.
    """
    link, _ = single_row.get_or_insert(db, SyncLink, {"id": "instance"})
    if not link.instance_id:
        # Two first reads of a row that has no id yet must agree on one: take the row, then
        # look again, so the second keeps what the first minted (GRPH-3233).
        db.refresh(link, ["instance_id"], with_for_update=True)
    if not link.instance_id:
        link.instance_id = link.deployment_id or uuid.uuid4().hex
        db.flush()
    return link.instance_id


def is_demo_seed(user: User) -> bool:
    """A `SEED_ON_START` sample account (`app/seed.py:USERS`): never registered, even when a
    person signs in as one and accepts the license. Matched on id AND email, so a real
    account can never be mistaken for one."""
    from app.seed import USERS  # lazy: seed pulls in the embedder

    return any(u["id"] == user.id and u["email"].lower() == (user.email or "").lower()
               for u in USERS)


def is_registered(db: Session, user: User) -> bool:
    return db.scalar(select(RegistrationOutbox.id).where(
        RegistrationOutbox.user_id == user.id,
        RegistrationOutbox.event == "registration").limit(1)) is not None


def enqueue_registration(db: Session, user: User, *, product_updates: bool = False,
                         now: datetime | None = None) -> list[RegistrationOutbox]:
    """Queue `user`'s registration (and, when they opted in, `updates_opt_in` after it).

    Idempotent per account: a user who already has a `registration` row gets nothing new,
    so a second license acceptance (a version bump) does not register them twice. A demo
    seed account gets nothing. Returns the rows written (empty when nothing was queued). Flushes; the caller commits — in the
    same transaction that created the account or recorded the acceptance.
    """
    if is_demo_seed(user) or (user.id and is_registered(db, user)):
        return []
    now = now or _now()
    dep = deployment_id(db)
    base = dict(user_id=user.id, name=user.name or "", email=user.email,
                date=now.date().isoformat(), deployment_id=dep,
                license_version=user.license_version_accepted or "",
                product_updates=bool(product_updates), status="pending",
                attempts=0, last_error="", created_at=now)
    events = ["registration"] + (["updates_opt_in"] if product_updates else [])
    rows = []
    for i, event in enumerate(events):
        # Distinct created_at keeps `registration` strictly ahead of its opt-in in send order.
        rows.append(RegistrationOutbox(event=event, **{**base, "created_at": now + timedelta(microseconds=i)}))
    db.add_all(rows)
    db.flush()
    return rows


def _latest(db: Session, user: User) -> RegistrationOutbox | None:
    return db.scalar(select(RegistrationOutbox)
                     .where(RegistrationOutbox.user_id == user.id)
                     .order_by(RegistrationOutbox.created_at.desc(),
                               RegistrationOutbox.id.desc()).limit(1))


def product_updates(db: Session, user: User) -> bool:
    """Whether `user` is opted in to product-update emails now (GRPH-2109).

    The state is the outbox itself: the `product_updates` snapshot on the account's newest
    row. An account with no row (never registered, or a demo seed) is not opted in.
    """
    if not user.id:
        return False
    latest = _latest(db, user)
    return bool(latest is not None and latest.product_updates)


def set_product_updates(db: Session, user: User, on: bool, *,
                        now: datetime | None = None) -> RegistrationOutbox | None:
    """Change `user`'s opt-in from their profile (GRPH-2109). Queues `updates_opt_in` (adds
    the contact to the Resend audience) or `updates_opt_out` (removes it) through the same
    outbox. The account stays registered: its `registration` row is never removed.

    - Unchanged state writes nothing.
    - A change that reverses a toggle still `pending` (never sent) deletes that row instead
      of queuing its opposite, so the audience is not told about a change that cancelled out.
    - An account with no `registration` row yet that has agreed to the license is registered
      now, with the opt-in after it. One that has not agreed: `ValueError("license_required")`
      (registration follows acceptance, never precedes it).
    - A demo seed account is never registered, so it cannot opt in: `ValueError("demo_account")`.

    Returns the row written, or None when nothing was queued. Flushes; the caller commits.
    """
    on = bool(on)
    if is_demo_seed(user):
        raise ValueError("demo_account")
    if not is_registered(db, user):
        if not user.license_version_accepted:
            raise ValueError("license_required")
        rows = enqueue_registration(db, user, product_updates=on, now=now)
        return rows[-1] if rows else None
    if product_updates(db, user) == on:
        return None
    latest = _latest(db, user)
    if (latest is not None and latest.status == "pending"
            and latest.event == ("updates_opt_out" if on else "updates_opt_in")):
        db.delete(latest)
        db.flush()
        prev = _latest(db, user)
        if prev is not None and prev.event == "registration":
            # The cancelled row was the opt-in queued with the registration: the audience
            # was never told either way, so the snapshot just follows the person.
            prev.product_updates = on
            db.flush()
            return None
        if product_updates(db, user) == on:
            return None
    now = now or _now()
    row = RegistrationOutbox(
        user_id=user.id, event="updates_opt_in" if on else "updates_opt_out",
        name=user.name or "", email=user.email, date=now.date().isoformat(),
        deployment_id=deployment_id(db), license_version=user.license_version_accepted or "",
        product_updates=on, status="pending", attempts=0, last_error="", created_at=now)
    db.add(row)
    db.flush()
    return row


def wire_body(row: RegistrationOutbox) -> dict:
    """The intake contract's JSON body for one row — `WIRE_FIELDS` and nothing else."""
    return {f: getattr(row, f) for f in WIRE_FIELDS}


def _backoff(attempts: int) -> timedelta:
    return min(BACKOFF_BASE * (2 ** max(attempts - 1, 0)), BACKOFF_CAP)


def _retryable(status_code: int) -> bool:
    return status_code == 429 or status_code >= 500


def send_due(db: Session, *, now: datetime | None = None,
             client: httpx.Client | None = None) -> dict:
    """Post every due pending row to the intake, oldest first. Commits per row, so a crash
    mid-pass never re-sends a row already marked sent. Never raises for a network or HTTP
    failure: the row keeps `pending` with `last_error` and a `next_attempt_at`.

    Returns counts: `{sent, retrying, failed}`. Within one account the `registration` row
    goes first; if it does not succeed this pass, that account's later rows wait.
    """
    now = now or _now()
    rows = db.scalars(
        select(RegistrationOutbox)
        .where(RegistrationOutbox.status == "pending")
        .order_by(RegistrationOutbox.created_at, RegistrationOutbox.id)
        .limit(BATCH)).all()
    out = {"sent": 0, "retrying": 0, "failed": 0}
    held: set[tuple[str, str]] = set()  # (deployment, email) whose earlier row did not go
    own = client is None
    client = client or httpx.Client(timeout=_TIMEOUT)
    try:
        for row in rows:
            key = (row.deployment_id, row.email.lower())
            if key in held:
                continue
            due = _aware(row.next_attempt_at)
            if due is not None and due > now:
                held.add(key)
                continue
            row.attempts = (row.attempts or 0) + 1
            try:
                resp = client.post(settings.registration_intake_url, json=wire_body(row))
                code = resp.status_code
                detail = f"HTTP {code}: {resp.text[:200]}"
            except httpx.HTTPError as exc:
                code, detail = None, f"{type(exc).__name__}: {str(exc)[:200]}"
            if code is not None and 200 <= code < 300:
                row.status, row.sent_at, row.last_error, row.next_attempt_at = "sent", now, "", None
                out["sent"] += 1
            elif code is not None and not _retryable(code):
                row.status, row.last_error, row.next_attempt_at = "failed", detail, None
                out["failed"] += 1
                held.add(key)
            else:
                row.last_error = detail
                row.next_attempt_at = now + _backoff(row.attempts)
                out["retrying"] += 1
                held.add(key)
            db.commit()
    finally:
        if own:
            client.close()
    if out["retrying"] or out["failed"]:
        logger.info("registration send: %s", out)
    return out


def status(db: Session, *, failed_limit: int = 20) -> dict:
    """What Settings → This box → Registration shows (GRPH-2110, P109 "Failure modes").

    - `pending`: rows not yet accepted by the intake (still being retried);
    - `last_error` / `last_attempt_error_at`: the newest error on a PENDING row — why the
      backlog is not draining. Empty when nothing pending has failed an attempt;
    - `next_attempt_at`: the earliest retry due among pending rows;
    - `failed`: rows the intake refused (a 4xx other than 429), with the reason. Never retried.
      Listed by event and date only: the account's email stays off this surface.

    Read-only; never touches the network, so the panel cannot block on an offline intake.
    """
    from sqlalchemy import func

    counts = dict(db.execute(select(RegistrationOutbox.status, func.count())
                             .group_by(RegistrationOutbox.status)).all())
    errored = db.scalar(select(RegistrationOutbox)
                        .where(RegistrationOutbox.status == "pending",
                               RegistrationOutbox.last_error != "")
                        .order_by(RegistrationOutbox.attempts.desc(),
                                  RegistrationOutbox.created_at.desc()).limit(1))
    nxt = db.scalar(select(func.min(RegistrationOutbox.next_attempt_at))
                    .where(RegistrationOutbox.status == "pending"))
    failed = db.scalars(select(RegistrationOutbox)
                        .where(RegistrationOutbox.status == "failed")
                        .order_by(RegistrationOutbox.created_at.desc())
                        .limit(failed_limit)).all()

    def iso(dt):
        dt = _aware(dt)
        return dt.isoformat() if dt else None

    return {
        "pending": int(counts.get("pending", 0)),
        "sent": int(counts.get("sent", 0)),
        "failed_count": int(counts.get("failed", 0)),
        "last_error": errored.last_error if errored else "",
        "last_error_attempts": int(errored.attempts or 0) if errored else 0,
        "next_attempt_at": iso(nxt),
        "failed": [{"id": r.id, "event": r.event, "date": r.date, "reason": r.last_error}
                   for r in failed],
    }
