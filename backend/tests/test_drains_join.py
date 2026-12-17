"""A joined host seats only the scope it declared (GRPH-2594).

A host that declares `scopes` is refused a cluster of any other scope of the same drain,
and the refusal writes nothing. A host that declares no scopes still seats either. The
per-cluster lease is unchanged: two hosts asking for the same cluster of the allowed
scope, the first ask wins.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.models.drain import DrainLease
from app.services import drains as drains_svc

from tests.test_drain_leases import _item, host_b  # noqa: F401
from tests.test_drains import _add, _mcp, _ok, _prd  # noqa: F401
from tests.test_drains import db, key, planner, proj  # noqa: F401

T0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def test_a_joined_host_is_never_granted_another_scopes_cluster(
        db, proj, planner, host_b, client, auth, key):
    """Declare scopes [alpha], then a beta item is refused and no lease row is written.
    An alpha item is granted. A host that declared no scopes can still lease beta.

    Sabotage: drop `_refuse_outside_scopes` from `cluster_lease`. The beta ask is granted
    and a lease row exists — this assertion on `leases == []` fails.
    """
    alpha = _prd(client, auth, db, proj, "alpha")
    beta = _prd(client, auth, db, proj, "beta")
    _ok(_add(client, key, planner, "main", alpha))
    _ok(_add(client, key, planner, "main", beta))
    item_a = _item(client, auth, proj, "in-alpha", alpha)
    item_b = _item(client, auth, proj, "in-beta", beta)
    declared = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="box-a",
        capacity=2, adapters=["claude"], seats=0, scopes=[alpha], now=T0)
    assert declared["host"] == "box-a"
    record = drains_svc.list_drains(db, proj)[0]
    assert record["hosts"][0]["scopes"] == [alpha]

    with pytest.raises(drains_svc.DrainRefused, match=item_b):
        drains_svc.cluster_lease(
            db, project_id=proj, agent_id=planner, drain_ref="main", items=[item_b],
            host="box-a", scopes=[alpha], now=T0)
    assert drains_svc.list_drains(db, proj)[0]["leases"] == []
    assert db.query(DrainLease).count() == 0

    granted = drains_svc.cluster_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main", items=[item_a],
        host="box-a", scopes=[alpha], now=T0)
    assert granted["granted"] is True and granted["items"] == [item_a]

    # No declaration, no scopes on the ask: the other host seats beta.
    other = drains_svc.cluster_lease(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[item_b],
        host="box-b", now=T0)
    assert other["granted"] is True

    # The same cluster of alpha is still one host's: first ask already won.
    again = drains_svc.cluster_lease(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[item_a],
        host="box-b", now=T0)
    assert again["granted"] is False


def test_a_lease_that_names_scopes_refuses_before_a_declaration(
        db, proj, planner, client, auth, key):
    """The ask carries the limit even when declare-host has not landed yet."""
    alpha = _prd(client, auth, db, proj, "alpha")
    beta = _prd(client, auth, db, proj, "beta")
    _ok(_add(client, key, planner, "main", alpha))
    _ok(_add(client, key, planner, "main", beta))
    item_b = _item(client, auth, proj, "in-beta", beta)
    with pytest.raises(drains_svc.DrainRefused, match=item_b):
        drains_svc.cluster_lease(
            db, project_id=proj, agent_id=planner, drain_ref="main", items=[item_b],
            host="box-a", scopes=[alpha], now=T0)
    assert drains_svc.list_drains(db, proj)[0]["leases"] == []


def test_two_hosts_sharing_a_hostname_keep_their_own_scope_limit(
        db, proj, planner, host_b, client, auth, key):
    """Hostname is not the identity (GRPH-2596). The joined host's scopes do not
    become the limit of another host that reports the same name.

    Sabotage: look the declaration up by hostname alone. Both rows match, and the
    other host is either refused beta or the ask raises instead of granting it.
    """
    alpha = _prd(client, auth, db, proj, "alpha")
    beta = _prd(client, auth, db, proj, "beta")
    _ok(_add(client, key, planner, "main", alpha))
    _ok(_add(client, key, planner, "main", beta))
    item_a = _item(client, auth, proj, "in-alpha", alpha)
    item_b = _item(client, auth, proj, "in-beta", beta)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host="shared",
        host_id="a" * 16, capacity=1, seats=0, scopes=[alpha], now=T0)
    drains_svc.declare_host(
        db, project_id=proj, agent_id=host_b, drain_ref="main", host="shared",
        host_id="b" * 16, capacity=1, seats=0, now=T0)

    with pytest.raises(drains_svc.DrainRefused, match=item_b):
        drains_svc.cluster_lease(
            db, project_id=proj, agent_id=planner, drain_ref="main", items=[item_b],
            host="shared", scopes=[alpha], now=T0)
    granted = drains_svc.cluster_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main", items=[item_a],
        host="shared", scopes=[alpha], now=T0)
    assert granted["granted"] is True
    other = drains_svc.cluster_lease(
        db, project_id=proj, agent_id=host_b, drain_ref="main", items=[item_b],
        host="shared", now=T0)
    assert other["granted"] is True


def test_the_route_refuses_a_scope_outside_the_declaration(
        client, auth, db, proj, key, planner):
    alpha = _prd(client, auth, db, proj, "alpha")
    beta = _prd(client, auth, db, proj, "beta")
    _ok(_add(client, key, planner, "main", alpha))
    _ok(_add(client, key, planner, "main", beta))
    item_b = _item(client, auth, proj, "in-beta", beta)
    hdr = {"X-API-Key": key}
    declared = client.post("/api/fleet/drain-host", json={
        "project_id": proj, "agent_id": planner, "drain": "main", "host": "box-a",
        "capacity": 1, "seats": 0, "scopes": [alpha]}, headers=hdr)
    assert declared.status_code == 200, declared.text
    refused = client.post("/api/fleet/cluster-lease", json={
        "project_id": proj, "agent_id": planner, "drain": "main", "host": "box-a",
        "items": [item_b], "scopes": [alpha]}, headers=hdr)
    assert refused.status_code == 422, refused.text
    assert item_b in refused.text
    assert drains_svc.list_drains(db, proj)[0]["leases"] == []
