"""GRPH-P137 Idle expiry and renewal (GRPH-2721).

Acceptance:
- A session-owned agent key unused for its idle window is revoked, and the window
  setting accepts 12 or 24 hours.
- A drain whose key was idle-revoked renews it from the machine's session and
  continues; the box links the old key to the new one.
- No key is renewed while it is still live.
- A drain whose session is revoked cannot renew (the client then stops on `gban login`).
- A person- or org-owned key is not revoked after 24 idle hours; it lapses after 30
  idle days, with a notice to its owner 7 days before.
"""
from datetime import timedelta

import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.db import SessionLocal
from app.models import Alert, ApiKey, Organization, OrgMembership, Project, User, utcnow
from app.security import apikey
from app.security.jwt import decode_token

ALEX = "alex@ascme-labs.com"
PW = "graphban"


def _login(client, email=ALEX, **extra):
    r = client.post("/api/auth/login", json={"email": email, "password": PW, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _auth(tok):
    return {"Authorization": f"Bearer {tok['access_token']}"}


def _sid(tok):
    return decode_token(tok["access_token"])["sid"]


def _mint(client, tok, **body):
    r = client.post("/api/api-keys", json={"name": "drain", **body}, headers=_auth(tok))
    assert r.status_code == 201, r.text
    return r.json()


def _call(client, plaintext):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "get_context", "arguments": {}}},
        headers={"X-API-Key": plaintext},
    )


def _idle(key_id, **delta):
    """Pretend the key was last used `delta` ago."""
    with SessionLocal() as db:
        db.query(ApiKey).filter(ApiKey.id == key_id).update(
            {"last_used": utcnow() - timedelta(**delta)})
        db.commit()


def _row(key_id):
    with SessionLocal() as db:
        row = db.get(ApiKey, key_id)
        db.expunge(row)
        return row


def _renew(client, tok, plaintext):
    return client.post("/api/api-keys/renew", json={"key": plaintext}, headers=_auth(tok))


def test_the_window_setting_accepts_12_or_24_hours_and_nothing_else():
    assert Settings(agent_key_idle_hours=12).agent_key_idle_hours == 12
    assert Settings(agent_key_idle_hours=24).agent_key_idle_hours == 24
    assert Settings().agent_key_idle_hours == 24
    for bad in (0, 6, 36, 48):
        with pytest.raises(ValidationError):
            Settings(agent_key_idle_hours=bad)


def test_a_session_key_unused_for_its_window_is_revoked_as_idle(client):
    tok = _login(client, machine_id="gbm_idle", label="idle-box")
    key = _mint(client, tok, origin="gban_setup", project_id="core")
    assert _call(client, key["plaintext"]).status_code == 200
    _idle(key["id"], hours=25)

    r = _call(client, key["plaintext"])
    assert r.status_code == 401
    # The refusal names the act in a field, so a client renews without parsing prose.
    assert r.json()["detail"]["revoked_act"] == "idle"
    row = _row(key["id"])
    assert row.revoked is True and row.revoked_act == "idle"


def test_the_12_hour_window_ends_a_key_the_24_hour_window_keeps(client, monkeypatch):
    tok = _login(client)
    key = _mint(client, tok, origin="fleet", project_id="core")
    _idle(key["id"], hours=13)
    assert _call(client, key["plaintext"]).status_code == 200  # 24h default: still live
    _idle(key["id"], hours=13)
    monkeypatch.setattr(settings, "agent_key_idle_hours", 12)
    assert _call(client, key["plaintext"]).status_code == 401
    assert _row(key["id"]).revoked_act == "idle"


def test_an_idle_key_renews_from_the_session_and_the_box_links_old_to_new(client):
    tok = _login(client, machine_id="gbm_renew", label="renew-box")
    sid = _sid(tok)
    key = _mint(client, tok, origin="gban_setup", project_id="core")
    _idle(key["id"], hours=30)
    assert _call(client, key["plaintext"]).status_code == 401

    r = _renew(client, tok, key["plaintext"])
    assert r.status_code == 201, r.text
    new = r.json()
    assert new["id"] != key["id"]
    assert new["plaintext"] != key["plaintext"]
    assert new["owner_kind"] == "session" and new["session_id"] == sid
    assert new["project_id"] == "core" and new["origin"] == "gban_setup"
    assert _call(client, new["plaintext"]).status_code == 200

    old = _row(key["id"])
    assert old.successor_id == new["id"]
    assert old.revoked_act == "idle"
    # The old key stays dead: renewal never revives it.
    assert _call(client, key["plaintext"]).status_code == 401
    # One renewal per idled key; its successor is the key to use.
    again = _renew(client, tok, key["plaintext"])
    assert again.status_code == 409
    assert new["id"] in again.text


def test_renew_revokes_a_lapsed_key_nobody_called_yet(client):
    tok = _login(client)
    key = _mint(client, tok, origin="fleet", project_id="core")
    _idle(key["id"], hours=48)
    r = _renew(client, tok, key["plaintext"])
    assert r.status_code == 201, r.text
    assert _row(key["id"]).revoked_act == "idle"


def test_a_live_key_is_never_renewed_and_keeps_its_value(client):
    tok = _login(client)
    key = _mint(client, tok, origin="gban_setup", project_id="core")
    _idle(key["id"], hours=23)
    r = _renew(client, tok, key["plaintext"])
    assert r.status_code == 409
    assert "live" in r.text
    assert _call(client, key["plaintext"]).status_code == 200
    row = _row(key["id"])
    assert row.revoked is False and row.successor_id is None


def test_a_key_revoked_by_a_person_is_not_renewed(client):
    tok = _login(client)
    key = _mint(client, tok, origin="gban_setup", project_id="core")
    assert client.delete(f"/api/api-keys/{key['id']}", headers=_auth(tok)).status_code == 204
    r = _renew(client, tok, key["plaintext"])
    assert r.status_code == 409
    assert "person" in r.text


def test_a_revoked_session_cannot_renew_its_idled_key(client):
    tok = _login(client, machine_id="gbm_gone", label="gone-box")
    sid = _sid(tok)
    key = _mint(client, tok, origin="gban_setup", project_id="core")
    _idle(key["id"], hours=30)
    assert _call(client, key["plaintext"]).status_code == 401
    assert client.post(f"/api/auth/sessions/{sid}/revoke",
                       headers=_auth(tok)).status_code == 204
    # The session's access token is dead, so the mint never happens.
    r = _renew(client, tok, key["plaintext"])
    assert r.status_code == 401
    refresh = client.post("/api/auth/refresh", json={"refresh_token": tok["refresh_token"]})
    assert refresh.status_code == 401
    assert _row(key["id"]).successor_id is None


def test_renewal_needs_the_callers_own_key(client):
    alex = _login(client)
    key = _mint(client, alex, origin="gban_setup", project_id="core")
    _idle(key["id"], hours=30)
    kate = _login(client, "kate@ascme-labs.com")
    assert _renew(client, kate, key["plaintext"]).status_code == 404
    assert _renew(client, alex, "gb_sk_" + "0" * 40).status_code == 404


def test_a_person_key_survives_24_idle_hours_and_lapses_after_30_days(client):
    tok = _login(client)
    key = _mint(client, tok, origin="web", project_id="core")
    assert key["owner_kind"] == "person"
    _idle(key["id"], hours=25)
    assert _call(client, key["plaintext"]).status_code == 200
    _idle(key["id"], days=31)
    assert _call(client, key["plaintext"]).status_code == 401
    assert _row(key["id"]).revoked_act == "idle"
    # A person's key is replaced by a person, not renewed by a tool.
    assert _renew(client, tok, key["plaintext"]).status_code == 409


def _user_id(email=ALEX):
    with SessionLocal() as db:
        return db.query(User).filter(User.email == email).one().id


def test_the_sweep_notices_the_owner_7_days_ahead_once_then_revokes(client):
    tok = _login(client)
    key = _mint(client, tok, origin="web", project_id="core")
    _idle(key["id"], days=22)
    with SessionLocal() as db:
        assert apikey.sweep_idle(db) == {"revoked": 0, "noticed": 0}
    _idle(key["id"], days=24)
    with SessionLocal() as db:
        assert apikey.sweep_idle(db)["noticed"] == 1
        assert apikey.sweep_idle(db)["noticed"] == 0  # once per idle period
        notes = db.query(Alert).filter(Alert.kind == apikey.IDLE_NOTICE_KIND).all()
        assert [n.user_id for n in notes] == [_user_id()]
        assert notes[0].item_id == key["id"]
    bell = client.get("/api/me/alerts", headers=_auth(tok))
    assert bell.status_code == 200, bell.text
    shown = [a for a in bell.json()["alerts"] if a["kind"] == apikey.IDLE_NOTICE_KIND]
    assert len(shown) == 1 and shown[0]["impact"] == "key"
    read = client.post(f"/api/me/alerts/{shown[0]['id']}/read", headers=_auth(tok))
    assert read.status_code == 200, read.text
    assert _call(client, key["plaintext"]).status_code == 200  # notice is not revocation
    _idle(key["id"], days=30, minutes=1)
    with SessionLocal() as db:
        assert apikey.sweep_idle(db)["revoked"] == 1
    assert _row(key["id"]).revoked_act == "idle"


def test_a_later_idle_period_gets_its_own_notice(client):
    """The notice tells the owner to use the key. Using it starts a new idle period,
    and that period gets its own 7-day notice rather than staying silent."""
    tok = _login(client)
    key = _mint(client, tok, origin="web", project_id="core")
    _idle(key["id"], days=24)
    with SessionLocal() as db:
        assert apikey.sweep_idle(db)["noticed"] == 1
        first = db.query(Alert).filter(
            Alert.kind == apikey.IDLE_NOTICE_KIND, Alert.item_id == key["id"]).one()
        # The suite does not advance the wall clock, so the first notice is aged into
        # the idle period it belonged to — before the use that starts the next one.
        first.created_at = utcnow() - timedelta(days=25)
        db.commit()
    with SessionLocal() as db:
        db.query(ApiKey).filter(ApiKey.id == key["id"]).update({"last_used": utcnow()})
        db.commit()
    _idle(key["id"], days=24)
    with SessionLocal() as db:
        assert apikey.sweep_idle(db)["noticed"] == 1
        notes = db.query(Alert).filter(
            Alert.kind == apikey.IDLE_NOTICE_KIND, Alert.item_id == key["id"]).all()
        assert len(notes) == 2
        assert apikey.sweep_idle(db)["noticed"] == 0  # still once in this period


def test_an_org_keys_notice_reaches_the_org_owner(client):
    with SessionLocal() as db:
        db.add(Organization(id="org_idle", name="Idle Org"))
        db.flush()
        db.get(Project, "core").org_id = "org_idle"
        db.add(OrgMembership(org_id="org_idle", user_id=_user_id(), role="owner"))
        db.add(OrgMembership(org_id="org_idle", user_id=_user_id("kate@ascme-labs.com"),
                             role="member"))
        db.commit()
    tok = _login(client)
    key = _mint(client, tok, origin="web", project_id="core", owner="org")
    _idle(key["id"], hours=25)
    assert _call(client, key["plaintext"]).status_code == 200
    _idle(key["id"], days=25)
    with SessionLocal() as db:
        apikey.sweep_idle(db)
        notes = db.query(Alert).filter(Alert.kind == apikey.IDLE_NOTICE_KIND).all()
        assert [n.user_id for n in notes] == [_user_id()]


def test_the_sweep_revokes_a_lapsed_session_key_before_it_is_tried(client):
    tok = _login(client)
    key = _mint(client, tok, origin="fleet", project_id="core")
    _idle(key["id"], hours=25)
    with SessionLocal() as db:
        assert apikey.sweep_idle(db)["revoked"] == 1
    listed = client.get("/api/api-keys", headers=_auth(tok)).json()
    row = next(r for r in listed if r["id"] == key["id"])
    assert row["revoked"] is True and row["revoked_act"] == "idle"


def test_an_unowned_key_is_on_no_idle_window(client):
    with SessionLocal() as db:
        row, raw = apikey.generate_api_key(db, _user_id(), "legacy")
        key_id = row.id
    _idle(key_id, days=90)
    assert _call(client, raw).status_code == 200


def test_settings_report_the_idle_windows(client):
    tok = _login(client)
    r = client.get("/api/settings/key-idle", headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json() == {"agent_key_idle_hours": 24, "agent_key_idle_hours_choices": [12, 24],
                        "owner_key_idle_days": 30, "owner_key_notice_days": 7}
