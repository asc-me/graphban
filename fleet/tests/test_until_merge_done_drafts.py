"""A signed-off item's green draft PR is merged, and a PR left unmerged is named (GRPH-2833).

Sabotage anchors: drop `_seen.intersection_update` in `_discover_candidates` and the
signed-again test never merges; drop the `_skip_line` call in `_say` and the three
named-line tests find no line.
"""
from __future__ import annotations

import subprocess

import pytest

from gbfleet import observe
from gbfleet import propose as propose_mod
from gbfleet.supervisor import Merger, Wave

from tests.test_merge_after_sign_off import _Ledger, _only_gh
from tests.test_propose import _att

URL = "https://github.com/o/r/pull/3697"
SIGNED = "a" * 40
MOVED = "b" * 40
ITEM = "GRPH-9"


class _Gh:
    def __init__(self, head=SIGNED, ready_fails=False):
        self.calls: list[list[str]] = []
        self.ready_fails = ready_fails
        self.pr = {
            "number": 3697, "url": URL, "state": "OPEN", "isDraft": True,
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "headRefOid": head,
            "headRefName": "gb/x", "baseRefName": "main", "isCrossRepository": False,
            "title": f"{ITEM}: x", "body": f"Items: {ITEM}\n", "mergeCommit": None,
        }

    def __call__(self, argv, **kw):
        import json

        self.calls.append(list(argv))
        verb = " ".join(argv[1:3])
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")
        if verb == "pr view":
            return ok(json.dumps(self.pr))
        if argv[1] == "api" or verb == "pr list":
            return ok("[]")
        if verb == "pr diff":
            return ok("item.py\n")
        if verb == "pr ready":
            if self.ready_fails:
                return subprocess.CompletedProcess(argv, 1, "", "draft cannot be marked ready")
            self.pr["isDraft"] = False
            return ok()
        if verb == "pr merge":
            assert not self.pr["isDraft"]
            self.pr.update(state="MERGED", mergeCommit={"oid": "c" * 40})
            return ok()
        return ok()

    def verbs(self, verb):
        return [c for c in self.calls if " ".join(c[1:3]) == verb]


def _done(green=True):
    evidence = [_att("fleet.sign_off", SIGNED, ("independent_review", True))]
    if green:
        evidence.append(_att("github-actions", SIGNED, ("suite_green", True)))
    return {"id": ITEM, "status": "done", "branch": "gb/x", "pr": URL,
            "touchpoints": ["item.py"], "evidence": evidence}


@pytest.fixture
def events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda kind, **kw: seen.append((kind, kw)))
    return seen


def _lines(events):
    return [kw["detail"] for kind, kw in events if kind == "merge_skipped"]


def _merger(monkeypatch, repo, ledger, gh):
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(gh))
    return Merger(repo, ledger, enabled=True, base="")


def test_one_pass_readies_and_merges_a_green_draft_pinned_to_the_signed_head(
        tmp_path, monkeypatch, events):
    gh = _Gh()
    merger = _merger(monkeypatch, tmp_path, _Ledger({ITEM: _done()}), gh)
    assert merger.tick(Wave()) is True
    assert len(gh.verbs("pr ready")) == 1
    (merge,) = gh.verbs("pr merge")
    assert merge[merge.index("--match-head-commit") + 1] == SIGNED
    assert _lines(events) == []


def test_an_item_reopened_and_signed_off_again_is_merged(tmp_path, monkeypatch, events):
    ledger, gh = _Ledger({ITEM: _done(green=False)}), _Gh()
    merger = _merger(monkeypatch, tmp_path, ledger, gh)
    now = [0.0]
    merger.tick(Wave(), now=lambda: now[0])
    ledger.items[ITEM]["status"] = "next"
    now[0] = 100.0
    merger.tick(Wave(), now=lambda: now[0])
    ledger.items[ITEM].update(_done())
    now[0] = 200.0
    assert merger.tick(Wave(), now=lambda: now[0]) is True
    assert len(gh.verbs("pr merge")) == 1


@pytest.mark.parametrize("gh, green, reason", [
    (_Gh(ready_fails=True), True, "gh pr ready failed"),
    (_Gh(), False, "CI has not attested suite_green"),
    (_Gh(head=MOVED), True, "is not the reviewed commit"),
], ids=["draft", "ci-not-green", "head-moved"])
def test_a_pr_left_unmerged_is_named_once(tmp_path, monkeypatch, events, gh, green, reason):
    merger = _merger(monkeypatch, tmp_path, _Ledger({ITEM: _done(green)}), gh)
    now = [0.0]
    for _ in range(2):
        merger.tick(Wave(), now=lambda: now[0])
        now[0] += 100.0
    assert not gh.verbs("pr merge")
    (line,) = _lines(events)
    assert line.startswith(f"merge skipped {ITEM} #3697: ")
    assert reason in line


def test_a_refused_merger_lease_names_the_pr_once_across_renewals(
        tmp_path, monkeypatch, events):
    ledger, gh = _Ledger({ITEM: _done()}), _Gh()
    expiry = iter(["10:00", "10:02"])
    ledger.post_merger_lease = lambda **kw: {
        "held": False, "drain": "d", "holder": "other", "expires_at": next(expiry)}
    merger = _merger(monkeypatch, tmp_path, ledger, gh)
    merger.drain, merger.agent_id = "d", "me"
    merger.tick(Wave())
    merger.tick(Wave())
    (line,) = _lines(events)
    assert line.startswith(f"merge skipped {ITEM} #3697: merge waits: ")
    assert not gh.verbs("pr merge")
