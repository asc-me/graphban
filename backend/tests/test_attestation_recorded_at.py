"""A stored attestation carries the server's time (GRPH-3142).

The auditor export (GRPH-P97 §4) orders each piece of evidence against the merge and flags
what came after it. It can only do that for a receipt that says when it was written, and
`normalize_evidence` rebuilds an attestation from a closed key set that kept no time — so
every attestation exported `recorded_at` as `data_missing`. These tests read what the server
STORES, not the dict a caller builds.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models import utcnow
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
