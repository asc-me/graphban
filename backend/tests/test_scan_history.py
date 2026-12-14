"""GRPH-1128 — a re-scan keeps the earlier row and names what cleared."""
from __future__ import annotations

import pytest

from app.services import scans as scans_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _audit(db, sha, findings, path="package-lock.json"):
    return scans_svc.record_scan(
        db, project_id="core", scanner_id="npm-audit", scanner_version="10.9.8",
        path=path, scanned_sha=sha, findings=findings,
    )


def _f(summary, sev="high", path="package-lock.json", **extra):
    return {"severity": sev, "summary": summary, "path": path, **extra}


def test_a_second_audit_of_the_same_lockfile_does_not_wipe_the_first(db):
    first = _audit(db, "sha1", [_f("next: SSRF"), _f("next-auth: open redirect")])
    second = _audit(db, "sha2", [_f("next-auth: open redirect")])
    st = scans_svc.scan_status(db, "core", path="package-lock.json", head_sha="sha2")
    rows = st["scans"]
    assert [r["scan_id"] for r in rows] == [second["scan_id"], first["scan_id"]]
    assert [r["scanned_sha"] for r in rows] == ["sha2", "sha1"]
    assert [r["current"] for r in rows] == [True, False]
    # The earlier row is still readable with its findings.
    assert [f["summary"] for f in rows[1]["findings"]] == [
        "next: SSRF", "next-auth: open redirect",
    ]


def test_the_later_row_names_what_cleared_and_what_is_new(db):
    _audit(db, "sha1", [_f("next: SSRF"), _f("next-auth: open redirect")])
    _audit(db, "sha2", [_f("next-auth: open redirect"), _f("proxy-addr: ReDoS", "crit")])
    newest, older = scans_svc.scan_status(db, "core", path="package-lock.json")["scans"]
    h = newest["history"]
    assert h["compared_sha"] == "sha1"
    assert [f["summary"] for f in h["cleared"]] == ["next: SSRF"]
    assert [f["summary"] for f in h["new"]] == ["proxy-addr: ReDoS"]
    assert older["history"] is None


def test_a_changed_summary_is_a_different_finding(db):
    _audit(db, "sha1", [_f("next: SSRF in image optimizer")])
    _audit(db, "sha2", [_f("next: SSRF in the image optimizer")])
    h = scans_svc.scan_status(db, "core", path="package-lock.json")["scans"][0]["history"]
    assert [f["summary"] for f in h["cleared"]] == ["next: SSRF in image optimizer"]
    assert [f["summary"] for f in h["new"]] == ["next: SSRF in the image optimizer"]


def test_the_same_summary_on_another_path_is_a_different_finding(db):
    _audit(db, "sha1", [_f("unused export", path="src/a.ts")])
    _audit(db, "sha2", [_f("unused export", path="src/b.ts")])
    h = scans_svc.scan_status(db, "core", path="package-lock.json")["scans"][0]["history"]
    assert [f["path"] for f in h["cleared"]] == ["src/a.ts"]
    assert [f["path"] for f in h["new"]] == ["src/b.ts"]


def test_advisory_ids_match_when_both_findings_carry_one():
    earlier = [_f("next: SSRF", advisory_id="GHSA-1")]
    later = [_f("next: SSRF (reworded)", advisory_id="GHSA-1")]
    assert scans_svc.finding_diff(earlier, later) == {"cleared": [], "new": []}
    other = [_f("next: SSRF", advisory_id="GHSA-2")]
    d = scans_svc.finding_diff(earlier, other)
    assert len(d["cleared"]) == 1 and len(d["new"]) == 1


def test_an_advisory_id_on_one_side_only_is_not_an_advisory_match():
    # The missing id is not a wildcard: the reworded summary cannot ride the one-sided id.
    earlier = [_f("next: SSRF", advisory_id="GHSA-1")]
    later = [_f("next: SSRF (reworded)")]
    d = scans_svc.finding_diff(earlier, later)
    assert len(d["cleared"]) == 1 and len(d["new"]) == 1
    # Without an advisory match it falls back to the exact summary and path.
    same = [_f("next: SSRF")]
    assert scans_svc.finding_diff(earlier, same) == {"cleared": [], "new": []}


def test_matching_is_one_to_one():
    d = scans_svc.finding_diff([_f("dup"), _f("dup")], [_f("dup")])
    assert len(d["cleared"]) == 1 and d["new"] == []


def test_the_cell_reads_the_newest_row_not_the_union(db):
    # Findings at an old sha, then a clean re-scan at head: the cell is clean, and the
    # cleared finding is not resurrected into it from the history.
    from tests.scan_topology_fixtures import seed_core_topology

    seed_core_topology(db)
    scans_svc.record_scan(
        db, project_id="core", scanner_id="bandit", path="backend/pyproject.toml", scanned_sha="old",
        findings=[_f("assert used", path="backend/pyproject.toml")],
    )
    scans_svc.record_scan(
        db, project_id="core", scanner_id="bandit", path="backend/pyproject.toml", scanned_sha="head",
        findings=[], result="complete",
    )
    health = scans_svc.component_health(db, "core", head_sha="head")
    api = next(c for c in health["components"] if c["path"] == "backend/pyproject.toml")
    assert api["categories"]["security"]["state"] == "clean_at_sha"
    assert api["categories"]["security"]["findings"] == []
    rows = scans_svc.scan_status(db, "core", path="backend/pyproject.toml", head_sha="head")["scans"]
    assert len(rows) == 2
    assert [f["summary"] for f in rows[0]["history"]["cleared"]] == ["assert used"]


def test_history_is_per_scanner(db):
    # bandit and pip-audit on one path: each row compares against its own scanner's earlier row.
    scans_svc.record_scan(
        db, project_id="core", scanner_id="bandit", path="backend/", scanned_sha="s1",
        findings=[_f("assert used", path="backend/x.py")],
    )
    scans_svc.record_scan(
        db, project_id="core", scanner_id="pip-audit", path="backend/", scanned_sha="s1",
        findings=[_f("jinja2 CVE", path="backend/requirements.txt")],
    )
    rows = scans_svc.scan_status(db, "core", path="backend/")["scans"]
    assert [r["current"] for r in rows] == [True, True]
    assert all(r["history"] is None for r in rows)
    rows = scans_svc.scan_status(db, "core", path="backend/", scanner_id="bandit")["scans"]
    assert len(rows) == 1


# --- GRPH-2170: reading scans does not grow with history -----------------------------------


def _seed_history(db, n, *, scanner_id="bandit", path="backend/pyproject.toml", findings=1,
                  start=0):
    """`n` rows of one scanner+path, oldest first, each with `findings` findings. Inserted
    directly: the point is the read, and n record_scan calls would only slow the test."""
    from datetime import datetime, timedelta, timezone

    from app.models import CodeScan, ScanFinding

    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(start, start + n):
        sid = f"cs_hist_{scanner_id}_{i:04d}"
        db.add(CodeScan(
            id=sid, project_id="core", category="security", scanner_id=scanner_id,
            path=path, scanned_sha=f"sha{i:04d}", scanned_at=t0 + timedelta(minutes=i),
            result="complete",
        ))
        for j in range(findings):
            db.add(ScanFinding(
                scan_id=sid, project_id="core", path=path, severity="high",
                summary=f"finding {j} of row {i}",
            ))
    db.commit()


def _statements(fn):
    from sqlalchemy import event

    from app.db import engine

    seen: list[str] = []

    def hook(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", hook)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return seen, result


def _scan_reads(stmts):
    return [s for s in stmts if "code_scans" in s or "scan_findings" in s]


def test_scans_due_query_count_does_not_grow_with_history(db, monkeypatch):
    from tests.scan_topology_fixtures import seed_core_topology

    seed_core_topology(db)
    _seed_history(db, 1)
    scans_svc.scans_due(db, "core", head_sha="head")  # warm
    one, due_one = _statements(lambda: scans_svc.scans_due(db, "core", head_sha="head"))
    _seed_history(db, 499, start=1)
    many, due_many = _statements(lambda: scans_svc.scans_due(db, "core", head_sha="head"))
    assert len(many) == len(one), (len(one), len(many))
    # Scan rows and findings are read once per call, not once per cell or per row.
    assert len(_scan_reads(many)) == 2, _scan_reads(many)
    assert due_one["due"] == due_many["due"]
    # Only the newest row per scanner+path leaves the database, not the 500-row history.
    sizes: list[int] = []
    real = scans_svc._newest_per_scanner_path

    def spy(scans):
        sizes.append(len(scans))
        return real(scans)

    monkeypatch.setattr(scans_svc, "_newest_per_scanner_path", spy)
    scans_svc.scans_due(db, "core", head_sha="head")
    assert sizes and max(sizes) == 1, sizes


def test_scans_due_reads_the_newest_row_not_the_history(db):
    from tests.scan_topology_fixtures import seed_core_topology

    seed_core_topology(db)
    _seed_history(db, 30)
    health = scans_svc.component_health(db, "core", head_sha="sha0029")
    sec = next(c for c in health["components"] if c["path"] == "backend/pyproject.toml")
    cell = sec["categories"]["security"]
    assert cell["scanned_sha"] == "sha0029"
    # Only the newest row's finding is in the cell — the history is not unioned into it.
    assert [f["summary"] for f in cell["findings"]] == ["finding 0 of row 29"]


def test_scan_status_loads_findings_in_one_query_and_pages(db):
    _seed_history(db, 500, findings=2)
    stmts, st = _statements(
        lambda: scans_svc.scan_status(db, "core", path="backend/pyproject.toml", head_sha="h"),
    )
    rows = st["scans"]
    assert len(rows) == scans_svc.SCAN_STATUS_DEFAULT_LIMIT
    assert st["more"] is True and st["limit"] == scans_svc.SCAN_STATUS_DEFAULT_LIMIT
    assert rows[0]["scanned_sha"] == "sha0499" and rows[0]["current"] is True
    assert all(r["current"] is False for r in rows[1:])
    assert len([s for s in stmts if "scan_findings" in s and "SELECT" in s.upper()]) == 1
    # The page's oldest row still names what it compares to, though that row is off the page.
    last = rows[-1]
    assert last["scanned_sha"] == "sha0450"
    assert last["history"]["compared_sha"] == "sha0449"
    assert [f["summary"] for f in last["history"]["cleared"]] == [
        "finding 0 of row 449", "finding 1 of row 449",
    ]

    few, _ = _statements(lambda: scans_svc.scan_status(
        db, "core", path="backend/pyproject.toml", head_sha="h", limit=5))
    big, _ = _statements(lambda: scans_svc.scan_status(
        db, "core", path="backend/pyproject.toml", head_sha="h", limit=200))
    assert len(_scan_reads(few)) == len(_scan_reads(big)) == len(_scan_reads(stmts))


def test_scan_status_limit_covers_the_whole_history_when_it_fits(db):
    _seed_history(db, 3)
    st = scans_svc.scan_status(db, "core", path="backend/pyproject.toml", limit=10)
    assert len(st["scans"]) == 3 and st["more"] is False
    assert st["scans"][-1]["history"] is None
