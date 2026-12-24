"""A base fetch that fails does not read as a merge that did not land (GRPH-2909).

`Merger._require_on_default` refreshes the base and then asks whether the merge commit is
on it. When the fetch failed, the clone's base predates the squash SHA and the SHA is not
an object here, so `commit_on_default` answers False. That used to bounce a merged item
with "merge commit … is not an ancestor of origin/main".

Sabotage: drop the `verdict is False and not refreshed` branch. The first test bounces
SA-417 to `next` with no merge receipt and no `merge_unchecked` line.
"""
from __future__ import annotations

from gbfleet import observe
from gbfleet import propose as propose_mod
from gbfleet import worktree as wt_mod
from gbfleet.supervisor import Merger, Wave

from tests.test_merge_lands_on_default import (
    _ShaForge, _Strict, _forge, _merged_receipts, _repo_with_side_commit, _with_pr,
)

# A squash SHA that landed on the remote after this clone last fetched: not an object here.
UNSEEN = "7277acd152d1" + "0" * 28


def _run(monkeypatch, tmp_path, merge_sha, *, fetched: bool):
    repo, main, side = _repo_with_side_commit(tmp_path)
    sha = {"unseen": UNSEEN, "side": side, "main": main}[merge_sha]
    _forge(monkeypatch, _ShaForge(sha))
    fetches = []

    def refresh(repo_, remote, ref):
        fetches.append((remote, ref))
        return fetched

    monkeypatch.setattr(wt_mod, "refresh_ref", refresh)
    events = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    ledger = _Strict({"SA-417": _with_pr("SA-417")})
    merger = Merger(repo, ledger, enabled=True, base="main", remote="origin",
                    agent_id="GRPH-PLANNER")
    wave = Wave()
    merger.tick(wave)
    return ledger, wave, events, fetches


def test_a_failed_base_fetch_keeps_the_merge_and_does_not_bounce(monkeypatch, tmp_path):
    ledger, wave, events, fetches = _run(monkeypatch, tmp_path, "unseen", fetched=False)

    assert fetches, "the base was never refreshed"
    item = ledger.items["SA-417"]
    assert item["status"] == "done", item["status"]
    assert ledger.wrote("bounce") == []
    assert wave.merged["SA-417"].ok, wave.merged["SA-417"].reason
    assert _merged_receipts(item)
    assert not any(kind == "merge_left_done" for kind, _kw in events)
    assert not any("not an ancestor" in str(e.get("detail") or "")
                   for e in item["evidence"])


def test_the_log_names_the_failed_fetch_and_the_item_once(monkeypatch, tmp_path):
    """Sabotage: drop the `_base_fetch_said` guard. The line is written three times."""
    repo, _main, _side = _repo_with_side_commit(tmp_path)
    monkeypatch.setattr(wt_mod, "refresh_ref", lambda *_a: False)
    events = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    merger = Merger(repo, _Strict({}), enabled=True, base="main", remote="origin")
    got = propose_mod.Merged(item="SA-417", ok=True, commit=UNSEEN)

    kept = [merger._require_on_default(got) for _ in range(3)]

    assert all(k.ok and not k.skipped for k in kept)
    said = [kw for kind, kw in events if kind == "merge_unchecked"]
    assert len(said) == 1, said
    assert said[0]["item"] == "SA-417"
    assert said[0]["detail"] == (
        f"SA-417: fetching main failed, so merge commit {UNSEEN[:12]} could not be "
        f"checked against it; the merge is kept")


def test_a_commit_off_the_base_after_a_good_fetch_still_leaves_done(monkeypatch, tmp_path):
    ledger, _wave, events, _fetches = _run(monkeypatch, tmp_path, "side", fetched=True)

    item = ledger.items["SA-417"]
    assert item["status"] == "next", item["status"]
    assert _merged_receipts(item) == []
    left = [kw for kind, kw in events if kind == "merge_left_done"]
    assert left and "not an ancestor of main" in left[0]["detail"]
    assert not any(kind == "merge_unchecked" for kind, _kw in events)


def test_an_unseen_commit_after_a_good_fetch_still_leaves_done(monkeypatch, tmp_path):
    """The fetch worked and the SHA is still not here: that is a merge that did not land."""
    ledger, _wave, events, _fetches = _run(monkeypatch, tmp_path, "unseen", fetched=True)

    assert ledger.items["SA-417"]["status"] == "next"
    left = [kw for kind, kw in events if kind == "merge_left_done"]
    assert left and "is not an ancestor of main" in left[0]["detail"]


def test_a_failed_fetch_with_the_commit_on_the_base_says_nothing(monkeypatch, tmp_path):
    ledger, _wave, events, _fetches = _run(monkeypatch, tmp_path, "main", fetched=False)

    assert ledger.items["SA-417"]["status"] == "done"
    assert not any(kind == "merge_unchecked" for kind, _kw in events)
