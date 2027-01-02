"""The merger lease follows `gh` (GRPH-2598).

A grant is written only for a host whose latest declaration on that drain lists
`gh`. The next declaration that lacks it releases the lease. No item is
reopened, and a capability stamp does not give cluster leases back.

Sabotage is on the call, not a helper: drop the `gh` check in `merger_lease`
and the refuse test grants; drop the release UPDATE in `declare_host` and the
second host stays refused.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import DrainHost, Item
from app.services import drains as drains_svc
from app.services import keys as keys_svc

from tests.test_drain_leases import _item
from tests.test_drain_merger_lease import T0, _lease
from tests.test_drain_merger_lease import drain, host_b, shared  # noqa: F401  pytest fixtures
from tests.test_drains import db, key, planner, proj  # noqa: F401  pytest fixtures


def _merger(db, proj):
    return drains_svc.list_drains(db, proj)[0]["merger"]["agent_id"]


def test_a_host_with_no_declaration_is_refused_and_nothing_is_elected(
        db, proj, planner, drain):
    """Sabotage: drop the `gh` check in `merger_lease` and this grant succeeds."""
    got = drains_svc.merger_lease(db, project_id=proj, agent_id=planner, drain_ref="main",
                                  now=T0)
    assert got["held"] is False and "gh" in got["reason"]
    assert got["in_drain"] is True and got["released"] is False
    assert _merger(db, proj) is None


def test_a_declaration_that_omits_capabilities_is_null_and_refused(
        db, proj, planner, drain):
    """The row exists and `capabilities` is NULL: an older client that omits
    the field, and a row from before 0285. Unread is not "has gh".

    Sabotage: in `_host_declares_gh`, change
    `return isinstance(caps, list) and "gh" in caps` to
    `return caps is None or "gh" in caps` and this grant succeeds.
    """
    got = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        renew_leases=False, update_offer=False, now=T0)
    assert got["merger_released"] is False
    row = db.query(DrainHost).filter(DrainHost.agent_id == planner).one()
    assert row.capabilities is None
    held = drains_svc.merger_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main", now=T0)
    assert held["held"] is False
    assert held["reason"] == "merger lease refused: this host's declaration lacks gh"
    assert _merger(db, proj) is None


def test_the_route_refuses_a_host_that_has_not_declared_gh(
        client, proj, key, planner, drain):
    """The sentence the Merger logs. Sabotage: drop the `gh` check and `held` is true."""
    got = client.post(
        "/api/fleet/merger-lease",
        json={"project_id": proj, "agent_id": planner, "drain": "main"},
        headers={"X-API-Key": key})
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["held"] is False
    assert body["reason"] == "merger lease refused: this host's declaration lacks gh"


def test_a_host_that_declares_gh_is_granted(db, proj, planner, drain):
    got = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        capabilities=["push", "gh"], renew_leases=False, update_offer=False, now=T0)
    assert got["merger_released"] is False
    held = drains_svc.merger_lease(db, project_id=proj, agent_id=planner, drain_ref="main",
                                   now=T0)
    assert held["held"] is True and held["holder"] is None
    [host] = drains_svc.list_drains(db, proj)[0]["hosts"]
    assert host["capabilities"] == ["gh", "push"]


def test_the_holders_next_declaration_without_gh_releases_the_lease(
        client, auth, db, proj, planner, host_b, drain):
    """The second host is granted. The done item stays done and gains no evidence.

    Sabotage: drop the release UPDATE in `declare_host` and the second host
    stays refused while the first agent still holds the lease.
    """
    assert _lease(db, proj, planner, now=T0)["held"] is True
    item_key = _item(client, auth, proj, "stays-done", drain["scope"])
    item = db.get(Item, keys_svc.resolve_item(db, item_key))
    item.status = "done"
    db.commit()
    db.refresh(item)
    evidence = list(item.evidence or [])

    gone = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        capabilities=["push"], renew_leases=False, update_offer=False,
        now=T0 + timedelta(seconds=1))
    assert gone["merger_released"] is True
    assert _merger(db, proj) is None
    refused = drains_svc.merger_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main",
        now=T0 + timedelta(seconds=2))
    assert refused["held"] is False and "gh" in refused["reason"]

    took = _lease(db, proj, host_b, now=T0 + timedelta(seconds=3))
    assert took["held"] is True and _merger(db, proj) == host_b

    db.refresh(item)
    assert item.status == "done"
    assert list(item.evidence or []) == evidence


def test_an_explicit_empty_list_releases_and_an_omitted_list_does_not(
        db, proj, planner, drain):
    assert _lease(db, proj, planner, now=T0)["held"] is True
    kept = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        renew_leases=False, update_offer=False, now=T0 + timedelta(seconds=1))
    assert kept["merger_released"] is False
    again = drains_svc.merger_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main",
        now=T0 + timedelta(seconds=2))
    assert again["held"] is True and _merger(db, proj) == planner

    dropped = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        capabilities=[], renew_leases=False, update_offer=False,
        now=T0 + timedelta(seconds=3))
    assert dropped["merger_released"] is True
    assert _merger(db, proj) is None
    after = drains_svc.merger_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main",
        now=T0 + timedelta(seconds=4))
    assert after["held"] is False and "gh" in after["reason"]


def test_a_capability_stamp_does_not_give_cluster_leases_back(
        client, auth, db, proj, planner, drain):
    """`renew_leases` false with an empty `keep` leaves the cluster leased.
    The same post with the default gives it back."""
    item = _item(client, auth, proj, "kept-lease", drain["scope"])
    # Wall clock: `list_drains` reports `live` against now, not the fixture's T0.
    now = datetime.now(timezone.utc)
    assert drains_svc.cluster_lease(
        db, project_id=proj, agent_id=planner, drain_ref="main", items=[item],
        host=planner, now=now)["granted"]
    stamped = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        capabilities=["gh"], keep=[], renew_leases=False, update_offer=False,
        now=now + timedelta(seconds=1))
    assert stamped["released"] == [] and stamped["renewed"] == []
    leases = drains_svc.list_drains(db, proj)[0]["leases"]
    assert any(row["item"] == item and row["live"] for row in leases)

    dropped = drains_svc.declare_host(
        db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
        keep=[], now=now + timedelta(seconds=2))
    assert item in dropped["released"]
    assert drains_svc.list_drains(db, proj)[0]["leases"] == []


def test_capabilities_is_a_list_not_one_string(db, proj, planner, drain):
    with pytest.raises(drains_svc.DrainRefused, match="list of names"):
        drains_svc.declare_host(
            db, project_id=proj, agent_id=planner, drain_ref="main", host=planner,
            capabilities="gh")


def test_a_sibling_that_has_not_declared_gh_is_refused_without_the_drain_name(
        db, proj, shared):
    got = drains_svc.merger_lease(
        db, project_id=shared["other"], agent_id=shared["host"],
        scope_ref=shared["sibling"], now=T0)
    assert got["held"] is False and got["in_drain"] is True
    assert "gh" in got["reason"]
    assert got["drain"] is None and got["drain_id"] is None and got["holder"] is None
    assert _merger(db, proj) is None
