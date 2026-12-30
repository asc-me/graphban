"""Unified triage feed (GRPH-1135 / PRD-60 D5)."""
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app.models import Item, Request


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _feed(client, auth, pid="core"):
    r = client.get(f"/api/projects/{pid}/triage", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _req(client, auth, type_="bug", title="Crash on save"):
    r = client.post("/api/requests", headers=auth,
                    json={"type": type_, "title": title, "project_id": "core"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _item(client, auth, title, status="backlog", **kw):
    r = client.post("/api/items", headers=auth, json={"title": title, "project_id": "core", **kw})
    assert r.status_code in (200, 201), r.text
    key = r.json()["id"]
    if status != "backlog":
        client.patch(f"/api/items/{key}", headers=auth, json={"status": status})
    return key


def test_all_kinds_needs_you_first_with_view_counts(client, auth, db, triage_project):
    """GRPH-3344 (the approved design): the feed opens on what a person can act on now —
    requests and collisions — and a ticket blocked with only a written reason is Waiting on
    other work, not Needs you. Each view's count matches its rows."""
    from app.services import items as items_svc
    from app.services import requests as req_svc

    pid = triage_project
    req_svc.create_request(db, type_="bug", title="Crash on save", project_id=pid)
    req_svc.create_request(db, type_="feature", title="Dark mode", project_id=pid)
    a = items_svc.create_item(db, project_id=pid, title="Edit router", status="next",
                              touchpoints=["app/routers/x.py"])
    b = items_svc.create_item(db, project_id=pid, title="Edit router too", status="next",
                              touchpoints=["app/routers/x.py"])
    blocked = _blocked(db, "Needs a call", reason="waiting on legal sign-off", project=pid)
    f = _feed(client, auth, pid)
    kinds = [r["kind"] for r in f["rows"]]
    assert {"bug", "feature", "collision", "blocker"} <= set(kinds)
    assert f["failed_sources"] == []
    c = f["counts"]
    for view in ("needs_you", "waiting", "no_reason"):
        assert c[view] == sum(r["view"] == view for r in f["rows"])
    assert c["needs_you"] == 3  # the bug, the feature and the collision
    assert c["waiting"] == 1 and c["no_reason"] == 0
    assert c["all"] == len(f["rows"])
    assert all(r["view"] == "needs_you" for r in f["rows"][:c["needs_you"]])
    blocker = next(r for r in f["rows"] if r["id"] == blocked.key)
    assert blocker["reason"] == "waiting on legal sign-off"
    assert blocker["view"] == "waiting"
    assert blocker["next_step"] == "waiting on legal sign-off"  # the blocker's own text
    assert blocker["rank_reason"] != "waiting on other work"
    col = next(r for r in f["rows"] if r["kind"] == "collision"
               and {a.key, b.key} <= {m["id"] for m in r["members"]})
    assert col["risk"] == "serialize"
    assert col["recommendation"] == (
        "Running them together is what produces the conflict this check exists to predict."
    )
    assert col["view"] == "needs_you" and col["group"] == "other"


def test_collision_recommendation_blocked_when_a_member_is_held(client, auth):
    held = _item(client, auth, "Held member", touchpoints=["app/shared.py"], status="in_progress")
    _item(client, auth, "Waiting behind", status="next", touchpoints=["app/shared.py"])
    f = _feed(client, auth)
    col = next(r for r in f["rows"] if r["kind"] == "collision"
               and held in {m["id"] for m in r["members"]})
    assert col["risk"] == "blocked"
    assert col["recommendation"] == (
        "the overlap is already held, so a second claim would be refused rather than queued"
    )


def test_failing_source_is_named_not_empty(client, auth, monkeypatch):
    before = _feed(client, auth)
    _req(client, auth)
    from app.services import collision

    def boom(*a, **k):
        raise RuntimeError("clustering down")

    monkeypatch.setattr(collision, "triage", boom)
    f = _feed(client, auth)
    assert f["failed_sources"] == ["collisions"]
    assert not any(r["kind"] == "collision" for r in f["rows"])
    bugs = lambda feed: sum(r["kind"] == "bug" for r in feed["rows"])
    assert len(f["rows"]) > 0 and bugs(f) == bugs(before) + 1


def test_snoozed_request_returns_after_its_date(client, auth, db):
    rid = _req(client, auth)
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert client.post(f"/api/requests/{rid}/snooze", headers=auth, json={"until": until}).status_code == 200
    assert rid not in {r["id"] for r in _feed(client, auth)["rows"]}
    req = db.get(Request, rid)
    req.snoozed_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert rid in {r["id"] for r in _feed(client, auth)["rows"]}


def test_collision_id_stable_until_member_set_changes(client, auth):
    _item(client, auth, "One", status="next", touchpoints=["app/a.py"])
    _item(client, auth, "Two", status="next", touchpoints=["app/a.py"])
    def ids():
        return {r["id"] for r in _feed(client, auth)["rows"] if r["kind"] == "collision"}
    first = ids()
    assert first and ids() == first
    _item(client, auth, "Three", status="next", touchpoints=["app/a.py"])
    assert ids() != first


def test_other_projects_key_is_refused(client, auth):
    r = client.get("/api/projects/does-not-exist/triage", headers=auth)
    assert r.status_code == 404


def test_decision_wait_rows_carry_question_state_and_only_response_needed_counts(
        client, auth, db):
    from app.services import items as items_svc
    from app.services import links as links_svc

    ticket = items_svc.create_item(db, project_id="core", title="needs an answer",
                                   status="in_progress")
    wait = items_svc.create_item(db, project_id="core", title="which store?", status="blocked",
                                 question="Which store?", options=["a", "b"])
    gate = items_svc.create_item(db, project_id="core", title="merge it", status="blocked",
                                 tags=["wait:merge"])
    links_svc.create_link(db, a=ticket.id, b=wait.id, type_="dependency", project_id="core")
    items_svc.update_item(db, ticket.id, status="blocked")
    f = _feed(client, auth)
    rows = {r["id"]: r for r in f["rows"]}
    assert rows[wait.key]["question_state"] == "checking"
    assert "question_state" not in rows[gate.key]
    assert f["waiting_on_person"] == 0
    wait.decision = {**wait.decision, "needs_person_at": "2026-11-11T10:00:00+00:00"}
    db.commit()
    f = _feed(client, auth)
    rows = {r["id"]: r for r in f["rows"]}
    assert rows[wait.key]["question_state"] == "response_needed"
    assert f["waiting_on_person"] == 1


# --- GRPH-1529: an answered decision shows who answered and whether a drain is live ---------


def _answered_pair(db, title="which store?"):
    from app.services import items as items_svc
    from app.services import links as links_svc
    from app.services import prds as prds_svc

    prd = prds_svc.create_prd(db, project_id="core", title="Store", body="## A\n\nx\n")
    ticket = items_svc.create_item(db, project_id="core", title="needs an answer",
                                   status="in_progress", prd_id=prd.id)
    ticket.claimed_by = "core-A1"
    wait = items_svc.create_item(db, project_id="core", title=title, status="blocked",
                                 question="Which store?", options=["redis", "postgres"])
    links_svc.create_link(db, a=ticket.id, b=wait.id, type_="dependency", project_id="core")
    items_svc.update_item(db, ticket.id, status="blocked")
    db.refresh(ticket)
    return prd, ticket, wait


def test_agent_answer_shows_source_quote_and_restart_command_on_the_row(client, auth, db):
    from app.services import waits as waits_svc

    _, ticket, wait = _answered_pair(db)
    waits_svc.answer_wait(db, wait.id, choice="redis", agent="core-A7",
                          source={"kind": "session", "quote": "the user said redis"})
    f = _feed(client, auth)
    row = next(r for r in f["rows"] if r["id"] == wait.key)
    assert row["kind"] == "answered" and row["answer"] == "redis"
    assert row["answered_by"] == "answered from session by core-A7"
    assert row["by"]["agent"] == "core-A7" and row["source"]["kind"] == "session"
    assert row["quote"] == "the user said redis"
    key = ticket.prd_key
    assert row["drain"] == {"status": "not_live", "prd": key,
                            "message": f"No drain is running for {key}.",
                            "command": f"gban fleet until --project core --prd {key}"}
    # Listed, but not waiting on anyone: it adds to no tab's count.
    assert f["counts"]["all"] == sum(r["kind"] != "answered" for r in f["rows"])
    assert f["waiting_on_person"] == 0


def test_person_answer_shows_the_person_and_a_live_drain(client, auth, db):
    from app.models import Agent, Enrolment, utcnow
    from app.services import waits as waits_svc

    prd, _, wait = _answered_pair(db)
    db.add(Enrolment(id="enr-tri-live", project_id="core", code_hash="x", role="worker",
                     prd_id=prd.id, expires_at=utcnow() + timedelta(hours=1)))
    db.flush()
    db.add(Agent(id="core-A88", project_id="core", number=88, enrolment_id="enr-tri-live",
                 state="working", last_seen_at=utcnow()))
    db.commit()
    r = client.post(f"/api/items/{wait.key}/answer", headers=auth, json={"option": "postgres"})
    assert r.status_code == 200, r.text
    row = next(r for r in _feed(client, auth)["rows"] if r["id"] == wait.key)
    assert row["answered_by"].startswith("answered by ") and row["by"]["agent"] is None
    assert row["quote"] is None and row["source"] is None
    assert row["drain"]["status"] == "live"
    assert row["drain"]["message"].startswith("A drain is running for ")


def test_answered_row_leaves_the_feed_after_the_window(client, auth, db):
    from app.services import triage as triage_svc
    from app.services import waits as waits_svc

    _, _, wait = _answered_pair(db)
    waits_svc.answer_wait(db, wait.id, choice="redis")
    assert any(r["id"] == wait.key for r in _feed(client, auth)["rows"])
    db.refresh(wait)
    wait.done_at = wait.done_at - timedelta(seconds=triage_svc.ANSWERED_WINDOW_SECONDS + 60)
    db.commit()
    assert all(r["id"] != wait.key for r in _feed(client, auth)["rows"])


# --- GRPH-1571: one row per question ---------------------------------------------------------


def _ticket_and_wait(db, extra_gate=None):
    from app.services import items as items_svc
    from app.services import links as links_svc

    ticket = items_svc.create_item(db, project_id="core", title="needs an answer",
                                   status="in_progress")
    wait = items_svc.create_item(db, project_id="core", title="which store?", status="blocked",
                                 question="Which store?", options=["a", "b"])
    links_svc.create_link(db, a=ticket.id, b=wait.id, type_="dependency", project_id="core")
    if extra_gate:
        gate = items_svc.create_item(db, project_id="core", title="merge it", status="blocked",
                                     tags=[extra_gate])
        links_svc.create_link(db, a=ticket.id, b=gate.id, type_="dependency", project_id="core")
    items_svc.update_item(db, ticket.id, status="blocked")
    return ticket, wait


def test_question_only_ticket_row_is_dropped_and_wait_names_it(client, auth, db):
    blockers = lambda feed: sum(r["kind"] == "blocker" for r in feed["rows"])
    before = blockers(_feed(client, auth))
    ticket, wait = _ticket_and_wait(db)
    f = _feed(client, auth)
    ids = [r["id"] for r in f["rows"]]
    assert ticket.key not in ids and wait.key in ids
    row = next(r for r in f["rows"] if r["id"] == wait.key)
    assert row["blocks"]["id"] == ticket.key and row["blocks"]["title"] == ticket.title
    assert blockers(f) == before + 1


def test_ticket_with_a_gate_keeps_its_row_and_names_the_question(client, auth, db):
    ticket, wait = _ticket_and_wait(db, extra_gate="wait:merge")
    rows = {r["id"]: r for r in _feed(client, auth)["rows"]}
    assert wait.key in rows and ticket.key in rows
    assert rows[ticket.key]["also_questions"] == [{"id": wait.key, "question": "Which store?"}]
    assert rows[wait.key]["blocks"]["id"] == ticket.key


def test_answered_row_carries_the_ticket_it_unblocks(client, auth, db):
    from app.services import waits as waits_svc

    ticket, wait = _ticket_and_wait(db)
    waits_svc.answer_wait(db, wait.id, choice="a")
    row = next(r for r in _feed(client, auth)["rows"] if r["id"] == wait.key)
    assert row["kind"] == "answered"
    assert row["blocks"] == {"id": ticket.key, "title": ticket.title}


# --- GRPH-1606: an open question on an unblocked item is in the feed --------------------------

def test_open_question_on_unblocked_item_is_in_feed(client, auth, db):
    from app.services import items as items_svc

    it = items_svc.create_item(db, project_id="core", title="backlog q", status="backlog",
                               tags=["wait:decision"], question="Which store?", options=["a", "b"])
    it.decision = {**it.decision, "needs_person_at": "2026-11-11T10:00:00+00:00"}
    db.commit()
    rows = {r["id"]: r for r in _feed(client, auth)["rows"]}
    assert rows[it.key]["decision"]["question"] == "Which store?"
    assert rows[it.key]["question_state"] == "response_needed"


def test_blocked_open_decision_appears_once(client, auth, db):
    from app.services import items as items_svc

    it = items_svc.create_item(db, project_id="core", title="blocked q", status="blocked",
                               question="Which store?", options=["a", "b"])
    ids = [r["id"] for r in _feed(client, auth)["rows"]]
    assert ids.count(it.key) == 1


# --- GRPH-1649: a recorded service drain between cycles is scheduled, not absent -------------


def _supervisor(db, num, last_seen, *, every=None, prd=None, service="P75W-P1",
                stopped=False, state="idle", project="core"):
    """A `gbfleet until` planner registration: no seat, and — when it runs as a service — the
    `capabilities.drain` record the supervisor declares (service name, interval, PRD)."""
    from app.models import Agent

    caps = {}
    if every is not None:
        caps["drain"] = {"service": service, "every": every, "prd": prd,
                         **({"stopped": True} if stopped else {})}
    db.add(Agent(id=f"{project}-A{num}", project_id=project, number=num, label="gbfleet until",
                 active_role="planner", capabilities=caps, state=state,
                 last_seen_at=last_seen, registered_at=last_seen))
    db.commit()


def _seat_agent(db, prd, last_seen, num):
    from app.models import Agent, Enrolment, utcnow

    db.add(Enrolment(id=f"enr-sch-{num}", project_id="core", code_hash="x", role="worker",
                     prd_id=prd.id, expires_at=utcnow() + timedelta(hours=1)))
    db.flush()
    db.add(Agent(id=f"core-A{num}", project_id="core", number=num, enrolment_id=f"enr-sch-{num}",
                 state="idle", last_seen_at=last_seen))
    db.commit()


def test_recorded_service_drain_between_cycles_reads_scheduled_with_no_command(db):
    from app.models import utcnow
    from app.services import fleet as fleet_svc
    from app.services import waits as waits_svc

    prd, _, wait = _answered_pair(db)
    # Exited idle-with-waits 200s ago; installed with --every 300, scoped to this PRD by key.
    _supervisor(db, 91, utcnow() - timedelta(seconds=200), every=300, prd=prd.key)
    assert fleet_svc.drain_status(db, "core", prd.id) == "scheduled"
    note = waits_svc.drain_note(db, wait)
    assert note["status"] == "scheduled"
    assert "No drain is running" not in note["message"] and "next cycle" in note["message"]
    assert "command" not in note


def test_the_window_is_the_recorded_interval_not_a_constant(db):
    from app.models import utcnow
    from app.services import fleet as fleet_svc

    prd, _, _ = _answered_pair(db)
    # --every 900: 600s after its last cycle it is still scheduled.
    _supervisor(db, 92, utcnow() - timedelta(seconds=600), every=900, service="slow")
    assert fleet_svc.drain_status(db, "core", prd.id) == "scheduled"
    # --every 60: 600s of silence is far past 60 + margin — that service is gone.
    from app.models import Agent
    db.delete(db.get(Agent, "core-A92"))
    db.commit()
    _supervisor(db, 93, utcnow() - timedelta(seconds=600), every=60, service="fast")
    assert fleet_svc.drain_status(db, "core", prd.id) == "not_live"


def test_unrecorded_or_stopped_drains_are_not_live_with_the_command(db):
    from app.models import Agent, utcnow
    from app.services import fleet as fleet_svc
    from app.services import waits as waits_svc

    prd, _, wait = _answered_pair(db)
    recent = utcnow() - timedelta(seconds=200)
    # A one-off `until` that exited (no service record) and a finished child on a seat for
    # this PRD, both seen recently: nothing will restart either of them.
    _supervisor(db, 94, recent)
    _seat_agent(db, prd, recent, 95)
    assert fleet_svc.drain_status(db, "core", prd.id) == "not_live"
    note = waits_svc.drain_note(db, wait)
    assert note["message"].startswith("No drain is running")
    assert note["command"] == f"gban fleet until --project core --prd {prd.key}"

    # A service whose newest record says stopped is stopped, though an older cycle is recent.
    _supervisor(db, 96, recent - timedelta(seconds=30), every=300)
    assert fleet_svc.drain_status(db, "core", prd.id) == "scheduled"
    _supervisor(db, 97, recent, every=300, stopped=True)
    assert fleet_svc.drain_status(db, "core", prd.id) == "not_live"
    db.delete(db.get(Agent, "core-A97"))
    db.commit()

    # Past its interval plus margin (booted out by hand: no record since) -> not_live.
    db.get(Agent, "core-A96").last_seen_at = utcnow() - timedelta(
        seconds=300 + fleet_svc.DRAIN_RESTART_MARGIN_SECONDS + 5)
    db.commit()
    assert fleet_svc.drain_status(db, "core", prd.id) == "not_live"


def test_a_service_drain_for_another_prd_does_not_count_an_unscoped_one_does(db):
    from app.models import Agent, utcnow
    from app.services import fleet as fleet_svc
    from app.services import prds as prds_svc

    prd, _, _ = _answered_pair(db)
    other = prds_svc.create_prd(db, project_id="core", title="Other", body="## A\n\nx\n")
    recent = utcnow() - timedelta(seconds=100)
    _supervisor(db, 98, recent, every=300, prd=other.key, service="other")
    assert fleet_svc.drain_status(db, "core", prd.id) == "not_live"
    assert fleet_svc.drain_status(db, "core", other.id) == "scheduled"
    _supervisor(db, 99, recent, every=300, prd=None, service="whole-project")
    assert fleet_svc.drain_status(db, "core", prd.id) == "scheduled"
    # A quarantined supervisor's record does not count.
    db.get(Agent, "core-A99").state = "quarantined"
    db.commit()
    assert fleet_svc.drain_status(db, "core", prd.id) == "not_live"


def test_a_live_seat_still_wins_and_a_failed_read_is_unknown(db):
    from app.models import utcnow
    from app.services import fleet as fleet_svc
    from app.services import waits as waits_svc

    prd, _, wait = _answered_pair(db)
    _supervisor(db, 100, utcnow() - timedelta(seconds=100), every=300)
    _seat_agent(db, prd, utcnow(), 101)
    assert fleet_svc.drain_status(db, "core", prd.id) == "live"

    assert waits_svc.drain_note(db, wait, status="unknown")["status"] == "unknown"

    class Boom:
        def execute(self, *a, **k):
            raise RuntimeError("db down")
    assert fleet_svc.drain_status(Boom(), "core", prd.id) == "unknown"


def test_drain_status_many_matches_one_prd_at_a_time(db):
    """Batching the drain read changes what it costs, not what it says (GRPH-3344)."""
    from app.models import utcnow
    from app.services import fleet as fleet_svc
    from app.services import prds as prds_svc

    prd, _, _ = _answered_pair(db)
    other = prds_svc.create_prd(db, project_id="core", title="Other", body="## A\n\nx\n")
    _supervisor(db, 91, utcnow() - timedelta(seconds=200), every=300, prd=prd.key)
    named = [prd.id, other.id, None]
    many = fleet_svc.drain_status_many(db, "core", named)
    assert many == {p: fleet_svc.drain_status(db, "core", p) for p in named}
    assert many[prd.id] == "scheduled" and many[other.id] == "not_live"


def test_register_agent_keeps_the_drain_record(client, auth, db):
    """The record arrives on the supervisor's own `register_agent` and is stored as sent."""
    from app.models import Agent
    from app.services import fleet as fleet_svc

    key = client.post("/api/api-keys", json={"name": "drain-sup", "project_id": "core"},
                      headers=auth).json()["plaintext"]
    r = client.post("/api/mcp", headers={"X-API-Key": key}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "register_agent", "arguments": {
            "label": "gbfleet until", "role_hint": "planner", "project_id": "core",
            "capabilities": {"drain": {"service": "P75W-P1", "every": 900, "prd": "CORE-P1"}}}}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert not res.get("isError"), res
    agent = db.get(Agent, res["structuredContent"]["agent_id"])
    assert fleet_svc.drain_record(agent) == {
        "service": "P75W-P1", "every": 900, "prd": "CORE-P1", "stopped": False}


# --- GRPH-1901: the blocker feed must not cost a statement per blocked row --------------------
#
# Counts are asserted as "does not grow", never as a magic number — the absolute figure differs
# by engine. The shape is the one `tests/test_items_list_perf.py` and `tests/test_query_counts.py`
# use.

SMALL_UNITS = 10
BIG_UNITS = 100


class _Count:
    """Statements the engine runs, in order."""

    def __init__(self, db):
        self.engine, self.n, self.sql = db.get_bind(), 0, []

    def _hit(self, conn, cursor, statement, *a, **k):
        self.n += 1
        self.sql.append(" ".join(statement.split())[:110])

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._hit)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._hit)


@pytest.fixture()
def perf_project(client, auth):
    """A project of its own: the seeded `core` one carries rows this test does not count."""
    return client.post("/api/projects", json={"name": "Triage Perf"}, headers=auth).json()["id"]


@pytest.fixture()
def frozen_feed_clock(monkeypatch):
    """One `now` for every render a test compares against another.

    `feed()` stamps its own `now` per request and `age_seconds`/`blocked_seconds` are whole
    seconds off it, so two renders taken either side of a second boundary differ on EVERY row
    with nothing about the feed having changed. That is what made the row-by-row comparison
    below flake in CI on a branch that touched no triage code (GRPH-1923): a wall-clock race,
    not a query one.

    A fixed 90s ahead of the seed, not at it: `_age` floors at 0, so a `now` earlier than the
    rows' `created_at` would freeze every age at 0 and the two renders would agree on those
    fields whatever the clock did. Non-zero ages keep them part of the comparison.
    """
    from app.services import triage as triage_svc

    now = triage_svc.utcnow() + timedelta(seconds=90)
    monkeypatch.setattr(triage_svc, "utcnow", lambda: now)
    return now


def _seed_blockers(db, project, units, start=0, *, with_prds=False):
    """`units` more blocker triples, in every shape whose rendering used to cost statements.

    Each unit is a decision wait, a ticket blocked behind it AND behind a gate wait (so the
    ticket keeps its own row instead of being folded into the wait's), and the gate. Every
    third wait needs a person, every fifth was handed off with no one to alert, and every
    seventh has a second ticket depending on it — the shapes `question_state`,
    `_nobody_alerted` and `_blocks` each read out of the database.

    Every item declares a touchpoint of its own, which is what an item nobody has touched yet
    does not do. It matters here: the feed's collision source PREDICTS the areas of an item
    that declares none — one embedding and one code-node search each — so a touchpoint-less
    fixture would drown the blocker count this test is about in statements from a different
    source. Unique paths also keep the triples out of each other's clusters.

    `with_prds` puts each unit on a PRD of its own. The drain lookup is per (project, PRD),
    and a fixture with no PRDs never asks it more than once (GRPH-3344).
    """
    from app.services import items as items_svc
    from app.services import links as links_svc
    from app.services import prds as prds_svc

    made = []
    for i in range(start, start + units):
        question = f"q{i}?"
        prd_id = None
        if with_prds:
            prd_id = prds_svc.create_prd(
                db, project_id=project, title=f"prd {i}", body="## A\n\nx\n").id
        wait = items_svc.create_item(db, project_id=project, title=question, status="blocked",
                                     question=question, options=["a", "b"],
                                     touchpoints=[f"app/u{i}/wait.py"], prd_id=prd_id)
        if i % 3 == 0:
            wait.decision = {**wait.decision, "needs_person_at": "2026-11-24T00:00:00+00:00"}
        alerted = i % 5 == 0
        if alerted:
            wait.decision = {**wait.decision, "nobody_alerted": True}
        gate = items_svc.create_item(db, project_id=project, title=f"gate {i}",
                                     status="blocked", tags=["wait:merge"],
                                     touchpoints=[f"app/u{i}/gate.py"], prd_id=prd_id)
        ticket = items_svc.create_item(db, project_id=project, title=f"ticket {i}",
                                       status="in_progress", touchpoints=[f"app/u{i}/work.py"],
                                       prd_id=prd_id)
        links_svc.create_link(db, a=ticket.id, b=wait.id, type_="dependency", project_id=project)
        links_svc.create_link(db, a=ticket.id, b=gate.id, type_="dependency", project_id=project)
        items_svc.update_item(db, ticket.id, status="blocked")
        extra = None
        if i % 7 == 0:
            extra = items_svc.create_item(db, project_id=project, title=f"extra {i}",
                                          status="in_progress",
                                          touchpoints=[f"app/u{i}/extra.py"], prd_id=prd_id)
            links_svc.create_link(db, a=extra.id, b=wait.id, type_="dependency",
                                  project_id=project)
            items_svc.update_item(db, extra.id, status="blocked")
        made.append({
            "i": i, "question": question, "wait": wait.key, "ticket": ticket.key,
            "gate": gate.key, "extra": extra.key if extra else None, "alerted": alerted,
            "state": "response_needed" if i % 3 == 0 else "checking",
        })
    db.commit()
    return made


def _blockers(client, auth, project):
    return {r["id"]: r for r in _feed(client, auth, project)["rows"] if r["kind"] == "blocker"}


def _deps_order(db, project):
    """The dependency ids each item is read as waiting on, in the order the scan gave them."""
    from app.services import prioritization as prio

    deps = {k: list(v) for k, v in prio.context(db, project).deps.items()}
    db.expire_all()
    return deps


def _reverse_dependency_rows(db):
    """Re-store every dependency edge backwards, leaving the graph itself identical.

    `links.id` is an autoincrement key and none of the reads that build a blocker row sorts, so
    the order the scan returns rows in is the order they are picked from. Re-storing them in the
    opposite order is what another query plan, another server or a restored dump does to it.
    """
    from sqlalchemy import select

    from app.models import Link

    kept = ("project_id", "a", "b", "type", "confidence", "reason", "created_at")
    rows = list(db.scalars(select(Link).where(Link.type == "dependency")))
    snaps = [{c: getattr(r, c) for c in kept} for r in rows]
    for r in rows:
        db.delete(r)
    db.flush()
    for snap in reversed(snaps):
        db.add(Link(**snap))
    db.commit()
    db.expire_all()
    return len(snaps)


def test_the_blocker_feed_statement_count_does_not_grow_with_the_row_count(
        client, auth, db, perf_project):
    _seed_blockers(db, perf_project, SMALL_UNITS, with_prds=True)
    db.expire_all()
    with _Count(db) as small:
        little = _blockers(client, auth, perf_project)

    _seed_blockers(db, perf_project, BIG_UNITS - SMALL_UNITS, start=SMALL_UNITS, with_prds=True)
    db.expire_all()
    with _Count(db) as big:
        rows = _blockers(client, auth, perf_project)

    assert len(little) == SMALL_UNITS * 3 and len(rows) == BIG_UNITS * 3
    # Equality, not a ceiling: a per-row lookup puts the big count an order of magnitude above
    # the small one, and any bound loose enough to accept that accepts the defect.
    assert small.n == big.n, (small.n, big.n, Counter(big.sql) - Counter(small.sql))
    # Flat because the lookups are batched, not because the rows that need them are absent:
    # a flat count over a feed with no waiting row, no dependant and no unalerted handoff
    # would prove nothing. One floor per lookup the batching serves.
    assert sum(1 for r in rows.values() if r.get("question_state")) >= BIG_UNITS * 2
    assert sum(1 for r in rows.values() if r.get("blocks")) >= BIG_UNITS
    assert sum(1 for r in rows.values() if r.get("blocks_more")) >= BIG_UNITS // 7
    assert sum(1 for r in rows.values() if r.get("nobody_alerted")) >= BIG_UNITS // 5 * 2
    assert sum(1 for r in rows.values() if r.get("also_questions")) >= BIG_UNITS
    assert sum(1 for r in rows.values() if r.get("waiting_on")) >= BIG_UNITS
    # Distinct PRDs: a cache keyed by PRD still grew two statements per PRD when
    # `drain_status` re-read the project's agents and scheduled services each time.
    assert len({r["prd"]["id"] for r in rows.values() if r.get("prd")}) >= BIG_UNITS


def test_the_blocker_rows_are_the_ones_a_row_at_a_time_render_builds(
        client, auth, db, perf_project, monkeypatch, frozen_feed_clock):
    """Batching changes what the feed COSTS, not what it says.

    Compared against the same render with nothing warmed: `question_states` returning an empty
    map sends every row back to `question_state`'s own link query, which is the per-row read
    this replaced. The two `*_many` helpers have no second implementation to differ from, so
    their values are asserted against what the seed MEANS — a batch wrong in the same way twice
    would otherwise agree with itself.

    Both renders read one frozen `now`: they are two requests, and without it a second boundary
    between them moves every row's ages and the comparison says nothing about batching.
    """
    from app.services import triage as triage_svc
    from app.services import waits as waits_svc

    units = _seed_blockers(db, perf_project, SMALL_UNITS)
    # Both renders read ONE clock. `triage.feed()` stamps `now = utcnow()` per call and
    # `age_seconds`/`blocked_seconds` are integer seconds off it, so a host slow enough to cross
    # a second boundary between the two renders differs on EVERY row for a reason that is not
    # batching. That is a wall-clock budget this test never meant to set: it red on a loaded
    # runner and green alone, with the two ages off by one and nothing else between them.
    frozen = triage_svc.utcnow()
    monkeypatch.setattr(triage_svc, "utcnow", lambda: frozen)
    batched = _blockers(client, auth, perf_project)

    monkeypatch.setattr(waits_svc, "question_states", lambda db, items: {})
    one_at_a_time = _blockers(client, auth, perf_project)

    assert batched == one_at_a_time
    assert len(batched) == SMALL_UNITS * 3
    # The seed really does contain every shape asserted below, so none of them is vacuous.
    assert sum(1 for u in units if u["state"] == "response_needed") >= 1
    assert sum(1 for u in units if u["alerted"]) >= 1
    assert sum(1 for u in units if u["extra"]) >= 1

    for u in units:
        wait, ticket, gate = batched[u["wait"]], batched[u["ticket"]], batched[u["gate"]]
        assert wait["question_state"] == u["state"]
        assert ticket["question_state"] == u["state"]
        # GRPH-3111: a decision row also carries the current version's recommendations and tries.
        assert {k: wait["decision"][k] for k in ("question", "options")} == {
            "question": u["question"], "options": ["a", "b"]}
        assert wait["decision"]["rulings"] == [] and wait["decision"]["arbiter_tries"] == []
        # The wait names the ticket that depends on it, the lower-numbered one first, and how
        # many more there are.
        assert wait["blocks"] == {"id": u["ticket"], "title": f"ticket {u['i']}"}
        assert wait.get("blocks_more") == (1 if u["extra"] else None)
        assert wait.get("nobody_alerted", False) is u["alerted"]
        assert ticket.get("nobody_alerted", False) is u["alerted"]
        assert ticket["also_questions"] == [{"id": u["wait"], "question": u["question"]}]
        # The wait, not the gate: of the two dependencies the ticket names the lower-numbered
        # one, by the same sort `blocks` uses. Which of the two that was used to depend on the
        # order an unsorted scan returned, so it is pinned now, not merely a member of the two.
        assert ticket["waiting_on"] == {"id": u["wait"], "title": u["question"],
                                        "status": "blocked"}
        # A gate wait is plain blocked: no state, nothing depending on it, nothing it waits on.
        assert "question_state" not in gate and "blocks" not in gate
        assert "waiting_on" not in gate and "nobody_alerted" not in gate


def test_the_blocker_rows_say_the_same_thing_whatever_order_the_scan_returns_rows(
        client, auth, db, perf_project, frozen_feed_clock):
    """An order no query sorts by is not part of what the feed says.

    Every dependency edge is re-stored backwards between the two renders: same graph, same
    items, opposite scan order. The rows must come out identical, because a person reading the
    feed on one server and one reading it on another, or after a restore, must be told the same
    thing is holding their ticket (GRPH-1923).
    """
    _seed_blockers(db, perf_project, SMALL_UNITS)
    db.expire_all()
    before_order = _deps_order(db, perf_project)
    before = _blockers(client, auth, perf_project)

    stored = _reverse_dependency_rows(db)
    after_order = _deps_order(db, perf_project)

    # The reversal reached the order the render picks from, so the equality below is not two
    # reads of one untouched table agreeing with themselves.
    assert stored >= SMALL_UNITS * 2
    assert after_order == {k: list(reversed(v)) for k, v in before_order.items()}
    assert before == _blockers(client, auth, perf_project)
    # And there really are rows whose named dependency the reversal could have changed.
    assert sum(1 for r in before.values() if r.get("waiting_on")) >= SMALL_UNITS


# --- GRPH-3344: the approved Triage design (DOC-358ca66147) ------------------------------------


@pytest.fixture()
def triage_project(client, auth):
    """A project of its own: the seeded `core` one carries requests these counts do not name."""
    return client.post("/api/projects", json={"name": "Triage Design"}, headers=auth).json()["id"]


def _handed_question(db, project="core", title="which store?", needs_person=True, prd_id=None):
    from app.services import items as items_svc

    it = items_svc.create_item(db, project_id=project, title=title, status="blocked",
                               question=title, options=["a", "b"], prd_id=prd_id)
    if needs_person:
        it.decision = {**it.decision, "needs_person_at": "2026-12-29T10:00:00+00:00"}
        db.commit()
    return it


def _blocked_bare(db, title, project="core", **kw):
    """A blocked item written straight to the model: no blocker, no tag, no dependency —
    the shape the No-reason-recorded view exists for."""
    from app.services import items as items_svc

    it = items_svc.create_item(db, project_id=project, title=title, **kw)
    it.status = "blocked"
    db.commit()
    return it


def _blocked(db, title, reason="x", project="core", **kw):
    from app.services import items as items_svc

    it = items_svc.create_item(db, project_id=project, title=title, status="blocked", **kw)
    if reason:
        it.blocker = reason
        db.commit()
    return it


def test_needs_you_is_only_what_a_person_can_act_on_now(client, auth, db, triage_project):
    from app.services import items as items_svc
    from app.services import links as links_svc
    from app.services import requests as req_svc

    pid = triage_project
    q = _handed_question(db, project=pid)
    gate = items_svc.create_item(db, project_id=pid, title="merge it", status="blocked",
                                 tags=["wait:merge"])
    ticket = items_svc.create_item(db, project_id=pid, title="behind the gate",
                                   status="in_progress")
    links_svc.create_link(db, a=ticket.id, b=gate.id, type_="dependency", project_id=pid)
    items_svc.update_item(db, ticket.id, status="blocked")
    reason_only = _blocked(db, "written reason", reason="someone should look", project=pid)
    checking = _handed_question(db, project=pid, title="still checking?", needs_person=False)
    req_svc.create_request(db, type_="bug", title="Crash", project_id=pid)
    f = _feed(client, auth, pid)
    rows = {r["id"]: r for r in f["rows"]}
    assert rows[q.key]["view"] == "needs_you"
    assert rows[q.key]["next_step"] == "You choose an answer"
    assert rows[gate.key]["view"] == "needs_you"
    assert rows[gate.key]["next_step"] == "You do the merge"
    assert rows[ticket.key]["view"] == "waiting"       # blocked on other work
    assert rows[reason_only.key]["view"] == "waiting"  # only a written reason
    assert rows[checking.key]["view"] == "waiting"     # an agent is still looking
    bug = next(r for r in f["rows"] if r["kind"] == "bug")
    assert bug["view"] == "needs_you" and bug["group"] == "other"
    assert bug["next_step"] == "You accept or decline this request"
    assert f["counts"]["needs_you"] == sum(r["view"] == "needs_you" for r in f["rows"]) == 3


def test_a_blocked_ticket_with_no_recorded_reason_is_no_reason_recorded(client, auth, db, triage_project):
    from app.services import items as items_svc

    pid = triage_project
    it = _blocked_bare(db, "stuck, nobody said why", project=pid)
    f = _feed(client, auth, pid)
    row = next(r for r in f["rows"] if r["id"] == it.key)
    assert row["view"] == "no_reason"
    assert row["rank_reason"] == "no reason recorded"
    assert row["next_step"] == "Not recorded"
    assert f["counts"]["no_reason"] == 1
    items_svc.update_item(db, it.id, blocker="now there is a reason")
    row = next(r for r in _feed(client, auth, pid)["rows"] if r["id"] == it.key)
    assert row["view"] == "waiting"


def test_needs_you_groups_order_and_rank_words(client, auth, db, triage_project):
    from app.models import utcnow
    from app.services import items as items_svc
    from app.services import links as links_svc
    from app.services import prds as prds_svc
    from app.services import requests as req_svc

    pid = triage_project
    drained = prds_svc.create_prd(db, project_id=pid, title="Drained", body="## A\n\nx\n")
    other = prds_svc.create_prd(db, project_id=pid, title="Other", body="## A\n\nx\n")
    _supervisor(db, 200, utcnow() - timedelta(seconds=100), every=300, prd=drained.key,
                project=pid)

    def asker_on(prd, title):
        return items_svc.create_item(db, project_id=pid, title=title, status="in_progress",
                                     prd_id=prd.id)

    def question_blocking(asker, title):
        q = _handed_question(db, project=pid, title=title)
        links_svc.create_link(db, a=asker.id, b=q.id, type_="dependency", project_id=pid)
        items_svc.update_item(db, asker.id, status="blocked")
        return q

    q_drain = question_blocking(asker_on(drained, "drained work"), "drain question?")
    q_two = _handed_question(db, project=pid, title="two tickets?")
    q_one = _handed_question(db, project=pid, title="one ticket?")
    gate = _blocked_bare(db, "merge the PR", project=pid, tags=["wait:merge"])
    merge_waiter = asker_on(drained, "work waiting for the merge")
    links_svc.create_link(db, a=merge_waiter.id, b=gate.id, type_="dependency", project_id=pid)
    items_svc.update_item(db, merge_waiter.id, status="blocked")
    for q, n in ((q_two, 2), (q_one, 1)):
        for i in range(n):
            t = asker_on(other, f"t {q.title} {i}")
            links_svc.create_link(db, a=t.id, b=q.id, type_="dependency", project_id=pid)
            items_svc.update_item(db, t.id, status="blocked")
    # Three links on q_one, but only one unfinished ticket. It still ranks below q_two.
    for i in range(2):
        finished = asker_on(other, f"finished {i}")
        links_svc.create_link(db, a=finished.id, b=q_one.id, type_="dependency", project_id=pid)
        finished.status = "done"
    db.commit()
    # Other questions: handed, holding nothing up, on a PRD no drain is running for.
    q_old = _handed_question(db, project=pid, title="old question?", prd_id=other.id)
    q_new = _handed_question(db, project=pid, title="new question?", prd_id=other.id)
    req_svc.create_request(db, type_="bug", title="Crash", project_id=pid)  # everything else

    ny = [r for r in _feed(client, auth, pid)["rows"] if r["view"] == "needs_you"]
    order = ["drain", "blocks", "questions", "other"]
    groups = [r.get("group") for r in ny]
    assert groups == sorted(groups, key=order.index)
    assert ny[0]["id"] == q_drain.key and ny[0]["group"] == "drain"
    assert ny[0]["rank_reason"] == "holds up a drain"
    blocks = [r for r in ny if r.get("group") == "blocks"]
    assert [r["id"] for r in blocks] == [q_two.key, q_one.key, gate.key]  # most tickets first
    assert blocks[0]["rank_reason"] == "blocks 2 tickets"
    assert blocks[1]["rank_reason"] == "blocks 1 ticket"
    assert blocks[2]["rank_reason"] == "blocks 1 ticket"
    assert blocks[2]["next_step"] == "You do the merge"
    qs = [r for r in ny if r.get("group") == "questions"]
    assert [r["id"] for r in qs] == [q_old.key, q_new.key]  # oldest first
    assert qs[0]["rank_reason"] == "a question for you"
    assert ny[-1]["kind"] == "bug" and ny[-1]["group"] == "other"


def test_only_unfinished_dependants_count_in_triage_and_alerts(client, auth, db):
    from app.services import alerts as alerts_svc
    from app.services import links as links_svc

    question = _handed_question(db)
    finished = _blocked(db, "finished")
    links_svc.create_link(db, a=finished.id, b=question.id, type_="dependency", project_id="core")
    finished.status = "done"
    alert, = alerts_svc.write_for_wait(db, question, ["u1"])
    db.commit()

    row = _blockers(client, auth, "core")[question.key]
    assert row["group"] == "questions"
    assert row["rank_reason"] == "a question for you"
    assert row["holds_up"] == [] and "blocks" not in row
    bell = alerts_svc.alert_dict(db, alert)
    assert bell["impact"] == "question" and bell["ticket"] is None

    active = _blocked(db, "still waiting")
    links_svc.create_link(db, a=active.id, b=question.id, type_="dependency", project_id="core")
    row = _blockers(client, auth, "core")[question.key]
    assert row["group"] == "blocks"
    assert row["rank_reason"] == "blocks 1 ticket"
    assert row["holds_up"] == [{"id": active.key, "title": active.title, "status": "blocked"}]
    assert row["blocks"] == {"id": active.key, "title": active.title}
    assert "blocks_more" not in row
    bell = alerts_svc.alert_dict(db, alert)
    assert bell["impact"] == "blocks" and bell["ticket"] == active.key


def test_row_facts_work_prd_issue_and_holds_up(client, auth, db):
    from app.services import items as items_svc
    from app.services import lines as lines_svc
    from app.services import links as links_svc
    from app.services import prds as prds_svc

    prd = prds_svc.create_prd(db, project_id="core", title="Store", body="## A\n\nx\n")
    ticket = items_svc.create_item(db, project_id="core", title="the work", status="in_progress",
                                   prd_id=prd.id, description="The first paragraph.\n\nThe second.")
    q = _handed_question(db, title="with issue?")
    q.decision = {**q.decision, "issue": "The cache is stale."}
    q2 = _handed_question(db, title="no issue?")
    gate = items_svc.create_item(db, project_id="core", title="merge", status="blocked",
                                 tags=["wait:merge"])
    for w in (q, q2, gate):
        links_svc.create_link(db, a=ticket.id, b=w.id, type_="dependency", project_id="core")
    items_svc.update_item(db, ticket.id, status="blocked")
    line = lines_svc.create_line(db, project_id="core")
    fix = _blocked(db, "a fix", kind="fix", line_id=line.id)
    bare = _blocked(db, "bare")
    db.refresh(ticket)
    rows = {r["id"]: r for r in _feed(client, auth)["rows"]}
    assert rows[q.key]["issue"] == "The cache is stale."
    assert rows[q2.key]["issue"] == "The first paragraph."  # the asking ticket's description
    assert rows[ticket.key]["issue"] == "The first paragraph."
    assert rows[ticket.key]["work"] == "feature"
    assert rows[ticket.key]["prd"] == {"id": prd.key, "title": "Store"}
    assert rows[q.key]["work"] == "feature"  # a wait with no PRD is about the asker's
    assert rows[q.key]["prd"] == {"id": prd.key, "title": "Store"}
    assert rows[gate.key]["work"] == "feature"
    assert rows[fix.key]["work"] == "maintenance"
    assert rows[bare.key]["work"] == "not_filed"
    assert rows[q.key]["holds_up"] == [{"id": ticket.key, "title": "the work", "status": "blocked"}]
    assert rows[bare.key]["holds_up"] == []


def test_affects_comes_only_from_links_to_another_prds_tickets(client, auth, db):
    from app.services import links as links_svc
    from app.services import prds as prds_svc

    p1 = prds_svc.create_prd(db, project_id="core", title="One", body="## A\n\nx\n")
    p2 = prds_svc.create_prd(db, project_id="core", title="Two", body="## A\n\nx\n")
    a = _blocked(db, "a", prd_id=p1.id)
    b = _blocked(db, "b", prd_id=p2.id)
    c = _blocked(db, "c", prd_id=p1.id)
    links_svc.create_link(db, a=a.id, b=b.id, type_="dependency", project_id="core")
    links_svc.create_link(db, a=a.id, b=c.id, type_="semantic", project_id="core")
    rows = {r["id"]: r for r in _feed(client, auth)["rows"]}
    assert rows[a.key]["affects"] == [{"id": b.key, "title": "b", "prd": p2.key}]
    assert rows[b.key]["affects"] == [{"id": a.key, "title": "a", "prd": p1.key}]
    assert "affects" not in rows[c.key]  # a same-PRD link is not an affect
    assert rows[a.key]["next_step"] == f"Waiting on {b.key}, which is also blocked"


def test_next_step_names_the_last_unfinished_ticket_and_survives_a_loop(client, auth, db):
    from app.models import Link
    from app.services import links as links_svc

    t1 = _blocked(db, "t1")
    t2 = _blocked(db, "t2")
    t3 = _blocked(db, "t3")
    links_svc.create_link(db, a=t1.id, b=t2.id, type_="dependency", project_id="core")
    links_svc.create_link(db, a=t2.id, b=t3.id, type_="dependency", project_id="core")
    rows = {r["id"]: r for r in _feed(client, auth)["rows"]}
    assert rows[t1.key]["next_step"] == f"Waiting on {t3.key}, which is also blocked"
    assert rows[t2.key]["next_step"] == f"Waiting on {t3.key}, which is also blocked"
    assert rows[t3.key]["next_step"] == "x"  # the blocker text, not "Not recorded"
    # A loop, written straight to the model: the page still answers, naming one of the two.
    l1 = _blocked(db, "l1")
    l2 = _blocked(db, "l2")
    db.add(Link(project_id="core", a=l1.id, b=l2.id, type="dependency"))
    db.add(Link(project_id="core", a=l2.id, b=l1.id, type="dependency"))
    db.commit()
    rows = {r["id"]: r for r in _feed(client, auth)["rows"]}
    assert rows[l1.key]["next_step"] == f"Waiting on {l2.key}, which is also blocked"
    assert rows[l2.key]["next_step"] == f"Waiting on {l1.key}, which is also blocked"


def test_outpost_from_the_asker_or_the_last_builder(client, auth, db):
    from app.models import Agent, utcnow
    from app.services import items as items_svc
    from app.services import links as links_svc

    for aid, num, label, caps in (
            ("core-A300", 300, "opus @ mac-1:wt",
             {"vendor": "anthropic", "model": "opus", "host": "mac-1"}),
            ("core-A301", 301, "worker @ box2:wt", {"vendor": "alibaba", "model": "qwen"}),
            ("core-A302", 302, "no host here", {})):
        db.add(Agent(id=aid, project_id="core", number=num, label=label, capabilities=caps,
                     state="idle", last_seen_at=utcnow()))
    db.commit()
    asker = items_svc.create_item(db, project_id="core", title="asker", status="in_progress")
    q = _handed_question(db)
    links_svc.create_link(db, a=asker.id, b=q.id, type_="dependency", project_id="core")
    items_svc.update_item(db, asker.id, status="blocked")
    asker.claimed_by = "core-A300"
    built = _blocked(db, "built")
    built.built_by = "core-A301"
    nohost = _blocked(db, "nohost")
    nohost.claimed_by = "core-A302"
    nobody = _blocked(db, "nobody")
    db.commit()
    rows = {r["id"]: r for r in _feed(client, auth)["rows"]}
    assert rows[q.key]["outpost"] == "mac-1"
    assert rows[q.key]["agent"] == {"id": "core-A300", "vendor": "anthropic", "model": "opus"}
    assert rows[built.key]["outpost"] == "box2"  # the label's host, the Outposts page's rule
    assert rows[nohost.key]["outpost"] == "Host not recorded"
    assert rows[nobody.key]["outpost"] == "No agent has worked on this"
    assert rows[nobody.key]["agent"] is None


def test_the_priority_rule_is_one_function_alerts_and_triage_both_call(client, auth, db, monkeypatch):
    from app.services import alerts as alerts_svc
    from app.services import items as items_svc
    from app.services import links as links_svc

    q = _handed_question(db)
    t = items_svc.create_item(db, project_id="core", title="t", status="in_progress")
    links_svc.create_link(db, a=t.id, b=q.id, type_="dependency", project_id="core")
    items_svc.update_item(db, t.id, status="blocked")
    row = next(r for r in _feed(client, auth)["rows"] if r["id"] == q.key)
    assert row["group"] == "blocks"  # impact_of(not_live, True)
    # Triage reads the bell's function: change it there and the group moves here. A second
    # rule in triage would leave this green.
    monkeypatch.setattr(alerts_svc, "impact_of", lambda drain, blocks: "drain_waiting")
    row = next(r for r in _feed(client, auth)["rows"] if r["id"] == q.key)
    assert row["group"] == "drain"


def test_the_waiting_number_agrees_across_page_home_and_badge(client, auth, db, triage_project):
    from app.services import items as items_svc
    from app.services import projects as proj_svc
    from app.services import requests as req_svc
    from app.services import triage as triage_svc

    pid = triage_project
    _handed_question(db, project=pid)
    items_svc.create_item(db, project_id=pid, title="gate", status="blocked", tags=["wait:merge"])
    _blocked(db, "reason only", project=pid)
    _blocked_bare(db, "no reason", project=pid)
    req_svc.create_request(db, type_="bug", title="Crash", project_id=pid)
    triage_svc.forget_held_waiting(pid)
    f = _feed(client, auth, pid)
    n = f["counts"]["needs_you"]
    assert n == 3  # the question, the gate and the request — not the two plain blocked tickets
    assert triage_svc.waiting_count(db, pid) == n
    assert triage_svc.held_waiting_count(db, pid) == n
    assert proj_svc.shell_counts(db, pid, include={"triage_waiting"})["triage_waiting"] == n


def test_missing_facts_read_as_not_recorded(client, auth, db):
    it = _blocked(db, "bare")
    row = next(r for r in _feed(client, auth)["rows"] if r["id"] == it.key)
    assert row["issue"] == "Not recorded"
    assert row["prd"] is None
    assert row["work"] == "not_filed"
    assert row["outpost"] == "No agent has worked on this"
    assert row["holds_up"] == []
    assert "affects" not in row


def test_an_answered_decision_is_a_receipt_in_no_view(client, auth, db):
    from app.services import waits as waits_svc

    _, _, wait = _answered_pair(db)
    waits_svc.answer_wait(db, wait.id, choice="redis")
    f = _feed(client, auth)
    row = next(r for r in f["rows"] if r["id"] == wait.key)
    assert row["view"] == "receipt"
    assert row["next_step"] == "Answered"
    for v in ("needs_you", "waiting", "no_reason"):
        assert f["counts"][v] == sum(r["view"] == v for r in f["rows"])


def test_a_person_step_written_in_words_is_needs_you_unless_it_has_a_dependency(
        client, auth, db, triage_project):
    from app.services import links as links_svc

    pid = triage_project
    walk = _blocked(db, "walk", reason="waiting on the owner to walk it", project=pid)
    human = _blocked(db, "human", reason="x", project=pid, tags=["wait:human"])
    dep = _blocked(db, "dep", reason="other", project=pid)
    mixed = _blocked(db, "mixed", reason="Needs a person: re-walk it", project=pid)
    links_svc.create_link(db, a=mixed.id, b=dep.id, type_="dependency", project_id=pid)
    rows = {r["id"]: r for r in _feed(client, auth, pid)["rows"]}
    assert rows[walk.key]["view"] == "needs_you"
    assert rows[walk.key]["next_step"] == "waiting on the owner to walk it"
    assert rows[human.key]["view"] == "needs_you"
    assert rows[mixed.key]["view"] == "waiting"


def test_bare_you_or_owner_in_a_blocker_is_not_a_person_step(client, auth, db, triage_project):
    pid = triage_project
    ci = _blocked(db, "ci", reason="waiting on CI before you can merge", project=pid)
    code = _blocked(db, "codeowner", reason="code owner review in the other repo", project=pid)
    rows = {r["id"]: r for r in _feed(client, auth, pid)["rows"]}
    assert rows[ci.key]["view"] == "waiting"
    assert rows[ci.key]["next_step"] == "waiting on CI before you can merge"
    assert rows[code.key]["view"] == "waiting"
    assert rows[code.key]["next_step"] == "code owner review in the other repo"


def test_unfiled_question_and_prd_holder_rank_the_same_on_triage_and_the_bell(
        client, auth, db, triage_project):
    """GRPH-3399: while a drain is live, an unfiled question nothing waits on is not
    drain_waiting; a question with no PRD that holds up a ticket on a live PRD still is.
    Triage and the bell agree in both cases."""
    from app.models import Agent, Enrolment, utcnow
    from app.services import alerts as alerts_svc
    from app.services import items as items_svc
    from app.services import links as links_svc
    from app.services import prds as prds_svc

    pid = triage_project
    prd = prds_svc.create_prd(db, project_id=pid, title="Live", body="## A\n\nx\n")
    db.add(Enrolment(id="enr-3399-live", project_id=pid, code_hash="x", role="worker",
                     prd_id=prd.id, expires_at=utcnow() + timedelta(hours=1)))
    db.flush()
    db.add(Agent(id=f"{pid}-A3399", project_id=pid, number=3399, enrolment_id="enr-3399-live",
                 state="working", last_seen_at=utcnow()))
    db.commit()

    loose = _handed_question(db, project=pid, title="unfiled nothing waits?")
    ticket = items_svc.create_item(db, project_id=pid, title="on the live prd",
                                   status="in_progress", prd_id=prd.id)
    held = _handed_question(db, project=pid, title="unfiled holds up prd work?")
    links_svc.create_link(db, a=ticket.id, b=held.id, type_="dependency", project_id=pid)
    items_svc.update_item(db, ticket.id, status="blocked")

    rows = {r["id"]: r for r in _feed(client, auth, pid)["rows"]}
    loose_alert, = alerts_svc.write_for_wait(db, loose, ["u1"])
    held_alert, = alerts_svc.write_for_wait(db, held, ["u1"])
    db.commit()
    loose_bell = alerts_svc.alert_dict(db, loose_alert)
    held_bell = alerts_svc.alert_dict(db, held_alert)

    assert rows[loose.key]["group"] == "questions"
    assert loose_bell["impact"] != "drain_waiting"
    assert loose_bell["impact"] == "question"
    assert rows[held.key]["group"] == "drain"
    assert held_bell["impact"] == "drain_waiting"
    # One shared rule: the bell's impact names the same group Triage used.
    bell_group = {"drain_waiting": "drain", "blocks": "blocks", "question": "questions"}
    assert bell_group[loose_bell["impact"]] == rows[loose.key]["group"]
    assert bell_group[held_bell["impact"]] == rows[held.key]["group"]


def test_collision_row_ignores_blocked_and_backlog_chain(client, auth):
    """GRPH-3400: blocked/backlog tickets neither make nor join a row, nor chain two others."""
    _item(client, auth, "A", status="next", touchpoints=["app/p.py"])
    _item(client, auth, "B", status="next", touchpoints=["app/q.py"])
    _item(client, auth, "Bridge", status="blocked", touchpoints=["app/p.py", "app/q.py"])
    _item(client, auth, "Idle", status="backlog", touchpoints=["app/p.py"])
    f = _feed(client, auth)
    assert not any(r["kind"] == "collision" for r in f["rows"])
    _item(client, auth, "C", status="in_progress", touchpoints=["app/p.py"])
    f = _feed(client, auth)
    rows = [r for r in f["rows"] if r["kind"] == "collision"]
    assert len(rows) == 1 and len(rows[0]["members"]) == 2
    assert {m["title"] for m in rows[0]["members"]} == {"A", "C"}

