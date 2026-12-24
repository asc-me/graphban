"""GRPH-P137 Keys minted before owners (GRPH-2722).

Acceptance:
- Every key that existed before owners still authenticates and is listed under
  "No owner" (`unowned`) with Revoke.
- gban/gbfleet replace such a key with one owned by the machine's session; the old key
  is superseded by the new key's first successful call, and revoked only once nothing has
  used it for the agent idle window (GRPH-2812: another machine may still hold it).
- When that first call fails the old key keeps working, the next run tries again, and
  the keys page marks the old key "adoption failing" with the last error.
- A key with no owner that goes 30 days unused is revoked; one in use keeps working.
"""
from datetime import timedelta

from app.db import SessionLocal
from app.models import ApiKey, User, utcnow
from app.security.apikey import generate_api_key
from app.security.jwt import decode_token


ALEX = "alex@ascme-labs.com"
KATE = "kate@ascme-labs.com"
PW = "graphban"


def _login(client, email=ALEX, **extra):
    r = client.post("/api/auth/login", json={"email": email, "password": PW, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _auth(tok):
    return {"Authorization": f"Bearer {tok['access_token']}"}


def _sid(tok):
    return decode_token(tok["access_token"])["sid"]


def _call(client, plaintext):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "get_context", "arguments": {}}},
        headers={"X-API-Key": plaintext},
    )


def _user_id(email=ALEX):
    with SessionLocal() as db:
        return db.query(User).filter(User.email == email).one().id


def _legacy_key(email=ALEX, **fields):
    """A key as it exists on a box before owners shipped: no owner, no session."""
    with SessionLocal() as db:
        row, plaintext = generate_api_key(
            db, _user_id(email), "agentledger delegation", ["read", "write"], "core",
            None, origin="gban_setup", commit=False)
        for name, value in fields.items():
            setattr(row, name, value)
        db.commit()
        return row.id, plaintext


def _row(key_id):
    with SessionLocal() as db:
        row = db.get(ApiKey, key_id)
        db.expunge(row)
        return row


def _listed(client, tok, key_id):
    rows = client.get("/api/api-keys", headers=_auth(tok)).json()
    return next(r for r in rows if r["id"] == key_id)


def test_a_key_minted_before_owners_authenticates_and_is_listed_unowned(client):
    key_id, plaintext = _legacy_key()
    assert _call(client, plaintext).status_code == 200
    tok = _login(client)
    row = _listed(client, tok, key_id)
    assert row["unowned"] is True
    assert row["revoked"] is False
    assert row["adoption_error"] is None
    assert row["last_used"] is not None
    # Revoke is the page's only act on it, and it works.
    assert client.delete(f"/api/api-keys/{key_id}", headers=_auth(tok)).status_code == 204
    assert _call(client, plaintext).status_code == 401


def test_owned_keys_are_not_listed_unowned(client):
    tok = _login(client)
    r = client.post("/api/api-keys", json={"name": "web", "project_id": "core"},
                    headers=_auth(tok))
    assert r.status_code == 201, r.text
    assert r.json()["unowned"] is False


def _age(key_id, hours):
    """Move a superseded key's mint, swap and last use `hours` into the past."""
    with SessionLocal() as db:
        row = db.get(ApiKey, key_id)
        row.unowned_idle_from = row.unowned_idle_from - timedelta(hours=hours)
        row.created_at = row.created_at - timedelta(hours=hours)
        if row.last_used is not None:
            row.last_used = row.last_used - timedelta(hours=hours)
        db.commit()


def _adopt(client, old, tok):
    """What gban and gbfleet both do: mint the successor, then make its first call."""
    out = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok)).json()
    assert out["state"] == "minted", out
    c = client.post("/api/api-keys/adopt/confirm", headers={"X-API-Key": out["plaintext"]})
    assert c.status_code == 200, c.text
    return out


def test_adoption_mints_a_session_key_and_the_old_lapses_once_unused(client):
    key_id, old = _legacy_key(prd_id=None, base_url="http://box:8080")
    tok = _login(client, machine_id="gbm_laptop", label="laptop")
    sid = _sid(tok)

    r = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["state"] == "minted" and out["adopts_key_id"] == key_id
    new_id, new = out["id"], out["plaintext"]
    successor = _row(new_id)
    assert successor.owner_kind == "session" and successor.owner_id == sid
    assert successor.session_id == sid
    assert successor.name == "agentledger delegation"
    assert successor.project_id == "core" and successor.origin == "gban_setup"
    assert set(successor.scopes) == {"read", "write"}
    assert successor.base_url == "http://box:8080"

    # Both live during adoption; the key file still holds the old one.
    assert _row(key_id).revoked is False
    assert _call(client, old).status_code == 200
    assert _row(key_id).revoked is False

    # The successor's first successful call supersedes the old key.
    c = client.post("/api/api-keys/adopt/confirm", headers={"X-API-Key": new})
    assert c.status_code == 200, c.text
    assert c.json() == {"id": new_id, "adopted": key_id}
    superseded = _row(key_id)
    assert superseded.revoked is False and superseded.successor_id == new_id

    # Only this machine used it, and it holds the successor now: unused for the idle
    # window, the old key is revoked, by adoption rather than as idled out.
    _age(key_id, 25)
    assert _call(client, old).status_code == 401
    gone = _row(key_id)
    assert gone.revoked is True
    assert gone.revoked_act == "adoption"
    assert gone.successor_id == new_id
    assert _call(client, new).status_code == 200


def test_a_key_another_machine_still_uses_survives_the_adoption(client):
    """GRPH-2812: one `gban whoami` on a laptop killed every drain on another host."""
    key_id, old = _legacy_key()
    assert _call(client, old).status_code == 200  # the drain on the other machine
    laptop = _login(client, machine_id="gbm_laptop")
    first = _adopt(client, old, laptop)
    assert _call(client, old).status_code == 200

    # Still working a day at a time, for as long as that machine keeps calling. The stamp
    # is set by hand because `last_used` writes are throttled to one a minute.
    for _ in range(3):
        _age(key_id, 20)
        assert _call(client, old).status_code == 200
        with SessionLocal() as db:
            db.get(ApiKey, key_id).last_used = utcnow()
            db.commit()
    assert _listed(client, laptop, key_id)["revoked"] is False

    # The other machine then adopts it in its own turn, and the laptop's key is untouched.
    box = _login(client, machine_id="gbm_box")
    second = _adopt(client, old, box)
    assert second["id"] != first["id"]
    assert _call(client, first["plaintext"]).status_code == 200
    assert _call(client, second["plaintext"]).status_code == 200
    _age(key_id, 25)
    assert _call(client, old).status_code == 401
    assert _row(key_id).revoked_act == "adoption"


def test_a_long_quiet_key_gets_the_whole_window_from_the_swap(client):
    """A weekly job on another machine is not cut off the moment a laptop adopts its key."""
    quiet = utcnow() - timedelta(days=6)
    key_id, old = _legacy_key(created_at=quiet, last_used=quiet, unowned_idle_from=quiet)
    _adopt(client, old, _login(client))
    assert _call(client, old).status_code == 200
    assert _row(key_id).revoked is False


def test_the_list_sweep_revokes_a_superseded_key_nothing_uses(client):
    key_id, old = _legacy_key()
    tok = _login(client)
    out = _adopt(client, old, tok)
    assert _listed(client, tok, key_id)["revoked"] is False
    _age(key_id, 25)
    listed = _listed(client, tok, key_id)
    assert listed["revoked"] is True
    assert listed["revoked_act"] == "adoption" and listed["successor_id"] == out["id"]


def test_a_completed_adoption_clears_the_earlier_failure(client):
    key_id, old = _legacy_key()
    tok = _login(client)
    client.post("/api/api-keys/adopt/failed", json={"key": old, "error": "timed out"},
                headers=_auth(tok))
    assert _listed(client, tok, key_id)["adoption_error"] == "timed out"
    _adopt(client, old, tok)
    listed = _listed(client, tok, key_id)
    assert listed["adoption_error"] is None and listed["adoption_failed_at"] is None


def test_any_first_call_by_the_successor_completes_the_adoption(client):
    key_id, old = _legacy_key()
    tok = _login(client)
    out = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok)).json()
    assert _row(key_id).successor_id is None
    assert _call(client, out["plaintext"]).status_code == 200
    assert _row(key_id).successor_id == out["id"]


def test_an_owned_key_is_not_adopted(client):
    tok = _login(client)
    r = client.post("/api/api-keys", json={"name": "s", "project_id": "core",
                                           "origin": "gban_setup"}, headers=_auth(tok))
    owned = r.json()
    out = client.post("/api/api-keys/adopt", json={"key": owned["plaintext"]},
                      headers=_auth(tok))
    assert out.status_code == 200
    assert out.json() == {"state": "owned", "id": owned["id"], "adopts_key_id": None,
                          "plaintext": None}


def test_another_persons_key_is_not_found(client):
    _key_id, old = _legacy_key(email=KATE)
    tok = _login(client)
    r = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok))
    assert r.status_code == 404


def test_a_failed_swap_keeps_the_old_key_and_marks_it_adoption_failing(client):
    key_id, old = _legacy_key()
    tok = _login(client)
    first = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok)).json()
    # The successor's first call never landed; the client says why.
    r = client.post("/api/api-keys/adopt/failed",
                    json={"key": old, "error": "could not reach http://box: timed out"},
                    headers=_auth(tok))
    assert r.status_code == 200, r.text
    assert r.json()["adoption_error"] == "could not reach http://box: timed out"
    listed = _listed(client, tok, key_id)
    assert listed["unowned"] and not listed["revoked"]
    assert listed["adoption_error"] == "could not reach http://box: timed out"
    assert listed["adoption_failed_at"] is not None
    # The run carries on with the old key.
    assert _call(client, old).status_code == 200

    # The next run tries again: a fresh successor, and the unused earlier one is retired.
    second = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok)).json()
    assert second["state"] == "minted" and second["id"] != first["id"]
    assert _row(first["id"]).revoked is True
    assert _call(client, first["plaintext"]).status_code == 401
    assert _call(client, second["plaintext"]).status_code == 200
    assert _row(key_id).successor_id == second["id"]


def test_an_unused_successor_idles_out_within_a_day(client):
    key_id, old = _legacy_key()
    tok = _login(client)
    out = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok)).json()
    with SessionLocal() as db:
        db.get(ApiKey, out["id"]).created_at = utcnow() - timedelta(hours=25)
        db.commit()
    assert _call(client, out["plaintext"]).status_code == 401
    dead = _row(out["id"])
    assert dead.revoked_act == "idle"
    # The old key was never revoked: the swap never happened.
    assert _row(key_id).revoked is False
    assert _call(client, old).status_code == 200


def test_signing_out_the_session_revokes_the_successor_and_leaves_the_old_key(client):
    key_id, old = _legacy_key()
    tok = _login(client, machine_id="gbm_x")
    out = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok)).json()
    r = client.post("/api/auth/session/logout", headers=_auth(tok))
    assert r.status_code in (200, 204), r.text
    assert _call(client, out["plaintext"]).status_code == 401
    assert _row(out["id"]).revoked_act == "sign_out"
    assert _call(client, old).status_code == 200
    # After a new `gban login`, adoption is tried again.
    tok2 = _login(client, machine_id="gbm_x")
    again = client.post("/api/api-keys/adopt", json={"key": old}, headers=_auth(tok2))
    assert again.status_code == 200 and again.json()["state"] == "minted"


def test_adoption_without_a_session_id_is_refused_and_recorded(client):
    from app.security.jwt import create_access_token

    key_id, old = _legacy_key()
    with SessionLocal() as db:
        user = db.get(User, _user_id())
        token = create_access_token(user.id, user.token_version)
    r = client.post("/api/api-keys/adopt", json={"key": old},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 422
    assert "gban login" in _row(key_id).adoption_error


def test_an_unowned_key_unused_before_ship_still_authenticates_on_ship_day(client):
    """A monthly job last used 31 days ago still works the day owners ship."""
    key_id, plaintext = _legacy_key(created_at=utcnow() - timedelta(days=90),
                                    last_used=utcnow() - timedelta(days=31))
    assert _call(client, plaintext).status_code == 200
    tok = _login(client)
    listed = _listed(client, tok, key_id)
    assert listed["unowned"] is True
    assert listed["revoked"] is False


def test_an_unowned_key_unused_30_days_is_revoked(client):
    shipped = utcnow() - timedelta(days=40)
    stale_id, stale = _legacy_key(created_at=utcnow() - timedelta(days=40),
                                  last_used=utcnow() - timedelta(days=31),
                                  unowned_idle_from=shipped)
    never_id, _never = _legacy_key(created_at=utcnow() - timedelta(days=31),
                                   unowned_idle_from=shipped)
    busy_id, busy = _legacy_key(created_at=utcnow() - timedelta(days=90),
                                last_used=utcnow() - timedelta(days=2),
                                unowned_idle_from=shipped)
    # The lookup refuses the stale one on its next call ...
    assert _call(client, stale).status_code == 401
    assert _row(stale_id).revoked_act == "idle"
    # ... and the list sweep revokes the one nothing calls any more.
    tok = _login(client)
    assert _listed(client, tok, never_id)["revoked"] is True
    assert _row(never_id).revoked_act == "idle"
    # One in use keeps working until it is adopted.
    assert _call(client, busy).status_code == 200
    assert _listed(client, tok, busy_id)["revoked"] is False


def test_an_owned_key_is_not_lapsed_by_the_unowned_window(client):
    tok = _login(client)
    r = client.post("/api/api-keys", json={"name": "web", "project_id": "core"},
                    headers=_auth(tok)).json()
    with SessionLocal() as db:
        row = db.get(ApiKey, r["id"])
        row.created_at = utcnow() - timedelta(days=40)
        row.last_used = utcnow() - timedelta(days=35)
        db.commit()
    assert _listed(client, tok, r["id"])["revoked"] is False
