"""GRPH-2675: the pass summary counts claims the offline sweep cleared.

Sabotage: drop the `note_requeued_offline` call, or the REQUEUED print in `report`.
The count line is gone and this file goes red. An empty list is not printed: a line
that said REQUEUED 0 would read as a release the sweep did not make.
"""
from __future__ import annotations

from io import StringIO

from gbfleet.cli import report
from gbfleet.supervisor import Wave, note_requeued_offline


def test_the_pass_summary_counts_claims_the_sweep_cleared():
    """Two releases, one of them reported twice. The count is the distinct items,
    and each line names the item and the path."""
    wave = Wave()
    note_requeued_offline(wave, {"requeued": ["GRPH-1", "GRPH-2", ""]})
    note_requeued_offline(wave, {"requeued": ["GRPH-1"]})
    note_requeued_offline(None, {"requeued": ["GRPH-9"]})
    note_requeued_offline(wave, None)

    assert wave.requeued_offline == [
        "GRPH-1: claim cleared by requeue_offline_items",
        "GRPH-2: claim cleared by requeue_offline_items",
    ]
    out = StringIO()
    report(wave, out)
    text = out.getvalue()
    assert "REQUEUED 2 claim(s) cleared by the offline sweep" in text
    assert "  GRPH-1: claim cleared by requeue_offline_items" in text
    assert "  GRPH-2: claim cleared by requeue_offline_items" in text
    assert "GRPH-9" not in text


def test_a_sweep_that_released_nothing_prints_no_requeued_line():
    """Empty is 'the sweep released nothing'. The field is still a list, so a
    caller can tell looked from never asked, and the summary does not invent a count."""
    wave = Wave()
    note_requeued_offline(wave, {"requeued": []})
    assert wave.requeued_offline == []
    out = StringIO()
    report(wave, out)
    assert "REQUEUED" not in out.getvalue()
