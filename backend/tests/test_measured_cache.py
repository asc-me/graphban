"""GRPH-2792 — `measured` and `probe_suggestions` stay memoised until an attempt changes.

The matrix used to be rebuilt on every brief and every fleet_status. A hit re-reads one
watermark statement. A new finished attempt moves that watermark, so the next call rebuilds
before the ceiling. Keying the memo on the project alone and ignoring the watermark keeps
the previous matrix: `test_a_new_attempt_shows_up_straight_away` goes red.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import event

from app.models import AttemptTelemetry, Delegation
from app.services import delegation as dsvc
from app.services import fleet as fleet_svc


def _mcp(client, key, name, args=None):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args or {}}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Measured cache"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "sup", "project_id": proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


class _Sql:
    """Statements the engine runs. The watermark is a `max(`; the rebuild is not."""

    def __init__(self, db):
        self.engine, self.sql = db.get_bind(), []

    def _hit(self, conn, cursor, statement, *a, **k):
        self.sql.append(" ".join(statement.split()))

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._hit)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._hit)


def _rebuilds(sqls: list[str]) -> list[str]:
    """Row fetches that build the matrix. The watermark statement is a `max(` and is not one."""
    out = []
    for raw in sqls:
        sql = raw.lower()
        if sql.startswith("pragma"):
            continue
        if "max(" in sql:
            continue
        if (
            ("from delegations" in sql and "outcome is not null" in sql)
            or ("from attempt_telemetry" in sql and "derived_at is not null" in sql)
            or "from harness_rollups" in sql
            or "from platform_rollups" in sql
            or "from capability_priors" in sql
        ):
            out.append(raw)
    return out


def _project(client, auth, name):
    return client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]


def _agent(client, key, label) -> str:
    return _mcp(client, key, "register_agent", {
        "label": label, "capabilities": {"vendor": "gbagent", "model": "q"},
    })["agent_id"]


def _item(client, auth, proj, title) -> str:
    return client.post("/api/items", json={"title": title, "project_id": proj, "touchpoints": []},
                       headers=auth).json()["id"]


def _delegation(db, proj, *, item_id, delegator, child, ident, minutes):
    t0 = dsvc._now() - timedelta(days=1)
    db.add(Delegation(
        id=ident, project_id=proj, item_id=item_id, delegated_by=delegator, agent_id=child,
        linked_by="seat", lane="backend", requested_tier="cheap", declared_model="q",
        declared_tier="cheap", outcome="signed_off", created_at=t0,
        claimed_at=t0 + timedelta(minutes=1),
        finished_at=t0 + timedelta(minutes=minutes), lease_seconds=600,
    ))
    db.commit()


def _project_n(rows) -> int:
    """Sum of project-layer quality.n.

    A finished attempt is one capability cell and one E1 cell, so one signed-off
    attempt sums to 2. Filtering E1 out would hide a missing protocol cell.
    """
    return sum(c["quality"]["n"] for c in rows if c["layer"] == "project")


def _project_caps(rows) -> set[str]:
    return {c["capability"] for c in rows if c["layer"] == "project"}


def test_cached_output_matches_uncached(db, client, auth, key, proj):
    delegator = _agent(client, key, "planner")
    child = _agent(client, key, "child")
    item = _item(client, auth, proj, "one")
    _delegation(db, proj, item_id=item, delegator=delegator, child=child, ident="d-cache-1",
                minutes=5)
    cached = dsvc.measured(db, proj)
    assert cached == dsvc._measured_uncached(db, proj)
    assert dsvc.measured(db, proj) == cached
    assert dsvc.probe_suggestions(db, proj) == dsvc._probe_suggestions_uncached(db, proj)


def test_a_new_attempt_shows_up_straight_away(db, client, auth, key, proj):
    """The watermark test. A memo keyed only on the project, ignoring the watermark,
    returns the first matrix here and this fails."""
    delegator = _agent(client, key, "planner")
    child = _agent(client, key, "child")
    first = _item(client, auth, proj, "one")
    _delegation(db, proj, item_id=first, delegator=delegator, child=child, ident="d-new-1",
                minutes=5)
    before = dsvc.measured(db, proj)
    assert _project_caps(before) == {"other", "E1"}
    assert _project_n(before) == 2

    second = _item(client, auth, proj, "two")
    _delegation(db, proj, item_id=second, delegator=delegator, child=child, ident="d-new-2",
                minutes=6)
    after = dsvc.measured(db, proj)
    assert _project_caps(after) == {"other", "E1"}
    assert _project_n(after) == 4
    assert after == dsvc._measured_uncached(db, proj)
    assert after != before


def test_second_call_runs_no_aggregate_until_a_new_attempt(db, client, auth, key, proj):
    delegator = _agent(client, key, "planner")
    child = _agent(client, key, "child")
    item = _item(client, auth, proj, "one")
    _delegation(db, proj, item_id=item, delegator=delegator, child=child, ident="d-q-1",
                minutes=5)

    with _Sql(db) as cold:
        first = dsvc.measured(db, proj)
    assert _rebuilds(cold.sql), cold.sql

    with _Sql(db) as warm:
        second = dsvc.measured(db, proj)
    assert second == first
    assert _rebuilds(warm.sql) == [], warm.sql

    extra = _item(client, auth, proj, "two")
    _delegation(db, proj, item_id=extra, delegator=delegator, child=child, ident="d-q-2",
                minutes=8)
    with _Sql(db) as again:
        third = dsvc.measured(db, proj)
    assert _project_caps(third) == {"other", "E1"}
    assert _project_n(third) == 4
    assert _rebuilds(again.sql), again.sql


def test_probe_suggestions_rebuild_when_a_new_attempt_row_lands(db, client, auth, proj):
    t0 = dsvc._now() - timedelta(days=1)
    db.add(AttemptTelemetry(
        id="at-probe-1", project_id=proj, vendor="gbagent", model="q", binary_version="1",
        derived_at=t0, outcome="signed_off",
    ))
    db.commit()
    first = dsvc.probe_suggestions(db, proj)
    assert first == dsvc._probe_suggestions_uncached(db, proj)
    assert any(s["vendor"] == "gbagent" and s["n"] == 1 for s in first)

    with _Sql(db) as warm:
        assert dsvc.probe_suggestions(db, proj) == first
    assert _rebuilds(warm.sql) == [], warm.sql

    db.add(AttemptTelemetry(
        id="at-probe-2", project_id=proj, vendor="other", model="m", binary_version="1",
        derived_at=t0 + timedelta(minutes=1), outcome="signed_off",
    ))
    db.commit()
    with _Sql(db) as again:
        second = dsvc.probe_suggestions(db, proj)
    assert any(s["vendor"] == "other" for s in second)
    assert second != first
    assert _rebuilds(again.sql), again.sql


def test_a_warm_fleet_status_does_not_rebuild_the_matrix(db, client, auth, key, proj):
    """The caller. `_measured_block` goes through the memo; a second roster read does not
    fetch the matrix rows again."""
    delegator = _agent(client, key, "planner")
    child = _agent(client, key, "child")
    item = _item(client, auth, proj, "one")
    _delegation(db, proj, item_id=item, delegator=delegator, child=child, ident="d-fleet-1",
                minutes=5)
    cold = fleet_svc.fleet_status(db, proj)
    assert _project_caps(cold["measured"]) == {"other", "E1"}
    assert _project_n(cold["measured"]) == 2
    with _Sql(db) as warm:
        again = fleet_svc.fleet_status(db, proj)
    assert again["measured"] == cold["measured"]
    assert again["probe_suggestions"] == cold["probe_suggestions"]
    assert _rebuilds(warm.sql) == [], warm.sql


def test_warm_brief_measured_is_under_50ms(client, auth, key, db, proj):
    delegator = _agent(client, key, "planner")
    child = _agent(client, key, "child")
    item = _item(client, auth, proj, "brief")
    _delegation(db, proj, item_id=item, delegator=delegator, child=child, ident="d-brief-1",
                minutes=5)
    cold = _mcp(client, key, "get_item_details", {"id": item})
    assert cold["brief_ms"]["skipped"] is False
    with _Sql(db) as seen:
        warm = _mcp(client, key, "get_item_details", {"id": item})
    assert warm["brief_ms"]["measured"] < 50, warm["brief_ms"]
    assert _rebuilds(seen.sql) == [], seen.sql


def test_the_ceiling_is_60s_and_a_memo_older_than_it_rebuilds(db, client, auth, key, proj, monkeypatch):
    assert dsvc.MEASURED_CACHE_CEILING_S == 60
    delegator = _agent(client, key, "planner")
    child = _agent(client, key, "child")
    item = _item(client, auth, proj, "one")
    _delegation(db, proj, item_id=item, delegator=delegator, child=child, ident="d-ceil-1",
                minutes=5)
    first = dsvc.measured(db, proj)
    base = dsvc._cache_clock()
    monkeypatch.setattr(dsvc, "_cache_clock", lambda: base + dsvc.MEASURED_CACHE_CEILING_S)
    with _Sql(db) as again:
        second = dsvc.measured(db, proj)
    assert second == first
    assert _rebuilds(again.sql), again.sql


def test_projects_do_not_share_a_memo(db, client, auth, key, proj):
    other = _project(client, auth, "other cache")
    delegator = _agent(client, key, "planner")
    child = _agent(client, key, "child")
    item = _item(client, auth, proj, "one")
    _delegation(db, proj, item_id=item, delegator=delegator, child=child, ident="d-scope-1",
                minutes=5)
    assert _project_caps(dsvc.measured(db, proj)) == {"other", "E1"}
    assert _project_n(dsvc.measured(db, proj)) == 2
    assert _project_n(dsvc.measured(db, other)) == 0


def test_forgetting_the_process_cache_rebuilds(db, client, auth, key, proj):
    """The memo is the process dict. Dropping it, with the rows unchanged, rebuilds.
    A worker that never shared the dict does the same on its own."""
    delegator = _agent(client, key, "planner")
    child = _agent(client, key, "child")
    item = _item(client, auth, proj, "one")
    _delegation(db, proj, item_id=item, delegator=delegator, child=child, ident="d-forget-1",
                minutes=5)
    first = dsvc.measured(db, proj)
    dsvc.forget_measured_cache()
    with _Sql(db) as again:
        second = dsvc.measured(db, proj)
    assert second == first
    assert _rebuilds(again.sql), again.sql
