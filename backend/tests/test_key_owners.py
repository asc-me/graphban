"""GRPH-P137 Key owners (GRPH-2720): every new key has one owner, a key works only
while that owner does, and every revoke names the act that did it.

Acceptance:
- `gban setup` / fleet mint records the session; web mint records the person or the org.
- After the owning session is revoked, the key's next call is refused and the list
  shows it revoked by that sign-out.
- Removing a person from the org revokes their sessions' keys and their own keys;
  an org-owned key still works.
- Deleting an org revokes its org-owned keys at once.
- `gban setup` twice on one machine for one project leaves one live key.
- Every revoked key names the act; a successor link stays after the successor is revoked.
"""
from datetime import timedelta, timezone

from sqlalchemy import event

from app.config import settings
from app.db import SessionLocal
from app.models import ApiKey, OrgMembership, Organization, Project, User
from app.models import Session as SessionRow, utcnow
from app.security.apikey import generate_api_key, mark_revoked, verify_api_key
from app.security.deps import get_agent_key
from app.security.jwt import create_access_token, decode_token
from app.services import orgs as orgs_svc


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


def _mint(client, tok, **body):
    r = client.post("/api/api-keys", json={"name": "agent", **body}, headers=_auth(tok))
    assert r.status_code == 201, r.text
    return r.json()


def _call(client, plaintext):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "get_context", "arguments": {}}},
        headers={"X-API-Key": plaintext},
    )


def _listed(client, tok, key_id):
    rows = client.get("/api/api-keys", headers=_auth(tok)).json()
    return next(r for r in rows if r["id"] == key_id)


def _user_id(email=ALEX):
    with SessionLocal() as db:
        return db.query(User).filter(User.email == email).one().id


def test_setup_and_fleet_mints_record_the_session_web_records_the_person(client):
    tok = _login(client, machine_id="gbm_setup", label="setup-box")
    sid = _sid(tok)
    setup = _mint(client, tok, origin="gban_setup", project_id="core")
    assert setup["owner_kind"] == "session"
    assert setup["owner_id"] == sid
    assert setup["session_id"] == sid

    fleet = _mint(client, tok, origin="fleet", project_id="core")
    assert fleet["owner_kind"] == "session" and fleet["session_id"] == sid

    web = _mint(client, tok, origin="web", project_id="core")
    assert web["owner_kind"] == "person"
    assert web["owner_id"] == _user_id()


def test_a_fleet_wave_mint_records_the_session(client):
    tok = _login(client)
    sid = _sid(tok)
    r = client.post("/api/fleet/keys",
                    json={"project_id": "core", "role": "worker", "wave": "wave-1"},
                    headers=_auth(tok))
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        row = db.get(ApiKey, r.json()["id"])
        assert row.owner_kind == "session"
        assert row.session_id == sid


def _fleet_mint(client, headers, role="worker", wave="wave-1"):
    return client.post("/api/fleet/keys",
                       json={"project_id": "core", "role": role, "wave": wave},
                       headers=headers)


def _key(headers_or_plaintext):
    return {"X-API-Key": headers_or_plaintext}


def _fleet_keys():
    with SessionLocal() as db:
        return db.query(ApiKey).filter(ApiKey.origin == "fleet").count()


GATED = ["read", "write", "gate"]


def test_a_fleet_mint_on_a_session_owned_key_copies_that_session(client):
    """The key `gban setup` mints: session-owned, read and write, every role."""
    tok = _login(client, machine_id="gbm_fleet_copy", label="copy-box")
    sid = _sid(tok)
    caller = _mint(client, tok, origin="gban_setup", project_id="core")
    assert caller["owner_kind"] == "session" and caller["owner_id"] == sid
    r = _fleet_mint(client, _key(caller["plaintext"]), role="planner")
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        row = db.get(ApiKey, r.json()["id"])
        assert row.owner_kind == "session"
        assert row.owner_id == sid
        assert row.session_id == sid


def test_a_fleet_mint_on_a_person_owned_key_copies_that_person(client):
    tok = _login(client)
    caller = _mint(client, tok, origin="web", project_id="core", scopes=GATED)
    assert caller["owner_kind"] == "person" and caller["owner_id"] == _user_id()
    r = _fleet_mint(client, _key(caller["plaintext"]))
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        row = db.get(ApiKey, r.json()["id"])
        assert row.owner_kind == "person"
        assert row.owner_id == _user_id()
        assert row.session_id is None


def test_a_fleet_mint_on_an_ownerless_key_is_refused_and_names_gban_login(client):
    with SessionLocal() as db:
        _row, raw = generate_api_key(db, _user_id(), "legacy", project_id="core")
    before = _fleet_keys()
    for role in ("worker", "planner"):
        r = _fleet_mint(client, _key(raw), role=role)
        assert r.status_code == 422, r.text
        assert "gban login" in r.text
    assert _fleet_keys() == before
    with SessionLocal() as db:
        ownerless = db.query(ApiKey).filter(
            ApiKey.origin == "fleet", ApiKey.owner_kind.is_(None)).count()
        assert ownerless == 0


def test_a_session_token_with_no_session_is_refused_and_names_gban_login(client):
    """A token from before sessions carries no `sid`. It used to mint an ownerless key."""
    with SessionLocal() as db:
        user = db.query(User).filter(User.email == ALEX).one()
        bare = create_access_token(user.id, user.token_version)
    assert "sid" not in decode_token(bare)
    before = _fleet_keys()
    r = _fleet_mint(client, {"Authorization": f"Bearer {bare}"})
    assert r.status_code == 422, r.text
    assert "gban login" in r.text
    assert _fleet_keys() == before


# ---- the mint stays inside what the asking key holds (GRPH-2779, the bounce) ---------------

def test_a_worker_wave_key_cannot_mint_itself_into_a_planner(client):
    """The reviewer's reproduction: a worker-only wave key asked for all-in-one and got it."""
    tok = _login(client)
    worker = _fleet_mint(client, _auth(tok)).json()
    assert worker["roles"] == ["worker"]
    before = _fleet_keys()
    for role in ("all-in-one", "planner", "worker"):
        r = _fleet_mint(client, _key(worker["plaintext"]), role=role, wave="wave-2")
        assert r.status_code == 403, (role, r.text)
        assert "wave key cannot mint" in r.text
        assert r.json()["rule_id"] == "keys.fleet_mint_within_asking_key"
        assert "gban login" in r.json()["hint"]
    assert _fleet_keys() == before
    with SessionLocal() as db:
        assert db.get(ApiKey, worker["id"]).roles == ["worker"]


def test_a_planner_wave_key_cannot_mint_either(client):
    """Not a role question: a wave key that mints renews itself past End wave."""
    tok = _login(client)
    planner = _fleet_mint(client, _auth(tok), role="all-in-one").json()
    before = _fleet_keys()
    r = _fleet_mint(client, _key(planner["plaintext"]), role="planner", wave="wave-2")
    assert r.status_code == 403, r.text
    assert _fleet_keys() == before


def _utc(dt):
    """SQLite hands a stored time back naive, Postgres aware. Both are UTC."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _person_key(**kw):
    """A person-owned key that is not a wave key, with the roles and scopes given."""
    with SessionLocal() as db:
        uid = db.query(User).filter(User.email == ALEX).one().id
        row, raw = generate_api_key(db, uid, "narrow", project_id="core",
                                    owner_kind="person", owner_id=uid, **kw)
        return row.id, raw


def test_a_mint_cannot_permit_a_role_the_asking_key_does_not_hold(client):
    _id, raw = _person_key(scopes=GATED, roles=["worker"])
    before = _fleet_keys()
    for role in ("all-in-one", "planner"):
        r = _fleet_mint(client, _key(raw), role=role)
        assert r.status_code == 403, (role, r.text)
        assert "planner" in r.json()["detail"]
    also = client.post("/api/fleet/keys", headers=_key(raw),
                       json={"project_id": "core", "role": "worker", "also": ["planner"],
                             "wave": "wave-1"})
    assert also.status_code == 403, also.text
    assert _fleet_keys() == before
    # The control: the role it does hold is minted, and no wider.
    ok = _fleet_mint(client, _key(raw), role="worker")
    assert ok.status_code == 201, ok.text
    assert ok.json()["roles"] == ["worker"]


def test_a_mint_cannot_carry_a_scope_the_asking_key_does_not_hold(client):
    """A worker key carries `gate`. A read and write key cannot hand out what it lacks."""
    _id, raw = _person_key(scopes=["read", "write"])
    before = _fleet_keys()
    for role in ("worker", "all-in-one"):
        r = _fleet_mint(client, _key(raw), role=role)
        assert r.status_code == 403, (role, r.text)
        assert "gate" in r.json()["detail"]
    assert _fleet_keys() == before
    ok = _fleet_mint(client, _key(raw), role="planner")
    assert ok.status_code == 201, ok.text
    with SessionLocal() as db:
        assert "gate" not in db.get(ApiKey, ok.json()["id"]).scopes


def test_a_mint_keeps_the_asking_keys_prd_and_does_not_outlive_it(client):
    tok = _login(client)
    prd = client.post("/api/prds", json={"title": "Drained", "project_id": "core"},
                      headers=_auth(tok))
    assert prd.status_code in (200, 201), prd.text
    caller = _mint(client, tok, origin="web", prd_id=prd.json()["id"], scopes=GATED)
    soon = utcnow() + timedelta(hours=1)
    with SessionLocal() as db:
        row = db.get(ApiKey, caller["id"])
        assert row.prd_id
        bound = row.prd_id
        row.expires_at = soon
        db.commit()
    r = _fleet_mint(client, _key(caller["plaintext"]))
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        minted = db.get(ApiKey, r.json()["id"])
        assert minted.prd_id == bound
        assert _utc(minted.expires_at) == _utc(soon)
    # The control: a session mint is not limited to a PRD and runs its full day.
    full = _fleet_mint(client, _auth(tok), wave="wave-2")
    with SessionLocal() as db:
        day = db.get(ApiKey, full.json()["id"])
        assert day.prd_id is None
        assert _utc(day.expires_at) > _utc(soon)


def test_revoking_the_session_refuses_the_key_and_names_sign_out(client):
    tok = _login(client, machine_id="gbm_drain", label="drain")
    sid = _sid(tok)
    key = _mint(client, tok, origin="gban_setup", project_id="core")
    assert _call(client, key["plaintext"]).status_code == 200

    gone = client.post(f"/api/auth/sessions/{sid}/revoke", headers=_auth(tok))
    assert gone.status_code == 204, gone.text

    # The keys list must show the revoke before the key is used again: session
    # revoke itself records the act, not only the next lookup.
    again = _login(client)
    listed = _listed(client, again, key["id"])
    assert listed["revoked"] is True
    assert listed["revoked_act"] == "sign_out"

    assert _call(client, key["plaintext"]).status_code == 401
    row = _listed(client, again, key["id"])
    assert row["revoked"] is True
    assert row["revoked_act"] == "sign_out"


def test_an_unowned_key_minted_before_owners_still_authenticates(client):
    with SessionLocal() as db:
        _row, raw = generate_api_key(db, _user_id(), "legacy")
    assert _call(client, raw).status_code == 200


def test_setup_twice_leaves_one_live_key_for_that_session_and_project(client):
    tok = _login(client, machine_id="gbm_twice", label="twice")
    first = _mint(client, tok, origin="gban_setup", project_id="core")
    second = _mint(client, tok, origin="gban_setup", project_id="core")
    assert first["id"] != second["id"]
    assert _call(client, first["plaintext"]).status_code == 401
    assert _call(client, second["plaintext"]).status_code == 200
    old = _listed(client, tok, first["id"])
    assert old["revoked"] is True
    assert old["revoked_act"] == "adoption"
    assert old["successor_id"] == second["id"]

    # Revoking the successor by hand does not erase the adoption link.
    gone = client.delete(f"/api/api-keys/{second['id']}", headers=_auth(tok))
    assert gone.status_code == 204
    still = _listed(client, tok, first["id"])
    assert still["successor_id"] == second["id"]
    assert still["revoked_act"] == "adoption"
    new = _listed(client, tok, second["id"])
    assert new["revoked_act"] == "person"
    assert new["revoked_by_user_id"] == _user_id()


def _seed_org_with_kate(client):
    """Hosted-style org on the self-host schema: org, project, alex owner, kate member."""
    with SessionLocal() as db:
        db.add(Organization(id="org_keys", name="Keys Org"))
        db.flush()
        project = db.get(Project, "core")
        project.org_id = "org_keys"
        alex, kate = _user_id(), _user_id(KATE)
        db.add(OrgMembership(org_id="org_keys", user_id=alex, role="owner"))
        db.add(OrgMembership(org_id="org_keys", user_id=kate, role="member"))
        db.commit()
        return alex, kate


def test_an_org_admin_mints_an_org_owned_key(client):
    _seed_org_with_kate(client)
    tok = _login(client)
    key = _mint(client, tok, origin="web", project_id="core", owner="org")
    assert key["owner_kind"] == "org"
    assert key["owner_id"] == "org_keys"
    assert _call(client, key["plaintext"]).status_code == 200


def test_removing_a_person_revokes_their_keys_and_leaves_the_org_key(client):
    alex, kate = _seed_org_with_kate(client)
    kate_tok = _login(client, KATE, machine_id="gbm_kate", label="kate-box")
    person = _mint(client, kate_tok, origin="web", project_id="core")
    session_key = _mint(client, kate_tok, origin="gban_setup", project_id="core")
    alex_tok = _login(client)
    org_key = _mint(client, alex_tok, origin="web", project_id="core", owner="org")
    assert _call(client, person["plaintext"]).status_code == 200
    assert _call(client, session_key["plaintext"]).status_code == 200
    assert _call(client, org_key["plaintext"]).status_code == 200

    with SessionLocal() as db:
        actor = db.get(User, alex)
        orgs_svc.remove_member(db, "org_keys", kate, actor=actor)

    assert _call(client, person["plaintext"]).status_code == 401
    assert _call(client, session_key["plaintext"]).status_code == 401
    assert _call(client, org_key["plaintext"]).status_code == 200
    with SessionLocal() as db:
        assert db.get(ApiKey, person["id"]).revoked_act == "owner_ending"
        assert db.get(ApiKey, session_key["id"]).revoked_act == "sign_out"
        assert db.get(ApiKey, org_key["id"]).revoked is False


def test_deleting_an_org_revokes_its_org_owned_key_including_one_just_used(client):
    _seed_org_with_kate(client)
    tok = _login(client)
    key = _mint(client, tok, origin="web", project_id="core", owner="org")
    assert _call(client, key["plaintext"]).status_code == 200
    with SessionLocal() as db:
        orgs_svc.delete_org(db, "org_keys")
    assert _call(client, key["plaintext"]).status_code == 401
    with SessionLocal() as db:
        row = db.get(ApiKey, key["id"])
        assert row.revoked is True
        assert row.revoked_act == "owner_ending"


def test_owner_check_is_what_refuses_a_key_whose_session_is_gone(client):
    """Sabotage target: if verify skipped owner_alive, this key would still call.

    The session row is marked revoked without going through `sessions.revoke`, so
    the eager key sweep does not run. Lookup itself has to refuse a dead owner.
    """
    from app.models import Session as SessionRow
    from app.models import utcnow

    tok = _login(client)
    sid = _sid(tok)
    with SessionLocal() as db:
        row, raw = generate_api_key(
            db, _user_id(), "owned", project_id="core",
            owner_kind="session", owner_id=sid, session_id=sid)
        key_id = row.id
    assert verify_api_key(SessionLocal(), raw) is not None
    with SessionLocal() as db:
        ses = db.get(SessionRow, sid)
        ses.revoked_at = utcnow()
        db.commit()
        live = db.get(ApiKey, key_id)
        assert live.revoked is False
    with SessionLocal() as db:
        assert verify_api_key(db, raw) is None
        dead = db.get(ApiKey, key_id)
        assert dead.revoked is True
        assert dead.revoked_act == "sign_out"


def test_mark_revoked_keeps_the_first_act(client):
    with SessionLocal() as db:
        row, _raw = generate_api_key(db, _user_id(), "once")
        mark_revoked(row, "adoption", successor_id=None)
        mark_revoked(row, "person", user_id=_user_id())
        db.commit()
        db.refresh(row)
        assert row.revoked_act == "adoption"


# ---- the act names the cause (GRPH-2780) ----------------------------------------------------
# End wave, a posted bench run and a fixed expiry each record their own act. None of them is
# a person pressing Revoke, and a fixed expires_at passing is not measured idleness. Each
# test reads the act back from the keys list endpoint — the surface the keys page shows.


def test_end_wave_records_the_wave_ending_not_a_persons_revoke(client):
    tok = _login(client)
    key = client.post("/api/fleet/keys",
                      json={"project_id": "core", "role": "worker", "wave": "wave-1"},
                      headers=_auth(tok))
    assert key.status_code == 201, key.text
    ended = client.post("/api/fleet/end-wave",
                        json={"project_id": "core", "wave": "wave-1"}, headers=_auth(tok))
    assert ended.status_code == 200, ended.text
    row = _listed(client, tok, key.json()["id"])
    assert row["revoked"] is True
    assert row["revoked_act"] == "wave_ending"
    assert row["revoked_by_user_id"] is None


def test_bench_post_result_records_the_bench_ending_not_a_persons_revoke(client):
    tok = _login(client)
    poster = _mint(client, tok, project_id="core")
    h = {"X-API-Key": poster["plaintext"]}
    ident = {"vendor": "anthropic", "model": "sonnet", "binary_version": "1.2.3",
             "suite_id": "template", "suite_version": "0.1.0"}
    run = client.post("/api/bench/runs?project_id=core", headers=h,
                      json={**ident, "tasks": [{"id": "t1", "title": "fix a thing"}]})
    assert run.status_code == 200, run.text
    out = run.json()
    posted = client.post("/api/bench/results?project_id=core", headers=h,
                         json={**ident, "run_id": out["id"],
                               "outcomes": [{"task_id": "t1", "outcome": "check_green"}]})
    assert posted.status_code == 201, posted.text
    rows = client.get("/api/api-keys", headers=_auth(tok)).json()
    scratch = next(r for r in rows if r["name"] == f"bench run {out['id']}")
    assert scratch["revoked"] is True
    assert scratch["revoked_act"] == "bench_ending"
    assert scratch["revoked_by_user_id"] is None


def test_fixed_expiry_records_expiry_not_idle(client):
    from datetime import timedelta

    from app.models import utcnow

    tok = _login(client)
    key = _mint(client, tok, project_id="core")
    with SessionLocal() as db:
        row = db.get(ApiKey, key["id"])
        row.expires_at = utcnow() - timedelta(hours=1)
        db.commit()
    swept = client.post("/api/fleet/keys/revoke-expired", json={"project_id": "core"},
                        headers=_auth(tok))
    assert swept.status_code == 200, swept.text
    assert swept.json()["revoked"] == 1
    row = _listed(client, tok, key["id"])
    assert row["revoked"] is True
    assert row["revoked_act"] == "expiry"


# ---- one joined read per verification (GRPH-2781) -------------------------------------------

def _auth_selects(db, raw):
    """The SELECTs one authenticated request's auth dependency issues for a key.

    `get_agent_key` is what every agent request resolves through and it calls
    `verify_api_key` and nothing else, so this is the lookup's own statement count —
    the boundary, not just the function. SELECTs only: the `last_used` stamp is a
    deliberately separate, throttled WRITE, not one of the reads being counted.
    A fresh session matters: `db.get` serves from the identity map, which would hide
    the very round-trips being counted.
    """
    engine = db.get_bind()
    seen = []

    def hit(conn, cursor, statement, *a, **k):
        if statement.lstrip().upper().startswith("SELECT"):
            seen.append(" ".join(statement.split())[:120])

    event.listen(engine, "before_cursor_execute", hit)
    try:
        key = get_agent_key(x_api_key=raw, db=db)
    finally:
        event.remove(engine, "before_cursor_execute", hit)
    return key, seen


def test_a_session_owned_key_authenticates_in_one_query(client):
    """Sabotage: put back the separate session read in the lookup — this fails."""
    tok = _login(client)
    key = _mint(client, tok, origin="gban_setup", project_id="core")
    with SessionLocal() as db:
        row, selects = _auth_selects(db, key["plaintext"])
    assert row is not None and row.id == key["id"]
    assert len(selects) == 1, selects


def test_a_person_owned_key_authenticates_in_one_query(client):
    """Both person paths: a project membership and a global key with no project."""
    tok = _login(client)
    scoped = _mint(client, tok, origin="web", project_id="core")
    global_key = _mint(client, tok, origin="web")
    for minted in (scoped, global_key):
        with SessionLocal() as db:
            row, selects = _auth_selects(db, minted["plaintext"])
        assert row is not None and row.id == minted["id"]
        assert len(selects) == 1, selects


def test_an_org_owned_key_authenticates_in_one_query(client):
    """The org owner and a person seated through the org's project, each in one read."""
    _seed_org_with_kate(client)
    tok = _login(client)
    org_key = _mint(client, tok, origin="web", project_id="core", owner="org")
    person_key = _mint(client, tok, origin="web", project_id="core")
    for minted in (org_key, person_key):
        with SessionLocal() as db:
            row, selects = _auth_selects(db, minted["plaintext"])
        assert row is not None and row.id == minted["id"]
        assert len(selects) == 1, selects


def test_an_idle_session_refuses_its_key_but_live_key_activity_keeps_it_alive(client):
    """The joined read must carry the session's idle facts: its own last activity and
    the freshest `last_used` of its LIVE keys. Sabotage: drop the key-activity subquery
    (or count revoked keys in it) — this fails."""
    tok = _login(client)
    sid = _sid(tok)
    key = _mint(client, tok, origin="fleet", project_id="core")
    old = utcnow() - timedelta(days=settings.refresh_token_days + 1)
    with SessionLocal() as db:
        db.get(SessionRow, sid).last_active_at = old
        db.get(ApiKey, key["id"]).last_used = utcnow()
        db.commit()
    # The session's own activity is past the window; the key's recent use keeps it alive.
    with SessionLocal() as db:
        assert verify_api_key(db, key["plaintext"]) is not None
    # Age the key too. A revoked sister key's recent use must NOT rescue the session.
    with SessionLocal() as db:
        db.get(ApiKey, key["id"]).last_used = old
        dead, _raw = generate_api_key(
            db, _user_id(), "dead sister", project_id="core",
            owner_kind="session", owner_id=sid, session_id=sid)
        dead.revoked = True
        dead.last_used = utcnow()
        db.commit()
    with SessionLocal() as db:
        assert verify_api_key(db, key["plaintext"]) is None
        row = db.get(ApiKey, key["id"])
        assert row.revoked is True
        assert row.revoked_act == "idle"
