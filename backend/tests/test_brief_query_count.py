"""GRPH-2796 — one `get_item_details` with its brief costs a fixed number of statements.

It cost two lookups per link and one per dependency, loaded every item and every attempt of the
project, and rebuilt the measured matrix inside the `decider` phase. The counts here are taken
at the MCP call, so putting any of those back at the caller turns a test red.
"""
from __future__ import annotations

import re
from collections import Counter
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app.models import AttemptTelemetry, Delegation, Item, Link, Prd, PrdLink, Request
from app.providers.decide import Answer, Decision
from app.security import apikey
from app.services import delegation as dsvc
from app.services import fleet_matrix
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import platform as platform_svc
from app.services import prioritization
from app.services.platform import Resolved

#: What the item read and the brief run, and what the whole MCP request runs with its
#: authentication, call log and tool counter. Neither depends on the item.
#: 26 since GRPH-3008: `cited_by` is one statement (the citation table's state and the rows
#: that could cite the item, joined), whether or not the table is built.
SERVICE_BOUND = 26
REQUEST_BOUND = 40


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
    return client.post("/api/projects", json={"name": "Brief count"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "sup", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def sql(db):
    """`with sql() as seen:` collects the statements the engine runs in the block."""
    from contextlib import contextmanager

    @contextmanager
    def _collect():
        seen: list[str] = []

        def hit(conn, cursor, statement, *a, **k):
            seen.append(" ".join(statement.split()))

        event.listen(db.get_bind(), "before_cursor_execute", hit)
        try:
            yield seen
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", hit)
    return _collect


def _shape(seen: list[str]) -> Counter:
    return Counter(re.sub(r"SELECT .*? FROM", "SELECT .. FROM", s)[:160] for s in seen)


#: GRPH-3322: authentication stamps `last_used` at most once a minute per key. It is not work
#: the item read does, so the count comparisons exclude it by name; `_age_key_stamp` moves the
#: throttle past its window before the second measured call so every run exercises the boundary.
_KEY_STAMP = "UPDATE api_keys SET last_used"


def _is_key_stamp(statement: str) -> bool:
    return " ".join(statement.split()).startswith(_KEY_STAMP)


def _without_key_stamp(seen: list[str]) -> list[str]:
    return [s for s in seen if not _is_key_stamp(s)]


def _age_key_stamp() -> None:
    for kid in apikey._last_stamped:
        apikey._last_stamped[kid] -= apikey.LAST_USED_THROTTLE_SECONDS + 1


def _item(client, auth, proj, title) -> str:
    return client.post("/api/items", json={"title": title, "project_id": proj},
                       headers=auth).json()["id"]


def _agent(client, key) -> str:
    return _mcp(client, key, "register_agent", {
        "label": "p", "capabilities": {"vendor": "gbagent", "model": "q"}})["agent_id"]


def _load(client, auth, db, proj, agent, title, *, links, evidence, attempts, status="next"):
    """An item with `links` links (every second one a dependency, the first one included)."""
    from datetime import timedelta

    key = _item(client, auth, proj, title)
    row = db.get(Item, key)
    for n in range(links):
        far = _item(client, auth, proj, f"{title} far {n}")
        db.add(Link(project_id=proj, a=row.id, b=far, type="code" if n % 2 else "dependency"))
    row.evidence = [{"kind": "note", "detail": str(n), "url": ""} for n in range(evidence)]
    row.status = status
    t0 = dsvc._now() - timedelta(days=1)
    for n in range(attempts):
        db.add(Delegation(
            id=f"{title}-{n}", project_id=proj, item_id=row.id, delegated_by=agent, agent_id=agent,
            linked_by="seat", lane="backend", requested_tier="cheap", declared_model="q",
            declared_tier="cheap", outcome="bounced", created_at=t0 + timedelta(minutes=n),
            claimed_at=t0, finished_at=t0 + timedelta(minutes=n + 1), lease_seconds=600))
    db.commit()
    return key


@pytest.mark.parametrize("status", ["next", "blocked"])
def test_the_statement_count_does_not_depend_on_the_item(client, auth, key, db, proj, sql, status):
    """`blocked` is its own case: `question_state` gets each of a blocked item's dependencies."""
    agent = _agent(client, key)
    small = _load(client, auth, db, proj, agent, "small", links=1, evidence=1, attempts=1,
                  status=status)
    big = _load(client, auth, db, proj, agent, "big", links=50, evidence=30, attempts=10,
                status=status)
    _mcp(client, key, "get_item_details", {"id": small})  # the matrix memo is warm for both

    with sql() as few:
        _mcp(client, key, "get_item_details", {"id": small})
    _age_key_stamp()
    with sql() as many:
        out = _mcp(client, key, "get_item_details", {"id": big})
    # The reply really carries what the count is about.
    assert len(out["links"]) == 50 and len(out["evidence"]) == 30
    assert len(out["brief"]["attempts"]) == 10 and len(out["brief"]["blocked_by"]) == 25
    # The boundary ran: the second call re-stamped `last_used` exactly once (GRPH-3322).
    assert sum(_is_key_stamp(s) for s in many) == 1, _shape(many)
    few, many = _without_key_stamp(few), _without_key_stamp(many)
    assert len(many) == len(few), _shape(many) - _shape(few)
    assert len(many) <= REQUEST_BOUND, _shape(many)
    assert out["brief_ms"]["other"] < 200, out["brief_ms"]


@pytest.mark.parametrize("built", [False, True])
def test_the_read_and_the_brief_stay_under_the_service_bound(client, auth, key, db, proj, sql,
                                                             built):
    """`built` is its own case (GRPH-3008): a built citation table must not cost more."""
    from app.services import citations as citations_svc

    citations_svc.set_state(db, citations_svc.BUILT if built else citations_svc.NOT_BUILT)
    db.commit()
    agent = _agent(client, key)
    big = _load(client, auth, db, proj, agent, "big", links=50, evidence=30, attempts=10)
    dsvc.measured(db, proj)
    db.expire_all()
    with sql() as seen:
        assert items_svc.get_item_details(db, big, readable=[proj])
        dsvc.brief(db, db.get(Item, big), user_id="u1")
    assert len(seen) <= SERVICE_BOUND, _shape(seen)


def test_a_brief_does_not_load_the_projects_items_or_attempts(client, auth, key, db, proj, sql):
    """The count alone would not see this: one statement returned every row of the project."""
    key_ = _item(client, auth, proj, "one")
    dsvc.measured(db, proj)
    with sql() as seen:
        _mcp(client, key, "get_item_details", {"id": key_})
    # Whole-entity reads (they select the body / the stored resolution) scoped by project only.
    assert not [s for s in seen if "items.description" in s
                and re.search(r"WHERE items\.project_id = \S+ ORDER BY", s)], seen
    assert not [s for s in seen if "attempt_telemetry.resolution" in s
                and re.search(r"WHERE attempt_telemetry\.project_id", s)], seen


# ---- the narrowed reads answer what the wide ones did ---------------------------------------

def test_one_items_context_agrees_with_the_projects(client, auth, db, proj):
    assert client.post("/api/projects", json={"name": "far"}, headers=auth).json()["id"] == "far"
    ids = {t: _item(client, auth, p, t) for t, p in
           (("me", proj), ("open", proj), ("done", proj), ("far-open", "far"), ("dependent", proj))}
    db.get(Item, ids["done"]).status = "done"
    for b in (ids["open"], ids["done"], ids["far-open"], "GONE-1"):
        db.add(Link(project_id=proj, a=ids["me"], b=b, type="dependency"))
    db.add(Link(project_id=proj, a=ids["dependent"], b=ids["me"], type="dependency"))
    db.commit()
    me = db.get(Item, ids["me"])
    wide, one = prioritization.context(db, proj), prioritization.context_for_item(db, me)
    assert prioritization.blocked_by(one, me) == [ids["open"], ids["far-open"]]
    for ask in (prioritization.blocked_by, prioritization.cross_project_waits,
                prioritization.ready):
        assert ask(one, me) == ask(wide, me), ask.__name__


def test_endpoints_render_as_render_ref_does(client, auth, db, proj):
    """In scope, hidden, visible through an accepted PRD link, a request, and no row at all."""
    assert client.post("/api/projects", json={"name": "far"}, headers=auth).json()["id"] == "far"
    db.add_all([Request(id="R-1", project_id=proj, number=1, title="r", type="bug"),
                Prd(id="PN", project_id=proj, number=1, title="near", body=""),
                Prd(id="PF", project_id="far", number=1, title="far", body="")])
    db.commit()
    near, hidden, shown = (_item(client, auth, p, p) for p in (proj, "far", "far"))
    db.get(Item, shown).prd_id = "PF"
    db.add(PrdLink(id="pl1", prd_a_id="PN", project_a_id=proj, prd_b_id="PF",
                   project_b_id="far", status="accepted"))
    db.commit()
    ids = [near, hidden, shown, "R-1", "GONE-1"]
    ends = links_svc.Endpoints(db, ids, [proj])
    assert [ends.ref(i) for i in ids] == [items_svc.render_ref(db, i, [proj]) for i in ids]
    assert ends.ref(hidden) == items_svc.HIDDEN_REF and ends.ref(shown) == shown
    assert [i for i in ids if ends.far(i)] == [shown]
    every = links_svc.Endpoints(db, ids, None)
    assert [every.ref(i) for i in ids] == [items_svc.render_ref(db, i) for i in ids]


def test_period_spend_counts_the_window_and_unreported_rows(db, proj):
    from datetime import timedelta

    now = dsvc._now()
    rows = [  # (derived days ago, reported days ago, outcome, in, out)
        (1, None, "signed_off", 10, 5), (1, None, "bounced", None, None),
        (2, 40, "signed_off", None, 7), (40, 1, "signed_off", 100, 100),
        (None, 1, None, 9, 9), (None, 1, "signed_off", 3, None)]
    for n, (derived, reported, outcome, tin, tout) in enumerate(rows):
        db.add(AttemptTelemetry(
            id=f"at-{n}", project_id=proj, outcome=outcome, tokens_in=tin, tokens_out=tout,
            derived_at=None if derived is None else now - timedelta(days=derived),
            reported_at=None if reported is None else now - timedelta(days=reported)))
    db.commit()
    assert dsvc.period_spend(db, proj, "week") == {
        "period_tokens": 25, "period_reported": 3, "period_finished": 4}


def test_mix_counts_only_the_newest_window(db, proj):
    from datetime import timedelta

    now = dsvc._now()
    for n in range(dsvc.MIX_WINDOW + 5):  # the five oldest launched something else
        db.add(AttemptTelemetry(
            id=f"mix-{n}", project_id=proj, chosen_source="matrix",
            adapter_launched="claude" if n < dsvc.MIX_WINDOW else "codex",
            reported_at=now - timedelta(minutes=n)))
    db.commit()
    assert dsvc.mix_counts(db, proj) == {
        "n": dsvc.MIX_WINDOW, "by_harness": {"claude": dsvc.MIX_WINDOW}, "unreported": 0}


# ---- the decider ----------------------------------------------------------------------------

@pytest.fixture()
def decider(monkeypatch):
    """A gated decider calibrated on the catalog's own first cheap model."""
    cheap = sorted(fleet_matrix.models_for_tier(None, None, "cheap"))[0]
    fake = SimpleNamespace(calls=0, fail=False)

    def decide(*, state, questions):
        fake.calls += 1
        if fake.fail:
            raise RuntimeError("unreachable")
        return Decision(answers={dsvc.TIER_QUESTION_KEY: Answer(value=0.9)}, model=fake.head)

    fake.decide, fake.head = decide, "h1"
    monkeypatch.setattr(platform_svc, "resolve_decider", lambda db, pid, role="": Resolved(
        "systemone", None, source="project", decider=fake, model=fake.head,
        role_config={"thresholds": {"accept": 0.7, "reject": 0.3}, "gate_passed": True,
                     "calibrated_head": fake.head, "cheap_model": cheap}))
    return fake


def test_an_unchanged_item_asks_the_decider_once(client, auth, key, db, proj, decider):
    item = _item(client, auth, proj, "one")
    first, again = (_mcp(client, key, "get_item_details", {"id": item}) for _ in range(2))
    assert first["brief"]["tier"]["basis"] == "decider"
    assert again["brief"]["tier"] == first["brief"]["tier"]
    assert decider.calls == 1

    db.get(Item, item).title = "one, retitled"
    db.commit()
    _mcp(client, key, "get_item_details", {"id": item})
    assert decider.calls == 2
    decider.head = "h2"
    _mcp(client, key, "get_item_details", {"id": item})
    assert decider.calls == 3


def test_a_failed_decider_is_not_asked_again_inside_the_hold(
        client, auth, key, db, proj, decider, monkeypatch):
    item = _item(client, auth, proj, "one")
    decider.fail = True
    for _ in range(2):
        out = _mcp(client, key, "get_item_details", {"id": item})
        assert out["brief"]["tier"] == {"value": "cheap", "basis": "none"}
    assert decider.calls == 1

    decider.fail = False
    base = dsvc._cache_clock()
    monkeypatch.setattr(dsvc, "_cache_clock", lambda: base + dsvc.DECIDER_FAILURE_HOLD_S)
    out = _mcp(client, key, "get_item_details", {"id": item})
    assert out["brief"]["tier"]["basis"] == "decider" and decider.calls == 2


def test_the_decider_phase_does_not_build_the_matrix(
        client, auth, key, proj, decider, monkeypatch):
    """What the box reported as `decider: 4,484` beside `measured: 4,501` was the same rebuild."""
    item = _item(client, auth, proj, "one")
    monkeypatch.setattr(fleet_matrix, "payload", lambda *a, **k: pytest.fail("graded the map"))
    assert _mcp(client, key, "get_item_details", {"id": item})["brief"]["tier"]["basis"] == "decider"


def test_the_cheap_models_are_the_ones_the_map_shows(db, proj):
    cell = next(c for c in fleet_matrix.payload(db, proj)["cells"]
                if c["tier"] == "cheap" and len(c["models"]) > 1)
    other = next(m for m in cell["models"] if m != cell["effective_model"])
    fleet_matrix.set_overrides(db, proj, [
        {"harness": cell["harness"], "tier": "cheap", "model": other}])
    shown = {f"{c['harness']}:{c['effective_model']}" for c in fleet_matrix.payload(db, proj)["cells"]
             if c["tier"] == "cheap" and c["effective_model"]}
    assert f"{cell['harness']}:{other}" in shown
    assert dsvc._cheap_models(db, proj) == shown
