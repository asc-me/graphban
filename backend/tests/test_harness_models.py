"""The box's model inventory (GRPH-2279): unknown, empty and listed stay three different facts."""
from __future__ import annotations

import pytest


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
