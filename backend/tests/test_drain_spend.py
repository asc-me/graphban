"""A drain's spend (GRPH-2400, PRD GRPH-P122 "Spend").

The drain record carries a `spend` block on the call the supervisor already makes each cycle:
tokens per scope over a rolling 24 hours, and the cap that applies — the LOWEST of the
deployment's, the org's and the drain's. A scope's own ceiling only ever stops that scope.
What these tests pin:

- spend is counted per scope, in the window, with unreported attempts counted, never zero;
- the shared cap is the lowest stated limit, and says which one bound;
- reaching it marks the drain reached and says by how much it ran over;
- a scope's ceiling marks that scope alone;
- the org limit is the sum of its entitlements' stated budgets, and says when some stated none.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from tests.test_drains import _prd, _Statements

from app.config import settings
from app.models import AttemptTelemetry, Entitlement, Item, Organization, Project
from app.services import drains as drains_svc
from app.services import entitlements as entitlements_svc
from app.services import fleet as fleet_svc
from app.services import keys as keys_svc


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
    return client.post("/api/projects", json={"name": "Spend"}, headers=auth).json()["id"]


@pytest.fixture(autouse=True)
def _no_deployment_cap(monkeypatch):
    monkeypatch.setattr(settings, "fleet_spend_cap", None)


def _item_of(db, prd_key: str) -> str:
    prd_id = keys_svc.resolve_prd(db, prd_key)
    return db.scalar(select(Item.id).where(Item.prd_id == prd_id))


_n = 0


def _attempt(db, proj, item_id, tokens: int | None, *, hours_ago: float = 1.0):
    global _n
    _n += 1
    db.add(AttemptTelemetry(
        id=f"att-spend-{_n}", project_id=proj, item_id=item_id,
        tokens_in=None if tokens is None else tokens // 2,
        tokens_out=None if tokens is None else tokens - tokens // 2,
        reported_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago)))
    db.commit()


def _drain(db, proj):
    [drain] = drains_svc.list_drains(db, proj)
    return drain


def _two_scopes(client, auth, db, proj, **settings_b):
    a = _prd(client, auth, db, proj, "alpha")
    b = _prd(client, auth, db, proj, "beta")
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=a)
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=b,
                            settings=settings_b or None)
    return a, b


def test_spend_is_reported_per_scope_over_the_rolling_day(client, auth, db, proj):
    """Which scope used what. Sabotage: drop the window filter and alpha reads 1300."""
    a, b = _two_scopes(client, auth, db, proj)
    _attempt(db, proj, _item_of(db, a), 1000)
    _attempt(db, proj, _item_of(db, a), 300, hours_ago=30)  # outside the window
    _attempt(db, proj, _item_of(db, a), None)  # finished, no token report
    _attempt(db, proj, _item_of(db, b), 250)

    spend = _drain(db, proj)["spend"]
    rows = {r["scope"]: r for r in spend["by_scope"]}
    assert rows[a]["tokens"] == 1000 and rows[a]["reported"] == 1
    assert rows[a]["unreported"] == 1, "an attempt with no token report is counted, not zero"
    assert rows[b]["tokens"] == 250
    assert spend["spent"] == 1250 and spend["unreported"] == 1
    assert spend["window_hours"] == 24 and spend["unit"] == "tokens"
    assert spend["cap"] is None and spend["reached"] is False, "no limit stated anywhere"


def test_reaching_the_shared_cap_marks_the_drain_and_says_by_how_much(client, auth, db, proj):
    """Running seats finish past the cap: the drain reports the overrun. Sabotage: compare
    `>` instead of `>=` and the at-cap case reads not reached."""
    a, b = _two_scopes(client, auth, db, proj)
    drains_svc.update_settings(db, project_id=proj, ref="main", settings={"spend_cap": 1000})
    _attempt(db, proj, _item_of(db, a), 600)
    _attempt(db, proj, _item_of(db, b), 400)
    spend = _drain(db, proj)["spend"]
    assert spend["cap"] == 1000 and spend["cap_from"] == "drain"
    assert spend["reached"] is True and spend["over_by"] == 0

    _attempt(db, proj, _item_of(db, b), 150)  # a seat that was running finishes
    spend = _drain(db, proj)["spend"]
    assert spend["reached"] is True and spend["over_by"] == 150
    # The shared cap covers every scope: neither scope's own row is what stopped it.
    assert all(not r["reached"] for r in spend["by_scope"])


def test_the_lowest_of_deployment_org_and_drain_applies(client, auth, db, proj, monkeypatch):
    """Sabotage: take `max` of the stated limits and the cap reads 1000 from the drain."""
    a, _b = _two_scopes(client, auth, db, proj)
    org = Organization(id="org-spend", name="Spend org")
    db.add(org)
    db.flush()
    db.get(Project, proj).org_id = org.id
    for i, budget in enumerate((300, 200, None)):
        db.add(Entitlement(id=f"ent_spend{i}", org_id=org.id, vendor="anthropic", kind="local",
                           runner="", plan_label="", reset_cadence="", token_budget=budget))
    db.commit()
    drains_svc.update_settings(db, project_id=proj, ref="main", settings={"spend_cap": 1000})

    monkeypatch.setattr(settings, "fleet_spend_cap", 800)
    spend = _drain(db, proj)["spend"]
    assert spend["limits"]["deployment"] == 800 and spend["limits"]["drain"] == 1000
    assert spend["limits"]["org"] == 500, "the org's stated budgets, summed"
    assert "1 state none" in spend["limits"]["org_basis"]
    assert spend["cap"] == 500 and spend["cap_from"] == "org"

    monkeypatch.setattr(settings, "fleet_spend_cap", 400)
    spend = _drain(db, proj)["spend"]
    assert spend["cap"] == 400 and spend["cap_from"] == "deployment"
    _attempt(db, proj, _item_of(db, a), 450)
    spend = _drain(db, proj)["spend"]
    assert spend["reached"] is True and spend["over_by"] == 50


def test_a_scope_ceiling_marks_that_scope_only(client, auth, db, proj):
    """A ceiling stops its own scope earlier and nothing else. Sabotage: compare the ceiling
    against the drain's total and alpha reads reached too."""
    a, b = _two_scopes(client, auth, db, proj, spend_cap=100)
    _attempt(db, proj, _item_of(db, a), 500)
    _attempt(db, proj, _item_of(db, b), 120)
    drain = _drain(db, proj)
    assert [s["spend_cap"] for s in drain["scopes"]] == [None, 100]
    rows = {r["scope"]: r for r in drain["spend"]["by_scope"]}
    assert rows[b]["ceiling"] == 100 and rows[b]["reached"] is True
    assert rows[a]["ceiling"] is None and rows[a]["reached"] is False
    assert drain["spend"]["reached"] is False, "no shared cap is stated"


def test_a_scope_ceiling_is_validated_like_every_setting(client, auth, db, proj):
    a = _prd(client, auth, db, proj, "alpha")
    with pytest.raises(drains_svc.DrainRefused, match="spend_cap"):
        drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=a,
                                settings={"spend_cap": -1})
    got = drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=a,
                                  settings={"spend_cap": 0})
    assert got["scopes"][0]["spend_cap"] == 0, "0 is a ceiling that stops the scope, not none"


def test_fleet_status_carries_the_spend_in_the_same_call(client, auth, db, proj):
    """The supervisor reads the limits in the call that reads the drain record."""
    a, _b = _two_scopes(client, auth, db, proj)
    _attempt(db, proj, _item_of(db, a), 70)
    [drain] = fleet_svc.fleet_status(db, proj)["drains"]
    assert drain["spend"]["spent"] == 70


def test_the_spend_read_costs_the_same_statements_for_one_scope_as_for_four(
        client, auth, db, proj):
    """It rides on every `fleet_status` poll. Sabotage: query each scope's spend in a loop and
    the count grows with the scopes."""
    keys = [_prd(client, auth, db, proj, "s0")]
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=keys[0])

    def listed():
        db.expire_all()
        with _Statements(db) as seen:
            drains_svc.list_drains(db, proj)
        return seen.sql

    few = listed()
    for i in range(1, 4):
        keys.append(_prd(client, auth, db, proj, f"s{i}"))
        drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=keys[-1])
        _attempt(db, proj, _item_of(db, keys[-1]), 10)
    assert len(listed()) == len(few)


def test_an_org_with_no_budget_stated_sets_no_limit(db, client, auth, proj):
    assert entitlements_svc.org_spend_limit(db, None)["limit"] is None
    org = Organization(id="org-none", name="None")
    db.add(org)
    db.flush()
    db.add(Entitlement(id="ent_none", org_id=org.id, vendor="anthropic", kind="local",
                       runner="", plan_label="", reset_cadence=""))
    db.commit()
    got = entitlements_svc.org_spend_limit(db, org.id)
    assert got["limit"] is None and "no entitlement states" in got["basis"]
