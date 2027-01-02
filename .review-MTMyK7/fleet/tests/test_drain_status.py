"""`gbfleet drain status` prints the record's hosts (GRPH-2600).

The printer is the caller of `fleet_status.drains[]`. A payload that carries
capabilities which this text drops would leave the command saying nothing
about them — these assertions read the text, not the dict.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gbfleet import drain, until  # noqa: E402


def test_status_prints_hosts_capabilities_and_an_unjoined_run():
    text = drain.render_record_status({
        "id": "DRAI-1",
        "name": "main",
        "capable_merger": False,
        "hosts": [{
            "host": "box-a",
            "host_id": None,
            "agent_id": "GRPH-A1",
            "serves": "all",
            "capabilities": ["push"],
            "capabilities_known": True,
            "missing": ["psql", "gh"],
            "seats": 1,
            "leases": ["GRPH-9"],
            "holds_merger": False,
            "live": True,
            "seen_at": "2026-12-17T00:00:00+00:00",
        }],
        "unjoined": [{
            "host": "old-box", "agent_id": "GRPH-A9", "version": "unknown", "scope": "GRPH-P1",
        }],
    })
    assert "drain main (DRAI-1)" in text
    assert "capable_merger: no — no live host declares gh" in text
    assert "host box-a" in text
    assert "host_id: not declared" in text
    assert "serves: all" in text
    assert "capabilities: push" in text
    assert "missing: psql, gh" in text
    assert "leases: GRPH-9" in text
    assert "holds_merger: no" in text
    assert "declared: 2026-12-17T00:00:00+00:00" in text
    assert "unjoined old-box" in text
    assert "gbfleet: unknown" in text
    assert "scope: GRPH-P1" in text


def test_a_missing_field_is_not_reported_as_none():
    """An older server omits the keys. Printing 'none' would be the clean reading
    of a payload nobody measured."""
    text = drain.render_record_status({"id": "DRAI-1", "name": "main"})
    assert "capable_merger: not reported" in text
    assert "hosts: not reported" in text
    assert "unjoined: not reported" in text
    bare = drain.render_record_status({
        "id": "DRAI-1", "name": "main", "capable_merger": True,
        "hosts": [{"host": "box-a", "agent_id": "GRPH-A1"}],
        "unjoined": [],
    })
    assert "capabilities: not reported" in bare
    assert "serves: not reported" in bare
    assert "holds_merger: not reported" in bare
    assert "unjoined: none" in bare
    assert "capable_merger: yes" in bare


def test_record_status_reads_the_drain_fleet_status_already_carries():
    class _Client:
        def call(self, tool, **kwargs):
            assert tool == "fleet_status"
            assert kwargs == {}
            return {"drains": [{
                "id": "DRAI-1", "name": "main", "capable_merger": True,
                "hosts": [{
                    "host": "box-a", "host_id": "abc", "agent_id": "GRPH-A1",
                    "serves": ["GRPH-P1"], "capabilities": ["gh", "push"],
                    "capabilities_known": True, "missing": [], "seats": 0,
                    "leases": [], "holds_merger": True, "live": True,
                    "seen_at": "2026-12-17T00:00:00+00:00",
                }],
                "unjoined": [],
            }]}

    code, text = drain.record_status(_Client(), "main")
    assert code == 0
    assert "capabilities: gh, push" in text
    assert "serves: GRPH-P1" in text
    assert "holds_merger: yes" in text
    assert "host_id: abc" in text

    missing, why = drain.record_status(_Client(), "other")
    assert missing == 2 and "no drain 'other'" in why


def test_registration_stamps_a_version_only_when_one_was_passed():
    """Exact-equality callers pass no version and must keep today's dict.
    `_identify` is the caller that passes one; a missing key reads as unknown."""
    assert until.registration_capabilities(None, host="box-1") == {"host": "box-1"}
    stamped = until.registration_capabilities(None, host="box-1", version="9.9.9")
    assert stamped["gbfleet"] == "9.9.9"
    assert stamped["review_keys"] is True
    assert until.registration_capabilities(None, host="box-1", version="  ") == {"host": "box-1"}
