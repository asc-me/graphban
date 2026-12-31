"""The supervisor's start-up probe with a PRD-limited key (GRPH-3570).

`gbfleet until` posts `OBSERVATION_PROBE` once at startup: 403 means the key cannot
supervise and 404 "no such item" is the pass. The PRD check in front of the route answered
403 for the probe's item, which names nothing, so every PRD drain exited before running.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "fleet" / "src"))

from app.models import ApiKey  # noqa: E402
from gbfleet.client import OBSERVATION_PROBE, Graphban  # noqa: E402
from gbfleet.until import _preflight_observations  # noqa: E402

from tests.test_api_key_prd_scope import _agent, _item, _mcp, _mint, _ok  # noqa: E402
from tests.test_fleet_observations import _Bridge  # noqa: E402
from tests.test_prd_key_allowlist import (  # noqa: E402,F401  (fixtures)
    db, other_proj, proj, two_drains,
)
from tests.test_prd_key_routes import _changed, _snapshot  # noqa: E402


def _post(client, key, **body):
    return client.post("/api/fleet/observations", json=body, headers={"X-API-Key": key})


def _worker_only(db, key_name):
    """Narrow a minted PRD key to the worker role, so it cannot supervise."""
    row = db.query(ApiKey).filter(ApiKey.name == key_name).one()
    row.roles = ["worker"]
    db.commit()


def test_the_probe_is_404_for_a_prd_limited_supervisor_key(client, db, two_drains):
    d = two_drains
    before = _snapshot(db)
    got = _post(client, d["limited"], **OBSERVATION_PROBE)
    assert got.status_code == 404, got.text
    assert got.json() == {"detail": "no such item"}
    assert not _changed(before, _snapshot(db))


def test_the_probe_is_403_for_a_prd_limited_worker_key(client, auth, db, two_drains):
    d = two_drains
    minted = _mint(client, auth, prd_id=d["own"], name="worker-only")
    assert minted.status_code == 201, minted.text
    _worker_only(db, "worker-only")
    got = _post(client, minted.json()["plaintext"], **OBSERVATION_PROBE)
    assert got.status_code == 403, got.text


def test_another_prds_item_answers_as_a_missing_one(client, db, two_drains):
    d = two_drains
    outside = _item(client, d["planner_key"], "outside", ["x.py"], prd_id=d["other"])
    body = {"kind": "cut_from", "branch": "b", "base": "a" * 40}
    before = _snapshot(db)
    theirs = _post(client, d["limited"], item_id=outside, **body)
    missing = _post(client, d["limited"], item_id="GRPH-999999", **body)
    assert theirs.status_code == 404, theirs.text
    assert (theirs.status_code, theirs.json()) == (missing.status_code, missing.json())
    assert not _changed(before, _snapshot(db))


def test_its_own_prds_item_is_still_accepted(client, db, two_drains):
    d = two_drains
    inside = _item(client, d["planner_key"], "inside", ["y.py"], prd_id=d["own"])
    # The key's own wave cut the item: a seat minted by an agent on it, bound to the item.
    agent = _agent(client, d["limited"], "cutter")
    _ok(_mcp(client, d["limited"], "mint_enrolment",
             {"agent_id": agent, "role": "worker", "item": inside, "bound_only": True,
              "scope": d["own"]}))
    got = _post(client, d["limited"], item_id=inside, kind="cut_from", branch="b", base="a" * 40)
    assert got.status_code == 200, got.text


def test_the_fleets_own_preflight_passes(client, two_drains):
    paths: list[str] = []
    gb = Graphban(base_url="http://testserver", api_key=two_drains["limited"],
                  transport=_Bridge(client, paths))
    _preflight_observations(gb)
    assert paths == ["/api/fleet/observations"]

