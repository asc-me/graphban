"""GRPH-2115: the intake forwards accepted rows to the yearly sheet and the Resend audience."""
import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models import RegistrationIntake
from app.services import registration_intake as intake_svc

URL = "/api/public/registrations"


def _event(**over):
    body = {"event": "registration", "deployment_id": "dep_1", "email": "lee@example.com",
            "name": "Lee Ray", "date": "2026-12-01", "license_version": "FSL-1.1/2026-07-21"}
    body.update(over)
    return body


class FakeSheet:
    def __init__(self):
        self.tabs: dict[str, list[list[str]]] = {}
        self.fail = False

    def rows(self, tab):
        if self.fail:
            raise httpx.ConnectError("down")
        return None if tab not in self.tabs else [list(r) for r in self.tabs[tab]]

    def add_tab(self, tab, header):
        self.tabs[tab] = [list(header)]

    def append(self, tab, values):
        if self.fail:
            raise httpx.ConnectError("down")
        self.tabs[tab].append(list(values))

    def set_cell(self, tab, cell, value):
        n = int(cell[1:])
        self.tabs[tab][n - 1][5] = value


class FakeAudience:
    def __init__(self):
        self.contacts: set[str] = set()
        self.calls: list[tuple[str, str]] = []

    def add(self, email, name):
        self.calls.append(("add", email))
        self.contacts.add(email)

    def remove(self, email):
        self.calls.append(("remove", email))
        self.contacts.discard(email)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _unforwarded(db):
    db.expire_all()
    return db.scalars(select(RegistrationIntake).where(
        RegistrationIntake.forwarded_at.is_(None))).all()


def test_a_registration_appears_once_in_its_years_sheet(client, db):
    sheet, aud = FakeSheet(), FakeAudience()
    assert client.post(URL, json=_event()).status_code == 202
    assert intake_svc.forward_due(db, sheet=sheet, audience=aud)["forwarded"] == 1
    assert client.post(URL, json=_event()).status_code == 202  # a retried post
    intake_svc.forward_due(db, sheet=sheet, audience=aud)
    tab = sheet.tabs["Registrations 2026"]
    assert tab[0] == intake_svc.SHEET_HEADER
    assert tab[1:] == [["2026-12-01", "Lee Ray", "lee@example.com", "dep_1",
                        "FSL-1.1/2026-07-21", ""]]
    assert _unforwarded(db) == []


def test_a_row_already_in_the_sheet_is_not_appended_again(client, db):
    """A crash between the append and the stamp: the next pass finds the line and stamps."""
    sheet, aud = FakeSheet(), FakeAudience()
    client.post(URL, json=_event())
    intake_svc.forward_due(db, sheet=sheet, audience=aud)
    for r in db.scalars(select(RegistrationIntake)):
        r.forwarded_at = None
    db.commit()
    assert intake_svc.forward_due(db, sheet=sheet, audience=aud)["forwarded"] == 1
    assert len(sheet.tabs["Registrations 2026"]) == 2


def test_opt_in_adds_opt_out_removes_and_the_sheet_records_it(client, db):
    sheet, aud = FakeSheet(), FakeAudience()
    client.post(URL, json=_event())
    client.post(URL, json=_event(event="updates_opt_in"))
    intake_svc.forward_due(db, sheet=sheet, audience=aud)
    assert aud.contacts == {"lee@example.com"}
    assert sheet.tabs["Registrations 2026"][1][5] == "yes"

    client.post(URL, json=_event(event="updates_opt_out", date="2026-12-02"))
    intake_svc.forward_due(db, sheet=sheet, audience=aud)
    assert aud.contacts == set()
    assert aud.calls == [("add", "lee@example.com"), ("remove", "lee@example.com")]
    assert sheet.tabs["Registrations 2026"][1][5] == "no"
    assert len(sheet.tabs["Registrations 2026"]) == 2  # the registration line stays
    assert _unforwarded(db) == []


def test_a_failure_leaves_the_account_unforwarded_for_the_next_pass(client, db):
    sheet, aud = FakeSheet(), FakeAudience()
    client.post(URL, json=_event())
    client.post(URL, json=_event(event="updates_opt_in"))
    sheet.fail = True
    out = intake_svc.forward_due(db, sheet=sheet, audience=aud)
    assert out["forwarded"] == 0 and out["held"] == 2
    assert aud.calls == []  # the opt-in waits behind its registration
    assert len(_unforwarded(db)) == 2
    sheet.fail = False
    assert intake_svc.forward_due(db, sheet=sheet, audience=aud)["forwarded"] == 2
    assert aud.contacts == {"lee@example.com"}


def test_without_credentials_rows_stay_unforwarded_and_intake_still_202(client, db,
                                                                         monkeypatch):
    for k in intake_svc.FORWARDER_ENV:
        monkeypatch.delenv(k, raising=False)
    assert client.post(URL, json=_event()).status_code == 202
    assert not intake_svc.forwarder_configured()
    assert intake_svc.forward_due(db) == {"forwarded": 0, "held": 0, "skipped": 1}
    assert len(_unforwarded(db)) == 1


def test_a_box_never_sends_a_forwarder_credential():
    from app.services import registration

    assert set(registration.WIRE_FIELDS) == {
        "event", "deployment_id", "email", "name", "date", "license_version"}


def test_resend_audience_add_resubscribes_and_remove_tolerates_gone():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(409, json={"message": "exists"})
        if req.method == "DELETE":
            return httpx.Response(404)
        return httpx.Response(200, json={})

    aud = intake_svc.ResendAudience("re_test", "aud_1",
                                    httpx.Client(transport=httpx.MockTransport(handler)))
    aud.add("lee@example.com", "Lee Ray")
    aud.remove("lee@example.com")
    assert seen == [("POST", "/audiences/aud_1/contacts"),
                    ("PATCH", "/audiences/aud_1/contacts/lee@example.com"),
                    ("DELETE", "/audiences/aud_1/contacts/lee@example.com")]


def test_forwarder_credentials_are_env_only_and_never_settings(monkeypatch):
    """D6: no forwarder credential is a `Settings` field (so none has a default a box ships);
    the forwarder reads them from the intake deployment's environment, all four or nothing."""
    names = " ".join(type(settings).model_fields).lower()
    for word in ("google", "resend", "sheet"):
        assert word not in names
    for k in intake_svc.FORWARDER_ENV:
        monkeypatch.setenv(k, "x")
    assert intake_svc.forwarder_configured()
    monkeypatch.setenv("REGISTRATION_RESEND_API_KEY", "")
    assert not intake_svc.forwarder_configured()
