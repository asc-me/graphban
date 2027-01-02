"""GRPH-2288 — a watcher reads the attempt records of the children it started.

The spend cap's 24-hour window comes from `GET /api/fleet/watcher-attempts`. A record counts
only for a seat whose wave carries the watcher's prefix AND was minted by an agent on the
calling key; a running child (no exit report) is absent; a missing token report comes back
null, never zero.

Sabotage: drop the `_key_supervises_seat` test in `harness.watcher_attempts` and
`test_another_keys_children_are_not_returned` fails; drop the wave filter and
`test_a_persons_drain_and_a_second_watcher_on_the_same_key_do_not_count` fails.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from tests.test_fleet_observations import _bind, _item, _ok, _project, _setup_key

from app.models import AttemptTelemetry


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _attempt(db, proj, seat, *, reported, tin=10, tout=5):
    row = AttemptTelemetry(id=str(uuid.uuid4()), project_id=proj, enrolment_id=seat.id,
                           tokens_in=tin, tokens_out=tout, reported_at=reported)
    db.add(row)
    db.commit()
    return row


W = "watch-prd-approved-"


def _get(client, key, since, prefix=W):
    return client.get("/api/fleet/watcher-attempts",
                      params={"since": since.isoformat(), "wave_prefix": prefix},
                      headers={"X-API-Key": key})


def test_returns_own_finished_children_in_the_window_only(client, auth, db):
    proj, hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    sup = _ok(client, setup, "register_agent", {"label": "w", "branch": "gb/w"})
    _w, item = _item(client, hand, title="x")
    now = datetime.now(timezone.utc)
    inside = _attempt(db, proj, _bind(db, proj, item, wave=W + "GRPH-P1", minted_by=sup["agent_id"]),
                      reported=now - timedelta(hours=2))
    _attempt(db, proj, _bind(db, proj, item, wave=W + "GRPH-P1", minted_by=sup["agent_id"]),
             reported=now - timedelta(hours=30))
    running = _attempt(db, proj, _bind(db, proj, item, wave=W + "GRPH-P1", minted_by=sup["agent_id"]),
                       reported=now)
    running.reported_at = None
    db.commit()
    unreported = _attempt(db, proj, _bind(db, proj, item, wave=W + "GRPH-P1", minted_by=sup["agent_id"]),
                          reported=now - timedelta(hours=1), tin=None, tout=None)
    got = _get(client, setup, now - timedelta(hours=24))
    assert got.status_code == 200, got.text
    rows = {r["id"]: r for r in got.json()["attempts"]}
    assert set(rows) == {inside.id, unreported.id}
    assert rows[inside.id]["tokens_in"] == 10
    assert rows[unreported.id]["tokens_in"] is None and rows[unreported.id]["tokens_out"] is None


def _second_session(client):
    """A second sign-in of the same person. Setup uniqueness is per session+project,
    so two live setup keys on one project need two sessions (two machines)."""
    r = client.post("/api/auth/login", json={
        "email": "alex@ascme-labs.com", "password": "graphban",
        "machine_id": "gbm_watch_other", "label": "other-box"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_another_keys_children_are_not_returned(client, auth, db):
    proj, hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    other, _oid = _setup_key(client, _second_session(client), proj)
    mine = _ok(client, setup, "register_agent", {"label": "a", "branch": "gb/a"})
    _w, item = _item(client, hand, title="y")
    now = datetime.now(timezone.utc)
    _attempt(db, proj, _bind(db, proj, item, wave=W + "GRPH-P1", minted_by=mine["agent_id"]),
             reported=now - timedelta(hours=1))
    got = _get(client, other, now - timedelta(hours=24))
    assert got.status_code == 200 and got.json()["attempts"] == []


def test_a_persons_drain_and_a_second_watcher_on_the_same_key_do_not_count(client, auth, db):
    proj, hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    sup = _ok(client, setup, "register_agent", {"label": "w", "branch": "gb/w"})
    _w, item = _item(client, hand, title="z")
    now = datetime.now(timezone.utc)
    mine = _attempt(db, proj, _bind(db, proj, item, wave=W + "GRPH-P1", minted_by=sup["agent_id"]),
                    reported=now - timedelta(hours=1))
    _attempt(db, proj, _bind(db, proj, item, wave="wave", minted_by=sup["agent_id"]),
             reported=now - timedelta(hours=1))
    _attempt(db, proj, _bind(db, proj, item, wave="watch-review-ready-review-X",
                             minted_by=sup["agent_id"]),
             reported=now - timedelta(hours=1))
    # A LIKE wildcard in the prefix is matched literally, not as "any character".
    _attempt(db, proj, _bind(db, proj, item, wave="watchXprd-approved-GRPH-P1",
                             minted_by=sup["agent_id"]),
             reported=now - timedelta(hours=1))
    got = _get(client, setup, now - timedelta(hours=24))
    assert [r["id"] for r in got.json()["attempts"]] == [mine.id]
    assert _get(client, setup, now - timedelta(hours=24), prefix="watch_prd").json()[
        "attempts"] == []


def test_a_blank_prefix_is_refused(client, auth, db):
    proj, _hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    got = _get(client, setup, datetime.now(timezone.utc), prefix=" ")
    assert got.status_code == 422


# ---- GRPH-2309: an unstick child's attempt is in the stuck watcher's window -------------------

def test_an_unstick_childs_attempt_is_in_the_stuck_watchers_window(client, auth, db):
    """Minted, posted and read through the routes the watcher uses: `/unstick` mints a seat
    whose wave is `unstick:<drain>:<reason>`, the exit post records its tokens, and the stuck
    watcher's tag (`watch-stuck-`) reads it. No other watcher's tag does."""
    proj, _hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    sup = _ok(client, setup, "register_agent", {"label": "w", "branch": "gb/w"})
    minted = client.post("/api/fleet/unstick", headers={"X-API-Key": setup}, json={
        "project_id": proj, "action": "mint", "drain": "gb-p7", "reason": "idle",
        "agent_id": sup["agent_id"]})
    assert minted.status_code == 200, minted.text
    assert minted.json()["wave"] == "unstick:gb-p7:idle"
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    assert _get(client, setup, since, prefix="watch-stuck-").json()["attempts"] == []
    posted = client.post("/api/fleet/attempts", headers={"X-API-Key": setup}, json={
        "enrolment_id": minted.json()["seat_id"], "tokens_in": 700, "tokens_out": 50,
        "adapter": "claude"})
    assert posted.status_code in (200, 202), posted.text
    rows = _get(client, setup, since, prefix="watch-stuck-").json()["attempts"]
    assert [(r["tokens_in"], r["tokens_out"]) for r in rows] == [(700, 50)]
    assert _get(client, setup, since, prefix="watch-stuck-gb-p7").json()["attempts"] == rows
    assert _get(client, setup, since, prefix="watch-stuck-other").json()["attempts"] == []
    for other in ("watch-wait-decision-", "watch-prd-approved-", "watch-review-ready-"):
        assert _get(client, setup, since, prefix=other).json()["attempts"] == [], other


def test_an_unstick_seat_counts_as_a_start_of_the_stuck_watcher(client, auth, db):
    """`watcher_started_since` reads the same seats, so a cap notice repeats after a start."""
    from app.services import harness as harness_svc
    from app.models import ApiKey
    from app.services.fleet import mint_unstick_seat

    proj, _hand, _planner = _project(client, auth)
    setup, kid = _setup_key(client, auth, proj)
    sup = _ok(client, setup, "register_agent", {"label": "w", "branch": "gb/w"})
    before = datetime.now(timezone.utc) - timedelta(seconds=5)
    key = db.get(ApiKey, kid)
    assert not harness_svc.watcher_started_since(db, key, before, "watch-stuck-")
    assert mint_unstick_seat(db, minter_id=sup["agent_id"], project_id=proj, api_key=key,
                             drain="gb-p7", reason="stuck") is not None
    db.commit()
    assert harness_svc.watcher_started_since(db, key, before, "watch-stuck-")
    assert not harness_svc.watcher_started_since(db, key, before, "watch-wait-decision-")


def test_spend_limits_are_the_deployment_and_the_org_and_name_neither_as_unread(
        client, auth, db, monkeypatch):
    """GRPH-2746. Null is "looked, and none is stated". The route returns the same two
    numbers a drain binds to, and the read does not touch items or attempt records.
    Sabotage: return deployment null from the route and the 400 assertion fails."""
    from app.config import settings
    from app.models import Entitlement, Organization, Project
    from app.services.drains import project_spend_limits
    from tests.test_drains import _Statements

    monkeypatch.setattr(settings, "fleet_spend_cap", None)
    proj, _hand, _planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)

    def fetch(**params):
        return client.get("/api/fleet/spend-limits", params=params,
                          headers={"X-API-Key": setup})

    got = fetch()
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["project_id"] == proj
    assert body["deployment"] is None and body["org"] is None
    assert body["org_basis"]
    assert "spent" not in body and "attempts" not in body

    monkeypatch.setattr(settings, "fleet_spend_cap", 400)
    org = Organization(id="org-watch", name="Watch")
    db.add(org)
    db.flush()
    db.get(Project, proj).org_id = org.id
    db.add(Entitlement(id="ent_watch", org_id=org.id, vendor="anthropic", kind="local",
                       runner="", plan_label="", reset_cadence="", token_budget=1000))
    db.commit()
    db.expire_all()
    with _Statements(db) as seen:
        same = project_spend_limits(db, proj)
    sql = " ".join(seen.sql).lower()
    assert "items" not in sql and "attempt_telemetry" not in sql, sql
    db.expire_all()
    with _Statements(db) as route_seen:
        got = fetch(project_id=proj)
    route_sql = " ".join(route_seen.sql).lower()
    assert " from items" not in route_sql and "attempt_telemetry" not in route_sql, route_sql
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["deployment"] == 400 == same["deployment"]
    assert body["org"] == 1000 == same["org"]

    monkeypatch.setattr(settings, "fleet_spend_cap", 0)
    assert fetch(project_id=proj).json()["deployment"] == 0
    monkeypatch.setattr(settings, "fleet_spend_cap", -1)
    assert fetch(project_id=proj).json()["deployment"] is None
    monkeypatch.setattr(settings, "fleet_spend_cap", True)
    assert fetch(project_id=proj).json()["deployment"] is None

    missing = fetch(project_id="no-such-project")
    assert missing.status_code == 404
    blank = fetch(project_id="")
    assert blank.status_code == 200 and blank.json()["project_id"] == proj

    # A session is a person, not an API key. API-key-only answered 401, and the
    # cross-org read sweep does not count 401 as a block. The session reads the
    # same deployment ceiling the key does.
    monkeypatch.setattr(settings, "fleet_spend_cap", 400)
    own = client.get("/api/fleet/spend-limits", params={"project_id": proj}, headers=auth)
    assert own.status_code == 200, own.text
    assert own.json()["project_id"] == proj
    assert own.json()["deployment"] == 400
    assert own.json()["org"] == 1000
    denied = client.get(
        "/api/fleet/spend-limits", params={"project_id": "no-such-project"}, headers=auth)
    assert denied.status_code == 404, denied.text
    unnamed = client.get("/api/fleet/spend-limits", headers=auth)
    assert unnamed.status_code == 422, unnamed.text
