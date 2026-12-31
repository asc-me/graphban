"""A browser sign-in ends after BROWSER_SESSION_MAX_DAYS (GRPH-P167)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.db import SessionLocal
from app.models import ApiKey, Session as SessionRow, User, utcnow
from app.security.apikey import generate_api_key, owner_alive
from app.security.jwt import create_refresh_token

ALEX = "alex@ascme-labs.com"


def _login(client):
    r = client.post("/api/auth/login", json={"email": ALEX, "password": "graphban"})
    assert r.status_code == 200, r.text
    return r.json()


def _sid(tok):
    from app.security.jwt import decode_token
    return decode_token(tok["refresh_token"], expected_type="refresh")["sid"]


def _age(sid, days, *, active_days=0):
    with SessionLocal() as db:
        row = db.get(SessionRow, sid)
        row.created_at = utcnow() - timedelta(days=days)
        row.last_active_at = utcnow() - timedelta(days=active_days)
        db.commit()


def _refresh(c, tok, **extra):
    return c.post("/api/auth/refresh",
                       json={"refresh_token": tok["refresh_token"], **extra})


def test_browser_refreshed_daily_works_on_day_89_and_is_refused_on_91(client):
    tok = _login(client)
    sid = _sid(tok)
    _age(sid, 89)
    assert _refresh(client, tok).status_code == 200
    # Refreshing did not move the start date.
    with SessionLocal() as db:
        assert (utcnow() - db.get(SessionRow, sid).created_at.replace(
            tzinfo=utcnow().tzinfo)).days == 89
    _age(sid, 91)
    r = _refresh(client, tok)
    assert r.status_code == 401
    assert r.json()["detail"] == "session max_age"


def test_a_gban_session_of_the_same_age_still_refreshes(client):
    tok = _login(client)
    sid = _sid(tok)
    with SessionLocal() as db:
        db.get(SessionRow, sid).kind = "cli"
        db.commit()
    _age(sid, 91)
    assert _refresh(client, tok).status_code == 200


def test_a_key_owned_by_a_browser_session_past_max_age_is_refused(client):
    tok = _login(client)
    sid = _sid(tok)
    with SessionLocal() as db:
        user = db.query(User).filter_by(email=ALEX).one()
        key, _raw = generate_api_key(db, user.id, "k")
        key.owner_kind, key.owner_id, key.session_id = "session", sid, sid
        key_id = key.id
        db.commit()
        assert owner_alive(db, key)[0] is True
    _age(sid, 91)
    with SessionLocal() as db:
        assert owner_alive(db, db.get(ApiKey, key_id))[0] is False


@pytest.mark.parametrize("value", ["0", "366", "ninety", "-1"])
def test_a_max_days_outside_1_to_365_stops_the_start_and_names_the_setting(value):
    with pytest.raises(ValidationError) as err:
        Settings(_env_file=None, browser_session_max_days=value)
    assert "BROWSER_SESSION_MAX_DAYS" in str(err.value)


def test_the_default_is_90_days():
    assert Settings(_env_file=None).browser_session_max_days == 90


def test_browser_refresh_token_with_no_session_is_refused_and_a_gban_one_is_not(client):
    tok = _login(client)
    from app.security.jwt import decode_token
    uid = decode_token(tok["refresh_token"], expected_type="refresh")["sub"]
    legacy = {"refresh_token": create_refresh_token(uid, 0, None)}
    assert _refresh(client, legacy, client="browser").status_code == 401
    assert _refresh(client, legacy).status_code == 200


def test_sessions_list_shows_the_end_date_for_browser_only(client):
    tok = _login(client)
    r = client.get("/api/auth/sessions",
                   headers={"Authorization": f"Bearer {tok['access_token']}"})
    row = r.json()[0]
    assert row["kind"] == "browser" and row["ends_at"]
