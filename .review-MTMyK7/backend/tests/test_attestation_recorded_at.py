"""A stored attestation carries the server's time (GRPH-3142).

The auditor export (GRPH-P97 §4) orders each piece of evidence against the merge and flags
what came after it. It can only do that for a receipt that says when it was written, and
`normalize_evidence` rebuilds an attestation from a closed key set that kept no time — so
every attestation exported `recorded_at` as `data_missing`. These tests read what the server
STORES, not the dict a caller builds.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import utcnow
from app.services import audit_export as ax
from app.services import flow_stages
from app.services import items as items_svc

CI = {"kind": "attestation", "adapter": "ci", "commit": "a" * 40,
      "predicates": [{"name": "suite_green", "passed": True}], "run_ref": "run/1"}


def _stamp(row: dict) -> datetime:
    when = datetime.fromisoformat(row["recorded_at"])
    assert when.tzinfo is not None and when.utcoffset() == timedelta(0)
    return when


def test_an_attestation_stored_through_append_evidence_carries_a_server_time():
    before = utcnow()
    out = items_svc.append_evidence([], [CI])
    after = utcnow()
    assert len(out) == 1 and out[0]["kind"] == "attestation"
    assert before <= _stamp(out[0]) <= after


def test_a_client_sent_recorded_at_is_not_trusted_over_the_servers():
    forged = {**CI, "recorded_at": "2001-01-01T00:00:00+00:00"}
    out = items_svc.append_evidence([], [forged])
    assert out[0]["recorded_at"] != forged["recorded_at"]
    assert _stamp(out[0]) > datetime(2020, 1, 1, tzinfo=timezone.utc)


def test_a_retried_attestation_is_one_row_and_keeps_its_first_time():
    first = items_svc.append_evidence([], [CI])
    again = items_svc.append_evidence(first, [CI])
    assert again == first


def test_an_older_receipt_with_no_time_stays_as_it_was():
    old = items_svc.normalize_evidence([CI])
    assert "recorded_at" not in old[0]
    other = {**CI, "commit": "b" * 40}
    out = items_svc.append_evidence(old, [other])
    assert out[0] == old[0] and "recorded_at" not in out[0]
    assert out[1]["commit"] == "b" * 40 and "recorded_at" in out[1]
    # A retry of the old receipt is recognised as one, not stored again with a stamp.
    assert items_svc.append_evidence(old, [CI]) == old
    # Readers of attestations still accept the unstamped receipt.
    assert items_svc.attestation_receipts(out)[0] == old[0]


def test_notes_are_not_stamped():
    out = items_svc.append_evidence([], [{"kind": "note", "detail": "hello"}])
    assert "recorded_at" not in out[0]


# ---- the auditor export reads the stamp (GRPH-P97 §4 part 2) ------------------------------

PROJ = "core"
MERGED_AT = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
PR_URL = "https://github.com/acme/app/pull/7"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _store(monkeypatch, item, rows, *, at):
    """Store `rows` on `item` through `append_evidence` with the server's clock at `at`."""
    monkeypatch.setattr(items_svc, "utcnow", lambda: at)
    item.evidence = items_svc.append_evidence(item.evidence, rows)
    monkeypatch.undo()


def _merged_change(db, monkeypatch, *, ci_before: bool = True):
    """A done item GitHub says merged at MERGED_AT, its CI run stored an hour before."""
    item = items_svc.create_item(db, project_id=PROJ, title="a merged change")
    commit = "07" + "ab" * 19
    rows = [{"kind": "url", "url": PR_URL, "commit": commit,
             "detail": f"merged by gbfleet: squash of #7 landed as {commit[:12]}"},
            {"kind": "note", "url": PR_URL,
             "detail": flow_stages.forge_note("7", flow_stages.FORGE_MERGED, MERGED_AT)}]
    if ci_before:
        rows.insert(0, {**CI, "commit": commit, "run_ref": "https://ci.example/runs/1"})
    _store(monkeypatch, item, rows, at=MERGED_AT - timedelta(hours=1))
    item.github_url, item.status = PR_URL, "done"
    db.commit()
    return item, commit


def _exported(db):
    out = ax.build(db, PROJ, MERGED_AT - timedelta(days=1), MERGED_AT + timedelta(days=1))
    (row,) = out["changes"]
    return row["attestations"]


def test_a_ci_attestation_stored_after_the_merge_is_exported_with_after_merge_true(
        db, monkeypatch):
    item, commit = _merged_change(db, monkeypatch)
    (before,) = _exported(db)
    assert before["recorded_at"] == "2026-12-01T11:00:00Z"
    assert before["after_merge"] is False

    # CI runs again on the merged head a day later: stored through the same door.
    _store(monkeypatch, item,
           [{**CI, "commit": commit, "run_ref": "https://ci.example/runs/2"}],
           at=MERGED_AT + timedelta(days=1, minutes=5))
    db.commit()
    db.refresh(item)
    by_run = {a["run_ref"]: a for a in _exported(db)}
    assert by_run["https://ci.example/runs/1"]["after_merge"] is False
    late = by_run["https://ci.example/runs/2"]
    assert late["recorded_at"] == "2026-12-02T12:05:00Z"
    assert late["after_merge"] is True


def test_a_client_sent_time_before_the_merge_does_not_hide_a_late_receipt(db, monkeypatch):
    item, commit = _merged_change(db, monkeypatch, ci_before=False)
    backdated = (MERGED_AT - timedelta(days=3)).isoformat()
    _store(monkeypatch, item,
           [{**CI, "commit": commit, "recorded_at": backdated, "at": backdated, "ts": backdated}],
           at=MERGED_AT + timedelta(hours=2))
    db.commit()
    (late,) = _exported(db)
    assert late["recorded_at"] == "2026-12-01T14:00:00Z"
    assert late["after_merge"] is True


def test_an_older_receipt_with_no_time_still_exports_as_data_missing(db, monkeypatch):
    item, commit = _merged_change(db, monkeypatch, ci_before=False)
    # What a box stored before the stamp existed: the closed key set, and no time.
    item.evidence = list(item.evidence) + items_svc.normalize_evidence([{**CI, "commit": commit}])
    db.commit()
    (old,) = _exported(db)
    assert old["passed"] is True
    assert old["recorded_at"] == ax.missing("the attestation carries no recorded time")
    assert old["after_merge"] == ax.missing("the box recorded no time for this evidence")
