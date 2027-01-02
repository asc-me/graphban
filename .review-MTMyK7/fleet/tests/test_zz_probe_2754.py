"""Line merger tick coverage kept from the GRPH-2754 salvage; the acceptance tests live in
`test_until_merge.py`.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.supervisor import Merger, Wave

from tests.test_until_merge import LINE, _LineLedger, _signed_off, _wire
from tests.test_propose import REVIEWED, _Forge

REPO = Path("/tmp/does-not-matter")
URL = "https://github.com/o/r/pull/3568"
BRANCH = "gb/line-x-67"


def test_probe_fresh_line_merger_merges_done_dep(monkeypatch):
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["dep.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    ledger = _LineLedger({"DEP": _signed_off()})
    merger = Merger(REPO, ledger, enabled=True, line_id=LINE, agent_id="GRPH-P")
    assert merger.tick(Wave()) is True
    assert "pr merge" in forge.verbs()


def test_probe_note_hold_then_tick(monkeypatch):
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["dep.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    ledger = _LineLedger({"DEP": _signed_off()})
    merger = Merger(REPO, ledger, enabled=True, line_id=LINE, agent_id="GRPH-P")
    merger.note_hold([{"id": "DEP", "commits": [REVIEWED], "pr": "#3568"}])
    assert merger.tick(Wave()) is True
    assert "pr merge" in forge.verbs()
