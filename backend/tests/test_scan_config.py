"""What a `config` record says the repository left out (GRPH-3510): stored, returned by
`scan_status` and the Stack cells, and kept on the box."""
import pytest

from app.services import scans as scans_svc
from app.services import stack_publish
from tests.scan_topology_fixtures import seed_core_topology

SHA = "a" * 40
DISCLOSED = {"skipped_paths": ["samples/fixtures"], "skipped_checks": ["CKV_T_2"]}
CLEAN = {s: "complete" for s in scans_svc.CONFIG_SUB_RESULTS}
FINDING = {"severity": "high", "summary": "CKV_T_1 public", "path": "a.tf",
           "sub_result": "settings"}


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        seed_core_topology(s)
        yield s
    finally:
        s.close()


def _record(db, findings=(), **extra):
    return scans_svc.record_scan(
        db, project_id="core", scanner_id="checkov", path=".", scanned_sha=SHA,
        category="config", findings=list(findings), sub_results={**CLEAN, **extra})


@pytest.mark.parametrize("findings", [[], [FINDING]])
def test_scan_status_and_the_stack_cell_return_what_was_skipped(db, findings):
    out = _record(db, findings, **DISCLOSED)
    assert {k: out[k] for k in DISCLOSED} == DISCLOSED
    [row] = scans_svc.scan_status(db, "core", path=".", head_sha=SHA)["scans"]
    assert {k: row[k] for k in DISCLOSED} == DISCLOSED
    components = scans_svc.component_health(db, "core", head_sha=SHA)["components"]
    cell = next(c for c in components if c["id"] == "repo")["categories"]["config"]
    assert {k: cell[k] for k in DISCLOSED} == DISCLOSED


def test_a_record_with_nothing_skipped_carries_neither_key(db):
    _record(db, skipped_paths=[])
    [cell] = scans_svc.scan_status(db, "core", path=".", head_sha=SHA)["scans"]
    assert "skipped_paths" not in cell and "skipped_checks" not in cell


@pytest.mark.parametrize("bad", ["x", [1], [""], ["x" * 501], ["x"] * 501])
def test_a_list_that_is_not_one_is_refused(db, bad):
    with pytest.raises(ValueError, match="skipped_paths"):
        _record(db, skipped_paths=bad)


def test_the_stack_report_is_the_same_with_and_without_skipped_paths(db):
    def published():
        doc = stack_publish.build_report(
            db, "core", head_sha=SHA, advertised=frozenset({"config"}))
        health = doc["health"]
        health.pop("generated_at")
        health["repository"]["categories"]["config"].pop("scanned_at")
        for comp in health["components"]:
            for cell in comp["categories"].values():
                cell.pop("scanned_at", None)
        return doc["health"]

    _record(db, [FINDING])
    without = published()
    assert without["repository"]["categories"]["config"]["sub_results"]
    _record(db, [FINDING], **DISCLOSED)
    assert published() == without
