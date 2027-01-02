"""GRPH-3186 (P152 S2) — the dependency inventory a complete `inventory` record keeps on the box.

Pinned from the caller's side: the REST ingest, the authenticated download route, the
`scan_status` record view and the stack report the box pushes. Expected values are literals.
"""
from __future__ import annotations

import pytest

from app.services import box_push
from app.services import scans as scans_svc
from app.services import stack_publish as pub
from tests.scan_topology_fixtures import seed_core_topology

LICENSED = {"type": "pypi", "name": "fastapi", "version": "0.110.0", "licences": ["MIT"]}
UNLICENSED = {"type": "npm", "name": "left-pad", "version": "1.3.0", "licences": []}


@pytest.fixture(autouse=True)
def _seed(client):
    from app.db import SessionLocal

    box_push.reset_refusal()
    s = SessionLocal()
    try:
        seed_core_topology(s)
    finally:
        s.close()
    yield
    box_push.reset_refusal()


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _key(client, auth, name="inv"):
    return client.post("/api/api-keys", json={"name": name}, headers=auth).json()["plaintext"]


def _post(client, key, sha, **body):
    return client.post("/api/platform/stack/scans", json={
        "project_id": "core", "scanner_id": "syft", "path": ".", "scanned_sha": sha, **body,
    }, headers={"X-API-Key": key})


def _complete(client, key, sha, components):
    r = _post(client, key, sha, scanner_version="1.18.0",
              inventory={"tool": "syft", "tool_version": "1.18.0", "components": components})
    assert r.status_code == 200, r.text
    return r.json()


def _status(client, auth):
    r = client.get("/api/platform/stack/inventory?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _download(client, auth, scan_id):
    return client.get(f"/api/platform/stack/inventory/{scan_id}?project_id=core", headers=auth)


def _rows(db, head="h1"):
    return scans_svc.scan_status(db, "core", path=".", scanner_id="syft", head_sha=head)["scans"]


@pytest.fixture()
def head(monkeypatch):
    """Pin the project's head the routes read."""
    from app.services import stack as stack_svc

    box = {"sha": "h1"}
    monkeypatch.setattr(stack_svc, "project_head_sha", lambda db, pid: box["sha"])
    return box


# ── The inventory downloads from the box, and the pushed body carries only two totals ─────

def test_a_complete_run_downloads_with_its_commit_and_time_and_records_its_totals(
        client, auth, head):
    key = _key(client, auth)
    out = _complete(client, key, "h1", [LICENSED, UNLICENSED])
    assert out["result"] == "complete"
    assert out["inventory"] == {"components": 2, "no_licence": 1}
    # The unlicensed component is a finding; the record is not clean.
    assert out["findings_recorded"] == 1 and out["clean"] is False

    st = _status(client, auth)
    assert st["kept"] is True and st["stale"] is False
    assert st["scanned_sha"] == "h1" and st["scanned_at"]
    assert (st["components"], st["no_licence"]) == (2, 1)
    assert st["download_url"] == f"/api/platform/stack/inventory/{out['scan_id']}?project_id=core"

    r = _download(client, auth, out["scan_id"])
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    assert "h1" in r.headers["content-disposition"]
    doc = r.json()
    assert doc["scanned_sha"] == "h1" and doc["scanned_at"] and doc["stale"] is False
    assert doc["totals"] == {"components": 2, "no_licence": 1}
    assert {(c["type"], c["name"], c["version"]) for c in doc["components"]} == {
        ("pypi", "fastapi", "0.110.0"), ("npm", "left-pad", "1.3.0")}
    assert doc["tool"] == "syft"


def test_a_clean_inventory_records_clean_at_its_commit(client, auth, db, head):
    key = _key(client, auth)
    out = _complete(client, key, "h1", [LICENSED])
    assert out["clean"] is True
    assert _rows(db)[0]["state"] == "clean_at_sha"


def test_the_pushed_body_carries_only_the_two_totals(client, auth, db, head):
    key = _key(client, auth)
    _complete(client, key, "h1", [LICENSED, UNLICENSED, {**UNLICENSED, "version": "1.4.0"}])
    box_push._read_receipt(type("R", (), {"json": lambda self: {
        "capabilities": ["scan_inventory"]}})(), db)
    doc = pub.build_report(db, "core", head_sha="h1")
    inv = doc["health"]["repository"]["categories"]["inventory"]
    assert inv["counts"] == {"components": 3, "no_licence": 2}
    assert set(inv) == {"state", "scanned_sha", "scanned_at", "counts"}
    text = str(doc)
    assert "left-pad" not in text and "fastapi" not in text and "no licence" not in text


# ── Who may download ──────────────────────────────────────────────────────────────────────

def test_a_caller_who_cannot_read_the_project_is_refused_the_download(
        client, auth, head, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "hosted_mode", True)
    assert client.post("/api/orgs", json={"name": "Org A"}, headers=auth).status_code == 201
    pid = client.post("/api/projects", json={"name": "Inv A"}, headers=auth).json()["id"]
    key = _key(client, auth)
    r = client.post("/api/platform/stack/scans", json={
        "project_id": pid, "scanner_id": "syft", "path": ".", "scanned_sha": "h1",
        "inventory": {"components": [LICENSED]}}, headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    scan_id = r.json()["scan_id"]
    url = f"/api/platform/stack/inventory/{scan_id}?project_id={pid}"
    assert client.get(url, headers=auth).status_code == 200  # the control: a reader may

    tok = client.post("/api/auth/login", json={
        "email": "dana@ascme-labs.com", "password": "graphban"}).json()["access_token"]
    stranger = {"Authorization": f"Bearer {tok}"}
    r = client.get(url, headers=stranger)
    assert r.status_code in (403, 404)
    assert "fastapi" not in r.text
    assert client.get(f"/api/platform/stack/inventory?project_id={pid}",
                      headers=stranger).status_code in (403, 404)
    # No credential at all: refused, so there is no public URL.
    assert client.get(url).status_code == 401


# ── A failed run keeps the previous inventory, marked stale, still downloadable ───────────

def test_a_failed_run_leaves_the_previous_inventory_stale_and_downloadable(
        client, auth, db, head):
    key = _key(client, auth)
    first = _complete(client, key, "h1", [LICENSED])
    r = _post(client, key, "h1", result="incomplete",
              findings=[{"severity": "info", "summary": "syft did not finish: exited 1"}])
    assert r.status_code == 200, r.text
    st = _status(client, auth)
    assert st["kept"] is True and st["scan_id"] == first["scan_id"]
    assert st["stale"] is True
    assert any("did not complete" in x for x in st["stale_reasons"])
    dl = _download(client, auth, first["scan_id"])
    assert dl.status_code == 200 and dl.json()["stale"] is True


def test_the_inventory_is_stale_when_the_head_moves_past_it(client, auth, head):
    key = _key(client, auth)
    first = _complete(client, key, "h1", [LICENSED])
    head["sha"] = "h2"
    st = _status(client, auth)
    assert st["stale"] is True and any("head moved" in x for x in st["stale_reasons"])
    assert _download(client, auth, first["scan_id"]).status_code == 200


def test_an_inventory_with_an_unfinished_run_is_refused_and_keeps_nothing_new(
        client, auth, head):
    key = _key(client, auth)
    first = _complete(client, key, "h1", [LICENSED])
    r = _post(client, key, "h2", result="incomplete",
              findings=[{"severity": "info", "summary": "x"}],
              inventory={"components": [UNLICENSED]})
    assert r.status_code == 422
    assert _status(client, auth)["scan_id"] == first["scan_id"]


# ── A second complete run replaces the first; the first link says "no longer kept" ────────

def test_after_a_second_complete_run_the_first_link_is_no_longer_kept(client, auth, db, head):
    key = _key(client, auth)
    first = _complete(client, key, "h1", [LICENSED, UNLICENSED])
    head["sha"] = "h2"
    second = _complete(client, key, "h2", [LICENSED])
    r = _download(client, auth, first["scan_id"])
    assert r.status_code == 410
    assert r.json()["detail"] == "inventory no longer kept"
    assert "fastapi" not in r.text
    assert _download(client, auth, second["scan_id"]).status_code == 200
    rows = {row["scan_id"]: row for row in _rows(db, head="h2")}
    assert rows[first["scan_id"]]["inventory"] == {
        "components": 2, "no_licence": 1, "kept": False, "note": "inventory no longer kept"}
    assert "download_url" not in rows[first["scan_id"]]["inventory"]
    kept = rows[second["scan_id"]]["inventory"]
    assert kept["kept"] is True and kept["components"] == 1 and kept["download_url"]


def test_an_unknown_link_is_no_longer_kept_never_another_file(client, auth, head):
    key = _key(client, auth)
    _complete(client, key, "h1", [LICENSED])
    assert _download(client, auth, "cs_nothere").status_code == 410


# ── Counting ──────────────────────────────────────────────────────────────────────────────

def test_one_package_at_one_version_counts_once_and_at_two_versions_twice(client, auth):
    key = _key(client, auth)
    same = _complete(client, key, "h1", [LICENSED, dict(LICENSED), {**LICENSED, "licences": []}])
    assert same["inventory"] == {"components": 1, "no_licence": 0}
    two = _complete(client, key, "h2", [LICENSED, {**LICENSED, "version": "0.111.0"}])
    assert two["inventory"] == {"components": 2, "no_licence": 0}


def test_an_unrecognised_type_and_a_missing_version_are_counted(client, auth):
    key = _key(client, auth)
    out = _complete(client, key, "h1", [
        {"type": "never-heard-of-it", "name": "odd", "version": "1", "licences": ["MIT"]},
        {"type": "pypi", "name": "nover", "licences": []},
        {"type": "pypi", "name": "nover", "version": "", "licences": []},
        {"name": "notype", "version": "2", "licences": ["MIT"]},
    ])
    assert out["inventory"] == {"components": 3, "no_licence": 1}


def test_an_entry_with_no_name_is_refused_and_stores_nothing(client, auth, db):
    key = _key(client, auth)
    r = _post(client, key, "h1", inventory={"components": [LICENSED, {"type": "pypi",
                                                                       "version": "1"}]})
    assert r.status_code == 422 and "no name" in r.json()["detail"]
    assert _rows(db) == [] or _rows(db)[0]["state"] == "never_scanned"


def test_a_complete_inventory_record_without_its_inventory_is_refused(client, auth):
    key = _key(client, auth)
    r = _post(client, key, "h1", result="complete", findings=[])
    assert r.status_code == 422 and "carries its inventory" in r.json()["detail"]


def test_inventory_on_another_category_is_refused(client, auth):
    key = _key(client, auth)
    r = client.post("/api/platform/stack/scans", json={
        "project_id": "core", "scanner_id": "gitleaks", "path": ".", "scanned_sha": "h1",
        "result": "complete", "inventory": {"components": [LICENSED]},
    }, headers={"X-API-Key": key})
    assert r.status_code == 422


# ── A failed or never-made download changes nothing ───────────────────────────────────────

def test_a_failed_or_never_made_download_changes_neither_the_record_nor_the_push(
        client, auth, db, head):
    key = _key(client, auth)
    _complete(client, key, "h1", [LICENSED, UNLICENSED])
    box_push._read_receipt(type("R", (), {"json": lambda self: {
        "capabilities": ["scan_inventory"]}})(), db)
    strip = lambda d: {k: v for k, v in d["health"]["repository"].items()}  # noqa: E731
    before_rows = _rows(db)
    before = strip(pub.build_report(db, "core", head_sha="h1"))
    assert _download(client, auth, "cs_nothere").status_code == 410
    assert _rows(db) == before_rows
    assert strip(pub.build_report(db, "core", head_sha="h1")) == before


# ── GRPH-3190: totals only from a complete record; the newest kept; a safe filename ───────

def _inv(db, head_sha="h1"):
    box_push._read_receipt(type("R", (), {"json": lambda self: {
        "capabilities": ["scan_inventory"]}})(), db)
    return pub.build_report(db, "core", head_sha=head_sha)["health"]["repository"]["categories"][
        "inventory"]


@pytest.mark.parametrize("result", ["tool_missing", "incomplete"])
def test_a_run_that_did_not_complete_is_sent_with_no_counts_with_or_without_a_kept_one(
        client, auth, db, head, result):
    key = _key(client, auth)
    extra = ({"findings": [{"severity": "info", "summary": "did not finish"}]}
             if result == "incomplete" else {})
    assert _post(client, key, "h1", result=result, **extra).status_code == 200
    inv = _inv(db)
    assert inv["state"] == result and "counts" not in inv
    # Now with an earlier inventory kept at another commit.
    head["sha"] = "h0"
    _complete(client, key, "h0", [LICENSED, UNLICENSED])
    assert _post(client, key, "h1", result=result, **extra).status_code == 200
    inv = _inv(db)
    assert inv["state"] == result and "counts" not in inv


def test_a_stale_complete_record_is_sent_with_its_own_totals(client, auth, db, head):
    key = _key(client, auth)
    # A clean inventory: one with findings reads has_findings even at an older commit.
    _complete(client, key, "h1", [LICENSED, {**LICENSED, "name": "uvicorn"}])
    head["sha"] = "h2"
    inv = _inv(db, head_sha="h2")
    assert inv["state"] == "stale"
    assert inv["counts"] == {"components": 2, "no_licence": 0}


@pytest.mark.parametrize("result", ["tool_missing", "incomplete"])
def test_a_stale_run_that_did_not_complete_sends_no_counts_from_an_earlier_one_at_its_commit(
        client, auth, db, head, result):
    key = _key(client, auth)
    _complete(client, key, "h1", [LICENSED])
    extra = ({"findings": [{"severity": "info", "summary": "did not finish"}]}
             if result == "incomplete" else {})
    assert _post(client, key, "h1", result=result, **extra).status_code == 200
    inv = _inv(db, head_sha="h2")
    # The cell describes the later run (stale, or has_findings for an incomplete run's
    # finding), never the earlier complete one: no counts either way.
    assert inv["state"] in ("stale", "has_findings") and "counts" not in inv


def test_an_older_complete_record_is_stored_and_does_not_replace_the_kept_inventory(
        client, auth, db, head, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app.models import CodeScan, ScanInventory

    key = _key(client, auth)
    newer = _complete(client, key, "h1", [LICENSED])
    # A late or replayed report: stamped before the kept inventory.
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    monkeypatch.setattr(scans_svc, "_utcnow", lambda: past)
    older = _complete(client, key, "h0", [LICENSED, UNLICENSED])
    db.expire_all()
    assert db.get(ScanInventory, "core").scan_id == newer["scan_id"]
    assert _status(client, auth)["components"] == 1
    assert db.get(CodeScan, older["scan_id"]) is not None


def test_a_download_filename_holds_only_safe_characters(client, auth, head):
    import re

    key = _key(client, auth)
    for sha in ['ab"cd', "ab\ncd", "коммит1"]:
        out = _complete(client, key, sha, [LICENSED])
        r = _download(client, auth, out["scan_id"])
        assert r.status_code == 200, sha
        name = re.search(r'filename="([^"]*)"', r.headers["content-disposition"]).group(1)
        assert re.fullmatch(r"[A-Za-z0-9._-]+", name), name
