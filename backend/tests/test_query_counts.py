"""GRPH-1243 — read paths whose statement count must not grow with the data.

`measured()` used to `session.get` an agent and an item per delegation row; `cluster_board`
re-listed the project's items per unclassified item and `db.get` each cluster member. The
counts are pinned at two sizes so a per-row query comes back as a failure, not a slow page.

`tests/snapshots/grph1243.json` was written by THE PRE-CHANGE CODE (eabab860) on the fixture
below, so the snapshot test compares the batched paths against the per-row ones they replace.
Regenerate only on purpose: `GRPH1243_WRITE_SNAPSHOT=1 pytest tests/test_query_counts.py`.

GRPH-2818 rewrote one section of each snapshot on purpose, and nothing else in either file:
`cluster_board` in grph1243.json and `route.clusters` in grph1245.json. The fixture's review
claims carry no `review_claimed_at`, so they read as lapsed (`untimed`) and nobody is reviewing
those items. They used to strip every sibling that shared their file off the board; they now
hold nothing, so each board gains the seven clusters of freed siblings ahead of the seven
review-only clusters it already listed, which are unchanged.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, select

from app.models import Agent, Delegation, Item, Project
from app.services import delegation as dsvc
from app.services import fleet as fleet_svc
from app.services import links as links_svc

#: GRPH-2069. Rows sit this far behind the clock `measured()` reads, never at a calendar
#: date: a pinned 2026-09-01 left `WINDOW_DAYS` (90) on 2026-11-30, `measured` came back
#: empty and the snapshots differed.
AGE = timedelta(days=10)


def _t0() -> datetime:
    return dsvc._now() - AGE

# One of each is the read of piece attempts, which have no delegation (GRPH-2840).
MEASURED_MAX = 9
FINISHED_BY_MODEL_MAX = 4
#: 23 since GRPH-2427: `deadlocks` reads the review items' dependency pairs in one statement.
FLEET_STATUS_MAX = 23
FLEET_STATUS_REAL_MAX = 28
#: 67 since GRPH-2152: `review_queue` reads the agents its rows name and the present ones in
#: two bounded statements, where it used to build the whole Agent table in one. 68 since
#: GRPH-2427 (`deadlocks`, one statement). 69 since GRPH-2579: `cluster_board` builds
#: `prioritization.context`, which reads live `project_links` once so a linked-project
#: dependency stays off the board until that work has landed. 70 since GRPH-2719:
#: `get_current_user` loads the JWT's session row once so a revoked sign-in cannot keep
#: calling with a still-valid access token.
FLEET_ROUTE_MAX = 70
ITEM_SELECTS_MAX = 8
LINK_SELECTS_MAX = 2
SNAPSHOT = Path(__file__).parent / "snapshots" / "grph1243.json"
SNAPSHOT_1245 = Path(__file__).parent / "snapshots" / "grph1245.json"


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


class _Count:
    def __init__(self, db):
        self.engine, self.n, self.sql = db.get_bind(), 0, []

    def _hit(self, conn, cursor, statement, *a, **k):
        self.n += 1
        self.sql.append(" ".join(statement.split())[:100])

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._hit)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._hit)


@pytest.fixture()
def seeded(client, auth, db):
    proj = client.post("/api/projects", json={"name": "Counts"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "sup", "project_id": proj,
                                             "scopes": ["read", "write", "gate"]},
                      headers=auth).json()["plaintext"]
    agents = []
    for i in range(20):
        r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": "register_agent", "arguments": {
                                              "label": f"a{i}",
                                              "capabilities": {"vendor": "v", "model": "m"}}}},
                        headers={"X-API-Key": key}).json()["result"]
        agents.append(r["structuredContent"]["agent_id"])
    items = [client.post("/api/items", json={"title": f"item {i}", "project_id": proj,
                                             "touchpoints": [] if i % 2 else [f"app/m{i % 7}/x.py"]},
                         headers=auth).json()["id"] for i in range(50)]

    # Each unclassified (odd) item links to its classified neighbour, so cluster_board's
    # predictions come from the pool's link map rather than from nothing.
    for i in range(1, 50, 2):
        links_svc.create_link(db, a=items[i], b=items[i - 1], type_="code", project_id=proj)

    def delegations(n, start=0):
        T0 = _t0()
        for i in range(start, start + n):
            db.add(Delegation(id=f"d{i}", project_id=proj, item_id=items[i % 50],
                              delegated_by=agents[0], agent_id=agents[i % 20], linked_by="seat",
                              lane="backend", requested_tier="cheap", declared_model="m",
                              declared_tier="cheap", outcome="signed_off", created_at=T0,
                              claimed_at=T0 + timedelta(minutes=1),
                              finished_at=T0 + timedelta(minutes=5), lease_seconds=600))
        db.commit()

    return proj, delegations


def test_measured_statement_count_is_flat_in_delegations(db, seeded):
    proj, delegations = seeded
    delegations(20)
    with _Count(db) as small:
        a = dsvc.measured(db, proj, window_days=10_000)
    db.expire_all()
    delegations(180, start=20)
    with _Count(db) as big:
        b = dsvc.measured(db, proj, window_days=10_000)
    assert small.n == big.n <= MEASURED_MAX, (small.n, big.n)
    assert a and b


def test_cluster_board_statement_count_is_flat_in_items(db, seeded):
    proj, _ = seeded
    with _Count(db) as c:
        board = fleet_svc.cluster_board(db, proj)
    # Per-predicted-item embedding spans (llm_call_spans, busy_timeout) are the provider
    # call's own bookkeeping and scale with items by design; the N+1 this pins is on the
    # item and link tables.
    items_q = [s for s in c.sql if s.startswith("SELECT items.")]
    links_q = [s for s in c.sql if s.startswith("SELECT links.")]
    assert board
    assert len(items_q) <= ITEM_SELECTS_MAX, (len(items_q), c.sql)
    assert len(links_q) <= LINK_SELECTS_MAX, len(links_q)


def test_finished_by_model_statement_count_is_flat_in_delegations(db, seeded):
    proj, delegations = seeded
    delegations(20)
    db.expire_all()
    with _Count(db) as small:
        a = dsvc.finished_by_model(db, proj, window_days=10_000)
    delegations(180, start=20)
    db.expire_all()
    with _Count(db) as big:
        b = dsvc.finished_by_model(db, proj, window_days=10_000)
    assert small.n == big.n <= FINISHED_BY_MODEL_MAX, (small.n, big.n)
    assert a[("v", "m")]["runs"] == 20 and b[("v", "m")]["runs"] == 200


def _register(client, auth, proj, n, start):
    """`n` more agents, a third holding a build lease, a third a review claim, every fourth
    silent past the TTL — the roster's per-agent fields all have something to say."""
    key = client.post("/api/api-keys", json={"name": f"k{start}", "project_id": proj,
                                             "scopes": ["read", "write", "gate"]},
                      headers=auth).json()["plaintext"]
    ids = []
    for i in range(start, start + n):
        r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": "register_agent", "arguments": {
                                              "label": f"b{i}", "branch": f"br{i}",
                                              "capabilities": {"vendor": "v", "model": "m"}}}},
                        headers={"X-API-Key": key}).json()["result"]
        ids.append(r["structuredContent"]["agent_id"])
    return ids


def _diversify(db, proj, agent_ids, start):
    T0 = _t0()
    items = list(db.scalars(select(Item).where(Item.project_id == proj)
                            .order_by(Item.number)).all())
    for j, aid in enumerate(agent_ids):
        it = items[(start + j) % len(items)]
        if j % 3 == 0:
            it.claimed_by, it.status = aid, "in_progress"
        elif j % 3 == 1:
            it.review_claimed_by, it.status = aid, "review"
        if j % 4 == 0:
            db.get(Agent, aid).last_seen_at = T0
    db.commit()


def test_fleet_status_statement_count_is_flat_in_agents(client, auth, db, seeded):
    proj, delegations = seeded
    delegations(50)
    _diversify(db, proj, _register(client, auth, proj, 20, 0), 0)
    # The first call releases what the offline holders held — a write per released item, by
    # design and once. Counted from the second call on, which is the supervisor's steady tick.
    fleet_svc.fleet_status(db, proj)
    db.expire_all()
    with _Count(db) as small:
        a = fleet_svc.fleet_status(db, proj, minted_by="nobody")
    _diversify(db, proj, _register(client, auth, proj, 160, 20), 20)
    fleet_svc.fleet_status(db, proj)
    db.expire_all()
    with _Count(db) as big:
        b = fleet_svc.fleet_status(db, proj, minted_by="nobody")
    assert (a["total"], b["total"]) == (40, 200)
    assert any(x["holdings"] for x in b["agents"]), "fixture must exercise holdings"
    assert small.n == big.n <= FLEET_STATUS_MAX, (small.n, big.n)


def _seed_real_fleet(db, proj, agent_ids, minter, start):
    """Seats, enrolments, credentials and dismissals for `agent_ids`, so every per-agent and
    per-seat branch on the REST and minted_by paths has something to read. A third of the
    seats are consumed by their agent, a fifth are bound to an item, every seventh agent is
    dismissed, and the rest of the seats stay open."""
    from app.models import Enrolment

    T0 = _t0()
    items = list(db.scalars(select(Item).where(Item.project_id == proj)
                            .order_by(Item.number)).all())
    for j, aid in enumerate(agent_ids):
        bound = items[(start + j) % len(items)].id if j % 5 == 0 else None
        seat, _ = fleet_svc.issue_enrolment(db, project_id=proj, role="worker",
                                            wave=f"wave-{j % 3 + 1}", minted_by=minter,
                                            item_id=bound)
        fleet_svc.issue_enrolment(db, project_id=proj, role="planner", wave="wave-1",
                                  minted_by=minter)
        agent = db.get(Agent, aid)
        if j % 3 == 0:
            agent.enrolment_id = seat.id
            row = db.get(Enrolment, seat.id)
            row.consumed_at, row.consumed_by = T0, aid
        if j % 7 == 0:
            agent.dismissed_at = T0
    db.commit()


def _is_embedding_bookkeeping(q):
    # Both engines: SQLite's Python-cosine path reads `SELECT code_nodes.…` (its FROM is past
    # _Count's 100-char cut); Postgres runs `SELECT id, (embedding <=> …) AS distance FROM
    # code_nodes …`, then db.get(CodeNode) per hit.
    return (q.startswith(("PRAGMA busy_timeout", "INSERT INTO llm_call_spans", "SELECT code_nodes."))
            or (q.startswith("SELECT") and re.search(r"\bFROM code_nodes\b", q) is not None))


def _without_embedding(c):
    return sum(1 for q in c.sql if not _is_embedding_bookkeeping(q))


def _user_id(db):
    from app.models import User

    return db.scalar(select(User.id).where(User.email == "alex@ascme-labs.com"))


def _real_path_counts(client, auth, db, seeded, call, between=None):
    """`between(proj, first)` runs after the small count and before the big fleet is seeded —
    what a slow CI shard does to the wall clock in that gap (GRPH-2253)."""
    proj, delegations = seeded
    delegations(50)
    minter = _register(client, auth, proj, 1, 900)[0]
    first = _register(client, auth, proj, 20, 0)
    _diversify(db, proj, first, 0)
    _seed_real_fleet(db, proj, first, minter, 0)
    fleet_svc.fleet_status(db, proj)
    db.expire_all()
    with _Count(db) as small:
        a = call(proj, minter)
    if between is not None:
        between(proj, first)
    more = _register(client, auth, proj, 160, 20)
    _diversify(db, proj, more, 20)
    _seed_real_fleet(db, proj, more, minter, 20)
    fleet_svc.fleet_status(db, proj)
    db.expire_all()
    with _Count(db) as big:
        b = call(proj, minter)
    return small, big, a, b


def test_fleet_status_caller_user_statement_count_is_flat_in_agents(client, auth, db, seeded):
    uid = _user_id(db)
    proj, _ = seeded
    small, big, a, b = _real_path_counts(
        client, auth, db, seeded,
        lambda proj, minter: fleet_svc.fleet_status(db, proj, caller_user_id=uid))
    assert b["total"] > a["total"] >= 20
    assert small.n == big.n <= FLEET_STATUS_REAL_MAX, (small.n, big.n, big.sql)


def _age_past_presence_ttl(db):
    """Stand-in for the clock running past `presence_ttl_seconds` while a slow shard registers
    the big fleet: every agent seen so far was last seen TTL+60s ago."""
    def age(proj, ids):
        cut = dsvc._now() - timedelta(seconds=fleet_svc.presence_ttl_seconds() + 60)
        for aid in ids:
            agent = db.get(Agent, aid)
            if fleet_svc._aware(agent.last_seen_at) > cut:
                agent.last_seen_at = cut
        db.commit()
    return age


def test_fleet_status_caller_user_count_is_flat_when_the_clock_passes_presence_ttl(
        client, auth, db, seeded):
    """GRPH-2253: the small fleet going offline between the two counted calls is a write
    for the uncounted warm-up tick, never a different statement count on the counted one."""
    uid = _user_id(db)
    small, big, a, b = _real_path_counts(
        client, auth, db, seeded,
        lambda proj, minter: fleet_svc.fleet_status(db, proj, caller_user_id=uid),
        between=_age_past_presence_ttl(db))
    assert sum(1 for x in b["agents"] if x["state"] == "offline") >= 20
    assert small.n == big.n <= FLEET_STATUS_REAL_MAX, (small.n, big.n, big.sql)


def _project_reads(c):
    return sum(1 for q in c.sql if q.startswith("SELECT projects."))


def test_fleet_status_reads_the_project_once_whoever_else_holds_it(client, auth, db, seeded):
    """GRPH-2253, the 23-vs-22 flake. The Session's identity map holds rows weakly, so the
    roster's `item.key`, `measured` and `policy_of` each re-SELECTed the project unless some
    other object happened to keep it alive. Whether a caller holds the row must not move
    the count; one read per call, held for the call."""
    uid = _user_id(db)
    proj, _ = seeded
    small, big, _, _ = _real_path_counts(
        client, auth, db, seeded,
        lambda p, minter: fleet_svc.fleet_status(db, p, caller_user_id=uid))
    held = db.get(Project, proj)
    db.expire_all()
    with _Count(db) as holding:
        fleet_svc.fleet_status(db, proj, caller_user_id=uid)
    assert held is not None
    assert _project_reads(big) == _project_reads(holding) == 1, (big.sql, holding.sql)
    assert big.n == holding.n, (big.n, holding.n)


def test_fleet_status_minted_by_statement_count_is_flat_in_agents(client, auth, db, seeded):
    small, big, a, b = _real_path_counts(
        client, auth, db, seeded,
        lambda proj, minter: fleet_svc.fleet_status(db, proj, minted_by=minter))
    assert len(b["seats"]) > len(a["seats"]) >= 20
    assert {s["state"] for s in b["seats"]} >= {"consumed", "unused"}
    assert small.n == big.n <= FLEET_STATUS_REAL_MAX, (small.n, big.n, big.sql)


def test_get_api_fleet_statement_count_is_flat_in_agents(client, auth, db, seeded):
    def call(p, minter):
        r = client.get("/api/fleet", params={"project_id": p}, headers=auth)
        assert r.status_code == 200, r.text
        return r.json()

    small, big, a, b = _real_path_counts(client, auth, db, seeded, call)
    assert b["total"] > a["total"] >= 20
    # cluster_board's per-prediction embedding spans (llm_call_spans, busy_timeout, code_nodes)
    # are the provider call's own bookkeeping and vary with its cache, not with agents; the
    # roster, seat, credential and review-queue reads are what this pins.
    sn, bn = _without_embedding(small), _without_embedding(big)
    assert sn == bn <= FLEET_ROUTE_MAX, (sn, bn, big.sql)
    # The one statement GRPH-2579 added, on both sizes, so a per-agent read
    # cannot hide inside the ceiling. The board asks which projects this one
    # links to, once.
    link_reads = [s for s in big.sql if "project_links" in s]
    assert len(link_reads) == sum(1 for s in small.sql if "project_links" in s) == 1, (
        link_reads, small.sql)
    # The session PK lookup GRPH-2719 added on every JWT request, once, on both sizes.
    # `_Count` keeps the first 100 characters, which stop before `FROM sessions`.
    session_reads = [s for s in big.sql if "sessions.id" in s]
    assert len(session_reads) == sum(1 for s in small.sql if "sessions.id" in s) == 1, (
        session_reads, small.sql)


def test_cluster_board_item_and_link_reads_are_flat_in_items(client, auth, db, seeded):
    proj, _ = seeded
    with _Count(db) as small:
        fleet_svc.cluster_board(db, proj)
    for i in range(50, 100):
        client.post("/api/items", json={"title": f"item {i}", "project_id": proj,
                                        "touchpoints": [] if i % 2 else [f"app/m{i % 7}/x.py"]},
                    headers=auth)
    db.expire_all()
    with _Count(db) as big:
        fleet_svc.cluster_board(db, proj)

    def reads(c, table):
        return sum(1 for s in c.sql if s.startswith(f"SELECT {table}."))

    assert reads(small, "items") == reads(big, "items") <= ITEM_SELECTS_MAX
    assert reads(small, "links") == reads(big, "links") <= LINK_SELECTS_MAX


# ---- before/after identity ---------------------------------------------------------------

_VOLATILE = {"last_seen_at", "registered_at", "expires_at", "credential", "claimed_at",
             "lease_expires_at", "created_at", "updated_at", "last_used"}


def _normalise(obj, names):
    """Swap generated ids for stable names and drop wall-clock and secret-derived fields, so
    two runs of the same fixture compare equal and nothing else does."""
    if isinstance(obj, dict):
        return {names.get(k, k): _normalise(v, names) for k, v in obj.items()
                if k not in _VOLATILE}
    if isinstance(obj, (list, tuple)):
        return [_normalise(v, names) for v in obj]
    if isinstance(obj, str):
        return names.get(obj, obj)
    return obj


def _snapshot(client, auth, db, seeded):
    proj, delegations = seeded
    delegations(200)
    _diversify(db, proj, _register(client, auth, proj, 30, 0), 0)
    # Settle the offline holders' releases first, the same as the supervisor's second tick.
    fleet_svc.fleet_status(db, proj)
    db.expire_all()
    names = {proj: "PROJECT"}
    for a in db.scalars(select(Agent).where(Agent.project_id == proj)).all():
        names[a.id] = f"agent:{a.key}"
    for i in db.scalars(select(Item).where(Item.project_id == proj)).all():
        names[i.id] = f"item:{i.key}"
    names[db.get(Project, proj).id] = "PROJECT"
    status = fleet_svc.fleet_status(db, proj)
    # Added after the snapshot was written; it is graded from `measured` (compared below) and
    # carries a wall-clock stamp, so it is checked for presence here and covered in
    # test_harness_guidance.py.
    assert status.pop("routing_guidance").startswith("# gbfleet routing guidance")
    # GRPH-2394 added the project's drain records after the snapshot; the fixture has none.
    # Their shape is covered in test_drains.py.
    assert status.pop("drains") == []
    # GRPH-3503: live drains that cannot mint a review key. The fixture has none.
    assert status.pop("stale_review_key_drains") == []
    # GRPH-2427: dependency deadlocks, added after the snapshot; the fixture has none.
    assert status.pop("deadlocks") == []
    # GRPH-2675: ids the offline sweep released on this call. The settle call above already
    # released the silent holders, so this read is empty. A non-empty list is covered in
    # test_fleet_presence.py.
    assert status.pop("requeued") == []
    # GRPH-3576 added delegation_id after this snapshot. No seat here carries a delegation.
    for agent in status["agents"]:
        assert agent.pop("delegation_id") is None
    return _normalise({
        "measured": dsvc.measured(db, proj, window_days=10_000),
        "finished_by_model": {f"{v}/{m}": c for (v, m), c in sorted(
            dsvc.finished_by_model(db, proj, window_days=10_000).items())},
        "fleet_status": status,
        "cluster_board": fleet_svc.cluster_board(db, proj),
    }, names)


def _bounded(status: dict) -> dict:
    """The snapshot roster as MCP `fleet_status` lists it since GRPH-2319: offline agents that
    hold nothing are counted, not listed. The fixture's offline agents were silent for days, so
    none is inside the recent window. `total` and `online` are compared unchanged."""
    return {**status, "agents": [a for a in status["agents"]
                                 if a["state"] != "offline" or a["holdings"]]}


def _peel_protocol_cell(measured: list) -> list:
    """GRPH-3686 adds an E1 cell beside the capability cells this snapshot stored.

    The other cells stay byte-identical with the snapshot. E1 is checked here, not
    folded in: one project cell, same n as its sibling, rate 1. Every attempt in
    this fixture is signed off, so a cell scored only on failures (the old reading)
    or a missing cell fails this check.
    """
    e1 = [c for c in measured if c.get("capability") == "E1"]
    rest = [c for c in measured if c.get("capability") != "E1"]
    assert len(e1) == 1 and len(rest) == 1, measured
    cell, other = e1[0], rest[0]
    assert cell["layer"] == other["layer"] == "project"
    assert cell["vendor"] == other["vendor"] and cell["model"] == other["model"]
    assert cell["quality"] == {"n": other["quality"]["n"], "value": 1.0}
    return rest


def test_outputs_match_the_pre_batching_snapshot(client, auth, db, seeded):
    got = json.loads(json.dumps(_snapshot(client, auth, db, seeded), default=str))
    if os.environ.get("GRPH1243_WRITE_SNAPSHOT"):
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
        pytest.skip("snapshot written")
    want = json.loads(SNAPSHOT.read_text())
    # The fixture must reach every path the batching changed, or equality proves nothing.
    assert want["measured"] and want["finished_by_model"]
    assert any(c["predicted"] for c in want["cluster_board"])
    assert any(a["holdings"] for a in want["fleet_status"]["agents"])
    assert any(a["state"] == "offline" and not a["holdings"]
               for a in want["fleet_status"]["agents"])
    want["fleet_status"] = _bounded(want["fleet_status"])
    # GRPH-3686: E1 is new on this snapshot. The other cell must still match it.
    got["measured"] = _peel_protocol_cell(got["measured"])
    got["fleet_status"]["measured"] = _peel_protocol_cell(got["fleet_status"]["measured"])
    for part in want:
        assert got[part] == want[part], part


# ---- GRPH-1245: the real caller paths --------------------------------------------------------


def _seat_rows(rows):
    """Seat ids are random uuids, so the list is compared on what a seat says, sorted."""
    return sorted(({k: v for k, v in r.items() if k not in ("id", "expires_at")} for r in rows),
                  key=lambda r: json.dumps(r, sort_keys=True, default=str))


def test_real_path_outputs_match_the_pre_batching_snapshot(client, auth, db, seeded):
    """`tests/snapshots/grph1245.json` was written by the code BEFORE `_live_reviewer_tools`
    read its seats in one query. Regenerate only on purpose:
    `GRPH1245_WRITE_SNAPSHOT=1 pytest tests/test_query_counts.py`."""
    proj, delegations = seeded
    delegations(100)
    minter = _register(client, auth, proj, 1, 900)[0]
    agent_ids = _register(client, auth, proj, 30, 0)
    _diversify(db, proj, agent_ids, 0)
    _seed_real_fleet(db, proj, agent_ids, minter, 0)
    for n, it in enumerate(db.scalars(select(Item).where(Item.project_id == proj,
                                                        Item.status == "review")
                                      .order_by(Item.number)).all()):
        it.description = "## Acceptance\n- " + ("[needs: human-only] " if n % 2 else "") + "it works"
    db.commit()
    fleet_svc.fleet_status(db, proj)
    db.expire_all()
    names = {proj: "PROJECT", minter: "agent:minter"}
    for a in db.scalars(select(Agent).where(Agent.project_id == proj)).all():
        names[a.id] = f"agent:{a.key}"
    for i in db.scalars(select(Item).where(Item.project_id == proj)).all():
        names[i.id] = f"item:{i.key}"
    for seat in db.scalars(select(fleet_svc.Enrolment)).all():
        names[seat.id] = "seat"
    route = client.get("/api/fleet", params={"project_id": proj}, headers=auth).json()
    got = _normalise({
        "caller_user": fleet_svc.fleet_status(db, proj, caller_user_id=_user_id(db)),
        "minted_by": fleet_svc.fleet_status(db, proj, minted_by=minter),
        "route": route,
    }, names)
    for part in ("caller_user", "minted_by", "route"):
        # Added after this snapshot; see _snapshot above.
        assert got[part].pop("routing_guidance").startswith("# gbfleet routing guidance")
        # GRPH-2394: the drain records, added after this snapshot; the fixture has none.
        assert got[part].pop("drains") == []
        # GRPH-3503: live drains that cannot mint a review key. The fixture has none.
        assert got[part].pop("stale_review_key_drains") == []
        # GRPH-2427: dependency deadlocks, added after this snapshot; the fixture has none.
        assert got[part].pop("deadlocks") == []
        # GRPH-2675: ids the offline sweep released on this call. The settle call above
        # already released the silent holders, so this read is empty.
        assert got[part].pop("requeued") == []
        # GRPH-3576 added delegation_id after this snapshot, as in _snapshot above.
        for agent in got[part]["agents"]:
            assert agent.pop("delegation_id") is None
    # GRPH-2844: added after this snapshot, and covered in test_review_siblings.py.
    assert set(got["route"].pop("review_siblings")) == {"building", "rechecks", "undeclared"}
    # GRPH-2280 added `availability` to each tier map cell after this snapshot; it is read from
    # the harness inventory, not the batched paths, and is covered in test_harness_models.py.
    for cell in got["route"]["matrix"]["cells"]:
        assert cell.pop("availability")["status"] in ("ok", "unavailable")
    got["minted_by"]["seats"] = _seat_rows(got["minted_by"]["seats"])
    got["route"]["seats"] = _seat_rows(got["route"]["seats"])
    got["route"]["credentials"] = sorted(
        ({k: v for k, v in c.items() if k not in ("id", "prefix")}
         for c in got["route"]["credentials"]), key=lambda c: json.dumps(c, sort_keys=True))
    got = json.loads(json.dumps(got, default=str))
    if os.environ.get("GRPH1245_WRITE_SNAPSHOT"):
        SNAPSHOT_1245.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
        pytest.skip("snapshot written")
    want = json.loads(SNAPSHOT_1245.read_text())
    assert want["minted_by"]["seats"] and want["route"]["review_queue"]
    assert any(r["needs_human"] for r in want["route"]["review_queue"])
    assert any(a["assigned"] for a in want["caller_user"]["agents"])
    for part in ("caller_user", "minted_by"):
        want[part] = _bounded(want[part])
    # GRPH-3686: same E1 cell on each fleet_status payload. The snapshot's other
    # cell is compared unchanged.
    for part in ("caller_user", "minted_by", "route"):
        measured = got[part].get("measured")
        if isinstance(measured, list):
            got[part]["measured"] = _peel_protocol_cell(measured)
    for part in want:
        assert got[part] == want[part], part


# ---- GRPH-2152: first paint on a project the size of the box --------------------------------
#
# The box's GRPH project had 52,113 registered agents and 2,017 items when Triage took ~8 s,
# Fleet ~15 s and Stack >5 s to paint. Each read below is pinned on a project that size: a
# bounded statement count, and a bounded number of Agent rows BUILT (the ORM `load` event), so a
# read that goes back to scanning every registered agent fails here instead of on the box.

BIG_AGENTS = 50_000
BIG_ONLINE = 20
BIG_ITEMS = 2_000
BIG_REQUESTS = 110
#: Rows the pages show: the online agents, the holders and the recently-offline. Generous
#: against the 20-40 they build today, and three orders of magnitude under the roster.
BIG_AGENT_ROWS_MAX = 200
TRIAGE_BIG_MAX = 40
FLEET_BIG_MAX = FLEET_ROUTE_MAX
STACK_BIG_MAX = 45


def _seed_big(client, auth, db):
    """A project the size of the box, written with bulk inserts (the API would take minutes):
    `BIG_AGENTS` agents of which `BIG_ONLINE` are online and the rest went quiet a month ago,
    `BIG_ITEMS` items over fifty directories, every tenth in review, and `BIG_REQUESTS`
    untriaged requests whose titles repeat, so the duplicate hint has something to find."""
    from sqlalchemy import insert

    from app.models import Request

    proj = client.post("/api/projects", json={"name": "Big"}, headers=auth).json()["id"]
    now = dsvc._now()
    old = now - timedelta(days=30)
    # A Core executemany on the table, not the ORM bulk insert: the same rows and column
    # defaults, without the mapper's per-row pass over 50,000 dicts (GRPH-2968).
    db.connection().execute(Agent.__table__.insert(), [
        dict(id=f"{proj}-A{i}", project_id=proj, number=i, label=f"a{i} @ host{i % 7}",
             capabilities={"vendor": "v", "model": "m"}, registered_at=old,
             last_seen_at=now if i <= BIG_ONLINE else old)
        for i in range(1, BIG_AGENTS + 1)])
    db.execute(insert(Item), [
        dict(id=f"{proj}-I{i}", project_id=proj, number=1000 + i, title=f"item {i}",
             status=("review" if i % 10 == 0 else ["backlog", "next", "done"][i % 3]),
             built_by=f"{proj}-A{i % 30 + 1}" if i % 10 == 0 else None,
             touchpoints=[f"app/m{i % 50}/x.py"])
        for i in range(BIG_ITEMS)])
    db.execute(insert(Request), [
        dict(id=f"{proj}-R{i}", project_id=proj, number=1000 + i, type="bug",
             title=f"crash when saving thing {i % 13}", detail="d", status="new")
        for i in range(BIG_REQUESTS)])
    db.commit()
    return proj


class _Built(_Count):
    """`_Count` plus the Agent rows the ORM built while it was open."""

    def __init__(self, db):
        super().__init__(db)
        self.agents = 0

    def _agent(self, *a):
        self.agents += 1

    def __enter__(self):
        event.listen(Agent, "load", self._agent)
        return super().__enter__()

    def __exit__(self, *exc):
        event.remove(Agent, "load", self._agent)
        return super().__exit__(*exc)


def test_triage_feed_is_bounded_on_a_large_project(client, auth, db):
    proj = _seed_big(client, auth, db)
    db.expire_all()
    with _Built(db) as c:
        r = client.get(f"/api/projects/{proj}/triage", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    reqs = [row for row in body["rows"] if row["kind"] == "bug"]
    assert len(reqs) == BIG_REQUESTS and not body["failed_sources"]
    # Titles repeat every 13 requests, so every row has a duplicate to name.
    assert all(row["duplicate"] for row in reqs)
    # Was 696,650 statements here: a corpus read, a PRD read and a span write per embedding,
    # per waiting request.
    assert c.n <= TRIAGE_BIG_MAX, (c.n, c.sql[:20])
    assert c.agents <= BIG_AGENT_ROWS_MAX, c.agents


def test_fleet_roster_is_bounded_on_a_large_project(client, auth, db):
    proj = _seed_big(client, auth, db)
    db.expire_all()
    with _Built(db) as c:
        r = client.get("/api/fleet", params={"project_id": proj}, headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["total"], body["online"]) == (BIG_AGENTS, BIG_ONLINE)
    assert body["review_queue"] and all(q["built_by_label"] for q in body["review_queue"])
    # Was every agent, twice: `review_queue` and `list_credentials` each built the whole
    # Agent table, and the roster's `held` test scanned items once per agent.
    assert _without_embedding(c) <= FLEET_BIG_MAX, (c.n, c.sql[:20])
    assert c.agents <= BIG_AGENT_ROWS_MAX, c.agents


def test_stack_map_is_bounded_on_a_large_project(client, auth, db):
    proj = _seed_big(client, auth, db)
    db.expire_all()
    with _Built(db) as c:
        r = client.get("/api/platform/stack", params={"project_id": proj}, headers=auth)
    assert r.status_code == 200, r.text
    fleet = next(n for n in r.json()["nodes"] if n["id"] == "fleet")
    facts = {f["key"]: f["value"] for f in fleet["facts"]}
    # Counted in SQL, so still exact over the whole roster.
    assert (facts["agents_total"], facts["online"]) == (str(BIG_AGENTS), str(BIG_ONLINE))
    # Was the full roster: every one of the agents built to group a few hosts.
    assert _without_embedding(c) <= STACK_BIG_MAX, (c.n, c.sql[:20])
    assert c.agents <= BIG_AGENT_ROWS_MAX, c.agents


def test_batched_duplicates_and_prd_suggestions_match_the_per_request_forms(client, auth, db):
    """`find_duplicates_many` and `best_prd_for_requests` replace a per-request call on the
    triage paths; they must answer what the per-request form answers, row for row."""
    from sqlalchemy import insert

    from app.models import Request
    from app.services import duplicates as dup_svc
    from app.services import prds as prds_svc

    proj = client.post("/api/projects", json={"name": "Dups"}, headers=auth).json()["id"]
    for i in range(12):
        client.post("/api/items", json={"title": f"saving crashes the editor {i % 4}",
                                        "description": "the editor crashes on save",
                                        "project_id": proj}, headers=auth)
    client.post("/api/prds", json={"title": "Editor", "project_id": proj,
                                   "body": "## Saving\nsaving crashes the editor\n## Other\nnothing"},
                headers=auth)
    db.execute(insert(Request), [
        dict(id=f"{proj}-R{i}", project_id=proj, number=500 + i, type="bug",
             title=f"saving crashes the editor {i % 3}", detail="on save", status="new")
        for i in range(9)])
    db.commit()
    reqs = list(db.scalars(select(Request).where(Request.project_id == proj)
                           .order_by(Request.number)).all())
    many = dup_svc.find_duplicates_many(db, reqs, project_id=proj, top_k=3)
    one = {r.id: dup_svc.find_duplicates(db, r.title, project_id=proj,
                                         exclude_request_id=r.id, top_k=3) for r in reqs}
    assert any(one.values()), "fixture must produce duplicates"
    assert many == one
    prds_many = prds_svc.best_prd_for_requests(db, reqs)
    prds_one = {r.id: prds_svc.best_prd_for_request(db, r) for r in reqs}
    assert any(prds_one.values()), "fixture must produce a PRD suggestion"
    assert prds_many == prds_one


# ---- GRPH-3063: what the Dashboard and Live pages fill from -----------------------------------
#
# On the box (2,943 items, 62,955 agents, a bell of 6,305 alerts) `/counts`, `/me/alerts`,
# `/memory/shards` and `/live/rooms` took 6-17 s each. On a seed of 3,000 items (80% done),
# 60,000 agents, 6,000 alerts and 3,000 shards, Postgres, cold: `/me/alerts` ran 4,716
# statements in 4.7 s — a `get(Prd)` and a run read per drain notice — and `/counts` with
# `triage_waiting` took 1.3 s, re-reading every finished item, bodies and evidence, three
# times. Each read is pinned here at two sizes: the statements it runs must not grow with the
# rows it reads. The PRDs stay three, because the bell asks `drain_status` once per distinct
# (project, PRD) pair a row names — a cost of the pairs, not of the rows.

BOX_PRDS = 3


def _box_project(client, auth, db):
    from app.models import Prd

    proj = client.post("/api/projects", json={"name": "Box"}, headers=auth).json()["id"]
    db.execute(Prd.__table__.insert(), [
        dict(id=f"{proj}-P{i}", project_id=proj, number=900 + i, title=f"prd {i}",
             body="## A\nx", status="approved") for i in range(BOX_PRDS)])
    db.commit()
    return proj


def _grow_box(db, proj, n, start=0):
    """`n` more of each row the four reads read: items mostly done, a decision wait and a
    blocked ticket depending on it per ten, agents gone quiet, alerts of every kind the bell
    renders differently, the runs a drain notice names, and shards with embeddings."""
    from app.models import Alert, Link, MemoryShard, Run, User

    old = dsvc._now() - timedelta(days=30)
    uid = db.scalar(select(User.id).where(User.email == "alex@ascme-labs.com"))
    prd = [f"{proj}-P{i}" for i in range(BOX_PRDS)]
    items, links = [], []
    for i in range(start, start + n):
        kind = i % 10
        row = dict(id=f"{proj}-I{i}", project_id=proj, number=2000 + i, title=f"item {i}",
                   status="done" if kind < 7 else "next", prd_id=prd[i % BOX_PRDS] if i % 2 else None,
                   touchpoints=[f"app/m{i % 9}/x.py"], tags=[], evidence=[{"kind": "note"}] * 3)
        if kind == 8:  # a decision wait
            row.update(status="blocked", tags=["wait:decision"],
                       decision={"question": f"which {i}?", "options": ["a", "b"]})
        if kind == 9:  # a ticket blocked on the wait before it
            row.update(status="blocked", blocker="waiting")
            links.append(dict(project_id=proj, a=f"{proj}-I{i}", b=f"{proj}-I{i - 1}",
                              type="dependency"))
        items.append(row)
    db.execute(Item.__table__.insert(), items)
    db.execute(Link.__table__.insert(), links)
    db.execute(Agent.__table__.insert(), [
        dict(id=f"{proj}-A{i}", project_id=proj, number=i + 1, label=f"a{i} @ host{i % 5}:wt",
             capabilities={"vendor": "v", "model": "m"}, registered_at=old, last_seen_at=old)
        for i in range(start * 5, (start + n) * 5)])
    kinds = ("response_needed", "drain_drained", "drain_stalled", "drain_stuck",
             "watcher_notice")
    db.execute(Alert.__table__.insert(), [
        dict(id=f"{proj}-AL{i}", user_id=uid, project_id=proj, kind=kinds[i % len(kinds)],
             item_id=f"{proj}-I{(i // 10) * 10 + 8}", title=f"q{i}", body="b",
             created_at=old + timedelta(minutes=i),
             prd_id=prd[i % BOX_PRDS] if kinds[i % len(kinds)].startswith("drain") else None)
        for i in range(start, start + n)])
    db.execute(Run.__table__.insert(), [
        dict(id=f"{proj}-RUN{i}", project_id=proj, name=f"run {i}", scope_kind="prd",
             scope_id=prd[i % BOX_PRDS], started_at=old + timedelta(minutes=i),
             outcome=("drained", "stalled", None)[i % 3])
        for i in range(start, start + n)])
    db.execute(MemoryShard.__table__.insert(), [
        dict(id=f"{proj}-S{i}", project_id=proj, text=f"lesson {i}", scope="global",
             status=("published", "candidate", "rejected")[i % 3], fresh=False,
             created_at=old + timedelta(minutes=i))
        for i in range(start, start + n)])
    db.commit()


def _selects(db, client, auth, url):
    from app.services import triage as triage_svc

    triage_svc.forget_held_waiting()  # every read here is the cold one, the one that is slow
    db.expire_all()
    with _Count(db) as c:
        r = client.get(url, headers=auth)
    assert r.status_code == 200, r.text
    return [q for q in c.sql if q.upper().startswith("SELECT")], r.json()


@pytest.mark.parametrize("read", ["counts", "alerts", "shards", "rooms"])
def test_dashboard_and_live_reads_are_flat_in_rows(client, auth, db, read):
    proj = _box_project(client, auth, db)
    url = {"counts": f"/api/projects/{proj}/counts?include=triage_waiting",
           "alerts": "/api/me/alerts",
           "shards": f"/api/memory/shards?project_id={proj}&limit=20",
           "rooms": f"/api/live/rooms?project_id={proj}"}[read]
    _grow_box(db, proj, 30)
    # Triage names a collision only between tickets that can run now (GRPH-3400), and the
    # small box has none of its own: seed one so both reads build the same collision row.
    from app.models import Item
    db.execute(Item.__table__.insert(), [
        dict(id=f"{proj}-C{k}", project_id=proj, number=9000 + k, title=f"clash {k}",
             status="next", touchpoints=["app/clash/x.py"], tags=[], evidence=[])
        for k in range(2)])
    db.commit()
    small, _ = _selects(db, client, auth, url)
    _grow_box(db, proj, 120, start=30)
    big, body = _selects(db, client, auth, url)
    assert len(big) == len(small), (len(small), len(big), big)
    if read == "rooms":
        # GRPH-3404: the unheld tickets are in the read the count was taken over, listed
        # and capped, with their true totals beside them.
        room = next(r for r in body["rooms"] if r["project_id"] == proj)
        assert room["unheld"]["tickets"], "the fixture must reach the unheld read"
        assert sum(t["total"] for t in room["unheld"]["totals"].values()) > len(
            room["unheld"]["tickets"]) or len(room["unheld"]["tickets"]) > 1
    if read == "alerts":
        mine = [a for a in body["alerts"] if a["project"] == proj]
        assert len(mine) == 150, "the fixture must reach every alert"
        # Flat and wrong is what batching can be: a drain notice still names its PRD and the
        # run its outcome closed.
        drained = [a for a in mine if a["kind"] in ("drain_drained", "drain_stalled",
                                                     "drain_stuck")]
        assert drained and all(a["prd"] for a in drained)
        assert all(a["run_id"] for a in drained if a["kind"] != "drain_stuck")


def test_the_bell_matches_reading_each_alert_on_its_own(client, auth, db):
    """The batched PRDs and runs say what a row read alone says, for every kind."""
    from app.models import Alert, User
    from app.services import alerts as alerts_svc

    proj = _box_project(client, auth, db)
    _grow_box(db, proj, 40)
    uid = db.scalar(select(User.id).where(User.email == "alex@ascme-labs.com"))
    batched = alerts_svc.list_for_user(db, uid)["alerts"]
    db.expire_all()
    rows = db.scalars(select(Alert).where(Alert.user_id == uid, Alert.cleared_at.is_(None))
                      .order_by(Alert.created_at.desc(), Alert.id.desc())).all()
    alone = [alerts_svc.alert_dict(db, r) for r in rows]
    assert {a["kind"] for a in alone} >= {"response_needed", "drain_drained", "drain_stuck",
                                          "watcher_notice"}
    assert batched == alone


# GRPH-3711. `sign_off` read every item of the project (and every link) to answer "which of
# this item's dependencies are open", so it took longer the bigger the project was.
def _signed_off_statements(client, auth, db, name, n_items):
    from tests.test_sign_off_known_head import BASE, HEAD, _ok

    proj = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": name, "project_id": proj},
                      headers=auth).json()["plaintext"]
    for i in range(n_items):
        _ok(client, key, "create_item", {"title": f"filler {i}", "status": "backlog"})
    worker = _ok(client, key, "register_agent",
                 {"branch": "gb/c", "label": "w", "capabilities": {"instance": "w"}})
    _ok(client, key, "create_item", {"title": "the slice", "status": "next", "effort": 1})
    item = _ok(client, key, "claim_next", {"agent_id": worker["agent_id"]})["item"]["id"]
    _ok(client, key, "update_item", {"id": item, "agent_id": worker["agent_id"], "evidence": [
        {"kind": "note", "detail": f"gbfleet: branch cut from {BASE} (`gb/c`)"},
        {"kind": "note", "detail": f"gbfleet: committed {HEAD} on `gb/c` by {worker['agent_id']}"}]})
    _ok(client, key, "update_item", {"id": item, "status": "review", "agent_id": worker["agent_id"]})
    reviewer = _ok(client, key, "register_agent",
                   {"branch": "gb/c", "label": "r", "capabilities": {"instance": "r"}})
    db.expire_all()
    loaded = []
    on_load = lambda target, context: loaded.append(target.id)  # noqa: E731
    event.listen(Item, "load", on_load)
    try:
        with _Count(db) as c:
            out = _ok(client, key, "sign_off",
                      {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD})
    finally:
        event.remove(Item, "load", on_load)
    assert out["status"] == "done"
    c.items_loaded = len(loaded)
    return c


def test_sign_off_statement_count_is_flat_in_project_size(client, auth, db):
    small = _signed_off_statements(client, auth, db, "Small", 20)
    big = _signed_off_statements(client, auth, db, "Big", 200)
    assert small.n == big.n, (small.n, big.n)
    # Statements alone stay flat when one of them reads the whole project; rows do not.
    assert small.items_loaded == big.items_loaded, (small.items_loaded, big.items_loaded)
