"""GRPH-P137 Sessions (GRPH-2719): every sign-in is a row, refresh carries its id,
revocation is per-session or everywhere, and key activity keeps a session alive.

The acceptance walk:
- `gban login` (password or --pair) and a browser sign-in each create ONE session row;
  a cli session names the reporting machine.
- `gban logout` (POST /auth/session/logout) and Sign out on a row revoke that session,
  and a refresh with its token is refused.
- A session whose own refresh has not run for 14 days stays alive while a key it owns
  is used.
"""
from datetime import timedelta, timezone

from sqlalchemy import event

from app.db import SessionLocal
from app.models import ApiKey, Machine, Session as SessionRow, User, utcnow
from app.security.apikey import generate_api_key
from app.security.jwt import create_access_token, create_refresh_token, decode_token
from app.services import password_reset as reset_svc

ALEX = "alex@ascme-labs.com"
KATE = "kate@ascme-labs.com"
PW = "graphban"


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _login(client, email=ALEX, **extra):
    r = client.post("/api/auth/login", json={"email": email, "password": PW, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _auth(tok):
    return {"Authorization": f"Bearer {tok['access_token']}"}


def _sid(token):
    return decode_token(token)["sid"]


def _rows():
    with SessionLocal() as db:
        return db.query(SessionRow).all()


def _user_id(email=ALEX):
    with SessionLocal() as db:
        return db.query(User).filter(User.email == email).one().id


def _backdate_session(sid, days):
    with SessionLocal() as db:
        row = db.get(SessionRow, sid)
        row.last_active_at = utcnow() - timedelta(days=days)
        db.commit()


def _sessions(client, tok):
    r = client.get("/api/auth/sessions", headers=_auth(tok))
    assert r.status_code == 200, r.text
    return r.json()


def _login_minted_days_ago(client, monkeypatch, days, **extra):
    """Mint the login pair as if `days` had already passed. The access token is then
    expired too, so callers that need a live bearer mint a fresh one for the same sid."""
    from app.security import jwt as jwt_mod

    minted = utcnow() - timedelta(days=days)
    real_now = jwt_mod._now
    monkeypatch.setattr(jwt_mod, "_now", lambda: minted)
    tok = _login(client, **extra)
    monkeypatch.setattr(jwt_mod, "_now", real_now)
    return tok


def _bearer_for(sid, email=ALEX):
    return {"access_token": create_access_token(_user_id(email), 0, sid),
            "refresh_token": ""}


# ---- one row per sign-in --------------------------------------------------------------------

def test_browser_sign_in_creates_one_session_row(client):
    tok = _login(client)
    rows = _rows()
    assert len(rows) == 1
    assert rows[0].kind == "browser"
    assert rows[0].machine_id is None
    assert rows[0].revoked_at is None
    listed = _sessions(client, tok)
    assert len(listed) == 1
    assert listed[0]["id"] == _sid(tok["refresh_token"])
    assert listed[0]["state"] == "active"
    assert listed[0]["current"] is True
    assert listed[0]["live_keys"] == 0


def test_cli_password_login_names_the_reporting_machine(client):
    tok = _login(client, machine_id="gbm_laptop1", label="laptop")
    rows = _rows()
    assert len(rows) == 1
    assert rows[0].kind == "cli"
    assert rows[0].machine_id == "gbm_laptop1"
    listed = _sessions(client, tok)
    assert listed[0]["kind"] == "cli"
    # No machine has reported yet: the sign-in's own label names it.
    assert listed[0]["machine"] == "laptop"


def test_a_reported_machines_current_label_wins_over_the_signins_snapshot(client):
    tok = _login(client, machine_id="gbm_laptop1", label="old-name")
    with SessionLocal() as db:
        db.add(Machine(id="mch_x", user_id=_user_id(), machine_id="gbm_laptop1",
                       label="renamed"))
        db.commit()
    assert _sessions(client, tok)[0]["machine"] == "renamed"


def test_pair_sign_in_creates_one_cli_session_and_spends_the_pair_once(client):
    alex = _login(client)
    started = client.post("/api/cli/pair").json()
    assert client.post("/api/cli/pair/approve", headers=_auth(alex),
                       json={"user_code": started["user_code"]}).status_code == 204
    body = {"device_code": started["device_code"],
            "machine_id": "gbm_pairbox", "label": "pairbox"}
    got = client.post("/api/cli/pair/token", json=body)
    assert got.status_code == 200
    assert got.json()["status"] == "approved"
    rows = _rows()
    # alex's password login + the pair sign-in: exactly one row each.
    assert len(rows) == 2
    pair_row = next(r for r in rows if r.id == _sid(got.json()["refresh_token"]))
    assert pair_row.kind == "cli"
    assert pair_row.machine_id == "gbm_pairbox"
    # A second poll cannot mint a second session: the pair is spent.
    assert client.post("/api/cli/pair/token", json=body).status_code == 400
    assert len(_rows()) == 2


def test_register_creates_a_session(client):
    r = client.post("/api/auth/register", json={
        "name": "New Person", "email": "new@example.com", "handle": "newperson",
        "password": "correct-horse-battery", "accept_license": True})
    assert r.status_code == 201, r.text
    rows = _rows()
    assert len(rows) == 1
    assert rows[0].kind == "browser"
    assert rows[0].id == _sid(r.json()["refresh_token"])


# ---- refresh carries the session, stably ------------------------------------------------------

def test_refresh_keeps_the_same_session_and_records_activity(client):
    tok = _login(client)
    sid = _sid(tok["refresh_token"])
    _backdate_session(sid, days=3)
    r = client.post("/api/auth/refresh", json={"refresh_token": tok["refresh_token"]})
    assert r.status_code == 200
    new = r.json()
    assert _sid(new["refresh_token"]) == sid
    assert _sid(new["access_token"]) == sid
    with SessionLocal() as db:
        row = db.get(SessionRow, sid)
        assert utcnow() - _aware(row.last_active_at) < timedelta(minutes=1)
    # The ORIGINAL token still refreshes: the CLI never writes the rotated one back.
    again = client.post("/api/auth/refresh", json={"refresh_token": tok["refresh_token"]})
    assert again.status_code == 200
    assert _sid(again.json()["refresh_token"]) == sid
    assert len(_rows()) == 1


def test_refresh_of_a_revoked_session_is_refused(client):
    a = _login(client, machine_id="gbm_a", label="a")
    b = _login(client, machine_id="gbm_b", label="b")
    sid_a = _sid(a["refresh_token"])
    assert client.post(f"/api/auth/sessions/{sid_a}/revoke",
                       headers=_auth(a)).status_code == 204
    r = client.post("/api/auth/refresh", json={"refresh_token": a["refresh_token"]})
    assert r.status_code == 401
    assert "revoked" in r.text
    # The other machine's session is untouched.
    assert client.post("/api/auth/refresh",
                       json={"refresh_token": b["refresh_token"]}).status_code == 200
    # And the revoked session's ACCESS token is dead too, not only its refresh.
    assert client.get("/api/auth/me", headers=_auth(a)).status_code == 401
    assert client.get("/api/auth/me", headers=_auth(b)).status_code == 200


def test_session_logout_revokes_only_this_machines_session(client):
    a = _login(client, machine_id="gbm_a", label="a")
    b = _login(client, machine_id="gbm_b", label="b")
    assert client.post("/api/auth/session/logout", headers=_auth(a)).status_code == 204
    assert client.post("/api/auth/refresh",
                       json={"refresh_token": a["refresh_token"]}).status_code == 401
    assert client.post("/api/auth/refresh",
                       json={"refresh_token": b["refresh_token"]}).status_code == 200
    # token_version did NOT move: this was one machine's sign-out, not everywhere.
    assert client.get("/api/auth/me", headers=_auth(b)).status_code == 200
    with SessionLocal() as db:
        assert db.get(User, _user_id()).token_version == 0


def test_logout_everywhere_revokes_every_session_row(client):
    a = _login(client, machine_id="gbm_a", label="a")
    b = _login(client, machine_id="gbm_b", label="b")
    assert client.post("/api/auth/logout", headers=_auth(a)).status_code == 204
    for tok in (a, b):
        r = client.post("/api/auth/refresh", json={"refresh_token": tok["refresh_token"]})
        assert r.status_code == 401
    fresh = _login(client)
    listed = _sessions(client, fresh)
    assert len(listed) == 3
    assert [s["state"] for s in listed if s["id"] != _sid(fresh["refresh_token"])] == \
        ["revoked", "revoked"]


def test_password_change_revokes_every_session_and_opens_a_new_one(client):
    old = _login(client)
    r = client.post("/api/auth/me/password", headers=_auth(old),
                    json={"current_password": PW, "new_password": "new-password-123"})
    assert r.status_code == 200, r.text
    assert client.post("/api/auth/refresh",
                       json={"refresh_token": old["refresh_token"]}).status_code == 401
    new = r.json()
    assert client.get("/api/auth/me", headers=_auth(new)).status_code == 200
    listed = _sessions(client, new)
    assert len(listed) == 2
    assert next(s for s in listed if s["current"])["state"] == "active"
    assert next(s for s in listed if not s["current"])["state"] == "revoked"


def test_password_reset_confirm_revokes_every_session_and_opens_a_new_one(client):
    old = _login(client)
    with SessionLocal() as db:
        token = reset_svc.request_reset(db, email=ALEX, base_url="http://test")
    assert token
    r = client.post("/api/auth/password-reset/confirm",
                    json={"token": token, "new_password": "reset-password-123"})
    assert r.status_code == 200, r.text
    assert client.post("/api/auth/refresh",
                       json={"refresh_token": old["refresh_token"]}).status_code == 401
    listed = _sessions(client, r.json())
    assert len(listed) == 2
    assert next(s for s in listed if s["current"])["state"] == "active"


# ---- the idle window is the refresh lifetime, key activity included ---------------------------

def test_a_session_idle_past_the_refresh_lifetime_is_refused(client, monkeypatch):
    tok = _login_minted_days_ago(client, monkeypatch, days=15)
    sid = _sid(tok["refresh_token"])
    _backdate_session(sid, days=15)
    r = client.post("/api/auth/refresh", json={"refresh_token": tok["refresh_token"]})
    assert r.status_code == 401
    # The JWT itself is still valid: the idle window, not `exp`, is what refused it.
    assert r.json()["detail"] == "session expired"
    listed = _sessions(client, _login(client))
    assert next(s for s in listed if s["id"] == sid)["state"] == "expired"


def test_key_activity_keeps_a_session_alive_past_14_days_without_refresh(client, monkeypatch):
    """Acceptance 3: the drain uses its key every day; the person never types gban.

    The refresh token is the one login minted 15 days ago — the CLI never writes the
    rotated token back — so a JWT `exp` of login+14d would 401 before check_refresh.
    """
    tok = _login_minted_days_ago(client, monkeypatch, days=15,
                                 machine_id="gbm_drain", label="drain-host")
    sid = _sid(tok["refresh_token"])
    with SessionLocal() as db:
        key, _raw = generate_api_key(db, _user_id(), "drain key")
        key.session_id = sid
        key_id = key.id
        db.commit()
    _backdate_session(sid, days=15)
    # The key was used today (the key-lookup path stamps last_used).
    with SessionLocal() as db:
        db.query(ApiKey).filter(ApiKey.id == key_id).update({"last_used": utcnow()})
        db.commit()
    # Read the list BEFORE refreshing: a refresh touches last_active_at itself, and the
    # claim under test is that the KEY's activity is what keeps the session alive.
    listed = _sessions(client, _bearer_for(sid))
    row = next(s for s in listed if s["id"] == sid)
    assert row["state"] == "active"
    assert row["live_keys"] == 1
    # The listed last activity is the KEY's, not the stale refresh.
    assert row["last_activity_at"] > row["last_active_at"]
    refreshed = client.post("/api/auth/refresh",
                            json={"refresh_token": tok["refresh_token"]})
    assert refreshed.status_code == 200, refreshed.text
    assert _sid(refreshed.json()["refresh_token"]) == sid


def test_a_sid_refresh_token_has_no_jwt_exp_and_a_legacy_one_does(client):
    tok = _login(client)
    sid_payload = decode_token(tok["refresh_token"], expected_type="refresh")
    assert "sid" in sid_payload
    assert "exp" not in sid_payload
    legacy = create_refresh_token(_user_id(), 0)
    legacy_payload = decode_token(legacy, expected_type="refresh")
    assert "sid" not in legacy_payload
    assert "exp" in legacy_payload


def test_a_revoked_or_expired_keys_activity_does_not_keep_the_session_alive(client, monkeypatch):
    tok = _login_minted_days_ago(client, monkeypatch, days=15)
    sid = _sid(tok["refresh_token"])
    with SessionLocal() as db:
        key, _raw = generate_api_key(db, _user_id(), "drain key")
        key.session_id = sid
        key.revoked = True
        key.last_used = utcnow()
        db.commit()
    _backdate_session(sid, days=15)
    r = client.post("/api/auth/refresh", json={"refresh_token": tok["refresh_token"]})
    assert r.status_code == 401
    assert "expired" in r.text
    listed = _sessions(client, _login(client))
    assert next(s for s in listed if s["id"] == sid)["live_keys"] == 0


def test_sessions_list_query_count_does_not_grow_with_rows(client):
    """GET /auth/sessions used to run last_activity + live_keys per row."""
    tok = _login(client)
    engine = SessionLocal().get_bind()

    def count_list():
        n = {"sql": 0}

        def hit(*_a, **_k):
            n["sql"] += 1

        event.listen(engine, "before_cursor_execute", hit)
        try:
            listed = _sessions(client, tok)
        finally:
            event.remove(engine, "before_cursor_execute", hit)
        return n["sql"], len(listed)

    small_n, small_rows = count_list()
    for i in range(8):
        _login(client, machine_id=f"gbm_n1_{i}", label=f"box-{i}")
    big_n, big_rows = count_list()
    assert big_rows == small_rows + 8
    assert big_n == small_n, (small_n, big_n, small_rows, big_rows)


def test_live_keys_counts_only_live_keys_of_that_session(client):
    a = _login(client, machine_id="gbm_a", label="a")
    b = _login(client, machine_id="gbm_b", label="b")
    sid_a, sid_b = _sid(a["refresh_token"]), _sid(b["refresh_token"])
    with SessionLocal() as db:
        uid = _user_id()
        k1, _ = generate_api_key(db, uid, "a1")
        k2, _ = generate_api_key(db, uid, "a2")
        k3, _ = generate_api_key(db, uid, "a-dead")
        k4, _ = generate_api_key(db, uid, "b1")
        k5, _ = generate_api_key(db, uid, "no-owner")
        k1.session_id = k2.session_id = k3.session_id = sid_a
        k4.session_id = sid_b
        k3.revoked = True
        k5.session_id = None
        db.commit()
    listed = {s["id"]: s for s in _sessions(client, a)}
    assert listed[sid_a]["live_keys"] == 2
    assert listed[sid_b]["live_keys"] == 1


# ---- ownership, legacy tokens, and the list's scope -------------------------------------------

def test_the_list_is_per_user_and_revoke_needs_ownership(client):
    alex = _login(client)
    kate = _login(client, KATE)
    assert len(_sessions(client, alex)) == 1
    assert len(_sessions(client, kate)) == 1
    sid_alex = _sid(alex["refresh_token"])
    assert client.post(f"/api/auth/sessions/{sid_alex}/revoke",
                       headers=_auth(kate)).status_code == 404
    # Kate's own row is still active; alex's was not touched.
    assert _sessions(client, alex)[0]["state"] == "active"


def test_a_refresh_token_naming_someone_elses_session_is_refused(client):
    alex = _login(client)
    kate = _login(client, KATE)
    forged = create_refresh_token(_user_id(KATE), 0, _sid(alex["refresh_token"]))
    r = client.post("/api/auth/refresh", json={"refresh_token": forged})
    assert r.status_code == 401
    assert "unknown" in r.text


def test_tokens_minted_before_sessions_keep_working(client):
    """Upgrade compat: no sid on the token, no session row — tv alone still decides."""
    uid = _user_id()
    access = create_access_token(uid, 0)
    refresh = create_refresh_token(uid, 0)
    assert "sid" not in decode_token(access)
    assert client.get("/api/auth/me",
                      headers={"Authorization": f"Bearer {access}"}).status_code == 200
    r = client.post("/api/auth/refresh", json={"refresh_token": refresh})
    assert r.status_code == 200
    assert "sid" not in decode_token(r.json()["refresh_token"])
    assert _rows() == []


def test_session_logout_on_a_legacy_token_falls_back_to_sign_out_everywhere(client):
    tok = _login(client)
    uid = _user_id()
    legacy = create_access_token(uid, 0)
    assert client.post("/api/auth/session/logout",
                       headers={"Authorization": f"Bearer {legacy}"}).status_code == 204
    with SessionLocal() as db:
        assert db.get(User, uid).token_version == 1
    assert client.post("/api/auth/refresh",
                       json={"refresh_token": tok["refresh_token"]}).status_code == 401


def test_revoke_is_idempotent_and_keeps_the_first_revocation_time(client):
    tok = _login(client)
    sid = _sid(tok["refresh_token"])
    assert client.post(f"/api/auth/sessions/{sid}/revoke",
                       headers=_auth(_login(client))).status_code == 204
    with SessionLocal() as db:
        first = db.get(SessionRow, sid).revoked_at
    assert client.post(f"/api/auth/sessions/{sid}/revoke",
                       headers=_auth(_login(client))).status_code == 204
    with SessionLocal() as db:
        assert db.get(SessionRow, sid).revoked_at == first
