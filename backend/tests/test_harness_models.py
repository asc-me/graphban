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
