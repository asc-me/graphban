"""The box's model inventory (GRPH-2279): unknown, empty and listed stay three different facts."""
from __future__ import annotations

import pytest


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
    return client.post("/api/projects", json={"name": "Inv"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "sup", "project_id": proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


def _post(client, key, proj, asked_at, models, harness="agy"):
    body = {"project_id": proj, "machine": "m1", "harness": harness, "binary_version": "1.0",
            "asked_at": asked_at}
    if models is not False:
        body["models"] = models
    return client.post("/api/fleet/model-inventory", json=body, headers={"X-API-Key": key})


def _rows(client, auth, proj):
    return client.get(f"/api/fleet/model-inventory?project_id={proj}", headers=auth).json()["inventory"]


def test_a_listing_is_stored_with_machine_harness_version_and_time(client, auth, key, proj):
    r = _post(client, key, proj, "2026-12-07T10:00:00Z", ["gemini-4-hydrogen-high"])
    assert r.status_code == 200, r.text
    (row,) = _rows(client, auth, proj)
    assert (row["machine"], row["harness"], row["binary_version"]) == ("m1", "agy", "1.0")
    assert row["models"] == ["gemini-4-hydrogen-high"] and row["state"] == "listed"


def test_unknown_and_empty_are_stored_distinctly_and_empty_replaces_unknown(client, auth, key, proj):
    _post(client, key, proj, "2026-12-07T10:00:00Z", False)
    assert _rows(client, auth, proj)[0]["state"] == "unknown"
    assert _rows(client, auth, proj)[0]["models"] is None
    _post(client, key, proj, "2026-12-07T11:00:00Z", [])
    (row,) = _rows(client, auth, proj)
    assert row["state"] == "empty" and row["models"] == []


def test_an_older_report_never_rolls_the_listing_back(client, auth, key, proj):
    _post(client, key, proj, "2026-12-07T11:00:00Z", ["new"])
    r = _post(client, key, proj, "2026-12-07T09:00:00Z", ["old"])
    assert r.json()["stored"] is False
    assert _rows(client, auth, proj)[0]["models"] == ["new"]


def test_a_key_that_cannot_write_the_project_is_refused(client, auth, key, proj):
    other = client.post("/api/projects", json={"name": "Other"}, headers=auth).json()["id"]
    assert _post(client, key, other, "2026-12-07T10:00:00Z", ["x"]).status_code == 404


def test_removed_models_follow_the_latest_listing_and_unknown_hides_nothing(db):
    from datetime import datetime, timezone
    from app.services import harness_models as hm
    from app.models import Project
    p = Project(id="rm-proj", name="Rm", tag="RM")
    db.add(p)
    db.flush()
    cells = [{"key": {"vendor": "agy", "model": m}, "group": {"vendor": "agy", "model": m}}
             for m in ("gone", "kept", "")]
    t = lambda h: datetime(2026, 12, 7, h, tzinfo=timezone.utc)
    assert hm.removed_models(db, p.id, cells) == []
    hm.report(db, p.id, machine="m1", harness="agy", models=None, asked_at=t(9))
    assert hm.removed_models(db, p.id, cells) == []
    hm.report(db, p.id, machine="m1", harness="agy", models=[], asked_at=t(10))
    assert hm.removed_models(db, p.id, cells) == []
    hm.report(db, p.id, machine="m1", harness="agy", models=["kept"], asked_at=t(11))
    (row,) = hm.removed_models(db, p.id, cells)
    assert (row["vendor"], row["model"]) == ("agy", "gone")
    other = [{"key": {"vendor": "claude", "model": "gone"}}]
    assert hm.removed_models(db, p.id, other) == []


def _cells(client, auth, proj):
    return client.get(f"/api/fleet/tier-map?project_id={proj}", headers=auth).json()["cells"]


def test_a_tier_map_row_on_a_retired_model_is_unavailable_with_the_listing(client, auth, key, proj):
    _post(client, key, proj, "2026-12-07T10:00:00Z", ["gemini-4-hydrogen-low", "gemini-4-hydrogen-high"], harness="claude")
    agy = [c for c in _cells(client, auth, proj) if c["harness"] == "claude" and c["effective_model"]]
    assert agy
    for c in agy:
        a = c["availability"]
        assert a["status"] == "unavailable"
        assert a["offered"] == ["gemini-4-hydrogen-high", "gemini-4-hydrogen-low"]
        assert a["asked_at"].startswith("2026-12-07T10:00:00")


def test_an_unknown_or_empty_listing_never_marks_a_row(client, auth, key, proj):
    _post(client, key, proj, "2026-12-07T10:00:00Z", False, harness="claude")
    assert all(c["availability"]["status"] == "ok" for c in _cells(client, auth, proj))
    _post(client, key, proj, "2026-12-07T11:00:00Z", [], harness="claude")
    assert all(c["availability"]["status"] == "ok" for c in _cells(client, auth, proj))


def test_the_fleets_agent_key_reads_the_tier_map_with_availability(client, auth, key, proj):
    """GRPH-2281. The bench and drain read availability with the fleet's AGENT key (X-API-Key),
    which `get_current_user` alone answered 401, so the skip never ran outside the fakes.

    Sabotage: put `get_current_user` back on GET /api/fleet/tier-map and this reads 401.
    """
    _post(client, key, proj, "2026-12-07T10:00:00Z", ["gemini-4-hydrogen-high"], harness="claude")
    r = client.get(f"/api/fleet/tier-map?project_id={proj}", headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    gone = [c for c in r.json()["cells"]
            if c["harness"] == "claude" and c["effective_model"]
            and c["availability"]["status"] == "unavailable"]
    assert gone
    # The fields gbfleet's `box_unavailable` reads to name the row and what is offered.
    a = gone[0]["availability"]
    assert gone[0]["tier"] and a["machine"] == "m1" and a["offered"] == ["gemini-4-hydrogen-high"]
    assert a["asked_at"]


def test_an_agent_key_cannot_read_another_projects_tier_map(client, auth, key, proj):
    other = client.post("/api/projects", json={"name": "Other"}, headers=auth).json()["id"]
    r = client.get(f"/api/fleet/tier-map?project_id={other}", headers={"X-API-Key": key})
    assert r.status_code == 404


def test_writing_the_tier_map_stays_user_only(client, auth, key, proj):
    r = client.put("/api/fleet/tier-map", json={"project_id": proj, "cells": []},
                   headers={"X-API-Key": key})
    assert r.status_code == 401


def test_an_agy_row_declared_as_google_is_removed_against_the_agy_listing(db):
    """GRPH-2282 bounce. The listing is keyed by the tier-map harness (`agy`, `grok`); a grid
    cell by the vendor its child declared (`google`, `xai`). Both fold before comparing.

    Sabotage: compare raw spellings again and the google row is never removed.
    """
    from datetime import datetime, timezone
    from app.services import harness_models as hm
    from app.models import Project
    p = Project(id="fold-proj", name="Fold", tag="FD")
    db.add(p)
    db.flush()
    t = lambda h: datetime(2026, 12, 7, h, tzinfo=timezone.utc)
    hm.report(db, p.id, machine="m1", harness="agy", models=["gemini-4-hydrogen-high"], asked_at=t(9))
    hm.report(db, p.id, machine="m1", harness="grok", models=["grok-5"], asked_at=t(9))
    cells = [
        {"key": {"vendor": "google", "model": "gemini-3.8-flash-high"},
         "group": {"vendor": "google", "model": "gemini-3.8-flash-high"}},
        {"key": {"vendor": "google", "model": "gemini-4-hydrogen-high"},
         "group": {"vendor": "google", "model": "gemini-4-hydrogen-high"}},
        {"key": {"vendor": "xai", "model": "grok-4.7"}, "group": {"vendor": "xai", "model": "grok-4.7"}},
        {"key": {"vendor": "anthropic", "model": "opus"}, "group": {"vendor": "anthropic", "model": "opus"}},
    ]
    got = [(r["vendor"], r["model"]) for r in hm.removed_models(db, p.id, cells)]
    assert got == [("google", "gemini-3.8-flash-high"), ("xai", "grok-4.7")]


def test_the_real_agy_rows_are_offered_by_a_hydrogen_listing(client, auth, key, proj):
    """GRPH-2294. On the box the agy listing held only gemini-4-hydrogen-*, and the tier map had
    no agy row to mark. This reads the REAL catalog: no fake row is added. GRPH-2295 moved the
    packaged agy rows onto that listing, so both cells read ok against it.

    Sabotage: delete the agy rows from `fleet_matrix.ROWS` and there is no agy cheap cell.
    """
    offered = ["gemini-4-hydrogen-high", "gemini-4-hydrogen-low",
               "gemini-4-hydrogen-medium", "gemini-4-hydrogen-xhigh"]
    _post(client, key, proj, "2026-12-07T10:00:00Z", offered, harness="agy")
    cells = {(c["harness"], c["tier"]): c for c in _cells(client, auth, proj)}
    cheap = cells[("agy", "cheap")]
    # GRPH-2295: the packaged agy rows now name models the listing offers.
    assert cheap["effective_model"] == "gemini-4-hydrogen-high"
    assert cheap["availability"]["status"] == "ok"
    frontier = cells[("agy", "frontier")]
    assert frontier["effective_model"] == "gemini-4-hydrogen-xhigh"
    assert frontier["availability"]["status"] == "ok"
    assert ("dsh", "cheap") in cells
