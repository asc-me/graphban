"""GRPH-2286: the server records one unstick seat per stuck drain and reason (P115 D1)."""
from datetime import datetime, timedelta, timezone

import pytest

from app.services import fleet


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Unstick"}, headers=auth).json()["id"]


@pytest.fixture(autouse=True)
def _planner(monkeypatch):
    monkeypatch.setattr(fleet, "eligible_roles", lambda api_key: ("planner", "worker"))


def _mint(db, proj, drain="GRPH-P1", reason="idle"):
    return fleet.mint_unstick_seat(db, minter_id="w", project_id=proj, api_key=None,
                                   drain=drain, reason=reason)


def test_seat_is_recorded_against_drain_and_reason(db, proj):
    row, _ = _mint(db, proj)
    assert row.wave == "unstick:GRPH-P1:idle"
    assert fleet.unstick_attempt(db, proj, "GRPH-P1", "idle")["id"] == row.id
    assert fleet.unstick_attempt(db, proj, "GRPH-P1", "stuck") is None


def test_a_recorded_attempt_mints_no_second_seat(db, proj):
    assert _mint(db, proj) is not None
    assert _mint(db, proj) is None
    assert _mint(db, proj, reason="review-unclaimed") is not None


def test_seat_expired_as_never_registered_is_not_an_attempt(db, proj):
    row, _ = _mint(db, proj)
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert fleet.unstick_attempt(db, proj, "GRPH-P1", "idle") is None
    assert _mint(db, proj) is not None


def test_a_consumed_seat_stays_an_attempt_past_expiry(db, proj):
    row, _ = _mint(db, proj)
    row.consumed_at = datetime.now(timezone.utc)
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert fleet.unstick_attempt(db, proj, "GRPH-P1", "idle") is not None
    assert _mint(db, proj) is None


def test_any_mint_of_an_unstick_wave_is_refused_once_an_attempt_is_recorded(db, proj):
    """The rule is the server's, whichever door the mint comes through (`mint_enrolment`)."""
    fleet.mint_enrolment_as(db, minter_id="w", project_id=proj, role="worker", api_key=None,
                            wave=fleet.unstick_wave("D9", "idle"))
    with pytest.raises(fleet.UnstickAttemptRecorded):
        fleet.mint_enrolment_as(db, minter_id="w", project_id=proj, role="worker",
                                api_key=None, wave=fleet.unstick_wave("D9", "idle"))
    # an ordinary wave is untouched by the rule
    fleet.mint_enrolment_as(db, minter_id="w", project_id=proj, role="worker", api_key=None,
                            wave="wave-1")
    fleet.mint_enrolment_as(db, minter_id="w", project_id=proj, role="worker", api_key=None,
                            wave="wave-1")


# ---- the `/api/fleet/unstick` route the `--on stuck` watcher reads and writes ----------------

@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "watcher", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


def _agent(client, key) -> str:
    r = client.post("/api/mcp", headers={"X-API-Key": key},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "register_agent",
                                     "arguments": {"label": "watcher", "role_hint": "planner"}}})
    return r.json()["result"]["structuredContent"]["agent_id"]


def _u(client, key, proj, action, **kw):
    return client.post("/api/fleet/unstick", headers={"X-API-Key": key},
                       json={"project_id": proj, "action": action, "drain": "gb-p7",
                             "reason": "stuck", **kw})


def test_route_mints_one_seat_and_reads_it_back(client, key, proj):
    assert _u(client, key, proj, "state").json()["seat"] is None
    agent = _agent(client, key)
    got = _u(client, key, proj, "mint", agent_id=agent)
    assert got.status_code == 200, got.text
    assert got.json()["enrolment_code"] and got.json()["wave"] == "unstick:gb-p7:stuck"
    # a restarted watcher (a new agent on the same key) reads the same record
    assert _u(client, key, proj, "state").json()["seat"] == "unused"
    again = _u(client, key, proj, "mint", agent_id=_agent(client, key))
    assert again.status_code == 409 and again.json()["seat"] == "unused"


def test_route_mint_needs_a_registered_agent(client, key, proj):
    assert _u(client, key, proj, "mint", agent_id="nobody").status_code == 422


def test_route_posts_one_alert_per_drain_and_reason_and_clears_it(client, key, proj, db):
    from app.models import Alert

    first = _u(client, key, proj, "alert", text="GRPH-9: owner-close needed").json()
    assert first["posted"] is True and first["alert_open"] is True
    for _ in range(3):
        assert _u(client, key, proj, "alert", text="still").json()["posted"] is False
    assert _u(client, key, proj, "state").json()["alert_open"] is True
    rows = db.query(Alert).filter(Alert.kind == "drain_stuck").all()
    assert len(rows) == 1 and rows[0].body == "GRPH-9: owner-close needed"
    assert _u(client, key, proj, "clear").json()["cleared"] == 1
    assert _u(client, key, proj, "state").json()["alert_open"] is False
    assert _u(client, key, proj, "alert").json()["posted"] is True  # a new episode


def test_stuck_alert_reaches_the_bell(client, key, proj, auth):
    _u(client, key, proj, "alert", text="gb-p7 is still stuck after one unstick attempt")
    got = client.get("/api/me/alerts", headers=auth)
    assert got.status_code == 200, got.text
    rows = [a for a in got.json()["alerts"] if a["kind"] == "drain_stuck"]
    assert len(rows) == 1 and "still stuck" in rows[0]["body"]


def test_route_refuses_a_project_the_key_cannot_write(client, auth, key):
    other = client.post("/api/projects", json={"name": "Other"}, headers=auth).json()["id"]
    stranger = client.post("/api/api-keys", json={"name": "s", "project_id": other,
                                                  "scopes": ["read", "write"]},
                           headers=auth).json()["plaintext"]
    proj_of_key = client.post("/api/projects", json={"name": "Third"}, headers=auth).json()["id"]
    assert _u(client, stranger, proj_of_key, "state").status_code == 404
    assert _u(client, key, other, "alert").status_code == 404


def test_route_refuses_an_unknown_action(client, key, proj):
    assert _u(client, key, proj, "spawn").status_code == 422
