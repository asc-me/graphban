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
# area: accounts
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import date as date_cls
from datetime import datetime
from typing import Protocol
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import RegistrationIntake, utcnow
from app.services.registration import EVENTS, WIRE_FIELDS

logger = logging.getLogger("graphban.registration_intake")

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


# --- Forwarder (GRPH-2115): intake rows → yearly Google Sheet + Resend audience ----------
#
# Runs on the INTAKE deployment only, leader-only (`main._registration_forward_loop`). Reads
# rows with `forwarded_at IS NULL` oldest first and:
#   - `registration`: appends `date, name, email, deployment id, license version,
#     product_updates` to the `Registrations <year>` tab (created with a header if missing);
#   - `updates_opt_in` / `updates_opt_out`: adds / removes the contact in the Resend
#     product-updates audience, then writes `yes` / `no` into that account's sheet row's
#     `product_updates` column;
# then stamps `forwarded_at`. The credentials are env vars set only on that deployment (D6);
# with any of them missing nothing is forwarded and rows stay NULL.
#
# Once-only: the sheet itself is the dedup key. Before appending, the pass reads the tab and
# skips a (deployment id, email) already there, so a crash between the append and the stamp
# — or a refreshed row — never writes a second line. A failure leaves the row (and every
# later row for the same account) NULL for the next pass; it never raises.

FORWARD_BATCH = 200
SHEET_HEADER = ["date", "name", "email", "deployment id", "license version", "product_updates"]
_COL_EMAIL, _COL_DEPLOYMENT, _COL_UPDATES = 2, 3, "F"
_TIMEOUT = 15.0
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # nosec B105 — a URL, not a secret
_SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
_RESEND = "https://api.resend.com"


def sheet_title(year: int) -> str:
    return f"Registrations {year:04d}"


class Sheet(Protocol):
    def rows(self, tab: str) -> list[list[str]] | None: ...  # None = no such tab
    def add_tab(self, tab: str, header: list[str]) -> None: ...
    def append(self, tab: str, values: list[str]) -> None: ...
    def set_cell(self, tab: str, cell: str, value: str) -> None: ...


class Audience(Protocol):
    def add(self, email: str, name: str) -> None: ...
    def remove(self, email: str) -> None: ...


# The forwarder's credentials are read from the INTAKE deployment's environment, never from
# `Settings` (D6): a box's config model has no field that could hold a Google or Resend secret.
FORWARDER_ENV = ("REGISTRATION_SHEET_ID", "REGISTRATION_GOOGLE_SA_JSON",
                 "REGISTRATION_RESEND_API_KEY", "REGISTRATION_RESEND_AUDIENCE_ID")


def forwarder_credentials() -> dict[str, str] | None:
    """The four forwarder values from the environment, or None unless every one is set."""
    vals = {k: os.environ.get(k, "").strip() for k in FORWARDER_ENV}
    return vals if all(vals.values()) else None


def forwarder_configured() -> bool:
    return forwarder_credentials() is not None


class GoogleSheet:
    """Google Sheets v4 over httpx, authenticated as a service account (JWT bearer grant)."""

    def __init__(self, sheet_id: str, sa_json: str, client: httpx.Client):
        self.sheet_id, self.client = sheet_id, client
        self._sa = json.loads(sa_json)
        self._token: str | None = None
        self._token_exp = 0.0

    def _auth(self) -> dict:
        now = time.time()
        if self._token is None or now > self._token_exp - 60:
            import jwt

            assertion = jwt.encode({
                "iss": self._sa["client_email"],
                "scope": "https://www.googleapis.com/auth/spreadsheets",
                "aud": self._sa.get("token_uri") or _GOOGLE_TOKEN_URL,
                "iat": int(now), "exp": int(now) + 3600,
            }, self._sa["private_key"], algorithm="RS256")
            r = self.client.post(self._sa.get("token_uri") or _GOOGLE_TOKEN_URL, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion})
            r.raise_for_status()
            body = r.json()
            self._token = body["access_token"]
            self._token_exp = now + float(body.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}"}

    def _range(self, tab: str, a1: str = "") -> str:
        return quote(f"'{tab}'" + (f"!{a1}" if a1 else ""), safe="")

    def rows(self, tab: str) -> list[list[str]] | None:
        r = self.client.get(f"{_SHEETS}/{self.sheet_id}",
                            params={"fields": "sheets.properties.title"}, headers=self._auth())
        r.raise_for_status()
        titles = {s["properties"]["title"] for s in r.json().get("sheets", [])}
        if tab not in titles:
            return None
        r = self.client.get(f"{_SHEETS}/{self.sheet_id}/values/{self._range(tab, 'A:F')}",
                            headers=self._auth())
        r.raise_for_status()
        return [[str(c) for c in row] for row in r.json().get("values", [])]

    def add_tab(self, tab: str, header: list[str]) -> None:
        r = self.client.post(f"{_SHEETS}/{self.sheet_id}:batchUpdate", headers=self._auth(),
                             json={"requests": [{"addSheet": {"properties": {"title": tab}}}]})
        r.raise_for_status()
        self.append(tab, header)

    def append(self, tab: str, values: list[str]) -> None:
        r = self.client.post(
            f"{_SHEETS}/{self.sheet_id}/values/{self._range(tab, 'A:F')}:append",
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            headers=self._auth(), json={"values": [values]})
        r.raise_for_status()

    def set_cell(self, tab: str, cell: str, value: str) -> None:
        r = self.client.put(f"{_SHEETS}/{self.sheet_id}/values/{self._range(tab, cell)}",
                            params={"valueInputOption": "RAW"}, headers=self._auth(),
                            json={"values": [[value]]})
        r.raise_for_status()


class ResendAudience:
    """The Resend product-updates audience. Adding an existing contact re-subscribes it;
    removing one that is already gone is success."""

    def __init__(self, api_key: str, audience_id: str, client: httpx.Client):
        self.client = client
        self.base = f"{_RESEND}/audiences/{quote(audience_id, safe='')}/contacts"
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def add(self, email: str, name: str) -> None:
        first, _, last = name.strip().partition(" ")
        r = self.client.post(self.base, headers=self.headers, json={
            "email": email, "first_name": first, "last_name": last, "unsubscribed": False})
        if r.status_code in (409, 422):  # already a contact: make sure it is subscribed
            r = self.client.patch(f"{self.base}/{quote(email, safe='')}", headers=self.headers,
                                  json={"unsubscribed": False})
        r.raise_for_status()

    def remove(self, email: str) -> None:
        r = self.client.delete(f"{self.base}/{quote(email, safe='')}", headers=self.headers)
        if r.status_code == 404:
            return
        r.raise_for_status()


def _find(rows: list[list[str]], deployment_id: str, email: str) -> int | None:
    """1-based sheet row number of this account's registration line, header excluded."""
    for i, row in enumerate(rows):
        if i == 0 and row[:len(SHEET_HEADER)] == SHEET_HEADER:
            continue
        if (len(row) > _COL_DEPLOYMENT and row[_COL_DEPLOYMENT] == deployment_id
                and row[_COL_EMAIL].lower() == email):
            return i + 1
    return None


def _registration_of(db: Session, row: RegistrationIntake) -> RegistrationIntake | None:
    return db.scalars(select(RegistrationIntake).where(
        RegistrationIntake.deployment_id == row.deployment_id,
        RegistrationIntake.email == row.email,
        RegistrationIntake.event == "registration")
        .order_by(RegistrationIntake.received_at, RegistrationIntake.id).limit(1)).first()


def forward_due(db: Session, *, sheet: Sheet | None = None, audience: Audience | None = None,
                now: datetime | None = None) -> dict:
    """Forward every unforwarded intake row, oldest first. Commits per row. Returns counts
    `{forwarded, held, skipped}`; `skipped` is the whole pass when no forwarder is
    configured (and no fakes were passed). Never raises for a network or API failure."""
    out = {"forwarded": 0, "held": 0, "skipped": 0}
    rows = db.scalars(select(RegistrationIntake)
                      .where(RegistrationIntake.forwarded_at.is_(None))
                      .order_by(RegistrationIntake.received_at, RegistrationIntake.id)
                      .limit(FORWARD_BATCH)).all()
    if not rows:
        return out
    client = None
    if sheet is None or audience is None:
        creds = forwarder_credentials()
        if creds is None:
            out["skipped"] = len(rows)
            return out
        client = httpx.Client(timeout=_TIMEOUT)
        sheet = sheet or GoogleSheet(creds["REGISTRATION_SHEET_ID"],
                                     creds["REGISTRATION_GOOGLE_SA_JSON"], client)
        audience = audience or ResendAudience(creds["REGISTRATION_RESEND_API_KEY"],
                                              creds["REGISTRATION_RESEND_AUDIENCE_ID"], client)
    tabs: dict[str, list[list[str]]] = {}  # this pass's read of each tab, kept current
    held: set[tuple[str, str]] = set()

    def tab_rows(tab: str) -> list[list[str]]:
        if tab not in tabs:
            got = sheet.rows(tab)
            if got is None:
                sheet.add_tab(tab, SHEET_HEADER)
                got = [list(SHEET_HEADER)]
            tabs[tab] = got
        return tabs[tab]

    try:
        for row in rows:
            key = (row.deployment_id, row.email)
            if key in held:
                out["held"] += 1
                continue
            try:
                if row.event == "registration":
                    tab = sheet_title(int(row.date[:4]))
                    lines = tab_rows(tab)
                    if _find(lines, row.deployment_id, row.email) is None:
                        line = [row.date, row.name, row.email, row.deployment_id,
                                row.license_version, ""]
                        sheet.append(tab, line)
                        lines.append(line)
                else:
                    reg = _registration_of(db, row)
                    if reg is not None and reg.forwarded_at is None:
                        held.add(key)  # its sheet line is not written yet
                        out["held"] += 1
                        continue
                    opted_in = row.event == "updates_opt_in"
                    if opted_in:
                        audience.add(row.email, row.name)
                    else:
                        audience.remove(row.email)
                    if reg is not None:
                        tab = sheet_title(int(reg.date[:4]))
                        n = _find(tab_rows(tab), reg.deployment_id, reg.email)
                        if n is not None:
                            sheet.set_cell(tab, f"{_COL_UPDATES}{n}", "yes" if opted_in else "no")
            except Exception:  # noqa: BLE001 — retried next pass; silence would be the bug
                logger.warning("registration forward failed for intake row %s", row.id,
                               exc_info=True)
                held.add(key)
                out["held"] += 1
                db.rollback()
                continue
            row.forwarded_at = now or utcnow()
            db.commit()
            out["forwarded"] += 1
    finally:
        if client is not None:
            client.close()
    return out
