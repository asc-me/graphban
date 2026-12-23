from __future__ import annotations

from pathlib import Path

from gbfleet import propose as propose_mod
from gbfleet.supervisor import Merger, Wave

from tests.test_merge_after_sign_off import _Ledger, _only_gh, _done_item
from tests.test_propose import MERGE_OID, REVIEWED, _Forge, _att

REPO = Path("/tmp/does-not-matter")
URL = "https://github.com/o/r/pull/3568"
BRANCH = "gb/line-x-67"


def _item(line="L1"):
    it = _done_item("DEP", reviewed=REVIEWED, green=REVIEWED, branch=BRANCH)
    it["pr"] = None
    it["line_id"] = line
    it["touchpoints"] = ["item.py"]
    it["evidence"].insert(0, {"kind": "url", "url": URL,
                              "detail": f"draft PR opened by gbfleet for {BRANCH}"})
    return it


def _wire(monkeypatch, forge):
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(forge))


def test_probe_fresh_line_merger_merges_done_dep(monkeypatch):
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["item.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    ledger = _Ledger({"DEP": _item()})
    merger = Merger(REPO, ledger, enabled=True, line_id="L1", agent_id="GRPH-P")
    landed = merger.tick(Wave())
    print("LANDED", landed, "verbs", forge.verbs(), "watching", dict(merger.watching))
    assert landed is True


def test_probe_note_hold_then_tick(monkeypatch):
    forge = _Forge(draft=True, head=REVIEWED, url=URL, files=["item.py"])
    forge.pr["headRefName"] = BRANCH
    _wire(monkeypatch, forge)
    ledger = _Ledger({"DEP": _item()})
    merger = Merger(REPO, ledger, enabled=True, line_id="L1", agent_id="GRPH-P")
    merger.note_hold([{"id": "DEP", "commits": [REVIEWED], "pr": "#3568"}])
    landed = merger.tick(Wave())
    print("LANDED", landed, "verbs", forge.verbs())
    assert landed is True
