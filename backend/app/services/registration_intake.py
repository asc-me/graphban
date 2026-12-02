"""Account registration, INTAKE side (GRPH-2108, GRPH-P109 "Registration").

Runs on the Ascme Labs deployment (feedback.asc-me.dev) behind the public route
`POST /api/public/registrations`. Boxes post one JSON body per event:

    {event, deployment_id, email, name, date, license_version}

`accept` validates it and stores it in `registration_intake`, idempotent on
(deployment_id, email, event, date): a retried post finds the row the first one wrote and
answers the same, so the registration list gets one row, not two. A body with any other field,
a missing field or a bad value is refused as malformed (the box marks that row failed and
does not resend it).

The list itself: `registration` rows whose `date` falls in year Y are `Registrations <Y>`
(`registrations_for_year`). Forwarding those rows to the Google Sheet and the opt-in events to
the Resend audience is the intake deployment's job, and the credentials for it live only
there (D6). `forwarded_at` stays NULL until a row has been forwarded, so "not forwarded yet"
never reads as "nothing to forward".

Opt-in order (GRPH-2116): the key has no sequence, so on→off→on in one UTC day would find the
first `updates_opt_in` row and drop the second as a retry, leaving `updates_opt_out` as the
intake's last word. A box sends one account's rows in order and holds later ones behind a row
still retrying, so a true retry is always that account's LATEST opt event. When the matching
row is not the latest — the opposite event arrived after it — the post is a new reversal: the
row is refreshed (`received_at` now, `forwarded_at` cleared so it is forwarded again) and the
post counts as created. Still one row per key.
"""
from __future__ import annotations

import re
from datetime import date as date_cls

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import RegistrationIntake, utcnow
from app.services.registration import EVENTS, WIRE_FIELDS

#: Posts accepted per deployment_id per minute. A box sends one row per account plus one per
#: opt-in change, so a burst past this is a backlog draining or a misbehaving client; 429 is
#: retryable on the box, so nothing is lost by refusing it.
RATE_PER_DEPLOYMENT = 30

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MAX = {"deployment_id": 128, "email": 320, "name": 200, "license_version": 128}


class Malformed(ValueError):
    """The body breaks the contract. `field` names the first offending field."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def validate(body: object) -> dict:
    """The contract's body, checked. Raises `Malformed` naming the first bad field."""
    if not isinstance(body, dict):
        raise Malformed("body", "body must be a JSON object")
    extra = sorted(set(body) - set(WIRE_FIELDS))
    if extra:
        raise Malformed(extra[0], f"unexpected field {extra[0]!r}")
    out: dict[str, str] = {}
    for f in WIRE_FIELDS:
        v = body.get(f)
        if not isinstance(v, str):
            raise Malformed(f, f"{f} must be a string")
        v = v.strip()
        if f in _MAX and len(v) > _MAX[f]:
            raise Malformed(f, f"{f} is too long")
        out[f] = v
    if out["event"] not in EVENTS:
        raise Malformed("event", f"event must be one of {', '.join(EVENTS)}")
    if not out["deployment_id"]:
        raise Malformed("deployment_id", "deployment_id is required")
    if not _EMAIL.match(out["email"]):
        raise Malformed("email", "email is not an address")
    out["email"] = out["email"].lower()
    try:
        date_cls.fromisoformat(out["date"])
    except ValueError:
        raise Malformed("date", "date must be YYYY-MM-DD") from None
    if len(out["date"]) != 10:
        raise Malformed("date", "date must be YYYY-MM-DD")
    return out


def _existing(db: Session, f: dict) -> RegistrationIntake | None:
    return db.scalar(select(RegistrationIntake).where(
        RegistrationIntake.deployment_id == f["deployment_id"],
        RegistrationIntake.email == f["email"],
        RegistrationIntake.event == f["event"],
        RegistrationIntake.date == f["date"]))


OPT_EVENTS = ("updates_opt_in", "updates_opt_out")


def _latest_opt(db: Session, f: dict) -> RegistrationIntake | None:
    """This (deployment_id, email)'s most recently received opt-in/opt-out row."""
    return db.scalars(select(RegistrationIntake).where(
        RegistrationIntake.deployment_id == f["deployment_id"],
        RegistrationIntake.email == f["email"],
        RegistrationIntake.event.in_(OPT_EVENTS))
        .order_by(RegistrationIntake.received_at.desc(), RegistrationIntake.id.desc())
        .limit(1)).first()


def accept(db: Session, body: object) -> tuple[RegistrationIntake, bool]:
    """Store one event. Returns (row, created): `created` is False for a retry of an event
    already stored, which is still an accept. An opt event whose row exists but is no longer
    this account's latest opt event is a reversal, not a retry: the row is refreshed so it is
    the latest again (see module doc). Commits."""
    f = validate(body)
    row = _existing(db, f)
    if row is not None:
        if f["event"] in OPT_EVENTS:
            latest = _latest_opt(db, f)
            if latest is not None and latest.id != row.id:
                row.name, row.license_version = f["name"], f["license_version"]
                row.received_at = utcnow()
                row.forwarded_at = None
                db.commit()
                return row, True
        return row, False
    row = RegistrationIntake(**f)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # Two copies of the same post raced; the other one wrote the row.
        db.rollback()
        row = _existing(db, f)
        if row is None:
            raise
        return row, False
    return row, True


def registrations_for_year(db: Session, year: int) -> list[RegistrationIntake]:
    """The `Registrations <year>` list: one row per registered account, in arrival order."""
    return list(db.scalars(select(RegistrationIntake).where(
        RegistrationIntake.event == "registration",
        RegistrationIntake.date.like(f"{year:04d}-%"))
        .order_by(RegistrationIntake.received_at, RegistrationIntake.id)).all())
